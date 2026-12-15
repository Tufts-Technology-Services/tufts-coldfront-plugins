# SPDX-FileCopyrightText: (C) 2026 Tufts Technology Services (TTS)
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""
The stand-ins for the private Tufts packages live in stubs.py, which tests/settings.py
imports so they are in place before django.setup() populates the app registry. Importing
them here too keeps them available to any collection that doesn't go through settings.
"""

import datetime
import uuid

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone
from django_q.models import Task

from coldfront.core.field_of_science.models import FieldOfScience
from coldfront.core.project.models import (
    Project,
    ProjectStatusChoice,
    ProjectUser,
    ProjectUserRoleChoice,
    ProjectUserStatusChoice,
)

from tufts_local import alerts
from tufts_local.tests import stubs  # noqa: F401
from tufts_local.tests.fakes import FakeBroker


@pytest.fixture(autouse=True)
def fake_broker(monkeypatch):
    """
    Every test gets an in-memory task broker: reachable, empty, no clusters.

    The test settings name no broker, so django-q would try Redis on localhost, and redis-py
    retries a refused connection for seconds -- on every render of a page with the queue panel.
    """
    broker = FakeBroker()
    monkeypatch.setattr("tufts_local.queue_health.get_broker", lambda: broker)
    return broker


@pytest.fixture(autouse=True)
def no_task_markers(monkeypatch):
    """No test reads coldfront_utils' in-flight markers from Redis: there's none, and redis-py retries.

    A test that wants markers patches tufts_local.task_runs' or the view's tasks_in_flight instead.
    """
    monkeypatch.setattr("coldfront_utils.task_context.markers.broker_connection", lambda: None)


@pytest.fixture
def add_task(db):
    """Make a finished django-q Task row. Ids are 32-hex, as django-q's are; times count back from now."""

    def make_task_row(
        task_id=None,
        *,
        group=None,
        name="",
        func="storage.tasks.create_share",
        success=True,
        result="done",
        minutes_ago=0,
        seconds=30,
    ):
        stopped = timezone.now() - datetime.timedelta(minutes=minutes_ago)
        return Task.objects.create(
            id=task_id or uuid.uuid4().hex,
            name=name or uuid.uuid4().hex[:12],
            func=func,
            group=group,
            started=stopped - datetime.timedelta(seconds=seconds),
            stopped=stopped,
            success=success,
            result=result,
        )

    return make_task_row


@pytest.fixture(autouse=True)
def no_billing_role_lookup(monkeypatch, settings):
    """
    Keep coldfront_billing's context processor off the database, where billing is installed.

    It asks has_billing_perm() about request.user on every render, and that queries ProjectUser
    with the user. Many view tests use a MagicMock user, which the query can't take.
    """
    if settings.BILLING_INSTALLED:
        monkeypatch.setattr("coldfront_billing.context_processor.has_billing_perm", lambda user: False)


@pytest.fixture(autouse=True)
def no_cached_alerts(monkeypatch):
    """Each test starts with no alerts held from an earlier test's run of the sources."""
    monkeypatch.setattr(alerts, "_latest", None)


@pytest.fixture
def roles(db):
    return {name: ProjectUserRoleChoice.objects.get_or_create(name=name)[0] for name in ("Manager", "User")}


@pytest.fixture
def statuses(db):
    return {name: ProjectUserStatusChoice.objects.get_or_create(name=name)[0] for name in ("Active", "Removed")}


@pytest.fixture
def project(db, roles, statuses):
    """An active project whose PI, pi01, is also a Manager member, as ColdFront's ProjectCreateView makes them."""
    FieldOfScience.objects.get_or_create(pk=FieldOfScience.DEFAULT_PK, defaults={"description": "Other"})
    pi = get_user_model().objects.create(username="pi01", first_name="Pat", last_name="Investigator")
    project = Project.objects.create(
        title="Ocean Modelling", pi=pi, status=ProjectStatusChoice.objects.get_or_create(name="Active")[0]
    )
    ProjectUser.objects.create(project=project, user=pi, role=roles["Manager"], status=statuses["Active"])
    return project


@pytest.fixture
def su_enabled(settings):
    """django-su's backend and tufts_local's logging action, as production sets them."""
    settings.AUTHENTICATION_BACKENDS = [*settings.AUTHENTICATION_BACKENDS, "django_su.backends.SuBackend"]
    settings.SU_CUSTOM_LOGIN_ACTION = "tufts_local.su.log_su_login"
