"""Backward-compatibility shim re-exporting gemini_web.browser.account_pool."""

from __future__ import annotations

import sys

from gemini_web.browser import account_pool as _impl
from gemini_web.browser.account_pool import *  # noqa: F401,F403

sys.modules[__name__] = _impl
