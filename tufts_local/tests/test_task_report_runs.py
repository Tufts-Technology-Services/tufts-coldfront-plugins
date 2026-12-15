# SPDX-FileCopyrightText: (C) 2026 Tufts Technology Services (TTS)
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""
The task report's runs: one row per run, its tasks beneath it, with what's in flight and the
schedules above. The flat list (show=tasks) is tested in test_task_report.py.
"""

import datetime
import uuid

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django_htmx.middleware import HtmxDetails
from django_q.models import Schedule
from django_q.tasks import schedule as create_schedule

from tufts_local.models import IgnoredTask, TaskAcknowledgement
from tufts_local.tests.test_task_report import add_session, make_user
from tufts_local.views import task_report

pytestmark = [pytest.mark.django_db, pytest.mark.urls("tufts_local.tests.urls")]


def runs_report(rf, query="", htmx=False):
    headers = {"HTTP_HX_REQUEST": "true"} if htmx else {}
    request = rf.get(f"/task-report/{query}", **headers)
    request.htmx = HtmxDetails(request)
    request.user = make_user(is_superuser=True)
    add_session(request)
    return task_report(request)


def run_keys(response):
    return [run.key for run in response.context_data["page_obj"]]


def rendered(response):
    response.render()
    return response.content.decode()


def marker(task_id, group=None, state="running", name="", func="storage.tasks.update_quota"):
    now = timezone.now().isoformat()
    return {
        "id": task_id,
        "name": name or task_id[:8],
        "func": func,
        "group": group,
        "acting_user": "tphimm01",
        "state": state,
        "queued": now,
        "started": now if state == "running" else None,
    }


@pytest.fixture
def in_flight(monkeypatch):
    """Set the markers coldfront_utils would report as in flight."""
    markers = []
    monkeypatch.setattr("coldfront_utils.task_context.markers.tasks_in_flight", lambda: list(markers))
    return markers


def retry_schedule(first_attempt, minutes=5):
    return create_schedule(
        "storage.tasks.create_share",
        schedule_type=Schedule.ONCE,
        next_run=timezone.now() + datetime.timedelta(minutes=minutes),
        q_options={"task_name": "create_share retry", "group": first_attempt.id},
    )


# --- runs ------------------------------------------------------------------------------------------


def test_the_report_lists_runs_by_default(rf, add_task):
    parent = add_task(name="create_share", minutes_ago=5)
    add_task(group=parent.id, name="add_sf_tags", minutes_ago=4)
    loner = add_task(name="resolve_ticket", minutes_ago=1)

    response = runs_report(rf)

    assert run_keys(response) == [loner.id, parent.id]
    content = rendered(response)
    assert "add_sf_tags" in content
    # the run's tasks fold away beneath it, closed until opened, and are remembered across polls
    assert f'<tbody id="run-{parent.id}" class="collapse" data-remember-collapse>' in content
    assert f'aria-controls="run-{parent.id}"' in content


def test_pagination_counts_runs_not_tasks(rf, add_task):
    for index in range(55):
        parent = add_task(minutes_ago=index)
        add_task(group=parent.id, minutes_ago=index)

    first_page = runs_report(rf)
    second_page = runs_report(rf, "?page=2")

    assert first_page.context_data["run_count"] == 55
    assert len(first_page.context_data["page_obj"].object_list) == 50
    assert len(second_page.context_data["page_obj"].object_list) == 5


def test_a_headless_run_is_one_row_labelled_as_a_chain(rf, add_task):
    chain = uuid.uuid4().hex
    add_task(group=chain, func="user_management.tasks.sync_project_users_batch", minutes_ago=6)
    add_task(group=chain, func="user_management.tasks.sync_project_users_batch", minutes_ago=5)
    add_task(group=chain, func="user_management.tasks.summarise_project_user_sync", minutes_ago=4)

    response = runs_report(rf)

    assert run_keys(response) == [chain]
    content = rendered(response)
    assert "fa-link" in content
    assert (
        "user_management.tasks.sync_project_users_batch &times;2, then user_management.tasks.summarise_project_user_sync"
        in content
    )


def test_a_waited_task_says_so(rf, add_task):
    parent = add_task(result={"message": "scheduled:not mounted yet"}, minutes_ago=5)
    add_task(group=parent.id, minutes_ago=1)

    content = rendered(runs_report(rf))

    assert ">Waited</span>" in content


def test_started_by_comes_from_the_result_and_failures_have_none(rf, add_task):
    add_task(name="by_someone", result={"message": "ok", "acting_user": "tphimm01"}, minutes_ago=2)
    add_task(name="broken", success=False, result="Traceback ...", minutes_ago=1)

    content = rendered(runs_report(rf))

    assert ">tphimm01</td>" in content
    assert 'title="Not recorded for failed tasks"' in content


def test_the_detail_names_who_started_it_and_the_run_it_is_part_of(rf, add_task):
    parent = add_task(name="create_share", result={"message": "ok", "acting_user": "tphimm01"}, minutes_ago=5)
    child = add_task(group=parent.id, name="add_sf_tags", minutes_ago=4)

    content = rendered(runs_report(rf))

    detail = content.split(f'<template id="task-detail-{child.id}">', 1)[1].split("</template>", 1)[0]
    assert ">Part of</dt>" in detail
    assert "create_share" in detail
    parent_detail = content.split(f'<template id="task-detail-{parent.id}">', 1)[1].split("</template>", 1)[0]
    assert ">Started by</dt>" in parent_detail
    assert "tphimm01" in parent_detail


def test_a_task_in_a_chain_is_part_of_the_chain(rf, add_task):
    chain = uuid.uuid4().hex
    first = add_task(group=chain, func="user_management.tasks.sync_batch", minutes_ago=6)
    child = add_task(group=first.id, func="ticketing.tasks.note", minutes_ago=5)

    content = rendered(runs_report(rf))

    detail = content.split(f'<template id="task-detail-{child.id}">', 1)[1].split("</template>", 1)[0]
    assert "A chain: user_management.tasks.sync_batch" in detail


def test_a_child_on_another_day_shows_its_date(rf, add_task):
    parent = add_task(minutes_ago=2 * 24 * 60)
    child = add_task(group=parent.id, minutes_ago=1)

    content = rendered(runs_report(rf))

    rows = content.split(f'<tbody id="run-{parent.id}"', 1)[1]
    assert f'">{timezone.localtime(child.started).strftime("%m-%d %H:%M:%S")}</td>' in rows


# --- filters match runs -----------------------------------------------------------------------------


def test_searching_for_a_task_deep_in_a_run_lists_the_whole_run(rf, add_task):
    parent = add_task(name="create_share", func="storage.tasks.create_share")
    add_task(group=parent.id, func="ticketing.tasks.resolve_allocation_ticket")
    add_task(func="storage.tasks.update_quota")

    response = runs_report(rf, "?search=resolve_allocation")

    assert run_keys(response) == [parent.id]


def test_search_matches_the_name_too(rf, add_task):
    task = add_task(name="add_sf_tags_alloc_activate_2361")
    add_task(name="other")

    assert run_keys(runs_report(rf, "?search=alloc_activate_2361")) == [task.id]


def test_the_plugin_filter_matches_the_start_of_the_function(rf, add_task):
    ticket = add_task(func="ticketing.tasks.resolve_allocation_ticket")
    add_task(func="storage.tasks.update_quota")

    assert run_keys(runs_report(rf, "?plugin=ticketing")) == [ticket.id]


def test_the_plugin_choices_come_from_the_functions(rf, add_task):
    add_task(func="ticketing.tasks.resolve_allocation_ticket")
    add_task(func="storage.tasks.update_quota")

    content = rendered(runs_report(rf))

    assert '<option value="storage">storage</option>' in content
    assert '<option value="ticketing">ticketing</option>' in content


def test_runs_started_before_the_window_are_left_out_by_default(rf, add_task):
    recent = add_task(minutes_ago=60)
    old = add_task(minutes_ago=3 * 24 * 60)

    assert run_keys(runs_report(rf)) == [recent.id]
    assert run_keys(runs_report(rf, "?started=7d")) == [recent.id, old.id]
    assert run_keys(runs_report(rf, "?started=any")) == [recent.id, old.id]


def test_has_a_failure_lists_runs_with_a_failure_anywhere(rf, add_task):
    parent = add_task(minutes_ago=5)
    child = add_task(group=parent.id, minutes_ago=4)
    add_task(group=child.id, success=False, result="Traceback ...", minutes_ago=3)
    add_task(minutes_ago=1)

    assert run_keys(runs_report(rf, "?state=failed")) == [parent.id]


def test_unacknowledged_leaves_out_runs_whose_failures_are_acknowledged(rf, add_task):
    open_run = add_task(minutes_ago=5)
    add_task(group=open_run.id, success=False, result="Traceback ...", minutes_ago=4)
    signed_off = add_task(minutes_ago=3)
    failure = add_task(group=signed_off.id, success=False, result="Traceback ...", minutes_ago=2)
    TaskAcknowledgement.objects.create(task=failure)

    assert run_keys(runs_report(rf, "?state=unacknowledged")) == [open_run.id]


def test_success_leaves_out_runs_with_a_failure_inside(rf, add_task):
    clean = add_task(minutes_ago=5)
    broken = add_task(minutes_ago=3)
    add_task(group=broken.id, success=False, result="Traceback ...", minutes_ago=2)

    assert run_keys(runs_report(rf, "?state=success")) == [clean.id]


def test_waiting_to_retry_lists_runs_with_a_retry_scheduled(rf, add_task):
    first = add_task(result={"message": "scheduled:not mounted yet"}, minutes_ago=3 * 24 * 60)
    add_task(minutes_ago=1)
    retry_schedule(first)

    response = runs_report(rf, "?state=waiting")

    # a waiting run is current, however long ago it started
    assert run_keys(response) == [first.id]
    [run] = response.context_data["page_obj"]
    assert run.status == "waiting"


def test_running_or_queued_lists_runs_with_a_task_in_flight(rf, add_task, in_flight):
    busy = add_task(minutes_ago=5)
    add_task(minutes_ago=1)
    in_flight.append(marker(uuid.uuid4().hex, group=busy.id))

    response = runs_report(rf, "?state=in_flight")

    assert run_keys(response) == [busy.id]


def test_an_ignore_rule_hides_a_run_when_its_top_task_matches(rf, add_task):
    hidden = add_task(name="add_sf_tags_alloc_activate_1", minutes_ago=5)
    add_task(group=hidden.id, name="index_volume", minutes_ago=4)
    kept = add_task(name="create_share", minutes_ago=3)
    add_task(group=kept.id, name="add_sf_tags_alloc_activate_2", minutes_ago=2)
    IgnoredTask.objects.create(field=IgnoredTask.NAME, pattern="add_sf_tags")

    response = runs_report(rf)

    # a run shown is always whole: the matching child stays in its run
    assert run_keys(response) == [kept.id]
    assert "add_sf_tags_alloc_activate_2" in rendered(response)


def test_an_ignored_run_is_listed_while_it_holds_a_failure_to_acknowledge(rf, add_task):
    """Every failure the alerts count can be found on the report, even inside a run that's ignored."""
    noisy = add_task(name="starfish_poll_17", minutes_ago=5)
    failure = add_task(group=noisy.id, name="tag_volume", success=False, minutes_ago=4)
    IgnoredTask.objects.create(field=IgnoredTask.NAME, pattern="starfish_poll")

    assert run_keys(runs_report(rf)) == [noisy.id]

    TaskAcknowledgement.objects.create(task=failure)

    assert run_keys(runs_report(rf)) == []


