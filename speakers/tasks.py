import logging
from datetime import datetime

from celery import shared_task
from django.conf import settings
from django.utils import timezone

from common.send_emails import send_email
from common.tasks import email_task
from portal.models import Conference
from ticketing.models import TicketingSettings

from .constants import (
    OPEN_ITEM_STATUSES,
    ItemOwner,
    ProposalDecision,
    SessionStatus,
    ZipStatus,
)
from .emails import (
    INVITATION_DECLINE_RECORDED_TEMPLATE,
    INVITATION_DECLINED_TEMPLATE,
    PROPOSAL_APPROVED_TEMPLATE,
    PROPOSAL_HANDED_OVER_TEMPLATE,
    PROPOSAL_REJECTED_TEMPLATE,
    PROPOSAL_RESUBMITTED_TEMPLATE,
    PROPOSAL_WITHDRAWAL_CONFIRMED_TEMPLATE,
    PROPOSAL_WITHDRAWN_BY_TEAM_TEMPLATE,
    SESSION_CANCELLED_TEMPLATE,
    SESSION_RESTORED_TEMPLATE,
    WITHDRAWAL_CONFIRMED_TEMPLATE,
    acceptance_email_recorded,
    invitation_decline_recorded,
    invitation_email_recorded,
    proposal_agreed_email_recorded,
    proposal_reply_recorded,
    schedule_update_recorded,
    send_acceptance_email,
    send_copresenter_suggestion_email,
    send_invitation_decline_recorded_email,
    send_invitation_declined_email,
    send_invitation_email,
    send_presenter_withdrew_notice,
    send_proposal_agreed_email,
    send_proposal_approved_email,
    send_proposal_handed_over_email,
    send_proposal_presenter_withdrew_notice,
    send_proposal_received_email,
    send_proposal_rejected_email,
    send_proposal_resubmitted_email,
    send_proposal_withdrawal_confirmation_email,
    send_proposal_withdrawn_by_team_email,
    send_schedule_update_email,
    send_session_cancelled_email,
    send_session_restored_email,
    send_upload_notice_email,
    send_withdrawal_confirmation_email,
    session_notice_recorded,
    upload_notice_recorded,
)
from .exports import build_zip, expire_zips, zip_url
from .lifecycle import latest_cancel_or_restore
from .media import expire_abandoned_uploads, uploading_presenter
from .models import (
    ActivityLog,
    ChecklistItem,
    Invitation,
    MediaAsset,
    MediaExport,
    Presenter,
    Proposal,
    Session,
    SpeakerSettings,
)
from .notices import send_checklist_change_notices
from .pretix import PretixError, reconcile, sync_order_by_code
from .probe import probe_asset
from .readiness import refresh_for_conference
from .reminders import send_checklist_digests
from .rules import reevaluate_all
from .thumbnails import make_thumbnail
from .transcription import fail_stale_jobs, transcribe

logger = logging.getLogger(__name__)


@email_task(bind=True)
def send_invitation_email_task(self, invitation_id):
    """Send the invitation email for ``invitation_id``.

    Logs when it starts, when it ends and why it failed, each with the task
    id that ``enqueue`` logged, so the worker's log can say what became of an
    invitation the presenter page calls sent. The address is never logged.
    Acknowledged late and retried (see ``common.tasks.email_task``), so a
    redelivered task first checks that this send is not already on record.
    """
    task_id = self.request.id
    invitation = (
        Invitation.objects.filter(pk=invitation_id)
        .select_related("presenter", "session", "conference", "named_by")
        .first()
    )
    if invitation is None:
        logger.warning(
            "Invitation email: invitation %s not found (task %s)",
            invitation_id,
            task_id,
        )
        return f"Invitation with id {invitation_id} not found"
    if invitation_email_recorded(invitation):
        logger.info(
            "Invitation email: invitation %s already has a successful record, "
            "not sending again (task %s)",
            invitation_id,
            task_id,
        )
        return f"Invitation email for {invitation_id} was already sent"
    logger.info(
        "Invitation email: sending invitation %s to presenter %s (task %s)",
        invitation_id,
        invitation.presenter_id,
        task_id,
    )
    try:
        record = send_invitation_email(invitation)
    except Exception:
        logger.exception(
            "Invitation email: invitation %s failed (task %s)", invitation_id, task_id
        )
        raise
    logger.info(
        "Invitation email: invitation %s sent, email record %s (task %s)",
        invitation_id,
        record.pk,
        task_id,
    )
    return f"Sent invitation email for {invitation_id}"


