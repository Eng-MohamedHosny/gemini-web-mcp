"""Backward-compatibility shim re-exporting gemini_web.browser.ingest."""

from __future__ import annotations

import sys

from gemini_web.browser import ingest as _impl
from gemini_web.browser.ingest import *  # noqa: F401,F403

sys.modules[__name__] = _impl
