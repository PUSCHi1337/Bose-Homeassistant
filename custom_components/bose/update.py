"""Report speaker firmware and start an offered update only on explicit request."""

import asyncio
from typing import Any

from pybose.BoseSpeaker import (
    BoseFunctionNotSupportedException,
    BoseRequestException,
    BoseSpeaker,
)

from homeassistant.components.update import (
    UpdateDeviceClass,
    UpdateEntity,
    UpdateEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN, _LOGGER
from .entity import BoseBaseEntity

STATUS = "/system/update/status"
START = "/system/update/start"
INFO = "/system/info"
READY = {"UPDATE_AVAILABLE", "UP_TO_DATE", "IDLE", "NONE"}
ACTIVE = {"DOWNLOADING", "INSTALLING", "UPDATING", "REBOOTING", "PREPARING"}


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Only add a firmware entity for speakers advertising the status endpoint."""
    runtime = hass.data[DOMAIN][config_entry.entry_id]
    speaker = runtime["speaker"]
    if speaker.has_capability(STATUS):
        async_add_entities(
            [BoseFirmware(speaker, runtime["system_info"].get("softwareVersion"))],
            update_before_add=True,
        )


class BoseFirmware(BoseBaseEntity, UpdateEntity):
    """Report the speaker's own update offer, independent of the HACS release."""

    _attr_device_class = UpdateDeviceClass.FIRMWARE
    _attr_translation_key = "firmware"
    _attr_auto_update = False
    _attr_should_poll = True

    def __init__(self, speaker: BoseSpeaker, installed: str | None) -> None:
        super().__init__(speaker)
        self._attr_installed_version = installed
        self._attr_supported_features = UpdateEntityFeature.PROGRESS
        if speaker.has_capability(START):
            self._attr_supported_features |= UpdateEntityFeature.INSTALL
        self._phase = None
        self._running = False
        self._install_lock = asyncio.Lock()

    @property
    def in_progress(self) -> bool:
        """Bose reports progress after HA's install service has already returned."""
        return self._running

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        receiver = self.speaker.attach_receiver(self._notification)
        self.async_on_remove(lambda: self.speaker.detach_receiver(receiver))

    def _set_status(self, data: dict[str, Any]) -> None:
        phase = data.get("status")
        offer = data.get("availableVersion")
        if not isinstance(phase, str) or not phase or (
            offer is not None and not isinstance(offer, str)
        ):
            self._attr_available = False
            return
        self._phase = phase
        self._attr_available = True
        self._attr_latest_version = offer or self.installed_version
        self._running = phase in ACTIVE
        percent = data.get("percent")
        self._attr_update_percentage = (
            percent if self._running and type(percent) in (int, float)
            and 0 <= percent <= 100 else None
        )

    @callback
    def _notification(self, message: dict[str, Any]) -> None:
        """Use the shared subscription, including firmware changes after reboot."""
        resource = (message.get("header") or {}).get("resource")
        data = message.get("body")
        if not isinstance(data, dict):
            return
        if resource == STATUS:
            self._set_status(data)
        elif resource == INFO and isinstance(data.get("softwareVersion"), str):
            previous = self.installed_version
            self._attr_installed_version = data["softwareVersion"]
            if self.latest_version == previous:
                self._attr_latest_version = self.installed_version
        else:
            return
        self.async_write_ha_state()

    async def async_update(self) -> None:
        """Refresh after reconnect and on the HA update platform interval."""
        if not self.speaker.is_connected():
            return
        try:
            info = await self.speaker.get_system_info()
            if not isinstance(info.get("softwareVersion"), str) or not info["softwareVersion"]:
                self._attr_available = False
                return
            self._attr_installed_version = info["softwareVersion"]
            if not self.speaker.is_connected():
                return
            self._set_status(await self.speaker._request(STATUS, "GET"))
        except (
            BoseFunctionNotSupportedException, BoseRequestException,
            OSError, KeyError, TypeError, AttributeError,
        ) as err:
            self._attr_available = False
            _LOGGER.debug("Firmware status unavailable (%s)", type(err).__name__)

    def _can_install(self) -> bool:
        return (
            self.available
            and not self.in_progress
            and self._phase in READY
            and self.state == "on"
            and self.speaker.has_capability(START)
        )

    async def async_install(
        self, version: str | None, backup: bool, **kwargs: Any
    ) -> None:
        """Recheck the displayed offer immediately before requesting installation."""
        async with self._install_lock:
            if backup or version is not None or not self._can_install():
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="firmware_not_ready"
                )
            expected = self.latest_version
            await self.async_update()
            if not self._can_install() or self.latest_version != expected:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="firmware_not_ready"
                )
            self._running = True
            try:
                await self.speaker._request(START, "PUT", {"delay": 0})
            except (BoseFunctionNotSupportedException, BoseRequestException, OSError) as err:
                # The speaker may have rebooted before acknowledging the request.
                # Defer to the next status refresh instead of issuing another start.
                self._attr_available = False
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="firmware_unconfirmed"
                ) from err
