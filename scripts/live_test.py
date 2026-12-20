#!/usr/bin/env python3
"""Live test harness and MQTT sniffer for Qubo plugs and air purifiers.

Runs the real ``custom_components/qubo_cloud`` code directly against
Qubo's cloud API and MQTT broker without installing on Home Assistant.

Examples:
    # Read-only telemetry monitor (safe first step)
    python scripts/live_test.py --listen

    # Read-only monitor + wildcard MQTT sniffer while operating the Qubo app
    python scripts/live_test.py --listen --sniff

    # Interactive control REPL with phone OTP auth and raw MQTT sniffing
    python scripts/live_test.py --auth phone --sniff

    # Reuse a phone session across runs (store outside this git repo)
    python scripts/live_test.py --auth phone --session-file ~/qubo-session.json
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import contextmanager
from datetime import datetime
import getpass
import importlib
import importlib.util
import json
import logging
import os
from pathlib import Path
import shlex
import ssl
import sys
import threading
import time
import types
import uuid

import aiohttp
import paho.mqtt.client as mqtt

REPO_ROOT = Path(__file__).resolve().parents[1]
COMPONENT_DIR = REPO_ROOT / "custom_components" / "qubo_cloud"
MQTT_HOST = "mqtt.platform.quboworld.com"
MQTT_PORT = 8883
PURIFIER_MODES = ("auto", "manual", "sleep", "qsensai")
PURIFIER_SPEEDS = ("1", "2", "3")


class LocalAuthFailed(Exception):
    """Stand-in for homeassistant.exceptions.ConfigEntryAuthFailed."""


class LocalNotReady(Exception):
    """Stand-in for homeassistant.exceptions.ConfigEntryNotReady."""


class LocalConfigEntries:
    """Minimal subset of hass.config_entries used by qubo_cloud."""

    def __init__(self, on_update_entry=None):
        self._on_update_entry = on_update_entry

    async def async_forward_entry_setups(self, entry, platforms):
        return True

    async def async_unload_platforms(self, entry, platforms):
        return True

    def async_update_entry(self, entry, *, data):
        entry.data = dict(data)
        if self._on_update_entry is not None:
            self._on_update_entry(entry.data)


class LocalConfigEntry:
    """Minimal ConfigEntry stand-in for local execution."""

    def __init__(self, data, *, entry_id="live-test", on_reauth=None):
        self.data = dict(data)
        self.entry_id = entry_id
        self._on_reauth = on_reauth

    def async_start_reauth(self, hass):
        if self._on_reauth is not None:
            self._on_reauth()
        else:
            print(
                f"[{_ts()}] [AUTH] Qubo phone session expired/rejected; "
                "reauthentication is required."
            )


class LocalHass:
    """Minimal HomeAssistant stand-in backed by a real asyncio loop."""

    def __init__(self, loop, session, *, on_update_entry=None):
        self.loop = loop
        self.session = session
        self.data = {}
        self.config_entries = LocalConfigEntries(on_update_entry=on_update_entry)

    def async_add_executor_job(self, func, *args):
        return self.loop.run_in_executor(None, func, *args)

    def async_create_task(self, coro):
        return self.loop.create_task(coro)


def _track_time_interval(hass, action, interval):
    """Schedule periodic async callbacks like HA's async_track_time_interval."""
    seconds = interval.total_seconds()
    cancelled = False

    async def _runner():
        try:
            while not cancelled:
                await asyncio.sleep(seconds)
                if cancelled:
                    break
                result = action(datetime.now())
                if asyncio.iscoroutine(result):
                    await result
        except asyncio.CancelledError:
            pass

    task = hass.async_create_task(_runner())

    def _unsub():
        nonlocal cancelled
        cancelled = True
        task.cancel()

    return _unsub


