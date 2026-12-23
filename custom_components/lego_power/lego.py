"""Helpers for building LEGO Wireless Protocol v3 messages.

Only the small subset of the protocol required to start and stop a motor on a
LEGO Powered Up hub is implemented here. See the official specification:
https://lego.github.io/lego-ble-wireless-protocol-docs/

All commands are "Port Output Commands" (message type ``0x81``) using the
``WriteDirectModeData`` sub command (``0x51``) with direct power mode (``0x00``),
which is the universal way to drive a basic motor on any Powered Up port.
"""

from __future__ import annotations

# Common message fields.
HUB_ID = 0x00
MSG_PORT_OUTPUT_COMMAND = 0x81
# Startup (execute immediately, 0x10) + completion (request feedback, 0x01).
STARTUP_AND_COMPLETION = 0x11
SUBCMD_WRITE_DIRECT_MODE_DATA = 0x51
MOTOR_POWER_MODE = 0x00

# Special power values understood by the hub.
POWER_FLOAT = 0  # Coast / let the motor spin freely.
POWER_BRAKE = 127  # Actively hold position.


def _signed_byte(value: int) -> int:
    """Return ``value`` (-128..127) as an unsigned byte (two's complement)."""
    return value & 0xFF


def _port_output(port: int, payload: bytes) -> bytes:
    """Build a Port Output / WriteDirectModeData message for ``port``."""
    body = bytes(
        [
            HUB_ID,
            MSG_PORT_OUTPUT_COMMAND,
            port & 0xFF,
            STARTUP_AND_COMPLETION,
            SUBCMD_WRITE_DIRECT_MODE_DATA,
            MOTOR_POWER_MODE,
        ]
    ) + payload
    # The first byte is the total message length, including itself.
    return bytes([len(body) + 1]) + body


def set_motor_power(port: int, power: int) -> bytes:
    """Build a command setting direct motor power (``-100``..``100``)."""
    power = max(-100, min(100, int(power)))
    return _port_output(port, bytes([_signed_byte(power)]))


def stop_motor(port: int, *, brake: bool = False) -> bytes:
    """Build a command stopping the motor (coast by default, or brake)."""
    value = POWER_BRAKE if brake else POWER_FLOAT
    return _port_output(port, bytes([_signed_byte(value)]))


# Hub Properties (message type 0x01), used to read the battery level.
MSG_HUB_PROPERTIES = 0x01
HUB_PROPERTY_BATTERY_VOLTAGE = 0x06  # Battery level in percent (uint8, 0-100).
HUB_PROPERTY_OP_ENABLE_UPDATES = 0x02
HUB_PROPERTY_OP_REQUEST_UPDATE = 0x05
HUB_PROPERTY_OP_UPDATE = 0x06


def hub_property(prop: int, operation: int) -> bytes:
    """Build a Hub Properties message (enable updates, request update, ...)."""
    return bytes([0x05, HUB_ID, MSG_HUB_PROPERTIES, prop & 0xFF, operation & 0xFF])


def parse_battery(data: bytes) -> int | None:
    """Return the battery level (0-100) from a hub notification, else None."""
    if (
        len(data) >= 6
        and data[2] == MSG_HUB_PROPERTIES
        and data[3] == HUB_PROPERTY_BATTERY_VOLTAGE
        and data[4] == HUB_PROPERTY_OP_UPDATE
    ):
        return max(0, min(100, data[5]))
    return None
