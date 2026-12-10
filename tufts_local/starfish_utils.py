# SPDX-FileCopyrightText: (C) 2026 Tufts Technology Services (TTS)
#
# SPDX-License-Identifier: GPL-3.0-or-later

import logging
from contextlib import contextmanager
from contextvars import ContextVar
from time import sleep

from coldfront_utils import ttl_cache
from storage.utils import get_client_config

from coldfront.core.allocation.models import AllocationAttribute, AllocationAttributeType
from coldfront.core.project.models import ProjectUser, ProjectUserRoleChoice, ProjectUserStatusChoice

from tufts_local.utils import create_user

logger = logging.getLogger(__name__)


@ttl_cache(timeout=60 * 60)
def get_starfish_usage_data_by_volume(volume: str, client_key: str) -> list:
    """
    Helper function to query Starfish API for usage data for all subfolders of a given volume.
    Caches results to avoid redundant API calls.
    """
    sf = get_starfish_client(client_key)
    subfolder_response = sf.request_subfolder_query(volume)
    # we only need certain fields from the response, so we will extract those and store them in a list of dictionaries
    retained_fields = ["vol_path", "logical_size", "sync", "username", "groupname", "tags_explicit"]
    subfolder_response = [{field: i[field] for field in retained_fields} for i in subfolder_response]
    return subfolder_response


def get_starfish_data_by_vol_path(vol_path: str, client_key: str, cached: bool = True) -> dict:
    """
    Helper function to query Starfish API for usage data for a specific subfolder by its volume path.
    Caches results to avoid redundant API calls. cached=False reads the volume's listing afresh and
    caches it in place of the old one, so later cached reads see it too.
    """
    try:
        volume, _ = vol_path.split(":", 1)
    except ValueError as e:
        raise ValueError(f"Invalid vol_path format: '{vol_path}'. Expected format 'volume:path'.") from e

    subfolder_response = (
        get_starfish_usage_data_by_volume(volume, client_key)
        if cached
        else get_starfish_usage_data_by_volume.refresh(volume, client_key)
    )
    sf_entry = next((item for item in subfolder_response if item["vol_path"].lower() == vol_path.lower()), None)
    if not sf_entry:
        logger.warning(f"Subfolder with vol_path '{vol_path}' not found in Starfish.")
        return None
    return sf_entry


def get_starfish_volumes(client_key: str) -> list:
    """
    Helper function to query Starfish API for a list of volumes.
    Caches results to avoid redundant API calls.
    """
    # sf = get_starfish_client(client_key)
    return ["cold", "projects", "rstore-cifs", "rstore-nfs", "tier2", "other"]


def get_starfish_client(client_key: str):
    """
    Helper function to get a Starfish API client instance.
    """
    from starfish_api_client import StarfishAPIClient  # pylint: ignore=import-outside-toplevel

    client_config = get_client_config(client_key)
    return StarfishAPIClient(host=client_config["host"], token=client_config["api_key"])


def flatten_tags(tags: dict) -> list:
    """
    Flatten a dictionary of tags into a list of strings in the format 'key:value'.
    """
    flattened = []
    for key, values in tags.items():
        for value in values:
            flattened.append(f"{key}:{value}")
    return flattened


def parse_tags(tags: list) -> dict:
    """
    Parse a list of tags into a dictionary where keys are tag types and values are a set of tag values
    """
    parsed_tags = {}
    tags = [t.strip() for t in tags if len(t.strip()) > 0]
    for tag in tags:
        if ":" in tag:
            key, value = tag.split(":", 1)
            parsed_tags.setdefault(key.strip(), set()).add(value.strip())
        else:
            logger.warning(f"Tag '{tag}' does not contain a namespace (colon) and will be added to 'other' category.")
            parsed_tags.setdefault("other", set()).add(tag.strip())
    return parsed_tags


class DirectoryNotIndexedError(ValueError):
    """Starfish's listing of a volume doesn't include the directory."""


def detach_tags_one_at_a_time(client, vol_path, tags) -> tuple[list, list]:
    """Detach each of `tags` from `vol_path` in a request of its own; returns (removed, already_removed).

    Starfish refuses a detach naming a tag the directory hasn't got, with 404, and then removes none of
    the request's tags. Another task can remove a tag between this one reading the tags and detaching
    them, so a 404 counts as already removed. Any other error is raised.
    """
    removed, already_removed = [], []
    for tag in tags:
        try:
            client.detach_tag(vol_path, [tag])
        except Exception as e:
            # requests' HTTPError carries the response; anything without one isn't a 404
            if getattr(getattr(e, "response", None), "status_code", None) != 404:
                raise
            logger.info(f"Tag {tag} was already gone from {vol_path}.")
            already_removed.append(tag)
        else:
            removed.append(tag)
    return removed, already_removed