def _build_ha_stubs():
    """Construct the minimal homeassistant module stubs needed by the integration."""
    names = (
        "homeassistant",
        "homeassistant.core",
        "homeassistant.config_entries",
        "homeassistant.exceptions",
        "homeassistant.helpers",
        "homeassistant.helpers.aiohttp_client",
        "homeassistant.helpers.event",
    )
    modules = {name: types.ModuleType(name) for name in names}
    modules["homeassistant.core"].HomeAssistant = LocalHass
    modules["homeassistant.config_entries"].ConfigEntry = LocalConfigEntry
    modules["homeassistant.exceptions"].ConfigEntryAuthFailed = LocalAuthFailed
    modules["homeassistant.exceptions"].ConfigEntryNotReady = LocalNotReady
    modules["homeassistant.helpers.aiohttp_client"].async_get_clientsession = (
        lambda hass: hass.session
    )
    modules["homeassistant.helpers.event"].async_track_time_interval = (
        _track_time_interval
    )
    return modules


@contextmanager
def load_integration_runtime(package_name="_qubo_live_runtime"):
    """Load the real qubo_cloud package with minimal HA stubs active."""
    stubs = _build_ha_stubs()
    previous = {name: sys.modules.get(name) for name in stubs}
    previous_pkg = sys.modules.get(package_name)
    try:
        for name, mod in stubs.items():
            if name not in sys.modules:
                sys.modules[name] = mod

        spec = importlib.util.spec_from_file_location(
            package_name,
            COMPONENT_DIR / "__init__.py",
            submodule_search_locations=[str(COMPONENT_DIR)],
        )
        if spec is None or spec.loader is None:
            raise RuntimeError(f"Unable to locate integration at {COMPONENT_DIR}")
        package = importlib.util.module_from_spec(spec)
        sys.modules[package_name] = package
        spec.loader.exec_module(package)

        runtime = types.SimpleNamespace(
            integration=package,
            api=importlib.import_module(f"{package_name}.api"),
            const=importlib.import_module(f"{package_name}.const"),
            hub=importlib.import_module(f"{package_name}.hub"),
            phone_auth=importlib.import_module(f"{package_name}.phone_auth"),
            session=importlib.import_module(f"{package_name}.session"),
            AuthFailed=sys.modules["homeassistant.exceptions"].ConfigEntryAuthFailed,
            NotReady=sys.modules["homeassistant.exceptions"].ConfigEntryNotReady,
        )
        yield runtime
    finally:
        for key in list(sys.modules):
            if key == package_name or key.startswith(f"{package_name}."):
                sys.modules.pop(key, None)
        if previous_pkg is not None:
            sys.modules[package_name] = previous_pkg
        for name, old in previous.items():
            if old is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old


class _SyncCaptureResponse:
    """Wrap an aiohttp response to capture /units/sync JSON without extra calls."""

    def __init__(self, response, on_sync_json):
        self._response = response
        self._on_sync_json = on_sync_json

    @property
    def status(self):
        return self._response.status

    def raise_for_status(self):
        return self._response.raise_for_status()

    async def json(self, *args, **kwargs):
        data = await self._response.json(*args, **kwargs)
        self._on_sync_json(data)
        return data

    def __getattr__(self, name):
        return getattr(self._response, name)


class _SyncCaptureContext:
    def __init__(self, cm, on_sync_json):
        self._cm = cm
        self._on_sync_json = on_sync_json

    async def __aenter__(self):
        resp = await self._cm.__aenter__()
        return _SyncCaptureResponse(resp, self._on_sync_json)

    async def __aexit__(self, *exc):
        return await self._cm.__aexit__(*exc)


class SyncCapturingSession:
    """Proxy an aiohttp.ClientSession and optionally capture /units/sync JSON."""

    def __init__(self, session, on_sync_json=None):
        self._session = session
        self._on_sync_json = on_sync_json

    def post(self, url, *args, **kwargs):
        cm = self._session.post(url, *args, **kwargs)
        if self._on_sync_json is not None and str(url).endswith("/units/sync"):
            return _SyncCaptureContext(cm, self._on_sync_json)
        return cm

    def __getattr__(self, name):
        return getattr(self._session, name)


