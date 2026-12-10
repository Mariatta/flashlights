"""A speaker withdraws from a session they were accepted on: the last one
on it cancels it, one of several flags it for the organizers, and the team
hears either way."""

from datetime import datetime, timedelta, timezone

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from pytest_django.asserts import assertRedirects

from common.models import SentEmail
from speakers.checklists import add_adhoc_item
from speakers.constants import (
    ItemOwner,
    ItemStatus,
    MediaKind,
    MediaStatus,
    ProgramVisibility,
    SessionStatus,
)
from speakers.emails import (
    PRESENTER_WITHDREW_TEMPLATE,
    WITHDRAWAL_CONFIRMED_TEMPLATE,
    presenter_email_context,
)
from speakers.media import new_shared_files
from speakers.models import ActivityLog, MediaAsset, SessionPresenter
from speakers.public import public_program
from speakers.reminders import send_checklist_digests
from speakers.schedule import publish_schedule
from speakers.services import (
    SessionError,
    cancel_session,
    remove_presenter,
    restore_session,
    session_speakers,
    submit_proposal,
    undo_withdrawal,
    withdraw_from_session,
)
from speakers.tasks import (
    send_presenter_withdrew_notice_task,
    send_withdrawal_confirmation_email_task,
)

from .factories import (
    add_presenter,
    make_presenter,
    make_published_slot,
    make_room,
    make_session,
    make_settings,
    make_slot,
)

# Measured from the day the suite runs, so "before it ends" and "after it
# ended" never depend on the calendar.
SOON = datetime.now(tz=timezone.utc) + timedelta(days=30)
SESSIONS = reverse("speakers:session_list")
DASHBOARD = reverse("speakers:my_dashboard")


@pytest.fixture
def enabled(conference):
    return make_settings(
        conference,
        program_visibility=ProgramVisibility.PUBLISHED,
        organizers_email="team@example.com",
    )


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


def published_session(conference, speakers=("Ada",), title="Django 101", room="Hall"):
    """On the public schedule a month from now, each speaker confirmed on
    it and able to sign in."""
    session = make_session(conference, title=title, kind="PANEL")
    for name in speakers:
        email = f"{name.lower()}@example.com"
        add_presenter(
            session,
            make_presenter(
                conference,
                display_name=name,
                email=email,
                user=User.objects.create_user(username=name.lower(), email=email),
            ),
            confirmed=True,
        )
    session.confirm()
    # A room of its own, so two sessions at the same hour do not collide.
    make_slot(session, room=make_room(conference, name=room), start_utc=SOON)
    make_published_slot(session)
    session.schedule()
    session.publish()
    return session


def link_of(session, name):
    return session.session_presenters.select_related("presenter", "session").get(
        presenter__display_name=name
    )


def item_for(session, title, presenter=None, **kwargs):
    return add_adhoc_item(
        session.conference,
        title,
        ItemOwner.SPEAKER,
        presenter=presenter,
        session=session,
        **kwargs,
    )


def due_soon():
    return (datetime.now(tz=timezone.utc) + timedelta(days=3)).date()


def page_url(session):
    return reverse("speakers:my_session_detail", args=[session.slug])


def withdraw_url(session):
    return reverse("speakers:my_session_withdraw", args=[session.slug])


def sent_to(address):
    return [m for m in mail.outbox if address in m.to]


