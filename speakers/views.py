import hashlib
import json
from datetime import datetime

from allauth.account.adapter import get_adapter as get_account_adapter
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import logout, update_session_auth_hash
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Count, F, Prefetch, Q
from django.http import FileResponse, Http404, HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.text import get_text_list
from django.views import View
from django.views.generic import DetailView, ListView, TemplateView
from django.views.generic.edit import CreateView, FormView, UpdateView
from django_filters.views import FilterView
from django_tables2 import RequestConfig
from django_tables2.views import SingleTableMixin

from affiliations.views import AffiliationFormsetMixin
from attendee.models import PretixOrder
from common.tasks import enqueue
from portal.models import Conference
from portal_account import agreements
from ticketing.models import has_api as ticketing_has_api
from volunteer.models import Team

from .board import (
    POST_PRODUCTION_TAB,
    build_board,
    build_post_production_board,
    write_board_csv,
    write_post_production_csv,
)
from .checklists import (
    ChecklistError,
    add_adhoc_item,
    apply_new_template_item,
    apply_template_item_changes,
    assign_item,
    complete_item,
    reopen_item,
    retire_template_item,
    skip_item,
    sync_template_order,
)
from .clock import today
from .constants import (
    DEFAULT_GUIDE_KEY,
    MAX_PENDING_PROPOSALS,
    OPEN_ITEM_STATUSES,
    UNACCEPTED_STATUSES,
    VIDEO_KINDS,
    WITHDRAWN_PROPOSALS_SHOWN,
    AssigneeDefault,
    AutoRule,
    ChecklistScope,
    ItemOwner,
    ItemStatus,
    MediaKind,
    ProposalDecision,
    QuestionKind,
    ReadyOverride,
    SessionStatus,
)
from .directory import build_presenters_package, write_presenters_csv
from .editions import (
    active_edition,
    queue_editions,
    speaker_edition,
    working_edition,
)
from .emails import proposal_standing_note, render_invitation_preview
from .feeds import presenter_feed_token, subscribe_links
from .filters import PresenterFilter, SessionFilter
from .forms import (
    AdhocItemForm,
    AssignItemForm,
    BuiltInFieldsForm,
    ChecklistTemplateForm,
    ChecklistTemplateItemForm,
    CoPresenterForm,
    CopyQuestionsForm,
    HandbookForm,
    InviteForm,
    NewHandbookForm,
    PresenterForm,
    PresenterInviteForm,
    PresenterRoleForm,
    ProgramItemForm,
    ProposalProfileForm,
    ProposalQuestionForm,
    ProposalSessionForm,
    ProposalWithdrawForm,
    ReadinessGateForm,
    SessionCancelForm,
    SessionForm,
    SessionPresenterForm,
    SessionPresenterRoleForm,
    SessionTypeForm,
    SessionVideoForm,
    SessionWithdrawForm,
    SpeakerOnboardingForm,
    SpeakerProfileForm,
    SpeakerSessionForm,
    SpeakerSettingsForm,
    SuggestCoPresenterForm,
    co_presenter_formset,
    owner_choices,
)
from .lifecycle import waiting_on_labels
from .media import (
    asset_groups,
    can_download,
    line_titles,
    line_variants,
    media_for_speakers,
    open_uploads,
    session_assets,
    team_files,
    video_panel,
)
from .mixins import (
    HandbookEditorRequiredMixin,
    PresenterRequiredMixin,
    ProposalDecisionRequiredMixin,
    ProposalReviewRequiredMixin,
    SessionVideoRequiredMixin,
    SpeakerModuleRequiredMixin,
    SpeakerOrganizerRequiredMixin,
    SpeakerQueueRequiredMixin,
    SpeakerSettingsRequiredMixin,
    SpeakerStaffRequiredMixin,
    TemplateEditorRequiredMixin,
)
from .models import (
    ActivityLog,
    ChecklistItem,
    ChecklistTemplate,
    ChecklistTemplateItem,
    Handbook,
    HandbookReadReceipt,
    Invitation,
    Presenter,
    PresenterRole,
    Proposal,
    ProposalQuestion,
    ReadinessGate,
    ScheduleSlot,
    Session,
    SessionPresenter,
    SessionType,
    SpeakerSettings,
    TransitionError,
    event_tz,
    records_sessions,
    team_records,
    unasked_session_fields,
)
from .permissions import (
    approved_teams,
    can_add_media,
    can_assign_items,
    can_publish_session_video,
    can_review_proposals,
    can_view_program,
    can_work_sessions,
    is_speaker_organizer,
    owned_in,
)
from .pretix import (
    PretixError,
    link_presenter_order,
    lookup_presenter_orders,
    unlink_presenter_order,
)
from .public import program_is_published
from .questions import (
    QuestionAnswersForm,
    answers_queryset,
    clone_questions,
    readable_answers,
    session_questions,
    speaker_questions,
)
from .readiness import apply_readiness, refresh_for_conference, refresh_readiness
from .rules import evaluate_items
from .schedule import off_grid_warning, presenter_schedule
from .seeds import seed_checklists
from .services import (
    InvitationError,
    ProposalError,
    SessionError,
    accept_invitation,
    approve_proposal,
    cancel_invitation,
    cancel_refusal,
    cancel_session,
    change_presenter_role,
    co_presenter_limit,
    co_presenter_places,
    decline_invitation,
    emailed_on_withdrawal,
    invitation_edition,
    latest_cancellation,
    may_propose,
    name_co_presenter,
    named_co_presenters,
    next_proposer,
    no_longer_waiting_note,
    pending_proposals,
    proposal_co_presenters,
    reject_proposal,
    remaining_speakers,
    remove_presenter,
    resolve_invitation,
    restore_session,
    resubmit_proposal,
    send_invitation,
    session_speakers,
    submit_proposal,
    take_back_co_presenter,
    undo_withdrawal,
    waiting_invitation_for,
    waiting_invitations,
    withdraw_from_proposal,
    withdraw_from_session,
    withdraw_proposal_for_everyone,
    withdrawal_refusal,
)
from .tables import (
    AnsweredProposalTable,
    PresenterDataTable,
    PresenterTable,
    SessionTable,
    WaitingProposalTable,
    WithdrawnProposalTable,
)
from .tasks import send_copresenter_suggestion_task
from .transcription import auto_transcribe


class SpeakerPortalIndexView(
    LoginRequiredMixin, SpeakerModuleRequiredMixin, TemplateView
):
    """Entry point: presenters on the program go to their dashboard,
    organizers and liaisons to the sessions list, anyone else to a short
    explanation. The dashboard gate (``PresenterRequiredMixin``) uses the
    same rule, so nobody is sent to a page that refuses them."""

    template_name = "speakers/index.html"

    def get(self, request, *args, **kwargs):
        # On the program of this edition or a newer one: the dashboard
        # follows them there (``PresenterRequiredMixin``).
        if speaker_edition(request.user, self.conference, request):
            return redirect("speakers:my_dashboard")
        if can_work_sessions(request.user, self.conference):
            return redirect("speakers:session_list")
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["conference"] = self.conference
        return context


class InvitationView(SpeakerModuleRequiredMixin, View):
    """The page an invitation link opens: accept or decline.

    No login is needed: the signed token is the credential. Accepting links
    or creates the account and signs the presenter in, so the link doubles
    as their first magic-link login. The page belongs to the invitation's
    own edition, which may be one being planned ahead of the active one.
    """

    def get_edition(self):
        return invitation_edition(self.kwargs["token"]) or Conference.get_active()

    def dispatch(self, request, *args, **kwargs):
        try:
            return super().dispatch(request, *args, **kwargs)
        except InvitationError as exc:
            return render(
                request,
                "speakers/invitation_invalid.html",
                {"reason": exc.reason, "conference": self.conference},
            )

    def get(self, request, token):
        invitation = resolve_invitation(token, self.conference)
        if invitation.opened_at is None:
            invitation.opened_at = timezone.now()
            invitation.save(update_fields=["opened_at", "modified_date"])
        return render(
            request,
            "speakers/invitation.html",
            {"invitation": invitation, "conference": self.conference},
        )

    def post(self, request, token):
        invitation = resolve_invitation(token, self.conference)
        if request.POST.get("action") == "decline":
            decline_invitation(invitation)
            return render(
                request,
                "speakers/invitation_declined.html",
                {"invitation": invitation, "conference": self.conference},
            )
        user = accept_invitation(invitation)
        if request.user.is_authenticated and request.user != user:
            logout(request)
        # Through allauth, so its signals and adapter hooks fire as on any
        # other sign-in.
        get_account_adapter(request).login(request, user)
        # The proposal's page and the proposal form are the active
        # edition's: an invitation to an edition still being planned goes
        # home instead.
        planned_ahead = invitation.conference != Conference.get_active()
        if invitation.session is not None and invitation.session.is_a_proposal:
            proposal = getattr(invitation.session, "proposal", None)
            note = (
                f"Thanks for accepting, {invitation.presenter.display_name}. "
                f"You are on the proposal “{invitation.session.title}”, and "
                "you are signed in."
            )
            if proposal is not None and not proposal.is_pending:
                # The link works after the answer; they are let in and told.
                note += f" {proposal_standing_note(proposal)}"
            messages.success(request, note)
            if proposal is None or planned_ahead:
                return redirect("index")
            # A new account is stopped at the agreements first.
            target = reverse("speakers:proposal_detail", args=[proposal.pk])
            agreements.continue_after_agreeing(request, target)
            return redirect(target)
        if invitation.session is None:
            # An invitation to propose a session: to the form, which is
            # theirs whether or not the public call is open.
            note = (
                f"Thanks for accepting, {invitation.presenter.display_name}. "
                "Your account is ready and you are signed in."
            )
            if planned_ahead:
                messages.success(request, note)
                return redirect("index")
            messages.success(
                request, f"{note} Tell us about the session you would like to give."
            )
            # A new account is stopped at the agreements first.
            agreements.continue_after_agreeing(request, reverse("speakers:propose"))
            return redirect("speakers:propose")
        messages.success(
            request,
            f"Thanks for accepting, {invitation.presenter.display_name}. "
            "You're signed in.",
        )
        return redirect("speakers:index")


class SessionListView(
    LoginRequiredMixin, SpeakerStaffRequiredMixin, SingleTableMixin, FilterView
):
    """Every schedule row for the edition (design §3.1), liaison-scoped."""

    model = Session
    table_class = SessionTable
    filterset_class = SessionFilter
    template_name = "speakers/session_list.html"
    paginate_by = 50

    def get_queryset(self):
        return (
            Session.objects.for_conference(self.conference)
            .visible_to(self.request.user)
            .with_listing_data()
            .with_video_status()
            .order_by("title")
        )

    def get_filterset_kwargs(self, filterset_class):
        kwargs = super().get_filterset_kwargs(filterset_class)
        kwargs["conference"] = self.conference
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["conference"] = self.conference
        return context


def _identity_changes(form, fields):
    """Which of ``fields`` really changed, as ``{name: {"from", "to"}}``.

    Compares cleaned against initial rather than trusting ``changed_data``: a
    blank or omitted slug is cleaned back to the current address and is not
    a change."""
    return {
        name: {"from": form.initial.get(name), "to": form.cleaned_data[name]}
        for name in fields
        if name in form.changed_data
        and form.cleaned_data.get(name) != form.initial.get(name)
    }


def _note_identity_change(request, form, fields, action):
    """An organizer changed a title, name or address on a row whose identity
    is locked for the speaker: log old and new values, and warn that links
    already shared may break. Before the lock nothing is recorded here; the
    speaker-side views record their own changes."""
    changes = _identity_changes(form, fields)
    if not changes or not form.instance.identity_locked:
        return
    ActivityLog.record(
        form.instance.conference,
        action,
        target=form.instance,
        actor=request.user,
        changes=changes,
    )
    messages.warning(
        request,
        "Already scheduled: the "
        + " and ".join(form.fields[name].label.lower() for name in changes)
        + " changed, so links already shared may break.",
    )


class SessionScopedMixin(LoginRequiredMixin, SpeakerStaffRequiredMixin):
    """Detail/edit views over the sessions this user may see. Sessions are
    addressed by slug (unique per edition), never by number."""

    model = Session
    slug_field = "slug"
    slug_url_kwarg = "slug"

    def get_queryset(self):
        return (
            Session.objects.for_conference(self.conference)
            .visible_to(self.request.user)
            .with_listing_data()
        )


class SessionDetailView(SessionScopedMixin, DetailView):
    template_name = "speakers/session_detail.html"
    context_object_name = "session"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["conference"] = self.conference
        context["presenter_links"] = self.object.presenter_links
        context["activity"] = ActivityLog.for_target(self.object)[:20]
        context["waiting_on"] = waiting_on_labels(self.object)
        # Who cancelled it, when and why, for the notice on a cancelled one.
        context["cancellation"] = (
            latest_cancellation(self.object)
            if self.object.status == SessionStatus.CANCELLED
            else None
        )
        # Speakers who said they can no longer do it and are still on it:
        # the organizers' to act on, unless the session is off anyway.
        context["withdrawn_links"] = [
            link
            for link in self.object.presenter_links
            if link.has_withdrawn and self.object.status != SessionStatus.CANCELLED
        ]
        context["has_active_speaker"] = any(
            link.is_confirmed and not link.has_withdrawn
            for link in self.object.presenter_links
        )
        context["add_presenter_form"] = SessionPresenterForm(session=self.object)
        roles = list(
            self.object.kind.roles.filter(is_active=True).order_by("sort_order", "name")
        )
        context["role_forms"] = {
            link.pk: SessionPresenterRoleForm(
                instance=link,
                prefix=f"link{link.pk}",
                session=self.object,
                roles=roles,
            )
            for link in self.object.presenter_links
        }
        context["invite_form"] = InviteForm()
        # A proposed session is answered here as well as on the queue: this
        # is the page with the whole thing on it to read.
        context["proposal"] = (
            Proposal.objects.filter(session=self.object)
            .select_related("presenter", "decided_by")
            .first()
        )
        context["session_answers"] = readable_answers(
            self.object,
            self.request.user,
            answers=answers_queryset().filter(session=self.object),
        )
        context["unasked"] = unasked_session_fields(self.conference)
        latest = {}
        for invitation in Invitation.objects.filter(session=self.object).order_by(
            "creation_date", "id"
        ):
            latest[invitation.presenter_id] = invitation
        context["invitations_by_presenter"] = latest
        # The session's checklists: per presenter, plus session-scope items.
        items = list(
            self.object.checklist_items.select_related(
                "presenter", "assignee", "team", "completed_by", "session"
            ).order_by("presenter__display_name", "order", "id")
        )
        for item in items:
            item.overdue = item.is_overdue
        groups = []
        for link in self.object.presenter_links:
            mine = [i for i in items if i.presenter_id == link.presenter_id]
            if mine:
                groups.append(
                    {
                        "presenter": link.presenter,
                        "speaker": [i for i in mine if i.owner == ItemOwner.SPEAKER],
                        "organizer": [
                            i for i in mine if i.owner == ItemOwner.ORGANIZER
                        ],
                    }
                )
        context["checklist_groups"] = groups
        context["session_items"] = [i for i in items if i.presenter_id is None]
        # One query for the people and teams, shared by every row; each row
        # reads its own current value off the item (review of #425).
        context["owner_choices"] = owner_choices(self.conference)
        # A liaison reaches this page but may not hand work to someone else
        # unless they hold assign_checklistitem, so offer the select on that.
        context["can_assign"] = can_assign_items(self.request.user)
        # Each item has its box for whoever may act on it, the rule the
        # status view applies: organizers, whoever carries it in person or
        # through a team, and its presenter's liaison. Someone who only
        # reads the program (a reviewer) sees the items without boxes.
        user = self.request.user
        if not is_speaker_organizer(user):
            team_ids = set(
                approved_teams(user, self.conference).values_list("pk", flat=True)
            )
            for item in items:
                item.read_only = not (
                    item.assignee_id == user.pk
                    or item.team_id in team_ids
                    or (
                        item.presenter is not None
                        and item.presenter.liaison_id == user.pk
                    )
                )
        context["adhoc_form"] = AdhocItemForm(
            initial={"owner_kind": ItemOwner.ORGANIZER}, conference=self.conference
        )
        # The session's files (design §8.8): every kind and version, the
        # newest READY one first in each group, and the panel to add more.
        assets = session_assets(self.object)
        context["media_groups"] = asset_groups(assets)
        context["media_kinds"] = MediaKind.choices
        # Nothing about uploads or video appears on either session page
        # until the portal has a bucket: without one the panel could only
        # fail, and the team gathers recordings as before (README).
        media_on = bool(settings.SPEAKER_MEDIA_BUCKET)
        context["media_on"] = media_on
        # No recordings, no Files tab and no video card.
        context["recordings_on"] = records_sessions(self.conference)
        context["line_titles"] = line_titles(self.object, assets)
        context["line_variants"] = line_variants(self.object, assets)
        # "Transcribe this" is offered when the portal has an engine; the
        # edition's switch only governs the automatic run.
        context["transcribe_offered"] = bool(settings.SPEAKER_TRANSCRIBE_ENGINE)
        context["video_kinds"] = VIDEO_KINDS
        context["can_upload_media"] = can_add_media(self.request.user)
        context["can_download_media"] = can_download(self.request.user, self.object)
        context["open_uploads"] = (
            open_uploads(self.object, self.request.user)
            if context["can_upload_media"] and media_on
            else []
        )
        # The strip under the title: what needs a person, counted from what
        # the page already loaded, each tile linking to its section. The
        # video card links downloads, so it is gated the way its neighbours
        # are, on the right rather than on the page.
        context["video"] = (
            video_panel(self.object, self.request.user, assets)
            if (self.object.is_pre_recorded or team_records(self.conference))
            and media_on
            and context["can_download_media"]
            else None
        )
        context["processed"] = next(
            (a for a in assets if a.kind == MediaKind.PROCESSED_VIDEO and a.is_ready),
            None,
        )
        # The video's public side (its link, publish time and premiere):
        # a card for every reader once the session will have a video, with
        # a form on it for whoever may publish session videos. Running the
        # program is not needed: a Recordings member sets the link here.
        video_link = self.object.is_pre_recorded or team_records(self.conference)
        context["video_link"] = video_link
        context["event_timezone"] = event_tz(self.conference).key
        context["video_form"] = (
            SessionVideoForm(instance=self.object)
            if video_link and can_publish_session_video(self.request.user)
            else None
        )
        open_items = [i for i in items if i.is_open]
        unsent = [
            link
            for link in self.object.presenter_links
            if not link.is_confirmed
            and (
                latest.get(link.presenter_id) is None
                or latest[link.presenter_id].sent_at is None
            )
        ]
        context["glance"] = {
            "presenters_total": len(self.object.presenter_links),
            "presenters_confirmed": sum(
                1 for link in self.object.presenter_links if link.is_confirmed
            ),
            "invites_unsent": len(unsent),
            "open": len(open_items),
            "overdue": sum(1 for i in open_items if i.overdue),
            "blocked": sum(1 for i in open_items if i.status == ItemStatus.BLOCKED),
            "waiting": sum(1 for i in open_items if i.is_waiting),
            "slot": getattr(self.object, "slot", None),
        }
        return context


