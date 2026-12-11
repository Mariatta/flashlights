import re
import zoneinfo

from django import forms
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.validators import UnicodeUsernameValidator
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.forms.models import construct_instance
from django.utils import timezone
from django.utils.text import slugify
from text_unidecode import unidecode

from portal.models import Conference
from portal_account.handles import PRESENTER_COLUMNS, HandleFieldsMixin, push_handles
from portal_account.models import PortalProfile
from volunteer.models import Team

from .constants import (
    DEFAULT_GUIDE_KEY,
    RESERVED_SLUGS,
    SLUG_MAX_LENGTH,
    ChecklistScope,
    Delivery,
    ItemOwner,
    Recordings,
    RoomKind,
    SessionLevel,
    SessionStatus,
    format_owner,
    parse_owner,
)
from .models import (
    ChecklistTemplate,
    ChecklistTemplateItem,
    Handbook,
    Presenter,
    PresenterRole,
    ProposalQuestion,
    ReadinessGate,
    Room,
    Session,
    SessionPresenter,
    SessionType,
    SpeakerSettings,
    event_tz,
    is_in_person,
    recordings,
    unasked_session_fields,
)
from .people import assignee_candidates, liaison_candidates, picker_label
from .permissions import can_publish_session_video
from .questions import validate_options
from .services import proposable_types

MARKDOWN_HELP = "Markdown supported: headings, lists, links, **bold**, *italics*."


def _slug_field(example, source, who):
    """The editable web-address field, declared (not generated) so it accepts
    free text that ``_clean_slug`` normalises; Meta.help_texts would be
    ignored for a declared field, so the text lives here."""
    return forms.CharField(
        required=False,
        max_length=SLUG_MAX_LENGTH,
        label="Web address",
        help_text=f"Seen publicly as {who} web address, e.g. {example}. Leave "
        f"blank to derive it from the {source}. Speakers can change it until "
        "the session is scheduled; organizers can always rename it. Links "
        "already shared break if it changes.",
    )


DISCORD_HELP = (
    "So we can give you the speaker role on the event Discord. "
    "Never shown on the public site."
)


def drop_unasked_fields(form, conference):
    """Take the built-in session fields the edition switched off out of a
    session form, so nobody is asked, and a stale POST is ignored."""
    for name in unasked_session_fields(conference):
        form.fields.pop(name, None)


def drop_discord_without_chat(form, conference):
    """An edition that is not on Discord asks nobody for a username."""
    if conference is not None and not conference.uses_discord:
        form.fields.pop("discord_username", None)


