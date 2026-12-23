"""Bluetooth connection manager for a single LEGO Powered Up hub."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging

from bleak.exc import BleakError
from bleak_retry_connector import (
    BleakClientWithServiceCache,
    establish_connection,
)

from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant

from . import lego
from .const import LEGO_HUB_CHARACTERISTIC_UUID, MAX_SPEED, MIN_SPEED

_LOGGER = logging.getLogger(__name__)

# How many times bleak-retry-connector retries a single connection attempt.
_CONNECT_ATTEMPTS = 3

# Send every command as an ATT Write Request (with response), not as a Write
# Command. LEGO hubs (seen on the City Hub 88009) answer even a Write Command
# with a Write Response. BlueZ treats that as an unexpected ATT response and
# shuts the ATT bearer down; the kernel then drops the link about two seconds
# later and the hub stops the motor on disconnect. With a Write Request the
# response is expected, the link stays up, and a failed write is reported.
_WRITE_WITH_RESPONSE = True


class LegoPowerConnectionError(Exception):
    """Raised when the hub cannot be reached over Bluetooth."""


class LegoPowerHub:
    """Manage the BLE link to one LEGO hub and drive a single motor."""

    def __init__(
        self,
        hass: HomeAssistant,
        address: str,
        name: str,
        port: int,
        speed: int,
        reverse: bool,
        brake_on_stop: bool,
    ) -> None:
        """Initialise the hub controller."""
        self.hass = hass
        self.address = address
        self.name = name
        self.port = port
        self.reverse = reverse
        self.brake_on_stop = brake_on_stop
        self._speed = self._clamp_speed(speed)

        self._client: BleakClientWithServiceCache | None = None
        self._lock = asyncio.Lock()
        self._running = False
        self._should_stay_connected = False
        self._battery: int | None = None
        self._callbacks: set[Callable[[], None]] = set()

    @staticmethod
    def _clamp_speed(value: int) -> int:
        """Clamp a speed percentage to the supported range."""
        return max(MIN_SPEED, min(MAX_SPEED, int(value)))

    @property
    def speed(self) -> int:
        """Return the configured run speed as a percentage (1-100)."""
        return self._speed

    @property
    def signed_power(self) -> int:
        """Return the motor power (-100..100) including direction."""
        return -self._speed if self.reverse else self._speed

    @property
    def connected(self) -> bool:
        """Return True when an active BLE connection exists."""
        return self._client is not None and self._client.is_connected

    @property
    def is_running(self) -> bool:
        """Return True when the motor has been commanded to run."""
        return self._running and self.connected

    @property
    def battery(self) -> int | None:
        """Return the last battery level (percent) the hub reported."""
        return self._battery

    @property
    def should_stay_connected(self) -> bool:
        """Return True when the hub is meant to maintain a connection."""
        return self._should_stay_connected

    def register_callback(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Register a listener to be notified of state changes."""
        self._callbacks.add(callback)

        def _remove() -> None:
            self._callbacks.discard(callback)

        return _remove

    def _notify(self) -> None:
        """Notify all registered listeners that state changed."""
        for callback in list(self._callbacks):
            callback()

    def set_speed_value(self, speed: int) -> None:
        """Set the run speed without sending anything to the hub."""
        self._speed = self._clamp_speed(speed)

    async def async_set_speed(self, speed: int) -> None:
        """Set the run speed, applying it live if the motor is running."""
        self._speed = self._clamp_speed(speed)
        if self.is_running:
            await self._write(lego.set_motor_power(self.port, self.signed_power))
        self._notify()

    def set_reverse_value(self, reverse: bool) -> None:
        """Set the direction without sending anything to the hub."""
        self.reverse = bool(reverse)

    async def async_set_reverse(self, reverse: bool) -> None:
        """Set the direction, re-applying live if the motor is running."""
        self.reverse = bool(reverse)
        if self.is_running:
            await self._write(lego.set_motor_power(self.port, self.signed_power))
        self._notify()

    def set_brake_on_stop_value(self, brake: bool) -> None:
        """Set the stop behaviour without sending anything to the hub."""
        self.brake_on_stop = bool(brake)

    async def async_set_brake_on_stop(self, brake: bool) -> None:
        """Set the stop behaviour (applies on the next stop)."""
        self.brake_on_stop = bool(brake)
        self._notify()

    def set_port_value(self, port: int) -> None:
        """Set the motor port without sending anything to the hub."""
        self.port = int(port)

    async def async_set_port(self, port: int) -> None:
        """Change the motor port, safely handling a running motor."""
        new_port = int(port)
        if new_port == self.port:
            return
        was_running = self.is_running
        if was_running:
            # Stop the old port first so it does not keep spinning.
            await self._write(lego.stop_motor(self.port, brake=self.brake_on_stop))
        self.port = new_port
        if was_running:
            await self._write(lego.set_motor_power(self.port, self.signed_power))
        self._notify()

    async def async_connect(self) -> None:
        """Establish the BLE connection to the hub."""
        async with self._lock:
            if self.connected:
                return

            ble_device = bluetooth.async_ble_device_from_address(
                self.hass, self.address, connectable=True
            )
            if ble_device is None:
                raise LegoPowerConnectionError(
                    f"LEGO hub {self.address} was not found; "
                    "is it powered on and in range?"
                )

            try:
                client = await establish_connection(
                    BleakClientWithServiceCache,
                    ble_device,
                    self.name,
                    disconnected_callback=self._handle_disconnect,
                    max_attempts=_CONNECT_ATTEMPTS,
                )
                if not self._has_hub_characteristic(client):
                    # The services Home Assistant cached for this hub lack the
                    # LEGO characteristic, so every command would fail with
                    # "Characteristic ... was not found" although the link is
                    # up. Drop the cache and connect again with a fresh
                    # service discovery.
                    _LOGGER.warning(
                        "LEGO hub %s connected without its characteristic; "
                        "clearing the service cache and reconnecting",
                        self.address,
                    )
                    await client.clear_cache()
                    await client.disconnect()
                    client = await establish_connection(
                        BleakClientWithServiceCache,
                        ble_device,
                        self.name,
                        disconnected_callback=self._handle_disconnect,
                        max_attempts=_CONNECT_ATTEMPTS,
                        use_services_cache=False,
                    )
                    if not self._has_hub_characteristic(client):
                        await client.disconnect()
                        raise LegoPowerConnectionError(
                            f"LEGO hub {self.address} does not expose its "
                            "characteristic, even after a fresh discovery"
                        )
            except (BleakError, asyncio.TimeoutError) as err:
                raise LegoPowerConnectionError(
                    f"Could not connect to LEGO hub {self.address}: {err}"
                ) from err

            self._client = client
            self._should_stay_connected = True

            try:
                await client.start_notify(
                    LEGO_HUB_CHARACTERISTIC_UUID, self._handle_notification
                )
            except (BleakError, asyncio.TimeoutError):
                _LOGGER.debug(
                    "Could not subscribe to notifications on %s",
                    self.address,
                    exc_info=True,
                )
            else:
                # Ask the hub to report its battery level now and whenever it
                # changes (Hub Property 0x06, see lego.hub_property).
                for operation in (
                    lego.HUB_PROPERTY_OP_ENABLE_UPDATES,
                    lego.HUB_PROPERTY_OP_REQUEST_UPDATE,
                ):
                    try:
                        await client.write_gatt_char(
                            LEGO_HUB_CHARACTERISTIC_UUID,
                            lego.hub_property(
                                lego.HUB_PROPERTY_BATTERY_VOLTAGE, operation
                            ),
                            response=_WRITE_WITH_RESPONSE,
                        )
                    except (BleakError, asyncio.TimeoutError):
                        _LOGGER.debug(
                            "Could not request the battery level from %s",
                            self.address,
                            exc_info=True,
                        )

        _LOGGER.debug("Connected to LEGO hub %s (%s)", self.name, self.address)
        self._notify()

    @staticmethod
    def _has_hub_characteristic(client: BleakClientWithServiceCache) -> bool:
        """Return True when the connected client knows the LEGO characteristic."""
        return (
            client.services.get_characteristic(LEGO_HUB_CHARACTERISTIC_UUID)
            is not None
        )

    async def async_connect_safe(self) -> None:
        """Attempt to connect, swallowing connection errors."""
        try:
            await self.async_connect()
        except LegoPowerConnectionError as err:
            _LOGGER.debug("Connect attempt for %s failed: %s", self.address, err)

    async def async_disconnect(self) -> None:
        """Stop the motor and disconnect, and stay disconnected."""
        self._should_stay_connected = False
        async with self._lock:
            client = self._client
            self._client = None
            self._running = False
            if client is not None and client.is_connected:
                try:
                    await client.write_gatt_char(
                        LEGO_HUB_CHARACTERISTIC_UUID,
                        lego.stop_motor(self.port, brake=self.brake_on_stop),
                        response=_WRITE_WITH_RESPONSE,
                    )
                except (BleakError, asyncio.TimeoutError):
                    _LOGGER.debug("Error stopping motor on disconnect", exc_info=True)
                try:
                    await client.disconnect()
                except (BleakError, asyncio.TimeoutError):
                    _LOGGER.debug("Error during disconnect", exc_info=True)
        self._notify()

    async def async_set_running(self, running: bool) -> None:
        """Start or stop the motor."""
        if running:
            if not self.connected:
                await self.async_connect()
            await self._write(lego.set_motor_power(self.port, self.signed_power))
            self._running = True
        else:
            if self.connected:
                try:
                    await self._write(
                        lego.stop_motor(self.port, brake=self.brake_on_stop)
                    )
                except LegoPowerConnectionError:
                    # The hub stops its motors by itself when the link drops,
                    # so a stop that fails for lack of a link has succeeded.
                    if self.connected:
                        raise
            self._running = False
        self._notify()

    async def _write(self, data: bytes) -> None:
        """Write a raw command to the hub characteristic."""
        client = self._client
        if client is None or not client.is_connected:
            raise LegoPowerConnectionError("Not connected to the LEGO hub")
        try:
            await client.write_gatt_char(
                LEGO_HUB_CHARACTERISTIC_UUID, data, response=_WRITE_WITH_RESPONSE
            )
        except (BleakError, asyncio.TimeoutError) as err:
            raise LegoPowerConnectionError(
                f"Failed to send command to {self.address}: {err}"
            ) from err

    def _handle_disconnect(self, _client: BleakClientWithServiceCache) -> None:
        """Handle an unexpected disconnect from the hub."""
        _LOGGER.debug("LEGO hub %s disconnected", self.address)
        self._client = None
        self._running = False
        self._notify()
        if self._should_stay_connected:
            self.hass.async_create_task(self.async_connect_safe())

    def _handle_notification(self, _sender: int, data: bytearray) -> None:
        """Handle inbound notifications from the hub.

        Only the battery level (Hub Property 0x06) is interpreted; other
        payloads (port info, hub alerts, etc.) just keep the link active.
        """
        _LOGGER.debug("Notification from %s: %s", self.address, data.hex())
        battery = lego.parse_battery(bytes(data))
        if battery is not None and battery != self._battery:
            self._battery = battery
            self._notify()
