"""Tests that Online Service (Germany) support leaves the Swedish entries unchanged."""

from __future__ import annotations

from datetime import date, timedelta
import importlib
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import test_sensor_setup  # noqa: F401  # installs the Home Assistant and sensor stubs


def _install_button_stubs() -> None:
    """Add the Home Assistant names the button platform imports."""
    if "homeassistant.components.button" not in sys.modules:
        button_mod = ModuleType("homeassistant.components.button")
        button_mod.ButtonEntity = object
        sys.modules["homeassistant.components.button"] = button_mod


_install_button_stubs()
integration = importlib.import_module("custom_components.vattenfall")
api = importlib.import_module("custom_components.vattenfall.api")
button = importlib.import_module("custom_components.vattenfall.button")
const = importlib.import_module("custom_components.vattenfall.const")
coordinator_mod = importlib.import_module("custom_components.vattenfall.coordinator")
min_energi_api = importlib.import_module("custom_components.vattenfall.min_energi_api")
sensor = importlib.import_module("custom_components.vattenfall.sensor")

# The sensors each Swedish account type created before Online Service support.
_COMMON_KEYS = {
    "latest_day",
    "month_to_date",
    "average_daily",
    "latest_hour",
    "today_total",
    "today_peak_hour",
    "latest_reading",
    "latest_temperature",
    "today_avg_temperature",
    "today_min_temperature",
    "today_max_temperature",
}
_ELDISTRIBUTION_KEYS = _COMMON_KEYS | {"transfer_fee", "energy_tax", "fixed_fee"}
_MIN_ENERGI_KEYS = _COMMON_KEYS | {"latest_quarter_hour"}

_SWEDISH_ACCOUNTS = (
    (const.ACCOUNT_TYPE_ELDISTRIBUTION, api.VattenfallApiClient, _ELDISTRIBUTION_KEYS),
    (const.ACCOUNT_TYPE_MIN_ENERGI, min_energi_api.VattenfallMinEnergiClient, _MIN_ENERGI_KEYS),
)


def _entry(account_type: str) -> SimpleNamespace:
    return SimpleNamespace(
        entry_id="entry-1",
        title="Home",
        data={const.CONF_ACCOUNT_TYPE: account_type, const.CONF_METERING_POINT_ID: "HDG1"},
        options={},
    )


def _coordinator(client: object, entry: SimpleNamespace):
    coordinator = coordinator_mod.VattenfallDataUpdateCoordinator(
        hass=SimpleNamespace(), client=client, entry=entry
    )
    coordinator.hass = SimpleNamespace()
    return coordinator


class SwedishEntityTests(unittest.IsolatedAsyncioTestCase):
    async def test_swedish_entries_keep_their_sensors(self) -> None:
        for account_type, client_class, expected in _SWEDISH_ACCOUNTS:
            with self.subTest(account_type=account_type):
                entry = _entry(account_type)
                coordinator = _coordinator(client_class, entry)
                registry = test_sensor_setup._FakeEntityRegistry(
                    [f"entry-1_{key}" for key in expected]
                )
                hass = SimpleNamespace(
                    data={const.DOMAIN: {"entry-1": {"coordinator": coordinator}}},
                    entity_registry=registry,
                )
                added: list = []

                await sensor.async_setup_entry(hass, entry, added.extend)

                self.assertEqual({entity.entity_description.key for entity in added}, expected)
                self.assertEqual(registry.removed, [])

    async def test_swedish_entries_have_no_download_button(self) -> None:
        for account_type, client_class, _expected in _SWEDISH_ACCOUNTS:
            with self.subTest(account_type=account_type):
                entry = _entry(account_type)
                coordinator = _coordinator(client_class, entry)
                hass = SimpleNamespace(
                    data={const.DOMAIN: {"entry-1": {"coordinator": coordinator}}}
                )
                added: list = []

                await button.async_setup_entry(hass, entry, added.extend)

                self.assertIsNone(coordinator.download_day)
                self.assertEqual(added, [])


