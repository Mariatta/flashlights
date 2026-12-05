"""Organizers cancel a session and bring it back: what leaves the program,
who is told, and what happens to its checklist and its slot."""

from datetime import datetime, timedelta, timezone

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from pytest_django.asserts import assertRedirects

from common.models import SentEmail
from speakers.checklists import add_adhoc_item, block_item, complete_item, skip_item
from speakers.constants import (
    AutoRule,
    ItemOwner,
    ItemStatus,
    ProgramVisibility,
    SessionStatus,
)
from speakers.emails import (
    ADDED_TO_SESSION_TEMPLATE,
    SESSION_CANCELLED_TEMPLATE,
    SESSION_RESTORED_TEMPLATE,
    presenter_email_context,
    signed_invitation_token,
)
from speakers.feeds import presenter_feed_token
from speakers.models import (
    ActivityLog,
    InvitationStatus,
    PublishedSlot,
    ScheduleSlot,
    SpeakerSettings,
)
from speakers.public import public_program
from speakers.reminders import send_checklist_digests
from speakers.rules import evaluate_items
from speakers.services import (
    InvitationError,
    SessionError,
    accept_invitation,
    cancel_session,
    presenter_added_to_session,
    remove_presenter,
    restore_session,
    send_invitation,
)
from speakers.tasks import (
    send_session_cancelled_email_task,
    send_session_restored_email_task,
)

from .factories import (
    add_presenter,
    make_invitation,
    make_presenter,
    make_proposal,
    make_published_slot,
    make_room,
    make_session,
    make_settings,
    make_slot,
)

T0 = datetime(2026, 12, 5, 14, 0, tzinfo=timezone.utc)
FEED = reverse("speakers:schedule_feed")


@pytest.fixture
def enabled(conference):
    return make_settings(conference, program_visibility=ProgramVisibility.PUBLISHED)


@pytest.fixture
def organizer(db, grant_organizer):
    return grant_organizer(
        User.objects.create_user(username="organizer", email="org@example.com")
    )


@pytest.fixture
def run(django_capture_on_commit_callbacks):
    """Call a service and run its commit hooks, so its emails go out."""

    def _run(service, *args, **kwargs):
        with django_capture_on_commit_callbacks(execute=True):
            return service(*args, **kwargs)

    return _run


def confirmed_session(conference, title="Django 101", speakers=("Ada",)):
    """A confirmed session with its speakers, each confirmed on it."""
    session = make_session(conference, title=title, kind="PANEL")
    for name in speakers:
        add_presenter(
            session,
            make_presenter(
                conference, display_name=name, email=f"{name.lower()}@example.com"
            ),
            confirmed=True,
        )
    session.confirm()
    return session


def published_session(conference, room=None, **kwargs):
    """On the public schedule: a slot, its published copy, and public."""
    session = confirmed_session(conference, **kwargs)
    make_slot(session, room=room, start_utc=T0)
    make_published_slot(session)
    session.schedule()
    session.publish()
    return session


def item_for(session, title, presenter=None, **kwargs):
    return add_adhoc_item(
        session.conference,
        title,
        ItemOwner.SPEAKER,
        presenter=presenter,
        session=session,
        **kwargs,
    )


def cancel_url(session):
    return reverse("speakers:session_cancel", args=[session.slug])


def restore_url(session):
    return reverse("speakers:session_restore", args=[session.slug])


@pytest.mark.django_db
class TestCancelSession:
    def test_it_leaves_the_program_and_closes_its_checklist(
        self, conference, enabled, organizer, run
    ):
        session = published_session(conference, speakers=("Ada", "Grace"))
        ada = session.session_presenters.first().presenter
        todo = item_for(session, "Send your slides", presenter=ada)
        done = item_for(session, "Sign", presenter=ada)
        complete_item(done)
        team_item = item_for(session, "Book the room")
        other = confirmed_session(conference, title="Another", speakers=("Zed",))
        untouched = item_for(other, "Elsewhere")
        mail.outbox.clear()

        entry = run(cancel_session, session, actor=organizer, reason="Speaker is ill")

        session.refresh_from_db()
        assert session.status == SessionStatus.CANCELLED
        assert session.is_public is False
        assert session not in public_program(conference)
        for item in (todo, done, team_item, untouched):
            item.refresh_from_db()
        assert todo.status == ItemStatus.SKIPPED
        assert team_item.status == ItemStatus.SKIPPED
        assert done.status == ItemStatus.DONE
        assert untouched.status == ItemStatus.TODO
        assert entry.action == "session.cancelled"
        assert entry.actor == organizer and entry.message == "Speaker is ill"
        assert entry.data["skipped_item_ids"] == [todo.pk, team_item.pk]
        assert entry.data["previous_status"] == SessionStatus.PUBLISHED
        assert entry.data["was_public"] is True
        assert entry.data["emailed"] == 2
        # The slot stays as a record.
        assert ScheduleSlot.objects.filter(session=session).exists()
        assert sorted(m.to[0] for m in mail.outbox) == [
            "ada@example.com",
            "grace@example.com",
        ]

    def test_the_feeds_say_cancelled(self, client, conference, enabled, organizer):
        session = published_session(conference, title="Called off")
        presenter = session.session_presenters.get().presenter
        assert "Called off" in client.get(FEED).content.decode()
        cancel_session(session, actor=organizer)
        assert "Called off" not in client.get(FEED).content.decode()
        personal = client.get(
            reverse("speakers:presenter_feed", args=[presenter_feed_token(presenter)])
        ).content.decode()
        assert "Called off" in personal and "STATUS:CANCELLED" in personal

    def test_the_email_carries_the_note_and_not_the_reason(
        self, conference, enabled, organizer, run
    ):
        SpeakerSettings.objects.filter(conference=conference).update(
            organizers_email="team@example.com"
        )
        session = confirmed_session(conference)
        mail.outbox.clear()
        run(
            cancel_session,
            session,
            actor=organizer,
            reason="Double booked the room",
            note="We are **so sorry** about this.",
        )
        (message,) = mail.outbox
        assert message.to == ["ada@example.com"]
        assert message.reply_to == ["team@example.com"]
        assert "Your session was cancelled: Django 101" in message.subject
        assert "has been cancelled" in message.body
        assert "A note from the organizing team" in message.body
        assert "so sorry" in message.body
        assert "Double booked" not in message.body
        assert "/speakers/me/" in message.body
        record = SentEmail.objects.get(template=SESSION_CANCELLED_TEMPLATE)
        assert record.context_digest["session"] == session.pk

    def test_without_a_note_the_email_has_no_note_line(
        self, conference, enabled, organizer, run
    ):
        session = confirmed_session(conference)
        mail.outbox.clear()
        run(cancel_session, session, actor=organizer)
        assert "A note from the organizing team" not in mail.outbox[0].body

    def test_only_speakers_who_said_yes_are_told(
        self, conference, enabled, organizer, run
    ):
        session = confirmed_session(conference)
        add_presenter(session, make_presenter(conference, email="notyet@example.com"))
        mail.outbox.clear()
        entry = run(cancel_session, session, actor=organizer)
        assert [m.to for m in mail.outbox] == [["ada@example.com"]]
        assert entry.data["emailed"] == 1

    def test_quietly_when_asked(self, conference, enabled, organizer, run):
        session = confirmed_session(conference)
        mail.outbox.clear()
        entry = run(cancel_session, session, actor=organizer, notify=False)
        assert mail.outbox == []
        assert entry.data["emailed"] == 0

    def test_refused_twice_and_for_a_proposal(self, conference, enabled, organizer):
        session = confirmed_session(conference)
        cancel_session(session, actor=organizer)
        with pytest.raises(SessionError, match="already cancelled"):
            cancel_session(session, actor=organizer)
        proposed = make_session(conference, status=SessionStatus.PROPOSED)
        with pytest.raises(SessionError, match="still a proposal"):
            cancel_session(proposed, actor=organizer)
        assert ActivityLog.objects.filter(action="session.cancelled").count() == 1

    def test_a_second_request_for_the_same_session_is_refused(
        self, conference, enabled, organizer
    ):
        """A double click: both requests loaded the session before either
        cancelled it. The second must not write a cancellation that skipped
        nothing, which a restore would then read."""
        session = confirmed_session(conference)
        item = item_for(session, "Send your slides")
        second = type(session).objects.get(pk=session.pk)
        cancel_session(session, actor=organizer)
        with pytest.raises(SessionError, match="already cancelled"):
            cancel_session(second, actor=organizer)
        (entry,) = ActivityLog.for_target(session).filter(action="session.cancelled")
        assert entry.data["skipped_item_ids"] == [item.pk]

    def test_the_status_is_checked_with_the_row_locked(
        self, conference, enabled, organizer
    ):
        session = confirmed_session(conference)
        with CaptureQueriesContext(connection) as queries:
            cancel_session(session, actor=organizer)
        with CaptureQueriesContext(connection) as again:
            restore_session(session, actor=organizer)
        for captured in (queries, again):
            locks = [q["sql"] for q in captured if "FOR UPDATE" in q["sql"]]
            assert len(locks) == 1 and 'FROM "speakers_session"' in locks[0]

    def test_a_waiting_or_automatic_item_is_skipped_too(
        self, conference, enabled, organizer
    ):
        session = confirmed_session(conference)
        waiting = item_for(session, "Later")
        automatic = item_for(session, "Scheduled")
        type(waiting).objects.filter(pk=waiting.pk).update(is_waiting=True)
        type(automatic).objects.filter(pk=automatic.pk).update(
            auto_complete_rule=AutoRule.SESSION_SCHEDULED
        )
        cancel_session(session, actor=organizer)
        waiting.refresh_from_db()
        automatic.refresh_from_db()
        assert waiting.status == ItemStatus.SKIPPED
        assert automatic.status == ItemStatus.SKIPPED

    def test_the_cost_does_not_grow_with_the_speakers(
        self, conference, enabled, organizer
    ):
        """One read for the speakers, however many there are."""
        counts = []
        for names in (("Ada",), ("Bea", "Cy", "Di")):
            session = confirmed_session(conference, title=names[0], speakers=names)
            with CaptureQueriesContext(connection) as queries:
                cancel_session(session, actor=organizer)
            counts.append(len(queries))
        assert counts[0] == counts[1]


