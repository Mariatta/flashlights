"""Email rendering for the speaker portal.

Kept apart from ``services`` so the Celery tasks can import it without a
cycle: services enqueue tasks, tasks send emails, emails import neither.
"""

import logging
from datetime import timedelta

from django.conf import settings
from django.contrib.sites.models import Site
from django.core import signing
from django.urls import reverse
from django.utils import timezone
from django.utils.text import get_text_list

from common.markdown_emails import MarkdownEmailRenderer, add_email_chrome
from common.models import SentEmail, SentEmailStatus
from common.permissions import users_with_perm
from common.send_emails import send_email

from .constants import (
    MANAGE_PROGRAM,
    SPEAKER_EMAIL_STATES,
    VIEW_MEDIA,
    AnswerVisibility,
    QuestionKind,
    SessionStatus,
)
from .models import MediaAsset, ProposalAnswer, ScheduleSlot, SpeakerSettings
from .people import user_label
from .questions import speaker_questions
from .rooms import Locations

INVITATION_SALT = "speakers.invitation"
INVITATION_TEMPLATE = "emails/speakers/invitation.md"
ACCEPTED_TEMPLATE = "emails/speakers/accepted.md"
INVITED_TO_PROPOSE_TEMPLATE = "emails/speakers/invited_to_propose.md"
INVITATION_DECLINED_TEMPLATE = "emails/speakers/invitation_declined.md"
INVITATION_DECLINE_RECORDED_TEMPLATE = "emails/speakers/invitation_decline_recorded.md"
PROPOSAL_RECEIVED_TEMPLATE = "emails/speakers/proposal_received.md"
PROPOSAL_APPROVED_TEMPLATE = "emails/speakers/proposal_approved.md"
PROPOSAL_AGREED_TEMPLATE = "emails/speakers/proposal_agreed.md"
PROPOSAL_REJECTED_TEMPLATE = "emails/speakers/proposal_rejected.md"
PROPOSAL_PRESENTER_WITHDREW_TEMPLATE = (
    "emails/speakers/proposal_presenter_withdrew_for_organizers.md"
)
PROPOSAL_WITHDRAWN_BY_TEAM_TEMPLATE = "emails/speakers/proposal_withdrawn_by_team.md"
PROPOSAL_WITHDRAWAL_CONFIRMED_TEMPLATE = (
    "emails/speakers/proposal_withdrawal_confirmed.md"
)
PROPOSAL_HANDED_OVER_TEMPLATE = "emails/speakers/proposal_handed_over.md"
PROPOSAL_RESUBMITTED_TEMPLATE = "emails/speakers/proposal_resubmitted.md"
SESSION_CANCELLED_TEMPLATE = "emails/speakers/session_cancelled.md"
WITHDRAWAL_CONFIRMED_TEMPLATE = "emails/speakers/withdrawal_confirmed.md"
PRESENTER_WITHDREW_TEMPLATE = "emails/speakers/presenter_withdrew_for_organizers.md"
SESSION_RESTORED_TEMPLATE = "emails/speakers/session_restored.md"
# The web and the worker keep their own clocks.
RECORD_CLOCK_SLACK = timedelta(minutes=1)
# Stands in for the signed token in a preview of an email not yet sent.
PREVIEW_LINK_PLACEHOLDER = "personal-link"


logger = logging.getLogger(__name__)


def signed_invitation_token(invitation):
    """The opaque value that goes in the invitation URL."""
    return signing.dumps(
        {"i": invitation.pk, "t": invitation.token}, salt=INVITATION_SALT
    )


def absolute_url(path):
    """An absolute link for an email: the current Site's domain, over https
    except for a DEBUG server (local maildev links must be http).

    Reads the Site row directly rather than through ``get_current()``, whose
    per-process cache would keep a Celery worker on the old domain after
    ``set_site_domain`` runs in another process.
    """
    scheme = "http" if settings.DEBUG else "https"
    domain = Site.objects.get(pk=settings.SITE_ID).domain
    return f"{scheme}://{domain}{path}"


def invitation_url(invitation):
    return absolute_url(
        reverse("speakers:invitation", args=[signed_invitation_token(invitation)])
    )


def invitation_subject(invitation, conference):
    if invitation.named_by_id is not None:
        # From a speaker, about a proposal the team has not answered: it
        # must not read as the event's own invitation.
        subject = (
            f"{settings.ACCOUNT_EMAIL_SUBJECT_PREFIX}You were invited to "
            f"collaborate on a proposal for {conference.name}"
        )
    else:
        subject = (
            f"{settings.ACCOUNT_EMAIL_SUBJECT_PREFIX}You're invited to "
            f"{conference.name}"
        )
    if invitation.session is not None:
        subject += f": {invitation.session.title}"
    return subject


def invitation_context(invitation, *, conference, accept_url, expires_at):
    session, named_by = invitation.session, invitation.named_by
    # When a speaker named them as a co-presenter, that speaker typed the
    # names and the title, to someone who did not ask for the email: they
    # are shown as words (``as_written``), so no markup of theirs becomes a
    # link. What they typed is not checked beyond that.
    shown = as_written if named_by is not None else str
    return {
        "invitation": invitation,
        "presenter": invitation.presenter,
        "recipient_name": shown(invitation.presenter.display_name),
        "session": session,
        "session_title": shown(session.title) if session is not None else "",
        "named_by_name": shown(named_by.display_name) if named_by is not None else "",
        "conference": conference,
        "accept_url": accept_url,
        "expires_at": expires_at,
        # Who signs the personal message; a resend by the system has nobody.
        "sender": (
            user_label(invitation.invited_by)
            if invitation.invited_by is not None
            else "the organizing team"
        ),
    }


