# SPDX-FileCopyrightText: (C) 2026 Tufts Technology Services (TTS)
#
# SPDX-License-Identifier: GPL-3.0-or-later

import pytest

from tufts_local.checks import check_review_alert_settings


def test_the_defaults_pass():
    assert check_review_alert_settings(None) == []


@pytest.mark.parametrize("days", [0, 1, 7, 30])
def test_allocation_request_alert_days_allowed(settings, days):
    settings.ALLOCATION_REQUEST_ALERT_DAYS = days

    assert check_review_alert_settings(None) == []


@pytest.mark.parametrize("days", [-1, 1.5, "7", True, None])
def test_allocation_request_alert_days_rejected(settings, days):
    settings.ALLOCATION_REQUEST_ALERT_DAYS = days

    assert [error.id for error in check_review_alert_settings(None)] == ["tufts_local.E003"]
