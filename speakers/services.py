"""Invitation lifecycle: send, resolve a link, accept, decline (design §8.4).

Views and admin actions call these; they never touch the email or the
account machinery directly.
"""

import logging
import re

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.core import signing
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from common.tasks import enqueue
from portal_account.handles import adopt_role_handles

from .checklists import instantiate_presenter_checklist, set_item_status
from .constants import (
    MAX_PENDING_PROPOSALS,
    OPEN_ITEM_STATUSES,
    ChecklistScope,
    ItemStatus,
    ProposalDecision,
    SessionStatus,
)
from .editions import program_editions
from .emails import INVITATION_SALT
from .lifecycle import confirm_session_if_ready, latest_cancellation
from .models import (
    ActivityLog,
    ChecklistItem,
    Invitation,
    InvitationStatus,
    Presenter,
    Proposal,
    PublishedSlot,
    ScheduleSlot,
    Session,
    SessionPresenter,
    SessionType,
    SpeakerSettings,
    TransitionError,
)
from .rules import evaluate_items
from .signals import invitation_accepted
from .tasks import (
    send_acceptance_email_task,
    send_added_to_session_email_task,
    send_invitation_email_task,
    send_presenter_withdrew_notice_task,
    send_proposal_agreed_email_task,
    send_proposal_approved_email_task,
    send_proposal_received_email_task,
    send_proposal_rejected_email_task,
    send_session_cancelled_email_task,
    send_session_restored_email_task,
    send_withdrawal_confirmation_email_task,
)

logger = logging.getLogger(__name__)


