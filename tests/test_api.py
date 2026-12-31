from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api import SolarkCloudClient, SolarkApiError, SolarkRateLimitError, PlantUpdate, plant_day, valid_plant_id
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from unittest.mock import patch


class ParserTests(unittest.TestCase):
    def test_positive_grid_power_is_import(self) -> None:
        metrics = SolarkCloudClient.parse_metrics_from_flow(
            {
                "pvPower": 4200,
                "loadOrEpsPower": 3100,
                "gridOrMeterPower": 900,
                "battPower": -200,
                "soc": 75,
            }
        )
        self.assertEqual(metrics["grid_import_power"], 900.0)
        self.assertEqual(metrics["grid_export_power"], 0.0)

    def test_negative_grid_power_is_export(self) -> None:
        metrics = SolarkCloudClient.parse_metrics_from_flow(
            {"gridOrMeterPower": -750}
        )
        self.assertEqual(metrics["grid_import_power"], 0.0)
        self.assertEqual(metrics["grid_export_power"], 750.0)

    def test_invert_grid_sign_is_applied(self) -> None:
        metrics = SolarkCloudClient.parse_metrics_from_flow(
            {"gridOrMeterPower": 750}, invert=True
        )
        self.assertEqual(metrics["grid_import_power"], 0.0)
        self.assertEqual(metrics["grid_export_power"], 750.0)

    def test_missing_grid_power_is_safe(self) -> None:
        metrics = SolarkCloudClient.parse_metrics_from_flow({"pvPower": 1000})
        self.assertIsNone(metrics["grid_import_power"])
        self.assertIsNone(metrics["grid_export_power"])

    def test_nested_flow_and_malformed_numbers_are_safe(self) -> None:
        metrics = SolarkCloudClient.parse_metrics_from_flow(
            {"flow": {"pvPower": "1234.5", "gridOrMeterPower": "not-a-number"}}
        )
        self.assertEqual(metrics["pv_power"], 1234.5)
        self.assertIsNone(metrics["grid_import_power"])
        self.assertIsNone(metrics["grid_export_power"])

    def test_cloud_daily_energy_fields_are_not_estimated(self) -> None:
        metrics = SolarkCloudClient.parse_grid_energy_today_from_generation_use(
            {
                "gridBuy": "3.2",
                "gridSell": 1.1,
                "load": "8.4",
                "batteryCharge": None,
            }
        )
        self.assertEqual(metrics["grid_import_energy_today"], 3.2)
        self.assertEqual(metrics["grid_export_energy_today"], 1.1)
        self.assertEqual(metrics["load_energy_today"], 8.4)
        self.assertIsNone(metrics["battery_charge_energy_today"])
        self.assertIsNone(metrics["battery_discharge_energy_today"])

    def test_pv_energy_today_is_cloud_value(self) -> None:
        self.assertEqual(
            SolarkCloudClient.parse_energy_today_from_generation_use(
                {"pv": "12.75"}
            ),
            12.75,
        )
        self.assertIsNone(
            SolarkCloudClient.parse_energy_today_from_generation_use({})
        )


class _FakeResponse:
    def __init__(self, status: int, payload: object, headers=None) -> None:
        self.status = status
        self.headers = headers or {}
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    async def json(self, content_type=None):
        return self._payload


class _FakeSession:
    def __init__(self, *, posts=None, gets=None) -> None:
        self.posts = list(posts or [])
        self.gets = list(gets or [])
        self.post_calls = []
        self.get_calls = []

    def post(self, url, *, json, headers, allow_redirects):
        self.post_calls.append((url, json, headers, allow_redirects))
        return self.posts.pop(0)

    def get(self, url, *, headers, params, allow_redirects):
        self.get_calls.append((url, headers, params, allow_redirects))
        return self.gets.pop(0)


