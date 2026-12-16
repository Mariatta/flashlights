"""Any speaker on a proposal can withdraw from it.

One speaker comes off and the proposal stays with the others; when the
proposer leaves, it passes to the next person added; the last one to leave
withdraws it. The team is emailed with the speaker's note, an organizer can
withdraw the whole proposal, and any of its speakers can send it again.
"""

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.urls import reverse
from django.utils import timezone

from speakers.constants import (
    MAX_PENDING_PROPOSALS,
    ProposalDecision,
    QuestionAbout,
)
from speakers.emails import presenter_email_context
from speakers.models import (
    ActivityLog,
    Proposal,
    ProposalQuestion,
    SessionPresenter,
)
from speakers.seeds import seed_checklists
from speakers.services import (
    ProposalError,
    approve_proposal,
    reject_proposal,
    resubmit_proposal,
    submit_proposal,
    undo_withdrawal,
    withdraw_from_proposal,
    withdraw_from_session,
    withdraw_proposal,
    withdraw_proposal_for_everyone,
)
from speakers.tasks import (
    send_proposal_handed_over_email_task,
    send_proposal_presenter_withdrew_notice_task,
    send_proposal_resubmitted_email_task,
    send_proposal_withdrawal_confirmation_email_task,
    send_proposal_withdrawn_by_team_email_task,
)

from .factories import add_presenter, make_presenter, make_session, make_settings

MINE = reverse("speakers:my_proposals")


def url(name, proposal):
    return reverse(f"speakers:proposal_{name}", args=[proposal.pk])


def link_of(proposal, presenter):
    return proposal.session.session_presenters.get(presenter=presenter)


def leave_off(proposal, presenter):
    """Mark a link the way sending a proposal again once did for everyone
    but the sender: off it, without having withdrawn."""
    proposal.session.session_presenters.filter(presenter=presenter).update(
        withdrew_at=timezone.now(), left_off_on_resend=True
    )


def person(conference, name):
    user = User.objects.create_user(
        username=name.lower(), email=f"{name.lower()}@example.com"
    )
    return make_presenter(
        conference, display_name=name, user=user, email=f"{name.lower()}@example.com"
    )


@pytest.fixture
def enabled(conference):
    settings_row = make_settings(
        conference, proposals_open=True, organizers_email="team@example.com"
    )
    seed_checklists(conference)
    return settings_row


@pytest.fixture
def ada(conference, enabled):
    """The proposer."""
    return person(conference, "Ada")


@pytest.fixture
def bea(conference, enabled):
    """A co-presenter who accepted."""
    return person(conference, "Bea")


@pytest.fixture
def proposal(conference, ada, bea):
    session = make_session(conference, title="Pairing on tests")
    add_presenter(session, ada)
    add_presenter(session, bea, agreed_at=timezone.now())
    return submit_proposal(ada, session)


@pytest.fixture
def organizer(db, grant_organizer):
    return grant_organizer(
        User.objects.create_user(username="organizer", email="org@example.com")
    )


@pytest.fixture
def run(django_capture_on_commit_callbacks):
    """Call a service and run what it queued."""

    def _run(service, *args, **kwargs):
        mail.outbox.clear()
        with django_capture_on_commit_callbacks(execute=True):
            return service(*args, **kwargs)

    return _run


@pytest.mark.django_db
class TestACoPresenterWithdraws:
    def test_only_they_come_off(self, proposal, ada, bea, run):
        entry = run(withdraw_from_proposal, proposal, bea, message="Too busy.")
        proposal.refresh_from_db()
        assert proposal.decision == ProposalDecision.PENDING
        assert proposal.presenter == ada
        link = link_of(proposal, bea)
        assert link.withdrew_at is not None
        assert link.withdrawal_message == "Too busy."
        assert entry.action == "proposal.presenter_withdrew"
        assert entry.data["withdrawn"] is False
        assert entry.data["new_proposer_id"] is None
        assert entry.data["remaining_presenter_ids"] == [ada.pk]

    def test_the_proposal_closes_to_them(self, client, proposal, bea):
        withdraw_from_proposal(proposal, bea)
        client.force_login(bea.user)
        assert not Proposal.objects.presented_by(bea.user).exists()
        response = client.get(url("detail", proposal), follow=True)
        assert "You are no longer presenting" in response.content.decode()

    def test_the_team_is_emailed_with_the_note(self, proposal, bea, run):
        run(withdraw_from_proposal, proposal, bea, message="Withdraw it all, please.")
        note = next(m for m in mail.outbox if m.to == ["team@example.com"])
        assert "A speaker withdrew from a proposal: Pairing on tests" in note.subject
        assert "Withdraw it all, please." in note.body
        assert "still waiting for an answer, with Ada on it" in note.body
        assert proposal.session.get_absolute_url() in note.body

    def test_their_emails_say_they_withdrew_while_it_waits(self, proposal, bea):
        withdraw_from_proposal(proposal, bea)
        assert proposal.is_pending
        (line,) = presenter_email_context(bea)["sessions"]
        assert line["state"] == "you withdrew"

    def test_approval_leaves_them_out(self, proposal, bea):
        withdraw_from_proposal(proposal, bea)
        approve_proposal(proposal)
        assert link_of(proposal, bea).confirmed_at is None

    def test_twice_is_refused(self, proposal, bea):
        withdraw_from_proposal(proposal, bea)
        with pytest.raises(ProposalError, match="not on this proposal"):
            withdraw_from_proposal(proposal, bea)

    def test_someone_who_never_accepted_is_refused(self, conference, proposal):
        cy = person(conference, "Cy")
        add_presenter(proposal.session, cy)
        with pytest.raises(ProposalError, match="not on this proposal"):
            withdraw_from_proposal(proposal, cy)

    def test_someone_not_on_it_at_all_is_refused(self, conference, proposal):
        with pytest.raises(ProposalError, match="not on this proposal"):
            withdraw_from_proposal(proposal, person(conference, "Cy"))

    def test_an_answered_proposal_is_refused(self, proposal, bea):
        reject_proposal(proposal)
        with pytest.raises(ProposalError, match="already been answered"):
            withdraw_from_proposal(proposal, bea)

    def test_a_withdrawn_proposal_is_refused_in_those_words(self, proposal, bea):
        withdraw_proposal(proposal)
        with pytest.raises(ProposalError, match="already withdrawn"):
            withdraw_from_proposal(proposal, bea)


