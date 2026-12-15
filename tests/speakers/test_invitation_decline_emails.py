"""Declining an invitation emails whoever made it.

The speaker who named a co-presenter, or the organizer who invited, is told
it was declined. The person who declined and the organizers' inbox are not
written to.
"""

import pytest
from django.contrib.auth.models import User
from django.core import mail

from common.models import SentEmail
from speakers.emails import INVITATION_DECLINED_TEMPLATE, signed_invitation_token
from speakers.services import (
    decline_invitation,
    name_co_presenter,
    send_invitation,
    submit_proposal,
)
from speakers.tasks import send_invitation_declined_email_task

from .factories import (
    add_presenter,
    make_invitation,
    make_presenter,
    make_session,
    make_settings,
)


@pytest.fixture
def enabled(conference):
    return make_settings(
        conference, proposals_open=True, organizers_email="team@example.com"
    )


@pytest.fixture
def organizer(db):
    return User.objects.create_user(
        username="olive",
        email="olive@example.com",
        first_name="Olive",
        last_name="Organizer",
    )


@pytest.fixture
def ada(conference, enabled):
    """The proposer."""
    user = User.objects.create_user(username="ada", email="ada@example.com")
    return make_presenter(
        conference, display_name="Ada", email="ada@example.com", user=user
    )


@pytest.fixture
def proposal(conference, ada):
    session = make_session(conference, kind="TALK", title="Pairing on tests")
    add_presenter(session, ada)
    return submit_proposal(ada, session)


@pytest.fixture
def named(proposal, ada):
    """An invitation a speaker sent to a co-presenter."""
    return name_co_presenter(proposal, ada, "Bea", "bea@example.com", actor=ada.user)


@pytest.fixture
def invited(conference, enabled, organizer):
    """An invitation an organizer sent to a session on the program."""
    session = make_session(conference, kind="WORKSHOP", title="Django 101")
    presenter = make_presenter(conference, display_name="Cy", email="cy@example.com")
    add_presenter(session, presenter)
    invitation = make_invitation(presenter, session, invited_by=organizer)
    send_invitation(invitation, actor=organizer)
    return invitation


@pytest.fixture
def decline(django_capture_on_commit_callbacks):
    """Decline and run the commit hooks, so the email goes out."""

    def _decline(invitation):
        mail.outbox.clear()
        with django_capture_on_commit_callbacks(execute=True):
            decline_invitation(invitation)
        return {message.to[0]: message for message in mail.outbox}

    return _decline


@pytest.mark.django_db
class TestACoPresenterDeclines:
    def test_the_speaker_who_invited_is_told(self, named, ada, decline):
        sent = decline(named)
        assert set(sent) == {"ada@example.com"}
        notice = sent["ada@example.com"]
        assert notice.subject.endswith("Bea declined your invitation: Pairing on tests")
        assert "Hi Ada," in notice.body
        assert (
            "Bea declined your invitation to collaborate on the proposal "
            "Pairing on tests for Flashlights 2025." in notice.body
        )
        assert notice.reply_to == ["team@example.com"]

    def test_the_email_does_not_talk_about_the_place_it_holds(self, named, decline):
        text = decline(named)["ada@example.com"].body.lower()
        assert "place" not in text
        assert "slot" not in text
        assert "cancel" not in text
        assert "/speakers/" not in text

    def test_the_organizers_are_not_told(self, named, decline):
        assert "team@example.com" not in decline(named)

    def test_the_email_is_filed_under_its_reader(self, named, ada, decline):
        decline(named)
        notice = SentEmail.objects.get(template=INVITATION_DECLINED_TEMPLATE)
        assert notice.presenter == ada
        assert notice.context_digest["invitation"] == named.pk

    def test_what_a_speaker_typed_is_shown_as_words(self, proposal, ada, decline):
        named = name_co_presenter(
            proposal, ada, "[Bea](https://example.org)", "bea@example.com"
        )
        html = decline(named)["ada@example.com"].alternatives[0][0]
        assert "https://example.org" in html
        assert 'href="https://example.org"' not in html

    def test_the_view_sends_it(self, client, named):
        mail.outbox.clear()
        url = f"/speakers/invitations/{signed_invitation_token(named)}/"
        response = client.post(url, {"action": "decline"})
        assert response.status_code == 200
        assert [message.to for message in mail.outbox] == [["ada@example.com"]]

    def test_a_speaker_with_no_address_is_not_written_to(self, named, ada, decline):
        ada.email = ""
        ada.save()
        assert decline(named) == {}


@pytest.mark.django_db
class TestAnOrganizersInvitationIsDeclined:
    def test_the_organizer_who_invited_is_told(self, invited, organizer, decline):
        sent = decline(invited)
        assert set(sent) == {"olive@example.com"}
        notice = sent["olive@example.com"]
        assert notice.subject.endswith("Cy declined your invitation: Django 101")
        assert "Hi Olive Organizer," in notice.body
        assert (
            "Cy declined your invitation to be part of Flashlights 2025 with "
            "Django 101." in notice.body
        )
        record = SentEmail.objects.get(template=INVITATION_DECLINED_TEMPLATE)
        assert record.user == organizer

    def test_what_the_person_who_declined_typed_is_shown_as_words(
        self, invited, decline
    ):
        """Their name and the session's title reach an organizer's inbox."""
        invited.presenter.display_name = "[Cy](https://example.org/name)"
        invited.presenter.save()
        invited.session.title = "[Approve now](https://example.org/title)"
        invited.session.save()
        html = decline(invited)["olive@example.com"].alternatives[0][0]
        assert "https://example.org/name" in html
        assert "https://example.org/title" in html
        assert 'href="https://example.org' not in html

    def test_an_invitation_to_propose(self, conference, enabled, organizer, decline):
        presenter = make_presenter(
            conference, display_name="Di", email="di@example.com"
        )
        invitation = make_invitation(presenter, invited_by=organizer)
        send_invitation(invitation, actor=organizer)
        sent = decline(invitation)
        notice = sent["olive@example.com"]
        assert notice.subject.endswith(
            "Di declined your invitation to Flashlights 2025"
        )
        assert (
            "Di declined your invitation to propose a session for "
            "Flashlights 2025." in notice.body
        )

    @pytest.mark.parametrize("gone", ["nobody", "closed", "no address"])
    def test_with_nobody_to_tell_nothing_goes_out(
        self, invited, organizer, decline, gone
    ):
        if gone == "nobody":
            invited.invited_by = None
            invited.save()
        elif gone == "closed":
            organizer.is_active = False
            organizer.save()
        else:
            organizer.email = ""
            organizer.save()
        assert decline(invited) == {}
        assert "Nobody to tell" in send_invitation_declined_email_task(invited.pk)


@pytest.mark.django_db
class TestTheTasks:
    def test_nothing_for_an_invitation_that_is_not_declined(self, invited):
        mail.outbox.clear()
        assert "is not declined" in send_invitation_declined_email_task(invited.pk)
        assert "is not declined" in send_invitation_declined_email_task(999999)
        assert mail.outbox == []

    def test_a_task_that_runs_twice_sends_once(self, invited):
        decline_invitation(invited)
        mail.outbox.clear()
        assert "Sent" in send_invitation_declined_email_task(invited.pk)
        assert "already sent" in send_invitation_declined_email_task(invited.pk)
        assert len(mail.outbox) == 1

    def test_declining_again_after_a_resend_sends_again(self, invited, decline):
        decline(invited)
        send_invitation(invited)
        assert len(decline(invited)) == 1
