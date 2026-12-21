# SPDX-FileCopyrightText: (C) 2026 Tufts Technology Services (TTS)
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The Starfish report: storage allocations compared with Starfish's top-level directories."""

import csv
import io
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.urls import reverse

from coldfront.core.allocation.models import (
    Allocation,
    AllocationAttributeType,
    AllocationStatusChoice,
    AttributeType,
)
from coldfront.core.project.models import ProjectUser
from coldfront.core.resource.models import Resource, ResourceType

User = get_user_model()

pytestmark = pytest.mark.urls("tufts_local.tests.urls")


@pytest.fixture(autouse=True)
def no_cached_report():
    """The view is behind cache_page, and the test cache would hand one test's page to the next."""
    cache.clear()
    yield
    cache.clear()


@pytest.fixture(autouse=True)
def branding_templates(settings, tmp_path):
    """
    A stand-in for coldfront-branding's allocation/detail/allocation_status.html, which the page
    includes. Branding is deployed alongside the plugins, not installed with them.
    """
    status_template = tmp_path / "allocation" / "detail" / "allocation_status.html"
    status_template.parent.mkdir(parents=True)
    status_template.write_text("{{ allocation.status.name }}")
    # a new TEMPLATES, not an edit inside it: the settings fixture only puts back what is assigned
    first, *rest = settings.TEMPLATES
    settings.TEMPLATES = [{**first, "DIRS": [*first["DIRS"], str(tmp_path)]}, *rest]


@pytest.fixture
def starfish():
    """Starfish's top-level directories: fill in starfish[volume] with directory() entries."""
    volumes = {}
    with (
        patch("tufts_local.views.reports.get_starfish_volumes", side_effect=lambda client_key: list(volumes)),
        patch(
            "tufts_local.views.reports.get_starfish_usage_data_by_volume",
            side_effect=lambda volume, client_key: volumes[volume],
        ),
    ):
        yield volumes


@pytest.fixture
def admin_client(client, db):
    client.force_login(User.objects.create(username="admin", is_superuser=True))
    return client


def directory(vol_path, owners=(), approvers=(), other_tags=()):
    tags = [f"Owner:{o}" for o in owners] + [f"Approver:{a}" for a in approvers] + list(other_tags)
    return {"vol_path": vol_path, "tags_explicit": ",".join(tags)}


def add_storage(project, vol_path=None, status="Active", resource_name="Tier 1"):
    """Give the project a storage allocation, with vol_path as its sf_vol_path if there is one."""
    resource, _ = Resource.objects.get_or_create(
        name=resource_name,
        defaults={
            "description": resource_name,
            "resource_type": ResourceType.objects.get_or_create(name="Storage", defaults={"description": "x"})[0],
        },
    )
    allocation = Allocation.objects.create(
        project=project, status=AllocationStatusChoice.objects.get_or_create(name=status)[0], justification="why"
    )
    allocation.resources.add(resource)
    if vol_path is not None:
        allocation.allocationattribute_set.create(
            allocation_attribute_type=AllocationAttributeType.objects.get_or_create(
                name="sf_vol_path", defaults={"attribute_type": AttributeType.objects.get_or_create(name="Text")[0]}
            )[0],
            value=vol_path,
        )
    return allocation


def add_manager(project, username, roles, statuses, status="Active"):
    user = User.objects.create(username=username)
    return ProjectUser.objects.create(project=project, user=user, role=roles["Manager"], status=statuses[status])


def get_report(client, **params):
    response = client.get(reverse("sf-report"), params)
    assert response.status_code == 200
    return response


def csv_rows(response):
    return list(csv.reader(io.StringIO(response.content.decode())))


class TestAccess:
    def test_a_non_superuser_is_sent_to_log_in(self, client, db, starfish):
        client.force_login(User.objects.create(username="someone"))

        response = client.get(reverse("sf-report"))

        assert response.status_code == 302
        assert "login" in response.url


class TestAllocations:
    def test_an_allocation_without_an_sf_vol_path_is_listed_as_missing_it(self, admin_client, project, starfish):
        allocation = add_storage(project)

        response = get_report(admin_client)

        assert response.context["missing_starfish_attribute"] == [allocation]

    def test_an_active_allocation_whose_directory_isnt_in_starfish_is_listed(self, admin_client, project, starfish):
        starfish["projects"] = []
        allocation = add_storage(project, "projects:/gone")

        response = get_report(admin_client)

        assert response.context["not_in_starfish"] == [allocation]

    def test_an_inactive_allocation_whose_directory_isnt_in_starfish_isnt(self, admin_client, project, starfish):
        starfish["projects"] = []
        add_storage(project, "projects:/archived", status="Expired")

        response = get_report(admin_client)

        assert response.context["not_in_starfish"] == []

    def test_a_starfish_directory_with_no_allocation_is_listed_in_lower_case(self, admin_client, project, starfish):
        starfish["projects"] = [directory("projects:/Orphan ")]

        response = get_report(admin_client)

        assert response.context["missing_from_coldfront"] == {"projects:/orphan"}

    def test_vol_paths_match_whatever_their_case_and_spacing(self, admin_client, project, starfish):
        starfish["projects"] = [directory("Projects:/Ocean", owners=["pi01"])]
        add_storage(project, " projects:/ocean ")

        response = get_report(admin_client)

        assert response.context["not_in_starfish"] == []
        assert response.context["missing_from_coldfront"] == set()
        assert response.context["owner_mismatches"] == []


