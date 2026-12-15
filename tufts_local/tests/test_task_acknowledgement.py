# SPDX-FileCopyrightText: (C) 2026 Tufts Technology Services (TTS)
#
# SPDX-License-Identifier: GPL-3.0-or-later

import datetime
import uuid
from unittest.mock import MagicMock
from urllib.parse import urlencode

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.contrib.messages.middleware import MessageMiddleware
from django.contrib.sessions.middleware import SessionMiddleware
from django.db import IntegrityError, transaction
from django.http import Http404
from django.test import RequestFactory
from django.utils import timezone
from django_htmx.middleware import HtmxDetails
from django_q.models import Task

from tufts_local.models import IgnoredTask, TaskAcknowledgement
from tufts_local.views import acknowledge_task, unacknowledge_task

TASK_ID = "a" * 32


def make_mock_user(is_superuser=False, is_staff=False):
    user = MagicMock(name="user")
    user.is_authenticated = True
    user.is_superuser = is_superuser
    # spelled out because a MagicMock would otherwise answer every permission check truthily
    user.is_staff = is_staff
    user.username = "rdms_admin"
    return user


def make_real_user(username="rdms_admin", is_superuser=True, is_staff=False):
    """A database user, needed wherever an acknowledgement actually records who made it."""
    return get_user_model().objects.create(username=username, is_superuser=is_superuser, is_staff=is_staff)


def make_task(task_id=TASK_ID, name="add_sf_tags_alloc_activate_1", success=False, minutes_ago=1):
    stopped = timezone.now() - datetime.timedelta(minutes=minutes_ago)
    return Task.objects.create(
        id=task_id,
        name=name,
        func="tufts_local.tasks.index_new_allocation",
        group="starfish",
        started=stopped - datetime.timedelta(seconds=30),
        stopped=stopped,
        success=success,
        result="TimeoutError: not indexed",
    )


@pytest.fixture
def rf():
    return RequestFactory()


def post(rf, view, task_id=TASK_ID, user=None, htmx=False, **data):
    headers = {"HTTP_HX_REQUEST": "true"} if htmx else {}
    request = rf.post(f"/task-acknowledge/{task_id}/", data, **headers)
    # what django_htmx's HtmxMiddleware sets
    request.htmx = HtmxDetails(request)
    request.user = user if user is not None else make_mock_user(is_superuser=True)
    SessionMiddleware(lambda r: None).process_request(request)
    request.session.save()
    MessageMiddleware(lambda r: None).process_request(request)
    return view(request, task_id)


class TestAccess:
    def test_anonymous_user_redirects_to_login(self, rf):
        request = rf.post(f"/task-acknowledge/{TASK_ID}/")
        request.user = AnonymousUser()

        response = acknowledge_task(request, TASK_ID)

        assert response.status_code == 302
        assert "login" in response.url

    def test_ordinary_user_redirects_to_login(self, rf):
        request = rf.post(f"/task-acknowledge/{TASK_ID}/")
        request.user = make_mock_user()

        response = acknowledge_task(request, TASK_ID)

        assert response.status_code == 302
        assert "login" in response.url

    @pytest.mark.parametrize("view", (acknowledge_task, unacknowledge_task))
    def test_get_not_allowed(self, rf, view):
        request = rf.get(f"/task-acknowledge/{TASK_ID}/")
        request.user = make_mock_user(is_superuser=True)

        assert view(request, TASK_ID).status_code == 405


@pytest.mark.django_db
@pytest.mark.urls("tufts_local.tests.urls")
class TestAcknowledging:
    def test_records_who_and_when(self, rf):
        make_task()
        user = make_real_user()
        before = timezone.now()

        post(rf, acknowledge_task, user=user)

        acknowledgement = TaskAcknowledgement.objects.get()
        assert acknowledgement.task_id == TASK_ID
        assert acknowledgement.acknowledged_by == user
        assert acknowledgement.acknowledged_at >= before

    def test_staff_may_acknowledge(self, rf):
        make_task()
        staff = make_real_user(is_superuser=False, is_staff=True)

        post(rf, acknowledge_task, user=staff)

        assert TaskAcknowledgement.objects.get().acknowledged_by == staff

    def test_acknowledging_twice_is_harmless(self, rf):
        """A double-click, a replayed POST and two people on the same row all have to land
        on one acknowledgement rather than an integrity error."""
        make_task()
        first = make_real_user(username="first")
        second = make_real_user(username="second")

        post(rf, acknowledge_task, user=first)
        response = post(rf, acknowledge_task, user=second)

        assert response.status_code in (200, 302)
        acknowledgement = TaskAcknowledgement.objects.get()
        assert acknowledgement.acknowledged_by == first

    def test_successful_tasks_cannot_be_acknowledged(self, rf):
        """Nothing to acknowledge -- and a signed-off success would read as a failure
        someone had dealt with in every query that goes looking for one."""
        make_task(success=True)

        post(rf, acknowledge_task, user=make_real_user())

        assert not TaskAcknowledgement.objects.exists()

    def test_unknown_task_is_a_404(self, rf):
        with pytest.raises(Http404):
            post(rf, acknowledge_task, task_id="f" * 32, user=make_real_user())