def email_recorded(template, since, **about):
    """Whether an email of this kind, about these records, already has a
    successful record from the action stamped at ``since``.

    Every email task that is acknowledged late can run twice (a worker that
    dies after the mail server accepted the message is given the task back),
    so each asks this before sending. ``about`` names the digest keys the
    email's context carries (``common.send_emails.DIGEST_KEYS``), and
    ``since`` is when the action it answers happened, so a record of an
    earlier action for the same records does not count.

    A record counts only if it is no older than ``since``, with no allowance
    for clock skew. Maintenance > Invitations forgives a minute (a wrong
    "recorded" only hides a row there), but here a wrong "recorded" would
    skip a real email: a resend made within a minute of the last send would
    find the last send's record and never go out. A worker whose clock runs
    behind can only cause a harmless second copy.
    """
    if since is None:
        return False
    keyed = {f"context_digest__{key}": row.pk for key, row in about.items()}
    return SentEmail.objects.filter(
        template=template,
        status=SentEmailStatus.SENT,
        sent_at__gte=since,
        **keyed,
    ).exists()


def invitation_email_recorded(invitation):
    """Whether the current send of this invitation already went out."""
    return email_recorded(
        INVITATION_TEMPLATE, invitation.sent_at, invitation=invitation
    )


def acceptance_template(invitation):
    """The email that follows accepting: the welcome for a session, and the
    account with the way to the proposal form for an invitation to the
    conference in general."""
    if invitation.session_id is None:
        return INVITED_TO_PROPOSE_TEMPLATE
    return ACCEPTED_TEMPLATE


def acceptance_email_recorded(invitation):
    """Whether this acceptance's email already went out. Its context
    carries no invitation, so the record is matched by presenter."""
    return email_recorded(
        acceptance_template(invitation),
        invitation.accepted_at,
        presenter=invitation.presenter,
    )


def proposal_reply_recorded(proposal, template, presenter=None):
    """Whether the reply to this proposal's decision already went out, to
    its proposer or to the co-presenter given."""
    return email_recorded(
        template,
        proposal.decided_at,
        presenter=presenter or proposal.presenter,
        session=proposal.session,
    )


def proposal_agreed_email_recorded(invitation):
    """Whether the note that follows saying yes to a proposal went out."""
    return email_recorded(
        PROPOSAL_AGREED_TEMPLATE,
        invitation.accepted_at,
        presenter=invitation.presenter,
        session=invitation.session,
    )


def invitation_decline_recorded(invitation, template):
    """Whether this decline's email of the given kind already went out."""
    return email_recorded(template, invitation.declined_at, invitation=invitation)


def invitation_sender(invitation):
    """Who is told that an invitation was declined: whoever made it.

    The speaker who named the person as a co-presenter, else the organizer
    who invited them. Returns their name, their address and how the email's
    record is filed (under the speaker or under the account), or None when
    there is nobody to tell: an invitation with no sender on record, or one
    whose sender has no address or an account that was closed.
    """
    named_by, invited_by = invitation.named_by, invitation.invited_by
    if named_by is not None:
        if not named_by.email:
            return None
        return named_by.display_name, named_by.email, {"presenter": named_by}
    if invited_by is None or not invited_by.is_active or not invited_by.email:
        return None
    return user_label(invited_by), invited_by.email, {"user": invited_by}


def declined_invitation_context(invitation):
    """What both emails about a decline say: who declined, and what."""
    session = invitation.session
    # The name is the declining person's own and the title a proposer's:
    # both are shown as words (``as_written``) whoever made the invitation,
    # so no markup of theirs becomes a link in the sender's inbox.
    return {
        "invitation": invitation,
        "declined_by_name": as_written(invitation.presenter.display_name),
        "session": session,
        "session_title": as_written(session.title) if session is not None else "",
        "named": invitation.named_by_id is not None,
        "conference": invitation.conference,
    }


def declined_invitation_subject(invitation, opening):
    """``opening``, then which invitation: the session's title, or the
    event for an invitation to propose."""
    subject = f"{settings.ACCOUNT_EMAIL_SUBJECT_PREFIX}{opening}"
    if invitation.session is not None:
        return f"{subject}: {invitation.session.title}"
    return f"{subject} to {invitation.conference.name}"


def send_invitation_declined_email(invitation):
    """Tell whoever made the invitation that it was declined. Returns the
    record, or None when there is nobody to tell."""
    sender = invitation_sender(invitation)
    if sender is None:
        return None
    name, email, filed_under = sender
    context = declined_invitation_context(invitation)
    context["sender_name"] = as_written(name)
    return send_email(
        declined_invitation_subject(
            invitation, f"{invitation.presenter.display_name} declined your invitation"
        ),
        [email],
        markdown_template=INVITATION_DECLINED_TEMPLATE,
        context=context,
        reply_to=team_reply_to(invitation.conference),
        **filed_under,
    )


