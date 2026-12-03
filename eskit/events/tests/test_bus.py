# tests/events/test_bus.py

from dataclasses import replace

from eskit.events import Event, EventBus


def test_event_bus_notifies_listener() -> None:
    received = []
    bus = EventBus()

    bus.subscribe(received.append)

    event = Event.create(
        type_id=1,
        data={"value": 42},
    )

    bus.emit(event)

    assert received == [replace(event, flow_id=bus.flow_id, sequence_id=1)]


def test_event_bus_notifies_multiple_listeners() -> None:
    first = []
    second = []

    bus = EventBus()
    bus.subscribe(first.append)
    bus.subscribe(second.append)

    event = Event.create(
        type_id=1,
    )

    bus.emit(event)

    expected = replace(event, flow_id=bus.flow_id, sequence_id=1)
    assert first == [expected]
    assert second == [expected]


def test_event_bus_with_no_listeners_does_nothing() -> None:
    bus = EventBus()

    bus.emit(
        Event.create(
            type_id=1,
        )
    )