def build_sniff_topics(hubs, *, unit_wide=False):
    """Build sorted, deduplicated wildcard MQTT topics for discovered hubs."""
    topics = set()
    for hub in hubs:
        unit_uuid = hub._unit_uuid
        device_uuid = hub.device_uuid
        if unit_wide:
            topics.add(f"/monitor/{unit_uuid}/#")
            topics.add(f"/control/{unit_uuid}/#")
        else:
            topics.add(f"/monitor/{unit_uuid}/{device_uuid}/#")
            topics.add(f"/control/{unit_uuid}/{device_uuid}/#")
    return sorted(topics)


def format_sniff_payload(payload_bytes, *, max_chars=4000):
    """Render an MQTT payload safely as indented JSON or UTF-8/hex fallback."""
    try:
        text = payload_bytes.decode("utf-8")
        try:
            parsed = json.loads(text)
            rendered = json.dumps(parsed, indent=2, sort_keys=True)
        except ValueError:
            rendered = text
    except UnicodeDecodeError:
        rendered = f"<binary {len(payload_bytes)} bytes: {payload_bytes[:64].hex()}>"
    if len(rendered) > max_chars:
        return rendered[:max_chars] + f"\n... <truncated {len(rendered) - max_chars} chars>"
    return rendered


class MqttSniffer:
    """Read-only wildcard MQTT subscriber for inspecting live Qubo packets."""

    def __init__(self, user_uuid, access_token, topics, *, output=print):
        self._user_uuid = user_uuid
        self._access_token = access_token
        self.topics = list(topics)
        self._output = output
        self._running = False
        self._client = mqtt.Client(callback_api_version=mqtt.CallbackAPIVersion.VERSION2)
        self._client.username_pw_set(username=self._user_uuid, password=self._access_token)
        self._client.on_connect = self._on_connect
        self._client.on_disconnect = self._on_disconnect
        self._client.on_message = self._on_message
        self._tls_configured = False

    @property
    def running(self):
        return self._running

    def _on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code == 0:
            self._output(f"[{_ts()}] [SNIFF] Connected; subscribing to {len(self.topics)} wildcard topic(s):")
            for topic in self.topics:
                self._output(f"  - {topic}")
            if self.topics:
                client.subscribe([(topic, 0) for topic in self.topics])
        else:
            self._output(f"[{_ts()}] [SNIFF] Connection failed (reason_code={reason_code})")

    def _on_disconnect(self, client, userdata, disconnect_flags, reason_code, properties):
        if self._running:
            self._output(f"[{_ts()}] [SNIFF] Disconnected (reason_code={reason_code})")

    def _on_message(self, client, userdata, msg):
        topic = msg.topic
        direction = (
            "CONTROL" if topic.startswith("/control/")
            else "MONITOR" if topic.startswith("/monitor/")
            else "MQTT"
        )
        body = format_sniff_payload(msg.payload)
        self._output(f"[{_ts()}] [SNIFF {direction}] {topic}\n{body}")

    def start_sync(self):
        if self._running:
            return
        if not self._tls_configured:
            self._client.tls_set_context(ssl.create_default_context())
            self._tls_configured = True
        self._client.connect(MQTT_HOST, MQTT_PORT, 60)
        self._client.loop_start()
        self._running = True

    def stop_sync(self):
        if not self._running:
            return
        self._running = False
        try:
            self._client.disconnect()
        finally:
            self._client.loop_stop()

    async def start(self, loop):
        await loop.run_in_executor(None, self.start_sync)

    async def stop(self, loop):
        await loop.run_in_executor(None, self.stop_sync)


def _ts():
    return datetime.now().strftime("%H:%M:%S")