@email_task(bind=True)
def send_upload_notice_task(self, asset_id):
    """Tell the liaison, or the team, that a speaker's upload completed
    (design §13.2). Queued on commit by ``on_asset_ready``; an asset gone
    by the time this runs sends nothing, and so does one that turns out not
    to be a speaker's. Acknowledged late and retried like the other email
    tasks, so a redelivered task first checks that this notice is not
    already on record.

    ``email_task`` is meant for one email to one person, and the no-liaison
    fallback can address several staff accounts. It is still one message
    in one send: a retry happens only when that send raised, which is
    when nobody got it, so the decorator's re-mailing worry does not arise
    here the way it does for a digest that sends in a loop.
    """
    task_id = self.request.id
    asset = (
        MediaAsset.objects.filter(pk=asset_id)
        .select_related("session", "session__conference", "uploaded_by")
        .first()
    )
    if asset is None:
        logger.warning("Upload notice: asset %s not found (task %s)", asset_id, task_id)
        return f"Asset with id {asset_id} not found"
    presenter = uploading_presenter(asset)
    if presenter is None:
        return f"Asset {asset_id} is not a speaker's upload"
    if upload_notice_recorded(asset):
        logger.info(
            "Upload notice: asset %s already has a successful record, not "
            "sending again (task %s)",
            asset_id,
            task_id,
        )
        return f"Upload notice for asset {asset_id} was already sent"
    try:
        record = send_upload_notice_email(asset, presenter)
    except Exception:
        logger.exception("Upload notice: asset %s failed (task %s)", asset_id, task_id)
        raise
    if record is None:
        return f"Upload notice for asset {asset_id} had nobody to go to"
    return f"Sent upload notice for asset {asset_id}"


@email_task()
def send_schedule_update_task(presenter_id, rows, published_at):
    """One presenter's schedule-update email after a publish (§10.1).

    ``rows`` is ``[[session_id, change], ...]`` with change one of
    placed, moved, removed; the published times are read fresh here, so
    a redelivered task tells the truth as of sending.
    """
    presenter = (
        Presenter.objects.filter(pk=presenter_id)
        .select_related("conference", "user")
        .first()
    )
    if presenter is None:
        return f"Presenter {presenter_id} is gone"
    stamp = datetime.fromisoformat(published_at)
    if schedule_update_recorded(presenter, stamp):
        return f"Schedule update for presenter {presenter_id} was already sent"
    sessions = {
        session.pk: session
        for session in Session.objects.filter(
            pk__in=[session_id for session_id, _ in rows]
        ).select_related("published_slot", "published_slot__room")
    }
    changes = [
        (sessions[session_id], change)
        for session_id, change in rows
        if session_id in sessions
    ]
    if not changes:
        return f"Nothing left to tell presenter {presenter_id}"
    send_schedule_update_email(presenter, changes, stamp)
    return f"Sent schedule update to presenter {presenter_id}"


@email_task()
def send_acceptance_email_task(invitation_id, taking_proposals=False):
    """Send the email that follows accepting an invitation. For one to the
    conference in general, ``taking_proposals`` says whether to point them
    to the proposal form."""
    invitation = (
        Invitation.objects.filter(pk=invitation_id, accepted_at__isnull=False)
        .select_related("presenter", "presenter__user", "conference")
        .first()
    )
    if invitation is None or invitation.presenter.user is None:
        return f"Invitation {invitation_id} is not accepted"
    if acceptance_email_recorded(invitation):
        return f"Acceptance email for {invitation_id} was already sent"
    send_acceptance_email(invitation, taking_proposals)
    return f"Sent acceptance email for {invitation_id}"


