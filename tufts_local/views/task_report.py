# SPDX-FileCopyrightText: (C) 2026 Tufts Technology Services (TTS)
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""
The task report: django-q's tasks, grouped into runs (task_runs.py), with what's in flight and the
schedules still to run above them.

Every filter matches whole runs: a run is listed if any task in it matches, and listed whole, so a
failure deep inside a run shows on its row. "Every task, one per row" (show=tasks) is the flat list
for when the folding gets in the way. The counts by period count tasks, in both.
"""

import ast
import datetime
import logging
from dataclasses import dataclass
from urllib.parse import urlencode

from coldfront_utils.task_context import checks as task_checks
from coldfront_utils.task_context import markers as task_markers
from django.contrib.auth.decorators import login_required, user_passes_test
from django.core.paginator import Paginator
from django.db.models import Count, Q
from django.template.defaultfilters import pluralize
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET
from django_q.models import Schedule, Task

from tufts_local.forms import TaskFilterForm
from tufts_local.queue_health import get_task_queue_health
from tufts_local.task_failures import (
    exclude_ignored,
    failures_between,
    ignore_rules,
    is_ignored,
    recent_window_hours,
)
from tufts_local.task_results import with_raw_pickles
from tufts_local.task_runs import (
    Run,
    RunRow,
    decode_runs,
    decode_task,
    in_flight_runs,
    load_runs,
    markers_without_rows,
    matches_search,
    runs_containing,
    top_level_tasks,
    with_acknowledgements,
)

logger = logging.getLogger(__name__)

# runs a page in the runs view, tasks a page in the flat list
TASKS_PER_PAGE = 50

# The three outcomes a finished task can be in, as (aggregate name, label), for the counts by
# period. django-q records only a boolean, so 'Acknowledged' is this app's own third state: a
# failure someone has signed off (models.TaskAcknowledgement). Counting it apart keeps 'Failed'
# meaning what the task failure alerts count -- failures nobody has dealt with yet -- so the
# counts explain the alerts instead of contradicting them.
STATUS_LABELS = (("succeeded", "Succeeded"), ("failed", "Failed"), ("acknowledged", "Acknowledged"))
# how often the page polls itself for fresh rows; the template reads this too
REFRESH_SECONDS = 5

STARTED_WINDOWS = {
    "24h": datetime.timedelta(hours=24),
    "7d": datetime.timedelta(days=7),
    "30d": datetime.timedelta(days=30),
    "any": None,
}
DEFAULT_STARTED = "24h"
DEFAULT_SHOW = "runs"

# the states a finished task can be found by; a run has one if any task in it does
TASK_STATES = {
    "acknowledged": Q(success=False, acknowledgement__isnull=False),
    "success": Q(success=True),
    "failed": Q(success=False),
    "unacknowledged": Q(success=False, acknowledgement__isnull=True),
}
# the states only a run still going can be in: the Started window doesn't apply to them
CURRENT_STATES = ("in_flight", "waiting")
# the states a run is in by a failure it holds
FAILURE_STATES = ("failed", "unacknowledged", "acknowledged")


@dataclass(frozen=True)
class ReportFilters:
    search: str = ""
    plugin: str = ""
    started: str = DEFAULT_STARTED
    state: str = ""
    show: str = DEFAULT_SHOW

    @classmethod
    def from_query(cls, query, default_started=DEFAULT_STARTED, plugins=()):
        """The form and the filters it asks for."""
        form = TaskFilterForm(query or None, plugins=plugins)
        if not form.is_bound:
            return form, cls(started=default_started)
        # an invalid field is shown with its error and left out; the valid ones still apply
        form.is_valid()
        data = form.cleaned_data
        return form, cls(
            search=data.get("search", ""),
            plugin=data.get("plugin", ""),
            started=data.get("started") or default_started,
            state=data.get("state", ""),
            show=data.get("show") or DEFAULT_SHOW,
        )

    def query_parameters(self):
        """The filters that differ from the page's defaults, for its links and its poll."""
        parameters = {
            "search": self.search,
            "plugin": self.plugin,
            "started": "" if self.started == DEFAULT_STARTED else self.started,
            "state": self.state,
            "show": "" if self.show == DEFAULT_SHOW else self.show,
        }
        return {name: value for name, value in parameters.items() if value}

    def task_filter(self):
        """Search and plugin, as a filter on Task rows."""
        found = Q()
        if self.search:
            found &= Q(name__icontains=self.search) | Q(func__icontains=self.search)
        if self.plugin:
            found &= Q(func__startswith=f"{self.plugin}.")
        return found

    def since(self, now):
        window = STARTED_WINDOWS.get(self.started)
        return now - window if window and self.state not in CURRENT_STATES else None

    def matching_tasks(self, now):
        """The Task rows the search, plugin and Started window find."""
        tasks = Task.objects.filter(self.task_filter())
        since = self.since(now)
        return tasks.filter(started__gte=since) if since else tasks


