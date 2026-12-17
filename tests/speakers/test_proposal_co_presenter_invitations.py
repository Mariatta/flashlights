"""A proposal's speakers name their co-presenters.

On the proposal form and on its edit page, by name and email address. The
invitation is the one an organizer sends to a session that is still a
proposal, with who named them on it; the edition's speaker settings say
how many a proposal's speakers may send.
"""

import re
from datetime import datetime, timedelta, timezone

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core import mail
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from speakers.constants import (
    CO_PRESENTER_SENDS_PER_PLACE,
    MAX_PENDING_PROPOSALS,
    SessionStatus,
)
from speakers.emails import signed_invitation_token
from speakers.forms import co_presenter_formset
from speakers.models import (
    ActivityLog,
    Invitation,
    Presenter,
    Proposal,
    SessionPresenter,
)
from speakers.program_types import session_type
from speakers.seeds import seed_checklists
from speakers.services import (
    InvitationError,
    ProposalError,
    accept_invitation,
    cancel_invitation,
    co_presenter_limit,
    co_presenter_places,
    decline_invitation,
    may_propose,
    name_co_presenter,
    named_co_presenters,
    pending_proposals,
    reject_proposal,
    resolve_invitation,
    submit_proposal,
    take_back_co_presenter,
    withdraw_from_proposal,
    withdraw_proposal,
)

from .factories import (
    add_presenter,
    make_invitation,
    make_presenter,
    make_session,
    make_settings,
)

PROPOSE = reverse("speakers:propose")
MINE = reverse("speakers:my_proposals")


def url(name, proposal, *args):
    return reverse(f"speakers:proposal_{name}", args=[proposal.pk, *args])


def form_data(conference, rows=(), **overrides):
    """The proposal form as the page posts it, with these co-presenter
    rows (name and address pairs)."""
    data = {
        "you-display_name": "Sam Newcomer",
        "you-bio_md": "I write tests.",
        "you-timezone": "UTC",
        "session-kind": session_type(conference, "TALK").pk,
        "session-title": "A talk for two",
        "session-summary_md": "What testing is for.",
        "session-level": "ALL",
        "session-language": "en",
        "with-TOTAL_FORMS": str(len(rows)),
        "with-INITIAL_FORMS": "0",
    }
    for n, (name, email) in enumerate(rows):
        data[f"with-{n}-name"] = name
        data[f"with-{n}-email"] = email
    data.update(overrides)
    return data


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
def proposal(conference, ada):
    session = make_session(conference, kind="TALK", title="Pairing on tests")
    add_presenter(session, ada)
    return submit_proposal(ada, session)


@pytest.fixture
def name(django_capture_on_commit_callbacks):
    """Name a co-presenter and run the commit hooks, so the email goes out."""

    def _name(proposal, presenter, name="Bea", email="bea@example.com"):
        with django_capture_on_commit_callbacks(execute=True):
            return name_co_presenter(
                proposal, presenter, name, email, actor=presenter.user
            )

    return _name


def accept_page(invitation):
    return reverse("speakers:invitation", args=[signed_invitation_token(invitation)])


@pytest.mark.django_db
class TestTheLimit:
    def test_it_is_four_until_the_settings_say_otherwise(self, conference, enabled):
        assert co_presenter_limit(conference) == 4
        enabled.max_co_presenter_invitations = 1
        enabled.save()
        assert co_presenter_limit(conference) == 1

    def test_an_edition_without_settings_has_none(self, conference):
        assert co_presenter_limit(conference) == 0

    def test_the_limit_stops_the_next_invitation(self, enabled, proposal, ada):
        enabled.max_co_presenter_invitations = 1
        enabled.save()
        name_co_presenter(proposal, ada, "Bea", "bea@example.com")
        assert co_presenter_places(proposal) == 0
        with pytest.raises(ProposalError, match="at most 1 co-presenters"):
            name_co_presenter(proposal, ada, "Cy", "cy@example.com")

    def test_a_declined_invitation_holds_its_place_until_taken_back(
        self, enabled, proposal, ada
    ):
        enabled.max_co_presenter_invitations = 1
        enabled.save()
        invitation = name_co_presenter(proposal, ada, "Bea", "bea@example.com")
        decline_invitation(invitation)
        assert co_presenter_places(proposal) == 0
        link = proposal.session.session_presenters.get(presenter=invitation.presenter)
        take_back_co_presenter(proposal, link.pk, ada)
        assert co_presenter_places(proposal) == 1

    def test_taking_back_and_inviting_again_runs_out(self, enabled, proposal, ada):
        """Each invitation emails an address a speaker typed."""
        enabled.max_co_presenter_invitations = 1
        enabled.save()
        for n in range(CO_PRESENTER_SENDS_PER_PLACE):
            invitation = name_co_presenter(proposal, ada, "Bea", f"bea{n}@example.com")
            link = proposal.session.session_presenters.get(
                presenter=invitation.presenter
            )
            take_back_co_presenter(proposal, link.pk, ada)
        with pytest.raises(ProposalError, match="Too many invitations"):
            name_co_presenter(proposal, ada, "Bea", "bea@example.com")

    def test_an_organizer_is_not_limited(
        self, client, conference, enabled, proposal, organizer
    ):
        enabled.max_co_presenter_invitations = 0
        enabled.save()
        organizer.is_staff = True
        organizer.save()
        client.force_login(organizer)
        session = proposal.session
        for n in range(2):
            extra = make_presenter(conference, display_name=f"Extra {n}")
            client.post(
                reverse("speakers:session_add_presenter", args=[session.slug]),
                {"presenter": extra.pk, "role": session.kind.default_role_id},
            )
            link = session.session_presenters.get(presenter=extra)
            client.post(
                reverse("speakers:session_invite", args=[session.slug, link.pk]),
                {"message_md": ""},
            )
        sent = Invitation.objects.filter(session=session, sent_at__isnull=False)
        assert sent.count() == 2
        # None of them is a speaker's, so none holds a speaker's place.
        assert not sent.filter(named_by__isnull=False).exists()
        assert named_co_presenters(proposal) == []


