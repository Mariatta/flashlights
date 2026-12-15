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
from django.db.models import Exists, OuterRef, Q
from django.db.models.functions import Lower
from django.utils import timezone

from common.tasks import enqueue
from portal.models import Conference
from portal_account.handles import adopt_role_handles

from .checklists import instantiate_presenter_checklist, set_item_status
from .constants import (
    CO_PRESENTER_INVITATION_STATES,
    CO_PRESENTER_SENDS_PER_PLACE,
    MAX_PENDING_PROPOSALS,
    OPEN_ITEM_STATUSES,
    ChecklistScope,
    ItemStatus,
    ProposalDecision,
    SessionStatus,
)
from .editions import program_editions, remembered
from .emails import INVITATION_SALT, signed_invitation_token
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
    send_invitation_decline_recorded_email_task,
    send_invitation_declined_email_task,
    send_invitation_email_task,
    send_presenter_withdrew_notice_task,
    send_proposal_agreed_email_task,
    send_proposal_approved_email_task,
    send_proposal_handed_over_email_task,
    send_proposal_presenter_withdrew_notice_task,
    send_proposal_received_email_task,
    send_proposal_rejected_email_task,
    send_proposal_resubmitted_email_task,
    send_proposal_withdrawal_confirmation_email_task,
    send_proposal_withdrawn_by_team_email_task,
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


def waiting_invitations(user, request=None):
    """The invitations waiting for this account's answer, newest first:
    the ones still open, and the ones that ran out before they answered.

    An invitation is an account's when its presenter is linked to that
    account, or, while the presenter has no account yet, when the address
    it was sent to is one the account has verified: the account accepting
    would link (``link_presenter_user``), so nobody is shown a link that
    would sign them in as someone else. An accepted, declined or cancelled
    one is not among them, nor is one to a cancelled session (it cannot be
    answered), to a proposal the organizers answered "not this time"
    (there is nothing left to join, and the person who never answered is
    not told of that answer), or to a session the person is no longer
    waiting to answer for: taken off it, withdrawn from it, or already on
    it. One to a proposal its proposer withdrew is still offered: it can
    be accepted while withdrawn, ready for when it is sent again.

    Each carries ``link_token``, the value its page's address takes, when
    it can still be answered, and ``is_expired`` when it cannot. Read once
    per ``request``: the page and the rows that point at it both ask. Two
    queries, or none while no edition runs a program.
    """
    if not user.is_authenticated:
        return []
    return remembered(
        request, ("invitations", user.pk), lambda: _waiting_invitations(user, request)
    )


def _waiting_invitations(user, request):
    editions = program_editions(request)
    if not editions:
        return []
    verified = list(
        EmailAddress.objects.filter(user=user, verified=True).values_list(
            Lower("email"), flat=True
        )
    )
    waiting_link = SessionPresenter.objects.filter(
        session=OuterRef("session"),
        presenter=OuterRef("presenter"),
        confirmed_at__isnull=True,
        agreed_at__isnull=True,
        withdrew_at__isnull=True,
    )
    invitations = list(
        Invitation.objects.annotate(sent_to_lower=Lower("sent_to"))
        .filter(
            Q(presenter__user=user)
            | Q(presenter__user__isnull=True, sent_to_lower__in=verified),
            Q(session__isnull=True) | Exists(waiting_link),
            conference__in=editions,
            sent_at__isnull=False,
            accepted_at__isnull=True,
            declined_at__isnull=True,
            cancelled_at__isnull=True,
        )
        .exclude(session__status__in=(SessionStatus.CANCELLED, SessionStatus.REJECTED))
        .select_related(
            "conference",
            "presenter",
            "named_by",
            "session__kind",
            "session__proposal__presenter",
        )
        .order_by("-sent_at", "-id")
    )
    for invitation in invitations:
        invitation.is_expired = invitation.status == InvitationStatus.EXPIRED
        invitation.link_token = (
            "" if invitation.is_expired else signed_invitation_token(invitation)
        )
    return invitations


