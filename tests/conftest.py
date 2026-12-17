"""Shared fixtures."""

from __future__ import annotations

from collections.abc import Generator
from unittest.mock import patch

import pytest

pytest_plugins = "pytest_homeassistant_custom_component"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Load the custom integration in every test."""


@pytest.fixture(autouse=True)
def fast_save() -> Generator[None]:
    """Save the store without the usual delay."""
    with patch("custom_components.respool.registry.SAVE_DELAY", 0):
        yield
