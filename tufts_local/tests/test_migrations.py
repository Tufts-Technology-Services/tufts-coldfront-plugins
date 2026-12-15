# SPDX-FileCopyrightText: (C) 2026 Tufts Technology Services (TTS)
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The task models moved to task_monitor, whose migration 0002 copies their rows before tufts_local drops them."""

from django.apps import apps
from django.db import migrations
from django.db.migrations.loader import MigrationLoader

MOVED = "0003_move_task_models_to_task_monitor"


def test_the_tables_are_dropped_only_after_task_monitor_copies_them():
    migration = MigrationLoader(None, ignore_no_migrations=True).get_migration("tufts_local", MOVED)

    assert ("task_monitor", "0002_copy_from_tufts_local") in migration.dependencies
    assert all(isinstance(operation, migrations.DeleteModel) for operation in migration.operations)
    assert {operation.name for operation in migration.operations} == {"IgnoredTask", "TaskAcknowledgement"}


def test_tufts_local_has_no_task_models_left():
    assert list(apps.get_app_config("tufts_local").get_models()) == []