@pytest.mark.django_db
class TestNaming:
    def test_the_invitation_goes_out_with_who_named_them(
        self, conference, proposal, ada, name
    ):
        invitation = name(proposal, ada, name="Bea  Tester", email=" Bea@Example.com ")
        bea = invitation.presenter
        assert bea.display_name == "Bea  Tester" and bea.email == "bea@example.com"
        assert bea.user is None
        assert invitation.named_by == ada and invitation.invited_by == ada.user
        assert invitation.is_open
        link = proposal.session.session_presenters.get(presenter=bea)
        # The proposal, and the session after it, do not wait for them.
        assert link.is_required is False and link.agreed_at is None
        assert link.role == proposal.session.kind.default_role
        (message,) = mail.outbox
        assert message.to == ["bea@example.com"]
        assert "Pairing on tests" in message.subject
        # The text part; the HTML one has the title in bold.
        assert message.subject.endswith(
            "You were invited to collaborate on a proposal for "
            f"{conference.name}: Pairing on tests"
        )
        assert (
            "You were invited to collaborate on the proposal Pairing on tests "
            f"(Talk) for {conference.name} by Ada." in message.body
        )
        # It is a speaker's proposal, not the event's own invitation.
        assert "We would love" not in message.body
        entry = ActivityLog.objects.get(action="proposal.co_presenter_named")
        assert entry.message == "Ada invited Bea  Tester as a co-presenter"
        assert entry.data["presenter_id"] == bea.pk
        assert entry.data["named_by_presenter_id"] == ada.pk

    def test_what_a_speaker_typed_cannot_be_a_link_in_the_email(
        self, conference, ada, name
    ):
        """The names and the title go to someone who did not ask for the
        email, on the event's letterhead."""
        ada.display_name = "[Ada](https://bad.example)"
        ada.save()
        session = make_session(
            conference, kind="TALK", title="[Free tickets](https://bad.example)"
        )
        add_presenter(session, ada)
        proposal = submit_proposal(ada, session)
        mail.outbox.clear()
        name(proposal, ada, name="[Bea](https://bad.example)")
        (message,) = mail.outbox
        html = message.alternatives[0][0]
        assert "bad.example" in html and 'href="https://bad.example' not in html

    def test_the_accept_page_says_it_is_a_proposal(self, client, proposal, ada, name):
        content = client.get(accept_page(name(proposal, ada))).content.decode()
        assert "You were invited to collaborate on a proposal for" in content
        assert "You&#x27;re invited to" not in content

    def test_an_organizers_invitation_names_nobody(
        self, conference, proposal, send, organizer
    ):
        cy = make_presenter(conference, display_name="Cy", email="cy@example.com")
        add_presenter(proposal.session, cy)
        send(make_invitation(cy, proposal.session, invited_by=organizer))
        (message,) = [m for m in mail.outbox if m.to == ["cy@example.com"]]
        assert "We would love" in message.body
        assert "collaborate" not in message.body + message.subject

    def test_a_presenter_the_edition_knows_is_not_made_twice(
        self, conference, proposal, ada
    ):
        make_presenter(conference, display_name="Beatrice", email="bea@example.com")
        invitation = name_co_presenter(proposal, ada, "Bea", "BEA@example.com")
        assert invitation.presenter.display_name == "Beatrice"
        assert Presenter.objects.filter(conference=conference).count() == 2

    def test_another_verified_address_of_their_account_finds_them(
        self, conference, proposal, ada
    ):
        user = User.objects.create_user(username="bea", email="bea@example.com")
        bea = make_presenter(conference, email="bea@example.com", user=user)
        EmailAddress.objects.create(user=user, email="Bea@Work.example", verified=True)
        invitation = name_co_presenter(proposal, ada, "Bea", "bea@work.example")
        assert invitation.presenter == bea
        assert Presenter.objects.filter(conference=conference).count() == 2

    def test_an_unverified_address_finds_nobody(self, conference, proposal, ada):
        user = User.objects.create_user(username="bea", email="bea@example.com")
        bea = make_presenter(conference, email="bea@example.com", user=user)
        EmailAddress.objects.create(user=user, email="bea@work.example", verified=False)
        invitation = name_co_presenter(proposal, ada, "Bea", "bea@work.example")
        assert invitation.presenter != bea

    def test_accepting_links_the_account_they_already_have(
        self, client, conference, proposal, ada, name
    ):
        user = User.objects.create_user(username="bea", email="bea@example.com")
        EmailAddress.objects.create(
            user=user, email="bea@example.com", verified=True, primary=True
        )
        invitation = name(proposal, ada)
        response = client.post(accept_page(invitation), {"action": "accept"})
        assert response.status_code == 302
        assert Presenter.objects.get(pk=invitation.presenter_id).user == user
        assert User.objects.filter(email="bea@example.com").count() == 1
        link = proposal.session.session_presenters.get(presenter=invitation.presenter)
        assert link.agreed_at is not None and link.confirmed_at is None
        # The proposal is theirs to read and edit now.
        assert client.get(url("detail", proposal)).status_code == 200
        assert list(Proposal.objects.presented_by(user)) == [proposal]

    @pytest.mark.parametrize(
        "answer, standing, on_the_page",
        [
            (reject_proposal, "It was not accepted for this edition.", "Not accepted"),
            (withdraw_proposal, "It has since been withdrawn.", "Withdrawn, and kept"),
        ],
    )
    def test_the_link_still_lets_them_in_after_the_answer(
        self,
        client,
        proposal,
        ada,
        name,
        django_capture_on_commit_callbacks,
        answer,
        standing,
        on_the_page,
    ):
        """They join, and are told where it stands: on the way in, on the
        proposal's page and in the email."""
        invitation = name(proposal, ada)
        answer(proposal)
        mail.outbox.clear()
        with django_capture_on_commit_callbacks(execute=True):
            response = client.post(
                accept_page(invitation), {"action": "accept"}, follow=True
            )
        content = response.content.decode()
        assert standing in content and on_the_page in content
        (message,) = [m for m in mail.outbox if m.to == ["bea@example.com"]]
        assert standing in message.body
        assert "yet to decide" not in message.body

    def test_someone_new_gets_an_account_on_accepting(
        self, client, proposal, ada, name
    ):
        invitation = name(proposal, ada)
        client.post(accept_page(invitation), {"action": "accept"})
        invitation.presenter.refresh_from_db()
        assert invitation.presenter.user.email == "bea@example.com"

    def test_the_proposal_does_not_wait_for_the_answer(self, proposal, ada, name):
        name(proposal, ada)
        proposal.refresh_from_db()
        assert proposal.is_pending

    def test_a_co_presenter_who_accepted_can_name_one_too(
        self, conference, proposal, ada
    ):
        invitation = name_co_presenter(proposal, ada, "Bea", "bea@example.com")
        accept_invitation(invitation)
        bea = invitation.presenter
        second = name_co_presenter(proposal, bea, "Cy", "cy@example.com")
        assert second.named_by == bea

    def test_someone_invited_who_has_not_accepted_cannot(
        self, conference, proposal, ada
    ):
        invitation = name_co_presenter(proposal, ada, "Bea", "bea@example.com")
        with pytest.raises(ProposalError, match="not on this proposal"):
            name_co_presenter(proposal, invitation.presenter, "Cy", "cy@example.com")

    def test_nobody_is_named_twice(self, proposal, ada):
        name_co_presenter(proposal, ada, "Bea", "bea@example.com")
        with pytest.raises(ProposalError, match="already in the proposal"):
            name_co_presenter(proposal, ada, "Bea again", "bea@example.com")

    def test_the_proposer_is_not_named_on_their_own(self, proposal, ada):
        # Even once an organizer took them off the session.
        proposal.session.session_presenters.filter(presenter=ada).delete()
        with pytest.raises(ProposalError, match="already in the proposal"):
            name_co_presenter(proposal, ada, "Ada", "ada@example.com")

    def test_only_while_it_waits_for_an_answer(self, proposal, ada):
        withdraw_proposal(proposal)
        with pytest.raises(ProposalError, match="already withdrawn"):
            name_co_presenter(proposal, ada, "Bea", "bea@example.com")
        assert not Presenter.objects.filter(email="bea@example.com").exists()


