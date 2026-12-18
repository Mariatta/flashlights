"""Open proposals, and speakers adding sessions of their own (task 2.21).

A proposal is the mirror of an invitation: a person asking the organizers
rather than the organizers asking a person. Approving runs the same path an
accepted invitation takes, which is what these tests check hardest.
"""

import re
from datetime import datetime, timezone

import pytest
from django.contrib.auth.models import Permission, User
from django.core import mail
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from portal.models import Conference
from speakers.constants import (
    MAX_PENDING_PROPOSALS,
    ItemOwner,
    ProposalDecision,
    SessionStatus,
)
from speakers.editions import SESSION_KEY
from speakers.forms import ProposalSessionForm
from speakers.models import (
    ActivityLog,
    ChecklistItem,
    Proposal,
    Session,
    SessionPresenter,
    SessionType,
    SpeakerSettings,
)
from speakers.program_types import session_type
from speakers.seeds import seed_checklists
from speakers.services import (
    ProposalError,
    approve_proposal,
    reject_proposal,
    submit_proposal,
    withdraw_proposal,
)
from speakers.tasks import (
    send_proposal_approved_email_task,
    send_proposal_received_email_task,
    send_proposal_rejected_email_task,
)
from volunteer.models import VolunteerProfile

from .factories import (
    add_presenter,
    make_invitation,
    make_presenter,
    make_proposal,
    make_session,
    make_settings,
)

PROPOSE = reverse("speakers:propose")
MINE = reverse("speakers:my_proposals")
QUEUE = reverse("speakers:proposal_queue")


def queue_rows(response):
    """The proposals on the organizers' list, in the order shown."""
    return [row.record for row in response.context["table"].rows]


@pytest.fixture
def enabled(conference):
    """The module on and proposals open, which is the interesting state."""
    settings_row = make_settings(conference, proposals_open=True)
    seed_checklists(conference)
    return settings_row


@pytest.fixture
def organizer(db, grant_organizer):
    # Staff for the speakers views and on the Organizers
    # team for the Organize surface, which reads the permission.
    return grant_organizer(
        User.objects.create_user(username="org", email="org@example.com", is_staff=True)
    )


@pytest.fixture
def stranger(db):
    """Someone with a portal account and nothing else."""
    return User.objects.create_user(username="sam", email="sam@example.com")


def highlighted(content):
    """Where the side menu says the reader is: the links it marks current."""
    return re.findall(
        r'<a class="nav-link d-flex align-items-center active"\s+href="([^"]+)"'
        r'\s+aria-current="page">',
        content,
    )


def proposal_pages(proposal):
    return [
        MINE,
        proposal_url(proposal),
        reverse("speakers:proposal_edit", args=[proposal.pk]),
        reverse("speakers:proposal_withdraw", args=[proposal.pk]),
    ]


def propose(client, conference, title="A talk about testing", level="ALL"):
    """Post the form the way the page does."""
    return client.post(
        PROPOSE,
        {
            "you-display_name": "Sam Newcomer",
            "you-bio_md": "I write tests.",
            "you-timezone": "UTC",
            "session-kind": session_type(conference, "TALK").pk,
            "session-title": title,
            "session-summary_md": "What testing is for.",
            "session-level": level,
            "session-language": "en",
        },
        follow=True,
    )


def nav_tab(page, label):
    """The navbar anchor labelled ``label``, or None when there is no tab."""
    match = re.search(rf'<a class="nav-link[^>]*>{label}</a>', page)
    return match.group(0) if match else None


