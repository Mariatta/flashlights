"""Saying yes to a session that is still a proposal.

Accepting the invitation agrees to the proposal and confirms nothing:
nobody is on the program until the team approves it. The approval then
confirms everyone who agreed, as it does the proposer.
"""

from datetime import timedelta

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.urls import reverse
from django.utils import timezone

from speakers.checklists import apply_new_template_item
from speakers.constants import ChecklistScope, DueAnchor, ItemOwner
from speakers.editions import speaker_edition
from speakers.emails import invitation_url
from speakers.models import (
    ChecklistItem,
    ChecklistTemplate,
    ChecklistTemplateItem,
    SessionPresenter,
)
from speakers.seeds import seed_checklists
from speakers.services import (
    accept_invitation,
    approve_proposal,
    presenter_added_to_session,
    reject_proposal,
    send_invitation,
    submit_proposal,
)
from speakers.tasks import (
    send_proposal_agreed_email_task,
    send_proposal_approved_email_task,
)

from .factories import (
    add_presenter,
    make_invitation,
    make_presenter,
    make_session,
    make_settings,
)


@pytest.fixture
def enabled(conference):
    settings_row = make_settings(conference, proposals_open=True)
    seed_checklists(conference)
    return settings_row


@pytest.fixture
def ada(conference, enabled):
    """The proposer."""
    user = User.objects.create_user(username="ada", email="ada@example.com")
    return make_presenter(
        conference, display_name="Ada", email="ada@example.com", user=user
    )


@pytest.fixture
def bea(conference, enabled):
    """The co-presenter an organizer adds. No account until she accepts."""
    return make_presenter(conference, display_name="Bea", email="bea@example.com")


@pytest.fixture
def proposal(conference, ada, bea):
    session = make_session(conference, title="Pairing on tests")
    add_presenter(session, ada)
    add_presenter(session, bea)
    return submit_proposal(ada, session)


@pytest.fixture
def invited(proposal, bea):
    """Bea's invitation to the proposed session, sent."""
    invitation = make_invitation(bea, proposal.session)
    send_invitation(invitation)
    return invitation


def link_of(proposal, presenter):
    return SessionPresenter.objects.get(session=proposal.session, presenter=presenter)


def subjects():
    return [message.subject for message in mail.outbox]


@pytest.mark.django_db
class TestAgreeingToAProposal:
    def test_accepting_agrees_and_confirms_nothing(
        self, proposal, bea, invited, django_capture_on_commit_callbacks
    ):
        mail.outbox.clear()
        with django_capture_on_commit_callbacks(execute=True):
            user = accept_invitation(invited)
        link = link_of(proposal, bea)
        assert link.agreed_at is not None and link.confirmed_at is None
        invited.refresh_from_db()
        assert invited.accepted_at == link.agreed_at
        # Not a speaker: no checklist, no place on the program, no welcome.
        assert not ChecklistItem.objects.filter(presenter=bea).exists()
        assert speaker_edition(user) is None
        proposal.session.refresh_from_db()
        assert proposal.session.is_a_proposal
        assert len(mail.outbox) == 1
        note = mail.outbox[0]
        assert note.subject.endswith("You are on the proposal: Pairing on tests")
        assert note.to == ["bea@example.com"]
        assert "proposed by Ada" in note.body
        assert "nobody is a speaker on it unless the team accepts it" in note.body

    def test_the_page_says_so_and_sends_them_home(self, client, proposal, bea, invited):
        token = invitation_url(invited).rsplit("/invitations/", 1)[1]
        response = client.post(
            reverse("speakers:invitation", args=[token.strip("/")]), follow=True
        )
        assert response.redirect_chain[0] == (reverse("index"), 302)
        assert (
            "You are on the proposal “Pairing on tests”, and you are signed in."
            in response.content.decode()
        )
        assert link_of(proposal, bea).agreed_at is not None

    def test_a_general_acceptance_agrees_to_proposals_and_confirms_the_rest(
        self, conference, proposal, bea, django_capture_on_commit_callbacks
    ):
        on_the_program = make_session(conference, title="Already in")
        add_presenter(on_the_program, bea)
        invitation = make_invitation(bea)
        send_invitation(invitation)
        mail.outbox.clear()
        with django_capture_on_commit_callbacks(execute=True):
            accept_invitation(invitation)
        assert link_of(proposal, bea).agreed_at is not None
        assert link_of(proposal, bea).confirmed_at is None
        assert SessionPresenter.objects.get(
            session=on_the_program, presenter=bea
        ).is_confirmed
        # The conference's own welcome, as for any general acceptance.
        assert any("Welcome aboard" in subject for subject in subjects())
        assert not any("You are on the proposal" in subject for subject in subjects())

    def test_agreeing_twice_keeps_the_first_moment(self, proposal, bea, invited):
        accept_invitation(invited)
        first = link_of(proposal, bea).agreed_at
        accept_invitation(make_invitation(bea))
        assert link_of(proposal, bea).agreed_at == first

    def test_someone_who_accepted_generally_is_not_put_on_a_proposal(
        self, conference, ada, bea
    ):
        """Yes to the conference is not yes to someone's proposal."""
        accept_invitation(make_invitation(bea))
        session = make_session(conference, title="Asked later")
        add_presenter(session, ada)
        submit_proposal(ada, session)
        link = add_presenter(session, bea)
        assert presenter_added_to_session(link) is False
        link.refresh_from_db()
        assert link.confirmed_at is None and link.agreed_at is None