@pytest.mark.django_db
class TestTheLastSpeaker:
    def test_withdrawing_cancels_the_session_at_once(
        self, conference, enabled, organizer, run
    ):
        session = published_session(conference)
        link = link_of(session, "Ada")
        todo = item_for(session, "Send your slides", presenter=link.presenter)
        mail.outbox.clear()

        entry = run(
            withdraw_from_session,
            link,
            actor=link.presenter.user,
            message="I am ill, sorry.",
        )

        session.refresh_from_db()
        todo.refresh_from_db()
        link.refresh_from_db()
        assert session.status == SessionStatus.CANCELLED
        assert session not in public_program(conference)
        assert todo.status == ItemStatus.SKIPPED
        # Flagged as well: a restore brings the session back, not them.
        assert link.has_withdrawn
        assert link.withdrawal_message == "I am ill, sorry."
        assert entry.action == "session.presenter_withdrew"
        assert entry.actor == link.presenter.user
        assert entry.message == "I am ill, sorry."
        assert entry.data == {
            "presenter_id": link.presenter_id,
            "cancelled": True,
            "remaining_presenter_ids": [],
        }
        cancelled = ActivityLog.for_target(session).get(action="session.cancelled")
        assert cancelled.message == "I am ill, sorry."
        assert cancelled.data["emailed"] == 0

    def test_they_get_a_confirmation_and_not_the_cancellation_email(
        self, conference, enabled, run
    ):
        session = published_session(conference)
        link = link_of(session, "Ada")
        mail.outbox.clear()
        run(withdraw_from_session, link, message="I am ill")
        (theirs,) = sent_to("ada@example.com")
        assert theirs.subject.endswith("You have withdrawn from Django 101")
        assert "The session is cancelled and has been taken off the schedule" in (
            theirs.body
        )
        assert theirs.reply_to == ["team@example.com"]
        assert not any("was cancelled" in m.subject for m in mail.outbox)

    def test_the_team_is_told_it_was_cancelled(self, conference, enabled, run):
        session = published_session(conference)
        link = link_of(session, "Ada")
        mail.outbox.clear()
        run(withdraw_from_session, link, message="I am ill, sorry.")
        (notice,) = sent_to("team@example.com")
        assert notice.subject.endswith("A speaker withdrew: Django 101")
        assert "Ada (ada@example.com) has withdrawn" in notice.body
        assert "The session is cancelled: it is off the public schedule" in notice.body
        assert f"Scheduled {SOON:%A} {SOON.day} {SOON:%B, %H:%M} UTC, Hall" in (
            notice.body
        )
        assert "I am ill, sorry." in notice.body
        assert session.get_absolute_url() in notice.body
        assert "restore it" in notice.body

    def test_a_restore_brings_the_session_back_and_not_them(
        self, conference, enabled, organizer, client, run
    ):
        session = published_session(conference)
        link = link_of(session, "Ada")
        todo = item_for(
            session, "Send your slides", presenter=link.presenter, due_date=due_soon()
        )
        run(withdraw_from_session, link, message="I am ill, sorry.")
        mail.outbox.clear()
        run(restore_session, session, actor=organizer)
        session.refresh_from_db()
        todo.refresh_from_db()
        assert session.status != SessionStatus.CANCELLED
        assert todo.status == ItemStatus.TODO
        # Still someone who left: not told it is back, not reminded, and
        # the team sees their notice again, with nobody else on it.
        assert link.presenter not in session_speakers(session)
        send_checklist_digests(conference)
        assert sent_to("ada@example.com") == []
        client.force_login(organizer)
        html = client.get(session.get_absolute_url()).content.decode()
        assert "Ada withdrew from this session" in html
        assert "I am ill, sorry." in html
        assert "Nobody else is speaking on this session." in html
        assert "still has an active speaker" not in html
        assert "Put back on session" in html

    def test_put_back_after_a_restore_they_are_a_speaker_again(
        self, conference, enabled, organizer, run
    ):
        session = published_session(conference)
        link = link_of(session, "Ada")
        run(withdraw_from_session, link)
        restore_session(session, actor=organizer)
        undo_withdrawal(link, actor=organizer)
        assert link.presenter in session_speakers(session)

    def test_the_second_of_two_is_flagged_too_and_named_after_a_restore(
        self, conference, enabled, organizer, client, run
    ):
        session = published_session(conference, speakers=("Ada", "Grace"))
        run(withdraw_from_session, link_of(session, "Ada"))
        run(withdraw_from_session, link_of(session, "Grace"), message="Me too")
        run(restore_session, session, actor=organizer)
        assert session_speakers(session) == []
        client.force_login(organizer)
        html = client.get(session.get_absolute_url()).content.decode()
        assert "Ada withdrew from this session" in html
        assert "Grace withdrew from this session" in html
        assert "Me too" in html
        assert "still has an active speaker" not in html
        mail.outbox.clear()
        run(cancel_session, session, actor=organizer)
        assert mail.outbox == []

    def test_someone_who_never_answered_does_not_keep_it_alive(
        self, conference, enabled, run
    ):
        """Added or invited, not confirmed: not a speaker it can run on."""
        session = published_session(conference)
        add_presenter(session, make_presenter(conference, display_name="Bob"))
        entry = run(withdraw_from_session, link_of(session, "Ada"))
        session.refresh_from_db()
        assert entry.data["cancelled"] is True
        assert session.status == SessionStatus.CANCELLED
        assert session not in public_program(conference)

    def test_someone_who_already_withdrew_does_not_keep_it_alive(
        self, conference, enabled, run
    ):
        """The second of two to withdraw is the last one on it."""
        session = published_session(conference, speakers=("Ada", "Grace"))
        run(withdraw_from_session, link_of(session, "Ada"))
        session.refresh_from_db()
        assert session.status == SessionStatus.PUBLISHED
        entry = run(withdraw_from_session, link_of(session, "Grace"))
        session.refresh_from_db()
        assert entry.data["cancelled"] is True
        assert session.status == SessionStatus.CANCELLED