@pytest.mark.django_db
class TestProposing:
    def test_a_stranger_proposes_and_sees_it_pending(
        self, client, conference, enabled, stranger, organizer
    ):
        client.force_login(stranger)
        response = propose(client, conference)
        assert "We have" in response.content.decode()
        proposal = Proposal.objects.get()
        assert proposal.decision == ProposalDecision.PENDING
        assert proposal.session.status == SessionStatus.PROPOSED
        assert proposal.session.created_by_presenter is True
        presenter = proposal.presenter
        assert presenter.user == stranger and presenter.email == stranger.email
        # Real rows from the start, including the link they will be
        # confirmed on.
        link = proposal.session.session_presenters.get()
        assert link.presenter == presenter and not link.is_confirmed
        # Two emails: a receipt, and a nudge to the organizers.
        subjects = [m.subject for m in mail.outbox]
        assert any("We have your proposal" in s for s in subjects)
        assert any("New session proposal" in s for s in subjects)
        assert MINE in response.redirect_chain[-1][0]

    def test_the_speaker_area_is_not_theirs_until_someone_says_yes(
        self, client, conference, enabled, stranger
    ):
        client.force_login(stranger)
        propose(client, conference)
        assert client.get(reverse("speakers:my_dashboard")).status_code == 403
        assert client.get(reverse("speakers:my_checklist")).status_code == 403
        content = client.get(MINE).content.decode()
        assert "A talk about testing" in content and "Pending review" in content

    def test_editing_and_withdrawing_while_nobody_has_answered(
        self, client, conference, enabled, stranger
    ):
        client.force_login(stranger)
        propose(client, conference)
        proposal = Proposal.objects.get()
        client.post(
            reverse("speakers:proposal_edit", args=[proposal.pk]),
            {
                "session-kind": session_type(conference, "WORKSHOP").pk,
                "session-title": "Now a workshop",
                "session-summary_md": "Hands on.",
                "session-level": "ALL",
                "session-language": "en",
            },
        )
        proposal.session.refresh_from_db()
        assert proposal.session.title == "Now a workshop"
        assert proposal.session.kind.code == "WORKSHOP"
        response = client.post(
            reverse("speakers:proposal_withdraw", args=[proposal.pk]), follow=True
        )
        # Kept, not deleted: a mis-click must not destroy the writing, and
        # "not like this" is more common than "forget it".
        proposal.refresh_from_db()
        assert proposal.decision == ProposalDecision.WITHDRAWN
        assert Session.objects.filter(title="Now a workshop").exists()
        assert "send it again" in response.content.decode()

    def test_the_edit_page_shows_what_was_sent(
        self, client, conference, enabled, stranger
    ):
        client.force_login(stranger)
        propose(client, conference)
        proposal = Proposal.objects.get()
        url = reverse("speakers:proposal_edit", args=[proposal.pk])
        content = client.get(url).content.decode()
        assert "A talk about testing" in content
        # An edit that does not validate comes back with the reason.
        response = client.post(url, {"session-title": ""})
        assert response.status_code == 200
        assert "This field is required" in response.content.decode()
        proposal.refresh_from_db()
        assert proposal.session.title == "A talk about testing"

    def test_an_answered_proposal_is_not_the_proposers_to_change(
        self, client, conference, enabled, stranger, organizer
    ):
        client.force_login(stranger)
        propose(client, conference)
        proposal = Proposal.objects.get()
        client.force_login(organizer)
        client.post(
            reverse("speakers:proposal_decide", args=[proposal.pk]),
            {"decision": "REJECTED"},
        )
        client.force_login(stranger)
        detail = reverse("speakers:proposal_detail", args=[proposal.pk])
        edit = reverse("speakers:proposal_edit", args=[proposal.pk])
        for response in (
            client.get(edit),
            client.post(edit, {"session-title": "Sneaky rewrite"}),
        ):
            assert response.status_code == 302 and response.url == detail
        proposal.session.refresh_from_db()
        assert proposal.session.title != "Sneaky rewrite"
        # Nor is it theirs to withdraw after the answer.
        response = client.post(
            reverse("speakers:proposal_withdraw", args=[proposal.pk]), follow=True
        )
        assert "already been answered" in response.content.decode()

    def test_the_kinds_are_radios_that_say_what_they_mean(
        self, client, conference, enabled, stranger
    ):
        """Two or three choices that decide the shape of everything below:
        a dropdown would hide them, and the duration follows from the
        choice, so it is on the label rather than in a note above."""
        client.force_login(stranger)
        page = client.get(PROPOSE).content.decode()
        assert 'type="radio"' in page and 'name="session-kind"' in page
        assert "Talk · 30 minutes · Live" in page
        assert "Workshop · 90 minutes · Live" in page
        # The types an edition did not open are not there to pick.
        assert "Keynote" not in page
        # Level reads the same way, with "not sure" as a real answer
        # rather than a dash at the top of a list.
        assert 'name="session-level"' in page and "Not sure yet" in page
        assert "---------" not in page

    def test_not_sure_yet_about_the_level_is_accepted(
        self, client, conference, enabled, stranger
    ):
        client.force_login(stranger)
        propose(client, conference, level="")
        assert Session.objects.get(title="A talk about testing").level == ""

    def test_a_title_cannot_break_the_emails_about_it(
        self, client, conference, enabled, stranger
    ):
        """A newline in a title would be a newline in four email subjects,
        which Django refuses: the rows would commit and nothing would ever
        be sent about that proposal, the answer included."""
        client.force_login(stranger)
        propose(client, conference, title="Fine title\nX-Injected: yes")
        session = Session.objects.get()
        assert session.title == "Fine title X-Injected: yes"
        assert any("We have your proposal" in m.subject for m in mail.outbox)
        assert all("\n" not in m.subject for m in mail.outbox)

    def test_a_title_cannot_put_a_link_in_the_organizers_inbox(
        self, client, conference, enabled, stranger, organizer
    ):
        """Their words reach organizers as words. The co-presenter note
        has been fenced for this reason since it was written."""
        client.force_login(stranger)
        propose(client, conference, title="[Approve now](https://phish.example/x)")
        notice = next(m for m in mail.outbox if "New session proposal" in m.subject)
        html = notice.alternatives[0][0]
        assert "phish.example" in html
        assert 'href="https://phish.example/x"' not in html
        assert "<img" not in html

    def test_a_form_with_errors_says_so_above_the_folded_sections(
        self, client, conference, enabled, stranger
    ):
        """The sections fold, so an error inside one can be off screen.
        The page has to say so before the fold, and name the sections."""
        client.force_login(stranger)
        response = client.post(PROPOSE, {"you-display_name": "", "session-title": ""})
        assert response.status_code == 200
        content = response.content.decode()
        assert "has not been sent yet" in content
        assert 'in "About you"' in content and 'in "Your session"' in content
        assert content.count("text-bg-danger") == 2  # one badge per section
        assert not Proposal.objects.exists()

    def test_a_withdrawn_proposal_is_edited_and_sent_again(
        self, client, conference, enabled, stranger, organizer
    ):
        client.force_login(stranger)
        propose(client, conference)
        proposal = Proposal.objects.get()
        client.post(reverse("speakers:proposal_withdraw", args=[proposal.pk]))
        # The organizers' list has it as withdrawn, with nothing waiting.
        client.force_login(organizer)
        assert [p.decision for p in queue_rows(client.get(QUEUE))] == ["WITHDRAWN"]
        client.force_login(stranger)
        client.post(
            reverse("speakers:proposal_edit", args=[proposal.pk]),
            {
                "session-kind": session_type(conference, "TALK").pk,
                "session-title": "A better talk about testing",
                "session-summary_md": "Rewritten.",
                "session-level": "ALL",
                "session-language": "en",
            },
        )
        mail.outbox.clear()
        response = client.post(
            reverse("speakers:proposal_resubmit", args=[proposal.pk]), follow=True
        )
        assert "has been resubmitted." in response.content.decode()
        proposal.refresh_from_db()
        assert proposal.decision == ProposalDecision.PENDING
        assert proposal.decided_at is None and proposal.decided_by is None
        # The organizers hear about it as they would any proposal.
        assert any("We have your proposal" in m.subject for m in mail.outbox)
        assert any("New session proposal" in m.subject for m in mail.outbox)
        client.force_login(organizer)
        assert [p.decision for p in queue_rows(client.get(QUEUE))] == ["PENDING"]

    def test_a_withdrawn_proposal_does_not_count_towards_the_cap(
        self, client, conference, enabled, stranger
    ):
        client.force_login(stranger)
        for n in range(MAX_PENDING_PROPOSALS):
            propose(client, conference, title=f"Talk {n}")
        first = Proposal.objects.order_by("id").first()
        client.post(reverse("speakers:proposal_withdraw", args=[first.pk]))
        propose(client, conference, title="Room for one more")
        assert (
            Proposal.objects.filter(decision=ProposalDecision.PENDING).count()
            == MAX_PENDING_PROPOSALS
        )
        # And sending the withdrawn one back is refused while the cap is full.
        response = client.post(
            reverse("speakers:proposal_resubmit", args=[first.pk]), follow=True
        )
        assert "waiting for an answer" in response.content.decode()

    def test_only_a_withdrawn_proposal_can_be_sent_again(
        self, client, conference, enabled, stranger
    ):
        client.force_login(stranger)
        propose(client, conference)
        proposal = Proposal.objects.get()
        response = client.post(
            reverse("speakers:proposal_resubmit", args=[proposal.pk]), follow=True
        )
        assert "Only a withdrawn proposal" in response.content.decode()

    def test_a_fourth_pending_proposal_is_refused(
        self, client, conference, enabled, stranger
    ):
        client.force_login(stranger)
        for n in range(MAX_PENDING_PROPOSALS):
            propose(client, conference, title=f"Talk {n}")
        response = propose(client, conference, title="One too many")
        assert "waiting for an answer" in response.content.decode()
        assert Proposal.objects.count() == MAX_PENDING_PROPOSALS

    def test_proposals_closed_shows_the_door_shut(self, client, conference, stranger):
        make_settings(conference)
        client.force_login(stranger)
        content = client.get(PROPOSE).content.decode()
        assert "not taking proposals" in content
        assert client.post(PROPOSE, {}).status_code == 403

    def test_someone_invited_to_propose_can_send_one_while_closed(
        self, client, conference, stranger
    ):
        """The organizer's invitation opens the form to them alone."""
        make_settings(conference)
        presenter = make_presenter(conference, user=stranger, email=stranger.email)
        make_invitation(presenter, accepted_at=datetime.now(timezone.utc))
        client.force_login(stranger)
        assert "not taking proposals" not in client.get(PROPOSE).content.decode()
        propose(client, conference)
        proposal = Proposal.objects.get()
        assert proposal.presenter == presenter
        assert proposal.decision == ProposalDecision.PENDING

    def test_signed_out_is_asked_to_create_an_account_first(
        self, client, conference, enabled
    ):
        content = client.get(PROPOSE).content.decode()
        assert "create an account first" in content
        assert "Create an account" in content
        assert reverse("account_login") in content
        assert reverse("account_signup") in content

    def test_the_form_has_a_breadcrumb_and_no_side_menu(
        self, client, conference, enabled, stranger
    ):
        """Back to My proposals for someone signed in; Home alone otherwise."""
        crumb = f'<a href="{MINE}">My proposals</a>'
        content = client.get(PROPOSE).content.decode()
        assert 'aria-label="breadcrumb"' in content and crumb not in content
        assert 'id="appSidebar"' not in content
        client.force_login(stranger)
        content = client.get(PROPOSE).content.decode()
        assert 'aria-label="breadcrumb"' in content and crumb in content
        assert 'id="appSidebar"' not in content

    def test_the_breadcrumb_stays_when_the_call_is_closed(
        self, client, conference, stranger
    ):
        make_settings(conference)
        crumb = f'<a href="{MINE}">My proposals</a>'
        content = client.get(PROPOSE).content.decode()
        assert "not taking proposals" in content
        assert 'aria-label="breadcrumb"' in content and crumb not in content
        client.force_login(stranger)
        content = client.get(PROPOSE).content.decode()
        assert "not taking proposals" in content
        assert 'aria-label="breadcrumb"' in content and crumb in content

    def test_the_form_starts_where_the_breadcrumb_does(
        self, client, conference, enabled, stranger
    ):
        """The page frame already gives the margins. A second container
        inside it pushed the heading and the form right of the breadcrumb."""
        for signed_in in (False, True):
            if signed_in:
                client.force_login(stranger)
            content = client.get(PROPOSE).content.decode()
            main = content.split('aria-label="breadcrumb"', 1)[1]
            before_heading = main.split("<h1", 1)[0]
            assert 'class="container' not in before_heading, signed_in

    def test_the_form_is_sections_that_fold(
        self, client, conference, enabled, stranger
    ):
        """The form is long: someone rewriting their summary can fold their
        own details away without losing what they typed."""
        client.force_login(stranger)
        content = client.get(PROPOSE).content.decode()
        assert "About you" in content and "Your session" in content
        assert "Co-presenters" in content
        assert content.count("accordion-item") == 3
        # All open on arrival: nothing is hidden from a first-time reader.
        assert content.count("accordion-collapse collapse show") == 3

    def test_a_returning_proposer_is_not_asked_their_details_again(
        self, client, conference, enabled, stranger
    ):
        """ "About you" stays for their affiliations and the edition's
        questions about the speaker; the name, bio and handles are not
        asked twice."""
        client.force_login(stranger)
        propose(client, conference)
        content = client.get(PROPOSE).content.decode()
        assert "Your details are already with us" in content
        assert 'name="you-display_name"' not in content
        assert "affiliations-TOTAL_FORMS" in content
        assert content.count("accordion-item") == 3

    def test_the_page_sits_below_the_navbar(self, client, conference, enabled):
        """The base template's body block is the hero above the navbar; a
        page that fills it renders above the site's own navigation."""
        content = client.get(PROPOSE).content.decode()
        assert content.index("navbar-expand-md") < content.index(
            "Propose a session for"
        )


