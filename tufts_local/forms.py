# SPDX-FileCopyrightText: (C) 2026 Tufts Technology Services (TTS)
#
# SPDX-License-Identifier: GPL-3.0-or-later

from django import forms

from coldfront.core.project.models import Project, ProjectAttribute, ProjectAttributeType

from tufts_local.constants import ADMIN_GROUP_ATTRIBUTE_NAME
from tufts_local.utils import create_user, entry_exists, project_exists


def ad_entry_exists(name):
    """Whether AD has an object with the name, or a ValidationError when AD can't be asked, so a
    failed lookup is a form error rather than a server error."""
    try:
        return entry_exists(name)
    except Exception as e:
        raise forms.ValidationError(f"Couldn't check Active Directory for '{name}': {e}") from e


class AdminProjectCreationForm(forms.ModelForm):
    description = forms.CharField(
        initial=None,
        required=True,
        help_text="Provide a brief description of the project. This will be visible to all users. Must be 10 characters or longer.",
        widget=forms.Textarea(),
    )

    class Meta:
        model = Project
        fields = ["description"]


class RequiredProjectAttributeForm(forms.Form):
    owner = forms.CharField(max_length=10, required=True, disabled=False, label="Project Owner (utln)")
    project_key = forms.SlugField(max_length=50, required=True, disabled=False)
    # group = forms.SlugField(max_length=50, required=True, disabled=False)
    admin_group = forms.BooleanField(
        required=False,
        label="Admin group",
        help_text="Also make a group for the project's PI and Managers, named after the key with 'admin' "
        "added (e.g. bio0196admin). Course folders belong to it.",
    )

    def clean(self):
        cleaned_data = super().clean()
        owner = cleaned_data.get("owner")
        if not owner:
            raise forms.ValidationError("Owner is required.")
        try:
            owner_user = create_user(owner)  # import user from AD and create if not exists
            cleaned_data["owner"] = owner_user
        except Exception as e:
            raise forms.ValidationError(f"{str(e)}")

        if not cleaned_data.get("project_key"):
            # missing or not a valid slug: the field has its own error already
            return cleaned_data
        # new keys are lowercase: storage paths and the group are named from them
        project_key = cleaned_data.get("project_key").lower()
        cleaned_data["project_key"] = project_key
        if ProjectAttribute.objects.filter(value__iexact=project_key, proj_attr_type__name="Project Key").exists():
            raise forms.ValidationError(f"A project with the key '{project_key}' already exists.")
        # validation for group
        group = project_key  # Use project_key as the group name
        # group should be unique across Active Directory objects
        if ProjectAttribute.objects.filter(value__iexact=group, proj_attr_type__name="Group").exists():
            raise forms.ValidationError(f"A group with the name '{group}' already exists.")
        if ad_entry_exists(group):
            raise forms.ValidationError(
                f"Existing Active Directory entry for name '{group}'. Please choose a different name."
            )
        cleaned_data["admin_group_name"] = (
            self.check_admin_group_name(project_key) if cleaned_data.get("admin_group") else None
        )
        return cleaned_data

    @staticmethod
    def check_admin_group_name(project_key):
        """`{key}admin`, checked like the Group: no project uses it yet, and no AD entry has it."""
        if not ProjectAttributeType.objects.filter(name=ADMIN_GROUP_ATTRIBUTE_NAME).exists():
            # user_management's migration makes the type; without it the project would get no admin group
            raise forms.ValidationError(
                f"Admin groups aren't available yet: there's no '{ADMIN_GROUP_ATTRIBUTE_NAME}' project attribute type."
            )
        admin_group = f"{project_key}admin"
        in_use = ProjectAttribute.objects.filter(
            value__iexact=admin_group, proj_attr_type__name__in=["Group", ADMIN_GROUP_ATTRIBUTE_NAME]
        )
        if in_use.exists():
            raise forms.ValidationError(f"A project already uses the group '{admin_group}'.")
        if ad_entry_exists(admin_group):
            raise forms.ValidationError(
                f"Existing Active Directory entry for name '{admin_group}'. Please choose a different project key."
            )
        return admin_group


class UpdateProjectOwnerForm(forms.Form):
    project_key = forms.SlugField(max_length=50, required=True, label="Project Key")
    new_owner = forms.CharField(max_length=10, required=True, label="New Project Owner (utln)")

    def clean_project_key(self):
        project_key = self.cleaned_data["project_key"].lower()
        if not project_exists(project_key):
            raise forms.ValidationError(f"No project found with key '{project_key}'.")
        return project_key

    def clean_new_owner(self):
        return self.cleaned_data["new_owner"].lower().strip()


class ReportFilterForm(forms.Form):
    username = forms.CharField(max_length=50, required=False, label="Username (utln)")
    project_key = forms.SlugField(max_length=50, required=False, label="Project Key")
    project_title = forms.CharField(max_length=100, required=False, label="Project Title")
    billing_code = forms.CharField(max_length=50, required=False, label="Billing Code")


class TaskFilterForm(forms.Form):
    """The task report's filters. Every one matches whole runs: see views/task_report.py."""

    STARTED_CHOICES = [
        ("24h", "Last 24 hours"),
        ("7d", "Last 7 days"),
        ("30d", "Last 30 days"),
        ("any", "Any time"),
    ]
    STATE_CHOICES = [
        ("", "All"),
        ("in_flight", "Running or queued"),
        ("waiting", "Waiting to retry"),
        ("failed", "Has a failure"),
        ("unacknowledged", "Unacknowledged failure"),
        ("acknowledged", "Acknowledged failure"),
        ("success", "Success"),
    ]
    SHOW_CHOICES = [("runs", "Runs, folded"), ("tasks", "Every task, one per row")]

    search = forms.CharField(
        max_length=100,
        required=False,
        label="Search",
        widget=forms.TextInput(attrs={"placeholder": "Name or function"}),
    )
    # free text, so a poll can check it without the list of plugins; the page offers the list
    plugin = forms.CharField(max_length=100, required=False, label="Plugin", widget=forms.Select)
    started = forms.ChoiceField(choices=STARTED_CHOICES, required=False, label="Started")
    state = forms.ChoiceField(choices=STATE_CHOICES, required=False, label="State")
    show = forms.ChoiceField(choices=SHOW_CHOICES, required=False, label="Show")

    def __init__(self, *args, plugins=(), **kwargs):
        super().__init__(*args, **kwargs)
        plugins = list(plugins)
        # one a link asked for stays selected, so the dropdown never reads All while filtering
        asked = (self.data.get("plugin") or "").strip()
        if asked and asked not in plugins:
            plugins.append(asked)
        self.fields["plugin"].widget.choices = [("", "All"), *((plugin, plugin) for plugin in sorted(plugins))]

    def clean_search(self):
        return self.cleaned_data["search"].strip()

    def clean_plugin(self):
        return self.cleaned_data["plugin"].strip()