@pytest.mark.django_db
class TestOpenInvitation:
    """Someone invited who has not answered when the session is cancelled."""

    @pytest.fixture
    def invitation(self, conference, enabled):
        session = make_session(conference, title="Invited", kind="PANEL")
        presenter = make_presenter(conference, email="late@example.com")
        add_presenter(session, presenter)
        invitation = make_invitation(presenter, session)
        send_invitation(invitation)
        return invitation

    def url(self, invitation):
        return reverse(
            "speakers:invitation", args=[signed_invitation_token(invitation)]
        )

    def test_the_link_says_the_session_is_cancelled(
        self, client, invitation, organizer
    ):
        cancel_session(invitation.session, actor=organizer)
        url = self.url(invitation)
        page = client.get(url)
        assert 'data-reason="session_cancelled"' in page.content.decode()
        assert "has been cancelled" in page.content.decode()
        page = client.post(url, {"action": "accept"})
        assert 'data-reason="session_cancelled"' in page.content.decode()
        invitation.refresh_from_db()
        # Still open and unanswered: nobody was confirmed on a session
        # that is off.
        assert invitation.status == InvitationStatus.SENT
        assert invitation.opened_at is None
        link = invitation.session.session_presenters.get()
        assert link.confirmed_at is None
        assert not mail.outbox[1:]

    def test_accepting_is_refused_whoever_calls(self, invitation, organizer):
        cancel_session(invitation.session, actor=organizer)
        with pytest.raises(InvitationError, match="session_cancelled"):
            accept_invitation(invitation)
        assert invitation.session.session_presenters.get().confirmed_at is None

    def test_accepting_sees_a_cancellation_made_since_it_was_loaded(
        self, invitation, organizer
    ):
        """The page loaded the invitation, then the session was cancelled
        by another request: the acceptance reads the session again, with
        its row locked, and is refused."""
        stale = type(invitation).objects.select_related("session").get(pk=invitation.pk)
        assert stale.session.status == SessionStatus.INVITED
        cancel_session(invitation.session, actor=organizer)
        with CaptureQueriesContext(connection) as queries:
            with pytest.raises(InvitationError, match="session_cancelled"):
                accept_invitation(stale)
        assert any(
            "FOR UPDATE" in q["sql"] and 'FROM "speakers_session"' in q["sql"]
            for q in queries
        )
        assert invitation.session.session_presenters.get().confirmed_at is None

    def test_the_link_works_again_once_restored(self, client, invitation, organizer):
        cancel_session(invitation.session, actor=organizer)
        restore_session(invitation.session, actor=organizer)
        response = client.post(self.url(invitation), {"action": "accept"})
        assertRedirects(
            response, reverse("speakers:index"), fetch_redirect_response=False
        )
        assert invitation.session.session_presenters.get().confirmed_at is not None


