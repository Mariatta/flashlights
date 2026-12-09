"""Sample data for the speaker portal in local development.

Builds, on the active edition, every persona and state the speaker module
has: organizer and volunteer accounts (some on teams), sessions of each
kind, presenters who are not yet invited, invited, accepted and onboarded,
a performer with a video over the limit, proposals in every state,
checklists with done, overdue and
upcoming items, team-owned and volunteer-assigned action items, guides and
schedule slots. Idempotent: rerunning updates rather than duplicates.

Refuses to run unless DEBUG is on. All accounts use the password
``password123``.
"""

from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

from django.conf import settings
from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from portal.models import Conference
from portal_account.handles import adopt_role_handles, handles_of
from portal_account.models import PortalProfile
from speakers.checklists import (
    add_adhoc_item,
    assign_item,
    complete_item,
    instantiate_session_checklist,
    skip_item,
)
from speakers.constants import (
    OPEN_ITEM_STATUSES,
    AnswerVisibility,
    Delivery,
    ItemOwner,
    MediaKind,
    MediaStatus,
    QuestionAbout,
    QuestionKind,
    SessionStatus,
)
from speakers.lifecycle import confirm_session_if_ready
from speakers.models import (
    ChecklistItem,
    Handbook,
    MediaAsset,
    Presenter,
    Proposal,
    ProposalAnswer,
    ProposalQuestion,
    PublishedSlot,
    ReadinessGate,
    Room,
    ScheduleSlot,
    Session,
    SessionPresenter,
    SessionType,
    SpeakerSettings,
)
from speakers.program_types import PROPOSABLE_CODES, presenter_role, session_type
from speakers.readiness import refresh_for_conference
from speakers.rules import reevaluate_all
from speakers.seeds import seed_checklists
from speakers.services import (
    accept_invitation,
    approve_proposal,
    reject_proposal,
    send_invitation,
    submit_proposal,
    withdraw_proposal,
)
from volunteer.constants import ApplicationStatus
from volunteer.models import Team, VolunteerProfile
from volunteer.permission_presets import PRESETS, permissions_for

PASSWORD = "password123"

PEOPLE = [
    # username, first, last, email, staff, superuser, volunteer status, teams
    (
        "organizer_lena",
        "Lena",
        "Organizer",
        "lena@example.com",
        True,
        False,
        ApplicationStatus.APPROVED,
        ["Organizers"],
    ),
    (
        "vol_maya",
        "Maya",
        "Designer",
        "maya@example.com",
        False,
        False,
        ApplicationStatus.APPROVED,
        ["Design Team"],
    ),
    (
        "vol_kim",
        "Kim",
        "Editor",
        "kim@example.com",
        False,
        False,
        ApplicationStatus.APPROVED,
        ["Media Team"],
    ),
    (
        "vol_pending",
        "Pat",
        "Pending",
        "pat@example.com",
        False,
        False,
        ApplicationStatus.PENDING,
        [],
    ),
    # A volunteer who also proposes: the same account does both, which is
    # what the propose page tells people.
    (
        "vol_rosa",
        "Rosa",
        "Proposer",
        "rosa@example.com",
        False,
        False,
        ApplicationStatus.APPROVED,
        ["Programs Team"],
    ),
    # Nothing but a portal account, which is all proposing needs.
    ("prop_tess", "Tess", "Hopeful", "tess@example.com", False, False, None, []),
    ("prop_iris", "Iris", "Again", "iris@example.com", False, False, None, []),
]