class SessionUpdateView(LoginRequiredMixin, SpeakerOrganizerRequiredMixin, UpdateView):
    """Organizers only: liaisons read sessions but do not change them."""

    model = Session
    form_class = SessionForm
    template_name = "speakers/session_form.html"

    def get_queryset(self):
        return Session.objects.for_conference(self.conference)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["conference"] = self.conference
        kwargs["user"] = self.request.user
        return kwargs

    def form_valid(self, form):
        # One transaction for the save and its log entries, and "Saved"
        # only once it has.
        with transaction.atomic():
            _note_identity_change(
                self.request, form, ("title", "slug"), "session.identity_changed"
            )
            response = super().form_valid(form)
            slot = self.object.moved_slot
            if slot is not None:
                # The slot's end followed the new length, as a resize would.
                ActivityLog.record(
                    self.conference,
                    "slot.moved",
                    target=self.object,
                    actor=self.request.user,
                    start=slot.start_utc.isoformat(),
                    end=slot.end_utc.isoformat(),
                    room=slot.room.name if slot.room_id else "all rooms",
                )
        messages.success(self.request, f"Saved “{self.object.title}”.")
        if form.length_kept is not None:
            messages.info(
                self.request,
                f"The length stays at {form.length_kept} minutes: it was "
                "changed after this page was opened. Edit the session again "
                "to give it another length.",
            )
        return response

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["conference"] = self.conference
        return context


class SessionCreateView(LoginRequiredMixin, SpeakerOrganizerRequiredMixin, CreateView):
    model = Session
    form_class = SessionForm
    template_name = "speakers/session_form.html"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["conference"] = self.conference
        kwargs["user"] = self.request.user
        return kwargs

    def form_valid(self, form):
        form.instance.conference = self.conference
        response = super().form_valid(form)
        ActivityLog.record(
            self.conference,
            "session.created",
            target=self.object,
            actor=self.request.user,
        )
        messages.success(self.request, f"Created “{self.object.title}”.")
        return response

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["conference"] = self.conference
        return context


class ProgramItemCreateView(
    LoginRequiredMixin, SpeakerOrganizerRequiredMixin, CreateView
):
    """ "+ program item": an opening, break or social, born CONFIRMED."""

    model = Session
    form_class = ProgramItemForm
    template_name = "speakers/program_item_form.html"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["conference"] = self.conference
        return kwargs

    def form_valid(self, form):
        form.instance.conference = self.conference
        form.instance.status = SessionStatus.CONFIRMED
        response = super().form_valid(form)
        ActivityLog.record(
            self.conference,
            "session.created",
            target=self.object,
            actor=self.request.user,
            program_item=True,
        )
        messages.success(self.request, f"Added “{self.object.title}” to the program.")
        return response

    def get_success_url(self):
        return reverse("speakers:session_list")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["conference"] = self.conference
        return context


class PresenterListView(
    LoginRequiredMixin, SpeakerStaffRequiredMixin, SingleTableMixin, FilterView
):
    """Every presenter in the edition, liaison-scoped."""

    model = Presenter
    table_class = PresenterTable
    filterset_class = PresenterFilter
    template_name = "speakers/presenter_list.html"
    paginate_by = 50

    VIEWS = {
        # The basic list, the default: name, email, sessions, Discord, the
        # invitation's state, liaison.
        "basic": PresenterTable,
        # Expanded: everything the team looks up, full width, unpaginated,
        # with the downloads.
        "data": PresenterDataTable,
    }

    @property
    def view(self):
        wanted = self.request.GET.get("view")
        return wanted if wanted in self.VIEWS else "basic"

    @property
    def data_view(self):
        return self.view == "data"

    def get_table_class(self):
        return self.VIEWS[self.view]

    def get_table_kwargs(self):
        kwargs = super().get_table_kwargs()
        if not self.conference.uses_discord:
            kwargs["exclude"] = (*kwargs.get("exclude", ()), "discord_username")
        return kwargs

    def get_table_pagination(self, table):
        if self.data_view:
            return False  # a spreadsheet shows every row
        return super().get_table_pagination(table)

    def get_queryset(self):
        return (
            Presenter.objects.for_conference(self.conference)
            .visible_to(self.request.user)
            .with_listing_data()
            .order_by("display_name")
        )

    def get_filterset_kwargs(self, filterset_class):
        kwargs = super().get_filterset_kwargs(filterset_class)
        kwargs["conference"] = self.conference
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["conference"] = self.conference
        context["rail_active"] = "presenters"
        context["view"] = self.view
        context["data_view"] = self.data_view
        # The toggles and the downloads keep the current filters.
        query = self.request.GET.copy()
        query.pop("view", None)
        query.pop("page", None)
        context["filter_query"] = query.urlencode()
        return context


class PresenterDataExportView(PresenterListView):
    """The data view as a CSV download, same rows, same filters."""

    def rows(self):
        self.object_list = self.get_queryset()
        return self.get_filterset(self.get_filterset_class()).qs

    def get(self, request, *args, **kwargs):
        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = (
            f'attachment; filename="presenters-{self.conference.slug}.csv"'
        )
        write_presenters_csv(self.rows(), response, self.conference)
        return response


class PresenterPackageExportView(PresenterDataExportView):
    """The data view as a zip: the CSV, the photos, a README, streamed from
    a temporary file so a large set of photos never sits in memory."""

    def get(self, request, *args, **kwargs):
        return FileResponse(
            build_presenters_package(self.rows(), self.conference),
            as_attachment=True,
            filename=f"presenters-{self.conference.slug}.zip",
            content_type="application/zip",
        )