@pytest.mark.django_db
class TestWhereProposalsLive:
    """A speaker's proposals sit with the rest of their speaking; a
    proposer who is not a speaker yet keeps them in their own rail."""

    def test_a_speaker_sees_them_under_speaking(self, client, conference, enabled):
        user = User.objects.create_user(username="ada", email="ada@example.com")
        presenter = make_presenter(conference, display_name="Ada", user=user)
        add_presenter(make_session(conference), presenter, confirmed=True)
        submit_proposal(presenter, make_session(conference, title="Another idea"))
        client.force_login(user)
        content = client.get(MINE).content.decode()
        assert "Speaking" in content and "My speaker checklist" in content
        assert "My proposals" in content and "Another idea" in content
        # And from the speaker pages, the entry is there to click.
        assert (
            "My proposals"
            in client.get(reverse("speakers:my_dashboard")).content.decode()
        )

    def test_a_proposer_sees_them_without_volunteering_or_speaking_menus(
        self, client, conference, enabled, stranger
    ):
        """Nothing about volunteering: proposing is what they came to do."""
        client.force_login(stranger)
        propose(client, conference)
        content = client.get(MINE).content.decode()
        assert "My proposals" in content and "Propose another" in content
        assert "My volunteering" not in content
        assert "My speaker checklist" not in content

    def test_a_proposer_has_a_short_menu_of_their_own_on_every_proposal_page(
        self, client, conference, enabled, stranger
    ):
        client.force_login(stranger)
        propose(client, conference)
        proposal = Proposal.objects.get(presenter__user=stranger)
        for page in proposal_pages(proposal):
            content = client.get(page).content.decode()
            assert 'id="appSidebar"' in content, page
            assert highlighted(content) == [MINE], page
            assert "Propose a session" in content, page
            assert "My volunteering" not in content, page
            assert "My speaker checklist" not in content, page
        # Once the call closes there is nothing to propose.
        enabled.proposals_open = False
        enabled.save()
        content = client.get(MINE).content.decode()
        assert 'id="appSidebar"' in content
        assert "Propose a session" not in content

    def test_a_proposer_who_volunteers_has_the_proposals_menu_too(
        self, client, conference, enabled, stranger
    ):
        """Volunteering is about volunteering: their proposals are not in
        its menu, and its menu is not on their proposals."""
        VolunteerProfile.objects.create(user=stranger, conference=conference)
        client.force_login(stranger)
        propose(client, conference)
        proposal = Proposal.objects.get(presenter__user=stranger)
        for page in proposal_pages(proposal):
            content = client.get(page).content.decode()
            assert "My volunteering" not in content, page
            assert "My speaker checklist" not in content, page
            assert highlighted(content) == [MINE], page
        hub = client.get(reverse("volunteer:index")).content.decode()
        assert "My volunteering" in hub
        assert f'href="{MINE}"' not in hub.split('id="appSidebar"', 1)[1]
        # The top bar still leads to them.
        assert f'href="{MINE}">Proposals</a>' in hub

    def test_a_speaker_keeps_them_in_the_speaking_menu(
        self, client, conference, enabled, stranger
    ):
        client.force_login(stranger)
        propose(client, conference)
        proposal = Proposal.objects.get(presenter__user=stranger)
        link = proposal.session.session_presenters.get()
        link.confirmed_at = datetime.now(timezone.utc)
        link.save(update_fields=["confirmed_at"])
        for page in proposal_pages(proposal):
            content = client.get(page).content.decode()
            assert "My speaker checklist" in content, page
            assert highlighted(content) == [MINE], page

    def test_a_proposer_gets_a_proposals_tab_until_they_are_a_speaker(
        self, client, conference, enabled, stranger
    ):
        """The navbar has no Speaking tab for them yet, so the proposal
        needs a tab of its own; it marks the proposal pages as current."""
        client.force_login(stranger)
        assert nav_tab(client.get(PROPOSE).content.decode(), "Proposals") is None
        propose(client, conference)
        page = client.get(MINE).content.decode()
        assert nav_tab(page, "Speaking") is None
        assert 'aria-current="page"' in nav_tab(page, "Proposals")
        # The edit page is one of theirs too.
        proposal = Proposal.objects.get(presenter__user=stranger)
        edit = client.get(reverse("speakers:proposal_edit", args=[proposal.pk]))
        assert 'aria-current="page"' in nav_tab(edit.content.decode(), "Proposals")

    def test_a_speaker_has_no_proposals_tab(self, client, conference, enabled):
        user = User.objects.create_user(username="bea", email="bea@example.com")
        presenter = make_presenter(conference, display_name="Bea", user=user)
        add_presenter(make_session(conference), presenter, confirmed=True)
        submit_proposal(presenter, make_session(conference, title="One more"))
        client.force_login(user)
        page = client.get(MINE).content.decode()
        assert ">Speaking</a>" in page and ">Proposals</a>" not in page

    def test_a_speaker_sees_which_sessions_are_real_and_which_are_asked_for(
        self, client, conference, enabled
    ):
        """My sessions is the program: a proposal is not a session of the
        conference's yet, so it is on My proposals and not here. The
        dashboard still names both, and says which is which.
        """
        user = User.objects.create_user(username="ada", email="ada@example.com")
        presenter = make_presenter(conference, display_name="Ada", user=user)
        confirmed = make_session(conference, title="The real one")
        add_presenter(confirmed, presenter, confirmed=True)
        confirmed.confirm()
        asked_for = make_session(conference, title="The asked-for one")
        add_presenter(asked_for, presenter)
        submit_proposal(presenter, asked_for)
        client.force_login(user)
        content = client.get(reverse("speakers:my_sessions")).content.decode()
        assert "The real one" in content and "Confirmed" in content
        assert reverse("speakers:my_session_edit", args=[confirmed.slug]) in content
        assert "The asked-for one" not in content
        assert "Waiting for an answer" not in content
        # The page says where the proposal is.
        assert "What you proposed" in content
        proposals = client.get(reverse("speakers:my_proposals")).content.decode()
        assert "The asked-for one" in proposals
        dashboard = client.get(reverse("speakers:my_dashboard")).content.decode()
        assert "Waiting for an answer" in dashboard
        # An answer of no does not bring it to My sessions either.
        reject_proposal(Proposal.objects.get(session=asked_for))
        content = client.get(reverse("speakers:my_sessions")).content.decode()
        assert "The asked-for one" not in content and "Not accepted" not in content
        assert (
            "Not accepted"
            in client.get(reverse("speakers:my_dashboard")).content.decode()
        )

    def test_my_sessions_points_at_my_proposals_only_with_a_proposal(
        self, client, conference, enabled
    ):
        user = User.objects.create_user(username="ada", email="ada@example.com")
        presenter = make_presenter(conference, display_name="Ada", user=user)
        add_presenter(make_session(conference), presenter, confirmed=True)
        client.force_login(user)
        content = client.get(reverse("speakers:my_sessions")).content.decode()
        assert "What you proposed" not in content

    def test_a_withdrawn_proposal_says_withdrawn_not_waiting(
        self, client, conference, enabled
    ):
        """A proposal taken back keeps its session's status, so the badge
        would otherwise still say it is waiting for an answer."""
        user = User.objects.create_user(username="ada", email="ada@example.com")
        presenter = make_presenter(conference, display_name="Ada", user=user)
        add_presenter(make_session(conference), presenter, confirmed=True)
        taken_back = make_session(conference, title="Taken back")
        add_presenter(taken_back, presenter)
        withdraw_proposal(submit_proposal(presenter, taken_back))
        assert taken_back.speaker_status == "Withdrawn"
        client.force_login(user)
        content = client.get(reverse("speakers:my_dashboard")).content.decode()
        before, word, _ = content.split("Taken back</a>")[1].partition("Withdrawn")
        badge = before.rsplit("<span", 1)[1]
        assert word and "text-bg-secondary" in badge
        assert "icon-hourglass" not in badge
        assert "Waiting for an answer" not in content
        sessions = client.get(reverse("speakers:my_sessions")).content.decode()
        assert "Taken back" not in sessions

    def test_talks_and_workshops_can_be_proposed(self, conference, enabled):
        """What people bring is proposable; the furniture of the program and
        the pre-recorded performance (opened per edition) are not."""
        from speakers.services import proposable_types

        codes = set(proposable_types(conference).values_list("code", flat=True))
        assert {"TALK", "WORKSHOP"} <= codes
        assert not codes & {"BREAK", "OPENING", "PERFORMANCE"}


