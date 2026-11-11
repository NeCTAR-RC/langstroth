from datetime import timedelta

from icalendar import Calendar, Event

from django.contrib.auth import mixins
from django.core.exceptions import BadRequest
from django.core.paginator import Paginator
from django.db import transaction
from django.http import HttpResponse
from django import shortcuts
from django.urls import reverse
from django.utils import timezone
from django.views.generic import DetailView
from django.views.generic.edit import CreateView, FormView

from langstroth.announcements import filters
from langstroth.announcements import forms
from langstroth.announcements import models


def outage_calendar(request):
    cal = Calendar()
    cal.add('prodid', '-//ARDC Nectar Research Cloud//Status//EN')
    cal.add('version', '2.0')
    cal.add('x-wr-calname', 'ARDC Nectar Research Cloud Status')
    cal.add(
        'x-wr-caldesc',
        'Service announcements for the ARDC Nectar Research Cloud',
    )

    # Only include the last 1 year of events. News is not a calendar
    # event, so the feed carries outages and notices only.
    cutoff = timezone.now() - timedelta(days=365)
    outages = (
        models.Announcement.objects.filter(start__gte=cutoff)
        .exclude(category=models.Category.NEWS)
        .prefetch_related('updates')
        .order_by('-start')
    )

    for outage in outages:
        url = request.build_absolute_uri(outage.get_absolute_url())
        event = Event()
        event.add('uid', f'outage-{outage.pk}@rc.nectar.org.au')
        event.add('dtstart', outage.start)
        event.add('dtstamp', outage.modification_time)
        event.add('last-modified', outage.modification_time)

        dtend = outage.end or outage.planned_end
        if dtend:
            event.add('dtend', dtend)

        # Subscribed-calendar clients (Google, Outlook) largely ignore
        # STATUS:CANCELLED in a feed and render the event as normal, so
        # also flag the cancellation in the title and show it as free.
        if outage.cancelled:
            event.add('summary', f'Cancelled: {outage.title}')
            event.add('status', 'CANCELLED')
            event.add('transp', 'TRANSPARENT')
        else:
            event.add('summary', outage.title)
            event.add('status', 'CONFIRMED')

        description = outage.description
        for update in outage.visible_updates:
            dt_str = update.time.strftime('%Y-%m-%d %H:%M UTC')
            description += (
                f'\n\n[{dt_str}] {update.status_display}: {update.content}'
            )
        event.add('description', description)
        event.add('url', url)
        # Most clients don't display URL, but do render LOCATION (and
        # usually make a link clickable there).
        event.add('location', url)
        cal.add_component(event)

    response = HttpResponse(
        cal.to_ical(),
        content_type='text/calendar; charset=utf-8',
    )
    response['Content-Disposition'] = (
        'attachment; filename="nectar-status.ics"'
    )
    return response


def _hide_unpublished_news(queryset):
    # A future `start` on news is a scheduled publication (an
    # embargo); it must not be visible on public surfaces until then.
    return queryset.exclude(
        category=models.Category.NEWS, start__gt=timezone.now()
    )


def index_page(request):
    # `status_display` reads `latest_update`, which iterates
    # self.updates.all() -- prefetch keeps it O(1) queries per page
    # instead of O(n).
    f = filters.AnnouncementFilters(
        request.GET,
        queryset=_hide_unpublished_news(
            models.Announcement.objects.prefetch_related('updates')
        ),
    )
    paginator = Paginator(f.qs, 20)
    # get_page() absorbs invalid and out-of-range page numbers. The
    # auto-submitting filter form carries no `page` input, so changing
    # a filter naturally resets to page 1.
    page_obj = paginator.get_page(request.GET.get('page'))
    context = {
        "title": "Service Announcements",
        "tagline": "",
        "filter": f,
        "page_obj": page_obj,
        # Computed here because the template can't pass arguments;
        # yields page numbers with Paginator.ELLIPSIS gaps, matching
        # the theme's numeric page-button styling.
        "elided_page_range": paginator.get_elided_page_range(
            page_obj.number, on_each_side=2, on_ends=1
        ),
    }
    return shortcuts.render(request, "announcements/list.html", context)