class PresenterScopedMixin(LoginRequiredMixin, SpeakerStaffRequiredMixin):
    model = Presenter
    slug_field = "slug"
    slug_url_kwarg = "slug"

    def get_queryset(self):
        return (
            Presenter.objects.for_conference(self.conference)
            .visible_to(self.request.user)
            .with_listing_data()
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["conference"] = self.conference
        context["rail_active"] = "presenters"
        return context


class PresenterDetailView(PresenterScopedMixin, DetailView):
    template_name = "speakers/presenter_detail.html"
    context_object_name = "presenter"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["session_links"] = self.object.session_links
        context["invitations"] = self.object.invitation_history
        context["activity"] = ActivityLog.for_target(self.object)[:20]
        sent = [i for i in self.object.invitation_history if i.sent_at]
        context["latest_sent"] = max(sent, key=lambda i: i.sent_at) if sent else None
        # An accepted invitation to the conference in general is an account
        # and an invitation to propose, not a yes to a session (unless it is
        # one from when it was: ``made_speaker``).
        # Nor is a yes to a session that is still a proposal: they agreed to
        # the proposal, and the approval is what confirms them.
        agreed_only = {
            link.session_id
            for link in self.object.session_links
            if link.agreed_at and not link.confirmed_at
        }
        took = [i for i in sent if i.accepted_at]
        context["accepted"] = next(
            (
                i
                for i in took
                if i.made_speaker or (i.session_id and i.session_id not in agreed_only)
            ),
            None,
        )
        context["on_proposal"] = next(
            (i for i in took if i.session_id in agreed_only), None
        )
        context["invited_to_propose"] = next(
            (i for i in sent if i.accepted_at and not i.session_id), None
        )
        # Whatever they accepted, a session they are on and have not said
        # yes to still needs its invitation. Not a proposal they sent
        # themselves, which is theirs already, nor a cancelled session,
        # whose invitation cannot be answered.
        own = set(self.object.proposals.values_list("session_id", flat=True))
        context["awaiting"] = [
            link
            for link in self.object.session_links
            if not (link.confirmed_at or link.agreed_at or link.withdrew_at)
            and link.session_id not in own
            and link.session.status != SessionStatus.CANCELLED
        ]
        context["invite_form"] = PresenterInviteForm(presenter=self.object)
        items = list(
            self.object.checklist_items.select_related(
                "assignee", "team", "session", "completed_by"
            ).order_by("session__title", "order", "id")
        )
        for item in items:
            item.overdue = item.is_overdue
        context["speaker_items"] = [i for i in items if i.owner == ItemOwner.SPEAKER]
        context["organizer_items"] = [
            i for i in items if i.owner == ItemOwner.ORGANIZER
        ]
        # One query for the person-and-team options, shared by every row;
        # each row reads its own current value off the item.
        context["owner_choices"] = owner_choices(self.conference)
        context["adhoc_form"] = AdhocItemForm(conference=self.conference)
        context["can_assign"] = can_assign_items(self.request.user)
        # Checklists only make sense once the presenter has been invited; ad-hoc
        # items added earlier still show.
        context["show_checklists"] = bool(context["latest_sent"] or items)
        context["pretix_configured"] = ticketing_has_api(self.conference)
        context["matched_orders"] = list(
            PretixOrder.objects.filter(
                conference=self.conference, email__iexact=self.object.email
            ).order_by("-datetime")[:5]
        )
        context["speaker_answers"] = readable_answers(
            self.object,
            self.request.user,
            answers=answers_queryset().filter(presenter=self.object),
        )
        return context


class PresenterUpdateView(
    LoginRequiredMixin, SpeakerOrganizerRequiredMixin, UpdateView
):
    """Organizers only. A liaison must not change the email an invitation
    goes to, nor hand the presenter to another liaison."""

    model = Presenter
    form_class = PresenterForm
    template_name = "speakers/presenter_form.html"

    def get_queryset(self):
        return Presenter.objects.for_conference(self.conference)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["conference"] = self.conference
        context["rail_active"] = "presenters"
        return context

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["conference"] = self.conference
        return kwargs

    def form_valid(self, form):
        _note_identity_change(
            self.request,
            form,
            ("display_name", "slug"),
            "presenter.identity_changed",
        )
        messages.success(self.request, f"Saved {form.instance.display_name}.")
        return super().form_valid(form)


class PresenterCreateView(
    LoginRequiredMixin, SpeakerOrganizerRequiredMixin, CreateView
):
    model = Presenter
    form_class = PresenterForm
    template_name = "speakers/presenter_form.html"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["conference"] = self.conference
        return kwargs

    def form_valid(self, form):
        form.instance.conference = self.conference
        response = super().form_valid(form)
        ActivityLog.record(
            self.conference,
            "presenter.created",
            target=self.object,
            actor=self.request.user,
        )
        messages.success(self.request, f"Added {self.object.display_name}.")
        return response

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["conference"] = self.conference
        context["rail_active"] = "presenters"
        return context


class OrganizerSessionActionMixin(LoginRequiredMixin, SpeakerOrganizerRequiredMixin):
    """POST-only actions on one session, organizer only."""

    def get_session(self):
        return get_object_or_404(
            Session.objects.for_conference(self.conference), slug=self.kwargs["slug"]
        )


class SessionVideoView(LoginRequiredMixin, SessionVideoRequiredMixin, View):
    """The video card's form on the session page: the link, its publish
    time and the premiere. POST only; the page shows the result."""

    def post(self, request, slug):
        session = get_object_or_404(
            Session.objects.for_conference(self.conference), slug=slug
        )
        if not (session.is_pre_recorded or team_records(self.conference)):
            raise Http404("This session has no video.")
        form = SessionVideoForm(request.POST, instance=session)
        # Compared as stored, not as typed: the publish time is typed in
        # the event's timezone and would never equal the stored moment.
        before = {field: getattr(session, field) for field in form.fields}
        if form.is_valid():
            form.save()
            changed = sorted(
                field
                for field, value in before.items()
                if getattr(session, field) != value
            )
            if changed:
                ActivityLog.record(
                    self.conference,
                    "session.video_changed",
                    target=session,
                    actor=request.user,
                    fields=changed,
                )
            messages.success(request, "Saved the video details.")
        else:
            messages.error(
                request,
                "Could not save the video details: "
                + "; ".join(
                    (f"{form.fields[field].label}: " if field in form.fields else "")
                    + " ".join(errors)
                    for field, errors in form.errors.items()
                ),
            )
        return redirect(session.get_absolute_url() + "#video-link")


class SessionAddPresenterView(OrganizerSessionActionMixin, View):
    def post(self, request, slug):
        session = self.get_session()
        form = SessionPresenterForm(request.POST, session=session)
        if form.is_valid():
            link = form.save()
            ActivityLog.record(
                self.conference,
                "session.presenter_added",
                target=session,
                actor=request.user,
                presenter_id=link.presenter_id,
                role=link.role.code,
            )
            messages.success(
                request,
                f"Added {link.presenter.display_name} as {link.role.name}.",
            )
        else:
            messages.error(
                request,
                "Could not add the presenter: "
                + "; ".join(
                    f"{field}: {' '.join(errors)}"
                    for field, errors in form.errors.items()
                ),
            )
        return redirect(session.get_absolute_url())


class SessionEditPresenterView(OrganizerSessionActionMixin, View):
    """Change the role or the required flag; the checklist follows the role."""

    def post(self, request, slug, link_pk):
        session = self.get_session()
        link = get_object_or_404(
            session.session_presenters.select_related("presenter"), pk=link_pk
        )
        form = SessionPresenterRoleForm(
            request.POST, instance=link, prefix=f"link{link.pk}", session=session
        )
        if not form.is_valid():
            messages.error(request, "Could not change the role: pick a valid role.")
            return redirect(session.get_absolute_url())
        removed, created = change_presenter_role(
            link,
            form.cleaned_data["role"],
            is_required=form.cleaned_data["is_required"],
            actor=request.user,
        )
        note = f"{link.presenter.display_name} is now {link.role.name}."
        if removed or created:
            note += (
                f" Checklist updated: {removed} open item(s) dropped, {created} added."
            )
        messages.success(request, note)
        return redirect(session.get_absolute_url())


class SessionRemovePresenterView(OrganizerSessionActionMixin, View):
    def post(self, request, slug, link_pk):
        session = self.get_session()
        link = get_object_or_404(
            session.session_presenters.select_related("presenter"), pk=link_pk
        )
        name = link.presenter.display_name
        skipped = remove_presenter(link, actor=request.user)
        note = f"Removed {name} from the session."
        if skipped:
            note += f" {len(skipped)} open checklist item(s) of theirs skipped."
        messages.success(request, note)
        return redirect(session.get_absolute_url())


class SessionUndoWithdrawalView(OrganizerSessionActionMixin, View):
    """Put a speaker who withdrew back on the session."""

    def post(self, request, slug, link_pk):
        session = self.get_session()
        link = get_object_or_404(
            session.session_presenters.select_related("presenter"), pk=link_pk
        )
        try:
            entry = undo_withdrawal(link, actor=request.user)
        except SessionError as error:
            messages.error(request, str(error))
        else:
            messages.success(
                request,
                f"{link.presenter.display_name} is back on the "
                f"{'proposal' if session.is_a_proposal else 'session'}. "
                + (
                    "They are confirmed, have their checklist and are emailed "
                    "that it is in."
                    if entry.data["confirmed"]
                    else "They are not emailed about it: let them know."
                ),
            )
        return redirect(session.get_absolute_url())


class SessionCancelView(OrganizerSessionActionMixin, View):
    """Cancel a session: a page saying what will happen, then the POST."""

    template_name = "speakers/session_cancel.html"

    def get(self, request, slug):
        session = self.get_session()
        refusal = cancel_refusal(session)
        if refusal:
            messages.error(request, refusal)
            return redirect(session.get_absolute_url())
        return self.render(session, SessionCancelForm())

    def post(self, request, slug):
        session = self.get_session()
        form = SessionCancelForm(request.POST)
        if not form.is_valid():
            return self.render(session, form)
        try:
            entry = cancel_session(
                session,
                actor=request.user,
                reason=form.cleaned_data["reason"],
                note=form.cleaned_data["note"],
            )
        except SessionError as error:
            messages.error(request, str(error))
            return redirect(session.get_absolute_url())
        emailed, skipped = entry.data["emailed"], len(entry.data["skipped_item_ids"])
        messages.success(
            request,
            f"Cancelled “{session.title}”. It is off the public schedule, "
            f"{emailed} speaker(s) are being emailed and {skipped} open "
            "checklist item(s) were skipped.",
        )
        return redirect(session.get_absolute_url())

    def render(self, session, form):
        speakers = session_speakers(session)
        return render(
            self.request,
            self.template_name,
            {
                "session": session,
                "form": form,
                "conference": self.conference,
                "speakers": speakers,
                "speaker_names": ", ".join(p.display_name for p in speakers),
                "open_items": session.checklist_items.filter(
                    status__in=list(OPEN_ITEM_STATUSES)
                ).count(),
                "slot": ScheduleSlot.objects.filter(session=session)
                .select_related("room")
                .first(),
            },
        )


class SessionRestoreView(OrganizerSessionActionMixin, View):
    """Bring a cancelled session back."""

    def post(self, request, slug):
        session = self.get_session()
        try:
            entry = restore_session(session, actor=request.user)
        except SessionError as error:
            messages.error(request, str(error))
            return redirect(session.get_absolute_url())
        note = (
            f"Restored “{session.title}” as {session.get_status_display().lower()}. "
            f"{len(entry.data['reopened_item_ids'])} checklist item(s) reopened "
            f"and {entry.data['emailed']} speaker(s) are being emailed."
        )
        if entry.data["slot_dropped"]:
            note += (
                " Its earlier time is taken by another session now, so its "
                "slot was removed: place it on the schedule again."
            )
        elif entry.data["published_time_removed"]:
            note += (
                " It no longer has a slot, so the time its speakers were "
                "shown was removed: place it on the schedule again."
            )
        if session.is_content:
            note += " It stays off the public schedule until it is published again."
        elif session.has_published_slot and program_is_published(self.conference):
            # A break or an opening is public with the schedule itself.
            note += (
                " It is a program item, so it is back on the public schedule "
                "at its published time."
            )
        else:
            note += (
                " It is a program item, so it is public again once it is on "
                "the published schedule and the program is public."
            )
        messages.success(request, note)
        return redirect(session.get_absolute_url())


class SessionInviteView(OrganizerSessionActionMixin, View):
    """Send (or resend) the invitation for one presenter on this session."""

    def post(self, request, slug, link_pk):
        session = self.get_session()
        link = get_object_or_404(
            session.session_presenters.select_related("presenter"), pk=link_pk
        )
        form = InviteForm(request.POST)
        if not form.is_valid():
            messages.error(
                request, "Could not send: " + "; ".join(form.errors["message_md"])
            )
            return redirect(session.get_absolute_url())
        invitation = (
            Invitation.objects.filter(presenter=link.presenter, session=session)
            .exclude(accepted_at__isnull=False)
            .order_by("-creation_date", "-id")
            .first()
        )
        if invitation is None:
            invitation = Invitation(presenter=link.presenter, session=session)
        invitation.invited_by = request.user
        invitation.message_md = form.cleaned_data.get("message_md", "")
        send_invitation(invitation, actor=request.user)
        messages.success(request, f"Invitation sent to {link.presenter.email}.")
        return redirect(session.get_absolute_url())


class InvitationPreviewView(LoginRequiredMixin, SpeakerOrganizerRequiredMixin, View):
    """The invitation email as it will be sent, rendered when an organizer
    opens an invite form and again as they write the note (htmx posts the
    form here). Rendering it on demand keeps a session page listing several
    unconfirmed presenters from building an email for each of them that
    nobody asked to see.

    ``presenter`` is a slug; ``session`` the pk of one of that presenter's
    sessions, or blank for the conference in general. Anything else falls
    back to the general invitation rather than failing: this is a preview.
    """

    def post(self, request):
        presenter = get_object_or_404(
            Presenter.objects.for_conference(self.conference),
            slug=request.POST.get("presenter", ""),
        )
        session = None
        value = request.POST.get("session", "")
        if value.isdigit():
            link = (
                presenter.session_presenters.filter(session_id=int(value))
                .select_related("session")
                .first()
            )
            session = link.session if link is not None else None
        preview = render_invitation_preview(
            Invitation(
                presenter=presenter,
                session=session,
                message_md=request.POST.get("message_md", "")[:2000],
                invited_by=request.user,
            )
        )
        return render(
            request, "speakers/_invitation_preview.html", {"preview": preview}
        )


class PresenterInviteView(LoginRequiredMixin, SpeakerOrganizerRequiredMixin, View):
    """Send (or resend) an invitation from the presenter page, to a chosen
    session or to the conference in general."""

    def post(self, request, slug):
        presenter = get_object_or_404(
            Presenter.objects.for_conference(self.conference), slug=slug
        )
        form = PresenterInviteForm(request.POST, presenter=presenter)
        if not form.is_valid():
            # The form knows which session or role it refused and why, and
            # the organizer is sent back to a page that cannot show field
            # errors, so carry the reasons into the message.
            reasons = " ".join(
                error for errors in form.errors.values() for error in errors
            )
            messages.error(
                request, f"Pick a session of this edition. {reasons}".strip()
            )
            return redirect(presenter.get_absolute_url())
        session = form.cleaned_data["session"]
        if form.is_new_session:
            link = SessionPresenter.objects.create(
                session=session, presenter=presenter, role=form.cleaned_data["role"]
            )
            ActivityLog.record(
                self.conference,
                "session.presenter_added",
                target=session,
                actor=request.user,
                presenter_id=presenter.pk,
                role=link.role.code,
            )
            added = f" Added to {session.title} as {link.role.name}."
        else:
            added = ""
        invitation = (
            Invitation.objects.filter(presenter=presenter, session=session)
            .exclude(accepted_at__isnull=False)
            .order_by("-creation_date", "-id")
            .first()
        )
        resend = invitation is not None and invitation.sent_at is not None
        if invitation is None:
            invitation = Invitation(presenter=presenter, session=session)
        invitation.invited_by = request.user
        invitation.message_md = form.cleaned_data["message_md"]
        send_invitation(invitation, actor=request.user)
        messages.success(
            request,
            f"Invitation {'resent' if resend else 'sent'} to {presenter.email}."
            + added,
        )
        return redirect(presenter.get_absolute_url())


class InvitationActionMixin(LoginRequiredMixin, SpeakerOrganizerRequiredMixin):
    def get_invitation(self):
        return get_object_or_404(
            Invitation.objects.filter(conference=self.conference).select_related(
                "presenter", "session"
            ),
            pk=self.kwargs["pk"],
        )


class InvitationResendView(InvitationActionMixin, View):
    def post(self, request, pk):
        invitation = self.get_invitation()
        try:
            send_invitation(invitation, actor=request.user)
        except ValueError as exc:
            messages.error(request, str(exc))
        else:
            messages.success(
                request, f"Invitation resent to {invitation.presenter.email}."
            )
        return redirect(invitation.presenter.get_absolute_url())


class InvitationCancelView(InvitationActionMixin, View):
    def post(self, request, pk):
        invitation = self.get_invitation()
        if invitation.is_open:
            cancel_invitation(invitation, actor=request.user)
            messages.success(request, "Invitation cancelled; its link no longer works.")
        else:
            messages.error(request, "Only an open invitation can be cancelled.")
        return redirect(invitation.presenter.get_absolute_url())


# ---- Speaker side -----------------------------------------------------------


def annotate_due(item, as_of):
    """Set the display attributes the checklist row reads: ``overdue``,
    ``days_left`` and ``due_tone``.

    A waiting item is never overdue, whatever its date says: nobody could
    have done it (design §9.3a).
    """
    item.overdue = (
        item.is_open
        and not item.is_waiting
        and item.due_date is not None
        and item.due_date < as_of
    )
    item.days_left = (item.due_date - as_of).days if item.due_date else None
    item.due_tone = due_tone(item)
    return item


def due_tone(item):
    """How loudly to show the due date: ``overdue``, ``soon`` (within a
    week), ``later``, or ``quiet`` once the item is no longer open."""
    if not item.is_open or item.due_date is None:
        return "quiet"
    if item.overdue:
        return "overdue"
    return "soon" if item.days_left <= 7 else "later"


def _proposal_links(request, conference):
    """Which proposals the speaker pages of ``conference`` link to, as
    template context.

    ``open_proposal_ids``: the proposals whose own page opens for this
    reader. That page looks a proposal up in the active edition, so a
    proposal of another edition is not among them and its row links to My
    proposals instead. ``closed_proposal_ids``: the ones the reader is on
    the session of without the proposal being open to them, in whichever
    edition the pages are showing: they have not accepted the invitation
    yet, or they withdrew. Nothing opens for those, so their row says so
    and links nowhere. Two queries."""
    proposals = Proposal.objects.filter(conference=conference)
    presented = set(proposals.presented_by(request.user).values_list("pk", flat=True))
    linked = set(
        proposals.filter(
            session__session_presenters__presenter__user=request.user
        ).values_list("pk", flat=True)
    )
    active = active_edition(request)
    is_active = active is not None and active.pk == conference.pk
    return {
        "open_proposal_ids": presented if is_active else set(),
        "closed_proposal_ids": linked - presented,
    }


def _attach_invitations(request, links):
    """Give each of the reader's ``links`` its ``waiting_invitation``: the
    invitation to that session they have yet to answer, or None. The row of
    a proposal that is not open to them yet links to it."""
    waiting = {
        invitation.session_id: invitation
        for invitation in reversed(waiting_invitations(request.user, request))
    }
    for link in links:
        link.waiting_invitation = waiting.get(link.session_id)


def _speaker_checklist(presenter, as_of):
    """Every item the presenter can see, with overdue flags, split by side.

    ``speaker``: their own to-dos; ``organizer``: what the team does for
    them; ``video``: session-scope items (post-production) on their
    sessions. Each list is sorted by due date, undated last.
    """
    links = list(
        presenter.session_presenters.select_related(
            "session", "session__kind", "session__proposal", "role"
        ).order_by("session__title")
    )
    items = list(
        ChecklistItem.objects.filter(
            Q(presenter=presenter)
            | Q(presenter__isnull=True, session__in=[link.session_id for link in links])
        )
        .select_related(
            "session", "assignee", "team", "completed_by", "ready_gate", "waits_for"
        )
        .order_by(F("due_date").asc(nulls_last=True), "session__title", "order", "id")
    )
    for item in items:
        annotate_due(item, as_of)
    return {
        "links": links,
        "speaker": [
            i for i in items if i.presenter_id and i.owner == ItemOwner.SPEAKER
        ],
        "organizer": [
            i for i in items if i.presenter_id and i.owner == ItemOwner.ORGANIZER
        ],
        "video": [i for i in items if i.presenter_id is None],
    }


def _session_summaries(links, speaker_items):
    """One row per session: role and how many of the speaker's own to-dos
    for it are done."""
    summaries = []
    for link in links:
        mine = [i for i in speaker_items if i.session_id == link.session_id]
        summaries.append(
            {
                "session": link.session,
                "link": link,
                "role": link.role.name,
                "done": sum(1 for i in mine if not i.is_open),
                "total": len(mine),
                # Counted in the total, never chased: the speaker sees the
                # whole run of work and is not asked for what they cannot do.
                "waiting": sum(1 for i in mine if i.is_waiting),
            }
        )
    return summaries


class SpeakerDashboardView(LoginRequiredMixin, PresenterRequiredMixin, TemplateView):
    """The presenter's home: their sessions with to-do progress, and the
    account and profile nudges. The checklist itself has its own page."""

    template_name = "speakers/speaker_dashboard.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        presenter = self.presenter
        today_here = today(presenter.tzinfo)
        checklist = _speaker_checklist(presenter, today_here)
        _attach_invitations(self.request, checklist["links"])
        open_items = [i for i in checklist["speaker"] if i.is_open]
        general = [i for i in checklist["speaker"] if i.session_id is None]
        context.update(
            {
                "conference": self.conference,
                "presenter": presenter,
                "today": today_here,
                **_proposal_links(self.request, self.conference),
                "session_summaries": _session_summaries(
                    checklist["links"], checklist["speaker"]
                ),
                "open_count": len(open_items),
                "waiting_count": sum(1 for i in open_items if i.is_waiting),
                "general_total": len(general),
                "general_done": sum(1 for i in general if not i.is_open),
                "general_waiting": sum(1 for i in general if i.is_waiting),
                "overdue_count": sum(1 for i in open_items if i.overdue),
                "next_due": next(
                    (i for i in open_items if i.due_date and not i.is_waiting), None
                ),
                "profile_complete": bool(presenter.bio_md and presenter.headshot),
                "show_password_reminder": not self.request.user.has_usable_password()
                and not presenter.password_reminder_dismissed,
            }
        )
        return context


class SpeakerChecklistView(LoginRequiredMixin, PresenterRequiredMixin, TemplateView):
    """The presenter's checklist (design §2.2 and §9.5): their to-dos, what
    the team does for them, and post-production items on their sessions.

    ``?view=all`` (default) sorts everything by due date; ``?view=session``
    groups by session; ``?session=<slug>`` narrows to one session.
    """

    template_name = "speakers/speaker_checklist.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        presenter = self.presenter
        today_here = today(presenter.tzinfo)
        checklist = _speaker_checklist(presenter, today_here)
        # A session still waiting for an answer, or turned down, has no
        # checklist: nothing starts before it is approved, and a heading
        # with nothing under it reads as work that has gone missing.
        links = [link for link in checklist["links"] if not link.session.is_a_proposal]
        view = "session" if self.request.GET.get("view") == "session" else "all"
        only = None
        session_param = self.request.GET.get("session")
        if session_param:
            only = next(
                (link.session for link in links if link.session.slug == session_param),
                None,
            )
            if only is None:
                raise Http404("Not one of your sessions.")
            view = "session"
        groups = []
        if view == "session":
            targets = [
                link.session
                for link in links
                if only is None or link.session_id == only.pk
            ]
            for session in targets:
                groups.append(
                    {
                        "session": session,
                        "speaker": [
                            i
                            for i in checklist["speaker"]
                            if i.session_id == session.pk
                        ],
                        "organizer": [
                            i
                            for i in checklist["organizer"]
                            if i.session_id == session.pk
                        ],
                        "video": [
                            i for i in checklist["video"] if i.session_id == session.pk
                        ],
                    }
                )
            if only is None:
                general = {
                    "session": None,
                    "speaker": [
                        i for i in checklist["speaker"] if i.session_id is None
                    ],
                    "organizer": [
                        i for i in checklist["organizer"] if i.session_id is None
                    ],
                    "video": [],
                }
                if general["speaker"] or general["organizer"]:
                    groups.insert(0, general)
            for group in groups:
                group["total"] = len(group["speaker"])
                group["done"] = sum(1 for i in group["speaker"] if not i.is_open)
        context.update(
            {
                "conference": self.conference,
                "presenter": presenter,
                "today": today_here,
                "view": view,
                "only": only,
                "groups": groups,
                "speaker_items": checklist["speaker"],
                "organizer_items": checklist["organizer"],
                "video_items": checklist["video"],
            }
        )
        return context


class SpeakerItemToggleView(LoginRequiredMixin, PresenterRequiredMixin, View):
    """Tick or untick one of the presenter's own items."""

    def post(self, request, pk):
        item = get_object_or_404(
            ChecklistItem.objects.select_related("session"),
            pk=pk,
            presenter=self.presenter,
        )
        if item.owner != ItemOwner.SPEAKER:
            raise PermissionDenied("Only your own to-dos can be ticked.")
        try:
            if item.is_open:
                complete_item(item, actor=request.user)
                messages.success(request, f"Done: {item.title}")
            elif item.status == ItemStatus.DONE:
                reopen_item(item, actor=request.user)
                messages.info(request, f"Reopened: {item.title}")
            else:
                # SKIPPED: an organizer took it off the list; only they put it back.
                messages.info(
                    request,
                    f"An organizer skipped “{item.title}”; ask them if it should "
                    "come back.",
                )
        except ChecklistError as exc:
            messages.error(request, str(exc))
        if request.headers.get("HX-Request"):
            # Swap just this row, and the notice as a toast, so the page
            # stays exactly where it is.
            return render(
                request,
                "speakers/_checklist_item_swap.html",
                {
                    "item": annotate_due(item, today(self.presenter.tzinfo)),
                    "tickable": True,
                },
            )
        target = request.POST.get("next", "")
        if not url_has_allowed_host_and_scheme(
            target, allowed_hosts={request.get_host()}
        ):
            target = reverse("speakers:my_checklist")
        # Without JavaScript: land back on the item rather than at the top.
        return redirect(f"{target.split('#')[0]}#item-{item.pk}")


class SpeakerItemDetailView(LoginRequiredMixin, PresenterRequiredMixin, TemplateView):
    """One item from the presenter's lists in full: their own to-dos, the
    team's items for them, and post-production items on their sessions."""

    template_name = "speakers/speaker_item_detail.html"

    def get_item(self):
        items = ChecklistItem.objects.select_related(
            "session", "presenter", "assignee", "team", "completed_by"
        )
        item = items.filter(pk=self.kwargs["pk"], presenter=self.presenter).first()
        if item is None:
            item = get_object_or_404(
                items,
                pk=self.kwargs["pk"],
                presenter=None,
                session__session_presenters__presenter=self.presenter,
            )
        return item

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        item = self.get_item()
        today_here = today(self.presenter.tzinfo)
        item.overdue = bool(
            item.is_open and item.due_date and item.due_date < today_here
        )
        context.update(
            {
                "conference": self.conference,
                "presenter": self.presenter,
                "item": item,
                "activity": item_activity(item),
                "tickable": item.owner == ItemOwner.SPEAKER and not item.is_automatic,
                "guide": (
                    Handbook.current(self.conference, item.guide_key)
                    if item.requires_handbook
                    else None
                ),
                "rail_active": "checklist",
            }
        )
        return context


class SpeakerProfileUpdateView(
    LoginRequiredMixin, PresenterRequiredMixin, AffiliationFormsetMixin, UpdateView
):
    """The speaker's own details, with their affiliations (the account's
    rows, shared with a volunteer profile) and the edition's questions
    about the speaker."""

    form_class = SpeakerProfileForm
    template_name = "speakers/speaker_profile_form.html"

    def get_object(self, queryset=None):
        return self.presenter

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["locked"] = self.presenter.identity_locked
        return kwargs

    def get_success_url(self):
        return reverse("speakers:my_profile")

    def get_answers_form(self, data=None):
        return QuestionAnswersForm(
            speaker_questions(self.conference),
            data,
            prefix="answers",
            subject=self.presenter,
        )

    def post(self, request, *args, **kwargs):
        self.answers_form = self.get_answers_form(request.POST)
        return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        formset = self.get_affiliation_formset()
        if not self.answers_form.is_valid() or (
            formset.is_bound and not formset.is_valid()
        ):
            return self.form_invalid(form)
        changes = _identity_changes(form, ("display_name", "slug"))
        response = super().form_valid(form)
        self.answers_form.save()
        # Every name or address change is on record, whoever made it: a
        # co-presenter's bookmark breaks on a new address and the trail
        # must say what the old one was.
        ActivityLog.record(
            self.conference,
            "presenter.profile_updated",
            target=self.object,
            actor=self.request.user,
            **({"changes": changes} if changes else {}),
        )
        messages.success(self.request, "Your profile is saved.")
        return response

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["conference"] = self.conference
        context["presenter"] = self.presenter
        context["answers_form"] = (
            getattr(self, "answers_form", None) or self.get_answers_form()
        )
        return context


class StillAProposal(Exception):
    """Raised when a speaker page is asked for something not answered yet.

    Django's own control flow for "this request ends differently" is an
    exception (``Http404``, ``PermissionDenied``), and the same shape keeps
    the check in one place for every speaker session page.
    """


class SpeakerSessionMixin(LoginRequiredMixin, PresenterRequiredMixin):
    """A session in this edition that the presenter is on; 403 otherwise.

    A session still waiting for an answer, or turned down, has no speaker
    pages: no checklist, nothing to edit here. Those go back to My
    proposals, which is where the proposer works on them.
    """

    def dispatch(self, request, *args, **kwargs):
        try:
            return super().dispatch(request, *args, **kwargs)
        except StillAProposal as exc:
            messages.info(request, str(exc))
            return redirect("speakers:my_proposals")

    def get_session(self):
        session = get_object_or_404(
            Session.objects.for_conference(self.conference), slug=self.kwargs["slug"]
        )
        if not session.session_presenters.filter(presenter=self.presenter).exists():
            raise PermissionDenied("You are not a presenter on this session.")
        if session.is_a_proposal:
            raise StillAProposal(
                f"“{session.title}” is still a proposal, so it lives here "
                "until the team answers it."
            )
        return session


class SpeakerSessionListView(LoginRequiredMixin, PresenterRequiredMixin, TemplateView):
    """The presenter's sessions on the program: accepted proposals and the
    ones the team added them to. A proposal still waiting, withdrawn or not
    accepted is on My proposals, so nothing is on both lists."""

    template_name = "speakers/speaker_session_list.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        today_here = today(self.presenter.tzinfo)
        checklist = _speaker_checklist(self.presenter, today_here)
        links = list(
            self.presenter.session_presenters.exclude(
                session__status__in=UNACCEPTED_STATUSES
            )
            .select_related("session", "session__kind", "role")
            .prefetch_related(
                "session__session_presenters__presenter",
                # The card names each co-presenter's role, so fetch those
                # with the rows rather than one query per session.
                "session__session_presenters__role",
            )
            .order_by("session__title")
        )
        summaries = {
            summary["session"].pk: summary
            for summary in _session_summaries(links, checklist["speaker"])
        }
        for link in links:
            link.summary = summaries[link.session_id]
        context["conference"] = self.conference
        context["presenter"] = self.presenter
        context["session_links"] = links
        # My proposals lists the active edition's, whichever edition these
        # pages are showing, so the pointer to it asks about that one.
        context["has_proposals"] = (
            Proposal.objects.filter(conference=active_edition(self.request))
            .presented_by(self.request.user)
            .exists()
        )
        return context


class SpeakerSessionDetailView(SpeakerSessionMixin, TemplateView):
    """Read-only view of one of the presenter's sessions with its checklist."""

    template_name = "speakers/speaker_session_detail.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        session = self.get_session()
        today_here = today(self.presenter.tzinfo)
        checklist = _speaker_checklist(self.presenter, today_here)
        link = next(row for row in checklist["links"] if row.session_id == session.pk)
        media_on = media_for_speakers(self.conference) and records_sessions(
            self.conference
        )
        context.update(
            {
                "conference": self.conference,
                "presenter": self.presenter,
                "session": session,
                "link": link,
                "co_presenters": session.session_presenters.exclude(
                    presenter=self.presenter
                ).select_related("presenter"),
                "slot": getattr(session, "published_slot", None),
                "speaker_items": [
                    i for i in checklist["speaker"] if i.session_id == session.pk
                ],
                "organizer_items": [
                    i for i in checklist["organizer"] if i.session_id == session.pk
                ],
                "video_items": [
                    i for i in checklist["video"] if i.session_id == session.pk
                ],
                # The speaker side of the media pipeline is a per-edition
                # switch (design §8.8): off, the page has no Files tab.
                "media_for_speakers": media_on,
                # The performer's video card (design §4.1), for a
                # pre-recorded session, appears once the portal has a
                # bucket to upload to; without one the panel could only
                # fail, so the page says nothing about video and the team
                # gathers recordings as before.
                "video": (
                    video_panel(session, self.request.user)
                    if media_on
                    and session.is_pre_recorded
                    and settings.SPEAKER_MEDIA_BUCKET
                    else None
                ),
                # What the team made for this session: the poster, the
                # final cut, the transcript (design §8.6 and §4.1).
                "team_files": team_files(session) if media_on else [],
                "line_titles": line_titles(session) if media_on else {},
                "auto_transcribe": media_on and auto_transcribe(self.conference),
                "can_withdraw": not withdrawal_refusal(link),
            }
        )
        # The strip under the title: their to-dos, counted from the list
        # the page already has (sorted by due date, undated last).
        mine = context["speaker_items"]
        open_items = [i for i in mine if i.is_open]
        context["glance"] = {
            "open": len(open_items),
            "overdue": sum(1 for i in open_items if i.overdue),
            "waiting": sum(1 for i in open_items if i.is_waiting),
            "next_due": next(
                (i for i in open_items if i.due_date and not i.is_waiting), None
            ),
            "done": len(mine) - len(open_items),
            "total": len(mine),
        }
        context["unasked"] = unasked_session_fields(self.conference)
        return context


class SpeakerSessionUpdateView(SpeakerSessionMixin, UpdateView):
    form_class = SpeakerSessionForm
    template_name = "speakers/speaker_session_form.html"

    # Once public (or cancelled), changes go through an organizer so the
    # public site does not change unseen.
    LOCKED = (SessionStatus.PUBLISHED, SessionStatus.CANCELLED)

    def get_object(self, queryset=None):
        session = self.get_session()
        if session.status in self.LOCKED:
            raise PermissionDenied(
                "This session is no longer editable here; ask an organizer."
            )
        return session

    def get_success_url(self):
        return reverse("speakers:my_session_detail", args=[self.object.slug])

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["locked"] = self.object.identity_locked
        return kwargs

    def form_valid(self, form):
        changes = _identity_changes(form, ("title", "slug"))
        response = super().form_valid(form)
        ActivityLog.record(
            self.conference,
            "session.updated_by_presenter",
            target=self.object,
            actor=self.request.user,
            **({"changes": changes} if changes else {}),
        )
        messages.success(self.request, f"Saved “{self.object.title}”.")
        return response

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["conference"] = self.conference
        context["presenter"] = self.presenter
        context["suggest_form"] = SuggestCoPresenterForm()
        context["co_presenters"] = self.object.session_presenters.exclude(
            presenter=self.presenter
        ).select_related("presenter")
        return context


class SpeakerSessionWithdrawView(SpeakerSessionMixin, View):
    """Withdraw from an accepted session: a page saying what will happen,
    then the POST. Open until the session ends, however late."""

    template_name = "speakers/speaker_session_withdraw.html"

    def get_link(self):
        session = self.get_session()
        link = session.session_presenters.select_related("presenter").get(
            presenter=self.presenter
        )
        link.session = session
        return link

    def get(self, request, slug):
        link = self.get_link()
        refusal = withdrawal_refusal(link)
        if refusal:
            messages.error(request, refusal)
            return redirect("speakers:my_session_detail", slug=link.session.slug)
        return self.render(link, SessionWithdrawForm())

    def post(self, request, slug):
        link = self.get_link()
        session = link.session
        form = SessionWithdrawForm(request.POST)
        if not form.is_valid():
            return self.render(link, form)
        try:
            entry = withdraw_from_session(
                link, actor=request.user, message=form.cleaned_data["message"]
            )
        except SessionError as error:
            messages.error(request, str(error))
            return redirect("speakers:my_session_detail", slug=session.slug)
        if entry.data["cancelled"]:
            note = "It is cancelled and off the program."
        else:
            note = "It stays on the program for now, and the team decides what next."
        messages.success(
            request,
            f"You have withdrawn from “{session.title}”. {note} The organizing "
            "team has been told and will be in touch.",
        )
        return redirect("speakers:my_dashboard")

    def render(self, link, form):
        session = link.session
        remaining = remaining_speakers(link)
        return render(
            self.request,
            self.template_name,
            {
                "session": session,
                "link": link,
                "form": form,
                "conference": self.conference,
                "presenter": self.presenter,
                "remaining": remaining,
                "remaining_names": ", ".join(p.display_name for p in remaining),
                "slot": getattr(session, "published_slot", None),
            },
        )


class SuggestCoPresenterView(SpeakerSessionMixin, View):
    def post(self, request, slug):
        session = self.get_session()
        form = SuggestCoPresenterForm(request.POST)
        if not form.is_valid():
            messages.error(request, "Please give a name and a valid email address.")
            return redirect("speakers:my_session_edit", slug=session.slug)
        data = form.cleaned_data
        ActivityLog.record(
            self.conference,
            "session.copresenter_suggested",
            target=session,
            actor=request.user,
            name=data["name"],
            email=data["email"],
        )
        enqueue(
            send_copresenter_suggestion_task,
            self.presenter.pk,
            session.pk,
            data["name"],
            data["email"],
            data["note"],
        )
        messages.success(
            request, f"Thanks, we've passed {data['name']} on to the organizers."
        )
        return redirect("speakers:my_session_edit", slug=session.slug)


class SpeakerScheduleView(LoginRequiredMixin, PresenterRequiredMixin, TemplateView):
    """The schedule, read-only, in the presenter's own timezone (§2.4, §10).

    Everything public, plus the presenter's own sessions before they are
    public, badged "not yet public"; nobody else's drafts.
    """

    template_name = "speakers/speaker_schedule.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["conference"] = self.conference
        context["presenter"] = self.presenter
        days = presenter_schedule(self.conference, self.presenter)
        feed_url = self.request.build_absolute_uri(
            reverse(
                "speakers:presenter_feed",
                args=[presenter_feed_token(self.presenter)],
            )
        )
        context["schedule_days"] = days
        context["subscribe"] = subscribe_links(
            feed_url, f"{self.conference.name}: your sessions"
        )
        for group in days:
            for entry in group["entries"]:
                if entry["is_mine"]:
                    entry["subscribe"] = subscribe_links(
                        f"{feed_url}?sessions={entry['session'].slug}",
                        entry["session"].title,
                    )
        return context


class SpeakerSettingsView(LoginRequiredMixin, SpeakerSettingsRequiredMixin, UpdateView):
    """The edition's speaker settings: session proposals and the rest
    of the settings row an organizer needs, outside the Django admin."""

    form_class = SpeakerSettingsForm
    template_name = "speakers/speaker_settings.html"

    def get_object(self, queryset=None):
        return get_object_or_404(SpeakerSettings, conference=self.conference)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(conference=self.conference, rail_active="speaker_settings")
        return context

    def form_valid(self, form):
        response = super().form_valid(form)
        ActivityLog.record(
            self.conference,
            "speakers.settings_changed",
            target=self.object,
            actor=self.request.user,
            fields=sorted(form.changed_data),
        )
        messages.success(self.request, "Saved the speaker settings.")
        # A new time zone moves every slot's local start as much as a new
        # step moves the rows.
        if {"schedule_step_minutes", "conference_timezone"} & set(form.changed_data):
            warning = off_grid_warning(
                self.conference, self.object.schedule_step_minutes
            )
            if warning:
                messages.warning(self.request, warning)
        return response

    def get_success_url(self):
        return reverse("speakers:speaker_settings")


class ProgramTypesView(LoginRequiredMixin, SpeakerSettingsRequiredMixin, TemplateView):
    """Settings: the edition's session types, what each allows, and the
    presenter roles. Organizers add to both here without a code change."""

    template_name = "speakers/program_types.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            {
                "conference": self.conference,
                "rail_active": "program_types",
                "session_types": SessionType.objects.filter(conference=self.conference)
                .select_related("default_role")
                .prefetch_related("roles"),
                "roles": PresenterRole.objects.filter(conference=self.conference),
            }
        )
        return context


