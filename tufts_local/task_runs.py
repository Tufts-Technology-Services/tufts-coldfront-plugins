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
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from functools import cached_property

from django.db.models import Case, CharField, Count, Exists, F, OuterRef, Q, When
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


def tasks_in_runs(top_level):
    """Every task in the runs these top-level rows head, all the way down, one query per level."""
    in_runs = Q(id__in=top_level.values("id"))
    level = top_level
    for _ in range(MAX_DEPTH):
        level = Task.objects.filter(group__in=level.values("id"))
        if not level.exists():
            break
        in_runs |= Q(id__in=level.values("id"))
    return Task.objects.filter(in_runs)


def short_duration(seconds):
    """A duration the way the report shows it: 12.3s, 7m 12s, 31m, 2h 5m."""
    if round(seconds, 1) < 60:
        return f"{seconds:.1f}s"
    minutes, seconds = divmod(round(seconds), 60)
    if minutes < 60:
        return f"{minutes}m {seconds}s" if seconds else f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes}m" if minutes else f"{hours}h"


def task_acting_user(task):
    """Who queued a finished task, from its result: a failure's traceback doesn't record it."""
    result = task.result
    return result.get("acting_user") if task.success and isinstance(result, dict) else None


def matches_search(name, func, search="", plugin=""):
    """Whether `search` is in the name or function, and the function is `plugin`'s: the filters' test,
    which ReportFilters.task_filter puts to the database."""
    search = search.lower()
    return (search in (name or "").lower() or search in func.lower()) and (not plugin or func.startswith(f"{plugin}."))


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
            # decode_task has worked it out already, if the task was decoded
            return getattr(self.task, "state", None) or task_state(self.task)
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
    def group(self):
        """The group it was queued in: the task, run or category it belongs to."""
        return self.task.group if self.task is not None else (self.marker or self.retry).get("group")

    @property
    def node_id(self):
        """Its task id, so the rows queued in it can find it; a retry has none."""
        if self.task is not None:
            return self.task.id
        return self.marker["id"] if self.marker is not None else None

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
            return task_acting_user(self.task)
        if self.marker is not None:
            return self.marker.get("acting_user")
        return None

    @property
    def duration_label(self):
        return short_duration(self.task.time_taken()) if self.task is not None and self.task.stopped else ""

    @cached_property
    def unacknowledged(self):
        return self.task is not None and not self.task.success and getattr(self.task, "acknowledgement", None) is None


@dataclass
class Run:
    """A run and its rows, in tree order. Its summaries are worked out once, when first read: read them
    only once the rows are complete."""

    key: str
    headless: bool
    rows: list[RunRow] = field(default_factory=list)

    @cached_property
    def status(self):
        states = {row.state for row in self.rows}
        return next((status for status in RUN_STATUS_ORDER if status in states), "success")

    @property
    def task_count(self):
        return sum(1 for row in self.rows if row.retry is None)

    @property
    def unacknowledged(self):
        return sum(1 for row in self.rows if row.unacknowledged)

    @cached_property
    def unacknowledged_inside(self):
        """The unacknowledged failures that fold away beneath the run's own row."""
        return sum(1 for row in self.child_rows if row.unacknowledged)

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

    @cached_property
    def duration(self):
        stops = [row.task.stopped for row in self.rows if row.task is not None and row.task.stopped]
        return max(stops) - self.started if stops and self.started else None

    @property
    def acting_user(self):
        return self.first.acting_user

    @property
    def duration_label(self):
        return short_duration(self.duration.total_seconds()) if self.duration is not None else ""

    @cached_property
    def failed_count(self):
        return sum(1 for row in self.rows if row.state == "failed")

    @cached_property
    def link_funcs(self):
        """A headless run's links' functions, as (function, how many in a row): "f ×27, then g"."""
        funcs = []
        for row in self.rows:
            if row.depth != 0:
                continue
            if funcs and funcs[-1][0] == row.func:
                funcs[-1] = (row.func, funcs[-1][1] + 1)
            else:
                funcs.append((row.func, 1))
        return funcs

    @cached_property
    def child_rows(self):
        """The rows that fold away beneath the run's own row: all of a headless run's, else all but the first."""
        return self.rows if self.headless else self.rows[1:]

    def matches_search(self, search="", plugin=""):
        """Whether any row matches the search and plugin, as the filters ask of a task."""
        return any(matches_search(row.name, row.func, search, plugin) for row in self.rows)


def decode_task(task):
    """Decode a task fetched with with_raw_pickles, where an unreadable column can be seen, and work
    out what the page shows of it."""
    for name in PICKLED_FIELDS:
        setattr(task, name, unpickled(task, name))
    task.result_message = result_message(task.result)
    task.state = task_state(task)
    task.acting_user = task_acting_user(task)
    task.duration_label = short_duration(task.time_taken()) if task.stopped else ""
    return task


def with_acknowledgements(tasks):
    """The tasks with their acknowledgement, and who made it, in the same query."""
    return tasks.select_related("acknowledgement__acknowledged_by")


def _decoded(tasks):
    """The tasks, fetched with their pickled columns decoded."""
    return [decode_task(task) for task in with_raw_pickles(with_acknowledgements(tasks))]


def decode_runs(runs):
    """Swap the tasks of runs loaded with decode=False for decoded ones, in one query: to draw them.

    A run with a task deleted since (django-q's save limit prunes them) is left out: its undecoded
    task can't be drawn, and the next poll builds the run again from what's left.
    """
    rows = [row for run in runs for row in run.rows if row.task is not None]
    decoded = {task.id: task for task in _decoded(Task.objects.filter(id__in=[row.task.id for row in rows]))}
    whole = [run for run in runs if all(row.task is None or row.task.id in decoded for row in run.rows)]
    for run in whole:
        for row in run.rows:
            if row.task is not None:
                row.task = decoded[row.task.id]
    return whole