@pytest.mark.django_db
class TestGeneralInvitation:
    """An invitation to the event as a whole, accepted while one of the
    presenter's sessions is cancelled."""

    @pytest.fixture
    def off(self, conference, enabled, organizer):
        """Ada is on two sessions, one of them cancelled, and is invited
        to the event in general."""
        ada = make_presenter(conference, display_name="Ada", email="ada@example.com")
        off = make_session(conference, title="Off", kind="PANEL")
        on = make_session(conference, title="On", kind="PANEL")
        add_presenter(off, ada)
        add_presenter(on, ada)
        cancel_session(off, actor=organizer)
        invitation = make_invitation(ada)
        send_invitation(invitation)
        return off, on, invitation

    def test_accepting_does_not_reach_the_cancelled_session(self, off):
        off, on, invitation = off
        with CaptureQueriesContext(connection) as queries:
            accept_invitation(invitation)
        # Every session it might confirm them on is locked first.
        assert any(
            "FOR UPDATE" in q["sql"] and 'FROM "speakers_session"' in q["sql"]
            for q in queries
        )
        assert on.session_presenters.get().confirmed_at is not None
        assert off.session_presenters.get().confirmed_at is None
        on.refresh_from_db()
        off.refresh_from_db()
        assert on.status == SessionStatus.CONFIRMED
        assert off.status == SessionStatus.CANCELLED

    def test_restoring_confirms_them_then(self, off, organizer, run):
        off, _, invitation = off
        accept_invitation(invitation)
        mail.outbox.clear()
        entry = run(restore_session, off, actor=organizer)
        off.refresh_from_db()
        assert off.session_presenters.get().confirmed_at is not None
        assert off.status == SessionStatus.CONFIRMED
        # They were never told it was off, so not that it is back: the
        # email is the one for being confirmed on a session.
        assert entry.data["emailed"] == 0
        assert entry.data["confirmed_presenter_ids"] == [invitation.presenter_id]
        (message,) = mail.outbox
        assert "back on" not in message.subject
        assert SentEmail.objects.filter(template=ADDED_TO_SESSION_TEMPLATE).exists()

    def test_the_page_says_who_was_confirmed_by_the_restore(
        self, client, off, organizer
    ):
        off, _, invitation = off
        accept_invitation(invitation)
        client.force_login(organizer)
        page = client.post(restore_url(off), follow=True).content.decode()
        assert "0 speaker(s) are being emailed" in page
        assert "1 presenter(s) who had accepted the event in general" in page
        assert "are now confirmed on it" in page

    def test_a_session_a_rule_already_confirmed_is_not_confirmed_twice(
        self, conference, off, organizer
    ):
        """The restore ticks a required automatic item, which confirms the
        session, and then reaches a presenter whose general acceptance had
        skipped it. That second step must not confirm it again."""
        _, _, invitation = off
        late = confirmed_session(conference, title="Late", speakers=("Grace",))
        make_slot(late, start_utc=T0)
        item = item_for(late, "Session scheduled")
        type(item).objects.filter(pk=item.pk).update(
            is_required=True, auto_complete_rule=AutoRule.SESSION_SCHEDULED
        )
        cancel_session(late, actor=organizer, notify=False)
        add_presenter(late, invitation.presenter, is_required=False)
        accept_invitation(invitation)
        make_published_slot(late)

        entry = restore_session(late, actor=organizer, notify=False)

        assert entry.data["confirmed_presenter_ids"] == [invitation.presenter_id]
        actions = list(ActivityLog.for_target(late).values_list("action", flat=True))
        assert actions.count("session.confirmed") == 1
        assert "session.confirm_blocked" not in actions

    def test_added_to_a_cancelled_session_after_accepting(
        self, conference, off, organizer
    ):
        """The other way round: accepted first, then put on a session that
        is off. Confirmed when it is restored, not before."""
        _, _, invitation = off
        accept_invitation(invitation)
        late = make_session(conference, title="Late", kind="PANEL")
        cancel_session(late, actor=organizer)
        link = add_presenter(late, invitation.presenter)
        assert presenter_added_to_session(link, actor=organizer) is False
        link.refresh_from_db()
        assert link.confirmed_at is None
        restore_session(late, actor=organizer)
        link.refresh_from_db()
        assert link.confirmed_at is not None


@pytest.mark.django_db
class TestRemovedAndAddedBack:
    """Removing a presenter closes their open items for the session. Put
    back and confirmed, they get those items again."""

    def test_their_items_open_again_once_they_are_confirmed(
        self, conference, enabled, organizer
    ):
        session = confirmed_session(conference, speakers=("Ada", "Grace"))
        ada = session.session_presenters.get(presenter__display_name="Ada").presenter
        todo = item_for(session, "Send your slides", presenter=ada)
        waiting = item_for(session, "Sign the release", presenter=ada)
        block_item(waiting, "waiting on legal")
        done = item_for(session, "Pick a title", presenter=ada)
        complete_item(done)
        by_hand = item_for(session, "Not needed", presenter=ada)
        skip_item(by_hand)

        skipped = remove_presenter(session.session_presenters.get(presenter=ada))
        assert skipped == [todo.pk, waiting.pk]
        add_presenter(session, ada)
        todo.refresh_from_db()
        # Not yet: they have not said yes to being back on it.
        assert todo.status == ItemStatus.SKIPPED
        invitation = make_invitation(ada, session)
        send_invitation(invitation)
        accept_invitation(invitation)

        for item in (todo, waiting, done, by_hand):
            item.refresh_from_db()
        assert todo.status == ItemStatus.TODO
        assert waiting.status == ItemStatus.BLOCKED
        assert waiting.note == "waiting on legal"
        assert done.status == ItemStatus.DONE
        # Skipped before the removal, so not the removal's to reopen.
        assert by_hand.status == ItemStatus.SKIPPED

    def test_a_reopened_item_that_ticks_itself_confirms_the_session_once(
        self, conference, enabled, organizer
    ):
        """Ada's required automatic item is reopened as she accepts, its
        rule holds, and ticking it confirms the session. The acceptance
        must see that, not confirm from its own stale copy."""
        session = make_session(conference, title="Twice", kind="PANEL")
        ada = make_presenter(conference, display_name="Ada", email="ada@example.com")
        grace = make_presenter(conference, display_name="Bea", email="bea@example.com")
        add_presenter(session, ada, confirmed=True)
        add_presenter(session, grace)
        item = item_for(session, "Session scheduled", presenter=ada)
        type(item).objects.filter(pk=item.pk).update(
            is_required=True, auto_complete_rule=AutoRule.SESSION_SCHEDULED
        )
        remove_presenter(session.session_presenters.get(presenter=ada))
        make_slot(session, start_utc=T0)
        make_published_slot(session)
        add_presenter(session, ada)
        for presenter in (grace, ada):
            invitation = make_invitation(presenter, session)
            send_invitation(invitation)
            accept_invitation(invitation)

        item.refresh_from_db()
        session.refresh_from_db()
        assert item.status == ItemStatus.DONE
        assert session.status == SessionStatus.CONFIRMED
        actions = list(ActivityLog.for_target(session).values_list("action", flat=True))
        assert actions.count("session.confirmed") == 1
        assert "session.confirm_blocked" not in actions

    def test_only_their_own_removal_counts(self, conference, enabled, organizer):
        """Someone else taken off the session later does not hide it."""
        session = confirmed_session(conference, speakers=("Ada", "Grace"))
        ada = session.session_presenters.get(presenter__display_name="Ada").presenter
        item = item_for(session, "Send your slides", presenter=ada)
        remove_presenter(session.session_presenters.get(presenter=ada))
        remove_presenter(session.session_presenters.get())
        add_presenter(session, ada)
        invitation = make_invitation(ada, session)
        send_invitation(invitation)
        accept_invitation(invitation)
        item.refresh_from_db()
        assert item.status == ItemStatus.TODO

    def test_removed_while_cancelled_and_added_back_after_the_restore(
        self, conference, enabled, organizer
    ):
        """The cancellation had already closed their items, so the removal
        skipped none itself, and the restore left them closed. They still
        come back when the presenter does."""
        session = confirmed_session(conference, speakers=("Ada", "Grace"))
        ada = session.session_presenters.get(presenter__display_name="Ada").presenter
        todo = item_for(session, "Send your slides", presenter=ada)
        waiting = item_for(session, "Sign the release", presenter=ada)
        block_item(waiting, "waiting on legal")
        by_hand = item_for(session, "Not needed", presenter=ada)
        skip_item(by_hand)
        cancel_session(session, actor=organizer)
        assert remove_presenter(session.session_presenters.get(presenter=ada)) == []
        restore_session(session, actor=organizer)
        todo.refresh_from_db()
        assert todo.status == ItemStatus.SKIPPED

        add_presenter(session, ada)
        invitation = make_invitation(ada, session)
        send_invitation(invitation)
        accept_invitation(invitation)

        for item in (todo, waiting, by_hand):
            item.refresh_from_db()
        assert todo.status == ItemStatus.TODO
        assert waiting.status == ItemStatus.BLOCKED
        assert by_hand.status == ItemStatus.SKIPPED

    def test_an_item_the_restore_gave_back_and_someone_then_skipped_stays_skipped(
        self, conference, enabled, organizer
    ):
        """Removed and added back while the session is cancelled: the
        restore reopens their items. One an organizer skips after that is
        not reopened again when the presenter accepts."""
        session = confirmed_session(conference, speakers=("Ada", "Grace"))
        ada = session.session_presenters.get(presenter__display_name="Ada").presenter
        dropped = item_for(session, "Send your slides", presenter=ada)
        kept = item_for(session, "Sign the release", presenter=ada)
        cancel_session(session, actor=organizer)
        remove_presenter(session.session_presenters.get(presenter=ada))
        add_presenter(session, ada)
        entry = restore_session(session, actor=organizer)
        assert entry.data["reopened_item_ids"] == [dropped.pk, kept.pk]
        dropped.refresh_from_db()
        skip_item(dropped)

        invitation = make_invitation(ada, session)
        send_invitation(invitation)
        accept_invitation(invitation)

        dropped.refresh_from_db()
        kept.refresh_from_db()
        assert dropped.status == ItemStatus.SKIPPED
        assert kept.status == ItemStatus.TODO

    def test_removed_from_a_session_cancelled_by_hand(
        self, conference, enabled, organizer
    ):
        """No cancellation on record: nothing to list, and nothing breaks."""
        session = confirmed_session(conference)
        link = session.session_presenters.get()
        session.cancel()
        assert remove_presenter(link) == []
        entry = ActivityLog.for_target(session).get(action="session.presenter_removed")
        assert entry.data["skipped_item_ids"] == []

    def test_someone_never_removed_gets_nothing_reopened(
        self, conference, enabled, organizer
    ):
        session = make_session(conference, title="Fresh", kind="PANEL")
        ada = make_presenter(conference, email="ada@example.com")
        add_presenter(session, ada)
        item = item_for(session, "Not needed", presenter=ada)
        skip_item(item)
        invitation = make_invitation(ada, session)
        send_invitation(invitation)
        accept_invitation(invitation)
        item.refresh_from_db()
        assert item.status == ItemStatus.SKIPPED