def _parse_kwargs(raw):
    """
    Parse a Schedule.kwargs string, or return None if neither syntax applies.

    Mirrors django_q.scheduler, which accepts two spellings in that TextField: a dict
    repr ("{'q_options': {...}}", what schedule() writes) and bare keyword arguments
    ("timeout=600", what the admin form and hand-made schedules use). Only supporting
    the first meant every schedule written the second way logged a parse warning.
    """
    try:
        return ast.literal_eval(raw)
    except (ValueError, SyntaxError):
        pass
    try:
        keywords = ast.parse(f"f({raw})").body[0].value.keywords
        return {kw.arg: ast.literal_eval(kw.value) for kw in keywords}
    except (ValueError, SyntaxError, AttributeError, IndexError):
        return None


def _q_options(schedule):
    """
    Return the q_options dict a schedule was created with.

    django_q's Schedule model has no name/group columns of its own: anything passed as
    q_options to schedule() is stored inside the kwargs TextField, and parsed back out
    when the scheduler runs it.
    """
    if not schedule.kwargs:
        return {}
    kwargs = _parse_kwargs(schedule.kwargs)
    if kwargs is None:
        logger.debug(f"Could not parse kwargs for schedule {schedule.id}: {schedule.kwargs}")
        return {}
    options = kwargs.get("q_options", {}) if isinstance(kwargs, dict) else {}
    return options if isinstance(options, dict) else {}


def _schedules():
    """Every schedule still to run, with the q_options it was made with. repeats=0 is exhausted."""
    return [(schedule, _q_options(schedule)) for schedule in Schedule.objects.exclude(repeats=0)]


def _waiting_retries(schedules, markers=()):
    """The one-off schedules whose group is a task's id: @reschedulable retries, waiting to run.

    The task can still be running, with no row yet but a marker: a retry is scheduled from inside it.
    """
    one_offs = [
        (schedule, options)
        for schedule, options in schedules
        if schedule.schedule_type == Schedule.ONCE and options.get("group")
    ]
    groups = {options["group"] for _schedule, options in one_offs}
    task_ids = set(Task.objects.filter(id__in=groups).values_list("id", flat=True)) if groups else set()
    task_ids |= groups & {marker["id"] for marker in markers}
    return [
        {
            "schedule_id": schedule.id,
            "group": options["group"],
            "func": schedule.func,
            "name": options.get("task_name") or schedule.name or "",
            "next_run": schedule.next_run,
        }
        for schedule, options in one_offs
        if options["group"] in task_ids
    ]


def _last_run_statuses(schedules):
    """Map schedule.task (last spawned task id) -> that Task, in a single query."""
    task_ids = [s.task for s in schedules if s.task]
    if not task_ids:
        return {}
    return {t.id: t for t in Task.objects.filter(id__in=task_ids)}


