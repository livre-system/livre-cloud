from app.mobility.status import (
    ACTIVE_STATUSES,
    DRIVER_PENDING_STATUSES,
    TERMINAL_STATUSES,
    can_transition,
)


def test_trip_status_contract_has_single_terminal_set():
    assert TERMINAL_STATUSES == {"completed", "cancelled", "lost"}
    assert DRIVER_PENDING_STATUSES == {"searching", "scheduled", "assigned"}
    assert ACTIVE_STATUSES.isdisjoint(TERMINAL_STATUSES)


def test_trip_status_contract_allows_normal_driver_lifecycle():
    lifecycle = ["searching", "assigned", "arriving", "in_progress", "completed"]
    assert all(can_transition(previous, new) for previous, new in zip(lifecycle, lifecycle[1:]))


def test_trip_status_contract_rejects_resurrection_from_terminal_state():
    assert not can_transition("completed", "searching")
    assert not can_transition("cancelled", "assigned")
    assert can_transition("assigned", "cancelled")