class ReadinessGatesView(LoginRequiredMixin, SpeakerSettingsRequiredMixin, ListView):
    """Settings: the switches that open checklist items nobody can start yet.

    A gate stands for work the portal cannot see: the tech check nobody can
    book until the team has the equipment, an upload that waits on a portal
    feature. Each row says how many items are waiting on it.
    """

    template_name = "speakers/readiness_gates.html"
    context_object_name = "gates"

    def get_queryset(self):
        # The count groups the query, which drops the model's order. The
        # page names who opened each open gate, so that join comes along.
        return (
            ReadinessGate.objects.filter(conference=self.conference)
            .select_related("opened_by")
            .annotate(waiting=Count("items", filter=Q(items__is_waiting=True)))
            .order_by("name", "id")
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            {
                "conference": self.conference,
                "rail_active": "gates",
                "form": ReadinessGateForm(),
            }
        )
        return context


class ReadinessGateCreateView(LoginRequiredMixin, SpeakerSettingsRequiredMixin, View):
    """Add a gate to this edition. Codes are what templates name, so a
    template cloned forward finds next year's gate by the same code."""

    def post(self, request):
        form = ReadinessGateForm(request.POST)
        if not form.is_valid():
            reasons = " ".join(e for errors in form.errors.values() for e in errors)
            messages.error(request, f"That gate was not added. {reasons}".strip())
            return redirect("speakers:readiness_gates")
        gate = form.save(commit=False)
        gate.conference = self.conference
        gate.save()
        # A template line may already name this code and be holding items
        # shut for want of a gate row.
        refresh_for_conference(self.conference)
        messages.success(request, f"Added the gate “{gate.name}”.")
        return redirect("speakers:readiness_gates")


class ReadinessGateToggleView(LoginRequiredMixin, SpeakerSettingsRequiredMixin, View):
    """Open or shut one gate, then re-evaluate what was waiting on it."""

    def post(self, request, pk):
        gate = get_object_or_404(ReadinessGate, pk=pk, conference=self.conference)
        is_open = request.POST.get("open") == "1"
        if gate.set_open(is_open, actor=request.user):
            opened = refresh_readiness(ChecklistItem.objects.filter(ready_gate=gate))
            ActivityLog.record(
                self.conference,
                "checklist.gate_opened" if is_open else "checklist.gate_shut",
                actor=request.user,
                message=f"{gate.name}: {'open' if is_open else 'shut'}",
                gate_id=gate.pk,
            )
            messages.success(
                request,
                f"“{gate.name}” is {'open' if is_open else 'shut'}. "
                f"{opened} item(s) changed.",
            )
        return redirect("speakers:readiness_gates")


class ProgramTypeFormMixin(LoginRequiredMixin, SpeakerSettingsRequiredMixin):
    """Shared by the four settings forms: edition-scoped rows, the edition
    passed to the form, back to the settings page when done."""

    def get_queryset(self):
        return self.model.objects.filter(conference=self.conference)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["conference"] = self.conference
        return kwargs

    def get_success_url(self):
        return reverse("speakers:program_types")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["conference"] = self.conference
        context["rail_active"] = "program_types"
        return context

    def form_valid(self, form):
        response = super().form_valid(form)
        messages.success(self.request, f"Saved {self.object.name}.")
        return response


class SessionTypeCreateView(ProgramTypeFormMixin, CreateView):
    model = SessionType
    form_class = SessionTypeForm
    template_name = "speakers/session_type_form.html"


class SessionTypeUpdateView(ProgramTypeFormMixin, UpdateView):
    model = SessionType
    form_class = SessionTypeForm
    template_name = "speakers/session_type_form.html"


class PresenterRoleCreateView(ProgramTypeFormMixin, CreateView):
    model = PresenterRole
    form_class = PresenterRoleForm
    template_name = "speakers/presenter_role_form.html"


class PresenterRoleUpdateView(ProgramTypeFormMixin, UpdateView):
    model = PresenterRole
    form_class = PresenterRoleForm
    template_name = "speakers/presenter_role_form.html"


class ProposalQuestionsView(
    LoginRequiredMixin, SpeakerSettingsRequiredMixin, TemplateView
):
    """Settings: the edition's own questions on the proposal form, about
    the session and about the speaker, with who reads each answer."""

    template_name = "speakers/proposal_questions.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        questions = list(
            ProposalQuestion.objects.filter(conference=self.conference).annotate(
                answer_count=Count("answers")
            )
        )
        settings_row = get_object_or_404(SpeakerSettings, conference=self.conference)
        context.update(
            {
                "conference": self.conference,
                "rail_active": "proposal_questions",
                "session_questions": [q for q in questions if not q.is_about_speaker],
                "speaker_questions": [q for q in questions if q.is_about_speaker],
                "copy_form": CopyQuestionsForm(conference=self.conference),
                "fields_form": BuiltInFieldsForm(instance=settings_row),
            }
        )
        return context


