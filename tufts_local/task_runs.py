# SPDX-FileCopyrightText: (C) 2026 Tufts Technology Services (TTS)
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""
django-q tasks grouped into runs, for the task report.

coldfront_utils.task_context (0.8.0) gives a task queued while another runs that task's id as its
group, and a retry the id of its first attempt. So a task's parent is the task whose id is its group,
and a task with no parent row is the top of a run. Tasks at the top that share a 32-hex group which
isn't a task id are one run with no head (a headless run): a chain's links, the nightly sync's
batches, or the children of a task whose row was deleted. Any other group, such as "starfish" or a
schedule's name, is a category, and its tasks are runs of their own.

Queued and running tasks have no row yet: they come from coldfront_utils' in-flight markers, and a
row always wins over a marker. A retry waiting to run is a one-off schedule whose group is the task
it goes beneath.
"""

import datetime
import re
from collections import defaultdict
from dataclasses import dataclass, field

from django.db.models import Case, CharField, Exists, F, OuterRef, Q, When
from django_q.models import Task

from tufts_local.task_results import PICKLED_FIELDS, result_message, unpickled, with_raw_pickles

# a headless run's group: what django-q's uuid() and coldfront_utils' groups look like
HEADLESS_GROUP_PATTERN = r"^[0-9a-f]{32}$"
_HEADLESS_GROUP = re.compile(HEADLESS_GROUP_PATTERN)

# how far up or down a walk goes before giving up: real runs are a few levels deep, and a loop of
# groups (which task_context can't make) mustn't spin forever
MAX_DEPTH = 20

# the order a run's status is chosen in: the first that any of its rows is in
RUN_STATUS_ORDER = ("failed", "running", "queued", "waiting")


def task_state(task: Task) -> str:
    """The task's state: success, failed, or waited (a success that only scheduled a retry)."""
    if not task.success:
        return "failed"
    result = task.result
    if isinstance(result, dict) and str(result.get("message", "")).startswith("scheduled:"):
        return "waited"
    return "success"


def _run_key():
    # a top-level task heads its own run, unless its group is a headless run's
    return Case(When(group__regex=HEADLESS_GROUP_PATTERN, then=F("group")), default=F("id"), output_field=CharField())


def top_level_tasks(tasks=None):
    """The rows of `tasks` (every task by default) with no parent row, each annotated with its run_key."""
    tasks = Task.objects.all() if tasks is None else tasks
    return tasks.annotate(run_key=_run_key()).filter(~Exists(Task.objects.filter(id=OuterRef("group"))))


def runs_containing(tasks):
    """The top-level rows of the runs any of `tasks` belong to, annotated with run_key.

    Walks up from the tasks to the top of their runs, one query per level.
    """
    in_runs = Q(run_key__in=top_level_tasks(tasks).values("run_key"))
    level = tasks
    for _ in range(MAX_DEPTH):
        level = Task.objects.filter(id__in=level.values("group"))
        if not level.exists():
            break
        in_runs |= Q(run_key__in=top_level_tasks(level).values("run_key"))
    return top_level_tasks().filter(in_runs)


def _parse_time(value):
    return datetime.datetime.fromisoformat(value) if isinstance(value, str) else value


@dataclass
class RunRow:
    """One line of a run: a finished task, a queued or running one (a marker), or a waiting retry."""

    depth: int
    task: Task | None = None
    marker: dict | None = None
    retry: dict | None = None

    @property
    def state(self):
        if self.task is not None:
            return task_state(self.task)
        if self.marker is not None:
            return self.marker["state"]
        return "waiting"

    @property
    def func(self):
        return self.task.func if self.task is not None else (self.marker or self.retry)["func"]

    @property
    def name(self):
        return self.task.name if self.task is not None else (self.marker or self.retry)["name"]

    @property
    def started(self):
        if self.task is not None:
            return self.task.started
        if self.marker is not None:
            return _parse_time(self.marker.get("started") or self.marker.get("queued"))
        return None

    @property
    def message(self):
        return getattr(self.task, "result_message", "") if self.task is not None else ""

    @property
    def acting_user(self):
        """Who queued it: in a finished task's result, a failure's traceback leaves it out."""
        if self.task is not None:
            result = self.task.result
            return result.get("acting_user") if self.task.success and isinstance(result, dict) else None
        if self.marker is not None:
            return self.marker.get("acting_user")
        return None

    @property
    def unacknowledged(self):
        return self.task is not None and not self.task.success and getattr(self.task, "acknowledgement", None) is None


@dataclass
class Run:
    key: str
    headless: bool
    rows: list[RunRow] = field(default_factory=list)

    @property
    def status(self):
        states = {row.state for row in self.rows}
        return next((status for status in RUN_STATUS_ORDER if status in states), "success")

    @property
    def task_count(self):
        return sum(1 for row in self.rows if row.retry is None)

    @property
    def unacknowledged(self):
        return sum(1 for row in self.rows if row.unacknowledged)

    @property
    def first(self):
        return self.rows[0]

    @property
    def message(self):
        if self.headless:
            links = [row for row in self.rows if row.depth == 0 and row.task is not None]
            return links[-1].message if links else ""
        return self.first.message

    @property
    def started(self):
        return self.first.started

    @property
    def duration(self):
        stops = [row.task.stopped for row in self.rows if row.task is not None and row.task.stopped]
        return max(stops) - self.started if stops and self.started else None

    @property
    def acting_user(self):
        return self.first.acting_user