@pytest.mark.django_db
class TestReminders:
    def test_nobody_is_chased_for_a_cancelled_session(
        self, conference, enabled, organizer
    ):
        """Cancelling skips the open items; one opened by hand afterwards
        is still left out of the digest."""
        session = confirmed_session(conference)
        ada = session.session_presenters.get().presenter
        due = (datetime.now(tz=timezone.utc) + timedelta(days=3)).date()
        item = item_for(session, "Send your slides", presenter=ada, due_date=due)
        mail.outbox.clear()
        assert send_checklist_digests(conference) == 1
        cancel_session(session, actor=organizer, notify=False)
        type(item).objects.filter(pk=item.pk).update(status=ItemStatus.TODO)
        type(item).objects.filter(pk=item.pk).first().reminders.all().delete()
        mail.outbox.clear()
        assert send_checklist_digests(conference) == 0
        assert mail.outbox == []


@pytest.mark.django_db
class TestRestoreSession:
    def test_back_to_confirmed_with_its_items_and_an_email(
        self, conference, enabled, organizer, run
    ):
        session = confirmed_session(conference)
        ada = session.session_presenters.get().presenter
        todo = item_for(session, "Send your slides", presenter=ada)
        by_hand = item_for(session, "Not needed", presenter=ada)
        skip_item(by_hand)
        cancel_session(session, actor=organizer)
        mail.outbox.clear()

        entry = run(restore_session, session, actor=organizer)

        session.refresh_from_db()
        assert session.status == SessionStatus.CONFIRMED
        assert session.is_public is False
        todo.refresh_from_db()
        by_hand.refresh_from_db()
        assert todo.status == ItemStatus.TODO
        # Skipped before the cancellation, so not the cancellation's to reopen.
        assert by_hand.status == ItemStatus.SKIPPED
        assert entry.action == "session.restored" and entry.actor == organizer
        assert entry.data == {
            "reopened_item_ids": [todo.pk],
            "confirmed_presenter_ids": [],
            "slot_dropped": False,
            "published_time_removed": False,
            "emailed": 1,
        }
        (message,) = mail.outbox
        assert message.to == ["ada@example.com"]
        assert "Your session is back on: Django 101" in message.subject
        assert "back on the program" in message.body
        assert "not scheduled yet" not in message.body
        assert "are open again" in message.body
        assert f"/speakers/me/sessions/{session.slug}/" in message.body
        assert SentEmail.objects.filter(template=SESSION_RESTORED_TEMPLATE).exists()

    def test_nobody_is_told_it_is_back_who_was_not_told_it_was_off(
        self, conference, enabled, organizer, run
    ):
        """Cancelled quietly, or by hand in the admin with no entry."""
        quiet = confirmed_session(conference, title="Quiet")
        cancel_session(quiet, actor=organizer, notify=False)
        by_hand = confirmed_session(conference, title="By hand", speakers=("Bea",))
        by_hand.cancel()
        mail.outbox.clear()
        for session in (quiet, by_hand):
            entry = run(restore_session, session, actor=organizer)
            assert entry.data["emailed"] == 0
        assert mail.outbox == []

    def test_only_a_cancelled_session(self, conference, enabled, organizer):
        session = confirmed_session(conference)
        with pytest.raises(SessionError, match="Only a cancelled session"):
            restore_session(session, actor=organizer)

    def test_a_second_request_for_the_same_session_is_refused(
        self, conference, enabled, organizer, run
    ):
        """A double click on Restore: the second must not send a confirmed
        session back to draft, nor mail the speakers again."""
        session = confirmed_session(conference)
        cancel_session(session, actor=organizer)
        second = type(session).objects.get(pk=session.pk)
        mail.outbox.clear()
        run(restore_session, session, actor=organizer)
        with pytest.raises(SessionError, match="Only a cancelled session"):
            run(restore_session, second, actor=organizer)
        session.refresh_from_db()
        assert session.status == SessionStatus.CONFIRMED
        assert (
            ActivityLog.for_target(session).filter(action="session.restored").count()
            == 1
        )
        assert len(mail.outbox) == 1

    def test_an_item_reopened_by_hand_meanwhile_is_left_alone(
        self, conference, enabled, organizer
    ):
        session = confirmed_session(conference)
        item = item_for(session, "Send your slides")
        cancel_session(session, actor=organizer, notify=False)
        type(item).objects.filter(pk=item.pk).update(status=ItemStatus.DONE)
        entry = restore_session(session, actor=organizer, notify=False)
        item.refresh_from_db()
        assert item.status == ItemStatus.DONE
        assert entry.data["reopened_item_ids"] == []
        assert entry.data["emailed"] == 0

    def test_a_required_item_open_again_keeps_it_a_draft(
        self, conference, enabled, organizer
    ):
        session = make_session(conference, title="Blocked", kind="PANEL")
        add_presenter(session, make_presenter(conference), confirmed=True)
        item = item_for(session, "Sign the form")
        type(item).objects.filter(pk=item.pk).update(is_required=True)
        cancel_session(session, actor=organizer, notify=False)
        restore_session(session, actor=organizer, notify=False)
        session.refresh_from_db()
        assert session.status == SessionStatus.DRAFT

    def test_an_open_invitation_makes_it_invited_again(
        self, conference, enabled, organizer
    ):
        session = make_session(conference, title="Invited", kind="PANEL")
        presenter = make_presenter(conference)
        add_presenter(session, presenter)
        send_invitation(make_invitation(presenter, session))
        session.refresh_from_db()
        assert session.status == SessionStatus.INVITED
        cancel_session(session, actor=organizer)
        restore_session(session, actor=organizer)
        session.refresh_from_db()
        assert session.status == SessionStatus.INVITED

    def test_a_rule_that_holds_ticks_its_item_again(
        self, conference, enabled, organizer
    ):
        """An item that completes itself is evaluated on the way back, and
        the confirmation it unblocks is not run a second time."""
        session = make_session(conference, title="Automatic", kind="PANEL")
        add_presenter(session, make_presenter(conference), confirmed=True)
        make_slot(session, start_utc=T0)
        item = item_for(session, "Session scheduled")
        type(item).objects.filter(pk=item.pk).update(
            is_required=True, auto_complete_rule=AutoRule.SESSION_SCHEDULED
        )
        cancel_session(session, actor=organizer, notify=False)
        make_published_slot(session)
        restore_session(session, actor=organizer, notify=False)
        item.refresh_from_db()
        session.refresh_from_db()
        assert item.status == ItemStatus.DONE
        # Confirmed by the tick, then scheduled because its slot is kept.
        assert session.status == SessionStatus.SCHEDULED
        confirmed = ActivityLog.for_target(session).filter(action="session.confirmed")
        assert confirmed.count() == 1

    def test_a_rule_does_not_reopen_its_item_while_cancelled(
        self, conference, enabled, organizer
    ):
        """A publish while the session is off takes its time off the
        speakers' schedule. The item that rule had ticked must not open on
        a cancelled session, where the restore would not know about it and
        a required one would hold the session as a draft."""
        session = confirmed_session(conference)
        make_slot(session, start_utc=T0)
        item = item_for(session, "Session scheduled")
        type(item).objects.filter(pk=item.pk).update(
            is_required=True, auto_complete_rule=AutoRule.SESSION_SCHEDULED
        )
        make_published_slot(session)
        item.refresh_from_db()
        assert item.status == ItemStatus.DONE
        cancel_session(session, actor=organizer, notify=False)

        PublishedSlot.objects.get(session=session).delete()

        item.refresh_from_db()
        assert item.status == ItemStatus.DONE
        restore_session(session, actor=organizer, notify=False)
        session.refresh_from_db()
        item.refresh_from_db()
        # Back as far as it was, and the item now says what is true: it
        # has no published time. The next publish ticks it again.
        assert session.status == SessionStatus.CONFIRMED
        assert item.status == ItemStatus.TODO
        make_published_slot(session)
        item.refresh_from_db()
        assert item.status == ItemStatus.DONE

    def test_an_item_added_while_cancelled_is_ticked_before_the_confirmation(
        self, conference, enabled, organizer
    ):
        """No rule runs on a cancelled session, so a required automatic
        item added then is still open at the restore although its rule
        holds. It is ticked first, so the session is confirmed and then
        scheduled, as it was."""
        session = published_session(conference)
        cancel_session(session, actor=organizer, notify=False)
        item = item_for(session, "Session scheduled")
        type(item).objects.filter(pk=item.pk).update(
            is_required=True, auto_complete_rule=AutoRule.SESSION_SCHEDULED
        )
        item.refresh_from_db()
        assert evaluate_items([item]) == 0
        item.refresh_from_db()
        assert item.status == ItemStatus.TODO

        restore_session(session, actor=organizer, notify=False)

        item.refresh_from_db()
        session.refresh_from_db()
        assert item.status == ItemStatus.DONE
        assert session.status == SessionStatus.SCHEDULED
        actions = ActivityLog.for_target(session).values_list("action", flat=True)
        assert "session.confirm_blocked" not in actions

    def test_the_rules_check_for_cancelled_sessions_once_per_batch(
        self, conference, enabled
    ):
        """One read says which sessions are off, however many items there
        are and whether or not they carry their session."""
        session = confirmed_session(conference)
        counts = []
        for size in (1, 4):
            items = [item_for(session, f"Scheduled {size} {n}") for n in range(size)]
            type(items[0]).objects.filter(pk__in=[i.pk for i in items]).update(
                auto_complete_rule=AutoRule.SESSION_SCHEDULED
            )
            fresh = list(type(items[0]).objects.filter(pk__in=[i.pk for i in items]))
            with CaptureQueriesContext(connection) as queries:
                evaluate_items(fresh)
            counts.append(len(queries) - size)
        # The rule itself reads once per item; nothing else grows.
        assert counts[0] == counts[1] == 1

    def test_a_program_item_is_confirmed_again(self, conference, enabled, organizer):
        coffee = make_session(
            conference, title="Coffee", kind="BREAK", status=SessionStatus.CONFIRMED
        )
        cancel_session(coffee, actor=organizer)
        restore_session(coffee, actor=organizer)
        coffee.refresh_from_db()
        assert coffee.status == SessionStatus.CONFIRMED

    def test_a_program_item_with_a_required_item_open_stays_a_draft(
        self, conference, enabled, organizer
    ):
        coffee = make_session(
            conference, title="Coffee", kind="BREAK", status=SessionStatus.CONFIRMED
        )
        item = item_for(coffee, "Order the coffee")
        type(item).objects.filter(pk=item.pk).update(is_required=True)
        cancel_session(coffee, actor=organizer)
        restore_session(coffee, actor=organizer)
        coffee.refresh_from_db()
        assert coffee.status == SessionStatus.DRAFT

    def test_a_free_slot_is_kept_and_it_is_scheduled_again(
        self, conference, enabled, organizer
    ):
        session = published_session(conference, room=make_room(conference))
        cancel_session(session, actor=organizer, notify=False)
        entry = restore_session(session, actor=organizer, notify=False)
        session.refresh_from_db()
        assert entry.data["slot_dropped"] is False
        assert ScheduleSlot.objects.filter(session=session).exists()
        # The speakers' schedule still carries it, so it is scheduled as it
        # was; going public again is the organizers' own step.
        assert session.status == SessionStatus.SCHEDULED
        assert session.is_public is False

    def test_a_slot_taken_meanwhile_is_dropped_and_the_email_says_so(
        self, conference, enabled, organizer, run
    ):
        room = make_room(conference)
        session = published_session(conference, room=room)
        cancel_session(session, actor=organizer)
        other = confirmed_session(conference, title="Took its place", speakers=("Zed",))
        make_slot(other, room=room, start_utc=T0)
        mail.outbox.clear()
        entry = run(restore_session, session, actor=organizer)
        session.refresh_from_db()
        assert entry.data["slot_dropped"] is True
        assert not ScheduleSlot.objects.filter(session=session).exists()
        assert ScheduleSlot.objects.filter(session=other).exists()
        assert session.status == SessionStatus.CONFIRMED
        assert "not scheduled yet" in mail.outbox[0].body

    def test_a_dropped_slot_takes_its_time_off_the_speakers_pages(
        self, client, conference, enabled, organizer
    ):
        """The email says it has no time yet, so nothing may show the old one."""
        room = make_room(conference)
        session = published_session(conference, room=room, title="Came back")
        presenter = session.session_presenters.get().presenter
        presenter.user = User.objects.create_user(
            username="ada", email="ada@example.com"
        )
        presenter.save()
        feed = reverse(
            "speakers:presenter_feed", args=[presenter_feed_token(presenter)]
        )
        detail = reverse("speakers:my_session_detail", args=[session.slug])
        client.force_login(presenter.user)
        assert "14:00" in client.get(detail).content.decode()
        assert "Came back" in client.get(feed).content.decode()
        cancel_session(session, actor=organizer, notify=False)
        other = confirmed_session(conference, title="Took its place", speakers=("Zed",))
        make_slot(other, room=room, start_utc=T0)

        restore_session(session, actor=organizer, notify=False)

        assert not PublishedSlot.objects.filter(session=session).exists()
        page = client.get(detail)
        assert page.status_code == 200
        assert "14:00" not in page.content.decode()
        assert "Came back" not in client.get(feed).content.decode()
        assert presenter_email_context(presenter)["sessions"][0]["starts"] is None

    def test_a_slot_removed_meanwhile_takes_the_published_time_with_it(
        self, client, conference, enabled, organizer
    ):
        """The schedule editor lets a cancelled session's slot be removed.
        The copy the speakers read must not outlive it: the session would
        come back with no slot while their pages still gave the old time."""
        session = published_session(conference)
        cancel_session(session, actor=organizer, notify=False)
        ScheduleSlot.objects.get(session=session).delete()
        client.force_login(organizer)

        page = client.post(restore_url(session), follow=True).content.decode()

        session.refresh_from_db()
        entry = ActivityLog.for_target(session).filter(action="session.restored").get()
        assert not PublishedSlot.objects.filter(session=session).exists()
        assert session.status == SessionStatus.CONFIRMED
        assert entry.data["slot_dropped"] is False
        assert entry.data["published_time_removed"] is True
        assert "It no longer has a slot" in page
        assert "taken by another session" not in page

    def test_a_pencilled_slot_dropped_is_not_an_earlier_time_to_the_speaker(
        self, conference, enabled, organizer, run
    ):
        """Placed on the grid but never published: the speaker was never
        shown a time, so the email does not speak of one."""
        room = make_room(conference)
        session = confirmed_session(conference)
        make_slot(session, room=room, start_utc=T0)
        cancel_session(session, actor=organizer)
        other = confirmed_session(conference, title="Took its place", speakers=("Zed",))
        make_slot(other, room=room, start_utc=T0)
        mail.outbox.clear()
        entry = run(restore_session, session, actor=organizer)
        assert entry.data["slot_dropped"] is True
        assert entry.data["published_time_removed"] is False
        (message,) = mail.outbox
        assert "earlier time" not in message.body
        assert "not scheduled yet" not in message.body

    def test_a_blocked_item_comes_back_blocked(self, conference, enabled, organizer):
        session = confirmed_session(conference)
        waiting = item_for(session, "Sign the release")
        block_item(waiting, "waiting on legal")
        plain = item_for(session, "Send your slides")
        entry = cancel_session(session, actor=organizer, notify=False)
        assert entry.data["blocked_item_ids"] == [waiting.pk]
        restore_session(session, actor=organizer, notify=False)
        waiting.refresh_from_db()
        plain.refresh_from_db()
        assert waiting.status == ItemStatus.BLOCKED
        assert waiting.note == "waiting on legal"
        assert plain.status == ItemStatus.TODO

    def test_without_a_cancellation_on_record(self, conference, enabled, organizer):
        """Cancelled by hand in the admin: nothing to reopen, still restored."""
        session = confirmed_session(conference)
        item = item_for(session, "Send your slides")
        session.cancel()
        entry = restore_session(session, actor=organizer, notify=False)
        item.refresh_from_db()
        session.refresh_from_db()
        assert session.status == SessionStatus.CONFIRMED
        assert item.status == ItemStatus.TODO
        assert entry.data["reopened_item_ids"] == []

    def test_a_presenter_removed_meanwhile_gets_nothing_back(
        self, conference, enabled, organizer
    ):
        """Taken off the session while it was cancelled: their required
        item must not hold the session as a draft, nor be chased."""
        session = confirmed_session(conference, speakers=("Ada", "Grace"))
        ada, grace = (
            link.presenter
            for link in session.session_presenters.order_by("presenter__display_name")
        )
        stays = item_for(session, "Send your slides", presenter=ada)
        gone = item_for(session, "Sign the form", presenter=grace)
        shared = item_for(session, "Book the room")
        type(gone).objects.filter(pk=gone.pk).update(is_required=True)
        cancel_session(session, actor=organizer, notify=False)
        remove_presenter(session.session_presenters.get(presenter=grace))

        entry = restore_session(session, actor=organizer, notify=False)

        gone.refresh_from_db()
        session.refresh_from_db()
        assert gone.status == ItemStatus.SKIPPED
        assert entry.data["reopened_item_ids"] == [stays.pk, shared.pk]
        assert session.status == SessionStatus.CONFIRMED

    def test_an_earlier_cancellation_already_restored_is_not_read_again(
        self, client, conference, enabled, organizer
    ):
        """Cancelled and restored through the page, then cancelled by hand
        in the admin: the entry on record is the first cancellation's, and
        an item an organizer skipped since is not its to reopen."""
        session = confirmed_session(conference)
        item = item_for(session, "Send your slides")
        cancel_session(session, actor=organizer, reason="Speaker is ill")
        restore_session(session, actor=organizer, notify=False)
        skip_item(item)
        session.cancel()

        client.force_login(organizer)
        page = client.get(session.get_absolute_url()).content.decode()
        assert "This session is cancelled" in page
        assert "Cancelled by" not in page and "Speaker is ill" not in page

        entry = restore_session(session, actor=organizer, notify=False)
        item.refresh_from_db()
        assert item.status == ItemStatus.SKIPPED
        assert entry.data["reopened_item_ids"] == []

    def test_cancelled_again_reopens_only_the_latest_set(
        self, conference, enabled, organizer
    ):
        session = confirmed_session(conference)
        first = item_for(session, "First")
        cancel_session(session, actor=organizer, notify=False)
        restore_session(session, actor=organizer, notify=False)
        skip_item(first)
        second = item_for(session, "Second")
        cancel_session(session, actor=organizer, notify=False)
        entry = restore_session(session, actor=organizer, notify=False)
        first.refresh_from_db()
        assert first.status == ItemStatus.SKIPPED
        assert entry.data["reopened_item_ids"] == [second.pk]


