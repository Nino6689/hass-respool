"""Config flow, options flow and diagnostics."""

from __future__ import annotations

from unittest.mock import patch

from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.diagnostics import (
    get_diagnostics_for_config_entry,
)
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator

from custom_components.respool.const import DOMAIN
from custom_components.respool.spoolman import NotSpoolman, SpoolmanError

from .helpers import SPOOL_ID, add_anycubic, setup_respool, spool_record

VALIDATE = "custom_components.respool.config_flow.async_validate_spoolman"


async def test_user_flow_without_spoolman(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"low_threshold_pct": 20}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "ReSpool"
    options = result["options"]
    assert options["low_threshold_pct"] == 20
    assert options["spoolman_url"] is None
    assert options["allow_printer_writes"] is True
    assert options["adapter_anycubic"] is True
    await hass.async_block_till_done()


@pytest.mark.parametrize(
    ("url", "side_effect", "error"),
    [
        ("not a url", None, "invalid_url"),
        ("http://router.local", NotSpoolman("no version"), "not_spoolman"),
        ("http://router.local", SpoolmanError("HTTP 404", 404), "not_spoolman"),
        ("http://spoolman.local:7912", SpoolmanError("ClientConnectorError"), "cannot_connect"),
    ],
)
async def test_user_flow_spoolman_errors(
    hass: HomeAssistant, url: str, side_effect: Exception | None, error: str
) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    with patch(VALIDATE, side_effect=side_effect):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"low_threshold_pct": 15, "spoolman_url": url}
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"spoolman_url": error}

    with patch(VALIDATE, return_value={"version": "0.27.1"}):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"low_threshold_pct": 15, "spoolman_url": "http://spoolman.local:7912/"},
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["options"]["spoolman_url"] == "http://spoolman.local:7912"
    # Don't start the mirror against a host that doesn't exist.
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    await hass.config_entries.async_unload(entry.entry_id)


async def test_single_instance(hass: HomeAssistant) -> None:
    await setup_respool(hass)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "single_instance_allowed"


async def test_options_flow(hass: HomeAssistant) -> None:
    entry = await setup_respool(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    user_input = {
        "low_threshold_pct": 25,
        "spoolman_read_usage": False,
        "allow_printer_writes": False,
        "adapter_anycubic": True,
        "adapter_bambu": False,
        "adapter_creality": True,
        "adapter_elegoo": True,
        "adapter_prusalink": True,
        "adapter_moonraker": True,
        "adapter_octoprint": True,
        "adapter_contract": True,
        "adapter_custom": True,
        "adapter_manual": True,
    }
    with patch(VALIDATE, side_effect=SpoolmanError("down")):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input | {"spoolman_url": "http://spoolman.local:7912"}
        )
    assert result["errors"] == {"spoolman_url": "cannot_connect"}
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options["low_threshold_pct"] == 25
    assert entry.options["allow_printer_writes"] is False
    assert entry.options["adapter_bambu"] is False
    assert entry.options["spoolman_url"] is None
    # The entry reloaded with the new threshold.
    manager = entry.runtime_data
    assert manager.registry.threshold_pct == 25
    assert "bambu" not in manager.adapters


@pytest.mark.parametrize(
    ("options", "shown"),
    [
        # From before the option, with Spoolman: it read usage, and still does.
        ({"spoolman_url": "http://spoolman.local:7912/"}, True),
        # From before the option, without Spoolman: off when Spoolman is added.
        ({}, False),
        ({"spoolman_url": "http://spoolman.local:7912/", "spoolman_read_usage": False}, False),
    ],
)
async def test_options_show_read_usage(hass: HomeAssistant, options: dict, shown: bool) -> None:
    entry = MockConfigEntry(domain=DOMAIN, title="ReSpool", data={}, options=options)
    entry.add_to_hass(hass)
    with patch("custom_components.respool.spoolman.SpoolmanMirror.async_start"):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        result = await hass.config_entries.options.async_init(entry.entry_id)
    schema = result["data_schema"].schema
    key = next(k for k in schema if k == "spoolman_read_usage")
    assert key.description["suggested_value"] is shown
    assert entry.runtime_data.spoolman_reads_usage is shown


async def test_diagnostics_redacts(
    hass: HomeAssistant, hass_client: ClientSessionGenerator
) -> None:
    add_anycubic(hass)
    with patch("custom_components.respool.spoolman.SpoolmanMirror.async_start"):
        entry = await setup_respool(
            hass, {"spoolman_url": "http://user:secret@spoolman.local:7912/api?token=abc"}
        )
    await entry.runtime_data.async_apply(
        [{"type": "upsert", "spool": spool_record(bambu_tag_uid="AABBCCDD")}], remember=False
    )
    data = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    text = str(data)
    assert "secret" not in text
    assert "token=abc" not in text
    assert "04A1B2C3D4E5F6" not in text
    assert data["options"]["spoolman_url"] == "http://spoolman.local:7912"
    spool = next(s for s in data["spools"] if s["id"] == SPOOL_ID)
    assert spool["tag_uids"] == "**REDACTED**"
    assert data["slots"]
    assert data["manager"]["spoolman"]["url"] == "http://spoolman.local:7912"
