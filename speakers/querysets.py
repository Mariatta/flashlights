"""Shared queryset shapes for the speaker portal.

Scoping (edition, liaison) and eager loading live here so every list view
and export gets the same rows and the same query count.
"""

from django.db import models
from django.db.models.functions import Coalesce

from .constants import MANAGE_PROGRAM, VIEW_PROGRAM


class SessionQuerySet(models.QuerySet):
    def for_conference(self, conference):
        return self.filter(conference=conference)

    def visible_to(self, user):
        """Whoever reads the program sees every session; a liaison only those
        with a presenter they look after; anyone else sees nothing."""
        if user.has_perm(VIEW_PROGRAM) or user.has_perm(MANAGE_PROGRAM):
            return self
        return self.filter(session_presenters__presenter__liaison=user).distinct()

    def with_video_status(self):
        """Annotate the newest READY raw and processed video of each session
        (version, and the raw one's length), for the list's Videos column."""
        from .constants import MediaKind, MediaStatus
        from .models import MediaAsset

        def newest(kind, field):
            return models.Subquery(
                MediaAsset.objects.filter(
                    session_id=models.OuterRef("pk"),
                    kind=kind,
                    status=MediaStatus.READY,
                )
                .order_by("-version", "-id")
                .values(field)[:1]
            )

        return self.annotate(
            raw_video_version=newest(MediaKind.RAW_VIDEO, "version"),
            raw_video_seconds=newest(MediaKind.RAW_VIDEO, "duration_seconds"),
            raw_video_pk=newest(MediaKind.RAW_VIDEO, "pk"),
            raw_video_thumbnail=newest(MediaKind.RAW_VIDEO, "thumbnail_key"),
            final_cut_version=newest(MediaKind.PROCESSED_VIDEO, "version"),
        )

    def with_listing_data(self):
        """Everything the sessions list renders, in a fixed number of queries."""
        from .models import SessionPresenter

        return self.select_related("kind", "slot", "slot__room").prefetch_related(
            models.Prefetch(
                "session_presenters",
                queryset=SessionPresenter.objects.select_related(
                    "presenter", "presenter__liaison", "role"
                ).order_by("order", "id"),
                to_attr="presenter_links",
            )
        )


class PresenterQuerySet(models.QuerySet):
    def for_conference(self, conference):
        return self.filter(conference=conference)

    def visible_to(self, user):
        """Whoever reads the program sees everyone; a liaison only their own."""
        if user.has_perm(VIEW_PROGRAM) or user.has_perm(MANAGE_PROGRAM):
            return self
        return self.filter(liaison=user)

    def onboarded(self):
        """On the program: a confirmed link to a session of this edition, or
        an accepted invitation to the conference in general.

        Someone whose proposal has not been answered has a presenter row
        and no place on the program, which is why the speaker area and the
        agreements gate ask this rather than whether the row exists. A
        general invitation carries no session, so accepting one confirms
        nothing; the acceptance itself is what says yes to the conference,
        and sessions added later are confirmed from it
        (``services.presenter_added_to_session``).
        """
        return self.filter(
            models.Q(session_presenters__confirmed_at__isnull=False)
            | models.Q(
                invitations__session__isnull=True,
                invitations__accepted_at__isnull=False,
            )
        ).distinct()

    def not_only_proposing(self):
        """Everyone the organizers are working with.

        Looser than ``onboarded``: a presenter an organizer created but has
        not invited yet is still their work, and so is one with an
        invitation outstanding, whatever else they have proposed. What
        does not belong is someone whose every session is still a
        proposal or a refused one: a presenter row with no checklist
        behind it, and an empty line reads as work that has gone missing.
        """
        from .constants import UNACCEPTED_STATUSES
        from .models import SessionPresenter

        links = SessionPresenter.objects.filter(presenter=models.OuterRef("pk"))
        return self.annotate(
            _linked=models.Exists(links),
            _on_program=models.Exists(
                links.exclude(session__status__in=UNACCEPTED_STATUSES)
            ),
        ).filter(models.Q(_on_program=True) | models.Q(_linked=False))

    def with_listing_data(self):
        """Sessions, account, liaison and invitations in a fixed query count."""
        from .models import Invitation, SessionPresenter

        return self.select_related("user", "liaison").prefetch_related(
            models.Prefetch(
                "session_presenters",
                queryset=SessionPresenter.objects.select_related(
                    "session", "session__kind", "role"
                ).order_by("session__title"),
                to_attr="session_links",
            ),
            models.Prefetch(
                "invitations",
                queryset=Invitation.objects.select_related("session").order_by(
                    "-creation_date", "-id"
                ),
                to_attr="invitation_history",
            ),
        )


