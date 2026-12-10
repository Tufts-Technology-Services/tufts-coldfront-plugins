# SPDX-FileCopyrightText: (C) 2026 Tufts Technology Services (TTS)
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""
Removing Starfish tags when another task got there first, and tagging a project when one of its
directories isn't in Starfish.

On 2026-12-10, several tag tasks for one project ran together, each removing the same Approver tags.
Starfish answers a detach naming a tag that's already gone with 404 and removes none of the request's
tags, so the tasks that lost failed and left other tags behind.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.cache import cache

from tufts_local.starfish_utils import DirectoryNotIndexedError, sync_approver_tags, sync_tags
from tufts_local.tasks import update_sf_approver_tags
from tufts_local.tests.test_starfish_approvers import add_member, add_storage, make_project


class FakeHTTPError(Exception):
    """As requests raises it: the response's status code on .response."""

    def __init__(self, status_code):
        super().__init__(f"{status_code} Client Error")
        self.response = SimpleNamespace(status_code=status_code)


class TaggingStarfish:
    """Directories and their tags. A detach naming a tag the directory hasn't got fails the whole request
    with 404, as Starfish's does; `fail_detach` makes a detach of that tag fail with another status."""

    def __init__(self, directories):
        self.tags = {vol_path: set(tags) for vol_path, tags in directories.items()}
        self.detaches = []
        self.fail_detach = {}

    def request_subfolder_query(self, volume):
        return [
            {
                "vol_path": vol_path,
                "logical_size": 0,
                "sync": None,
                "username": "root",
                "groupname": "root",
                "tags_explicit": ",".join(sorted(tags)),
            }
            for vol_path, tags in self.tags.items()
            if vol_path.startswith(f"{volume}:")
        ]

    def add_tag(self, vol_path, tags):
        self.tags[vol_path] |= set(tags)

    def detach_tag(self, vol_path, tags):
        self.detaches.append((vol_path, list(tags)))
        for tag in tags:
            if tag in self.fail_detach:
                raise FakeHTTPError(self.fail_detach[tag])
        if not set(tags) <= self.tags[vol_path]:
            raise FakeHTTPError(404)
        self.tags[vol_path] -= set(tags)

    def lose(self, vol_path, tag):
        """Another task removes the tag, after this one has read the listing."""
        self.tags[vol_path].discard(tag)


@pytest.fixture
def starfish():
    fake = TaggingStarfish({})
    cache.clear()
    with patch("tufts_local.starfish_utils.get_starfish_client", return_value=fake):
        yield fake
    cache.clear()


def read_then_lose(starfish, vol_path, tag):
    """Make the listing show `tag`, but have it gone by the time it's detached."""
    real_query = starfish.request_subfolder_query

    def query(volume):
        listing = real_query(volume)
        starfish.lose(vol_path, tag)
        return listing

    starfish.request_subfolder_query = query


# --- sync_approver_tags ---------------------------------------------------------------------------


def test_stale_approver_tags_are_removed_one_request_each(starfish):
    starfish.tags["projects:lab"] = {"Approver:keep01", "Approver:gone01", "Approver:gone02", "Owner:pi01"}

    result = sync_approver_tags("projects:lab", ["keep01"], "starfish")

    assert starfish.tags["projects:lab"] == {"Approver:keep01", "Owner:pi01"}
    assert sorted(starfish.detaches) == [
        ("projects:lab", ["Approver:gone01"]),
        ("projects:lab", ["Approver:gone02"]),
    ]
    assert sorted(result["removed"]) == ["Approver:gone01", "Approver:gone02"]
    assert result["already_removed"] == []


def test_a_tag_another_task_removed_first_doesnt_stop_the_others(starfish):
    starfish.tags["projects:lab"] = {"Approver:keep01", "Approver:gone01", "Approver:gone02"}
    read_then_lose(starfish, "projects:lab", "Approver:gone01")

    result = sync_approver_tags("projects:lab", ["keep01"], "starfish")

    assert starfish.tags["projects:lab"] == {"Approver:keep01"}
    assert result["removed"] == ["Approver:gone02"]
    assert result["already_removed"] == ["Approver:gone01"]


def test_any_other_error_removing_a_tag_still_fails(starfish):
    starfish.tags["projects:lab"] = {"Approver:gone01"}
    starfish.fail_detach["Approver:gone01"] = 500

    with pytest.raises(FakeHTTPError):
        sync_approver_tags("projects:lab", [], "starfish")


def test_a_directory_starfish_doesnt_list_raises_its_own_error(starfish):
    with pytest.raises(DirectoryNotIndexedError, match="not indexed in Starfish"):
        sync_approver_tags("projects:nolab", ["keep01"], "starfish")


def test_the_not_indexed_error_is_still_a_value_error():
    assert issubclass(DirectoryNotIndexedError, ValueError)


# --- sync_tags, which sets Owner tags ---------------------------------------------------------------


def test_sync_tags_also_tolerates_a_tag_already_removed(starfish):
    starfish.tags["projects:lab"] = {"Owner:old01", "Owner:old02"}
    read_then_lose(starfish, "projects:lab", "Owner:old01")

    sync_tags("projects:lab", ["Owner:new01"], "starfish")

    assert starfish.tags["projects:lab"] == {"Owner:new01"}
    assert sorted(starfish.detaches) == [("projects:lab", ["Owner:old01"]), ("projects:lab", ["Owner:old02"])]


def test_sync_tags_raises_the_not_indexed_error(starfish):
    with pytest.raises(DirectoryNotIndexedError):
        sync_tags("projects:nolab", ["Owner:new01"], "starfish")


# --- update_sf_approver_tags, over a project's directories ------------------------------------------


def test_a_directory_starfish_doesnt_list_is_skipped_and_the_others_tagged(starfish, roles, statuses):
    project = make_project("lab", roles, statuses)
    add_storage(project, "Tier 1 HPC", "projects:oldcourse", status="Expired")
    add_storage(project, "Tier 2", "tier2:lab")
    add_member(project, "approver01", roles["Manager"], statuses["Active"])
    starfish.tags["tier2:lab"] = {"Approver:gone01"}

    updates = update_sf_approver_tags(project.pk)

    assert starfish.tags["tier2:lab"] == {"Approver:approver01"}
    assert {"vol_path": "projects:oldcourse", "skipped": "not indexed in Starfish"} in updates
    assert any(update.get("vol_path") == "tier2:lab" and update.get("added") for update in updates)