def _declined_invitation(invitation_id):
    """The invitation, while it is still declined: one sent again since
    has a new link out, and the decline is no longer news."""
    return (
        Invitation.objects.filter(pk=invitation_id, declined_at__isnull=False)
        .select_related("presenter", "session", "conference", "named_by", "invited_by")
        .first()
    )


@email_task()
def send_invitation_declined_email_task(invitation_id):
    """Tell whoever made the invitation that it was declined."""
    invitation = _declined_invitation(invitation_id)
    if invitation is None:
        return f"Invitation {invitation_id} is not declined"
    if invitation_decline_recorded(invitation, INVITATION_DECLINED_TEMPLATE):
        return f"Decline notice for {invitation_id} was already sent"
    if send_invitation_declined_email(invitation) is None:
        return f"Nobody to tell that invitation {invitation_id} was declined"
    return f"Sent decline notice for {invitation_id}"


@email_task()
def send_invitation_decline_recorded_email_task(invitation_id):
    """Send the person who declined their record of it."""
    invitation = _declined_invitation(invitation_id)
    if invitation is None:
        return f"Invitation {invitation_id} is not declined"
    if invitation_decline_recorded(invitation, INVITATION_DECLINE_RECORDED_TEMPLATE):
        return f"Decline record for {invitation_id} was already sent"
    send_invitation_decline_recorded_email(invitation)
    return f"Sent decline record for {invitation_id}"


@shared_task
def send_copresenter_suggestion_task(presenter_id, session_id, name, email, note):
    """Email the organizers a presenter's co-presenter suggestion."""
    presenter = (
        Presenter.objects.filter(pk=presenter_id).select_related("liaison").first()
    )
    session = Session.objects.filter(pk=session_id).first()
    if presenter is None or session is None:
        return "Presenter or session not found"
    sent = send_copresenter_suggestion_email(presenter, session, name, email, note)
    return f"Sent co-presenter suggestion to {sent} organizer(s)"


@shared_task
def reevaluate_checklists_task():
    """Nightly safety net: re-run every auto-completion rule (design §9.3)
    and every readiness source (§9.3a).

    Readiness is refreshed when a gate flips and when a blocking item is
    finished, so this only catches what happens without either: a guide
    published, a slot booked, pretix configured.
    """
    changed = reevaluate_all()
    opened = refresh_for_conference()
    return (
        f"Re-evaluated checklists; {changed} item(s) changed, "
        f"{opened} item(s) changed readiness"
    )


@shared_task(
    autoretry_for=(PretixError,), retry_backoff=60, retry_jitter=True, max_retries=3
)
def sync_order_task(conference_id, code):
    """Webhook follow-up: re-fetch one order from pretix and record it.

    Retries with back-off when pretix is unavailable; the receiver already
    answered 202, so pretix is not waiting on this."""
    conference = Conference.objects.get(pk=conference_id)
    order = sync_order_by_code(conference, code)
    return f"{code}: {order.status}"


@shared_task(
    autoretry_for=(PretixError,), retry_backoff=60, retry_jitter=True, max_retries=3
)
def pretix_reconcile_task():
    """Nightly: refresh orders modified since the last run, per edition.

    Every edition is attempted; if any failed the error is re-raised at the
    end so Celery retries the task with back-off. Reconciliation is
    idempotent and ``pretix_last_synced_at`` advances only on success, so a
    retry redoes only the editions that failed."""
    results, failed = [], None
    for row in TicketingSettings.objects.select_related("conference"):
        if not row.has_api:
            continue
        try:
            seen = reconcile(row.conference)
        except PretixError as exc:
            logger.exception("Pretix reconciliation failed for %s", row.conference)
            results.append(f"{row.conference}: failed ({exc})")
            failed = exc
        else:
            results.append(f"{row.conference}: {seen} order(s)")
    if failed is not None:
        raise failed
    return "; ".join(results) or "No edition has pretix configured"