class SessionPresenterQuerySet(models.QuerySet):
    def still_speaking(self):
        """The links of those giving their session: they said yes to it
        and have not withdrawn since. Someone added or invited who never
        answered is not a speaker a session can run on, and someone who
        withdrew has left it, whatever the team does next."""
        return self.filter(confirmed_at__isnull=False, withdrew_at__isnull=True)

    def still_on(self):
        """The links of those who have not left their session: they have
        not withdrawn from it, and they did not turn its invitation down.

        Wider than ``still_speaking``: someone added who has not answered
        yet is still on it. Declining leaves the link in place and only
        stamps the invitation, so the invitations are read here. Someone
        has left when their latest decline is newer than their link, and
        nobody has asked them again since: no invitation without a decline
        was sent (or, never sent, made) after it. A decline from before
        the link was made does not count, because adding someone again is
        the team asking again, and sending an invitation again clears its
        own decline.

        The invitations to the session itself decide when there are any,
        and the ones to the edition in general only when there are none:
        being asked to the edition for something else says nothing about
        a session they were asked about by name. A cancelled invitation
        says nothing at all.
        """
        from .models import Invitation

        invitations = Invitation.objects.filter(
            presenter=models.OuterRef("presenter"), cancelled_at__isnull=True
        )
        to_the_session = invitations.filter(session=models.OuterRef("session"))
        to_the_edition = invitations.filter(session__isnull=True)

        def latest_decline(covering):
            return models.Subquery(
                covering.filter(declined_at__isnull=False)
                .order_by("-declined_at")
                .values("declined_at")[:1]
            )

        def latest_ask(covering):
            return models.Subquery(
                covering.filter(declined_at__isnull=True)
                .annotate(asked_at=Coalesce("sent_at", "creation_date"))
                .order_by("-asked_at")
                .values("asked_at")[:1]
            )

        def of_the_covering(read):
            return models.Case(
                models.When(models.Exists(to_the_session), then=read(to_the_session)),
                default=read(to_the_edition),
            )

        return (
            self.filter(withdrew_at__isnull=True)
            .annotate(
                latest_decline=of_the_covering(latest_decline),
                asked_since=of_the_covering(latest_ask),
            )
            .filter(
                models.Q(confirmed_at__isnull=False)
                | models.Q(latest_decline__isnull=True)
                | models.Q(latest_decline__lt=models.F("creation_date"))
                | models.Q(asked_since__gt=models.F("latest_decline"))
            )
        )


class ProposalQuerySet(models.QuerySet):
    def presented_by(self, user):
        """Proposals this account is a presenter on: the ones they sent, and
        the ones someone else sent that they are still on as a co-presenter
        (see ``SessionPresenterQuerySet.still_on``).

        Reading and editing a proposal are open to all of them. Withdrawing
        and sending again stay with the proposer, which is why those two
        look the proposal up by ``presenter__user`` instead.

        The co-presenter side is a subquery rather than a join, so a
        proposal comes back once however many links match, and the lookup
        stays cheap enough for the navbar to ask on every page.
        """
        from .models import SessionPresenter

        still_on = SessionPresenter.objects.filter(
            session=models.OuterRef("session"), presenter__user=user
        ).still_on()
        return self.filter(models.Q(presenter__user=user) | models.Exists(still_on))