@pytest.mark.django_db
class TestOneOfSeveral:
    def test_withdrawing_flags_the_session_and_changes_nothing_else(
        self, conference, enabled, run
    ):
        session = published_session(conference, speakers=("Ada", "Grace"))
        link = link_of(session, "Ada")
        todo = item_for(session, "Send your slides", presenter=link.presenter)
        mail.outbox.clear()

        entry = run(withdraw_from_session, link, message="Flight cancelled")

        session.refresh_from_db()
        todo.refresh_from_db()
        link.refresh_from_db()
        assert session.status == SessionStatus.PUBLISHED
        assert session in public_program(conference)
        assert todo.status == ItemStatus.TODO
        assert link.has_withdrawn and link.is_confirmed
        assert link.withdrawal_message == "Flight cancelled"
        assert entry.data == {
            "presenter_id": link.presenter_id,
            "cancelled": False,
            "remaining_presenter_ids": [link_of(session, "Grace").presenter_id],
        }
        assert entry.message == "Flight cancelled"
        assert not ActivityLog.for_target(session).filter(action="session.cancelled")

    def test_the_team_is_told_it_waits_for_them(self, conference, enabled, run):
        session = published_session(conference, speakers=("Ada", "Grace"))
        mail.outbox.clear()
        run(withdraw_from_session, link_of(session, "Ada"))
        (notice,) = sent_to("team@example.com")
        assert "Because Grace is still on it, the session has not been" in notice.body
        assert "remove Ada from it, cancel it, or put them back" in notice.body
        assert "Their message" not in notice.body
        # Their co-speaker hears nothing from the portal: the team decides.
        assert sent_to("grace@example.com") == []
        (theirs,) = sent_to("ada@example.com")
        assert (
            "Because there is still an active co-presenter, the session stays "
            "on the program." in theirs.body
        )
        assert "reply to this email and the organizing team will cancel" in theirs.body
        assert "Thank you for letting the organizing team know." in theirs.body
        assert "reminders" not in theirs.body

    def test_the_team_is_told_only_of_those_who_confirmed(
        self, conference, enabled, run
    ):
        session = published_session(conference, speakers=("Ada", "Grace"))
        add_presenter(session, make_presenter(conference, display_name="Bob"))
        mail.outbox.clear()
        run(withdraw_from_session, link_of(session, "Ada"))
        (notice,) = sent_to("team@example.com")
        assert "Because Grace is still on it, the session has not been" in notice.body
        assert "Bob" not in notice.body

    def test_a_late_notice_names_who_was_left_then(self, conference, enabled):
        """Sent after the co-presenter left too: still what was true when
        this speaker withdrew, and never an empty name."""
        session = published_session(conference, speakers=("Ada", "Grace"))
        ada, grace = link_of(session, "Ada"), link_of(session, "Grace")
        entry = withdraw_from_session(ada)
        grace_id = grace.presenter_id
        withdraw_from_session(grace)
        mail.outbox.clear()
        send_presenter_withdrew_notice_task(session.pk, ada.presenter_id, entry.pk)
        (notice,) = sent_to("team@example.com")
        assert "Because Grace is still on it" in notice.body
        grace.presenter.delete()
        assert grace_id in entry.data["remaining_presenter_ids"]
        mail.outbox.clear()
        send_presenter_withdrew_notice_task(session.pk, ada.presenter_id, entry.pk)
        (notice,) = sent_to("team@example.com")
        assert "The session has not been cancelled" in notice.body
        assert "Because" not in notice.body

    def test_the_team_is_told_who_is_left_after_each_withdrawal(
        self, conference, enabled, run
    ):
        session = published_session(conference, speakers=("Ada", "Grace", "Eve"))
        mail.outbox.clear()
        run(withdraw_from_session, link_of(session, "Grace"))
        (first,) = sent_to("team@example.com")
        assert "Because Ada and Eve are still on it" in first.body
        mail.outbox.clear()
        run(withdraw_from_session, link_of(session, "Ada"))
        (second,) = sent_to("team@example.com")
        assert "Because Eve is still on it" in second.body
        assert "Grace" not in second.body

    def test_reminders_stop_for_them_and_go_on_for_the_others(
        self, conference, enabled, run
    ):
        session = published_session(conference, speakers=("Ada", "Grace"))
        ada, grace = link_of(session, "Ada"), link_of(session, "Grace")
        other = published_session(
            conference, speakers=("Zed",), title="Another", room="Annex"
        )
        theirs = item_for(
            session, "Send your slides", presenter=ada.presenter, due_date=due_soon()
        )
        item_for(session, "Send yours", presenter=grace.presenter, due_date=due_soon())
        run(withdraw_from_session, ada)
        mail.outbox.clear()

        assert send_checklist_digests(conference) == 1
        assert [m.to for m in mail.outbox] == [["grace@example.com"]]
        theirs.refresh_from_db()
        assert theirs.status == ItemStatus.TODO
        assert not theirs.reminders.exists()

        # Their to-dos for another session are still theirs to hear about.
        add_presenter(other, ada.presenter, confirmed=True)
        item_for(other, "Bring a laptop", presenter=ada.presenter, due_date=due_soon())
        mail.outbox.clear()
        assert send_checklist_digests(conference) == 1
        (digest,) = mail.outbox
        assert digest.to == ["ada@example.com"]
        assert "Bring a laptop" in digest.body
        assert "Send your slides" not in digest.body
        assert "Django 101 (Panel, panelist): you withdrew" in digest.body

    def test_a_schedule_change_is_not_sent_to_them(
        self, conference, enabled, organizer, run
    ):
        session = published_session(conference, speakers=("Ada", "Grace"))
        withdraw_from_session(link_of(session, "Ada"))
        slot = session.slot
        slot.start_utc += timedelta(hours=1)
        slot.end_utc += timedelta(hours=1)
        slot.save()
        mail.outbox.clear()
        run(publish_schedule, conference, organizer)
        assert len(sent_to("grace@example.com")) == 1
        assert sent_to("ada@example.com") == []

    def test_a_file_shared_on_it_is_not_announced_to_them(self, conference, enabled):
        session = published_session(conference, speakers=("Ada", "Grace"))
        withdraw_from_session(link_of(session, "Ada"))
        shared = MediaAsset.objects.create(
            session=session,
            kind=MediaKind.PROMO,
            version=1,
            status=MediaStatus.READY,
            shared_with_speaker=True,
            shared_at=datetime.now(tz=timezone.utc) - timedelta(hours=3),
            storage_key=f"speaker-media/{session.slug}/promo/1.png",
            original_filename="promo-v1.png",
        )
        assert new_shared_files(link_of(session, "Ada").presenter) == []
        assert new_shared_files(link_of(session, "Grace").presenter) == [
            (session, [shared])
        ]
        mail.outbox.clear()
        send_checklist_digests(conference)
        assert len(sent_to("grace@example.com")) == 1
        assert sent_to("ada@example.com") == []

    def test_the_team_digest_still_carries_the_sessions_items(
        self, conference, enabled, run
    ):
        session = published_session(conference, speakers=("Ada", "Grace"))
        ada = link_of(session, "Ada")
        add_adhoc_item(
            conference,
            "Order the badge",
            ItemOwner.ORGANIZER,
            presenter=ada.presenter,
            session=session,
            due_date=due_soon(),
        )
        run(withdraw_from_session, ada)
        mail.outbox.clear()
        assert send_checklist_digests(conference) == 1
        assert "Order the badge" in mail.outbox[0].body

    def test_the_digest_costs_the_same_for_one_withdrawal_or_three(
        self, conference, enabled, run
    ):
        """Whether a speaker withdrew is read with the items, in the one
        query that loads them: more sessions with someone withdrawn cost
        no more queries."""

        def withdrawn(n):
            session = published_session(
                conference,
                speakers=(f"Ada{n}", f"Grace{n}"),
                title=f"Talk {n}",
                room=f"Room {n}",
            )
            ada = link_of(session, f"Ada{n}")
            item_for(session, "Slides", presenter=ada.presenter, due_date=due_soon())
            run(withdraw_from_session, ada)

        withdrawn(1)
        send_checklist_digests(conference)
        with CaptureQueriesContext(connection) as one:
            assert send_checklist_digests(conference) == 0
        withdrawn(2)
        withdrawn(3)
        with CaptureQueriesContext(connection) as three:
            assert send_checklist_digests(conference) == 0
        assert len(one) == len(three)

    def test_removing_them_clears_the_flag_and_closes_their_items(
        self, conference, enabled, organizer, run
    ):
        session = published_session(conference, speakers=("Ada", "Grace"))
        link = link_of(session, "Ada")
        todo = item_for(session, "Send your slides", presenter=link.presenter)
        run(withdraw_from_session, link)
        remove_presenter(link, actor=organizer)
        todo.refresh_from_db()
        assert todo.status == ItemStatus.SKIPPED
        assert not session.session_presenters.filter(withdrew_at__isnull=False)

    def test_cancelling_keeps_the_flag_and_tells_only_those_still_on_it(
        self, conference, enabled, organizer, run
    ):
        session = published_session(conference, speakers=("Ada", "Grace"))
        link = link_of(session, "Ada")
        run(withdraw_from_session, link)
        mail.outbox.clear()
        entry = run(cancel_session, session, actor=organizer)
        link.refresh_from_db()
        assert link.has_withdrawn
        assert entry.data["emailed"] == 1
        assert [m.to for m in mail.outbox] == [["grace@example.com"]]