@pytest.mark.django_db
class TestTheProposerWithdraws:
    def test_it_passes_to_the_co_presenter(self, proposal, ada, bea, run):
        entry = run(withdraw_from_proposal, proposal, ada, message="Bea has it.")
        proposal.refresh_from_db()
        assert proposal.decision == ProposalDecision.PENDING
        assert proposal.presenter == bea
        assert entry.data["new_proposer_id"] == bea.pk
        link = link_of(proposal, ada)
        assert link.withdrew_at is not None
        # She said yes to it by proposing it, which putting her back reads.
        assert link.agreed_at is not None
        assert not Proposal.objects.presented_by(ada.user).exists()
        assert "it is now Bea's" in mail.outbox[0].body

    def test_the_next_one_added_takes_it(self, conference, proposal, ada, bea):
        cy = person(conference, "Cy")
        add_presenter(proposal.session, cy, agreed_at=timezone.now())
        withdraw_from_proposal(proposal, ada)
        proposal.refresh_from_db()
        assert proposal.presenter == bea
        withdraw_from_proposal(proposal, bea)
        proposal.refresh_from_db()
        assert proposal.presenter == cy
        assert proposal.decision == ProposalDecision.PENDING

    def test_reordering_the_presenters_does_not_change_who_is_next(
        self, conference, proposal, ada, bea
    ):
        cy = person(conference, "Cy")
        add_presenter(proposal.session, cy, agreed_at=timezone.now())
        SessionPresenter.objects.filter(pk=link_of(proposal, cy).pk).update(order=0)
        SessionPresenter.objects.filter(pk=link_of(proposal, bea).pk).update(order=5)
        withdraw_from_proposal(proposal, ada)
        proposal.refresh_from_db()
        assert proposal.presenter == bea

    def test_someone_without_an_account_is_skipped(self, conference, ada):
        session = make_session(conference, title="Three of us")
        add_presenter(session, ada)
        nameless = make_presenter(conference, display_name="No account")
        add_presenter(session, nameless, agreed_at=timezone.now())
        cy = person(conference, "Cy")
        add_presenter(session, cy, agreed_at=timezone.now())
        proposal = submit_proposal(ada, session)
        withdraw_from_proposal(proposal, ada)
        proposal.refresh_from_db()
        assert proposal.presenter == cy

    def test_those_without_an_account_are_told_it_was_withdrawn(
        self, conference, ada, enabled, run
    ):
        session = make_session(conference, title="Two of us")
        add_presenter(session, ada)
        eve = make_presenter(conference, display_name="Eve", email="eve@example.com")
        add_presenter(session, eve, agreed_at=timezone.now())
        proposal = submit_proposal(ada, session)
        mail.outbox.clear()
        run(withdraw_from_proposal, proposal, ada)
        proposal.refresh_from_db()
        assert proposal.is_withdrawn
        (note,) = [m for m in mail.outbox if m.to == ["eve@example.com"]]
        assert "Ada has withdrawn the proposal" in note.body
        assert "organizing team has withdrawn" not in note.body
        assert "My proposals" not in note.body
        # Whoever withdrew it is gone: it is not put down to the team.
        mail.outbox.clear()
        assert send_proposal_withdrawn_by_team_email_task(proposal.pk, eve.pk, 0) == (
            f"Whoever withdrew proposal {proposal.pk} is gone"
        )
        assert mail.outbox == []

    def test_with_only_people_without_an_account_it_is_withdrawn(self, conference, ada):
        session = make_session(conference, title="Two of us")
        add_presenter(session, ada)
        add_presenter(
            session,
            make_presenter(conference, display_name="No account"),
            agreed_at=timezone.now(),
        )
        proposal = submit_proposal(ada, session)
        entry = withdraw_from_proposal(proposal, ada)
        proposal.refresh_from_db()
        assert proposal.decision == ProposalDecision.WITHDRAWN
        assert proposal.presenter == ada
        assert entry.data["withdrawn"] is True

    def test_the_new_proposer_is_asked_for_the_answers_about_them(
        self, conference, proposal, ada, bea, run
    ):
        """Only when the edition asks its speakers something."""
        run(withdraw_from_proposal, proposal, ada)
        (note,) = [m for m in mail.outbox if "now yours" in m.subject]
        assert "questions about you" not in note.body
        ProposalQuestion.objects.create(
            conference=conference,
            about=QuestionAbout.SPEAKER,
            label="Have you spoken before?",
        )
        cy = person(conference, "Cy")
        add_presenter(proposal.session, cy, agreed_at=timezone.now())
        mail.outbox.clear()
        run(withdraw_from_proposal, proposal, bea)
        (note,) = [m for m in mail.outbox if "now yours" in m.subject]
        assert note.to == ["cy@example.com"]
        assert "your answers to its questions about you" in note.body
        assert reverse("speakers:my_profile") in note.body

    def test_the_new_proposer_may_go_over_the_cap(self, conference, proposal, ada, bea):
        """The cap guards sending, not inheriting. Co-presenting this one
        already takes one of her places."""
        for n in range(MAX_PENDING_PROPOSALS - 1):
            submit_proposal(bea, make_session(conference, title=f"Hers {n}"))
        withdraw_from_proposal(proposal, ada)
        proposal.refresh_from_db()
        assert proposal.presenter == bea

    def test_approval_then_confirms_the_new_proposer_only(self, proposal, ada, bea):
        withdraw_from_proposal(proposal, ada)
        proposal.refresh_from_db()
        approve_proposal(proposal)
        assert link_of(proposal, bea).confirmed_at is not None
        assert link_of(proposal, ada).confirmed_at is None

    def test_an_approval_that_loaded_it_before_sees_the_new_proposer(
        self, proposal, ada, bea
    ):
        stale = Proposal.objects.get(pk=proposal.pk)
        withdraw_from_proposal(proposal, ada)
        approve_proposal(stale)
        assert link_of(proposal, bea).confirmed_at is not None
        assert link_of(proposal, ada).confirmed_at is None

    def test_an_approval_that_loaded_it_before_it_was_withdrawn_is_refused(
        self, conference, ada
    ):
        session = make_session(conference, title="Solo")
        add_presenter(session, ada)
        proposal = submit_proposal(ada, session)
        stale = Proposal.objects.get(pk=proposal.pk)
        withdraw_from_proposal(proposal, ada)
        with pytest.raises(ProposalError, match="cannot be approved"):
            approve_proposal(stale)

    def test_a_proposer_taken_off_the_session_is_not_put_back_on_it(
        self, proposal, ada, bea
    ):
        """An organizer removed Ada from the session and left her the
        proposal: coming off it makes no link, and the entry records it."""
        link_of(proposal, ada).delete()
        entry = withdraw_from_proposal(proposal, ada, message="Over to Bea.")
        proposal.refresh_from_db()
        assert proposal.presenter == bea
        assert not proposal.session.session_presenters.filter(presenter=ada).exists()
        assert entry.data["presenter_id"] == ada.pk
        assert entry.message == "Over to Bea."

    def test_the_last_one_taken_off_the_session_still_withdraws_it(
        self, proposal, ada, bea
    ):
        withdraw_from_proposal(proposal, bea)
        link_of(proposal, ada).delete()
        withdraw_from_proposal(proposal, ada, message="Not this year.")
        proposal.refresh_from_db()
        assert proposal.is_withdrawn
        assert proposal.withdrawal_note == "Not this year."
        assert not proposal.session.session_presenters.filter(presenter=ada).exists()

    def test_alone_on_it_withdraws_the_proposal(self, conference, ada, run):
        session = make_session(conference, title="Solo")
        add_presenter(session, ada)
        proposal = submit_proposal(ada, session)
        entry = run(withdraw_from_proposal, proposal, ada, message="Not this year.")
        proposal.refresh_from_db()
        assert proposal.decision == ProposalDecision.WITHDRAWN
        assert entry.data["withdrawn"] is True
        # Still hers, to edit and send again.
        assert link_of(proposal, ada).withdrew_at is None
        assert Proposal.objects.presented_by(ada.user).exists()
        assert (
            "The proposal is withdrawn: nobody else could hold it."
            in mail.outbox[0].body
        )
        assert "Not this year." in mail.outbox[0].body

    def test_an_unanswered_invitee_does_not_keep_it_alive(
        self, conference, proposal, ada, bea
    ):
        add_presenter(proposal.session, person(conference, "Cy"))
        withdraw_from_proposal(proposal, bea)
        withdraw_from_proposal(proposal, ada)
        proposal.refresh_from_db()
        assert proposal.decision == ProposalDecision.WITHDRAWN