@pytest.mark.django_db
class TestApprovalConfirmsThoseWhoAgreed:
    def approve(self, proposal, capture):
        mail.outbox.clear()
        with capture(execute=True):
            approve_proposal(proposal)
        proposal.refresh_from_db()

    def test_an_agreed_co_presenter_becomes_a_speaker_with_the_proposer(
        self, proposal, ada, bea, invited, django_capture_on_commit_callbacks
    ):
        user = accept_invitation(invited)
        self.approve(proposal, django_capture_on_commit_callbacks)
        for presenter in (ada, bea):
            link = link_of(proposal, presenter)
            assert link.confirmed_at == proposal.decided_at
            assert ChecklistItem.objects.filter(
                presenter=presenter, session=proposal.session
            ).exists()
        assert speaker_edition(user) is not None
        approvals = [m for m in mail.outbox if "Your session is in" in m.subject]
        assert sorted(m.to[0] for m in approvals) == [
            "ada@example.com",
            "bea@example.com",
        ]

    def test_one_who_has_not_answered_is_left_to_their_invitation(
        self, proposal, bea, invited, django_capture_on_commit_callbacks
    ):
        self.approve(proposal, django_capture_on_commit_callbacks)
        link = link_of(proposal, bea)
        assert link.confirmed_at is None
        assert not ChecklistItem.objects.filter(presenter=bea).exists()
        assert [m.to for m in mail.outbox] == [["ada@example.com"]]
        # Their invitation now confirms them, as on any session.
        accept_invitation(invited)
        assert link_of(proposal, bea).is_confirmed

    def test_one_who_agreed_and_then_withdrew_is_not_confirmed(
        self, proposal, bea, invited, django_capture_on_commit_callbacks
    ):
        accept_invitation(invited)
        link = link_of(proposal, bea)
        link.withdrew_at = link.agreed_at
        link.save()
        self.approve(proposal, django_capture_on_commit_callbacks)
        assert link_of(proposal, bea).confirmed_at is None
        assert [m.to for m in mail.outbox] == [["ada@example.com"]]

    def test_a_rejection_leaves_nothing_to_undo(self, proposal, bea, invited):
        user = accept_invitation(invited)
        reject_proposal(proposal)
        assert link_of(proposal, bea).confirmed_at is None
        assert not ChecklistItem.objects.filter(presenter=bea).exists()
        assert speaker_edition(user) is None


