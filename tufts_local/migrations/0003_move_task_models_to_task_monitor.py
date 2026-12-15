# SPDX-FileCopyrightText: (C) 2026 Tufts Technology Services (TTS)
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""
IgnoredTask and TaskAcknowledgement moved to task_monitor, whose migration 0002 copies their rows from
these tables. It must run first, so this depends on it.
"""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("tufts_local", "0002_taskacknowledgement"),
        ("task_monitor", "0002_copy_from_tufts_local"),
    ]

    operations = [
        migrations.DeleteModel(name="TaskAcknowledgement"),
        migrations.DeleteModel(name="IgnoredTask"),
    ]
