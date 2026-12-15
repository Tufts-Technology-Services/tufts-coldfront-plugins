# SPDX-FileCopyrightText: (C) 2026 Tufts Technology Services (TTS)
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""
Runs: tasks grouped by the task that queued them, as coldfront_utils.task_context (0.8.0) groups
them. The rows here are made by hand, as task_context would leave them.
"""

import datetime
import uuid

import pytest
from django.utils import timezone
from django_q.models import Task

from tufts_local.models import TaskAcknowledgement
from tufts_local.task_runs import (
    decode_runs,
    in_flight_runs,
    load_runs,
    markers_without_rows,
    runs_containing,
    short_duration,
    task_state,
    tasks_in_runs,
    top_level_tasks,
)

pytestmark = pytest.mark.django_db


def hex_id():
    return uuid.uuid4().hex


def run_keys(tasks=None):
    return set(top_level_tasks(tasks).values_list("run_key", flat=True))


def the_run(key, **kwargs):
    [run] = load_runs([key], **kwargs)
    return run


def outline(run):
    """The run's rows as (depth, what): a task's name, or a marker's or retry's."""
    return [(row.depth, (row.task.name if row.task else (row.marker or row.retry)["name"])) for row in run.rows]


def marker(task_id, group=None, state="running", name="", minutes_ago=0):
    when = (timezone.now() - datetime.timedelta(minutes=minutes_ago)).isoformat()
    return {
        "id": task_id,
        "name": name or task_id[:8],
        "func": "storage.tasks.update_quota",
        "group": group,
        "acting_user": "tphimm01",
        "state": state,
        "queued": when,
        "started": when if state == "running" else None,
    }


# --- what a run is ---------------------------------------------------------------------------------


def test_a_task_with_no_group_is_a_run_of_its_own(add_task):
    task = add_task()

    assert run_keys() == {task.id}


def test_a_task_queued_inside_another_goes_beneath_it(add_task):
    parent = add_task(name="create_share", minutes_ago=5)
    child = add_task(group=parent.id, name="add_sf_tags", minutes_ago=4)
    add_task(group=child.id, name="index_volume", minutes_ago=3)

    assert run_keys() == {parent.id}
    assert outline(the_run(parent.id)) == [(0, "create_share"), (1, "add_sf_tags"), (2, "index_volume")]


def test_children_come_in_the_order_they_started(add_task):
    parent = add_task(name="parent", minutes_ago=9)
    add_task(group=parent.id, name="second", minutes_ago=2)
    add_task(group=parent.id, name="first", minutes_ago=5)

    assert outline(the_run(parent.id)) == [(0, "parent"), (1, "first"), (1, "second")]


@pytest.mark.parametrize("category", ["starfish", "rt_ticket", "nightly-grouper-sync", "12"])
def test_a_category_or_schedule_group_never_folds(add_task, category):
    first = add_task(group=category)
    second = add_task(group=category)

    assert run_keys() == {first.id, second.id}


def test_top_level_tasks_sharing_a_hex_group_are_one_headless_run(add_task):
    """A chain's links, or the nightly sync's batches: a group that's no task's id."""
    chain = hex_id()
    add_task(group=chain, name="batch_1", minutes_ago=6)
    add_task(group=chain, name="batch_2", minutes_ago=3)

    assert run_keys() == {chain}
    run = the_run(chain)
    assert run.headless
    assert outline(run) == [(0, "batch_1"), (0, "batch_2")]


def test_the_children_of_a_deleted_task_stay_together(add_task):
    parent = add_task(name="create_share")
    add_task(group=parent.id, name="add_sf_tags")
    add_task(group=parent.id, name="update_quota")
    deleted_id = parent.id
    parent.delete()

    assert run_keys() == {deleted_id}
    assert [row.task.name for row in the_run(deleted_id).rows] == ["add_sf_tags", "update_quota"]


# --- finding the runs that contain tasks ---------------------------------------------------------


def test_a_task_deep_in_a_run_finds_the_whole_run(add_task):
    parent = add_task()
    child = add_task(group=parent.id)
    grandchild = add_task(group=child.id, name="resolve_allocation_ticket")
    add_task(name="unrelated")

    found = runs_containing(Task.objects.filter(name="resolve_allocation_ticket"))

    assert set(found.values_list("run_key", flat=True)) == {parent.id}
    assert grandchild.id not in set(found.values_list("id", flat=True))


def test_a_link_of_a_headless_run_finds_the_run(add_task):
    chain = hex_id()
    add_task(group=chain, name="batch_1")
    add_task(group=chain, name="batch_2")

    found = runs_containing(Task.objects.filter(name="batch_2"))

    assert set(found.values_list("run_key", flat=True)) == {chain}


def test_a_top_level_task_finds_itself(add_task):
    task = add_task(name="index_new_allocation")

    found = runs_containing(Task.objects.filter(name="index_new_allocation"))

    assert set(found.values_list("run_key", flat=True)) == {task.id}


def test_finding_runs_takes_a_query_per_level(add_task, django_assert_max_num_queries):
    parent = add_task()
    child = add_task(group=parent.id)
    add_task(group=child.id, name="deep")

    with django_assert_max_num_queries(4):
        list(runs_containing(Task.objects.filter(name="deep")).values_list("run_key", flat=True))


def test_every_task_in_the_runs_is_found(add_task):
    parent = add_task()
    child = add_task(group=parent.id)
    grandchild = add_task(group=child.id)
    chain = hex_id()
    link = add_task(group=chain)
    add_task(name="elsewhere")

    found = tasks_in_runs(top_level_tasks().filter(run_key__in=[parent.id, chain]))

    assert set(found.values_list("id", flat=True)) == {parent.id, child.id, grandchild.id, link.id}


@pytest.mark.parametrize(
    ("seconds", "label"),
    [(0.31, "0.3s"), (12.34, "12.3s"), (59.97, "1m"), (432, "7m 12s"), (1860, "31m"), (7500, "2h 5m")],
)
def test_short_durations(seconds, label):
    assert short_duration(seconds) == label


# --- a task's state ---------------------------------------------------------------------------------


def test_a_task_that_only_scheduled_a_retry_waited(add_task):
    """@reschedulable's run returns a Rescheduled result, so django-q records a success."""
    waited = add_task(result={"message": "scheduled:group lab01 not in AD yet (runs again in 5 minutes)"})

    assert task_state(waited) == "waited"
    assert waited.success