class SwedishCoordinatorTests(unittest.IsolatedAsyncioTestCase):
    async def test_mixed_backfill_fetches_temperature_only_for_swedish_entries(self) -> None:
        entries = {}
        for account_type in (
            const.ACCOUNT_TYPE_ELDISTRIBUTION,
            const.ACCOUNT_TYPE_MIN_ENERGI,
            const.ACCOUNT_TYPE_ONLINE_DE,
        ):
            entry = _entry(account_type)
            entry.entry_id = account_type
            entry.data.update(customer_id="test", password="test", subscription_key="test")
            client = api.create_api_client(None, entry.data)
            client.async_get_daily_consumption = AsyncMock(return_value=[])
            client.async_get_hourly_consumption = AsyncMock(return_value=[])
            client.async_get_hourly_temperature = AsyncMock(return_value=[])
            coordinator = _coordinator(client, entry)
            coordinator.async_request_refresh = AsyncMock()
            entries[account_type] = {"coordinator": coordinator}

        hass = SimpleNamespace(data={const.DOMAIN: entries})
        day = date(2025, 1, 1)
        for mode in ("temperature", "all"):
            call = SimpleNamespace(data={"start_date": day, "end_date": day, "mode": mode})
            await integration._async_handle_backfill_service(hass, call)

        for account_type, runtime in entries.items():
            coordinator = runtime["coordinator"]
            client = coordinator.client
            client.async_get_daily_consumption.assert_awaited_once()
            client.async_get_hourly_consumption.assert_awaited_once()
            if account_type == const.ACCOUNT_TYPE_ONLINE_DE:
                client.async_get_hourly_temperature.assert_not_awaited()
                coordinator.async_request_refresh.assert_awaited_once()
            else:
                self.assertEqual(client.async_get_hourly_temperature.await_count, 2)

    async def test_swedish_entries_download_every_update_without_meter_readings(self) -> None:
        for account_type, client_class, _expected in _SWEDISH_ACCOUNTS:
            with self.subTest(account_type=account_type):
                client = SimpleNamespace(
                    supports_quarter_hour=client_class.supports_quarter_hour,
                    supports_contract=client_class.supports_contract,
                    supports_temperature=client_class.supports_temperature,
                    supports_meter_readings=client_class.supports_meter_readings,
                    default_download_day=client_class.default_download_day,
                    api_timezone=client_class.api_timezone,
                    async_get_daily_consumption=AsyncMock(return_value=[]),
                    async_get_hourly_consumption=AsyncMock(return_value=[]),
                    async_get_quarter_hour_consumption=AsyncMock(return_value=[]),
                    async_get_hourly_temperature=AsyncMock(return_value=[]),
                    async_get_contract=AsyncMock(
                        return_value=api.ContractTariff(
                            transfer_fee_incl_vat=None,
                            energy_tax_incl_vat=None,
                            fixed_fee_incl_vat_incl_discount=None,
                        )
                    ),
                )
                coordinator = _coordinator(client, _entry(account_type))

                with patch.object(
                    coordinator, "_async_load_meter_store", side_effect=AssertionError
                ):
                    data = await coordinator._async_update_data()

                today = date.today()
                client.async_get_daily_consumption.assert_awaited_once_with(
                    (today - timedelta(days=1)).replace(day=1), today - timedelta(days=1)
                )
                client.async_get_hourly_consumption.assert_awaited_once_with(
                    today - timedelta(days=2), today, include_load=True
                )
                self.assertEqual(str(coordinator._tz), "Europe/Stockholm")
                self.assertNotIn(const.ATTR_METER_READING_POINTS, data)
                self.assertNotIn(const.ATTR_LAST_DOWNLOAD, data)
                self.assertEqual(data[const.ATTR_FAILED_GROUPS], set())


class SwedishSetupTests(unittest.IsolatedAsyncioTestCase):
    async def _update_listeners(self, account_type: str) -> list:
        entry = _entry(account_type)
        listeners: list = []
        entry.add_update_listener = lambda listener: listeners.append(listener) or (lambda: None)
        entry.async_on_unload = lambda _remove: None
        hass = SimpleNamespace(
            data={},
            services=SimpleNamespace(has_service=lambda *_args: True),
            config_entries=SimpleNamespace(async_forward_entry_setups=AsyncMock()),
        )
        coordinator = SimpleNamespace(async_config_entry_first_refresh=AsyncMock())
        with (
            patch.object(integration, "create_api_client"),
            patch.object(integration, "VattenfallDataUpdateCoordinator", return_value=coordinator),
        ):
            await integration.async_setup_entry(hass, entry)
        return listeners

    async def test_swedish_entries_are_not_reloaded_on_every_entry_update(self) -> None:
        # Reauth and reconfigure reload Swedish entries already; a listener would reload twice.
        for account_type in (const.ACCOUNT_TYPE_ELDISTRIBUTION, const.ACCOUNT_TYPE_MIN_ENERGI):
            with self.subTest(account_type=account_type):
                self.assertEqual(await self._update_listeners(account_type), [])

    async def test_online_service_entries_reload_on_changed_options(self) -> None:
        listeners = await self._update_listeners(const.ACCOUNT_TYPE_ONLINE_DE)

        self.assertEqual(listeners, [integration._async_options_updated])


if __name__ == "__main__":
    unittest.main()
