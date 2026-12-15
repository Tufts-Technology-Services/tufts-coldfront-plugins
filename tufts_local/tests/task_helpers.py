# SPDX-FileCopyrightText: (C) 2026 Tufts Technology Services (TTS)
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Small helpers for tests that need a task row or a request user; the task pages' own tests are task_monitor's."""

import datetime
from unittest.mock import MagicMock

from django.contrib.sessions.middleware import SessionMiddleware
from django.utils import timezone
from django_q.models import Task


def make_task(task_id, name, group="starfish", success=True, minutes_ago=0, result="done"):
    stopped = timezone.now() - datetime.timedelta(minutes=minutes_ago)
    return Task.objects.create(
        id=task_id,
        name=name,
        func="tufts_local.tasks.index_new_allocation",
        group=group,
        started=stopped - datetime.timedelta(seconds=30),
        stopped=stopped,
        success=success,
        result=result,
    )


def make_user(is_superuser=False, is_staff=False):
    user = MagicMock(name="user")
    user.is_authenticated = True
    user.is_superuser = is_superuser
    # spelled out because a MagicMock would otherwise answer every permission check truthily
    user.is_staff = is_staff
    user.username = "rdms_admin"
    return user


def add_session(request):
    # rendering the template requires django_su's context processor, which reads request.session
    SessionMiddleware(lambda r: None).process_request(request)
    request.session.save()