def _decoded(tasks):
    """The tasks, fetched with their pickled columns decoded where an unreadable one can be seen."""
    tasks = list(with_raw_pickles(tasks.select_related("acknowledgement")))
    for task in tasks:
        for name in PICKLED_FIELDS:
            setattr(task, name, unpickled(task, name))
        task.result_message = result_message(task.result)
    return tasks


def _children_by_group(parent_ids):
    """The rows beneath these tasks, all the way down, by the id of the task each was queued in."""
    children = defaultdict(list)
    seen = set(parent_ids)
    level = list(parent_ids)
    for _ in range(MAX_DEPTH):
        if not level:
            break
        found = [task for task in _decoded(Task.objects.filter(group__in=level)) if task.id not in seen]
        for task in found:
            children[task.group].append(task)
            seen.add(task.id)
        level = [task.id for task in found]
    return children


def _by_group(items):
    grouped = defaultdict(list)
    for item in items:
        if item.get("group"):
            grouped[item["group"]].append(item)
    return grouped


class _RunBuilder:
    """Lays out rows in tree order: beneath each task, its finished children, then markers, then retries."""

    def __init__(self, children, markers, waiting):
        self.children = children
        self.markers = _by_group(markers)
        self.waiting = _by_group(waiting)

    def add_task(self, rows, task, depth):
        rows.append(RunRow(depth, task=task))
        self.add_beneath(rows, task.id, depth + 1)

    def add_marker(self, rows, marker, depth):
        rows.append(RunRow(depth, marker=marker))
        self.add_beneath(rows, marker["id"], depth + 1)

    def add_beneath(self, rows, parent_id, depth):
        if depth > MAX_DEPTH:
            return
        for task in sorted(self.children.get(parent_id, ()), key=lambda child: child.started):
            self.add_task(rows, task, depth)
        for marker in sorted(self.markers.get(parent_id, ()), key=lambda child: child.get("queued") or ""):
            self.add_marker(rows, marker, depth)
        for retry in sorted(self.waiting.get(parent_id, ()), key=lambda child: child["next_run"]):
            rows.append(RunRow(depth, retry=retry))


def load_runs(run_keys, markers=(), waiting=()) -> list[Run]:
    """The runs with these keys, in the order given, each with its rows in tree order.

    `markers` are coldfront_utils' in-flight markers without a row; each goes beneath the task it was
    queued in. `waiting` are retries waiting to run, as dicts with "group", "func", "name" and
    "next_run"; each goes beneath the task its group names. Walks down one query per level.
    """
    run_keys = list(run_keys)
    tops = defaultdict(list)
    for task in _decoded(top_level_tasks().filter(run_key__in=run_keys)):
        tops[task.run_key].append(task)
    builder = _RunBuilder(_children_by_group([task.id for heads in tops.values() for task in heads]), markers, waiting)
    runs = []
    for key in run_keys:
        heads = sorted(tops.get(key, ()), key=lambda task: task.started)
        if not heads:
            continue
        run = Run(key=key, headless=heads[0].id != key)
        for task in heads:
            builder.add_task(run.rows, task, 0)
        if run.headless:
            # a link still running sits beside the finished ones
            builder.add_beneath(run.rows, key, 0)
        runs.append(run)
    return runs


def markers_without_rows(markers) -> list[dict]:
    """The markers whose task has no row yet: a row always wins over a marker."""
    markers = list(markers)
    if not markers:
        return []
    with_rows = set(Task.objects.filter(id__in=[marker["id"] for marker in markers]).values_list("id", flat=True))
    return [marker for marker in markers if marker["id"] not in with_rows]


def in_flight_runs(markers) -> list[Run]:
    """Runs whose top task is still queued or running, so has no row yet, oldest first.

    Each holds the marker, the markers queued beneath it, and the rows of its finished children.
    A marker queued inside a task with a row, or in a headless run that has rows, belongs to that run
    instead (load_runs).
    """
    markers = list(markers)
    if not markers:
        return []
    marker_ids = {marker["id"] for marker in markers}
    groups = {marker["group"] for marker in markers if marker.get("group")} - marker_ids
    task_ids = set(Task.objects.filter(id__in=groups).values_list("id", flat=True))
    headless_groups = [group for group in groups - task_ids if _HEADLESS_GROUP.match(group)]
    with_runs = task_ids | set(
        Task.objects.filter(group__in=headless_groups).values_list("group", flat=True).distinct()
    )
    roots = [
        marker for marker in markers if marker.get("group") not in marker_ids and marker.get("group") not in with_runs
    ]
    builder = _RunBuilder(_children_by_group(marker_ids), markers, ())
    runs = []
    for root in sorted(roots, key=lambda marker: marker.get("queued") or ""):
        run = Run(key=root["id"], headless=False)
        builder.add_marker(run.rows, root, 0)
        runs.append(run)
    return runs