def send_invitation_decline_recorded_email(invitation):
    """A short record, for the person who declined, that they did."""
    return send_email(
        declined_invitation_subject(invitation, "You declined the invitation"),
        [invitation.sent_to or invitation.presenter.email],
        markdown_template=INVITATION_DECLINE_RECORDED_TEMPLATE,
        context=declined_invitation_context(invitation),
        presenter=invitation.presenter,
        reply_to=team_reply_to(invitation.conference),
    )


def send_invitation_email(invitation):
    """Render and send the invitation email, text and HTML parts.

    The accept link is the presenter's credential (opening it signs them
    in), so it is withheld from the sent-email record that maintainers read.
    """
    accept_url = invitation_url(invitation)
    return send_email(
        invitation_subject(invitation, invitation.conference),
        [invitation.presenter.email],
        markdown_template=INVITATION_TEMPLATE,
        context=invitation_context(
            invitation,
            conference=invitation.conference,
            accept_url=accept_url,
            expires_at=invitation.expires_at,
        ),
        secrets=[accept_url],
        reply_to=team_reply_to(invitation.conference),
    )


def render_invitation_preview(invitation):
    """The invitation email as the presenter will read it, for the sender.

    Works on an unsaved draft: the accept link is a placeholder (a real token
    is only minted when the email goes out) and the expiry is what a link
    issued now would get. Returns the recipient, the subject and the
    sanitized HTML body, wrapper included, exactly as ``send_email`` builds
    it.
    """
    conference = invitation.presenter.conference
    context = invitation_context(
        invitation,
        conference=conference,
        accept_url=absolute_url(
            reverse("speakers:invitation", args=[PREVIEW_LINK_PLACEHOLDER])
        ),
        expires_at=timezone.now() + type(invitation).TOKEN_MAX_AGE,
    )
    add_email_chrome(context)
    context["preview"] = True
    renderer = MarkdownEmailRenderer()
    body = renderer.render_template(INVITATION_TEMPLATE, context)
    return {
        "recipient": invitation.presenter.email,
        "subject": invitation_subject(invitation, conference),
        "html": renderer.markdown_to_html(body),
    }


FENCE = "`" * 3  # a note may not close the code block it is shown in

# What turns text into a link, an image, a code span or raw HTML. Emphasis
# is left alone: a slanted word in an organizer's inbox is not the problem,
# a clickable "Approve now" pointing somewhere else is.
MARKUP_CHARS = str.maketrans({ch: "\\" + ch for ch in "\\`[]<>!"})


def as_written(value):
    """Presenter-typed text, shown to organizers as typed.

    The co-presenter note is fenced for the same reason (no links,
    headings or markup of theirs reach the organizers); a title and a name
    are read inline, so they are escaped instead of fenced.
    """
    return (value or "").translate(MARKUP_CHARS)


def organizer_inbox(conference, presenter=None):
    """Where organizer-facing mail for this edition goes.

    The team's own address when they have set one: a proposal is work for
    whoever runs the program. With the field blank it falls back to the
    accounts that hold ``speakers.manage_program``, so nothing sits unread
    in the queue while nobody is told.
    """
    settings_row = SpeakerSettings.objects.filter(conference=conference).first()
    if settings_row and settings_row.organizers_email:
        emails = {settings_row.organizers_email}
        # The liaison is this presenter's person, not part of the team
        # address, so they are told either way.
        if presenter is not None and presenter.liaison_email:
            emails.add(presenter.liaison_email)
        return sorted(emails)
    return organizer_recipients(presenter)


def team_reply_to(conference):
    """Where a speaker's reply to the portal goes: the team address set in
    this edition's speaker settings (``organizers_email``), else the
    edition's reply-to address.

    Unlike ``organizer_inbox`` it never falls back to staff accounts, whose
    addresses are personal: with both blank it returns nothing and the
    reply goes to ``DEFAULT_FROM_EMAIL``, as for any other portal email.
    """
    settings_row = SpeakerSettings.objects.filter(conference=conference).first()
    if settings_row and settings_row.organizers_email:
        return [settings_row.organizers_email]
    return conference.reply_to


def organizer_recipients(presenter=None):
    """Organizer inboxes: everyone who manages the program, plus the
    presenter's liaison."""
    users = users_with_perm(MANAGE_PROGRAM)
    emails = {user.email for user in users if user.email}
    if presenter is not None and presenter.liaison_email:
        emails.add(presenter.liaison_email)
    return sorted(emails)


def send_copresenter_suggestion_email(presenter, session, name, email, note):
    """Tell the organizers a presenter suggested someone for their session."""
    recipients = organizer_inbox(session.conference, presenter)
    if not recipients:
        return 0
    context = {
        "presenter": presenter,
        "session": session,
        "title": as_written(session.title),
        "proposer": as_written(presenter.display_name),
        "suggested_name": as_written(name),
        "suggested_email": as_written(email),
        # Presenter-written text goes into the email as a literal block:
        # no links, headings or markup of theirs reach the organizers.
        "note": note.replace(FENCE, "'" * 3).strip(),
        "session_url": absolute_url(session.get_absolute_url()),
    }
    # One message per organizer, as the sponsorship emails do, so a liaison
    # does not see every staff address.
    for recipient in recipients:
        send_email(
            f"{settings.ACCOUNT_EMAIL_SUBJECT_PREFIX}Co-presenter suggested for "
            f"{session.title}",
            [recipient],
            markdown_template="emails/speakers/copresenter_suggestion.md",
            context=context,
        )
    return len(recipients)


