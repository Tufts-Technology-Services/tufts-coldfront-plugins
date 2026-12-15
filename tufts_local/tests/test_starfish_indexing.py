"""A new storage allocation is indexed in Starfish once its share exists, and then tagged.

Indexing used to start when the allocation was activated, alongside the share task that makes
its directory, so the first scans often ran before there was anything to find.
"""

from unittest.mock import patch

import pytest
from coldfront_utils.signals import share_creation_successful
from coldfront_utils.tasks import Rescheduled, RetryLater
from django.contrib.auth import get_user_model
from django.core.cache import cache

from coldfront.core.allocation.models import (
    Allocation,
    AllocationAttributeType,
    AllocationStatusChoice,
    AttributeType,
)
from coldfront.core.allocation.signals import allocation_activate
from coldfront.core.project.models import ProjectUser
from coldfront.core.resource.models import Resource, ResourceType

from tufts_local.starfish_utils import get_starfish_data_by_vol_path, get_starfish_usage_data_by_volume, sync_tags
from tufts_local.tasks import index_new_allocation

VOL_PATH = "tier1:/cluster/tufts/oceanlab"


@pytest.fixture
def allocation(project):
    allocation = Allocation.objects.create(
        project=project, status=AllocationStatusChoice.objects.get_or_create(name="Active")[0], justification="why"
    )
    allocation.allocationattribute_set.create(
        allocation_attribute_type=AllocationAttributeType.objects.get_or_create(
            name="sf_vol_path", defaults={"attribute_type": AttributeType.objects.get_or_create(name="Text")[0]}
        )[0],
        value=VOL_PATH,
    )
    return allocation


@pytest.fixture
def queued():
    with patch("tufts_local.signals.async_task") as async_task:
        yield async_task


@pytest.fixture
def scheduled():
    """The retries @reschedulable schedules, instead of django-q's schedule()."""
    with patch("coldfront_utils.tasks.reschedulable.schedule") as schedule:
        yield schedule


@pytest.fixture
def tagging():
    with (
        patch("tufts_local.tasks.set_sf_owner_tag") as set_sf_owner_tag,
        patch("tufts_local.tasks.update_sf_approver_tags") as update_sf_approver_tags,
    ):
        yield set_sf_owner_tag, update_sf_approver_tags


def starfish_answers(scan_id, status):
    return patch("tufts_local.tasks.add_to_starfish_index", return_value=(scan_id, status))


# --- what starts it -------------------------------------------------------------------------------


def test_a_created_share_queues_indexing(queued, allocation):
    share_creation_successful.send_robust(sender=object(), allocation=allocation, result={})

    queued.assert_called_once()
    assert queued.call_args.args == (index_new_allocation,)
    assert queued.call_args.kwargs["allocation_id"] == allocation.pk
    # the name it has always had, which the task report's ignore rules match on, and no group, so its
    # retries go beneath it on the task report
    assert queued.call_args.kwargs["q_options"] == {"task_name": f"add_sf_tags_alloc_activate_{allocation.pk}"}


def test_with_owner_tags_off_a_created_share_queues_nothing(queued, allocation):
    with patch("tufts_local.signals.SF_OWNER_TAG_PERSIST", False):
        share_creation_successful.send_robust(sender=object(), allocation=allocation, result={})

    queued.assert_not_called()


def test_activating_an_allocation_no_longer_queues_indexing(queued, allocation):
    allocation_activate.send(sender=None, allocation_pk=allocation.pk)

    queued.assert_not_called()


# --- the task -------------------------------------------------------------------------------------


def test_an_indexed_path_is_tagged(allocation, scheduled, tagging):
    set_sf_owner_tag, update_sf_approver_tags = tagging

    with starfish_answers(None, True) as add_to_starfish_index:
        result = index_new_allocation(allocation_id=allocation.pk)

    add_to_starfish_index.assert_called_once_with(VOL_PATH, "starfish", None)
    set_sf_owner_tag.assert_called_once_with(allocation.pk, cached=False)
    update_sf_approver_tags.assert_called_once_with(allocation.project.pk, cached=False)
    scheduled.assert_not_called()
    assert result["message"].startswith("successful:")


def test_a_scan_still_running_is_checked_again_later(allocation, scheduled, tagging):
    with starfish_answers("scan-7", {"state": {"is_running": True}}):
        result = index_new_allocation(allocation_id=allocation.pk)

    assert isinstance(result, Rescheduled)
    retry = scheduled.call_args.kwargs
    assert retry["allocation_id"] == allocation.pk
    # the same scan, not a new one
    assert retry["scan_id"] == "scan-7"
    assert retry["q_options"]["task_name"] == f"add_sf_tags_alloc_activate_{allocation.pk}"
    tagging[0].assert_not_called()