class ClientBoundTests(unittest.IsolatedAsyncioTestCase):
    async def test_login_fallback_is_bounded_and_uses_portal_origin(self) -> None:
        session = _FakeSession(
            posts=[
                _FakeResponse(401, {}),
                _FakeResponse(401, {}),
                _FakeResponse(200, {"access_token": "ok", "expires_in": 3600}),
            ]
        )
        client = SolarkCloudClient(
            "user",
            "secret",
            "12345",
            session,
            api_url="https://p2.api.solarkcloud.com",
            origin_url="https://www.solarkcloud.com",
            fallback_urls=("https://api.solarkcloud.com",),
            auth_mode="auto",
        )

        await client._login()

        self.assertEqual(len(session.post_calls), 3)
        self.assertEqual(client._api_url, "https://api.solarkcloud.com")
        self.assertEqual(
            session.post_calls[0][2].get("Origin"), "https://www.solarkcloud.com"
        )
        self.assertNotIn("Origin", session.post_calls[1][2])
        self.assertEqual(
            session.post_calls[2][2].get("Origin"), "https://www.solarkcloud.com"
        )

    async def test_401_get_reauthenticates_once_then_succeeds(self) -> None:
        session = _FakeSession(
            posts=[_FakeResponse(200, {"access_token": "new", "expires_in": 3600})],
            gets=[
                _FakeResponse(401, {}),
                _FakeResponse(200, {"data": {"pvPower": 1000}}),
            ],
        )
        client = SolarkCloudClient(
            "user",
            "secret",
            "12345",
            session,
            api_url="https://p2.api.solarkcloud.com",
            origin_url="https://www.solarkcloud.com",
            auth_mode="strict",
        )
        client._token = "expired"
        client._token_expiry = 10**12

        payload = await client._request_json("/test")

        self.assertEqual(payload["data"]["pvPower"], 1000)
        self.assertEqual(len(session.get_calls), 2)
        self.assertEqual(len(session.post_calls), 1)

    async def test_bad_credentials_stop_after_four_auto_attempts(self) -> None:
        from api import SolarkAuthError

        session = _FakeSession(posts=[_FakeResponse(401, {}) for _ in range(4)])
        client = SolarkCloudClient(
            "user",
            "wrong",
            "12345",
            session,
            api_url="https://p2.api.solarkcloud.com",
            origin_url="https://www.solarkcloud.com",
            fallback_urls=("https://api.solarkcloud.com",),
            auth_mode="auto",
        )

        with self.assertRaises(SolarkAuthError):
            await client._login()

        self.assertEqual(len(session.post_calls), 4)

class IntegrityTests(unittest.TestCase):
    def test_direction_flags_override_legacy_sign(self):
        for importing in (True, False):
            for invert in (True, False):
                metrics = SolarkCloudClient.parse_metrics_from_flow({
                    "gridOrMeterPower": 780, "gridTo": importing, "toGrid": not importing,
                    "battPower": 30, "batTo": importing, "toBat": not importing,
                }, invert=invert)
                self.assertEqual(metrics["grid_import_power"], 780 if importing else 0)
                self.assertEqual(metrics["grid_export_power"], 0 if importing else 780)
                self.assertEqual(metrics["battery_power"], 30 if importing else -30)

    def test_direction_ambiguous_remains_unknown(self):
        for flags in ({"gridTo": True}, {"gridTo": True, "toGrid": True},
                      {"gridTo": False, "toGrid": False},
                      {"gridTo": "invalid", "toGrid": False},
                      {"gridTo": True, "toGrid": False, "flow": {"gridTo": False}}):
            with self.subTest(flags=flags):
                metrics = SolarkCloudClient.parse_metrics_from_flow(
                    {"gridOrMeterPower": 100, **flags})
                self.assertIsNone(metrics["grid_import_power"])
                self.assertIsNone(metrics["grid_export_power"])
        zero = SolarkCloudClient.parse_metrics_from_flow(
            {"gridPower": 0, "gridTo": False, "toGrid": False})
        self.assertEqual(zero["grid_import_power"], 0)
        self.assertEqual(zero["grid_export_power"], 0)

    def test_invalid_numeric_payloads_remain_unknown(self):
        for value in (True, False, None, [], {}, "nan", "Inf", 10**500, -1):
            with self.subTest(value=repr(value)[:20]):
                metrics = SolarkCloudClient.parse_metrics_from_flow(
                    {"pvPower": value, "loadPower": value, "soc": value})
                self.assertIsNone(metrics["pv_power"])
                self.assertIsNone(metrics["load_power"])
                self.assertIsNone(metrics["battery_soc"])
                self.assertIsNone(SolarkCloudClient.parse_energy_today_from_generation_use(
                    {"pv": value}))
        self.assertIsNone(SolarkCloudClient.parse_metrics_from_flow(
            {"soc": 101})["battery_soc"])

    def test_local_day_and_dst(self):
        zone = ZoneInfo("America/Toronto")
        for month, hour, expected in ((1, 4, "2025-01-01"), (7, 4, "2025-07-02"),
                                      (1, 5, "2025-01-02"), (7, 3, "2025-07-01")):
            self.assertEqual(plant_day(zone, datetime(2025, month, 2, hour,
                tzinfo=timezone.utc)), expected)

    def test_invalid_plant_and_origin_rejected(self):
        for plant in ("", "../foo", "abc/def", "x?y", "x#y", "x%2f", "x"*129, "☃"):
            self.assertFalse(valid_plant_id(plant))
            with self.assertRaises(SolarkApiError):
                SolarkCloudClient("a", "b", plant, _FakeSession())
        for kwargs in ({"api_url": "http://p2.api.solarkcloud.com"},
                       {"api_url": "https://p2.api.solarkcloud.com.evil.example"},
                       {"origin_url": "https://evil.example"},
                       {"fallback_urls": ("https://evil.example",)}):
            with self.assertRaises(SolarkApiError):
                SolarkCloudClient("a", "b", "ID_1", _FakeSession(), **kwargs)