def _schedule_rows(schedules, retries, filters, ignored):
    """The schedules section: every schedule but the waiting retries, which are shown in their runs.

    The flat list shows no runs, so there the retries stay, and are all "Waiting to retry" lists.
    Otherwise a schedule hasn't run, so is in none of the states.
    """
    retry_ids = {retry["schedule_id"] for retry in retries}
    if filters.show == "tasks" and filters.state == "waiting":
        schedules = [(schedule, options) for schedule, options in schedules if schedule.id in retry_ids]
    elif filters.state:
        return []
    elif filters.show != "tasks":
        schedules = [(schedule, options) for schedule, options in schedules if schedule.id not in retry_ids]
    last_runs = _last_run_statuses([schedule for schedule, _options in schedules])
    rows = []
    for schedule, options in schedules:
        row_name = schedule.name or options.get("task_name") or ""
        row_group = options.get("group") or ""
        if not matches_search(row_name, schedule.func, filters.search, filters.plugin):
            continue
        if is_ignored(row_name, row_group, *ignored):
            continue
        rows.append(
            {
                "name": row_name,
                "group": row_group,
                "func": schedule.func,
                "when": schedule.next_run,
                "detail": schedule.get_schedule_type_display(),
                "repeats": schedule.repeats,
                "last_run": last_runs.get(schedule.task),
            }
        )
    rows.sort(key=lambda row: (row["when"] is None, row["when"]))
    return rows


def _run_keys_holding(groups):
    """The keys of the runs that hold a task queued in one of these groups: a task's id or a headless run's."""
    groups = set(groups)
    keys = set(runs_containing(Task.objects.filter(id__in=groups)).values_list("run_key", flat=True))
    # a group with rows of its own; a category name among them is harmless, as no run has it as a key
    return keys | set(Task.objects.filter(group__in=groups).values_list("group", flat=True).distinct())


def _keys_above_markers(keys, markers):
    """These run keys, with each that is a marker's id swapped for the run holding that marker.

    A finished task queued by one still queued or running has no parent row, so walking up from it
    stops at that task's id. The markers say where the walk goes on: up their groups to a task with a
    row, or a chain. A marker with nothing above it heads a run in flight, so its key is dropped.
    """
    by_id = {marker["id"]: marker for marker in markers}
    # the run above can itself stop at a marker, when tasks still going are nested more than once
    keys = set(keys)
    while keys & set(by_id):
        above = set()
        for key in keys & set(by_id):
            group, seen = by_id[key].get("group"), set()
            while group in by_id and group not in seen:
                seen.add(group)
                group = by_id[group].get("group")
            if group:
                above.add(group)
        keys = (keys - set(by_id)) | (_run_keys_holding(above) if above else set())
    return keys


def _candidate_keys(filters, now, markers, retries):
    """The keys of the runs the filters might show, for _shows_run to decide on.

    The database narrows: runs with a task started in the window, holding a task the search and
    plugin find, and, for a failure state, holding such a failure. A run still going (a task queued,
    running or waiting to retry) is always a candidate, whatever the window, since what's going on in
    it is shown nowhere else.
    """
    since = filters.since(now)
    candidates = runs_containing(Task.objects.filter(started__gte=since)) if since else top_level_tasks()
    if filters.search or filters.plugin:
        found = runs_containing(Task.objects.filter(filters.task_filter()))
        candidates = candidates.filter(run_key__in=found.values("run_key"))
    if filters.state in FAILURE_STATES:
        failures = runs_containing(Task.objects.filter(TASK_STATES[filters.state]))
        candidates = candidates.filter(run_key__in=failures.values("run_key"))
    if filters.state in CURRENT_STATES:
        candidates = candidates.none()
    keys = set(candidates.values_list("run_key", flat=True))
    keys |= _run_keys_holding(
        {marker["group"] for marker in markers if marker.get("group")} | {retry["group"] for retry in retries}
    )
    return _keys_above_markers(keys, markers)


