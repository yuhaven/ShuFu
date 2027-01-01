"""Transitional v0.1–v0.4 compatibility surface for ShuFu v2 hosts.

Import :class:`CompatRouter` from this package, mount it on an HTTP server,
and delete ``shufu.compat`` when legacy clients are retired.
"""

from .v1_adapter import CompatResponse, CompatRouter

__all__ = ["CompatResponse", "CompatRouter"]