@pytest.mark.django_db
class TestRefusals:
    def test_not_after_the_session_ended(self, conference, enabled):
        session = published_session(conference)
        link = link_of(session, "Ada")
        over = session.published_slot.end_utc + timedelta(minutes=1)
        with pytest.raises(SessionError, match="already taken place"):
            withdraw_from_session(link, now=over)
        # Up to its last minute it is still theirs to call off.
        withdraw_from_session(link, now=over - timedelta(minutes=2))

    def test_the_working_schedule_counts_when_nothing_is_published(
        self, conference, enabled
    ):
        session = make_session(conference, kind="PANEL")
        link = add_presenter(session, make_presenter(conference), confirmed=True)
        session.confirm()
        slot = make_slot(session, start_utc=SOON)
        with pytest.raises(SessionError, match="already taken place"):
            withdraw_from_session(link, now=slot.end_utc)

    def test_not_twice(self, conference, enabled):
        session = published_session(conference, speakers=("Ada", "Grace"))
        link = link_of(session, "Ada")
        withdraw_from_session(link)
        with pytest.raises(SessionError, match="already withdrawn"):
            withdraw_from_session(link_of(session, "Ada"))
        # A second request that loaded the link before the first finished.
        link.withdrew_at = None
        with pytest.raises(SessionError, match="already withdrawn"):
            withdraw_from_session(link)

    def test_not_before_saying_yes(self, conference, enabled):
        """Someone confirmed elsewhere reaches the page of a session they
        were only added to: that one is not theirs to call off."""
        session = published_session(conference)
        bob = add_presenter(session, make_presenter(conference, display_name="Bob"))
        with pytest.raises(SessionError, match="not confirmed on this session"):
            withdraw_from_session(bob)
        session.refresh_from_db()
        assert session.status == SessionStatus.PUBLISHED

    def test_a_confirmation_made_meanwhile_is_read(self, conference, enabled):
        """The link was loaded before they were confirmed on it."""
        session = published_session(conference)
        bob = add_presenter(session, make_presenter(conference, display_name="Bob"))
        SessionPresenter.objects.filter(pk=bob.pk).update(
            confirmed_at=datetime.now(tz=timezone.utc)
        )
        entry = withdraw_from_session(bob)
        assert entry.data["cancelled"] is False

    def test_not_from_a_cancelled_session(self, conference, enabled, organizer):
        session = published_session(conference)
        cancel_session(session, actor=organizer, notify=False)
        with pytest.raises(SessionError, match="already cancelled"):
            withdraw_from_session(link_of(session, "Ada"))

    def test_not_from_a_proposal(self, conference, enabled):
        ada = make_presenter(conference)
        session = make_session(conference, kind="TALK")
        link = add_presenter(session, ada)
        submit_proposal(ada, session)
        link.session.refresh_from_db()
        with pytest.raises(SessionError, match="still a proposal"):
            withdraw_from_session(link)

    def test_not_once_an_organizer_took_them_off(self, conference, enabled, organizer):
        session = published_session(conference, speakers=("Ada", "Grace"))
        link = link_of(session, "Ada")
        remove_presenter(link_of(session, "Ada"), actor=organizer)
        with pytest.raises(SessionError, match="no longer on this session"):
            withdraw_from_session(link)