def _shows_run(run, filters, ignored):
    """Whether the filters show this run, decided on its rows: the ones the page draws.

    A task in it has to match the search and plugin, and the run has to be in the state. On the
    report a failure is a failure, ignored or not, so a filter agrees with the row's badge; only the
    alerts leave ignored failures out. An ignore rule hides a run when its top task matches, unless
    the run holds a failure the alerts count (unacknowledged, and not ignored itself).
    """
    if not run.matches_search(filters.search, filters.plugin):
        return False
    failures = [row for row in run.rows if row.task is not None and not row.task.success]
    state = filters.state
    if state == "failed" and not failures:
        return False
    if state == "unacknowledged" and not any(row.unacknowledged for row in failures):
        return False
    if state == "acknowledged" and all(row.unacknowledged for row in failures):
        return False
    if state == "success" and (failures or any(row.task is None for row in run.rows)):
        return False
    if state == "in_flight" and not any(row.marker is not None for row in run.rows):
        return False
    if state == "waiting" and not any(row.retry is not None for row in run.rows):
        return False
    if is_ignored(run.first.name, run.first.group, *ignored):
        return any(row.unacknowledged and not is_ignored(row.task.name, row.task.group, *ignored) for row in failures)
    return True


def _matching_flat_tasks(filters, now, ignored):
    """The flat list's tasks: those the filters find themselves, not their runs.

    An ignore rule hides the tasks that went fine: a failure is a failure on the report, as in the runs.
    """
    return _tasks_in_state(_failures_and_unignored(filters.matching_tasks(now), ignored), filters.state)


def _failures_and_unignored(tasks, ignored):
    """These tasks less those an ignore rule covers that went fine: a failure is a failure on the report."""
    return tasks.filter(Q(id__in=exclude_ignored(tasks, *ignored).values("id")) | Q(success=False))


def _tasks_in_state(tasks, state):
    """Those of these tasks in the state; none for a state only a task still going is in."""
    if state in CURRENT_STATES:
        return tasks.none()
    return tasks.filter(TASK_STATES[state]) if state else tasks


def _status_counts(tasks):
    """
    How many of these tasks ended each way, counted in the database.

    Every status is always present, including at zero: 'Failed 0' is the answer someone
    scanning the counts is looking for, and a missing column doesn't give it to them.
    """
    counts = tasks.aggregate(
        succeeded=Count("id", filter=Q(success=True)),
        failed=Count("id", filter=Q(success=False, acknowledgement__isnull=True)),
        acknowledged=Count("id", filter=Q(success=False, acknowledgement__isnull=False)),
    )
    return [{"status": label, "count": counts[key]} for key, label in STATUS_LABELS]


def _count_periods(tasks, now):
    """
    The counts table: the tasks split at one clock reading, recent_window_hours() back.

    Split at a single instant, the two periods partition the tasks exactly: none lands in both
    and none in neither. The recent one is the window the critical failure alert watches.
    """
    hours = recent_window_hours()
    boundary = now - datetime.timedelta(hours=hours)
    periods = []
    for label, since, until, period_tasks in (
        (f"Last {hours} hour{pluralize(hours)}", boundary, None, tasks.filter(stopped__gte=boundary)),
        ("Earlier", None, boundary, tasks.filter(stopped__lt=boundary)),
    ):
        counts = _status_counts(period_tasks)
        periods.append(
            {
                "label": label,
                "since": since,
                "until": until,
                "counts": counts,
                "total": sum(count["count"] for count in counts),
            }
        )
    return periods


def _counted_tasks(filters, ignored):
    """The tasks the counts by period count: the search, plugin and state, but not the Started
    window, since the periods are a split of time of their own. Ignored failures count, as they're listed."""
    tasks = Task.objects.filter(filters.task_filter())
    return _tasks_in_state(_failures_and_unignored(tasks, ignored), filters.state)


def _plugins():
    """The plugins with tasks, from the first part of each function's path, for the Plugin filter."""
    return sorted({func.split(".", 1)[0] for func in Task.objects.order_by().values_list("func", flat=True).distinct()})


def _may_view(user):
    """
    Who the task pages are for: superusers and staff alike.

    Defined once, here, because the acknowledgement views share it, and the report links to
    them -- a link its audience can't follow is worse than none.
    """
    return user.is_superuser or user.is_staff


