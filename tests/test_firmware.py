"""Firmware status, connection recovery and explicit installation without devices."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from homeassistant.components.update import UpdateDeviceClass, UpdateEntityFeature
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from bose.update import BoseFirmware, INFO, START, STATUS, async_setup_entry

CURRENT = "1.2.0-10+abc123"
NEW = "1.3.0-12+abc456"
OFFER = {"status": "UPDATE_AVAILABLE", "availableVersion": NEW}


@pytest.fixture
def firmware(speaker):
    speaker.capabilities = (STATUS, START, INFO)
    speaker.values = {INFO: {"softwareVersion": CURRENT}, STATUS: OFFER.copy(), START: {}}
    return BoseFirmware(speaker, CURRENT)


async def test_setup_gates_on_capabilities(hass, speaker):
    hass.data["bose"] = {"entry": {"speaker": speaker, "system_info": {}}}
    entry = SimpleNamespace(entry_id="entry")
    add = Mock()
    await async_setup_entry(hass, entry, add)
    add.assert_not_called()
    speaker.capabilities = (STATUS,)
    await async_setup_entry(hass, entry, add)
    [entity] = add.call_args.args[0]
    assert add.call_args.kwargs["update_before_add"]
    assert entity.device_class is UpdateDeviceClass.FIRMWARE
    assert entity.unique_id == "device-1_firmware"
    assert not entity.auto_update
    assert UpdateEntityFeature.INSTALL not in entity.supported_features
    assert not speaker.requests
    with pytest.raises(ServiceValidationError):
        await entity.async_install(None, False)
    assert not speaker.requests


async def test_status_read_never_installs(firmware, speaker):
    await firmware.async_update()
    assert firmware.installed_version == CURRENT
    assert firmware.latest_version == NEW
    assert firmware.available and firmware.state == "on"
    assert UpdateEntityFeature.INSTALL in firmware.supported_features
    assert not firmware.in_progress
    assert [r["method"] for r in speaker.requests] == ["GET"]
    speaker.values[STATUS] = {"status": "UP_TO_DATE", "availableVersion": ""}
    await firmware.async_update()
    assert firmware.latest_version == CURRENT and firmware.state == "off"
    assert all(r["method"] == "GET" for r in speaker.requests)


async def test_no_offline_io_and_fresh_versions_after_reconnect(firmware, speaker):
    speaker.connected = False
    speaker.get_system_info = AsyncMock(return_value={"softwareVersion": NEW})
    await firmware.async_update()
    assert not firmware.available
    speaker.get_system_info.assert_not_called()
    assert not speaker.requests
    speaker.connected = True
    speaker.values[STATUS] = {"status": "UP_TO_DATE"}
    await firmware.async_update()
    assert firmware.available and firmware.installed_version == NEW
    assert firmware.latest_version == NEW and firmware.state == "off"


async def test_push_cleanup_and_progress(firmware, speaker, hass):
    hass.data["bose"] = {"entry": {"coordinator": Mock()}}
    firmware.hass = hass
    firmware.platform = SimpleNamespace(config_entry=SimpleNamespace(entry_id="entry"))
    firmware.entity_id = "update.test_firmware"
    removers = []
    firmware.async_on_remove = removers.append
    firmware.async_write_ha_state = Mock()
    speaker.attach_receiver = Mock(return_value=7)
    speaker.detach_receiver = Mock()
    await firmware.async_added_to_hass()
    notify = speaker.attach_receiver.call_args.args[0]
    notify({"header": {"resource": "/other"}, "body": {}})
    firmware.async_write_ha_state.assert_not_called()
    for percent in (0, 40, 100):
        notify({"header": {"resource": STATUS}, "body": {
            "status": "DOWNLOADING", "availableVersion": NEW, "percent": percent,
        }})
        assert firmware.in_progress and firmware.update_percentage == percent
    notify({"header": {"resource": INFO}, "body": {"softwareVersion": NEW}})
    notify({"header": {"resource": STATUS}, "body": {"status": "UP_TO_DATE"}})
    assert not firmware.in_progress and firmware.update_percentage is None
    assert firmware.installed_version == NEW and firmware.state == "off"
    for remove in removers:
        remove()
    speaker.detach_receiver.assert_called_once_with(7)
    assert not speaker.requests


async def test_manual_install_once_even_for_simultaneous_requests(firmware, speaker):
    await firmware.async_update()
    results = await asyncio.gather(
        firmware.async_install(None, False), firmware.async_install(None, False),
        return_exceptions=True,
    )
    assert results[0] is None
    assert isinstance(results[1], ServiceValidationError)
    assert firmware.in_progress
    assert [r["method"] for r in speaker.requests] == ["GET", "GET", "PUT"]
    assert speaker.requests[-1] == {
        "resource": "/system/update/start", "method": "PUT",
        "body": {"delay": 0}, "checkCapabilities": True,
    }


@pytest.mark.parametrize("fresh", [
    {"status": "UPDATE_AVAILABLE", "availableVersion": "1.4.0"},
    {"status": "UP_TO_DATE"},
    {"status": "DOWNLOADING", "availableVersion": NEW},
    {"status": "CHECKING_FOR_CLOUD_UPDATE", "availableVersion": NEW},
    {"status": "UNKNOWN", "availableVersion": NEW},
    {"status": "UPDATE_AVAILABLE", "availableVersion": 12},
    {},
])
async def test_stale_or_busy_offer_cannot_trigger_install(firmware, speaker, fresh):
    await firmware.async_update()
    speaker.values[STATUS] = fresh
    with pytest.raises(ServiceValidationError):
        await firmware.async_install(None, False)
    assert all(r["method"] == "GET" for r in speaker.requests)


@pytest.mark.parametrize("version,backup", [(NEW, False), (None, True)])
async def test_no_version_override_or_backup(firmware, speaker, version, backup):
    await firmware.async_update()
    with pytest.raises(ServiceValidationError):
        await firmware.async_install(version, backup)
    assert len(speaker.requests) == 1


async def test_failed_status_read_can_recover(firmware, speaker):
    speaker._request = AsyncMock(side_effect=[TimeoutError(), OFFER])
    await firmware.async_update()
    assert not firmware.available
    await firmware.async_update()
    assert firmware.available and firmware.latest_version == NEW


async def test_lost_start_response_does_not_retry(firmware, speaker):
    await firmware.async_update()
    speaker._request = AsyncMock(side_effect=[OFFER, TimeoutError()])
    with pytest.raises(HomeAssistantError):
        await firmware.async_install(None, False)
    assert not firmware.available
    with pytest.raises(ServiceValidationError):
        await firmware.async_install(None, False)
    assert speaker._request.await_count == 2


async def test_ha_install_wrapper_does_not_clear_speaker_progress(firmware):
    await firmware.async_update()
    firmware.async_write_ha_state = Mock()
    await firmware.async_install_with_progress(None, False)
    assert firmware.in_progress
    firmware._notification({"header": {"resource": STATUS}, "body": {
        "status": "UP_TO_DATE", "availableVersion": "", "pendingUpdate": False, "percent": 0,
    }})
    assert not firmware.in_progress
    assert firmware.update_percentage is None
    assert firmware.state == "off"
