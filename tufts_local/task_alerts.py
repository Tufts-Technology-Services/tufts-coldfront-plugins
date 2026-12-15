# SPDX-FileCopyrightText: (C) 2026 Tufts Technology Services (TTS)
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""
The alerts about background tasks: failures that still need attention, and a task queue that can't
run them. The rules are task_monitor's (which failures need attention, how healthy the queue is);
what makes an alert of them is Tufts', and lives here with the other alert sources.
"""

import datetime

from django.template.defaultfilters import pluralize
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlencode
from task_monitor.failures import failure_alert_days, failures_between, recent_window_hours
from task_monitor.queue_health import get_task_queue_health

from tufts_local.alerts import Alert, forget_current_alerts, register_alert_source


def _ack_url(since, before):
    """Where an alert's Acknowledge button posts: the bulk acknowledgement, for exactly its window."""
    window = {key: value.isoformat() for key, value in (("since", since), ("before", before)) if value is not None}
    return f"{reverse('task-acknowledge-bulk')}?{urlencode(window)}"


@register_alert_source("background tasks")
def task_failure_alerts():
    """
    Critical for failures in the recent window (TASK_RECENT_WINDOW_HOURS), a warning for
    unanswered ones before that, back as far as TASK_FAILURE_ALERT_DAYS.

    Counts only, never a task's name, arguments or result: those can hold anything a task was
    given or returned, and the alerts list is no place for it. The detail is on the task report.
    """
    now = timezone.now()
    hours = recent_window_hours()
    recent_start = now - datetime.timedelta(hours=hours)
    days = failure_alert_days()
    earliest = now - datetime.timedelta(days=days) if days else None
    # the report's own default is the last 24 hours, and these alerts go back further
    link = f"{reverse('task-report')}?{urlencode({'started': 'any', 'state': 'unacknowledged'})}"

    # Each alert's Acknowledge button covers the window it counted, bounded by this moment, so
    # it acknowledges what the alert said and not a failure that arrived after it was checked.
    alerts = []
    recent = failures_between(since=recent_start, before=now).count()
    if recent:
        alerts.append(
            Alert(
                "danger",
                f"Background tasks: {recent} failed in the last {hours} hour{pluralize(hours)}",
                detail="Acknowledge them here, or one at a time on the task report, once they have been dealt with.",
                link=link,
                ack_url=_ack_url(recent_start, now),
            )
        )

    earlier = failures_between(since=earliest, before=recent_start).count()
    if earlier:
        window = f" and within the last {days} day{pluralize(days)}" if days else ""
        alerts.append(
            Alert(
                "warning",
                f"Background tasks: {earlier} earlier failure{pluralize(earlier)} not acknowledged",
                detail=f"Failed more than {hours} hour{pluralize(hours)} ago{window}. "
                "Acknowledge them here, or one at a time on the task report.",
                link=link,
                ack_url=_ack_url(earliest, recent_start),
            )
        )
    return alerts


@register_alert_source("task queue")
def task_queue_alerts():
    """Raise an alert only for the red states: amber is a cluster mid-restart, which sorts itself out."""
    health = get_task_queue_health()
    if health.severity != "danger":
        return []
    if health.state == "broker_down":
        detail = f"Background tasks cannot be queued or run. {health.broker_error}"
    else:
        detail = (
            f"No task cluster has reported in the last few seconds, so {health.queued} "
            f"task{pluralize(health.queued)} waiting will not run. A cluster on another host also goes unseen if its Q_CLUSTER name or "
            "SECRET_KEY differs from this server."
        )
    return [Alert("danger", f"Task queue: {health.label.lower()}", detail=detail, link=reverse("task-report"))]


def forget_alerts_when_acknowledgements_change(sender, **kwargs):
    """task_monitor's acknowledgements_changed receiver: the alerts counted the failures, so count again."""
    forget_current_alerts()
