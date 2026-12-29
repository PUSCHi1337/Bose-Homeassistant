"""Device registry compatibility for Bose service targets."""

from homeassistant.helpers.device_registry import DeviceEntry


def config_entry_id(device: DeviceEntry | None) -> str | None:
    """Read the single owner without evaluating HA's deprecated compatibility property."""
    if device is None:
        return None
    if hasattr(device, "config_entry_id"):
        return device.config_entry_id
    return device.primary_config_entry  # Home Assistant before 2026.10
