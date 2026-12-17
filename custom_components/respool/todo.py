"""The "Filament to buy" to-do list.

ReSpool adds an item when a spool crosses the running-low threshold and
removes it when the spool is archived, restocked or deleted. Items the user
adds are left alone.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import TYPE_CHECKING, Any

from homeassistant.components.todo import (
    TodoItem,
    TodoItemStatus,
    TodoListEntity,
    TodoListEntityFeature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .entity import TotalsEntity
from .manager import RespoolManager
from .models import RecordError
from .registry import TODO_COMPLETED, TODO_NEEDS_ACTION

if TYPE_CHECKING:
    from . import RespoolConfigEntry

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: RespoolConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the to-do list."""
    async_add_entities([FilamentToBuyList(entry.runtime_data)])


def _due_to_store(due: date | datetime | None) -> str | None:
    return due.isoformat() if due is not None else None


def _due_from_store(value: str | None) -> date | datetime | None:
    if not value:
        return None
    if "T" in value:
        return dt_util.parse_datetime(value)
    return dt_util.parse_date(value)


class FilamentToBuyList(TotalsEntity, TodoListEntity):
    """Spools to restock."""

    _attr_supported_features = (
        TodoListEntityFeature.CREATE_TODO_ITEM
        | TodoListEntityFeature.UPDATE_TODO_ITEM
        | TodoListEntityFeature.DELETE_TODO_ITEM
        | TodoListEntityFeature.MOVE_TODO_ITEM
        | TodoListEntityFeature.SET_DESCRIPTION_ON_ITEM
        | TodoListEntityFeature.SET_DUE_DATE_ON_ITEM
    )

    def __init__(self, manager: RespoolManager) -> None:
        """Initialise the list."""
        super().__init__(manager, "filament_to_buy")

    async def async_added_to_hass(self) -> None:
        """Follow the stored list."""
        self.async_on_remove(self._manager.registry.async_add_todo_listener(self._todo_changed))

    @callback
    def _todo_changed(self) -> None:
        self.async_write_ha_state()

    @property
    def todo_items(self) -> list[TodoItem]:
        """Return the items."""
        return [
            TodoItem(
                uid=item["uid"],
                summary=item["summary"],
                status=TodoItemStatus(item.get("status", TODO_NEEDS_ACTION)),
                description=item.get("description"),
                due=_due_from_store(item.get("due")),
            )
            for item in self._manager.registry.todo
        ]

    @staticmethod
    def _to_store(item: TodoItem) -> dict[str, Any]:
        return {
            "summary": item.summary or "",
            "status": TodoItemStatus(item.status).value if item.status else TODO_NEEDS_ACTION,
            "description": item.description,
            "due": _due_to_store(item.due),
        }

    async def async_create_todo_item(self, item: TodoItem) -> None:
        """Add a user item."""
        self._manager.registry.async_todo_create(self._to_store(item))

    async def async_update_todo_item(self, item: TodoItem) -> None:
        """Update an item."""
        if item.uid is None:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="todo_missing")
        changes = self._to_store(item)
        if changes["status"] not in (TODO_NEEDS_ACTION, TODO_COMPLETED):
            changes["status"] = TODO_NEEDS_ACTION
        try:
            self._manager.registry.async_todo_update(item.uid, changes)
        except RecordError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="todo_missing"
            ) from err

    async def async_delete_todo_items(self, uids: list[str]) -> None:
        """Delete items."""
        self._manager.registry.async_todo_delete(uids)

    async def async_move_todo_item(self, uid: str, previous_uid: str | None = None) -> None:
        """Reorder an item."""
        try:
            self._manager.registry.async_todo_move(uid, previous_uid)
        except RecordError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="todo_missing"
            ) from err
