"""On-demand light bar actions for a single Bose speaker."""

from typing import Any

from pybose.BoseSpeaker import BoseRequestException, BoseSpeaker

from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr

try:
    import probatio as vol
except ImportError:  # Older Home Assistant versions
    import voluptuous as vol

from .const import DOMAIN

RESOURCE = "/ui/lightbar"


def _name(value: str) -> str:
    """Reject empty identifiers and animation names before any request."""
    if not isinstance(value, str) or not value.strip():
        raise vol.Invalid("Expected a non-empty name")
    return value.strip()


DEVICE = {vol.Required("device_id"): _name}
PLAY = vol.Schema({
    **DEVICE,
    vol.Required("animation"): _name,
    vol.Optional("transition", default="SMOOTH"): vol.In(("SMOOTH", "IMMEDIATE")),
    vol.Optional("repeat", default=False): bool,
})


def _speaker(hass: HomeAssistant, device_id: str) -> BoseSpeaker:
    """Resolve the actual speaker, excluding linked accessories and stale entries."""
    device = dr.async_get(hass).async_get(device_id)
    if device is not None:
        for entry_id in device.config_entries:
            runtime = hass.data.get(DOMAIN, {}).get(entry_id, {})
            speaker = runtime.get("speaker")
            if speaker is None or runtime.get("stopping"):
                continue
            if (DOMAIN, speaker.get_device_id()) not in device.identifiers:
                continue
            if not speaker.is_connected():
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="lightbar_offline"
                )
            if not speaker.has_capability(RESOURCE):
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="lightbar_unavailable"
                )
            return speaker
    raise ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="speaker_not_found",
        translation_placeholders={"device_id": device_id},
    )


async def _request(speaker: BoseSpeaker, method: str, body=None) -> dict[str, Any]:
    """Use the pinned client's capability check and bounded response timeout."""
    try:
        return await speaker._request(RESOURCE, method, body)  # noqa: SLF001
    except (OSError, BoseRequestException) as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="lightbar_failed"
        ) from err


async def _read(speaker: BoseSpeaker) -> dict[str, Any]:
    """Only expose the animation names and transitions supplied by this device."""
    state = await _request(speaker, "GET")
    try:
        properties = state.get("properties") or {}
        current = (state.get("currentValue") or {}).get("value")
        animations = properties.get("supportedValues", [])
        transitions = properties.get("supportedTransitions", [])
        for values in (animations, transitions):
            if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
                raise ValueError("Invalid light bar options")
    except (AttributeError, ValueError) as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="lightbar_failed"
        ) from err
    return {"current": current, "animations": animations, "transitions": transitions}


def register_lightbar_services(hass: HomeAssistant) -> None:
    """Register once during component setup, without contacting any speaker."""

    async def get_animations(call: ServiceCall) -> ServiceResponse:
        return await _read(_speaker(hass, call.data["device_id"]))

    async def play(call: ServiceCall) -> None:
        data = call.data
        speaker = _speaker(hass, data["device_id"])
        choices = await _read(speaker)
        if data["animation"] not in choices["animations"] or (
            choices["transitions"] and data["transition"] not in choices["transitions"]
        ):
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="lightbar_invalid"
            )
        # The entry may have unloaded while waiting for the list.
        if _speaker(hass, data["device_id"]) is not speaker:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="lightbar_offline"
            )
        animation = {
            "value": data["animation"],
            "transition": data["transition"],
            "repeat": data["repeat"],
        }
        await _request(speaker, "PUT", {"nextValue": animation})

    async def stop(call: ServiceCall) -> None:
        await _request(_speaker(hass, call.data["device_id"]), "DELETE")

    hass.services.register(
        DOMAIN, "get_lightbar_animations", get_animations,
        schema=vol.Schema(DEVICE), supports_response=SupportsResponse.ONLY,
    )
    hass.services.register(DOMAIN, "play_lightbar_animation", play, schema=PLAY)
    hass.services.register(
        DOMAIN, "stop_lightbar_animation", stop, schema=vol.Schema(DEVICE)
    )