def waiting_invitation_for(user, session, request=None):
    """This account's waiting invitation to ``session``, or None."""
    return next(
        (
            invitation
            for invitation in waiting_invitations(user, request)
            if invitation.session_id == session.pk
        ),
        None,
    )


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
    """Link the account and, for an invitation to a session, say yes to it.

    Returns the user to log in. What the yes means is the session's to say:

    - On the program: the presenter is confirmed on it, their checklists
      are created and the session advances.
    - Still a proposal: they agree to the proposal
      (``SessionPresenter.agreed_at``) and nothing more. No checklist and
      no welcome, because nobody is on the program until the team approves
      it; ``approve_proposal`` confirms those who agreed, as it does the
      proposer.
    - Cancelled: InvitationError.

    An invitation with no session is to the conference in general: an
    invitation to propose a session. Accepting it gives them an account and
    confirms nothing, whatever sessions they have been added to.
    """
    presenter = invitation.presenter
    # All or nothing: a receiver of ``invitation_accepted`` that fails must
    # not leave the account linked and the session half confirmed.
    with transaction.atomic():
        _lock_session_to_confirm(invitation)
        _refuse_cancelled_session(invitation)
        user = link_presenter_user(presenter, email=invitation.sent_to)
        now = timezone.now()
        link = None
        if invitation.session_id is not None:
            link = (
                presenter.session_presenters.select_related("session")
                .filter(session=invitation.session, confirmed_at__isnull=True)
                .first()
            )
        confirmed_links = []
        if link is not None and link.session.is_a_proposal:
            if link.agreed_at is None:
                link.agree(when=now)
        elif link is not None:
            link.confirm(when=now)
            confirmed_links.append(link)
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
        if invitation.session_id is None:
            # On commit, as below. The account, and where to propose: the
            # form is the active edition's, so an invitation to an edition
            # still being planned has no form to point to yet.
            active = Conference.get_active()
            taking = active is not None and invitation.conference_id == active.pk
            transaction.on_commit(
                lambda: enqueue(send_acceptance_email_task, invitation.pk, taking)
            )
            return user
        if invitation.session.is_a_proposal:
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


def _lock_session_to_confirm(invitation):
    """Hold the row of the session this acceptance may confirm someone on,
    and read it again under the lock.

    The invitation was loaded before the transaction. A cancellation
    landing in between would otherwise go unseen: the invitee confirmed,
    with an open checklist, on a session that is off, never told and with
    items the cancellation did not skip. ``cancel_session`` takes the same
    lock, so one of the two waits for the other.
    """
    if invitation.session_id is not None:
        invitation.session = Session.objects.select_for_update().get(
            pk=invitation.session_id
        )


def decline_invitation(invitation):
    """Record the no, and email two people about it: whoever made the
    invitation, and the person who declined, as their record of it."""
    with transaction.atomic():
        invitation.declined_at = timezone.now()
        invitation.save(update_fields=["declined_at", "modified_date"])
        ActivityLog.record(
            invitation.conference,
            "invitation.declined",
            target=invitation,
            presenter_id=invitation.presenter_id,
            session_id=invitation.session_id,
        )
        # On commit, so a worker never reads the invitation before the
        # decline is stored.
        transaction.on_commit(
            lambda: enqueue(send_invitation_declined_email_task, invitation.pk)
        )
        transaction.on_commit(
            lambda: enqueue(send_invitation_decline_recorded_email_task, invitation.pk)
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
            slot_dropped=slot_dropped,
            published_time_removed=time_removed,
            emailed=len(told) if notify else 0,
        )
        if notify:
            _queue_session_emails(
                send_session_restored_email_task, session, told, entry
            )
    return entry