class IdentityLockMixin:
    """For the speaker forms: the identity fields (title or name, and the
    web address) are theirs until the session is scheduled. With
    ``locked=True`` those fields are dropped, so a stale POST carrying them
    is ignored rather than rejected, and listed in ``locked_fields`` for the
    template to show read-only."""

    IDENTITY_FIELDS = ()

    def __init__(self, *args, locked=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.conference = self.instance.conference
        self.locked = locked
        self.locked_fields = []
        if locked:
            for name, label in self.IDENTITY_FIELDS:
                self.fields.pop(name)
                self.locked_fields.append((label, getattr(self.instance, name)))


#: What a session says about its video; gone when the edition records nothing.
VIDEO_FIELDS = ("video_length_limit_minutes", "youtube_url", "youtube_publish_at")
#: The video's public side, for whoever may publish session videos.
VIDEO_PUBLISHING_FIELDS = ("youtube_url", "youtube_publish_at", "premiere_location")


class EventTimeMixin:
    """A video's publish time is read and shown in the event's own
    timezone, not the server's: a form fills ``youtube_publish_at`` with the
    stored moment in that zone and reads what is typed back in it."""

    EVENT_TIME_FIELD = "youtube_publish_at"

    def use_event_tz(self, conference):
        self.event_tz = event_tz(conference)
        field = self.fields.get(self.EVENT_TIME_FIELD)
        if field is None:
            return
        field.help_text = f"In {self.event_tz.key}."
        stored = getattr(self.instance, self.EVENT_TIME_FIELD, None)
        if stored is not None:
            self.initial[self.EVENT_TIME_FIELD] = stored.astimezone(
                self.event_tz
            ).replace(tzinfo=None)

    def full_clean(self):
        with timezone.override(self.event_tz):
            return super().full_clean()


class SessionForm(EventTimeMixin, forms.ModelForm):
    """Create or edit a session. Every content field is optional markdown."""

    # Free text, normalised to a slug in clean_slug; a SlugField would refuse
    # "Intro To Django" before the cleaner could turn it into intro-to-django.
    # Declared here, so label and help text live here too: Meta.help_texts
    # applies only to fields Django generates from the model.
    slug = _slug_field("/speakers/sessions/django-101/", "title", "this session's")
    # The length the page was opened with, sent back with the form: a
    # length the organizer left alone is told from one they typed, even
    # when a resize on the schedule changed it in between.
    length_shown = forms.IntegerField(required=False, widget=forms.HiddenInput)
    #: The session's length when the form kept it over the one posted,
    #: because it changed after the page was opened; None otherwise.
    length_kept = None

    class Meta:
        model = Session
        fields = [
            "kind",
            "delivery",
            "title",
            "slug",
            "summary_md",
            "outline_md",
            "prerequisites_md",
            "audience_md",
            "level",
            "language",
            "duration_minutes",
            "video_length_limit_minutes",
            "premiere_location",
            "youtube_url",
            "youtube_publish_at",
            "notes_md",
        ]
        widgets = {
            "summary_md": forms.Textarea(attrs={"rows": 4}),
            "outline_md": forms.Textarea(attrs={"rows": 6}),
            "prerequisites_md": forms.Textarea(attrs={"rows": 3}),
            "audience_md": forms.Textarea(attrs={"rows": 3}),
            "notes_md": forms.Textarea(attrs={"rows": 3}),
            "youtube_publish_at": forms.DateTimeInput(
                attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M"
            ),
        }
        help_texts = {
            "summary_md": MARKDOWN_HELP,
            "outline_md": MARKDOWN_HELP,
            "prerequisites_md": MARKDOWN_HELP,
            "audience_md": MARKDOWN_HELP,
            "notes_md": MARKDOWN_HELP + " Internal, never shown to the public.",
            "delivery": "Leave blank to use the type's default.",
        }

    def __init__(self, *args, conference, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.conference = conference
        if not self.instance.conference_id:
            self.instance.conference = conference
        # The video's public side (its link, publish time and premiere) is
        # the media team's call: offered only with publish_session_video.
        if user is not None and not can_publish_session_video(user):
            for name in VIDEO_PUBLISHING_FIELDS:
                self.fields.pop(name, None)
        types = SessionType.objects.filter(conference=conference).filter(
            Q(is_active=True) | Q(pk=self.instance.kind_id)  # keep a retired type
        )
        self.fields["kind"].queryset = types
        self.fields["kind"].label = "Type"
        drop_unasked_fields(self, conference)
        # An in-person edition's sessions are live, and a
        # premiere is an online notion.
        self.in_person = is_in_person(conference)
        if self.in_person:
            del self.fields["delivery"]
            del self.fields["premiere_location"]
        # With no recordings there is no video to limit, link or schedule;
        # with the team recording, a live session gets its video link
        # after the event.
        self.recordings = recordings(conference)
        if self.recordings == Recordings.NONE:
            for field in VIDEO_FIELDS:
                del self.fields[field]
        elif self.recordings == Recordings.TEAM:
            # Nobody uploads a video to fit a limit: the team records.
            del self.fields["video_length_limit_minutes"]
        self.use_event_tz(conference)
        self.fields["length_shown"].initial = self.instance.duration_minutes
        self.fields["duration_minutes"].help_text = (
            "Leave blank to use the default for the type: "
            + ", ".join(
                f"{t.name.lower()} {t.default_duration_minutes}"
                for t in types
                if t.is_content
            )
            + "."
        )

    #: Who sees what, as the form shows it: the speaker edits the first
    #: group on their own session page and sees the second there without
    #: changing it; the video link goes public at its publish time; the
    #: last group stays with the team.
    FIELD_GROUPS = (
        (
            "speaker_edits",
            "The speaker sees and can edit",
            (
                "title",
                "slug",
                "summary_md",
                "outline_md",
                "prerequisites_md",
                "audience_md",
                "level",
                "language",
            ),
        ),
        (
            "speaker_sees",
            "The speaker sees, set by the team",
            ("kind", "delivery", "duration_minutes", "video_length_limit_minutes"),
        ),
        (
            "public_video",
            "Public once published, set by the team",
            ("youtube_url", "youtube_publish_at"),
        ),
        (
            "team_only",
            "Team only: never shown to the speaker",
            ("premiere_location", "notes_md"),
        ),
    )

    def field_groups(self):
        """``FIELD_GROUPS`` as bound fields, leaving out fields this edition
        dropped and groups left empty."""
        groups = []
        for key, title, names in self.FIELD_GROUPS:
            fields = [self[name] for name in names if name in self.fields]
            if fields:
                groups.append({"key": key, "title": title, "fields": fields})
        return groups

    def clean_slug(self):
        return _clean_slug(self, Session, "session")

    def clean(self):
        cleaned = super().clean()
        # A length left as the page showed it is not a change: the session
        # keeps the length it has now, so saving a page opened before a
        # colleague's resize does not move the slot's end back.
        # An unreadable value counts as none sent: the length is then
        # taken as typed.
        self.errors.pop("length_shown", None)
        shown = cleaned.get("length_shown")
        if (
            self.instance.pk
            and shown is not None
            and cleaned.get("duration_minutes") == shown
        ):
            cleaned["duration_minutes"] = self.instance.duration_minutes
            if shown != self.instance.duration_minutes:
                # For the view to say, so the length is never kept silently.
                self.length_kept = self.instance.duration_minutes
        if self.in_person:
            cleaned["delivery"] = self.instance.delivery = Delivery.LIVE
        delivery = cleaned.get("delivery")
        if not delivery and cleaned.get("kind"):
            delivery = cleaned["kind"].default_delivery
        if delivery == Delivery.LIVE:
            refuse_video_for_live(self, cleaned, self.recordings)
        return cleaned


def refuse_video_for_live(form, cleaned, recordings_mode):
    """A live session has no video to limit or premiere; it gets a video
    link only when the team records it. Adds the error to each offending
    field the form has."""
    pre_recorded_only = ["video_length_limit_minutes", "premiere_location"]
    if recordings_mode != Recordings.TEAM:
        pre_recorded_only += ["youtube_url", "youtube_publish_at"]
    for field in pre_recorded_only:
        if cleaned.get(field):
            form.add_error(field, "Only applies to pre-recorded sessions.")


class SessionVideoForm(EventTimeMixin, forms.ModelForm):
    """The video's public side on the session page, for whoever may publish
    session videos without running the program (a Recordings member).
    Pre-recorded sessions also pick their premiere; a live one has none."""

    class Meta:
        model = Session
        fields = list(VIDEO_PUBLISHING_FIELDS)
        widgets = {
            "youtube_url": forms.URLInput(
                attrs={"class": "form-control form-control-sm"}
            ),
            "youtube_publish_at": forms.DateTimeInput(
                attrs={
                    "type": "datetime-local",
                    "class": "form-control form-control-sm",
                },
                format="%Y-%m-%dT%H:%M",
            ),
            "premiere_location": forms.Select(
                attrs={"class": "form-select form-select-sm"}
            ),
        }
        labels = {
            "youtube_url": "YouTube link",
            "youtube_publish_at": "Publish time",
            "premiere_location": "Premiere",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.recordings = recordings(self.instance.conference)
        self.use_event_tz(self.instance.conference)
        if is_in_person(self.instance.conference) or not self.instance.is_pre_recorded:
            del self.fields["premiere_location"]

    def clean(self):
        cleaned = super().clean()
        if self.instance.delivery == Delivery.LIVE:
            refuse_video_for_live(self, cleaned, self.recordings)
        return cleaned

    def _post_clean(self):
        """Check the card's own fields only. ``Session.clean`` also speaks
        to the session's type, presenters and address, which the card does
        not edit, and its objection would have no field here to land on."""
        opts = self._meta
        self.instance = construct_instance(
            self, self.instance, opts.fields, opts.exclude
        )
        try:
            self.instance.clean_fields(exclude=self._get_validation_exclusions())
        except ValidationError as error:
            self._update_errors(error)


class ProgramItemForm(forms.ModelForm):
    """The "+ program item" shortcut: an opening, break or social, confirmed
    on creation because it needs no presenter."""

    class Meta:
        model = Session
        fields = ["kind", "title", "duration_minutes", "summary_md"]
        widgets = {"summary_md": forms.Textarea(attrs={"rows": 2})}
        help_texts = {
            "duration_minutes": "Leave blank to use the default for the type.",
            "summary_md": MARKDOWN_HELP,
        }

    def __init__(self, *args, conference, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.instance.conference_id:
            self.instance.conference = conference
        self.fields["kind"].queryset = SessionType.objects.filter(
            conference=conference, is_content=False, is_active=True
        )
        self.fields["kind"].label = "Type"


def timezone_choices():
    return [(name, name) for name in sorted(zoneinfo.available_timezones())]


def optional_timezone_choices():
    """Blank first: the presenter's times then follow the event's."""
    return [("", "Same as the event"), *timezone_choices()]


def optional_timezone(help_text):
    return forms.ChoiceField(
        choices=optional_timezone_choices, required=False, help_text=help_text
    )


def drop_timezone_in_person(form, conference):
    """An in-person edition never asks: every time is the event's."""
    if conference is not None and is_in_person(conference):
        form.fields.pop("timezone", None)


class PresenterForm(HandleFieldsMixin, forms.ModelForm):
    """Organizer-side presenter create/edit, including the liaison. The
    handles are the person's once the presenter has an account; until
    then they are the row's own."""

    HANDLE_COLUMNS = PRESENTER_COLUMNS
    PRONOUNS_FIELD = "pronouns"

    timezone = optional_timezone(
        "Leave as the event's unless they will join from elsewhere."
    )
    slug = _slug_field("/speakers/presenters/ada-lovelace/", "name", "this presenter's")

    class Meta:
        model = Presenter
        fields = [
            "display_name",
            "slug",
            "email",
            "pronouns",
            "liaison",
            "bio_md",
            "headshot",
            "location",
            "timezone",
            "website_url",
            "github_username",
            "mastodon_url",
            "linkedin_url",
            "bluesky_username",
            "discord_username",
            "is_public",
        ]
        widgets = {"bio_md": forms.Textarea(attrs={"rows": 5})}
        help_texts = {
            "bio_md": MARKDOWN_HELP,
            "discord_username": "For the speaker role and channel. Once they have "
            "an account, this is their own handle, shared with their volunteer "
            "profile.",
        }

    def __init__(self, *args, conference, **kwargs):
        super().__init__(*args, **kwargs)
        self.conference = conference
        self.fields["liaison"].queryset = liaison_candidates(conference)
        self.fields["liaison"].label_from_instance = picker_label
        drop_discord_without_chat(self, conference)
        drop_timezone_in_person(self, conference)
        self.init_handles(self.instance.user)

    def clean_slug(self):
        return _clean_slug(self, Presenter, "presenter")

    def clean_email(self):
        email = self.cleaned_data["email"].strip().lower()
        clash = Presenter.objects.filter(conference=self.conference, email=email)
        if self.instance.pk:
            clash = clash.exclude(pk=self.instance.pk)
        if clash.exists():
            raise forms.ValidationError(
                "A presenter with this email already exists in this edition."
            )
        return email


class SessionPresenterForm(forms.ModelForm):
    """Add a presenter to a session with a role and display order."""

    class Meta:
        model = SessionPresenter
        # Display order stays at its default for now; it is not offered in the UI.
        fields = ["presenter", "role", "is_required"]
        widgets = {
            "presenter": forms.Select(attrs={"class": "form-select form-select-sm"}),
            "role": forms.Select(attrs={"class": "form-select form-select-sm"}),
            "is_required": forms.CheckboxInput(attrs={"class": "form-check-input"}),
        }

    def __init__(self, *args, session, **kwargs):
        super().__init__(*args, **kwargs)
        self.session = session
        self.fields["presenter"].queryset = (
            Presenter.objects.for_conference(session.conference)
            .exclude(session_presenters__session=session)
            .order_by("display_name")
        )
        # Only the roles the session's type allows; its default preselected.
        self.fields["role"].queryset = session.kind.roles.filter(is_active=True)
        self.fields["role"].empty_label = None
        self.fields["role"].initial = session.kind.default_role_id
        self.instance.session = session


class SessionPresenterRoleForm(forms.ModelForm):
    """Change a presenter's role, or whether they are required, on a session.

    The roles offered are the ones the session's type allows, so a panel
    cannot end up with a Performer.
    """

    def __init__(self, *args, session, roles=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["role"].queryset = session.kind.roles.filter(
            is_active=True
        ).order_by("sort_order", "name")
        if roles is not None:
            # A session page builds one of these per presenter. Handing them
            # the roles it already read keeps the page at one query for the
            # lot instead of one each; validation still uses the queryset.
            self.fields["role"].choices = [(role.pk, role.name) for role in roles]

    class Meta:
        model = SessionPresenter
        fields = ["role", "is_required"]
        widgets = {
            "role": forms.Select(attrs={"class": "form-select form-select-sm"}),
            "is_required": forms.CheckboxInput(attrs={"class": "form-check-input"}),
        }


class InviteForm(forms.Form):
    """The personal note that goes into an invitation email."""

    message_md = forms.CharField(
        label="Personal message",
        required=False,
        max_length=2000,
        widget=forms.Textarea(attrs={"rows": 4}),
        help_text=MARKDOWN_HELP,
    )


class SessionCancelForm(forms.Form):
    """What an organizer may say when cancelling a session: why, for the
    activity log, and a note that goes into the speakers' email."""

    reason = forms.CharField(
        label="Reason",
        required=False,
        max_length=500,
        help_text="Kept in the session's activity log. Only organizers see it.",
    )
    note = forms.CharField(
        label="Note to the speakers",
        required=False,
        max_length=2000,
        widget=forms.Textarea(attrs={"rows": 4}),
        help_text="Added to the email each speaker gets. " + MARKDOWN_HELP,
    )


class SessionWithdrawForm(forms.Form):
    """What a speaker may tell the team when withdrawing from a session."""

    message = forms.CharField(
        label="Message to the team",
        required=False,
        max_length=2000,
        widget=forms.Textarea(attrs={"rows": 4}),
        help_text="Optional. Anything that helps them follow up: what "
        "happened, or who could give the session instead. Only the "
        "organizing team reads it.",
    )


class ProposalWithdrawForm(forms.Form):
    """What a speaker may tell the team when coming off a proposal."""

    message = forms.CharField(
        label="Message to the team",
        required=False,
        max_length=2000,
        widget=forms.Textarea(attrs={"rows": 4}),
        help_text="Optional. Only the organizing team reads it.",
    )


class SpeakerProfileForm(HandleFieldsMixin, IdentityLockMixin, forms.ModelForm):
    """What a presenter edits about themselves. The handles
    are the person's: the same ones their volunteer profile shows.

    The display name and the web address are theirs until one of their
    sessions is scheduled (``locked``); then both are dropped from the form
    and shown read-only via ``locked_fields``.
    """

    timezone = optional_timezone(
        "Your schedule and reminders use it. Leave it as the event's and "
        "times are shown as they happen there."
    )
    slug = _slug_field("/speakers/presenters/ada-lovelace/", "name", "your")

    IDENTITY_FIELDS = (("display_name", "Name"), ("slug", "Web address"))
    HANDLE_COLUMNS = PRESENTER_COLUMNS
    PRONOUNS_FIELD = "pronouns"

    class Meta:
        model = Presenter
        fields = [
            "display_name",
            "slug",
            "pronouns",
            "bio_md",
            "headshot",
            "location",
            "timezone",
            "website_url",
            "github_username",
            "mastodon_url",
            "linkedin_url",
            "bluesky_username",
            "discord_username",
            "is_public",
        ]
        widgets = {"bio_md": forms.Textarea(attrs={"rows": 6})}
        labels = {"is_public": "Show my bio, photo and links on the public site"}
        help_texts = {
            "bio_md": MARKDOWN_HELP + " A couple of sentences is plenty.",
            "headshot": "A square photo works best.",
            "discord_username": DISCORD_HELP,
            "is_public": "Your name still appears on your sessions when this is off.",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        drop_discord_without_chat(self, self.instance.conference)
        drop_timezone_in_person(self, self.instance.conference)
        self.init_handles(self.instance.user)

    def clean_slug(self):
        return _clean_slug(self, Presenter, "presenter")


class SpeakerSessionForm(IdentityLockMixin, forms.ModelForm):
    """What a presenter edits about their session. Every content field is
    optional markdown; the duration is set by the organizers.

    The title and the web address are theirs to edit until an organizer
    schedules the session (``locked``); then those two fields are dropped
    from the form, so a stale POST carrying them is ignored rather than
    rejected, and shown read-only by the template via ``locked_fields``.
    """

    slug = _slug_field("/speakers/sessions/django-101/", "title", "this session's")

    class Meta:
        model = Session
        fields = [
            "title",
            "slug",
            "summary_md",
            "outline_md",
            "prerequisites_md",
            "audience_md",
            "level",
            "language",
        ]
        widgets = {
            "summary_md": forms.Textarea(attrs={"rows": 4}),
            "outline_md": forms.Textarea(attrs={"rows": 6}),
            "prerequisites_md": forms.Textarea(attrs={"rows": 3}),
            "audience_md": forms.Textarea(attrs={"rows": 3}),
        }
        help_texts = {
            "summary_md": MARKDOWN_HELP + " What attendees see on the schedule.",
            "outline_md": MARKDOWN_HELP,
            "prerequisites_md": MARKDOWN_HELP,
            "audience_md": MARKDOWN_HELP,
        }

    IDENTITY_FIELDS = (("title", "Title"), ("slug", "Web address"))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        drop_unasked_fields(self, self.conference)

    def clean_title(self):
        """One line, like a proposal's: it reaches email subjects and the
        CSVs of the media exports."""
        return one_line(self.cleaned_data["title"])

    def clean_slug(self):
        return _clean_slug(self, Session, "session")


class SuggestCoPresenterForm(forms.Form):
    """ "Suggest a co-presenter": the organizers get an email and decide."""

    name = forms.CharField(max_length=200)
    email = forms.EmailField()
    note = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text="Why they would be a great addition (optional).",
    )


def _clean_slug(form, model, noun):
    """Normalise an optional slug and refuse a clash within the edition.

    Blank means "derive from the title or name on save". The unique
    constraint spans ``conference``, which is not a form field, so Django's
    constraint validation skips it here."""
    slug = slugify(unidecode(form.cleaned_data.get("slug", "") or ""))[:SLUG_MAX_LENGTH]
    if not slug:
        # Blank on create derives from the title or name on save; blank on
        # edit keeps the current address rather than rotating it.
        return form.instance.slug or ""
    if slug in RESERVED_SLUGS:
        raise forms.ValidationError(f"“{slug}” is reserved; pick another address.")
    clash = model.objects.filter(conference=form.conference, slug=slug).exclude(
        pk=form.instance.pk
    )
    if clash.exists():
        raise forms.ValidationError(f"Another {noun} already uses this address.")
    return slug


def _unique_code(form, model, noun):
    """Normalise a code and refuse a clash within the edition.

    The model's unique constraint spans ``conference``, which is not a form
    field, so Django's constraint validation skips it here; without this a
    case variant would only fail on the database."""
    code = form.cleaned_data["code"].strip().upper()
    clash = model.objects.filter(conference=form.conference, code=code).exclude(
        pk=form.instance.pk
    )
    if clash.exists():
        raise forms.ValidationError(f"A {noun} with this code already exists.")
    return code


class PresenterRoleForm(forms.ModelForm):
    """A role organizers can put people in (settings page)."""

    class Meta:
        model = PresenterRole
        fields = ["name", "code", "email_word", "sort_order", "is_active"]
        help_texts = {
            "code": "Upper-case key used by seeds and next year's copy; "
            "cannot change once sessions use the role.",
        }

    def __init__(self, *args, conference, **kwargs):
        super().__init__(*args, **kwargs)
        self.conference = conference
        self.instance.conference = conference
        if self.instance.pk and self.instance.session_presenters.exists():
            self.fields["code"].disabled = True

    def clean_code(self):
        return _unique_code(self, PresenterRole, "role")


class SessionTypeForm(forms.ModelForm):
    """A kind of schedule row and who can be on it (settings page). This is
    where "the default role is one of the allowed roles" is enforced: the
    model cannot check it because the admin saves the many-to-many after
    ``full_clean``."""

    class Meta:
        model = SessionType
        fields = [
            "name",
            "code",
            "is_content",
            "default_duration_minutes",
            "default_delivery",
            "spans_all_rooms",
            "open_for_proposals",
            "roles",
            "default_role",
            "sort_order",
            "is_active",
        ]
        widgets = {"roles": forms.CheckboxSelectMultiple}
        help_texts = {
            "code": "Upper-case key used by seeds and next year's copy; "
            "cannot change once sessions use the type.",
            "roles": "Leave every box empty for a row that takes no people, "
            "such as a break.",
        }

    def __init__(self, *args, conference, **kwargs):
        super().__init__(*args, **kwargs)
        self.conference = conference
        self.instance.conference = conference
        keep = Q(is_active=True) | Q(pk=self.instance.default_role_id)
        if self.instance.pk:
            keep |= Q(session_types=self.instance)  # a retired role still on it
        roles = (
            PresenterRole.objects.filter(conference=conference).filter(keep).distinct()
        )
        self.fields["roles"].queryset = roles
        self.fields["default_role"].queryset = roles
        if self.instance.pk and self.instance.sessions.exists():
            self.fields["code"].disabled = True
        # Every type of an in-person edition is live.
        if is_in_person(conference):
            del self.fields["default_delivery"]
            self.instance.default_delivery = Delivery.LIVE

    def clean_code(self):
        return _unique_code(self, SessionType, "session type")

    def clean(self):
        cleaned = super().clean()
        default = cleaned.get("default_role")
        roles = cleaned.get("roles")
        if default is not None and roles is not None and default not in roles:
            self.add_error(
                "default_role", "The default role must be one of the allowed roles."
            )
        return cleaned


class AdhocItemForm(forms.Form):
    """A one-off checklist item for one presenter (design §9.2)."""

    title = forms.CharField(max_length=200)
    owner_kind = forms.ChoiceField(
        choices=ItemOwner.choices, initial=ItemOwner.ORGANIZER, label="Owner"
    )
    due_date = forms.DateField(
        required=False, widget=forms.DateInput(attrs={"type": "date"})
    )
    owner = forms.ChoiceField(required=False, label="Assignee")
    description_md = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={"rows": 2}),
        help_text=MARKDOWN_HELP,
    )

    def __init__(self, *args, conference, **kwargs):
        super().__init__(*args, **kwargs)
        self.conference = conference
        self.fields["owner"].choices = owner_choices(conference)

    def clean_owner(self):
        """Returns ``(assignee, team)``."""
        return clean_owner_value(self)


def team_candidates(conference):
    return Team.objects.filter(conference=conference).order_by("short_name")


def owner_choices(conference):
    """Select options for handing an item to a person or a team."""
    people = [
        (format_owner(user=u.pk), picker_label(u))
        for u in assignee_candidates(conference)
    ]
    teams = [
        (format_owner(team=t.pk), f"{t.short_name} team")
        for t in team_candidates(conference)
    ]
    return [("", "Unassigned"), ("People", people), ("Teams", teams)]


def clean_owner_value(form):
    """The shared ``clean_owner`` for the forms carrying that select:
    turns its value into ``(assignee, team)``, neither or exactly one."""
    kind, pk = parse_owner(form.cleaned_data["owner"])
    if kind is None:
        return None, None
    if kind == "user":
        return assignee_candidates(form.conference).get(pk=pk), None
    return None, team_candidates(form.conference).get(pk=pk)


class AssignItemForm(forms.Form):
    """One select: a person or a team (an item is never owned by both)."""

    owner = forms.ChoiceField(required=False, label="Assignee")

    def __init__(self, *args, conference, **kwargs):
        super().__init__(*args, **kwargs)
        self.conference = conference
        self.fields["owner"].choices = owner_choices(conference)

    def clean_owner(self):
        """Returns ``(assignee, team)``."""
        return clean_owner_value(self)


class ReadinessGateForm(forms.ModelForm):
    """Add a gate: a switch organizers flip for work the portal cannot see."""

    class Meta:
        model = ReadinessGate
        fields = ["code", "name", "waiting_note", "description"]
        widgets = {"description": forms.Textarea(attrs={"rows": 2})}
        help_texts = {
            "code": "What a template line names, e.g. tech-check-open.",
        }


class ChecklistTemplateForm(forms.ModelForm):
    class Meta:
        model = ChecklistTemplate
        fields = ["scope", "name", "kind", "role", "delivery", "is_active"]
        help_texts = {
            "kind": "Session templates may leave this blank to apply to every kind.",
            "role": "Presenter templates: which role on the session this applies to.",
            "delivery": "Session templates: live or pre-recorded.",
        }

    def __init__(self, *args, conference, **kwargs):
        super().__init__(*args, **kwargs)
        self.conference = conference
        self.instance.conference = conference
        keep_kind = Q(is_active=True) | Q(pk=self.instance.kind_id)
        keep_role = Q(is_active=True) | Q(pk=self.instance.role_id)
        self.fields["kind"].queryset = SessionType.objects.filter(
            conference=conference
        ).filter(keep_kind)
        self.fields["role"].queryset = PresenterRole.objects.filter(
            conference=conference
        ).filter(keep_role)
        # In person, a session template can only be live, so
        # there is nothing to choose.
        self.in_person = is_in_person(conference)
        if self.in_person:
            del self.fields["delivery"]

    def clean(self):
        """Per-edition uniqueness of the key; the model's ``clean()`` (run by
        the ModelForm after this) reports the scope/role/delivery rules."""
        cleaned = super().clean()
        if self.in_person and cleaned.get("scope") == ChecklistScope.SESSION:
            cleaned["delivery"] = self.instance.delivery = Delivery.LIVE
        if self.errors:
            return cleaned
        clash = ChecklistTemplate.objects.filter(
            conference=self.conference,
            scope=cleaned.get("scope"),
            kind=cleaned.get("kind"),
            role=cleaned.get("role"),
            delivery=cleaned.get("delivery", ""),
        )
        if self.instance.pk:
            clash = clash.exclude(pk=self.instance.pk)
        if clash.exists():
            self.add_error(
                "kind", "A template with this scope, kind and role/delivery exists."
            )
        return cleaned


class ChecklistTemplateItemForm(forms.ModelForm):
    class Meta:
        model = ChecklistTemplateItem
        fields = [
            "title",
            "owner",
            "description_md",
            "due_anchor",
            "due_offset_days",
            "auto_complete_rule",
            "requires_asset_kind",
            "requires_asset_language",
            "requires_handbook",
            "per_translation_language",
            "once_per_presenter",
            "is_required",
            "assignee_default",
            "default_team_name",
            "ready_rule",
            "ready_gate_code",
            "waits_for",
            "waiting_note",
        ]
        widgets = {"description_md": forms.Textarea(attrs={"rows": 5})}
        help_texts = {
            "description_md": MARKDOWN_HELP
            + " Speakers see this under the title on their to-do list.",
            "auto_complete_rule": "Pick a rule and the portal ticks the item itself.",
            "due_anchor": 'For a series of dates, "before the event starts" counts '
            "from the speaker's own date, once their session is scheduled.",
        }

    def __init__(self, *args, conference, **kwargs):
        super().__init__(*args, **kwargs)
        # The guide is picked from the edition's guides, not typed.
        choices = [("", f"{DEFAULT_GUIDE_KEY} (default)")] + [
            (key, f"{title} ({key})")
            for key, title in Handbook.keys(conference)
            if key != DEFAULT_GUIDE_KEY
        ]
        self.fields["requires_handbook"] = forms.ChoiceField(
            choices=choices,
            required=False,
            label="Guide",
            help_text='Which guide the "read the guide" rule checks.',
        )
        self.fields["default_team_name"] = forms.ChoiceField(
            choices=[("", "—")]
            + [(t.short_name, t.short_name) for t in team_candidates(conference)],
            required=False,
            label="Default team",
            help_text='With "A named team": which team starts with the item.',
        )
        # The three things a line can wait for before anyone may start it.
        self.fields["ready_gate_code"] = forms.ChoiceField(
            choices=[("", "—")]
            + [
                (gate.code, f"{gate.name} ({gate.code})")
                for gate in ReadinessGate.objects.filter(conference=conference)
            ],
            required=False,
            label="Wait for a gate",
            help_text="A switch organizers flip, for work the portal cannot see.",
        )
        self.fields["waits_for"].queryset = ChecklistTemplateItem.objects.filter(
            template__conference=conference
        ).exclude(pk=self.instance.pk or 0)
        self.fields["waits_for"].label = "Wait for another line"


class NewHandbookForm(forms.Form):
    """Start another guide for the edition (workshop, keynote, performer...)."""

    key = forms.SlugField(max_length=40, help_text="Short identifier, e.g. workshop.")
    title = forms.CharField(max_length=200)

    def __init__(self, *args, conference, **kwargs):
        super().__init__(*args, **kwargs)
        self.conference = conference

    def clean_key(self):
        key = self.cleaned_data["key"].lower()
        if Handbook.objects.filter(conference=self.conference, key=key).exists():
            raise forms.ValidationError("A guide with this key already exists.")
        return key


class HandbookForm(forms.ModelForm):
    class Meta:
        model = Handbook
        fields = ["title", "url", "body_md"]
        widgets = {"body_md": forms.Textarea(attrs={"rows": 6})}
        help_texts = {"body_md": MARKDOWN_HELP + " Optional."}


class PresenterInviteForm(InviteForm):
    """Invite from the presenter page: pick one of their sessions, any other
    session of the edition (they are added to it with the chosen role), or
    the conference in general, and write the note."""

    session = forms.ChoiceField(required=False, label="Invite to")
    role = forms.ModelChoiceField(
        queryset=PresenterRole.objects.none(),
        required=False,
        label="Role on a new session",
        help_text=(
            "Only used when the session is not yet one of theirs. Left "
            "blank, the session type's own role is used."
        ),
    )

    def __init__(self, *args, presenter, **kwargs):
        super().__init__(*args, **kwargs)
        self.presenter = presenter
        self.links = list(
            presenter.session_presenters.select_related("session", "role").order_by(
                "session__title"
            )
        )
        linked = {link.session_id for link in self.links}
        theirs = [
            (str(link.session_id), f"{link.session.title} ({link.role.name})")
            for link in self.links
        ]
        # Every other session someone could be invited to. A type with no
        # active role is one nobody presents (a break, a social), so it is
        # not on the list.
        others = [
            (str(session.pk), f"{session.title} ({session.kind.name})")
            for session in Session.objects.for_conference(presenter.conference)
            .exclude(status=SessionStatus.CANCELLED)
            .exclude(pk__in=linked)
            .filter(kind__roles__is_active=True)
            .select_related("kind")
            .order_by("title")
            .distinct()
        ]
        choices = [("", "The event in general (to propose a session)")]
        if theirs:
            choices.append(("Their sessions", theirs))
        if others:
            choices.append(("Other sessions", others))
        self.fields["session"].choices = choices
        self.fields["role"].queryset = PresenterRole.objects.filter(
            conference=presenter.conference, is_active=True
        ).order_by("sort_order", "name")
        self.order_fields(["session", "role", "message_md"])

    def clean_session(self):
        """The choices were built from this edition and ChoiceField has
        already refused anything else."""
        value = self.cleaned_data["session"]
        if not value:
            return None
        for link in self.links:
            if str(link.session_id) == value:
                return link.session
        return (
            Session.objects.for_conference(self.presenter.conference)
            .select_related("kind", "kind__default_role")
            .get(pk=value)
        )

    @property
    def is_new_session(self):
        """Whether the chosen session is not yet one of the presenter's."""
        session = self.cleaned_data.get("session")
        return session is not None and session.pk not in {
            link.session_id for link in self.links
        }

    def clean(self):
        """A role is needed only when they are being added to a session, and
        it has to be one that session's type allows: a panel has no
        Performer. Left blank, the type's own default is used."""
        cleaned = super().clean()
        if not self.is_new_session:
            cleaned["role"] = None
            return cleaned
        kind = cleaned["session"].kind
        role = cleaned.get("role") or kind.default_role
        if role is None:
            self.add_error("role", f"A {kind.name} has no role to add them with.")
        elif not kind.roles.filter(pk=role.pk).exists():
            self.add_error("role", f"A {kind.name} has no {role.name} role.")
        else:
            cleaned["role"] = role
        return cleaned


class SpeakerOnboardingForm(forms.Form):
    """First visit after accepting: account details, the agreements every
    portal account carries, and an optional password.

    Leaving both password fields blank keeps sign-in by emailed code.
    """

    username = forms.CharField(
        max_length=150,
        validators=[UnicodeUsernameValidator()],
        help_text="Letters, digits and @/./+/-/_ only.",
    )
    first_name = forms.CharField(max_length=150)
    last_name = forms.CharField(max_length=150, required=False)
    pronouns = forms.CharField(max_length=100, required=False)
    coc_agreement = forms.BooleanField(
        label="I agree to the Code of Conduct",
        help_text="You must agree to our Code of Conduct to use this site.",
    )
    tos_agreement = forms.BooleanField(
        label="I agree to the Terms of Service",
        help_text="You must agree to our Terms of Service to use this site.",
    )
    password1 = forms.CharField(
        label="Password (optional)",
        required=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
        help_text="Leave blank to keep signing in with a code sent to your email.",
    )
    password2 = forms.CharField(
        label="Password again",
        required=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user

    def clean_username(self):
        username = self.cleaned_data["username"]
        if (
            User.objects.filter(username__iexact=username)
            .exclude(pk=self.user.pk)
            .exists()
        ):
            raise forms.ValidationError("That username is taken.")
        return username

    def clean(self):
        cleaned = super().clean()
        password = cleaned.get("password1")
        if password or cleaned.get("password2"):
            if password != cleaned.get("password2"):
                self.add_error("password2", "The two passwords do not match.")
            else:
                try:
                    validate_password(password, self.user)
                except ValidationError as exc:
                    self.add_error("password1", exc)
        return cleaned

    @property
    def sets_password(self):
        return bool(self.cleaned_data.get("password1"))

    def save(self):
        """Update the account, create the portal profile, set the password."""
        user = self.user
        user.username = self.cleaned_data["username"]
        user.first_name = self.cleaned_data["first_name"]
        user.last_name = self.cleaned_data["last_name"]
        if self.sets_password:
            user.set_password(self.cleaned_data["password1"])
        user.save()
        profile, _ = PortalProfile.objects.get_or_create(user=user)
        profile.pronouns = self.cleaned_data["pronouns"]
        profile.coc_agreement = True
        profile.tos_agreement = True
        profile.save()
        # The account's pronouns are the record from here on.
        push_handles(user)
        return profile


def one_line(value):
    """Collapse any run of whitespace, newlines included, to single spaces.

    A title reaches four email subjects, and Django refuses a header with a
    newline in it: the rows would commit and every email about that
    proposal would die, including the one telling the speaker they are in.
    ``strip=True`` only trims the ends, so the collapse happens here.
    """
    return " ".join(value.split())


class SessionTypeChoiceField(forms.ModelChoiceField):
    """Radio labels that say what picking one means.

    The duration and whether it is live or pre-recorded follow from the
    type, and nothing later on the form lets someone change them, so they
    belong beside the choice rather than in a paragraph above it.
    """

    def label_from_instance(self, obj):
        return (
            f"{obj.name} · {obj.default_duration_minutes} minutes · "
            f"{obj.get_default_delivery_display()}"
        )


class ProposalSessionForm(forms.ModelForm):
    """The session half of the propose-a-session form.

    The same fields a speaker edits later, plus the type, which decides the
    duration and the role they get. Only the types an edition opened for
    proposals are offered, so nobody proposes a coffee break.
    """

    # A radio group, not a dropdown: there are two or three of these, the
    # choice decides the shape of everything below it, and a dropdown hides
    # what the alternatives are behind a click.
    kind = SessionTypeChoiceField(
        queryset=SessionType.objects.none(),
        widget=forms.RadioSelect,
        empty_label=None,
        label="What kind of session",
    )
    # Four short answers, same reasoning as the type. Blank stays a choice
    # someone can make on purpose rather than a dash at the top of a list:
    # plenty of proposals genuinely do not know yet.
    level = forms.ChoiceField(
        choices=[("", "Not sure yet"), *SessionLevel.choices],
        widget=forms.RadioSelect,
        required=False,
        label="Level",
    )

    class Meta:
        model = Session
        fields = [
            "kind",
            "title",
            "summary_md",
            "outline_md",
            "prerequisites_md",
            "audience_md",
            "level",
            "language",
        ]
        widgets = {
            "summary_md": forms.Textarea(attrs={"rows": 4}),
            "outline_md": forms.Textarea(attrs={"rows": 6}),
            "prerequisites_md": forms.Textarea(attrs={"rows": 3}),
            "audience_md": forms.Textarea(attrs={"rows": 3}),
        }
        help_texts = {
            "summary_md": MARKDOWN_HELP + " What attendees would see on the schedule.",
            "outline_md": MARKDOWN_HELP + " How you would spend the time.",
            "prerequisites_md": MARKDOWN_HELP + " What someone needs to follow it.",
            "audience_md": MARKDOWN_HELP + " Who it is for.",
        }

    def __init__(self, *args, conference, **kwargs):
        super().__init__(*args, **kwargs)
        self.conference = conference
        # The model checks that the type belongs to the session's edition,
        # and validation runs before the view can set it.
        self.instance.conference = conference
        self.fields["kind"].queryset = proposable_types(conference)
        self.fields["title"].required = True
        self.fields["summary_md"].required = True
        drop_unasked_fields(self, conference)

    def clean_title(self):
        return one_line(self.cleaned_data["title"])

    def clean_kind(self):
        """The queryset already refuses a type from another edition or one
        that is not open; this is the guard behind it."""
        kind = self.cleaned_data["kind"]
        if not proposable_types(self.conference).filter(pk=kind.pk).exists():
            raise ValidationError("That kind of session is not open for proposals.")
        return kind


class ProposalProfileForm(HandleFieldsMixin, forms.ModelForm):
    """The "about you" half, for someone the portal has never met.

    A speaker who already has a presenter row does not see this: they
    filled it in when they accepted. The handles come from the person's
    record (a volunteer finds theirs filled in); the view writes them
    back once the row has its user.
    """

    HANDLE_COLUMNS = PRESENTER_COLUMNS
    PRONOUNS_FIELD = "pronouns"

    timezone = optional_timezone(
        "Optional: so we show you times in yours, and know when to reach you."
    )

    def clean_display_name(self):
        """A name reaches email headers too; see ``one_line``."""
        return one_line(self.cleaned_data["display_name"])

    class Meta:
        model = Presenter
        fields = [
            "display_name",
            "pronouns",
            "bio_md",
            "headshot",
            "location",
            "timezone",
            "website_url",
            "github_username",
            "mastodon_url",
            "linkedin_url",
            "bluesky_username",
            "discord_username",
        ]
        widgets = {"bio_md": forms.Textarea(attrs={"rows": 6})}
        help_texts = {
            "bio_md": MARKDOWN_HELP + " A couple of sentences is plenty.",
            "headshot": "A square photo works best. You can add one later.",
            "discord_username": DISCORD_HELP,
        }

    def __init__(self, *args, user=None, conference=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["display_name"].required = True
        self.fields["bio_md"].required = True
        drop_discord_without_chat(self, conference)
        drop_timezone_in_person(self, conference)
        self.init_handles(user)


# What a mail client would turn into a link on its own: a scheme, "www.",
# or words joined by a dot where the last one reads as a domain ending
# ("example.com", "t.me/x"). A capitalised word after the dot is a name
# typed without a space ("Dr.Anita", "MD.RAHMAN") unless it is one of the
# endings everyone knows.
WEB_PREFIX = re.compile(r"://|www\.", re.IGNORECASE)
DOTTED_WORD = re.compile(r"(?<=[a-z0-9-])\.([a-z]{2,})(?![a-z])(/?)", re.IGNORECASE)
KNOWN_ENDINGS = frozenset(
    "com org net io me co info biz xyz link site online top".split()
)
NOT_A_NAME = (
    "Write the person's name here, not a web address. " "Put a space after a full stop."
)


def reads_as_web_address(text):
    """Whether a mail client would make some of ``text`` a link."""
    if WEB_PREFIX.search(text):
        return True
    return any(
        slash or ending.islower() or ending.lower() in KNOWN_ENDINGS
        for ending, slash in DOTTED_WORD.findall(text)
    )


class CoPresenterForm(forms.Form):
    """Someone a proposal's speaker presents with: a name and where to
    write to them, as an organizer adding a presenter gives. Nothing here
    looks the address up, so the form says nothing about who has an
    account."""

    name = forms.CharField(max_length=200)
    email = forms.EmailField(label="Email address")

    def clean_name(self):
        """A name reaches email headers too; see ``one_line``.

        It also opens an email to someone who did not ask for it, under the
        event's name. Markup in it is escaped there, but a bare web address
        needs none: mail clients make it a link themselves, so it is
        refused here.
        """
        name = one_line(self.cleaned_data["name"])
        if reads_as_web_address(name):
            raise ValidationError(NOT_A_NAME)
        return name

    def clean_email(self):
        return self.cleaned_data["email"].strip().lower()


class BaseCoPresenterFormSet(forms.BaseFormSet):
    """The co-presenter rows of the proposal form. A row left empty is no
    co-presenter; ``own_emails`` are the sender's addresses, which would
    invite them to their own proposal."""

    def __init__(self, *args, own_emails=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.own_emails = {email.strip().lower() for email in own_emails if email}

    @property
    def named(self):
        """The rows someone filled in, once the formset is valid."""
        return [form.cleaned_data for form in self.forms if form.cleaned_data]

    def clean(self):
        seen = set()
        for form in self.forms:
            email = form.cleaned_data.get("email") if form.is_valid() else None
            if not email:
                continue
            if email in self.own_emails:
                form.add_error("email", "That is your own address.")
            elif email in seen:
                form.add_error("email", "You have already named this address.")
            seen.add(email)


def co_presenter_formset(limit):
    """The formset class for an edition that lets speakers invite
    ``limit`` co-presenters: one row to start with, no more than the
    limit."""
    return forms.formset_factory(
        CoPresenterForm,
        formset=BaseCoPresenterFormSet,
        extra=1,
        max_num=limit,
        validate_max=True,
    )


class SpeakerSettingsForm(forms.ModelForm):
    """The edition's speaker settings, in the portal rather than the Django
    admin: session proposals, where replies and reminders go, the
    event's timezone, the schedule grid's step, and the media switches
    the edition has use for."""

    conference_timezone = forms.ChoiceField(
        label="Event timezone",
        choices=timezone_choices,
        help_text="Times are shown in it for organizers, and for speakers who "
        "do not name their own.",
    )

    class Meta:
        model = SpeakerSettings
        fields = [
            "proposals_open",
            "proposals_intro_md",
            "max_co_presenter_invitations",
            "organizers_email",
            "conference_timezone",
            "schedule_step_minutes",
            "default_premiere_location",
            "default_video_length_limit_minutes",
            "media_for_speakers",
            "auto_transcribe",
        ]
        labels = {
            "proposals_open": "Taking proposals",
            "proposals_intro_md": "Proposal form intro",
            "organizers_email": "Speaker team address",
            "schedule_step_minutes": "Schedule grid step",
            "default_premiere_location": "Default premiere",
            "default_video_length_limit_minutes": "Default video length limit (minutes)",
            "media_for_speakers": "Speakers see their files",
            "auto_transcribe": "Transcribe videos automatically",
        }
        widgets = {"proposals_intro_md": forms.Textarea(attrs={"rows": 4})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        conference = self.instance.conference
        # Only what this edition can use: no premiere in person, no length
        # limit unless speakers pre-record, no files without recordings.
        if is_in_person(conference):
            self.fields.pop("default_premiere_location")
        if recordings(conference) != Recordings.SPEAKERS:
            self.fields.pop("default_video_length_limit_minutes")
        if recordings(conference) == Recordings.NONE:
            self.fields.pop("media_for_speakers")
            self.fields.pop("auto_transcribe")


class ProposalQuestionForm(forms.ModelForm):
    """One question of the edition's own on the proposal form. What it is
    about, how it is asked, its choices and who reads the answer are fixed
    once anyone has answered: the stored answers have that shape, and were
    given on the promise the form made. The wording, the order and whether
    it is still asked stay editable."""

    class Meta:
        model = ProposalQuestion
        fields = [
            "about",
            "label",
            "help_text",
            "kind",
            "options",
            "required",
            "visibility",
            "order",
            "is_active",
        ]
        labels = {
            "about": "What it is about",
            "kind": "Asked as",
            "options": "Choices",
            "help_text": "Help text",
        }
        help_texts = {
            "about": "A speaker answers a question about themselves once per "
            "edition, however many sessions they propose.",
            "visibility": "The form tells the person answering who will read it. "
            "They always see their own answers.",
        }
        widgets = {
            "help_text": forms.Textarea(attrs={"rows": 2}),
            "options": forms.Textarea(attrs={"rows": 4}),
        }

    def __init__(self, *args, conference, **kwargs):
        super().__init__(*args, **kwargs)
        self.conference = conference
        if not self.instance.conference_id:
            self.instance.conference = conference
        self.answered = bool(self.instance.pk) and self.instance.answers.exists()
        if self.answered:
            for name in ("about", "kind", "options", "visibility"):
                self.fields[name].disabled = True
                self.fields[name].help_text = (
                    "Fixed: this question has answers. Switch it off and add a "
                    "new one to ask differently."
                )

    def clean_label(self):
        return one_line(self.cleaned_data["label"])

    def clean(self):
        cleaned = super().clean()
        kind, options = cleaned.get("kind"), cleaned.get("options", "")
        if kind:
            try:
                cleaned["options"] = validate_options(kind, options)
            except ValidationError as error:
                self.add_error("options", error)
        label, about = cleaned.get("label"), cleaned.get("about")
        if label and about:
            clash = ProposalQuestion.objects.filter(
                conference=self.conference, about=about, label__iexact=label
            )
            if self.instance.pk:
                clash = clash.exclude(pk=self.instance.pk)
            if clash.exists():
                self.add_error(
                    "label", "There is already a question with this wording."
                )
        return cleaned


class BuiltInFieldsForm(forms.ModelForm):
    """Which of the switchable built-in session fields this edition asks."""

    class Meta:
        model = SpeakerSettings
        fields = ["asks_prerequisites", "asks_language"]
        labels = {"asks_prerequisites": "Prerequisites", "asks_language": "Language"}
        widgets = {
            name: forms.CheckboxInput(attrs={"class": "form-check-input"})
            for name in fields
        }


class CopyQuestionsForm(forms.Form):
    """Pick an edition whose questions to copy into this one."""

    source = forms.ModelChoiceField(
        queryset=Conference.objects.none(),
        label="Copy the questions of",
        empty_label=None,
    )

    def __init__(self, *args, conference, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["source"].queryset = (
            Conference.objects.filter(proposal_questions__is_active=True)
            .exclude(pk=conference.pk)
            .distinct()
            .order_by("-year")
        )

    @property
    def has_sources(self):
        return self.fields["source"].queryset.exists()


class RoomForm(forms.ModelForm):
    """A room of the edition: where sessions happen. In person it is a
    room at the venue; online, usually a Discord channel."""

    class Meta:
        model = Room
        fields = ["name", "kind", "venue", "url", "discord_id", "is_active"]
        labels = {"url": "Link", "is_active": "In use"}
        help_texts = {
            "url": "A map of the room, or the channel's invite link.",
            "is_active": "Off keeps the room for past slots but leaves it "
            "out of the schedule editor.",
        }

    def __init__(self, *args, conference, **kwargs):
        super().__init__(*args, **kwargs)
        self.conference = conference
        if not self.instance.conference_id:
            self.instance.conference = conference
        if is_in_person(conference):
            # Online-only kinds are noise in person; a room is a room, and a
            # new one is at the edition's venue until told otherwise.
            self.fields["kind"].initial = RoomKind.ROOM
            if not self.instance.pk:
                self.fields["venue"].initial = conference.venue_id
        if not conference.uses_discord:
            del self.fields["discord_id"]

    def clean_name(self):
        return self.cleaned_data["name"].strip()

    def clean(self):
        # A name is unique within its venue: two venues may each have a
        # "Ballroom A". The online rooms are unique among themselves.
        cleaned = super().clean()
        name, venue = cleaned.get("name"), cleaned.get("venue")
        if name:
            clash = Room.objects.filter(
                conference=self.conference, name__iexact=name, venue=venue
            )
            if self.instance.pk:
                clash = clash.exclude(pk=self.instance.pk)
            if clash.exists():
                self.add_error(
                    "name",
                    (
                        "This venue already has a room by that name."
                        if venue
                        else "This edition already has an online room by that name."
                    ),
                )
        return cleaned
