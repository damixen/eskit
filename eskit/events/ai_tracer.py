import json
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from eskit.data_policy import DisclosureDestination
from eskit.events.disclosure import EventDisclosure, valid_envelope
from eskit.utils.paths import CACHE_ROOT
from eskit.events.event import Event
from eskit.events.registry import EventRegistry


class AITracer:
    def __init__(
        self,
        flow_id: str,
        path: Path | None = None,
        registry: EventRegistry | None = None,
        *,
        disclosure: EventDisclosure | None = None,
    ) -> None:
        self.path = path or self._generate_path(flow_id)
        self.registry = registry or EventRegistry()
        self.disclosure = disclosure if disclosure is not None else EventDisclosure()

    def _generate_path(self, flow_id: str) -> Path:
        timestamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
        filename = f"{timestamp}_{flow_id[:8]}.jsonl"

        return CACHE_ROOT / "traces" / filename

    def __call__(self, event: Event) -> None:
        destination = DisclosureDestination.TRACE
        event_type = self.disclosure.event_type(event, self.registry, destination)
        if event_type is None:
            return
        view = self.disclosure.disclose(event, event_type, destination)
        if view.passthrough:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            record = asdict(event)
            record.pop("sources")
            record["type"] = event_type
            with self.path.open("a", encoding="utf-8") as file:
                json.dump(record, file, default=str)
                file.write("\n")
            return

        if not valid_envelope(event):
            return
        record = {
            "type_id": event.type_id, "timestamp": event.timestamp.isoformat(sep=" "),
            "data": view.data if view.data is not None else {},
            "flow_id": event.flow_id, "sequence_id": event.sequence_id, "type": event_type,
        }
        if view.reason is not None:
            record["disclosure"] = {"status": view.status.value, "reason": view.reason}
        if view.modified:
            record["transformation"] = {"modified": True, "records": [asdict(item) for item in view.records]}

        line = json.dumps(record, allow_nan=False)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as file:
            file.write(line + "\n")
