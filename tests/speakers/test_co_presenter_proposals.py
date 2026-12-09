"""A co-presenter on a proposal reads and edits it.

An organizer can add a second presenter to a session that is still a
proposal. Its pages open for them as they do for the proposer; withdrawing
and sending again stay the proposer's.
"""

from types import SimpleNamespace

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.template.loader import render_to_string
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from portal.models import Conference
from speakers.constants import AnswerVisibility, ProposalDecision, QuestionAbout
from speakers.models import ProposalAnswer, ProposalQuestion, SessionPresenter
from speakers.program_types import session_type
from speakers.seeds import seed_checklists
from speakers.services import (
    approve_proposal,
    decline_invitation,
    reject_proposal,
    submit_proposal,
    withdraw_proposal,
)

from .factories import (
    add_presenter,
    make_invitation,
    make_presenter,
    make_session,
    make_settings,
)

MINE = reverse("speakers:my_proposals")


def url(name, proposal):
    return reverse(f"speakers:proposal_{name}", args=[proposal.pk])


def edit_data(conference, **overrides):
    """The edit form as the page posts it."""
    data = {
        "session-kind": session_type(conference, "WORKSHOP").pk,
        "session-title": "Reworked together",
        "session-summary_md": "Hands on.",
        "session-level": "ALL",
        "session-language": "en",
    }
    data.update(overrides)
    return data


def sent_invitation(presenter, session=None):
    """An invitation that went out, as the organizer pages make one."""
    invitation = make_invitation(presenter, session)
    invitation.issue_token()
    invitation.save()
    return invitation


@pytest.fixture
def enabled(conference):
    settings_row = make_settings(conference, proposals_open=True)
    seed_checklists(conference)
    return settings_row


@pytest.fixture
def ada(conference, enabled):
    """The proposer."""
    user = User.objects.create_user(username="ada", email="ada@example.com")
    return make_presenter(conference, display_name="Ada", user=user)


@pytest.fixture
def bea(conference, enabled):
    """The co-presenter: an account and a presenter row, nothing confirmed."""
    user = User.objects.create_user(username="bea", email="bea@example.com")
    return make_presenter(conference, display_name="Bea", user=user)


@pytest.fixture
def proposal(conference, ada, bea):
    """Ada's proposal, with Bea added to it by an organizer."""
    session = make_session(
        conference, title="Pairing on tests", summary_md="Why tests matter."
    )
    add_presenter(session, ada)
    add_presenter(session, bea)
    return submit_proposal(ada, session)


def on_the_program(conference, presenter):
    """Give them a confirmed session of their own."""
    session = make_session(conference, title=f"{presenter.display_name}'s own")
    add_presenter(session, presenter, confirmed=True)
    return session


