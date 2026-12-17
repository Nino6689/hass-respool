"""The running-low blueprint parses, and the automation it makes validates and runs."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from homeassistant.components.automation.config import (
    AUTOMATION_BLUEPRINT_SCHEMA,
    async_validate_config_item,
)
from homeassistant.components.blueprint import models
from homeassistant.const import CONF_TYPE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.setup import async_setup_component
from homeassistant.util.yaml import load_yaml_dict
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockModule,
    mock_integration,
    mock_platform,
)
import voluptuous as vol

BLUEPRINT = Path(__file__).parent.parent / "blueprints/automation/respool/running_low_notify.yaml"

# Same schema as homeassistant/components/mobile_app/device_action.py. The real
# module can't be imported here: mobile_app pulls in cloud, camera and
# conversation, whose native dependencies the test environment lacks.
MOBILE_APP_ACTION_SCHEMA = cv.DEVICE_ACTION_BASE_SCHEMA.extend(
    {
        vol.Required(CONF_TYPE): "notify",
        vol.Required("message"): cv.template,
        vol.Optional("title"): cv.template,
        vol.Optional("data"): cv.template_complex,
    }
)


def automation_config(phone_id: str, **inputs: Any) -> tuple[models.Blueprint, dict[str, Any]]:
    blueprint = models.Blueprint(
        load_yaml_dict(str(BLUEPRINT)),
        expected_domain="automation",
        schema=AUTOMATION_BLUEPRINT_SCHEMA,
    )
    blueprint_inputs = models.BlueprintInputs(
        blueprint,
        {"use_blueprint": {"path": "x", "input": {"notify_device": phone_id, **inputs}}},
    )
    blueprint_inputs.validate()
    return blueprint, blueprint_inputs.async_substitute()


async def setup_phone(hass: HomeAssistant, sent: list[dict[str, Any]]) -> str:
    async def call_action(
        hass: HomeAssistant, config: dict[str, Any], variables: Any, context: Any
    ) -> None:
        sent.append(
            {
                "title": config["title"].async_render(variables).strip(),
                "message": " ".join(config["message"].async_render(variables).split()),
            }
        )

    mock_integration(hass, MockModule("mobile_app"))
    mock_platform(
        hass,
        "mobile_app.device_action",
        SimpleNamespace(
            ACTION_SCHEMA=MOBILE_APP_ACTION_SCHEMA,
            async_call_action_from_config=call_action,
        ),
    )
    phone_entry = MockConfigEntry(domain="mobile_app")
    phone_entry.add_to_hass(hass)
    return (
        dr.async_get(hass)
        .async_get_or_create(
            config_entry_id=phone_entry.entry_id,
            identifiers={("mobile_app", "phone-1")},
            name="Phone",
        )
        .id
    )


async def test_blueprint_validates_and_runs(hass: HomeAssistant) -> None:
    sent: list[dict[str, Any]] = []
    phone = await setup_phone(hass, sent)
    blueprint, config = automation_config(phone)
    assert blueprint.name == "ReSpool: notify when a spool runs low"
    assert set(blueprint.inputs) == {"notify_device", "also_when_empty", "extra_actions"}
    validated = await async_validate_config_item(hass, "respool_low", config)
    assert validated is not None
    assert validated.validation_status.value == "ok", validated.validation_error

    assert await async_setup_component(
        hass, "automation", {"automation": [{"id": "respool_low", **config}]}
    )
    await hass.async_block_till_done()
    hass.bus.async_fire(
        "respool_running_low",
        {"id": "x", "name": "Blue PLA", "remaining_g": 142.4, "remaining_pct": 14.24},
    )
    await hass.async_block_till_done()
    hass.bus.async_fire("respool_empty", {"id": "x", "name": "Blue PLA"})
    await hass.async_block_till_done()
    assert sent == [
        {"title": "Spool running low", "message": "Blue PLA is down to 142 g (14 %)."},
        {"title": "Spool empty", "message": "Blue PLA has no filament left."},
    ]


async def test_blueprint_can_skip_empty(hass: HomeAssistant) -> None:
    sent: list[dict[str, Any]] = []
    phone = await setup_phone(hass, sent)
    _, config = automation_config(phone, also_when_empty=False)
    assert await async_setup_component(
        hass, "automation", {"automation": [{"id": "respool_low", **config}]}
    )
    await hass.async_block_till_done()
    hass.bus.async_fire("respool_empty", {"id": "x", "name": "Blue PLA"})
    await hass.async_block_till_done()
    assert sent == []
