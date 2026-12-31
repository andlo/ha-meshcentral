"""Button entities for MeshCentral — power control per device."""
from __future__ import annotations

import logging

from homeassistant.components.button import ButtonEntity, ButtonDeviceClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    CONN_AMT,
    DOMAIN,
    ENTITY_CATEGORY_POWER_CONTROL,
    PWR_AMT_OFF,
    PWR_AMT_ON,
    PWR_AMT_RESET,
    PWR_AMT_RESET_TO_BIOS,
    PWR_NO_STATE,
    is_agentless_amt,
    is_category_enabled,
)
from .coordinator import MeshCentralCoordinator

_LOGGER = logging.getLogger(__name__)

# MeshCentral poweraction types — these are passed straight through to the
# agent's ExecPowerState(), so they follow MeshAgent's AgentPowerStateActions
# enum (meshcore/meshinfo.h). MeshCentral's own UI and meshctrl.js use the
# same values: 2 = power off, 3 = reset, 4 = sleep. (#55)
# The server only passes 2-4 on to an agent (meshuser.js), so there is no
# poweraction for hibernate. MeshCentralHibernateButton runs a command instead.
PWR_SHUTDOWN = 2
PWR_REBOOT = 3
PWR_SLEEP = 4

# Run through the agent with runcommands. The Hibernate button is only made
# for Windows devices (the ones with "wsc").
HIBERNATE_COMMAND = "shutdown /h"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: MeshCentralCoordinator = hass.data[DOMAIN][entry.entry_id]
    known_node_ids: set[str] = set()

    if not is_category_enabled(entry.options, ENTITY_CATEGORY_POWER_CONTROL):
        return

    @callback
    def _async_add_new_device_entities() -> None:
        data = coordinator.data or {}
        new_node_ids = [
            node_id for node_id in data if node_id not in known_node_ids
        ]
        if not new_node_ids:
            return

        known_node_ids.update(new_node_ids)
        entities = []
        for node_id in new_node_ids:
            node = data[node_id]
            if is_agentless_amt(node):
                entities += [
                    MeshCentralAmtPowerOnButton(coordinator, node_id),
                    MeshCentralAmtPowerOffButton(coordinator, node_id),
                    MeshCentralAmtResetButton(coordinator, node_id),
                    MeshCentralAmtResetToBiosButton(coordinator, node_id),
                    MeshCentralWolButton(coordinator, node_id),
                ]
                continue
            entities += [
                MeshCentralRebootButton(coordinator, node_id),
                MeshCentralShutdownButton(coordinator, node_id),
                MeshCentralWolButton(coordinator, node_id),
            ]
            if "wsc" in node:
                entities += [
                    MeshCentralSleepButton(coordinator, node_id),
                    MeshCentralHibernateButton(coordinator, node_id),
                ]
        async_add_entities(entities)

    _async_add_new_device_entities()
    entry.async_on_unload(
        coordinator.async_add_listener(_async_add_new_device_entities)
    )


class _BaseButton(CoordinatorEntity[MeshCentralCoordinator], ButtonEntity):
    _attr_has_entity_name = True
    _power_action: int

    def __init__(self, coordinator: MeshCentralCoordinator, node_id: str) -> None:
        super().__init__(coordinator)
        self._node_id = node_id

    @property
    def _node(self) -> dict:
        return self.coordinator.data.get(self._node_id, {})

    @property
    def device_info(self):
        node = self._node
        return {
            "identifiers": {(DOMAIN, self._node_id)},
            "name": node.get("name", self._node_id),
            "manufacturer": "MeshCentral",
            "model": node.get("osdesc", "Unknown OS"),
        }

    async def async_press(self) -> None:
        node = self._node
        _LOGGER.debug(
            "Sending power action %s to %s", self._power_action, node.get("name")
        )
        ok = await self.coordinator.client.send_power_action(
            self._node_id, self._power_action
        )
        if ok:
            _LOGGER.info(
                "Power action %s sent to %s", self._power_action, node.get("name")
            )
        else:
            _LOGGER.warning(
                "Power action %s to %s returned no response",
                self._power_action,
                node.get("name"),
            )


class MeshCentralRebootButton(_BaseButton):
    _attr_name = "Reboot"
    _attr_icon = "mdi:restart"
    _attr_device_class = ButtonDeviceClass.RESTART
    _power_action = PWR_REBOOT

    def __init__(self, coordinator, node_id):
        super().__init__(coordinator, node_id)
        self._attr_unique_id = f"mc_{node_id}_reboot"


