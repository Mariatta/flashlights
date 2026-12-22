import io
import re
from datetime import UTC, datetime, timedelta

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.core.exceptions import ValidationError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from pytest_django.asserts import assertRedirects

from portal.models import Conference
from speakers.checklists import (
    add_adhoc_item,
    block_item,
    complete_item,
    instantiate_presenter_checklist,
)
from speakers.constants import ItemOwner, ItemStatus, SessionStatus
from speakers.directory import write_presenters_csv
from speakers.forms import PresenterForm, liaison_candidates
from speakers.models import (
    ActivityLog,
    Invitation,
    InvitationStatus,
    Presenter,
    SessionPresenter,
)
from speakers.people import name_liaison_changes
from speakers.program_types import presenter_role, session_type
from speakers.reminders import send_checklist_digests
from speakers.seeds import seed_checklists
from speakers.services import (
    accept_invitation,
    cancel_session,
    change_presenter_role,
    send_invitation,
    submit_proposal,
)
from speakers.tables import invitation_badge
from tests.grants import LIAISE_ONLY, on_team
from volunteer.constants import ApplicationStatus
from volunteer.models import VolunteerProfile

from .factories import (
    add_presenter,
    make_invitation,
    make_presenter,
    make_session,
    make_settings,
)

LIST = reverse("speakers:presenter_list")


@pytest.fixture
def enabled(conference):
    return make_settings(conference)


@pytest.fixture
def organizer(db, grant_organizer):
    # Staff for the speakers views and on the Organizers
    # team for the Organize surface, which reads the permission.
    return grant_organizer(
        User.objects.create_user(
            username="organizer", email="org@example.com", is_staff=True
        )
    )


@pytest.fixture
def liaison(db, conference):
    """May be set as a liaison and reads nothing else of the program: the
    narrow case, where only their own presenters are theirs to see. The
    Speaker liaisons team itself manages the program."""
    return on_team(
        User.objects.create_user(
            username="liaison", email="liaison@example.com", first_name="Lena"
        ),
        "Liaising only",
        grants=LIAISE_ONLY,
    )


@pytest.fixture
def presenters(conference, enabled, liaison):
    session = make_session(conference, title="Django 101")
    ada = make_presenter(
        conference, display_name="Ada", email="ada@example.com", liaison=liaison
    )
    grace = make_presenter(conference, display_name="Grace", email="grace@example.com")
    add_presenter(session, ada)
    return {"session": session, "ada": ada, "grace": grace}


def _link_from_mail():
    return re.search(r"/speakers/invitations/[^\s)]+/", mail.outbox[-1].body).group(0)


@pytest.mark.django_db
class TestPresenterList:
    def test_access(self, client, portal_user, enabled):
        assertRedirects(client.get(LIST), reverse("account_login") + "?next=" + LIST)
        client.force_login(portal_user)
        assert client.get(LIST).status_code == 403

    def test_organizer_sees_all_with_columns(self, client, organizer, presenters):
        make_invitation(presenters["ada"], presenters["session"])
        client.force_login(organizer)
        response = client.get(LIST)
        content = response.content.decode()
        assert [p.display_name for p in response.context["table"].data] == [
            "Ada",
            "Grace",
        ]
        assert "Django 101" in content and "Presenter" in content
        assert "Lena" in content
        assert "Discord" in content  # the basic list reaches people
        assert "Not sent" in content  # the invitation column

    def test_liaison_scoped(self, client, liaison, presenters):
        client.force_login(liaison)
        response = client.get(LIST)
        assert [p.display_name for p in response.context["table"].data] == ["Ada"]
        assert client.get(presenters["grace"].get_absolute_url()).status_code == 404
        assert client.get(presenters["ada"].get_absolute_url()).status_code == 200

    def test_filters(self, client, organizer, presenters, liaison):
        client.force_login(organizer)
        rows = client.get(LIST, {"search": "grace@"}).context["table"].data
        assert [p.display_name for p in rows] == ["Grace"]
        rows = client.get(LIST, {"liaison": liaison.pk}).context["table"].data
        assert [p.display_name for p in rows] == ["Ada"]

    def test_query_count_constant(self, client, organizer, presenters, conference):
        client.force_login(organizer)
        with CaptureQueriesContext(connection) as before:
            client.get(LIST)
        for n in range(6):
            presenter = make_presenter(conference, user=organizer, liaison=organizer)
            add_presenter(presenters["session"], presenter)
            make_invitation(presenter, presenters["session"])
        with CaptureQueriesContext(connection) as after:
            client.get(LIST)
        assert len(after) == len(before)

    def test_rail_has_presenters(self, client, organizer, enabled):
        client.force_login(organizer)
        assert LIST in client.get(reverse("organizer_dashboard")).content.decode()

    def test_invitation_badge_none(self):
        assert "—" in invitation_badge(None)


