"""Contrato único de estados y transiciones de viajes Livre."""

from typing import Final, Literal

TripStatus = Literal[
    "pending",
    "searching",
    "scheduled",
    "assigned",
    "arriving",
    "in_progress",
    "conflict",
    "lost",
    "completed",
    "cancelled",
]

ACTIVE_STATUSES: Final[frozenset[str]] = frozenset(
    {"pending", "searching", "scheduled", "assigned", "arriving", "in_progress", "conflict"}
)
OFFER_STATUSES: Final[frozenset[str]] = frozenset({"searching", "scheduled"})
DRIVER_PENDING_STATUSES: Final[frozenset[str]] = frozenset({"searching", "scheduled", "assigned"})
DRIVER_ACTIVE_STATUSES: Final[frozenset[str]] = frozenset({"arriving", "in_progress"})
TERMINAL_STATUSES: Final[frozenset[str]] = frozenset({"completed", "cancelled", "lost"})

ALLOWED_TRANSITIONS: Final[dict[str, frozenset[str]]] = {
    "pending": frozenset({"searching", "scheduled", "cancelled"}),
    "searching": frozenset({"assigned", "scheduled", "cancelled", "lost", "conflict"}),
    "scheduled": frozenset({"searching", "assigned", "cancelled", "conflict"}),
    "assigned": frozenset({"arriving", "in_progress", "searching", "cancelled", "conflict"}),
    "arriving": frozenset({"in_progress", "searching", "cancelled", "conflict"}),
    "in_progress": frozenset({"completed", "cancelled", "conflict"}),
    "conflict": frozenset({"searching", "assigned", "cancelled", "completed"}),
    "lost": frozenset(),
    "completed": frozenset(),
    "cancelled": frozenset(),
}


def can_transition(previous: str | None, new: str) -> bool:
    """Return whether a trip status transition is valid."""
    if previous is None:
        return new in ACTIVE_STATUSES | TERMINAL_STATUSES
    if previous == new:
        return True
    return new in ALLOWED_TRANSITIONS.get(previous, frozenset())


def is_terminal(status: str | None) -> bool:
    return status in TERMINAL_STATUSES
