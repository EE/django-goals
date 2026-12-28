from contextlib import ExitStack, contextmanager
from typing import Any, Iterator

from django.conf import settings
from django.utils.module_loading import import_string


@contextmanager
def middleware(setting: str, subject: Any) -> Iterator[None]:
    """
    Enter context managers listed in the setting, each called with the subject.
    """
    with ExitStack() as stack:
        for path in getattr(settings, setting, []):
            stack.enter_context(import_string(path)(subject))
        yield