# Proposals, in every state the queue and My proposals have to show.
# username, presenter name, title, type code, summary, decision
# The edition's own proposal questions: (about, kind, label, help text,
# options, required, who sees the answer, order).
QUESTIONS = [
    (
        QuestionAbout.SESSION,
        QuestionKind.LINKS,
        "Links to writing this session is based on",
        "Blog posts, articles, talks: anything that shows the material.",
        "",
        False,
        AnswerVisibility.TEAM,
        10,
    ),
    (
        QuestionAbout.SESSION,
        QuestionKind.YES_NO,
        "Have you given this session before?",
        "",
        "",
        True,
        AnswerVisibility.TEAM,
        20,
    ),
    (
        QuestionAbout.SESSION,
        QuestionKind.ONE_CHOICE,
        "Track",
        "",
        "Main track\nTools track",
        True,
        AnswerVisibility.PUBLIC,
        30,
    ),
    (
        QuestionAbout.SESSION,
        QuestionKind.LONG_TEXT,
        "Anything else for the organizers?",
        "Scheduling constraints, needs for the room, anything we should know.",
        "",
        False,
        AnswerVisibility.ORGANIZERS,
        40,
    ),
    (
        QuestionAbout.SPEAKER,
        QuestionKind.LINK,
        "A recording of a talk you have given",
        "",
        "",
        False,
        AnswerVisibility.TEAM,
        10,
    ),
    (
        QuestionAbout.SPEAKER,
        QuestionKind.MANY_CHOICES,
        "I am happy to be",
        "",
        "Recorded\nPhotographed\nQuoted on social media",
        False,
        AnswerVisibility.ORGANIZERS,
        20,
    ),
]
#: (session title, question label, value)
SESSION_ANSWERS = [
    (
        "Packaging without tears",
        "Links to writing this session is based on",
        ["https://example.org/packaging-without-tears"],
    ),
    ("Packaging without tears", "Have you given this session before?", False),
    ("Packaging without tears", "Track", "Main track"),
    (
        "Packaging without tears",
        "Anything else for the organizers?",
        "I fly in on the Friday evening, so the afternoon suits me best.",
    ),
    ("A workshop on Django forms", "Have you given this session before?", True),
    ("A workshop on Django forms", "Track", "Main track"),
    ("Live-coding a synth", "Have you given this session before?", False),
    ("Live-coding a synth", "Track", "Tools track"),
]
#: (username, question label, value)
SPEAKER_ANSWERS = [
    (
        "vol_rosa",
        "A recording of a talk you have given",
        "https://example.org/rosa-talk",
    ),
    ("vol_rosa", "I am happy to be", ["Recorded", "Photographed"]),
    ("prop_tess", "I am happy to be", ["Recorded"]),
]

PROPOSALS = [
    (
        "vol_rosa",
        "Rosa Proposer",
        "Packaging without tears",
        "TALK",
        "What to do instead of reading five packaging guides.",
        "PENDING",
    ),
    (
        "prop_tess",
        "Tess Hopeful",
        "A workshop on Django forms",
        "WORKSHOP",
        "Two hours of forms, from the boring parts to the useful ones.",
        "APPROVED",
    ),
    (
        "prop_iris",
        "Iris Again",
        "Live-coding a synth",
        "PERFORMANCE",
        "A set, built from an empty file.",
        "REJECTED",
    ),
    (
        "prop_iris",
        "Iris Again",
        "Notebooks in production",
        "TALK",
        "Taken back for a rewrite before anyone answered it.",
        "WITHDRAWN",
    ),
]

# Session types and presenter roles are rows per edition, so the tables
# below name them by code and the command looks each one up.
SESSIONS = [
    # title, type code, delivery, summary
    (
        "Testing Django applications",
        "WORKSHOP",
        Delivery.LIVE,
        "Hands-on pytest and Django.",
    ),
    (
        "The future of the community",
        "KEYNOTE",
        Delivery.LIVE,
        "Where the community goes next.",
    ),
    (
        "Careers in open source",
        "PANEL",
        Delivery.LIVE,
        "Four paths into open source work.",
    ),
    (
        "Live-coded music with Python",
        "PERFORMANCE",
        Delivery.PRE_RECORDED,
        "A performance.",
    ),
    (
        "Type hints in practice",
        "TALK",
        Delivery.LIVE,
        "Typing a real codebase.",
    ),
    ("Opening", "OPENING", Delivery.LIVE, ""),
    ("Coffee break", "BREAK", Delivery.LIVE, ""),
]

