"""Speakers on has_perm: a Program-team member runs
the program with no Django flag, a Recordings-team member reads it and cannot
invite, and liaison scoping is untouched (the existing suites cover it)."""

import pytest
from django.contrib.auth.models import User
from django.urls import reverse

from speakers.constants import SessionStatus
from speakers.emails import organizer_recipients
from speakers.media import fetches_every_file
from tests.grants import LIAISE_ONLY, on_team

from .factories import (
    add_presenter,
    make_presenter,
    make_proposal,
    make_session,
    make_settings,
)

SESSIONS = reverse("speakers:session_list")
NEW_SESSION = reverse("speakers:session_create")
PRESENTERS = reverse("speakers:presenter_list")
NEW_PRESENTER = reverse("speakers:presenter_create")
QUEUE = reverse("speakers:proposal_queue")
TEMPLATES = reverse("speakers:template_list")
HANDBOOK = reverse("speakers:handbook_list")
TYPES = reverse("speakers:program_types")
GATES = reverse("speakers:readiness_gates")
BOARD = reverse("speakers:checklist_board")


@pytest.fixture
def enabled(conference):
    return make_settings(conference, proposals_open=True)


@pytest.fixture
def programmer(join_team):
    return join_team(
        User.objects.create_user(username="pat", email="pat@x.org"), "Program"
    )


@pytest.fixture
def designer(join_team):
    return join_team(
        User.objects.create_user(username="dee", email="dee@x.org"), "Recordings"
    )


@pytest.mark.django_db
class TestProgramTeamMember:
    def test_runs_the_program_with_no_flag(
        self, client, programmer, conference, enabled
    ):
        assert not programmer.is_staff and not programmer.is_superuser
        client.force_login(programmer)
        for url in (SESSIONS, NEW_SESSION, PRESENTERS, NEW_PRESENTER, QUEUE, BOARD):
            assert client.get(url).status_code == 200, url
        # Creating a session and inviting from its page.
        response = client.post(
            NEW_SESSION,
            {"kind": conference.session_types.get(code="TALK").pk, "title": "Perms"},
        )
        assert response.status_code == 302
        session = conference.sessions.get(title="Perms")
        page = client.get(session.get_absolute_url()).content.decode()
        assert "New presenter" in page
        # Deciding a proposal.
        presenter = make_presenter(conference)
        proposed = make_session(conference, title="Idea", status=SessionStatus.PROPOSED)
        proposal = make_proposal(proposed, presenter)
        decide = reverse("speakers:proposal_decide", args=[proposal.pk])
        assert client.post(decide, {"decision": "REJECTED"}).status_code == 302
        # Templates and guides are content work the Program set carries.
        assert client.get(TEMPLATES).status_code == 200
        assert client.get(HANDBOOK).status_code == 200

    def test_settings_are_the_leads(self, client, programmer, join_team, enabled):
        client.force_login(programmer)
        assert client.get(TYPES).status_code == 403
        assert client.get(GATES).status_code == 403
        join_team(programmer, "Program", lead=True)
        assert client.get(TYPES).status_code == 200
        assert client.get(GATES).status_code == 200

    def test_rail_offers_what_the_person_holds(
        self, client, programmer, organizer, join_team, enabled
    ):
        client.force_login(organizer)
        content = client.get(SESSIONS).content.decode()
        assert TYPES in content and TEMPLATES in content and HANDBOOK in content
        client.force_login(programmer)
        content = client.get(SESSIONS).content.decode()
        assert TYPES not in content and GATES not in content
        assert TEMPLATES in content and HANDBOOK in content