@pytest.mark.django_db
class TestPresenterForms:
    def test_create(self, client, organizer, enabled, conference, liaison):
        client.force_login(organizer)
        assert client.get(reverse("speakers:presenter_create")).status_code == 200
        response = client.post(
            reverse("speakers:presenter_create"),
            {
                "display_name": "Grace Hopper",
                "email": "Grace@Example.com",
                "timezone": "America/New_York",
                "is_public": "on",
            },
        )
        presenter = Presenter.objects.get(email="grace@example.com")
        assertRedirects(response, presenter.get_absolute_url())
        assert presenter.conference == conference
        assert presenter.timezone == "America/New_York"
        assert ActivityLog.for_target(presenter).get().action == "presenter.created"

    def test_duplicate_email_rejected(self, presenters, conference):
        form = PresenterForm(
            data={"display_name": "Dup", "email": "ADA@example.com", "timezone": "UTC"},
            conference=conference,
        )
        assert form.errors == {
            "email": ["A presenter with this email already exists in this edition."]
        }

    def test_edit_keeps_own_email(self, presenters, conference):
        form = PresenterForm(
            data={
                "display_name": "Ada L",
                "email": "ada@example.com",
                "timezone": "UTC",
            },
            conference=conference,
            instance=presenters["ada"],
        )
        assert form.is_valid(), form.errors

    def test_liaison_candidates(self, conference, organizer, liaison, portal_user):
        """Whoever holds speakers.liaise_presenters: the Organizers and
        Speaker liaisons sets here, and superusers. An approved volunteer
        on no such team is not offered, nor is a staff flag, nor an
        inactive account. Sorted by name, and a blank first name sorts first."""
        VolunteerProfile.objects.create(user=portal_user, conference=conference)
        assert list(liaison_candidates(conference)) == [organizer, liaison]
        root = User.objects.create_user(username="root", is_superuser=True)
        helper = User.objects.create_user(username="helper", first_name="Zed")
        VolunteerProfile.objects.create(
            user=helper,
            conference=conference,
            application_status=ApplicationStatus.APPROVED,
        )
        staff = User.objects.create_user(username="staffy", is_staff=True)
        gone = User.objects.create_user(username="gone", is_staff=True, is_active=False)
        candidates = list(liaison_candidates(conference))
        assert root in candidates
        assert helper not in candidates
        assert staff not in candidates and gone not in candidates

    def test_pickers_name_people_with_their_username(
        self, client, organizer, liaison, presenters
    ):
        """A name alone does not tell two people apart, and a username
        alone says nothing; the pickers show both."""
        client.force_login(organizer)
        ada = presenters["ada"]
        form = client.get(reverse("speakers:presenter_edit", args=[ada.slug])).context[
            "form"
        ]
        labels = [
            form.fields["liaison"].label_from_instance(u)
            for u in form.fields["liaison"].queryset
        ]
        assert "Lena (liaison)" in labels and "organizer" in labels
        page = client.get(LIST, {"liaison": liaison.pk})
        field = page.context["filter"].form.fields["liaison"]
        assert field.label_from_instance(liaison) == "Lena (liaison)"

    def test_liaison_reads_but_cannot_edit(self, client, liaison, presenters):
        """A liaison sees their presenter but must not change the email an
        invitation goes to, nor hand the presenter to someone else."""
        ada = presenters["ada"]
        client.force_login(liaison)
        content = client.get(ada.get_absolute_url()).content.decode()
        assert content.count(reverse("speakers:presenter_edit", args=[ada.slug])) == 0
        url = reverse("speakers:presenter_edit", args=[ada.slug])
        assert client.get(url).status_code == 403
        response = client.post(
            url,
            {
                "display_name": "Mallory",
                "email": "attacker@example.com",
                "timezone": "Europe/London",
                "liaison": "",
            },
        )
        assert response.status_code == 403
        ada.refresh_from_db()
        assert ada.email == "ada@example.com" and ada.liaison == liaison
        other = reverse("speakers:presenter_edit", args=[presenters["grace"].slug])
        assert client.get(other).status_code == 403
        assert client.get(reverse("speakers:presenter_create")).status_code == 403

    def test_organizer_edits_a_presenter(self, client, organizer, presenters, liaison):
        ada = presenters["ada"]
        client.force_login(organizer)
        url = reverse("speakers:presenter_edit", args=[ada.slug])
        assert client.get(url).status_code == 200
        response = client.post(
            url,
            {
                "display_name": "Ada Lovelace",
                "email": "ada@example.com",
                "timezone": "Europe/London",
                "liaison": liaison.pk,
            },
        )
        assertRedirects(response, ada.get_absolute_url())
        ada.refresh_from_db()
        assert ada.display_name == "Ada Lovelace" and ada.timezone == "Europe/London"