def send_acceptance_email(invitation, taking_proposals=False):
    """After accepting: account details and how to sign in, then the
    sessions they are confirmed on and what comes next, or, for an
    invitation to the conference in general, where to propose a session."""
    presenter = invitation.presenter
    general = invitation.session_id is None
    subject = (
        f"Your account for {invitation.conference.name} is ready"
        if general
        else f"Welcome aboard, {presenter.display_name}!"
    )
    send_email(
        f"{settings.ACCOUNT_EMAIL_SUBJECT_PREFIX}{subject}",
        [presenter.email],
        markdown_template=acceptance_template(invitation),
        context={
            "presenter": presenter,
            "user": presenter.user,
            "conference": invitation.conference,
            "sessions": list(
                presenter.session_presenters.filter(confirmed_at__isnull=False)
                .select_related("session")
                .order_by("session__title")
            ),
            "proposals_open": taking_proposals,
            "propose_url": absolute_url(reverse("speakers:propose")),
            "login_url": absolute_url(reverse("account_login")),
            "password_url": absolute_url(reverse("account_set_password")),
            "dashboard_url": absolute_url(reverse("speakers:my_dashboard")),
        },
        reply_to=team_reply_to(invitation.conference),
    )


UPLOAD_NOTICE_TEMPLATE = "emails/speakers/upload_notice.md"


def upload_notice_recorded(asset):
    """Whether this upload's notice already went out: a record of this
    template about this asset, no older than the asset itself."""
    return email_recorded(UPLOAD_NOTICE_TEMPLATE, asset.creation_date, asset=asset)


SCHEDULE_UPDATE_TEMPLATE = "emails/speakers/schedule_update.md"


def schedule_update_recorded(presenter, published_at):
    """Whether this publish's update already reached this presenter."""
    return email_recorded(SCHEDULE_UPDATE_TEMPLATE, published_at, presenter=presenter)


def send_schedule_update_email(presenter, session_changes, published_at):
    """The schedule was published and this presenter's sessions moved on
    it (design §10.1): one email listing their placed, moved and removed
    sessions, times in their own timezone. Returns the record.
    """
    lines = []
    places = None  # the edition's Locations, read once for every line
    for session, _ in session_changes:
        # Worded from the snapshot as it stands NOW, not as it stood at
        # publish time: a later publish may have put a removed session
        # back before this email went out (review of #461).
        row = getattr(session, "published_slot", None)
        if row is None:
            lines.append(
                {
                    "title": session.title,
                    "when": "",
                    "removed": True,
                    # The cancellation sent its own email; this line must
                    # agree with it and not promise a new time.
                    "cancelled": session.status == SessionStatus.CANCELLED,
                }
            )
            continue
        start = row.start_utc.astimezone(presenter.tzinfo)
        end = row.end_utc.astimezone(presenter.tzinfo)
        # The room with its venue, else the venue of the slot's day.
        if places is None:
            places = Locations(session.conference)
        where = places(row.start_utc, row.room if row.room_id else None).replace(
            "All rooms", "all rooms"
        )
        lines.append(
            {
                "title": session.title,
                "when": (
                    f"{start:%A %d %B}, {start:%H:%M}–{end:%H:%M} "
                    f"({presenter.display_timezone}) · {where}"
                ),
                "removed": False,
            }
        )
    return send_email(
        f"{settings.ACCOUNT_EMAIL_SUBJECT_PREFIX}The event schedule was updated",
        [presenter.email],
        markdown_template=SCHEDULE_UPDATE_TEMPLATE,
        context={
            # The row itself rides along for the record's context digest,
            # which is what schedule_update_recorded keys the resend
            # guard on.
            "presenter": presenter,
            "presenter_name": presenter.display_name,
            "lines": lines,
            "schedule_url": absolute_url(reverse("speakers:my_schedule")),
        },
        conference=presenter.conference,
        presenter=presenter,
        user=presenter.user,
    )


def upload_notice_recipients(conference, presenter):
    """Who hears that a speaker uploaded, and whether they can fetch the
    file: their liaison; without one the team address; without that the
    accounts that see session files, who are the ones waiting for it. Only
    when nobody sees session files does it fall back to whoever manages
    the program, who finds the file listed and cannot fetch it, so the
    email is worded for that."""
    if presenter.liaison_email:
        return [presenter.liaison_email], True
    team = (
        SpeakerSettings.objects.filter(conference=conference)
        .values_list("organizers_email", flat=True)
        .first()
    )
    if team:
        return [team], True
    viewers = sorted({u.email for u in users_with_perm(VIEW_MEDIA) if u.email})
    if viewers:
        return viewers, True
    return organizer_recipients(), False