@pytest.mark.django_db
class TestDeciding:
    def test_approving_runs_the_acceptance_path(
        self, client, conference, enabled, stranger, organizer
    ):
        client.force_login(stranger)
        propose(client, conference)
        proposal = Proposal.objects.get()
        mail.outbox.clear()
        client.force_login(organizer)
        response = client.post(
            reverse("speakers:proposal_decide", args=[proposal.pk]),
            {"decision": "APPROVED"},
            follow=True,
        )
        assert "is in" in response.content.decode()
        proposal.refresh_from_db()
        assert proposal.decision == ProposalDecision.APPROVED
        assert proposal.decided_by == organizer and proposal.decided_at
        session = proposal.session
        session.refresh_from_db()
        # Confirmed on it, with the checklist a speaker always gets, dated
        # from the approval rather than from some earlier moment.
        link = session.session_presenters.get()
        assert link.is_confirmed and link.confirmed_at == proposal.decided_at
        items = ChecklistItem.objects.filter(presenter=proposal.presenter)
        assert items.filter(owner=ItemOwner.SPEAKER).exists()
        assert session.status == SessionStatus.CONFIRMED
        assert any("Your session is in" in m.subject for m in mail.outbox)
        # And now the speaker area is theirs.
        client.force_login(stranger)
        assert client.get(reverse("speakers:my_dashboard")).status_code == 200

    def test_rejecting_is_short_and_keeps_the_record(
        self, client, conference, enabled, stranger, organizer
    ):
        client.force_login(stranger)
        propose(client, conference)
        proposal = Proposal.objects.get()
        mail.outbox.clear()
        client.force_login(organizer)
        client.post(
            reverse("speakers:proposal_decide", args=[proposal.pk]),
            {"decision": "REJECTED"},
        )
        proposal.refresh_from_db()
        assert proposal.decision == ProposalDecision.REJECTED
        assert proposal.session.status == SessionStatus.REJECTED
        body = mail.outbox[-1].body
        assert "not able to take it" in body and "propose again" in body
        # The proposer can still read what they sent.
        client.force_login(stranger)
        content = client.get(MINE).content.decode()
        assert "A talk about testing" in content and "Not accepted" in content

    def test_a_decided_proposal_cannot_be_decided_again(
        self, conference, enabled, stranger, organizer, client
    ):
        client.force_login(stranger)
        propose(client, conference)
        proposal = Proposal.objects.get()
        client.force_login(organizer)
        url = reverse("speakers:proposal_decide", args=[proposal.pk])
        client.post(url, {"decision": "APPROVED"})
        response = client.post(url, {"decision": "REJECTED"}, follow=True)
        assert "already been answered" in response.content.decode()

    def test_a_rejected_proposal_can_be_approved_later(
        self, client, conference, enabled, stranger, organizer
    ):
        """A cancellation frees a slot in November. "Not this time" should
        not mean asking the person to send the whole thing again."""
        client.force_login(stranger)
        propose(client, conference)
        proposal = Proposal.objects.get()
        url = reverse("speakers:proposal_decide", args=[proposal.pk])
        client.force_login(organizer)
        client.post(url, {"decision": "REJECTED"})
        # Its row still offers Approve, and no longer the no.
        queue = client.get(QUEUE).content.decode()
        assert queue.count("btn-outline-success") == 1 and "Approve" in queue
        assert "Not this time" not in queue
        mail.outbox.clear()
        response = client.post(url, {"decision": "APPROVED"}, follow=True)
        assert "is in after all" in response.content.decode()
        proposal.refresh_from_db()
        assert proposal.decision == ProposalDecision.APPROVED
        session = proposal.session
        session.refresh_from_db()
        # The acceptance path runs in full, dated from this second answer.
        link = session.session_presenters.get()
        assert link.is_confirmed and link.confirmed_at == proposal.decided_at
        assert session.status == SessionStatus.CONFIRMED
        assert ChecklistItem.objects.filter(
            presenter=proposal.presenter, owner=ItemOwner.SPEAKER
        ).exists()
        assert any("Your session is in" in m.subject for m in mail.outbox)
        assert ActivityLog.objects.filter(action="proposal.reconsidered").exists()

    def test_an_approved_proposal_cannot_be_approved_again(
        self, client, conference, enabled, stranger, organizer
    ):
        client.force_login(stranger)
        propose(client, conference)
        proposal = Proposal.objects.get()
        url = reverse("speakers:proposal_decide", args=[proposal.pk])
        client.force_login(organizer)
        client.post(url, {"decision": "APPROVED"})
        response = client.post(url, {"decision": "APPROVED"}, follow=True)
        assert "cannot be approved as it stands" in response.content.decode()

    def test_an_unknown_answer_is_refused(
        self, client, conference, enabled, stranger, organizer
    ):
        client.force_login(stranger)
        propose(client, conference)
        proposal = Proposal.objects.get()
        client.force_login(organizer)
        assert (
            client.post(
                reverse("speakers:proposal_decide", args=[proposal.pk]),
                {"decision": "MAYBE"},
            ).status_code
            == 400
        )

    def test_a_proposal_is_answered_from_the_session_page_too(
        self, client, conference, enabled, stranger, organizer
    ):
        """The session page is where the whole proposal can be read, so it
        is where an organizer wants to answer it, and where they stay."""
        client.force_login(stranger)
        propose(client, conference)
        proposal = Proposal.objects.get()
        session_url = proposal.session.get_absolute_url()
        client.force_login(organizer)
        page = client.get(session_url).content.decode()
        assert "Proposed by Sam Newcomer" in page
        assert reverse("speakers:proposal_decide", args=[proposal.pk]) in page
        response = client.post(
            reverse("speakers:proposal_decide", args=[proposal.pk]),
            {"decision": "APPROVED", "next": session_url},
        )
        assert response["Location"] == session_url
        proposal.refresh_from_db()
        assert proposal.decision == ProposalDecision.APPROVED
        # Somewhere else's "next" is ignored rather than followed.
        second = client.post(
            reverse("speakers:proposal_decide", args=[proposal.pk]),
            {"decision": "APPROVED", "next": "https://example.net/gone"},
        )
        assert second["Location"] == QUEUE

    def test_a_speaker_page_for_a_proposal_goes_to_the_proposal(
        self, client, conference, enabled
    ):
        """A proposal has no speaker pages: no checklist, nothing to edit
        there. Its own page is where it is worked on."""
        user = User.objects.create_user(username="ada", email="ada@example.com")
        presenter = make_presenter(conference, display_name="Ada", user=user)
        add_presenter(make_session(conference), presenter, confirmed=True)
        asked_for = make_session(conference, title="The asked-for one")
        add_presenter(asked_for, presenter)
        submit_proposal(presenter, asked_for)
        client.force_login(user)
        for name in ("my_session_detail", "my_session_edit"):
            response = client.get(reverse(f"speakers:{name}", args=[asked_for.slug]))
            assert response["Location"] == MINE
        landed = client.get(
            reverse("speakers:my_session_detail", args=[asked_for.slug]), follow=True
        ).content.decode()
        assert "still a proposal" in landed

    def test_the_queue_is_organizers_and_liaisons(
        self, client, conference, enabled, stranger, organizer
    ):
        client.force_login(stranger)
        propose(client, conference)
        client.force_login(organizer)
        content = client.get(QUEUE).content.decode()
        assert "A talk about testing" in content and "Approve" in content
        client.force_login(stranger)
        assert client.get(QUEUE).status_code == 403

    def test_the_list_says_how_many_wait_and_links_to_them(
        self, client, conference, enabled, stranger, organizer
    ):
        client.force_login(organizer)
        content = client.get(QUEUE).content.decode()
        assert "Nothing is waiting for an answer." in content
        client.force_login(stranger)
        propose(client, conference)
        client.force_login(organizer)
        content = client.get(QUEUE).content.decode()
        assert "1 proposal is waiting for an answer." in content
        assert 'href="?status=PENDING"' in content

    def test_the_page_does_not_count_again_for_whoever_answers(
        self, client, conference, enabled, stranger, organizer
    ):
        """Whoever answers proposals has the count from the menu's badge;
        it is counted for the page only for someone who reads it."""
        client.force_login(stranger)
        propose(client, conference)
        reader = User.objects.create_user(username="rey", email="rey@example.com")
        reader.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="speakers", codename="view_program"
            )
        )
        for user, counted in ((organizer, None), (reader, 1)):
            client.force_login(user)
            response = client.get(QUEUE)
            assert response.context["waiting_count"] == counted
            assert "1 proposal is waiting for an answer." in response.content.decode()

    def test_the_list_pages_at_fifty_and_no_row_repeats(
        self, client, conference, enabled, organizer
    ):
        """Rows that share what the list is sorted by keep one order from
        page to page."""
        presenter = make_presenter(conference)
        for n in range(51):
            session = make_session(conference, title="Same title")
            add_presenter(session, presenter)
            make_proposal(session, presenter)
        client.force_login(organizer)

        def page_rows(response):
            return [row.record for row in response.context["table"].paginated_rows]

        latest_first = list(
            Proposal.objects.order_by("-submitted_at", "-id").values_list(
                "pk", flat=True
            )
        )
        oldest_first = latest_first[::-1]
        sorts = (
            None,
            "title",
            "-title",
            "kind",
            "status",
            "submitted_at",
            "decided_at",
        )
        for sort in sorts:
            query = {"sort": sort} if sort else {}
            response = client.get(QUEUE, query)
            # The database may hand back tied rows in a steady order by
            # chance, so the ordering asked for is what is pinned.
            ordering = response.context["table"].data.data.query.order_by
            assert tuple(ordering[-2:]) == ("-submitted_at", "-id"), sort
            first = page_rows(response)
            second = page_rows(client.get(QUEUE, {**query, "page": 2}))
            assert (len(first), len(second)) == (50, 1), sort
            # Every row shares the key, so the order is the tiebreak's:
            # the latest sent first, which is not the order they were
            # made in. Sent is the one key that tells them apart.
            shown = [p.pk for p in first + second]
            assert shown == (oldest_first if sort == "submitted_at" else latest_first)

    def test_sorting_by_answered_leaves_what_has_no_answer_last(
        self, client, conference, enabled, organizer
    ):
        """A waiting proposal and a withdrawn one show nothing under
        Answered, and come after the answered ones either way."""
        made = {}
        for title in ("Early", "Late", "Waiting", "Withdrawn"):
            presenter = make_presenter(conference, display_name=title)
            session = make_session(conference, title=title)
            add_presenter(session, presenter)
            made[title] = submit_proposal(presenter, session)
        reject_proposal(made["Early"], actor=organizer)
        reject_proposal(made["Late"], actor=organizer)
        Proposal.objects.filter(pk=made["Early"].pk).update(
            decided_at=datetime(2026, 1, 1, tzinfo=timezone.utc)
        )
        Proposal.objects.filter(pk=made["Late"].pk).update(
            decided_at=datetime(2026, 2, 1, tzinfo=timezone.utc)
        )
        withdraw_proposal(made["Withdrawn"])
        client.force_login(organizer)

        def titles(sort):
            rows = queue_rows(client.get(QUEUE, {"sort": sort}))
            return [p.session.title for p in rows]

        assert titles("decided_at")[:2] == ["Early", "Late"]
        assert titles("-decided_at")[:2] == ["Late", "Early"]
        for sort in ("decided_at", "-decided_at"):
            assert set(titles(sort)[2:]) == {"Waiting", "Withdrawn"}

    def test_a_withdrawn_proposal_is_listed_by_title_and_name_only(
        self, client, conference, enabled, stranger, organizer
    ):
        client.force_login(stranger)
        propose(client, conference)
        proposal = Proposal.objects.get()
        withdraw_proposal(proposal, actor=stranger)
        Proposal.objects.filter(pk=proposal.pk).update(
            decided_at=datetime(2026, 11, 12, 14, 5, tzinfo=timezone.utc)
        )
        client.force_login(organizer)
        content = client.get(QUEUE).content.decode()
        assert "Withdrawn" in content
        assert "A talk about testing" in content and "Sam Newcomer" in content
        assert "12 Nov 2026, 14:05 UTC" in content
        # No way into what they wrote, and nothing to decide.
        assert proposal.session.get_absolute_url() not in content
        assert "What testing is for." not in content
        assert reverse("speakers:proposal_decide", args=[proposal.pk]) not in content

    def test_the_latest_withdrawal_is_listed_first(
        self, client, conference, enabled, organizer
    ):
        presenter = make_presenter(conference)
        for n, day in enumerate([10, 12, 11]):
            session = make_session(conference, title=f"Taken back {n}")
            add_presenter(session, presenter)
            withdraw_proposal(submit_proposal(presenter, session))
            Proposal.objects.filter(session=session).update(
                decided_at=datetime(2026, 11, day, tzinfo=timezone.utc)
            )
        client.force_login(organizer)
        withdrawn = queue_rows(client.get(QUEUE))
        assert [p.session.title for p in withdrawn] == [
            "Taken back 1",
            "Taken back 2",
            "Taken back 0",
        ]

    def test_one_withdrawn_in_the_admin_has_no_time_and_goes_last(
        self, client, conference, enabled, organizer
    ):
        presenter = make_presenter(conference)
        for title in ("Set in the admin", "Taken back"):
            session = make_session(conference, title=title)
            add_presenter(session, presenter)
            withdraw_proposal(submit_proposal(presenter, session))
        Proposal.objects.filter(session__title="Set in the admin").update(
            decided_at=None
        )
        client.force_login(organizer)
        response = client.get(QUEUE)
        assert [p.session.title for p in queue_rows(response)] == [
            "Taken back",
            "Set in the admin",
        ]
        content = response.content.decode()
        # One time for two rows: the row without one says nothing.
        assert len(re.findall(r"\d{4}, \d\d:\d\d UTC", content)) == 1

    def test_the_time_is_utc_whatever_zone_is_active(
        self, client, conference, enabled, organizer, settings
    ):
        settings.TIME_ZONE = "America/Vancouver"
        presenter = make_presenter(conference)
        session = make_session(conference, title="Taken back")
        add_presenter(session, presenter)
        withdraw_proposal(submit_proposal(presenter, session))
        Proposal.objects.update(
            decided_at=datetime(2027, 1, 5, 3, 0, tzinfo=timezone.utc)
        )
        client.force_login(organizer)
        assert "5 Jan 2027, 03:00 UTC" in client.get(QUEUE).content.decode()

    def test_the_list_is_one_table_waiting_first_withdrawn_last(
        self, client, conference, enabled, organizer
    ):
        """One table like the sessions list, in the order the queue is
        worked: waiting, answered, withdrawn."""
        outcomes = {"Bees": None, "Owls": reject_proposal, "Emus": withdraw_proposal}
        for title, outcome in outcomes.items():
            presenter = make_presenter(conference, display_name=title)
            session = make_session(conference, title=title)
            add_presenter(session, presenter)
            proposal = submit_proposal(presenter, session)
            if outcome:
                outcome(proposal)
        approved = make_session(conference, title="Yaks")
        presenter = make_presenter(conference, display_name="Yaks")
        add_presenter(approved, presenter)
        approve_proposal(submit_proposal(presenter, approved), actor=organizer)
        client.force_login(organizer)
        response = client.get(QUEUE)
        assert [p.session.title for p in queue_rows(response)] == [
            "Bees",
            "Yaks",
            "Owls",
            "Emus",
        ]
        content = response.content.decode()
        assert content.count("table-subrows") == 1
        assert "Decision" not in content
        assert "list-group" not in content
        for badge in ("Pending review", "Approved", "Not accepted", "Withdrawn"):
            assert f">{badge}</span>" in content
        # Sorting by status is the same order, and back to front.
        response = client.get(QUEUE, {"sort": "-status"})
        assert queue_rows(response)[0].session.title == "Emus"

    def test_the_list_sorts_by_its_headings_without_regard_to_case(
        self, client, conference, enabled, organizer
    ):
        for title in ("Bees", "ants", "Cats"):
            presenter = make_presenter(conference, display_name=title)
            session = make_session(conference, title=title)
            add_presenter(session, presenter)
            submit_proposal(presenter, session)
        client.force_login(organizer)
        assert 'href="?sort=title"' in client.get(QUEUE).content.decode()
        response = client.get(QUEUE, {"sort": "title"})
        assert [p.session.title for p in queue_rows(response)] == [
            "ants",
            "Bees",
            "Cats",
        ]

    def test_the_list_filters_by_status_type_and_search(
        self, client, conference, enabled, organizer
    ):
        ada = make_presenter(conference, display_name="Ada Lovelace")
        bea = make_presenter(conference, display_name="Bea Arthur")
        talk = make_session(conference, title="Engines", kind="TALK")
        add_presenter(talk, ada)
        add_presenter(talk, bea)
        submit_proposal(ada, talk)
        workshop = make_session(conference, title="Looms", kind="WORKSHOP")
        add_presenter(workshop, bea)
        reject_proposal(submit_proposal(bea, workshop))
        taken_back = make_session(conference, title="Punch cards", kind="TALK")
        add_presenter(taken_back, ada)
        add_presenter(taken_back, bea)
        withdraw_proposal(submit_proposal(ada, taken_back))
        client.force_login(organizer)

        def titles(**query):
            return sorted(p.session.title for p in queue_rows(client.get(QUEUE, query)))

        assert titles(status="REJECTED") == ["Looms"]
        assert titles(kind=session_type(conference, "WORKSHOP").pk) == ["Looms"]
        assert titles(search="engin") == ["Engines"]
        # By anyone on it, except on a withdrawn one, which lists its
        # proposer alone.
        assert titles(search="bea") == ["Engines", "Looms"]
        assert titles(search="lovelace") == ["Engines", "Punch cards"]
        assert "Reset" in client.get(QUEUE, {"search": "x"}).content.decode()

    def test_the_speakers_are_a_row_under_the_proposal(
        self, client, conference, enabled, organizer
    ):
        """Everyone on it, one line each and linked, the proposer marked; a withdrawn
        proposal names its proposer alone. Summary and answers are on the
        proposal's own page."""
        ada = make_presenter(conference, display_name="Ada Lovelace")
        bea = make_presenter(conference, display_name="Bea Arthur")
        session = make_session(conference, title="Engines", summary_md="All of it.")
        add_presenter(session, ada)
        add_presenter(session, bea)
        proposal = submit_proposal(ada, session)
        client.force_login(organizer)
        content = client.get(QUEUE).content.decode()
        row = content.split('class="sub-row proposal-speakers"', 1)[1]
        row = row.split("</table>", 1)[0]
        assert 'aria-label="Speakers of Engines"' in row
        assert row.index("Ada Lovelace") < row.index("Bea Arthur")
        assert row.count("Primary presenter") == 1
        assert row.index("Primary presenter") < row.index("Bea Arthur")
        # The name has a cell to itself: the role and the flags are beside it.
        assert row.count('<th scope="col">') == 2 and "Role" in row
        cells = row.split("<tbody>", 1)[1].split("<td>")[1:]
        assert "Ada Lovelace" in cells[0] and "badge" not in cells[0]
        assert "Primary presenter" in cells[1]
        # Each name is a link to the speaker's page.
        for presenter in (ada, bea):
            assert f'href="{presenter.get_absolute_url()}"' in row
        assert "Affiliation" not in row
        assert "All of it." not in content and "Their answers" not in content
        withdraw_proposal(proposal)
        content = client.get(QUEUE).content.decode()
        row = content.split('class="sub-row proposal-speakers"', 1)[1]
        row = row.split("</table>", 1)[0]
        assert "Ada Lovelace" in row and "Bea Arthur" not in row
        assert "Primary presenter" in row

    def test_a_speaker_who_came_off_a_waiting_proposal_is_flagged(
        self, client, conference, enabled, organizer
    ):
        ada = make_presenter(conference, display_name="Ada Lovelace")
        bea = make_presenter(conference, display_name="Bea Arthur")
        session = make_session(conference, title="Engines")
        add_presenter(session, ada)
        link = add_presenter(session, bea)
        submit_proposal(ada, session)
        client.force_login(organizer)
        assert "Speaker withdrew" not in client.get(QUEUE).content.decode()
        SessionPresenter.objects.filter(pk=link.pk).update(
            withdrew_at=datetime(2026, 11, 12, tzinfo=timezone.utc)
        )
        content = client.get(QUEUE).content.decode()
        # Beside the status, and on their own line under the proposal.
        assert content.count("Speaker withdrew") == 2
        SessionPresenter.objects.filter(pk=link.pk).update(left_off_on_resend=True)
        content = client.get(QUEUE).content.decode()
        assert "Speaker left off" in content
        assert "Left off when sent again" in content

    def test_someone_who_only_reads_the_queue_has_no_answer_column(
        self, client, conference, enabled, organizer
    ):
        presenter = make_presenter(conference)
        session = make_session(conference, title="Read only")
        add_presenter(session, presenter)
        submit_proposal(presenter, session)
        client.force_login(organizer)
        table = client.get(QUEUE).context["table"]
        assert "answer" in [column.name for column in table.columns]
        reader = User.objects.create_user(username="rey", email="rey@example.com")
        reader.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="speakers", codename="view_program"
            )
        )
        client.force_login(reader)
        response = client.get(QUEUE)
        table = response.context["table"]
        assert "answer" not in [column.name for column in table.columns]
        content = response.content.decode()
        assert "Read only" in content and "Not this time" not in content
        assert "btn-success" not in content

    def test_another_edition_s_withdrawn_proposal_is_not_listed(
        self, client, conference, enabled, organizer
    ):
        other = Conference.objects.create(year=2024, name="Old", slug="2024")
        presenter = make_presenter(other)
        session = make_session(other, title="Last year's second thoughts")
        add_presenter(session, presenter)
        withdraw_proposal(submit_proposal(presenter, session))
        client.force_login(organizer)
        response = client.get(QUEUE)
        assert not queue_rows(response)
        assert "Last year's second thoughts" not in response.content.decode()

    def test_answered_rows_cost_no_query_each(
        self, client, conference, enabled, organizer
    ):
        presenter = make_presenter(conference)

        def answer_one(n):
            session = make_session(conference, title=f"Answered {n}")
            add_presenter(session, presenter)
            reject_proposal(submit_proposal(presenter, session), actor=organizer)

        def count():
            with CaptureQueriesContext(connection) as context:
                client.get(QUEUE)
            return len(context)

        client.force_login(organizer)
        answer_one(0)
        before = count()
        for n in range(1, 4):
            answer_one(n)
        assert count() == before

    def test_withdrawn_rows_cost_no_query_each(
        self, client, conference, enabled, organizer
    ):
        presenter = make_presenter(conference)

        def withdraw_one(n):
            session = make_session(conference, title=f"Taken back {n}")
            add_presenter(session, presenter)
            withdraw_proposal(submit_proposal(presenter, session))

        def count():
            with CaptureQueriesContext(connection) as context:
                client.get(QUEUE)
            return len(context)

        client.force_login(organizer)
        withdraw_one(0)
        before = count()
        for n in range(1, 4):
            withdraw_one(n)
        assert count() == before