def _confirm_restored(session, actor):
    """Move a just-restored draft as far as it can go on its own."""
    # A rule ticking a reopened item may already have confirmed it.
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

    Someone who came off a proposal that was approved without them had
    agreed to it and was never confirmed. Put back, they get what the
    approval gave the others: confirmed, with their checklist, and
    emailed that it is in (``confirmed`` on the entry).
    """
    session = link.session
    with transaction.atomic():
        _lock_session(session)
        try:
            link.refresh_from_db(fields=["withdrew_at", "agreed_at", "confirmed_at"])
        except SessionPresenter.DoesNotExist:
            raise SessionError("They are no longer on this session.") from None
        if not link.has_withdrawn:
            raise SessionError("They have not withdrawn from this session.")
        if session.status == SessionStatus.CANCELLED:
            raise SessionError("This session is cancelled: restore it first.")
        link.withdrew_at = None
        link.withdrawal_message = ""
        link.left_off_on_resend = False
        link.save(
            update_fields=["withdrew_at", "withdrawal_message", "left_off_on_resend"]
        )
        approved = Proposal.objects.filter(
            session=session, decision=ProposalDecision.APPROVED
        ).first()
        confirmed = bool(approved and link.agreed_at and not link.confirmed_at)
        if confirmed:
            # The acceptance path the approval took for the others, now.
            now = timezone.now()
            link.confirm(when=now)
            invitation_accepted.send(
                sender=Proposal,
                invitation=None,
                presenter=link.presenter,
                user=link.presenter.user,
                session_presenters=[link],
                accepted_at=now,
            )
            confirm_session_if_ready(session)
            transaction.on_commit(
                lambda: enqueue(
                    send_proposal_approved_email_task, approved.pk, link.presenter_id
                )
            )
        return ActivityLog.record(
            session.conference,
            "session.withdrawal_undone",
            target=session,
            actor=actor,
            presenter_id=link.presenter_id,
            confirmed=confirmed,
        )


# ---- Proposals: people asking to give a session -----------------------------


class ProposalError(ValueError):
    """A proposal that may not be made, changed or decided."""


def proposals_open(conference):
    """Whether this edition is taking proposals at all: the speaker module
    is on and the switch is on.

    The one definition, in ``_call_is_open``. The landing page shows a
    visitor the "Propose a session" button on this; the hubs, the Organize
    rail and the propose view ask ``may_propose`` for a member, which reads
    the same test, so a condition added there (a closing date, say) reaches
    all of them.
    """
    return _call_is_open(SpeakerSettings.objects.filter(conference=conference).first())


def _call_is_open(settings_row):
    """The test itself, for the two readers that each hold the row."""
    return bool(
        settings_row
        and settings_row.speaker_module_enabled
        and settings_row.proposals_open
    )


def may_propose(conference, user):
    """Whether this person can use the proposal form: the edition is taking
    proposals, or an organizer invited them to send one.

    Invited means they accepted an invitation to the conference in general.
    It stands while the public call is closed, so the form is theirs either
    way. Read on every signed-in page: one settings row, and the invitation
    only while the call is closed.
    """
    settings_row = SpeakerSettings.objects.filter(conference=conference).first()
    if _call_is_open(settings_row):
        return True
    return bool(
        settings_row
        and settings_row.speaker_module_enabled
        and user.is_authenticated
        and Invitation.objects.filter(
            conference=conference,
            session__isnull=True,
            accepted_at__isnull=False,
            made_speaker=False,
            presenter__user=user,
        ).exists()
    )


def proposable_types(conference):
    """The session types someone may propose or add themselves."""
    return SessionType.objects.filter(
        conference=conference, is_active=True, open_for_proposals=True
    ).order_by("sort_order", "name")


def pending_proposals(presenter):
    """The proposals waiting for an answer that this presenter is on: the
    ones they hold, and the ones they co-present, having accepted the
    invitation and not withdrawn. An invitation they have not answered
    puts them on nothing yet."""
    mine = SessionPresenter.objects.filter(
        session=OuterRef("session"), presenter=presenter
    ).said_yes()
    return Proposal.objects.filter(
        Q(presenter=presenter) | Exists(mine),
        conference=presenter.conference_id,
        decision=ProposalDecision.PENDING,
    )


def _refuse_when_full(presenter, closing):
    """The three-pending cap, counted with the sender's row locked.

    Two posts a moment apart would otherwise each read two pending and
    each write a third. Nothing in the database backs the cap, so the lock
    is what makes it one answer at a time per person.

    Co-presenting a pending proposal counts, so the cap is on what someone
    is waiting to hear about. It is checked when they send a proposal, not
    when they accept an invitation to someone else's.
    """
    Presenter.objects.select_for_update().filter(pk=presenter.pk).first()
    if pending_proposals(presenter).count() >= MAX_PENDING_PROPOSALS:
        raise ProposalError(
            f"You are already on {MAX_PENDING_PROPOSALS} proposals waiting "
            f"for an answer. {closing}"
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


def proposal_co_presenters(proposal):
    """The links of everyone on a proposal with its proposer: those who
    accepted the invitation to it and have not withdrawn, in the order
    they were added."""
    return list(
        proposal.session.session_presenters.said_yes()
        .exclude(presenter_id=proposal.presenter_id)
        .select_related("presenter", "presenter__user")
        # Not the order an organizer arranged them in for the program.
        .order_by("id")
    )


def _is_on_proposal(proposal, presenter):
    """Whether this presenter is one of a proposal's speakers: its
    proposer, or a co-presenter who accepted and has not withdrawn."""
    return (
        proposal.presenter_id == presenter.pk
        or proposal.session.session_presenters.said_yes()
        .filter(presenter=presenter)
        .exists()
    )


def co_presenter_limit(conference):
    """How many co-presenters the speakers of a proposal may invite to it
    between them, from the edition's speaker settings. Organizers adding
    or inviting speakers never ask."""
    limit = (
        SpeakerSettings.objects.filter(conference=conference)
        .values_list("max_co_presenter_invitations", flat=True)
        .first()
    )
    return limit or 0


def _named_invitations(session):
    """The invitations this proposal's speakers started, newest first."""
    return Invitation.objects.filter(session=session, named_by__isnull=False).order_by(
        "-creation_date", "-id"
    )


