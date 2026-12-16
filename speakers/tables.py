import django_tables2 as tables
from django.urls import reverse
from django.utils.html import format_html, format_html_join
from django.utils.safestring import mark_safe

from portal.people import person_cell

from .constants import SessionStatus
from .directory import invitation_label
from .models import InvitationStatus, Presenter, Session

# What an empty cell shows, in the muted text the tables use for absence.
EMPTY_CELL = mark_safe('<span class="text-secondary">—</span>')
# Next to the status of a session one of its speakers withdrew from.
WITHDREW_BADGE = mark_safe(
    '<span class="badge text-bg-warning">Speaker withdrew</span>'
)
# The same for one whose proposal was sent again without them.
LEFT_OFF_BADGE = mark_safe(
    '<span class="badge text-bg-warning">Speaker left off</span>'
)

# A confirmed session is light green, short of a published one's solid
# green, so it no longer reads as a grey draft.
CONFIRMED_BADGE = "bg-success-subtle text-success-emphasis border border-success"

STATUS_BADGE_CLASSES = {
    SessionStatus.PROPOSED: "text-bg-light border",
    SessionStatus.DRAFT: "text-bg-secondary",
    SessionStatus.INVITED: "text-bg-warning",
    SessionStatus.CONFIRMED: CONFIRMED_BADGE,
    SessionStatus.SCHEDULED: "text-bg-primary",
    SessionStatus.PUBLISHED: "text-bg-success",
    SessionStatus.CANCELLED: "text-bg-dark",
    SessionStatus.REJECTED: "text-bg-light border",
}


def status_badge(session):
    return format_html(
        '<span class="badge {}">{}</span>',
        STATUS_BADGE_CLASSES[SessionStatus(session.status)],
        session.get_status_display(),
    )


class SessionTable(tables.Table):
    """The sessions list: what it is, where it stands, when it runs. Who is
    on it, and who looks after each of them, is a row of its own under each
    session (the template adds it)."""

    title = tables.Column(linkify=True)
    kind = tables.Column(
        accessor="kind__name", order_by="kind__sort_order", verbose_name="Type"
    )
    status = tables.Column()
    slot = tables.Column(empty_values=(), orderable=False, verbose_name="Slot")
    videos = tables.Column(empty_values=(), orderable=False, verbose_name="Videos")

    class Meta:
        model = Session
        template_name = "speakers/_session_table.html"
        fields = ("title", "kind", "status", "slot", "videos")
        attrs = {
            "class": "table table-bordered table-sm table-subrows",
            "thead": {"class": "table-light"},
        }

    def render_status(self, record):
        badge = status_badge(record)
        # A speaker said they can no longer do it and is still on it: the
        # organizers' to act on, unless the session is off anyway.
        off = [link for link in record.presenter_links if link.has_withdrawn]
        if record.status != SessionStatus.CANCELLED and off:
            # Left off by someone sending the proposal again is not a
            # withdrawal: the badge says which, a withdrawal first.
            left_off = all(link.left_off_on_resend for link in off)
            return format_html(
                "{} {}", badge, LEFT_OFF_BADGE if left_off else WITHDREW_BADGE
            )
        return badge

    def render_slot(self, record):
        slot = getattr(record, "slot", None)
        if slot is None:
            return ""
        room = slot.room.name if slot.room else "all rooms"
        return format_html("{} · {}", f"{slot.start_utc:%a %H:%M} UTC", room)

    def render_videos(self, record):
        """Where a pre-recorded session's video stands: the raw upload and
        the final cut, from the ``with_video_status`` annotations."""
        if not record.is_pre_recorded:
            return ""
        raw = getattr(record, "raw_video_version", None)
        if raw is None:
            raw_text = format_html(
                '<span class="text-warning-emphasis">{}</span>', "no raw video"
            )
        else:
            seconds = getattr(record, "raw_video_seconds", None)
            length = (
                f" · {seconds // 60} min {seconds % 60:02d} s"
                if seconds is not None
                else ""
            )
            raw_text = format_html("raw v{}{}", raw, length)
        final = getattr(record, "final_cut_version", None)
        final_text = (
            format_html("final cut v{}", final)
            if final is not None
            else format_html('<span class="text-secondary">{}</span>', "no final cut")
        )
        text = format_html("{}<br>{}", raw_text, final_text)
        if getattr(record, "raw_video_thumbnail", None):
            url = reverse(
                "speakers:media_thumbnail", args=[record.slug, record.raw_video_pk]
            )
            return format_html(
                '<div class="d-flex align-items-center gap-2">'
                '<img src="{}" alt="" loading="lazy" width="64" height="36" '
                'class="media-thumb rounded"><div>{}</div></div>',
                url,
                text,
            )
        return text

    def render_title(self, value, record):
        return format_html('<a href="{}">{}</a>', record.get_absolute_url(), value)