@pytest.mark.django_db
class TestASpeakerProposesAgain:
    """One door. A speaker already on the program sends a proposal like
    anyone else: the organizers decide what is on the program, and two
    ways in made the pages contradict each other."""

    @pytest.fixture
    def speaker(self, conference, enabled):
        user = User.objects.create_user(username="ada", email="ada@example.com")
        presenter = make_presenter(conference, display_name="Ada", user=user)
        add_presenter(make_session(conference), presenter, confirmed=True)
        return user, presenter

    def test_the_only_offer_is_to_propose(self, client, conference, speaker):
        user, _ = speaker
        client.force_login(user)
        for name in ("my_sessions", "my_dashboard"):
            content = client.get(reverse(f"speakers:{name}")).content.decode()
            assert PROPOSE in content
            assert "Add a session" not in content

    def test_their_proposal_waits_like_everyone_else(
        self, client, conference, speaker, organizer
    ):
        user, presenter = speaker
        client.force_login(user)
        mail.outbox.clear()
        propose(client, conference, title="One more talk")
        session = Session.objects.get(title="One more talk")
        assert session.status == SessionStatus.PROPOSED
        assert session.created_by_presenter is True
        proposal = Proposal.objects.get(session=session)
        assert proposal.is_pending
        # Nothing of the session's own starts before the answer.
        assert not ChecklistItem.objects.filter(session=session).exists()
        assert session.session_presenters.get().is_confirmed is False
        assert any("New session proposal" in m.subject for m in mail.outbox)
        # And the answer runs the acceptance path, as for a stranger.
        client.force_login(organizer)
        client.post(
            reverse("speakers:proposal_decide", args=[proposal.pk]),
            {"decision": "APPROVED"},
        )
        session.refresh_from_db()
        assert session.status == SessionStatus.CONFIRMED
        assert ChecklistItem.objects.filter(session=session).exists()

    def test_their_checklist_has_nothing_for_an_unanswered_one(
        self, client, conference, speaker, organizer
    ):
        """Nothing to do until it is approved, so the checklist does not
        carry a heading for it; once approved it is there like any other."""
        user, presenter = speaker
        client.force_login(user)
        propose(client, conference, title="One more talk")
        session = Session.objects.get(title="One more talk")
        by_session = reverse("speakers:my_checklist") + "?view=session"
        assert "One more talk" not in client.get(by_session).content.decode()
        # And asking for that session by name is not one of theirs either.
        asked = f"{reverse('speakers:my_checklist')}?session={session.slug}"
        assert client.get(asked).status_code == 404
        client.force_login(organizer)
        client.post(
            reverse(
                "speakers:proposal_decide",
                args=[Proposal.objects.get(session=session).pk],
            ),
            {"decision": "APPROVED"},
        )
        client.force_login(user)
        assert "One more talk" in client.get(by_session).content.decode()
        assert client.get(asked).status_code == 200

    def test_the_form_skips_the_half_they_have_filled_in(
        self, client, conference, speaker
    ):
        user, presenter = speaker
        client.force_login(user)
        content = client.get(PROPOSE).content.decode()
        assert 'name="you-display_name"' not in content
        assert "Proposing as Ada" in content