class MeshCentralShutdownButton(_BaseButton):
    _attr_name = "Shutdown"
    _attr_icon = "mdi:power"
    _power_action = PWR_SHUTDOWN

    def __init__(self, coordinator, node_id):
        super().__init__(coordinator, node_id)
        self._attr_unique_id = f"mc_{node_id}_shutdown"


class MeshCentralSleepButton(_BaseButton):
    _attr_name = "Sleep"
    _attr_icon = "mdi:sleep"
    _power_action = PWR_SLEEP

    def __init__(self, coordinator, node_id):
        super().__init__(coordinator, node_id)
        self._attr_unique_id = f"mc_{node_id}_sleep"


class MeshCentralHibernateButton(_BaseButton):
    """Hibernate a Windows device.

    MeshCentral drops poweraction 5, so this runs `shutdown /h` through the
    agent. That needs the "Run commands" right, and hibernation must be
    turned on in Windows.
    """

    _attr_name = "Hibernate"
    _attr_icon = "mdi:power-sleep"

    def __init__(self, coordinator, node_id):
        super().__init__(coordinator, node_id)
        self._attr_unique_id = f"mc_{node_id}_hibernate"

    async def async_press(self) -> None:
        node = self._node
        # Don't wait for output: the device may be asleep before it answers.
        result = await self.coordinator.client.run_command(
            self._node_id, HIBERNATE_COMMAND, wait_for_output=False
        )
        if result is None:
            _LOGGER.warning(
                "Hibernate to %s returned no response", node.get("name")
            )
        elif str(result).lower() != "ok":
            _LOGGER.warning("Hibernate to %s failed: %s", node.get("name"), result)
        else:
            _LOGGER.info("Hibernate sent to %s", node.get("name"))


class MeshCentralWolButton(_BaseButton):
    """Wake-on-LAN via MeshCentral — uses online agents on same network to send magic packet."""

    _attr_name = "Wake on LAN"
    _attr_icon = "mdi:lan-pending"
    # WOL uses the "wakedevices" action, not poweraction — see async_press.

    def __init__(self, coordinator, node_id):
        super().__init__(coordinator, node_id)
        self._attr_unique_id = f"mc_{node_id}_wol"

    async def async_press(self) -> None:
        node = self._node
        _LOGGER.debug("Sending WOL to %s", node.get("name"))
        result = await self.coordinator.client.send_wol(self._node_id)
        if result:
            _LOGGER.info("WOL sent to %s: %s", node.get("name"), result)
        else:
            _LOGGER.warning("WOL to %s failed — no agents available on same network?", node.get("name"))


class _AmtButton(_BaseButton):
    """Power action for a device with Intel AMT and no MeshAgent."""

    @property
    def available(self) -> bool:
        node = self._node
        return (
            super().available
            and bool(node.get("conn", 0) & CONN_AMT)
            and node.get("pwr", 0) not in PWR_NO_STATE
        )


class MeshCentralAmtPowerOnButton(_AmtButton):
    _attr_name = "Power On"
    _attr_icon = "mdi:power-on"
    _power_action = PWR_AMT_ON

    def __init__(self, coordinator, node_id):
        super().__init__(coordinator, node_id)
        self._attr_unique_id = f"mc_{node_id}_amt_power_on"


class MeshCentralAmtPowerOffButton(_AmtButton):
    _attr_name = "Power Off"
    _attr_icon = "mdi:power-off"
    _power_action = PWR_AMT_OFF

    def __init__(self, coordinator, node_id):
        super().__init__(coordinator, node_id)
        self._attr_unique_id = f"mc_{node_id}_amt_power_off"


class MeshCentralAmtResetButton(_AmtButton):
    _attr_name = "Reset"
    _attr_icon = "mdi:restart"
    _attr_device_class = ButtonDeviceClass.RESTART
    _power_action = PWR_AMT_RESET

    def __init__(self, coordinator, node_id):
        super().__init__(coordinator, node_id)
        self._attr_unique_id = f"mc_{node_id}_amt_reset"


class MeshCentralAmtResetToBiosButton(_AmtButton):
    _attr_name = "Reset to BIOS"
    _attr_icon = "mdi:cog-refresh"
    _power_action = PWR_AMT_RESET_TO_BIOS

    def __init__(self, coordinator, node_id):
        super().__init__(coordinator, node_id)
        self._attr_unique_id = f"mc_{node_id}_amt_reset_bios"