def send_upload_notice_email(asset, presenter):
    """A speaker's upload just completed: tell their liaison, or the team
    when they have none (design §13.2, task 5.12). The length is probed on
    the media queue after this goes out, so the email says the page will
    show it. Recorded against the session; a reply goes to the speaker.

    With no liaison, no team address and no staff account that has an
    address, there is nobody to tell: nothing is sent, nothing is recorded
    as sent, and the gap is logged. Returns the record, or None then.
    """
    session = asset.session
    liaison = presenter.liaison_email
    recipients, can_fetch = upload_notice_recipients(session.conference, presenter)
    if not recipients:
        logger.warning(
            "Upload notice for asset %s on session %s has nobody to go to: no "
            "liaison, no organizers address, no staff address",
            asset.pk,
            session.slug,
        )
        return None
    # The version this one replaced: the highest below it still on the
    # line, which is the row record_asset just superseded. Not version - 1,
    # which after a deletion by hand would name a version long gone.
    earlier = (
        MediaAsset.objects.filter(
            session=session,
            kind=asset.kind,
            language=asset.language,
            variant=asset.variant,
            version__lt=asset.version,
        )
        .order_by("-version")
        .values_list("version", flat=True)
        .first()
    )
    return send_email(
        f"{settings.ACCOUNT_EMAIL_SUBJECT_PREFIX}{presenter.display_name} "
        f"uploaded a video for {session.title}",
        recipients,
        markdown_template=UPLOAD_NOTICE_TEMPLATE,
        context={
            "presenter": presenter,
            "session": session,
            "conference": session.conference,
            "asset": asset,
            "previous": earlier,
            "to_liaison": bool(liaison),
            "can_fetch": can_fetch,
            "files_url": absolute_url(session.get_absolute_url() + "#files"),
            "board_url": absolute_url(reverse("speakers:checklist_board")),
        },
        reply_to=[presenter.email] if presenter.email else None,
    )


def presenter_email_context(presenter):
    """The common preface for emails to a presenter: what to call them and
    their sessions, each with the scheduled time in their timezone, if any.

    A session that is not on the program carries a ``state`` word instead
    (waiting for an answer, withdrawn, cancelled), the same words as the
    speaker's dashboard. Someone who is off a session that goes on without
    them reads that instead. A proposal that was not accepted is left out.
    """
    links = [
        link
        for link in presenter.session_presenters.select_related(
            "session",
            "session__kind",
            "session__published_slot",
            "session__proposal",
            "role",
        ).order_by("session__title")
        if link.session.status != SessionStatus.REJECTED
    ]
    # Each role carries the word to call its people by (PresenterRole.
    # email_word), so a new role an organizer adds reads properly too.
    roles = {link.role.email_word or "speaker" for link in links}
    sessions = []
    for link in links:
        slot = getattr(link.session, "published_slot", None)
        sessions.append(
            {
                "title": link.session.title,
                "kind": link.session.kind.name,
                "role": link.role.name.lower(),
                "starts": slot.start_utc.astimezone(presenter.tzinfo) if slot else None,
                "state": (
                    # While the session goes on with the others, what they
                    # are told is that they are off it. Cancelled is said
                    # of everyone, as on their pages.
                    link.withdrew_email_state
                    if link.has_withdrawn
                    and link.session.status != SessionStatus.CANCELLED
                    else SPEAKER_EMAIL_STATES.get(link.session.speaker_state)
                ),
            }
        )
    return {
        "presenter": presenter,
        "role_word": roles.pop() if len(roles) == 1 else "speaker",
        "sessions": sessions,
        "dashboard_url": absolute_url(reverse("speakers:my_dashboard")),
    }


# ---- Proposals --------------------------------------------------------------


#: The session's own written fields, as the proposal copy prints them.
PROPOSAL_SECTIONS = (
    ("summary_md", "Summary"),
    ("outline_md", "Outline"),
    ("prerequisites_md", "Prerequisites"),
    ("audience_md", "Audience"),
)


def as_typed(value):
    """Text from a form, trimmed, with the browser's line endings made plain."""
    return (value or "").replace("\r\n", "\n").strip()


def proposal_copy(session):
    """What the proposer wrote about the session, for the receipt.

    Short facts (kind, level, language, duration) and the Markdown sections,
    blanks left out. The team's internal notes are not the speaker's and
    stay out.
    """
    facts = [("Kind", session.kind.name)]
    if session.level:
        facts.append(("Level", session.get_level_display()))
    if session.language:
        facts.append(("Language", session.language))
    if session.duration_minutes:
        facts.append(("Duration", f"{session.duration_minutes} minutes"))
    sections = [
        {"label": label, "text": as_typed(getattr(session, field))}
        for field, label in PROPOSAL_SECTIONS
    ]
    return {
        "facts": [{"label": label, "value": value} for label, value in facts],
        "sections": [section for section in sections if section["text"]],
    }


def copied_answers(answers):
    """Answers for the proposal copy: only those to public questions, so
    nothing asked for the organizers' or reviewers' eyes alone (access
    needs, travel) sits in an inbox. A long answer is the speaker's own
    writing and is kept as typed; the rest are read inline as words."""
    copied = []
    for answer in answers:
        if answer.question.visibility != AnswerVisibility.PUBLIC or answer.is_blank:
            continue
        long_text = answer.question.kind == QuestionKind.LONG_TEXT
        copied.append(
            {
                "label": answer.question.label,
                "text": (
                    as_typed(answer.display)
                    if long_text
                    else as_written(answer.display)
                ),
                "verbatim": long_text,
            }
        )
    return copied


