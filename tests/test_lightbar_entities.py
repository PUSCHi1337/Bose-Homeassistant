"""LED controls use an entry-local selection and never replay on reconnect."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from bose import button, select
from bose.entity import BoseBaseEntity
from bose.lightbar import RESOURCE, lightbar_controls

from .conftest import FakeSpeaker


@pytest.fixture
def bar(speaker):
    speaker.capabilities = (RESOURCE,)
    speaker.values[RESOURCE] = {
        "currentValue": {"value": "WAVE"},
        "properties": {
            "supportedValues": ["WAVE", "PULSE", "WAVE", ""],
            "supportedTransitions": ["SMOOTH", "IMMEDIATE"],
        },
    }
    speaker.get_product_settings = AsyncMock(return_value={"presets": {"presets": {}}})
    return speaker


async def setup_pair(hass, bar, reverse=False):
    runtime = {"speaker": bar, "system_info": {}}
    hass.data["bose"] = {"test": runtime}
    entry = SimpleNamespace(entry_id="test")
    entities = []

    def add(items, **kwargs):
        entities.extend(items)

    for platform in ((button, select) if reverse else (select, button)):
        await platform.async_setup_entry(hass, entry, add)
    return entities


@pytest.mark.parametrize("reverse", [True, False])
async def test_controls_share_selection_in_either_setup_order(hass, bar, monkeypatch, reverse):
    entities = await setup_pair(hass, bar, reverse)
    assert len(entities) == 2
    choice, play = entities[::-1] if reverse else entities
    assert isinstance(choice, select.BoseLightbarSelect)
    assert isinstance(play, button.BoseLightbarButton)
    assert not choice.should_poll and not play.should_poll
    assert choice.unique_id != play.unique_id
    assert choice.device_info == play.device_info
    assert not bar.requests

    monkeypatch.setattr(BoseBaseEntity, "async_added_to_hass", AsyncMock())
    removers = []
    for entity in entities:
        entity.async_write_ha_state = Mock()
        entity.async_on_remove = removers.append
        await entity.async_added_to_hass()

    assert choice.options == ["PULSE", "WAVE"]
    assert choice.available and choice.current_option is None
    assert not play.available
    with pytest.raises(ServiceValidationError):
        await play.async_press()
    await choice.async_select_option("WAVE")
    assert play.available and choice.current_option == "WAVE"
    play.async_write_ha_state.assert_called()
    assert [r["method"] for r in bar.requests] == ["GET"]
    for _ in range(2):
        await play.async_press()
    assert [r["method"] for r in bar.requests] == ["GET", "GET", "PUT", "GET", "PUT"]
    assert all(r["resource"] == RESOURCE for r in bar.requests)
    assert bar.requests[-1]["body"] == {
        "nextValue": {"value": "WAVE", "transition": "SMOOTH", "repeat": False}
    }
    for remove in removers:
        remove()
    play.async_write_ha_state.reset_mock()
    await choice.async_select_option("PULSE")
    play.async_write_ha_state.assert_not_called()


async def test_unsupported_speaker_has_neither_control(hass, bar):
    bar.capabilities = ()
    assert await setup_pair(hass, bar) == []
    assert not bar.requests


async def test_not_shared_across_entries_or_reloads(bar):
    first = lightbar_controls({"speaker": bar})
    second = lightbar_controls({"speaker": FakeSpeaker((RESOURCE,), bar.values)})
    await first.refresh()
    await second.refresh()
    first.choose("PULSE")
    assert second.selected is None
    assert lightbar_controls({"speaker": bar}).selected is None


async def test_offline_and_recovery_only_read_when_connected(hass, bar):
    choice, play = await setup_pair(hass, bar)
    await choice.async_update()
    await choice.async_select_option("PULSE")
    bar.connected = False
    assert not choice.available and not play.available
    with pytest.raises(HomeAssistantError):
        await play.async_press()
    assert len(bar.requests) == 1
    bar.connected = True
    await choice.async_update()
    assert choice.current_option == "PULSE" and play.available
    bar.values[RESOURCE]["properties"]["supportedValues"] = ["WAVE"]
    await choice.async_update()
    assert choice.current_option is None and not play.available
    assert [r["method"] for r in bar.requests] == ["GET"] * 3


async def test_invalid_or_stale_choice_never_sent(hass, bar):
    choice, play = await setup_pair(hass, bar)
    await choice.async_update()
    with pytest.raises(ServiceValidationError):
        await choice.async_select_option("UNKNOWN")
    await choice.async_select_option("WAVE")
    bar.values[RESOURCE]["properties"]["supportedValues"] = ["PULSE"]
    with pytest.raises(ServiceValidationError):
        await play.async_press()
    assert [r["method"] for r in bar.requests] == ["GET", "GET"]


async def test_only_immediate_transition(hass, bar):
    bar.values[RESOURCE]["properties"]["supportedTransitions"] = ["IMMEDIATE"]
    choice, play = await setup_pair(hass, bar)
    await choice.async_update()
    await choice.async_select_option("PULSE")
    await play.async_press()
    assert bar.requests[-1]["body"]["nextValue"]["transition"] == "IMMEDIATE"


@pytest.mark.parametrize("values", [[], "invalid", [False]])
async def test_empty_or_malformed_options(hass, bar, values):
    bar.values[RESOURCE]["properties"]["supportedValues"] = values
    choice, play = await setup_pair(hass, bar)
    await choice.async_update()
    assert not choice.available and not play.available
    assert [r["method"] for r in bar.requests] == ["GET"]


async def test_timeout_and_recovery(hass, bar):
    choice, play = await setup_pair(hass, bar)
    request = bar._request
    bar._request = AsyncMock(side_effect=TimeoutError)
    await choice.async_update()
    assert not choice.available and not play.available
    bar._request = request
    await choice.async_update()
    assert choice.available


@pytest.mark.parametrize("change", ["stop", "disconnect", "reselect", "replace"])
async def test_change_during_preflight_cancels_press(hass, bar, change):
    choice, play = await setup_pair(hass, bar)
    await choice.async_update()
    await choice.async_select_option("WAVE")

    async def interrupt(*args):
        runtime = hass.data["bose"]["test"]
        if change == "stop":
            runtime["stopping"] = True
        elif change == "disconnect":
            bar.connected = False
        elif change == "reselect":
            await choice.async_select_option("PULSE")
        else:
            runtime["speaker"] = FakeSpeaker()
        return bar.values[RESOURCE]

    bar._request = AsyncMock(side_effect=interrupt)
    with pytest.raises(HomeAssistantError):
        await play.async_press()
    bar._request.assert_awaited_once_with(RESOURCE, "GET", None)
