"""A co-presenter on a proposal reads and edits it.

An organizer can add a second presenter to a session that is still a
proposal. Its pages open for them as they do for the proposer.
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
from speakers.models import (
    ActivityLog,
    Proposal,
    ProposalAnswer,
    ProposalQuestion,
    Session,
    SessionPresenter,
)
from speakers.program_types import session_type
from speakers.seeds import seed_checklists
from speakers.services import (
    accept_invitation,
    approve_proposal,
    cancel_invitation,
    decline_invitation,
    reject_proposal,
    submit_proposal,
    withdraw_proposal,
)
from speakers.views import ProposalEditView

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
    if "version" in overrides:
        # Opened long ago, unless the test says when.
        data["opened"] = "2000-01-01T00:00:00+00:00"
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
    """The co-presenter: an account and a presenter row."""
    user = User.objects.create_user(username="bea", email="bea@example.com")
    return make_presenter(conference, display_name="Bea", user=user)


@pytest.fixture
def proposal(conference, ada, bea):
    """Ada's proposal, with Bea added to it by an organizer. Bea has
    accepted the invitation to it."""
    session = make_session(
        conference, title="Pairing on tests", summary_md="Why tests matter."
    )
    add_presenter(session, ada)
    # Agreed, not confirmed: nobody is confirmed on a proposal.
    add_presenter(session, bea, agreed_at=timezone.now())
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
        # On a proposal, not on the program: no speaker frame yet.
        assert "My speaker checklist" not in content

    def test_the_proposer_is_not_called_a_co_presenter(self, client, proposal, ada):
        client.force_login(ada.user)
        response = client.get(url("detail", proposal))
        assert response.context["is_proposer"] is True
        content = response.content.decode()
        assert ">Co-presenter</span>" not in content
        assert "sent by Ada" not in content

    def test_they_may_edit_and_withdraw(self, client, proposal, bea):
        client.force_login(bea.user)
        content = client.get(url("detail", proposal)).content.decode()
        assert url("edit", proposal) in content
        assert url("withdraw", proposal) in content
        assert url("resubmit", proposal) not in content

    def test_a_withdrawn_one_is_theirs_to_send_again_too(self, client, proposal, bea):
        withdraw_proposal(proposal)
        client.force_login(bea.user)
        for page in (url("detail", proposal), MINE):
            content = client.get(page).content.decode()
            assert url("edit", proposal) in content
            assert url("resubmit", proposal) in content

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

    def test_the_edit_page_has_the_readers_own_frame_too(
        self, client, conference, proposal, ada, bea
    ):
        on_the_program(conference, bea)
        Proposal.objects.filter(pk=proposal.pk).update(
            decision=ProposalDecision.PENDING
        )
        client.force_login(bea.user)
        assert (
            "My speaker checklist" in client.get(url("edit", proposal)).content.decode()
        )
        client.force_login(ada.user)
        assert (
            "My speaker checklist"
            not in client.get(url("edit", proposal)).content.decode()
        )

    def test_a_co_presenter_not_on_the_program_has_the_proposals_menu(
        self, client, proposal, bea
    ):
        client.force_login(bea.user)
        content = client.get(url("detail", proposal)).content.decode()
        assert 'id="appSidebar"' in content
        assert "My speaker checklist" not in content
        assert "My volunteering" not in content
        assert f'href="{reverse("speakers:my_proposals")}"' in content

    def test_an_accepted_one_links_to_the_session_once_they_can_open_it(
        self, client, conference, proposal, bea
    ):
        """She accepted the invitation before the proposal was approved,
        so the session's own page is hers to open as soon as it is."""
        session_page = reverse(
            "speakers:my_session_detail", args=[proposal.session.slug]
        )
        client.force_login(bea.user)
        assert session_page not in client.get(url("detail", proposal)).content.decode()
        approve_proposal(proposal)
        content = client.get(url("detail", proposal)).content.decode()
        assert "Accepted." in content and session_page in content
        assert client.get(session_page).status_code == 200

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


