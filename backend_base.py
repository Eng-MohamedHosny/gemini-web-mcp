"""Backward-compatibility shim re-exporting gemini_web.browser.backend_base."""

from __future__ import annotations

import sys

from gemini_web.browser import backend_base as _impl
from gemini_web.browser.backend_base import *  # noqa: F401,F403

sys.modules[__name__] = _impl