@pytest.mark.django_db
class TestWhoIsOnIt:
    def test_the_proposals_page_reads_like_a_sessions(self, client, proposal, ada):
        """The heading and its actions, then tabs: the proposal's details,
        and who presents it with them once someone is named."""
        client.force_login(ada.user)
        content = client.get(url("detail", proposal)).content.decode()
        tabs = re.findall(r'data-bs-target="#(tab-[a-z-]+)"', content)
        # Nobody named and no question answered: the details alone.
        assert tabs == ["tab-details"]
        assert 'id="co-presenters"' not in content
        name_co_presenter(proposal, ada, "Bea", "bea@example.com")
        content = client.get(url("detail", proposal)).content.decode()
        tabs = re.findall(r'data-bs-target="#(tab-[a-z-]+)"', content)
        assert tabs == ["tab-details", "tab-co-presenters"]
        details, others = content.split('id="tab-co-presenters"', 1)
        details = details.split('id="tab-details"', 1)[1]
        assert 'id="description"' in details and "Bea" not in details
        assert 'id="co-presenters"' in others and "Bea" in others
        # Read only: who is named, with nothing to cancel from here.
        assert "Cancel the invitation to" not in others
        # The hooks the tab script reads, so #co-presenters opens the tab.
        assert "js/session-tabs" in content
        assert 'id="session-tabs"' in content
        assert 'data-anchor="co-presenters"' in content

    def test_each_invitation_says_where_it_stands(self, conference, proposal, ada):
        invited = name_co_presenter(proposal, ada, "Bea", "bea@example.com")
        declined = name_co_presenter(proposal, ada, "Cy", "cy@example.com")
        decline_invitation(declined)
        expired = name_co_presenter(proposal, ada, "Di", "di@example.com")
        expired.expires_at = datetime.now(timezone.utc) - timedelta(days=1)
        expired.save()
        accepted = name_co_presenter(proposal, ada, "Eve", "eve@example.com")
        accept_invitation(accepted)
        rows = named_co_presenters(proposal)
        assert [(row.presenter.display_name, row.state) for row in rows] == [
            ("Bea", "Invited"),
            ("Cy", "Declined"),
            ("Di", "Invitation expired"),
            ("Eve", "Accepted"),
        ]
        assert [row.can_take_back for row in rows] == [True, True, True, False]
        assert all(row.invited_by_speaker for row in rows)
        assert invited.is_open
        assert co_presenter_places(proposal) == 0

    def test_the_teams_own_additions_show_once_they_accept(
        self, conference, proposal, ada
    ):
        waiting = make_presenter(conference, display_name="Waiting")
        add_presenter(proposal.session, waiting)
        agreed = make_presenter(conference, display_name="Agreed")
        add_presenter(proposal.session, agreed, agreed_at=datetime.now(timezone.utc))
        gone = make_presenter(conference, display_name="Gone")
        add_presenter(
            proposal.session,
            gone,
            agreed_at=datetime.now(timezone.utc),
            withdrew_at=datetime.now(timezone.utc),
        )
        (row,) = named_co_presenters(proposal)
        assert row.presenter == agreed and row.state == "Accepted"
        assert not row.invited_by_speaker and not row.can_take_back
        # None of them was a speaker's invitation.
        assert co_presenter_places(proposal) == 4

    def test_an_invitation_an_organizer_cancelled_is_the_teams(
        self, conference, proposal, ada
    ):
        invitation = name_co_presenter(proposal, ada, "Bea", "bea@example.com")
        cancel_invitation(invitation)
        assert named_co_presenters(proposal) == []
        assert co_presenter_places(proposal) == 4