def named_co_presenters(proposal):
    """Everyone presenting a proposal with its proposer, as its speakers
    see them: the co-presenters who accepted, and the people its speakers
    invited who have not, each with where their invitation stands.

    Returns the links in the order they were added, each with ``state``
    (a word for the page), ``invited_by_speaker`` (it takes one of the
    edition's places), and ``can_take_back`` (not accepted, which only a
    speaker's invitation can be here). Someone an organizer added who has
    not answered is the team's business and is left out, as is anyone who
    withdrew.
    """
    session = proposal.session
    named = {}
    # One cancelled is over: taken back, or cancelled by an organizer, who
    # may since have invited the person themselves.
    for invitation in _named_invitations(session).filter(cancelled_at__isnull=True):
        named.setdefault(invitation.presenter_id, invitation)
    rows = []
    links = (
        session.session_presenters.filter(withdrew_at__isnull=True)
        .exclude(presenter_id=proposal.presenter_id)
        .select_related("presenter")
        .order_by("id")
    )
    for link in links:
        invitation = named.get(link.presenter_id)
        accepted = bool(link.agreed_at or link.confirmed_at)
        if not accepted and invitation is None:
            continue
        link.invited_by_speaker = invitation is not None
        link.can_take_back = not accepted
        if accepted:
            link.state = "Accepted"
        else:
            link.state = CO_PRESENTER_INVITATION_STATES.get(
                invitation.status, "Invited"
            )
        rows.append(link)
    return rows


def co_presenter_places(proposal):
    """How many more co-presenters this proposal's speakers may invite.

    Everyone a speaker invited who is still on the proposal holds a place,
    whatever their answer, until the invitation is taken back or they come
    off it."""
    held = sum(row.invited_by_speaker for row in named_co_presenters(proposal))
    return max(co_presenter_limit(proposal.conference) - held, 0)


