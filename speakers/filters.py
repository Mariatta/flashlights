import django_filters
from django.contrib.auth.models import User
from django.db.models import Exists, OuterRef, Q

from .constants import UNACCEPTED_STATUSES, ProposalDecision, SessionStatus
from .models import Presenter, Proposal, Session, SessionPresenter, SessionType
from .people import liaison_candidates, picker_label


class SessionFilter(django_filters.FilterSet):
    """The organizers' sessions list.

    Proposed and rejected sessions are hidden unless the reader asks for
    them by status: the list is the program, and a proposal is a request
    that has its own queue.
    """

    status = django_filters.ChoiceFilter(
        choices=SessionStatus.choices, empty_label="Any status (on the program)"
    )
    source = django_filters.ChoiceFilter(
        method="filter_source",
        empty_label="Anyone",
        label="Added by",
        choices=[
            ("organizers", "Organizers"),
            ("speakers", "A speaker or a proposal"),
        ],
    )
    kind = django_filters.ModelChoiceFilter(
        queryset=SessionType.objects.none(), empty_label="Any type", label="Type"
    )
    search = django_filters.CharFilter(
        field_name="title", lookup_expr="icontains", label="Title contains"
    )

    class Meta:
        model = Session
        fields = ["status", "kind", "search", "source"]

    def __init__(self, *args, conference=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.filters["kind"].queryset = SessionType.objects.filter(
            conference=conference
        )

    def filter_source(self, queryset, name, value):
        return queryset.filter(created_by_presenter=value == "speakers")

    @property
    def qs(self):
        """Hide proposals unless the reader asked for a status.

        Read from the raw query string rather than the cleaned data: this
        runs for an unbound form too, and an unbound form has none.
        """
        queryset = super().qs
        if (self.data or {}).get("status"):
            return queryset
        return queryset.exclude(status__in=UNACCEPTED_STATUSES)


class PresenterFilter(django_filters.FilterSet):
    search = django_filters.CharFilter(method="filter_search", label="Name or email")
    liaison = django_filters.ModelChoiceFilter(
        queryset=User.objects.none(), empty_label="Any liaison"
    )

    class Meta:
        model = Presenter
        fields = ["search", "liaison"]

    def __init__(self, *args, conference=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.filters["liaison"].queryset = liaison_candidates(conference)
        self.filters["liaison"].field.label_from_instance = picker_label

    def filter_search(self, queryset, name, value):
        return queryset.filter(
            Q(display_name__icontains=value) | Q(email__icontains=value)
        )


class ProposalFilter(django_filters.FilterSet):
    """The organizers' proposals list, by where a proposal stands, its
    type, and its title or the name of anyone on it."""

    status = django_filters.ChoiceFilter(
        field_name="decision",
        choices=ProposalDecision.choices,
        empty_label="Any status",
        label="Status",
    )
    kind = django_filters.ModelChoiceFilter(
        field_name="session__kind",
        queryset=SessionType.objects.none(),
        empty_label="Any type",
        label="Type",
    )
    search = django_filters.CharFilter(method="filter_search", label="Title or speaker")

    class Meta:
        model = Proposal
        fields = ["status", "kind", "search"]

    def __init__(self, *args, conference=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.filters["kind"].queryset = SessionType.objects.filter(
            conference=conference
        )

    def filter_search(self, queryset, name, value):
        """A withdrawn proposal lists its proposer alone, so only their
        name finds it."""
        co_presenter = SessionPresenter.objects.filter(
            session=OuterRef("session"), presenter__display_name__icontains=value
        )
        return queryset.filter(
            Q(session__title__icontains=value)
            | Q(presenter__display_name__icontains=value)
            | ~Q(decision=ProposalDecision.WITHDRAWN) & Exists(co_presenter)
        )