@pytest.mark.django_db
class TestReading:
    def test_a_co_presenter_reads_the_proposal(self, client, proposal, bea):
        client.force_login(bea.user)
        response = client.get(url("detail", proposal))
        assert response.status_code == 200
        assert response.context["is_proposer"] is False
        content = response.content.decode()
        assert "Pairing on tests" in content and "Why tests matter." in content
        # Whose it is, and what they are on it.
        assert "sent by Ada on" in content and "Co-presenter" in content
        assert "Waiting for an answer" in content
        # Not a speaker yet, so it is on a page of its own.
        assert "My speaker checklist" not in content

    def test_the_proposer_is_not_called_a_co_presenter(self, client, proposal, ada):
        client.force_login(ada.user)
        response = client.get(url("detail", proposal))
        assert response.context["is_proposer"] is True
        content = response.content.decode()
        assert "Co-presenter" not in content and "sent by Ada" not in content

    def test_they_may_edit_and_not_withdraw(self, client, proposal, bea):
        client.force_login(bea.user)
        content = client.get(url("detail", proposal)).content.decode()
        assert url("edit", proposal) in content
        assert url("withdraw", proposal) not in content
        assert url("resubmit", proposal) not in content

    def test_a_withdrawn_one_is_the_proposers_to_send_again(
        self, client, proposal, bea
    ):
        withdraw_proposal(proposal)
        client.force_login(bea.user)
        for page in (url("detail", proposal), MINE):
            content = client.get(page).content.decode()
            assert "Ada can send it again" in content
            assert url("edit", proposal) in content
            assert url("resubmit", proposal) not in content

    def test_an_answered_one_is_read_only(self, client, proposal, bea):
        reject_proposal(proposal)
        client.force_login(bea.user)
        content = client.get(url("detail", proposal)).content.decode()
        assert "Not accepted for this edition" in content
        assert url("edit", proposal) not in content

    def test_the_frame_is_the_readers_own(self, client, conference, proposal, bea):
        """Bea is on the program and Ada is not: Bea reads it with the rest
        of her speaking."""
        on_the_program(conference, bea)
        client.force_login(bea.user)
        content = client.get(url("detail", proposal)).content.decode()
        assert "My speaker checklist" in content

    def test_an_accepted_one_links_to_the_session_once_they_can_open_it(
        self, client, conference, proposal, bea
    ):
        """Approving confirms the proposer only. Until Bea is on the
        program the speaker pages refuse her, so neither page sends her
        there."""
        approve_proposal(proposal)
        session_page = reverse(
            "speakers:my_session_detail", args=[proposal.session.slug]
        )
        dashboard = reverse("speakers:my_dashboard")
        client.force_login(bea.user)
        content = client.get(url("detail", proposal)).content.decode()
        assert "Accepted." in content and session_page not in content
        assert f'href="{dashboard}"' not in client.get(MINE).content.decode()
        on_the_program(conference, bea)
        assert session_page in client.get(url("detail", proposal)).content.decode()
        assert f'href="{dashboard}"' in client.get(MINE).content.decode()

    def test_someone_not_on_it_does_not_find_it(self, client, conference, proposal):
        """A presenter of the edition, on other sessions only."""
        cy = User.objects.create_user(username="cy", email="cy@example.com")
        on_the_program(conference, make_presenter(conference, user=cy))
        client.force_login(cy)
        assert client.get(url("detail", proposal)).status_code == 404
        assert client.get(url("edit", proposal)).status_code == 404

    def test_a_proposal_whose_proposer_is_off_the_session_is_still_theirs(
        self, client, proposal, ada
    ):
        """Only an organizer's edit takes the link away; the proposal row
        still says who sent it."""
        proposal.session.session_presenters.filter(presenter=ada).delete()
        client.force_login(ada.user)
        assert client.get(url("detail", proposal)).status_code == 200
        assert "Pairing on tests" in client.get(MINE).content.decode()


@pytest.mark.django_db
class TestAnswers:
    def test_session_answers_are_read_in_full_and_speaker_answers_stay_private(
        self, client, conference, proposal, ada, bea
    ):
        for label, visibility in (
            ("Anything for the organizers?", AnswerVisibility.ORGANIZERS),
            ("Which track?", AnswerVisibility.TEAM),
            ("Slides link", AnswerVisibility.PUBLIC),
        ):
            question = ProposalQuestion.objects.create(
                conference=conference, label=label, visibility=visibility
            )
            ProposalAnswer.objects.create(
                question=question, session=proposal.session, value=f"about {label}"
            )
        about_ada = ProposalQuestion.objects.create(
            conference=conference,
            label="Travel support?",
            about=QuestionAbout.SPEAKER,
            visibility=AnswerVisibility.ORGANIZERS,
        )
        ProposalAnswer.objects.create(
            question=about_ada, presenter=ada, value="Ada needs a visa letter"
        )
        client.force_login(bea.user)
        content = client.get(url("detail", proposal)).content.decode()
        assert "about Anything for the organizers?" in content
        assert "about Which track?" in content and "about Slides link" in content
        # The private one does not claim to be for the organizers alone.
        assert "organizers and presenters" in content
        assert "organizers only" not in content
        # Nor does the one the reviewers read pass for an unrestricted one.
        assert "organizers, reviewers and presenters" in content
        # Hers to read, not hers by authorship.
        assert "Your answers" not in content
        assert "Travel support?" not in content
        assert "Ada needs a visa letter" not in content
        # The edit page carries the session's questions and no speaker's.
        edit = client.get(url("edit", proposal)).content.decode()
        assert "about Anything for the organizers?" in edit
        assert "Travel support?" not in edit and "visa letter" not in edit

    @pytest.mark.parametrize(
        "visibility, presenters_read, badge",
        [
            ("ORGANIZERS", False, "organizers only"),
            ("ORGANIZERS", True, "organizers and presenters"),
            ("TEAM", False, "organizers and reviewers"),
            ("TEAM", True, "organizers, reviewers and presenters"),
            ("PUBLIC", False, "public"),
        ],
    )
    def test_every_answer_says_who_reads_it(self, visibility, presenters_read, badge):
        answer = SimpleNamespace(
            question=SimpleNamespace(
                label="Which track?", visibility=visibility, kind="TEXT"
            ),
            links=[],
            display="Web",
        )
        content = render_to_string(
            "speakers/_answers.html",
            {"answers": [answer], "presenters_read": presenters_read},
        )
        assert content.count("badge") == 1
        assert f">{badge}</span>" in content