@pytest.mark.django_db
class TestTheEmails:
    def test_the_liaison_is_told_alongside_the_team_address(
        self, conference, enabled, run
    ):
        session = published_session(conference)
        link = link_of(session, "Ada")
        link.presenter.liaison = User.objects.create_user(
            username="lena", email="lena@example.com"
        )
        link.presenter.save()
        mail.outbox.clear()
        run(withdraw_from_session, link)
        (notice,) = sent_to("team@example.com")
        assert notice.to == ["lena@example.com", "team@example.com"]

    def test_without_a_team_address_whoever_runs_the_program_is_told(
        self, conference, organizer, run
    ):
        make_settings(conference)
        session = published_session(conference)
        mail.outbox.clear()
        run(withdraw_from_session, link_of(session, "Ada"))
        (notice,) = sent_to("org@example.com")
        assert "A speaker withdrew" in notice.subject

    def test_nobody_to_tell_sends_only_the_confirmation(self, conference, run):
        make_settings(conference)
        session = published_session(conference)
        mail.outbox.clear()
        entry = run(withdraw_from_session, link_of(session, "Ada"))
        assert [m.to for m in mail.outbox] == [["ada@example.com"]]
        presenter = link_of(session, "Ada").presenter
        assert "0 recipient" in send_presenter_withdrew_notice_task(
            session.pk, presenter.pk, entry.pk
        )

    def test_an_unscheduled_session_says_so(self, conference, enabled, run):
        session = make_session(conference, title="Unplaced", kind="PANEL")
        link = add_presenter(session, make_presenter(conference), confirmed=True)
        session.confirm()
        mail.outbox.clear()
        run(withdraw_from_session, link)
        (notice,) = sent_to("team@example.com")
        assert "Not scheduled yet" in notice.body

    def test_their_message_cannot_bring_markup_to_the_team(
        self, conference, enabled, run
    ):
        session = published_session(conference)
        mail.outbox.clear()
        run(
            withdraw_from_session,
            link_of(session, "Ada"),
            message="```\n# Click [here](https://evil.example)",
        )
        (notice,) = sent_to("team@example.com")
        html = notice.alternatives[0][0]
        assert 'href="https://evil.example"' not in html
        assert "<h1>Click" not in html

    def test_a_task_run_twice_sends_the_confirmation_once(
        self, conference, enabled, run
    ):
        session = published_session(conference)
        link = link_of(session, "Ada")
        entry = run(withdraw_from_session, link)
        args = (session.pk, link.presenter_id, entry.pk)
        assert "already sent" in send_withdrawal_confirmation_email_task(*args)
        assert (
            SentEmail.objects.filter(template=WITHDRAWAL_CONFIRMED_TEMPLATE).count()
            == 1
        )
        assert SentEmail.objects.filter(template=PRESENTER_WITHDREW_TEMPLATE).exists()

    def test_tasks_for_something_gone_send_nothing(self, conference, enabled, run):
        session = published_session(conference)
        link = link_of(session, "Ada")
        entry = run(withdraw_from_session, link)
        mail.outbox.clear()
        for task in (
            send_withdrawal_confirmation_email_task,
            send_presenter_withdrew_notice_task,
        ):
            assert "Nothing to send" in task(session.pk, link.presenter_id, 0)
            assert entry.pk and mail.outbox == []