def send_proposal_received_email(proposal, told_otherwise=()):
    """At submission: a copy of the proposal to everyone on it, and a nudge
    to the organizers. On it means the proposer and the co-presenters who
    have accepted: someone only invited has the invitation email, and gets
    no copy of a proposal they have not said yes to. ``told_otherwise`` are
    the presenters (by id) a proposal sent again was put back with: they
    are on it, and hear of it in an email of their own."""
    presenter, session = proposal.presenter, proposal.session
    context = {
        "presenter": presenter,
        "conference": proposal.conference,
        "session": session,
        "proposals_url": absolute_url(reverse("speakers:my_proposals")),
    }
    # The proposer first, then anyone else on the session, without those
    # who came off the proposal: they are not on it, and are not told so.
    others = [
        link
        for link in session.session_presenters.select_related("presenter")
        if link.presenter_id != presenter.pk and not link.has_withdrawn
    ]
    presenters = [presenter] + [link.presenter for link in others]
    accepted = {
        link.presenter_id for link in others if link.agreed_at or link.confirmed_at
    }
    copy = proposal_copy(session)
    # Who is on it, proposer first, so every copy shows the whole line-up.
    copy["facts"].insert(
        0,
        {
            "label": "Presenters" if len(presenters) > 1 else "Presenter",
            "value": ", ".join(as_written(p.display_name) for p in presenters),
        },
    )
    session_answers = copied_answers(
        session.question_answers.select_related("question")
    )
    # A speaker question is about the person: each copy carries the
    # recipient's own answers and nobody else's.
    speaker_answers = {}
    for answer in ProposalAnswer.objects.filter(
        presenter__in=presenters
    ).select_related("question"):
        speaker_answers.setdefault(answer.presenter_id, []).append(answer)
    reply_to = team_reply_to(proposal.conference)
    receiving = [presenter] + [
        p for p in presenters if p.pk in accepted and p.pk not in told_otherwise
    ]
    for recipient in receiving:
        answers = session_answers + copied_answers(
            speaker_answers.get(recipient.pk, [])
        )
        is_proposer = recipient.pk == presenter.pk
        # Someone else sent it: "your proposal" would read as theirs alone.
        subject = (
            "We have your proposal"
            if is_proposer
            else "You are a co-presenter on a proposal"
        )
        send_email(
            f"{settings.ACCOUNT_EMAIL_SUBJECT_PREFIX}{subject}: {session.title}",
            [recipient.email],
            markdown_template=PROPOSAL_RECEIVED_TEMPLATE,
            context={
                **context,
                **copy,
                "presenter": recipient,
                "is_proposer": is_proposer,
                "title": as_written(session.title),
                "answers": answers,
            },
            verbatim=[section["text"] for section in copy["sections"]]
            + [answer["text"] for answer in answers if answer["verbatim"]],
            reply_to=reply_to,
        )
    # With the presenter: an edition's team address does not include this
    # proposer's liaison, and the liaison is their person.
    recipients = organizer_inbox(proposal.conference, presenter)
    if recipients:
        send_email(
            f"{settings.ACCOUNT_EMAIL_SUBJECT_PREFIX}New session proposal: "
            f"{session.title}",
            recipients,
            markdown_template="emails/speakers/proposal_for_organizers.md",
            context={
                **context,
                "review_url": absolute_url(reverse("speakers:proposal_queue")),
                # Their words, shown as words: see ``as_written``.
                "title": as_written(session.title),
                "proposer": as_written(presenter.display_name),
            },
        )
    return len(recipients) + len(receiving)


def proposal_standing_note(proposal):
    """Where a proposal stands, for someone who has just joined it: an
    invitation to it still works after it was answered or withdrawn, and
    they are told which on the way in."""
    if proposal is not None and proposal.is_withdrawn:
        return "It has since been withdrawn."
    if proposal is not None and proposal.is_rejected:
        return "It was not accepted for this edition."
    return "The team has yet to decide on it."


def send_proposal_agreed_email(invitation):
    """After saying yes to a session that is still a proposal: they are on
    it, how to sign in again, and where it stands (not answered yet, or
    since turned down or withdrawn)."""
    presenter, session = invitation.presenter, invitation.session
    proposal = getattr(session, "proposal", None)
    send_email(
        f"{settings.ACCOUNT_EMAIL_SUBJECT_PREFIX}You are on the proposal: "
        f"{session.title}",
        [presenter.email],
        markdown_template=PROPOSAL_AGREED_TEMPLATE,
        context={
            "presenter": presenter,
            "user": presenter.user,
            "conference": invitation.conference,
            "session": session,
            "proposer": proposal.presenter if proposal is not None else None,
            "standing": proposal_standing_note(proposal),
            "login_url": absolute_url(reverse("account_login")),
        },
        reply_to=team_reply_to(invitation.conference),
    )


