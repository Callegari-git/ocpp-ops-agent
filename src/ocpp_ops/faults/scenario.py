"""Scenario files: a fleet, a seed, and which faults to inject where and when.

A scenario file is ground truth (it says which fault is on which charger): like the
result file, it is never shown to the agent.
"""

from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from ocpp_ops.faults.catalog import FAULTS
from ocpp_ops.faults.spec import Target
from ocpp_ops.fleet.config import ChargerSpec, Fleet, FleetFileError, load_fleet


class ScenarioFileError(Exception):
    """The scenario file (or its fleet file) is missing, invalid, or inconsistent."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class FaultEntry(_Strict):
    """One fault on one charger (or connector), `at` seconds after that charger's first
    accepted boot (never before it: start-up jitter cannot make a fault hit a charger that
    has not booted yet). A fault may wait longer for its target to be ready."""

    fault: str
    charger: str
    connector: int | None = Field(default=None, ge=1)
    at: float = Field(default=0, ge=0)
    # Fault-specific, e.g. A1 {value: 0}. Unset ones are drawn from the fault's seeded RNG.
    params: dict[str, str] = {}

    @field_validator("params", mode="before")
    @classmethod
    def _as_strings(cls, value: object) -> object:
        """YAML reads `0` as an int; OCPP configuration values are strings."""
        if not isinstance(value, dict):
            return value
        return {k: str(v) if isinstance(v, int) and not isinstance(v, bool) else v
                for k, v in value.items()}  # fmt: skip

    @model_validator(mode="after")
    def _fits_the_fault(self) -> Self:
        fault = FAULTS.get(self.fault)
        if fault is None:
            raise ValueError(f"unknown fault {self.fault} (known: {', '.join(FAULTS)})")
        if fault.spec.target == Target.CONNECTOR and self.connector is None:
            raise ValueError(f"{self.fault} is placed on a connector: give `connector`")
        if fault.spec.target == Target.CHARGER and self.connector is not None:
            raise ValueError(f"{self.fault} is placed on a whole charger: no `connector`")
        fault.check_params(self.params)
        return self


class Scenario(_Strict):
    name: str = Field(min_length=1)
    # Replaces the fleet file's seed: the scenario owns the whole run's randomness.
    seed: int
    fleet: Path  # relative to the scenario file
    # A subset of the fleet's chargers; None: all of them.
    chargers: list[str] | None = Field(default=None, min_length=1)
    # Simulated drivers: None keeps the fleet file's `usage`, false removes it.
    usage: bool | None = None
    faults: list[FaultEntry] = []
    # For a generated scenario (eval/generator.py), what kind it is: one known problem,
    # look-alikes only, two problems on one charger, a problem type held out of
    # development. The results are also shown by kind.
    kind: Literal["single", "look-alike", "pair", "held-out"] | None = None

    @model_validator(mode="after")
    def _one_fault_of_a_kind_per_target(self) -> Self:
        targets = Counter((f.fault, f.charger, f.connector) for f in self.faults)
        twice = [f"{fault} on {charger}" for (fault, charger, _), n in targets.items() if n > 1]
        if twice:
            raise ValueError(f"placed twice: {', '.join(twice)}")
        return self


@dataclass(frozen=True)
class LoadedScenario:
    scenario: Scenario
    fleet: Fleet  # with the scenario's seed and usage

    def chargers(self) -> list[ChargerSpec]:
        """The chargers this scenario runs, in fleet order."""
        wanted = self.scenario.chargers
        return [s for s in self.fleet.chargers() if wanted is None or s.id in wanted]


def load_scenario(path: Path) -> LoadedScenario:
    """Read and validate a scenario and its fleet. Every problem is a ScenarioFileError."""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise ScenarioFileError(f"{path}: cannot read file: {error.strerror}") from error
    except yaml.YAMLError as error:
        raise ScenarioFileError(f"{path}: invalid YAML: {error}") from error
    if not isinstance(data, dict):
        raise ScenarioFileError(f"{path}: expected a mapping at the top level")
    try:
        scenario = Scenario.model_validate(data)
    except ValidationError as error:
        lines = [
            f"{path}: {'.'.join(str(p) for p in problem['loc']) or '(top level)'}: {problem['msg']}"
            for problem in error.errors()
        ]
        raise ScenarioFileError("\n".join(lines)) from error
    try:
        fleet = load_fleet(path.parent / scenario.fleet)
    except FleetFileError as error:
        raise ScenarioFileError(f"{path}: fleet: {error}") from error
    update: dict[str, object] = {"seed": scenario.seed}
    if scenario.usage is False:
        update["usage"] = None
    loaded = LoadedScenario(scenario, fleet.model_copy(update=update))
    _check_targets(path, loaded)
    return loaded


def _check_targets(path: Path, loaded: LoadedScenario) -> None:
    """Chargers and connectors must exist in the fleet, and faults must be on chargers the
    scenario runs."""
    all_ids = {s.id for s in loaded.fleet.chargers()}
    unknown = [c for c in loaded.scenario.chargers or [] if c not in all_ids]
    if unknown:
        raise ScenarioFileError(f"{path}: chargers: not in the fleet: {', '.join(unknown)}")
    running = {s.id: s for s in loaded.chargers()}
    for i, fault in enumerate(loaded.scenario.faults):
        where = f"{path}: faults.{i}"
        spec = running.get(fault.charger)
        if spec is None:
            raise ScenarioFileError(f"{where}: charger {fault.charger} is not in this run")
        if fault.connector is not None and fault.connector > spec.connectors:
            raise ScenarioFileError(f"{where}: {fault.charger} has no connector {fault.connector}")