@pytest.mark.django_db
class TestPresenterSlugUrls:
    def test_absolute_url_and_suffix(self, conference, enabled):
        ada = make_presenter(conference, display_name="Ada Lovelace")
        again = make_presenter(conference, display_name="Ada Lovelace")
        assert ada.get_absolute_url() == "/speakers/presenters/ada-lovelace/"
        assert again.slug == "ada-lovelace-2"
        ada.display_name = "Countess Lovelace"
        ada.save()
        assert ada.slug == "ada-lovelace"

    def test_edit_form_explains_the_address(self, client, organizer, presenters):
        client.force_login(organizer)
        page = client.get(
            reverse("speakers:presenter_edit", args=[presenters["grace"].slug])
        ).content.decode()
        assert "Web address" in page
        assert "organizers can always rename it" in page

    def test_reserved_name_and_non_latin_names(self, client, organizer, presenters):
        """Addresses are ASCII, so shared links never show percent-encoding;
        non-Latin names are transliterated rather than dropped, so no one
        gets a numbered placeholder."""
        conference = presenters["session"].conference
        me = make_presenter(conference, display_name="Me")
        assert me.slug == "me-2"
        li = make_presenter(conference, display_name="李华")
        theo = make_presenter(conference, display_name="Θεοδώρα")
        zoe = make_presenter(conference, display_name="Zoë Müller")
        assert (li.slug, theo.slug, zoe.slug) == ("li-hua", "theodora", "zoe-muller")
        assert li.get_absolute_url() == "/speakers/presenters/li-hua/"
        client.force_login(organizer)
        assert client.get(li.get_absolute_url()).status_code == 200
        assert client.get(theo.get_absolute_url()).status_code == 200
        # Organizer-typed non-Latin text is transliterated the same way.
        url = reverse("speakers:presenter_edit", args=[li.slug])
        client.post(
            url,
            {
                "display_name": "李华",
                "email": li.email,
                "timezone": "UTC",
                "slug": "Li 华",
            },
        )
        li.refresh_from_db()
        assert li.slug == "li-hua"
        li.slug = "me"
        with pytest.raises(ValidationError, match="reserved"):
            li.full_clean()

    def test_organizer_identity_change_logged_only_when_locked(
        self, client, organizer, presenters
    ):
        ada, grace = presenters["ada"], presenters["grace"]
        client.force_login(organizer)
        base = {"timezone": "UTC"}
        # Grace is on no scheduled session: a rename is routine.
        client.post(
            reverse("speakers:presenter_edit", args=[grace.slug]),
            {**base, "display_name": "Grace H.", "email": grace.email},
        )
        assert not ActivityLog.objects.filter(
            action="presenter.identity_changed"
        ).exists()
        session = presenters["session"]
        session.status = SessionStatus.SCHEDULED
        session.save()
        assert ada.identity_locked and not grace.identity_locked
        response = client.post(
            reverse("speakers:presenter_edit", args=[ada.slug]),
            {**base, "display_name": "Ada L.", "email": ada.email},
            follow=True,
        )
        entry = ActivityLog.objects.get(action="presenter.identity_changed")
        assert "Already scheduled: the display name changed" in (
            response.content.decode()
        )
        assert entry.data["changes"] == {
            "display_name": {"from": "Ada", "to": "Ada L."}
        }

    def test_a_change_of_liaison_is_on_record(
        self, client, organizer, liaison, presenters
    ):
        """Who is in charge of a speaker changes hands on the record, and the
        page names both; the log itself keeps ids only."""
        ada = presenters["ada"]
        client.force_login(organizer)
        url = reverse("speakers:presenter_edit", args=[ada.slug])
        base = {"display_name": "Ada", "timezone": "UTC", "email": ada.email}
        changes = ActivityLog.for_target(ada).filter(action="presenter.liaison_changed")
        client.post(url, {**base, "liaison": liaison.pk, "pronouns": "she/her"})
        assert not changes.exists()
        client.post(url, {**base, "liaison": organizer.pk})
        entry = changes.get()
        assert entry.actor == organizer
        assert entry.data == {"from": liaison.pk, "to": organizer.pk}
        assert not entry.message
        page = client.get(ada.get_absolute_url()).content.decode()
        assert "(from Lena to organizer)" in page
        client.post(url, base)
        page = client.get(ada.get_absolute_url()).content.decode()
        assert "(from organizer to nobody)" in page
        liaison.delete()
        page = client.get(ada.get_absolute_url()).content.decode()
        assert "(from a deleted account to organizer)" in page

    def test_naming_liaisons_costs_one_query(
        self, client, organizer, liaison, presenters, django_assert_num_queries
    ):
        ada = presenters["ada"]
        with django_assert_num_queries(1):
            name_liaison_changes(ActivityLog.for_target(ada))
        for old, new in ((None, liaison), (liaison, organizer), (organizer, None)):
            ActivityLog.record(
                ada.conference,
                "presenter.liaison_changed",
                target=ada,
                **{"from": old and old.pk, "to": new and new.pk},
            )
        with django_assert_num_queries(2):
            entries = name_liaison_changes(ActivityLog.for_target(ada))
        assert [(e.liaison_from, e.liaison_to) for e in entries] == [
            ("organizer", "nobody"),
            ("Lena", "organizer"),
            ("nobody", "Lena"),
        ]

    def test_later_entries_do_not_push_these_changes_off_the_page(
        self, client, organizer, liaison, presenters
    ):
        """Activity is the latest twenty, and these two whatever came after,
        in the same number of queries however many there are."""
        ada = presenters["ada"]

        def record(action, **data):
            ActivityLog.record(ada.conference, action, target=ada, **data)

        record("item.done")
        record("presenter.email_changed")
        record("presenter.liaison_changed", **{"from": None, "to": liaison.pk})
        ActivityLog.for_target(ada).update(
            creation_date=datetime(2024, 3, 5, 9, 30, tzinfo=UTC)
        )
        for _ in range(20):
            record("item.reopened")
        client.force_login(organizer)
        with CaptureQueriesContext(connection) as before:
            response = client.get(ada.get_absolute_url())
        shown = [entry.action for entry in response.context["activity"]]
        assert shown == ["item.reopened"] * 20 + [
            "presenter.liaison_changed",
            "presenter.email_changed",
        ]
        html = response.content.decode()
        assert "(from nobody to Lena)" in html
        assert "5 Mar 2024 09:30" in html  # kept for years, so it says which
        for _ in range(3):
            record("presenter.liaison_changed", **{"from": liaison.pk, "to": None})
        with CaptureQueriesContext(connection) as after:
            client.get(ada.get_absolute_url())
        assert len(after) == len(before)

    def test_a_change_of_email_is_on_record_without_the_address(
        self, client, organizer, liaison, presenters
    ):
        ada = presenters["ada"]
        client.force_login(organizer)
        url = reverse("speakers:presenter_edit", args=[ada.slug])
        base = {"display_name": "Ada", "timezone": "UTC", "liaison": liaison.pk}
        # The same address in capitals is saved as it was: not a change.
        client.post(url, {**base, "email": "ADA@example.com"})
        assert not ActivityLog.for_target(ada).exists()
        client.post(url, {**base, "email": "new@example.com"})
        entry = ActivityLog.for_target(ada).get()
        assert entry.action == "presenter.email_changed"
        assert entry.actor == organizer
        assert entry.data == {} and entry.message == ""
        page = client.get(ada.get_absolute_url()).content.decode()
        assert "presenter.email_changed" in page

    def test_organizer_edits_slug_clash_refused(self, client, organizer, presenters):
        grace = presenters["grace"]
        other = make_presenter(presenters["session"].conference, display_name="Mary")
        client.force_login(organizer)
        url = reverse("speakers:presenter_edit", args=[grace.slug])
        base = {
            "display_name": grace.display_name,
            "email": grace.email,
            "timezone": "UTC",
        }
        response = client.post(url, {**base, "slug": other.slug})
        assert "already uses this address" in response.content.decode()
        response = client.post(url, {**base, "slug": "grace-h"})
        grace.refresh_from_db()
        assert grace.slug == "grace-h"
        assertRedirects(response, "/speakers/presenters/grace-h/")
        assert client.get("/speakers/presenters/no-such-person/").status_code == 404


@pytest.mark.django_db
class TestPresenterDetail:
    def test_history_and_actions(self, client, organizer, presenters):
        ada, session = presenters["ada"], presenters["session"]
        ada.bio_md = "Wrote the **first** program"
        ada.pronouns = "she/her"
        ada.website_url = "https://ada.example.com"
        ada.github_username = "ada"
        ada.save()
        invitation = make_invitation(ada, session)
        send_invitation(invitation)
        client.force_login(organizer)
        content = client.get(ada.get_absolute_url()).content.decode()
        assert "<strong>first</strong>" in content
        assert "she/her" in content
        assert "Django 101" in content
        assert "Sent" in content
        assert reverse("speakers:invitation_resend", args=[invitation.pk]) in content
        assert reverse("speakers:invitation_cancel", args=[invitation.pk]) in content
        assert "not linked yet" in content
        assert "Lena" in content
        assert "https://ada.example.com" in content

    def test_latest_invitation_without_prefetch(self, presenters):
        ada = presenters["ada"]
        assert Presenter.objects.get(pk=ada.pk).latest_invitation is None
        first = make_invitation(ada, presenters["session"])
        second = make_invitation(ada)
        assert Presenter.objects.get(pk=ada.pk).latest_invitation == second
        assert first.status == InvitationStatus.DRAFT

    def test_no_invitations_yet(self, client, organizer, presenters):
        client.force_login(organizer)
        content = client.get(presenters["grace"].get_absolute_url()).content.decode()
        assert "No invitation sent yet" in content
        assert "Not on any session yet" in content