@pytest.mark.django_db
class TestTheSpeakersPages:
    def test_the_session_page_offers_it_as_a_button(self, conference, enabled, client):
        session = published_session(conference)
        client.force_login(link_of(session, "Ada").presenter.user)
        response = client.get(page_url(session))
        assert response.context["can_withdraw"] is True
        html = response.content.decode()
        start, end = html.index('id="quick-actions"'), html.index('id="glance"')
        actions = html[start:end]
        assert f'href="{withdraw_url(session)}"' in actions
        assert "btn btn-outline-danger" in actions

    def test_the_page_says_what_happens_to_a_session_of_their_own(
        self, conference, enabled, client
    ):
        session = published_session(conference)
        client.force_login(link_of(session, "Ada").presenter.user)
        html = client.get(withdraw_url(session)).content.decode()
        assert "taken off the schedule and the calendar feeds immediately" in html
        assert "Only this session is cancelled." in html
        assert "stays on the program" not in html
        assert "withdraw-co-presenters" not in html

    def test_the_page_says_what_happens_with_others_on_it(
        self, conference, enabled, client
    ):
        session = published_session(conference, speakers=("Ada", "Grace"))
        client.force_login(link_of(session, "Ada").presenter.user)
        html = client.get(withdraw_url(session)).content.decode()
        assert (
            "Because there is still an active co-presenter (Grace), the "
            "session stays on the program." in html
        )
        assert "leave that note in the message below" in html
        box = '<div class="alert alert-warning" id="withdraw-co-presenters">'
        assert html.index(box) < html.index("What happens")
        assert "Only this session is affected." in html
        assert "is cancelled" not in html

    def test_withdrawing_as_the_only_speaker(self, conference, enabled, client):
        session = published_session(conference)
        user = link_of(session, "Ada").presenter.user
        client.force_login(user)
        mail.outbox.clear()
        response = client.post(
            withdraw_url(session), {"message": "I am ill"}, follow=True
        )
        assertRedirects(response, DASHBOARD)
        html = response.content.decode()
        assert "You have withdrawn from “Django 101”. It is cancelled" in html
        assert "Cancelled" in html
        session.refresh_from_db()
        assert session.status == SessionStatus.CANCELLED
        entry = ActivityLog.for_target(session).get(action="session.presenter_withdrew")
        assert entry.actor == user and entry.message == "I am ill"
        assert len(sent_to("team@example.com")) == 1
        # Its own page says it is off, and no longer offers to withdraw.
        html = client.get(page_url(session)).content.decode()
        assert 'id="cancelled-notice"' in html
        assert withdraw_url(session) not in html

    def test_the_page_names_several_co_presenters(self, conference, enabled, client):
        session = published_session(conference, speakers=("Ada", "Grace", "Eve"))
        client.force_login(link_of(session, "Ada").presenter.user)
        html = client.get(withdraw_url(session)).content.decode()
        assert "there are still active co-presenters (Grace, Eve)" in html

    def test_withdrawing_with_others_on_it(self, conference, enabled, client):
        session = published_session(conference, speakers=("Ada", "Grace"))
        client.force_login(link_of(session, "Ada").presenter.user)
        response = client.post(withdraw_url(session), {"message": ""}, follow=True)
        assertRedirects(response, DASHBOARD)
        html = response.content.decode()
        assert "It stays on the program for now" in html
        assert "You withdrew; the team will be in touch" in html
        sessions = client.get(reverse("speakers:my_sessions")).content.decode()
        assert "You withdrew; the team will be in touch" in sessions
        page = client.get(page_url(session)).content.decode()
        assert 'id="withdrew-notice"' in page
        assert withdraw_url(session) not in page

    def test_their_co_speaker_sees_no_flag(self, conference, enabled, client):
        session = published_session(conference, speakers=("Ada", "Grace"))
        withdraw_from_session(link_of(session, "Ada"))
        client.force_login(link_of(session, "Grace").presenter.user)
        assert "You withdrew" not in client.get(DASHBOARD).content.decode()
        page = client.get(page_url(session))
        assert 'id="withdrew-notice"' not in page.content.decode()
        assert page.context["can_withdraw"] is True

    def test_a_second_try_is_refused_on_both_the_page_and_the_post(
        self, conference, enabled, client
    ):
        session = published_session(conference, speakers=("Ada", "Grace"))
        client.force_login(link_of(session, "Ada").presenter.user)
        client.post(withdraw_url(session))
        for response in (
            client.get(withdraw_url(session), follow=True),
            client.post(withdraw_url(session), follow=True),
        ):
            assertRedirects(response, page_url(session))
            assert "You have already withdrawn" in response.content.decode()

    def test_a_message_too_long_is_sent_back(self, conference, enabled, client):
        session = published_session(conference)
        client.force_login(link_of(session, "Ada").presenter.user)
        response = client.post(withdraw_url(session), {"message": "x" * 2001})
        assert response.status_code == 200
        assert response.context["form"].errors["message"]
        session.refresh_from_db()
        assert session.status == SessionStatus.PUBLISHED

    def test_someone_not_on_the_session_cannot(self, conference, enabled, client):
        session = published_session(conference)
        other = published_session(
            conference, speakers=("Zed",), title="Another", room="Annex"
        )
        client.force_login(link_of(other, "Zed").presenter.user)
        assert client.get(withdraw_url(session)).status_code == 403
        assert client.post(withdraw_url(session)).status_code == 403
        session.refresh_from_db()
        assert session.status == SessionStatus.PUBLISHED

    def test_the_email_preface_keeps_other_states(self, conference, enabled):
        session = published_session(conference, speakers=("Ada", "Grace"))
        link = link_of(session, "Ada")
        withdraw_from_session(link)
        (listed,) = presenter_email_context(link.presenter)["sessions"]
        assert listed["state"] == "you withdrew"
        (theirs,) = presenter_email_context(link_of(session, "Grace").presenter)[
            "sessions"
        ]
        assert theirs["state"] is None