class InvitationError(Exception):
    """A link that cannot be used; ``reason`` names why for the template."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def send_invitation(invitation, actor=None):
    """Issue a fresh token, queue the email, and log it.

    Marks the session INVITED when it was still a draft. An accepted
    invitation is never resent: the presenter is already confirmed.
    """
    if invitation.status == InvitationStatus.ACCEPTED:
        raise ValueError("This invitation has already been accepted.")
    with transaction.atomic():
        invitation.issue_token()
        invitation.save()
        session = invitation.session
        if session is not None and session.status == SessionStatus.DRAFT:
            session.mark_invited()
        ActivityLog.record(
            invitation.conference,
            "invitation.sent",
            target=invitation,
            actor=actor,
            message=f"Invitation sent to {invitation.sent_to}",
            presenter_id=invitation.presenter_id,
            session_id=invitation.session_id,
        )
        logger.info(
            "Invitation %s for presenter %s marked sent by %s; email queued on commit",
            invitation.pk,
            invitation.presenter_id,
            getattr(actor, "pk", None),
        )
        # Only once the token is durably stored, so the email never carries
        # a link the database rolled back.
        transaction.on_commit(
            lambda: enqueue(send_invitation_email_task, invitation.pk)
        )


def invitation_edition(signed):
    """The edition a URL token's invitation belongs to, when that is the
    active edition or one being planned after it; else None. Says nothing
    about whether the invitation can still be used: ``resolve_invitation``
    does."""
    try:
        payload = signing.loads(
            signed, salt=INVITATION_SALT, max_age=Invitation.TOKEN_MAX_AGE
        )
    except signing.BadSignature:
        return None
    conference_id = (
        Invitation.objects.filter(pk=payload["i"])
        .values_list("conference", flat=True)
        .first()
    )
    return next((one for one in program_editions() if one.pk == conference_id), None)


def resolve_invitation(signed, conference):
    """Turn a URL token into a usable Invitation or raise InvitationError."""
    try:
        payload = signing.loads(
            signed, salt=INVITATION_SALT, max_age=Invitation.TOKEN_MAX_AGE
        )
    except signing.SignatureExpired as exc:
        raise InvitationError("expired") from exc
    except signing.BadSignature as exc:
        raise InvitationError("invalid") from exc
    invitation = (
        Invitation.objects.filter(pk=payload["i"], conference=conference)
        .select_related("presenter", "session", "conference")
        .first()
    )
    if invitation is None:
        raise InvitationError("invalid")
    if invitation.token != payload["t"]:
        # A newer link was sent since this one.
        raise InvitationError("superseded")
    status = invitation.status
    if status not in (InvitationStatus.SENT, InvitationStatus.OPENED):
        raise InvitationError(status.lower())
    _refuse_cancelled_session(invitation)
    return invitation


def _refuse_cancelled_session(invitation):
    """An invitation to a cancelled session cannot be answered.

    It stays open, so the link works again if the session is restored;
    until then, accepting would confirm someone on a session that is off.
    """
    session = invitation.session
    if session is not None and session.status == SessionStatus.CANCELLED:
        raise InvitationError("session_cancelled")


def _unique_username(base):
    User = get_user_model()
    local_part = base.split("@")[0].lower()
    base = re.sub(r"[^a-z0-9._-]+", ".", local_part).strip(".")[:140] or "speaker"
    candidate = base
    counter = 2
    while User.objects.filter(username=candidate).exists():
        candidate = f"{base}{counter}"
        counter += 1
    return candidate


def link_presenter_user(presenter, email=None):
    """Attach the account for ``email`` (the address the invitation went
    to), creating one if needed.

    The token proves control of that address, so only an *active* account
    that has already *verified* it may be linked. An unverified claim on another
    account (someone signed up with the address but never confirmed it) is
    dropped, exactly as allauth's own confirmation does under
    ``ACCOUNT_UNIQUE_EMAIL``; linking to it would hand that account, and its
    password, a verified address it never proved. A user whose ``User.email``
    merely matches is not enough either.
    """
    if presenter.user is not None:
        return presenter.user
    email = (email or presenter.email).strip().lower()
    User = get_user_model()
    verified = (
        EmailAddress.objects.filter(
            email__iexact=email, verified=True, user__is_active=True
        )
        .select_related("user")
        .first()
    )
    if verified is not None:
        user = verified.user
    else:
        # Unverified claims, and a verified one on a deactivated account (it
        # cannot sign in, and allauth allows one verified row per address),
        # are dropped so a fresh account can hold the address.
        EmailAddress.objects.filter(email__iexact=email).filter(
            Q(verified=False) | Q(user__is_active=False)
        ).delete()
        first, _, last = presenter.display_name.partition(" ")
        user = User.objects.create_user(
            username=_unique_username(email),
            email=email,
            first_name=first[:150],
            last_name=last[:150],
        )
        user.set_unusable_password()
        user.save(update_fields=["password"])
    address, _ = EmailAddress.objects.get_or_create(
        user=user, email__iexact=email, defaults={"email": email, "primary": True}
    )
    if not address.verified:
        address.verified = True
        address.save(update_fields=["verified"])
    presenter.user = user
    presenter.save(update_fields=["user", "modified_date"])
    # Handles the organizer typed on the row fill the blanks of the
    # person's record, which then rules the row (a volunteer who is
    # invited to speak is not asked for their Discord username again).
    adopt_role_handles(user)
    return user


def accept_invitation(invitation):
    """Link the account, confirm the presenter, advance the session, signal.

    Returns the user to log in. An invitation with no session (a general
    conference invitation) confirms every session the presenter is on,
    except a cancelled one. An invitation to a cancelled session raises
    InvitationError.

    A session that is still a proposal is not confirmed on: saying yes to
    it agrees to the proposal (``SessionPresenter.agreed_at``) and nothing
    more. No checklist and no welcome, because nobody is on the program
    until the team approves it; ``approve_proposal`` confirms those who
    agreed, as it does the proposer.
    """
    presenter = invitation.presenter
    # All or nothing: a receiver of ``invitation_accepted`` that fails must
    # not leave the account linked and the session half confirmed.
    with transaction.atomic():
        _lock_sessions_to_confirm(invitation)
        _refuse_cancelled_session(invitation)
        user = link_presenter_user(presenter, email=invitation.sent_to)
        now = timezone.now()
        # A general acceptance does not reach a cancelled session: nobody
        # is confirmed, or handed a checklist, on a session that is off.
        # ``restore_session`` picks them up if it comes back.
        links = (
            presenter.session_presenters.select_related("session")
            .filter(confirmed_at__isnull=True)
            .exclude(session__status=SessionStatus.CANCELLED)
        )
        if invitation.session_id is not None:
            links = links.filter(session=invitation.session)
        confirmed_links = []
        for link in links:
            if link.session.is_a_proposal:
                if link.agreed_at is None:
                    link.agree(when=now)
                continue
            link.confirm(when=now)
            confirmed_links.append(link)
        # Yes to a proposal and to nothing else: they are not a speaker yet.
        only_agreed = (
            invitation.session_id is not None and invitation.session.is_a_proposal
        )
        invitation.accepted_at = now
        invitation.save(update_fields=["accepted_at", "modified_date"])
        ActivityLog.record(
            invitation.conference,
            "invitation.accepted",
            target=invitation,
            actor=user,
            presenter_id=presenter.pk,
            session_id=invitation.session_id,
        )
        if only_agreed:
            # On commit, as below.
            transaction.on_commit(
                lambda: enqueue(send_proposal_agreed_email_task, invitation.pk)
            )
            return user
        # Checklists first (the receiver creates them), then the confirm
        # attempt, so required items created here already gate the session.
        invitation_accepted.send(
            sender=Invitation,
            invitation=invitation,
            presenter=presenter,
            user=user,
            session_presenters=confirmed_links,
        )
        for link in confirmed_links:
            confirm_session_if_ready(link.session)
        # On commit, not here: enqueue() publishes straight away, so a
        # worker could read the invitation before this transaction commits,
        # and a rollback would leave the welcome email already sent.
        transaction.on_commit(
            lambda: enqueue(send_acceptance_email_task, invitation.pk)
        )
    return user


def _lock_sessions_to_confirm(invitation):
    """Hold the rows of the sessions this acceptance may confirm someone
    on, and read the invitation's own session again under the lock.

    The invitation was loaded before the transaction. A cancellation
    landing in between would otherwise go unseen: the invitee confirmed,
    with an open checklist, on a session that is off, never told and with
    items the cancellation did not skip. ``cancel_session`` takes the same
    lock, so one of the two waits for the other.
    """
    if invitation.session_id is not None:
        session_ids = [invitation.session_id]
    else:
        session_ids = invitation.presenter.session_presenters.filter(
            confirmed_at__isnull=True
        ).values_list("session_id", flat=True)
    # In one order, so two acceptances never wait on each other.
    locked = {
        session.pk: session
        for session in Session.objects.select_for_update()
        .filter(pk__in=list(session_ids))
        .order_by("pk")
    }
    if invitation.session_id is not None:
        invitation.session = locked[invitation.session_id]


def decline_invitation(invitation):
    invitation.declined_at = timezone.now()
    invitation.save(update_fields=["declined_at", "modified_date"])
    ActivityLog.record(
        invitation.conference,
        "invitation.declined",
        target=invitation,
        presenter_id=invitation.presenter_id,
        session_id=invitation.session_id,
    )


def cancel_invitation(invitation, actor=None):
    """Withdraw an open invitation so its link stops working."""
    invitation.cancelled_at = timezone.now()
    invitation.save(update_fields=["cancelled_at", "modified_date"])
    ActivityLog.record(
        invitation.conference,
        "invitation.cancelled",
        target=invitation,
        actor=actor,
        presenter_id=invitation.presenter_id,
        session_id=invitation.session_id,
    )


def has_accepted_generally(presenter):
    """Whether the presenter accepted an invitation to the conference in
    general (no session), which covers sessions they are added to later."""
    return presenter.invitations.filter(
        session__isnull=True, accepted_at__isnull=False
    ).exists()


def presenter_added_to_session(link, actor=None):
    """After a SessionPresenter row is created by an organizer.

    A presenter who already accepted a general invitation is confirmed on
    the new session straight away, gets that session's checklist and an
    email saying so, and the session's confirmation is re-tried. Returns
    whether that happened. Not on a cancelled session: that waits for the
    session to be restored, which calls this again. Nor on a session that
    is still a proposal: saying yes to the conference is not saying yes to
    someone's proposal, so that one is theirs to accept by invitation.
    """
    if link.session.status == SessionStatus.CANCELLED or link.session.is_a_proposal:
        return False
    if link.is_confirmed or not has_accepted_generally(link.presenter):
        return False
    # All or nothing, as accept_invitation is: a receiver that fails must not
    # leave the link confirmed with half a checklist behind it.
    with transaction.atomic():
        _confirm_from_general_acceptance(link, actor)
    confirm_session_if_ready(link.session)
    return True


def _confirm_from_general_acceptance(link, actor):
    link.confirm()
    ActivityLog.record(
        link.conference,
        "session.presenter_confirmed",
        target=link.session,
        actor=actor,
        message="Confirmed from their accepted general invitation",
        presenter_id=link.presenter_id,
    )
    invitation_accepted.send(
        sender=Invitation,
        invitation=link.presenter.invitations.filter(
            session__isnull=True, accepted_at__isnull=False
        ).latest("accepted_at"),
        presenter=link.presenter,
        user=link.presenter.user,
        session_presenters=[link],
        # The clock for this session starts now, not when they accepted the
        # general invitation: anchoring to an acceptance months ago would
        # hand them a checklist born overdue and fire every reminder
        # threshold on the first digest.
        accepted_at=link.confirmed_at,
    )
    # Only once the confirmation is durably stored: a worker on another
    # connection would otherwise look for a row this transaction has not
    # committed and log the email as a legitimate skip.
    transaction.on_commit(lambda: enqueue(send_added_to_session_email_task, link.pk))


def change_presenter_role(link, role, *, is_required=None, actor=None):
    """Change a presenter's role on a session and move their checklist with it.

    Open items that came from the old role's template are dropped, blocked
    ones included: the note on a blocked item is about work this presenter
    is no longer down for. Anything done or skipped stays, so the record of
    what they did survives the change, and the new role's template is
    instantiated (for a confirmed presenter) with its rules run once.
    Returns ``(removed, created)`` counts.
    """
    # Compare with what is stored: a bound ModelForm has usually already put
    # the new role on the instance before this is called.
    stored = (
        SessionPresenter.objects.filter(pk=link.pk)
        .values_list("role_id", "role__name")
        .first()
    )
    old_role_id, old_role_name = stored or (None, "")
    with transaction.atomic():
        return _swap_role(link, role, old_role_id, old_role_name, is_required, actor)


def _swap_role(link, role, old_role_id, old_role_name, is_required, actor):
    link.role = role
    if is_required is not None:
        link.is_required = is_required
    link.save()
    removed = created = 0
    if old_role_id != role.pk:
        from_old_role = ChecklistItem.objects.filter(
            presenter=link.presenter,
            status__in=list(OPEN_ITEM_STATUSES),
            template_item__template__scope=ChecklistScope.PRESENTER,
            template_item__template__role_id=old_role_id,
        )
        removed, _ = from_old_role.filter(session=link.session).delete()
        # A once-per-presenter line of the old role (its guide, say) hangs
        # off no session, so it only goes when they have stopped holding
        # that role anywhere in the edition.
        still_holds = (
            link.presenter.session_presenters.filter(role_id=old_role_id)
            .exclude(pk=link.pk)
            .exists()
        )
        if not still_holds:
            dropped, _ = from_old_role.filter(
                session__isnull=True, template_item__once_per_presenter=True
            ).delete()
            removed += dropped
        if link.is_confirmed:
            new_items = instantiate_presenter_checklist(link)
            evaluate_items(new_items)
            created = len(new_items)
        ActivityLog.record(
            link.conference,
            "session.presenter_role_changed",
            target=link.session,
            actor=actor,
            message=(
                f"{link.presenter.display_name}: " f"{old_role_name} is now {role.name}"
            ),
            presenter_id=link.presenter_id,
            removed_items=removed,
            created_items=created,
        )
    return removed, created


def _skip_open_items(items, actor):
    """Skip the open ones of ``items``; returns their ids, in order.

    The ids go on the activity entry of whatever closed them, so the same
    items, and only those, can be opened again later.
    """
    skipped = []
    for item in (
        items.filter(status__in=list(OPEN_ITEM_STATUSES))
        .select_related("session", "presenter", "conference")
        .order_by("id")
    ):
        # Not a person's tick: an item still waiting to open, or one that
        # completes itself, is closed all the same.
        set_item_status(item, ItemStatus.SKIPPED, actor=actor, manual=False)
        skipped.append(item.pk)
    return skipped


def remove_presenter(link, actor=None):
    """Take one presenter off a session. Returns the ids of the items skipped.

    Their link must stop working: an open invitation to a session they are
    no longer on would still accept. Their open checklist items for this
    session are skipped, so the reminders stop chasing them for it; what
    they did stays done, and their items for other sessions are untouched.
    The ids go on the entry, with the ones that were blocked, so the items
    open again if the presenter is put back and confirmed
    (``checklists.reopen_removed_items``).
    """
    session, presenter = link.session, link.presenter
    with transaction.atomic():
        link.delete()
        for invitation in Invitation.objects.filter(
            presenter=presenter, session=session
        ):
            if invitation.is_open:
                cancel_invitation(invitation, actor=actor)
        if session.status == SessionStatus.INVITED and not any(
            i.is_open for i in Invitation.objects.filter(session=session)
        ):
            session.back_to_draft()
        items = ChecklistItem.objects.filter(session=session, presenter=presenter)
        blocked = list(
            items.filter(status=ItemStatus.BLOCKED)
            .order_by("id")
            .values_list("pk", flat=True)
        )
        skipped = _skip_open_items(items, actor)
        closed, was_blocked = _closed_by_cancellation(session, items)
        ActivityLog.record(
            session.conference,
            "session.presenter_removed",
            target=session,
            actor=actor,
            presenter_id=presenter.pk,
            skipped_item_ids=sorted({*skipped, *closed}),
            blocked_item_ids=sorted({*blocked, *was_blocked}),
        )
    return skipped


def _closed_by_cancellation(session, items):
    """Of ``items``, the ones the session's cancellation closed and that are
    still skipped, and those of them that were blocked: two lists of ids.

    Someone taken off a cancelled session has no open item left to skip,
    so their removal would record none, and a restore leaves a removed
    presenter's items closed. Listing these on the removal is what lets
    them open again if the presenter is put back after the restore.
    """
    if session.status != SessionStatus.CANCELLED:
        return [], []
    cancelled = latest_cancellation(session)
    recorded = cancelled.data if cancelled else {}
    closed = list(
        items.filter(
            pk__in=recorded.get("skipped_item_ids", []), status=ItemStatus.SKIPPED
        )
        .order_by("id")
        .values_list("pk", flat=True)
    )
    was_blocked = [pk for pk in recorded.get("blocked_item_ids", []) if pk in closed]
    return closed, was_blocked


# ---- Cancelling a session, and bringing it back ------------------------------


class SessionError(ValueError):
    """A session that may not be cancelled or restored as it stands."""


def cancel_refusal(session):
    """Why this session cannot be cancelled, or an empty string when it can."""
    if session.status == SessionStatus.CANCELLED:
        return "This session is already cancelled."
    if session.is_a_proposal:
        return "This is still a proposal: answer it instead of cancelling it."
    return ""


def session_speakers(session):
    """Who is told when the session is cancelled or restored: the presenters
    who said yes. Someone added or invited who has not answered was never
    told it was happening, and someone who withdrew from it has already
    left: they got their own email then."""
    return [
        link.presenter
        for link in session.session_presenters.still_speaking().select_related(
            "presenter"
        )
    ]


def _lock_session(session):
    """Hold the session's row until the transaction ends, and read its
    status again under the lock.

    The caller loaded the session before the transaction, so two requests
    for the same one (a double click) would both pass a check made on what
    they loaded. The second now waits here for the first, then sees what
    the first one did.
    """
    session.refresh_from_db(
        fields=["status", "is_public"],
        from_queryset=Session.objects.select_for_update(),
    )


def cancel_session(session, actor=None, reason="", note="", notify=True):
    """Take a session off the program. Returns the activity entry.

    It leaves the public pages, the embed and the feeds at once, its open
    checklist items are skipped so nobody is chased for them, and each of
    its speakers gets an email, with ``note`` when the organizer wrote one.
    ``reason`` is for the activity log, which only organizers read. The ids
    of the skipped items go on the entry, so a restore reopens exactly
    those, and the ids of the ones that were blocked, so they come back
    blocked. The slot stays as a record and frees its time for others.
    """
    with transaction.atomic():
        _lock_session(session)
        refusal = cancel_refusal(session)
        if refusal:
            raise SessionError(refusal)
        previous_status, was_public = session.status, session.is_public
        session.cancel()
        items = ChecklistItem.objects.filter(session=session)
        blocked = list(
            items.filter(status=ItemStatus.BLOCKED)
            .order_by("id")
            .values_list("pk", flat=True)
        )
        skipped = _skip_open_items(items, actor)
        told = [presenter.pk for presenter in session_speakers(session)]
        entry = ActivityLog.record(
            session.conference,
            "session.cancelled",
            target=session,
            actor=actor,
            message=reason,
            skipped_item_ids=skipped,
            blocked_item_ids=blocked,
            previous_status=previous_status,
            was_public=was_public,
            note=note,
            emailed=len(told) if notify else 0,
        )
        if notify:
            _queue_session_emails(
                send_session_cancelled_email_task, session, told, entry
            )
    return entry


def restore_session(session, actor=None, notify=True):
    """Bring a cancelled session back. Returns the activity entry.

    It comes back as a draft and is confirmed again when nothing blocks
    that, the same check an acceptance runs. The items the cancellation
    skipped are reopened if they are still skipped, blocked again if they
    were; those of a presenter taken off the session since stay closed.
    Its slot is kept when the time is still free, and dropped
    otherwise (``slot_dropped`` on the entry). Without a slot, dropped now
    or removed while it was off, the time the speakers were shown goes too
    (``published_time_removed``). It is not public again until someone publishes
    it, except a program item (a break, the opening), which is public
    wherever the published schedule carries it. Its speakers get an email,
    if the cancellation sent them one.

    A presenter whose acceptance of the event in general skipped the
    session while it was off is confirmed on it now
    (``confirmed_presenter_ids`` on the entry). They get the
    added-to-session email instead, also with ``notify`` off: that one
    belongs to their confirmation, not to the restore.
    """
    with transaction.atomic():
        _lock_session(session)
        if session.status != SessionStatus.CANCELLED:
            raise SessionError("Only a cancelled session can be restored.")
        cancelled = latest_cancellation(session)
        recorded = cancelled.data if cancelled else {}
        skipped = recorded.get("skipped_item_ids", [])
        blocked = set(recorded.get("blocked_item_ids", []))
        session.restore()
        reopened = list(
            ChecklistItem.objects.filter(
                session=session, pk__in=skipped, status=ItemStatus.SKIPPED
            )
            # Someone taken off the session while it was cancelled has
            # nothing to do for it: their items stay closed.
            .filter(
                Q(presenter__isnull=True)
                | Q(presenter__in=session.session_presenters.values("presenter"))
            ).order_by("id")
        )
        for item in reopened:
            status = ItemStatus.BLOCKED if item.pk in blocked else ItemStatus.TODO
            set_item_status(item, status, actor=actor, manual=False)
        # An item that completes itself is ticked again where its rule
        # holds: the reopened ones, and any other left open on it (one
        # added while it was off, when no rule ran). Before the
        # confirmation, which a required one of them would block.
        automatic = (
            ChecklistItem.objects.filter(session=session)
            .exclude(auto_complete_rule="")
            .select_related("presenter", "session", "conference")
        )
        evaluate_items(automatic.filter(status__in=list(OPEN_ITEM_STATUSES)))
        # Before the next step confirms anyone: only those who were on it
        # when it was cancelled are told it is back. And only when the
        # cancellation was announced: "back on" means nothing to someone
        # never told it was off (cancelled quietly, or by hand in the admin).
        announced = bool(recorded.get("emailed"))
        told = [presenter.pk for presenter in session_speakers(session) if announced]
        confirmed = _confirm_general_acceptances(session, actor)
        _confirm_restored(session, actor)
        slot_dropped, time_removed = _settle_restored_slot(session)
        # The rules did not run while it was off, so an item one of them
        # had ticked may no longer be true (a publish took its time off the
        # schedule). Read now, after the confirmation: it came back as far
        # as it was, and the item says what is left to do.
        evaluate_items(automatic.filter(status=ItemStatus.DONE))
        entry = ActivityLog.record(
            session.conference,
            "session.restored",
            target=session,
            actor=actor,
            reopened_item_ids=[item.pk for item in reopened],
            confirmed_presenter_ids=confirmed,
            slot_dropped=slot_dropped,
            published_time_removed=time_removed,
            emailed=len(told) if notify else 0,
        )
        if notify:
            _queue_session_emails(
                send_session_restored_email_task, session, told, entry
            )
    return entry


def _confirm_general_acceptances(session, actor):
    """Confirm whoever accepted the event in general while the session was
    cancelled, or was added to it then: the acceptance skipped the session
    while it was off. They get its checklist and the added-to-session
    email, as they would have. Returns the ids of the presenters confirmed."""
    # A rule ticking a reopened item may already have confirmed the session
    # through its own copy of it: confirming from a stale draft here would
    # log and signal the confirmation a second time.
    session.refresh_from_db(fields=["status"])
    confirmed = []
    for link in (
        session.session_presenters.filter(confirmed_at__isnull=True)
        .select_related("presenter")
        .order_by("id")
    ):
        link.session = session
        if presenter_added_to_session(link, actor=actor):
            confirmed.append(link.presenter_id)
    return confirmed


def _confirm_restored(session, actor):
    """Move a just-restored draft as far as it can go on its own."""
    # A rule ticking a reopened item, or a general acceptance reaching it,
    # may already have confirmed it.
    session.refresh_from_db(fields=["status"])
    if session.status != SessionStatus.DRAFT:
        return
    if not session.is_content:
        # An opening or a break has nobody to wait for: it is confirmed
        # from the start, unless a required item of its own is open again.
        try:
            session.confirm()
        except TransitionError:
            pass
        return
    if any(i.is_open for i in Invitation.objects.filter(session=session)):
        session.mark_invited()
    confirm_session_if_ready(session, actor=actor)


def _settle_restored_slot(session):
    """Keep the restored session's slot if its time is still free.

    Returns ``(slot_dropped, time_removed)``. While it was cancelled the
    slot freed its time, so something else may sit there now; then the slot
    is deleted. The slot may also be gone already, removed in the schedule
    editor while the session was off. Either way the time the speakers were
    shown goes too: their pages and calendars read the published copy,
    which would still give the old time for a session that has none.
    ``time_removed`` says a published copy was deleted. A kept slot the
    speakers' schedule still carries makes the session scheduled again, as
    it was.
    """
    slot = ScheduleSlot.objects.filter(session=session).first()
    if slot is not None:
        slot.session = session
        if not slot.conflicts().exists():
            if session.status == SessionStatus.CONFIRMED and session.has_published_slot:
                session.schedule()
            return False, False
        slot.delete()
    published = list(PublishedSlot.objects.filter(session=session))
    # One by one, not a queryset delete: the checklist rules listen for
    # this row going.
    for copy in published:
        copy.delete()
    return slot is not None, bool(published)


def _queue_session_emails(task, session, presenter_ids, entry):
    """One email per speaker, once the change is durably stored."""
    for presenter_id in presenter_ids:
        transaction.on_commit(
            lambda p=presenter_id: enqueue(task, session.pk, p, entry.pk)
        )


# ---- A speaker withdrawing from a session they were accepted on -------------


def session_ended(session, now=None):
    """Whether the session has taken place: by the time its speakers were
    shown, else by where the working schedule has it. One with no time
    yet has not."""
    slot = (
        PublishedSlot.objects.filter(session=session).first()
        or ScheduleSlot.objects.filter(session=session).first()
    )
    return slot is not None and slot.end_utc <= (now or timezone.now())


def withdrawal_refusal(link, now=None):
    """Why this presenter cannot withdraw from the session, or an empty
    string when they can: any time until it ends, however late."""
    session = link.session
    if session.is_a_proposal:
        return "This is still a proposal: withdraw it from My proposals."
    if session.status == SessionStatus.CANCELLED:
        return "This session is already cancelled."
    if link.has_withdrawn:
        return "You have already withdrawn from this session."
    if not link.is_confirmed:
        # Never said yes: an invitation is declined, not withdrawn from.
        return "You have not confirmed on this session yet."
    if session_ended(session, now):
        return "This session has already taken place."
    return ""


def remaining_speakers(link):
    """Who would still be giving the session without this presenter:
    everyone else who said yes to it and has not withdrawn too. Someone
    added or invited who never answered is not a speaker it can run on,
    the same reading as ``session_speakers``."""
    return [
        other.presenter
        for other in link.session.session_presenters.still_speaking()
        .exclude(pk=link.pk)
        .select_related("presenter")
    ]


def withdraw_from_session(link, actor=None, message="", now=None):
    """A presenter says they can no longer do a session they were accepted
    on. Returns the activity entry.

    Their link is flagged (``withdrew_at``, ``withdrawal_message``), which
    takes them out of ``still_speaking``: no more reminders or emails about
    the session reach them, and the organizers see who left and why until
    they take them off it, cancel it or put them back.

    With nobody else still speaking on it, the session is also cancelled
    at once (``cancelled`` on the entry): it leaves the public program and
    its open items are skipped, as when an organizer cancels. An organizer
    can restore it, and it comes back with the flag still on the link.
    While anyone else is still speaking on it, the session itself is left
    alone; who that was is on the entry (``remaining_presenter_ids``).

    Either way the team, with this presenter's liaison, is emailed at once
    with ``message``, and the presenter gets a confirmation.
    """
    session = link.session
    with transaction.atomic():
        _lock_session(session)
        try:
            # Under the lock: a double click, or an organizer taking them
            # off the session in the meantime.
            link.refresh_from_db(fields=["withdrew_at", "confirmed_at"])
        except SessionPresenter.DoesNotExist:
            raise SessionError("You are no longer on this session.") from None
        refusal = withdrawal_refusal(link, now)
        if refusal:
            raise SessionError(refusal)
        remaining = remaining_speakers(link)
        cancelled = not remaining
        if cancelled:
            # Their own email says they withdrew; nobody else confirmed on
            # it, so there is nobody to tell it is off.
            cancel_session(session, actor=actor, reason=message, notify=False)
        # Flagged either way: should the session be restored, they are
        # still someone who left it, until the team puts them back.
        link.withdrew_at = now or timezone.now()
        link.withdrawal_message = message
        link.save(update_fields=["withdrew_at", "withdrawal_message"])
        entry = ActivityLog.record(
            session.conference,
            "session.presenter_withdrew",
            target=session,
            actor=actor,
            message=message,
            presenter_id=link.presenter_id,
            cancelled=cancelled,
            # Who was left at that moment: the team's notice names them,
            # whenever it is sent.
            remaining_presenter_ids=[presenter.pk for presenter in remaining],
        )
        for task in (
            send_presenter_withdrew_notice_task,
            send_withdrawal_confirmation_email_task,
        ):
            transaction.on_commit(
                lambda t=task: enqueue(t, session.pk, link.presenter_id, entry.pk)
            )
    return entry


def undo_withdrawal(link, actor=None):
    """Put a presenter who withdrew back on their session, for an organizer
    who heard from them that they can give it after all. Returns the
    activity entry.

    Only the flag on their link goes: they are a speaker of the session
    again, with their reminders, and the session was never changed. A
    cancelled session is refused, as its page offers no such button: it
    is restored first, also when their withdrawal is what cancelled it.
    """
    session = link.session
    with transaction.atomic():
        _lock_session(session)
        try:
            link.refresh_from_db(fields=["withdrew_at"])
        except SessionPresenter.DoesNotExist:
            raise SessionError("They are no longer on this session.") from None
        if not link.has_withdrawn:
            raise SessionError("They have not withdrawn from this session.")
        if session.status == SessionStatus.CANCELLED:
            raise SessionError("This session is cancelled: restore it first.")
        link.withdrew_at = None
        link.withdrawal_message = ""
        link.save(update_fields=["withdrew_at", "withdrawal_message"])
        return ActivityLog.record(
            session.conference,
            "session.withdrawal_undone",
            target=session,
            actor=actor,
            presenter_id=link.presenter_id,
        )


# ---- Proposals: people asking to give a session -----------------------------


class ProposalError(ValueError):
    """A proposal that may not be made, changed or decided."""


def proposals_open(conference):
    """Whether this edition is taking proposals at all: the speaker module
    is on and the switch is on.

    The one definition. The landing page shows a visitor the "Propose a
    session" button on this, the hubs and the Organize rail read it for
    members, and the propose view refuses on it, so a condition added here
    (a closing date, say) reaches all of them.
    """
    settings_row = SpeakerSettings.objects.filter(conference=conference).first()
    return bool(
        settings_row
        and settings_row.speaker_module_enabled
        and settings_row.proposals_open
    )


def proposable_types(conference):
    """The session types someone may propose or add themselves."""
    return SessionType.objects.filter(
        conference=conference, is_active=True, open_for_proposals=True
    ).order_by("sort_order", "name")


def pending_proposals(presenter):
    return presenter.proposals.filter(decision=ProposalDecision.PENDING)


def _refuse_when_full(presenter, closing):
    """The three-pending cap, counted with the proposer's row locked.

    Two posts a moment apart would otherwise each read two pending and
    each write a third. Nothing in the database backs the cap, so the lock
    is what makes it one answer at a time per person.
    """
    Presenter.objects.select_for_update().filter(pk=presenter.pk).first()
    if pending_proposals(presenter).count() >= MAX_PENDING_PROPOSALS:
        raise ProposalError(
            f"You already have {MAX_PENDING_PROPOSALS} proposals waiting for "
            f"an answer. {closing}"
        )


def submit_proposal(presenter, session, actor=None):
    """Record a proposal for a session that was just created.

    The session, the presenter and the link are real rows from the start:
    the session sits in ``PROPOSED``, which keeps it off the schedule, the
    public side and every speaker page, and the proposal carries the
    review. Approving is then the same path an accepted invitation takes.
    """
    with transaction.atomic():
        _refuse_when_full(presenter, "Withdraw one to send another.")
        # The session becomes a proposal here, so every caller gets it:
        # a session left in DRAFT would sit on the organizers' program
        # list as though they had made it.
        session.propose()
        proposal = Proposal.objects.create(
            conference=session.conference, session=session, presenter=presenter
        )
        ActivityLog.record(
            session.conference,
            "proposal.submitted",
            target=session,
            actor=actor,
            message=session.title,
            presenter_id=presenter.pk,
            proposal_id=proposal.pk,
        )
        transaction.on_commit(
            lambda: enqueue(send_proposal_received_email_task, proposal.pk)
        )
    return proposal


def withdraw_proposal(proposal, actor=None):
    """The proposer taking it back while nobody has answered.

    The rows stay. Someone who withdraws often means "not like this"
    rather than "forget it": keeping the proposal lets them edit what
    they wrote and send it again, and it stops a mis-click destroying an
    afternoon's writing. The session stays in ``PROPOSED``, so it is on
    nobody's program, and the organizers' queue lists it apart, by title
    and name only.
    """
    if not proposal.is_pending:
        raise ProposalError("That proposal has already been answered.")
    with transaction.atomic():
        proposal.decide(ProposalDecision.WITHDRAWN, actor=actor)
        ActivityLog.record(
            proposal.conference,
            "proposal.withdrawn",
            target=proposal.presenter,
            actor=actor,
            message=proposal.session.title,
            presenter_id=proposal.presenter_id,
            proposal_id=proposal.pk,
        )
    return proposal


def resubmit_proposal(proposal, actor=None):
    """Send a withdrawn proposal back for an answer.

    It counts as a new arrival: the submitted date moves, the cap applies
    again, and the organizers hear about it the way they do for any
    proposal.
    """
    if not proposal.is_withdrawn:
        raise ProposalError("Only a withdrawn proposal can be sent again.")
    presenter = proposal.presenter
    with transaction.atomic():
        _refuse_when_full(presenter, "Withdraw one to send this again.")
        proposal.decision = ProposalDecision.PENDING
        proposal.decided_at = None
        proposal.decided_by = None
        proposal.submitted_at = timezone.now()
        proposal.save(
            update_fields=[
                "decision",
                "decided_at",
                "decided_by",
                "submitted_at",
                "modified_date",
            ]
        )
        ActivityLog.record(
            proposal.conference,
            "proposal.resubmitted",
            target=proposal.session,
            actor=actor,
            message=proposal.session.title,
            presenter_id=presenter.pk,
            proposal_id=proposal.pk,
        )
        transaction.on_commit(
            lambda: enqueue(send_proposal_received_email_task, proposal.pk)
        )
    return proposal


def approve_proposal(proposal, actor=None):
    """Yes: the session becomes an ordinary draft and the proposer a speaker,
    and so does every co-presenter who agreed to the proposal.

    Everything after the status change is the acceptance path an invitation
    takes, with the approval standing in for the acceptance: the link is
    confirmed, the checklists are created and anchored at this moment, and
    the session confirms itself when nothing blocks it. A co-presenter who
    has not answered their invitation is left to it.

    One already turned down can be approved later. Slots open up when
    something is cancelled, and "not this time" should not mean the
    organizers have to ask the person to send it all again.
    """
    if not proposal.can_be_approved:
        raise ProposalError("That proposal cannot be approved as it stands.")
    presenter = proposal.presenter
    session = proposal.session
    was_rejected = proposal.is_rejected
    with transaction.atomic():
        session.approve()
        proposal.decide(ProposalDecision.APPROVED, actor=actor)
        link = session.session_presenters.get(presenter=presenter)
        link.confirm(when=proposal.decided_at)
        agreed = list(
            session.session_presenters.filter(
                agreed_at__isnull=False,
                confirmed_at__isnull=True,
                withdrew_at__isnull=True,
            )
            .exclude(pk=link.pk)
            .select_related("presenter", "presenter__user")
        )
        for other in agreed:
            other.confirm(when=proposal.decided_at)
        ActivityLog.record(
            proposal.conference,
            "proposal.reconsidered" if was_rejected else "proposal.approved",
            target=session,
            actor=actor,
            message=session.title,
            presenter_id=presenter.pk,
            proposal_id=proposal.pk,
        )
        # The same receiver an accepted invitation uses, so the checklists
        # are the ones a speaker always gets, anchored at the approval
        # rather than at some earlier moment.
        invitation_accepted.send(
            sender=Proposal,
            invitation=None,
            presenter=presenter,
            user=presenter.user,
            session_presenters=[link],
            accepted_at=proposal.decided_at,
        )
        for other in agreed:
            invitation_accepted.send(
                sender=Proposal,
                invitation=None,
                presenter=other.presenter,
                user=other.presenter.user,
                session_presenters=[other],
                accepted_at=proposal.decided_at,
            )
        confirm_session_if_ready(session)
        transaction.on_commit(
            lambda: enqueue(send_proposal_approved_email_task, proposal.pk)
        )
        for other in agreed:
            transaction.on_commit(
                lambda presenter_id=other.presenter_id: enqueue(
                    send_proposal_approved_email_task, proposal.pk, presenter_id
                )
            )
    return proposal


def reject_proposal(proposal, actor=None):
    """No, kindly and without a reason: the answer the user asked for.

    The rows stay. The proposer can still read what they sent, and the
    organizers have a record of an answer given.
    """
    if not proposal.is_pending:
        raise ProposalError("That proposal has already been answered.")
    with transaction.atomic():
        proposal.session.reject()
        proposal.decide(ProposalDecision.REJECTED, actor=actor)
        ActivityLog.record(
            proposal.conference,
            "proposal.rejected",
            target=proposal.session,
            actor=actor,
            message=proposal.session.title,
            presenter_id=proposal.presenter_id,
            proposal_id=proposal.pk,
        )
        transaction.on_commit(
            lambda: enqueue(send_proposal_rejected_email_task, proposal.pk)
        )
    return proposal
