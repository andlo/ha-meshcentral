"""Config flow for MeshCentral."""
from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .client import (
    MeshCentralAuthError,
    MeshCentralClient,
    MeshCentralConnectionError,
)
from .const import (
    CONF_ENTITY_CATEGORIES,
    CONF_HW_SCAN_INTERVAL,
    CONF_LOGIN_KEY,
    CONF_MAIN_SCAN_INTERVAL,
    CONF_SELECTED_MESH_IDS,
    CONF_USE_SSL,
    CONF_VERIFY_SSL,
    DEFAULT_HW_SCAN_INTERVAL,
    DEFAULT_MAIN_SCAN_INTERVAL,
    DEFAULT_PORT,
    DOMAIN,
    ENTITY_CATEGORIES,
)

_LOGGER = logging.getLogger(__name__)

# Display labels for the static entity-category multi-select (#47, part 2).
# Unlike device groups, these aren't fetched live — they're a fixed set the
# integration itself defines, so the labels live here rather than coming
# from any server response.
ENTITY_CATEGORY_LABELS: dict[str, str] = {
    "status": "Status (online, device tracker)",
    "system_info": "System info (OS, IP, boot time, users, description)",
    "security": "Security (antivirus, firewall, Defender)",
    "hardware": "Hardware details (CPU, GPU, RAM, disks, battery)",
    "power_control": "Power control (reboot, shutdown, sleep, WOL)",
}

PASSWORD_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))

STEP_USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST): str,
        vol.Required(CONF_PORT, default=DEFAULT_PORT): int,
        vol.Required(CONF_USERNAME): str,
        vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR,
        vol.Optional(CONF_LOGIN_KEY, default=""): PASSWORD_SELECTOR,
        vol.Optional(CONF_USE_SSL, default=True): bool,
        vol.Optional(CONF_VERIFY_SSL, default=False): bool,
    }
)

STEP_REAUTH_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME): str,
        vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR,
        vol.Optional(CONF_LOGIN_KEY, default=""): PASSWORD_SELECTOR,
    }
)


def _client_from_data(data: Mapping[str, Any]) -> MeshCentralClient:
    """Build a client from config entry data or form input."""
    return MeshCentralClient(
        host=data[CONF_HOST],
        port=data[CONF_PORT],
        username=data[CONF_USERNAME],
        password=data[CONF_PASSWORD],
        use_ssl=data.get(CONF_USE_SSL, False),
        verify_ssl=data.get(CONF_VERIFY_SSL, False),
        login_key=data.get(CONF_LOGIN_KEY) or None,
    )


async def _async_validate_login(data: Mapping[str, Any]) -> dict[str, str]:
    """Try to log in, and return the form errors (empty if it worked)."""
    client = _client_from_data(data)
    try:
        await client.login()
    except MeshCentralAuthError:
        return {"base": "invalid_auth"}
    except MeshCentralConnectionError as err:
        _LOGGER.warning("Could not connect to MeshCentral: %s", err)
        return {"base": "cannot_connect"}
    finally:
        await client.close()
    return {}


class MeshCentralConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for MeshCentral."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry) -> MeshCentralOptionsFlow:
        return MeshCentralOptionsFlow(config_entry)

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            errors = await _async_validate_login(user_input)
            if not errors:
                await self.async_set_unique_id(
                    f"{user_input[CONF_HOST]}:{user_input[CONF_PORT]}"
                )
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=f"MeshCentral ({user_input[CONF_HOST]})",
                    data=user_input,
                )

        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                STEP_USER_SCHEMA,
                {
                    key: value
                    for key, value in (user_input or {}).items()
                    if key not in (CONF_PASSWORD, CONF_LOGIN_KEY)
                },
            ),
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start reauth when MeshCentral rejects the stored credentials."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for new credentials.

        The username can change too: a new Login Token has a new username.
        """
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}

        if user_input is not None:
            updates = {
                CONF_USERNAME: user_input[CONF_USERNAME],
                CONF_PASSWORD: user_input[CONF_PASSWORD],
            }
            # Left empty means "keep the one we have".
            if user_input.get(CONF_LOGIN_KEY):
                updates[CONF_LOGIN_KEY] = user_input[CONF_LOGIN_KEY]
            errors = await _async_validate_login({**entry.data, **updates})
            if not errors:
                return self.async_update_reload_and_abort(entry, data_updates=updates)

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=self.add_suggested_values_to_schema(
                STEP_REAUTH_SCHEMA,
                {
                    CONF_USERNAME: (user_input or entry.data)[CONF_USERNAME],
                },
            ),
            description_placeholders={"host": entry.data[CONF_HOST]},
            errors=errors,
        )


class MeshCentralOptionsFlow(OptionsFlow):
    """Options flow: poll intervals and device group filtering (#47).

    self.config_entry is provided automatically by the base OptionsFlow
    class (HA 2024.12+) — no need to store it ourselves.
    """

    def __init__(self, config_entry) -> None:
        pass

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Landing menu: general settings, device groups, or entity categories."""
        return self.async_show_menu(
            step_id="init",
            menu_options=["general", "groups", "categories"],
        )

    async def async_step_general(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            # Merge into existing options rather than replacing them — this
            # step only ever edits the two scan-interval keys, so a bare
            # async_create_entry(data=user_input) here would silently wipe
            # any CONF_SELECTED_MESH_IDS set via the "groups" step.
            return self.async_create_entry(
                data={**self.config_entry.options, **user_input}
            )

        current = self.config_entry.options
        schema = vol.Schema(
            {
                vol.Optional(
                    CONF_MAIN_SCAN_INTERVAL,
                    default=current.get(CONF_MAIN_SCAN_INTERVAL, DEFAULT_MAIN_SCAN_INTERVAL),
                ): vol.All(int, vol.Range(min=1, max=60)),
                vol.Optional(
                    CONF_HW_SCAN_INTERVAL,
                    default=current.get(CONF_HW_SCAN_INTERVAL, DEFAULT_HW_SCAN_INTERVAL),
                ): vol.All(int, vol.Range(min=1, max=60)),
            }
        )
        return self.async_show_form(step_id="general", data_schema=schema)

    async def async_step_groups(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Select which MeshCentral device groups to import (#47).

        Selection is stored by mesh ID, not name, so renaming a group on
        the MeshCentral side doesn't silently drop it from the filter. An
        empty selection means "all groups" — the pre-#47 default, so
        existing installs keep their current behavior after upgrading.
        """
        if user_input is not None:
            return self.async_create_entry(
                data={
                    **self.config_entry.options,
                    CONF_SELECTED_MESH_IDS: user_input.get(
                        CONF_SELECTED_MESH_IDS, []
                    ),
                }
            )

        client = _client_from_data(self.config_entry.data)
        errors: dict[str, str] = {}
        groups: list[dict] = []
        try:
            await client.login()
            groups = await client.get_device_groups()
            if not groups:
                errors["base"] = "no_groups"
        except MeshCentralAuthError:
            errors["base"] = "invalid_auth"
        except MeshCentralConnectionError as err:
            _LOGGER.warning("Could not fetch device groups: %s", err)
            errors["base"] = "cannot_connect"
        finally:
            await client.close()

        if errors:
            return self.async_show_form(step_id="groups", errors=errors)

        group_options = [
            SelectOptionDict(value=group["_id"], label=group.get("name") or group["_id"])
            for group in groups
            if "_id" in group
        ]
        current_selection = [
            mesh_id
            for mesh_id in self.config_entry.options.get(CONF_SELECTED_MESH_IDS, [])
            if mesh_id in {g["value"] for g in group_options}
        ]

        schema = vol.Schema(
            {
                vol.Optional(
                    CONF_SELECTED_MESH_IDS,
                    default=current_selection,
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=group_options,
                        multiple=True,
                        mode=SelectSelectorMode.LIST,
                    )
                ),
            }
        )
        return self.async_show_form(step_id="groups", data_schema=schema)

    async def async_step_categories(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Select which entity categories to create per device (#47, part 2).

        An empty selection means "all categories" — the pre-#47 default, so
        existing installs keep their current behavior after upgrading.
        Deselecting a category removes its entities (not the whole device)
        from the registry on reload.
        """
        if user_input is not None:
            return self.async_create_entry(
                data={
                    **self.config_entry.options,
                    CONF_ENTITY_CATEGORIES: user_input.get(
                        CONF_ENTITY_CATEGORIES, []
                    ),
                }
            )

        category_options = [
            SelectOptionDict(value=category, label=ENTITY_CATEGORY_LABELS[category])
            for category in ENTITY_CATEGORIES
        ]
        current_selection = self.config_entry.options.get(CONF_ENTITY_CATEGORIES, [])

        schema = vol.Schema(
            {
                vol.Optional(
                    CONF_ENTITY_CATEGORIES,
                    default=current_selection,
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=category_options,
                        multiple=True,
                        mode=SelectSelectorMode.LIST,
                    )
                ),
            }
        )
        return self.async_show_form(step_id="categories", data_schema=schema)