@pytest.mark.django_db
class TestTwoPeopleEditing:
    """A save against a proposal someone changed since the form was opened
    is refused, with what was typed kept."""

    def opened(self, client, proposal, who):
        client.force_login(who.user)
        return client.get(url("edit", proposal)).context["version"]

    def test_the_form_carries_the_version(self, client, proposal, bea):
        version = self.opened(client, proposal, bea)
        content = client.get(url("edit", proposal)).content.decode()
        assert f'name="version" value="{version}"' in content

    def test_a_save_that_changes_none_of_it_is_no_conflict(
        self, client, conference, proposal, bea
    ):
        """The team writes a note on the session: nothing this form edits,
        so the save goes through."""
        version = self.opened(client, proposal, bea)
        proposal.session.refresh_from_db()
        proposal.session.notes_md = "Room with a projector."
        proposal.session.save()
        assert self.opened(client, proposal, bea) == version
        response = client.post(
            url("edit", proposal), edit_data(conference, version=version)
        )
        assert response.status_code == 302
        proposal.session.refresh_from_db()
        assert proposal.session.title == "Reworked together"

    def test_a_save_that_leaves_new_questions_unanswered_is_no_conflict(
        self, client, conference, proposal, ada, bea
    ):
        """Questions added after the proposal was sent: the next save
        writes an empty answer to each, which changes nothing."""
        version = self.opened(client, proposal, bea)
        for kind, empty in (("LONG_TEXT", ""), ("CHECKBOX", False)):
            ProposalAnswer.objects.create(
                question=ProposalQuestion.objects.create(
                    conference=conference, label=kind, about="SESSION", kind=kind
                ),
                session=proposal.session,
                value=empty,
            )
        assert self.opened(client, proposal, bea) == version

    def test_a_change_to_what_the_form_does_not_show_is_no_conflict(
        self, client, conference, proposal, enabled, bea
    ):
        """A field the edition switched off, and a question it stopped
        asking: neither is on the form."""
        enabled.asks_prerequisites = False
        enabled.save()
        retired = ProposalQuestion.objects.create(
            conference=conference, label="Retired", about="SESSION", is_active=False
        )
        version = self.opened(client, proposal, bea)
        proposal.session.refresh_from_db()
        proposal.session.prerequisites_md = "Set by the team."
        proposal.session.save()
        ProposalAnswer.objects.create(
            question=retired, session=proposal.session, value="An old answer"
        )
        assert self.opened(client, proposal, bea) == version

    def test_a_changed_answer_is_a_conflict(self, client, conference, proposal, bea):
        question = ProposalQuestion.objects.create(
            conference=conference, label="Anything you need?", about="SESSION"
        )
        version = self.opened(client, proposal, bea)
        ProposalAnswer.objects.create(
            question=question, session=proposal.session, value="A whiteboard"
        )
        response = client.post(
            url("edit", proposal), edit_data(conference, version=version)
        )
        assert "Someone changed this proposal after you opened it" in (
            response.content.decode()
        )

    def test_a_save_on_the_current_version_goes_through_and_is_recorded(
        self, client, conference, proposal, bea
    ):
        version = self.opened(client, proposal, bea)
        client.post(url("edit", proposal), edit_data(conference, version=version))
        proposal.session.refresh_from_db()
        assert proposal.session.title == "Reworked together"
        entry = ActivityLog.objects.get(action="proposal.edited")
        assert entry.actor == bea.user
        # The version moved, so a form opened before this save is stale.
        now = self.opened(client, proposal, bea)
        assert now != version
        assert entry.data == {
            "presenter_id": bea.pk,
            "proposal_id": proposal.pk,
            "version": now,
        }

    def test_a_stale_save_is_refused_and_names_who_changed_it(
        self, client, conference, proposal, ada, bea
    ):
        beas = self.opened(client, proposal, bea)
        adas = self.opened(client, proposal, ada)
        client.post(
            url("edit", proposal),
            edit_data(conference, version=adas, **{"session-title": "Ada's title"}),
        )
        client.force_login(bea.user)
        response = client.post(
            url("edit", proposal),
            edit_data(conference, version=beas, **{"session-title": "Bea's title"}),
        )
        assert response.status_code == 200
        content = response.content.decode()
        # By the name the proposal's pages use, never the account's.
        assert "Ada changed this proposal after you opened it" in content
        # Her text is still in the form, and nothing was saved.
        assert 'value="Bea&#x27;s title"' in content
        proposal.session.refresh_from_db()
        assert proposal.session.title == "Ada's title"
        # The form now carries the current version: saving again replaces.
        again = response.context["version"]
        assert again != beas
        client.post(
            url("edit", proposal),
            edit_data(conference, version=again, **{"session-title": "Bea's title"}),
        )
        proposal.session.refresh_from_db()
        assert proposal.session.title == "Bea's title"

    def test_a_change_that_was_not_an_edit_names_nobody(
        self, client, conference, proposal, bea
    ):
        """An organizer's change to the session: the version moved, and
        no speaker's edit is on record to name."""
        version = self.opened(client, proposal, bea)
        proposal.session.title = "Retitled by the team"
        proposal.session.save()
        response = client.post(
            url("edit", proposal), edit_data(conference, version=version)
        )
        assert "Someone changed this proposal after you opened it" in (
            response.content.decode()
        )

    def test_fixing_a_field_does_not_make_a_stale_form_current(
        self, client, conference, proposal, ada, bea
    ):
        """An invalid save is shown again with the version it came with."""
        beas = self.opened(client, proposal, bea)
        adas = self.opened(client, proposal, ada)
        client.post(
            url("edit", proposal),
            edit_data(conference, version=adas, **{"session-title": "Ada's title"}),
        )
        client.force_login(bea.user)
        invalid = client.post(
            url("edit", proposal),
            edit_data(conference, version=beas, **{"session-title": ""}),
        )
        assert invalid.context["version"] == beas
        response = client.post(
            url("edit", proposal),
            edit_data(conference, version=beas, **{"session-title": "Bea's title"}),
        )
        assert "Ada changed this proposal" in response.content.decode()
        proposal.session.refresh_from_db()
        assert proposal.session.title == "Ada's title"

    def test_an_edit_from_before_the_form_was_opened_is_not_blamed(
        self, client, conference, proposal, ada, bea
    ):
        """Ada saved, Bea opened the form, then the team retitled it."""
        client.post(
            url("edit", proposal),
            edit_data(conference, version=self.opened(client, proposal, ada)),
        )
        version = self.opened(client, proposal, bea)
        proposal.session.refresh_from_db()
        proposal.session.title = "Retitled by the team"
        proposal.session.save()
        response = client.post(
            url("edit", proposal), edit_data(conference, version=version)
        )
        assert "Someone changed this proposal" in response.content.decode()

    def test_an_edit_that_left_the_same_text_earlier_is_not_blamed(
        self, client, conference, proposal, ada, bea
    ):
        """Ada saved; the team retitled it, Bea opened the form, and the
        team put Ada's title back. It reads as Ada left it, and she did
        not change it since."""
        client.post(
            url("edit", proposal),
            edit_data(conference, version=self.opened(client, proposal, ada)),
        )
        proposal.session.refresh_from_db()
        proposal.session.title = "Retitled by the team"
        proposal.session.save()
        client.force_login(bea.user)
        form = client.get(url("edit", proposal)).context
        proposal.session.title = "Reworked together"
        proposal.session.save()
        response = client.post(
            url("edit", proposal),
            edit_data(
                conference,
                version=form["version"],
                opened=form["opened"],
                **{"session-title": "Bea's title"},
            ),
        )
        assert "Someone changed this proposal" in response.content.decode()

    @pytest.mark.parametrize("opened", ["", "yesterday", "2000-01-01T00:00:00"])
    def test_without_a_time_the_form_was_opened_nobody_is_named(
        self, client, conference, proposal, ada, bea, opened
    ):
        beas = self.opened(client, proposal, bea)
        client.post(
            url("edit", proposal),
            edit_data(conference, version=self.opened(client, proposal, ada)),
        )
        client.force_login(bea.user)
        response = client.post(
            url("edit", proposal),
            edit_data(
                conference,
                version=beas,
                opened=opened,
                **{"session-title": "Bea's title"},
            ),
        )
        assert "Someone changed this proposal" in response.content.decode()

    def test_a_field_error_keeps_when_the_form_was_opened(
        self, client, conference, proposal, bea
    ):
        client.force_login(bea.user)
        form = client.get(url("edit", proposal)).context
        invalid = client.post(
            url("edit", proposal),
            edit_data(
                conference,
                version=form["version"],
                opened=form["opened"],
                **{"session-title": ""},
            ),
        )
        assert invalid.context["opened"] == form["opened"]
        assert f'name="opened" value="{form["opened"]}"' in invalid.content.decode()

    def test_their_own_earlier_save_in_another_tab_says_so(
        self, client, conference, proposal, bea
    ):
        version = self.opened(client, proposal, bea)
        client.post(url("edit", proposal), edit_data(conference, version=version))
        response = client.post(
            url("edit", proposal),
            edit_data(conference, version=version, **{"session-title": "Again"}),
        )
        content = response.content.decode()
        assert "You changed this proposal somewhere else after you opened it" in (
            content
        )
        assert "save again to replace that." in content

    def test_someone_on_it_whose_speaker_record_is_gone_is_not_named(
        self, client, conference, proposal, ada, bea
    ):
        beas = self.opened(client, proposal, bea)
        client.post(
            url("edit", proposal),
            edit_data(conference, version=self.opened(client, proposal, ada)),
        )
        ActivityLog.objects.filter(action="proposal.edited").update(
            data={"version": self.opened(client, proposal, ada)}
        )
        client.force_login(bea.user)
        response = client.post(
            url("edit", proposal),
            edit_data(conference, version=beas, **{"session-title": "Bea's"}),
        )
        assert "Someone changed this proposal after you opened it" in (
            response.content.decode()
        )

    def test_a_proposal_answered_while_the_save_waited_is_not_changed(
        self, client, conference, proposal, bea, monkeypatch
    ):
        """The team's answer lands between the first check and the lock."""
        version = self.opened(client, proposal, bea)
        looked_up = ProposalEditView.get_presented_proposal

        def answered_meanwhile(view):
            found = looked_up(view)
            Proposal.objects.filter(pk=found.pk).update(
                decision=ProposalDecision.APPROVED
            )
            return found

        monkeypatch.setattr(
            ProposalEditView, "get_presented_proposal", answered_meanwhile
        )
        response = client.post(
            url("edit", proposal),
            edit_data(conference, version=version),
            follow=True,
        )
        assert "has been answered" in response.content.decode()
        proposal.session.refresh_from_db()
        assert proposal.session.title != "Reworked together"

    def test_someone_who_came_off_it_while_the_save_waited_changes_nothing(
        self, client, conference, proposal, bea, monkeypatch
    ):
        version = self.opened(client, proposal, bea)
        looked_up = ProposalEditView.get_presented_proposal

        def withdrew_meanwhile(view):
            found = looked_up(view)
            SessionPresenter.objects.filter(presenter=bea).update(
                withdrew_at=timezone.now()
            )
            return found

        monkeypatch.setattr(
            ProposalEditView, "get_presented_proposal", withdrew_meanwhile
        )
        response = client.post(
            url("edit", proposal),
            edit_data(conference, version=version),
            follow=True,
        )
        assert "You are no longer presenting" in response.content.decode()
        proposal.session.refresh_from_db()
        assert proposal.session.title != "Reworked together"

    def test_a_second_click_on_save_is_not_a_conflict(
        self, client, conference, proposal, bea
    ):
        """The same form posted twice: the first saves and moves the
        version, the second has nothing left to change."""
        ProposalQuestion.objects.create(
            conference=conference, label="Links", about="SESSION", kind="LINKS"
        )
        version = self.opened(client, proposal, bea)
        for _click in range(2):
            response = client.post(
                url("edit", proposal),
                # Stored with one space: what counts is what is stored.
                edit_data(
                    conference,
                    version=version,
                    **{"session-title": "Reworked  together"},
                ),
                follow=True,
            )
            assert "has been updated" in response.content.decode()
        assert ActivityLog.objects.filter(action="proposal.edited").count() == 1

    def test_a_save_that_changes_nothing_writes_nothing(
        self, client, conference, proposal, bea, django_capture_on_commit_callbacks
    ):
        """Not the session, not an answer, and nothing queued for the
        commit, such as clearing the cached public program."""
        ProposalQuestion.objects.create(
            conference=conference, label="Links", about="SESSION", kind="LINKS"
        )
        version = self.opened(client, proposal, bea)
        client.post(url("edit", proposal), edit_data(conference, version=version))
        proposal.session.refresh_from_db()
        saved_on = proposal.session.modified_date
        proposal.session.question_answers.all().delete()
        # As a request starts: nothing left queued by the lines above.
        connection.run_on_commit.clear()
        with django_capture_on_commit_callbacks() as queued:
            client.post(url("edit", proposal), edit_data(conference, version=version))
        assert queued == []
        proposal.session.refresh_from_db()
        assert proposal.session.modified_date == saved_on
        assert not proposal.session.question_answers.exists()

    def test_a_refused_save_queues_nothing_for_the_commit(
        self, client, conference, proposal, bea, django_capture_on_commit_callbacks
    ):
        version = self.opened(client, proposal, bea)
        proposal.session.title = "Retitled by the team"
        proposal.session.save()
        # As a request starts: nothing left queued by the lines above.
        connection.run_on_commit.clear()
        with django_capture_on_commit_callbacks() as queued:
            response = client.post(
                url("edit", proposal), edit_data(conference, version=version)
            )
        assert "Someone changed this proposal" in response.content.decode()
        assert queued == []

    def test_a_save_that_changes_nothing_is_not_recorded_as_an_edit(
        self, client, conference, proposal, ada, bea
    ):
        """So a later conflict is not put down to whoever only pressed
        Save: here the team changed it, and Ada saved it as it was."""
        beas = self.opened(client, proposal, bea)
        proposal.session.title = "Retitled by the team"
        proposal.session.save()
        adas = self.opened(client, proposal, ada)
        unchanged = edit_data(
            conference,
            version=adas,
            **{
                "session-kind": proposal.session.kind_id,
                "session-title": "Retitled by the team",
                "session-summary_md": proposal.session.summary_md,
                "session-level": proposal.session.level,
                "session-language": proposal.session.language,
            },
        )
        assert client.post(url("edit", proposal), unchanged).status_code == 302
        assert not ActivityLog.objects.filter(action="proposal.edited").exists()
        client.force_login(bea.user)
        response = client.post(
            url("edit", proposal), edit_data(conference, version=beas)
        )
        assert "Someone changed this proposal" in response.content.decode()

    def test_a_proposal_deleted_while_the_save_waited_is_not_found(
        self, client, conference, proposal, bea, monkeypatch
    ):
        version = self.opened(client, proposal, bea)
        looked_up = ProposalEditView.get_presented_proposal

        def deleted_meanwhile(view):
            found = looked_up(view)
            Session.objects.filter(pk=found.session_id).delete()
            return found

        monkeypatch.setattr(
            ProposalEditView, "get_presented_proposal", deleted_meanwhile
        )
        response = client.post(
            url("edit", proposal), edit_data(conference, version=version)
        )
        assert response.status_code == 404

    def test_a_team_change_while_the_save_waited_is_kept(
        self, client, conference, proposal, bea, monkeypatch
    ):
        """To a column this form leaves alone: the save writes the row as
        it is under the lock, not as it was read before."""
        version = self.opened(client, proposal, bea)
        looked_up = ProposalEditView.get_presented_proposal

        def noted_meanwhile(view):
            found = looked_up(view)
            Session.objects.filter(pk=found.session_id).update(
                notes_md="Room with a projector."
            )
            return found

        monkeypatch.setattr(ProposalEditView, "get_presented_proposal", noted_meanwhile)
        client.post(url("edit", proposal), edit_data(conference, version=version))
        proposal.session.refresh_from_db()
        assert proposal.session.title == "Reworked together"
        assert proposal.session.notes_md == "Room with a projector."

    def test_a_form_without_a_version_is_let_through(
        self, client, conference, proposal, bea
    ):
        """A form that was open when the field arrived."""
        client.force_login(bea.user)
        response = client.post(url("edit", proposal), edit_data(conference))
        assert response.status_code == 302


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
        # Both can be edited and withdrawn from.
        assert url("edit", own) in content and url("edit", proposal) in content
        assert url("withdraw", own) in content
        assert url("withdraw", proposal) in content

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
        add_presenter(session, then, agreed_at=timezone.now())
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
            add_presenter(session, bea, agreed_at=timezone.now())
            submit_proposal(ada, session)
        assert count() == before
        assert len(client.get(MINE).context["proposals"]) == 3

    def test_a_co_presenter_finds_the_list_after_the_call_closes(
        self, client, enabled, proposal, bea
    ):
        """Nothing of her own and nothing more to send, but her rail
        still offers the page her proposal is on."""
        enabled.proposals_open = False
        enabled.save()
        client.force_login(bea.user)
        response = client.get(MINE)
        assert response.context["has_speaker_proposals"] is True
        # On a proposal and not a speaker yet, so the navbar says so.
        assert response.context["is_speaker_proposer"] is True
        assert "Pairing on tests" in response.content.decode()


