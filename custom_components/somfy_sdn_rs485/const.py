"""Constants for the Somfy SDN integration."""

from datetime import timedelta

DOMAIN = "somfy_sdn_rs485"

CONF_PORT = "port"
CONF_MOTORS = "motors"  # entry data: {address: name}; preset-group data: [address, ...]
CONF_NAME = "name"
CONF_PRESETS = "presets"
CONF_GROUP_MODE = "group_mode"
CONF_GROUP_ADDRESS = "group_address"  # preset-group data in multicast mode: "01.01.xx"
CONF_POLL_INTERVAL = "poll_interval"

SUBENTRY_PRESET_GROUP = "preset_group"

GROUP_MODE_UNICAST = "unicast"
GROUP_MODE_BROADCAST = "broadcast"
GROUP_MODE_MULTICAST = "multicast"  # an SDN group address written into each member motor

DEFAULT_TITLE = "Somfy SDN RS485"
DEFAULT_PRESETS = "1: Preset 1\n2: Preset 2\n3: Preset 3\n4: Preset 4"
DEFAULT_POLL_INTERVAL = 30
FAST_POLL = timedelta(seconds=1)
FAST_POLL_DURATION = 45.0  # seconds of fast polling after a command (shade travel time + margin)
GROUP_SETTLE = 0.5  # seconds after a group/broadcast frame before checking which motors acted on it
IP_MATCH_TOLERANCE = 2  # pulses: a parked motor counts as "at" a stored IP within this distance
PENDING_GRACE = 3.0  # seconds a just-commanded preset is shown before its motors report running

DEFAULT_JOG_STEP = 50  # pulses

ATTR_IP = "ip"
ATTR_MODE = "mode"
ATTR_VALUE = "value"
ATTR_PULSES = "pulses"
ATTR_LIMIT = "limit"
ATTR_PRESET = "preset"

SERVICE_MOVE_TO_IP = "move_to_ip"
SERVICE_MOVE_TO_PULSES = "move_to_pulses"
SERVICE_JOG = "jog"
SERVICE_SET_IP = "set_ip"
SERVICE_SET_LIMIT = "set_limit"
SERVICE_LIMIT_JOG = "limit_jog"
SERVICE_SAVE_PRESET = "save_preset"
SERVICE_READ_SETTINGS = "read_settings"

IP_MODE_CURRENT = "current_position"
IP_MODE_PERCENT = "percent"
IP_MODE_PULSES = "pulses"
IP_MODE_DELETE = "delete"
IP_MODES = (IP_MODE_CURRENT, IP_MODE_PERCENT, IP_MODE_PULSES, IP_MODE_DELETE)


def parse_presets(text: str) -> dict[int, str]:
    """Parse lines of ``<IP index>: <name>`` into {index: name}."""
    presets: dict[int, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        index, sep, name = line.partition(":")
        if not sep:
            index, sep, name = line.partition("=")
        if not sep:
            raise ValueError(f"Missing ':' in preset line {line!r}")
        idx = int(index.strip())
        if not 1 <= idx <= 16:
            raise ValueError(f"IP index must be 1-16, got {idx}")
        name = name.strip()
        if not name:
            raise ValueError(f"Preset {idx} has no name")
        if idx in presets or name in presets.values():
            raise ValueError(f"Duplicate preset {line!r}")
        presets[idx] = name
    if not presets:
        raise ValueError("At least one preset is required")
    return presets