def test_an_ignored_failure_doesnt_bring_its_run_back(rf, add_task):
    noisy = add_task(name="starfish_poll_17", minutes_ago=5)
    add_task(group=noisy.id, name="starfish_poll_18", success=False, minutes_ago=4)
    IgnoredTask.objects.create(field=IgnoredTask.NAME, pattern="starfish_poll")

    assert run_keys(runs_report(rf)) == []


def test_a_plugin_from_the_link_stays_selected_without_tasks_of_its_own(rf):
    content = rendered(runs_report(rf, "?plugin=billing"))

    assert '<option value="billing" selected>billing</option>' in content


def test_success_leaves_out_runs_still_going(rf, add_task, in_flight):
    """A run with a task still queued, or a retry still to run, hasn't succeeded yet."""
    running = add_task(minutes_ago=5)
    in_flight.append(marker(uuid.uuid4().hex, group=running.id, state="queued"))
    waiting = add_task(result={"message": "scheduled:not mounted yet"}, minutes_ago=4)
    retry_schedule(waiting)
    done = add_task(minutes_ago=3)

    assert run_keys(runs_report(rf, "?state=success")) == [done.id]


def test_a_run_still_going_is_listed_whatever_the_window(rf, add_task, in_flight):
    """Its retry is shown in it rather than with the schedules, so it mustn't drop out of the list."""
    waiting = add_task(name="create_share", result={"message": "scheduled:not mounted yet"}, minutes_ago=30 * 60)
    retry_schedule(waiting)
    queuing = add_task(name="index_volume", minutes_ago=30 * 60)
    in_flight.append(marker(uuid.uuid4().hex, group=queuing.id, state="queued"))
    add_task(name="old_and_done", minutes_ago=30 * 60)

    assert set(run_keys(runs_report(rf))) == {waiting.id, queuing.id}
    assert run_keys(runs_report(rf, "?search=index_volume")) == [queuing.id]