@pytest.mark.django_db
class TestWhatOthersSee:
    def test_a_proposal_is_not_on_the_program_list(
        self, client, conference, enabled, stranger, organizer
    ):
        client.force_login(stranger)
        propose(client, conference)
        client.force_login(organizer)
        content = client.get(reverse("speakers:session_list")).content.decode()
        assert "A talk about testing" not in content
        # Asking for it by status shows it.
        content = client.get(
            reverse("speakers:session_list"), {"status": "PROPOSED"}
        ).content.decode()
        assert "A talk about testing" in content

    def test_the_invitation_is_on_the_landing_page_and_the_hub(
        self, client, conference, enabled, stranger
    ):
        """Proposing needs no account, so a visitor has to be able to find
        it; a volunteer is told it is the same account they already have."""
        landing = client.get("/").content.decode()
        assert PROPOSE in landing and "Propose a session" in landing
        # Its own section, with the sentence that explains it; the landing
        # leads with nothing, so there is no second copy in a hero.
        assert "first-time speakers are very welcome" in landing
        client.force_login(stranger)
        hub = client.get(reverse("volunteer:index")).content.decode()
        assert PROPOSE in hub and "same account" in hub

    def test_nothing_invites_a_proposal_while_they_are_closed(
        self, client, conference, stranger
    ):
        make_settings(conference, proposals_open=False)
        assert PROPOSE not in client.get("/").content.decode()
        client.force_login(stranger)
        assert PROPOSE not in client.get(reverse("volunteer:index")).content.decode()

    def test_the_list_can_be_narrowed_to_what_speakers_sent(
        self, client, conference, enabled, stranger, organizer
    ):
        """ "Added by" separates what the organizers created from what came
        in through the form."""
        client.force_login(stranger)
        propose(client, conference)
        theirs = make_session(conference, title="Made by the team")
        client.force_login(organizer)
        url = reverse("speakers:session_list")
        speakers_side = client.get(
            url, {"source": "speakers", "status": "PROPOSED"}
        ).content.decode()
        assert "A talk about testing" in speakers_side
        assert theirs.title not in speakers_side
        organizers_side = client.get(url, {"source": "organizers"}).content.decode()
        assert theirs.title in organizers_side
        assert "A talk about testing" not in organizers_side

    def test_the_notice_goes_to_the_team_address_when_there_is_one(
        self, client, conference, enabled, stranger, organizer
    ):
        """A proposal is work for whoever runs the program. is_staff is not
        per edition and outlives the year someone helped."""
        settings_row = SpeakerSettings.objects.get(conference=conference)
        settings_row.organizers_email = "programs@example.com"
        settings_row.save(update_fields=["organizers_email"])
        client.force_login(stranger)
        mail.outbox.clear()
        propose(client, conference)
        notice = next(m for m in mail.outbox if "New session proposal" in m.subject)
        assert notice.to == ["programs@example.com"]
        assert organizer.email not in notice.to

    def test_the_liaison_is_told_alongside_the_team_address(
        self, client, conference, enabled, stranger
    ):
        """Someone proposing for the second time has a liaison, and the
        team address is not theirs."""
        settings_row = SpeakerSettings.objects.get(conference=conference)
        settings_row.organizers_email = "programs@example.com"
        settings_row.save(update_fields=["organizers_email"])
        liaison = User.objects.create_user(username="lena", email="lena@example.com")
        presenter = make_presenter(
            conference, display_name="Sam", user=stranger, liaison=liaison
        )
        add_presenter(make_session(conference), presenter, confirmed=True)
        client.force_login(stranger)
        mail.outbox.clear()
        propose(client, conference)
        notice = next(m for m in mail.outbox if "New session proposal" in m.subject)
        assert notice.to == ["lena@example.com", "programs@example.com"]

    def test_without_one_it_falls_back_to_the_staff_accounts(
        self, client, conference, enabled, stranger, organizer
    ):
        """Blank is the documented fallback: better every organizer than
        nobody, with proposals waiting in a queue no one was told about."""
        client.force_login(stranger)
        mail.outbox.clear()
        propose(client, conference)
        notice = next(m for m in mail.outbox if "New session proposal" in m.subject)
        assert notice.to == [organizer.email]

    def test_a_proposal_says_who_and_what(self, conference, enabled, stranger):
        presenter = make_presenter(conference, display_name="Sam", user=stranger)
        proposal = submit_proposal(
            presenter, make_session(conference, title="Something")
        )
        assert str(proposal) == "Sam: Something"

    def test_the_email_tasks_shrug_at_a_proposal_that_is_not_there(
        self, conference, enabled, stranger
    ):
        """Celery runs these after the transaction; the row can be gone,
        or answered differently, by the time one does."""
        presenter = make_presenter(conference, display_name="Sam", user=stranger)
        proposal = submit_proposal(presenter, make_session(conference, title="Gone"))
        assert "not found" in send_proposal_received_email_task(999999)
        # Still pending, so neither answer task will send anything.
        assert "not approved" in send_proposal_approved_email_task(proposal.pk)
        assert "not rejected" in send_proposal_rejected_email_task(proposal.pk)

    def test_a_type_that_is_not_open_is_refused_behind_the_choices(
        self, conference, enabled
    ):
        """The field's queryset already excludes it. This is the guard
        behind that, for a form built with a wider queryset."""
        keynote = session_type(conference, "KEYNOTE")
        form = ProposalSessionForm(
            {
                "kind": keynote.pk,
                "title": "A keynote, please",
                "summary_md": "Why not.",
                "level": "ALL",
                "language": "en",
            },
            prefix=None,
            conference=conference,
        )
        form.fields["kind"].queryset = SessionType.objects.filter(conference=conference)
        assert not form.is_valid()
        assert "not open for proposals" in str(form.errors["kind"])

    def test_submitting_twice_over_the_service_keeps_the_cap(
        self, conference, enabled, stranger
    ):
        presenter = make_presenter(conference, display_name="Sam", user=stranger)
        for n in range(MAX_PENDING_PROPOSALS):
            session = make_session(conference, title=f"S{n}")
            submit_proposal(presenter, session)
        session = make_session(conference, title="Over")
        with pytest.raises(ProposalError, match="waiting for an answer"):
            submit_proposal(presenter, session)


