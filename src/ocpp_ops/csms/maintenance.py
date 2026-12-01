"""The CSMS's maintenance schedule: when a connector (or a whole charger) is planned out of
service, and why.

Operator information, like a work-order calendar: the week-3 agent may read it. It is what
tells planned maintenance from a connector someone forgot to put back in service, so its
notes must stay neutral: never a fault id or a word from the simulator's own vocabulary.
Booking a window is not an action on a charger, so it is not in the JSONL log.
"""

from datetime import datetime

from pydantic import BaseModel, ConfigDict, model_validator


class MaintenanceWindow(BaseModel):
    model_config = ConfigDict(frozen=True)

    charger_id: str
    connector_id: int | None  # None: the whole charger
    start: datetime
    end: datetime
    note: str

    @model_validator(mode="after")
    def _ends_after_it_starts(self) -> "MaintenanceWindow":
        if self.end <= self.start:
            raise ValueError("a maintenance window must end after it starts")
        return self

    def covers(self, at: datetime) -> bool:
        return self.start <= at < self.end


class MaintenanceSchedule:
    def __init__(self) -> None:
        self._windows: list[MaintenanceWindow] = []

    def book(self, window: MaintenanceWindow) -> None:
        self._windows.append(window)

    def windows(self, charger_id: str | None = None) -> list[MaintenanceWindow]:
        """Every window (of one charger), by start time."""
        chosen = [w for w in self._windows if charger_id is None or w.charger_id == charger_id]
        return sorted(chosen, key=lambda w: w.start)
