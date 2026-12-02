"""One authenticated physical device per entry; configuration performs reads only."""

import probatio as vol

from homeassistant.config_entries import ConfigFlow
from homeassistant.core import callback
from homeassistant.const import CONF_HOST, CONF_NAME
from homeassistant.helpers.selector import BooleanSelector, TextSelector, TextSelectorConfig, TextSelectorType

from .address_resolver import resolve_addresses
from .client import (
    CannotConnect,
    PlugClient,
    UnsupportedModel,
    WrongDevice,
    normalize_host,
    normalize_mac,
    normalize_token,
)
from .const import CONF_AUTO_IP, CONF_MAC, CONF_MODEL, CONF_TOKEN, DOMAIN
from .models import PROFILES
from .options_flow import NativeOptionsFlow


class YutaiWifiConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return NativeOptionsFlow()

    async def async_step_user(self, user_input=None):
        return await self._configure("user", user_input)

    async def async_step_reconfigure(self, user_input=None):
        return await self._configure("reconfigure", user_input)

    async def _configure(self, step, user_input):
        errors = {}
        entry = self._get_reconfigure_entry() if step == "reconfigure" else None
        auto_ip_default = entry.data.get(CONF_AUTO_IP, True) if entry else True
        if user_input is not None:
            auto_ip = user_input.get(CONF_AUTO_IP, auto_ip_default if entry else False)
            if type(auto_ip) is not bool:
                errors[CONF_AUTO_IP] = "invalid_auto_ip"
            else:
                auto_ip_default = auto_ip
            host = None
            try:
                host_input = user_input.get(CONF_HOST, "").strip()
                if host_input:
                    host = normalize_host(host_input)
                elif not auto_ip:
                    errors[CONF_HOST] = "invalid_host"
            except (ValueError, AttributeError):
                errors[CONF_HOST] = "invalid_host"
            try:
                token_input = user_input.get(CONF_TOKEN, "").strip()
                token = normalize_token(token_input or (entry.data[CONF_TOKEN] if entry else ""))
            except (ValueError, AttributeError):
                errors[CONF_TOKEN] = "invalid_token"
            expected_mac = entry.data[CONF_MAC] if entry else None
            if not entry:
                try:
                    mac_input = user_input.get(CONF_MAC, "").strip()
                    if mac_input or auto_ip:
                        expected_mac = normalize_mac(mac_input)
                except (ValueError, AttributeError):
                    errors[CONF_MAC] = "invalid_mac"
            if not errors:
                resolved = (
                    await self.hass.async_add_executor_job(resolve_addresses, expected_mac) if auto_ip else ()
                )
                candidates = list(dict.fromkeys((*resolved[:3], *((host,) if host else ()))))
                if not candidates:
                    errors["base"] = "address_not_found"
                for candidate in candidates:
                    client = PlugClient(
                        candidate,
                        token,
                        expected_mac=expected_mac,
                        expected_model=entry.data[CONF_MODEL] if entry else None,
                    )
                    try:
                        snapshot = await self.hass.async_add_executor_job(client.read)
                    except CannotConnect:
                        errors["base"] = "cannot_connect"
                        continue
                    except UnsupportedModel:
                        errors["base"] = "unsupported_model"
                        continue
                    except WrongDevice:
                        errors["base"] = "wrong_device"
                        continue
                    identity = snapshot.identity
                    await self.async_set_unique_id(identity.mac)
                    if entry:
                        self._abort_if_unique_id_mismatch()
                    else:
                        self._abort_if_unique_id_configured()
                    data = {
                        CONF_HOST: candidate,
                        CONF_TOKEN: token,
                        CONF_MAC: identity.mac,
                        CONF_MODEL: identity.model,
                        CONF_AUTO_IP: auto_ip,
                    }
                    if entry:
                        return self.async_update_reload_and_abort(entry, data_updates=data)
                    name = user_input.get(CONF_NAME, "").strip() or PROFILES[identity.model].name
                    return self.async_create_entry(title=name, data=data)

        host_field = (
            vol.Optional(CONF_HOST, default=entry.data[CONF_HOST]) if entry else vol.Optional(CONF_HOST)
        )
        token_field = vol.Optional(CONF_TOKEN) if entry else vol.Required(CONF_TOKEN)
        fields = {
            vol.Required(CONF_AUTO_IP, default=auto_ip_default): BooleanSelector(),
        }
        if not entry:
            fields[vol.Optional(CONF_MAC)] = TextSelector()
        fields[host_field] = TextSelector()
        fields[token_field] = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
        if not entry:
            fields[vol.Optional(CONF_NAME)] = TextSelector()
        return self.async_show_form(step_id=step, data_schema=vol.Schema(fields), errors=errors)
