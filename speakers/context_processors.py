from django.urls import reverse
from django.utils.functional import SimpleLazyObject

from .constants import LIAISE_PRESENTERS, ProposalDecision
from .editions import (
    active_edition,
    module_enabled,
    queue_editions,
    speaker_edition,
    working_edition,
)
from .models import Proposal
from .permissions import (
    can_review_proposals,
    can_work_queue_in,
    is_speaker_liaison,
    is_speaker_organizer,
)
from .services import may_propose, proposals_open, waiting_invitations


def liaised_speakers_url(user, conference):
    """The presenter list narrowed to the presenters ``user`` is set on, for
    someone who manages the program and so sees everyone there; empty when
    they are set on nobody. The list's liaison filter offers whoever may be
    picked as a liaison, hence the permission."""
    if (
        is_speaker_organizer(user)
        and user.has_perm(LIAISE_PRESENTERS)
        and is_speaker_liaison(user, conference)
    ):
        return f"{reverse('speakers:presenter_list')}?liaison={user.pk}"
    return ""


def speaker_module(request):
    """Flags the shared rails need to show the speaker portal entries.

    * ``speaker_module_enabled``: the edition this person works on (the
      active one, or the newer one they chose to plan) has opted in.
    * ``speaker_working_edition``: that edition, so an edition's own pages
      can tell whether the program pages show it.
    * ``is_speaker_liaison``: this user looks after at least one presenter, so
      the personal rail offers their sessions even though they are not an
      organizer.
    * ``my_liaised_speakers_url``: for someone who manages the program and
      is set on at least one presenter, the presenter list narrowed to
      theirs, so the personal rail keeps "My speakers". Lazy: one query,
      and only when the rail asks.
    * ``can_work_speaker_queue``: this user may open "My volunteering
      tasks" (an organizer, a liaison, or anyone carrying an organizer
      item), so the personal rail offers the page the digest links to.
    * ``is_speaker_presenter``: this user is on the program of the active
      edition or a newer one, so the navbar offers "Speaking".
    * ``speaker_proposals_open``: the edition is taking proposals, or an
      organizer invited this person to send one, so the Organize rail
      offers the queue and the hubs offer the form.
    * ``pending_proposal_count``: how many are waiting, for the rail badge.
    * ``has_speaker_proposals``: this user has proposals (sent by them, or
      ones they co-present), or could send one, so the personal rail offers
      "My proposals".
    * ``is_speaker_proposer``: this user has such proposals and is not on
      the program yet, so the navbar offers "Proposals" where a
      speaker would see "Speaking".
    * ``my_speaker_invitations``: the invitations waiting for this user's
      answer (``services.waiting_invitations``), for their home page and
      My proposals. Lazy: a page that does not show them runs no query
      for them.
    """
    # A handful of queries per authenticated render: the liaison flag is
    # not looked up for organizers, who already see everything (their own
    # "My speakers" link is lazy, one query where the personal rail is
    # drawn and none elsewhere), and the queue
    # predicate answers from the permission alone for them. The editions
    # are read once per request (``speakers.editions``), shared with the
    # view and the switcher.
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        # Proposing is open to anyone, so the one flag a signed-out page
        # needs is whether the edition is taking proposals: that is what
        # puts the invitation on the public landing page. Two queries, and
        # nothing else here is computed for a visitor. The same helper
        # answers for members below, so the button and the form agree.
        return {
            "speaker_module_enabled": False,
            "speaker_working_edition": None,
            "speaker_proposals_open": proposals_open(active_edition(request)),
            "pending_proposal_count": None,
            "has_speaker_proposals": False,
            "is_speaker_liaison": False,
            "my_liaised_speakers_url": "",
            "can_work_speaker_queue": False,
            "is_speaker_presenter": False,
            "is_speaker_proposer": False,
            "my_speaker_invitations": [],
        }
    active = active_edition(request)
    conference = working_edition(request)
    enabled = module_enabled(conference, request)
    # The public call is the active edition's, whatever is being planned.
    # Or an organizer invited them to propose, call open or not.
    taking_proposals = may_propose(active, user)
    own_proposals = (
        enabled
        and Proposal.objects.filter(conference=active).presented_by(user).exists()
    )
    # Being a presenter is not enough for the Speaking tab: a proposal that
    # has not been answered yet makes a presenter row and no program. The
    # rule lives on the queryset, shared with the gate on the pages the
    # tab opens.
    on_the_program = speaker_edition(user, conference, request) is not None
    return {
        "speaker_proposals_open": taking_proposals,
        # Whoever answers proposals sees the count, open call or not:
        # reviewing usually happens after the call closes. One query, and
        # only for them.
        "pending_proposal_count": (
            Proposal.objects.filter(
                conference=conference, decision=ProposalDecision.PENDING
            ).count()
            if enabled and can_review_proposals(user)
            else None
        ),
        "has_speaker_proposals": taking_proposals or own_proposals,
        "speaker_module_enabled": enabled,
        "speaker_working_edition": conference,
        "is_speaker_liaison": enabled
        and not is_speaker_organizer(user)
        and is_speaker_liaison(user, conference),
        "my_liaised_speakers_url": SimpleLazyObject(
            lambda: liaised_speakers_url(user, conference) if enabled else ""
        ),
        # Organizers included: the page is a person's own work, and it is
        # their rail entry too now that it has left the Organize rail.
        "can_work_speaker_queue": enabled
        and can_work_queue_in(user, queue_editions(request)),
        "is_speaker_presenter": on_the_program,
        "is_speaker_proposer": own_proposals and not on_the_program,
        # Read by the pages that list them and by no other: the lookup
        # runs when a template first asks.
        "my_speaker_invitations": SimpleLazyObject(
            lambda: waiting_invitations(user, request)
        ),
    }