@pytest.mark.parametrize("state", ["failed", "unacknowledged"])
def test_an_ignored_failure_still_counts_as_a_failure(rf, add_task, state):
    """On the report a failure is a failure, so the filters agree with the row's red badge; only the
    alerts leave ignored ones out."""
    top = add_task(name="create_share", minutes_ago=5)
    add_task(group=top.id, name="starfish_poll_17", success=False, minutes_ago=4)
    IgnoredTask.objects.create(field=IgnoredTask.NAME, pattern="starfish_poll")

    assert run_keys(runs_report(rf, f"?state={state}")) == [top.id]
    assert run_keys(runs_report(rf, "?state=success")) == []


@pytest.mark.parametrize("ignore_the_top", [False, True])
def test_a_failure_beneath_a_running_task_finds_the_run_above(rf, add_task, in_flight, ignore_the_top):
    """The alert's link lands on this filter, so the failure it counted has to be there."""
    top = add_task(name="starfish_poll_17", minutes_ago=5)
    running = uuid.uuid4().hex
    in_flight.append(marker(running, group=top.id))
    add_task(group=running, name="tag_volume", success=False, minutes_ago=0)
    if ignore_the_top:
        IgnoredTask.objects.create(field=IgnoredTask.NAME, pattern="starfish_poll")

    assert run_keys(runs_report(rf, "?started=any&state=unacknowledged")) == [top.id]
    assert run_keys(runs_report(rf)) == [top.id]


