"""Exercise the registered light bar actions without any network sockets."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import probatio
import pytest

from homeassistant.core import SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

import bose
from bose.lightbar import RESOURCE

LIST = "get_lightbar_animations"
PLAY = "play_lightbar_animation"
STOP = "stop_lightbar_animation"


@pytest.fixture
def actions(hass, speaker, monkeypatch):
    """Capture component registration and apply the actual action schemas."""
    speaker.capabilities = (RESOURCE,)
    speaker.values[RESOURCE] = {
        "currentValue": {"value": "PULSE"},
        "properties": {
            "supportedValues": ["PULSE", "WAVE"],
            "supportedTransitions": ["SMOOTH", "IMMEDIATE"],
        },
    }
    hass.data["bose"] = {"entry": {"speaker": speaker}}
    devices = {
        "bar": SimpleNamespace(
            config_entry_id="entry", identifiers={("bose", speaker.get_device_id())}
        ),
        "sub": SimpleNamespace(config_entry_id="entry", identifiers={("bose", "sub")}),
    }
    registry = SimpleNamespace(async_get=devices.get)
    monkeypatch.setattr(bose.dr, "async_get", lambda _: registry)
    registered = {}

    def register(domain, name, handler, **kwargs):
        assert domain == "bose"
        registered[name] = (handler, kwargs)

    hass.services = SimpleNamespace(register=register)
    assert bose.setup(hass, {})
    assert registered[LIST][1]["supports_response"] is SupportsResponse.ONLY
    assert speaker.requests == []

    async def call(name, device_id="bar", **kwargs):
        handler, options = registered[name]
        schema = options.get("schema", dict)
        data = schema({"device_id": device_id, **kwargs})
        return await handler(SimpleNamespace(data=data))

    return call


async def test_list_reads_only(actions, speaker):
    assert await actions(LIST) == {
        "current": "PULSE",
        "animations": ["PULSE", "WAVE"],
        "transitions": ["SMOOTH", "IMMEDIATE"],
    }
    assert speaker.requests == [
        {"resource": "/ui/lightbar", "method": "GET", "body": None, "checkCapabilities": True}
    ]


async def test_idle_without_options(actions, speaker):
    speaker.values[RESOURCE] = {}
    assert await actions(LIST) == {"current": None, "animations": [], "transitions": []}
    with pytest.raises(ServiceValidationError):
        await actions(PLAY, animation="PULSE")
    assert [r["method"] for r in speaker.requests] == ["GET", "GET"]


@pytest.mark.parametrize("options", [{}, {"transition": "IMMEDIATE", "repeat": True}])
async def test_play_checks_then_sends_exact_payload(actions, speaker, options):
    await actions(PLAY, animation="WAVE", **options)
    read, write = speaker.requests
    assert read["method"] == "GET"
    assert write == {
        "resource": "/ui/lightbar",
        "method": "PUT",
        "body": {"nextValue": {
            "value": "WAVE", "transition": "SMOOTH", "repeat": False, **options
        }},
        "checkCapabilities": True,
    }


async def test_stop_needs_no_lookup_of_patterns(actions, speaker):
    await actions(STOP)
    assert speaker.requests == [
        {"resource": "/ui/lightbar", "method": "DELETE", "body": None, "checkCapabilities": True}
    ]


@pytest.mark.parametrize("options", [
    {}, {"animation": " "}, {"animation": "PULSE", "repeat": "false"},
    {"animation": "PULSE", "transition": "OTHER"}, {"device_id": ["bar"], "animation": "WAVE"},
])
async def test_invalid_input_never_contacts_speaker(actions, speaker, options):
    with pytest.raises(probatio.Invalid):
        await actions(PLAY, **options)
    assert not speaker.requests


@pytest.mark.parametrize("device", ["missing", "sub"])
async def test_only_the_speaker_can_be_targeted(actions, speaker, device):
    with pytest.raises(ServiceValidationError):
        await actions(STOP, device_id=device)
    assert not speaker.requests


async def test_offline_unsupported_and_stopping(actions, hass, speaker):
    speaker.connected = False
    with pytest.raises(HomeAssistantError):
        await actions(PLAY, animation="PULSE")
    speaker.connected = True
    speaker.capabilities = ()
    with pytest.raises(ServiceValidationError):
        await actions(LIST)
    speaker.capabilities = (RESOURCE,)
    hass.data["bose"]["entry"]["stopping"] = True
    with pytest.raises(ServiceValidationError):
        await actions(STOP)
    assert not speaker.requests


async def test_reject_unsupported_or_malformed_options(actions, speaker):
    properties = speaker.values[RESOURCE]["properties"]
    properties["supportedTransitions"] = ["SMOOTH"]
    with pytest.raises(ServiceValidationError):
        await actions(PLAY, animation="WAVE", transition="IMMEDIATE")
    with pytest.raises(ServiceValidationError):
        await actions(PLAY, animation="UNKNOWN")
    properties["supportedValues"] = "WAVE"
    with pytest.raises(HomeAssistantError):
        await actions(PLAY, animation="WAVE")
    assert [r["method"] for r in speaker.requests] == ["GET"] * 3


async def test_timeout_does_not_send_animation(actions, speaker):
    speaker._request = AsyncMock(side_effect=TimeoutError)
    with pytest.raises(HomeAssistantError):
        await actions(PLAY, animation="PULSE")
    speaker._request.assert_awaited_once_with(RESOURCE, "GET", None)


async def test_unload_during_lookup_blocks_play(actions, speaker, hass):
    async def unload(*args):
        hass.data["bose"].clear()
        return speaker.values[RESOURCE]

    speaker._request = AsyncMock(side_effect=unload)
    with pytest.raises(ServiceValidationError):
        await actions(PLAY, animation="PULSE")
    speaker._request.assert_awaited_once_with(RESOURCE, "GET", None)


async def test_custom_get_uses_current_device_registry(actions, speaker):
    response = await actions("send_custom_request", resource=RESOURCE, method="GET")
    assert response["summary"].startswith("Successfully")
    assert [r["method"] for r in speaker.requests] == ["GET"]


def test_registry_fallback_is_lazy():
    class Device:
        config_entry_id = "entry"

        @property
        def primary_config_entry(self):
            raise AssertionError("Deprecated property accessed on a current device")

    assert bose.config_entry_id(Device()) == "entry"
    assert bose.config_entry_id(SimpleNamespace(primary_config_entry="legacy")) == "legacy"
    assert bose.config_entry_id(None) is None