@pytest.mark.django_db
class TestTheNotice:
    def test_nothing_is_sent_when_the_entry_is_gone(self, proposal, bea):
        entry = withdraw_from_proposal(proposal, bea)
        entry_pk = entry.pk
        entry.delete()
        result = send_proposal_presenter_withdrew_notice_task(
            proposal.pk, bea.pk, entry_pk
        )
        assert result == f"Nothing to send for proposal {proposal.pk}"

    def test_nobody_to_tell_sends_nothing(self, proposal, bea, enabled):
        enabled.organizers_email = ""
        enabled.save()
        entry = withdraw_from_proposal(proposal, bea)
        mail.outbox.clear()
        result = send_proposal_presenter_withdrew_notice_task(
            proposal.pk, bea.pk, entry.pk
        )
        assert result == "Sent proposal withdrawal notice to 0 recipient(s)"
        assert mail.outbox == []

    def test_a_note_cannot_close_its_block(self, proposal, bea, run):
        run(withdraw_from_proposal, proposal, bea, message="```\n# Heading")
        assert "'''\n# Heading" in mail.outbox[0].body


@pytest.mark.django_db
class TestWhatTheSpeakersAreTold:
    def test_the_one_who_leaves_gets_a_confirmation(self, proposal, bea, run):
        run(withdraw_from_proposal, proposal, bea)
        note = next(m for m in mail.outbox if m.to == ["bea@example.com"])
        assert "You have withdrawn from Pairing on tests" in note.subject
        assert "The proposal stays with Ada." in note.body
        # Nobody inherited anything.
        assert not [m for m in mail.outbox if "now yours" in m.subject]

    def test_what_the_last_one_wrote_is_shown_to_organizers(
        self, client, conference, proposal, ada, bea, organizer, run
    ):
        """On the queue's withdrawn list and on the proposal's page. Sent
        again by someone else, it is the note of a speaker who withdrew."""
        withdraw_from_proposal(proposal, bea)
        run(withdraw_from_proposal, proposal, ada, message="Not this year.")
        client.force_login(organizer)
        queue = client.get(reverse("speakers:proposal_queue")).content.decode()
        assert "withdrawal-note" in queue and "Not this year." in queue
        page = client.get(proposal.session.get_absolute_url()).content.decode()
        assert "Ada wrote:" in page and "Not this year." in page
        # Not a speaker who came off a proposal that is still waiting.
        assert link_of(proposal, ada).withdrew_at is None
        withdrawn_at = Proposal.objects.get(pk=proposal.pk).decided_at
        mail.outbox.clear()
        run(resubmit_proposal, proposal, presenter=bea)
        link = link_of(proposal, ada)
        assert link.withdrew_at == withdrawn_at
        assert link.withdrawal_message == "Not this year."
        assert link.left_off_on_resend is False
        assert not [m for m in mail.outbox if "Proposal resubmitted" in m.subject]
        entry = ActivityLog.objects.get(action="proposal.resubmitted")
        assert entry.data["put_back_presenter_ids"] == []
        assert entry.data["previous_presenter_id"] == ada.pk
        assert Proposal.objects.get(pk=proposal.pk).withdrawal_note == ""
        page = client.get(proposal.session.get_absolute_url()).content.decode()
        assert "Ada withdrew from this proposal" in page
        assert "Not this year." in page
        assert "Ada did not withdraw." not in page
        queue = client.get(reverse("speakers:proposal_queue")).content.decode()
        assert "Speaker withdrew" in queue
        assert "Left off when sent again" not in queue

    def test_the_last_one_is_told_it_is_withdrawn_and_kept(self, conference, ada, run):
        session = make_session(conference, title="Solo")
        add_presenter(session, ada)
        proposal = submit_proposal(ada, session)
        run(withdraw_from_proposal, proposal, ada)
        note = next(m for m in mail.outbox if m.to == ["ada@example.com"])
        assert "The proposal is withdrawn. It is kept under My proposals" in note.body

    def test_the_new_proposer_is_told_it_is_theirs(self, proposal, ada, run):
        run(withdraw_from_proposal, proposal, ada)
        note = next(m for m in mail.outbox if m.to == ["bea@example.com"])
        assert "The proposal is now yours: Pairing on tests" in note.subject
        assert "Ada has withdrawn from the proposal" in note.body

    def test_each_is_sent_once(self, proposal, ada, bea):
        entry = withdraw_from_proposal(proposal, ada)
        mail.outbox.clear()
        for _ in range(2):
            send_proposal_withdrawal_confirmation_email_task(
                proposal.pk, ada.pk, entry.pk
            )
            send_proposal_handed_over_email_task(proposal.pk, bea.pk, entry.pk)
        assert sorted(m.to[0] for m in mail.outbox) == [
            "ada@example.com",
            "bea@example.com",
        ]

    def test_the_hand_over_is_not_sent_when_the_one_who_left_is_gone(
        self, proposal, ada, bea
    ):
        entry = withdraw_from_proposal(proposal, ada)
        ada.delete()
        mail.outbox.clear()
        result = send_proposal_handed_over_email_task(proposal.pk, bea.pk, entry.pk)
        assert result == f"Nothing to send for proposal {proposal.pk}"
        assert mail.outbox == []

    def test_nothing_is_sent_when_the_entry_is_gone(self, proposal, ada, bea):
        entry = withdraw_from_proposal(proposal, ada)
        entry_pk = entry.pk
        entry.delete()
        mail.outbox.clear()
        nothing = f"Nothing to send for proposal {proposal.pk}"
        assert (
            send_proposal_withdrawal_confirmation_email_task(
                proposal.pk, ada.pk, entry_pk
            )
            == nothing
        )
        assert (
            send_proposal_handed_over_email_task(proposal.pk, bea.pk, entry_pk)
            == nothing
        )
        assert mail.outbox == []


