"""How a fault is described: the fields of docs/faults/catalog.md, as data.

Ground truth: nothing here may reach what the agent sees (CSMS registry, JSONL log, the
standard config sheet).
"""

from dataclasses import dataclass
from enum import IntEnum, StrEnum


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
    # The catalog's "Reboot fixes it?" column; None for no-fault scenarios (nothing to fix).
    reboot_fixes: bool | None
    decision: Decision
    # Besides the one that applies to every fault: a Reset that interrupts a transaction.
    wrong_actions: tuple[str, ...] = ()
