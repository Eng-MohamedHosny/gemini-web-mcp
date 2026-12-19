"""Backward-compatibility shim re-exporting gemini_web.local_mcp.server."""

from __future__ import annotations

import sys

from gemini_web.local_mcp import server as _impl
from gemini_web.local_mcp.server import *  # noqa: F401,F403

if __name__ == "__main__":
    _impl.mcp.run(transport="stdio")
else:
    sys.modules[__name__] = _impl