@pytest.mark.django_db
class TestThePage:
    def test_a_co_presenter_is_told_only_they_come_off(self, client, proposal, bea):
        client.force_login(bea.user)
        content = client.get(url("withdraw", proposal)).content.decode()
        assert "Only you come off it. The proposal stays with Ada." in content
        assert "becomes its proposer" not in content
        assert "If you want the whole proposal withdrawn" in content

    def test_the_proposer_is_told_who_takes_it(self, client, proposal, ada):
        client.force_login(ada.user)
        content = client.get(url("withdraw", proposal)).content.decode()
        assert "The proposal stays with Bea." in content
        assert "Bea becomes its proposer." in content

    def test_the_last_one_is_told_it_is_withdrawn(self, client, conference, ada):
        proposal = submit_proposal(ada, make_session(conference, title="Solo"))
        client.force_login(ada.user)
        content = client.get(url("withdraw", proposal)).content.decode()
        assert "The proposal is withdrawn. It is kept under My proposals" in content
        assert "Only you come off it" not in content

    def test_an_answered_one_goes_back_to_the_proposal(self, client, proposal, bea):
        reject_proposal(proposal)
        client.force_login(bea.user)
        response = client.get(url("withdraw", proposal), follow=True)
        assert response.redirect_chain == [(url("detail", proposal), 302)]
        assert "already been answered" in response.content.decode()

    def test_a_withdrawn_one_says_so(self, client, proposal, bea):
        withdraw_proposal(proposal)
        client.force_login(bea.user)
        response = client.get(url("withdraw", proposal), follow=True)
        assert "That proposal is already withdrawn." in response.content.decode()

    def test_posting_takes_them_off_and_tells_the_team(self, client, proposal, bea):
        client.force_login(bea.user)
        mail.outbox.clear()
        response = client.post(
            url("withdraw", proposal), {"message": "Sorry."}, follow=True
        )
        content = response.content.decode()
        assert (
            "You have withdrawn from “Pairing on tests”. It stays with Ada" in content
        )
        assert link_of(proposal, bea).withdrawal_message == "Sorry."
        assert sorted(m.to[0] for m in mail.outbox) == [
            "bea@example.com",
            "team@example.com",
        ]

    def test_the_last_one_posting_withdraws_it(self, client, conference, ada):
        proposal = submit_proposal(ada, make_session(conference, title="Solo"))
        client.force_login(ada.user)
        response = client.post(url("withdraw", proposal), follow=True)
        assert "“Solo” has been withdrawn. It is still here" in (
            response.content.decode()
        )
        proposal.refresh_from_db()
        assert proposal.is_withdrawn

    def test_a_note_that_is_too_long_is_shown_again(self, client, proposal, bea):
        client.force_login(bea.user)
        response = client.post(url("withdraw", proposal), {"message": "x" * 2001})
        assert response.status_code == 200
        assert link_of(proposal, bea).withdrew_at is None

    def test_one_answered_while_the_form_was_posted_is_refused(
        self, client, proposal, bea, monkeypatch
    ):
        """Answered between the page's check and the lock."""

        def answered_meanwhile(*args, **kwargs):
            raise ProposalError("That proposal has already been answered.")

        monkeypatch.setattr("speakers.views.withdraw_from_proposal", answered_meanwhile)
        client.force_login(bea.user)
        response = client.post(url("withdraw", proposal), follow=True)
        assert response.redirect_chain == [(reverse("speakers:my_proposals"), 302)]
        assert "already been answered" in response.content.decode()

    def test_a_long_message_on_a_withdrawn_one_does_not_show_the_page(
        self, client, proposal, bea
    ):
        """The page describes a withdrawal that can no longer happen."""
        withdraw_proposal(proposal)
        client.force_login(bea.user)
        response = client.post(
            url("withdraw", proposal), {"message": "x" * 2001}, follow=True
        )
        assert response.redirect_chain == [(url("detail", proposal), 302)]
        assert "That proposal is already withdrawn." in response.content.decode()

    def test_an_answered_one_posted_is_refused(self, client, proposal, bea):
        reject_proposal(proposal)
        client.force_login(bea.user)
        response = client.post(url("withdraw", proposal), follow=True)
        assert "already been answered" in response.content.decode()

    def test_a_stranger_gets_404(self, client, conference, proposal):
        client.force_login(person(conference, "Cy").user)
        assert client.get(url("withdraw", proposal)).status_code == 404
        assert client.post(url("withdraw", proposal)).status_code == 404