def test_an_ignored_failure_still_counts_as_a_failure_in_flight(rf, add_task, in_flight):
    top = uuid.uuid4().hex
    in_flight.append(marker(top, name="create_share"))
    add_task(group=top, name="starfish_poll_17", success=False, minutes_ago=0)
    IgnoredTask.objects.create(field=IgnoredTask.NAME, pattern="starfish_poll")

    assert [run.key for run in runs_report(rf, "?state=unacknowledged").context_data["in_flight_runs"]] == [top]


def test_the_plugin_list_asks_the_database_for_each_function_once(rf, add_task):
    add_task(func="storage.tasks.a")

    with CaptureQueriesContext(connection) as queries:
        runs_report(rf)

    [plugin_query] = [q["sql"] for q in queries if "DISTINCT" in q["sql"] and '"func"' in q["sql"]]
    assert "stopped" not in plugin_query


def test_a_retry_beneath_a_running_task_finds_the_run_above(rf, add_task, in_flight):
    top = add_task(minutes_ago=5)
    running = uuid.uuid4().hex
    in_flight.append(marker(running, group=top.id))
    first = add_task(group=running, result={"message": "scheduled:not mounted yet"}, minutes_ago=0)
    retry_schedule(first)

    assert run_keys(runs_report(rf, "?state=waiting")) == [top.id]


def test_a_failure_state_with_a_search_lists_runs_where_any_task_matches(rf, add_task):
    """The task the search finds and the one that failed needn't be the same, as for the other states."""
    top = add_task(name="nightly_sync", minutes_ago=5)
    add_task(group=top.id, name="sync_batch_3", func="user_management.tasks.batch", success=False, minutes_ago=4)
    other = add_task(name="index_volume", minutes_ago=3)
    add_task(group=other.id, success=False, minutes_ago=2)

    assert run_keys(runs_report(rf, "?search=nightly_sync&state=failed")) == [top.id]


