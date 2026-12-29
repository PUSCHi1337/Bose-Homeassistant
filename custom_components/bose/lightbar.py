"""On-demand light bar actions for a single Bose speaker."""

from collections.abc import Callable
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
from .device import config_entry_id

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
    entry_id = config_entry_id(device)
    runtime = hass.data.get(DOMAIN, {}).get(entry_id, {})
    speaker = runtime.get("speaker")
    if (
        device is None
        or speaker is None
        or runtime.get("stopping")
        or (DOMAIN, speaker.get_device_id()) not in device.identifiers
    ):
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="speaker_not_found",
            translation_placeholders={"device_id": device_id},
        )
    if not speaker.is_connected():
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="lightbar_offline"
        )
    if not speaker.has_capability(RESOURCE):
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="lightbar_unavailable"
        )
    return speaker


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


async def _play_checked(
    resolve: Callable[[], BoseSpeaker],
    name: str,
    transition: str | None,
    repeat: bool,
) -> None:
    """Validate a fresh list and recheck the speaker before a single write."""
    speaker = resolve()
    choices = await _read(speaker)
    transitions = choices["transitions"]
    if transition is None:
        transition = "SMOOTH" if not transitions or "SMOOTH" in transitions else "IMMEDIATE"
    if name not in choices["animations"] or (transitions and transition not in transitions):
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="lightbar_invalid"
        )
    if resolve() is not speaker:
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="lightbar_offline"
        )
    animation = {"value": name, "transition": transition, "repeat": repeat}
    await _request(speaker, "PUT", {"nextValue": animation})


class LightbarControls:
    """Entry-local selection, independent of any currently running animation."""

    def __init__(self, runtime: dict[str, Any]) -> None:
        self.runtime = runtime
        self.speaker: BoseSpeaker = runtime["speaker"]
        self.options: list[str] = []
        self.selected: str | None = None
        self._listeners: set[Callable[[], None]] = set()
        self._playing = False

    def listen(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Keep both entities in sync regardless of platform setup order."""
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)

    def _notify(self) -> None:
        for listener in tuple(self._listeners):
            listener()

    def ready(self) -> bool:
        return (
            not self.runtime.get("stopping")
            and self.runtime.get("speaker") is self.speaker
            and self.speaker.is_connected()
            and self.speaker.has_capability(RESOURCE)
        )

    async def refresh(self) -> None:
        """Read only on addition or reconnect. Discard invalid selections."""
        options = []
        if self.ready():
            try:
                result = await _read(self.speaker)
                options = sorted({s for s in result["animations"] if s.strip()})
            except HomeAssistantError:
                # A missing optional light bar must not break other entities.
                pass
        self.options = options
        if self.selected not in options:
            self.selected = None
        self._notify()

    def choose(self, option: str) -> None:
        """Select locally without opening a connection or sending a command."""
        if not self.ready() or option not in self.options:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="lightbar_invalid"
            )
        self.selected = option
        self._notify()

    async def play_once(self) -> None:
        """Never queue or replay a press, even across a disconnect."""
        name = self.selected
        if self._playing or name is None or name not in self.options:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="lightbar_invalid"
            )

        def resolve() -> BoseSpeaker:
            if not self.ready() or self.selected != name:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="lightbar_offline"
                )
            return self.speaker

        self._playing = True
        try:
            await _play_checked(resolve, name, None, False)
        finally:
            self._playing = False


def lightbar_controls(runtime: dict[str, Any]) -> LightbarControls | None:
    """Share controls only between platforms of the same supported speaker."""
    if not runtime["speaker"].has_capability(RESOURCE):
        return None
    if "lightbar" not in runtime:
        runtime["lightbar"] = LightbarControls(runtime)
    return runtime["lightbar"]


def register_lightbar_services(hass: HomeAssistant) -> None:
    """Register once during component setup, without contacting any speaker."""

    async def get_animations(call: ServiceCall) -> ServiceResponse:
        return await _read(_speaker(hass, call.data["device_id"]))

    async def play(call: ServiceCall) -> None:
        data = call.data
        await _play_checked(
            lambda: _speaker(hass, data["device_id"]),
            data["animation"], data["transition"], data["repeat"],
        )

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
