"""Somfy SDN (RS485) protocol layer of the somfy_sdn_rs485 integration, with no Home Assistant imports.

``protocol`` holds the frame format and payload helpers (no I/O), ``bus`` the async bus master over any
serialx URL, ``testing`` an in-memory simulation of Sonesse 30 RS485 motors, and ``cli`` the bench tool.

Only relative imports are used inside this package, so ``tools/sdn_cli.py`` can load it on its own (as a
top-level ``pysomfysdn`` package) without importing the integration or Home Assistant.
"""

from . import protocol
from .bus import SdnBus, SdnError, SdnNack, SdnNotConnected, SdnTimeout

__all__ = ["SdnBus", "SdnError", "SdnNack", "SdnNotConnected", "SdnTimeout", "protocol"]
