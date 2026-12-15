# SPDX-FileCopyrightText: (C) 2026 Tufts Technology Services (TTS)
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""
Combined urlconf for tests that need to fully render a tufts_local template: the
common/base.html navbar reverses coldfront core url names, while tufts_local's own
templates reverse tufts_local url names, but ROOT_URLCONF in production only exposes
the coldfront core urlconf directly. Use `@pytest.mark.urls('tufts_local.tests.urls')`
for tests that call response.render() on a tufts_local view.
"""

from django.apps import apps
from django.urls import include, path

urlpatterns = [
    path("", include("coldfront.config.urls")),
    path("", include("task_monitor.urls")),
    path("", include("tufts_local.urls")),
]

# as production's local_urls adds it, where billing is installed
if apps.is_installed("coldfront_billing"):
    urlpatterns.append(path("billing/", include("coldfront_billing.urls")))

# django-su's pages, where coldfront's own urls only mount them if its backend is configured
urlpatterns.append(path("su/", include("django_su.urls")))


# a namespaced route, as a plugin with an app_name would have, for the read-only allowlist's tests
def _plugin_report(request):
    from django.http import HttpResponse

    return HttpResponse("report")


urlpatterns.append(path("plugin-test/", include(([path("report/", _plugin_report, name="report")], "plugin_test"))))