@shared_task
def send_checklist_digests_task():
    """Daily: reminder digests for every edition with the module on."""
    results = []
    for settings_row in SpeakerSettings.objects.filter(
        speaker_module_enabled=True
    ).select_related("conference"):
        sent = send_checklist_digests(settings_row.conference)
        note = f" ({sent.failed} failed)" if sent.failed else ""
        results.append(f"{settings_row.conference}: {sent} email(s){note}")
    return "; ".join(results) or "No edition has the speaker module enabled"


@shared_task
def send_checklist_change_notices_task():
    """Daily: tell people about checklist items added or changed since the
    last notice, per edition with the module on."""
    results = []
    for settings_row in SpeakerSettings.objects.filter(
        speaker_module_enabled=True
    ).select_related("conference"):
        sent = send_checklist_change_notices(settings_row.conference)
        note = f"{settings_row.conference}: {sent} email(s)"
        if sent.failed:
            note += f" ({sent.failed} failed)"
        results.append(note)
    return "; ".join(results) or "No edition has the speaker module enabled"


@shared_task
def send_proposal_received_email_task(proposal_id, told_otherwise=()):
    """Receipt to the proposer and a nudge to the organizers. See
    ``send_proposal_received_email`` for ``told_otherwise``."""
    proposal = _proposal(proposal_id)
    if proposal is None:
        return f"Proposal {proposal_id} not found"
    sent = send_proposal_received_email(proposal, told_otherwise)
    return f"Sent proposal receipt and notice to {sent} recipient(s)"


@email_task()
def send_proposal_approved_email_task(proposal_id, presenter_id=None):
    """To the proposer, or with ``presenter_id`` to a co-presenter the
    approval confirmed."""
    proposal = _proposal(proposal_id, decision=ProposalDecision.APPROVED)
    if proposal is None:
        return f"Proposal {proposal_id} is not approved"
    presenter = proposal.presenter
    if presenter_id is not None:
        link = (
            proposal.session.session_presenters.still_speaking()
            .filter(presenter_id=presenter_id)
            .select_related("presenter")
            .first()
        )
        if link is None:
            return f"Presenter {presenter_id} is not on proposal {proposal_id}"
        presenter = link.presenter
    if proposal_reply_recorded(proposal, PROPOSAL_APPROVED_TEMPLATE, presenter):
        return f"Approval email for proposal {proposal_id} was already sent"
    send_proposal_approved_email(proposal, presenter)
    return f"Sent proposal approval for {proposal_id}"


@email_task()
def send_proposal_agreed_email_task(invitation_id):
    """Send the note that follows saying yes to a proposal."""
    invitation = (
        Invitation.objects.filter(
            pk=invitation_id, accepted_at__isnull=False, session__isnull=False
        )
        .select_related(
            "presenter", "presenter__user", "conference", "session__proposal__presenter"
        )
        .first()
    )
    if invitation is None or invitation.presenter.user is None:
        return f"Invitation {invitation_id} is not accepted"
    if proposal_agreed_email_recorded(invitation):
        return f"Proposal note for {invitation_id} was already sent"
    send_proposal_agreed_email(invitation)
    return f"Sent proposal note for {invitation_id}"