@pytest.mark.django_db
class TestOrganizers:
    def test_the_queue_shows_who_withdrew_and_their_note(
        self, client, proposal, bea, organizer
    ):
        withdraw_from_proposal(proposal, bea, message="Please withdraw all of it.")
        client.force_login(organizer)
        content = client.get(reverse("speakers:proposal_queue")).content.decode()
        assert "Speaker withdrew" in content
        assert "Please withdraw all of it." in content

    def test_the_proposal_page_shows_it_and_offers_to_withdraw(
        self, client, proposal, bea, organizer
    ):
        withdraw_from_proposal(proposal, bea, message="Please withdraw all of it.")
        client.force_login(organizer)
        content = client.get(proposal.session.get_absolute_url()).content.decode()
        assert "Bea withdrew from this proposal" in content
        assert "Please withdraw all of it." in content
        assert "you can do that below" in content
        assert "Put back on proposal" in content
        assert "Cancel this session" not in content
        assert (
            reverse("speakers:proposal_withdraw_for_everyone", args=[proposal.pk])
            in content
        )

    def test_putting_them_back_says_proposal(self, client, proposal, bea, organizer):
        withdraw_from_proposal(proposal, bea)
        client.force_login(organizer)
        session = proposal.session
        response = client.post(
            reverse(
                "speakers:session_undo_withdrawal",
                args=[session.slug, link_of(proposal, bea).pk],
            ),
            follow=True,
        )
        assert "Bea is back on the proposal." in response.content.decode()
        assert Proposal.objects.presented_by(bea.user).exists()

    def test_a_withdrawn_proposal_does_not_offer_to_withdraw_it(
        self, client, proposal, bea, organizer
    ):
        withdraw_from_proposal(proposal, bea)
        withdraw_proposal_for_everyone(proposal)
        client.force_login(organizer)
        content = client.get(proposal.session.get_absolute_url()).content.decode()
        assert "Bea withdrew from this proposal" in content
        assert "you can do that below" not in content

    def test_withdrawing_it_tells_everyone_still_on_it(
        self, client, conference, proposal, ada, bea, organizer
    ):
        cy = person(conference, "Cy")
        add_presenter(proposal.session, cy, agreed_at=timezone.now())
        withdraw_from_proposal(proposal, bea)
        client.force_login(organizer)
        mail.outbox.clear()
        response = client.post(
            reverse("speakers:proposal_withdraw_for_everyone", args=[proposal.pk]),
            follow=True,
        )
        assert "has been withdrawn. Told by email: Ada and Cy." in (
            response.content.decode()
        )
        proposal.refresh_from_db()
        assert proposal.is_withdrawn
        assert sorted(m.to[0] for m in mail.outbox) == [
            "ada@example.com",
            "cy@example.com",
        ]
        assert "The organizing team has withdrawn the proposal" in mail.outbox[0].body
        entry = ActivityLog.objects.filter(action="proposal.withdrawn").get()
        assert entry.data["by_the_team"] is True

    def test_the_queue_says_which_ones_the_team_withdrew(
        self, client, conference, proposal, ada, organizer
    ):
        solo = make_session(conference, title="Solo")
        add_presenter(solo, ada)
        withdraw_from_proposal(submit_proposal(ada, solo), ada)
        client.force_login(organizer)
        queue = client.get(reverse("speakers:proposal_queue")).content.decode()
        assert "Withdrawn proposals are listed last." in queue
        assert "Withdrawn by the team" not in queue
        withdraw_proposal_for_everyone(proposal)
        queue = client.get(reverse("speakers:proposal_queue")).content.decode()
        assert queue.count("Withdrawn by the team") == 1
        resubmit_proposal(proposal)
        queue = client.get(reverse("speakers:proposal_queue")).content.decode()
        assert "Withdrawn by the team" not in queue

    def test_it_asks_first_and_says_who_is_emailed(self, client, proposal, organizer):
        client.force_login(organizer)
        page = reverse("speakers:proposal_withdraw_for_everyone", args=[proposal.pk])
        content = client.get(page).content.decode()
        assert "Withdraw this proposal?" in content
        assert "Everyone still on it is emailed now: Ada and Bea." in content
        proposal.refresh_from_db()
        assert proposal.is_pending

    def test_the_page_leaves_out_someone_with_no_address(
        self, client, conference, proposal, organizer
    ):
        nameless = make_presenter(conference, display_name="Eve", email="")
        add_presenter(proposal.session, nameless, agreed_at=timezone.now())
        client.force_login(organizer)
        page = reverse("speakers:proposal_withdraw_for_everyone", args=[proposal.pk])
        assert "emailed now: Ada and Bea." in client.get(page).content.decode()

    def test_with_no_address_on_it_nobody_is_said_to_be_told(
        self, client, conference, organizer, enabled
    ):
        session = make_session(conference, title="Nobody to write to")
        eve = make_presenter(conference, display_name="Eve", email="")
        add_presenter(session, eve)
        proposal = Proposal.objects.create(
            conference=conference, session=session, presenter=eve
        )
        client.force_login(organizer)
        page = reverse("speakers:proposal_withdraw_for_everyone", args=[proposal.pk])
        content = client.get(page).content.decode()
        assert "emailed now" not in content
        assert "Nobody on it has an email address, so nobody is emailed." in content
        mail.outbox.clear()
        content = client.post(page, follow=True).content.decode()
        assert "so nobody was told" in content
        assert "Told by email" not in content
        assert mail.outbox == []
        proposal.refresh_from_db()
        assert proposal.is_withdrawn

    def test_the_page_of_an_answered_one_goes_back(self, client, proposal, organizer):
        reject_proposal(proposal)
        client.force_login(organizer)
        page = reverse("speakers:proposal_withdraw_for_everyone", args=[proposal.pk])
        response = client.get(page, follow=True)
        assert response.redirect_chain == [(proposal.session.get_absolute_url(), 302)]
        assert "already been answered" in response.content.decode()

    def test_a_withdrawn_one_says_so_on_both(self, client, proposal, organizer):
        withdraw_proposal(proposal)
        client.force_login(organizer)
        page = reverse("speakers:proposal_withdraw_for_everyone", args=[proposal.pk])
        for response in (client.get(page, follow=True), client.post(page, follow=True)):
            assert "That proposal is already withdrawn." in response.content.decode()

    def test_an_answered_one_is_refused(self, client, proposal, organizer):
        reject_proposal(proposal)
        client.force_login(organizer)
        response = client.post(
            reverse("speakers:proposal_withdraw_for_everyone", args=[proposal.pk]),
            follow=True,
        )
        assert "already been answered" in response.content.decode()

    def test_it_is_for_whoever_runs_the_program(self, client, proposal, ada):
        client.force_login(ada.user)
        response = client.post(
            reverse("speakers:proposal_withdraw_for_everyone", args=[proposal.pk])
        )
        assert response.status_code == 403
        proposal.refresh_from_db()
        assert proposal.is_pending

    def test_the_email_is_sent_once(self, proposal, ada):
        withdraw_proposal_for_everyone(proposal)
        mail.outbox.clear()
        send_proposal_withdrawn_by_team_email_task(proposal.pk, ada.pk)
        result = send_proposal_withdrawn_by_team_email_task(proposal.pk, ada.pk)
        assert len(mail.outbox) == 1
        assert "already sent" in result

    def test_the_email_is_not_sent_once_it_is_back(self, proposal, ada):
        withdraw_proposal_for_everyone(proposal)
        resubmit_proposal(proposal)
        mail.outbox.clear()
        result = send_proposal_withdrawn_by_team_email_task(proposal.pk, ada.pk)
        assert result == f"Proposal {proposal.pk} is not withdrawn"
        assert mail.outbox == []

    def test_someone_without_an_account_is_not_sent_to_my_proposals(
        self, client, conference, proposal, organizer
    ):
        eve = make_presenter(conference, display_name="Eve", email="eve@example.com")
        add_presenter(proposal.session, eve, agreed_at=timezone.now())
        client.force_login(organizer)
        mail.outbox.clear()
        response = client.post(
            reverse("speakers:proposal_withdraw_for_everyone", args=[proposal.pk]),
            follow=True,
        )
        assert "Told by email: Ada, Bea and Eve." in response.content.decode()
        by_address = {m.to[0]: m.body for m in mail.outbox}
        assert "My proposals" in by_address["ada@example.com"]
        assert "My proposals" not in by_address["eve@example.com"]
        assert "The organizing team has withdrawn" in by_address["eve@example.com"]
        assert (
            "It is kept. If you still want to present it, just reply"
            in by_address["eve@example.com"]
        )

    def test_the_log_says_when_there_is_nobody_to_email(self, proposal, ada, bea):
        withdraw_proposal_for_everyone(proposal)
        mail.outbox.clear()
        nobody = f"Nobody to email about withdrawn proposal {proposal.pk}"
        bea.email = ""
        bea.save()
        assert send_proposal_withdrawn_by_team_email_task(proposal.pk, bea.pk) == nobody
        assert send_proposal_withdrawn_by_team_email_task(proposal.pk, 0) == nobody
        assert mail.outbox == []


