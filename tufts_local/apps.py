# SPDX-FileCopyrightText: (C) 2026 Tufts Technology Services (TTS)
#
# SPDX-License-Identifier: GPL-3.0-or-later

from django.apps import AppConfig, apps


class LocalConfig(AppConfig):
    name = "tufts_local"

    def ready(self):
        # importing registers: task_alerts, review_alerts and disabled_account_alerts their alert sources,
        # checks its system checks
        from task_monitor.signals import acknowledgements_changed

        from . import checks, disabled_account_alerts, review_alerts, signals, task_alerts  # noqa: F401

        # the background-task alerts count unacknowledged failures, so they're counted again when those change
        acknowledgements_changed.connect(
            task_alerts.forget_alerts_when_acknowledgements_change, dispatch_uid="tufts_local.task_alerts"
        )

        # coldfront_billing is optional; billing_alerts imports it
        if apps.is_installed("coldfront_billing"):
            from . import billing_alerts  # noqa: F401