@pytest.mark.django_db
class TestEmailTasks:
    def test_cancelled_is_sent_once(self, conference, enabled, organizer):
        session = confirmed_session(conference)
        presenter = session.session_presenters.get().presenter
        entry = cancel_session(session, actor=organizer, note="Sorry")
        mail.outbox.clear()
        args = (session.pk, presenter.pk, entry.pk)
        assert "Sent cancellation" in send_session_cancelled_email_task(*args)
        assert "already sent" in send_session_cancelled_email_task(*args)
        assert len(mail.outbox) == 1 and "Sorry" in mail.outbox[0].body

    def test_cancelled_is_not_sent_once_restored_or_gone(
        self, conference, enabled, organizer
    ):
        session = confirmed_session(conference)
        presenter = session.session_presenters.get().presenter
        entry = cancel_session(session, actor=organizer)
        restore_session(session, actor=organizer)
        mail.outbox.clear()
        assert "no longer cancelled" in send_session_cancelled_email_task(
            session.pk, presenter.pk, entry.pk
        )
        assert "Nothing to send" in send_session_cancelled_email_task(
            session.pk, 0, entry.pk
        )
        assert mail.outbox == []

    def test_restored_is_sent_once(self, conference, enabled, organizer):
        session = confirmed_session(conference)
        presenter = session.session_presenters.get().presenter
        cancel_session(session, actor=organizer)
        entry = restore_session(session, actor=organizer)
        mail.outbox.clear()
        args = (session.pk, presenter.pk, entry.pk)
        assert "Sent restore" in send_session_restored_email_task(*args)
        assert "already sent" in send_session_restored_email_task(*args)
        assert len(mail.outbox) == 1

    def test_restored_mentions_to_dos_only_to_whoever_has_some_again(
        self, conference, enabled, organizer, run
    ):
        """Ada's item is reopened; Grace had none, and the team's own item
        is not hers to do."""
        session = confirmed_session(conference, speakers=("Ada", "Grace"))
        ada, grace = (
            link.presenter
            for link in session.session_presenters.order_by("presenter__display_name")
        )
        item_for(session, "Send your slides", presenter=ada)
        add_adhoc_item(
            conference,
            "Book her travel",
            ItemOwner.ORGANIZER,
            presenter=grace,
            session=session,
        )
        cancel_session(session, actor=organizer)
        mail.outbox.clear()
        run(restore_session, session, actor=organizer)
        bodies = {message.to[0]: message.body for message in mail.outbox}
        assert "are open again" in bodies["ada@example.com"]
        assert "are open again" not in bodies["grace@example.com"]
        assert f"/speakers/me/sessions/{session.slug}/" in bodies["grace@example.com"]

    def test_restored_says_nothing_of_to_dos_already_done_again(
        self, conference, enabled, organizer
    ):
        """Reopened by the restore, then done before the email is built."""
        session = confirmed_session(conference)
        ada = session.session_presenters.get().presenter
        item = item_for(session, "Send your slides", presenter=ada)
        cancel_session(session, actor=organizer, notify=False)
        entry = restore_session(session, actor=organizer, notify=False)
        assert entry.data["reopened_item_ids"] == [item.pk]
        item.refresh_from_db()
        complete_item(item)
        mail.outbox.clear()
        send_session_restored_email_task(session.pk, ada.pk, entry.pk)
        (message,) = mail.outbox
        assert "are open again" not in message.body
        assert f"/speakers/me/sessions/{session.slug}/" in message.body

    def test_restored_is_not_sent_once_cancelled_again_or_gone(
        self, conference, enabled, organizer
    ):
        session = confirmed_session(conference)
        presenter = session.session_presenters.get().presenter
        cancel_session(session, actor=organizer)
        entry = restore_session(session, actor=organizer)
        cancel_session(session, actor=organizer)
        mail.outbox.clear()
        assert "cancelled again" in send_session_restored_email_task(
            session.pk, presenter.pk, entry.pk
        )
        assert "Nothing to send" in send_session_restored_email_task(
            session.pk, presenter.pk, 0
        )
        assert mail.outbox == []

    def test_a_late_task_of_an_earlier_cancellation_sends_nothing(
        self, conference, enabled, organizer
    ):
        """Cancelled with one note, restored, cancelled with another. The
        first cancellation's task, running late, must not send its note:
        its record would then stand in for the second's email."""
        session = confirmed_session(conference)
        presenter = session.session_presenters.get().presenter
        first = cancel_session(session, actor=organizer, note="First note")
        restore_session(session, actor=organizer)
        second = cancel_session(session, actor=organizer, note="Second note")
        mail.outbox.clear()
        assert "cancelled again since" in send_session_cancelled_email_task(
            session.pk, presenter.pk, first.pk
        )
        assert mail.outbox == []
        assert "Sent cancellation" in send_session_cancelled_email_task(
            session.pk, presenter.pk, second.pk
        )
        (message,) = mail.outbox
        assert "Second note" in message.body and "First note" not in message.body

    def test_a_late_task_of_an_earlier_restore_sends_nothing(
        self, conference, enabled, organizer
    ):
        session = confirmed_session(conference)
        presenter = session.session_presenters.get().presenter
        cancel_session(session, actor=organizer)
        first = restore_session(session, actor=organizer)
        cancel_session(session, actor=organizer)
        second = restore_session(session, actor=organizer)
        mail.outbox.clear()
        assert "restored again since" in send_session_restored_email_task(
            session.pk, presenter.pk, first.pk
        )
        assert mail.outbox == []
        assert "Sent restore" in send_session_restored_email_task(
            session.pk, presenter.pk, second.pk
        )
        assert len(mail.outbox) == 1

    def test_each_cancellation_mails_again(self, conference, enabled, organizer, run):
        session = confirmed_session(conference)
        mail.outbox.clear()
        run(cancel_session, session, actor=organizer)
        run(restore_session, session, actor=organizer)
        run(cancel_session, session, actor=organizer)
        subjects = [m.subject for m in mail.outbox]
        assert len(subjects) == 3
        assert sum("was cancelled" in s for s in subjects) == 2