def test_the_flat_list_shows_every_task_still_going(rf, add_task, in_flight):
    """It shows no runs, so a retry or a running task inside one would otherwise be nowhere."""
    top = add_task(result={"message": "scheduled:not mounted yet"}, minutes_ago=5)
    retry_schedule(top)
    in_flight.append(marker(uuid.uuid4().hex, group=top.id, name="update_quota_2361"))

    response = runs_report(rf, "?show=tasks")

    assert [row["name"] for row in response.context_data["schedule_rows"]] == ["create_share retry"]
    assert [run.first.name for run in response.context_data["in_flight_runs"]] == ["update_quota_2361"]


def test_a_run_still_going_with_an_older_failure_is_listed_by_a_failure_state(rf, add_task, in_flight):
    top = add_task(minutes_ago=30 * 60)
    add_task(group=top.id, success=False, minutes_ago=26 * 60)
    in_flight.append(marker(uuid.uuid4().hex, group=top.id, state="queued"))

    assert run_keys(runs_report(rf, "?state=unacknowledged")) == [top.id]


def test_waiting_to_retry_in_the_flat_list_lists_the_retries(rf, add_task):
    first = add_task(result={"message": "scheduled:not mounted yet"})
    retry_schedule(first)
    create_schedule("storage.tasks.get_storage_quotas_batch", name="storage quotas", schedule_type=Schedule.DAILY)

    response = runs_report(rf, "?show=tasks&state=waiting")

    assert [row["name"] for row in response.context_data["schedule_rows"]] == ["create_share retry"]


def test_a_retry_scheduled_while_its_attempt_still_runs_goes_beneath_it(rf, in_flight):
    attempt = uuid.uuid4().hex
    in_flight.append(marker(attempt, name="create_share_2361"))
    create_schedule(
        "storage.tasks.create_share",
        schedule_type=Schedule.ONCE,
        next_run=timezone.now() + datetime.timedelta(minutes=5),
        q_options={"task_name": "create_share retry", "group": attempt},
    )

    response = runs_report(rf)

    assert response.context_data["schedule_rows"] == []
    [run] = response.context_data["in_flight_runs"]
    assert [row.name for row in run.rows] == ["create_share_2361", "create_share retry"]


@pytest.mark.parametrize("show", ["runs", "tasks"])
def test_acknowledged_lists_acknowledged_failures(rf, add_task, show):
    """To review, or undo, what someone signed off."""
    signed_off = add_task(success=False, minutes_ago=3)
    TaskAcknowledgement.objects.create(task=signed_off)
    add_task(success=False, minutes_ago=2)
    add_task(minutes_ago=1)

    response = runs_report(rf, f"?state=acknowledged&show={show}")

    keys = run_keys(response) if show == "runs" else [task.id for task in response.context_data["page_obj"]]
    assert keys == [signed_off.id]


def test_a_search_with_a_state_needs_only_a_recent_task_in_the_run(rf, add_task):
    """The window picks the runs with a task in it; the search and state then look at the whole run."""
    top = add_task(name="nightly_sync", minutes_ago=26 * 60)
    add_task(group=top.id, name="batch_3", success=False, minutes_ago=60)

    assert run_keys(runs_report(rf, "?state=unacknowledged&search=nightly")) == [top.id]


@pytest.mark.parametrize("query", ["?search=incident", "?plugin=ticketing"])
def test_a_search_finds_a_task_still_running_inside_a_run(rf, add_task, in_flight, query):
    top = add_task(func="storage.tasks.approve", minutes_ago=5)
    in_flight.append(marker(uuid.uuid4().hex, group=top.id, func="ticketing.tasks.open_incident"))

    assert run_keys(runs_report(rf, query)) == [top.id]


def test_the_flat_list_shows_an_ignored_failure_as_the_runs_do(rf, add_task):
    """A failure is a failure on the report; an ignore rule only hides the tasks that went fine."""
    failure = add_task(name="starfish_poll_17", success=False, minutes_ago=2)
    add_task(name="starfish_poll_18", minutes_ago=1)
    IgnoredTask.objects.create(field=IgnoredTask.NAME, pattern="starfish_poll")

    response = runs_report(rf, "?show=tasks")

    assert [task.id for task in response.context_data["page_obj"]] == [failure.id]


