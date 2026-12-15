# SPDX-FileCopyrightText: (C) 2026 Tufts Technology Services (TTS)
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Alerts read from remove_disabled_project_users' results (user_management's README has their shape)."""

import datetime
import uuid

import pytest
from django.utils import timezone
from django_q.models import Task

from tufts_local.disabled_account_alerts import TASK_FUNC, disabled_account_alerts

pytestmark = [pytest.mark.django_db, pytest.mark.urls("tufts_local.tests.urls")]


def run_result(state="removed", **lists):
    """A result as the task builds it: nothing found, apart from what's given."""
    result = {
        "message": f"{state}:counts",
        "applied": state == "removed",
        "held": state == "held",
        "removal_count": 0,
        "max_removals": 25,
        "members_removed": [],
        "managers_removed": [],
        "projects_without_approver": [],
        "disabled_pis": [],
        "allocation_memberships_removed": [],
    }
    result.update(lists)
    return result


def record_run(result, days_ago=0, success=True, func=TASK_FUNC):
    stopped = timezone.now() - datetime.timedelta(days=days_ago)
    return Task.objects.create(
        id=uuid.uuid4().hex,
        name=f"run-{uuid.uuid4().hex[:8]}",
        func=func,
        started=stopped - datetime.timedelta(seconds=30),
        stopped=stopped,
        success=success,
        result=result,
    )


def pi_entry(username, project_pk, project="lab", enabled_managers=()):
    return {
        "project_pk": project_pk,
        "project": project,
        "username": username,
        "enabled_managers": list(enabled_managers),
    }


def manager_entry(username, project_pk, project="lab", remaining=()):
    return {"project_pk": project_pk, "project": project, "username": username, "remaining_approvers": list(remaining)}


def titles():
    return [(alert.severity, alert.title) for alert in disabled_account_alerts()]


def test_no_runs_means_no_alerts():
    assert disabled_account_alerts() == []


def test_a_run_that_found_nothing_means_no_alerts():
    record_run(run_result())

    assert disabled_account_alerts() == []


def test_other_tasks_and_failed_runs_are_ignored():
    record_run(run_result(disabled_pis=[pi_entry("gonepi", 1)]), func="tufts_local.tasks.something_else")
    record_run("Traceback: boom", success=False)

    assert disabled_account_alerts() == []


def test_a_disabled_pi_of_one_project_links_to_it():
    record_run(run_result(disabled_pis=[pi_entry("gonepi", 7, "smithlab", ["mgr01"])]))

    (alert,) = disabled_account_alerts()

    assert alert.severity == "warning"
    assert alert.title == "PI's account is disabled: gonepi"
    assert alert.link == "/project/7/"
    assert "smithlab" in alert.detail
    assert "mgr01" in alert.detail


def test_a_disabled_pi_of_several_projects_is_one_alert_linking_to_their_projects():
    record_run(run_result(disabled_pis=[pi_entry("gonepi", 7, "smithlab"), pi_entry("gonepi", 8, "smithcourse")]))

    (alert,) = disabled_account_alerts()

    assert alert.title == "PI's account is disabled: gonepi (2 projects)"
    assert alert.link == "/project/?username=gonepi&show_all_projects=on"
    assert "smithlab" in alert.detail and "smithcourse" in alert.detail


def test_only_the_latest_run_says_which_pis_are_disabled():
    record_run(run_result(disabled_pis=[pi_entry("oldpi", 1)]), days_ago=1)
    record_run(run_result(disabled_pis=[pi_entry("gonepi", 2)]))

    assert titles() == [("warning", "PI's account is disabled: gonepi")]


def test_a_dry_run_still_reports_disabled_pis():
    record_run(run_result("dry run", disabled_pis=[pi_entry("gonepi", 2)]))

    assert titles() == [("warning", "PI's account is disabled: gonepi")]


def test_a_held_run_is_a_warning():
    record_run(run_result("held", removal_count=300, max_removals=25))

    (alert,) = disabled_account_alerts()

    assert alert.severity == "warning"
    assert alert.title == "Disabled accounts: removals held"
    assert "300" in alert.detail and "25" in alert.detail
    # any time: the alert reads the task's latest result, however old
    assert alert.link == "/task-report/?search=remove_disabled_project_users&started=any"


def test_a_held_run_followed_by_a_real_one_is_no_longer_reported():
    record_run(run_result("held", removal_count=300), days_ago=1)
    record_run(run_result())

    assert disabled_account_alerts() == []


def test_managers_removed_recently_are_one_info_alert():
    record_run(run_result(managers_removed=[manager_entry("gonemgr", 7, "smithlab", ["pi01"])]), days_ago=2)
    record_run(run_result(managers_removed=[manager_entry("gonemgr2", 8, "jonesdata", ["pi02"])]))

    (alert,) = disabled_account_alerts()

    assert alert.severity == "info"
    assert alert.title == "Disabled accounts: 2 Managers removed in the last 7 days"
    assert "gonemgr (smithlab)" in alert.detail and "gonemgr2 (jonesdata)" in alert.detail
    # any time: the alert reads the task's latest result, however old
    assert alert.link == "/task-report/?search=remove_disabled_project_users&started=any"


def test_managers_removed_longer_ago_drop_off(settings):
    settings.DISABLED_ACCOUNT_ALERT_DAYS = 3
    record_run(run_result(managers_removed=[manager_entry("gonemgr", 7)]), days_ago=4)

    assert disabled_account_alerts() == []


def test_a_dry_runs_managers_arent_reported_as_removed():
    record_run(run_result("dry run", managers_removed=[manager_entry("gonemgr", 7)]))

    assert disabled_account_alerts() == []


def test_a_project_left_without_an_approver_is_a_warning_until_it_drops_off():
    without = {"project_pk": 7, "project": "smithlab"}
    record_run(
        run_result(
            managers_removed=[manager_entry("gonemgr", 7, "smithlab")],
            projects_without_approver=[without],
            disabled_pis=[pi_entry("gonepi", 7, "smithlab")],
        ),
        days_ago=1,
    )
    # the next run finds the PI still disabled, but nobody left to remove
    record_run(run_result(disabled_pis=[pi_entry("gonepi", 7, "smithlab")]))

    alerts = disabled_account_alerts()

    no_approver = [alert for alert in alerts if alert.title == "No enabled approver: smithlab"]
    assert len(no_approver) == 1
    assert no_approver[0].severity == "warning"
    assert no_approver[0].link == "/project/7/"
    assert ("info", "Disabled accounts: 1 Manager removed in the last 7 days") in [
        (alert.severity, alert.title) for alert in alerts
    ]


def test_a_project_without_an_approver_in_two_runs_is_one_alert():
    without = {"project_pk": 7, "project": "smithlab"}
    record_run(run_result(projects_without_approver=[without]), days_ago=1)
    record_run(run_result(projects_without_approver=[without]))

    assert titles().count(("warning", "No enabled approver: smithlab")) == 1


def test_a_result_of_another_shape_is_skipped():
    record_run({"message": "removed:"})
    record_run("not a dict", days_ago=1)

    assert disabled_account_alerts() == []