def proposal_url(proposal):
    return reverse("speakers:proposal_detail", args=[proposal.pk])


@pytest.mark.django_db
class TestTheProposalPage:
    """Each proposal has a page of its own, and every link to a proposal
    from the speaker pages goes there rather than to the whole list."""

    @pytest.fixture
    def speaker(self, conference, enabled):
        """Ada, on the program with one confirmed session and one waiting."""
        user = User.objects.create_user(username="ada", email="ada@example.com")
        presenter = make_presenter(conference, display_name="Ada", user=user)
        confirmed = make_session(conference, title="The real one")
        add_presenter(confirmed, presenter, confirmed=True)
        asked_for = make_session(
            conference,
            title="The asked-for one",
            summary_md="Why tests matter.",
            outline_md="First this, then that.",
        )
        add_presenter(asked_for, presenter)
        proposal = submit_proposal(presenter, asked_for)
        return user, confirmed, proposal

    def test_the_proposer_reads_what_they_sent(self, client, speaker):
        user, _, proposal = speaker
        client.force_login(user)
        response = client.get(proposal_url(proposal))
        assert response.status_code == 200
        content = response.content.decode()
        assert "The asked-for one" in content
        assert "Why tests matter." in content and "First this, then that." in content
        assert "Waiting for an answer" in content
        assert reverse("speakers:proposal_edit", args=[proposal.pk]) in content
        assert reverse("speakers:proposal_withdraw", args=[proposal.pk]) in content
        # A speaker reads it with the rest of their speaking.
        assert "My speaker checklist" in content

    def test_the_edit_page_sits_in_the_same_frame_as_the_proposal(
        self, client, conference, enabled, stranger
    ):
        """Nothing about volunteering, volunteer or not; the speaker's menu
        once they speak."""
        client.force_login(stranger)
        propose(client, conference)
        proposal = Proposal.objects.get(presenter__user=stranger)
        edit = reverse("speakers:proposal_edit", args=[proposal.pk])
        content = client.get(edit).content.decode()
        assert "A talk about testing" in content
        assert "My volunteering" not in content
        assert "My speaker checklist" not in content
        VolunteerProfile.objects.create(user=stranger, conference=conference)
        content = client.get(edit).content.decode()
        assert "My volunteering" not in content
        assert "My speaker checklist" not in content
        link = proposal.session.session_presenters.get()
        link.confirmed_at = datetime.now(timezone.utc)
        link.save(update_fields=["confirmed_at"])
        content = client.get(edit).content.decode()
        assert "My speaker checklist" in content
        assert "My volunteering" not in content

    def test_a_proposer_who_is_not_a_speaker_yet_reads_it_outside_the_speaking_menu(
        self, client, conference, enabled, stranger
    ):
        client.force_login(stranger)
        propose(client, conference)
        proposal = Proposal.objects.get(presenter__user=stranger)
        content = client.get(proposal_url(proposal)).content.decode()
        assert "A talk about testing" in content and "What testing is for." in content
        assert "My speaker checklist" not in content
        assert "My volunteering" not in content
        # And My proposals links to it.
        assert proposal_url(proposal) in client.get(MINE).content.decode()

    def test_no_description_is_said_only_when_nothing_shows(self, client, speaker):
        user, _, proposal = speaker
        session = proposal.session
        session.summary_md = session.outline_md = ""
        session.audience_md = "People who write tests."
        session.save()
        client.force_login(user)
        content = client.get(proposal_url(proposal)).content.decode()
        assert "People who write tests." in content
        assert "No description yet." not in content
        session.audience_md = ""
        session.save()
        content = client.get(proposal_url(proposal)).content.decode()
        assert "No description yet." in content

    def test_prerequisites_count_as_a_description_only_when_asked(
        self, client, conference, speaker
    ):
        user, _, proposal = speaker
        session = proposal.session
        session.summary_md = session.outline_md = session.audience_md = ""
        session.prerequisites_md = "Some Python."
        session.save()
        client.force_login(user)
        content = client.get(proposal_url(proposal)).content.decode()
        assert "Some Python." in content
        assert "No description yet." not in content
        SpeakerSettings.objects.filter(conference=conference).update(
            asks_prerequisites=False
        )
        content = client.get(proposal_url(proposal)).content.decode()
        assert "Some Python." not in content
        assert "No description yet." in content

    def test_someone_elses_proposal_is_not_found(self, client, speaker, stranger):
        _, _, proposal = speaker
        client.force_login(stranger)
        assert client.get(proposal_url(proposal)).status_code == 404

    def test_signed_out_is_asked_to_sign_in(self, client, speaker):
        _, _, proposal = speaker
        assert client.get(proposal_url(proposal)).status_code == 302

    def test_a_withdrawn_one_offers_to_send_it_again(self, client, speaker):
        user, _, proposal = speaker
        withdraw_proposal(proposal)
        client.force_login(user)
        content = client.get(proposal_url(proposal)).content.decode()
        assert reverse("speakers:proposal_resubmit", args=[proposal.pk]) in content
        assert reverse("speakers:proposal_withdraw", args=[proposal.pk]) not in content

    def test_an_answered_one_is_read_only(self, client, speaker):
        user, _, proposal = speaker
        reject_proposal(proposal)
        client.force_login(user)
        content = client.get(proposal_url(proposal)).content.decode()
        assert "Not accepted for this edition" in content
        assert reverse("speakers:proposal_edit", args=[proposal.pk]) not in content

    def test_an_accepted_one_points_at_the_session(self, client, speaker):
        user, _, proposal = speaker
        approve_proposal(proposal)
        client.force_login(user)
        content = client.get(proposal_url(proposal)).content.decode()
        session_page = reverse(
            "speakers:my_session_detail", args=[proposal.session.slug]
        )
        assert session_page in content
        assert reverse("speakers:proposal_edit", args=[proposal.pk]) not in content

    def test_the_list_is_cards_and_an_accepted_one_goes_to_its_session(
        self, client, speaker
    ):
        """My proposals uses the card My sessions does: the title and View
        open the proposal, and once accepted a button opens the session,
        which is on My sessions from then on."""
        user, _, proposal = speaker
        client.force_login(user)
        listing = reverse("speakers:my_proposals")
        session_page = reverse(
            "speakers:my_session_detail", args=[proposal.session.slug]
        )
        content = client.get(listing).content.decode()
        assert '<div class="card mb-3">' in content
        assert "list-group-item" not in content
        # The same button as on My sessions.
        propose = re.escape(reverse("speakers:propose"))
        assert re.search(
            rf'<a class="btn btn-sm btn-primary" href="{propose}">\s*'
            r'<i class="icon-send"></i> Propose another session',
            content,
        )
        assert content.count(f'href="{proposal_url(proposal)}"') == 2
        assert session_page not in content
        sessions = client.get(reverse("speakers:my_sessions")).content.decode()
        assert proposal.session.title not in sessions
        approve_proposal(proposal)
        content = client.get(listing).content.decode()
        assert f'href="{session_page}">Go to the session</a>' in content
        sessions = client.get(reverse("speakers:my_sessions")).content.decode()
        assert proposal.session.title in sessions

    def test_a_proposer_taken_off_the_session_is_not_sent_to_it(self, client, speaker):
        """The team can take the proposer off an accepted session. Its page
        would refuse them, so the list does not offer it."""
        user, _, proposal = speaker
        approve_proposal(proposal)
        # Still on the program through their other session.
        proposal.session.session_presenters.filter(presenter__user=user).delete()
        client.force_login(user)
        content = client.get(reverse("speakers:my_proposals")).content.decode()
        assert proposal.session.title in content
        assert "Go to the session" not in content
        own = client.get(proposal_url(proposal)).content.decode()
        assert "Accepted." in own and "Go to the session page" not in own

    def test_the_session_button_waits_for_the_speaker_pages_to_show_its_edition(
        self, client, conference, speaker
    ):
        """The session page looks the session up in the edition the speaker
        pages show. Someone also on the program of a newer edition, and
        planning that one, would be sent to a page that is not there."""
        user, _, proposal = speaker
        approve_proposal(proposal)
        upcoming = Conference.objects.create(year=2099, name="Next", slug="2099")
        make_settings(upcoming)
        there = make_presenter(upcoming, display_name="Ada", user=user)
        add_presenter(make_session(upcoming, title="Next year's"), there, True)
        session_page = reverse(
            "speakers:my_session_detail", args=[proposal.session.slug]
        )
        client.force_login(user)
        assert session_page in client.get(MINE).content.decode()
        own = client.get(proposal_url(proposal)).content.decode()
        assert f'href="{session_page}">Go to the session page</a>' in own
        session = client.session
        session[SESSION_KEY] = upcoming.pk
        session.save()
        assert client.get(session_page).status_code == 404
        content = client.get(MINE).content.decode()
        assert proposal.session.title in content
        assert "Go to the session" not in content
        # The proposal's own page does not offer it either.
        own = client.get(proposal_url(proposal)).content.decode()
        assert "Accepted." in own and "Go to the session page" not in own

    def test_a_proposer_not_on_the_program_is_not_sent_to_the_session(
        self, client, conference, enabled
    ):
        """Taken off their accepted session and added back without being
        confirmed, with no other session, they have no speaker pages."""
        user = User.objects.create_user(username="ada", email="ada@example.com")
        presenter = make_presenter(conference, display_name="Ada", user=user)
        session = make_session(conference, title="The only one")
        add_presenter(session, presenter)
        proposal = submit_proposal(presenter, session)
        approve_proposal(proposal)
        session.session_presenters.all().delete()
        add_presenter(session, presenter)
        client.force_login(user)
        session_page = reverse("speakers:my_session_detail", args=[session.slug])
        assert client.get(session_page).status_code == 403
        content = client.get(MINE).content.decode()
        assert "The only one" in content
        assert "Go to the session" not in content
        own = client.get(proposal_url(proposal)).content.decode()
        assert "Accepted." in own and "Go to the session page" not in own

    @pytest.mark.parametrize("page", ["my_proposals", "my_sessions"])
    def test_the_lists_cost_no_query_per_row(self, client, conference, speaker, page):
        """One more proposal, waiting or accepted, costs neither list a
        query: My proposals gains a card either way, My sessions one for
        the accepted."""
        user, _, proposal = speaker
        approve_proposal(proposal)
        client.force_login(user)
        url = reverse(f"speakers:{page}")

        def count():
            with CaptureQueriesContext(connection) as context:
                client.get(url)
            return len(context)

        before = count()
        for n in range(4):
            session = make_session(conference, title=f"Another {n}")
            add_presenter(session, proposal.presenter)
            another = submit_proposal(proposal.presenter, session)
            if n % 2:
                approve_proposal(another)
        content = client.get(url).content.decode()
        assert "Another 3" in content
        assert count() == before

    def test_the_speaker_pages_link_to_the_proposal_itself(self, client, speaker):
        """The title and the button both go to the proposal's own page; a
        proposal has no checklist or session page to send them to."""
        user, confirmed, proposal = speaker
        client.force_login(user)
        content = client.get(reverse("speakers:my_dashboard")).content.decode()
        assert content.count(f'href="{proposal_url(proposal)}"') == 2
        assert "See the proposal" in content
        asked_for = proposal.session.slug
        assert reverse("speakers:my_session_detail", args=[asked_for]) not in content
        assert reverse("speakers:my_session_detail", args=[confirmed.slug]) in content

    def test_a_session_turned_down_still_links_to_its_proposal(self, client, speaker):
        user, _, proposal = speaker
        reject_proposal(proposal)
        client.force_login(user)
        content = client.get(reverse("speakers:my_dashboard")).content.decode()
        assert content.count(f'href="{proposal_url(proposal)}"') == 2

    def test_a_proposed_session_with_no_proposal_row_falls_back_to_the_list(
        self, client, conference, speaker
    ):
        """Only an admin edit makes one, but the page must still render."""
        user, _, proposal = speaker
        orphan = make_session(conference, title="No row", status=SessionStatus.PROPOSED)
        add_presenter(orphan, proposal.presenter)
        client.force_login(user)
        response = client.get(reverse("speakers:my_dashboard"))
        assert response.status_code == 200
        content = response.content.decode()
        # The rail, then the orphan's title and button.
        assert content.count(f'href="{MINE}"') == 3
        assert reverse("speakers:my_session_detail", args=[orphan.slug]) not in content

    def test_a_co_presenter_is_linked_to_the_proposal_too(
        self, client, conference, speaker
    ):
        """An organizer can add someone to a proposal, and once they have
        accepted its page opens for them as it does for the proposer, so
        their links go there."""
        _, _, proposal = speaker
        bea = User.objects.create_user(username="bea", email="bea@example.com")
        presenter = make_presenter(conference, display_name="Bea", user=bea)
        add_presenter(make_session(conference, title="Bea's own"), presenter, True)
        add_presenter(proposal.session, presenter, agreed_at=datetime.now(timezone.utc))
        client.force_login(bea)
        content = client.get(reverse("speakers:my_dashboard")).content.decode()
        assert content.count(f'href="{proposal_url(proposal)}"') == 2
        # Only the rail still points at the list.
        assert content.count(f'href="{MINE}"') == 1
        assert client.get(proposal_url(proposal)).status_code == 200

    def test_a_proposal_of_an_edition_that_is_not_the_active_one_links_to_the_list(
        self, client, conference, enabled
    ):
        """The proposal's page looks it up in the active edition, so from
        the speaker pages of another edition the link would answer 404."""
        upcoming = Conference.objects.create(year=2099, name="Next", slug="2099")
        make_settings(upcoming, proposals_open=True)
        user = User.objects.create_user(username="ada", email="ada@example.com")
        presenter = make_presenter(upcoming, display_name="Ada", user=user)
        add_presenter(make_session(upcoming, title="The real one"), presenter, True)
        asked_for = make_session(upcoming, title="The asked-for one")
        add_presenter(asked_for, presenter)
        proposal = submit_proposal(presenter, asked_for)
        client.force_login(user)
        response = client.get(reverse("speakers:my_dashboard"))
        assert response.context["conference"] == upcoming
        content = response.content.decode()
        assert "The asked-for one" in content
        assert client.get(proposal_url(proposal)).status_code == 404
        assert proposal_url(proposal) not in content
        assert content.count(f'href="{MINE}"') >= 2

    def test_a_left_proposal_of_another_edition_says_so(
        self, client, conference, enabled
    ):
        """My proposals lists the active edition only, so a link there
        would lead nowhere for a proposal they are no longer on."""
        upcoming = Conference.objects.create(year=2099, name="Next", slug="2099")
        make_settings(upcoming, proposals_open=True)
        ada = make_presenter(upcoming, display_name="Ada")
        user = User.objects.create_user(username="bea", email="bea@example.com")
        bea = make_presenter(upcoming, display_name="Bea", user=user)
        add_presenter(make_session(upcoming, title="The real one"), bea, True)
        asked_for = make_session(upcoming, title="The asked-for one")
        add_presenter(asked_for, ada)
        link = add_presenter(asked_for, bea)
        submit_proposal(ada, asked_for)
        link.withdrew_at = link.creation_date
        link.save()
        client.force_login(user)
        response = client.get(reverse("speakers:my_dashboard"))
        assert response.context["conference"] == upcoming
        content = response.content.decode()
        assert "The asked-for one" in content
        assert "You are no longer presenting this proposal." in content
        assert "See the proposal" not in content

    def test_the_links_cost_no_query_per_proposal(self, client, conference, speaker):
        user, _, proposal = speaker
        client.force_login(user)
        url = reverse("speakers:my_dashboard")

        def count():
            with CaptureQueriesContext(connection) as context:
                client.get(url)
            return len(context)

        before = count()
        for n in range(2):
            session = make_session(conference, title=f"Another {n}")
            add_presenter(session, proposal.presenter)
            submit_proposal(proposal.presenter, session)
        assert count() == before