@pytest.mark.parametrize(
    ("success", "result", "state"),
    [
        (True, {"message": "success:share created"}, "success"),
        (True, "done", "success"),
        (False, "Traceback ...", "failed"),
        (False, {"message": "scheduled:never mind"}, "failed"),
    ],
)
def test_task_states(add_task, success, result, state):
    assert task_state(add_task(success=success, result=result)) == state


# --- a run's summary -------------------------------------------------------------------------------


def test_a_run_with_a_failure_anywhere_failed(add_task):
    parent = add_task()
    child = add_task(group=parent.id)
    add_task(group=child.id, success=False, result="Traceback ...")

    run = the_run(parent.id)

    assert run.status == "failed"
    assert run.unacknowledged == 1
    assert run.task_count == 3


def test_an_acknowledged_failure_still_counts_but_isnt_unacknowledged(add_task):
    parent = add_task()
    failure = add_task(group=parent.id, success=False, result="Traceback ...")
    TaskAcknowledgement.objects.create(task=failure)

    run = the_run(parent.id)

    assert run.status == "failed"
    assert run.unacknowledged == 0


def test_a_run_that_only_waited_and_succeeded_succeeded(add_task):
    parent = add_task(result={"message": "scheduled:not mounted yet"}, minutes_ago=10)
    add_task(group=parent.id, result={"message": "success:share created"}, minutes_ago=5)

    run = the_run(parent.id)

    assert run.status == "success"
    assert [row.state for row in run.rows] == ["waited", "success"]