PRESENTERS = [
    # display name, email, timezone, sessions [(title, role)], state, liaison.
    # States: not_invited, invited, accepted (still to pass the welcome page),
    # onboarded (agreements done, bio and headshot in).
    (
        "Ada Lovelace",
        "ada@example.com",
        "Europe/London",
        [("Testing Django applications", "PRESENTER")],
        "onboarded",
        "organizer_lena",
    ),
    (
        "Grace Hopper",
        "grace@example.com",
        "America/New_York",
        [
            ("The future of the community", "PRESENTER"),
            ("Testing Django applications", "PRESENTER"),
            ("Careers in open source", "MODERATOR"),
        ],
        "onboarded",
        "organizer_lena",
    ),
    (
        "Dex Panelist",
        "dex@example.com",
        "Africa/Lagos",
        [("Careers in open source", "PANELIST")],
        "invited",
        None,
    ),
    (
        "Maria Performer",
        "maria@example.com",
        "America/Sao_Paulo",
        [("Live-coded music with Python", "PERFORMER")],
        "onboarded",
        "vol_kim",
    ),
    (
        "Sam Newcomer",
        "sam@example.com",
        "Asia/Tokyo",
        [("Type hints in practice", "PRESENTER")],
        "not_invited",
        None,
    ),
    (
        "Nina Host",
        "nina@example.com",
        "UTC",
        [("Opening", "HOST")],
        "accepted",
        None,
    ),
]