class BuiltInFieldsView(LoginRequiredMixin, SpeakerSettingsRequiredMixin, View):
    """Switch the switchable built-in session fields on or off."""

    def post(self, request):
        settings_row = get_object_or_404(SpeakerSettings, conference=self.conference)
        form = BuiltInFieldsForm(request.POST, instance=settings_row)
        # Two checkboxes: there is no invalid POST, only ticked or not.
        form.is_valid()
        form.save()
        ActivityLog.record(
            self.conference,
            "speakers.settings_changed",
            target=settings_row,
            actor=request.user,
            fields=sorted(form.changed_data),
        )
        messages.success(request, "Saved which built-in fields the form asks.")
        return redirect("speakers:proposal_questions")


class ProposalQuestionFormMixin(LoginRequiredMixin, SpeakerSettingsRequiredMixin):
    model = ProposalQuestion
    form_class = ProposalQuestionForm
    template_name = "speakers/proposal_question_form.html"

    def get_queryset(self):
        return ProposalQuestion.objects.filter(conference=self.conference)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["conference"] = self.conference
        return kwargs

    def get_success_url(self):
        return reverse("speakers:proposal_questions")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["conference"] = self.conference
        context["rail_active"] = "proposal_questions"
        return context

    def form_valid(self, form):
        response = super().form_valid(form)
        ActivityLog.record(
            self.conference,
            "speakers.question_changed",
            target=self.object,
            actor=self.request.user,
            fields=sorted(form.changed_data),
        )
        messages.success(self.request, f"Saved “{self.object.label}”.")
        return response


class ProposalQuestionCreateView(ProposalQuestionFormMixin, CreateView):
    pass


class ProposalQuestionUpdateView(ProposalQuestionFormMixin, UpdateView):
    pass


class ProposalQuestionDeleteView(
    LoginRequiredMixin, SpeakerSettingsRequiredMixin, View
):
    """Delete a question nobody has answered. One with answers is switched
    off instead, so the answers stay on the record."""

    def post(self, request, pk):
        question = get_object_or_404(
            ProposalQuestion, pk=pk, conference=self.conference
        )
        if question.answers.exists():
            messages.error(
                request,
                f"“{question.label}” has answers. Switch it off instead of deleting it.",
            )
        else:
            label = question.label
            question.delete()
            ActivityLog.record(
                self.conference,
                "speakers.question_deleted",
                actor=request.user,
                label=label,
            )
            messages.success(request, f"Deleted “{label}”.")
        return redirect("speakers:proposal_questions")


class CopyProposalQuestionsView(LoginRequiredMixin, SpeakerSettingsRequiredMixin, View):
    """Bring another edition's questions over, skipping any this edition
    already asks with the same wording."""

    def post(self, request):
        form = CopyQuestionsForm(request.POST, conference=self.conference)
        if not form.is_valid():
            messages.error(request, "Pick an edition to copy the questions from.")
            return redirect("speakers:proposal_questions")
        source = form.cleaned_data["source"]
        created = clone_questions(self.conference, source)
        ActivityLog.record(
            self.conference,
            "speakers.questions_copied",
            actor=request.user,
            source=source.name,
            created=created,
        )
        messages.success(
            request,
            (
                f"Copied {created} question{'s' if created != 1 else ''} from {source.name}."
                if created
                else f"Nothing to copy: every question of {source.name} is already here."
            ),
        )
        return redirect("speakers:proposal_questions")


# ---- Organizer checklists: board, queue, item actions -----------------------


class ChecklistBoardView(LoginRequiredMixin, SpeakerStaffRequiredMixin, TemplateView):
    """Design §9.6: one tab per owner, a colour per cell, sorted by most overdue."""

    template_name = "speakers/checklist_board.html"

    def get_tab(self):
        tab = self.request.GET.get("tab", "speaker").upper().replace("-", "_")
        if tab == POST_PRODUCTION_TAB:
            return tab
        return tab if tab in ItemOwner.values else ItemOwner.SPEAKER

    def build(self, tab, sort="overdue"):
        """The presenter board for the two owner tabs, the session board
        (design §4.2) for post-production."""
        if tab == POST_PRODUCTION_TAB:
            return build_post_production_board(
                self.conference, self.request.user, sort=sort
            )
        return build_board(self.conference, self.request.user, tab, sort=sort)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        tab = self.get_tab()
        sort = self.request.GET.get("sort", "overdue")
        context.update(
            {
                "conference": self.conference,
                "rail_active": "checklists",
                "tab": tab,
                "sort": sort,
                "board": self.build(tab, sort),
                "recordings_on": records_sessions(self.conference),
            }
        )
        return context


class ChecklistBoardExportView(ChecklistBoardView):
    def get(self, request, *args, **kwargs):
        tab = self.get_tab()
        board = self.build(tab)
        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = (
            f'attachment; filename="checklists-{tab.lower()}-{self.conference.slug}.csv"'
        )
        if tab == POST_PRODUCTION_TAB:
            write_post_production_csv(board, response)
        else:
            write_board_csv(board, response)
        return response


# How many finished items the task page shows before offering the rest.
DONE_ITEMS_SHOWN = 20


class ChecklistQueueView(LoginRequiredMixin, SpeakerQueueRequiredMixin, TemplateView):
    """My volunteering tasks: organizer items assigned to me or to a team I
    am on (design §9.6).

    It lives under the personal "My volunteering" rail for everyone,
    organizers included, because it is a person's own work rather than a
    view of the edition: it lists the active edition's tasks and any newer
    edition's together, whichever one the program pages are planning, and
    names the edition on a task that is not the active one's. ``?view=all``
    (default) sorts by due date;
    ``?view=presenter`` groups by the presenter, or the session, the work
    is for.
    """

    template_name = "speakers/checklist_queue.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        as_of = today()
        mine = owned_in(self.request.user, queue_editions(self.request))
        items = [
            annotate_due(item, as_of)
            for item in ChecklistItem.objects.filter(
                mine,
                owner=ItemOwner.ORGANIZER,
                status__in=list(OPEN_ITEM_STATUSES),
            )
            .select_related(
                "conference", "presenter", "session", "team", "ready_gate", "waits_for"
            )
            .order_by(F("due_date").asc(nulls_last=True), "order", "id")
        ]
        view = "presenter" if self.request.GET.get("view") == "presenter" else "all"
        # What they (or their team) already finished, newest first: the
        # accomplishments list under the open items.
        # Accomplishments, not the bulk of the page: the newest few, with
        # a link to the rest, since a team member's list grows all year and
        # every row carries its own untick form.
        show_all = self.request.GET.get("completed") == "all"
        done_items = [
            annotate_due(item, as_of)
            for item in ChecklistItem.objects.filter(
                mine,
                owner=ItemOwner.ORGANIZER,
                status=ItemStatus.DONE,
            )
            .select_related(
                "conference", "presenter", "session", "team", "completed_by"
            )
            .order_by(F("completed_at").desc(nulls_last=True), "-id")[
                : None if show_all else DONE_ITEMS_SHOWN + 1
            ]
        ]
        # One more than we show tells us whether there are more, without a
        # second query for the count.
        all_shown = show_all or len(done_items) <= DONE_ITEMS_SHOWN
        if not all_shown:
            done_items = done_items[:DONE_ITEMS_SHOWN]
        context.update(
            {
                "conference": self.conference,
                "rail_active": "queue",
                "view": view,
                "items": items,
                "groups": _queue_groups(items) if view == "presenter" else [],
                "done_items": done_items,
                "done_all_shown": all_shown,
                "done_shown": DONE_ITEMS_SHOWN,
                "today": as_of,
                # A volunteer assignee may not open a presenter page, so the
                # group headings name them without linking. The rows name
                # everyone in plain text either way.
                "can_open_pages": can_work_sessions(self.request.user, self.conference),
                # Presenter pages show the edition being worked on; another
                # edition's presenter is named without a link.
                "linked_edition_id": self.conference.pk,
            }
        )
        return context


def _queue_groups(items):
    """Items grouped by who they are for: a presenter, else the session."""
    groups = {}
    for item in items:
        key = (
            ("presenter", item.presenter_id)
            if item.presenter_id
            else (
                "session",
                item.session_id,
            )
        )
        group = groups.setdefault(
            key,
            {
                "key": f"{key[0]}-{key[1]}",
                "presenter": item.presenter,
                "session": None if item.presenter_id else item.session,
                "items": [],
            },
        )
        group["items"].append(item)
    return sorted(
        groups.values(),
        key=lambda g: (
            g["presenter"].display_name if g["presenter"] else g["session"].title
        ).lower(),
    )


class ItemActionMixin(LoginRequiredMixin, SpeakerQueueRequiredMixin):
    """An item this organizer, liaison or assignee may act on."""

    def get_item(self, read=False):
        """The item, if this user may act on it; with ``read``, also for
        someone who only reads the program (a reviewer opening a session).

        The item may be in any edition the volunteering tasks list (the
        active one or a newer one), whichever the program pages show; the
        view then works in the item's own edition, so its teams and
        assignees are that edition's."""
        item = get_object_or_404(
            ChecklistItem.objects.select_related(
                "conference",
                "presenter",
                "presenter__liaison",
                "session",
                "assignee",
                "team",
                "completed_by",
            ),
            pk=self.kwargs["pk"],
            conference__in=queue_editions(self.request),
        )
        self.conference = item.conference
        if self.may_act(item) or (read and can_view_program(self.request.user)):
            return item
        raise PermissionDenied(
            "This item is not yours: you neither liaise its presenter nor carry it."
        )

    def may_act(self, item):
        """Organizers, whoever carries the item, and its presenter's liaison."""
        user = self.request.user
        return (
            is_speaker_organizer(user)
            or self.carries(item)
            or (item.presenter is not None and item.presenter.liaison_id == user.pk)
        )

    def carries(self, item):
        """Whether this item was handed to the actor, in person or through
        a team they are an approved member of."""
        user = self.request.user
        if item.assignee_id == user.pk:
            return True
        return (
            item.team_id is not None
            and approved_teams(user, self.conference).filter(pk=item.team_id).exists()
        )

    def respond(self, request, item, error=""):
        """An htmx request gets the refreshed row (with ``error`` shown inline,
        since a swapped row never displays queued messages); a plain form goes
        back to ``next`` when it points at this site, else to the presenter
        or session page.

        The My tasks page asks for its own row shape with ``partial=queue``.
        """
        if request.headers.get("HX-Request"):
            annotate_due(item, today())
            if request.POST.get("partial") == "queue":
                return render(
                    request,
                    "speakers/_queue_item.html",
                    {"item": item, "error": error},
                )
            return render(
                request,
                "speakers/_organizer_item_row.html",
                {
                    "item": item,
                    "owner_choices": owner_choices(self.conference),
                    "can_assign": can_assign_items(request.user),
                    "error": error,
                },
            )
        if error:
            messages.error(request, error)
        # An assignee who is neither organizer nor liaison cannot open the
        # presenter or session page, and those pages show only the edition
        # being worked on, so the fallback is otherwise the queue.
        if can_work_sessions(
            request.user, self.conference
        ) and item.conference_id == getattr(working_edition(request), "pk", None):
            fallback = (
                item.presenter.get_absolute_url()
                if item.presenter
                else item.session.get_absolute_url()
            )
        else:
            fallback = reverse("speakers:checklist_queue")
        target = request.POST.get("next", "")
        if not url_has_allowed_host_and_scheme(
            target,
            allowed_hosts={request.get_host()},
            require_https=request.is_secure(),
        ):
            target = fallback
        return redirect(target)


def item_activity(item):
    """Log entries about one item. They are recorded against the presenter or
    the session with the item id in ``data``."""
    target = item.presenter or item.session
    return ActivityLog.for_target(target).filter(data__item_id=item.pk)[:20]


class ItemDetailView(ItemActionMixin, TemplateView):
    """One checklist item in full: description, who is on it, its history,
    and the actions this viewer may take. Organizers and liaisons get the
    Organize shell; a volunteer handed the item gets their personal rail."""

    template_name = "speakers/item_detail.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        item = self.get_item(read=True)
        item.overdue = item.is_overdue
        organizer_side = can_work_sessions(self.request.user, self.conference)
        # The presenter and session pages show the edition being worked on,
        # so a task of another edition names them without a link.
        in_view = item.conference_id == getattr(
            working_edition(self.request), "pk", None
        )
        context["can_act"] = self.may_act(item)
        # Reassigning is its own permission, as it is on the presenter and
        # session pages; carrying an item only lets you change its status.
        can_manage = can_assign_items(self.request.user)
        context.update(
            {
                "conference": self.conference,
                "item": item,
                "activity": item_activity(item),
                "organizer_side": organizer_side,
                "link_records": organizer_side and in_view,
                "can_manage": can_manage,
                "shell": (
                    "speakers/_organize_shell.html"
                    if organizer_side
                    else "portal/base_sidebar.html"
                ),
                "rail_active": "presenters" if item.presenter_id else "sessions",
                "can_override": is_speaker_organizer(self.request.user),
                "ready_override": ReadyOverride,
                "assign_form": (
                    AssignItemForm(
                        initial={"owner": item.owner_value},
                        conference=self.conference,
                    )
                    if can_manage and item.owner == ItemOwner.ORGANIZER
                    else None
                ),
            }
        )
        return context


class ItemReadyView(ItemActionMixin, View):
    """Open an item that is waiting, or hold one shut (organizers only).

    The three wait sources answer for the common case; this is the answer
    for the one they get wrong, and the log says who gave it.
    """

    def post(self, request, pk):
        if not is_speaker_organizer(request.user):
            raise PermissionDenied("Only organizers open or hold an item.")
        item = self.get_item()
        answer = request.POST.get("override", "")
        if answer not in ("", ReadyOverride.OPEN, ReadyOverride.HOLD):
            return HttpResponseBadRequest("Unknown answer.")
        item.ready_override = answer
        item.save(update_fields=["ready_override", "modified_date"])
        apply_readiness(item)
        ActivityLog.record(
            self.conference,
            "checklist.readiness_set",
            target=item.presenter or item.session,
            actor=request.user,
            message={
                ReadyOverride.OPEN: f"Opened “{item.title}”",
                ReadyOverride.HOLD: f"Held “{item.title}”",
                "": f"Left “{item.title}” to its own conditions",
            }[answer],
            item_id=item.pk,
        )
        return self.respond(request, item)


class ItemStatusView(ItemActionMixin, View):
    def post(self, request, pk):
        item = self.get_item()
        status = request.POST.get("status", "")
        note = request.POST.get("note")
        if status == ItemStatus.SKIPPED and not can_work_sessions(
            request.user, self.conference
        ):
            # Ticking an item off is one thing; deciding it does not apply,
            # with a note that may be internal, is the organizing side's
            # call. The form is hidden for a volunteer; refuse the post too.
            raise PermissionDenied("Only organizers and liaisons skip an item.")
        error = ""
        try:
            if status == ItemStatus.DONE:
                complete_item(item, actor=request.user, note=note)
            elif status == ItemStatus.TODO:
                reopen_item(item, actor=request.user)
            elif status == ItemStatus.SKIPPED:
                skip_item(item, actor=request.user, note=note)
            elif request.headers.get("HX-Request"):
                error = "Unknown status."
            else:
                return HttpResponseBadRequest("Unknown status.")
        except ChecklistError as exc:
            error = str(exc)
        return self.respond(request, item, error=error)


class ItemAssignView(ItemActionMixin, View):
    """Organizers only: a liaison ticks and skips their presenter's items but
    does not hand organizer work to someone else (#412 settled that liaisons
    do not change organizer-side data)."""

    def post(self, request, pk):
        if not can_assign_items(request.user):
            raise PermissionDenied("Only organizers reassign items.")
        item = self.get_item()
        form = AssignItemForm(request.POST, conference=self.conference)
        if not form.is_valid():
            return HttpResponseBadRequest("Unknown assignee.")
        assignee, team = form.cleaned_data["owner"]
        assign_item(item, assignee=assignee, team=team, actor=request.user)
        return self.respond(request, item)


class PresenterAddItemView(PresenterScopedMixin, View):
    def post(self, request, slug):
        presenter = get_object_or_404(self.get_queryset(), slug=slug)
        form = AdhocItemForm(request.POST, conference=self.conference)
        if form.is_valid():
            assignee, team = form.cleaned_data["owner"]
            add_adhoc_item(
                self.conference,
                form.cleaned_data["title"],
                form.cleaned_data["owner_kind"],
                presenter=presenter,
                due_date=form.cleaned_data["due_date"],
                assignee=assignee,
                team=team,
                description_md=form.cleaned_data["description_md"],
                actor=request.user,
            )
            messages.success(request, f"Added “{form.cleaned_data['title']}”.")
        else:
            messages.error(request, "Could not add the item: give it a title.")
        return redirect(presenter.get_absolute_url())


class SessionAddItemView(OrganizerSessionActionMixin, View):
    """A one-off item on the session itself (post-production style)."""

    def post(self, request, slug):
        session = self.get_session()
        form = AdhocItemForm(request.POST, conference=self.conference)
        if form.is_valid():
            assignee, team = form.cleaned_data["owner"]
            add_adhoc_item(
                self.conference,
                form.cleaned_data["title"],
                form.cleaned_data["owner_kind"],
                session=session,
                due_date=form.cleaned_data["due_date"],
                assignee=assignee,
                team=team,
                description_md=form.cleaned_data["description_md"],
                actor=request.user,
            )
            messages.success(request, f"Added “{form.cleaned_data['title']}”.")
        else:
            messages.error(request, "Could not add the item: give it a title.")
        return redirect(session.get_absolute_url())


# ---- Template editor (design §9.1, task 2.6) ---------------------------------


class TemplateEditorMixin(LoginRequiredMixin, TemplateEditorRequiredMixin):
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["conference"] = self.conference
        context["rail_active"] = "templates"
        return context

    def get_template(self, pk):
        return get_object_or_404(
            ChecklistTemplate.objects.filter(conference=self.conference).select_related(
                "kind", "role"
            ),
            pk=pk,
        )


