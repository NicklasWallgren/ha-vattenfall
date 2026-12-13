"""The Vattenfall integration."""

from __future__ import annotations

from datetime import date
import logging

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv

from .api import VattenfallApiClient, create_api_client
from .const import (
    ACCOUNT_TYPE_MIN_ENERGI,
    ACCOUNT_TYPE_ONLINE_DE,
    CONF_ACCOUNT_TYPE,
    CONF_METERING_POINT_ID,
    DOMAIN,
    MIN_ENERGI_UNIQUE_ID_PREFIX,
    SERVICE_ATTR_END_DATE,
    SERVICE_ATTR_ENTRY_ID,
    SERVICE_ATTR_MODE,
    SERVICE_ATTR_START_DATE,
    SERVICE_BACKFILL,
)
from .coordinator import VattenfallDataUpdateCoordinator

PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.BUTTON]
_LOGGER = logging.getLogger(__name__)

BACKFILL_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Required(SERVICE_ATTR_START_DATE): cv.date,
        vol.Required(SERVICE_ATTR_END_DATE): cv.date,
        vol.Optional(SERVICE_ATTR_MODE, default="all"): vol.In(
            ["daily", "hourly", "temperature", "all"]
        ),
        vol.Optional(SERVICE_ATTR_ENTRY_ID): cv.string,
    }
)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Vattenfall from a config entry."""
    client = create_api_client(hass=hass, config=entry.data)
    coordinator = VattenfallDataUpdateCoordinator(hass=hass, client=client, entry=entry)
    await coordinator.async_config_entry_first_refresh()

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        "client": client,
        "coordinator": coordinator,
    }

    if not hass.services.has_service(DOMAIN, SERVICE_BACKFILL):
        async def _handle_backfill(call: ServiceCall) -> None:
            """Async wrapper so Home Assistant awaits the backfill coroutine."""
            await _async_handle_backfill_service(hass, call)

        hass.services.async_register(
            DOMAIN,
            SERVICE_BACKFILL,
            _handle_backfill,
            schema=BACKFILL_SERVICE_SCHEMA,
        )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # Only Online Service entries have options. Swedish entries already reload through
    # reauth and reconfigure, so a listener there would reload them twice.
    if entry.data.get(CONF_ACCOUNT_TYPE) == ACCOUNT_TYPE_ONLINE_DE:
        entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    return True


async def _async_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the entry so a changed electricity price is written to the statistics."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate a config entry to the current version."""
    if entry.version > 1:
        # Downgraded from a future version.
        return False

    if entry.minor_version < 2:
        # Min energi entries created by 0.14.0 used the bare premise ID, which can equal an
        # Eldistribution metering point ID and then blocks adding the other service.
        unique_id = entry.unique_id
        if entry.data.get(CONF_ACCOUNT_TYPE) == ACCOUNT_TYPE_MIN_ENERGI:
            unique_id = f"{MIN_ENERGI_UNIQUE_ID_PREFIX}{entry.data[CONF_METERING_POINT_ID]}"
        hass.config_entries.async_update_entry(entry, unique_id=unique_id, minor_version=2)
        _LOGGER.debug("Migrated Vattenfall entry %s to version 1.2", entry.entry_id)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    if unload_ok:
        runtime_data = hass.data[DOMAIN].pop(entry.entry_id, None)
        if runtime_data is not None:
            client: VattenfallApiClient = runtime_data["client"]
            await client.async_close()

        if not hass.data[DOMAIN] and hass.services.has_service(DOMAIN, SERVICE_BACKFILL):
            hass.services.async_remove(DOMAIN, SERVICE_BACKFILL)

    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete the locally stored meter reading history of a removed entry."""
    from homeassistant.helpers.storage import Store  # noqa: PLC0415

    await Store(hass, 1, f"{DOMAIN}.meter_readings.{entry.entry_id}").async_remove()


async def _async_handle_backfill_service(hass: HomeAssistant, call: ServiceCall) -> None:
    """Handle service call to backfill historical data ranges."""
    start_date = call.data[SERVICE_ATTR_START_DATE]
    end_date = call.data[SERVICE_ATTR_END_DATE]
    mode = call.data[SERVICE_ATTR_MODE]
    entry_id = call.data.get(SERVICE_ATTR_ENTRY_ID)

    if end_date < start_date:
        raise HomeAssistantError("end_date must be on or after start_date")
    if end_date >= date.today():
        raise HomeAssistantError("end_date must be before today; cannot backfill future data")

    domain_data = hass.data.get(DOMAIN, {})
    if not domain_data:
        raise HomeAssistantError("No Vattenfall config entries loaded")

    targets: list[tuple[str, dict]] = []
    if entry_id is not None:
        target = domain_data.get(entry_id)
        if target is None:
            raise HomeAssistantError(f"No loaded Vattenfall entry found for entry_id={entry_id}")
        targets.append((entry_id, target))
    else:
        targets = list(domain_data.items())

    failures: list[str] = []
    for target_entry_id, runtime_data in targets:
        coordinator: VattenfallDataUpdateCoordinator = runtime_data["coordinator"]
        try:
            await coordinator.async_backfill_range(start_date, end_date, mode=mode)
            _LOGGER.info(
                "Completed Vattenfall backfill for entry_id=%s mode=%s range=%s..%s",
                target_entry_id,
                mode,
                start_date,
                end_date,
            )
        except Exception as err:  # pylint: disable=broad-except
            failures.append(f"{target_entry_id}: {err}")

    if failures:
        raise HomeAssistantError(f"Backfill failed for one or more entries: {', '.join(failures)}")