@pytest.mark.django_db
class TestSessionPresenterActions:
    def test_add_and_remove(self, client, organizer, presenters, conference):
        session, grace = presenters["session"], presenters["grace"]
        presenter_role_pk = presenter_role(conference, "PRESENTER").pk
        client.force_login(organizer)
        content = client.get(session.get_absolute_url()).content.decode()
        assert "Add presenter" in content
        # The role select offers only what a workshop allows, preselected.
        form = client.get(session.get_absolute_url()).context["add_presenter_form"]
        assert [r.code for r in form.fields["role"].queryset] == ["PRESENTER"]
        assert form.fields["role"].initial == presenter_role_pk
        url = reverse("speakers:session_add_presenter", args=[session.slug])
        response = client.post(url, {"presenter": grace.pk, "role": presenter_role_pk})
        assertRedirects(response, session.get_absolute_url())
        link = session.session_presenters.get(presenter=grace)
        assert link.role.code == "PRESENTER"
        assert link.is_required is False
        # Already on the session: the select no longer offers them.
        response = client.post(
            url,
            {"presenter": grace.pk, "role": presenter_role_pk},
            follow=True,
        )
        assert "Could not add the presenter" in response.content.decode()
        assert session.session_presenters.count() == 2
        # A role the type does not allow is refused by the form.
        panelist = presenter_role(conference, "PANELIST").pk
        ada_two = make_presenter(conference, display_name="Zed")
        response = client.post(
            url, {"presenter": ada_two.pk, "role": panelist, "order": 4}, follow=True
        )
        assert "Could not add the presenter" in response.content.decode()
        assert "role" in response.content.decode()
        remove = reverse(
            "speakers:session_remove_presenter", args=[session.slug, link.pk]
        )
        assertRedirects(client.post(remove), session.get_absolute_url())
        assert session.session_presenters.filter(presenter=grace).exists() is False
        actions = [e.action for e in ActivityLog.for_target(session)]
        assert actions == ["session.presenter_removed", "session.presenter_added"]

    def test_remove_cancels_their_invitation_and_reverts_the_session(
        self, client, organizer, presenters, send
    ):
        """A removed presenter's link must stop working, and a session left
        with no open invitation goes back to Draft."""
        session, ada = presenters["session"], presenters["ada"]
        invitation = make_invitation(ada, session)
        send(invitation)
        link_url = _link_from_mail()
        session.refresh_from_db()
        assert session.status == SessionStatus.INVITED
        client.force_login(organizer)
        link = session.session_presenters.get(presenter=ada)
        client.post(
            reverse("speakers:session_remove_presenter", args=[session.slug, link.pk])
        )
        invitation.refresh_from_db()
        session.refresh_from_db()
        assert invitation.status == InvitationStatus.CANCELLED
        assert session.status == SessionStatus.DRAFT
        client.logout()
        assert client.get(link_url).context["reason"] == "cancelled"
        assert ActivityLog.objects.filter(
            action="session.presenter_removed", data__presenter_id=ada.pk
        ).exists()

    def test_remove_skips_their_open_items_for_that_session(
        self, client, organizer, presenters, conference
    ):
        """Nobody is chased for a session they were taken off: their open
        items for it are skipped, what they did stays done, and their
        items elsewhere are untouched."""
        session, ada = presenters["session"], presenters["ada"]
        other = make_session(conference, title="Another session")
        add_presenter(other, ada)
        due = timezone.localdate() + timedelta(days=3)
        chased = add_adhoc_item(
            conference,
            "Send your slides",
            ItemOwner.SPEAKER,
            presenter=ada,
            session=session,
            due_date=due,
        )
        done = add_adhoc_item(
            conference, "Sign", ItemOwner.SPEAKER, presenter=ada, session=session
        )
        complete_item(done)
        elsewhere = add_adhoc_item(
            conference, "Bio", ItemOwner.SPEAKER, presenter=ada, session=other
        )
        general = add_adhoc_item(conference, "Guide", ItemOwner.SPEAKER, presenter=ada)
        client.force_login(organizer)
        link = session.session_presenters.get(presenter=ada)
        client.post(
            reverse("speakers:session_remove_presenter", args=[session.slug, link.pk])
        )
        for item in (chased, done, elsewhere, general):
            item.refresh_from_db()
        assert chased.status == ItemStatus.SKIPPED
        assert done.status == ItemStatus.DONE
        assert elsewhere.status == ItemStatus.TODO
        assert general.status == ItemStatus.TODO
        entry = ActivityLog.objects.get(action="session.presenter_removed")
        assert entry.data["skipped_item_ids"] == [chased.pk]
        mail.outbox.clear()
        assert send_checklist_digests(conference) == 0
        assert mail.outbox == []

    def test_remove_keeps_session_invited_while_others_are_pending(
        self, client, organizer, presenters, send
    ):
        session, ada = presenters["session"], presenters["ada"]
        grace = presenters["grace"]
        add_presenter(session, grace)
        send(make_invitation(ada, session))
        send(make_invitation(grace, session))
        client.force_login(organizer)
        link = session.session_presenters.get(presenter=ada)
        client.post(
            reverse("speakers:session_remove_presenter", args=[session.slug, link.pk])
        )
        session.refresh_from_db()
        assert session.status == SessionStatus.INVITED  # Grace is still invited

    def test_invite_refuses_an_over_long_note(self, client, organizer, presenters):
        session, ada = presenters["session"], presenters["ada"]
        link = session.session_presenters.get(presenter=ada)
        client.force_login(organizer)
        mail.outbox.clear()
        response = client.post(
            reverse("speakers:session_invite", args=[session.slug, link.pk]),
            {"message_md": "x" * 2001},
            follow=True,
        )
        assert "Could not send" in response.content.decode()
        assert mail.outbox == [] and not Invitation.objects.exists()

    def test_adding_a_presenter_who_accepted_generally_confirms_nobody(
        self, client, organizer, presenters, conference
    ):
        """Accepting a general invitation says yes to no session: someone
        added to one afterwards is invited to it like anyone else."""
        seed_checklists(conference)
        grace = presenters["grace"]
        general = make_invitation(grace)
        send_invitation(general)
        accept_invitation(general)
        talk = make_session(conference, kind="TALK", title="Later talk")
        client.force_login(organizer)
        before = len(mail.outbox)
        response = client.post(
            reverse("speakers:session_add_presenter", args=[talk.slug]),
            {
                "presenter": grace.pk,
                "role": presenter_role(conference, "PRESENTER").pk,
                "is_required": "on",
            },
            follow=True,
        )
        assert "Added Grace" in response.content.decode()
        assert "confirmed" not in response.content.decode().split("Added Grace")[1][:80]
        assert talk.session_presenters.get().is_confirmed is False
        assert not grace.checklist_items.filter(session=talk).exists()
        talk.refresh_from_db()
        assert talk.status == SessionStatus.DRAFT
        assert len(mail.outbox) == before

    def test_change_role_moves_the_checklist(self, client, organizer, conference):
        make_settings(conference)
        seed_checklists(conference)
        panel = make_session(conference, kind="PANEL", title="Panel")
        panelist = presenter_role(conference, "PANELIST")
        moderator = presenter_role(conference, "MODERATOR")
        # Added as a moderator by mistake: the panelist checklist is the one
        # they should have.
        presenter = make_presenter(conference, display_name="Dexter")
        link = add_presenter(panel, presenter, role=moderator, confirmed=True)
        before = set(presenter.checklist_items.values_list("title", flat=True))
        client.force_login(organizer)
        content = client.get(panel.get_absolute_url()).content.decode()
        assert "Change role" in content
        url = reverse("speakers:session_edit_presenter", args=[panel.slug, link.pk])
        response = client.post(
            url,
            {
                f"link{link.pk}-role": panelist.pk,
                f"link{link.pk}-is_required": "on",
            },
            follow=True,
        )
        body = response.content.decode()
        assert "Dexter is now Panelist" in body and "open item(s) dropped" in body
        link.refresh_from_db()
        assert link.role == panelist
        assert link.is_required is True and link.is_confirmed is True
        titles = set(presenter.checklist_items.values_list("title", flat=True))
        assert titles and titles != before
        assert presenter.checklist_items.filter(
            template_item__template__role=panelist
        ).exists()
        # Back to moderator: open panelist items go, anything done stays.
        done = presenter.checklist_items.filter(
            status=ItemStatus.TODO, auto_complete_rule="", is_waiting=False
        ).first()
        complete_item(done, actor=organizer)
        client.post(
            url,
            {f"link{link.pk}-role": moderator.pk, f"link{link.pk}-order": 1},
        )
        titles = set(presenter.checklist_items.values_list("title", flat=True))
        assert done.title in titles  # kept, it was done
        assert presenter.checklist_items.filter(
            template_item__template__role=moderator
        ).exists()
        assert not presenter.checklist_items.filter(
            template_item__template__role=panelist, status=ItemStatus.TODO
        ).exists()
        entry = ActivityLog.objects.filter(
            action="session.presenter_role_changed"
        ).last()
        assert entry.data["presenter_id"] == presenter.pk and entry.actor == organizer

    def test_a_blocked_item_of_the_old_role_goes_with_it(
        self, client, organizer, conference
    ):
        """ "Open" means blocked as well as to do: a note about work this
        presenter is no longer down for should not follow them."""
        make_settings(conference)
        seed_checklists(conference)
        panel = make_session(conference, kind="PANEL", title="Panel two")
        panelist = presenter_role(conference, "PANELIST")
        moderator = presenter_role(conference, "MODERATOR")
        presenter = make_presenter(conference, display_name="Robin")
        link = add_presenter(panel, presenter, role=panelist, confirmed=True)
        instantiate_presenter_checklist(link)
        blocked = presenter.checklist_items.filter(
            status=ItemStatus.TODO, auto_complete_rule=""
        ).first()
        block_item(blocked, "Waiting on the venue", actor=organizer)
        change_presenter_role(link, moderator, actor=organizer)
        assert not presenter.checklist_items.filter(pk=blocked.pk).exists()

    def test_a_failed_role_change_leaves_the_old_checklist_alone(
        self, organizer, conference, monkeypatch
    ):
        """The swap deletes, saves and instantiates; a failure part way
        through must not leave the presenter with neither checklist."""
        make_settings(conference)
        seed_checklists(conference)
        panel = make_session(conference, kind="PANEL", title="Panel three")
        panelist = presenter_role(conference, "PANELIST")
        presenter = make_presenter(conference, display_name="Sam")
        link = add_presenter(panel, presenter, role=panelist, confirmed=True)
        instantiate_presenter_checklist(link)
        before = set(presenter.checklist_items.values_list("pk", flat=True))
        assert before

        def boom(*args, **kwargs):
            raise RuntimeError("the rules engine fell over")

        monkeypatch.setattr("speakers.services.evaluate_items", boom)
        with pytest.raises(RuntimeError):
            change_presenter_role(
                link, presenter_role(conference, "MODERATOR"), actor=organizer
            )
        link.refresh_from_db()
        assert link.role == panelist
        assert set(presenter.checklist_items.values_list("pk", flat=True)) == before

    def test_change_role_without_role_change_only_updates_the_flag(
        self, client, organizer, presenters, conference
    ):
        session = presenters["session"]
        link = session.session_presenters.get()
        client.force_login(organizer)
        url = reverse("speakers:session_edit_presenter", args=[session.slug, link.pk])
        client.post(
            url,
            {
                f"link{link.pk}-role": presenter_role(conference, "PRESENTER").pk,
                f"link{link.pk}-is_required": "on",
            },
        )
        link.refresh_from_db()
        assert link.is_required is True  # the flag moved, the role did not
        assert not ActivityLog.objects.filter(
            action="session.presenter_role_changed"
        ).exists()
        # A role this session's type does not allow is refused.
        response = client.post(
            url,
            {
                f"link{link.pk}-role": presenter_role(conference, "PERFORMER").pk,
            },
            follow=True,
        )
        assert "pick a valid role" in response.content.decode()

    def test_unconfirmed_presenter_role_change_creates_no_checklist(self, conference):
        make_settings(conference)
        seed_checklists(conference)
        session = make_session(conference, kind="PANEL")
        link = add_presenter(
            session,
            make_presenter(conference),
            role=presenter_role(conference, "PANELIST"),
        )
        moderator = presenter_role(conference, "MODERATOR")
        assert change_presenter_role(link, moderator) == (0, 0)
        assert link.presenter.checklist_items.count() == 0

    def test_liaison_cannot_add(self, client, liaison, presenters):
        client.force_login(liaison)
        url = reverse(
            "speakers:session_add_presenter", args=[presenters["session"].slug]
        )
        assert (
            client.post(url, {"presenter": presenters["grace"].pk}).status_code == 403
        )

    def test_invite_then_resend_reuses_open_invitation(
        self, client, organizer, presenters
    ):
        session = presenters["session"]
        link = session.session_presenters.get()
        client.force_login(organizer)
        mail.outbox.clear()
        url = reverse("speakers:session_invite", args=[session.slug, link.pk])
        assertRedirects(
            client.post(url, {"message_md": "Please *come*"}),
            session.get_absolute_url(),
        )
        invitation = Invitation.objects.get()
        assert invitation.invited_by == organizer
        assert invitation.message_md == "Please *come*"
        assert invitation.status == InvitationStatus.SENT
        session.refresh_from_db()
        assert session.status == SessionStatus.INVITED
        first_link = _link_from_mail()
        content = client.get(session.get_absolute_url()).content.decode()
        assert "Resend invitation" in content and "Please *come*" in content
        client.post(url, {"message_md": "Please come!"})
        assert Invitation.objects.count() == 1
        assert len(mail.outbox) == 2
        client.logout()
        assert client.get(first_link).context["reason"] == "superseded"
        assert client.get(_link_from_mail()).status_code == 200

    def test_invite_after_accept_creates_new_invitation(
        self, client, organizer, presenters
    ):
        session, ada = presenters["session"], presenters["ada"]
        link = session.session_presenters.get()
        invitation = make_invitation(ada, session)
        send_invitation(invitation)
        invitation.accepted_at = invitation.sent_at
        invitation.save()
        client.force_login(organizer)
        client.post(reverse("speakers:session_invite", args=[session.slug, link.pk]))
        assert Invitation.objects.count() == 2