@pytest.mark.django_db
class TestTakingBack:
    def test_the_link_stops_working_and_they_come_off(self, conference, proposal, ada):
        invitation = name_co_presenter(proposal, ada, "Bea", "bea@example.com")
        link = proposal.session.session_presenters.get(presenter=invitation.presenter)
        taken_off = take_back_co_presenter(proposal, link.pk, ada, actor=ada.user)
        assert taken_off == invitation.presenter
        assert not SessionPresenter.objects.filter(pk=link.pk).exists()
        with pytest.raises(InvitationError):
            resolve_invitation(signed_invitation_token(invitation), conference)
        assert named_co_presenters(proposal) == []
        # And they can be invited again.
        again = name_co_presenter(proposal, ada, "Bea", "bea@example.com")
        assert again.pk != invitation.pk and again.is_open

    def test_an_accepted_one_is_not_taken_back(self, proposal, ada):
        invitation = name_co_presenter(proposal, ada, "Bea", "bea@example.com")
        accept_invitation(invitation)
        link = proposal.session.session_presenters.get(presenter=invitation.presenter)
        with pytest.raises(ProposalError, match="cannot be cancelled"):
            take_back_co_presenter(proposal, link.pk, ada)
        assert SessionPresenter.objects.filter(pk=link.pk).exists()

    def test_the_proposers_own_link_is_not_one(self, proposal, ada):
        link = proposal.session.session_presenters.get(presenter=ada)
        with pytest.raises(ProposalError, match="cannot be cancelled"):
            take_back_co_presenter(proposal, link.pk, ada)

    def test_only_by_someone_on_it(self, conference, proposal, ada):
        invitation = name_co_presenter(proposal, ada, "Bea", "bea@example.com")
        link = proposal.session.session_presenters.get(presenter=invitation.presenter)
        outsider = make_presenter(conference)
        with pytest.raises(ProposalError, match="not on this proposal"):
            take_back_co_presenter(proposal, link.pk, outsider)

    def test_only_while_it_waits_for_an_answer(self, proposal, ada):
        invitation = name_co_presenter(proposal, ada, "Bea", "bea@example.com")
        link = proposal.session.session_presenters.get(presenter=invitation.presenter)
        withdraw_proposal(proposal)
        with pytest.raises(ProposalError, match="already withdrawn"):
            take_back_co_presenter(proposal, link.pk, ada)


@pytest.mark.django_db
class TestThePendingCap:
    def test_co_presenting_counts_once_accepted(self, conference, proposal, ada):
        invitation = name_co_presenter(proposal, ada, "Bea", "bea@example.com")
        bea = invitation.presenter
        assert pending_proposals(bea).count() == 0
        accept_invitation(invitation)
        assert list(pending_proposals(bea)) == [proposal]
        assert list(pending_proposals(ada)) == [proposal]
        withdraw_from_proposal(proposal, bea)
        assert pending_proposals(bea).count() == 0

    def test_a_co_presenter_at_the_cap_cannot_send_another(
        self, conference, proposal, ada
    ):
        invitation = name_co_presenter(proposal, ada, "Bea", "bea@example.com")
        accept_invitation(invitation)
        bea = invitation.presenter
        for n in range(MAX_PENDING_PROPOSALS - 1):
            session = make_session(conference, title=f"Hers {n}")
            add_presenter(session, bea)
            submit_proposal(bea, session)
        session = make_session(conference, title="One too many")
        add_presenter(session, bea)
        with pytest.raises(ProposalError, match="already on 3 proposals"):
            submit_proposal(bea, session)

    def test_the_form_says_so_instead_of_opening(
        self, client, conference, proposal, ada
    ):
        user = User.objects.create_user(username="bea", email="bea@example.com")
        bea = make_presenter(conference, email="bea@example.com", user=user)
        for n in range(MAX_PENDING_PROPOSALS):
            session = make_session(conference, title=f"Shared {n}")
            add_presenter(session, ada)
            add_presenter(session, bea, agreed_at=datetime.now(timezone.utc))
            # Ada's own cap is not what is tested here.
            Proposal.objects.create(session=session, presenter=ada)
            session.propose()
        client.force_login(user)
        content = client.get(PROPOSE).content.decode()
        assert "You are already on 3 proposals waiting for an answer." in content


