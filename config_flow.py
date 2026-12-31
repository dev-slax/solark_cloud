from __future__ import annotations

from typing import Any
from zoneinfo import ZoneInfo

import aiohttp
import voluptuous as vol

from homeassistant import config_entries
from homeassistant.const import CONF_PASSWORD, CONF_SCAN_INTERVAL, CONF_USERNAME
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import TextSelector, TextSelectorConfig, TextSelectorType

from .api import SolarkApiError, SolarkAuthError, SolarkCloudClient, plant_day, valid_plant_id
from .const import (
    AUTH_MODE_AUTO,
    AUTH_MODES,
    CONF_AUTH_MODE,
    CONF_INVERT_GRID_SIGN,
    CONF_PLANT_ID,
    DEFAULT_API_URL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    KNOWN_API_URLS,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
    PORTAL_URL,
)


def _password_selector():
    return TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


def _user_schema() -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_USERNAME): str,
            vol.Required(CONF_PASSWORD): _password_selector(),
            vol.Required(CONF_PLANT_ID): str,
            vol.Optional(
                CONF_SCAN_INTERVAL, default=DEFAULT_SCAN_INTERVAL
            ): vol.All(int, vol.Range(min=MIN_SCAN_INTERVAL, max=MAX_SCAN_INTERVAL)),
            vol.Optional(CONF_AUTH_MODE, default=AUTH_MODE_AUTO): vol.In(AUTH_MODES),
            vol.Optional(CONF_INVERT_GRID_SIGN, default=False): bool,
        }
    )


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def _validate(
        self,
        username: str,
        password: str,
        plant_id: str,
        auth_mode: str,
    ) -> None:
        client = SolarkCloudClient(
            username,
            password,
            plant_id,
            async_get_clientsession(self.hass),
            api_url=DEFAULT_API_URL,
            origin_url=PORTAL_URL,
            fallback_urls=KNOWN_API_URLS,
            auth_mode=auth_mode,
        )
        # Validate the provider-scoped request and recognized telemetry; the
        # current response contract does not establish an authoritative ID echo.
        await client.get_flow(plant_day(ZoneInfo(self.hass.config.time_zone)))

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            raw_plant = user_input.get(CONF_PLANT_ID)
            raw_username = user_input.get(CONF_USERNAME)
            password = user_input.get(CONF_PASSWORD)
            plant_id = raw_plant.strip() if isinstance(raw_plant, str) else ""
            username = raw_username.strip() if isinstance(raw_username, str) else ""
            auth_mode = user_input.get(CONF_AUTH_MODE, AUTH_MODE_AUTO)

            if not valid_plant_id(plant_id) or not username or not isinstance(password, str) or not password:
                errors["base"] = "invalid_input"
            else:
                await self.async_set_unique_id(plant_id)
                self._abort_if_unique_id_configured()
                if any(str(entry.data.get(CONF_PLANT_ID, "")) == plant_id
                       for entry in self._async_current_entries()):
                    return self.async_abort(reason="already_configured")
                try:
                    await self._validate(username, password, plant_id, auth_mode)
                except SolarkAuthError:
                    errors["base"] = "invalid_auth"
                except (SolarkApiError, aiohttp.ClientError, TimeoutError):
                    errors["base"] = "cannot_connect"
                else:
                    return self.async_create_entry(
                        title=f"Sol-Ark ({plant_id})",
                        data={
                            CONF_USERNAME: username,
                            CONF_PASSWORD: password,
                            CONF_PLANT_ID: plant_id,
                        },
                        options={
                            CONF_SCAN_INTERVAL: user_input.get(
                                CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
                            ),
                            CONF_AUTH_MODE: auth_mode,
                            CONF_INVERT_GRID_SIGN: bool(
                                user_input.get(CONF_INVERT_GRID_SIGN, False)
                            ),
                        },
                    )

        return self.async_show_form(
            step_id="user", data_schema=_user_schema(), errors=errors
        )

    @staticmethod
    def async_get_options_flow(config_entry):
        return SolarkOptionsFlow()

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> FlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()

        if user_input is not None:
            raw_username = user_input.get(CONF_USERNAME)
            username = raw_username.strip() if isinstance(raw_username, str) else ""
            password = user_input.get(CONF_PASSWORD)
            plant_id = str(entry.data[CONF_PLANT_ID])
            auth_mode = entry.options.get(CONF_AUTH_MODE, AUTH_MODE_AUTO)

            if entry.unique_id is not None:
                await self.async_set_unique_id(plant_id)
                self._abort_if_unique_id_mismatch()
            try:
                if not username or not isinstance(password, str) or not password or not valid_plant_id(plant_id):
                    raise SolarkAuthError("invalid credentials or plant identifier")
                await self._validate(username, password, plant_id, auth_mode)
            except SolarkAuthError:
                errors["base"] = "invalid_auth"
            except (SolarkApiError, aiohttp.ClientError, TimeoutError):
                errors["base"] = "cannot_connect"
            else:
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates={
                        CONF_USERNAME: username,
                        CONF_PASSWORD: password,
                    },
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_USERNAME,
                        default=entry.data.get(CONF_USERNAME, ""),
                    ): str,
                    vol.Required(CONF_PASSWORD): _password_selector(),
                }
            ),
            errors=errors,
        )


class SolarkOptionsFlow(config_entries.OptionsFlowWithReload):
    async def async_step_init(self, user_input=None):
        if user_input is not None:
            return self.async_create_entry(title="", data={
                **self.config_entry.options, **user_input,
            })
        options = self.config_entry.options
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema({
                vol.Required(CONF_SCAN_INTERVAL, default=options.get(
                    CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
                )): vol.All(int, vol.Range(min=MIN_SCAN_INTERVAL, max=MAX_SCAN_INTERVAL)),
                vol.Required(CONF_AUTH_MODE, default=options.get(
                    CONF_AUTH_MODE, AUTH_MODE_AUTO
                )): vol.In(AUTH_MODES),
                vol.Required(CONF_INVERT_GRID_SIGN, default=options.get(
                    CONF_INVERT_GRID_SIGN, False
                )): bool,
            }),
        )
