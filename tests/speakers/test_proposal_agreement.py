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

from portal.models import Conference
from speakers.checklists import apply_new_template_item
from speakers.constants import ChecklistScope, DueAnchor, ItemOwner, SessionStatus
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
    reject_proposal,
    send_invitation,
    submit_proposal,
)
from speakers.tasks import (
    send_proposal_agreed_email_task,
    send_proposal_approved_email_task,
    send_proposal_rejected_email_task,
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
        assert "Thank you for accepting the invitation" in note.body
        assert "The team has yet to decide on it." in note.body

    def test_the_page_says_so_and_opens_the_proposal(
        self, client, proposal, bea, invited
    ):
        token = invitation_url(invited).rsplit("/invitations/", 1)[1]
        response = client.post(
            reverse("speakers:invitation", args=[token.strip("/")]), follow=True
        )
        detail = reverse("speakers:proposal_detail", args=[proposal.pk])
        assert response.redirect_chain == [(detail, 302)]
        assert (
            "You are on the proposal “Pairing on tests”, and you are signed in."
            in response.content.decode()
        )
        assert link_of(proposal, bea).agreed_at is not None

    @pytest.mark.no_agreements
    def test_a_new_account_reaches_the_proposal_after_agreeing(
        self, client, proposal, bea, invited
    ):
        """The agreements page stops a new account first; it goes on to
        the proposal afterwards, not to Home."""
        token = invitation_url(invited).rsplit("/invitations/", 1)[1]
        response = client.post(
            reverse("speakers:invitation", args=[token.strip("/")]), follow=True
        )
        agree = reverse("portal_account:agreements")
        assert response.redirect_chain[-1][0] == agree
        response = client.post(
            agree, {"coc_agreement": "on", "tos_agreement": "on"}, follow=True
        )
        detail = reverse("speakers:proposal_detail", args=[proposal.pk])
        assert response.redirect_chain[-1][0] == detail
        assert response.status_code == 200

    def test_an_edition_planned_after_the_active_one_goes_home(
        self, client, conference, proposal, bea, invited
    ):
        """The proposal's page looks it up in the active edition, so a link
        to it would be a 404 right after the thanks. The invitation still
        opens when its edition comes after the active one."""
        Conference.objects.update(is_active=False)
        Conference.objects.create(
            year=conference.year - 1, name="Before", slug="before", is_active=True
        )
        token = invitation_url(invited).rsplit("/invitations/", 1)[1]
        response = client.post(reverse("speakers:invitation", args=[token.strip("/")]))
        assert response["Location"] == reverse("index")
        assert link_of(proposal, bea).agreed_at is not None

    def test_a_proposed_session_nobody_sent_goes_home(self, client, conference, bea):
        """A session an organizer marked as proposed has no proposal page."""
        session = make_session(conference, title="Marked by hand")
        session.status = SessionStatus.PROPOSED
        session.save()
        add_presenter(session, bea)
        invitation = make_invitation(bea, session)
        send_invitation(invitation)
        token = invitation_url(invitation).rsplit("/invitations/", 1)[1]
        response = client.post(reverse("speakers:invitation", args=[token.strip("/")]))
        assert response["Location"] == reverse("index")

    def test_a_general_acceptance_does_not_agree_to_a_proposal(self, proposal, bea):
        """Yes to the conference is not yes to someone's proposal."""
        accept_invitation(make_invitation(bea))
        link = link_of(proposal, bea)
        assert link.agreed_at is None and link.confirmed_at is None

    def test_agreeing_twice_keeps_the_first_moment(self, proposal, bea, invited):
        accept_invitation(invited)
        first = link_of(proposal, bea).agreed_at
        accept_invitation(make_invitation(bea, proposal.session))
        assert link_of(proposal, bea).agreed_at == first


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
class TestANoGoesToEveryoneWhoAgreed:
    def reject(self, proposal, capture):
        mail.outbox.clear()
        with capture(execute=True):
            reject_proposal(proposal)
        proposal.refresh_from_db()

    def test_an_agreed_co_presenter_is_told_too(
        self, proposal, invited, django_capture_on_commit_callbacks
    ):
        accept_invitation(invited)
        self.reject(proposal, django_capture_on_commit_callbacks)
        body = {m.to[0]: m.body for m in mail.outbox}
        assert sorted(body) == ["ada@example.com", "bea@example.com"]
        assert all("About your proposal" in m.subject for m in mail.outbox)
        # Each reads as theirs: the co-presenter's says whose it was.
        assert "Thank you for proposing Pairing on tests with Ada for" in (
            body["bea@example.com"]
        )
        assert "with Ada" not in body["ada@example.com"]
        assert "with Bea" not in body["ada@example.com"]

    def test_each_of_two_co_presenters_gets_their_own(
        self, conference, proposal, invited, django_capture_on_commit_callbacks
    ):
        accept_invitation(invited)
        cy = make_presenter(conference, display_name="Cy", email="cy@example.com")
        add_presenter(proposal.session, cy, agreed_at=timezone.now())
        self.reject(proposal, django_capture_on_commit_callbacks)
        assert sorted(m.to[0] for m in mail.outbox) == [
            "ada@example.com",
            "bea@example.com",
            "cy@example.com",
        ]
        greeted = {m.to[0]: m.body.split(",")[0].strip() for m in mail.outbox}
        assert greeted == {
            "ada@example.com": "Hi Ada",
            "bea@example.com": "Hi Bea",
            "cy@example.com": "Hi Cy",
        }

    def test_one_who_has_not_answered_is_not_told(
        self, proposal, invited, django_capture_on_commit_callbacks
    ):
        self.reject(proposal, django_capture_on_commit_callbacks)
        assert [m.to for m in mail.outbox] == [["ada@example.com"]]

    def test_one_who_withdrew_is_not_told(
        self, proposal, bea, invited, django_capture_on_commit_callbacks
    ):
        accept_invitation(invited)
        link = link_of(proposal, bea)
        link.withdrew_at = link.agreed_at
        link.save()
        self.reject(proposal, django_capture_on_commit_callbacks)
        assert [m.to for m in mail.outbox] == [["ada@example.com"]]

    def test_one_with_no_address_is_skipped(
        self, conference, proposal, django_capture_on_commit_callbacks
    ):
        nobody = make_presenter(conference, display_name="Cy", email="")
        add_presenter(proposal.session, nobody, agreed_at=timezone.now())
        self.reject(proposal, django_capture_on_commit_callbacks)
        assert [m.to for m in mail.outbox] == [["ada@example.com"]]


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

    def test_the_no_to_a_co_presenter(self, proposal, bea, invited):
        accept_invitation(invited)
        reject_proposal(proposal)
        mail.outbox.clear()
        sent = send_proposal_rejected_email_task(proposal.pk, bea.pk)
        assert sent == f"Sent proposal answer for {proposal.pk}"
        assert [m.to for m in mail.outbox] == [["bea@example.com"]]
        again = send_proposal_rejected_email_task(proposal.pk, bea.pk)
        assert "already sent" in again and len(mail.outbox) == 1
        # The proposer's own is a separate record.
        assert "Sent" in send_proposal_rejected_email_task(proposal.pk)

    def test_no_answer_for_someone_who_did_not_agree_to_it(
        self, conference, proposal, bea
    ):
        reject_proposal(proposal)
        mail.outbox.clear()
        for presenter in (bea, make_presenter(conference)):
            result = send_proposal_rejected_email_task(proposal.pk, presenter.pk)
            assert result == (
                f"Presenter {presenter.pk} is not on proposal {proposal.pk}"
            )
        assert mail.outbox == []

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
