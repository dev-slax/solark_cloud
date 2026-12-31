from __future__ import annotations

import asyncio
import math
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import aiohttp

_REQUEST_TIMEOUT_SECONDS = 20
_TOKEN_EXPIRY_MARGIN_SECONDS = 600
_API_ORIGINS = frozenset(("https://p2.api.solarkcloud.com", "https://api.solarkcloud.com"))
_PORTAL_ORIGIN = "https://www.solarkcloud.com"
_OPERATION_TIMEOUT_SECONDS = 45


def valid_plant_id(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) is not None


def plant_day(zone, now: datetime | None = None) -> str:
    return (now or datetime.now(timezone.utc)).astimezone(zone).date().isoformat()


class SolarkError(Exception):
    """Base exception for expected Sol-Ark API failures."""


class SolarkAuthError(SolarkError):
    """Authentication was rejected by MySolArk."""


class SolarkApiError(SolarkError):
    """MySolArk could not be reached or returned an invalid response."""


class SolarkRateLimitError(SolarkApiError):
    """Provider asked the client to slow down."""


class SolarkCloudClient:
    """Minimal asynchronous client for the MySolArk cloud API."""

    def __init__(
        self,
        username: str,
        password: str,
        plant_id: str,
        session: aiohttp.ClientSession,
        *,
        api_url: str = "https://p2.api.solarkcloud.com",
        origin_url: str = "https://www.solarkcloud.com",
        fallback_urls: tuple[str, ...] = (),
        auth_mode: str = "auto",
    ) -> None:
        if not valid_plant_id(plant_id):
            raise SolarkApiError("invalid plant identifier")
        if api_url.rstrip("/") not in _API_ORIGINS or any(
            url.rstrip("/") not in _API_ORIGINS for url in fallback_urls
        ) or origin_url.rstrip("/") != _PORTAL_ORIGIN:
            raise SolarkApiError("unsupported API origin")
        if auth_mode not in ("auto", "strict", "legacy"):
            raise SolarkApiError("unsupported authentication mode")
        self._username = username
        self._password = password
        self._plant_id = plant_id
        self._session = session
        self._api_url = api_url.rstrip("/")
        self._origin_url = origin_url.rstrip("/")
        self._fallback_urls = tuple(url.rstrip("/") for url in fallback_urls)
        self._auth_mode = auth_mode
        self._token: str | None = None
        self._token_expiry: float | None = None
        self._retry_not_before = 0.0

    async def _ensure_token(self) -> None:
        now = time.monotonic()
        if self._token and self._token_expiry and now < self._token_expiry:
            return
        await self._login()

    def _check_rate_limit(self) -> None:
        if time.monotonic() < self._retry_not_before:
            raise SolarkRateLimitError("provider rate limited")

    def _rate_limited(self, response: Any) -> None:
        # Retry-After delta-seconds, or a conservative default; no busy wait.
        raw = getattr(response, "headers", {}).get("Retry-After")
        delay = self._to_float(raw)
        if delay is None and isinstance(raw, str):
            try:
                delay = (parsedate_to_datetime(raw) - datetime.now(timezone.utc)).total_seconds()
            except (ValueError, TypeError, OverflowError):
                delay = None
        self._retry_not_before = time.monotonic() + max(60, delay or 0)
        raise SolarkRateLimitError("provider rate limited")

    @staticmethod
    def _login_headers(origin: str, mode: str) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json;charset=UTF-8",
            "Accept": "application/json",
        }
        if mode == "strict":
            headers["Origin"] = origin
            headers["Referer"] = f"{origin}/"
        return headers

    async def _try_login_once(
        self, base: str, headers_mode: str
    ) -> bool:
        self._check_rate_limit()
        payload = {
            "client_id": "csp-web",
            "grant_type": "password",
            "username": self._username,
            "password": self._password,
        }

        started = time.monotonic()
        try:
            async with asyncio.timeout(_REQUEST_TIMEOUT_SECONDS):
                async with self._session.post(
                    f"{base}/oauth/token",
                    json=payload,
                    headers=self._login_headers(self._origin_url, headers_mode),
                    allow_redirects=False,
                ) as response:
                    if response.status == 429:
                        self._rate_limited(response)
                    if response.status in (400, 401, 403):
                        return False
                    if response.status != 200:
                        raise SolarkApiError(f"login failed: HTTP {response.status}")
                    data = await response.json(content_type=None)
        except (TimeoutError, aiohttp.ClientError, ValueError, TypeError):
            raise SolarkApiError("login response unavailable or invalid") from None

        if not isinstance(data, dict) or data.get("error") or data.get("success") is False:
            raise SolarkApiError("invalid login payload")
        nested = data.get("data")
        nested = nested if isinstance(nested, dict) else {}
        token = nested.get("access_token", data.get("access_token", data.get("token")))
        expiry = self._to_float(nested.get("expires_in", data.get("expires_in", 60)))
        if not isinstance(token, str) or not token.strip() or any(
            c.isspace() or ord(c) < 33 or ord(c) > 126 for c in token
        ) or expiry is None or expiry <= 0:
            raise SolarkApiError("invalid login token or expiry")
        # Never extend the lifetime provided by the server.
        self._token_expiry = started + expiry - min(
            expiry / 2, _TOKEN_EXPIRY_MARGIN_SECONDS
        )
        if time.monotonic() >= started + expiry:
            raise SolarkApiError("login token already expired")
        self._token = token
        return True

    async def _login(self) -> None:
        bases: list[str] = []
        for base in (self._api_url, *self._fallback_urls):
            if base and base not in bases:
                bases.append(base)

        if self._auth_mode == "auto":
            modes = ("strict", "legacy")
        elif self._auth_mode == "strict":
            modes = ("strict",)
        else:
            modes = ("legacy",)

        # Deliberately bounded: at most two known hosts x two auth modes.
        for base in bases[:2]:
            for mode in modes:
                if await self._try_login_once(base, mode):
                    self._api_url = base
                    return
        raise SolarkAuthError("authentication rejected")

    async def _request_json(
        self, path: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        try:
            async with asyncio.timeout(_OPERATION_TIMEOUT_SECONDS):
                return await self._request_json_bounded(path, params)
        except TimeoutError:
            raise SolarkApiError("API operation timed out") from None

    async def _request_json_bounded(self, path: str, params: dict[str, Any] | None) -> dict[str, Any]:
        # Exactly one retry is permitted after a 401. No recursion.
        self._check_rate_limit()
        for attempt in range(2):
            await self._ensure_token()
            headers = {
                "Authorization": f"Bearer {self._token}",
                "Accept": "application/json",
            }

            try:
                async with asyncio.timeout(_REQUEST_TIMEOUT_SECONDS):
                    async with self._session.get(
                        f"{self._api_url}{path}", headers=headers, params=params,
                        allow_redirects=False,
                    ) as response:
                        if response.status == 429:
                            self._rate_limited(response)
                        if response.status == 401:
                            self._token = None
                            self._token_expiry = None
                            if attempt == 0:
                                continue
                            raise SolarkAuthError("authentication rejected")
                        if response.status != 200:
                            raise SolarkApiError(f"API request failed: HTTP {response.status}")
                        try:
                            data = await response.json(content_type=None)
                        except (ValueError, TypeError):
                            raise SolarkApiError(
                                "API request returned invalid JSON"
                            ) from None
            except TimeoutError:
                raise SolarkApiError("API request timed out") from None
            except aiohttp.ClientError:
                raise SolarkApiError("API request failed") from None

            if not isinstance(data, dict) or data.get("error") or data.get("success") is False:
                raise SolarkApiError(
                    "API request returned an unexpected payload"
                )

            return data

        raise SolarkAuthError("authentication rejected")

    async def get_flow(self, date_str: str | None = None) -> dict[str, Any]:
        if date_str is None:
            date_str = plant_day(timezone.utc)
        params = {"date": date_str, "id": self._plant_id, "lan": "en"}
        data = await self._request_json(
            f"/api/v1/plant/energy/{self._plant_id}/flow", params=params
        )
        payload = data.get("data")
        if not isinstance(payload, dict) or not any(
            value is not None for value in self.parse_metrics_from_flow(payload).values()
        ):
            raise SolarkApiError("invalid or empty flow response")
        return payload

    async def get_generation_use(self, date_str: str | None = None) -> dict[str, Any]:
        if date_str is None:
            date_str = plant_day(timezone.utc)
        params = {"date": date_str, "lan": "en"}
        data = await self._request_json(
            f"/api/v1/plant/energy/{self._plant_id}/generation/use", params=params
        )
        payload = data.get("data")
        if not isinstance(payload, dict) or not any(value is not None for value in (
            self.parse_energy_today_from_generation_use(payload),
            *self.parse_grid_energy_today_from_generation_use(payload).values(),
        )):
            raise SolarkApiError("invalid or empty daily response")
        return payload

    @staticmethod
    def _pick(data: dict[str, Any], *keys: str, default: Any = None) -> Any:
        for key in keys:
            if key in data and data[key] is not None:
                return data[key]
        flow = data.get("flow")
        if isinstance(flow, dict):
            for key in keys:
                if key in flow and flow[key] is not None:
                    return flow[key]
        return default

    @staticmethod
    def _to_float(value: Any) -> float | None:
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            return None
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return number if math.isfinite(number) else None

    @classmethod
    def _nonnegative(cls, value: Any) -> float | None:
        number = cls._to_float(value)
        return number if number is not None and number >= 0 else None

    @staticmethod
    def _direction_flag(value: Any) -> bool | None:
        if isinstance(value, bool):
            return value
        if type(value) is int and value in (0, 1):
            return bool(value)
        if isinstance(value, str) and value.lower() in ("true", "false", "0", "1"):
            return value.lower() in ("true", "1")
        return None

    @classmethod
    def _directed(cls, flow, magnitude, positive_key, negative_key, invert=False):
        if magnitude is None:
            return None
        # Explicit direction flags take precedence over legacy signed power.
        nested = flow.get("flow")
        flags = [source[key] for source in (flow, nested) if isinstance(source, dict)
                 for key in (positive_key, negative_key) if key in source]
        if not flags:
            return -magnitude if invert else magnitude
        def flag(key):
            values = {cls._direction_flag(source[key]) for source in (flow, nested)
                      if isinstance(source, dict) and key in source}
            return values.pop() if len(values) == 1 else None

        positive = flag(positive_key)
        negative = flag(negative_key)
        if positive is None or negative is None or (positive and negative):
            return None
        if not positive and not negative:
            return 0.0 if magnitude == 0 else None
        return abs(magnitude) if positive else -abs(magnitude)

    @classmethod
    def parse_metrics_from_flow(
        cls, flow: dict[str, Any], invert: bool = False
    ) -> dict[str, float | None]:
        pv = cls._nonnegative(cls._pick(flow, "pvPower", "pv", "solarPower", "pv_input"))
        load = cls._nonnegative(
            cls._pick(flow, "loadOrEpsPower", "loadPower", "load", "housePower")
        )
        grid_signed = cls._to_float(
            cls._pick(flow, "gridOrMeterPower", "gridPower", "grid", "gridNet")
        )
        battery = cls._to_float(
            cls._pick(flow, "battPower", "batteryPower", "battery", "batt")
        )
        soc = cls._to_float(
            cls._pick(flow, "soc", "batterySoc", "batterySoC", "battSoc")
        )

        grid_signed = cls._directed(flow, grid_signed, "gridTo", "toGrid", invert)
        battery = cls._directed(flow, battery, "batTo", "toBat")
        if soc is not None and not 0 <= soc <= 100:
            soc = None
        grid_import = max(grid_signed, 0.0) if grid_signed is not None else None
        grid_export = max(-grid_signed, 0.0) if grid_signed is not None else None

        return {
            "pv_power": pv,
            "load_power": load,
            "grid_import_power": grid_import,
            "grid_export_power": grid_export,
            "battery_power": battery,
            "battery_soc": soc,
        }

    @classmethod
    def parse_energy_today_from_generation_use(
        cls, genuse: dict[str, Any]
    ) -> float | None:
        return cls._nonnegative(genuse.get("pv"))

    @classmethod
    def parse_grid_energy_today_from_generation_use(
        cls, genuse: dict[str, Any]
    ) -> dict[str, float | None]:
        return {
            "grid_import_energy_today": cls._nonnegative(genuse.get("gridBuy")),
            "grid_export_energy_today": cls._nonnegative(genuse.get("gridSell")),
            "load_energy_today": cls._nonnegative(genuse.get("load")),
            "battery_charge_energy_today": cls._nonnegative(genuse.get("batteryCharge")),
            "battery_discharge_energy_today": cls._nonnegative(
                genuse.get("batteryDischarge")
            ),
        }


class PlantUpdate:
    """One HA-scheduled snapshot; no background tasks or persistent cache."""

    def __init__(self, client: SolarkCloudClient, zone, invert_grid: bool) -> None:
        self.client = client
        self.zone = zone
        self.invert_grid = invert_grid
        self.status = "not_yet_updated"
        self._daily_day: str | None = None
        self._daily_high: dict[str, float] = {}

    def _guard_daily(self, day, daily):
        if day != self._daily_day:
            self._daily_high.clear()
            self._daily_day = day
        corrected = False
        for key, value in daily.items():
            if value is not None and value < self._daily_high.get(key, value):
                daily[key] = None
                corrected = True
            elif value is not None:
                self._daily_high[key] = value
        return corrected

    async def async_refresh(self) -> dict[str, Any]:
        day = plant_day(self.zone)
        metrics = {}
        failures = []
        try:
            try:
                flow = await self.client.get_flow(day)
                metrics.update(self.client.parse_metrics_from_flow(
                    flow, invert=self.invert_grid))
            except SolarkRateLimitError:
                raise
            except SolarkApiError:
                failures.append("flow_unavailable")

            try:
                generation = await self.client.get_generation_use(day)
                daily = self.client.parse_grid_energy_today_from_generation_use(generation)
                daily["energy_today"] = self.client.parse_energy_today_from_generation_use(generation)
            except SolarkRateLimitError:
                failures.append("rate_limited")
            except SolarkApiError:
                failures.append("daily_unavailable")
            else:
                if self._guard_daily(day, daily):
                    failures.append("daily_correction")
                metrics.update(daily)
        except SolarkAuthError:
            self.status = "authentication_rejected"
            raise
        except SolarkRateLimitError:
            self.status = "rate_limited"
            raise

        if day != plant_day(self.zone):
            self.status = "day_changed_during_update"
            raise SolarkApiError(self.status)
        if not any(value is not None for value in metrics.values()):
            self.status = ",".join(failures) or "data_unavailable"
            raise SolarkApiError(self.status)
        self.status = ",".join(failures) or "ok"
        return {"metrics": metrics, "plant_day": day}