@pytest.mark.django_db
@pytest.mark.urls("tufts_local.tests.urls")
class TestUndoing:
    def test_removes_the_acknowledgement(self, rf):
        task = make_task()
        TaskAcknowledgement.objects.create(task=task, acknowledged_by=make_real_user())

        post(rf, unacknowledge_task, user=make_real_user(username="someone_else"))

        assert not TaskAcknowledgement.objects.exists()

    def test_undoing_nothing_is_harmless(self, rf):
        make_task()

        response = post(rf, unacknowledge_task, user=make_real_user())

        assert response.status_code in (200, 302)
        assert not TaskAcknowledgement.objects.exists()


@pytest.mark.django_db
@pytest.mark.urls("tufts_local.tests.urls")
class TestResponses:
    def test_htmx_gets_the_cell_alone(self, rf):
        make_task()

        response = post(rf, acknowledge_task, user=make_real_user(), htmx=True)
        response.render()

        assert response.template_name == "tufts_local/_task_ack_cell.html"
        assert b"Acknowledged" in response.content
        assert b"Undo" in response.content
        # a cell, not a page: nothing to unwrap and no table around it
        assert b"</html>" not in response.content
        assert b"<table" not in response.content

    def test_undo_swaps_the_button_back(self, rf):
        task = make_task()
        TaskAcknowledgement.objects.create(task=task, acknowledged_by=make_real_user())

        response = post(rf, unacknowledge_task, user=make_real_user(username="someone_else"), htmx=True)
        response.render()

        assert b">Ack</button>" in response.content
        assert b"Acknowledged" not in response.content

    def test_a_plain_post_returns_to_the_report(self, rf):
        """Without htmx the buttons are still real forms, so the view has to send the
        reader back to the filter and page they were looking at."""
        make_task()

        response = post(rf, acknowledge_task, user=make_real_user(), return_to="group=starfish&page=2")

        assert response.status_code == 302
        assert response.url == "/task-report/?group=starfish&page=2"

    def test_a_plain_post_without_a_return_target(self, rf):
        make_task()

        response = post(rf, acknowledge_task, user=make_real_user())

        assert response.url == "/task-report/"

    def test_the_swapped_cell_keeps_the_return_target(self, rf):
        """The cell htmx swaps in holds the next click's forms, so it has to carry the
        filter and page forward or the fallback stops working after one use."""
        make_task()

        response = post(rf, acknowledge_task, user=make_real_user(), htmx=True, return_to="group=starfish&page=2")
        response.render()

        assert b'value="group=starfish&amp;page=2"' in response.content


@pytest.mark.django_db
class TestModel:
    def test_str_names_the_task_and_the_person(self):
        task = make_task()
        acknowledgement = TaskAcknowledgement.objects.create(task=task, acknowledged_by=make_real_user())

        assert str(acknowledgement) == f"{TASK_ID} acknowledged by rdms_admin"

    def test_one_acknowledgement_per_task(self):
        task = make_task()
        TaskAcknowledgement.objects.create(task=task)

        with pytest.raises(IntegrityError), transaction.atomic():
            TaskAcknowledgement.objects.create(task=task)

    def test_deleting_the_task_deletes_the_acknowledgement(self):
        task = make_task()
        TaskAcknowledgement.objects.create(task=task)

        task.delete()

        assert not TaskAcknowledgement.objects.exists()

    def test_deleting_the_user_keeps_the_acknowledgement(self):
        """Who signed something off is history; losing the account shouldn't erase it, and
        shouldn't block deleting the account either."""
        user = make_real_user()
        TaskAcknowledgement.objects.create(task=make_task(), acknowledged_by=user)

        user.delete()

        acknowledgement = TaskAcknowledgement.objects.get()
        assert acknowledgement.acknowledged_by is None
        assert str(acknowledgement) == f"{TASK_ID} acknowledged by a deleted user"