class ChecklistTemplateListView(TemplateEditorMixin, TemplateView):
    template_name = "speakers/template_list.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        templates = list(
            ChecklistTemplate.objects.filter(conference=self.conference)
            .select_related("kind", "role")
            .annotate(item_count=Count("items"))
            .order_by("scope", "kind__sort_order", "role__sort_order", "delivery")
        )
        # "Load defaults" is for a local setup; a live edition gets them
        # when its speaker module is switched on.
        context["can_load_defaults"] = settings.DEBUG
        context["general_template"] = next(
            (t for t in templates if t.scope == ChecklistScope.GENERAL), None
        )
        context["presenter_templates"] = [
            t for t in templates if t.scope == ChecklistScope.PRESENTER
        ]
        context["session_templates"] = [
            t for t in templates if t.scope == ChecklistScope.SESSION
        ]
        return context


class ChecklistTemplateSeedView(TemplateEditorMixin, View):
    """The "Load defaults" button: an idempotent seed, on its own URL so
    the list page has no POST of its own. A local development tool only
    (``DEBUG``): a live edition gets its defaults when its speaker module is
    switched on (``seed_new_edition``)."""

    def post(self, request):
        if not settings.DEBUG:
            raise Http404
        result = seed_checklists(self.conference)
        messages.success(
            request,
            f"Loaded {result.templates} template(s) and {result.items} item(s)."
            + (
                f" Added {result.reached} item(s) to the checklists of speakers "
                "already accepted; they will hear about it in the daily update."
                if result.reached
                else ""
            )
            + (
                f" Filled in {result.described} missing description(s)."
                if result.described
                else ""
            ),
        )
        if result.skipped:
            names = "; ".join(f"{name} ({why})" for name, why in result.skipped)
            messages.warning(
                request,
                f"Skipped {len(result.skipped)}: {names}. Add the type or role "
                "under Types and roles, then load again if you want them.",
            )
        return redirect("speakers:template_list")


class ChecklistTemplateCreateView(TemplateEditorMixin, CreateView):
    model = ChecklistTemplate
    form_class = ChecklistTemplateForm
    template_name = "speakers/template_form.html"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["conference"] = self.conference
        return kwargs

    def form_valid(self, form):
        form.instance.conference = self.conference
        messages.success(self.request, f"Created “{form.instance.name}”.")
        return super().form_valid(form)

    def get_success_url(self):
        return reverse("speakers:template_detail", args=[self.object.pk])


class ChecklistTemplateUpdateView(TemplateEditorMixin, UpdateView):
    model = ChecklistTemplate
    form_class = ChecklistTemplateForm
    template_name = "speakers/template_form.html"

    def get_queryset(self):
        return ChecklistTemplate.objects.filter(
            conference=self.conference
        ).select_related("kind", "role")

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["conference"] = self.conference
        return kwargs

    def form_valid(self, form):
        messages.success(self.request, f"Saved “{form.instance.name}”.")
        return super().form_valid(form)

    def get_success_url(self):
        return reverse("speakers:template_detail", args=[self.object.pk])


class ChecklistTemplateDetailView(TemplateEditorMixin, TemplateView):
    template_name = "speakers/template_detail.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        template = self.get_template(self.kwargs["pk"])
        context["template"] = template
        items = list(
            template.items.annotate(instance_count=Count("instances")).order_by(
                "order", "id"
            )
        )
        wanted = {
            item.default_team_name
            for item in items
            if item.assignee_default == AssigneeDefault.TEAM and item.default_team_name
        }
        have = set(
            Team.objects.filter(
                conference=self.conference, short_name__in=wanted
            ).values_list("short_name", flat=True)
        )
        # A line naming a team this edition does not have starts its items
        # unowned and says nothing, exactly as a missing guide used to.
        context["missing_teams"] = sorted(wanted - have)
        context["items"] = items
        return context


class TemplateItemFormMixin(TemplateEditorMixin):
    form_class = ChecklistTemplateItemForm
    template_name = "speakers/template_item_form.html"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["conference"] = self.conference
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["template"] = self.get_template(self.kwargs["pk"])
        return context

    def get_success_url(self):
        return reverse("speakers:template_detail", args=[self.kwargs["pk"]])


class TemplateItemCreateView(TemplateItemFormMixin, CreateView):
    model = ChecklistTemplateItem

    def form_valid(self, form):
        template = self.get_template(self.kwargs["pk"])
        form.instance.template = template
        form.instance.order = template.items.count()
        response = super().form_valid(form)
        created = apply_new_template_item(self.object)
        evaluate_items(created)
        messages.success(
            self.request,
            f"Added “{self.object.title}” to {len(created)} existing checklist(s); "
            "they will hear about it in the daily update.",
        )
        return response


class TemplateItemUpdateView(TemplateItemFormMixin, UpdateView):
    model = ChecklistTemplateItem

    def get_queryset(self):
        return ChecklistTemplateItem.objects.filter(
            template=self.get_template(self.kwargs["pk"])
        )

    def get_object(self, queryset=None):
        return get_object_or_404(self.get_queryset(), pk=self.kwargs["item_pk"])

    def form_valid(self, form):
        response = super().form_valid(form)
        changed = apply_template_item_changes(self.object)
        evaluate_items(
            ChecklistItem.objects.filter(template_item=self.object).select_related(
                "presenter", "session", "conference"
            )
        )
        messages.success(
            self.request,
            f"Saved “{self.object.title}”; {changed} existing item(s) updated.",
        )
        return response


class TemplateItemActionView(TemplateEditorMixin, View):
    """POST-only: move up/down or delete one template line."""

    def post(self, request, pk, item_pk, action):
        template = self.get_template(pk)
        item = get_object_or_404(template.items, pk=item_pk)
        if action == "delete":
            title = item.title
            removed = retire_template_item(item)
            item.delete()
            messages.success(
                request,
                f"Removed “{title}” from the template and {removed} open copy(ies) "
                "from existing checklists; done ones are kept.",
            )
        elif action in ("up", "down"):
            self.move(template, item, -1 if action == "up" else 1)
            sync_template_order(template)
        else:
            return HttpResponseBadRequest("Unknown action.")
        return redirect("speakers:template_detail", pk=pk)

    @staticmethod
    def move(template, item, delta):
        items = list(template.items.order_by("order", "id"))
        index = items.index(item)
        target = index + delta
        if 0 <= target < len(items):
            items[index], items[target] = items[target], items[index]
        for position, each in enumerate(items):
            if each.order != position:
                ChecklistTemplateItem.objects.filter(pk=each.pk).update(order=position)


# ---- Pretix on the presenter page (design §12.1) -----------------------------


class PresenterPretixLookupView(
    LoginRequiredMixin, SpeakerOrganizerRequiredMixin, View
):
    def post(self, request, slug):
        presenter = get_object_or_404(
            Presenter.objects.for_conference(self.conference), slug=slug
        )
        try:
            orders = lookup_presenter_orders(presenter, actor=request.user)
        except PretixError as exc:
            messages.error(request, f"Pretix lookup failed: {exc}")
        else:
            if orders is None:
                messages.error(request, "Pretix is not configured for this edition.")
            elif orders:
                codes = ", ".join(o.order_code for o in orders)
                messages.success(request, f"Found {len(orders)} order(s): {codes}.")
            else:
                messages.info(request, f"No pretix order under {presenter.email}.")
        return redirect(presenter.get_absolute_url())


class PresenterPretixLinkView(LoginRequiredMixin, SpeakerOrganizerRequiredMixin, View):
    def post(self, request, slug):
        presenter = get_object_or_404(
            Presenter.objects.for_conference(self.conference), slug=slug
        )
        code = request.POST.get("order_code", "").strip().upper()
        if request.POST.get("action") == "unlink":
            unlink_presenter_order(presenter, actor=request.user)
            messages.success(request, "Unlinked the pretix order.")
        elif not code:
            messages.error(request, "Give the pretix order code.")
        else:
            try:
                order = link_presenter_order(presenter, code, actor=request.user)
            except PretixError as exc:
                messages.error(request, f"Could not link order {code}: {exc}")
            else:
                messages.success(request, f"Linked order {order.order_code}.")
        return redirect(presenter.get_absolute_url())


# ---- Handbook (design §8.7, task 2.9) ---------------------------------------


class SpeakerGuideView(LoginRequiredMixin, PresenterRequiredMixin, TemplateView):
    """The guides this presenter has to read: one per guide their checklists
    require (the general speaker guide when none does), each with its own
    acknowledgement, like accepting terms of service."""

    template_name = "speakers/speaker_guide.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        guides = []
        for key in required_guide_keys(self.presenter):
            handbook = Handbook.current(self.conference, key)
            if handbook is None:
                continue
            guides.append(
                {
                    "key": key,
                    "handbook": handbook,
                    "receipt": HandbookReadReceipt.objects.filter(
                        presenter=self.presenter, handbook=handbook
                    ).first(),
                }
            )
        context.update(
            {
                "conference": self.conference,
                "presenter": self.presenter,
                "guides": guides,
            }
        )
        return context


def required_guide_keys(presenter):
    """Guide keys named by the presenter's "read the guide" items, sorted.

    Empty until they have such an item: a presenter whose checklist does not
    exist yet is asked to read nothing, rather than acknowledging a guide
    their eventual checklist may never name.
    """
    keys = {
        key or DEFAULT_GUIDE_KEY
        for key in ChecklistItem.objects.filter(
            presenter=presenter, auto_complete_rule=AutoRule.HANDBOOK_READ
        ).values_list("requires_handbook", flat=True)
    }
    return sorted(keys)


def required_handbook_keys(conference):
    """Every guide key this edition's checklists ask for, from the templates
    and from items already handed out. A blank key means the default guide."""
    template_keys = ChecklistTemplateItem.objects.filter(
        template__conference=conference, auto_complete_rule=AutoRule.HANDBOOK_READ
    ).values_list("requires_handbook", flat=True)
    item_keys = ChecklistItem.objects.filter(
        conference=conference,
        auto_complete_rule=AutoRule.HANDBOOK_READ,
        status__in=list(OPEN_ITEM_STATUSES),
    ).values_list("requires_handbook", flat=True)
    return {key or DEFAULT_GUIDE_KEY for key in [*template_keys, *item_keys]}


class SpeakerGuideReadView(LoginRequiredMixin, PresenterRequiredMixin, View):
    """The explicit acknowledgement for one guide: the presenter ticks the
    box and confirms they read its current version."""

    def post(self, request):
        key = request.POST.get("key", DEFAULT_GUIDE_KEY)
        handbook = (
            Handbook.current(self.conference, key)
            if key in required_guide_keys(self.presenter)
            else None
        )
        if handbook is None:
            return HttpResponseBadRequest("No such published guide for you.")
        if not request.POST.get("acknowledge"):
            messages.error(request, "Tick the box to confirm you have read the guide.")
            return redirect("speakers:my_guide")
        _, created = handbook.record_read(self.presenter)
        if created:
            ActivityLog.record(
                self.conference,
                "handbook.read",
                target=self.presenter,
                actor=request.user,
                key=handbook.key,
                version=handbook.version,
            )
        messages.success(
            request, f"Thanks, we've noted that you read {handbook.title}."
        )
        return redirect("speakers:my_guide")


class HandbookListView(LoginRequiredMixin, HandbookEditorRequiredMixin, TemplateView):
    """All guides of the edition, and a form to start another one."""

    template_name = "speakers/handbook_list.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        existing = Handbook.keys(self.conference)
        rows = []
        for key, title in existing:
            current = Handbook.current(self.conference, key)
            rows.append(
                {
                    "key": key,
                    "title": title,
                    "current": current,
                    "draft": Handbook.draft(self.conference, key),
                    "readers": current.receipts.count() if current else 0,
                }
            )
        referenced = required_handbook_keys(self.conference)
        if not referenced and not existing:
            # Nothing written and no checklist asking yet: still offer the
            # default guide, so a fresh edition has somewhere to start.
            referenced = {DEFAULT_GUIDE_KEY}
        missing = sorted(referenced - {key for key, _ in existing})
        rows += [{"key": key, "missing": True} for key in missing]
        context.update(
            {
                "conference": self.conference,
                "rail_active": "handbook",
                "rows": rows,
                "missing_count": len(missing),
                "new_form": kwargs.get("new_form") or self.prefilled_form(),
            }
        )
        return context

    def prefilled_form(self):
        """The add form, filled in when an organizer clicks "start this
        guide" on a key the checklists ask for but nobody has written."""
        key = self.request.GET.get("key", "")
        initial = (
            {"key": key, "title": f"{key.replace('-', ' ').capitalize()} guide"}
            if key
            else None
        )
        return NewHandbookForm(conference=self.conference, initial=initial)

    def post(self, request):
        form = NewHandbookForm(request.POST, conference=self.conference)
        if not form.is_valid():
            return self.render_to_response(self.get_context_data(new_form=form))
        # A new guide starts unpublished and pointed at the community's own
        # docs site when it has one. That placeholder satisfies the editor's "a
        # link or a note" check, which is deliberate: an organizer may
        # publish a guide that only says "see the docs" and refine the
        # address later.
        Handbook.objects.create(
            conference=self.conference,
            key=form.cleaned_data["key"],
            title=form.cleaned_data["title"],
            url=settings.BRAND.community_docs_url,
        )
        messages.success(request, f"Started the {form.cleaned_data['title']} guide.")
        return redirect("speakers:handbook_editor", key=form.cleaned_data["key"])


class HandbookEditorView(LoginRequiredMixin, HandbookEditorRequiredMixin, TemplateView):
    """Write the next version of one guide as a draft, publish it when ready."""

    template_name = "speakers/handbook_editor.html"

    @property
    def key(self):
        return self.kwargs["key"]

    def get_draft(self):
        return Handbook.draft(self.conference, self.key)

    def get_form(self, data=None):
        draft = self.get_draft()
        if draft is not None:
            return HandbookForm(data, instance=draft)
        current = Handbook.current(self.conference, self.key)
        initial = (
            {"title": current.title, "url": current.url, "body_md": current.body_md}
            if current
            else {"url": settings.BRAND.community_docs_url}
        )
        return HandbookForm(data, initial=initial)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        versions = list(
            Handbook.objects.filter(conference=self.conference, key=self.key)
            .annotate(reader_count=Count("receipts"))
            .order_by("-version")
        )
        if not versions and self.key != DEFAULT_GUIDE_KEY:
            raise Http404("No such guide.")
        context.update(
            {
                "conference": self.conference,
                "rail_active": "handbook",
                "key": self.key,
                "form": kwargs.get("form") or self.get_form(),
                "current": Handbook.current(self.conference, self.key),
                "draft": self.get_draft(),
                "versions": versions,
            }
        )
        return context

    def post(self, request, key):
        form = self.get_form(request.POST)
        if not form.is_valid():
            return self.render_to_response(self.get_context_data(form=form))
        handbook = form.save(commit=False)
        if handbook.pk is None:
            handbook.conference = self.conference
            handbook.key = key
            handbook.version = Handbook.next_version(self.conference, key)
        if request.POST.get("action") == "publish":
            if not handbook.url and not handbook.body_md.strip():
                form.add_error(
                    "url", "Give a link or write the guide before publishing."
                )
                return self.render_to_response(self.get_context_data(form=form))
            handbook.publish()
            ActivityLog.record(
                self.conference,
                "handbook.published",
                target=handbook,
                actor=request.user,
                key=key,
                version=handbook.version,
            )
            messages.success(
                request,
                f"Published {handbook.title} version {handbook.version}. Presenters "
                "who read an earlier version have their guide item re-opened.",
            )
        else:
            handbook.save()
            messages.success(request, f"Saved draft version {handbook.version}.")
        return redirect("speakers:handbook_editor", key=key)


# ---- Onboarding after acceptance (2.16) --------------------------------------


