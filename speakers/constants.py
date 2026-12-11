"""Enumerations for the speaker portal (design document §8).

Session types and presenter roles are not here: they are rows
(``SessionType``, ``PresenterRole``) seeded per edition by
``speakers.program_types`` so organizers can add to them.
"""

from django.db import models

# Permission labels (design §7.1). Declared on the models' Meta; named here
# so querysets, which the models import, can read them without a cycle.
MANAGE_PROGRAM = "speakers.manage_program"
VIEW_PROGRAM = "speakers.view_program"
ASSIGN_ITEMS = "speakers.assign_checklistitem"
REVIEW_PROPOSALS = "speakers.review_proposal"
PUBLISH_PROGRAM = "speakers.publish_program"
PUBLISH_SESSION_VIDEO = "speakers.publish_session_video"
VIEW_MEDIA = "speakers.view_mediaasset"
ADD_MEDIA = "speakers.add_mediaasset"
CHANGE_MEDIA = "speakers.change_mediaasset"
DELETE_MEDIA = "speakers.delete_mediaasset"
LIAISE_PRESENTERS = "speakers.liaise_presenters"
CHANGE_TEMPLATES = "speakers.change_checklisttemplate"
CHANGE_HANDBOOK = "speakers.change_handbook"
CHANGE_SETTINGS = "speakers.change_speakersettings"

# The schedule editor's grid step: how many minutes one row holds. Any
# whole number of minutes that divides an hour, so every hour starts a
# row; 15 is what every edition had before it was a setting.
SCHEDULE_STEPS = (1, 2, 3, 4, 5, 6, 10, 12, 15, 20, 30, 60)
DEFAULT_SCHEDULE_STEP = 15
# The longest slot the schedule editor places: one day.
MAX_SLOT_MINUTES = 24 * 60
SCHEDULE_STEP_CHOICES = [
    (minutes, f"{minutes} minute" if minutes == 1 else f"{minutes} minutes")
    for minutes in SCHEDULE_STEPS
]


class Delivery(models.TextChoices):
    LIVE = "LIVE", "Live"
    PRE_RECORDED = "PRE_RECORDED", "Pre-recorded"


class SessionStatus(models.TextChoices):
    # A session someone proposed and nobody has looked at yet. It is not a
    # draft: a draft is the organizers' own, a proposal is a request.
    PROPOSED = "PROPOSED", "Proposed"
    DRAFT = "DRAFT", "Draft"
    INVITED = "INVITED", "Invited"
    CONFIRMED = "CONFIRMED", "Confirmed"
    SCHEDULED = "SCHEDULED", "Scheduled"
    PUBLISHED = "PUBLISHED", "Published"
    CANCELLED = "CANCELLED", "Cancelled"
    REJECTED = "REJECTED", "Not accepted"


# Neither is a session the conference has: they never reach the public side,
# the schedule, or a speaker's dashboard.
UNACCEPTED_STATUSES = frozenset({SessionStatus.PROPOSED, SessionStatus.REJECTED})


# Sessions whose slot, if one exists, no longer occupies its time: a
# cancelled session keeps the row as a record, and an unanswered proposal
# never reached the grid. The overlap rules look through them.
OFF_SCHEDULE_STATUSES = UNACCEPTED_STATUSES | {SessionStatus.CANCELLED}


class QuestionAbout(models.TextChoices):
    """What a proposal question is about: the session being proposed, or
    the person proposing it. A speaker's answers are given once per
    edition, however many sessions they propose."""

    SESSION = "SESSION", "The session"
    SPEAKER = "SPEAKER", "The speaker"


class QuestionKind(models.TextChoices):
    """The input a proposal question is asked with. Each has a form field
    in ``speakers.questions`` and a stored shape: text for the text kinds,
    a boolean for the two yes-or-no kinds, a list for several choices and
    for links, a number for the number."""

    SHORT_TEXT = "SHORT_TEXT", "Short text"
    LONG_TEXT = "LONG_TEXT", "Long text"
    YES_NO = "YES_NO", "Yes or no"
    CHECKBOX = "CHECKBOX", "A box to tick"
    ONE_CHOICE = "ONE_CHOICE", "One choice from a list"
    MANY_CHOICES = "MANY_CHOICES", "Several choices from a list"
    LINK = "LINK", "A link"
    LINKS = "LINKS", "Links, one per line"
    NUMBER = "NUMBER", "A number"


CHOICE_KINDS = (QuestionKind.ONE_CHOICE, QuestionKind.MANY_CHOICES)
LIST_KINDS = (QuestionKind.MANY_CHOICES, QuestionKind.LINKS)
LINK_KINDS = (QuestionKind.LINK, QuestionKind.LINKS)
BOOLEAN_KINDS = (QuestionKind.YES_NO, QuestionKind.CHECKBOX)