INVITATION_BADGE_CLASSES = {
    InvitationStatus.DRAFT: "text-bg-secondary",
    InvitationStatus.SENT: "text-bg-warning",
    InvitationStatus.OPENED: "text-bg-warning",
    InvitationStatus.ACCEPTED: "text-bg-success",
    InvitationStatus.DECLINED: "text-bg-dark",
    InvitationStatus.EXPIRED: "text-bg-danger",
    InvitationStatus.CANCELLED: "text-bg-secondary",
}


def session_list(record):
    """A presenter's sessions, one line each: the title linked, the role."""
    if not record.session_links:
        return EMPTY_CELL
    return format_html(
        '<ul class="list-unstyled mb-0">{}</ul>',
        format_html_join(
            "",
            '<li><a href="{}">{}</a> <span class="badge text-bg-light border">{}</span></li>',
            (
                (link.session.get_absolute_url(), link.session.title, link.role.name)
                for link in record.session_links
            ),
        ),
    )


def invitation_badge(invitation, links=()):
    """Where the presenter's newest invitation stands."""
    if invitation is None:
        return EMPTY_CELL
    label = invitation_label(invitation, links)
    css = (
        INVITATION_BADGE_CLASSES[invitation.status]
        if label == invitation.status.label
        # Accepted, but not onto the program: no green.
        else "text-bg-light border"
    )
    return format_html('<span class="badge {}">{}</span>', css, label)


class PresenterTable(tables.Table):
    """The presenter list's basic view: who, how to reach them (email and
    Discord), where their invitation stands, who looks after them. What
    they are on is a row of its own under each presenter, one line per
    session (the template adds it), so several sessions stay readable."""

    display_name = tables.Column(verbose_name="Name")
    email = tables.Column()
    discord_username = tables.Column(verbose_name="Discord", orderable=False)
    invitation = tables.Column(empty_values=(), orderable=False)
    liaison = tables.Column(accessor="liaison", orderable=False)

    class Meta:
        model = Presenter
        template_name = "speakers/_presenter_table.html"
        fields = (
            "display_name",
            "email",
            "discord_username",
            "invitation",
            "liaison",
        )
        attrs = {
            "class": "table table-bordered table-sm table-subrows",
            "thead": {"class": "table-light"},
        }

    def render_display_name(self, value, record):
        return person_cell(value, href=record.get_absolute_url())

    def render_invitation(self, record):
        return invitation_badge(record.latest_invitation, record.session_links)

    def render_liaison(self, value):
        return value.get_full_name() or value.username


class PresenterDataTable(tables.Table):
    """The Presenters page's data view: one row per presenter with the
    links, Discord username and the rest the team looks up (directory.py
    lists the same columns for the CSV)."""

    display_name = tables.Column(verbose_name="Name")
    pronouns = tables.Column(orderable=False)
    email = tables.Column()
    discord_username = tables.Column(verbose_name="Discord", orderable=False)
    timezone = tables.Column(orderable=False)
    location = tables.Column(orderable=False)
    website_url = tables.Column(verbose_name="Website", orderable=False)
    github_username = tables.Column(verbose_name="GitHub", orderable=False)
    mastodon_url = tables.Column(verbose_name="Mastodon", orderable=False)
    linkedin_url = tables.Column(verbose_name="LinkedIn", orderable=False)
    bluesky_username = tables.Column(verbose_name="Bluesky", orderable=False)
    # empty_values=(): render "no" for a missing photo, not a dash.
    headshot = tables.Column(verbose_name="Photo", orderable=False, empty_values=())
    is_public = tables.Column(verbose_name="Public profile", orderable=False)
    sessions = tables.Column(verbose_name="Session", empty_values=(), orderable=False)
    invitation = tables.Column(empty_values=(), orderable=False)
    liaison = tables.Column(accessor="liaison", orderable=False)

    class Meta:
        model = Presenter
        fields = (
            "display_name",
            "pronouns",
            "email",
            "discord_username",
            "timezone",
            "location",
            "website_url",
            "github_username",
            "mastodon_url",
            "linkedin_url",
            "bluesky_username",
            "headshot",
            "is_public",
            "sessions",
            "invitation",
            "liaison",
        )
        attrs = {
            "class": "table table-hover table-bordered table-sm presenter-data",
            "thead": {"class": "table-light"},
        }

    def render_display_name(self, value, record):
        return format_html('<a href="{}">{}</a>', record.get_absolute_url(), value)

    def _link(self, url, text):
        return format_html(
            '<a href="{}" target="_blank" rel="noopener">{}</a>', url, text
        )

    def render_website_url(self, value):
        return self._link(value, value.replace("https://", "").rstrip("/"))

    def render_github_username(self, value):
        return self._link(f"https://github.com/{value}", value)

    def render_mastodon_url(self, value):
        return self._link(value, value.replace("https://", ""))

    def render_linkedin_url(self, value):
        return self._link(value, value.replace("https://", "").rstrip("/"))

    def render_bluesky_username(self, value):
        return self._link(f"https://bsky.app/profile/{value}", value)

    def render_headshot(self, value):
        return "yes" if value else "no"

    def render_is_public(self, value):
        return "yes" if value else "no"

    def render_sessions(self, record):
        return session_list(record)

    def render_invitation(self, record):
        return invitation_badge(record.latest_invitation, record.session_links)

    def render_liaison(self, value):
        return value.get_full_name() or value.username