def test_a_scan_that_didnt_find_the_directory_scans_again_later(allocation, scheduled, tagging):
    with starfish_answers(None, False) as add_to_starfish_index:
        result = index_new_allocation(allocation_id=allocation.pk, scan_id="scan-7")

    add_to_starfish_index.assert_called_once_with(VOL_PATH, "starfish", "scan-7")
    assert isinstance(result, Rescheduled)
    # no scan id, so the next run starts a new scan
    assert scheduled.call_args.kwargs["scan_id"] is None
    tagging[0].assert_not_called()


def test_when_retries_run_out_the_task_fails(allocation, scheduled, tagging):
    with starfish_answers(None, False), pytest.raises(RetryLater, match=VOL_PATH):
        index_new_allocation(allocation_id=allocation.pk, retries=0)

    scheduled.assert_not_called()


def test_an_allocation_without_a_vol_path_fails(allocation, scheduled):
    allocation.allocationattribute_set.all().delete()

    with pytest.raises(ValueError, match="sf_vol_path"):
        index_new_allocation(allocation_id=allocation.pk)

    scheduled.assert_not_called()


def test_a_failure_setting_the_tags_fails_the_task(allocation, scheduled, tagging):
    set_sf_owner_tag, _ = tagging
    set_sf_owner_tag.side_effect = RuntimeError("Starfish refused the tag")

    with starfish_answers(None, True), pytest.raises(RuntimeError, match="Starfish refused the tag"):
        index_new_allocation(allocation_id=allocation.pk)

    scheduled.assert_not_called()


# --- against Starfish's listing, cached or not ----------------------------------------------------


class FakeStarfish:
    """A Starfish whose volume listing is whatever `directories` holds when it's asked."""

    def __init__(self, directories):
        self.directories = directories
        self.added = []
        self.detached = []

    def request_subfolder_query(self, volume):
        return [
            {
                "vol_path": vol_path,
                "logical_size": 0,
                "sync": None,
                "username": "root",
                "groupname": "root",
                "tags_explicit": "",
            }
            for vol_path in self.directories
            if vol_path.startswith(f"{volume}:")
        ]

    def get_scan(self, scan_id):
        return {"state": {"is_running": False, "is_successful": True}}

    def add_tag(self, vol_path, tags):
        self.added.append((vol_path, tags))

    def detach_tag(self, vol_path, tags):
        self.detached.append((vol_path, tags))


@pytest.fixture
def starfish():
    fake = FakeStarfish(directories=[])
    cache.clear()
    with (
        patch("tufts_local.starfish_utils.get_starfish_client", return_value=fake),
        patch("tufts_local.starfish_utils.sleep"),
    ):
        yield fake
    cache.clear()


@pytest.fixture
def storage_allocation(allocation, roles, statuses):
    allocation.resources.add(
        Resource.objects.create(
            name="Tier 1", resource_type=ResourceType.objects.get_or_create(name="Storage")[0], is_allocatable=True
        )
    )
    approver = get_user_model().objects.create(username="appr01")
    ProjectUser.objects.create(
        project=allocation.project, user=approver, role=roles["Manager"], status=statuses["Active"]
    )
    return allocation


def test_a_listing_cached_before_the_scan_doesnt_stop_the_tagging(storage_allocation, starfish, scheduled):
    # something read the volume's listing before the new directory was there, and it's still cached
    get_starfish_usage_data_by_volume("tier1", "starfish")
    starfish.directories.append(VOL_PATH)

    result = index_new_allocation(allocation_id=storage_allocation.pk, scan_id="scan-7")

    assert result["message"].startswith("successful:")
    assert (VOL_PATH, ["Owner:pi01"]) in starfish.added
    assert (VOL_PATH, ["Approver:appr01"]) in starfish.added
    scheduled.assert_not_called()


def test_tagging_a_directory_starfish_doesnt_list_fails_clearly(starfish):
    with pytest.raises(ValueError, match="not indexed in Starfish"):
        sync_tags(VOL_PATH, ["Owner:pi01"], "starfish", cached=False)

    assert starfish.added == []


def test_an_uncached_read_refreshes_the_cached_listing(starfish):
    get_starfish_usage_data_by_volume("tier1", "starfish")
    starfish.directories.append(VOL_PATH)

    get_starfish_data_by_vol_path(VOL_PATH, "starfish", cached=False)

    # later cached reads see the directory too, rather than the listing from before it
    assert get_starfish_data_by_vol_path(VOL_PATH, "starfish")["vol_path"] == VOL_PATH


def test_a_fresh_read_updates_the_cached_listing(starfish):
    # cached before the new directory was there
    get_starfish_usage_data_by_volume("tier1", "starfish")
    starfish.directories.append(VOL_PATH)

    assert get_starfish_data_by_vol_path(VOL_PATH, "starfish", cached=False)["vol_path"] == VOL_PATH
    # later readers of the cache see the directory too
    assert get_starfish_data_by_vol_path(VOL_PATH, "starfish")["vol_path"] == VOL_PATH