def send_proposal_approved_email(proposal, presenter=None):
    """Yes. The onboarding email, for someone who already has an account:
    the proposer, or a co-presenter who agreed to the proposal."""
    presenter, session = presenter or proposal.presenter, proposal.session
    send_email(
        f"{settings.ACCOUNT_EMAIL_SUBJECT_PREFIX}Your session is in: "
        f"{session.title}",
        [presenter.email],
        markdown_template=PROPOSAL_APPROVED_TEMPLATE,
        context={
            "presenter": presenter,
            "conference": proposal.conference,
            "session": session,
            "session_url": absolute_url(
                reverse("speakers:my_session_detail", kwargs={"slug": session.slug})
            ),
            "dashboard_url": absolute_url(reverse("speakers:my_dashboard")),
            "checklist_url": absolute_url(reverse("speakers:my_checklist")),
        },
        reply_to=team_reply_to(proposal.conference),
    )


def send_proposal_rejected_email(proposal, presenter=None):
    """No. Short, kind, and without a reason, which is what was asked for.
    To the proposer, or to the co-presenter given."""
    presenter = presenter or proposal.presenter
    send_email(
        f"{settings.ACCOUNT_EMAIL_SUBJECT_PREFIX}About your proposal: "
        f"{proposal.session.title}",
        [presenter.email],
        markdown_template=PROPOSAL_REJECTED_TEMPLATE,
        context={
            "presenter": presenter,
            "conference": proposal.conference,
            "session": proposal.session,
            # Who sent it, for someone presenting it with them.
            "proposer": (
                as_written(proposal.presenter.display_name)
                if presenter != proposal.presenter
                else ""
            ),
        },
        reply_to=team_reply_to(proposal.conference),
    )


def send_proposal_presenter_withdrew_notice(
    proposal, presenter, message, withdrawn, new_proposer, remaining
):
    """Tell the team that a speaker came off a proposal nobody has answered
    yet: who, from what, what it did to the proposal and what they wrote.
    Returns the number of recipients."""
    recipients = organizer_inbox(proposal.conference, presenter)
    if not recipients:
        return 0
    session = proposal.session
    send_email(
        f"{settings.ACCOUNT_EMAIL_SUBJECT_PREFIX}A speaker withdrew from a "
        f"proposal: {session.title}",
        recipients,
        markdown_template=PROPOSAL_PRESENTER_WITHDREW_TEMPLATE,
        context={
            "presenter": presenter,
            "conference": proposal.conference,
            "session": session,
            # Their words, shown as words: see ``as_written``.
            "title": as_written(session.title),
            "speaker": as_written(presenter.display_name),
            "withdrawn": withdrawn,
            "new_proposer": (
                as_written(new_proposer.display_name) if new_proposer else ""
            ),
            "remaining": get_text_list(
                [as_written(p.display_name) for p in remaining], "and"
            ),
            # A literal block: no links, headings or markup of theirs
            # reach the organizers.
            "note": message.replace(FENCE, "'" * 3).strip(),
            "session_url": absolute_url(session.get_absolute_url()),
        },
    )
    return len(recipients)


def send_proposal_withdrawal_confirmation_email(
    proposal, presenter, withdrawn, remaining
):
    """To the speaker who came off a proposal: we have it, and what it did.
    ``withdrawn`` says the whole proposal went with them."""
    send_email(
        f"{settings.ACCOUNT_EMAIL_SUBJECT_PREFIX}You have withdrawn from "
        f"{proposal.session.title}",
        [presenter.email],
        markdown_template=PROPOSAL_WITHDRAWAL_CONFIRMED_TEMPLATE,
        context={
            "presenter": presenter,
            "conference": proposal.conference,
            "session": proposal.session,
            "withdrawn": withdrawn,
            "remaining": get_text_list(
                [as_written(p.display_name) for p in remaining], "and"
            ),
            "proposals_url": absolute_url(reverse("speakers:my_proposals")),
        },
        reply_to=team_reply_to(proposal.conference),
    )


def send_proposal_handed_over_email(proposal, presenter, leaving):
    """To the speaker a proposal passed to when its proposer came off it."""
    send_email(
        f"{settings.ACCOUNT_EMAIL_SUBJECT_PREFIX}The proposal is now yours: "
        f"{proposal.session.title}",
        [presenter.email],
        markdown_template=PROPOSAL_HANDED_OVER_TEMPLATE,
        context={
            "presenter": presenter,
            "conference": proposal.conference,
            "session": proposal.session,
            "leaving": as_written(leaving.display_name),
            "proposals_url": absolute_url(reverse("speakers:my_proposals")),
            # The team reads the proposer's answers about themselves next
            # to the proposal. Someone invited to it was never asked.
            "profile_url": (
                absolute_url(reverse("speakers:my_profile"))
                if speaker_questions(proposal.conference).exists()
                else ""
            ),
        },
        reply_to=team_reply_to(proposal.conference),
    )


def send_proposal_resubmitted_email(proposal, presenter, sender):
    """To a speaker put back on a withdrawn proposal someone else sent
    again. Only someone with an account is pointed at My proposals."""
    send_email(
        f"{settings.ACCOUNT_EMAIL_SUBJECT_PREFIX}Proposal resubmitted: "
        f"{proposal.session.title}",
        [presenter.email],
        markdown_template=PROPOSAL_RESUBMITTED_TEMPLATE,
        context={
            "presenter": presenter,
            "conference": proposal.conference,
            "session": proposal.session,
            "sender": as_written(sender.display_name),
            "proposals_url": (
                absolute_url(reverse("speakers:my_proposals"))
                if presenter.user_id
                else ""
            ),
        },
        reply_to=team_reply_to(proposal.conference),
    )