class AnswerVisibility(models.TextChoices):
    """Who reads the answer, besides the person who gave it. The form
    says this next to every question, so nobody is surprised later."""

    ORGANIZERS = "ORGANIZERS", "Organizers only"
    TEAM = "TEAM", "Organizers and proposal reviewers"
    PUBLIC = "PUBLIC", "Everyone, on the public program"


class ProposalDecision(models.TextChoices):
    PENDING = "PENDING", "Pending review"
    APPROVED = "APPROVED", "Approved"
    REJECTED = "REJECTED", "Not accepted"
    # The proposer took it back before anyone answered. Kept, not deleted:
    # they can edit it and send it again.
    WITHDRAWN = "WITHDRAWN", "Withdrawn"


# What a session's status means to the person giving it. The organizers'
# vocabulary (draft, invited, confirmed) is about their own work; a speaker
# wants to know whether it is happening and whether anyone can see it.
SPEAKER_STATUS_LABELS = {
    SessionStatus.PROPOSED: "Waiting for an answer",
    SessionStatus.REJECTED: "Not accepted",
    SessionStatus.DRAFT: "Being arranged",
    SessionStatus.INVITED: "Being arranged",
    SessionStatus.CONFIRMED: "Confirmed",
    SessionStatus.SCHEDULED: "Scheduled",
    SessionStatus.PUBLISHED: "On the public schedule",
    SessionStatus.CANCELLED: "Cancelled",
    # A proposal taken back keeps its session in PROPOSED, so the word is
    # looked up by the decision instead (Session.speaker_state).
    ProposalDecision.WITHDRAWN: "Withdrawn",
}

# The same words where an email lists a speaker's sessions, for the ones
# that are not on the program. A session they are giving says when it is
# scheduled instead, and a proposal that was not accepted is left out: the
# answer already went to them, and nothing is asked of them for it.
SPEAKER_EMAIL_STATES = {
    state: SPEAKER_STATUS_LABELS[state].lower()
    for state in (
        SessionStatus.PROPOSED,
        ProposalDecision.WITHDRAWN,
        SessionStatus.CANCELLED,
    )
}

# A speaker who withdrew from a session others are still giving: the
# session's own status has not changed, so these say what theirs is, on
# their pages and in the emails' list of sessions, until the team acts.
SPEAKER_WITHDREW_LABEL = "You withdrew; the team will be in touch"
SPEAKER_WITHDREW_EMAIL_STATE = "you withdrew"
# Someone else sent the withdrawn proposal again, which leaves them off it.
SPEAKER_LEFT_OFF_LABEL = "Sent again without you; ask the team to be put back"
SPEAKER_LEFT_OFF_EMAIL_STATE = "sent again without you"


# Decisions that are the proposer's own to change: they may edit these and
# send them again, and only a pending one counts towards the cap.
PROPOSER_CAN_EDIT = frozenset({ProposalDecision.PENDING, ProposalDecision.WITHDRAWN})

# "Not this time" is an answer, not a door closing. A cancellation or an
# extra slot late in the planning is common, so organizers can come back to
# something they turned down and say yes after all.
CAN_BE_APPROVED = frozenset({ProposalDecision.PENDING, ProposalDecision.REJECTED})


# Per presenter per edition: how many proposals they may be on that are
# waiting at once, as the proposer or as a co-presenter who accepted.
# Everyone proposes, whether or not they are already on the program.
MAX_PENDING_PROPOSALS = 3

# How many co-presenters a proposal's speakers may invite to it, until an
# edition's speaker settings say otherwise.
DEFAULT_CO_PRESENTER_INVITATIONS = 4

# An invitation taken back frees its place for someone else. Each one sent
# an email to an address a speaker typed, so a proposal's speakers get this
# many sends per place and no more.
CO_PRESENTER_SENDS_PER_PLACE = 3

# Where an unanswered invitation to co-present stands, as the proposal's
# speakers read it. Keyed by ``InvitationStatus`` value.
CO_PRESENTER_INVITATION_STATES = {
    "SENT": "Invited",
    "OPENED": "Invited",
    "DECLINED": "Declined",
    "EXPIRED": "Invitation expired",
}

# Withdrawn proposals do not count towards that cap, so their list on the
# organizers' Proposals page could grow without end: it shows the latest.
WITHDRAWN_PROPOSALS_SHOWN = 50


class SessionLevel(models.TextChoices):
    ALL = "ALL", "All levels"
    BEGINNER = "BEGINNER", "Beginner"
    INTERMEDIATE = "INTERMEDIATE", "Intermediate"
    ADVANCED = "ADVANCED", "Advanced"


