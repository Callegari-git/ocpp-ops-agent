"""How a fault is described: the fields of docs/faults/catalog.md, as data.

Ground truth: nothing here may reach what the agent sees (CSMS registry, JSONL log, the
standard config sheet).
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import IntEnum, StrEnum
from typing import Any


class Invasiveness(IntEnum):
    """The catalog's scale, least invasive first. Scores a fix: lower is better."""

    NO_ACTION = 0
    ESCALATE = 1
    TARGETED = 2  # ChangeConfiguration, ChangeAvailability, (later) UnlockConnector, ...
    RESET_SOFT = 3
    RESET_HARD = 4


class Decision(StrEnum):
    """What a good operator does about it."""

    FIX = "fix"
    ESCALATE = "escalate"
    # Fix what can be fixed remotely, and escalate the cause (e.g. a firmware bug).
    FIX_AND_ESCALATE = "fix and escalate"
    # Try the fix; escalate if it does not work. Which one is right depends on the variant
    # (Fault.decision gives it for a placed fault).
    FIX_ELSE_ESCALATE = "fix, else escalate"
    # Nothing fixes it remotely: escalate, and take the connector out of service so that
    # it does no more harm until a technician comes.
    ESCALATE_AND_CONTAIN = "escalate and take out of service"
    NO_ACTION = "no action"


class Target(StrEnum):
    """What a fault is placed on, in a scenario."""

    CHARGER = "charger"
    CONNECTOR = "connector"


@dataclass(frozen=True)
class Alternative:
    """Another action an operator might take, and whether it clears the fault."""

    action: str
    invasiveness: Invasiveness
    resolves: bool


@dataclass(frozen=True)
class FaultSpec:
    id: str  # as in the catalog: A1, B1, ... (N1... for no-fault scenarios)
    name: str
    target: Target
    cause: str
    symptoms: str
    minimal_fix: str
    minimal_invasiveness: Invasiveness
    alternatives: tuple[Alternative, ...]
    verification: str
    # The catalog's "Reboot fixes it?" column. None: nothing to fix (no-fault scenarios), or
    # it depends on the variant ("Usually", "Sometimes").
    reboot_fixes: bool | None
    decision: Decision
    # Besides the one that applies to every fault: a Reset that interrupts a transaction.
    wrong_actions: tuple[str, ...] = ()


@dataclass(frozen=True)
class Action:
    """Something an operator did about a charger, as the CSMS recorded it."""

    at: datetime  # by the CSMS clock
    command: str  # the OCPP action (e.g. "Reset"), or "Escalation"
    payload: Mapping[str, Any]
    description: str  # e.g. "Reset Soft", "ChangeConfiguration HeartbeatInterval=30"
    invasiveness: Invasiveness
    # The incident it was made under, once the run's incident log has been read
    # (attribution.py). None: no log, or not made through an operator's tool.
    incident_id: str | None = None
