# Development Notes

This document captures technical findings and gotchas discovered while building this integration. Useful for contributors and for picking up development after a break.

## MeshCentral WebSocket API

### Authentication

- All communication goes through WebSocket on `/control.ashx` — there is no REST API

- Login via HTTP POST to `/login` returns a session cookie in `Set-Cookie` header

- **Important:** `aiohttp`'s cookie jar silently drops cookies on non-standard port combinations (e.g. plain HTTP on port 443). Read `resp.raw_headers` directly instead:

  ```python
  for name, val in resp.raw_headers:
      if name.lower() == b"set-cookie":
          cookies.append(val.decode().split(";")[0].strip())
  ```

- **The cookie does not mean the login worked.** MeshCentral sets a session cookie for a wrong password too (it stores the error message in the session). The real answer comes on `/control.ashx`: `serverinfo`/`userinfo` right after connecting if the session is good, or `{"action": "close", "cause": "noauth", "msg": ...}` if not (`msg` is `nokey` for a wrong or missing LoginKey). See `_verify_session()` in `client.py`

- `noauth` on an *older* session is not proof of bad credentials: a server restart can invalidate the cookies. Only treat it as an auth failure right after a fresh login

- The LoginKey is part of the URL, and aiohttp puts the URL in some of its exceptions. Pass exceptions through `client.redact()` before logging them

- Login tokens (`~t:...` username format) bypass 2FA entirely and work as normal credentials

### tlsOffload

- If MeshCentral runs behind a reverse proxy (Nginx, Cloudflare Tunnel) with `tlsOffload: true`, the server accepts **plain HTTP/WS** even on port 443
- Use `http://` and `ws://` — not `https://`/`wss://` — when connecting internally
- `certUrl` in `config.json` is required for agents outside the local network to connect

### Actions