@pytest.mark.django_db
class TestSpeakerLiaisonsMember:
    def test_sees_their_tasks_page_before_any_assignment(
        self, client, join_team, enabled
    ):
        lena = join_team(User.objects.create_user(username="lena"), "Speaker liaisons")
        client.force_login(lena)
        queue = reverse("speakers:checklist_queue")
        assert client.get(queue).status_code == 200
        assert queue in client.get(reverse("volunteer:index")).content.decode()

    def test_manages_the_program_for_every_speaker(
        self, client, join_team, conference, enabled
    ):
        """Being set on a presenter says who looks after them; the team is
        what lets a liaison in, and it lets them help with everyone."""
        lena = join_team(User.objects.create_user(username="lena"), "Speaker liaisons")
        theirs = make_presenter(conference, display_name="Ada", liaison=lena)
        other = make_presenter(conference, display_name="Grace")
        session = make_session(conference, title="Not theirs")
        client.force_login(lena)
        names = [p.display_name for p in client.get(PRESENTERS).context["table"].data]
        assert names == ["Ada", "Grace"]
        for url in (
            SESSIONS,
            NEW_SESSION,
            NEW_PRESENTER,
            theirs.get_absolute_url(),
            other.get_absolute_url(),
            reverse("speakers:presenter_edit", args=[other.slug]),
            session.get_absolute_url(),
            reverse("speakers:proposal_queue"),
        ):
            assert client.get(url).status_code == 200, url
        assert client.get(reverse("speakers:proposal_queue")).context["can_decide"]
        # Publishing, templates, guides and settings stay with other teams.
        for url in (TEMPLATES, HANDBOOK, TYPES, reverse("speakers:program_publishing")):
            assert client.get(url).status_code == 403, url

    def test_may_take_on_another_speaker(self, client, join_team, conference, enabled):
        """The liaison field records who is in charge of a speaker. It limits
        nobody on the team: they may edit any speaker, that field included,
        and taking a speaker on opens the files of their sessions."""
        lena = join_team(User.objects.create_user(username="lena"), "Speaker liaisons")
        lou = join_team(User.objects.create_user(username="lou"), "Speaker liaisons")
        grace = make_presenter(conference, display_name="Grace", liaison=lou)
        session = make_session(conference, title="Grace's talk")
        add_presenter(session, grace, confirmed=True)
        assert not fetches_every_file(lena, session)
        client.force_login(lena)
        response = client.post(
            reverse("speakers:presenter_edit", args=[grace.slug]),
            {
                "display_name": "Grace",
                "slug": grace.slug,
                "email": "grace@new.example.com",
                "timezone": grace.timezone,
                "liaison": lena.pk,
            },
        )
        assert response.status_code == 302
        grace.refresh_from_db()
        assert grace.liaison == lena
        assert grace.email == "grace@new.example.com"
        assert fetches_every_file(lena, session)

    def test_is_not_offered_the_bulk_file_download(
        self, client, join_team, organizer, enabled
    ):
        """The bulk download belongs to whoever sees session files, so the
        Sessions list offers it to them and not to everyone who manages."""
        export = reverse("speakers:media_export")
        lena = join_team(User.objects.create_user(username="lena"), "Speaker liaisons")
        client.force_login(lena)
        page = client.get(SESSIONS).content.decode()
        assert NEW_SESSION in page and export not in page
        assert client.get(export).status_code == 403
        client.force_login(organizer)
        assert export in client.get(SESSIONS).content.decode()
        recorder = join_team(User.objects.create_user(username="rec"), "Recordings")
        client.force_login(recorder)
        page = client.get(SESSIONS).content.decode()
        assert export in page and NEW_SESSION not in page

    def test_keeps_my_speakers_in_the_rail(
        self, client, join_team, conference, enabled
    ):
        """They see everyone, so the rail entry goes to the presenter list
        narrowed to the presenters they are set on."""
        lena = join_team(User.objects.create_user(username="lena"), "Speaker liaisons")
        lou = join_team(User.objects.create_user(username="lou"), "Speaker liaisons")
        make_presenter(conference, display_name="Ada", liaison=lena)
        make_presenter(conference, display_name="Grace")
        mine = f"{PRESENTERS}?liaison={lena.pk}"
        client.force_login(lena)
        assert mine in client.get(reverse("volunteer:index")).content.decode()
        names = [p.display_name for p in client.get(mine).context["table"].data]
        assert names == ["Ada"]
        client.force_login(lou)
        home = client.get(reverse("volunteer:index")).content.decode()
        assert "My speakers" not in home

    def test_does_not_confirm_the_schedule(
        self, client, join_team, grant_organizer, enabled
    ):
        """Confirming shares the grid with the speakers and, on a public
        program, with the public: it asks for publishing too."""
        lena = join_team(User.objects.create_user(username="lena"), "Speaker liaisons")
        confirm = reverse("speakers:schedule_publish")
        editor = reverse("speakers:schedule_editor")
        client.force_login(lena)
        preview = reverse("speakers:program_preview")
        page = client.get(editor).content.decode()
        assert confirm not in page
        assert preview not in page
        assert client.post(confirm, {"notify": "on"}).status_code == 403
        client.force_login(grant_organizer(User.objects.create_user(username="ola")))
        page = client.get(editor).content.decode()
        assert confirm in page
        assert preview in page

    def test_gets_the_emails_that_go_to_whoever_manages_the_program(
        self, join_team, enabled
    ):
        join_team(
            User.objects.create_user(username="lena", email="lena@x.org"),
            "Speaker liaisons",
        )
        on_team(
            User.objects.create_user(username="lou", email="lou@x.org"),
            "Liaising only",
            grants=LIAISE_ONLY,
        )
        assert organizer_recipients() == ["lena@x.org"]

    def test_liaising_without_the_program_opens_only_the_tasks_page(
        self, client, conference, enabled
    ):
        lou = on_team(
            User.objects.create_user(username="lou"),
            "Liaising only",
            grants=LIAISE_ONLY,
        )
        client.force_login(lou)
        assert client.get(reverse("speakers:checklist_queue")).status_code == 200
        assert client.get(SESSIONS).status_code == 403


@pytest.mark.django_db
class TestRecordingsTeamMember:
    def test_reads_but_cannot_invite(self, client, designer, conference, enabled):
        session = make_session(conference, title="Read me")
        client.force_login(designer)
        assert client.get(SESSIONS).status_code == 200
        assert client.get(PRESENTERS).status_code == 200
        page = client.get(session.get_absolute_url())
        assert page.status_code == 200
        assert "New presenter" not in page.content.decode()
        for url in (NEW_SESSION, NEW_PRESENTER, TEMPLATES, HANDBOOK, TYPES):
            assert client.get(url).status_code == 403, url
        assert client.post(NEW_SESSION, {"title": "No"}).status_code == 403

    def test_staff_flag_alone_opens_nothing(self, client, conference, enabled):
        staff = User.objects.create_user(username="staffy", is_staff=True)
        client.force_login(staff)
        assert client.get(SESSIONS).status_code == 403
        assert client.get(NEW_SESSION).status_code == 403