def test_a_run_shows_its_first_tasks_message_and_who_started_it(add_task):
    parent = add_task(result={"message": "success:share created", "acting_user": "tphimm01"}, minutes_ago=10)
    add_task(group=parent.id, result={"message": "success:tags added"}, minutes_ago=5)

    run = the_run(parent.id)

    assert run.message == "success:share created"
    assert run.acting_user == "tphimm01"


def test_a_failed_first_task_has_nobody_recorded(add_task):
    """django-q saves a failure's traceback as its result, so the acting user isn't in it."""
    parent = add_task(success=False, result="Traceback ...")

    assert the_run(parent.id).acting_user is None


def test_a_headless_run_shows_its_last_links_message(add_task):
    chain = hex_id()
    add_task(group=chain, result={"message": "batch 1 of 2"}, minutes_ago=6)
    add_task(group=chain, result={"message": "batch 2 of 2"}, minutes_ago=3)

    assert the_run(chain).message == "batch 2 of 2"


def test_a_run_lasts_from_its_first_start_to_its_last_stop(add_task):
    parent = add_task(minutes_ago=10, seconds=30)
    add_task(group=parent.id, minutes_ago=2, seconds=30)

    run = the_run(parent.id)

    assert run.started == parent.started
    assert round(run.duration.total_seconds()) == 8 * 60 + 30


def test_runs_come_in_the_order_their_keys_were_given(add_task):
    first, second, third = add_task(), add_task(), add_task()

    assert [run.key for run in load_runs([third.id, first.id, second.id])] == [third.id, first.id, second.id]


def test_loading_runs_takes_a_query_per_level(add_task, django_assert_max_num_queries):
    parent = add_task()
    child = add_task(group=parent.id)
    add_task(group=child.id)

    with django_assert_max_num_queries(4):
        load_runs([parent.id])


def test_results_are_decoded_for_the_page(add_task):
    parent = add_task(result={"message": "success:share created"})

    [row] = the_run(parent.id).rows

    assert row.message == "success:share created"


def test_a_run_whose_task_has_gone_is_dropped_when_decoded(add_task):
    """django-q's save limit can prune a task between deciding on the page and drawing it."""
    parent = add_task()
    add_task(group=parent.id)
    other = add_task()
    runs = load_runs([parent.id, other.id], decode=False)
    Task.objects.filter(id=parent.id).delete()

    assert [run.key for run in decode_runs(runs)] == [other.id]


# --- queued and running tasks, and waiting retries ----------------------------------------------


def test_a_running_task_goes_beneath_the_task_that_queued_it(add_task):
    parent = add_task(name="create_share")
    running = hex_id()

    run = the_run(parent.id, markers=[marker(running, group=parent.id, name="update_quota")])

    assert outline(run) == [(0, "create_share"), (1, "update_quota")]
    assert run.rows[1].state == "running"
    assert run.status == "running"


def test_a_queued_task_makes_the_run_queued(add_task):
    parent = add_task()

    run = the_run(parent.id, markers=[marker(hex_id(), group=parent.id, state="queued")])

    assert run.status == "queued"


def test_a_running_link_of_a_headless_run_goes_in_the_run(add_task):
    chain = hex_id()
    add_task(group=chain, name="batch_1")

    run = the_run(chain, markers=[marker(hex_id(), group=chain, name="batch_2")])

    assert outline(run) == [(0, "batch_1"), (0, "batch_2")]
    assert run.status == "running"


def test_a_failure_outranks_a_running_task(add_task):
    parent = add_task()
    add_task(group=parent.id, success=False, result="Traceback ...")

    run = the_run(parent.id, markers=[marker(hex_id(), group=parent.id)])

    assert run.status == "failed"


def test_a_retry_waiting_to_run_goes_beneath_its_first_attempt(add_task):
    first = add_task(name="create_share", result={"message": "scheduled:not mounted yet"})
    next_run = timezone.now() + datetime.timedelta(minutes=5)
    retry = {"group": first.id, "func": first.func, "name": "create_share retry", "next_run": next_run}

    run = the_run(first.id, waiting=[retry])

    assert outline(run) == [(0, "create_share"), (1, "create_share retry")]
    assert run.rows[1].state == "waiting"
    assert run.status == "waiting"