def get_owners_approvers_from_starfish(vol_path, client_key=None, cached=True) -> tuple:
    sf_data = get_starfish_data_by_vol_path(vol_path, client_key, cached=cached)
    if not sf_data:
        raise DirectoryNotIndexedError(f"Directory with vol_path '{vol_path}' is not indexed in Starfish.")
    tags = parse_tags(sf_data.get("tags_explicit", "").split(","))
    return tags.get("Owner", set()), tags.get("Approver", set())


def sync_approver_tags(vol_path, approvers: list, client_key=None, cached=True):
    """
    Synchronize approver tags for a directory indexed by Starfish.
    This function will add or remove approver tags based on the current approvers in Coldfront.
    It will not add tags that are already present, and it will remove tags
    that are not in the provided list.
    It will ignore tag types that are not represented in the provided list.
    If the directory is not indexed, it will raise a ValueError
    """
    _, sf_approvers = get_owners_approvers_from_starfish(vol_path, client_key, cached=False)
    cf_approvers = set(approvers)
    tags_to_add = flatten_tags({"Approver": cf_approvers - sf_approvers})
    tags_to_remove = flatten_tags({"Approver": sf_approvers - cf_approvers})
    client = get_starfish_client(client_key)
    # retrieving starfish data by vol_path is case-insensitive, but adding/removing tags is case-sensitive, so we need to use the vol_path from the starfish data
    sf_data = get_starfish_data_by_vol_path(vol_path, client_key, cached=cached)
    if sf_data is None:
        logger.error(f"Directory with vol_path '{vol_path}' is not indexed in Starfish.")
        raise DirectoryNotIndexedError(f"Directory with vol_path '{vol_path}' is not indexed in Starfish.")
    vol_path = sf_data.get("vol_path")

    if tags_to_add:
        logger.info(f"Adding tags {', '.join(tags_to_add)} to vol_path {vol_path}.")
        client.add_tag(vol_path, tags_to_add)
    removed, already_removed = [], []
    if tags_to_remove:
        logger.info(f"Removing tags {', '.join(tags_to_remove)} from vol_path {vol_path}.")
        removed, already_removed = detach_tags_one_at_a_time(client, vol_path, tags_to_remove)
    return {"vol_path": vol_path, "added": tags_to_add, "removed": removed, "already_removed": already_removed}


def set_project_approvers(project, sf_approvers: set):
    """Make the project's members match the approvers its Starfish directories are tagged with.

    A member tagged as an approver becomes an active Manager; any other active member, a User. The
    PI is left alone, and a tagged approver who isn't a member is added as one. The saves are made
    inside roles_from_starfish(), so they don't queue the tags being written back.
    """
    approver = ProjectUserRoleChoice.objects.get(name="Manager")
    member = ProjectUserRoleChoice.objects.get(name="User")
    active_status = ProjectUserStatusChoice.objects.get(name="Active")
    project_users = project.projectuser_set.all()

    with roles_from_starfish():
        for proj_user in project_users:
            if proj_user.user == project.pi:
                # skip the PI as they should always have the manager role
                continue
            if proj_user.user.username in sf_approvers:
                if proj_user.status != active_status:
                    proj_user.status = active_status
                    proj_user.save()
                set_project_user_role(proj_user, approver)
            else:
                if proj_user.status == active_status:
                    set_project_user_role(proj_user, member)

        # could be approvers in starfish that aren't users or project users yet
        new_users = sf_approvers - set([i[0] for i in project_users.values_list("user__username")])
        for username in new_users:
            user = create_user(username)
            proj_user, _ = ProjectUser.objects.get_or_create(
                user=user, project=project, defaults={"status": active_status, "role": approver}
            )
            proj_user.role = approver
            proj_user.save()


# set while the nightly read-back saves roles from the tags, so those saves don't queue the tags
# being written back to Starfish
_roles_from_starfish = ContextVar("roles_from_starfish", default=False)


@contextmanager
def roles_from_starfish():
    """Mark the project-user saves made inside it as coming from Starfish's tags."""
    token = _roles_from_starfish.set(True)
    try:
        yield
    finally:
        _roles_from_starfish.reset(token)


def writing_roles_from_starfish() -> bool:
    """Whether the current save is being made inside roles_from_starfish()."""
    return _roles_from_starfish.get()


def set_project_user_role(proj_user, role):
    if proj_user.role != role:
        proj_user.role = role
        proj_user.save()