@pytest.mark.django_db
class TestInvitationActions:
    def test_resend_invalidates_previous_link(
        self, client, organizer, presenters, send
    ):
        invitation = make_invitation(presenters["ada"], presenters["session"])
        send(invitation)
        old_link = _link_from_mail()
        client.force_login(organizer)
        response = client.post(
            reverse("speakers:invitation_resend", args=[invitation.pk])
        )
        assertRedirects(response, presenters["ada"].get_absolute_url())
        client.logout()
        assert client.get(old_link).context["reason"] == "superseded"
        assert client.get(_link_from_mail()).status_code == 200

    def test_resend_accepted_refused(self, client, organizer, presenters):
        invitation = make_invitation(presenters["ada"], presenters["session"])
        send_invitation(invitation)
        invitation.accepted_at = invitation.sent_at
        invitation.save()
        client.force_login(organizer)
        response = client.post(
            reverse("speakers:invitation_resend", args=[invitation.pk]), follow=True
        )
        assert "already been accepted" in response.content.decode()

    def test_cancel(self, client, organizer, presenters, send):
        invitation = make_invitation(presenters["ada"], presenters["session"])
        send(invitation)
        link = _link_from_mail()
        client.force_login(organizer)
        response = client.post(
            reverse("speakers:invitation_cancel", args=[invitation.pk]), follow=True
        )
        assert "Invitation cancelled" in response.content.decode()
        invitation.refresh_from_db()
        assert invitation.status == InvitationStatus.CANCELLED
        response = client.post(
            reverse("speakers:invitation_cancel", args=[invitation.pk]), follow=True
        )
        assert "Only an open invitation" in response.content.decode()
        client.logout()
        assert client.get(link).context["reason"] == "cancelled"

    def test_other_edition_invitation_404(self, client, organizer, presenters):
        other = Conference.objects.create(year=2024, name="Old", slug="2024")
        invitation = make_invitation(make_presenter(other))
        client.force_login(organizer)
        url = reverse("speakers:invitation_cancel", args=[invitation.pk])
        assert client.post(url).status_code == 404