@email_task()
def send_proposal_rejected_email_task(proposal_id, presenter_id=None):
    """To the proposer, or with ``presenter_id`` to a co-presenter who
    agreed to the proposal."""
    proposal = _proposal(proposal_id, decision=ProposalDecision.REJECTED)
    if proposal is None:
        return f"Proposal {proposal_id} is not rejected"
    presenter = proposal.presenter
    if presenter_id is not None:
        link = (
            proposal.session.session_presenters.said_yes()
            .filter(presenter_id=presenter_id)
            .select_related("presenter")
            .first()
        )
        if link is None:
            return f"Presenter {presenter_id} is not on proposal {proposal_id}"
        presenter = link.presenter
    if proposal_reply_recorded(proposal, PROPOSAL_REJECTED_TEMPLATE, presenter):
        return f"Rejection email for proposal {proposal_id} was already sent"
    send_proposal_rejected_email(proposal, presenter)
    return f"Sent proposal answer for {proposal_id}"


@shared_task
def send_proposal_presenter_withdrew_notice_task(proposal_id, presenter_id, entry_id):
    """Tell the team that a speaker came off a proposal."""
    proposal = _proposal(proposal_id)
    presenter = Presenter.objects.filter(pk=presenter_id).first()
    entry = ActivityLog.objects.filter(pk=entry_id).first()
    if proposal is None or presenter is None or entry is None:
        return f"Nothing to send for proposal {proposal_id}"
    # Who was left, and who took it over, when they withdrew: a notice
    # sent late says what happened then.
    left = entry.data.get("remaining_presenter_ids", [])
    by_id = Presenter.objects.in_bulk(left)
    sent = send_proposal_presenter_withdrew_notice(
        proposal,
        presenter,
        message=entry.message,
        withdrawn=entry.data.get("withdrawn", False),
        new_proposer=by_id.get(entry.data.get("new_proposer_id")),
        remaining=[by_id[pk] for pk in left if pk in by_id],
    )
    return f"Sent proposal withdrawal notice to {sent} recipient(s)"


def _proposal_notice(proposal_id, presenter_id, entry_id, template):
    """The proposal, the speaker and the activity entry an email about a
    withdrawal is for, or None when one is gone, the speaker has no
    address, or the email already went out."""
    proposal = _proposal(proposal_id)
    presenter = Presenter.objects.filter(pk=presenter_id).first()
    entry = ActivityLog.objects.filter(pk=entry_id).first()
    if proposal is None or presenter is None or entry is None:
        return None
    if not presenter.email or session_notice_recorded(
        template, entry, presenter, proposal.session
    ):
        return None
    return proposal, presenter, entry


@email_task()
def send_proposal_withdrawal_confirmation_email_task(
    proposal_id, presenter_id, entry_id
):
    """Tell the speaker who came off a proposal that we have it."""
    found = _proposal_notice(
        proposal_id, presenter_id, entry_id, PROPOSAL_WITHDRAWAL_CONFIRMED_TEMPLATE
    )
    if found is None:
        return f"Nothing to send for proposal {proposal_id}"
    proposal, presenter, entry = found
    left = entry.data.get("remaining_presenter_ids", [])
    by_id = Presenter.objects.in_bulk(left)
    send_proposal_withdrawal_confirmation_email(
        proposal,
        presenter,
        withdrawn=entry.data.get("withdrawn", False),
        remaining=[by_id[pk] for pk in left if pk in by_id],
    )
    return f"Sent withdrawal confirmation for proposal {proposal_id}"


@email_task()
def send_proposal_handed_over_email_task(proposal_id, presenter_id, entry_id):
    """Tell the speaker a proposal passed to that it is theirs now."""
    found = _proposal_notice(
        proposal_id, presenter_id, entry_id, PROPOSAL_HANDED_OVER_TEMPLATE
    )
    if found is None:
        return f"Nothing to send for proposal {proposal_id}"
    proposal, presenter, entry = found
    leaving = Presenter.objects.filter(pk=entry.data["presenter_id"]).first()
    if leaving is None:
        return f"Nothing to send for proposal {proposal_id}"
    send_proposal_handed_over_email(proposal, presenter, leaving)
    return f"Sent hand-over email for proposal {proposal_id}"


