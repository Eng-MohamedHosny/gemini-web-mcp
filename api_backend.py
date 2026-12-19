"""Backward-compatibility shim re-exporting gemini_web.browser.api_backend."""

from __future__ import annotations

import sys

from gemini_web.browser import api_backend as _impl
from gemini_web.browser.api_backend import *  # noqa: F401,F403

sys.modules[__name__] = _impl