def _presenter_to_invite(conference, name, email):
    """The presenter row for the person a speaker named: theirs when the
    edition already has one, by its address or by a verified address of
    its account, so nobody ends up with two; a new one otherwise, as an
    organizer adding a presenter makes it. The account itself is linked,
    or created, when they accept (``link_presenter_user``)."""
    presenters = Presenter.objects.filter(conference=conference)
    return (
        presenters.filter(email=email).first()
        or presenters.filter(
            user__is_active=True,
            user__emailaddress__email__iexact=email,
            user__emailaddress__verified=True,
        ).first()
        # Two speakers naming the same new address at once: the second
        # gets the row the first made.
        or Presenter.objects.get_or_create(
            conference=conference, email=email, defaults={"display_name": name}
        )[0]
    )


def name_co_presenter(proposal, presenter, name, email, actor=None):
    """One of a proposal's speakers (``presenter``) names a co-presenter
    by name and address, and the invitation goes out.

    It is the invitation an organizer sends to a session that is still a
    proposal, with who named them on it: the proposal does not wait for
    the answer, and accepting puts them on it. Their place in the
    edition's limit is held from now.
    """
    session = proposal.session
    email = email.strip().lower()
    with transaction.atomic():
        _lock_session(session)
        proposal.refresh_from_db()
        if not proposal.is_pending:
            raise ProposalError(no_longer_waiting_note(proposal))
        if not _is_on_proposal(proposal, presenter):
            raise ProposalError("You are not on this proposal.")
        limit = co_presenter_limit(proposal.conference)
        if not co_presenter_places(proposal):
            raise ProposalError(f"You can invite at most {limit} co-presenters.")
        if _named_invitations(session).count() >= limit * CO_PRESENTER_SENDS_PER_PLACE:
            raise ProposalError(
                "Too many invitations have been sent from this proposal."
            )
        invitee = _presenter_to_invite(proposal.conference, name, email)
        if (
            invitee.pk == proposal.presenter_id
            or session.session_presenters.filter(presenter=invitee).exists()
        ):
            # Said of this proposal only, which its speakers can see: not
            # whether the address is known anywhere else.
            raise ProposalError("This speaker is already in the proposal.")
        SessionPresenter.objects.create(
            session=session,
            presenter=invitee,
            role=session.kind.default_role,
            # The proposal, and the session it may become, do not wait
            # for someone the team did not choose.
            is_required=False,
        )
        invitation = Invitation(
            presenter=invitee, session=session, invited_by=actor, named_by=presenter
        )
        ActivityLog.record(
            proposal.conference,
            "proposal.co_presenter_named",
            target=session,
            actor=actor,
            message=f"{presenter.display_name} invited {invitee.display_name} "
            "as a co-presenter",
            presenter_id=invitee.pk,
            named_by_presenter_id=presenter.pk,
            proposal_id=proposal.pk,
        )
        send_invitation(invitation, actor=actor)
    return invitation


def take_back_co_presenter(proposal, link_pk, presenter, actor=None):
    """One of a proposal's speakers (``presenter``) takes back an
    invitation a speaker sent and nobody accepted: the person comes off
    the proposal and their link stops working. Returns who it was."""
    session = proposal.session
    with transaction.atomic():
        _lock_session(session)
        proposal.refresh_from_db()
        if not proposal.is_pending:
            raise ProposalError(no_longer_waiting_note(proposal))
        if not _is_on_proposal(proposal, presenter):
            raise ProposalError("You are not on this proposal.")
        row = next(
            (row for row in named_co_presenters(proposal) if row.pk == link_pk), None
        )
        if row is None or not row.can_take_back:
            raise ProposalError("That invitation cannot be cancelled.")
        # Declined and expired ones too, so none of them holds a place
        # should an organizer add the person later.
        for invitation in _named_invitations(session).filter(
            presenter=row.presenter,
            accepted_at__isnull=True,
            cancelled_at__isnull=True,
        ):
            cancel_invitation(invitation, actor=actor)
        remove_presenter(row, actor=actor)
    return row.presenter


