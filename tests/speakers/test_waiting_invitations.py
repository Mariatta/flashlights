"""An invitation shows in the portal to the person it is for.

The email is no longer the only way to it: a signed-in person finds the
invitations waiting for their answer on their home page and on My
proposals, with Accept and Decline, and the row of a proposal that is not
open to them yet links to the invitation.
"""

from datetime import timedelta

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import AnonymousUser, User
from django.db import connection
from django.test.utils import CaptureQueriesContext, override_settings
from django.urls import reverse
from django.utils import timezone

from portal.models import Conference
from portal_account.models import PortalProfile
from speakers.constants import SessionStatus
from speakers.context_processors import speaker_module
from speakers.models import SessionPresenter
from speakers.seeds import seed_checklists
from speakers.services import (
    accept_invitation,
    cancel_invitation,
    decline_invitation,
    reject_proposal,
    resolve_invitation,
    submit_proposal,
    waiting_invitation_for,
    waiting_invitations,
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
HEADING = "Invitations waiting for your answer"
EXPIRED = "This invitation has expired. Ask the organizers to send it again."


def sent_invitation(presenter, session=None, **kwargs):
    """An invitation that went out."""
    invitation = make_invitation(presenter, session, **kwargs)
    invitation.issue_token()
    invitation.save()
    return invitation


def expire(invitation):
    invitation.expires_at = timezone.now() - timedelta(days=1)
    invitation.save()
    return invitation


def account(username, verified=True):
    """An account that agreed to the terms, with its address verified."""
    user = User.objects.create_user(username=username, email=f"{username}@example.com")
    PortalProfile.objects.create(user=user, coc_agreement=True, tos_agreement=True)
    EmailAddress.objects.create(
        user=user, email=user.email, verified=verified, primary=True
    )
    return user


def page(invitation):
    return reverse("speakers:invitation", args=[invitation.link_token])


@pytest.fixture
def enabled(conference):
    settings_row = make_settings(conference, proposals_open=True)
    seed_checklists(conference)
    return settings_row


@pytest.fixture
def ada(conference, enabled):
    """The proposer."""
    return make_presenter(
        conference, display_name="Ada", email="ada@example.com", user=account("ada")
    )


@pytest.fixture
def proposal(conference, ada):
    session = make_session(conference, kind="TALK", title="Pairing on tests")
    add_presenter(session, ada)
    return submit_proposal(ada, session)


@pytest.fixture
def bea(conference, enabled):
    """Invited, with an account and a presenter row of her own."""
    return make_presenter(
        conference, display_name="Bea", email="bea@example.com", user=account("bea")
    )


@pytest.fixture
def link(proposal, bea):
    """Bea was added to Ada's proposal and has not answered."""
    return add_presenter(proposal.session, bea)


@pytest.fixture
def invitation(proposal, bea, link, ada):
    return sent_invitation(bea, proposal.session, named_by=ada)


@pytest.mark.django_db
class TestWhoseInvitationItIs:
    def test_the_invited_account_has_it(self, conference, invitation, bea):
        (found,) = waiting_invitations(bea.user)
        assert found == invitation
        assert found.is_expired is False
        # The value its page's address takes: the link in the email.
        assert resolve_invitation(found.link_token, conference) == invitation
        assert waiting_invitation_for(bea.user, invitation.session) == invitation

    def test_nobody_else_has_it(self, invitation, ada):
        assert waiting_invitations(ada.user) == []
        assert waiting_invitations(account("cy")) == []
        assert waiting_invitation_for(ada.user, invitation.session) is None

    def test_a_visitor_has_none(self, invitation):
        assert waiting_invitations(AnonymousUser()) == []

    def test_one_sent_to_a_verified_address_of_an_account_is_that_accounts(
        self, conference, proposal, ada
    ):
        """No account on the presenter row yet: accepting would link the
        account that verified the address, so that account sees it."""
        dee = account("dee")
        # However the account spelled it.
        EmailAddress.objects.filter(user=dee).update(email="Dee@Example.com")
        row = make_presenter(conference, display_name="Dee", email="dee@example.com")
        add_presenter(proposal.session, row)
        invitation = sent_invitation(row, proposal.session, named_by=ada)
        assert waiting_invitations(dee) == [invitation]
        assert accept_invitation(invitation) == dee

    def test_an_unverified_address_is_not_enough(self, conference, proposal):
        dee = account("dee", verified=False)
        row = make_presenter(conference, email="dee@example.com")
        add_presenter(proposal.session, row)
        sent_invitation(row, proposal.session)
        assert waiting_invitations(dee) == []

    def test_a_row_linked_to_another_account_is_not_matched_by_address(
        self, conference, proposal
    ):
        """The presenter's account answers, whoever holds the address the
        email went to."""
        dee = account("dee")
        row = make_presenter(conference, email="dee@example.com", user=account("eve"))
        add_presenter(proposal.session, row)
        invitation = sent_invitation(row, proposal.session)
        assert waiting_invitations(dee) == []
        assert waiting_invitations(row.user) == [invitation]


@pytest.mark.django_db
class TestWhichAreWaiting:
    def test_one_that_was_never_sent_is_not(self, proposal, bea, link):
        make_invitation(bea, proposal.session)
        assert waiting_invitations(bea.user) == []

    def test_an_accepted_one_is_not(self, invitation, bea):
        accept_invitation(invitation)
        assert waiting_invitations(bea.user) == []

    def test_a_declined_one_is_not(self, invitation, bea):
        decline_invitation(invitation)
        assert waiting_invitations(bea.user) == []

    def test_a_cancelled_one_is_not(self, invitation, bea):
        cancel_invitation(invitation)
        assert waiting_invitations(bea.user) == []

    def test_an_expired_one_is_and_says_so(self, invitation, bea):
        expire(invitation)
        (found,) = waiting_invitations(bea.user)
        assert found.is_expired is True
        assert found.link_token == ""

    def test_one_to_a_cancelled_session_is_not(self, invitation, bea):
        invitation.session.status = SessionStatus.CANCELLED
        invitation.session.save()
        assert waiting_invitations(bea.user) == []

    def test_one_to_a_proposal_that_was_not_accepted_is_not(
        self, proposal, invitation, bea
    ):
        reject_proposal(proposal)
        assert waiting_invitations(bea.user) == []

    def test_one_to_a_proposal_that_was_withdrawn_still_is(
        self, proposal, invitation, bea, ada
    ):
        withdraw_proposal(proposal, actor=ada.user)
        assert waiting_invitations(bea.user) == [invitation]

    @pytest.mark.parametrize("field", ["confirmed_at", "agreed_at", "withdrew_at"])
    def test_one_to_a_session_they_already_answered_for_is_not(
        self, invitation, bea, link, field
    ):
        setattr(link, field, timezone.now())
        link.save()
        assert waiting_invitations(bea.user) == []

    def test_one_to_a_session_they_were_taken_off_is_not(self, invitation, bea, link):
        link.delete()
        assert waiting_invitations(bea.user) == []

    def test_an_invitation_to_propose_is(self, bea):
        invitation = sent_invitation(bea)
        assert waiting_invitations(bea.user) == [invitation]

    def test_the_newest_comes_first(self, conference, invitation, bea):
        general = sent_invitation(bea)
        general.sent_at = invitation.sent_at + timedelta(hours=1)
        general.save()
        assert waiting_invitations(bea.user) == [general, invitation]

    def test_one_of_an_edition_that_is_over_is_not(self, conference, invitation, bea):
        conference.is_active = False
        conference.save()
        Conference.objects.create(
            year=2026, name="Flashlights 2026", slug="2026", is_active=True
        )
        make_settings(Conference.get_active())
        assert waiting_invitations(bea.user) == []

    def test_no_query_while_no_edition_runs_a_program(
        self, enabled, invitation, bea, django_assert_num_queries
    ):
        enabled.speaker_module_enabled = False
        enabled.save()
        # The active edition, and the editions with a program.
        with django_assert_num_queries(2):
            assert waiting_invitations(bea.user) == []

    def test_a_request_reads_them_once(
        self, rf, invitation, bea, django_assert_num_queries
    ):
        request = rf.get("/")
        request.user = bea.user
        first = waiting_invitations(bea.user, request)
        with django_assert_num_queries(0):
            assert waiting_invitations(bea.user, request) is first
            assert waiting_invitation_for(bea.user, invitation.session, request)

    def test_the_count_of_queries_does_not_grow_with_the_invitations(
        self, conference, invitation, bea, ada
    ):
        def count():
            with CaptureQueriesContext(connection) as context:
                found = waiting_invitations(bea.user)
                for one in found:
                    assert one.session.kind.name
                    assert one.session.proposal.presenter.display_name
                    assert one.named_by.display_name
                    assert one.conference.name
            return len(context), len(found)

        before, _ = count()
        for n in range(2):  # the most Ada may have waiting
            session = make_session(conference, kind="TALK", title=f"Another {n}")
            add_presenter(session, ada)
            add_presenter(session, bea)
            submit_proposal(ada, session)
            sent_invitation(bea, session, named_by=ada)
        assert count() == (before, 3)


@pytest.mark.django_db
class TestThePagesHaveThemLazily:
    def test_a_page_that_does_not_show_them_does_not_read_them(
        self, rf, invitation, bea, django_assert_num_queries
    ):
        request = rf.get("/")
        request.user = bea.user
        waiting = speaker_module(request)["my_speaker_invitations"]
        with django_assert_num_queries(2):
            assert list(waiting) == [invitation]

    def test_a_visitor_has_none(self, rf, invitation):
        request = rf.get("/")
        request.user = AnonymousUser()
        assert speaker_module(request)["my_speaker_invitations"] == []


@pytest.mark.django_db
class TestMyProposals:
    def test_it_lists_the_invitation_with_its_answers(self, client, invitation, bea):
        client.force_login(bea.user)
        response = client.get(MINE)
        (found,) = response.context["my_speaker_invitations"]
        content = response.content.decode()
        assert HEADING in content
        assert "Pairing on tests" in content
        assert "proposed by Ada" in content
        # Ada proposed it and named her: said once.
        assert "invited by" not in content
        assert f'action="{page(found)}"' in content
        assert 'value="accept"' in content and 'value="decline"' in content
        assert EXPIRED not in content

    def test_it_names_who_invited_when_that_is_not_the_proposer(
        self, client, conference, proposal, bea, link
    ):
        cy = make_presenter(conference, display_name="Cy")
        sent_invitation(bea, proposal.session, named_by=cy)
        client.force_login(bea.user)
        content = client.get(MINE).content.decode()
        assert "proposed by Ada" in content and "invited by Cy" in content

    def test_one_from_the_organizers_says_so(self, client, conference, bea):
        session = make_session(conference, kind="TALK", title="A keynote")
        add_presenter(session, bea)
        sent_invitation(bea, session)
        sent_invitation(bea)
        client.force_login(bea.user)
        content = client.get(MINE).content.decode()
        assert "A keynote" in content
        assert f"Propose a session for {conference.name}" in content
        assert content.count("invited by the organizers") == 2

    def test_accepting_from_the_list_puts_them_on_the_proposal(
        self, client, invitation, proposal, bea, link
    ):
        client.force_login(bea.user)
        (found,) = client.get(MINE).context["my_speaker_invitations"]
        response = client.post(page(found), {"action": "accept"})
        assert response.status_code == 302
        assert response.url == reverse("speakers:proposal_detail", args=[proposal.pk])
        link.refresh_from_db()
        assert link.agreed_at is not None
        # Still signed in as herself, with nothing left to answer.
        response = client.get(MINE)
        assert response.wsgi_request.user == bea.user
        assert HEADING not in response.content.decode()
        assert proposal in response.context["proposals"]

    def test_declining_from_the_list_takes_it_off(self, client, invitation, bea):
        client.force_login(bea.user)
        (found,) = client.get(MINE).context["my_speaker_invitations"]
        response = client.post(page(found), {"action": "decline"})
        assert response.status_code == 200
        invitation.refresh_from_db()
        assert invitation.declined_at is not None
        assert HEADING not in client.get(MINE).content.decode()

    def test_an_expired_one_says_to_ask_for_it_again(self, client, invitation, bea):
        expire(invitation)
        client.force_login(bea.user)
        content = client.get(MINE).content.decode()
        assert HEADING in content and "Pairing on tests" in content
        assert EXPIRED in content
        assert 'value="accept"' not in content
        assert "/invitations/" not in content

    def test_nobody_else_sees_it(self, client, invitation, ada):
        client.force_login(ada.user)
        assert HEADING not in client.get(MINE).content.decode()

    def test_the_page_runs_the_same_queries_however_many_wait(
        self, client, conference, invitation, bea, ada
    ):
        client.force_login(bea.user)

        def count():
            with CaptureQueriesContext(connection) as context:
                client.get(MINE)
            return len(context)

        before = count()
        for n in range(2):  # the most Ada may have waiting
            session = make_session(conference, kind="TALK", title=f"Another {n}")
            add_presenter(session, ada)
            add_presenter(session, bea)
            submit_proposal(ada, session)
            sent_invitation(bea, session, named_by=ada)
        assert count() == before
        assert len(client.get(MINE).context["my_speaker_invitations"]) == 3


@pytest.mark.django_db
class TestHome:
    """Wherever Home takes someone, the invitation is there."""

    def assert_shown(self, response, template):
        assert response.status_code == 200
        assert template in [t.name for t in response.templates]
        content = response.content.decode()
        assert HEADING in content and "Pairing on tests" in content
        assert 'value="accept"' in content

    def test_someone_who_has_done_nothing_yet(self, client, invitation, bea):
        client.force_login(bea.user)
        self.assert_shown(client.get(reverse("index")), "portal/get_started.html")

    def test_while_nothing_is_open(self, client, conference, enabled, invitation, bea):
        enabled.proposals_open = False
        enabled.save()
        conference.volunteer_application_open = False
        conference.save()
        client.force_login(bea.user)
        self.assert_shown(client.get(reverse("index")), "portal/nothing_open.html")

    def test_a_volunteer(self, client, enabled, invitation, bea):
        enabled.proposals_open = False
        enabled.save()
        client.force_login(bea.user)
        self.assert_shown(
            client.get(reverse("index"), follow=True), "volunteer/index.html"
        )

    def test_a_speaker(self, client, conference, invitation, bea):
        add_presenter(make_session(conference), bea, confirmed=True)
        client.force_login(bea.user)
        self.assert_shown(
            client.get(reverse("index"), follow=True),
            "speakers/speaker_dashboard.html",
        )

    def test_an_organizer(self, client, invitation, bea, grant_organizer):
        grant_organizer(bea.user)
        client.force_login(bea.user)
        self.assert_shown(
            client.get(reverse("index"), follow=True),
            "portal/organizer_dashboard.html",
        )

    @override_settings(VOLUNTEERING_ENABLED=False)
    def test_where_there_is_no_volunteering(self, client, invitation, bea):
        """Home is then the landing page, for a signed-in person too."""
        client.force_login(bea.user)
        self.assert_shown(client.get(reverse("index")), "portal/index.html")

    def test_a_visitor_to_the_landing_page_sees_no_list(self, client, invitation):
        response = client.get(reverse("index"))
        assert response.status_code == 200
        assert HEADING not in response.content.decode()

    def test_someone_with_none_sees_no_list(self, client, proposal, ada):
        client.force_login(ada.user)
        response = client.get(reverse("index"), follow=True)
        assert HEADING not in response.content.decode()


@pytest.mark.django_db
class TestAProposalNotOpenYet:
    """The note and the rows of a proposal someone has yet to accept the
    invitation to point at that invitation."""

    OPENS = (
        "The proposal for “Pairing on tests” opens once you have accepted the "
        "invitation to present it."
    )

    def note(self, client, proposal):
        response = client.get(
            reverse("speakers:proposal_detail", args=[proposal.pk]), follow=True
        )
        assert response.redirect_chain == [(MINE, 302)]
        (message,) = response.context["messages"]
        return str(message), response.content.decode()

    def test_the_note_says_the_invitation_is_on_the_page(
        self, client, proposal, invitation, bea
    ):
        client.force_login(bea.user)
        message, content = self.note(client, proposal)
        assert message == f"{self.OPENS} Your invitation is on this page."
        assert HEADING in content and 'value="accept"' in content

    def test_the_note_says_when_the_invitation_has_expired(
        self, client, proposal, invitation, bea
    ):
        expire(invitation)
        client.force_login(bea.user)
        message, content = self.note(client, proposal)
        assert message == (
            f"{self.OPENS} Your invitation has expired: ask the organizers to "
            "send it again."
        )
        assert EXPIRED in content

    def test_the_note_without_an_invitation_says_to_ask_for_one(
        self, client, proposal, bea, link
    ):
        client.force_login(bea.user)
        message, content = self.note(client, proposal)
        assert message == (
            f"{self.OPENS} If you have no invitation, ask the organizers to "
            "invite you."
        )
        assert HEADING not in content

    @pytest.mark.parametrize("name", ["my_sessions", "my_dashboard"])
    def test_the_row_links_to_the_invitation(
        self, client, conference, proposal, invitation, bea, name
    ):
        add_presenter(make_session(conference), bea, confirmed=True)
        client.force_login(bea.user)
        response = client.get(reverse(f"speakers:{name}"))
        # The link is signed with the second it was made in: read the one
        # this page made, since one built here can fall in the next second.
        (found,) = response.context["my_speaker_invitations"]
        content = response.content.decode()
        assert (
            f'href="{page(found)}">Accept the invitation to open this proposal.</a>'
            in content
        )
        assert client.get(page(found)).status_code == 200

    @pytest.mark.parametrize("name", ["my_sessions", "my_dashboard"])
    def test_the_row_says_when_the_invitation_has_expired(
        self, client, conference, proposal, invitation, bea, name
    ):
        add_presenter(make_session(conference), bea, confirmed=True)
        expire(invitation)
        client.force_login(bea.user)
        content = client.get(reverse(f"speakers:{name}")).content.decode()
        assert "Your invitation to this proposal has expired." in content
        assert "Accept the invitation to open this proposal." not in content

    @pytest.mark.parametrize("name", ["my_sessions", "my_dashboard"])
    def test_the_row_without_an_invitation_only_names_it(
        self, client, conference, proposal, bea, link, name
    ):
        add_presenter(make_session(conference), bea, confirmed=True)
        client.force_login(bea.user)
        content = client.get(reverse(f"speakers:{name}")).content.decode()
        assert "Accept the invitation to open this proposal." in content
        assert "/invitations/" not in content

    def test_the_speaker_pages_read_the_invitations_once(
        self, client, conference, proposal, invitation, bea
    ):
        """The list at the top and the row share one lookup."""
        add_presenter(make_session(conference), bea, confirmed=True)
        client.force_login(bea.user)
        with CaptureQueriesContext(connection) as context:
            client.get(reverse("speakers:my_dashboard"))
        reads = [q for q in context if '"speakers_invitation"."sent_to"' in q["sql"]]
        assert len(reads) == 1
        assert SessionPresenter.objects.filter(presenter=bea).count() == 2
