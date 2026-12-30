"""DataUpdateCoordinator for MeshCentral with real-time WebSocket push."""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .client import (
    MeshCentralAuthError,
    MeshCentralClient,
    MeshCentralConnectionError,
)
from .const import (
    CONF_HW_SCAN_INTERVAL,
    CONF_LOGIN_KEY,
    CONF_MAIN_SCAN_INTERVAL,
    CONF_SELECTED_MESH_IDS,
    CONF_USE_SSL,
    CONF_VERIFY_SSL,
    CONN_AGENT,
    DEFAULT_MAIN_SCAN_INTERVAL,
    DOMAIN,
    EVENT_HELP_REQUESTED,
    MSGID_HELP_REQUESTED,
)

_LOGGER = logging.getLogger(__name__)

# Seconds to wait before the event listener reconnects. Doubles for every
# failed attempt in a row, up to the maximum.
RECONNECT_DELAY_MIN = 30
RECONNECT_DELAY_MAX = 300


class MeshCentralCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinator that combines initial polling with real-time WS event push.

    Strategy:
      1. On startup: poll full device list via nodes action.
      2. Start a persistent WebSocket listener task that receives nodeconnect
         and changenode events and merges them into coordinator.data instantly.
      3. Keep a 5-minute background poll as fallback in case WS drops events.
    """

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        minutes = entry.options.get(CONF_MAIN_SCAN_INTERVAL, DEFAULT_MAIN_SCAN_INTERVAL)
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(minutes=minutes),  # fallback poll behind WS push
        )
        self.entry = entry
        self.client = MeshCentralClient(
            host=entry.data[CONF_HOST],
            port=entry.data[CONF_PORT],
            username=entry.data[CONF_USERNAME],
            password=entry.data[CONF_PASSWORD],
            use_ssl=entry.data.get(CONF_USE_SSL, False),
            verify_ssl=entry.data.get(CONF_VERIFY_SSL, False),
            login_key=entry.data.get(CONF_LOGIN_KEY) or None,
        )
        self._logged_in = False
        self._event_task: asyncio.Task | None = None
        self._reconnect_failures = 0
        # Unfiltered device list from the most recent fetch — kept
        # separately from self.data (which entity platforms consume, and
        # which is filtered by selected_mesh_ids below) so __init__.py can
        # diff the two after a reload and clean up devices that still exist
        # on the MeshCentral server but fell outside the current group
        # selection (#47), rather than leaving them as orphaned entities.
        self.all_devices: list[dict] = []

    def _filter_by_selected_groups(self, devices: list[dict]) -> list[dict]:
        """Filter devices by the configured mesh group selection (#47).

        An empty/missing selection means "all groups" — the pre-#47
        default, preserved for existing installs on upgrade.
        """
        selected_mesh_ids = self.entry.options.get(CONF_SELECTED_MESH_IDS) or []
        if not selected_mesh_ids:
            return devices
        selected = set(selected_mesh_ids)
        return [d for d in devices if d.get("_meshid") in selected]

    async def _async_update_data(self) -> dict[str, Any]:
        """Full poll — used on startup and as 5-minute fallback."""
        if not self._logged_in:
            try:
                await self.client.login()
            except MeshCentralAuthError as err:
                # Stops the polling and starts the reauth flow.
                raise ConfigEntryAuthFailed(str(err)) from err
            except MeshCentralConnectionError as err:
                raise UpdateFailed(f"Could not log in to MeshCentral: {err}") from err
            self._logged_in = True

        try:
            devices = await self.client.get_devices()
        except TimeoutError as err:
            self._logged_in = False

            # A missed *first-ever* nodes response shouldn't prevent the
            # config entry from loading at all. Raising here (as we do for
            # every other failure) aborts async_config_entry_first_refresh()
            # entirely, which means the persistent event listener — started
            # further down, only after a successful refresh — never gets a
            # chance to start and self-heal via its own post-connect
            # refresh. Continuing with an empty device list on this specific
            # first-load case lets setup finish and the listener take over.
            # Once we have real data, preserve the strict behavior: a later
            # empty/timed-out response must not silently replace it (#29).
            if self.data:
                raise UpdateFailed(f"Error fetching devices: {err}") from err

            _LOGGER.warning(
                "Initial MeshCentral nodes request timed out; continuing "
                "setup and allowing the event listener to retry"
            )
            devices = []
        except Exception as err:
            self._logged_in = False
            raise UpdateFailed(
                f"Error fetching devices: {self.client.redact(err)}"
            ) from None

        self.all_devices = devices
        data = {
            d["_id"]: d
            for d in self._filter_by_selected_groups(devices)
            if "_id" in d
        }

        # client.get_devices() now raises on a failed/timed-out request
        # (see #30) rather than returning [], so the except above already
        # catches that case. This is defense-in-depth for the separate
        # edge case where the request genuinely succeeds but reports 0
        # devices after we previously had some — treat that as suspect
        # too rather than trusting it outright (#29).
        if not data and self.data:
            self._logged_in = False
            raise UpdateFailed(
                "MeshCentral returned no devices (likely a stale session after "
                "a server restart) — forcing re-login and retrying"
            )

        # Start real-time listener as background task — don't await it
        if self._event_task is None or self._event_task.done():
            self._event_task = self.hass.loop.create_task(
                self._listen_for_events(),
                name="meshcentral_event_listener",
            )
            _LOGGER.debug("Started MeshCentral real-time event listener")

        return data

    async def _listen_for_events(self) -> None:
        """Persistent WebSocket loop that pushes node events into coordinator data.

        Reconnects with a growing delay when the server can't be reached, and
        stops for good when it rejects the credentials: the reauth flow
        reloads the entry, which starts a new listener.
        """
        while True:
            delay = RECONNECT_DELAY_MIN
            try:
                await self._event_loop()
            except MeshCentralAuthError as err:
                _LOGGER.warning(
                    "%s, stopping the event listener until the credentials "
                    "are updated",
                    err,
                )
                self.entry.async_start_reauth(self.hass)
                return
            except Exception as err:
                delay = min(
                    RECONNECT_DELAY_MIN * 2 ** min(self._reconnect_failures, 10),
                    RECONNECT_DELAY_MAX,
                )
                # Warn once per outage, not on every attempt.
                _LOGGER.log(
                    logging.DEBUG if self._reconnect_failures else logging.WARNING,
                    "MeshCentral event listener failed (%s), reconnecting in %ds",
                    self.client.redact(err),
                    delay,
                )
                self._reconnect_failures += 1
            await asyncio.sleep(delay)

    async def _event_loop(self) -> None:
        """Single WebSocket session receiving real-time node events."""
        import aiohttp

        if not self._logged_in:
            await self.client.login()
            self._logged_in = True

        ws_url = self.client.ws_url
        ssl_ctx = self.client._ssl_context()
        headers = {"Cookie": self.client._cookie} if self.client._cookie else {}

        session = await self.client._get_session()
        async with session.ws_connect(
            ws_url,
            ssl=ssl_ctx,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=None),  # keep-alive forever
        ) as ws:
            opened = asyncio.get_event_loop().time()
            _LOGGER.debug("MeshCentral event WS connected (persistent control.ashx)")
            await self._refresh_after_reconnect()
            while True:
                msg = await ws.receive()
                if msg.type == aiohttp.WSMsgType.TEXT:
                    data = json.loads(msg.data)
                    if data.get("action") == "close":
                        # The session expired, or the server restarted with a
                        # new session key. That says nothing about the
                        # credentials, so log in again on the next attempt.
                        self._logged_in = False
                        raise MeshCentralConnectionError(
                            f"session closed by MeshCentral: {data.get('cause')}"
                        )
                    self._reconnect_failures = 0
                    await self._handle_event(data)
                elif msg.type in (
                    aiohttp.WSMsgType.CLOSED,
                    aiohttp.WSMsgType.ERROR,
                ):
                    _LOGGER.debug(
                        "MeshCentral event WS closed (%s) after %.2fs open, reconnecting",
                        msg.type.name,
                        asyncio.get_event_loop().time() - opened,
                    )
                    break

    async def _refresh_after_reconnect(self) -> None:
        """Poll the full device list right after a WS (re)connect.

        The WebSocket only pushes deltas for devices that change state, so a
        client that reconnects after a drop (e.g. after sending a WOL command)
        can otherwise sit with stale/incomplete data until the 5-minute
        fallback poll runs, causing devices to briefly appear offline. This
        closes that gap by fetching a fresh full list immediately.
        """
        try:
            devices = await self.client.get_devices()
        except Exception as err:
            _LOGGER.warning(
                "MeshCentral post-reconnect poll failed: %s", self.client.redact(err)
            )
            self._logged_in = False
            return

        self.all_devices = devices
        data = {
            d["_id"]: d
            for d in self._filter_by_selected_groups(devices)
            if "_id" in d
        }

        # Same stale-session guard as _async_update_data (#29): an empty
        # result here after previously having devices means the reconnect
        # went through on a dead session. Don't overwrite good data with
        # it — force a fresh login on the next reconnect attempt instead.
        if not data and self.data:
            _LOGGER.warning(
                "MeshCentral post-reconnect poll got 0 devices (had %d) — "
                "likely a stale session, forcing re-login",
                len(self.data),
            )
            self._logged_in = False
            return

        if data:
            self.async_set_updated_data(data)
            _LOGGER.debug(
                "MeshCentral post-reconnect poll refreshed %d devices", len(data)
            )

    async def _handle_event(self, data: dict) -> None:
        """Process a single WebSocket message and update coordinator data."""
        action = data.get("action")

        if action == "event":
            evt = data.get("event", {})
            evt_action = evt.get("action")

            if evt_action == "nodeconnect":
                node_id = evt.get("nodeid")
                if node_id and self.data and node_id in self.data:
                    self.data[node_id]["conn"] = evt.get("conn", 0)
                    self.data[node_id]["pwr"] = evt.get("pwr", 0)
                    if "ct" in evt:
                        self.data[node_id]["agct"] = evt["ct"]
                    # Sessions belong to the agent connection, and no
                    # "devicesessions" event is sent when it drops.
                    if not evt.get("conn", 0) & CONN_AGENT:
                        self.data[node_id].pop("sessions", None)
                    _LOGGER.debug(
                        "nodeconnect: %s conn=%s",
                        self.data[node_id].get("name", node_id),
                        evt.get("conn"),
                    )
                    if self.data:
                        self.async_set_updated_data(dict(self.data))

            elif evt_action == "changenode":
                node = evt.get("node", {})
                node_id = node.get("_id")
                if node_id and self.data and node_id in self.data:
                    self.data[node_id].update(node)
                    _LOGGER.debug(
                        "changenode: %s updated", node.get("name", node_id)
                    )
                    if self.data:
                        self.async_set_updated_data(dict(self.data))

            elif evt_action == "devicesessions":
                node_id = evt.get("nodeid")
                if node_id and self.data and node_id in self.data:
                    # Always a full replacement; the field is absent once
                    # the last session on the device has ended.
                    if evt.get("sessions"):
                        self.data[node_id]["sessions"] = evt["sessions"]
                    else:
                        self.data[node_id].pop("sessions", None)
                    self.async_set_updated_data(dict(self.data))

            elif (
                evt_action == "agentlog"
                and evt.get("msgid") == MSGID_HELP_REQUESTED
            ):
                self._fire_help_requested(evt)

    @callback
    def _fire_help_requested(self, evt: dict) -> None:
        """Fire an HA event for a MeshCentral help request (#40).

        Devices outside the group filter aren't in self.data, so their
        requests are ignored like everything else about them.
        """
        node_id = evt.get("nodeid")
        if not node_id or not self.data or node_id not in self.data:
            return

        args = evt.get("msgArgs")
        if not isinstance(args, list):
            args = []
        user, message = (
            "" if arg is None else str(arg) for arg in (args + [None, None])[:2]
        )
        device_name = self.data[node_id].get("name", node_id)
        _LOGGER.debug("Help requested on %s", device_name)
        self.hass.bus.async_fire(
            EVENT_HELP_REQUESTED,
            {
                "device_id": node_id,
                "device_name": device_name,
                "user": user,
                "message": message,
                "timestamp": evt.get("time") or dt_util.utcnow().isoformat(),
            },
        )

    async def async_shutdown(self) -> None:
        """Cancel event listener and close client."""
        if self._event_task and not self._event_task.done():
            self._event_task.cancel()
            try:
                await self._event_task
            except asyncio.CancelledError:
                pass
        await self.client.close()