def sync_tags(vol_path, tags: list, client_key, cached=True):
    """
    Synchronize tags for a directory indexed by Starfish.
    This function will add or remove tags based on the current tags in Starfish.
    It will not add tags that are already present, and it will remove tags
    that are not in the provided list.
    It will ignore tag types that are not represented in the provided list.
    If the directory is not indexed, it will raise a ValueError.
    cached=False reads Starfish's listing afresh, for a directory that may be newer than the cached one.
    """
    sf_data = get_starfish_data_by_vol_path(vol_path, client_key, cached=cached)
    if sf_data is None:
        raise DirectoryNotIndexedError(f"Directory with vol_path '{vol_path}' is not indexed in Starfish.")
    existing_tags = parse_tags(sf_data.get("tags_explicit", "").split(","))
    project_tags = parse_tags(tags)
    tags_to_add = {}
    tags_to_remove = {}
    for key, value in project_tags.items():
        if key in existing_tags:
            # match values
            tags_to_add[key] = value - existing_tags[key]
            tags_to_remove[key] = existing_tags[key] - value
        else:
            # add all values for this key
            tags_to_add[key] = value
    client = get_starfish_client(client_key)
    tags_to_add = flatten_tags(tags_to_add)
    if tags_to_add:
        client.add_tag(vol_path, tags_to_add)
    tags_to_remove = flatten_tags(tags_to_remove)
    if tags_to_remove:
        detach_tags_one_at_a_time(client, vol_path, tags_to_remove)


def set_owner_tag(client_key, vol_path, owner: str, cached=True):
    # valid tags: Owner, Group, LabGroup, Approver, Reporting
    sync_tags(vol_path, [f"Owner:{owner.lower()}"], client_key, cached=cached)


def set_approver_tags(client_key, vol_path, approvers: list):
    # valid tags: Owner, Group, LabGroup, Approver, Reporting
    sync_tags(vol_path, [f"Approver:{approver.lower()}" for approver in approvers], client_key)


def match_owner_tags():
    all_vol_paths = AllocationAttribute.objects.filter(allocation_attribute_type__name="sf_vol_path")
    tag_compare = []
    for vp in all_vol_paths:
        vol_path = vp.value
        sf = get_starfish_data_by_vol_path(vol_path, "starfish")  # raises ValueError if not found
        if not sf:
            print(f"Vol path {vol_path} not found in Starfish.")
            continue
        tags = parse_tags(sf.get("tags_explicit", "").split(","))
        if not tags:
            print(f"No tags found for vol_path {vol_path}")
            sf_owner = set()
        else:
            sf_owner = tags.get("Owner", set())
        if len(sf_owner) > 0:
            sf_owner = list(sf_owner)[0]
        else:
            sf_owner = ""
        tag_compare.append(
            {"vol_path": vol_path, "sf_owner": sf_owner, "coldfront_owner": vp.allocation.project.pi.username}
        )
    return tag_compare


def get_sf_volumes_in_coldfront():
    """
    Returns a list of all Starfish volumes that are in Coldfront.
    """
    sf_vol_path = AllocationAttributeType.objects.get(name="sf_vol_path")
    volpaths = AllocationAttribute.objects.filter(allocation_attribute_type=sf_vol_path).values_list("value", flat=True)
    return list(set([i.split(":")[0] for i in list(volpaths)]))


def scan_new_directory(vol_path, client_key):
    client = get_starfish_client(client_key)
    volume, path = vol_path.split(":", 1)
    r = client.scan_new(volume, path)
    scan_id = r["id"]
    return scan_id


def add_to_starfish_index(vol_path, client_key, scan_id=None, wait=5):
    """
    Add a top level directory to the index by initiating a scan of depth 0.
    This is useful when a new project directory is created and needs to be tagged.
    args:
        vol_path (str): The volume path to add to the Starfish index.
        client_key (str): The key to authenticate with the Starfish client.
        scan_id (str, optional): The ID of an existing scan. If None, a new scan will be initiated.
        wait (int, optional): The number of seconds to wait between checking the scan status. Default is 5.
    return: tuple(scan_id, success) where scan_id is the ID of the initiated scan and success is a boolean indicating whether the directory was successfully added to the index.
    """
    if scan_id is None:
        entry = get_starfish_data_by_vol_path(vol_path, client_key, cached=False)
        if entry is not None:
            # no need to add the directory to the index
            return None, True

        scan_id = scan_new_directory(vol_path, client_key)

    sleep(wait)
    client = get_starfish_client(client_key)
    status = client.get_scan(scan_id)
    if not status["state"]["is_running"]:
        if status["state"]["is_successful"]:
            sleep(5)  # wait a bit for the scan to complete
            # if the directory does not exist, the scan will still be considered successful, so we need to check
            entry = get_starfish_data_by_vol_path(vol_path, client_key, cached=False)
            if entry is None:
                return None, False
            return scan_id, True
        else:
            raise RuntimeError(f"Scan {scan_id} failed with error: {status['reason']}")
    return scan_id, status