QUEUE_TABLE_ATTRS = {
    "class": "table table-hover table-bordered table-sm",
    "thead": {"class": "table-light"},
    # A heading and its sort arrows stay on one line.
    "th": {"class": "text-nowrap"},
}


def queue_cell(name):
    """A proposals page cell as template code that includes its partial.
    A column given the template's name renders it as a page of its own,
    which runs every context processor again for each cell; an include
    renders inside the page's context, at no query."""
    return f'{{% include "speakers/proposal_queue/{name}" %}}'


class WaitingProposalTable(tables.Table):
    """Proposals nobody has answered: what it is, who sent it and when,
    and the answer to give. Rows are Proposal objects the view has given
    their answers, withdrawn links and affiliation names."""

    title = tables.TemplateColumn(
        template_code=queue_cell("_title.html"),
        accessor="session__title",
        order_by="title_key",
    )
    kind = tables.Column(
        accessor="session__kind__name",
        order_by="session__kind__sort_order",
        verbose_name="Type",
    )
    proposer = tables.TemplateColumn(
        template_code=queue_cell("_proposer.html"),
        accessor="presenter__display_name",
        order_by="proposer_key",
        verbose_name="Proposed by",
    )
    submitted_at = tables.DateColumn(format="j M Y", verbose_name="Sent")
    answer = tables.TemplateColumn(
        template_code=queue_cell("_decide.html"),
        orderable=False,
        empty_values=(),
    )

    class Meta:
        attrs = {**QUEUE_TABLE_ATTRS, "id": "waiting-proposals"}


class AnsweredProposalTable(tables.Table):
    """Proposals with an answer, kept as the record."""

    title = tables.Column(accessor="session__title", order_by="title_key")
    kind = tables.Column(
        accessor="session__kind__name",
        order_by="session__kind__sort_order",
        verbose_name="Type",
    )
    proposer = tables.Column(
        accessor="presenter__display_name",
        order_by="proposer_key",
        verbose_name="Proposed by",
    )
    decision = tables.TemplateColumn(
        template_code=queue_cell("_decision.html"),
        verbose_name="Answer",
    )
    decided_at = tables.TemplateColumn(
        template_code=queue_cell("_decided.html"),
        verbose_name="Answered",
        empty_values=(),
    )

    class Meta:
        attrs = {**QUEUE_TABLE_ATTRS, "id": "answered-proposals"}

    def render_title(self, value, record):
        return format_html(
            '<a href="{}">{}</a>', record.session.get_absolute_url(), value
        )


class WithdrawnProposalTable(tables.Table):
    """Proposals taken back before anyone answered: title, name and what
    they wrote, with no way in."""

    title = tables.TemplateColumn(
        template_code=queue_cell("_withdrawn_title.html"),
        accessor="session__title",
        order_by="title_key",
    )
    proposer = tables.Column(
        accessor="presenter__display_name",
        order_by="proposer_key",
        verbose_name="Proposed by",
    )
    decided_at = tables.TemplateColumn(
        template_code=queue_cell("_withdrawn_at.html"),
        verbose_name="Withdrawn",
        empty_values=(),
    )

    class Meta:
        attrs = {**QUEUE_TABLE_ATTRS, "id": "withdrawn-proposals"}