class EventFormat(models.TextChoices):
    """How an edition's sessions happen. Online is what the
    module was built for; in person drops the online-only parts; hybrid
    keeps everything, per session."""

    IN_PERSON = "IN_PERSON", "In person"
    ONLINE = "ONLINE", "Online"
    HYBRID = "HYBRID", "Hybrid"


class Recordings(models.TextChoices):
    """Whether an edition's sessions are recorded and how.
    Speakers pre-recording is the pipeline the module was built around; a
    filmed in-person event has the team upload each recording afterwards."""

    NONE = "NONE", "No recordings"
    TEAM = "TEAM", "The team records"
    SPEAKERS = "SPEAKERS", "Speakers pre-record"


class ProgramVisibility(models.TextChoices):
    """The edition's master switch for the public program (design §11.5)."""

    INTERNAL = "INTERNAL", "Internal"
    PUBLISHED = "PUBLISHED", "Published"


class PremiereLocation(models.TextChoices):
    DISCORD = "DISCORD", "Watch party on Discord"
    YOUTUBE = "YOUTUBE", "YouTube Premiere"


class RoomKind(models.TextChoices):
    ROOM = "ROOM", "Room (in person)"
    STAGE = "STAGE", "Stage"
    VOICE = "VOICE", "Voice"
    TEXT = "TEXT", "Text"
    FORUM = "FORUM", "Forum"


class MediaKind(models.TextChoices):
    """Files that move through post-production (design §8.8)."""

    RAW_VIDEO = "RAW_VIDEO", "Raw video (performer upload)"
    INTRO = "INTRO", "Intro (MC)"
    OUTRO = "OUTRO", "Outro (MC)"
    PROCESSED_VIDEO = "PROCESSED_VIDEO", "Processed video (final cut)"
    TRANSCRIPT = "TRANSCRIPT", "Transcript"
    TRANSLATION = "TRANSLATION", "Translation"
    TITLE_CARD = "TITLE_CARD", "Title card"
    THUMBNAIL = "THUMBNAIL", "Thumbnail"
    # Promo materials (design §8.6): made per session, since a speaker on a
    # panel and a workshop gets a poster for each, and several per session
    # (square, landscape, vertical, video, gif), told apart by ``variant``.
    PROMO = "PROMO", "Promo material"
    OTHER = "OTHER", "Other"


class TranscriptionStatus(models.TextChoices):
    """Where a transcription job stands (design §8.8, machine transcription)."""

    QUEUED = "QUEUED", "Queued"
    RUNNING = "RUNNING", "Transcribing"
    DONE = "DONE", "Done"
    FAILED = "FAILED", "Failed"


class ZipStatus(models.TextChoices):
    """Where an export's zip stands (design §8.8, bulk download)."""

    NONE = "", "Not requested"
    QUEUED = "QUEUED", "Queued"
    RUNNING = "RUNNING", "Building"
    DONE = "DONE", "Ready"
    FAILED = "FAILED", "Failed"


# The kinds the duration probe runs on (design §8.8, task 5.3).
VIDEO_KINDS = frozenset(
    {MediaKind.RAW_VIDEO, MediaKind.INTRO, MediaKind.OUTRO, MediaKind.PROCESSED_VIDEO}
)


class ChecklistScope(models.TextChoices):
    GENERAL = "GENERAL", "Every presenter (once per edition)"
    PRESENTER = "PRESENTER", "Per presenter per session (keyed by kind and role)"
    SESSION = "SESSION", "Per session (keyed by kind and delivery)"


class ItemOwner(models.TextChoices):
    SPEAKER = "SPEAKER", "Speaker"
    ORGANIZER = "ORGANIZER", "Organizer"


class DueAnchor(models.TextChoices):
    INVITATION_ACCEPTED = "INVITATION_ACCEPTED", "Days after the invitation is accepted"
    CONFERENCE_START = "CONFERENCE_START", "Days before the event starts"
    SESSION_START = "SESSION_START", "Days before the session starts"


class AssigneeDefault(models.TextChoices):
    UNASSIGNED = "UNASSIGNED", "Unassigned"
    LIAISON = "LIAISON", "The presenter's liaison"
    TEAM = "TEAM", "A named team"


