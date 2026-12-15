# SPDX-FileCopyrightText: (C) 2026 Tufts Technology Services (TTS)
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Reading what a django-q task stored: its pickled columns, and the one line its result is shown as."""

import logging

from django.db.models import ExpressionWrapper, F, TextField
from django_q.models import Task
from picklefield.fields import PickledObject

logger = logging.getLogger(__name__)


# Task's pickled columns, read raw and unpickled here rather than by the field (see unpickled)
PICKLED_FIELDS = ("args", "kwargs", "result")


class UnreadableValue:
    """
    Stands in for a pickled value this process can't load, such as a result holding an
    instance of a class that has since been renamed or removed. Renders as a short note
    saying so, in the Message column and the detail modal alike.
    """

    def __init__(self, error):
        self.error = error

    def __str__(self):
        return f"<unreadable: {type(self.error).__name__}: {self.error}>"


def with_raw_pickles(tasks):
    """
    Fetch the pickled columns as the text stored in the database, instead of unpickled.

    picklefield swallows a failure to unpickle a value it loads and hands back that stored
    base64 text in its place, so an unloadable result would be shown as a blob of base64
    with nothing to say why. Wrapping the column in a text-typed expression skips the
    field's converter; unpickled() then decodes it where the error can be seen. The columns
    are deferred so each one is fetched once, as text, and not a second time pickled.
    """
    raw = {f"raw_{name}": ExpressionWrapper(F(name), output_field=TextField()) for name in PICKLED_FIELDS}
    return tasks.defer(*PICKLED_FIELDS).annotate(**raw)


def unpickled(task, name):
    """
    One of a task's pickled columns, decoded, or an UnreadableValue saying why it can't be.

    Decoded by the field itself, so its compression and wrapping settings apply. Handing it
    a PickledObject is how picklefield is told the text is certainly a pickle, which makes
    it raise on failure instead of returning the text.
    """
    raw = getattr(task, f"raw_{name}")
    if raw is None:
        return None
    try:
        return Task._meta.get_field(name).to_python(PickledObject(raw))
    except Exception as e:
        logger.warning(f"Could not unpickle {name} of task {task.id}: {type(e).__name__}: {e}")
        return UnreadableValue(e)


def result_message(result):
    """
    The one line the Completed table shows for a task's result.

    The plugins' tasks return a dict carrying a 'message', which is the useful part; anything
    else -- a failure's traceback, a bare string, some other structure -- is shown as text.
    The whole result is in the row's detail modal either way.
    """
    if isinstance(result, dict) and result.get("message") is not None:
        return str(result["message"])
    return "" if result is None else str(result)