@pytest.mark.django_db
class TestEndToEnd:
    def test_create_session_add_presenter_invite_accept(
        self, client, organizer, enabled, conference
    ):
        client.force_login(organizer)
        client.post(
            reverse("speakers:session_create"),
            {
                "kind": session_type(conference, "WORKSHOP").pk,
                "delivery": "LIVE",
                "title": "Testing 101",
            },
        )
        session = conference.sessions.get()
        client.post(
            reverse("speakers:presenter_create"),
            {
                "display_name": "Ada Lovelace",
                "email": "ada@example.com",
                "timezone": "UTC",
            },
        )
        presenter = conference.presenters.get()
        client.post(
            reverse("speakers:session_add_presenter", args=[session.slug]),
            {
                "presenter": presenter.pk,
                "role": presenter_role(conference, "PRESENTER").pk,
                "is_required": "on",
            },
        )
        link = session.session_presenters.get()
        mail.outbox.clear()
        client.post(
            reverse("speakers:session_invite", args=[session.slug, link.pk]),
            {"message_md": "We'd love to have you."},
        )
        client.logout()
        accept_link = _link_from_mail()
        page = client.get(accept_link)
        assert "Testing 101" in page.content.decode()
        response = client.post(accept_link, {"action": "accept"})
        assertRedirects(
            response, reverse("speakers:index"), fetch_redirect_response=False
        )
        link.refresh_from_db()
        session.refresh_from_db()
        presenter.refresh_from_db()
        assert link.is_confirmed is True
        assert session.status == SessionStatus.CONFIRMED
        assert presenter.user.email == "ada@example.com"
        client.force_login(organizer)
        content = client.get(presenter.get_absolute_url()).content.decode()
        assert "Accepted" in content and "linked" not in content.split("Account")[0]
        assert "Accepted" in client.get(LIST).content.decode()