@pytest.mark.django_db
@pytest.mark.urls("tufts_local.tests.urls")
class TestBulkAcknowledgement:
    """The endpoint behind an alert's Acknowledge button and the report's "Acknowledge all"."""

    URL = "/task-acknowledge-bulk/"

    @pytest.fixture
    def staff_client(self, client):
        client.force_login(make_real_user(is_superuser=False, is_staff=True))
        return client

    @staticmethod
    def window(**bounds):
        now = timezone.now()
        return "&".join(f"{k}={(now + v).isoformat()}".replace("+", "%2B") for k, v in bounds.items())

    def test_acknowledges_failures_in_the_window(self, staff_client):
        make_task("a" * 32, minutes_ago=1)
        make_task("b" * 32, minutes_ago=90)
        make_task("c" * 32, minutes_ago=5)

        staff_client.post(
            f"{self.URL}?{self.window(since=-datetime.timedelta(minutes=60), before=datetime.timedelta(0))}"
        )

        assert set(TaskAcknowledgement.objects.values_list("task_id", flat=True)) == {"a" * 32, "c" * 32}

    @pytest.mark.parametrize("narrowing", ["name=ncq", "search=ncq&state=failed"])
    def test_refuses_narrowing_it_cant_do(self, staff_client, narrowing):
        """It acknowledges whole windows. A stale page asking for less acknowledges nothing, rather
        than everything in the window."""
        make_task("a" * 32)

        response = staff_client.post(f"{self.URL}?{self.window(before=datetime.timedelta(0))}&{narrowing}")

        assert response.status_code == 400
        assert not TaskAcknowledgement.objects.exists()

    def test_records_who_and_why(self, staff_client):
        make_task("a" * 32)

        staff_client.post(f"{self.URL}?{self.window(before=datetime.timedelta(0))}", {"reason": "  vendor outage  "})

        acknowledgement = TaskAcknowledgement.objects.get()
        assert acknowledgement.acknowledged_by.username == "rdms_admin"
        assert acknowledgement.reason == "vendor outage"

    def test_leaves_successes_and_existing_acknowledgements_alone(self, staff_client):
        make_task("a" * 32, success=True)
        already = make_task("b" * 32)
        TaskAcknowledgement.objects.create(task=already, reason="earlier")

        response = staff_client.post(f"{self.URL}?{self.window(before=datetime.timedelta(0))}", follow=True)

        assert list(TaskAcknowledgement.objects.values_list("reason", flat=True)) == ["earlier"]
        assert "There were no unacknowledged failures to acknowledge." in [str(m) for m in response.context["messages"]]

    def test_before_is_required(self, staff_client):
        make_task("a" * 32)

        response = staff_client.post(self.URL)

        assert response.status_code == 400
        assert not TaskAcknowledgement.objects.exists()

    def test_a_mangled_bound_acknowledges_nothing(self, staff_client):
        make_task("a" * 32)

        response = staff_client.post(f"{self.URL}?before=yesterday")

        assert response.status_code == 400
        assert not TaskAcknowledgement.objects.exists()

    def test_goes_back_to_a_local_next(self, staff_client):
        response = staff_client.post(f"{self.URL}?{self.window(before=datetime.timedelta(0))}", {"next": "/alerts/"})

        assert response.url == "/alerts/"

    def test_ignores_an_offsite_next(self, staff_client):
        response = staff_client.post(
            f"{self.URL}?{self.window(before=datetime.timedelta(0))}", {"next": "https://evil.example/"}
        )

        assert response.url == "/task-report/"

    def test_get_is_not_allowed(self, staff_client):
        assert staff_client.get(f"{self.URL}?{self.window(before=datetime.timedelta(0))}").status_code == 405

    def test_ordinary_users_may_not(self, client):
        client.force_login(make_real_user(username="someone", is_superuser=False))
        make_task("a" * 32)

        response = client.post(f"{self.URL}?{self.window(before=datetime.timedelta(0))}")

        assert response.status_code == 302
        assert not TaskAcknowledgement.objects.exists()


