"""Config flow: created from YAML (import) so the E2E run needs no clicks."""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult

from . import DOMAIN


class FakeAnycubicFlow(ConfigFlow, domain=DOMAIN):
    """One entry for the fake printer."""

    VERSION = 1

    async def async_step_import(self, data: dict[str, Any]) -> ConfigFlowResult:
        """Create the entry from YAML."""
        await self.async_set_unique_id("fake-kobra-s1")
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title="Fake Kobra S1", data={})

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Same as import."""
        return await self.async_step_import({})
