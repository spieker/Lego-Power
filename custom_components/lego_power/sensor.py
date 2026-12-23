"""Sensor platform for the LEGO Power integration."""

from __future__ import annotations

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import LegoPowerConfigEntry
from .entity import LegoPowerEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: LegoPowerConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the LEGO Power sensors."""
    async_add_entities([LegoPowerBatterySensor(entry.runtime_data)])


class LegoPowerBatterySensor(LegoPowerEntity, SensorEntity):
    """Battery level as reported by the hub (Hub Property 0x06)."""

    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, hub) -> None:
        """Initialise the battery sensor."""
        super().__init__(hub)
        self._attr_unique_id = f"{hub.address}_battery"

    @property
    def available(self) -> bool:
        """Available while the hub is connected and has reported a level."""
        return self._hub.connected and self._hub.battery is not None

    @property
    def native_value(self) -> int | None:
        """Return the battery level in percent."""
        return self._hub.battery