class Command(BaseCommand):
    help = "Generate speaker-portal sample data on the active edition (DEBUG only)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--conference", help="Year or slug; defaults to the active one."
        )

    @transaction.atomic
    def handle(self, *args, **options):
        """One transaction for the lot.

        The phases depend on each other (the checklist states look up
        presenters and the Design Team by name), so a half-built edition
        would fail the next run somewhere else. Either the edition is
        fully seeded or it is untouched.
        """
        if not settings.DEBUG:
            raise CommandError("This command only runs with DEBUG on.")
        self.conference = self._conference(options.get("conference"))
        self.today = timezone.now().date()
        self._settings_and_seeds()
        self.users = self._people()
        self.sessions = self._sessions()
        self.presenters = self._presenters()
        self._proposals()
        self._questions()
        self._schedule()
        self._checklist_states()
        self._performer_video()
        # The handles typed on the rows above become each person's own
        # record, as the migration does for a live database.
        for user in self.users.values():
            adopt_role_handles(user)
        reevaluate_all(self.conference)
        refresh_for_conference(self.conference)
        self.stdout.write(
            self.style.SUCCESS(
                f"Speaker sample data ready on {self.conference}: "
                f"{len(self.users)} people, {len(self.sessions)} sessions, "
                f"{len(self.presenters)} presenters, "
                f"{ChecklistItem.objects.filter(conference=self.conference).count()} "
                "checklist items. Password for every account: password123."
            )
        )

    # -- pieces --------------------------------------------------------------

    def _conference(self, value):
        if value:
            conference = Conference.objects.filter(slug=value).first()
            if conference is None and value.isdigit():
                conference = Conference.objects.filter(year=int(value)).first()
            if conference is None:
                raise CommandError(f"No event matches {value!r}.")
        else:
            conference = Conference.get_active()
            if conference is None:
                raise CommandError("No active event; pass --conference.")
        first_weekend = datetime(conference.year, 12, 5).date()
        # The only row the command changes rather than creates, and only
        # when the edition has no dates at all: the schedule slots below
        # need a first day to hang off.
        if not conference.start_date:
            conference.start_date = first_weekend
            conference.end_date = first_weekend + timedelta(days=1)
            conference.save(update_fields=["start_date", "end_date"])
        return conference

    def _settings_and_seeds(self):
        row, _ = SpeakerSettings.objects.get_or_create(conference=self.conference)
        row.speaker_module_enabled = True
        row.conference_timezone = "UTC"
        row.organizers_email = "organizers@example.com"
        row.translation_languages = ["pt-br"]
        row.default_video_length_limit_minutes = 10
        row.proposals_open = True
        row.proposals_intro_md = (
            "We are taking proposals for this edition. A title and two "
            "sentences is enough to start."
        )
        row.save()
        # Which types people may propose: the rest stay the organizers' to
        # create (opening, breaks, the keynote).
        SessionType.objects.filter(
            conference=self.conference, code__in=PROPOSABLE_CODES
        ).update(open_for_proposals=True)
        seed_checklists(self.conference)
        # One gate open and one shut, so both states are on the sample
        # speaker's list: the tech check is bookable, uploads are not.
        gates = {
            gate.code: gate
            for gate in ReadinessGate.objects.filter(conference=self.conference)
        }
        if "tech-check-open" in gates:
            gates["tech-check-open"].set_open(True, actor=None)
        for key, title, url in (
            ("speaker", "Speaker guide", "https://docs.example.org/speakers/"),
            (
                "workshop",
                "Workshop guide",
                "https://docs.example.org/workshops/",
            ),
            (
                "keynote",
                "Keynote guide",
                "https://docs.example.org/keynotes/",
            ),
        ):
            if Handbook.current(self.conference, key) is None:
                Handbook.objects.create(
                    conference=self.conference,
                    key=key,
                    title=title,
                    url=url,
                    version=Handbook.next_version(self.conference, key),
                ).publish()
        if not Handbook.objects.filter(
            conference=self.conference, key="performer"
        ).exists():
            Handbook.objects.create(
                conference=self.conference,
                key="performer",
                title="Performer guide",
                url="https://docs.example.org/performers/",
            )  # left as a draft on purpose
        Room.objects.get_or_create(
            conference=self.conference,
            name="main-stage",
            defaults={"url": "https://discord.com/channels/1/2"},
        )
        Room.objects.get_or_create(conference=self.conference, name="workshop-room")

    def _people(self):
        users = {}
        for username, first, last, email, staff, superuser, status, teams in PEOPLE:
            user, created = User.objects.get_or_create(
                username=username,
                defaults={"email": email, "first_name": first, "last_name": last},
            )
            if created:
                # Only on creation: a developer who promoted one of these
                # accounts to test something keeps it through a rerun.
                user.is_staff, user.is_superuser = staff, superuser
                user.set_password(PASSWORD)
                user.save()
            PortalProfile.objects.get_or_create(
                user=user, defaults={"coc_agreement": True, "tos_agreement": True}
            )
            if status is not None:
                profile, _ = VolunteerProfile.objects.get_or_create(
                    user=user,
                    conference=self.conference,
                    defaults={
                        "application_status": status,
                        "discord_username": username,
                    },
                )
                for name in teams:
                    team, created = Team.objects.get_or_create(
                        conference=self.conference,
                        short_name=name,
                        defaults={"description": f"{name} (sample)"},
                    )
                    # A team named like a §7.1 preset carries that preset's
                    # sets, so a sample organizer holds what the team grants.
                    if created and name in PRESETS:
                        team.permissions.set(permissions_for(PRESETS[name].members))
                        team.lead_permissions.set(permissions_for(PRESETS[name].leads))
                    profile.teams.add(team)
            users[username] = user
        return users

    def _sessions(self):
        sessions = {}
        for title, code, delivery, summary in SESSIONS:
            session, _ = Session.objects.get_or_create(
                conference=self.conference,
                title=title,
                defaults={
                    "kind": session_type(self.conference, code),
                    "delivery": delivery,
                    "summary_md": summary,
                    "language": "en",
                },
            )
            # The two nobody has to present are ready as soon as they exist.
            if (
                session.kind.code in ("OPENING", "BREAK")
                and session.status == SessionStatus.DRAFT
            ):
                session.confirm()
            sessions[title] = session
        return sessions

    def _presenters(self):
        presenters = {}
        for name, email, tz, links, state, liaison in PRESENTERS:
            presenter, _ = Presenter.objects.get_or_create(
                conference=self.conference,
                email=email,
                defaults={
                    "display_name": name,
                    "timezone": tz,
                    "liaison": self.users.get(liaison),
                },
            )
            for title, role_code in links:
                SessionPresenter.objects.get_or_create(
                    session=self.sessions[title],
                    presenter=presenter,
                    defaults={"role": presenter_role(self.conference, role_code)},
                )
            self._bring_to_state(presenter, state)
            presenters[name] = presenter
        return presenters

    def _bring_to_state(self, presenter, state):
        if state == "not_invited":
            return
        # One invitation per session they are on: accepting it is what
        # confirms them there. Someone on no session yet gets the general
        # one, which invites them to propose.
        sessions = [
            link.session
            for link in presenter.session_presenters.select_related("session")
        ] or [None]
        invitations = []
        for session in sessions:
            invitation = presenter.invitations.filter(session=session).first()
            if invitation is None:
                invitation = presenter.invitations.create(
                    session=session, message_md="We'd love to have you!"
                )
                send_invitation(invitation)
            invitations.append(invitation)
        if state == "invited":
            return
        for invitation in invitations:
            if invitation.accepted_at is None:
                accept_invitation(invitation)
        presenter.refresh_from_db()
        self._clear_required_items(presenter)
        if state == "onboarded":
            # The welcome page (agreements, optional password) is behind them.
            PortalProfile.objects.get_or_create(
                user=presenter.user,
                defaults={"coc_agreement": True, "tos_agreement": True},
            )
            presenter.bio_md = "I write programs and talk about it."
            presenter.headshot = "speakers/headshots/sample.png"
            presenter.pronouns = "she/her"
            presenter.save()

    def _clear_required_items(self, presenter):
        """Tick the presenter's manual required items so the session can
        confirm, whatever the edition's templates mark as required."""
        blocking = presenter.checklist_items.filter(
            is_required=True,
            status__in=OPEN_ITEM_STATUSES,
            auto_complete_rule="",
            # A waiting item cannot be ticked by anyone, here included.
            is_waiting=False,
        )
        for item in blocking:
            complete_item(item, actor=presenter.user)
        for session in Session.objects.filter(session_presenters__presenter=presenter):
            confirm_session_if_ready(session)

    def _proposals(self):
        """Every state a proposal can be in, each with an account to sign
        in as: waiting, approved (the full acceptance path ran), turned
        down, and taken back by the proposer."""
        for username, name, title, code, summary, decision in PROPOSALS:
            user = self.users[username]
            presenter, _ = Presenter.objects.get_or_create(
                conference=self.conference,
                email=user.email,
                defaults={
                    "display_name": name,
                    "timezone": "UTC",
                    "user": user,
                    "discord_username": handles_of(user).get("discord", ""),
                },
            )
            if Proposal.objects.filter(
                conference=self.conference, presenter=presenter, session__title=title
            ).exists():
                continue
            session = Session.objects.create(
                conference=self.conference,
                title=title,
                kind=session_type(self.conference, code),
                delivery=Delivery.LIVE,
                summary_md=summary,
                language="en",
            )
            SessionPresenter.objects.create(
                session=session,
                presenter=presenter,
                # Per type: a performance has a performer, not a presenter.
                role=session.kind.default_role,
            )
            proposal = submit_proposal(presenter, session)
            if decision == "APPROVED":
                approve_proposal(proposal, actor=self.users["organizer_lena"])
            elif decision == "REJECTED":
                reject_proposal(proposal, actor=self.users["organizer_lena"])
            elif decision == "WITHDRAWN":
                withdraw_proposal(proposal, actor=user)

    def _questions(self):
        """The edition's own questions on the proposal form, one of each
        visibility, and the seeded proposers' answers to them."""
        questions = {}
        for (
            about,
            kind,
            label,
            help_text,
            options,
            required,
            visibility,
            order,
        ) in QUESTIONS:
            questions[label], _ = ProposalQuestion.objects.get_or_create(
                conference=self.conference,
                about=about,
                label=label,
                defaults={
                    "kind": kind,
                    "help_text": help_text,
                    "options": options,
                    "required": required,
                    "visibility": visibility,
                    "order": order,
                },
            )
        for title, label, value in SESSION_ANSWERS:
            session = Session.objects.get(conference=self.conference, title=title)
            ProposalAnswer.objects.get_or_create(
                question=questions[label], session=session, defaults={"value": value}
            )
        for username, label, value in SPEAKER_ANSWERS:
            presenter = Presenter.objects.get(
                conference=self.conference, user=self.users[username]
            )
            ProposalAnswer.objects.get_or_create(
                question=questions[label],
                presenter=presenter,
                defaults={"value": value},
            )

    def _schedule(self):
        stage = Room.objects.get(conference=self.conference, name="main-stage")
        start = datetime(self.conference.year, 12, 5, 14, 0, tzinfo=dt_timezone.utc)
        for title, offset in (
            ("Opening", 0),
            ("The future of the community", 1),
            ("Testing Django applications", 2),
        ):
            session = self.sessions[title]
            session.refresh_from_db()
            slot, _ = ScheduleSlot.objects.get_or_create(
                session=session,
                defaults={
                    "room": None if title == "Opening" else stage,
                    "start_utc": start + timedelta(hours=offset),
                },
            )
            # The sample schedule is published: speakers read the snapshot.
            PublishedSlot.objects.get_or_create(
                session=session,
                defaults={
                    "room": slot.room,
                    "start_utc": slot.start_utc,
                    "end_utc": slot.end_utc,
                    "published_at": timezone.now(),
                },
            )
            if session.status == SessionStatus.CONFIRMED:
                session.schedule()

    def _checklist_states(self):
        ada = self.presenters["Ada Lovelace"]
        maya, kim = self.users["vol_maya"], self.users["vol_kim"]
        design = Team.objects.get(conference=self.conference, short_name="Design Team")
        # Deadlines in every state on Ada's list.
        for title, days in (
            ("Register for the event", -3),
            ("Confirm your scheduled slot", 2),
        ):
            ChecklistItem.objects.filter(presenter=ada, title=title).update(
                due_date=self.today + timedelta(days=days)
            )
        guide = ChecklistItem.objects.filter(
            presenter=ada, title="Do a tech check"
        ).first()
        if guide and guide.is_open:
            skip_item(
                guide, actor=self.users["organizer_lena"], note="Done it last year"
            )
        for item in ChecklistItem.objects.filter(
            presenter=ada, owner=ItemOwner.ORGANIZER, title="Promo materials prepared"
        ):
            assign_item(item, team=design, actor=self.users["organizer_lena"])
            item.due_date = self.today + timedelta(days=5)
            item.save(update_fields=["due_date"])
        for item in ChecklistItem.objects.filter(
            presenter=ada, owner=ItemOwner.ORGANIZER, title="Onboarding email sent"
        ):
            assign_item(item, assignee=kim, actor=self.users["organizer_lena"])
            if item.is_open:
                complete_item(item, actor=kim)
        if not ChecklistItem.objects.filter(
            presenter=ada, title="Send us a fun fact"
        ).exists():
            add_adhoc_item(
                self.conference,
                "Send us a fun fact",
                ItemOwner.SPEAKER,
                presenter=ada,
                due_date=self.today + timedelta(days=1),
                actor=self.users["organizer_lena"],
            )
        grace = self.presenters["Grace Hopper"]
        if not ChecklistItem.objects.filter(
            presenter=grace, title="Record a 30-second promo clip"
        ).exists():
            add_adhoc_item(
                self.conference,
                "Record a 30-second promo clip",
                ItemOwner.ORGANIZER,
                presenter=grace,
                session=self.sessions["The future of the community"],
                due_date=self.today - timedelta(days=1),
                assignee=maya,
                actor=self.users["organizer_lena"],
            )

    def _performer_video(self):
        jam = self.sessions["Live-coded music with Python"]
        jam.refresh_from_db()
        if jam.status == SessionStatus.CONFIRMED:
            instantiate_session_checklist(jam)
        if not MediaAsset.objects.filter(
            session=jam, kind=MediaKind.RAW_VIDEO
        ).exists():
            MediaAsset.objects.create(
                session=jam,
                kind=MediaKind.RAW_VIDEO,
                status=MediaStatus.READY,
                duration_seconds=12 * 60 + 30,
                uploaded_by=self.presenters["Maria Performer"].user,
            )