def test_the_flat_list_shows_short_durations(rf, add_task):
    add_task(seconds=7200, minutes_ago=200)

    assert ">2h</td>" in rendered(runs_report(rf, "?show=tasks&started=any"))


def test_the_filters_are_kept_in_the_poll_and_page_links(rf, add_task):
    add_task()

    response = runs_report(rf, "?search=share&plugin=storage&started=7d&state=failed")

    assert response.context_data["filter_parameters"] == "search=share&plugin=storage&started=7d&state=failed&"


# --- in flight -------------------------------------------------------------------------------------


def test_a_task_running_on_its_own_is_in_flight(rf, add_task, in_flight):
    top = uuid.uuid4().hex
    in_flight.append(marker(top, name="index_new_allocation_2361"))
    add_task(group=top, name="add_sf_tags", minutes_ago=0)

    response = runs_report(rf)

    assert [run.key for run in response.context_data["in_flight_runs"]] == [top]
    # its finished children wait with it, not as a run of their own
    assert run_keys(response) == []
    content = rendered(response)
    assert "index_new_allocation_2361" in content
    assert "fa-spinner" in content


def test_a_task_running_inside_a_run_is_shown_in_that_run(rf, add_task, in_flight):
    parent = add_task(name="create_share")
    in_flight.append(marker(uuid.uuid4().hex, group=parent.id, name="update_quota_2361"))

    response = runs_report(rf)

    assert response.context_data["in_flight_runs"] == []
    [run] = response.context_data["page_obj"]
    assert run.status == "running"
    assert "update_quota_2361" in rendered(response)


def test_a_row_wins_over_a_marker(rf, add_task, in_flight):
    task = add_task(name="index_volume")
    in_flight.append(marker(task.id))

    response = runs_report(rf)

    assert response.context_data["in_flight_runs"] == []
    assert run_keys(response) == [task.id]


def test_in_flight_follows_the_search(rf, in_flight):
    in_flight.append(marker(uuid.uuid4().hex, func="storage.tasks.update_quota"))
    in_flight.append(marker(uuid.uuid4().hex, func="ticketing.tasks.resolve_allocation_ticket"))

    response = runs_report(rf, "?search=ticket")

    assert [run.first.func for run in response.context_data["in_flight_runs"]] == [
        "ticketing.tasks.resolve_allocation_ticket"
    ]


def test_an_ignore_rule_on_the_top_task_hides_an_in_flight_run(rf, add_task, in_flight):
    top = uuid.uuid4().hex
    in_flight.append(marker(top, name="starfish_poll_17"))
    add_task(group=top, name="starfish_scan", minutes_ago=0)
    IgnoredTask.objects.create(field=IgnoredTask.NAME, pattern="starfish_poll")

    response = runs_report(rf)

    assert response.context_data["in_flight_runs"] == []
    # nor do its finished tasks turn up as runs of their own
    assert run_keys(response) == []


def test_an_ignore_rule_on_the_group_hides_an_in_flight_run(rf, in_flight):
    in_flight.append(marker(uuid.uuid4().hex, group="starfish"))
    IgnoredTask.objects.create(field=IgnoredTask.GROUP, pattern="starfish")

    assert runs_report(rf).context_data["in_flight_runs"] == []


def test_an_in_flight_run_is_shown_whole_when_only_a_task_inside_is_ignored(rf, in_flight):
    top = uuid.uuid4().hex
    in_flight.append(marker(top, name="create_share_2361"))
    in_flight.append(marker(uuid.uuid4().hex, group=top, name="starfish_poll_17", state="queued"))
    IgnoredTask.objects.create(field=IgnoredTask.NAME, pattern="starfish_poll")

    [run] = runs_report(rf).context_data["in_flight_runs"]

    assert [row.name for row in run.rows] == ["create_share_2361", "starfish_poll_17"]


def test_waiting_to_retry_shows_nothing_in_flight(rf, in_flight):
    """A retry waits as a schedule, beneath a task that has finished, so never in an in-flight run."""
    in_flight.append(marker(uuid.uuid4().hex, state="queued"))

    assert runs_report(rf, "?state=waiting").context_data["in_flight_runs"] == []


