# SPDX-FileCopyrightText: (C) 2026 Tufts Technology Services (TTS)
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""
The project creation form can give a new project an Admin Group, named `{key}admin`.

The user_management plugin keeps the project's PI and Managers in it, and course folders belong to it
(coldfront-user-management-plugin docs/admin-group-plan.md). The name is checked like the Group's: no
project uses it yet, and no AD entry has it.
"""

from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse

from coldfront.core.field_of_science.models import FieldOfScience
from coldfront.core.project.models import (
    AttributeType,
    Project,
    ProjectAttribute,
    ProjectAttributeType,
    ProjectStatusChoice,
)

from tufts_local.constants import ADMIN_GROUP_ATTRIBUTE_NAME
from tufts_local.forms import RequiredProjectAttributeForm


@pytest.fixture
def owner(db):
    return get_user_model().objects.create(username="owner01")


@pytest.fixture
def ad_entries(owner):
    """The form's AD lookups: the owner exists, and AD has an entry for each name in the returned set."""
    existing = set()
    with (
        patch("tufts_local.forms.create_user", return_value=owner),
        patch("tufts_local.forms.entry_exists", side_effect=lambda name: name in existing),
    ):
        yield existing


@pytest.fixture
def unreachable_ad_for(ad_entries):
    """Make the AD lookup fail for each name in the returned set; others are answered as ad_entries."""
    failing = set()

    def look_up(name):
        if name in failing:
            raise ConnectionError(f"can't reach AD to look up {name}")
        return name in ad_entries

    with patch("tufts_local.forms.entry_exists", side_effect=look_up):
        yield failing


@pytest.fixture
def attribute_types(db, roles, statuses):
    """The choices and attribute types project creation looks up, the Admin Group's included."""
    FieldOfScience.objects.get_or_create(pk=FieldOfScience.DEFAULT_PK, defaults={"description": "Other"})
    ProjectStatusChoice.objects.get_or_create(name="Active")
    text = AttributeType.objects.get_or_create(name="Text")[0]
    for name in ("Project Key", "Group", "users_managed", ADMIN_GROUP_ATTRIBUTE_NAME):
        ProjectAttributeType.objects.get_or_create(name=name, attribute_type=text)


def form_for(**data):
    return RequiredProjectAttributeForm(data={"owner": "owner01", "project_key": "c27sp1bio0196", **data})


# --- the form ----------------------------------------------------------------------------------------


def test_ticked_it_names_the_admin_group_after_the_key(ad_entries, attribute_types):
    form = form_for(admin_group="on")

    assert form.is_valid(), form.errors
    assert form.cleaned_data["admin_group_name"] == "c27sp1bio0196admin"


def test_unticked_there_is_no_admin_group(ad_entries, attribute_types):
    form = form_for()

    assert form.is_valid(), form.errors
    assert form.cleaned_data["admin_group_name"] is None


def test_an_admin_group_ad_already_has_is_refused(ad_entries, attribute_types):
    ad_entries.add("c27sp1bio0196admin")

    form = form_for(admin_group="on")

    assert not form.is_valid()
    assert (
        "Existing Active Directory entry for name 'c27sp1bio0196admin'. Please choose a different project key."
        in form.non_field_errors()
    )


@pytest.mark.parametrize("attribute_name", ["Group", ADMIN_GROUP_ATTRIBUTE_NAME])
def test_an_admin_group_a_project_already_uses_is_refused(attribute_name, ad_entries, attribute_types, project):
    ProjectAttribute.objects.create(
        project=project,
        proj_attr_type=ProjectAttributeType.objects.get(name=attribute_name),
        value="C27SP1BIO0196ADMIN",
    )

    form = form_for(admin_group="on")

    assert not form.is_valid()
    assert "A project already uses the group 'c27sp1bio0196admin'." in form.non_field_errors()


def test_without_the_admin_group_attribute_type_it_is_refused(ad_entries, attribute_types):
    """The type comes from user_management's migration: without it the project would silently get none."""
    ProjectAttributeType.objects.filter(name=ADMIN_GROUP_ATTRIBUTE_NAME).delete()

    form = form_for(admin_group="on")

    assert not form.is_valid()
    assert (
        f"Admin groups aren't available yet: there's no '{ADMIN_GROUP_ATTRIBUTE_NAME}' project attribute type."
        in form.non_field_errors()
    )


def test_a_group_ad_already_has_is_refused_with_the_plain_message(ad_entries, attribute_types):
    """Not wrapped again as "Invalid group name: [...]"."""
    ad_entries.add("c27sp1bio0196")

    form = form_for()

    assert not form.is_valid()
    assert form.non_field_errors() == [
        "Existing Active Directory entry for name 'c27sp1bio0196'. Please choose a different name."
    ]


@pytest.mark.parametrize(
    "unreachable, ticked",
    [("c27sp1bio0196", False), ("c27sp1bio0196admin", True)],
    ids=["group", "admin group"],
)
def test_an_ad_lookup_that_fails_is_a_form_error_not_a_crash(unreachable, ticked, unreachable_ad_for, attribute_types):
    unreachable_ad_for.add(unreachable)

    form = form_for(admin_group="on") if ticked else form_for()

    assert not form.is_valid()
    [error] = form.non_field_errors()
    assert error.startswith(f"Couldn't check Active Directory for '{unreachable}'")
    assert "can't reach AD" in error


def test_an_empty_key_is_a_form_error_not_a_crash(ad_entries, attribute_types):
    form = form_for(project_key="")

    assert not form.is_valid()
    assert "project_key" in form.errors


# --- the view ----------------------------------------------------------------------------------------------


@pytest.mark.urls("tufts_local.tests.urls")
@pytest.mark.parametrize("ticked, expected", [(True, ["c27sp1bio0196admin"]), (False, [])])
def test_the_new_project_gets_the_admin_group_only_when_ticked(ticked, expected, client, ad_entries, attribute_types):
    client.force_login(get_user_model().objects.create(username="rdms_admin", is_superuser=True))
    data = {"description": "Biology 196, spring 2027.", "owner": "owner01", "project_key": "c27sp1bio0196"}
    if ticked:
        data["admin_group"] = "on"

    response = client.post(reverse("admin-project-create"), data)

    assert response.status_code == 302
    project = Project.objects.get()
    admin_groups = ProjectAttribute.objects.filter(project=project, proj_attr_type__name=ADMIN_GROUP_ATTRIBUTE_NAME)
    assert list(admin_groups.values_list("value", flat=True)) == expected
