"""Backward-compatibility shim re-exporting gemini_web.browser.gemini_dom."""

from __future__ import annotations

import sys

from gemini_web.browser import gemini_dom as _impl
from gemini_web.browser.gemini_dom import *  # noqa: F401,F403

sys.modules[__name__] = _impl
