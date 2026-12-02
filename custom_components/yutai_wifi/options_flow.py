"""Complete native-setting forms: one confirmed write, not per-field writes."""

import probatio as vol

from homeassistant.config_entries import OptionsFlow
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    TimeSelector,
)

from .native import WEEKDAYS, decode, validate_patch
from .models import JDLS1
from .const import CONF_MODEL
from .energy import OPTION

MENU = ("dnd", "timer_1", "timer_2", "timer_3", "cycle", "jog")


def schema(key, values):
    selectors = {}
    for name in values:
        if name in {"enabled", "on_action", "off_action"}:
            selectors[name] = BooleanSelector()
        elif name in {"start", "end", "on_time", "off_time"}:
            selectors[name] = TimeSelector()
        elif name in {"seconds", "on_minutes", "off_minutes"}:
            selectors[name] = NumberSelector(
                NumberSelectorConfig(
                    min=1,
                    max=3599 if name == "seconds" else 1439,
                    step=1,
                    mode=NumberSelectorMode.BOX,
                    unit_of_measurement="s" if name == "seconds" else "min",
                )
            )
        elif name == "weekdays":
            selectors[name] = SelectSelector(
                SelectSelectorConfig(options=list(WEEKDAYS), multiple=True, translation_key="weekdays")
            )
        else:
            choices = ["normally_on", "normally_off"] if name == "default_state" else ["on", "off", "keep"]
            selectors[name] = SelectSelector(SelectSelectorConfig(options=choices, translation_key=name))
    fields = {vol.Required(name, default=values[name]): selector for name, selector in selectors.items()}
    fields[vol.Required("confirm", default=False)] = BooleanSelector()
    return vol.Schema(fields)


class NativeOptionsFlow(OptionsFlow):
    def __init__(self):
        self._expected = None
        self._values = None

    async def async_step_init(self, user_input=None):
        choices = list(MENU)
        if self.config_entry.data.get(CONF_MODEL) == JDLS1.model:
            choices.append("energy_subscription")
        return self.async_show_menu(step_id="init", menu_options=choices)

    async def async_step_energy_subscription(self, user_input=None):
        if self.config_entry.data.get(CONF_MODEL) != JDLS1.model:
            return self.async_abort(reason="unsupported_setting")
        options = dict(self.config_entry.options)
        if user_input is not None:
            options[OPTION] = user_input["enabled"]
            return self.async_create_entry(title="", data=options)
        return self.async_show_form(
            step_id="energy_subscription",
            data_schema=vol.Schema(
                {vol.Required("enabled", default=bool(options.get(OPTION))): BooleanSelector()}
            ),
        )

    async def _edit(self, key, slot, user_input):
        step = f"timer_{slot}" if slot else key
        coordinator = getattr(self.config_entry, "runtime_data", None)
        if coordinator is None:
            return self.async_abort(reason="device_unavailable")
        errors = {}
        if user_input is None:
            await coordinator.async_request_refresh()
            if not coordinator.last_update_success:
                return self.async_abort(reason="device_unavailable")
            self._expected = coordinator.data.values.get(key)
            try:
                decoded = decode(key, self._expected)
                self._values = decoded[slot - 1] if slot else decoded
            except (ValueError, TypeError):
                return self.async_abort(reason="unsupported_setting")
        else:
            if self._expected is None or self._values is None:
                return self.async_abort(reason="configuration_changed")
            patch = {name: value for name, value in user_input.items() if name != "confirm"}
            for name in ("seconds", "on_minutes", "off_minutes"):
                if name in patch and type(patch[name]) is float and patch[name].is_integer():
                    patch[name] = int(patch[name])
            try:
                validate_patch(key, patch, slot)
            except (ValueError, TypeError):
                errors["base"] = "invalid_setting"
            if user_input.get("confirm") is not True:
                errors["confirm"] = "confirmation_required"
            if not errors:
                try:
                    await coordinator.async_set_native(key, patch, slot, self._expected)
                except HomeAssistantError:
                    # Do not let another submit blindly repeat an uncertain physical write.
                    return self.async_abort(reason="write_unconfirmed")
                return self.async_create_entry(title="", data=dict(self.config_entry.options))
        return self.async_show_form(step_id=step, data_schema=schema(key, self._values), errors=errors)

    async def async_step_dnd(self, user_input=None):
        return await self._edit("dnd", None, user_input)

    async def async_step_timer_1(self, user_input=None):
        return await self._edit("timers", 1, user_input)

    async def async_step_timer_2(self, user_input=None):
        return await self._edit("timers", 2, user_input)

    async def async_step_timer_3(self, user_input=None):
        return await self._edit("timers", 3, user_input)

    async def async_step_cycle(self, user_input=None):
        return await self._edit("cycle", None, user_input)

    async def async_step_jog(self, user_input=None):
        return await self._edit("jog", None, user_input)