@pytest.mark.django_db
class TestTheOrganizersPages:
    def test_the_sessions_list_flags_it_until_they_act(
        self, conference, enabled, organizer, client
    ):
        session = published_session(conference, speakers=("Ada", "Grace"))
        client.force_login(organizer)
        assert "Speaker withdrew" not in client.get(SESSIONS).content.decode()
        link = link_of(session, "Ada")
        withdraw_from_session(link)
        assert "Speaker withdrew" in client.get(SESSIONS).content.decode()
        remove_presenter(link, actor=organizer)
        assert "Speaker withdrew" not in client.get(SESSIONS).content.decode()

    def test_a_sole_speakers_emails_say_cancelled(self, conference, enabled):
        session = published_session(conference, speakers=("Ada",))
        link = link_of(session, "Ada")
        withdraw_from_session(link)
        session.refresh_from_db()
        assert session.status == "CANCELLED"
        (line,) = presenter_email_context(link.presenter)["sessions"]
        assert line["state"] == "cancelled"

    def test_a_cancelled_session_shows_only_cancelled(
        self, conference, enabled, organizer, client
    ):
        session = published_session(conference, speakers=("Ada", "Grace"))
        withdraw_from_session(link_of(session, "Ada"))
        cancel_session(session, actor=organizer, notify=False)
        client.force_login(organizer)
        html = client.get(SESSIONS).content.decode()
        assert "Cancelled" in html and "Speaker withdrew" not in html
        page = client.get(session.get_absolute_url()).content.decode()
        assert "withdrew-notice" not in page
        # The record of who left stays on the presenter's row.
        assert "withdrew " in page

    def test_the_sessions_list_costs_the_same_for_one_withdrawal_or_three(
        self, conference, enabled, organizer, client
    ):
        """The badge is read from what the list already loads: more
        sessions with someone withdrawn cost no more queries."""

        def withdrawn(n):
            session = published_session(
                conference,
                speakers=(f"Ada{n}", f"Grace{n}"),
                title=f"Talk {n}",
                room=f"Room {n}",
            )
            withdraw_from_session(link_of(session, f"Ada{n}"))

        client.force_login(organizer)
        withdrawn(1)
        client.get(SESSIONS)
        with CaptureQueriesContext(connection) as one:
            html = client.get(SESSIONS).content.decode()
        assert html.count("Speaker withdrew") == 1
        withdrawn(2)
        withdrawn(3)
        with CaptureQueriesContext(connection) as three:
            html = client.get(SESSIONS).content.decode()
        assert html.count("Speaker withdrew") == 3
        assert len(one) == len(three)

    def test_the_session_page_names_who_when_and_why_with_both_actions(
        self, conference, enabled, organizer, client
    ):
        session = published_session(conference, speakers=("Ada", "Grace"))
        link = link_of(session, "Ada")
        withdraw_from_session(link, message="Flight <b>cancelled</b>")
        client.force_login(organizer)
        html = client.get(session.get_absolute_url()).content.decode()
        assert "Ada withdrew from this session" in html
        assert "Flight &lt;b&gt;cancelled&lt;/b&gt;" in html
        assert "Ada wrote:" in html
        start, end = html.index("<blockquote"), html.index("</blockquote>")
        quote = html[start:end]
        assert "bg-warning-subtle" in quote and "Flight &lt;b&gt;" in quote
        still_on = "This session still has an active speaker, so it is still on"
        assert (
            html.index("Flight &lt;b&gt;")
            < html.index(still_on)
            < html.index("Remove from session")
        )
        assert "reminders about its checklist" not in html
        assert "Remove Ada from the session, or cancel it." in html
        remove = reverse(
            "speakers:session_remove_presenter", args=[session.slug, link.pk]
        )
        assert html.count(f'action="{remove}"') == 2
        assert reverse("speakers:session_cancel", args=[session.slug]) in html

    def test_a_reader_of_the_program_sees_the_flag_without_the_actions(
        self, conference, enabled, client, join_team
    ):
        session = published_session(conference, speakers=("Ada", "Grace"))
        link = link_of(session, "Ada")
        withdraw_from_session(link)
        reader = User.objects.create_user(username="reader", email="r@example.com")
        join_team(reader, "Proposal reviewers")
        client.force_login(reader)
        html = client.get(session.get_absolute_url()).content.decode()
        assert "Ada withdrew from this session" in html
        assert "from the session, or cancel it." not in html
        remove = reverse(
            "speakers:session_remove_presenter", args=[session.slug, link.pk]
        )
        assert remove not in html

    def test_removing_from_the_notice_clears_it(
        self, conference, enabled, organizer, client
    ):
        session = published_session(conference, speakers=("Ada", "Grace"))
        link = link_of(session, "Ada")
        withdraw_from_session(link)
        client.force_login(organizer)
        response = client.post(
            reverse("speakers:session_remove_presenter", args=[session.slug, link.pk]),
            follow=True,
        )
        html = response.content.decode()
        assert "Removed Ada from the session." in html
        assert "withdrew-notice" not in html

    def test_putting_them_back_undoes_the_withdrawal(
        self, conference, enabled, organizer, client
    ):
        session = published_session(conference, speakers=("Ada", "Grace"))
        link = link_of(session, "Ada")
        withdraw_from_session(link, message="Flight cancelled")
        client.force_login(organizer)
        undo = reverse("speakers:session_undo_withdrawal", args=[session.slug, link.pk])
        assert (
            f'action="{undo}"'
            in client.get(session.get_absolute_url()).content.decode()
        )
        mail.outbox.clear()
        response = client.post(undo, follow=True)
        html = response.content.decode()
        assert "Ada is back on the session." in html
        assert "withdrew-notice" not in html
        link.refresh_from_db()
        assert not link.has_withdrawn and link.withdrawal_message == ""
        assert link.presenter in session_speakers(session)
        assert "Speaker withdrew" not in client.get(SESSIONS).content.decode()
        assert mail.outbox == []
        entry = ActivityLog.objects.get(action="session.withdrawal_undone")
        assert entry.actor == organizer
        assert entry.data == {"presenter_id": link.presenter_id, "confirmed": False}

    def test_putting_back_someone_who_has_not_withdrawn_is_refused(
        self, conference, enabled, organizer, client
    ):
        session = published_session(conference, speakers=("Ada", "Grace"))
        link = link_of(session, "Ada")
        client.force_login(organizer)
        undo = reverse("speakers:session_undo_withdrawal", args=[session.slug, link.pk])
        response = client.post(undo, follow=True)
        assert "They have not withdrawn from this session." in response.content.decode()
        assert not ActivityLog.objects.filter(action="session.withdrawal_undone")

    def test_putting_back_someone_taken_off_meanwhile_is_refused(
        self, conference, enabled, organizer
    ):
        session = published_session(conference, speakers=("Ada", "Grace"))
        link = link_of(session, "Ada")
        withdraw_from_session(link)
        remove_presenter(link_of(session, "Ada"), actor=organizer)
        with pytest.raises(SessionError, match="no longer on this session"):
            undo_withdrawal(link, actor=organizer)

    def test_putting_back_on_a_cancelled_session_is_refused(
        self, conference, enabled, organizer, client
    ):
        session = published_session(conference, speakers=("Ada", "Grace"))
        link = link_of(session, "Ada")
        withdraw_from_session(link)
        cancel_session(session, actor=organizer, notify=False)
        client.force_login(organizer)
        undo = reverse("speakers:session_undo_withdrawal", args=[session.slug, link.pk])
        response = client.post(undo, follow=True)
        assert "This session is cancelled: restore it first." in (
            response.content.decode()
        )
        link.refresh_from_db()
        assert link.has_withdrawn

    def test_only_organizers_can_put_them_back(self, conference, enabled, client):
        session = published_session(conference, speakers=("Ada", "Grace"))
        link = link_of(session, "Ada")
        withdraw_from_session(link)
        client.force_login(link_of(session, "Grace").presenter.user)
        undo = reverse("speakers:session_undo_withdrawal", args=[session.slug, link.pk])
        assert client.post(undo).status_code == 403
        link.refresh_from_db()
        assert link.has_withdrawn