@pytest.mark.django_db
class TestInviteFromPresenterPage:
    def test_not_invited_hides_checklists_and_offers_send(
        self, client, organizer, presenters, conference
    ):
        ada = presenters["ada"]
        client.force_login(organizer)
        content = client.get(ada.get_absolute_url()).content.decode()
        assert "Not invited yet" in content
        assert "Send invitation" in content and "Their to-dos" not in content
        assert reverse("speakers:presenter_invite", args=[ada.slug]) in content
        assert "Django 101 (Presenter)" in content
        assert "The event in general" in content

    def test_send_to_session_then_resend(self, client, organizer, presenters):
        ada, session = presenters["ada"], presenters["session"]
        client.force_login(organizer)
        mail.outbox.clear()
        url = reverse("speakers:presenter_invite", args=[ada.slug])
        response = client.post(
            url, {"session": session.pk, "message_md": "Please *come*"}, follow=True
        )
        assert f"Invitation sent to {ada.email}" in response.content.decode()
        invitation = Invitation.objects.get()
        assert invitation.session == session and invitation.invited_by == organizer
        assert invitation.message_md == "Please *come*"
        first_link = _link_from_mail()
        content = client.get(ada.get_absolute_url()).content.decode()
        assert "Invited on" in content and "not yet accepted" in content
        assert "Not opened yet" in content
        assert "Resend invitation" in content
        assert "Their to-dos" in content
        response = client.post(
            url, {"session": session.pk, "message_md": ""}, follow=True
        )
        assert "Invitation resent" in response.content.decode()
        assert Invitation.objects.count() == 1 and len(mail.outbox) == 2
        client.logout()
        assert client.get(first_link).context["reason"] == "superseded"

    def test_general_invitation_and_accepted_state(self, client, organizer, presenters):
        ada = presenters["ada"]
        client.force_login(organizer)
        client.post(
            reverse("speakers:presenter_invite", args=[ada.slug]), {"session": ""}
        )
        invitation = Invitation.objects.get()
        assert invitation.session is None
        invitation.opened_at = invitation.accepted_at = invitation.sent_at
        # Accepted when a general invitation still made someone a speaker.
        invitation.made_speaker = True
        invitation.save()
        content = client.get(ada.get_absolute_url()).content.decode()
        assert "Accepted on" in content and "Last invitation sent" in content
        # They are on a session they never accepted, so the form stays.
        assert "1 session still needs their acceptance." in content

    def test_opened_shown(self, client, organizer, presenters):
        ada = presenters["ada"]
        invitation = make_invitation(ada, presenters["session"])
        send_invitation(invitation)
        invitation.opened_at = invitation.sent_at
        invitation.save()
        client.force_login(organizer)
        assert "Opened" in client.get(ada.get_absolute_url()).content.decode()

    def test_invite_to_any_session_adds_them_with_the_role(
        self, client, organizer, presenters
    ):
        """The form lists their sessions, every other live session of the
        edition, and the conference in general; picking a new session links
        the presenter to it with the chosen role before the email goes out."""
        ada, theirs = presenters["ada"], presenters["session"]
        panel = make_session(theirs.conference, title="Careers panel", kind="PANEL")
        cancelled = make_session(theirs.conference, title="Gone")
        cancelled.cancel()
        make_session(theirs.conference, title="Coffee", kind="BREAK")
        client.force_login(organizer)
        form = client.get(ada.get_absolute_url()).context["invite_form"]
        groups = dict(form.fields["session"].choices[1:])
        assert [label for _, label in groups["Their sessions"]] == [
            "Django 101 (Presenter)"
        ]
        assert [label for _, label in groups["Other sessions"]] == [
            "Careers panel (Panel)"
        ]
        moderator = presenter_role(theirs.conference, "MODERATOR")
        response = client.post(
            reverse("speakers:presenter_invite", args=[ada.slug]),
            {"session": panel.pk, "role": moderator.pk},
            follow=True,
        )
        content = response.content.decode()
        assert "Added to Careers panel as Moderator" in content
        link = SessionPresenter.objects.get(session=panel, presenter=ada)
        assert link.role == moderator
        invitation = Invitation.objects.get()
        assert invitation.session == panel and invitation.sent_at
        assert ActivityLog.objects.filter(
            action="session.presenter_added", data__presenter_id=ada.pk
        ).exists()
        # No role given: the type's own default, which a talk sets to
        # Presenter. A role the type does not allow is refused.
        talk = make_session(theirs.conference, title="A talk", kind="TALK")
        client.post(
            reverse("speakers:presenter_invite", args=[ada.slug]), {"session": talk.pk}
        )
        assert SessionPresenter.objects.get(session=talk, presenter=ada).role == (
            session_type(theirs.conference, "TALK").default_role
        )
        # A type someone left without a default role, and no role picked.
        roleless = session_type(theirs.conference, "OTHER")
        roleless.default_role = None
        roleless.save(update_fields=["default_role"])
        odd = make_session(theirs.conference, title="Odd one", kind=roleless)
        response = client.post(
            reverse("speakers:presenter_invite", args=[ada.slug]),
            {"session": odd.pk},
            follow=True,
        )
        assert "A Other has no role to add them with." in response.content.decode()
        assert not SessionPresenter.objects.filter(session=odd, presenter=ada)
        keynote = make_session(theirs.conference, title="A keynote", kind="KEYNOTE")
        response = client.post(
            reverse("speakers:presenter_invite", args=[ada.slug]),
            {
                "session": keynote.pk,
                "role": presenter_role(theirs.conference, "PERFORMER").pk,
            },
            follow=True,
        )
        # The form's own reason reaches the organizer, not just "pick one".
        assert "A Keynote has no Performer role." in response.content.decode()
        assert not SessionPresenter.objects.filter(session=keynote, presenter=ada)

    def test_new_session_for_someone_who_accepted_generally_invites_them(
        self, client, organizer, presenters
    ):
        ada, theirs = presenters["ada"], presenters["session"]
        general = make_invitation(ada, None)
        send_invitation(general)
        accept_invitation(general)
        talk = make_session(theirs.conference, title="A talk", kind="TALK")
        client.force_login(organizer)
        response = client.post(
            reverse("speakers:presenter_invite", args=[ada.slug]),
            {
                "session": talk.pk,
                "role": presenter_role(theirs.conference, "PRESENTER").pk,
            },
            follow=True,
        )
        content = response.content.decode()
        assert "Added to A talk as Presenter" in content
        assert "Invitation sent" in content
        link = SessionPresenter.objects.get(session=talk, presenter=ada)
        assert link.is_confirmed is False
        assert Invitation.objects.filter(session=talk, presenter=ada).exists()

    def test_the_page_tells_a_general_acceptance_from_a_yes_to_a_session(
        self, client, organizer, presenters
    ):
        """An account from an invitation to propose is not an acceptance,
        and the form to invite them to a session stays."""
        ada = presenters["ada"]
        general = make_invitation(ada, None)
        send_invitation(general)
        accept_invitation(general)
        client.force_login(organizer)
        page = client.get(ada.get_absolute_url()).content.decode()
        assert "Invited to propose a session, and has an account since" in page
        assert "Accepted on" not in page
        assert reverse("speakers:presenter_invite", args=[ada.slug]) in page

    def test_the_page_says_when_an_accepted_presenter_is_owed_an_invitation(
        self, client, organizer, presenters
    ):
        ada, theirs = presenters["ada"], presenters["session"]
        invitation = make_invitation(ada, theirs)
        send_invitation(invitation)
        accept_invitation(invitation)
        client.force_login(organizer)
        url = reverse("speakers:presenter_invite", args=[ada.slug])
        page = client.get(ada.get_absolute_url()).content.decode()
        assert "Accepted on" in page and url not in page
        add_presenter(make_session(theirs.conference, title="Another"), ada)
        page = client.get(ada.get_absolute_url()).content.decode()
        assert "1 session still needs their acceptance." in page
        assert url in page

    def test_the_list_says_what_an_acceptance_was_to(
        self, client, organizer, presenters
    ):
        """Only a yes to a session on the program reads "Accepted"."""
        ada, grace = presenters["ada"], presenters["grace"]
        general = make_invitation(grace, None)
        send_invitation(general)
        accept_invitation(general)
        proposed = make_session(presenters["session"].conference, title="An idea")
        add_presenter(proposed, grace)
        submit_proposal(grace, proposed)
        add_presenter(proposed, ada)
        invitation = make_invitation(ada, proposed)
        send_invitation(invitation)
        accept_invitation(invitation)
        client.force_login(organizer)
        # Ada's own page does not call it accepted either.
        detail = client.get(ada.get_absolute_url()).content.decode()
        assert "On a proposal since" in detail and "Accepted on" not in detail
        page = client.get(LIST).content.decode()
        assert "Invited to propose" in page and "On a proposal" in page
        assert ">Accepted<" not in page
        # The export says the same.
        rows = Presenter.objects.filter(pk__in=[ada.pk, grace.pk]).with_listing_data()
        out = write_presenters_csv(
            rows, io.StringIO(), presenters["session"].conference
        ).getvalue()
        assert "Invited to propose" in out and "On a proposal" in out
        assert "Accepted" not in out

    def test_their_own_proposal_and_a_cancelled_session_are_not_owed_one(
        self, client, organizer, presenters
    ):
        ada, theirs = presenters["ada"], presenters["session"]
        invitation = make_invitation(ada, theirs)
        send_invitation(invitation)
        accept_invitation(invitation)
        own = make_session(theirs.conference, title="My own idea")
        add_presenter(own, ada)
        submit_proposal(ada, own)
        off = make_session(theirs.conference, title="Called off")
        add_presenter(off, ada)
        cancel_session(off, actor=organizer)
        client.force_login(organizer)
        page = client.get(ada.get_absolute_url()).content.decode()
        assert "Accepted on" in page
        assert "their acceptance" not in page

    def test_rejects_a_session_from_another_edition(
        self, client, organizer, presenters
    ):
        ada = presenters["ada"]
        other = Conference.objects.create(year=2024, name="Old", slug="old")
        stranger = make_session(other, title="Not here")
        client.force_login(organizer)
        for value in (stranger.pk, "abc"):
            response = client.post(
                reverse("speakers:presenter_invite", args=[ada.slug]),
                {
                    "session": value,
                    "role": presenter_role(ada.conference, "PRESENTER").pk,
                },
                follow=True,
            )
            assert "Pick a session of this edition" in response.content.decode()
        assert Invitation.objects.count() == 0
        assert not SessionPresenter.objects.filter(presenter=ada, session=stranger)

    def test_organizer_only(self, client, liaison, presenters):
        client.force_login(liaison)
        url = reverse("speakers:presenter_invite", args=[presenters["ada"].slug])
        assert client.post(url, {"session": ""}).status_code == 403