@pytest.mark.django_db
class TestCancelPages:
    def test_only_whoever_runs_the_program(
        self, client, conference, enabled, join_team
    ):
        liaison = join_team(
            User.objects.create_user(username="lena", email="lena@example.com"),
            "Speaker liaisons",
        )
        reviewer = join_team(
            User.objects.create_user(username="rae", email="rae@example.com"),
            "Proposal reviewers",
        )
        session = make_session(conference, title="Liaised", kind="PANEL")
        add_presenter(
            session, make_presenter(conference, liaison=liaison), confirmed=True
        )
        session.confirm()
        assertRedirects(
            client.get(cancel_url(session)),
            reverse("account_login") + "?next=" + cancel_url(session),
        )
        for user in (liaison, reviewer):
            client.force_login(user)
            page = client.get(session.get_absolute_url()).content.decode()
            assert "Cancel this session" not in page
            assert client.get(cancel_url(session)).status_code == 403
            assert client.post(cancel_url(session)).status_code == 403
        session.cancel()
        for user in (liaison, reviewer):
            client.force_login(user)
            page = client.get(session.get_absolute_url()).content.decode()
            assert "This session is cancelled" in page
            assert restore_url(session) not in page
            assert client.post(restore_url(session)).status_code == 403
        session.refresh_from_db()
        assert session.status == SessionStatus.CANCELLED

    def test_the_page_says_what_will_happen(
        self, client, conference, enabled, organizer
    ):
        session = published_session(conference, speakers=("Ada", "Grace"))
        item_for(session, "Send your slides")
        client.force_login(organizer)
        detail = client.get(session.get_absolute_url()).content.decode()
        assert cancel_url(session) in detail
        assert "This session is cancelled" not in detail
        page = client.get(cancel_url(session)).content.decode()
        assert "2 speakers are emailed now:" in page
        assert "Ada, Grace" in page
        assert "1 open checklist item is skipped" in page
        assert "Its slot stays as a record" in page
        assert "Only organizers see it" in page

    def test_the_page_for_a_session_nobody_confirmed_on(
        self, client, conference, enabled, organizer
    ):
        session = make_session(conference, title="Empty", kind="PANEL")
        client.force_login(organizer)
        page = client.get(cancel_url(session)).content.decode()
        assert "Nobody is emailed" in page
        assert "0 open checklist items are skipped" in page
        assert "Its slot stays as a record" not in page

    def test_cancel_then_restore(self, client, conference, enabled, organizer):
        session = published_session(conference)
        item_for(session, "Send your slides")
        client.force_login(organizer)
        mail.outbox.clear()
        response = client.post(
            cancel_url(session),
            {"reason": "Speaker is ill", "note": "Get well soon."},
            follow=True,
        )
        assertRedirects(response, session.get_absolute_url())
        page = response.content.decode()
        assert "1 speaker(s) are being emailed and 1 open checklist item(s)" in page
        assert "This session is cancelled" in page
        assert restore_url(session) in page
        assert cancel_url(session) not in page
        # Who and why, on the organizers' page only.
        assert "Cancelled by" in page
        assert "Reason: Speaker is ill" in page
        assert "Get well soon." in mail.outbox[0].body
        session.refresh_from_db()
        assert session.status == SessionStatus.CANCELLED

        mail.outbox.clear()
        response = client.post(restore_url(session), follow=True)
        page = response.content.decode()
        assert "Restored “Django 101” as scheduled." in page
        assert "1 checklist item(s) reopened and 1 speaker(s) are being emailed" in page
        assert "until it is published again" in page
        assert "slot was removed" not in page
        assert len(mail.outbox) == 1

    def test_a_cancellation_by_the_portal_names_nobody(
        self, client, conference, enabled, organizer
    ):
        session = confirmed_session(conference)
        cancel_session(session)
        client.force_login(organizer)
        page = client.get(session.get_absolute_url()).content.decode()
        assert "Cancelled on" in page
        assert "Cancelled by" not in page and "Reason:" not in page

    def test_the_speaker_sees_it_cancelled_with_nothing_left_to_do(
        self, client, conference, enabled, organizer
    ):
        session = confirmed_session(conference)
        presenter = session.session_presenters.get().presenter
        presenter.user = User.objects.create_user(
            username="ada", email="ada@example.com"
        )
        presenter.save()
        item_for(session, "Send your slides", presenter=presenter)
        cancel_session(session, actor=organizer, reason="Not for the speaker")
        client.force_login(presenter.user)
        page = client.get(reverse("speakers:my_dashboard")).content.decode()
        assert "Django 101" in page and "Cancelled" in page
        assert "Not for the speaker" not in page
        assert "Send your slides" not in page

    def test_a_restored_program_item_is_public_at_once_and_the_page_says_so(
        self, client, conference, enabled, organizer
    ):
        """A break is public with the schedule, not by being published
        itself, so restoring one with its published time kept puts it back."""
        coffee = make_session(
            conference, title="Coffee", kind="BREAK", status=SessionStatus.CONFIRMED
        )
        make_slot(coffee, start_utc=T0)
        make_published_slot(coffee)
        assert coffee in public_program(conference)
        cancel_session(coffee, actor=organizer)
        assert coffee not in public_program(conference)
        client.force_login(organizer)
        page = client.post(restore_url(coffee), follow=True).content.decode()
        assert coffee in public_program(conference)
        assert "it is back on the public schedule at its published time" in page
        assert "stays off the public schedule" not in page

    def test_a_restored_program_item_without_a_published_time(
        self, client, conference, enabled, organizer
    ):
        coffee = make_session(
            conference, title="Coffee", kind="BREAK", status=SessionStatus.CONFIRMED
        )
        cancel_session(coffee, actor=organizer)
        client.force_login(organizer)
        page = client.post(restore_url(coffee), follow=True).content.decode()
        assert coffee not in public_program(conference)
        assert "once it is on the published schedule" in page
        assert "stays off the public schedule" not in page

    def test_a_restored_program_item_while_the_program_is_internal(
        self, client, conference, enabled, organizer
    ):
        """Its published time is kept, but nothing is public yet."""
        enabled.program_visibility = ProgramVisibility.INTERNAL
        enabled.save()
        coffee = make_session(
            conference, title="Coffee", kind="BREAK", status=SessionStatus.CONFIRMED
        )
        make_slot(coffee, start_utc=T0)
        make_published_slot(coffee)
        cancel_session(coffee, actor=organizer)
        client.force_login(organizer)
        page = client.post(restore_url(coffee), follow=True).content.decode()
        assert coffee not in public_program(conference)
        assert "back on the public schedule" not in page
        assert "and the program is public" in page

    def test_restore_says_when_the_slot_went(
        self, client, conference, enabled, organizer
    ):
        room = make_room(conference)
        session = published_session(conference, room=room)
        cancel_session(session, actor=organizer)
        other = confirmed_session(conference, title="Took its place", speakers=("Zed",))
        make_slot(other, room=room, start_utc=T0)
        client.force_login(organizer)
        page = client.post(restore_url(session), follow=True).content.decode()
        assert "its slot was removed: place it on the schedule again" in page

    def test_refusals_come_back_as_messages(
        self, client, conference, enabled, organizer
    ):
        session = confirmed_session(conference)
        client.force_login(organizer)
        page = client.post(restore_url(session), follow=True).content.decode()
        assert "Only a cancelled session can be restored." in page
        session.cancel()
        page = client.get(cancel_url(session), follow=True).content.decode()
        assert "This session is already cancelled." in page
        page = client.post(cancel_url(session), follow=True).content.decode()
        assert "This session is already cancelled." in page

    def test_a_proposal_is_answered_not_cancelled(
        self, client, conference, enabled, organizer
    ):
        session = make_session(conference, status=SessionStatus.PROPOSED)
        presenter = make_presenter(conference)
        add_presenter(session, presenter)
        make_proposal(session, presenter)
        client.force_login(organizer)
        detail = client.get(session.get_absolute_url()).content.decode()
        assert cancel_url(session) not in detail
        page = client.get(cancel_url(session), follow=True).content.decode()
        assert "still a proposal" in page

    def test_an_over_long_reason_is_refused_on_the_page(
        self, client, conference, enabled, organizer
    ):
        session = confirmed_session(conference)
        client.force_login(organizer)
        response = client.post(cancel_url(session), {"reason": "x" * 501})
        assert response.status_code == 200
        assert "at most 500 characters" in response.content.decode()
        session.refresh_from_db()
        assert session.status == SessionStatus.CONFIRMED

    def test_another_editions_session_is_not_found(
        self, client, conference, enabled, organizer
    ):
        client.force_login(organizer)
        assert client.get(cancel_url_for("nope")).status_code == 404
        assert client.post(restore_url_for("nope")).status_code == 404


def cancel_url_for(slug):
    return reverse("speakers:session_cancel", args=[slug])


def restore_url_for(slug):
    return reverse("speakers:session_restore", args=[slug])