@pytest.mark.django_db
class TestTheirChecklistStartsAtTheApproval:
    """The general checklist is for speakers, and its dates count from the
    day someone became one."""

    def general_line(self, conference, title="A new general line"):
        template = ChecklistTemplate.objects.get(
            conference=conference, scope=ChecklistScope.GENERAL
        )
        return ChecklistTemplateItem.objects.create(
            template=template,
            title=title,
            owner=ItemOwner.SPEAKER,
            due_anchor=DueAnchor.INVITATION_ACCEPTED,
            due_offset_days=7,
        )

    def test_a_line_added_meanwhile_is_not_given_to_someone_who_only_agreed(
        self, conference, proposal, bea, invited
    ):
        accept_invitation(invited)
        apply_new_template_item(self.general_line(conference))
        assert not ChecklistItem.objects.filter(presenter=bea).exists()

    def test_a_line_added_after_the_approval_is_dated_from_the_approval(
        self, conference, proposal, ada, bea, invited
    ):
        accept_invitation(invited)
        SessionPresenter.objects.filter(pk=link_of(proposal, bea).pk).update(
            agreed_at=timezone.now() - timedelta(days=30)
        )
        invited.accepted_at = timezone.now() - timedelta(days=30)
        invited.save()
        approve_proposal(proposal)
        apply_new_template_item(self.general_line(conference))
        due = {
            item.presenter.display_name: item.due_date
            for item in ChecklistItem.objects.filter(title="A new general line")
        }
        assert due["Bea"] == due["Ada"]


@pytest.mark.django_db
class TestTheInvitationSaysWhatAcceptingMeans:
    def test_the_email_and_the_page_say_it_is_a_proposal(
        self, client, proposal, bea, django_capture_on_commit_callbacks
    ):
        invitation = make_invitation(bea, proposal.session)
        mail.outbox.clear()
        with django_capture_on_commit_callbacks(execute=True):
            send_invitation(invitation)
        assert "you become a speaker only if the proposal is accepted" in (
            mail.outbox[0].body
        )
        token = invitation_url(invitation).rsplit("/invitations/", 1)[1]
        page = client.get(reverse("speakers:invitation", args=[token.strip("/")]))
        assert "you become a speaker only if it is accepted" in page.content.decode()

    def test_an_invitation_to_a_session_on_the_program_reads_as_before(
        self, client, conference, bea, django_capture_on_commit_callbacks
    ):
        invitation = make_invitation(bea, make_session(conference, title="In"))
        mail.outbox.clear()
        with django_capture_on_commit_callbacks(execute=True):
            send_invitation(invitation)
        assert "Accept to create your speaker account" in mail.outbox[0].body
        token = invitation_url(invitation).rsplit("/invitations/", 1)[1]
        page = client.get(reverse("speakers:invitation", args=[token.strip("/")]))
        assert "creates your speaker account" in page.content.decode()


@pytest.mark.django_db
class TestTheEmailsGoOutOnce:
    def test_the_approval_to_a_co_presenter(self, proposal, bea, invited):
        accept_invitation(invited)
        approve_proposal(proposal)
        mail.outbox.clear()
        sent = send_proposal_approved_email_task(proposal.pk, bea.pk)
        assert sent == f"Sent proposal approval for {proposal.pk}"
        assert [m.to for m in mail.outbox] == [["bea@example.com"]]
        again = send_proposal_approved_email_task(proposal.pk, bea.pk)
        assert "already sent" in again and len(mail.outbox) == 1
        # The proposer's own is a separate record.
        assert "Sent" in send_proposal_approved_email_task(proposal.pk)

    def test_no_approval_for_someone_who_is_not_speaking_on_it(
        self, conference, proposal, bea
    ):
        approve_proposal(proposal)
        mail.outbox.clear()
        for presenter in (bea, make_presenter(conference)):
            result = send_proposal_approved_email_task(proposal.pk, presenter.pk)
            assert result == (
                f"Presenter {presenter.pk} is not on proposal {proposal.pk}"
            )
        assert mail.outbox == []

    def test_the_note_after_agreeing(self, proposal, bea, invited):
        assert "is not accepted" in send_proposal_agreed_email_task(invited.pk)
        accept_invitation(invited)
        mail.outbox.clear()
        assert "Sent" in send_proposal_agreed_email_task(invited.pk)
        assert "already sent" in send_proposal_agreed_email_task(invited.pk)
        assert len(mail.outbox) == 1