@email_task()
def send_proposal_resubmitted_email_task(proposal_id, presenter_id, entry_id):
    """Tell a speaker a proposal they are on was sent again."""
    found = _proposal_notice(
        proposal_id, presenter_id, entry_id, PROPOSAL_RESUBMITTED_TEMPLATE
    )
    if found is None:
        return f"Nothing to send for proposal {proposal_id}"
    proposal, presenter, entry = found
    sender = Presenter.objects.filter(pk=entry.data["presenter_id"]).first()
    if sender is None:
        return f"Nothing to send for proposal {proposal_id}"
    send_proposal_resubmitted_email(proposal, presenter, sender)
    return f"Sent resubmitted email for proposal {proposal_id}"


@email_task()
def send_proposal_withdrawn_by_team_email_task(
    proposal_id, presenter_id, by_presenter_id=None
):
    """Tell one speaker the proposal they were on was withdrawn: by the
    team, or by the proposer (``by_presenter_id``) when nobody left on it
    has an account to hold it with."""
    proposal = _proposal(proposal_id, decision=ProposalDecision.WITHDRAWN)
    if proposal is None:
        return f"Proposal {proposal_id} is not withdrawn"
    presenter = Presenter.objects.filter(pk=presenter_id).first()
    if presenter is None or not presenter.email:
        return f"Nobody to email about withdrawn proposal {proposal_id}"
    by = None
    if by_presenter_id is not None:
        by = Presenter.objects.filter(pk=by_presenter_id).first()
        if by is None:
            return f"Whoever withdrew proposal {proposal_id} is gone"
    if proposal_reply_recorded(
        proposal, PROPOSAL_WITHDRAWN_BY_TEAM_TEMPLATE, presenter
    ):
        return f"Withdrawal email for proposal {proposal_id} was already sent"
    send_proposal_withdrawn_by_team_email(proposal, presenter, by=by)
    return f"Sent withdrawal email for proposal {proposal_id}"


def _proposal(proposal_id, decision=None):
    proposals = Proposal.objects.filter(pk=proposal_id).select_related(
        "presenter", "session", "session__kind", "conference"
    )
    if decision is not None:
        proposals = proposals.filter(decision=decision)
    return proposals.first()


def _session_notice(session_id, presenter_id, entry_id):
    """The session, the speaker and the activity entry an email is about,
    or None when any of them is gone."""
    session = Session.objects.filter(pk=session_id).select_related("conference").first()
    presenter = Presenter.objects.filter(pk=presenter_id).first()
    entry = ActivityLog.objects.filter(pk=entry_id).first()
    if session is None or presenter is None or entry is None:
        return None
    return session, presenter, entry


def _superseded(session, entry):
    """Whether the session was cancelled or restored again after ``entry``.

    A task that runs late must not send for an action that is no longer
    the latest: its email would carry the old note, and its record would
    then pass for the newer action's, whose own task would skip.
    """
    latest = latest_cancel_or_restore(session)
    return latest is not None and latest.pk != entry.pk


@email_task()
def send_session_cancelled_email_task(session_id, presenter_id, entry_id):
    """Tell one speaker their session was cancelled."""
    found = _session_notice(session_id, presenter_id, entry_id)
    if found is None:
        return f"Nothing to send for session {session_id}"
    session, presenter, entry = found
    if session.status != SessionStatus.CANCELLED:
        return f"Session {session_id} is no longer cancelled"
    if _superseded(session, entry):
        return f"Session {session_id} was cancelled again since"
    if session_notice_recorded(SESSION_CANCELLED_TEMPLATE, entry, presenter, session):
        return f"Cancellation email for session {session_id} was already sent"
    send_session_cancelled_email(session, presenter, note=entry.data.get("note", ""))
    return f"Sent cancellation email for session {session_id}"