@pytest.mark.django_db
class TestTheProposalForm:
    @pytest.fixture
    def sam(self, db):
        return User.objects.create_user(username="sam", email="sam@example.com")

    def test_it_asks_for_co_presenters(self, client, conference, enabled, sam):
        client.force_login(sam)
        content = client.get(PROPOSE).content.decode()
        assert 'name="with-TOTAL_FORMS"' in content
        assert 'name="with-0-name"' in content and 'name="with-0-email"' in content
        assert "You can invite up to 4 people" in content
        assert "js/co-presenter-rows" in content

    def test_not_when_the_edition_allows_none(self, client, conference, enabled, sam):
        enabled.max_co_presenter_invitations = 0
        enabled.save()
        client.force_login(sam)
        content = client.get(PROPOSE).content.decode()
        assert "with-TOTAL_FORMS" not in content
        assert content.count("accordion-item") == 2
        # And rows posted anyway invite nobody.
        client.post(PROPOSE, form_data(conference, [("Bea", "bea@example.com")]))
        assert Proposal.objects.count() == 1
        assert not Invitation.objects.exists()

    def test_signed_out_there_is_nothing_to_fill_in(self, client, conference, enabled):
        assert "with-TOTAL_FORMS" not in client.get(PROPOSE).content.decode()

    def test_sending_it_invites_them(self, client, conference, enabled, sam):
        client.force_login(sam)
        response = client.post(
            PROPOSE,
            form_data(
                conference,
                [("Bea", "bea@example.com"), ("", ""), ("Cy", "cy@example.com")],
            ),
            follow=True,
        )
        proposal = Proposal.objects.get()
        assert proposal.is_pending
        shown = [str(m) for m in response.context["messages"]]
        assert shown[0].endswith("either way. Invitations sent.")
        invitations = Invitation.objects.filter(session=proposal.session)
        assert {i.presenter.email for i in invitations} == {
            "bea@example.com",
            "cy@example.com",
        }
        assert all(i.named_by == proposal.presenter for i in invitations)
        to_them = [m for m in mail.outbox if "to collaborate" in m.body]
        assert sorted(m.to[0] for m in to_them) == [
            "bea@example.com",
            "cy@example.com",
        ]
        assert "by Sam Newcomer." in to_them[0].body
        # The invitation is the only email they get. The copy of the
        # proposal goes to the people on it, and they have not said yes.
        assert any("We have your proposal" in m.subject for m in mail.outbox)
        for address in ("bea@example.com", "cy@example.com"):
            assert len([m for m in mail.outbox if m.to == [address]]) == 1
        # They show as invited on the proposal's page.
        content = client.get(url("detail", proposal)).content.decode()
        assert "Co-presenters" in content and "Invited" in content
        assert "Cancel the invitation to" not in content

    def test_nothing_is_sent_while_the_form_has_errors(
        self, client, conference, enabled, sam
    ):
        client.force_login(sam)
        response = client.post(
            PROPOSE,
            form_data(
                conference,
                [("Bea", "bea@example.com"), ("Cy", "")],
                **{"session-title": ""},
            ),
        )
        assert response.status_code == 200
        assert not Proposal.objects.exists() and not Invitation.objects.exists()
        assert not mail.outbox
        content = response.content.decode()
        assert '1 in "Co-presenters"' in content
        # What they typed is still there.
        assert 'value="bea@example.com"' in content

    def test_only_the_co_presenters_can_be_wrong(
        self, client, conference, enabled, sam
    ):
        client.force_login(sam)
        response = client.post(
            PROPOSE, form_data(conference, [("Bea", "not an address")])
        )
        assert response.context["co_presenter_errors"] == 1
        assert not response.context["session_errors"]
        assert not Proposal.objects.exists()

    def test_their_own_address_and_a_repeat_are_refused(
        self, client, conference, enabled, sam
    ):
        EmailAddress.objects.create(user=sam, email="sam@work.example", verified=True)
        client.force_login(sam)
        response = client.post(
            PROPOSE,
            form_data(
                conference,
                [
                    ("Me", "SAM@example.com"),
                    ("Me again", "sam@work.example"),
                    ("Bea", "bea@example.com"),
                    ("Bea", "Bea@example.com"),
                ],
            ),
        )
        formset = response.context["co_presenter_formset"]
        assert [form.errors.get("email") for form in formset] == [
            ["That is your own address."],
            ["That is your own address."],
            None,
            ["You have already named this address."],
        ]
        assert not Proposal.objects.exists()

    def test_someone_named_who_never_accepted_can_propose(
        self, client, conference, proposal, ada, name
    ):
        """The edition keeps one row per address: theirs is the one they
        were named on, taken over, not a second one."""
        invitation = name(proposal, ada, "B. Ortiz", "bea@example.com")
        bea = User.objects.create_user(username="bea", email="Bea@example.com")
        EmailAddress.objects.create(user=bea, email="Bea@example.com", verified=True)
        client.force_login(bea)
        assert 'value="B. Ortiz"' in client.get(PROPOSE).content.decode()
        response = client.post(
            PROPOSE, form_data(conference, **{"you-display_name": "Bea Ortiz"})
        )
        assert response.status_code == 302
        row = Presenter.objects.get(conference=conference, user=bea)
        assert row.pk == invitation.presenter.pk
        assert (row.display_name, row.email) == ("Bea Ortiz", "bea@example.com")
        # Its web address follows the name they gave, not the one typed.
        assert row.slug == "bea-ortiz"
        assert Proposal.objects.filter(presenter=row).exists()

    def test_an_address_not_verified_takes_no_row_over(
        self, client, conference, proposal, ada, name
    ):
        name(proposal, ada, "B. Ortiz", "bea@example.com")
        eve = User.objects.create_user(username="eve", email="eve@example.com")
        EmailAddress.objects.create(user=eve, email="bea@example.com", verified=False)
        client.force_login(eve)
        assert 'value="B. Ortiz"' not in client.get(PROPOSE).content.decode()

    def test_an_account_that_never_confirmed_the_address_is_told(
        self, client, conference, proposal, ada, name
    ):
        """An account made outside sign-up can hold an address it never
        confirmed: it does not take the row over, and is told what to do."""
        name(proposal, ada, "B. Ortiz", "bea@example.com")
        bea = User.objects.create_user(username="bea", email="Bea@example.com")
        client.force_login(bea)
        # Before the form, so nothing they typed is lost.
        response = client.get(PROPOSE, follow=True)
        assert response.redirect_chain[-1][0] == MINE
        assert "We already have a speaker with your email address." in (
            response.content.decode()
        )
        response = client.post(PROPOSE, form_data(conference), follow=True)
        assert "We already have a speaker with your email address." in (
            response.content.decode()
        )
        assert not Presenter.objects.filter(user=bea).exists()
        assert Proposal.objects.count() == 1

    def test_a_row_taken_over_under_the_same_name_keeps_its_address(
        self, client, conference, proposal, ada, name
    ):
        invitation = name(proposal, ada, "Bea", "bea@example.com")
        slug = invitation.presenter.slug
        bea = User.objects.create_user(username="bea", email="bea@example.com")
        EmailAddress.objects.create(user=bea, email="bea@example.com", verified=True)
        client.force_login(bea)
        client.post(PROPOSE, form_data(conference, **{"you-display_name": "Bea"}))
        assert Presenter.objects.get(user=bea).slug == slug

    def test_a_row_on_the_schedule_keeps_its_name_and_address(
        self, client, conference, enabled
    ):
        """The schedule and its links carry both, so the form does not
        ask for the name."""
        row = make_presenter(
            conference, display_name="Dr Bea", email="bea@example.com", slug="dr-bea"
        )
        session = make_session(conference, kind="TALK", title="Opening")
        add_presenter(session, row)
        session.status = SessionStatus.SCHEDULED
        session.save()
        bea = User.objects.create_user(username="bea", email="bea@example.com")
        EmailAddress.objects.create(user=bea, email="bea@example.com", verified=True)
        client.force_login(bea)
        assert 'name="you-display_name"' not in client.get(PROPOSE).content.decode()
        client.post(PROPOSE, form_data(conference, **{"you-display_name": "Bea"}))
        row = Presenter.objects.get(user=bea)
        assert (row.display_name, row.slug) == ("Dr Bea", "dr-bea")
        assert row.bio_md == "I write tests."

    def test_an_address_somebody_typed_is_kept(self, client, conference, enabled):
        make_presenter(
            conference, display_name="Dr Bea", email="bea@example.com", slug="keynote"
        )
        bea = User.objects.create_user(username="bea", email="bea@example.com")
        EmailAddress.objects.create(user=bea, email="bea@example.com", verified=True)
        client.force_login(bea)
        client.post(PROPOSE, form_data(conference, **{"you-display_name": "Bea"}))
        row = Presenter.objects.get(user=bea)
        assert (row.display_name, row.slug) == ("Bea", "keynote")

    def test_the_row_at_the_accounts_own_address_is_taken_first(
        self, client, conference, enabled
    ):
        zed = User.objects.create_user(username="zed", email="z@example.com")
        for address in ("a@example.com", "z@example.com"):
            EmailAddress.objects.create(user=zed, email=address, verified=True)
        make_presenter(conference, display_name="Aaa", email="a@example.com")
        own = make_presenter(conference, display_name="Zed", email="z@example.com")
        client.force_login(zed)
        client.post(PROPOSE, form_data(conference))
        assert Presenter.objects.get(user=zed).pk == own.pk

    def test_more_rows_than_the_limit_are_refused(
        self, client, conference, enabled, sam
    ):
        enabled.max_co_presenter_invitations = 1
        enabled.save()
        client.force_login(sam)
        response = client.post(
            PROPOSE,
            form_data(conference, [("Bea", "bea@example.com"), ("Cy", "cy@x.org")]),
        )
        assert response.context["co_presenter_formset"].non_form_errors()
        assert "You can invite 1 person" in response.content.decode()
        assert not Proposal.objects.exists()

    def test_one_who_cannot_be_invited_does_not_stop_the_proposal(
        self, client, conference, enabled, sam
    ):
        """Two addresses of one person: the second finds them on it."""
        user = User.objects.create_user(username="bea", email="bea@example.com")
        make_presenter(
            conference, display_name="Bea", email="bea@example.com", user=user
        )
        EmailAddress.objects.create(user=user, email="bea@work.example", verified=True)
        client.force_login(sam)
        response = client.post(
            PROPOSE,
            form_data(
                conference,
                [("Bea", "bea@example.com"), ("B. Work", "bea@work.example")],
            ),
            follow=True,
        )
        proposal = Proposal.objects.get()
        assert Invitation.objects.filter(session=proposal.session).count() == 1
        shown = [str(m) for m in response.context["messages"]]
        assert shown[0].endswith("either way. Invitation sent.")
        assert shown[1].startswith("B. Work was not invited.")
        assert "edit page" not in shown[1]

    def test_someone_proposing_on_invitation_names_one_while_the_call_is_closed(
        self, client, conference, sam
    ):
        """And the one named joins that proposal, with no form of their own."""
        make_settings(conference)
        presenter = make_presenter(conference, user=sam, email=sam.email)
        make_invitation(presenter, accepted_at=datetime.now(timezone.utc))
        client.force_login(sam)
        client.post(PROPOSE, form_data(conference, [("Bea", "bea@example.com")]))
        proposal = Proposal.objects.get()
        invitation = Invitation.objects.get(session=proposal.session)
        client.logout()
        client.post(accept_page(invitation), {"action": "accept"})
        bea = invitation.presenter
        bea.refresh_from_db()
        assert list(Proposal.objects.presented_by(bea.user)) == [proposal]
        assert may_propose(conference, bea.user) is False
        assert client.get(url("detail", proposal)).status_code == 200
        assert client.post(PROPOSE, form_data(conference)).status_code == 403