class BaseDetailView(DetailView):
    # DetailView derives the default context name from the model class
    # name; keep the templates' `outage` variable across the
    # Outage -> Announcement rename.
    context_object_name = "outage"
    title = ""

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = self.title
        return context


class BaseCreateView(
    mixins.UserPassesTestMixin, mixins.AccessMixin, CreateView
):
    title = ""

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = self.title
        return context

    def test_func(self):
        return self.request.user.is_staff


class OutageDetailView(BaseDetailView):
    template_name = "announcements/detail.html"
    title = "Announcement Details"

    def get_queryset(self):
        # Staff can preview scheduled (embargoed) news -- the create
        # flow redirects here; everyone else 404s until publication.
        queryset = models.Announcement.objects.all()
        if self.request.user.is_staff:
            return queryset
        return _hide_unpublished_news(queryset)


class OutageCreateView(BaseCreateView):
    """Create an outage announcement.

    Whether the outage is "scheduled" or "unscheduled" is decided from
    the submitted start time -- there is no separate workflow.
    """

    model = models.Announcement
    form_class = forms.OutageForm
    template_name = "announcements/create.html"
    title = "Create Outage Announcement"

    def form_valid(self, form):
        form.instance.created_by = self.request.user
        return super().form_valid(form)

    def get_success_url(self):
        return reverse('announcements:detail', args=[self.object.id])


class NoticeCreateView(OutageCreateView):
    """Create a hazard or security notice.

    The category comes from the form (NoticeForm), which stamps it on
    the instance before validation.
    """

    form_class = forms.NoticeForm
    template_name = "announcements/create_notice.html"
    title = "Create Notice"


class NewsCreateView(OutageCreateView):
    """Create a news item (lifecycle-free post)."""

    form_class = forms.NewsForm
    template_name = "announcements/create_news.html"
    title = "Create News Item"


