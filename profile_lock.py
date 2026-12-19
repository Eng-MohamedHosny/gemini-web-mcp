"""Backward-compatibility shim re-exporting gemini_web.browser.profile_lock."""

from __future__ import annotations

import sys

from gemini_web.browser import profile_lock as _impl
from gemini_web.browser.profile_lock import *  # noqa: F401,F403

sys.modules[__name__] = _impl