def next_proposer(proposal, leaving):
    """Who the proposal passes to when ``leaving`` comes off it: the next
    person added who can sign in, or None. Someone without an account
    cannot open, edit or withdraw a proposal, so they are skipped."""
    for link in proposal_co_presenters(proposal):
        if link.presenter_id != leaving.pk and link.presenter.user_id:
            return link.presenter
    return None


def no_longer_waiting_note(proposal):
    """Why a proposal that is not waiting for an answer cannot be
    withdrawn, in the words for what happened to it."""
    if proposal.is_withdrawn:
        return "That proposal is already withdrawn."
    return "That proposal has already been answered."


def withdraw_from_proposal(proposal, presenter, actor=None, message=""):
    """One speaker comes off a proposal nobody has answered. Returns the
    activity entry.

    While someone else is on it the proposal stays: the speaker's link is
    flagged (``withdrew_at``, ``withdrawal_message``), which closes the
    proposal to them, and when they were the proposer it passes to the
    next person added (``next_proposer``), who holds it for the cap and
    for the answer. With nobody left to hold it, the whole proposal is
    withdrawn (``withdraw_proposal``), and it stays theirs to send again.

    Either way the team is emailed with ``message``.
    """
    session = proposal.session
    with transaction.atomic():
        _lock_session(session)
        proposal.refresh_from_db()
        if not proposal.is_pending:
            raise ProposalError(no_longer_waiting_note(proposal))
        is_proposer = proposal.presenter_id == presenter.pk
        link = session.session_presenters.filter(presenter=presenter).first()
        on_it = is_proposer or (
            link is not None
            and (link.agreed_at or link.confirmed_at)
            and not link.has_withdrawn
        )
        if not on_it:
            raise ProposalError("You are not on this proposal.")
        others = [
            other.presenter
            for other in proposal_co_presenters(proposal)
            if other.presenter_id != presenter.pk
        ]
        if not is_proposer:
            others.insert(0, proposal.presenter)
        heir = next_proposer(proposal, presenter) if is_proposer else None
        withdrawn = is_proposer and heir is None
        if withdrawn:
            # Their link is not flagged: the proposal is still theirs.
            # What they wrote is kept on it for the organizers' pages.
            withdraw_proposal(proposal, actor=actor, note=message)
        else:
            # Only a proposer gets this far without a link: an organizer
            # took them off the session and left them the proposal. No
            # link is made to flag; the activity entry is the record.
            if link is not None:
                # A proposer never accepted an invitation to their own
                # proposal. They did say yes to it, which is what an
                # organizer putting them back needs to find.
                link.agreed_at = link.agreed_at or proposal.submitted_at
                link.withdrew_at = timezone.now()
                link.withdrawal_message = message
                link.left_off_on_resend = False
                link.save(
                    update_fields=[
                        "agreed_at",
                        "withdrew_at",
                        "withdrawal_message",
                        "left_off_on_resend",
                    ]
                )
            if heir is not None:
                proposal.presenter = heir
                proposal.save(update_fields=["presenter", "modified_date"])
        entry = ActivityLog.record(
            proposal.conference,
            "proposal.presenter_withdrew",
            target=session,
            actor=actor,
            message=message,
            presenter_id=presenter.pk,
            proposal_id=proposal.pk,
            withdrawn=withdrawn,
            new_proposer_id=heir.pk if heir else None,
            # Who was left at that moment: the team's notice names them,
            # whenever it is sent.
            remaining_presenter_ids=[other.pk for other in others],
        )
        told = [(send_proposal_presenter_withdrew_notice_task, presenter.pk)]
        told.append((send_proposal_withdrawal_confirmation_email_task, presenter.pk))
        if heir is not None:
            told.append((send_proposal_handed_over_email_task, heir.pk))
        for task, presenter_id in told:
            transaction.on_commit(
                lambda task=task, presenter_id=presenter_id: enqueue(
                    task, proposal.pk, presenter_id, entry.pk
                )
            )
        if withdrawn:
            # Whoever is still on it has no account to hold it with, and
            # would otherwise never hear that it is no longer waiting.
            for other in others:
                transaction.on_commit(
                    lambda presenter_id=other.pk: enqueue(
                        send_proposal_withdrawn_by_team_email_task,
                        proposal.pk,
                        presenter_id,
                        presenter.pk,
                    )
                )
    return entry