def format_hub_status(index, hub):
    """Return a concise single-line status summary for a plug or purifier hub."""
    avail = "online" if hub.available else "offline"
    power = "ON" if hub.state else "OFF"
    tail = hub.device_uuid[-6:]
    if hub.device_type == "purifier":
        pm25 = hub.metrics.get("pm25")
        filt = hub.metrics.get("filter_hours")
        pm25_str = f"{pm25:g} ug/m3" if pm25 is not None else "-"
        filt_str = f"{filt:g} h" if filt is not None else "-"
        return (
            f"[{index}] purifier | {hub.device_name} (..{tail}) | {avail} | "
            f"power={power} speed={hub.speed} mode={hub.mode} "
            f"pm25={pm25_str} filter={filt_str}"
        )
    parts = []
    for key, unit in (
        ("power", "W"),
        ("current", "mA"),
        ("voltage", "V"),
        ("consumption", "kWh"),
        ("duration", "m"),
    ):
        val = hub.metrics.get(key)
        if val is not None:
            parts.append(f"{key}={val:g}{unit}")
    metrics_str = " ".join(parts) if parts else "no meter data yet"
    return f"[{index}] plug     | {hub.device_name} (..{tail}) | {avail} | power={power} | {metrics_str}"


def _is_inside_repo(path: Path) -> bool:
    try:
        path.resolve().relative_to(REPO_ROOT.resolve())
        return True
    except ValueError:
        return False


