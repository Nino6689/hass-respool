"""Slot adapters, one per printer integration."""

from __future__ import annotations

from .anycubic import AnycubicAdapter
from .bambu import BambuAdapter
from .base import Adapter, EntityAdapter, WriteError
from .contract import ContractAdapter
from .creality import CrealityAdapter
from .custom import CustomSlotAdapter
from .elegoo import ElegooAdapter
from .manual import ManualAdapter
from .moonraker import MoonrakerAdapter
from .octoprint import OctoPrintAdapter
from .prusalink import PrusaLinkAdapter

ADAPTER_CLASSES: tuple[type[Adapter], ...] = (
    AnycubicAdapter,
    BambuAdapter,
    CrealityAdapter,
    ElegooAdapter,
    PrusaLinkAdapter,
    MoonrakerAdapter,
    OctoPrintAdapter,
    ContractAdapter,
    CustomSlotAdapter,
    ManualAdapter,
)

__all__ = ["ADAPTER_CLASSES", "Adapter", "EntityAdapter", "WriteError"]
