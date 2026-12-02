"""Home Assistant lifecycle for an opt-in local energy subscription."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import logging
from pathlib import Path
from threading import Event
from zoneinfo import ZoneInfo

from homeassistant.const import CONF_HOST
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import CONF_MAC, CONF_TOKEN
from .energy_session import monitor

OPTION = "local_energy_subscription"
STATES = (
    "disabled",
    "connecting",
    "subscribed",
    "disconnected",
    "ownership_changed",
    "conflict",
    "wrong_device",
    "unsupported_firmware",
    "request_rejected",
    "unsubscribe_uncertain",
    "storage_error",
)


class EnergyCoordinator(DataUpdateCoordinator):
    def __init__(self, hass, entry):
        super().__init__(hass, logging.getLogger(__name__), name="yutai_local_energy", config_entry=entry)
        self.entry = entry
        self.path = Path(hass.config.path("yutai_wifi_energy", entry.entry_id, "energy.sqlite3"))
        self.zone = ZoneInfo(hass.config.time_zone or "UTC")
        self.enabled = False
        self.data = {"status": "disabled"}
        self._stop = Event()
        self._future = None
        self._lock = asyncio.Lock()

    def _credentials(self):
        data = self.entry.data
        return data[CONF_HOST], data[CONF_MAC], data[CONF_TOKEN]

    def _publish(self, state):
        at = state.get("latest_observed_at")
        if at:
            state["last_report_local"] = (
                datetime.fromisoformat(at).astimezone(self.zone).strftime("%Y-%m-%d %H:%M:%S")
            )
        self.hass.loop.call_soon_threadsafe(self.async_set_updated_data, state)

    async def configure(self, enabled, *, explicit=False):
        async with self._lock:
            if self.enabled == enabled:
                return
            self.enabled = enabled
            if not enabled:
                self._stop.set()
                if self._future is not None:
                    await asyncio.shield(self._future)
                self.async_set_updated_data({"status": "disabled"})
                return
            self._stop.clear()
            self.async_set_updated_data({"status": "connecting"})
            pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="yutai-energy")

            def run():
                try:
                    monitor(
                        self.path, self.zone, self._credentials, self._stop, self._publish, reset=explicit
                    )
                except Exception:
                    self._publish({"status": "storage_error"})
                finally:
                    pool.shutdown(wait=False)

            self._future = self.hass.loop.run_in_executor(pool, run)
