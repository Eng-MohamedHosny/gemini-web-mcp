"""Backward-compatibility shim re-exporting gemini_web.browser.browser_backend."""

from __future__ import annotations

import sys

from gemini_web.browser import browser_backend as _impl
from gemini_web.browser.browser_backend import *  # noqa: F401,F403

sys.modules[__name__] = _impl