def _save_session_file(path: Path, data: dict):
    """Persist only phone-session fields with restrictive permissions where supported."""
    payload = {
        key: data[key]
        for key in (
            "auth_mode",
            "phone",
            "country_code",
            "client_id",
            "user_uuid",
            "access_token",
            "refresh_token",
            "expires_at",
        )
        if key in data and data[key] is not None
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    if os.name == "posix":
        os.chmod(path, 0o600)


def _load_session_file(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("auth_mode") != "phone":
        raise ValueError("Session file does not contain a valid phone session")
    return data


async def _authenticate_phone_interactive(hass, runtime, session_path: Path | None):
    phone_auth = runtime.phone_auth
    country_code = (input("Country calling code [default +91]: ").strip() or "+91")
    phone = input("Phone number (digits only): ").strip()
    client_id = uuid.uuid4().hex[:16]

    print("Requesting SMS OTP from Qubo...")
    challenge = await phone_auth.request_phone_otp(hass, phone, country_code, client_id)
    code = input("Enter SMS OTP code: ").strip()

    profiles = await phone_auth.verify_phone_otp(
        hass, phone, country_code, client_id, challenge, code
    )
    if len(profiles) == 1:
        chosen = profiles[0]
    else:
        print("Multiple accounts matched this phone number:")
        for idx, prof in enumerate(profiles, start=1):
            print(f"  {idx}) Account {idx} (..{prof['uuid'][-4:]})")
        while True:
            raw = input(f"Select account [1-{len(profiles)}]: ").strip()
            if raw.isdigit() and 1 <= int(raw) <= len(profiles):
                chosen = profiles[int(raw) - 1]
                break
            print("Invalid selection.")

    exchanged = await phone_auth.exchange_phone_profile(hass, chosen, client_id)
    data = {
        "auth_mode": "phone",
        "phone": phone,
        "country_code": country_code,
        "client_id": client_id,
        "user_uuid": exchanged["uuid"],
        "access_token": exchanged["accessToken"],
        "expires_at": time.time() + exchanged["expires_in"] - 60,
    }
    if exchanged.get("refreshToken"):
        data["refresh_token"] = exchanged["refreshToken"]
    if session_path is not None:
        _save_session_file(session_path, data)
        print(f"Saved phone session to {session_path}")
    return data


def _prompt_password_entry_data(const_mod):
    username = os.environ.get("QUBO_USERNAME") or input("Qubo email/username: ").strip()
    password = os.environ.get("QUBO_PASSWORD") or getpass.getpass("Qubo password: ")
    return {
        const_mod.CONF_USERNAME: username,
        const_mod.CONF_PASSWORD: password,
        "client_id": uuid.uuid4().hex[:16],
    }


def _print_help():
    print(
        "\nCommands:\n"
        "  list | status                       Show all discovered devices & state\n"
        "  on <idx>                            Turn plug or purifier ON\n"
        "  off <idx>                           Turn plug or purifier OFF\n"
        "  speed <idx> <1|2|3>                 Set purifier fan speed (1, 2, or 3)\n"
        "  mode <idx> <auto|manual|sleep|qsensai>  Set purifier preset mode\n"
        "  refresh <idx>                       Request plug meter or purifier AQI/filter refresh\n"
        "  sniff [on|off|unit]                 Toggle wildcard MQTT sniffer (device or unit scope)\n"
        "  pub <idx> <service> <json>          Publish raw JSON to /control/<unit>/<dev>/<service>\n"
        "  help                                Show this help\n"
        "  quit | exit                         Disconnect cleanly and exit\n"
    )


async def handle_repl_command(
    line,
    hubs,
    *,
    api_mod,
    sniffer_ctl,
    output=print,
):
    """Parse and execute one interactive command; return False to exit."""
    stripped = line.strip()
    if not stripped:
        return True
    try:
        parts = shlex.split(stripped)
    except ValueError as err:
        output(f"Parse error: {err}")
        return True

    cmd = parts[0].lower()
    if cmd in ("quit", "exit", "q"):
        return False
    if cmd in ("help", "?"):
        _print_help()
        return True
    if cmd in ("list", "status", "ls"):
        for idx, hub in enumerate(hubs):
            output(format_hub_status(idx, hub))
        return True
    if cmd == "sniff":
        mode = parts[1].lower() if len(parts) > 1 else "toggle"
        await sniffer_ctl(mode)
        return True

    if cmd in ("on", "off", "refresh", "speed", "mode", "pub"):
        if len(parts) < 2 or not parts[1].isdigit():
            output(f"Usage error: '{cmd}' requires a numeric device index (run 'list').")
            return True
        idx = int(parts[1])
        if not 0 <= idx < len(hubs):
            output(f"Invalid device index {idx}. Valid range: 0..{len(hubs) - 1}.")
            return True
        hub = hubs[idx]

        if cmd == "on":
            if hub.device_type == "purifier":
                await hub.purifier_turn_on()
            else:
                await hub.turn_on()
            output(f"[{_ts()}] Sent ON to [{idx}] {hub.device_name}")
            return True

        if cmd == "off":
            if hub.device_type == "purifier":
                await hub.purifier_turn_off()
            else:
                await hub.turn_off()
            output(f"[{_ts()}] Sent OFF to [{idx}] {hub.device_name}")
            return True

        if cmd == "refresh":
            if hub.device_type == "purifier":
                await hub._send_purifier_refreshes()
            else:
                await hub._send_meter_refresh()
            output(f"[{_ts()}] Sent refresh request to [{idx}] {hub.device_name}")
            return True

        if cmd == "speed":
            if hub.device_type != "purifier":
                output(f"[{idx}] {hub.device_name} is a plug, not a purifier.")
                return True
            if len(parts) != 3 or parts[2] not in PURIFIER_SPEEDS:
                output("Usage: speed <idx> <1|2|3>")
                return True
            await hub.purifier_set_speed(int(parts[2]))
            output(f"[{_ts()}] Sent speed={parts[2]} to [{idx}] {hub.device_name}")
            return True

        if cmd == "mode":
            if hub.device_type != "purifier":
                output(f"[{idx}] {hub.device_name} is a plug, not a purifier.")
                return True
            if len(parts) != 3 or parts[2].lower() not in PURIFIER_MODES:
                output(f"Usage: mode <idx> <{'|'.join(PURIFIER_MODES)}>")
                return True
            mode = parts[2].lower()
            await hub.purifier_set_mode(mode)
            output(f"[{_ts()}] Sent mode={mode} to [{idx}] {hub.device_name}")
            return True

        if cmd == "pub":
            # Extract raw JSON tail after `pub <idx> <service>` so quotes stay intact.
            tokens = stripped.split(None, 3)
            if len(tokens) != 4:
                output("Usage: pub <idx> <service> <json>")
                return True
            service = tokens[2]
            try:
                api_mod.validate_identifier(service)
            except ValueError:
                output("Invalid service identifier.")
                return True
            try:
                payload = json.loads(tokens[3])
            except ValueError as err:
                output(f"Invalid JSON payload: {err}")
                return True
            if not isinstance(payload, dict):
                output("JSON payload must be an object.")
                return True
            await hub._async_refresh_token_if_needed()
            topic = f"/control/{hub._unit_uuid}/{hub.device_uuid}/{service}"
            hub._mqtt_client.publish(topic, json.dumps(payload))
            output(f"[{_ts()}] Published raw payload to {topic}")
            return True

    output(f"Unknown command '{cmd}'. Type 'help' for available commands.")
    return True


def _start_stdin_reader(loop: asyncio.AbstractEventLoop, line_queue: asyncio.Queue):
    """Read lines on a daemon thread so Ctrl+C exits promptly on Windows too."""

    def _reader():
        while True:
            try:
                sys.stdout.write("qubo> ")
                sys.stdout.flush()
                line = sys.stdin.readline()
            except (EOFError, OSError):
                loop.call_soon_threadsafe(line_queue.put_nowait, None)
                return
            if line == "":
                loop.call_soon_threadsafe(line_queue.put_nowait, None)
                return
            loop.call_soon_threadsafe(line_queue.put_nowait, line)

    thread = threading.Thread(target=_reader, name="qubo-repl-stdin", daemon=True)
    thread.start()
    return thread


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Live test Qubo smart plugs and air purifiers without Home Assistant.",
    )
    parser.add_argument(
        "--auth",
        choices=("password", "phone"),
        help="Authentication mode (default: reuse --session-file if present, else prompt).",
    )
    parser.add_argument(
        "--session-file",
        type=Path,
        help="Optional path to load/save a phone session JSON (recommended outside this repo).",
    )
    parser.add_argument(
        "--listen",
        action="store_true",
        help="Read-only mode: stream live state updates without starting the control prompt.",
    )
    parser.add_argument(
        "--sniff",
        action="store_true",
        help="Subscribe a wildcard MQTT sniffer to /monitor/<unit>/<dev>/# and /control/<unit>/<dev>/#.",
    )
    parser.add_argument(
        "--sniff-unit",
        action="store_true",
        help="Broaden wildcard MQTT sniffer to /monitor/<unit>/# and /control/<unit>/#.",
    )
    parser.add_argument(
        "--dump-sync",
        action="store_true",
        help="Print devices and deviceshadow returned by /units/sync (no auth headers/tokens).",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable DEBUG logging.",
    )
    return parser.parse_args(argv)


async def _run(args):
    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    session_path = args.session_file.expanduser() if args.session_file else None
    if session_path is not None and _is_inside_repo(session_path):
        print(
            f"WARNING: {session_path} is inside this git repository. "
            "Never commit session files containing tokens."
        )

    loop = asyncio.get_running_loop()
    sync_payloads = []

    def _capture_sync(data):
        if isinstance(data, dict):
            sync_payloads.append(
                {
                    "devices": data.get("devices"),
                    "deviceshadow": data.get("deviceshadow"),
                }
            )

    with load_integration_runtime() as rt:
        async with aiohttp.ClientSession() as raw_session:
            client_session = SyncCapturingSession(
                raw_session,
                on_sync_json=_capture_sync if args.dump_sync else None,
            )

            def _on_update_entry(updated_data):
                if session_path is not None and updated_data.get("auth_mode") == "phone":
                    _save_session_file(session_path, updated_data)
                    print(f"[{_ts()}] [AUTH] Persisted refreshed phone session to {session_path}")

            hass = LocalHass(loop, client_session, on_update_entry=_on_update_entry)

            auth_mode = args.auth
            if auth_mode is None:
                if session_path is not None and session_path.exists():
                    auth_mode = "phone"
                else:
                    choice = input("Auth mode [password/phone] (default: password): ").strip().lower()
                    auth_mode = "phone" if choice == "phone" else "password"

            if auth_mode == "phone":
                if session_path is not None and session_path.exists():
                    print(f"Loading phone session from {session_path}...")
                    entry_data = _load_session_file(session_path)
                else:
                    entry_data = await _authenticate_phone_interactive(hass, rt, session_path)
            else:
                entry_data = _prompt_password_entry_data(rt.const)

            entry = LocalConfigEntry(entry_data)
            print("Connecting to Qubo cloud API and discovering devices...")
            try:
                await rt.integration.async_setup_entry(hass, entry)
            except (rt.AuthFailed, rt.NotReady) as err:
                if args.dump_sync and sync_payloads:
                    print("\n--- /units/sync (devices & deviceshadow) ---")
                    print(json.dumps(sync_payloads[-1], indent=2))
                    print("--- end /units/sync ---\n")
                print(f"Setup failed: {err}")
                return 1

            if args.dump_sync and sync_payloads:
                print("\n--- /units/sync (devices & deviceshadow) ---")
                print(json.dumps(sync_payloads[-1], indent=2))
                print("--- end /units/sync ---\n")

            hubs = hass.data[rt.const.DOMAIN][entry.entry_id]
            print(f"\nDiscovered {len(hubs)} device(s):")
            for idx, hub in enumerate(hubs):
                print(" ", format_hub_status(idx, hub))

            def _make_callback(index, target_hub):
                def _cb():
                    print(f"\n[{_ts()}] [HUB UPDATE] {format_hub_status(index, target_hub)}")
                return _cb

            for idx, hub in enumerate(hubs):
                hub.register_callback(_make_callback(idx, hub))

            sniffer_holder = {"sniffer": None, "unit_wide": False}

            async def _control_sniffer(mode: str):
                current = sniffer_holder["sniffer"]
                if mode == "toggle":
                    mode = "off" if (current and current.running) else "on"
                if mode == "off":
                    if current and current.running:
                        await current.stop(loop)
                        sniffer_holder["sniffer"] = None
                        print(f"[{_ts()}] [SNIFF] Stopped.")
                    else:
                        print(f"[{_ts()}] [SNIFF] Not running.")
                    return
                if mode not in ("on", "unit"):
                    print("Usage: sniff [on|off|unit]")
                    return
                unit_wide = mode == "unit"
                if current and current.running:
                    await current.stop(loop)
                ref_hub = hubs[0]
                token = ref_hub._auth.access_token if ref_hub._auth else ref_hub._access_token
                topics = build_sniff_topics(hubs, unit_wide=unit_wide)
                new_sniffer = MqttSniffer(ref_hub._user_uuid, token, topics)
                await new_sniffer.start(loop)
                sniffer_holder["sniffer"] = new_sniffer
                sniffer_holder["unit_wide"] = unit_wide

            try:
                if args.sniff_unit:
                    await _control_sniffer("unit")
                elif args.sniff:
                    await _control_sniffer("on")

                if args.listen:
                    print("\nListening for live updates (Ctrl+C to stop)...")
                    stop_event = asyncio.Event()
                    await stop_event.wait()
                else:
                    _print_help()
                    line_queue: asyncio.Queue[str | None] = asyncio.Queue()
                    _start_stdin_reader(loop, line_queue)
                    while True:
                        line = await line_queue.get()
                        if line is None:
                            break
                        try:
                            keep_going = await handle_repl_command(
                                line,
                                hubs,
                                api_mod=rt.api,
                                sniffer_ctl=_control_sniffer,
                            )
                        except Exception as err:
                            print(f"[{_ts()}] Command failed: {err}")
                            continue
                        if not keep_going:
                            break
            except (KeyboardInterrupt, asyncio.CancelledError):
                pass
            finally:
                print("\nDisconnecting...")
                current = sniffer_holder["sniffer"]
                if current and current.running:
                    await current.stop(loop)
                await rt.integration.async_unload_entry(hass, entry)
                print("Done.")
    return 0


def main(argv=None):
    args = parse_args(argv)
    try:
        return asyncio.run(_run(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