def test_a_finished_task_beneath_a_running_one_goes_beneath_it(add_task):
    """A task still running has no row, so the walk down goes through its marker too."""
    parent = add_task(name="create_share")
    running = hex_id()
    add_task(group=running, name="add_sf_tags")

    run = the_run(parent.id, markers=[marker(running, group=parent.id, name="update_quota")])

    assert outline(run) == [(0, "create_share"), (1, "update_quota"), (2, "add_sf_tags")]


def test_retries_with_no_next_run_go_last(add_task):
    first = add_task(name="create_share")
    soon = {"group": first.id, "func": first.func, "name": "soon", "next_run": timezone.now()}
    unset = {"group": first.id, "func": first.func, "name": "unset", "next_run": None}

    assert outline(the_run(first.id, waiting=[unset, soon]))[1:] == [(1, "soon"), (1, "unset")]


def test_a_run_matches_search_and_plugin_only_in_the_same_task(add_task):
    """As the filters do for finished tasks."""
    top = add_task(func="user_management.tasks.sync")
    add_task(group=top.id, func="storage.tasks.quota")
    run = the_run(top.id)

    assert not run.matches_search("sync", "storage")
    assert run.matches_search("quota", "storage")


def test_a_row_wins_over_its_marker(add_task):
    task = add_task()
    still_running = hex_id()

    left = markers_without_rows([marker(task.id), marker(still_running)])

    assert [left_marker["id"] for left_marker in left] == [still_running]


def test_a_running_task_with_no_parent_row_is_in_flight(add_task):
    top = hex_id()
    add_task(group=top, name="add_sf_tags")
    child_marker = marker(hex_id(), group=top, name="update_quota")

    [run] = in_flight_runs([marker(top, name="create_share", minutes_ago=1), child_marker])

    assert run.key == top
    assert outline(run) == [(0, "create_share"), (1, "add_sf_tags"), (1, "update_quota")]
    assert run.status == "running"


def test_a_marker_queued_inside_a_task_with_a_row_isnt_in_flight_on_its_own(add_task):
    parent = add_task()
    chain = hex_id()
    add_task(group=chain)

    assert in_flight_runs([marker(hex_id(), group=parent.id), marker(hex_id(), group=chain)]) == []


def test_a_finished_task_beneath_a_nested_running_one_is_in_the_run_in_flight(add_task):
    top, nested = hex_id(), hex_id()
    add_task(group=nested, name="add_sf_tags")

    [run] = in_flight_runs([marker(top, name="create_share"), marker(nested, group=top, name="update_quota")])

    assert outline(run) == [(0, "create_share"), (1, "update_quota"), (2, "add_sf_tags")]


def test_a_retry_waiting_beneath_a_task_in_a_run_in_flight(add_task):
    top = hex_id()
    first = add_task(group=top, name="create_share", result={"message": "scheduled:not mounted yet"})
    next_run = timezone.now() + datetime.timedelta(minutes=5)
    retry = {"group": first.id, "func": first.func, "name": "create_share retry", "next_run": next_run}

    [run] = in_flight_runs([marker(top, name="index")], waiting=[retry])

    assert outline(run) == [(0, "index"), (1, "create_share"), (2, "create_share retry")]


def test_links_of_a_chain_all_still_in_flight_are_one_run():
    chain = hex_id()

    [run] = in_flight_runs(
        [marker(hex_id(), group=chain, name="batch_1"), marker(hex_id(), group=chain, name="batch_2")]
    )

    assert (run.key, run.headless) == (chain, True)
    assert outline(run) == [(0, "batch_1"), (0, "batch_2")]


def test_in_flight_runs_come_oldest_first():
    older, newer = hex_id(), hex_id()

    runs = in_flight_runs([marker(newer, minutes_ago=1), marker(older, minutes_ago=5)])

    assert [run.key for run in runs] == [older, newer]