- **WOL:** Use `wakedevices` action (not `poweraction` type 4). MeshCentral finds online agents on the same network and relays the magic packet
- **Power (fixed in #55):** `poweraction` needs **`nodeids` as an array** — a singular `nodeid` is silently dropped by `meshuser.js` with no reply at all. `actiontype` is passed straight to the agent's `ExecPowerState()` and follows MeshAgent's `AgentPowerStateActions` (`meshcore/meshinfo.h`): `2=shutdown/power off, 3=reboot/reset, 4=sleep` — same values as MeshCentral's own UI and `meshctrl.js`. The agent also knows `5=hibernate`, but the server only passes `2`-`4` on to an agent and silently drops the rest, so there is no hibernate through `poweraction` (confirmed in 1.3.3 and master). The Hibernate button runs `shutdown /h` with `runcommands` instead. `runcommands` with `type: 0` uses the agent's default shell (cmd on Windows, sh elsewhere) and needs the *Run commands* right (`MESHRIGHT_REMOTECOMMAND`); with `reply: false` the server answers `OK`, `Access denied` or `Agent not connected` right away. The server's `{result: "ok"}` reply is sent before the async rights check, so it only means "accepted", not "executed". `300+` are Intel AMT actions, `400/401` flash/vibrate
- **Hardware info:** `getsysinfo` returns full hardware details including Windows volumes, RAM, GPU, BIOS
- **`getsysinfo` field naming:** mostly raw WMI PascalCase pass-through (`windows.memory[].Capacity`, `windows.osinfo.NumberOfProcesses`, `windows.gpu[].CurrentHorizontalResolution`) — `windows.volumes` and `battery[]` are both exceptions with their own normalized formats, not raw WMI. **`battery` lives at `hardware.battery`, a sibling of `hardware.windows`, NOT `hardware.windows.battery`** — easy mistake, cost us a whole beta cycle (#25). Confirmed live: `BatteryCharge` (%), `Health` (a *separate* state-of-health %), `Charging`/`Discharging` (plain booleans, no status-code enum), `CycleCount`, `DesignedCapacity`/`FullChargedCapacity`/`RemainingCapacity`, `EstimatedRuntime`. It's a list — only the first entry is used, multi-battery devices not yet handled
- **Real-time events:** `nodeconnect` events provide instant online/offline updates
- **Help requests (#40):** "Request Help" in MeshCentral Assistant produces two events. `agentlog` with `msgid == 98` and `msgArgs: [user, message]` fires once per request (`meshagent.js`, `case 'log'`), and `devicesessions` carries the open requests in `sessions.help` as `{user: message}`. `sessions` is a full replacement and is missing entirely when no sessions are left. It is also included in the `nodes` response, so open requests survive an HA restart. The server sends no `devicesessions` when the agent disconnects, so drop `sessions` when `conn & 1` is cleared, as the web UI does. Payload confirmed by @si458
- **`conn` is a BITMASK, not an enum (v0.5.2, #26):** confirmed in MeshCentral's own source (`meshcentral.js`, `SetConnectivityState`'s doc comment): `1 = MeshAgent, 2 = Intel AMT CIRA, 4 = Intel AMT local, 8 = Intel AMT Relay, 16 = MQTT`, and these combine (agent + CIRA = `3`). Every place in this codebase originally checked `conn == 1`, so any device connected via more than one channel at once was wrongly treated as offline. Always use bitwise AND — `conn & CONN_AGENT` for "is the agent up specifically" (needed for `getsysinfo`/`run_command`, which don't work over CIRA/AMT-only), or `conn != 0` for "is the device reachable at all" (the general "online" state). See `const.py` (`CONN_AGENT` etc., `conn_type_list()`)
- **`POWER_STATE_MAP` was wrong for 4 of 6 values (#27, fixed in v0.5.3):** confirmed against meshcentral.js's `powerStateStrings` doc comment — real mapping is `0=Unknown, 1=S0 power on, 2=S1 Sleep, 3=S2 Sleep, 4=S3 Sleep, 5=S4 Hibernate, 6=S5 Soft-Off, 7=Present, 8=Off`. Previous map only had 6 entries and got `0` (labeled "off", should be unknown), `3` ("hibernate", should be sleep), `4` ("soft_off", should be deep_sleep), and `5` ("cycle" — not a real MC state — should be hibernate) all wrong; `6`/`7`/`8` weren't mapped at all. Two different pwr codes (S1, S2) both legitimately map to "sleep" — dedupe with `dict.fromkeys()` when building `SensorEntity._attr_options` for the ENUM device class, or you get a duplicate option

### responseid field

- The `responseid` field in WebSocket payloads must not contain special characters like `//`, `@`, `$`
- Node IDs contain these characters — use a fixed string like `"ha-wol"` instead of `f"ha-wol-{node_id}"`

## Home Assistant Integration

### Coordinator

- Combine `DataUpdateCoordinator` (5-minute fallback poll) with a persistent WebSocket event listener for instant updates
- Guard `async_set_updated_data()` with `if self.data:` to prevent all devices showing offline on WS reconnect
- Start the event listener with `loop.create_task()` not `async_create_task()` to avoid HA bootstrap timeout warning

### Entities

- **Hardware sensors offline fallback (v0.5.0):** the hardware coordinator used to build a fresh `{}` on every poll, only including devices that were online *at that exact poll* — so any device offline at HA startup, or that went offline mid-session, immediately showed `unavailable` with no fallback, even though MeshCentral's own Details tab still shows the last known values. Fixed two ways: (1) the coordinator now carries forward the previous poll's data instead of dropping offline devices, and (2) hardware sensor entities use `RestoreEntity`/`extra_restore_state_data` to persist the last known `getsysinfo` payload across HA restarts too. See `sensor_hardware.py::_HwBase`
- **Entity creation must not depend on data that may not exist yet:** don't gate a sensor's *creation* (as opposed to its `native_value`/`available`) on `hw_coordinator.data` at platform-setup time — if the backing device happens to be offline during initial setup, the entity never gets created at all, not just marked unavailable. Always create the entity unconditionally and let `available` reflect missing data instead (see the disk-sensor "no sysinfo fetched yet" fallback and `BatteryLevelSensor` for the pattern)
- **device_class: SAFETY** on binary sensors shows "Unsafe"/"Safe" instead of "On"/"Off" — omit device_class for security sensors where `True` = OK
- **Device tracker base class (v0.8.1):** use `BaseScannerEntity` (HA 2026.6+), which gets its state from `is_connected`. `TrackerEntity` only looks at GPS coordinates and zones and never reads `is_connected`, so the trackers were stuck on `unknown`. `ScannerEntity` is for devices identified by MAC address
- **Minimum Home Assistant version is 2026.8:** set by `async_get_device_by_identifier` in `sensor_serverstats.py`. On older versions the per-group "Devices Online" sensors fail to load. Keep `hacs.json` and the README in sync when it changes
- **Unique ID prefix:** Always prefix unique IDs with `mc_` (e.g. `f"mc_{node_id}_online"`) to avoid collisions with other integrations like HASS.Agent that use the same device names

### Entity registry

- Old entities can be removed directly from `.storage/core.entity_registry` using `jq`
- Entities get `_2` suffix when two integrations register the same `entity_id` — solved by unique prefix in `unique_id`

### HACS

- **HACS store icon shows "icon not available" despite a correct local `brand/` folder (#38):** not our bug. Since HA 2026.3, custom integrations ship their own brand icon inline (`custom_components/meshcentral/brand/icon.png`), served via `/api/brands/integration/{domain}/icon.png` — and it renders fine everywhere in HA core. `home-assistant/brands` now auto-closes PRs for custom integrations and points to this mechanism, so there's no PR to submit anymore. HACS' own store/downloads panel, however, still only fetches icons from `data-v2.hacs.xyz` and hasn't added a fallback to the local proxy — tracked upstream at hacs/integration#5171 and #5223. Nothing to fix here; resolves itself once HACS ships a fix.

### Lovelace

- Dashboard changes via `.storage/lovelace.dashboard_modern` require a version bump for browsers to update
- HA sections layout distributes sections automatically — `max_columns: 3` + 6 sections = 3×2 grid
- Custom cards must be registered in `.storage/lovelace_resources` (not just `configuration.yaml`)

## MeshCentral config.json

Valid options reference: <https://config.meshcentraltools.com>

Known invalid/problematic options:

- `cleanErrorLog` — **not a valid option**, remove it
- `mstsc: false` — **disables RDP access**, omit entirely (default is true)

Folder paths: MeshCentral creates extra folders next to `--datapath`. Use these to keep everything in one place:

- `--filespath` CLI flag → controls `meshcentral-files`
- `settings.autoBackup.backupPath` in config.json → controls `meshcentral-backups`
- `domains[""].sessionRecording.filepath` in config.json → controls `meshcentral-recordings`
- `meshcentral-web` **cannot** be redirected (MeshCentral limitation)