class TestOwners:
    def test_an_owner_tag_naming_the_pi_is_no_mismatch(self, admin_client, project, starfish):
        starfish["projects"] = [directory("projects:/ocean", owners=["pi01"])]
        add_storage(project, "projects:/ocean")

        response = get_report(admin_client)

        assert response.context["owner_mismatches"] == []

    def test_an_owner_tag_naming_someone_else_is_listed_once(self, admin_client, project, starfish):
        starfish["projects"] = [directory("projects:/ocean", owners=["someone"])]
        allocation = add_storage(project, "projects:/ocean")

        response = get_report(admin_client)

        assert response.context["owner_mismatches"] == [("projects:/ocean", allocation, "pi01", "someone")]

    def test_a_directory_with_no_owner_tag_is_listed_with_no_starfish_owner(self, admin_client, project, starfish):
        starfish["projects"] = [directory("projects:/ocean", approvers=["mgr01"])]
        allocation = add_storage(project, "projects:/ocean")

        response = get_report(admin_client)

        assert response.context["owner_mismatches"] == [("projects:/ocean", allocation, "pi01", "")]

    def test_several_owner_tags_are_listed_once_with_all_their_names(self, admin_client, project, starfish):
        starfish["projects"] = [directory("projects:/ocean", owners=["pi01", "someone"])]
        allocation = add_storage(project, "projects:/ocean")

        response = get_report(admin_client)

        assert response.context["owner_mismatches"] == [("projects:/ocean", allocation, "pi01", "pi01, someone")]


class TestApprovers:
    def test_approver_tags_naming_the_active_managers_are_no_mismatch(
        self, admin_client, project, roles, statuses, starfish
    ):
        add_manager(project, "mgr01", roles, statuses)
        add_manager(project, "gone01", roles, statuses, status="Removed")
        starfish["projects"] = [directory("projects:/ocean", owners=["pi01"], approvers=["mgr01"])]
        add_storage(project, "projects:/ocean")

        response = get_report(admin_client)

        assert response.context["approver_mismatches"] == []

    def test_the_pi_is_left_out_on_both_sides(self, admin_client, project, starfish):
        starfish["projects"] = [directory("projects:/ocean", owners=["pi01"], approvers=["pi01"])]
        add_storage(project, "projects:/ocean")

        response = get_report(admin_client)

        assert response.context["approver_mismatches"] == []

    def test_different_approvers_are_listed(self, admin_client, project, roles, statuses, starfish):
        add_manager(project, "mgr01", roles, statuses)
        starfish["projects"] = [directory("projects:/ocean", owners=["pi01"], approvers=["mgr02"])]
        allocation = add_storage(project, "projects:/ocean")

        response = get_report(admin_client)

        assert response.context["approver_mismatches"] == [("projects:/ocean", allocation, {"mgr01"}, {"mgr02"})]

    def test_a_directory_with_no_tags_at_all_is_listed_if_the_project_has_managers(
        self, admin_client, project, roles, statuses, starfish
    ):
        add_manager(project, "mgr01", roles, statuses)
        starfish["projects"] = [directory("projects:/ocean")]
        allocation = add_storage(project, "projects:/ocean")

        response = get_report(admin_client)

        assert response.context["approver_mismatches"] == [("projects:/ocean", allocation, {"mgr01"}, set())]

    def test_a_directory_with_no_tags_at_all_is_no_mismatch_if_the_project_has_no_managers(
        self, admin_client, project, starfish
    ):
        starfish["projects"] = [directory("projects:/ocean")]
        add_storage(project, "projects:/ocean")

        response = get_report(admin_client)

        assert response.context["approver_mismatches"] == []


class TestPage:
    def test_the_page_shows_each_kind_of_difference(self, admin_client, project, roles, statuses, starfish):
        add_manager(project, "mgr01", roles, statuses)
        starfish["projects"] = [
            directory("projects:/ocean", owners=["someone"], approvers=["mgr02"]),
            directory("projects:/orphan"),
        ]
        add_storage(project, "projects:/ocean")
        add_storage(project, "projects:/gone", resource_name="Tier 2")

        content = get_report(admin_client).content.decode()

        assert "projects:/orphan" in content
        assert "projects:/gone" in content
        assert "projects:/ocean - Coldfront Owner: pi01, Starfish Owner: someone" in content
        assert "projects:/ocean - Coldfront Approvers: mgr01, Starfish Approvers: mgr02" in content


class TestCsv:
    def test_the_csv_has_a_row_for_each_difference(self, admin_client, project, roles, statuses, starfish):
        add_manager(project, "mgr01", roles, statuses)
        starfish["projects"] = [
            directory("projects:/ocean", owners=["someone"], approvers=["mgr02"]),
            directory("projects:/orphan"),
        ]
        add_storage(project, "projects:/ocean")
        add_storage(project, "projects:/gone", resource_name="Tier 2")
        add_storage(project, resource_name="Tier 3")

        response = get_report(admin_client, format="csv")

        assert response["Content-Type"] == "text/csv"
        assert 'filename="starfish_diff_report.csv"' in response["Content-Disposition"]
        rows = csv_rows(response)
        assert rows[0] == ["sf_status", "sf_vol_path", "Resource Allocation", "Project", "Status"]
        assert sorted(rows[1:]) == sorted(
            [
                ["Missing sf_vol_path attribute", "", "Tier 3", "Ocean Modelling", "Active"],
                ["sf_vol_path not in Starfish", "projects:/gone", "Tier 2", "Ocean Modelling", "Active"],
                ["In Starfish but not in Coldfront", "projects:/orphan", "", "", ""],
                [
                    "Owner mismatch",
                    "projects:/ocean",
                    "Tier 1",
                    "Ocean Modelling",
                    "Coldfront Owner: pi01, Starfish Owner: someone",
                ],
                [
                    "Approver mismatch",
                    "projects:/ocean",
                    "Tier 1",
                    "Ocean Modelling",
                    "Coldfront Approvers: mgr01, Starfish Approvers: mgr02",
                ],
            ]
        )