def emailed_on_withdrawal(proposal):
    """Whoever is emailed when the team withdraws this proposal: everyone
    still on it who has an address."""
    on_it = [proposal.presenter] + [
        link.presenter for link in proposal_co_presenters(proposal)
    ]
    return [presenter for presenter in on_it if presenter.email]


def withdraw_proposal_for_everyone(proposal, actor=None):
    """An organizer withdraws a whole proposal, as a speaker who came off
    it may ask in their note. Everyone still on it is emailed, and any of
    them can send it again. Returns those with an address to email."""
    with transaction.atomic():
        _lock_session(proposal.session)
        proposal.refresh_from_db()
        told = emailed_on_withdrawal(proposal)
        withdraw_proposal(proposal, actor=actor, by_the_team=True)
        for presenter in told:
            transaction.on_commit(
                lambda presenter_id=presenter.pk: enqueue(
                    send_proposal_withdrawn_by_team_email_task,
                    proposal.pk,
                    presenter_id,
                )
            )
    return told


def withdraw_proposal(proposal, actor=None, by_the_team=False, note=""):
    """The whole proposal taken back while nobody has answered: by its
    last speaker, or by an organizer for everyone on it.

    The rows stay. Someone who withdraws often means "not like this"
    rather than "forget it": keeping the proposal lets them edit what
    they wrote and send it again, and it stops a mis-click destroying an
    afternoon's writing. The session stays in ``PROPOSED``, so it is on
    nobody's program, and the organizers' queue lists it apart, by title
    and name only.
    """
    if not proposal.is_pending:
        raise ProposalError(no_longer_waiting_note(proposal))
    with transaction.atomic():
        proposal.decide(ProposalDecision.WITHDRAWN, actor=actor)
        proposal.withdrawal_note = note
        proposal.withdrawn_by_team = by_the_team
        proposal.save(update_fields=["withdrawal_note", "withdrawn_by_team"])
        ActivityLog.record(
            proposal.conference,
            "proposal.withdrawn",
            target=proposal.presenter,
            actor=actor,
            message=proposal.session.title,
            presenter_id=proposal.presenter_id,
            proposal_id=proposal.pk,
            by_the_team=by_the_team,
        )
    return proposal