class FailureTests(unittest.IsolatedAsyncioTestCase):
    def client(self, posts=None, gets=None):
        session = _FakeSession(posts=posts, gets=gets)
        return SolarkCloudClient("synthetic-user", "synthetic-password", "test_plant",
                                 session), session

    async def test_login_redirect_never_replayed(self):
        for code in (301, 302, 307, 308):
            client, session = self.client(posts=[_FakeResponse(code, {},
                {"Location": "https://untrusted.invalid"})])
            with self.assertRaises(SolarkApiError):
                await client.get_flow()
            self.assertEqual(len(session.post_calls), 1)
            self.assertIs(session.post_calls[0][3], False)

    async def test_get_redirect_never_replayed(self):
        client, session = self.client(
            posts=[_FakeResponse(200, {"access_token": "test-token"})],
            gets=[_FakeResponse(307, {}, {"Location": "https://untrusted.invalid"})])
        with self.assertRaises(SolarkApiError) as err:
            await client.get_flow()
        self.assertNotIn("test_plant", str(err.exception))
        self.assertEqual(len(session.get_calls), 1)
        self.assertIs(session.get_calls[0][3], False)

    async def test_bounded_timeout_and_double_401(self):
        import asyncio
        class SlowResponse(_FakeResponse):
            async def json(self, content_type=None):
                await asyncio.sleep(1)
                return {}
        client, session = self.client(posts=[SlowResponse(200, {})])
        with patch("api._OPERATION_TIMEOUT_SECONDS", 0.01):
            with self.assertRaises(SolarkApiError):
                await client.get_flow()
        self.assertEqual(len(session.post_calls), 1)
        client, session = self.client(
            posts=[_FakeResponse(200, {"access_token": "valid"}),
                   _FakeResponse(200, {"access_token": "new"})],
            gets=[_FakeResponse(401, {}), _FakeResponse(401, {})])
        from api import SolarkAuthError
        with self.assertRaises(SolarkAuthError):
            await client.get_flow()
        self.assertEqual(len(session.get_calls), 2)
        self.assertEqual(len(session.post_calls), 2)

    async def test_invalid_token_and_expiry(self):
        for token, expiry in (({}, 3600), (True, 3600), ("bad\nvalue", 3600),
                              ("valid", -1), ("valid", "nan"), ("valid", True)):
            client, _ = self.client(posts=[_FakeResponse(200, {
                "access_token": token, "expires_in": expiry})])
            with self.assertRaises(SolarkApiError):
                await client.get_flow()
        client, _ = self.client(posts=[_FakeResponse(200, {
            "access_token": "valid", "expires_in": 1})])
        with patch("api.time.monotonic", return_value=10):
            await client._login()
        self.assertGreater(client._token_expiry, 10)
        self.assertLess(client._token_expiry, 11)

    async def test_malformed_and_error_envelopes(self):
        for payload in ({}, {"data": {}}, {"data": []},
                        {"data": {"unrelated": 1}},
                        {"success": False, "data": {"pvPower": 1}},
                        {"error": "synthetic", "data": {"pvPower": 1}}):
            client, _ = self.client(
                posts=[_FakeResponse(200, {"access_token": "valid"})],
                gets=[_FakeResponse(200, payload)])
            with self.assertRaises(SolarkApiError):
                await client.get_flow()

    async def test_rate_limit_blocks_next_call(self):
        client, session = self.client(posts=[_FakeResponse(429, {}, {"Retry-After": "180"})])
        with patch("api.time.monotonic", return_value=10):
            for _ in range(2):
                with self.assertRaises(SolarkRateLimitError):
                    await client.get_flow()
        self.assertEqual(len(session.post_calls), 1)
        self.assertEqual(client._retry_not_before, 190)

    async def test_rate_limit_get_blocks_next_call(self):
        client, session = self.client(
            posts=[_FakeResponse(200, {"access_token": "valid"})],
            gets=[_FakeResponse(429, {}, {})])
        for _ in range(2):
            with self.assertRaises(SolarkRateLimitError):
                await client.get_flow()
        self.assertEqual(len(session.get_calls), 1)

    async def test_transient_login_not_retried(self):
        client, session = self.client(posts=[_FakeResponse(503, {})])
        with self.assertRaises(SolarkApiError):
            await client.get_flow()
        self.assertEqual(len(session.post_calls), 1)

    async def test_generation_requires_valid_metric_and_respects_date(self):
        client, session = self.client(posts=[_FakeResponse(200, {"access_token": "valid"})],
            gets=[_FakeResponse(200, {"data": {"pv": 0}}),
                  _FakeResponse(200, {"data": {"pv": -1}})])
        self.assertEqual(await client.get_generation_use("2025-01-01"), {"pv": 0})
        self.assertEqual(session.get_calls[0][2]["date"], "2025-01-01")
        with self.assertRaises(SolarkApiError):
            await client.get_generation_use("2025-01-01")