@pytest.mark.django_db
class TestEditing:
    def test_a_co_presenter_edits_while_nobody_has_answered(
        self, client, conference, proposal, bea
    ):
        client.force_login(bea.user)
        page = client.get(url("edit", proposal))
        assert page.status_code == 200 and "Pairing on tests" in page.content.decode()
        response = client.post(
            url("edit", proposal), edit_data(conference), follow=True
        )
        proposal.session.refresh_from_db()
        assert proposal.session.title == "Reworked together"
        assert "“Reworked together” has been updated." in response.content.decode()
        # Still Ada's proposal, still waiting.
        proposal.refresh_from_db()
        assert proposal.presenter.display_name == "Ada" and proposal.is_pending

    def test_an_answered_one_is_refused(self, client, conference, proposal, bea):
        reject_proposal(proposal)
        client.force_login(bea.user)
        for response in (
            client.get(url("edit", proposal), follow=True),
            client.post(url("edit", proposal), edit_data(conference), follow=True),
        ):
            assert response.redirect_chain == [(url("detail", proposal), 302)]
            assert (
                "“Pairing on tests” has been answered, so it can no longer be "
                "changed here." in response.content.decode()
            )
        proposal.session.refresh_from_db()
        assert proposal.session.title == "Pairing on tests"

    def test_withdrawing_stays_with_the_proposer(self, client, proposal, bea):
        client.force_login(bea.user)
        assert client.post(url("withdraw", proposal)).status_code == 404
        proposal.refresh_from_db()
        assert proposal.decision == ProposalDecision.PENDING

    def test_sending_again_stays_with_the_proposer(self, client, proposal, bea):
        withdraw_proposal(proposal)
        client.force_login(bea.user)
        assert client.post(url("resubmit", proposal)).status_code == 404
        proposal.refresh_from_db()
        assert proposal.decision == ProposalDecision.WITHDRAWN


@pytest.mark.django_db
class TestMyProposals:
    def test_both_kinds_are_listed_and_each_says_whose_it_is(
        self, client, conference, proposal, bea
    ):
        own = submit_proposal(bea, make_session(conference, title="An idea of her own"))
        client.force_login(bea.user)
        response = client.get(MINE)
        listed = {row.pk: row.sent_by_me for row in response.context["proposals"]}
        assert listed == {own.pk: True, proposal.pk: False}
        content = response.content.decode()
        assert "An idea of her own" in content and "Pairing on tests" in content
        assert "sent by you on" in content and "sent by Ada on" in content
        assert content.count("Co-presenter") == 1
        # Both can be edited; only her own can be withdrawn.
        assert url("edit", own) in content and url("edit", proposal) in content
        assert url("withdraw", own) in content
        assert url("withdraw", proposal) not in content

    def test_each_is_listed_once_whoever_else_is_on_it(
        self, client, conference, proposal, ada
    ):
        """The proposer matches as the sender and as a presenter, and a
        third presenter is one more row to join through."""
        add_presenter(proposal.session, make_presenter(conference))
        client.force_login(ada.user)
        assert [row.pk for row in client.get(MINE).context["proposals"]] == [
            proposal.pk
        ]

    def test_another_editions_proposal_is_not_listed(self, client, proposal, bea):
        """Co-presenting last year puts nothing on this year's list, and
        last year's proposal does not open as though it were this year's."""
        other = Conference.objects.create(year=2024, name="Old", slug="2024")
        then = make_presenter(other, display_name="Bea", user=bea.user)
        sender = make_presenter(other)
        session = make_session(other, title="Last year's idea")
        add_presenter(session, sender)
        add_presenter(session, then)
        old = submit_proposal(sender, session)
        client.force_login(bea.user)
        response = client.get(MINE)
        assert [row.pk for row in response.context["proposals"]] == [proposal.pk]
        assert client.get(url("detail", old)).status_code == 404

    def test_the_list_costs_no_query_per_proposal(
        self, client, conference, proposal, ada, bea
    ):
        client.force_login(bea.user)

        def count():
            with CaptureQueriesContext(connection) as context:
                client.get(MINE)
            return len(context)

        before = count()
        for n in range(2):
            session = make_session(conference, title=f"Another {n}")
            add_presenter(session, ada)
            add_presenter(session, bea)
            submit_proposal(ada, session)
        assert count() == before

    def test_a_co_presenter_finds_the_list_after_the_call_closes(
        self, client, enabled, proposal, bea
    ):
        """Nothing of her own and nothing more to send, but the navbar
        still offers the page her proposal is on."""
        enabled.proposals_open = False
        enabled.save()
        client.force_login(bea.user)
        response = client.get(MINE)
        assert response.context["has_speaker_proposals"] is True
        assert response.context["is_speaker_proposer"] is True
        assert ">Proposals</a>" in response.content.decode()


