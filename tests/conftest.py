"""Shared fixtures."""

from __future__ import annotations

from collections.abc import Generator
from unittest.mock import patch

import pytest

from custom_components.respool import registry

pytest_plugins = "pytest_homeassistant_custom_component"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Load the custom integration in every test."""


@pytest.fixture(autouse=True)
def fast_save() -> Generator[None]:
    """Save the store without the usual delay."""
    with patch.object(registry, "SAVE_DELAY", 0):
        yield


@pytest.fixture(autouse=True)
def no_deprecated_home_assistant_calls(caplog: pytest.LogCaptureFixture) -> Generator[None]:
    """Fail a test in which Home Assistant reports ReSpool for an outdated call."""
    yield
    reports = [
        record.getMessage()
        for when in ("setup", "call")
        for record in caplog.get_records(when)
        if "custom integration 'respool'" in record.getMessage()
        and "Detected" in record.getMessage()
    ]
    assert not reports, reports