def resubmit_proposal(proposal, actor=None, presenter=None):
    """Send a withdrawn proposal back for an answer.

    It counts as a new arrival: the submitted date moves, the cap applies
    again, and the organizers hear about it the way they do for any
    proposal.

    Any speaker who was on it can send it (``presenter``, the proposer when
    not given), and becomes its proposer. Everyone else who was on it and
    did not withdraw is back on it with them, without accepting again, and
    is told. Whoever withdrew stays off, as does someone an organizer took
    off the session. Someone who accepted the invitation to it while it
    was withdrawn stays too, as a co-presenter.
    """
    with transaction.atomic():
        # Under the lock: two of its speakers sending at once, or a double
        # click, would otherwise both send it.
        _lock_session(proposal.session)
        proposal.refresh_from_db()
        if not proposal.is_withdrawn:
            raise ProposalError("Only a withdrawn proposal can be sent again.")
        presenter = presenter or proposal.presenter
        if (
            not Proposal.objects.filter(pk=proposal.pk)
            .sendable_again_by(presenter)
            .exists()
        ):
            raise ProposalError(
                "You joined this proposal after it was withdrawn, so it is "
                "not yours to send again."
            )
        _refuse_when_full(presenter, "Withdraw one to send this again.")
        now = timezone.now()
        taken_from = (
            proposal.presenter if proposal.presenter_id != presenter.pk else None
        )
        # Its proposer withdrew it as the last speaker, unless the team
        # withdrew it for everyone.
        withdrew_it = None if proposal.withdrawn_by_team else proposal.presenter_id
        put_back = []
        for link in proposal.session.session_presenters.all():
            said_yes_at = link.agreed_at or link.confirmed_at
            if link.presenter_id == presenter.pk:
                link.withdrew_at = None
                link.withdrawal_message = ""
                link.left_off_on_resend = False
            elif link.presenter_id == proposal.presenter_id or (
                # Dating a late joiner's yes back would let them send it
                # next time.
                said_yes_at
                and (
                    link.withdrew_at
                    or not proposal.decided_at
                    or said_yes_at <= proposal.decided_at
                )
            ):
                link.agreed_at = said_yes_at or proposal.submitted_at
                if link.withdrew_at and not link.left_off_on_resend:
                    pass
                elif link.presenter_id == withdrew_it:
                    # They withdrew, with the whole proposal: now that it
                    # is someone else's, their link says so, with the note.
                    link.withdrew_at = proposal.decided_at or now
                    link.withdrawal_message = proposal.withdrawal_note
                    link.left_off_on_resend = False
                else:
                    # They did not withdraw, even if an earlier resend left
                    # them off: they are back on it, and told.
                    link.withdrew_at = None
                    link.withdrawal_message = ""
                    link.left_off_on_resend = False
                    put_back.append(link.presenter_id)
            else:
                continue
            link.save(
                update_fields=[
                    "agreed_at",
                    "withdrew_at",
                    "withdrawal_message",
                    "left_off_on_resend",
                ]
            )
        proposal.presenter = presenter
        proposal.decision = ProposalDecision.PENDING
        proposal.decided_at = None
        proposal.decided_by = None
        proposal.withdrawal_note = ""
        proposal.withdrawn_by_team = False
        proposal.submitted_at = timezone.now()
        proposal.save(
            update_fields=[
                "presenter",
                "decision",
                "decided_at",
                "decided_by",
                "withdrawal_note",
                "withdrawn_by_team",
                "submitted_at",
                "modified_date",
            ]
        )
        entry = ActivityLog.record(
            proposal.conference,
            "proposal.resubmitted",
            target=proposal.session,
            actor=actor,
            message=proposal.session.title,
            presenter_id=presenter.pk,
            proposal_id=proposal.pk,
            previous_presenter_id=taken_from.pk if taken_from else None,
            put_back_presenter_ids=put_back,
        )
        transaction.on_commit(
            lambda: enqueue(send_proposal_received_email_task, proposal.pk, put_back)
        )
        for presenter_id in put_back:
            transaction.on_commit(
                lambda presenter_id=presenter_id: enqueue(
                    send_proposal_resubmitted_email_task,
                    proposal.pk,
                    presenter_id,
                    entry.pk,
                )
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
    session = proposal.session
    with transaction.atomic():
        # Under the lock: a speaker coming off it at the same moment may
        # have handed it to someone else, or withdrawn it.
        _lock_session(session)
        proposal.refresh_from_db()
        if not proposal.can_be_approved:
            raise ProposalError("That proposal cannot be approved as it stands.")
        presenter = proposal.presenter
        was_rejected = proposal.is_rejected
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
    """No, kindly and without a reason: the answer the user asked for,
    emailed to the proposer and to each co-presenter on it.

    The rows stay. The proposer can still read what they sent, and the
    organizers have a record of an answer given.
    """
    with transaction.atomic():
        # Under the lock, as approving is: a speaker coming off it at the
        # same moment may have handed it to someone else, or withdrawn it.
        _lock_session(proposal.session)
        proposal.refresh_from_db()
        if not proposal.is_pending:
            raise ProposalError(no_longer_waiting_note(proposal))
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
        # And everyone presenting it with them, one email each.
        for link in proposal_co_presenters(proposal):
            if link.presenter.email:
                transaction.on_commit(
                    lambda presenter_id=link.presenter_id: enqueue(
                        send_proposal_rejected_email_task, proposal.pk, presenter_id
                    )
                )
    return proposal