@pytest.mark.django_db
class TestSomeoneWhoLeft:
    """Declining and withdrawing both leave the link to the session in
    place, so the proposal has to be closed to them by what the link says."""

    def assert_closed_to(self, client, proposal, presenter):
        """Each page sends them to their own proposals, and says why."""
        client.force_login(presenter.user)
        data = edit_data(proposal.conference)
        for response in (
            client.get(url("detail", proposal), follow=True),
            client.get(url("edit", proposal), follow=True),
            client.post(url("edit", proposal), data, follow=True),
        ):
            assert response.redirect_chain == [(MINE, 302)]
            assert [str(m) for m in response.context["messages"]] == [
                "You are no longer presenting “Pairing on tests”, so its "
                "proposal is not open to you. If that is a mistake, ask the "
                "organizers to invite you again."
            ]
        response = client.get(MINE)
        assert proposal.session.title not in response.content.decode()
        assert response.context["is_speaker_proposer"] is False
        proposal.session.refresh_from_db()
        assert proposal.session.title == "Pairing on tests"

    def test_declining_the_invitation_closes_the_proposal(self, client, proposal, bea):
        decline_invitation(make_invitation(bea, proposal.session))
        self.assert_closed_to(client, proposal, bea)

    def test_declining_a_general_invitation_closes_it_too(self, client, proposal, bea):
        decline_invitation(make_invitation(bea))
        self.assert_closed_to(client, proposal, bea)

    def test_withdrawing_from_the_session_closes_the_proposal(
        self, client, proposal, bea
    ):
        SessionPresenter.objects.filter(session=proposal.session, presenter=bea).update(
            withdrew_at=proposal.submitted_at
        )
        self.assert_closed_to(client, proposal, bea)

    def test_an_invitation_sent_again_opens_it_again(self, client, proposal, bea):
        invitation = make_invitation(bea, proposal.session)
        decline_invitation(invitation)
        invitation.issue_token()
        invitation.save()
        client.force_login(bea.user)
        assert client.get(url("detail", proposal)).status_code == 200

    def test_a_newer_invitation_opens_it_again(self, client, proposal, bea):
        decline_invitation(sent_invitation(bea, proposal.session))
        sent_invitation(bea, proposal.session)
        client.force_login(bea.user)
        assert client.get(url("detail", proposal)).status_code == 200

    def test_a_newer_invitation_not_sent_yet_opens_it_too(self, client, proposal, bea):
        decline_invitation(sent_invitation(bea, proposal.session))
        make_invitation(bea, proposal.session)
        client.force_login(bea.user)
        assert client.get(url("detail", proposal)).status_code == 200

    def test_an_older_invitation_sent_again_opens_it_again(self, client, proposal, bea):
        """Two invitations to the session: what happened last decides, not
        which one was made last."""
        older = sent_invitation(bea, proposal.session)
        decline_invitation(sent_invitation(bea, proposal.session))
        self.assert_closed_to(client, proposal, bea)
        older.issue_token()
        older.save()
        assert client.get(url("detail", proposal)).status_code == 200

    def test_declining_after_another_was_sent_again_closes_it(
        self, client, proposal, bea
    ):
        """Each invitation has its own link, so she can say no through
        one after the team sent the other again."""
        first = sent_invitation(bea, proposal.session)
        second = sent_invitation(bea, proposal.session)
        first.issue_token()
        first.save()
        decline_invitation(second)
        self.assert_closed_to(client, proposal, bea)

    def test_an_unanswered_one_from_before_the_decline_changes_nothing(
        self, client, proposal, bea
    ):
        sent_invitation(bea, proposal.session)
        decline_invitation(sent_invitation(bea, proposal.session))
        self.assert_closed_to(client, proposal, bea)

    def test_a_later_general_invitation_does_not_reopen_it(self, client, proposal, bea):
        """She said no to this session; being asked to the edition for
        something else afterwards is not an answer about it."""
        decline_invitation(make_invitation(bea, proposal.session))
        make_invitation(bea)
        self.assert_closed_to(client, proposal, bea)

    def test_a_cancelled_invitation_does_not_reopen_it(self, client, proposal, bea):
        decline_invitation(make_invitation(bea, proposal.session))
        mistake = make_invitation(bea, proposal.session)
        mistake.cancelled_at = timezone.now()
        mistake.save()
        self.assert_closed_to(client, proposal, bea)

    def test_a_cancelled_decline_does_not_close_it(self, client, proposal, bea):
        mistake = make_invitation(bea, proposal.session)
        decline_invitation(mistake)
        mistake.cancelled_at = timezone.now()
        mistake.save()
        client.force_login(bea.user)
        assert client.get(url("detail", proposal)).status_code == 200

    def test_declining_another_session_changes_nothing(
        self, client, conference, proposal, bea
    ):
        other = make_session(conference, title="Something else")
        add_presenter(other, bea)
        decline_invitation(make_invitation(bea, other))
        client.force_login(bea.user)
        assert client.get(url("detail", proposal)).status_code == 200

    def test_a_confirmed_presenter_is_not_shut_out_by_an_old_decline(
        self, client, proposal, bea
    ):
        decline_invitation(make_invitation(bea, proposal.session))
        SessionPresenter.objects.filter(session=proposal.session, presenter=bea).update(
            confirmed_at=proposal.submitted_at
        )
        client.force_login(bea.user)
        assert client.get(url("detail", proposal)).status_code == 200

    def test_the_proposer_keeps_their_own_whatever_their_link_says(
        self, client, proposal, ada
    ):
        decline_invitation(make_invitation(ada, proposal.session))
        client.force_login(ada.user)
        assert client.get(url("detail", proposal)).status_code == 200

    def test_a_decline_from_before_they_were_added_does_not_count(
        self, client, conference, ada, bea
    ):
        """She said no to the edition in general, and was put on a proposal
        afterwards: that is the team asking again."""
        decline_invitation(make_invitation(bea))
        session = make_session(conference, title="Asked again")
        add_presenter(session, ada)
        add_presenter(session, bea)
        asked_again = submit_proposal(ada, session)
        client.force_login(bea.user)
        assert client.get(url("detail", asked_again)).status_code == 200

    def test_taken_off_and_added_back_opens_it_again(self, client, proposal, bea):
        decline_invitation(make_invitation(bea, proposal.session))
        SessionPresenter.objects.filter(
            session=proposal.session, presenter=bea
        ).delete()
        add_presenter(proposal.session, bea)
        client.force_login(bea.user)
        assert client.get(url("detail", proposal)).status_code == 200

    @pytest.mark.parametrize("page", ["my_sessions", "my_dashboard"])
    def test_their_speaker_pages_say_they_left_the_proposal(
        self, client, conference, proposal, bea, page
    ):
        on_the_program(conference, bea)
        decline_invitation(make_invitation(bea, proposal.session))
        client.force_login(bea.user)
        content = client.get(reverse(f"speakers:{page}")).content.decode()
        assert "Pairing on tests" in content
        assert url("detail", proposal) not in content
        assert "You are no longer presenting this proposal." in content
        assert "See the proposal" not in content
