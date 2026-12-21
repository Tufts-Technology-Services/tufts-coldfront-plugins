# SPDX-FileCopyrightText: (C) 2026 Tufts Technology Services (TTS)
#
# SPDX-License-Identifier: GPL-3.0-or-later

import csv
import logging

from django.contrib.auth.decorators import login_required, user_passes_test
from django.http import HttpResponse
from django.template.response import TemplateResponse
from django.views.decorators.cache import cache_page
from django.views.decorators.http import require_GET

from coldfront.core.allocation.models import Allocation

from tufts_local import utils
from tufts_local.starfish_utils import get_starfish_usage_data_by_volume, get_starfish_volumes, parse_tags

logger = logging.getLogger(__name__)

STARFISH_CLIENT_KEY = "starfish"
SF_REPORT_CSV_HEADER = ["sf_status", "sf_vol_path", "Resource Allocation", "Project", "Status"]


@login_required
@require_GET
@user_passes_test(lambda u: u.is_superuser)
@cache_page(60 * 5)  # Cache the view for 5 minutes
def sf_report(request):
    """Storage allocations compared with Starfish's top-level directories: a page, or a CSV with ?format=csv."""
    volumes = get_starfish_volumes(STARFISH_CLIENT_KEY)
    report = compare_allocations_with_starfish(starfish_directories(volumes))
    if request.GET.get("format") == "csv":
        return get_csv(
            {"header": SF_REPORT_CSV_HEADER, "rows": sf_report_csv_rows(report)}, filename="starfish_diff_report.csv"
        )
    return TemplateResponse(request, "tufts_local/sf_report.html", {"volumes": volumes, **report})


def normalise_vol_path(vol_path: str) -> str:
    """vol_paths are compared without regard to case or surrounding spaces."""
    return vol_path.lower().strip()


def starfish_directories(volumes) -> dict:
    """Starfish's top-level directories on the volumes, keyed by normalised vol_path."""
    return {
        normalise_vol_path(entry["vol_path"]): entry
        for volume in volumes
        for entry in get_starfish_usage_data_by_volume(volume, STARFISH_CLIENT_KEY)
    }


def compare_allocations_with_starfish(directories: dict) -> dict:
    """
    The differences between the storage allocations and Starfish's directories, under the names the
    report's template reads.
    """
    allocations = (
        Allocation.objects.filter(resources__resource_type__name="Storage")
        .select_related("project__pi", "status")
        .prefetch_related("allocationattribute_set__allocation_attribute_type")
    )
    missing_attribute, not_in_starfish, matched = classify_storage_allocations(allocations, directories)
    owner_mismatches: list[tuple] = []
    approver_mismatches: list[tuple] = []
    for vol_path, allocation in matched.items():
        tags = parse_tags(directories[normalise_vol_path(vol_path)].get("tags_explicit", "").split(","))
        if mismatch := owner_mismatch(vol_path, allocation, tags):
            owner_mismatches.append(mismatch)
        if mismatch := approver_mismatch(vol_path, allocation, tags):
            approver_mismatches.append(mismatch)
    recorded = {normalise_vol_path(value) for allocation in allocations for value in sf_vol_paths_of(allocation)}
    return {
        "missing_starfish_attribute": missing_attribute,
        "not_in_starfish": not_in_starfish,
        "missing_from_coldfront": set(directories) - recorded,
        "owner_mismatches": owner_mismatches,
        "approver_mismatches": approver_mismatches,
    }


def sf_vol_paths_of(allocation) -> list:
    """The allocation's sf_vol_path values, from its prefetched attributes."""
    return [
        attribute.value
        for attribute in allocation.allocationattribute_set.all()
        if attribute.allocation_attribute_type.name == "sf_vol_path"
    ]


def classify_storage_allocations(allocations, directories: dict) -> tuple[list, list, dict]:
    """
    Sort the allocations into (missing an sf_vol_path, sf_vol_path not in Starfish, matched by
    sf_vol_path). Only active allocations count as not in Starfish: an archived allocation's directory
    may have left it.
    """
    missing_attribute, not_in_starfish, matched = [], [], {}
    for allocation in allocations:
        vol_path = next(iter(sf_vol_paths_of(allocation)), None)
        if not vol_path:
            missing_attribute.append(allocation)
        elif normalise_vol_path(vol_path) in directories:
            matched[vol_path] = allocation
        elif allocation.status.name.lower() == "active":
            not_in_starfish.append(allocation)
    return missing_attribute, not_in_starfish, matched


def owner_mismatch(vol_path, allocation, tags: dict):
    """(vol_path, allocation, PI, Starfish owners) unless the directory's Owner tags name just the PI."""
    pi = allocation.project.pi.username
    sf_owners = tags.get("Owner", set())
    if sf_owners == {pi}:
        return None
    return (vol_path, allocation, pi, ", ".join(sorted(sf_owners)))


def approver_mismatch(vol_path, allocation, tags: dict):
    """
    (vol_path, allocation, ColdFront approvers, Starfish approvers) unless the directory's Approver tags
    name the project's active managers. The PI is left out on both sides.
    """
    project = allocation.project
    sf_approvers = tags.get("Approver", set()) - {project.pi.username}
    cf_approvers = set(
        project.projectuser_set.filter(role__name="Manager", status__name="Active").values_list(
            "user__username", flat=True
        )
    ) - {project.pi.username}
    if cf_approvers == sf_approvers:
        return None
    return (vol_path, allocation, cf_approvers, sf_approvers)


def sf_report_csv_rows(report: dict) -> list:
    """The report's rows for the CSV, one per difference, under SF_REPORT_CSV_HEADER."""
    return [
        *(allocation_csv_row("Missing sf_vol_path attribute", a) for a in report["missing_starfish_attribute"]),
        *(allocation_csv_row("sf_vol_path not in Starfish", a) for a in report["not_in_starfish"]),
        *(["In Starfish but not in Coldfront", path, "", "", ""] for path in sorted(report["missing_from_coldfront"])),
        *(
            mismatch_csv_row("Owner mismatch", path, a, f"Coldfront Owner: {cf}, Starfish Owner: {sf}")
            for path, a, cf, sf in report["owner_mismatches"]
        ),
        *(
            mismatch_csv_row(
                "Approver mismatch",
                path,
                a,
                f"Coldfront Approvers: {', '.join(sorted(cf))}, Starfish Approvers: {', '.join(sorted(sf))}",
            )
            for path, a, cf, sf in report["approver_mismatches"]
        ),
    ]


def allocation_csv_row(sf_status, allocation) -> list:
    vol_path = next(iter(sf_vol_paths_of(allocation)), "")
    return [sf_status, vol_path, allocation.get_parent_resource.name, allocation.project.title, allocation.status.name]


def mismatch_csv_row(sf_status, vol_path, allocation, detail) -> list:
    return [sf_status, vol_path, allocation.get_parent_resource.name, allocation.project.title, detail]


def get_csv(data, filename="export.csv"):
    response = HttpResponse(
        content_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
    writer = csv.writer(response)
    # Write CSV header
    writer.writerow(data["header"])
    # Write CSV data row
    for row in data["rows"]:
        writer.writerow(row)
    return response


@user_passes_test(lambda u: u.is_superuser)
@require_GET
def not_updated_report(request):
    """
    View for the not updated report. Shows storage allocations not updated with latest usage and quota information.
    Used to identify allocations that need attention.
    todo: move to storage plugin
    """
    data = utils.not_updated_report()
    return TemplateResponse(request, "tufts_local/not_updated_report.html", data)
