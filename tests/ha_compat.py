"""Home Assistant test helpers that differ between the two CI jobs.

"HA latest" installs pytest-homeassistant, which core publishes for HA 2026.12
onwards. The minimum job installs pytest-homeassistant-custom-component
(PHACC), which stopped at HA 2026.10. Import from whichever one is installed.
`find_spec` rather than `try/except ImportError`, so a real import error inside
the new package fails loudly instead of falling back to PHACC.
"""

from __future__ import annotations

from importlib.util import find_spec

from homeassistant.const import MAJOR_VERSION, MINOR_VERSION

if find_spec("pytest_homeassistant") is not None:
    from pytest_homeassistant.common import (
        MockConfigEntry,
        async_test_home_assistant,
        mock_storage,
    )
else:
    from pytest_homeassistant_custom_component.common import (
        MockConfigEntry,
        async_test_home_assistant,
        mock_storage,
    )

# Lovelace config that keeps dashboard resources in YAML, where the integration
# can't add to them. HA 2026.12 removed `mode: yaml` (Lovelace now runs in
# storage mode and logs a warning) in favour of `resource_mode: yaml`, which
# HA 2025.4 doesn't have. Gate on the version, not on the option existing.
LOVELACE_YAML_RESOURCES = (
    {"resource_mode": "yaml"}
    if (MAJOR_VERSION, MINOR_VERSION) >= (2026, 12)
    else {"mode": "yaml"}
)

__all__ = [
    "LOVELACE_YAML_RESOURCES",
    "MockConfigEntry",
    "async_test_home_assistant",
    "mock_storage",
]