@pytest.mark.django_db
class TestWhoTheProposalIsOpenTo:
    """Being added to the session is not enough: a co-presenter has the
    proposal once they accepted the invitation, and until they withdraw."""

    NOT_YET = (
        "The proposal for “Pairing on tests” opens once you have accepted the "
        "invitation to present it. If you have no invitation, ask the "
        "organizers to invite you."
    )
    LEFT = (
        "You are no longer presenting “Pairing on tests”, so its proposal is "
        "not open to you. If that is a mistake, ask the organizers to put "
        "you back on it."
    )

    @pytest.fixture
    def link(self, proposal, bea):
        return SessionPresenter.objects.get(session=proposal.session, presenter=bea)

    @pytest.fixture
    def unanswered(self, link):
        """Bea was added and has not said yes."""
        link.confirmed_at = link.agreed_at = None
        link.save()
        return link

    def assert_closed_to(self, client, proposal, presenter, note):
        """Each page sends them to their own proposals, and says why."""
        client.force_login(presenter.user)
        data = edit_data(proposal.conference)
        for response in (
            client.get(url("detail", proposal), follow=True),
            client.get(url("edit", proposal), follow=True),
            client.post(url("edit", proposal), data, follow=True),
        ):
            assert response.redirect_chain == [(MINE, 302)]
            assert [str(m) for m in response.context["messages"]] == [note]
        response = client.get(MINE)
        assert proposal.session.title not in response.content.decode()
        assert response.context["is_speaker_proposer"] is False
        proposal.session.refresh_from_db()
        assert proposal.session.title == "Pairing on tests"

    def test_someone_added_who_has_not_accepted_does_not_open_it(
        self, client, proposal, bea, unanswered
    ):
        self.assert_closed_to(client, proposal, bea, self.NOT_YET)

    def test_an_invitation_waiting_for_an_answer_does_not_open_it(
        self, client, proposal, bea, unanswered
    ):
        """The note points at the invitation, which is on the page it
        sends them to, and that is the only place the title shows."""
        sent_invitation(bea, proposal.session)
        client.force_login(bea.user)
        response = client.get(url("detail", proposal), follow=True)
        assert response.redirect_chain == [(MINE, 302)]
        assert [str(m) for m in response.context["messages"]] == [
            "The proposal for “Pairing on tests” opens once you have accepted "
            "the invitation to present it. Your invitation is on this page."
        ]
        assert response.context["proposals"] == []
        assert response.context["is_speaker_proposer"] is False

    def test_declining_leaves_it_closed(self, client, proposal, bea, unanswered):
        decline_invitation(sent_invitation(bea, proposal.session))
        self.assert_closed_to(client, proposal, bea, self.NOT_YET)

    def test_a_cancelled_invitation_leaves_it_closed(
        self, client, proposal, bea, unanswered
    ):
        cancel_invitation(sent_invitation(bea, proposal.session))
        self.assert_closed_to(client, proposal, bea, self.NOT_YET)

    def test_accepting_the_invitation_opens_it(self, client, proposal, bea, unanswered):
        accept_invitation(sent_invitation(bea, proposal.session))
        client.force_login(bea.user)
        assert client.get(url("detail", proposal)).status_code == 200
        assert client.get(url("edit", proposal)).status_code == 200
        assert "Pairing on tests" in client.get(MINE).content.decode()

    def test_withdrawing_from_the_session_closes_it(self, client, proposal, bea, link):
        link.withdrew_at = proposal.submitted_at
        link.save()
        self.assert_closed_to(client, proposal, bea, self.LEFT)

    def test_the_proposer_keeps_their_own_whatever_their_link_says(
        self, client, proposal, ada
    ):
        SessionPresenter.objects.filter(session=proposal.session, presenter=ada).update(
            confirmed_at=None, withdrew_at=proposal.submitted_at
        )
        client.force_login(ada.user)
        assert client.get(url("detail", proposal)).status_code == 200

    @pytest.mark.parametrize("page", ["my_sessions", "my_dashboard"])
    def test_their_speaker_pages_say_it_opens_once_they_accept(
        self, client, conference, proposal, bea, unanswered, page
    ):
        on_the_program(conference, bea)
        client.force_login(bea.user)
        content = client.get(reverse(f"speakers:{page}")).content.decode()
        assert "Pairing on tests" in content
        assert url("detail", proposal) not in content
        assert "Accept the invitation to open this proposal." in content
        assert "See the proposal" not in content

    @pytest.mark.parametrize("page", ["my_sessions", "my_dashboard"])
    def test_their_speaker_pages_say_they_left_the_proposal(
        self, client, conference, proposal, bea, link, page
    ):
        on_the_program(conference, bea)
        link.withdrew_at = proposal.submitted_at
        link.save()
        client.force_login(bea.user)
        content = client.get(reverse(f"speakers:{page}")).content.decode()
        assert "Pairing on tests" in content
        assert url("detail", proposal) not in content
        assert "You are no longer presenting this proposal." in content
        assert "See the proposal" not in content