def _fetched(top_level, decode):
    """Every task in the runs these top-level rows head. Undecoded, the pickled columns aren't
    fetched at all: enough to decide which runs a filter shows, not to draw them."""
    tasks = tasks_in_runs(top_level)
    if decode:
        return _decoded(tasks)
    return list(with_acknowledgements(tasks).defer(*PICKLED_FIELDS))


def _parent_elsewhere(groups, tasks):
    """Those of these groups that place a task in a run not among `tasks`: a task's id, or a chain
    with links that weren't fetched."""
    groups = {group for group in groups if group}
    if not groups:
        return set()
    elsewhere = set(Task.objects.filter(id__in=groups).values_list("id", flat=True))
    chains = [group for group in groups - elsewhere if _HEADLESS_GROUP.match(group)]
    if chains:
        fetched = Counter(task.group for task in tasks)
        counts = Task.objects.filter(group__in=chains).order_by().values("group").annotate(links=Count("id"))
        elsewhere |= {row["group"] for row in counts if row["links"] > fetched[row["group"]]}
    return elsewhere


def _build_runs(tasks, markers=(), waiting=()) -> list[Run]:
    """Runs from tasks, in-flight markers and waiting retries, in memory.

    Every one is a node beneath the node its group names: a task still queued or running has no row
    but a marker, and what it queued goes beneath that. Nodes with nothing above them head a run of
    their own, or, sharing a 32-hex group that names no task, one chain (a headless run). A top
    whose group places it in a run not among these (_parent_elsewhere) is left out.
    """
    tasks = list(tasks)
    nodes = [RunRow(0, task=task) for task in tasks]
    nodes += [RunRow(0, marker=marker) for marker in markers]
    nodes += [RunRow(0, retry=retry) for retry in waiting]
    node_ids = {node.node_id for node in nodes} - {None}
    children = defaultdict(list)
    tops = []
    for node in nodes:
        if node.group in node_ids:
            children[node.group].append(node)
        elif node.retry is None:
            tops.append(node)
    elsewhere = _parent_elsewhere([top.group for top in tops], tasks)
    seen = set()

    def add_node_rows(rows, node, depth):
        if node.node_id in seen:
            # a loop of groups, which task_context can't make, mustn't spin forever
            return
        if node.node_id is not None:
            seen.add(node.node_id)
        node.depth = depth
        rows.append(node)
        if depth < MAX_DEPTH:
            for child in sorted(children.get(node.node_id, ()), key=_node_order):
                add_node_rows(rows, child, depth + 1)

    runs = {}
    for top in sorted(tops, key=_node_order):
        if top.group in elsewhere:
            continue
        if top.group and _HEADLESS_GROUP.match(top.group):
            run = runs.setdefault(top.group, Run(key=top.group, headless=True))
        else:
            run = runs.setdefault(top.node_id, Run(key=top.node_id, headless=False))
        add_node_rows(run.rows, top, 0)
    return list(runs.values())


def _node_order(node):
    """Beneath a node: its tasks by start, then its markers by when queued, then its retries by next run."""
    if node.task is not None:
        return (0, node.task.started.isoformat())
    if node.marker is not None:
        return (1, node.marker.get("queued") or "")
    return (2, node.retry["next_run"].isoformat() if node.retry["next_run"] else "~")


def load_runs(run_keys, markers=(), waiting=(), decode=True) -> list[Run]:
    """The runs with these keys, in the order given, each with its rows in tree order.

    `markers` are coldfront_utils' in-flight markers without a row; each goes beneath the task it was
    queued in, and what it queued beneath it. `waiting` are retries waiting to run, as dicts with
    "group", "func", "name" and "next_run"; each goes beneath the task its group names. With
    decode=False the pickled columns are left out, for deciding which runs to show.
    """
    run_keys = list(run_keys)
    marker_ids = [marker["id"] for marker in markers]
    # the tasks beneath a task still running head runs keyed by its id, so fetch those too
    top = top_level_tasks().filter(run_key__in=run_keys + marker_ids)
    runs = {run.key: run for run in _build_runs(_fetched(top, decode), markers, waiting)}
    return [runs[key] for key in run_keys if key in runs]


def markers_without_rows(markers) -> list[dict]:
    """The markers whose task has no row yet: a row always wins over a marker."""
    markers = list(markers)
    if not markers:
        return []
    with_rows = set(Task.objects.filter(id__in=[marker["id"] for marker in markers]).values_list("id", flat=True))
    return [marker for marker in markers if marker["id"] not in with_rows]


def in_flight_runs(markers, waiting=()) -> list[Run]:
    """Runs whose top task is still queued or running, so has no row yet, oldest first.

    Each holds the marker, the markers queued beneath it, the rows of its finished tasks, and
    `waiting` retries beneath any of those. A chain none of whose links has finished is one run. A
    marker queued inside a task with a row, or in a chain that has rows, belongs to that run
    instead (load_runs).
    """
    markers = list(markers)
    if not markers:
        return []
    top = top_level_tasks().filter(run_key__in=[marker["id"] for marker in markers])
    runs = [
        run
        for run in _build_runs(_fetched(top, decode=True), markers, waiting)
        if not any(row.task is not None for row in run.rows if row.depth == 0)
    ]
    return sorted(runs, key=lambda run: run.first.marker.get("queued") or "")
