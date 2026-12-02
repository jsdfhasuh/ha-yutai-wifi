"""Polled device measurements and local subscription totals."""

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import UnitOfElectricCurrent, UnitOfElectricPotential, UnitOfEnergy, UnitOfPower

from .entity import PlugEntity
from .const import CONF_MODEL
from .models import PROFILES
from .energy import STATES
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.helpers.device_registry import DeviceInfo
from .const import DOMAIN, CONF_MAC

PARALLEL_UPDATES = 0
DESCRIPTIONS = (
    SensorEntityDescription(
        key="voltage",
        translation_key="voltage",
        device_class=SensorDeviceClass.VOLTAGE,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="current",
        translation_key="current",
        device_class=SensorDeviceClass.CURRENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="power",
        translation_key="power",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="energy",
        translation_key="energy",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
)


async def async_setup_entry(hass, entry, async_add_entities):
    properties = {prop.key for prop in PROFILES[entry.data[CONF_MODEL]].properties}
    async_add_entities(
        PlugSensor(entry.runtime_data, entry, description)
        for description in DESCRIPTIONS
        if description.key in properties
    )
    if entry.runtime_data.energy is not None:
        async_add_entities(ReceivedEnergy(entry, key) for key in ("today", "month", "status"))


class ReceivedEnergy(CoordinatorEntity, SensorEntity):
    _attr_has_entity_name = True

    def __init__(self, entry, key):
        super().__init__(entry.runtime_data.energy)
        self.key = key
        self._attr_translation_key = "local_energy_" + key
        self._attr_unique_id = f"{entry.data[CONF_MAC]}_local_energy_{key}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.data[CONF_MAC])})
        if key == "status":
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = list(STATES)
        else:
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR

    @property
    def available(self):
        return super().available and self.coordinator.data.get(self.key) is not None

    @property
    def native_value(self):
        return self.coordinator.data.get(self.key)

    @property
    def extra_state_attributes(self):
        if self.key == "status":
            return {k: v for k, v in self.coordinator.data.items() if k != "status"}
        return None


class PlugSensor(PlugEntity, SensorEntity):
    def __init__(self, coordinator, entry, description):
        self.entity_description = description
        super().__init__(coordinator, entry, description.key)

    @property
    def native_value(self):
        return self.coordinator.data.values.get(self.key)
