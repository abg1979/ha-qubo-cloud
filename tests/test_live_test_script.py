"""Offline unit tests for scripts/live_test.py (no network or MQTT I/O)."""

import importlib.util
import json
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import AsyncMock, Mock


ROOT = Path(__file__).resolve().parents[1]


def _load_live_test():
    spec = importlib.util.spec_from_file_location(
        "_live_test_under_test", ROOT / "scripts" / "live_test.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


live_test = _load_live_test()


def _make_hub(device_type="plug", name="Plug 1", unit="unit-1", device="dev-1"):
    return types.SimpleNamespace(
        device_type=device_type,
        device_name=name,
        _unit_uuid=unit,
        device_uuid=device,
        available=True,
        state=False,
        speed="1",
        mode="auto",
        metrics={"power": 12.5, "pm25": 24, "filter_hours": 1800},
        turn_on=AsyncMock(),
        turn_off=AsyncMock(),
        purifier_turn_on=AsyncMock(),
        purifier_turn_off=AsyncMock(),
        purifier_set_speed=AsyncMock(),
        purifier_set_mode=AsyncMock(),
        _send_meter_refresh=AsyncMock(),
        _send_purifier_refreshes=AsyncMock(),
        _async_refresh_token_if_needed=AsyncMock(),
        _mqtt_client=types.SimpleNamespace(publish=Mock()),
    )


class LiveTestScriptTests(unittest.IsolatedAsyncioTestCase):
    def test_load_integration_runtime_restores_sys_modules(self):
        before_ha = "homeassistant" in sys.modules
        with live_test.load_integration_runtime("_qubo_live_test_probe") as rt:
            self.assertEqual(rt.const.DOMAIN, "qubo_cloud")
            self.assertTrue(hasattr(rt.integration, "async_setup_entry"))
            self.assertTrue(hasattr(rt.phone_auth, "request_phone_otp"))
            self.assertTrue(hasattr(rt.hub, "QuboHub"))
        self.assertEqual("homeassistant" in sys.modules, before_ha)
        self.assertNotIn("_qubo_live_test_probe", sys.modules)

    def test_build_sniff_topics_device_and_unit_scopes(self):
        hubs = [
            _make_hub("plug", "Plug A", "unitA", "dev1"),
            _make_hub("purifier", "Q1000", "unitA", "dev2"),
        ]
        self.assertEqual(
            live_test.build_sniff_topics(hubs, unit_wide=False),
            [
                "/control/unitA/dev1/#",
                "/control/unitA/dev2/#",
                "/monitor/unitA/dev1/#",
                "/monitor/unitA/dev2/#",
            ],
        )
        self.assertEqual(
            live_test.build_sniff_topics(hubs, unit_wide=True),
            ["/control/unitA/#", "/monitor/unitA/#"],
        )

    def test_format_sniff_payload_json_binary_and_truncation(self):
        self.assertEqual(
            live_test.format_sniff_payload(b'{"b": 1, "a": 2}'),
            '{\n  "a": 2,\n  "b": 1\n}',
        )
        self.assertIn("<binary 3 bytes:", live_test.format_sniff_payload(b"\xff\xfe\xfd"))
        truncated = live_test.format_sniff_payload(b"x" * 100, max_chars=20)
        self.assertTrue(truncated.startswith("x" * 20))
        self.assertIn("truncated 80 chars", truncated)

    async def test_repl_command_dispatch_for_plug_and_purifier(self):
        plug = _make_hub("plug", "Desk Plug", "u1", "d1")
        purifier = _make_hub("purifier", "Q1000", "u1", "d2")
        hubs = [plug, purifier]
        sniffer_ctl = AsyncMock()
        lines = []

        with live_test.load_integration_runtime("_qubo_live_test_repl") as rt:
            self.assertTrue(
                await live_test.handle_repl_command(
                    "on 0", hubs, api_mod=rt.api, sniffer_ctl=sniffer_ctl, output=lines.append
                )
            )
            plug.turn_on.assert_awaited_once()

            self.assertTrue(
                await live_test.handle_repl_command(
                    "off 1", hubs, api_mod=rt.api, sniffer_ctl=sniffer_ctl, output=lines.append
                )
            )
            purifier.purifier_turn_off.assert_awaited_once()

            self.assertTrue(
                await live_test.handle_repl_command(
                    "speed 1 3", hubs, api_mod=rt.api, sniffer_ctl=sniffer_ctl, output=lines.append
                )
            )
            purifier.purifier_set_speed.assert_awaited_once_with(3)

            self.assertTrue(
                await live_test.handle_repl_command(
                    "mode 1 QSensAI", hubs, api_mod=rt.api, sniffer_ctl=sniffer_ctl, output=lines.append
                )
            )
            purifier.purifier_set_mode.assert_awaited_once_with("qsensai")

            # Plug must reject purifier-only commands.
            await live_test.handle_repl_command(
                "speed 0 2", hubs, api_mod=rt.api, sniffer_ctl=sniffer_ctl, output=lines.append
            )
            plug.purifier_set_speed.assert_not_called()

            # Valid raw publish goes to /control/<unit>/<dev>/<service>.
            await live_test.handle_repl_command(
                'pub 1 fanSpeedControl {"command": {"test": true}}',
                hubs,
                api_mod=rt.api,
                sniffer_ctl=sniffer_ctl,
                output=lines.append,
            )
            purifier._async_refresh_token_if_needed.assert_awaited_once()
            purifier._mqtt_client.publish.assert_called_once_with(
                "/control/u1/d2/fanSpeedControl",
                json.dumps({"command": {"test": True}}),
            )

            # Invalid service name with MQTT wildcard or path traversal must be rejected.
            purifier._mqtt_client.publish.reset_mock()
            await live_test.handle_repl_command(
                'pub 1 ../bad# {"command": {}}',
                hubs,
                api_mod=rt.api,
                sniffer_ctl=sniffer_ctl,
                output=lines.append,
            )
            purifier._mqtt_client.publish.assert_not_called()

            # Sniffer toggle and quit.
            await live_test.handle_repl_command(
                "sniff unit", hubs, api_mod=rt.api, sniffer_ctl=sniffer_ctl, output=lines.append
            )
            sniffer_ctl.assert_awaited_once_with("unit")

            self.assertFalse(
                await live_test.handle_repl_command(
                    "quit", hubs, api_mod=rt.api, sniffer_ctl=sniffer_ctl, output=lines.append
                )
            )

    async def test_sync_capturing_session_only_captures_sync_url(self):
        captured = []

        class _FakeResp:
            status = 200

            def __init__(self, body):
                self._body = body

            def raise_for_status(self):
                pass

            async def json(self):
                return self._body

        class _FakeCM:
            def __init__(self, body):
                self._resp = _FakeResp(body)

            async def __aenter__(self):
                return self._resp

            async def __aexit__(self, *exc):
                return False

        raw = Mock()
        raw.post.side_effect = [
            _FakeCM({"accessToken": "secret"}),
            _FakeCM({"devices": [{"deviceUUID": "d1"}]}),
        ]
        wrapped = live_test.SyncCapturingSession(raw, on_sync_json=captured.append)

        async with wrapped.post("https://example/user/login") as resp:
            self.assertEqual(await resp.json(), {"accessToken": "secret"})
        async with wrapped.post("https://example/units/sync") as resp:
            self.assertEqual(await resp.json(), {"devices": [{"deviceUUID": "d1"}]})

        self.assertEqual(captured, [{"devices": [{"deviceUUID": "d1"}]}])


if __name__ == "__main__":
    unittest.main()