@pytest.mark.django_db
class TestSendingAgain:
    def test_someone_who_came_off_it_can_send_it(self, client, proposal, ada, bea):
        withdraw_from_proposal(proposal, bea)
        withdraw_from_proposal(proposal, ada)
        client.force_login(bea.user)
        assert url("resubmit", proposal) in client.get(MINE).content.decode()
        response = client.post(url("resubmit", proposal), follow=True)
        assert "has been resubmitted." in response.content.decode()
        proposal.refresh_from_db()
        assert proposal.is_pending
        assert proposal.presenter == bea
        assert link_of(proposal, bea).withdrew_at is None
        # Only the sender is on it; the other is flagged, to be put back.
        ada_link = link_of(proposal, ada)
        assert ada_link.withdrew_at is not None and ada_link.agreed_at is not None
        assert not Proposal.objects.presented_by(ada.user).exists()

    def test_a_withdrawn_proposal_is_not_open_to_them_while_it_waits(
        self, proposal, bea
    ):
        """Coming off a proposal that is still waiting closes it; it opens
        again only when the whole proposal was withdrawn."""
        withdraw_from_proposal(proposal, bea)
        assert not Proposal.objects.presented_by(bea.user).exists()
        withdraw_proposal(proposal)
        assert Proposal.objects.presented_by(bea.user).exists()

    def test_the_proposer_sends_it_and_the_others_stay_on(self, proposal, ada, bea):
        withdraw_proposal_for_everyone(proposal)
        resubmit_proposal(proposal, presenter=ada)
        proposal.refresh_from_db()
        assert proposal.presenter == ada
        assert link_of(proposal, bea).withdrew_at is None

    def test_someone_who_never_accepted_is_left_as_they_are(
        self, conference, proposal, ada
    ):
        cy = person(conference, "Cy")
        add_presenter(proposal.session, cy)
        withdraw_proposal_for_everyone(proposal)
        resubmit_proposal(proposal, presenter=ada)
        link = link_of(proposal, cy)
        assert link.withdrew_at is None and link.agreed_at is None

    def test_the_cap_counts_the_sender(self, client, conference, proposal, ada, bea):
        withdraw_proposal_for_everyone(proposal)
        for n in range(MAX_PENDING_PROPOSALS):
            submit_proposal(bea, make_session(conference, title=f"Hers {n}"))
        client.force_login(bea.user)
        response = client.post(url("resubmit", proposal), follow=True)
        assert "Withdraw one to send this again." in response.content.decode()
        proposal.refresh_from_db()
        assert proposal.is_withdrawn and proposal.presenter == ada

    def test_someone_who_accepted_after_it_was_withdrawn_cannot_send_it(
        self, client, conference, proposal, ada
    ):
        """They read it; they do not take it from the people who wrote it."""
        withdraw_proposal_for_everyone(proposal)
        cy = person(conference, "Cy")
        add_presenter(proposal.session, cy, agreed_at=timezone.now())
        client.force_login(cy.user)
        for page in (MINE, url("detail", proposal)):
            content = client.get(page).content.decode()
            assert "Withdrawn, and kept here." in content
            assert url("resubmit", proposal) not in content
            assert "send it again" not in content
        response = client.post(url("resubmit", proposal), follow=True)
        assert "not yours to send again" in response.content.decode()
        proposal.refresh_from_db()
        assert proposal.is_withdrawn and proposal.presenter == ada

    def test_a_late_joiner_stays_on_it_and_is_not_flagged(
        self, conference, proposal, ada
    ):
        """Sent again by Ada, Cy is on it as a co-presenter, not flagged
        as someone who came off it, which would let them send it later."""
        withdraw_proposal_for_everyone(proposal)
        cy = person(conference, "Cy")
        add_presenter(proposal.session, cy, agreed_at=timezone.now())
        resubmit_proposal(proposal, presenter=ada)
        assert link_of(proposal, cy).withdrew_at is None
        assert Proposal.objects.presented_by(cy.user).filter(pk=proposal.pk).exists()

    def test_someone_confirmed_before_agreeing_existed_can_send_it(
        self, conference, proposal, ada
    ):
        """An acceptance from before a yes to a proposal was an agreement
        left ``confirmed_at`` and no ``agreed_at``."""
        cy = person(conference, "Cy")
        add_presenter(proposal.session, cy, confirmed=True)
        withdraw_proposal_for_everyone(proposal)
        resubmit_proposal(proposal, presenter=cy)
        proposal.refresh_from_db()
        assert proposal.presenter == cy
        assert link_of(proposal, ada).withdrew_at is None

    def test_a_proposer_taken_off_the_session_gets_no_link_when_another_sends_it(
        self, proposal, ada, bea
    ):
        link_of(proposal, ada).delete()
        withdraw_proposal_for_everyone(proposal)
        resubmit_proposal(proposal, presenter=bea)
        assert not proposal.session.session_presenters.filter(presenter=ada).exists()

    def test_one_who_withdrew_it_and_is_off_the_session_is_not_called_left_off(
        self, proposal, ada, bea, run
    ):
        withdraw_from_proposal(proposal, bea)
        link_of(proposal, ada).delete()
        withdraw_from_proposal(proposal, ada, message="Not this year.")
        mail.outbox.clear()
        run(resubmit_proposal, proposal, presenter=bea)
        entry = ActivityLog.objects.get(action="proposal.resubmitted")
        assert entry.data["previous_presenter_id"] == ada.pk
        assert entry.data["put_back_presenter_ids"] == []
        assert not [m for m in mail.outbox if "Proposal resubmitted" in m.subject]
        assert not proposal.session.session_presenters.filter(presenter=ada).exists()

    def test_the_others_are_put_back_and_told(
        self, client, proposal, ada, bea, organizer, run
    ):
        """Bea sends it again: Ada did not withdraw, so she is on it with
        Bea, and hears about it."""
        withdraw_proposal_for_everyone(proposal)
        mail.outbox.clear()
        run(resubmit_proposal, proposal, presenter=bea)
        link = link_of(proposal, ada)
        assert link.withdrew_at is None and link.left_off_on_resend is False
        assert link.agreed_at is not None
        entry = ActivityLog.objects.get(action="proposal.resubmitted")
        assert entry.data["put_back_presenter_ids"] == [ada.pk]
        # One email, and not the copy of the proposal the sender gets.
        (note,) = [m for m in mail.outbox if m.to == ["ada@example.com"]]
        assert "Proposal resubmitted: Pairing on tests" in note.subject
        assert "has been resubmitted by Bea." in note.body
        assert reverse("speakers:my_proposals") in note.body
        (receipt,) = [m for m in mail.outbox if m.to == ["bea@example.com"]]
        assert "We have your proposal" in receipt.subject
        assert "Ada" in receipt.body
        client.force_login(organizer)
        queue = client.get(reverse("speakers:proposal_queue")).content.decode()
        assert "Left off when sent again" not in queue
        assert "Speaker withdrew" not in queue

    def test_one_who_withdrew_stays_off_and_is_not_told(
        self, conference, proposal, ada, bea, run
    ):
        cy = person(conference, "Cy")
        add_presenter(proposal.session, cy, agreed_at=timezone.now())
        withdraw_from_proposal(proposal, bea)
        withdraw_proposal_for_everyone(proposal)
        run(resubmit_proposal, proposal, presenter=ada)
        assert link_of(proposal, bea).withdrew_at is not None
        assert link_of(proposal, cy).withdrew_at is None
        entry = ActivityLog.objects.get(action="proposal.resubmitted")
        assert entry.data["put_back_presenter_ids"] == [cy.pk]
        (note,) = [m for m in mail.outbox if "Proposal resubmitted" in m.subject]
        assert note.to == ["cy@example.com"]

    def test_someone_put_back_may_already_be_on_three(
        self, conference, proposal, ada, bea
    ):
        """The cap is for the one sending it."""
        withdraw_proposal_for_everyone(proposal)
        for n in range(MAX_PENDING_PROPOSALS):
            submit_proposal(ada, make_session(conference, title=f"Hers {n}"))
        resubmit_proposal(proposal, presenter=bea)
        assert link_of(proposal, ada).withdrew_at is None

    def test_one_left_off_earlier_reads_as_left_off_to_organizers(
        self, client, proposal, ada, bea, organizer
    ):
        """From when sending again took everyone but the sender off."""
        withdraw_proposal_for_everyone(proposal)
        resubmit_proposal(proposal, presenter=bea)
        leave_off(proposal, ada)
        client.force_login(organizer)
        queue = client.get(reverse("speakers:proposal_queue")).content.decode()
        assert "Left off when sent again" in queue
        assert "Speaker withdrew" not in queue
        page = client.get(proposal.session.get_absolute_url()).content.decode()
        assert "Ada was left off when this proposal was sent again" in page
        assert "Ada did not withdraw." in page
        assert "Ada withdrew from this proposal" not in page
        assert "left off" in page

    def test_one_left_off_earlier_is_put_back_by_the_next_resend(
        self, proposal, ada, bea, run
    ):
        withdraw_proposal_for_everyone(proposal)
        resubmit_proposal(proposal, presenter=bea)
        leave_off(proposal, ada)
        withdraw_proposal_for_everyone(proposal)
        mail.outbox.clear()
        run(resubmit_proposal, proposal, presenter=bea)
        link = link_of(proposal, ada)
        assert link.withdrew_at is None and link.left_off_on_resend is False
        (note,) = [m for m in mail.outbox if m.to == ["ada@example.com"]]
        assert "Proposal resubmitted" in note.subject

    def test_withdrawn_with_no_date_everyone_who_said_yes_can_send_it(
        self, conference, proposal, ada, bea
    ):
        cy = person(conference, "Cy")
        add_presenter(proposal.session, cy)
        withdraw_proposal_for_everyone(proposal)
        Proposal.objects.filter(pk=proposal.pk).update(decided_at=None)
        withdrawn = Proposal.objects.filter(pk=proposal.pk)
        assert withdrawn.sendable_again_by(bea).exists()
        assert not withdrawn.sendable_again_by(cy).exists()
        resubmit_proposal(proposal, presenter=bea)
        proposal.refresh_from_db()
        assert proposal.presenter == bea
        assert link_of(proposal, ada).withdrew_at is None

    def test_a_proposer_taken_off_the_session_stays_off_and_is_not_told(
        self, proposal, ada, bea, run
    ):
        withdraw_proposal_for_everyone(proposal)
        link_of(proposal, ada).delete()
        mail.outbox.clear()
        run(resubmit_proposal, proposal, presenter=bea)
        proposal.refresh_from_db()
        assert proposal.presenter == bea
        assert not proposal.session.session_presenters.filter(presenter=ada).exists()
        entry = ActivityLog.objects.filter(action="proposal.resubmitted").get()
        assert entry.data["previous_presenter_id"] == ada.pk
        assert entry.data["put_back_presenter_ids"] == []
        assert not [m for m in mail.outbox if "Proposal resubmitted" in m.subject]

    def test_the_proposer_sending_their_own_again_takes_it_from_nobody(
        self, proposal, ada
    ):
        withdraw_proposal_for_everyone(proposal)
        resubmit_proposal(proposal)
        entry = ActivityLog.objects.filter(action="proposal.resubmitted").get()
        assert entry.data["previous_presenter_id"] is None

    def test_their_own_pages_and_emails_do_not_say_they_withdrew(
        self, client, conference, proposal, ada, bea
    ):
        """Before and after the proposal is approved without her."""
        own = make_session(conference, title="Ada's own")
        add_presenter(own, ada, confirmed=True)
        withdraw_proposal_for_everyone(proposal)
        resubmit_proposal(proposal, presenter=bea)
        leave_off(proposal, ada)
        client.force_login(ada.user)

        def emailed_state():
            lines = presenter_email_context(ada)["sessions"]
            return {line["title"]: line["state"] for line in lines}[
                proposal.session.title
            ]

        assert emailed_state() == "sent again without you"
        listing = client.get(reverse("speakers:my_dashboard")).content.decode()
        assert "Sent again without you; ask the team to be put back" in listing
        assert "You withdrew" not in listing
        approve_proposal(proposal)
        link = link_of(proposal, ada)
        assert link.confirmed_at is None
        page = client.get(
            reverse("speakers:my_session_detail", args=[proposal.session.slug])
        ).content.decode()
        assert "This was sent again without you on" in page
        assert "You withdrew from this session" not in page
        states = {
            line["title"]: line["state"]
            for line in presenter_email_context(ada)["sessions"]
        }
        assert states[proposal.session.title] == "sent again without you"

    def test_the_sessions_list_says_left_off_unless_someone_withdrew(
        self, client, conference, proposal, ada, bea, organizer
    ):
        cy = person(conference, "Cy")
        add_presenter(proposal.session, cy, agreed_at=timezone.now())
        withdraw_proposal_for_everyone(proposal)
        resubmit_proposal(proposal, presenter=bea)
        leave_off(proposal, ada)
        approve_proposal(proposal)
        client.force_login(organizer)
        listing = client.get(reverse("speakers:session_list")).content.decode()
        assert "Speaker left off" in listing
        assert "Speaker withdrew" not in listing
        withdraw_from_session(link_of(proposal, cy))
        listing = client.get(reverse("speakers:session_list")).content.decode()
        assert "Speaker withdrew" in listing

    def test_someone_who_did_withdraw_is_still_called_that_after_a_resend(
        self, proposal, ada, bea, run
    ):
        withdraw_from_proposal(proposal, bea)
        withdraw_proposal_for_everyone(proposal)
        mail.outbox.clear()
        run(resubmit_proposal, proposal, presenter=ada)
        assert link_of(proposal, bea).left_off_on_resend is False
        assert not [m for m in mail.outbox if "Proposal resubmitted" in m.subject]

    def test_declining_reads_the_proposal_again_first(self, proposal, ada, bea):
        """What the organizer's page loaded may be a moment old."""
        loaded = Proposal.objects.select_related("presenter").get(pk=proposal.pk)
        withdraw_from_proposal(proposal, ada)
        reject_proposal(loaded)
        assert loaded.presenter == bea
        entry = ActivityLog.objects.filter(action="proposal.rejected").get()
        assert entry.data["presenter_id"] == bea.pk

    def test_declining_does_not_overwrite_a_withdrawal(self, proposal):
        loaded = Proposal.objects.get(pk=proposal.pk)
        withdraw_proposal_for_everyone(proposal)
        with pytest.raises(ProposalError, match="already withdrawn"):
            reject_proposal(loaded)
        loaded.refresh_from_db()
        assert loaded.is_withdrawn

    def test_put_back_after_approval_they_get_what_the_approval_gave(
        self, client, proposal, ada, bea, organizer
    ):
        withdraw_from_proposal(proposal, ada)
        approve_proposal(proposal)
        link = link_of(proposal, ada)
        assert link.confirmed_at is None
        assert bea.checklist_items.exists() and not ada.checklist_items.exists()
        client.force_login(organizer)
        mail.outbox.clear()
        response = client.post(
            reverse(
                "speakers:session_undo_withdrawal",
                args=[proposal.session.slug, link.pk],
            ),
            follow=True,
        )
        content = response.content.decode()
        assert "Ada is back on the session. They are confirmed" in content
        assert "let them know" not in content
        link.refresh_from_db()
        assert link.confirmed_at is not None and link.withdrew_at is None
        assert ada.checklist_items.count() == bea.checklist_items.count()
        assert [m.to for m in mail.outbox] == [["ada@example.com"]]
        entry = ActivityLog.objects.filter(action="session.withdrawal_undone").get()
        assert entry.data["confirmed"] is True

    def test_put_back_after_withdrawing_from_an_accepted_session_is_as_before(
        self, proposal, ada, bea, run
    ):
        approve_proposal(proposal)
        link = link_of(proposal, bea)
        confirmed_at = link.confirmed_at
        withdraw_from_session(link)
        mail.outbox.clear()
        entry = run(undo_withdrawal, link)
        link.refresh_from_db()
        assert entry.data["confirmed"] is False
        assert link.confirmed_at == confirmed_at
        assert mail.outbox == []

    def test_putting_someone_back_or_a_real_withdrawal_clears_the_flag(
        self, proposal, ada, bea
    ):
        leave_off(proposal, ada)
        undo_withdrawal(link_of(proposal, ada))
        assert link_of(proposal, ada).left_off_on_resend is False
        leave_off(proposal, ada)
        undo_withdrawal(link_of(proposal, ada))
        withdraw_from_proposal(proposal, ada)
        link = link_of(proposal, ada)
        assert link.withdrew_at is not None and link.left_off_on_resend is False

    def test_the_resubmitted_email_is_sent_once_and_needs_its_sender(
        self, proposal, ada, bea
    ):
        withdraw_proposal_for_everyone(proposal)
        resubmit_proposal(proposal, presenter=bea)
        entry = ActivityLog.objects.get(action="proposal.resubmitted")
        mail.outbox.clear()
        send_proposal_resubmitted_email_task(proposal.pk, ada.pk, entry.pk)
        again = send_proposal_resubmitted_email_task(proposal.pk, ada.pk, entry.pk)
        assert len(mail.outbox) == 1
        assert again == f"Nothing to send for proposal {proposal.pk}"
        entry.data["presenter_id"] = 0
        entry.save()
        cy = send_proposal_resubmitted_email_task(proposal.pk, bea.pk, entry.pk)
        assert cy == f"Nothing to send for proposal {proposal.pk}"
        assert len(mail.outbox) == 1

    def test_the_resubmitted_email_links_only_someone_with_an_account(
        self, conference, proposal, ada, bea, run
    ):
        cy = make_presenter(conference, display_name="Cy", email="cy@example.com")
        add_presenter(proposal.session, cy, agreed_at=timezone.now())
        withdraw_proposal_for_everyone(proposal)
        mail.outbox.clear()
        run(resubmit_proposal, proposal, presenter=bea)
        (note,) = [m for m in mail.outbox if m.to == ["cy@example.com"]]
        assert "has been resubmitted by Bea." in note.body
        assert "My proposals" not in note.body

    def test_two_sending_at_once_send_it_once(self, proposal, ada, bea):
        """The second request loaded the proposal while it was withdrawn."""
        withdraw_proposal_for_everyone(proposal)
        stale = Proposal.objects.get(pk=proposal.pk)
        resubmit_proposal(proposal, presenter=ada)
        with pytest.raises(ProposalError, match="Only a withdrawn proposal"):
            resubmit_proposal(stale, presenter=bea)
        proposal.refresh_from_db()
        assert proposal.presenter == ada
        assert link_of(proposal, ada).withdrew_at is None

    def test_the_receipt_leaves_out_whoever_came_off_it(self, proposal, ada, bea, run):
        withdraw_from_proposal(proposal, bea)
        withdraw_from_proposal(proposal, ada)
        run(resubmit_proposal, proposal, presenter=bea)
        receipts = [m for m in mail.outbox if "proposal" in m.subject.lower()]
        assert "ada@example.com" not in [m.to[0] for m in receipts]
        mine = next(m for m in receipts if m.to == ["bea@example.com"])
        assert "Ada" not in mine.body