@pytest.mark.django_db
class TestInvitationPreview:
    """The sender sees the whole email before it goes out."""

    URL = reverse("speakers:invitation_preview")

    def test_pages_offer_the_preview_without_rendering_it(
        self, client, organizer, presenters
    ):
        """The box arrives empty and htmx fills it when the form opens, so a
        page carries no email nobody asked to see."""
        ada, session = presenters["ada"], presenters["session"]
        make_invitation(ada, session, message_md="Bring *cake*")
        client.force_login(organizer)
        for url in (ada.get_absolute_url(), session.get_absolute_url()):
            content = client.get(url).content.decode()
            assert "Email preview" in content and self.URL in content
            assert "intersect once" in content
            assert "You&#x27;re invited to" not in content
            assert "<em>cake</em>" not in content and "personal-link" not in content

    def test_a_session_page_costs_the_same_however_many_await_an_invitation(
        self, client, organizer, presenters, conference
    ):
        session = presenters["session"]
        client.force_login(organizer)
        with CaptureQueriesContext(connection) as before:
            client.get(session.get_absolute_url())
        for name in ("Bea", "Cleo", "Dot", "Eve"):
            add_presenter(session, make_presenter(conference, display_name=name))
        with CaptureQueriesContext(connection) as after:
            client.get(session.get_absolute_url())
        assert len(after) == len(before)

    def test_live_preview_for_a_session(
        self, client, organizer, presenters, conference
    ):
        conference.website_url = "https://example.org/2026/"
        conference.save()
        ada, session = presenters["ada"], presenters["session"]
        client.force_login(organizer)
        response = client.post(
            self.URL,
            {"presenter": ada.slug, "session": session.pk, "message_md": "So *glad*"},
        )
        content = response.content.decode()
        assert response.status_code == 200
        assert "Django 101" in content and "<em>glad</em>" in content
        assert "Subject:" in content and "personal-link" in content
        assert "<strong>Flashlights</strong> ·" in content  # the wrapper too
        # The sign-off links the active edition's website.
        assert "Flashlights website: " in content
        assert "https://example.org/2026/" in content
        assert "<strong>To:</strong> ada@example.com" in content
        assert Invitation.objects.count() == 0

    def test_the_placeholder_address_is_not_a_link(
        self, client, organizer, presenters, send
    ):
        """Copying the preview into a mail client must not carry a dead
        button: until the email goes out the address is shown as code."""
        ada, session = presenters["ada"], presenters["session"]
        client.force_login(organizer)
        content = client.post(
            self.URL, {"presenter": ada.slug, "session": session.pk}
        ).content.decode()
        assert "<code>" in content and "personal-link" in content
        # An anchor would render as <a href="...invitations/...">, so this
        # says the address is never the target of one.
        assert 'invitations/personal-link/">' not in content
        mail.outbox.clear()
        send(make_invitation(ada, session))
        sent = mail.outbox[-1].alternatives[0][0]
        assert 'href="https://example.com/speakers/invitations/' in sent
        assert "<code>" not in sent

    @pytest.mark.parametrize("session_value", ["", "abc", "999999"])
    def test_anything_but_their_session_previews_the_general_invitation(
        self, client, organizer, presenters, session_value
    ):
        ada = presenters["ada"]
        client.force_login(organizer)
        content = client.post(
            self.URL, {"presenter": ada.slug, "session": session_value}
        ).content.decode()
        assert "Django 101" not in content
        assert "propose a session for <strong>" in content

    def test_personal_message_is_introduced_and_set_apart_in_the_preview(
        self, client, organizer, presenters, send
    ):
        ada, session = presenters["ada"], presenters["session"]
        client.force_login(organizer)
        with_note = client.post(
            self.URL,
            {"presenter": ada.slug, "session": session.pk, "message_md": "*Hi*"},
        ).content.decode()
        assert (
            "<p>Below is a message from organizer:</p>\n"
            '<div class="invitation-preview-note">\n<p><em>Hi</em></p>\n</div>'
        ) in with_note
        assert "goes here" not in with_note
        without = client.post(
            self.URL, {"presenter": ada.slug, "session": session.pk}
        ).content.decode()
        assert "<p>Below is a message from" not in without
        assert "invitation-preview-note" in without
        assert "goes here, introduced with" in without and "organizer:" in without
        assert "Highlighted" in without  # the legend under the preview
        # The sent email carries the introduction but none of the preview marks.
        mail.outbox.clear()
        send(make_invitation(ada, session, message_md="*Hi*", invited_by=organizer))
        sent = mail.outbox[-1].alternatives[0][0]
        assert "<p>Below is a message from organizer:</p>\n<p><em>Hi</em></p>" in sent
        assert "invitation-preview-note" not in sent and "goes here" not in sent
        mail.outbox.clear()
        send(make_invitation(ada, session))
        body = mail.outbox[-1].body
        assert "Below is a message" not in body and "goes here" not in body

    def test_resend_without_a_sender_signs_as_the_team(self, client, presenters, send):
        ada, session = presenters["ada"], presenters["session"]
        send(make_invitation(ada, session, message_md="Welcome"))
        assert "Below is a message from the organizing team:" in mail.outbox[-1].body

    def test_organizers_only(self, client, liaison, presenters):
        client.force_login(liaison)
        response = client.post(self.URL, {"presenter": presenters["ada"].slug})
        assert response.status_code == 403

    def test_unknown_presenter_is_404(self, client, organizer, presenters):
        client.force_login(organizer)
        assert client.post(self.URL, {"presenter": "nobody"}).status_code == 404