@email_task()
def send_withdrawal_confirmation_email_task(session_id, presenter_id, entry_id):
    """Tell the speaker who withdrew that we have it."""
    found = _session_notice(session_id, presenter_id, entry_id)
    if found is None:
        return f"Nothing to send for session {session_id}"
    session, presenter, entry = found
    if session_notice_recorded(
        WITHDRAWAL_CONFIRMED_TEMPLATE, entry, presenter, session
    ):
        return f"Withdrawal confirmation for session {session_id} was already sent"
    send_withdrawal_confirmation_email(
        session, presenter, cancelled=entry.data.get("cancelled", False)
    )
    return f"Sent withdrawal confirmation for session {session_id}"


@shared_task
def send_presenter_withdrew_notice_task(session_id, presenter_id, entry_id):
    """Tell the team and the speaker's liaison that a speaker withdrew."""
    found = _session_notice(session_id, presenter_id, entry_id)
    if found is None:
        return f"Nothing to send for session {session_id}"
    session, presenter, entry = found
    # Who was left when they withdrew, not who is left now: a notice sent
    # late must not name someone who has since withdrawn or been removed.
    left = entry.data.get("remaining_presenter_ids", [])
    by_id = Presenter.objects.in_bulk(left)
    remaining = [by_id[pk] for pk in left if pk in by_id]
    sent = send_presenter_withdrew_notice(
        session,
        presenter,
        message=entry.message,
        cancelled=entry.data.get("cancelled", False),
        remaining=remaining,
    )
    return f"Sent withdrawal notice to {sent} recipient(s)"


@email_task()
def send_session_restored_email_task(session_id, presenter_id, entry_id):
    """Tell one speaker their cancelled session is back on."""
    found = _session_notice(session_id, presenter_id, entry_id)
    if found is None:
        return f"Nothing to send for session {session_id}"
    session, presenter, entry = found
    if session.status == SessionStatus.CANCELLED:
        return f"Session {session_id} was cancelled again"
    if _superseded(session, entry):
        return f"Session {session_id} was restored again since"
    if session_notice_recorded(SESSION_RESTORED_TEMPLATE, entry, presenter, session):
        return f"Restore email for session {session_id} was already sent"
    # Theirs among the items the restore reopened, and still to do: a rule
    # may have ticked one again on the way back.
    reopened = ChecklistItem.objects.filter(
        pk__in=entry.data.get("reopened_item_ids", []),
        presenter=presenter,
        owner=ItemOwner.SPEAKER,
        status__in=list(OPEN_ITEM_STATUSES),
    ).count()
    send_session_restored_email(
        session,
        presenter,
        time_removed=entry.data.get("published_time_removed", False),
        reopened=reopened,
    )
    return f"Sent restore email for session {session_id}"


@shared_task
def expire_abandoned_uploads_task():
    """Abort multipart uploads nobody finished (design §8.8).

    Scheduled through django-celery-beat (the "Expire abandoned uploads"
    periodic task seeded by migration 0012); the bucket's lifecycle rule is
    the backstop.
    """
    count = expire_abandoned_uploads()
    return f"Expired {count} abandoned upload(s)"