@pytest.mark.parametrize(("state", "shown"), [("failed", True), ("unacknowledged", True), ("success", False)])
def test_in_flight_follows_the_state_of_its_finished_tasks(rf, add_task, in_flight, state, shown):
    """A run still going hasn't succeeded, but a task in it may already have failed."""
    failing, fine = uuid.uuid4().hex, uuid.uuid4().hex
    in_flight.extend([marker(failing), marker(fine)])
    add_task(group=failing, success=False, minutes_ago=0)
    add_task(group=fine, minutes_ago=0)

    response = runs_report(rf, f"?state={state}")

    assert [run.key for run in response.context_data["in_flight_runs"]] == ([failing] if shown else [])


def test_an_acknowledged_failure_doesnt_show_a_run_as_unacknowledged(rf, add_task, in_flight):
    top = uuid.uuid4().hex
    in_flight.append(marker(top))
    failure = add_task(group=top, success=False, minutes_ago=0)
    TaskAcknowledgement.objects.create(task=failure)

    assert runs_report(rf, "?state=unacknowledged").context_data["in_flight_runs"] == []


def test_an_in_flight_runs_finished_tasks_are_shown_beneath_it(rf, add_task, in_flight):
    """So a failure inside a run still going can be seen and acknowledged."""
    top = uuid.uuid4().hex
    in_flight.append(marker(top))
    failure = add_task(group=top, name="add_sf_tags_2361", success=False, minutes_ago=0)

    content = rendered(runs_report(rf))

    assert f'<tbody id="run-{top}" class="collapse" data-remember-collapse>' in content
    assert "add_sf_tags_2361" in content
    assert f'action="/task-acknowledge/{failure.id}/"' in content
    # the run's Ack names the run and when the page was drawn, and the server works out its failures
    assert f'action="/task-acknowledge-run/{top}/?before=' in content
    assert 'name="task"' not in content


def test_an_ignored_in_flight_run_is_shown_while_it_holds_a_failure_to_acknowledge(rf, add_task, in_flight):
    top = uuid.uuid4().hex
    in_flight.append(marker(top, name="starfish_poll_17"))
    add_task(group=top, name="tag_volume", success=False, minutes_ago=0)
    IgnoredTask.objects.create(field=IgnoredTask.NAME, pattern="starfish_poll")

    assert [run.key for run in runs_report(rf).context_data["in_flight_runs"]] == [top]


def test_a_task_beneath_a_nested_running_one_is_shown_once(rf, add_task, in_flight):
    top, nested = uuid.uuid4().hex, uuid.uuid4().hex
    in_flight.extend([marker(top), marker(nested, group=top)])
    failure = add_task(group=nested, success=False, minutes_ago=0)

    response = runs_report(rf)

    assert [run.key for run in response.context_data["in_flight_runs"]] == [top]
    assert run_keys(response) == []
    assert rendered(response).count(f'<template id="task-detail-{failure.id}">') == 1


def test_a_run_above_markers_nested_twice_is_shown_once(rf, add_task, in_flight):
    """Running M queued P, which finished and queued running M2, which queued T, which finished: one run, M's."""
    top = uuid.uuid4().hex
    in_flight.append(marker(top))
    finished = add_task(group=top, minutes_ago=2)
    running = uuid.uuid4().hex
    in_flight.append(marker(running, group=finished.id))
    beneath = add_task(group=running, success=False, minutes_ago=0)

    response = runs_report(rf)

    assert [run.key for run in response.context_data["in_flight_runs"]] == [top]
    assert run_keys(response) == []
    assert rendered(response).count(f'<template id="task-detail-{beneath.id}">') == 1


def test_a_task_beneath_a_running_one_in_a_finished_run_is_in_that_run(rf, add_task, in_flight):
    parent = add_task(minutes_ago=5)
    running = uuid.uuid4().hex
    in_flight.append(marker(running, group=parent.id))
    add_task(group=running, minutes_ago=0)

    assert run_keys(runs_report(rf)) == [parent.id]