@login_required
@require_GET
@user_passes_test(_may_view)
def task_report(request):
    """
    View of django-q2 tasks: what is in flight, what is scheduled, and what has run, grouped into runs.
    """
    form, filters = ReportFilters.from_query(request.GET, plugins=() if request.htmx else _plugins())
    now = timezone.now()
    ignored = ignore_rules()
    schedules = _schedules()
    markers = markers_without_rows(task_markers.tasks_in_flight())
    retries = _waiting_retries(schedules, markers)

    if filters.show == "tasks":
        # every task one per row: each task still going is a row of its own in In flight, as no runs
        # are shown
        flying = [Run(key=marker["id"], headless=False, rows=[RunRow(0, marker=marker)]) for marker in markers]
        tasks = with_acknowledgements(_matching_flat_tasks(filters, now, ignored)).order_by("-stopped")
        page_obj = Paginator(with_raw_pickles(tasks), TASKS_PER_PAGE).get_page(request.GET.get("page"))
        # a list, so the summary set on each task here is the one the template reads
        page_obj.object_list = [decode_task(task) for task in page_obj.object_list]
    else:
        # what's still going and started a run of its own; its finished tasks wait with it, not in Runs
        flying = in_flight_runs(markers, waiting=retries)
        # decided on the runs themselves, loaded without their pickled columns; then the page's tasks
        # are decoded, to draw
        candidates = load_runs(_candidate_keys(filters, now, markers, retries), markers, retries, decode=False)
        runs = [run for run in candidates if _shows_run(run, filters, ignored)]
        runs.sort(key=lambda run: (-run.started.timestamp(), run.key))
        page_obj = Paginator(runs, TASKS_PER_PAGE).get_page(request.GET.get("page"))
        page_obj.object_list = decode_runs(page_obj.object_list)

    # the filters that differ from the defaults, for the page links, the poll and the Ack forms
    parameters = urlencode(filters.query_parameters())
    filter_prefix = f"{parameters}&" if parameters else ""

    # htmx polls this same view and swaps in just the tables, leaving the filter inputs alone
    template = "_task_tables.html" if request.htmx else "task_report.html"

    # "Acknowledge all": every unacknowledged failure, whatever the filters, as the alerts' button
    # does. As of this page load: it sits outside the polled tables, and a failure that arrives
    # later shouldn't be acknowledged by a count nobody saw. A run's Ack sends the same time, and the
    # server works out the run's failures up to it.
    before = {"before": now.isoformat()}

    return TemplateResponse(
        request,
        f"tufts_local/{template}",
        {
            "form": form,
            "filters": filters,
            "in_flight_runs": [run for run in flying if _shows_run(run, filters, ignored)],
            "schedule_rows": _schedule_rows(schedules, retries, filters, ignored),
            "page_obj": page_obj,
            "is_paginated": page_obj.paginator.num_pages > 1,
            "run_count": page_obj.paginator.count,
            "filter_parameters": filter_prefix,
            # where an Ack button should send someone back to, for the case where htmx
            # isn't there to swap the cell in place
            "return_to": f"{filter_prefix}page={page_obj.number}",
            "refresh_seconds": REFRESH_SECONDS,
            "unacknowledged_count": 0 if request.htmx else failures_between(before=now).count(),
            "acknowledge_all_url": f"{reverse('task-acknowledge-bulk')}?{urlencode(before)}",
            "acknowledge_before": urlencode(before),
            "return_path": request.get_full_path(),
            "save_limit_warning": None if request.htmx else task_checks.save_limit_warning(),
            # checked on every poll too: the status rides back with the tables, out-of-band
            "queue_health": get_task_queue_health(),
            "poll": bool(request.htmx),
            # counted from the same filters, so the counts describe what's listed
            "periods": _count_periods(_counted_tasks(filters, ignored), now),
            "status_labels": [label for _key, label in STATUS_LABELS],
        },
    )
