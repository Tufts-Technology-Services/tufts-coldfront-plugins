# SPDX-FileCopyrightText: (C) 2026 Tufts Technology Services (TTS)
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""
Alerts from user_management's remove_disabled_project_users task: PIs whose accounts are disabled,
Managers it removed, projects it left without an enabled approver, and runs its cap held back.

The task is another plugin's, so it's found in django-q's task table by name, and its result read
as that plugin's README describes; nothing here imports it. With the task never run, there's
nothing to show.
"""

import datetime
from urllib.parse import urlencode

from django.template.defaultfilters import pluralize
from django.urls import reverse
from django.utils import timezone
from django_q.models import Task

from coldfront.core.utils.common import import_from_settings

from tufts_local.alerts import Alert, register_alert_source

# the task whose results these alerts read
TASK_FUNC = "user_management.tasks.remove_disabled_project_users"

# the keys a result needs to be read here; any other result is skipped
RESULT_KEYS = ("message", "applied", "disabled_pis", "managers_removed", "projects_without_approver")

# how many of a PI's projects an alert names before saying how many more
PROJECTS_NAMED = 5

# how many days a run's removals stay on the alerts list, unless DISABLED_ACCOUNT_ALERT_DAYS says otherwise
DEFAULT_DISABLED_ACCOUNT_ALERT_DAYS = 7


@register_alert_source("disabled accounts")
def disabled_account_alerts():
    """The latest run's disabled PIs and hold, and the last DISABLED_ACCOUNT_ALERT_DAYS' removals."""
    runs = list(results())
    if not runs:
        return []
    days = alert_days()
    _, latest = runs[0]
    alerts = []
    if latest["message"].startswith("held:"):
        alerts.append(
            Alert(
                "warning",
                "Disabled accounts: removals held",
                detail=(
                    f"The last run would have removed {latest.get('removal_count')} memberships, more than its "
                    f"max_removals ({latest.get('max_removals')}), so it removed none. Check the list, then run it "
                    "once with a higher cap."
                ),
                link=task_report_link(),
            )
        )
    alerts.extend(disabled_pi_alerts(latest["disabled_pis"]))

    cutoff = timezone.now() - datetime.timedelta(days=days)
    recent = [result for stopped, result in runs if stopped >= cutoff and result["applied"]]
    without_approver = {}
    managers = []
    for result in reversed(recent):  # oldest first
        managers.extend(result["managers_removed"])
        for project in result["projects_without_approver"]:
            without_approver.setdefault(project["project_pk"], project["project"])
    for project_pk, title in without_approver.items():
        alerts.append(
            Alert(
                "warning",
                f"No enabled approver: {title}",
                detail=(
                    "Its last enabled Manager's account was disabled and removed, and its PI's account is disabled "
                    "too, so nobody can approve its requests. Give it a new PI or archive it."
                ),
                link=reverse("project-detail", args=[project_pk]),
            )
        )
    if managers:
        count = len(managers)
        named = ", ".join(f"{manager['username']} ({manager['project']})" for manager in managers)
        alerts.append(
            Alert(
                "info",
                f"Disabled accounts: {count} Manager{pluralize(count)} removed in the last {days} day{pluralize(days)}",
                detail=f"Their accounts are disabled: {named}.",
                link=task_report_link(),
            )
        )
    return alerts


def alert_days():
    """DISABLED_ACCOUNT_ALERT_DAYS, read on every use, so a settings change needs no code change."""
    return import_from_settings("DISABLED_ACCOUNT_ALERT_DAYS", DEFAULT_DISABLED_ACCOUNT_ALERT_DAYS)


def results():
    """(stopped, result) for each successful run, newest first, skipping results of another shape."""
    for stopped, result in (
        Task.objects.filter(func=TASK_FUNC, success=True).order_by("-stopped").values_list("stopped", "result")
    ):
        if isinstance(result, dict) and all(key in result for key in RESULT_KEYS):
            yield stopped, result


def task_report_link():
    return f"{reverse('task-report')}?{urlencode({'search': TASK_FUNC.rsplit('.', 1)[-1], 'started': 'any'})}"


def disabled_pi_alerts(disabled_pis):
    """One warning per disabled PI, naming their projects and each project's enabled Managers."""
    by_pi = {}
    for entry in disabled_pis:
        by_pi.setdefault(entry["username"], []).append(entry)
    alerts = []
    for username, projects in sorted(by_pi.items()):
        described = [
            f"{project['project']}"
            + (f" (enabled Managers: {', '.join(project['enabled_managers'])})" if project["enabled_managers"] else "")
            for project in projects
        ]
        more = len(described) - PROJECTS_NAMED
        listed = "; ".join(described[:PROJECTS_NAMED]) + (f"; and {more} more" if more > 0 else "")
        if len(projects) == 1:
            title = f"PI's account is disabled: {username}"
            link = reverse("project-detail", args=[projects[0]["project_pk"]])
        else:
            title = f"PI's account is disabled: {username} ({len(projects)} projects)"
            link = f"{reverse('project-list')}?{urlencode({'username': username, 'show_all_projects': 'on'})}"
        alerts.append(
            Alert(
                "warning",
                title,
                detail=f"Give their projects a new PI, or archive them: {listed}.",
                link=link,
            )
        )
    return alerts