class SnapshotTests(unittest.IsolatedAsyncioTestCase):
    def snapshot(self, responses):
        session = _FakeSession(
            posts=[_FakeResponse(200, {"access_token": "valid"})],
            gets=responses)
        client = SolarkCloudClient("synthetic", "test-password", "test", session)
        return PlantUpdate(client, timezone.utc, False), session

    async def test_partial_failure_no_stale_data_and_recovers(self):
        update, session = self.snapshot([
            _FakeResponse(200, {"data": {"pvPower": 1000}}),
            _FakeResponse(200, {"data": {"pv": 6}}),
            _FakeResponse(503, {}),
            _FakeResponse(200, {"data": {"pv": 7}}),
            _FakeResponse(200, {"data": {"pvPower": 100}}),
            _FakeResponse(503, {}),
            _FakeResponse(503, {}), _FakeResponse(503, {}),
            _FakeResponse(200, {"data": {"pvPower": 100}}),
            _FakeResponse(200, {"data": {"pv": 8}}),
        ])
        with patch("api.plant_day", return_value="2025-01-01"):
            self.assertEqual((await update.async_refresh())["metrics"]["energy_today"], 6)
            self.assertNotIn("pv_power", (await update.async_refresh())["metrics"])
            self.assertEqual(update.status, "flow_unavailable")
            self.assertNotIn("energy_today", (await update.async_refresh())["metrics"])
            self.assertEqual(update.status, "daily_unavailable")
            with self.assertRaises(SolarkApiError):
                await update.async_refresh()
            self.assertEqual(update.status, "flow_unavailable,daily_unavailable")
            self.assertEqual((await update.async_refresh())["metrics"]["energy_today"], 8)
            self.assertEqual(update.status, "ok")
        self.assertEqual({call[2]["date"] for call in session.get_calls}, {"2025-01-01"})

    async def test_daily_correction_and_midnight_reset(self):
        update, _ = self.snapshot([
            _FakeResponse(200, {"data": {"pvPower": 10}}),
            _FakeResponse(200, {"data": {"pv": 6}}),
            _FakeResponse(200, {"data": {"pvPower": 10}}),
            _FakeResponse(200, {"data": {"pv": 5}}),
            _FakeResponse(200, {"data": {"pvPower": 10}}),
            _FakeResponse(200, {"data": {"pv": 0}}),
        ])
        with patch("api.plant_day", return_value="2025-01-01"):
            self.assertEqual((await update.async_refresh())["metrics"]["energy_today"], 6)
            self.assertIsNone((await update.async_refresh())["metrics"]["energy_today"])
            self.assertEqual(update.status, "daily_correction")
        with patch("api.plant_day", return_value="2025-01-02"):
            self.assertEqual((await update.async_refresh())["metrics"]["energy_today"], 0)
            self.assertEqual(update.status, "ok")

    async def test_midnight_crossing_discards_old_day(self):
        update, session = self.snapshot([
            _FakeResponse(200, {"data": {"pvPower": 10}}),
            _FakeResponse(200, {"data": {"pv": 6}}),
        ])
        with patch("api.plant_day", side_effect=["2025-01-01", "2025-01-02"]):
            with self.assertRaises(SolarkApiError):
                await update.async_refresh()
        self.assertEqual(update.status, "day_changed_during_update")
        self.assertEqual([call[2]["date"] for call in session.get_calls],
                         ["2025-01-01", "2025-01-01"])

if __name__ == "__main__":
    unittest.main()