class SpeakerWelcomeView(LoginRequiredMixin, PresenterRequiredMixin, FormView):
    """Account details, agreements and an optional password, before the
    dashboard.

    The skip asks the same question the gate does. Keying it on "has a
    portal profile" instead used to bounce a presenter whose profile
    predates the agreements between this page and the dashboard forever:
    the gate sent them here, here sent them back.
    """

    template_name = "speakers/speaker_welcome.html"
    form_class = SpeakerOnboardingForm

    def get(self, request, *args, **kwargs):
        if agreements.has_agreed(request.user):
            return redirect("speakers:my_dashboard")
        return super().get(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["user"] = self.request.user
        return kwargs

    def get_initial(self):
        user = self.request.user
        first, _, last = self.presenter.display_name.partition(" ")
        return {
            "username": user.username,
            "first_name": user.first_name or first,
            "last_name": user.last_name or last,
            "pronouns": self.presenter.pronouns,
        }

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["conference"] = self.conference
        context["presenter"] = self.presenter
        return context

    def form_valid(self, form):
        form.save()
        if form.sets_password:
            update_session_auth_hash(self.request, self.request.user)
            self.presenter.password_reminder_dismissed = True
            self.presenter.save(
                update_fields=["password_reminder_dismissed", "modified_date"]
            )
        ActivityLog.record(
            self.conference,
            "presenter.onboarded",
            target=self.presenter,
            actor=self.request.user,
            password_set=form.sets_password,
        )
        messages.success(
            self.request,
            "Welcome! Your account is ready."
            + (
                ""
                if form.sets_password
                else " You can sign in with an emailed code any time."
            ),
        )
        return redirect("speakers:my_dashboard")


class DismissPasswordReminderView(LoginRequiredMixin, PresenterRequiredMixin, View):
    def post(self, request):
        self.presenter.password_reminder_dismissed = True
        self.presenter.save(
            update_fields=["password_reminder_dismissed", "modified_date"]
        )
        messages.info(
            request,
            "Fine by us: sign-in codes it is. You can set a password later under Manage account.",
        )
        return redirect("speakers:my_dashboard")


# ---- Proposals: someone asking to give a session -----------------------------


class ProposalsOpenMixin(SpeakerModuleRequiredMixin):
    """Every proposal page asks whether the edition is taking them. The
    public call is the active edition's, whichever one an organizer is
    planning."""

    def get_edition(self):
        return Conference.get_active()

    @cached_property
    def open_for_proposals(self):
        # Or an organizer invited them to propose, call open or not.
        return may_propose(self.conference, self.request.user)


def own_addresses(user, presenter):
    """Every address this person is known by, lower-cased: their account's,
    their presenter row's, and any other they added to the account. Naming
    one of them would invite them to their own proposal."""
    addresses = [
        user.email,
        presenter.email if presenter else "",
        *user.emailaddress_set.values_list("email", flat=True),
    ]
    return {address.strip().lower() for address in addresses if address}


class ProposeSessionView(ProposalsOpenMixin, AffiliationFormsetMixin, TemplateView):
    """The front door: propose a session for this edition.

    Signed out it is an invitation to sign in, because the account is what
    carries the verified email address we would write to; signed in it is
    one page of two halves, "about you" and "your session". Someone who
    already has a presenter row on their account is not asked their
    details again; "about you"
    then holds only their affiliations and the edition's questions about
    the speaker. The edition's questions about the session close the
    second half.
    """

    template_name = "speakers/propose.html"

    def get_presenter(self):
        if not self.request.user.is_authenticated:
            return None
        return Presenter.objects.filter(
            conference=self.conference, user=self.request.user
        ).first()

    def get_unclaimed_presenter(self):
        """The edition's row for this person that no account holds yet:
        someone named or added them by an address they have verified, and
        they have not accepted. Proposing takes that row over, since the
        edition keeps one row per address and a second would be refused."""
        user = self.request.user
        if not user.is_authenticated:
            return None
        verified = user.emailaddress_set.filter(verified=True)
        rows = Presenter.objects.filter(
            conference=self.conference,
            user=None,
            # A presenter's address is stored in lower case.
            email__in=[address.email.lower() for address in verified],
        )
        # The row at the account's own address before one at another of
        # its addresses.
        return min(rows, key=lambda row: row.email != user.email.lower(), default=None)

    ADDRESS_HELD = (
        "We already have a speaker with your email address. Confirm that "
        "address on your account, or accept the invitation sent to it, then "
        "send your proposal."
    )

    @cached_property
    def address_is_held(self):
        """Whether the edition has a row at this account's address that
        the account cannot take over, because it has not confirmed the
        address. A second row there would be refused by the database."""
        user = self.request.user
        if self.get_presenter() or self.get_unclaimed_presenter():
            return False
        return Presenter.objects.filter(
            conference=self.conference, email=user.email.strip().lower()
        ).exists()

    def get(self, request, *args, **kwargs):
        """Told before the form, not after filling it in."""
        if (
            request.user.is_authenticated
            and self.open_for_proposals
            and self.address_is_held
        ):
            messages.error(request, self.ADDRESS_HELD)
            return redirect("speakers:my_proposals")
        return super().get(request, *args, **kwargs)

    def forms(self, data=None, files=None):
        presenter = self.get_presenter()
        user = self.request.user
        profile = (
            None
            if presenter is not None
            else ProposalProfileForm(
                data,
                files,
                instance=self.get_unclaimed_presenter(),
                prefix="you",
                user=user if user.is_authenticated else None,
                conference=self.conference,
            )
        )
        return (
            profile,
            ProposalSessionForm(
                data, files, prefix="session", conference=self.conference
            ),
            QuestionAnswersForm(
                speaker_questions(self.conference),
                data,
                prefix="speaker",
                subject=presenter,
            ),
            QuestionAnswersForm(
                session_questions(self.conference), data, prefix="answers"
            ),
        )

    def co_presenters(self, data=None):
        """The co-presenter rows, or None when this edition's speakers
        cannot invite any or nobody is signed in to send them."""
        user = self.request.user
        limit = co_presenter_limit(self.conference)
        if not limit or not user.is_authenticated:
            return None
        if data is not None and "with-TOTAL_FORMS" not in data:
            # A page opened before the section existed posts none.
            return None
        presenter = self.get_presenter()
        return co_presenter_formset(limit)(
            data,
            prefix="with",
            own_emails=own_addresses(user, presenter),
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        settings_row = SpeakerSettings.objects.filter(
            conference=self.conference
        ).first()
        presenter = self.get_presenter()
        profile_form, session_form, speaker_form, answers_form = (
            kwargs.get("forms") or self.forms()
        )
        co_presenters = kwargs.get("co_presenters") or self.co_presenters()
        formset = context.get("affiliation_formset")
        # The sections fold, so the alert at the top counts the errors in
        # each one, whichever forms they come from.
        about_errors = (
            len(profile_form.errors if profile_form else ())
            + len(speaker_form.errors)
            + (formset.total_error_count() if formset and formset.is_bound else 0)
        )
        context.update(
            {
                "conference": self.conference,
                "open_for_proposals": self.open_for_proposals,
                "intro_md": settings_row.proposals_intro_md if settings_row else "",
                "presenter": presenter,
                "profile_form": profile_form,
                "session_form": session_form,
                "speaker_form": speaker_form,
                "answers_form": answers_form,
                "about_errors": about_errors,
                "session_errors": len(session_form.errors) + len(answers_form.errors),
                "co_presenter_formset": co_presenters,
                "co_presenter_errors": (
                    co_presenters.total_error_count()
                    if co_presenters is not None and co_presenters.is_bound
                    else 0
                ),
                "pending_count": (
                    pending_proposals(presenter).count() if presenter else 0
                ),
                "max_pending": MAX_PENDING_PROPOSALS,
                "login_url": f"{reverse('account_login')}?next={self.request.path}",
                "signup_url": f"{reverse('account_signup')}?next={self.request.path}",
            }
        )
        return context

    def post(self, request, *args, **kwargs):
        if not self.open_for_proposals or not request.user.is_authenticated:
            raise PermissionDenied("Proposals are not open.")
        forms = self.forms(request.POST, request.FILES)
        profile_form, session_form, speaker_form, answers_form = forms
        formset = self.get_affiliation_formset()
        co_presenters = self.co_presenters(request.POST)
        # Every form is validated, not just up to the first bad one, so the
        # page shows everything there is to fix at once.
        checks = [
            session_form.is_valid(),
            profile_form is None or profile_form.is_valid(),
            speaker_form.is_valid(),
            answers_form.is_valid(),
            not formset.is_bound or formset.is_valid(),
            co_presenters is None or co_presenters.is_valid(),
        ]
        if not all(checks):
            return self.render_to_response(
                self.get_context_data(forms=forms, co_presenters=co_presenters)
            )
        try:
            proposal, invited, refused = self.create(*forms, formset, co_presenters)
        except ProposalError as exc:
            messages.error(request, str(exc))
            return redirect("speakers:my_proposals")
        note = (
            f"Thank you. We have “{proposal.session.title}” and will write to "
            "you either way."
        )
        if invited:
            note += " Invitation sent." if len(invited) == 1 else " Invitations sent."
        messages.success(request, note)
        for name, reason in refused:
            messages.warning(request, f"{name} was not invited. {reason}")
        return redirect("speakers:my_proposals")

    @transaction.atomic
    def create(
        self,
        profile_form,
        session_form,
        speaker_form,
        answers_form,
        formset,
        co_presenters=None,
    ):
        """The presenter, the session, the link, the answers and the
        proposal, together, then the invitations to the co-presenters
        named with it. Returns the proposal, the names of those invited
        and, for anyone who could not be, their name and why."""
        presenter = self.get_presenter()
        if presenter is None:
            presenter = profile_form.save(commit=False)
            presenter.conference = self.conference
            presenter.user = self.request.user
            # A row taken over keeps the address it was reached at.
            presenter.email = presenter.email or self.request.user.email
            if presenter.pk is None and self.address_is_held:
                # The page refuses this before the form is shown; this is
                # for a row made while they were filling it in.
                raise ProposalError(self.ADDRESS_HELD)
            named = profile_form.initial.get("display_name") or ""
            if (
                "display_name" in profile_form.changed_data
                and presenter.pk is not None
                and presenter.slug_came_from(named)
            ):
                # A row taken over was named by whoever made it, and its
                # web address came from that name. It follows the name the
                # person gives themselves. An address somebody typed is
                # kept, and a scheduled presenter's name cannot change.
                presenter.slug = ""
            presenter.save()
            profile_form.write_handles(self.request.user)
        speaker_form.save(presenter)
        if formset.is_bound:
            formset.save()
        session = session_form.save(commit=False)
        session.conference = self.conference
        # ``submit_proposal`` moves it to PROPOSED once the rows exist.
        session.duration_minutes = session.kind.default_duration_minutes
        session.delivery = session.kind.default_delivery
        session.save()
        answers_form.save(session)
        SessionPresenter.objects.create(
            session=session,
            presenter=presenter,
            role=session.kind.default_role,
            is_required=True,
        )
        proposal = submit_proposal(presenter, session, actor=self.request.user)
        invited, refused = [], []
        for row in co_presenters.named if co_presenters is not None else ():
            try:
                invitation = name_co_presenter(
                    proposal,
                    presenter,
                    row["name"],
                    row["email"],
                    actor=self.request.user,
                )
            except ProposalError as exc:
                # The proposal is sent all the same: one address that
                # cannot be invited is no reason to lose it.
                refused.append((row["name"], str(exc)))
            else:
                invited.append(invitation.presenter.display_name)
        return proposal, invited, refused


def _proposals_shell(presenter):
    """Which page frame a proposer's pages sit in.

    A speaker sees their proposals with the rest of their speaking; someone
    whose proposal nobody has answered is not a speaker yet, so they sit in
    a short rail of their own. Volunteering has no part in it: a volunteer's
    proposals are not volunteering. Returns ``on_the_program`` and ``shell``
    for the template context.
    """
    on_the_program = bool(presenter and presenter.is_onboarded)
    shell = (
        "speakers/_speaker_shell.html"
        if on_the_program
        else "speakers/_proposals_shell.html"
    )
    return {"on_the_program": on_the_program, "shell": shell}


def _speaker_pages_show(request, conference):
    """Whether this person's speaker pages are showing ``conference``: they
    are on its program, and are not planning a newer edition they are also
    on. A session's page looks the session up in the edition those pages
    show, so a link to it is offered only then."""
    shown = speaker_edition(request.user, working_edition(request), request)
    return shown is not None and shown.pk == conference.pk


class MyProposalsView(LoginRequiredMixin, ProposalsOpenMixin, TemplateView):
    """What this person has proposed or co-presents, and what came of it."""

    template_name = "speakers/my_proposals.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        presenter = Presenter.objects.filter(
            conference=self.conference, user=user
        ).first()
        proposals = list(
            Proposal.objects.filter(conference=self.conference)
            .presented_by(user)
            .select_related("session", "session__kind", "presenter")
            .order_by("-submitted_at", "-id")
        )
        # Someone who accepted the invitation after it was withdrawn reads
        # it, and is not offered sending it again.
        sendable = set(
            Proposal.objects.filter(conference=self.conference)
            .sendable_again_by(presenter)
            .values_list("pk", flat=True)
        )
        # The session page opens only for someone on the session: the team
        # may have taken a proposer off theirs after accepting it.
        on_sessions = set(
            SessionPresenter.objects.filter(
                presenter__user=user, session__proposal__in=proposals
            ).values_list("session_id", flat=True)
        )
        # And it looks the session up in the edition the speaker pages are
        # showing, which is a newer one for someone planning theirs there.
        if on_sessions and not _speaker_pages_show(self.request, self.conference):
            on_sessions = set()
        for proposal in proposals:
            # The row says whose it is.
            proposal.sent_by_me = proposal.presenter.user_id == user.pk
            proposal.can_send_again = proposal.pk in sendable
            proposal.session_page_opens = proposal.session_id in on_sessions
        context.update(
            {
                "conference": self.conference,
                "presenter": presenter,
                "proposals": proposals,
                "open_for_proposals": self.open_for_proposals,
                "rail_active": "proposals",
                **_proposals_shell(presenter),
            }
        )
        return context


class ClosedProposal(Http404):
    """Someone on a proposal's session opened the proposal while it is not
    theirs to open: they have not accepted the invitation to the session,
    or they withdrew from it. ``withdrew`` says which."""

    def __init__(self, proposal, withdrew):
        super().__init__("Not one of your proposals.")
        self.proposal = proposal
        self.withdrew = withdrew


class ProposalActionMixin(LoginRequiredMixin, SpeakerModuleRequiredMixin):
    """One proposal sent to the active edition's call, which this person
    must be on, as its proposer or a co-presenter who accepted
    (``get_presented_proposal``)."""

    def get_edition(self):
        return Conference.get_active()

    def get_presented_proposal(self):
        """The proposal, for its proposer and for a co-presenter who has
        accepted; 404 for anyone else. Someone on its session who has not
        accepted yet, or who withdrew (``ClosedProposal``), is sent to
        their own proposals by ``dispatch``."""
        user = self.request.user
        proposals = Proposal.objects.filter(
            pk=self.kwargs["pk"], conference=self.conference
        ).select_related("session", "session__kind", "presenter")
        proposal = proposals.presented_by(user).first()
        if proposal is None:
            link = (
                SessionPresenter.objects.filter(
                    session__proposal__in=proposals, presenter__user=user
                )
                .select_related("session__proposal")
                .first()
            )
            if link is not None:
                raise ClosedProposal(
                    link.session.proposal, withdrew=link.withdrew_at is not None
                )
            raise Http404("No such proposal.")
        return proposal

    def dispatch(self, request, *args, **kwargs):
        try:
            return super().dispatch(request, *args, **kwargs)
        except ClosedProposal as exc:
            title = exc.proposal.session.title
            if exc.withdrew:
                note = (
                    f"You are no longer presenting “{title}”, so its proposal "
                    "is not open to you. If that is a mistake, ask the "
                    "organizers to put you back on it."
                )
            else:
                invitation = waiting_invitation_for(
                    request.user, exc.proposal.session, request
                )
                if invitation is None:
                    way = "If you have no invitation, ask the organizers to invite you."
                elif invitation.is_expired:
                    way = (
                        "Your invitation has expired: ask the organizers to "
                        "send it again."
                    )
                else:
                    way = "Your invitation is on this page."
                note = (
                    f"The proposal for “{title}” opens once you have accepted "
                    f"the invitation to present it. {way}"
                )
            messages.info(request, note)
            return redirect("speakers:my_proposals")

    def is_proposer(self, proposal):
        return proposal.presenter.user_id == self.request.user.pk

    def reader(self, proposal):
        """This person's presenter row: the proposer, or the co-presenter
        the proposal is open to."""
        if self.is_proposer(proposal):
            return proposal.presenter
        return Presenter.objects.filter(
            conference=self.conference, user=self.request.user
        ).first()


class ProposalDetailView(ProposalActionMixin, TemplateView):
    """One proposal as its proposer sent it, and what came of it, for
    every presenter on it.

    A co-presenter reads everything about the session, the answers to its
    private questions included: it is their session too. Nothing here is
    about a person, so what each speaker said about themselves stays
    theirs.
    """

    template_name = "speakers/proposal_detail.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        proposal = self.get_presented_proposal()
        session = proposal.session
        unasked = unasked_session_fields(self.conference)
        is_proposer = self.is_proposer(proposal)
        # The page frame is the reader's, not the proposer's: a co-presenter
        # may be on the program while the proposer is not, or the reverse.
        reader = self.reader(proposal)
        context.update(
            {
                "conference": self.conference,
                "proposal": proposal,
                "is_proposer": is_proposer,
                # Offered to someone on the session, while their speaker
                # pages show its edition.
                "session_page_opens": proposal.decision == ProposalDecision.APPROVED
                and session.session_presenters.filter(
                    presenter__user=self.request.user
                ).exists()
                and _speaker_pages_show(self.request, self.conference),
                "can_send_again": Proposal.objects.filter(pk=proposal.pk)
                .sendable_again_by(reader)
                .exists(),
                "session": session,
                # Whether any part of the description shows, so the page
                # says there is none only when that is true.
                "has_description": any(
                    [
                        session.summary_md,
                        session.outline_md,
                        session.audience_md,
                        session.prerequisites_md and "prerequisites_md" not in unasked,
                    ]
                ),
                "session_answers": readable_answers(
                    session,
                    self.request.user,
                    own=True,
                    answers=answers_queryset().filter(session=session),
                ),
                "unasked": unasked,
                "co_presenters": named_co_presenters(proposal),
                "rail_active": "proposals",
                **_proposals_shell(reader),
            }
        )
        return context


class ProposalEditView(ProposalActionMixin, TemplateView):
    """Change a proposal while nobody has answered it: its proposer, or a
    co-presenter on it."""

    template_name = "speakers/proposal_edit.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        proposal = kwargs.get("proposal") or self.get_presented_proposal()
        context.update(
            {
                "conference": self.conference,
                "proposal": proposal,
                "session_form": kwargs.get("session_form")
                or ProposalSessionForm(
                    instance=proposal.session,
                    prefix="session",
                    conference=self.conference,
                ),
                "answers_form": kwargs.get("answers_form")
                or self.answers_form(proposal),
                # What the form was opened on: a save against an older one
                # would undo someone else's changes.
                "version": kwargs.get("version") or self.version(proposal),
                # And when, to tell an edit made since from an older one.
                "opened": kwargs.get("opened") or timezone.now().isoformat(),
                "rail_active": "proposals",
                **_proposals_shell(self.reader(proposal)),
            }
        )
        if proposal.is_pending:
            # Who presents it with them, and room to invite someone: only
            # while it waits for an answer.
            context.update(
                {
                    "co_presenters": named_co_presenters(proposal),
                    "co_presenter_limit": co_presenter_limit(self.conference),
                    "co_presenter_places": co_presenter_places(proposal),
                    "co_presenter_form": CoPresenterForm(prefix="with"),
                }
            )
        return context

    def answers_form(self, proposal, data=None):
        return QuestionAnswersForm(
            session_questions(self.conference),
            data,
            prefix="answers",
            subject=proposal.session,
        )

    def version(self, proposal):
        """A digest of what this form edits, as the form carries it: the
        session fields this edition asks for and the answers to its
        questions. A save that changes anything else on the session, such
        as its slot or a field the edition switched off, leaves it alone."""
        session = proposal.session
        unasked = unasked_session_fields(self.conference)
        content = [
            [
                str(session.serializable_value(name))
                for name in ProposalSessionForm.Meta.fields
                if name not in unasked
            ],
            [
                [answer.question_id, answer.value]
                for answer in session.question_answers.filter(
                    question__in=session_questions(self.conference)
                )
                .select_related("question")
                .order_by("question_id")
                # An empty answer, or a box left unticked, is the same as
                # none: a save writes a row for every question.
                if not answer.is_blank
                and not (
                    answer.question.kind == QuestionKind.CHECKBOX and not answer.value
                )
            ],
        ]
        return hashlib.sha256(json.dumps(content).encode()).hexdigest()

    def changed_since(self, proposal, current):
        """The note for a save against a proposal that changed after the
        form was opened, or an empty string when it did not: ``current``
        is its version now. A form from before the field existed carries
        no version and is let through."""
        opened_on = self.request.POST.get("version", "")
        if not opened_on or opened_on == current:
            return ""
        last = (
            ActivityLog.for_target(proposal.session)
            .filter(action="proposal.edited")
            .order_by("-creation_date", "-id")
            .first()
        )
        # Each edit records the version it left. When the last one on
        # record left today's, and was made after the form was opened, it
        # is the change; otherwise the proposal was changed some other
        # way, and there is nobody to name.
        try:
            opened = datetime.fromisoformat(self.request.POST.get("opened", ""))
            since = last is not None and last.creation_date > opened
        except (TypeError, ValueError):
            # Not a time, or one without a zone: nothing to compare with.
            since = False
        if not since or last.data.get("version") != current:
            who, whose = "Someone", "theirs"
        elif last.actor_id == self.request.user.pk:
            who, whose = "You", "that"
        else:
            who = (
                Presenter.objects.filter(pk=last.data.get("presenter_id"))
                .values_list("display_name", flat=True)
                .first()
            ) or "Someone"
            whose = "theirs"
        elsewhere = " somewhere else" if who == "You" else ""
        return (
            f"{who} changed this proposal{elsewhere} after you opened it, so "
            "it was not saved. Your text is still below: open the proposal's "
            "page in another tab to compare, then save again to replace "
            f"{whose}."
        )

    def answered(self, proposal):
        """Back to the proposal's page, with a note: once the team has
        answered, there is nothing left to change here."""
        messages.info(
            self.request,
            f"“{proposal.session.title}” has been answered, so it can no "
            "longer be changed here.",
        )
        return redirect("speakers:proposal_detail", pk=proposal.pk)

    def get(self, request, *args, **kwargs):
        proposal = self.get_presented_proposal()
        if not proposal.proposer_can_edit:
            return self.answered(proposal)
        return self.render_to_response(self.get_context_data(proposal=proposal))

    def post(self, request, pk):
        proposal = self.get_presented_proposal()
        if not proposal.proposer_can_edit:
            return self.answered(proposal)
        with transaction.atomic():
            # One save at a time per proposal: the second of two reads the
            # version the first one left. The session's row first, as an
            # approval or a decline takes them, then the proposal's.
            session = (
                Session.objects.select_for_update()
                .filter(pk=proposal.session_id)
                .first()
            )
            locked = Proposal.objects.select_for_update().filter(pk=proposal.pk).first()
            if session is None or locked is None:
                # Deleted since the lookup above.
                raise Http404("No such proposal.")
            # Looked up again now that nothing can change under it: this
            # person came off it, or it was answered, while the save
            # waited for the lock.
            current = self.get_presented_proposal()
            current.session = session
            if not current.proposer_can_edit:
                return self.answered(current)
            # Read before the forms are checked: that writes what was
            # posted onto the row in memory.
            version = self.version(current)
            # On the row as locked, so the save writes back nothing older
            # than what is there, in the columns this form leaves alone.
            form = ProposalSessionForm(
                request.POST,
                request.FILES,
                instance=session,
                prefix="session",
                conference=self.conference,
            )
            answers_form = self.answers_form(current, request.POST)
            if not (form.is_valid() and answers_form.is_valid()):
                # With the version the form was opened on, not today's:
                # fixing a field must not make a stale form a current one.
                return self.render_to_response(
                    self.get_context_data(
                        proposal=proposal,
                        session_form=form,
                        answers_form=answers_form,
                        version=request.POST.get("version") or version,
                        opened=request.POST.get("opened"),
                    )
                )
            # Saved first, to read the version the save leaves: that is
            # what says whether it changed anything, as stored.
            # In a block of its own, so undoing it also drops what the
            # save queued for the commit, such as clearing the cached
            # public program.
            with transaction.atomic():
                session = form.save(commit=False)
                session.duration_minutes = session.kind.default_duration_minutes
                session.save()
                answers_form.save(session)
                left = self.version(current)
                unchanged = left == version
                stale = "" if unchanged else self.changed_since(current, version)
                if unchanged or stale:
                    transaction.set_rollback(True)
            if unchanged:
                # Nothing to write, and nothing to record as an edit: a
                # second click on Save lands here, after the first saved.
                messages.success(request, f"“{session.title}” has been updated.")
                return redirect("speakers:my_proposals")
            if stale:
                messages.warning(request, stale)
                # Shown again with what they typed and the new version, so
                # saving once more is a decision to replace.
                return self.render_to_response(
                    self.get_context_data(
                        proposal=proposal,
                        session_form=form,
                        answers_form=answers_form,
                        version=version,
                    )
                )
            ActivityLog.record(
                self.conference,
                "proposal.edited",
                target=session,
                actor=request.user,
                message=session.title,
                presenter_id=Presenter.objects.filter(
                    conference=self.conference, user=request.user
                )
                .values_list("pk", flat=True)
                .first(),
                proposal_id=current.pk,
                # What this edit left, to tell it from a later change.
                version=left,
            )
        messages.success(request, f"“{session.title}” has been updated.")
        return redirect("speakers:my_proposals")


def _co_presenters_tab(proposal):
    """Back to the proposal's edit page, on its Co-presenters tab."""
    edit = reverse("speakers:proposal_edit", args=[proposal.pk])
    return redirect(f"{edit}#co-presenters")


class ProposalCoPresenterInviteView(ProposalActionMixin, View):
    """A speaker on a proposal invites a co-presenter to it from its edit
    page: a name and an address, and the invitation goes out at once."""

    def post(self, request, pk):
        proposal = self.get_presented_proposal()
        form = CoPresenterForm(request.POST, prefix="with")
        if not form.is_valid():
            messages.error(
                request, "Give the co-presenter's name and a valid email address."
            )
            return _co_presenters_tab(proposal)
        reader = self.reader(proposal)
        if form.cleaned_data["email"] in own_addresses(request.user, reader):
            messages.error(request, "That is your own address.")
            return _co_presenters_tab(proposal)
        try:
            name_co_presenter(
                proposal,
                reader,
                form.cleaned_data["name"],
                form.cleaned_data["email"],
                actor=request.user,
            )
        except ProposalError as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, "Invitation sent.")
        return _co_presenters_tab(proposal)