@pytest.mark.django_db
class TestTheEditPage:
    def test_it_lists_them_and_offers_to_invite(self, client, proposal, ada):
        invitation = name_co_presenter(proposal, ada, "Bea", "bea@example.com")
        link = proposal.session.session_presenters.get(presenter=invitation.presenter)
        client.force_login(ada.user)
        content = client.get(url("edit", proposal)).content.decode()
        assert "Bea" in content and "Invited" in content
        assert url("co_presenter_take_back", proposal, link.pk) in content
        assert 'aria-label="Cancel the invitation to Bea"' in content
        assert url("co_presenter_invite", proposal) in content
        assert 'name="with-email"' in content

    def test_details_and_co_presenters_are_two_tabs(self, client, proposal, ada):
        """The form and its one Save on the first; who presents it with
        them, and the invitation, on the second."""
        name_co_presenter(proposal, ada, "Bea", "bea@example.com")
        client.force_login(ada.user)
        content = client.get(url("edit", proposal)).content.decode()
        tabs = re.findall(r'data-bs-target="#(tab-[a-z-]+)"', content)
        assert tabs == ["tab-details", "tab-co-presenters"]
        details, others = content.split('id="tab-co-presenters"', 1)
        details = details.split('id="tab-details"', 1)[1]
        assert 'name="session-title"' in details
        assert 'name="with-email"' not in details
        assert 'name="with-email"' in others and "Bea" in others
        assert 'name="session-title"' not in others
        # One Save, with the details: the rest act on their own.
        assert len(re.findall(r"<button[^>]*>\s*Save\s*</button>", content)) == 1
        assert re.search(r"<button[^>]*>\s*Save\s*</button>", details)
        # A link to #co-presenters opens the second tab.
        assert "js/session-tabs" in content
        assert 'id="session-tabs"' in content
        assert 'data-anchor="co-presenters"' in content
        assert 'id="co-presenters"' in others

    def test_taking_one_back_returns_to_the_co_presenters_tab(
        self, client, proposal, ada
    ):
        invitation = name_co_presenter(proposal, ada, "Bea", "bea@example.com")
        link = proposal.session.session_presenters.get(presenter=invitation.presenter)
        client.force_login(ada.user)
        response = client.post(url("co_presenter_take_back", proposal, link.pk))
        assert response.url == url("edit", proposal) + "#co-presenters"

    def test_at_the_limit_it_says_who_to_ask(self, client, enabled, proposal, ada):
        enabled.max_co_presenter_invitations = 1
        enabled.save()
        name_co_presenter(proposal, ada, "Bea", "bea@example.com")
        client.force_login(ada.user)
        content = client.get(url("edit", proposal)).content.decode()
        assert "can invite 1 co-presenter, and you have" in content
        assert 'name="with-email"' not in content

    def test_an_edition_that_allows_none_shows_nothing(
        self, client, enabled, proposal, ada
    ):
        enabled.max_co_presenter_invitations = 0
        enabled.save()
        client.force_login(ada.user)
        content = client.get(url("edit", proposal)).content.decode()
        assert 'id="co-presenters"' not in content
        # Nothing to put on a second tab, so Details is the only one, as
        # on the proposal's own page.
        tabs = re.findall(r'data-bs-target="#(tab-[a-z-]+)"', content)
        assert tabs == ["tab-details"]
        assert 'name="session-title"' in content

    def test_a_withdrawn_proposal_does_not_offer_it(self, client, proposal, ada):
        withdraw_proposal(proposal)
        client.force_login(ada.user)
        response = client.get(url("edit", proposal))
        assert "co_presenter_form" not in response.context
        assert 'id="co-presenters"' not in response.content.decode()

    def test_inviting_from_it(self, client, proposal, ada):
        client.force_login(ada.user)
        response = client.post(
            url("co_presenter_invite", proposal),
            {"with-name": "Bea", "with-email": "bea@example.com"},
            follow=True,
        )
        # Back on the tab they sent it from.
        assert response.redirect_chain[-1][0] == url("edit", proposal) + (
            "#co-presenters"
        )
        assert "Invitation sent." in response.content.decode()
        (message,) = [m for m in mail.outbox if m.to == ["bea@example.com"]]
        assert "by Ada." in message.body

    def test_their_own_addresses_are_refused(self, client, proposal, ada):
        EmailAddress.objects.create(
            user=ada.user, email="ada@work.example", verified=False
        )
        client.force_login(ada.user)
        for own in (ada.email.upper(), "ada@work.example"):
            response = client.post(
                url("co_presenter_invite", proposal),
                {"with-name": "Me", "with-email": own},
                follow=True,
            )
            assert "That is your own address." in response.content.decode()
            # A refusal comes back to the tab the form is on.
            assert response.redirect_chain[-1][0] == url("edit", proposal) + (
                "#co-presenters"
            )
        assert not Invitation.objects.filter(session=proposal.session).exists()
        assert proposal.session.session_presenters.count() == 1

    def test_a_name_and_an_address_are_both_needed(self, client, proposal, ada):
        client.force_login(ada.user)
        response = client.post(
            url("co_presenter_invite", proposal), {"with-name": "Bea"}, follow=True
        )
        assert "name and a valid email address" in response.content.decode()
        assert response.redirect_chain[-1][0] == url("edit", proposal) + (
            "#co-presenters"
        )
        assert not Invitation.objects.exists()

    def test_a_refusal_is_said_on_the_page(self, client, proposal, ada):
        name_co_presenter(proposal, ada, "Bea", "bea@example.com")
        client.force_login(ada.user)
        response = client.post(
            url("co_presenter_invite", proposal),
            {"with-name": "Bea", "with-email": "bea@example.com"},
            follow=True,
        )
        assert "This speaker is already in the proposal." in response.content.decode()

    def test_a_stranger_invites_nobody(self, client, proposal):
        client.force_login(User.objects.create_user(username="sam"))
        response = client.post(
            url("co_presenter_invite", proposal),
            {"with-name": "Bea", "with-email": "bea@example.com"},
        )
        assert response.status_code == 404
        assert not Invitation.objects.exists()

    def test_taking_one_back_from_it(self, client, proposal, ada):
        invitation = name_co_presenter(proposal, ada, "Bea", "bea@example.com")
        link = proposal.session.session_presenters.get(presenter=invitation.presenter)
        client.force_login(ada.user)
        take_back = url("co_presenter_take_back", proposal, link.pk)
        response = client.post(take_back, follow=True)
        assert "Invitation cancelled." in response.content.decode()
        assert not SessionPresenter.objects.filter(pk=link.pk).exists()
        # A second click finds nothing to take back.
        response = client.post(take_back, follow=True)
        assert "That invitation cannot be cancelled." in response.content.decode()

    def test_the_page_costs_the_same_however_many_are_named(
        self, client, proposal, ada
    ):
        client.force_login(ada.user)
        name_co_presenter(proposal, ada, "Bea", "bea@example.com")
        counts = []
        for extra in (("Cy", "cy@example.com"), ("Di", "di@example.com")):
            for page in ("detail", "edit"):
                with CaptureQueriesContext(connection) as queries:
                    client.get(url(page, proposal))
                counts.append((page, len(queries)))
            name_co_presenter(proposal, ada, *extra)
        assert counts[0] == counts[2] and counts[1] == counts[3]


@pytest.mark.parametrize(
    "name, slug, derived",
    [
        ("Dr Bea", "dr-bea", True),
        ("!!!", "presenter", True),
        ("Dr Bea", "keynote", False),
        ("Dr Bea", "dr-bea-keynote", False),
        # A number on the end is somebody's to choose, so it is kept.
        ("Dr Bea", "dr-bea-7", False),
        ("Dr Bea", "dr-bea-2026", False),
    ],
)
def test_a_web_address_made_from_the_name_is_told_from_a_typed_one(name, slug, derived):
    assert Presenter(display_name=name, slug=slug).slug_came_from(name) is derived


def test_the_formset_offers_one_row_and_no_more_than_the_limit():
    formset = co_presenter_formset(3)(prefix="with")
    assert len(formset.forms) == 1 and formset.max_num == 3


@pytest.mark.django_db
def test_an_organizer_resending_keeps_who_named_them(proposal, ada, send):
    invitation = name_co_presenter(proposal, ada, "Bea", "bea@example.com")
    mail.outbox.clear()
    send(Invitation.objects.get(pk=invitation.pk))
    assert "by Ada." in mail.outbox[0].body