@pytest.mark.django_db
@pytest.mark.urls("tufts_local.tests.urls")
class TestRunAcknowledgement:
    """
    A run's Ack: the failures in the run, worked out again on the server, up to when its page was
    drawn, so it acknowledges what it said and not what failed since.
    """

    @pytest.fixture
    def staff_client(self, client):
        client.force_login(make_real_user(is_superuser=False, is_staff=True))
        return client

    @pytest.fixture
    def in_flight(self, monkeypatch):
        markers = []
        monkeypatch.setattr("coldfront_utils.task_context.markers.tasks_in_flight", lambda: list(markers))
        return markers

    @staticmethod
    def acknowledged():
        return set(TaskAcknowledgement.objects.values_list("task_id", flat=True))

    @staticmethod
    def url(run_key, before=None):
        before = before or timezone.now() + datetime.timedelta(seconds=1)
        return f"/task-acknowledge-run/{run_key}/?{urlencode({'before': before.isoformat()})}"

    def test_acknowledges_the_failures_in_the_run(self, staff_client, add_task):
        top = add_task(success=False, minutes_ago=5)
        child = add_task(group=top.id, minutes_ago=4)
        grandchild = add_task(group=child.id, success=False, minutes_ago=3)
        other = add_task(success=False, minutes_ago=2)

        staff_client.post(self.url(top.id))

        assert self.acknowledged() == {top.id, grandchild.id}
        assert other.id not in self.acknowledged()

    def test_acknowledges_the_links_of_a_chain(self, staff_client, add_task):
        chain = uuid.uuid4().hex
        first = add_task(group=chain, success=False, minutes_ago=3)
        second = add_task(group=chain, success=False, minutes_ago=2)

        staff_client.post(self.url(chain))

        assert self.acknowledged() == {first.id, second.id}

    def test_not_a_failure_since_the_page_was_drawn(self, staff_client, add_task):
        top = add_task(success=False, minutes_ago=5)
        later = add_task(group=top.id, success=False, minutes_ago=0)

        staff_client.post(self.url(top.id, before=timezone.now() - datetime.timedelta(minutes=1)))

        assert self.acknowledged() == {top.id}
        assert later.id not in self.acknowledged()

    def test_a_failure_beneath_a_task_still_running(self, staff_client, add_task, in_flight):
        """The report puts it in the run above the running task, so its Ack must reach it too."""
        top = add_task(minutes_ago=5)
        running = uuid.uuid4().hex
        in_flight.append({"id": running, "group": top.id, "name": "update_quota", "func": "f", "queued": None})
        beneath = add_task(group=running, success=False, minutes_ago=1)

        staff_client.post(self.url(top.id))

        assert self.acknowledged() == {beneath.id}

    def test_however_many_failures_the_run_holds(self, staff_client, add_task):
        """More than Django's 1000-field limit on a POST: the ids aren't posted."""
        chain = uuid.uuid4().hex
        Task.objects.bulk_create(
            [
                Task(
                    id=uuid.uuid4().hex,
                    name=f"link {index}",
                    func="f",
                    group=chain,
                    started=timezone.now() - datetime.timedelta(minutes=5),
                    stopped=timezone.now() - datetime.timedelta(minutes=4),
                    success=False,
                )
                for index in range(1100)
            ]
        )

        staff_client.post(self.url(chain))

        assert len(self.acknowledged()) == 1100

    def test_only_unacknowledged_failures(self, staff_client, add_task):
        top = add_task(minutes_ago=5)
        earlier = add_task(group=top.id, success=False, minutes_ago=4)
        TaskAcknowledgement.objects.create(task=earlier, reason="earlier")

        staff_client.post(self.url(top.id), {"reason": "again"})

        assert list(TaskAcknowledgement.objects.values_list("reason", flat=True)) == ["earlier"]

    def test_including_one_an_ignore_rule_covers(self, staff_client, add_task):
        """The run's Ack counts every failure in it, so it acknowledges every one, or it would never clear."""
        noisy = add_task(name="starfish_poll_17", success=False, minutes_ago=4)
        IgnoredTask.objects.create(field=IgnoredTask.NAME, pattern="starfish_poll")

        staff_client.post(self.url(noisy.id))

        assert self.acknowledged() == {noisy.id}

    @pytest.mark.parametrize("query", ["", "?before=yesterday", "?before=2026-12-14T10:00:00"])
    def test_before_is_required(self, staff_client, add_task, query):
        top = add_task(success=False, minutes_ago=1)

        assert staff_client.post(f"/task-acknowledge-run/{top.id}/{query}").status_code == 400
        assert not TaskAcknowledgement.objects.exists()

    def test_records_who_and_why_and_goes_back(self, staff_client, add_task):
        top = add_task(success=False, minutes_ago=1)

        response = staff_client.post(self.url(top.id), {"reason": " seen ", "next": "/task-report/?started=7d"})

        acknowledgement = TaskAcknowledgement.objects.get()
        assert (acknowledgement.acknowledged_by.username, acknowledgement.reason) == ("rdms_admin", "seen")
        assert response.url == "/task-report/?started=7d"

    def test_ordinary_users_may_not(self, client, add_task):
        client.force_login(make_real_user(username="someone", is_superuser=False))
        top = add_task(success=False, minutes_ago=1)

        assert client.post(self.url(top.id)).status_code == 302
        assert not TaskAcknowledgement.objects.exists()