class ProposalCoPresenterTakeBackView(ProposalActionMixin, View):
    """A speaker on a proposal takes back an invitation to co-present it
    that a speaker sent and nobody has accepted."""

    def post(self, request, pk, link_pk):
        proposal = self.get_presented_proposal()
        try:
            take_back_co_presenter(
                proposal, link_pk, self.reader(proposal), actor=request.user
            )
        except ProposalError as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, "Invitation cancelled.")
        return _co_presenters_tab(proposal)


class ProposalWithdrawView(ProposalActionMixin, View):
    """Come off a proposal nobody has answered: a page saying what will
    happen, then the POST. Open to every speaker on it. The proposal stays
    with whoever else is on it, and is withdrawn, and kept, when nobody is."""

    template_name = "speakers/proposal_withdraw.html"

    def no_longer_waiting(self, proposal):
        """Back to the proposal's page with why, once it is not waiting
        for an answer; None while it is. The page describes a withdrawal
        that can still happen, so neither GET nor POST shows it then."""
        if proposal.is_pending:
            return None
        messages.error(self.request, no_longer_waiting_note(proposal))
        return redirect("speakers:proposal_detail", pk=proposal.pk)

    def get(self, request, pk):
        proposal = self.get_presented_proposal()
        return self.no_longer_waiting(proposal) or self.render(
            proposal, ProposalWithdrawForm()
        )

    def post(self, request, pk):
        proposal = self.get_presented_proposal()
        refused = self.no_longer_waiting(proposal)
        if refused:
            return refused
        form = ProposalWithdrawForm(request.POST)
        if not form.is_valid():
            return self.render(proposal, form)
        title = proposal.session.title
        try:
            entry = withdraw_from_proposal(
                proposal,
                self.reader(proposal),
                actor=request.user,
                message=form.cleaned_data["message"],
            )
        except ProposalError as exc:
            messages.error(request, str(exc))
            return redirect("speakers:my_proposals")
        if entry.data["withdrawn"]:
            note = (
                f"“{title}” has been withdrawn. It is still here: edit it and "
                "send it again whenever you like."
            )
        else:
            note = (
                f"You have withdrawn from “{title}”. It stays with "
                f"{proposal.presenter.display_name}, and the organizing team "
                "has been told."
            )
        messages.success(request, note)
        return redirect("speakers:my_proposals")

    def render(self, proposal, form):
        reader = self.reader(proposal)
        is_proposer = self.is_proposer(proposal)
        staying = [link.presenter for link in proposal_co_presenters(proposal)]
        if is_proposer:
            heir = next_proposer(proposal, reader)
            # Without someone to hold it, the proposal goes with them.
            staying = staying if heir else []
        else:
            heir = None
            staying = [proposal.presenter] + [p for p in staying if p.pk != reader.pk]
        return render(
            self.request,
            self.template_name,
            {
                "conference": self.conference,
                "proposal": proposal,
                "session": proposal.session,
                "form": form,
                "staying": staying,
                "staying_names": get_text_list(
                    [p.display_name for p in staying], "and"
                ),
                "heir": heir,
                "rail_active": "proposals",
                **_proposals_shell(reader),
            },
        )


class ProposalResubmitView(ProposalActionMixin, View):
    """Send a withdrawn proposal back for an answer. Any speaker who was on
    it can; it comes back with the sender as its proposer."""

    def post(self, request, pk):
        proposal = self.get_presented_proposal()
        try:
            resubmit_proposal(
                proposal, actor=request.user, presenter=self.reader(proposal)
            )
        except ProposalError as exc:
            messages.error(request, str(exc))
            return redirect("speakers:my_proposals")
        messages.success(
            request,
            f"“{proposal.session.title}” has been resubmitted.",
        )
        return redirect("speakers:my_proposals")


class ProposalWithdrawForEveryoneView(
    LoginRequiredMixin, SpeakerOrganizerRequiredMixin, View
):
    """An organizer withdraws a whole proposal, as a speaker who came off
    it may have asked in their note: a page saying what will happen, then
    the POST."""

    template_name = "speakers/proposal_withdraw_for_everyone.html"

    def get_proposal(self):
        return get_object_or_404(
            Proposal.objects.select_related("session", "session__kind", "presenter"),
            pk=self.kwargs["pk"],
            conference=self.conference,
        )

    def get(self, request, pk):
        proposal = self.get_proposal()
        if not proposal.is_pending:
            messages.error(request, no_longer_waiting_note(proposal))
            return redirect(proposal.session.get_absolute_url())
        speakers = emailed_on_withdrawal(proposal)
        return render(
            request,
            self.template_name,
            {
                "conference": self.conference,
                "proposal": proposal,
                "session": proposal.session,
                "speaker_names": get_text_list(
                    [p.display_name for p in speakers], "and"
                ),
                "rail_active": "proposals",
            },
        )

    def post(self, request, pk):
        proposal = self.get_proposal()
        try:
            told = withdraw_proposal_for_everyone(proposal, actor=request.user)
        except ProposalError as exc:
            messages.error(request, str(exc))
        else:
            # Who the service emailed, as it found them under its lock.
            names = get_text_list([p.display_name for p in told], "and")
            messages.success(
                request,
                f"“{proposal.session.title}” has been withdrawn. "
                + (
                    f"Told by email: {names}."
                    if told
                    else "Nobody on it has an email address, so nobody was told."
                ),
            )
        return redirect(proposal.session.get_absolute_url())


class ProposalQueueView(LoginRequiredMixin, ProposalReviewRequiredMixin, TemplateView):
    """The organizers' side: what people have proposed, pending first."""

    template_name = "speakers/proposal_queue.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        proposals = (
            Proposal.objects.filter(conference=self.conference)
            .exclude(decision=ProposalDecision.WITHDRAWN)
            .select_related(
                "session", "session__kind", "presenter", "presenter__user", "decided_by"
            )
            .prefetch_related(
                Prefetch("session__question_answers", queryset=answers_queryset()),
                Prefetch("presenter__question_answers", queryset=answers_queryset()),
                "presenter__user__affiliations",
                Prefetch(
                    "session__session_presenters",
                    queryset=SessionPresenter.objects.filter(
                        withdrew_at__isnull=False
                    ).select_related("presenter"),
                    to_attr="withdrawn_links",
                ),
            )
            .order_by("decision", "-submitted_at", "-id")
        )
        for proposal in proposals:
            proposal.session_answers = readable_answers(
                proposal.session, self.request.user
            )
            proposal.speaker_answers = readable_answers(
                proposal.presenter, self.request.user
            )
            user = proposal.presenter.user
            # Who came off it while it waits, with what they wrote: the
            # note may ask for the whole proposal to be withdrawn.
            proposal.withdrawn_links = proposal.session.withdrawn_links
            proposal.affiliation_names = (
                ", ".join(a.name for a in user.affiliations.all()) if user else ""
            )
        # Taken back before anyone answered. Only the title, the name and
        # what they wrote are shown, so these rows skip what the review
        # needs. One set in the admin has no time: it goes last, not first.
        all_withdrawn = Proposal.objects.filter(
            conference=self.conference, decision=ProposalDecision.WITHDRAWN
        )
        withdrawn = list(
            all_withdrawn.select_related("session", "presenter").order_by(
                F("decided_at").desc(nulls_last=True), "-id"
            )[:WITHDRAWN_PROPOSALS_SHOWN]
        )
        withdrawn_count = (
            all_withdrawn.count()
            if len(withdrawn) == WITHDRAWN_PROPOSALS_SHOWN
            else len(withdrawn)
        )
        can_decide = can_review_proposals(self.request.user)
        pending = [p for p in proposals if p.is_pending]
        answered = [p for p in proposals if not p.is_pending]
        # The tables sort these rows in Python, where capitals would come
        # before every lowercase letter: give them keys that ignore case,
        # as the database does for the sessions list.
        for proposal in (*pending, *answered, *withdrawn):
            proposal.title_key = proposal.session.title.casefold()
            proposal.proposer_key = proposal.presenter.display_name.casefold()
        # Three tables on one page: each sorts on its own, by its prefix.
        tables = {
            "waiting_table": WaitingProposalTable(
                pending,
                prefix="waiting-",
                exclude=() if can_decide else ("answer",),
            ),
            "answered_table": AnsweredProposalTable(answered, prefix="answered-"),
            "withdrawn_table": WithdrawnProposalTable(withdrawn, prefix="withdrawn-"),
        }
        for table in tables.values():
            RequestConfig(self.request, paginate=False).configure(table)
        context.update(
            {
                "conference": self.conference,
                "rail_active": "proposals",
                "pending": pending,
                "answered": answered,
                "withdrawn": withdrawn,
                "withdrawn_count": withdrawn_count,
                "can_decide": can_decide,
                **tables,
            }
        )
        return context


class ProposalDecisionView(LoginRequiredMixin, ProposalDecisionRequiredMixin, View):
    """Yes or no: reviewers and whoever runs the program; liaisons and
    program readers may read the queue."""

    def post(self, request, pk):
        proposal = get_object_or_404(
            Proposal.objects.select_related("session", "presenter"),
            pk=pk,
            conference=self.conference,
        )
        answer = request.POST.get("decision", "")
        if answer not in (ProposalDecision.APPROVED, ProposalDecision.REJECTED):
            return HttpResponseBadRequest("Unknown decision.")
        try:
            if answer == ProposalDecision.APPROVED:
                after_all = proposal.is_rejected
                approve_proposal(proposal, actor=request.user)
                messages.success(
                    request,
                    f"“{proposal.session.title}” is in"
                    + (" after all. " if after_all else ". ")
                    + f"{proposal.presenter.display_name} has been told and has "
                    "their checklist.",
                )
            else:
                reject_proposal(proposal, actor=request.user)
                messages.success(
                    request,
                    f"{proposal.presenter.display_name} has been told about "
                    f"“{proposal.session.title}”.",
                )
        except (ProposalError, TransitionError) as exc:
            messages.error(request, str(exc))
        # Answered from the session page, the answer belongs there: the
        # queue is where you go to empty it, not where you were reading.
        back = request.POST.get("next", "")
        if back and url_has_allowed_host_and_scheme(
            back, allowed_hosts={request.get_host()}, require_https=request.is_secure()
        ):
            return redirect(back)
        return redirect("speakers:proposal_queue")
