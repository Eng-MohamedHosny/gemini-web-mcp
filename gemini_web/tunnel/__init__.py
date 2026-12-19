"""Cross-platform tunnel management and health checks."""

from gemini_web.tunnel.health import (
    HealthCheckResult,
    check_health,
    check_local_health,
    check_public_health,
)
from gemini_web.tunnel.manager import (
    CloudflaredTunnel,
    TailscaleTunnel,
    TunnelError,
    TunnelInfo,
    detect_available_tunnels,
    extract_quick_tunnel_url,
)

__all__ = [
    "CloudflaredTunnel",
    "HealthCheckResult",
    "TailscaleTunnel",
    "TunnelError",
    "TunnelInfo",
    "check_health",
    "check_local_health",
    "check_public_health",
    "detect_available_tunnels",
    "extract_quick_tunnel_url",
]
