"""Policy-aware delivery for consumers outside the trusted event bus."""

from eskit.data_policy import DisclosureDestination
from eskit.events.disclosure import EventDisclosure
from eskit.events.registry import EventRegistry


class ExternalEventListener:
    """Deliver event type and disclosed view, with no access to the original event."""

    def __init__(self, listener, *, disclosure: EventDisclosure, registry: EventRegistry | None = None):
        self._listener = listener
        self._disclosure = disclosure
        self._registry = registry if registry is not None else EventRegistry()

    def __call__(self, event):
        destination = DisclosureDestination.EXTERNAL_LISTENER
        try:
            event_type = self._disclosure.event_type(event, self._registry, destination)
        except KeyError:
            return
        if event_type is not None:
            view = self._disclosure.disclose(event, event_type, destination)
            # Even passthrough observers must not mutate the event seen by other subscribers.
            if view.passthrough:
                from dataclasses import replace
                from eskit.events.payload import normalize_payload

                try:
                    view = replace(view, data=normalize_payload(view.data))
                except Exception:
                    return
            self._listener(event_type, view)