def test_a_retry_waiting_inside_a_run_in_flight_is_shown_there(rf, add_task, in_flight):
    top = uuid.uuid4().hex
    in_flight.append(marker(top))
    first = add_task(group=top, result={"message": "scheduled:not mounted yet"}, minutes_ago=0)
    retry_schedule(first)

    response = runs_report(rf, "?state=waiting")

    assert [run.key for run in response.context_data["in_flight_runs"]] == [top]
    assert response.context_data["schedule_rows"] == []
    assert "Waiting to retry" in rendered(response)


def test_nothing_in_flight_says_so(rf):
    content = rendered(runs_report(rf))

    assert "There are no running or queued tasks to display." in content


# --- schedules -------------------------------------------------------------------------------------


def test_a_waiting_retry_is_shown_in_its_run_not_with_the_schedules(rf, add_task):
    first = add_task(name="create_share", result={"message": "scheduled:not mounted yet"})
    retry_schedule(first)

    response = runs_report(rf)

    assert response.context_data["schedule_rows"] == []
    [run] = response.context_data["page_obj"]
    assert run.status == "waiting"
    assert "Waiting to retry" in rendered(response)


def test_other_schedules_are_listed(rf):
    create_schedule(
        "user_management.tasks.sync_all_project_users_from_external",
        name="nightly grouper sync",
        schedule_type=Schedule.DAILY,
        next_run=timezone.now() + datetime.timedelta(hours=8),
    )

    response = runs_report(rf)

    assert [row["name"] for row in response.context_data["schedule_rows"]] == ["nightly grouper sync"]


@pytest.mark.parametrize("state", ["failed", "unacknowledged", "success", "in_flight", "waiting"])
def test_schedules_are_left_out_when_filtering_by_state(rf, state):
    """A schedule hasn't run, so it is in none of the states."""
    create_schedule("storage.tasks.get_storage_quotas_batch", name="storage quotas", schedule_type=Schedule.DAILY)

    assert runs_report(rf, f"?state={state}").context_data["schedule_rows"] == []


def test_schedules_follow_the_search(rf):
    create_schedule("storage.tasks.get_storage_quotas_batch", name="storage quotas", schedule_type=Schedule.DAILY)
    create_schedule("user_management.tasks.sync_all", name="nightly grouper sync", schedule_type=Schedule.DAILY)

    response = runs_report(rf, "?search=quotas")

    assert [row["name"] for row in response.context_data["schedule_rows"]] == ["storage quotas"]


# --- acknowledging ---------------------------------------------------------------------------------


def test_a_run_with_failures_to_acknowledge_has_its_own_ack(rf, add_task):
    parent = add_task(minutes_ago=5)
    add_task(group=parent.id, success=False, minutes_ago=4)
    fine = add_task(minutes_ago=3)

    response = runs_report(rf)
    content = rendered(response)

    # with when the page was drawn, so the server acknowledges nothing that failed since
    before = response.context_data["acknowledge_before"]
    assert before.startswith("before=")
    assert f'action="/task-acknowledge-run/{parent.id}/?{before}"' in content
    assert f"/task-acknowledge-run/{fine.id}/" not in content


def test_a_run_whose_first_task_failed_still_says_what_else_needs_acknowledging(rf, add_task):
    parent = add_task(success=False, minutes_ago=5)
    add_task(group=parent.id, success=False, minutes_ago=4)
    add_task(group=parent.id, success=False, minutes_ago=3)
    TaskAcknowledgement.objects.create(task=parent)

    content = rendered(runs_report(rf))

    row = content.split(f'aria-controls="run-{parent.id}"', 1)[1].split("</tr>", 1)[0]
    assert "2 to ack" in row


# --- the save_limit warning -----------------------------------------------------------------------------


def test_the_save_limit_warning_is_shown_when_django_q_prunes(rf, monkeypatch):
    monkeypatch.setattr(
        "coldfront_utils.task_context.checks.save_limit_warning", lambda: "django-q's save_limit is 250, so ..."
    )

    content = rendered(runs_report(rf))

    assert "django-q&#x27;s save_limit is 250" in content


def test_no_warning_when_django_q_keeps_every_task(rf, monkeypatch):
    monkeypatch.setattr("coldfront_utils.task_context.checks.save_limit_warning", lambda: None)

    assert "save_limit" not in rendered(runs_report(rf))