def send_proposal_withdrawn_by_team_email(proposal, presenter, by=None):
    """To one speaker on a proposal withdrawn for everyone: by the team,
    or by its proposer (``by``). Only someone with an account is pointed
    at My proposals."""
    send_email(
        f"{settings.ACCOUNT_EMAIL_SUBJECT_PREFIX}Your proposal was withdrawn: "
        f"{proposal.session.title}",
        [presenter.email],
        markdown_template=PROPOSAL_WITHDRAWN_BY_TEAM_TEMPLATE,
        context={
            "presenter": presenter,
            "conference": proposal.conference,
            "session": proposal.session,
            "by": as_written(by.display_name) if by else "",
            "proposals_url": (
                absolute_url(reverse("speakers:my_proposals"))
                if presenter.user_id
                else ""
            ),
        },
        reply_to=team_reply_to(proposal.conference),
    )


def session_notice_recorded(template, entry, presenter, session):
    """Whether this speaker already has the email for this cancellation or
    restore. The activity entry is the action, so its time is the anchor: a
    session cancelled, restored and cancelled again mails each time."""
    return email_recorded(
        template, entry.creation_date, presenter=presenter, session=session
    )


def send_session_cancelled_email(session, presenter, note=""):
    """The session is off the program. One speaker, told at once rather
    than by the next schedule update, with the organizer's note if any."""
    send_email(
        f"{settings.ACCOUNT_EMAIL_SUBJECT_PREFIX}Your session was cancelled: "
        f"{session.title}",
        [presenter.email],
        markdown_template=SESSION_CANCELLED_TEMPLATE,
        context={
            "presenter": presenter,
            "conference": session.conference,
            "session": session,
            "note": note,
            "dashboard_url": absolute_url(reverse("speakers:my_dashboard")),
        },
        reply_to=team_reply_to(session.conference),
    )


def send_session_restored_email(session, presenter, time_removed=False, reopened=0):
    """The session is back on. ``time_removed`` says the time the speakers
    had been shown is gone, so it has none for now; ``reopened`` is how many
    of this speaker's to-dos are open again."""
    send_email(
        f"{settings.ACCOUNT_EMAIL_SUBJECT_PREFIX}Your session is back on: "
        f"{session.title}",
        [presenter.email],
        markdown_template=SESSION_RESTORED_TEMPLATE,
        context={
            "presenter": presenter,
            "conference": session.conference,
            "session": session,
            "time_removed": time_removed,
            "reopened": reopened,
            "session_url": absolute_url(
                reverse("speakers:my_session_detail", kwargs={"slug": session.slug})
            ),
        },
        reply_to=team_reply_to(session.conference),
    )


def send_withdrawal_confirmation_email(session, presenter, cancelled):
    """To the speaker who withdrew: we have it, and what it did.
    ``cancelled`` says they were the last one on it, so it is off the
    program; otherwise the team decides what happens next."""
    send_email(
        f"{settings.ACCOUNT_EMAIL_SUBJECT_PREFIX}You have withdrawn from "
        f"{session.title}",
        [presenter.email],
        markdown_template=WITHDRAWAL_CONFIRMED_TEMPLATE,
        context={
            "presenter": presenter,
            "conference": session.conference,
            "session": session,
            "cancelled": cancelled,
            "dashboard_url": absolute_url(reverse("speakers:my_dashboard")),
        },
        reply_to=team_reply_to(session.conference),
    )


def send_presenter_withdrew_notice(session, presenter, message, cancelled, remaining):
    """Tell the team, and the speaker's liaison, that a speaker withdrew
    from an accepted session, so they can follow up: who, from what, when
    it is scheduled, what it did to the session and what they wrote.
    Returns the number of recipients."""
    recipients = organizer_inbox(session.conference, presenter)
    if not recipients:
        return 0
    slot = (
        ScheduleSlot.objects.filter(session=session)
        .select_related("room", "room__venue")
        .first()
    )
    locations = Locations(session.conference)
    send_email(
        f"{settings.ACCOUNT_EMAIL_SUBJECT_PREFIX}A speaker withdrew: {session.title}",
        recipients,
        markdown_template=PRESENTER_WITHDREW_TEMPLATE,
        context={
            "presenter": presenter,
            "conference": session.conference,
            "session": session,
            # Their words, shown as words: see ``as_written``.
            "title": as_written(session.title),
            "speaker": as_written(presenter.display_name),
            "cancelled": cancelled,
            "remaining": get_text_list(
                [as_written(p.display_name) for p in remaining], "and"
            ),
            "several": len(remaining) > 1,
            "starts": slot.start_utc.astimezone(locations.tz) if slot else None,
            "where": locations(slot.start_utc, slot.room) if slot else "",
            "timezone": str(locations.tz),
            # A literal block, as a co-presenter suggestion's note is: no
            # links, headings or markup of theirs reach the organizers.
            "note": message.replace(FENCE, "'" * 3).strip(),
            "session_url": absolute_url(session.get_absolute_url()),
        },
    )
    return len(recipients)