class AutoRule(models.TextChoices):
    """Names of the auto-completion rules (design §9.3). Templates reference
    names only; the callables live in the registry (task 2.3)."""

    BIO_AND_HEADSHOT = "bio_and_headshot", "Bio and headshot are filled in"
    HANDBOOK_READ = "handbook_read", "Speaker guide read (current version)"
    INVITATION_SENT = "invitation_sent", "Invitation sent"
    INVITATION_ACCEPTED = "invitation_accepted", "Invitation accepted"
    SESSION_SCHEDULED = "session_scheduled", "Session has a slot"
    PRETIX_REGISTERED = "pretix_registered", "Registered for the event"
    ASSET_EXISTS = "asset_exists", "A ready asset of the required kind exists"
    ASSET_SHARED = (
        "asset_shared",
        "A ready asset of the required kind is shared with the speaker",
    )
    VIDEO_LENGTH_OK = "video_length_ok", "Video length within the limit"
    YOUTUBE_PUBLISHED = "youtube_published", "YouTube URL and publish time set"


class ReadyRule(models.TextChoices):
    """Named conditions a checklist line can wait for (design §9.3a).

    A rule answers a question the database can answer. Anything that
    depends on a decision or on work the portal cannot see waits on a
    ``ReadinessGate`` instead, and anything that waits on one specific
    piece of work waits on that item.
    """

    SESSION_SCHEDULED = "session_scheduled", "The session has a slot"
    GUIDE_PUBLISHED = "guide_published", "The guide it points at is published"
    REGISTRATION_OPEN = "registration_open", "Registration is set up"
    FINAL_CUT_READY = "final_cut_ready", "The final cut is in"


class ReadyOverride(models.TextChoices):
    """An organizer's answer, which outranks every other source."""

    OPEN = "OPEN", "Open it anyway"
    HOLD = "HOLD", "Hold it shut"


# The language marker on a template item meaning "the session's language".
SESSION_LANGUAGE = "session"


class ItemStatus(models.TextChoices):
    TODO = "TODO", "To do"
    DONE = "DONE", "Done"
    SKIPPED = "SKIPPED", "Skipped"
    BLOCKED = "BLOCKED", "Blocked"


OPEN_ITEM_STATUSES = frozenset({ItemStatus.TODO, ItemStatus.BLOCKED})

# Once an organizer has scheduled a session, its identity (title, address)
# and its presenters' identity (name, address) are no longer the speaker's to
# change: links and listings may already carry them.
IDENTITY_LOCKED_STATUSES = frozenset(
    {
        SessionStatus.SCHEDULED,
        SessionStatus.PUBLISHED,
        SessionStatus.CANCELLED,
        # A proposal that was turned down is a record, not a draft.
        SessionStatus.REJECTED,
    }
)


class MediaStatus(models.TextChoices):
    UPLOADING = "UPLOADING", "Uploading"
    READY = "READY", "Ready"
    FAILED = "FAILED", "Failed"
    SUPERSEDED = "SUPERSEDED", "Superseded"


# Slugs: sessions and presenters are addressed by slug (docs/architecture/
# session-and-presenter-addresses.md). The derived base leaves room for a
# "-2" style suffix under the field's max length.
SLUG_MAX_LENGTH = 100
SLUG_BASE_LENGTH = 80

# Literal path segments that sit where a slug would under /speakers/, plus the
# first-level words, so a session titled "New" or a presenter called "Me" can
# never shadow a route. tests/speakers/test_session_views.py walks the URL
# patterns and fails if this set falls behind them.
RESERVED_SLUGS = frozenset(
    {
        "new",
        "new-program-item",
        "edit",
        "add",
        "invite",
        "remove",
        "suggest",
        "items",
        "me",
        "sessions",
        "presenters",
        "settings",
        "invitations",
        "webhooks",
        "profile",
        "guide",
        "schedule",
        "propose",
        "proposals",
        "review",
    }
)

# The guide a "read the guide" checklist line means when it names none.
DEFAULT_GUIDE_KEY = "speaker"


def format_owner(*, user=None, team=None):
    """The value the person-or-team select posts. Empty means unassigned."""
    if user is not None:
        return f"user:{user}"
    if team is not None:
        return f"team:{team}"
    return ""


def parse_owner(value):
    """``("user"|"team", pk)`` for a select value, or ``(None, None)``."""
    kind, _, pk = (value or "").partition(":")
    if kind in ("user", "team") and pk:
        return kind, pk
    return None, None


class UploadStatus(models.TextChoices):
    """Where an in-flight multipart upload stands (design §8.8)."""

    STARTED = "STARTED", "Started"
    COMPLETED = "COMPLETED", "Completed"
    ABORTED = "ABORTED", "Aborted"
    EXPIRED = "EXPIRED", "Expired"


# Presigned part URLs are handed out in batches this size; the browser asks
# for the next batch as it goes, so a 10,000-part upload never gets 10,000
# URLs in one response.
UPLOAD_PART_URL_BATCH = 50


class NoticeKind(models.TextChoices):
    """What the daily checklist-update email has to say about an item."""

    NEW = "NEW", "New item"
    CHANGED = "CHANGED", "Changed item"