@shared_task(time_limit=2 * 3600)
def build_export_zip_task(export_id):
    """Build an export's zip in the bucket and tell the person who asked
    (design §8.8, bulk download). On the media queue: a zip of a few
    hundred megabytes takes minutes. A failure is written on the export,
    where the page shows it, and logged."""
    export = (
        MediaExport.objects.select_related("conference", "created_by")
        .filter(pk=export_id)
        .first()
    )
    if export is None or export.created_by is None:
        return "No such export"
    export.zip_status = ZipStatus.RUNNING
    export.save(update_fields=["zip_status", "modified_date"])
    try:
        export.zip_key = build_zip(export, export.created_by)
    except Exception as exc:
        # Anything, an object gone from the bucket included: a zip left
        # RUNNING could never be asked for again, so every failure is
        # written on the row, where the page shows it and offers a retry.
        export.zip_status = ZipStatus.FAILED
        export.zip_error = str(exc)[:500] or exc.__class__.__name__
        export.save(update_fields=["zip_status", "zip_error", "modified_date"])
        logger.exception("Export %s zip failed", export.pk)
        return f"Export {export_id} zip failed: {exc}"
    export.zip_status = ZipStatus.DONE
    export.zip_built_at = timezone.now()
    export.zip_error = ""
    export.save(
        update_fields=[
            "zip_key",
            "zip_status",
            "zip_built_at",
            "zip_error",
            "modified_date",
        ]
    )
    link = zip_url(export)
    if export.created_by.email:
        send_email(
            f"{settings.ACCOUNT_EMAIL_SUBJECT_PREFIX}Your {export.conference.name} "
            "file export is ready",
            [export.created_by.email],
            markdown_template="emails/speakers/export_ready.md",
            context={
                "export": export,
                "link": link,
                "expires_at": export.expires_at,
                "conference": export.conference,
                "user": export.created_by,
            },
            conference=export.conference,
            user=export.created_by,
            secrets=[link],
        )
    return f"Export {export_id} zip ready"


@shared_task(acks_late=True, time_limit=2 * 3600)
def transcribe_asset_task(job_id):
    """Run one transcription job (design §8.8) on the media queue.
    ``acks_late`` so a job a killed worker was running is delivered again,
    where the row, already RUNNING, marks itself FAILED rather than
    running twice."""
    return transcribe(job_id)


@shared_task
def expire_export_zips_task():
    """Nightly: drop the zips of exports whose links have expired (design
    §8.8, bulk download). The zip was bounded per export by
    SPEAKER_MEDIA_ZIP_MAX_BYTES; this bounds it in aggregate, since nothing
    else ever deletes one. Seeded by migration 0015."""
    count = expire_zips()
    return f"Dropped {count} expired export zip(s)"


@shared_task
def fail_stale_transcription_jobs_task():
    """Nightly: jobs nobody picked up say so on the page."""
    count = fail_stale_jobs()
    return f"Failed {count} stale transcription job(s)"


@shared_task(time_limit=600)
def make_thumbnail_task(asset_id):
    """A small image for a file that just landed (design §8.8, task 5.8),
    on the media queue beside the probe."""
    asset = MediaAsset.objects.filter(pk=asset_id).first()
    if asset is None:
        return "No such asset"
    key = make_thumbnail(asset)
    if key is None:
        return f"No thumbnail for asset {asset_id}: {asset.thumbnail_error}"
    return f"Thumbnail for asset {asset_id} at {key}"


# How many times a video is probed before its failure stands, and the
# wait before each try again: two minutes, then four.
PROBE_ATTEMPTS = 3
PROBE_RETRY_SECONDS = 120


@shared_task
def probe_asset_task(asset_id, attempt=1):
    """Measure a video that just landed (design §8.8, task 5.3).

    Routed to the ``media`` queue (settings ``CELERY_TASK_ROUTES``), served
    by the ``worker-media`` process, so a probe over a slow link never
    holds up an email. Saving the duration re-runs the length rule.

    A probe that fails is queued again, ``PROBE_ATTEMPTS`` tries in all a
    few minutes apart, before the failure stands on the asset: a dropped
    connection to the bucket should not hold a checklist item until
    someone uploads the file again. ``manage.py probe_media`` re-queues
    the ones that stood.
    """
    asset = MediaAsset.objects.filter(pk=asset_id).first()
    if asset is None:
        return "No such asset"
    duration = probe_asset(asset)
    if duration is None:
        message = f"Probe failed for asset {asset_id}: {asset.probe_error}"
        if attempt < PROBE_ATTEMPTS:
            probe_asset_task.apply_async(
                args=(asset_id, attempt + 1),
                countdown=PROBE_RETRY_SECONDS * attempt,
            )
            return f"{message}; try {attempt + 1} of {PROBE_ATTEMPTS} queued"
        return message
    return f"Asset {asset_id} runs {duration} s"