class BaseUpdateCreateView(BaseCreateView):
    model = models.AnnouncementUpdate
    form_class = forms.OutageUpdateForm
    title = "Outage Announcement Update"

    def setup(self, request, *args, **kwargs):
        self.pk = kwargs.pop('pk')
        return super().setup(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if self.get_outage().category == models.Category.NOTICE:
            context['title'] = "Notice Update"
        return context

    def get(self, request, **kwargs):
        self.check_state()
        return super().get(request, **kwargs)

    def post(self, request, **kwargs):
        self.check_state()
        return super().post(request, **kwargs)

    def get_outage(self):
        return models.Announcement.objects.get(pk=self.pk)

    def form_valid(self, form):
        form.instance.outage = self.get_outage()
        form.instance.created_by = self.request.user
        return super().form_valid(form)

    def check_state(self):
        pass


class UpdateOutageView(BaseUpdateCreateView):
    """Add an update to an outage that is in progress."""

    template_name = "announcements/add_update.html"

    def get_success_url(self):
        return reverse('announcements:detail', args=[self.pk])

    def get_initial(self):
        outage = self.get_outage()
        latest = outage.latest_update
        if latest is None:
            next_status = models.INVESTIGATING
        else:
            # Stay on the current status if there's no defined
            # progression (e.g. FIXED -- the operator should end the
            # outage rather than pick another update status).
            next_status = models.STATUS_TRANSITIONS.get(
                latest.status, latest.status
            )
        return {
            "outage": outage,
            "time": timezone.now(),
            "status": next_status,
        }

    def form_valid(self, form):
        # Lock the outage row for the duration of the write so two
        # operators racing to update / reopen don't end up clobbering
        # each other's modified_by / end state.
        with transaction.atomic():
            outage = models.Announcement.objects.select_for_update().get(
                pk=self.pk
            )
            if (
                outage.category == models.Category.NEWS
                or outage.cancelled
                or outage.start > timezone.now()
            ):
                raise BadRequest(
                    f"Announcement {self.pk} in wrong state for update."
                )
            # If the operator is reopening a resolved outage, clear `end`.
            if (
                form.cleaned_data.get('status') == models.PROGRESSING
                and outage.end
            ):
                outage.end = None
                outage.modified_by = self.request.user
                outage.save()
            return super().form_valid(form)

    def check_state(self):
        # News is lifecycle-free: no updates, ever.
        outage = self.get_outage()
        if (
            outage.category == models.Category.NEWS
            or outage.cancelled
            or outage.start > timezone.now()
        ):
            raise BadRequest(
                f"Announcement {self.pk} in wrong state for update."
            )


class EndOutageView(mixins.UserPassesTestMixin, mixins.AccessMixin, FormView):
    """End an in-progress outage by stamping `outage.end`."""

    template_name = "announcements/end.html"
    form_class = forms.OutageEndForm
    title = "End Outage Announcement"

    def setup(self, request, *args, **kwargs):
        self.pk = kwargs.pop('pk')
        return super().setup(request, *args, **kwargs)

    def get(self, request, **kwargs):
        self.check_state()
        return super().get(request, **kwargs)

    def post(self, request, **kwargs):
        self.check_state()
        return super().post(request, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        outage = self.get_outage()
        context['title'] = (
            "End Notice"
            if outage.category == models.Category.NOTICE
            else self.title
        )
        context['outage'] = outage
        return context

    def get_success_url(self):
        return reverse('announcements:detail', args=[self.pk])

    def get_outage(self):
        return models.Announcement.objects.get(pk=self.pk)

    def form_valid(self, form):
        now = timezone.now()
        # Lock the outage row so the state check and end-stamping are
        # atomic against a concurrent end/cancel/update.
        with transaction.atomic():
            outage = models.Announcement.objects.select_for_update().get(
                pk=self.pk
            )
            if (
                outage.category == models.Category.NEWS
                or outage.cancelled
                or outage.end is not None
                or outage.start > now
            ):
                raise BadRequest(
                    f"Announcement {self.pk} in wrong state to end."
                )
            outage.end = now
            outage.modified_by = self.request.user
            outage.save()
            content = form.cleaned_data.get('content')
            if content:
                models.AnnouncementUpdate.objects.create(
                    outage=outage,
                    time=now,
                    status=models.RESOLVED,
                    content=content,
                    created_by=self.request.user,
                )
        return super().form_valid(form)

    def check_state(self):
        # News is lifecycle-free: it has no End action.
        outage = self.get_outage()
        if (
            outage.category == models.Category.NEWS
            or outage.cancelled
            or outage.end is not None
            or outage.start > timezone.now()
        ):
            raise BadRequest(f"Announcement {self.pk} in wrong state to end.")

    def test_func(self):
        return self.request.user.is_staff


class CancelOutageView(
    mixins.UserPassesTestMixin, mixins.AccessMixin, BaseDetailView
):
    """Cancel an outage that has not yet started."""

    queryset = models.Announcement.objects.all()
    template_name = "announcements/cancel.html"
    title = "Confirm Cancellation"

    def get(self, request, **kwargs):
        self._check_state()
        return super().get(request, **kwargs)

    def post(self, request, **kwargs):
        # Lock the row so the state check and cancellation can't race
        # against a concurrent end/update.
        with transaction.atomic():
            outage = models.Announcement.objects.select_for_update().get(
                pk=kwargs['pk']
            )
            if (
                outage.category == models.Category.NEWS
                or outage.cancelled
                or outage.start <= timezone.now()
            ):
                raise BadRequest("Announcement is in wrong state to cancel.")
            outage.cancelled = True
            outage.modified_by = self.request.user
            outage.save()
        return shortcuts.redirect(reverse('announcements:list'))

    def _check_state(self):
        # Retracting a news item is admin-only (set `cancelled` there);
        # the Cancel action is for not-yet-started outages/notices.
        outage = self.get_object()
        if (
            outage.category == models.Category.NEWS
            or outage.cancelled
            or outage.start <= timezone.now()
        ):
            raise BadRequest("Announcement is in wrong state to cancel.")
        return outage

    def test_func(self):
        return self.request.user.is_staff
