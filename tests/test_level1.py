"""The level-1 script (ocpp_ops/level1): its handover rules, RB-01 row by row against a
stand-in for the tools, then whole runs against the simulator."""

import ast
import json
from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from fakes import HEARTBEAT_INTERVAL, TEST_AUTHORIZATION
from ocpp_ops.agent.incidents import Closure, Incident, IncidentLog, Status, Symptom
from ocpp_ops.agent.thresholds import Thresholds
from ocpp_ops.eval.run import run_scenario
from ocpp_ops.faults.scenario import load_scenario
from ocpp_ops.level1.rb01 import heartbeat_late
from ocpp_ops.level1.runbooks import RUNBOOKS
from ocpp_ops.level1.script import ACTOR, Level1
from ocpp_ops.virtual_time import FakeClock

SRC = Path(__file__).parent.parent / "src" / "ocpp_ops"
DOCS = Path(__file__).parent.parent / "docs" / "runbooks"
INTERVAL = 30  # the standard sheet's HeartbeatInterval in the stand-in's views


# --- A stand-in for the tools -------------------------------------------------------------


class Tools:
    """What the script calls on Operations, answered from what a test prepared. It keeps
    the calls that matter (not the reads) and closes or escalates in the real incident log."""

    actor = ACTOR

    def __init__(self, log: IncidentLog, clock: FakeClock) -> None:
        self._log, self._clock = log, clock
        self.chargers: list[dict[str, Any]] = []  # get_charger answers, in order (last: again)
        self.keys: list[dict[str, Any] | None] = []  # get_configuration: None = no answer
        self.resets: list[dict[str, Any]] = []  # reset_charger answers, in order
        self.other_incidents: list[dict[str, Any]] = []  # besides the one in hand
        self.calls: list[str] = []
        self.usage_of: Any = None

    async def get_charger(self, incident_id: str, charger_id: str) -> dict[str, Any]:
        return self.chargers.pop(0) if len(self.chargers) > 1 else self.chargers[0]

    async def get_configuration(
        self, incident_id: str, charger_id: str, keys: Sequence[str]
    ) -> dict[str, Any]:
        held = self.keys.pop(0) if len(self.keys) > 1 else self.keys[0]
        if held is None:
            return {"outcome": "no_answer", "reason": "no answer within 30 s"}
        return {"charger": charger_id, "unknown_keys": [], "keys": [held]}

    async def get_incident_history(self, incident_id: str, charger_id: str) -> dict[str, Any]:
        mine = {"incident": incident_id, "status": "open", "steps": []}
        return {"incidents": [*self.other_incidents, mine]}

    async def choose_runbook(self, incident_id: str, runbook: str, reason: str) -> dict[str, Any]:
        self.calls.append(f"runbook {runbook}")
        return {"outcome": "recorded"}

    async def wait(self, incident_id: str, seconds: float, reason: str) -> dict[str, Any]:
        self._clock.advance(seconds)
        self.calls.append(f"wait {seconds:g}")
        return {"waited_s": seconds}

    async def change_configuration(
        self, incident_id: str, charger_id: str, key: str, value: str, reason: str, dry_run: bool
    ) -> dict[str, Any]:
        self.calls.append(f"{'dry-run' if dry_run else 'change'} {key}={value}")
        return {"outcome": "dry_run"} if dry_run else {"outcome": "applied", "answer": "Accepted"}

    async def reset_charger(
        self, incident_id: str, charger_id: str, kind: str, reason: str
    ) -> dict[str, Any]:
        self.calls.append(f"reset {kind}")
        return self.resets.pop(0)

    async def escalate(
        self,
        incident_id: str,
        charger_id: str,
        family: str,
        diagnosis: str,
        connector_id: int | None = None,
    ) -> dict[str, Any]:
        self.calls.append(f"escalate {family}")
        self._log.escalate(incident_id, ACTOR, family, diagnosis)
        return {"outcome": "applied", "answer": "recorded"}

    async def record_verification(
        self, incident_id: str, checked: str, passed: bool
    ) -> dict[str, Any]:
        self.calls.append("verified")
        return {"outcome": "recorded", "passed": passed}

    async def close_incident(
        self,
        incident_id: str,
        outcome: str,
        summary: str,
        check_again_in_minutes: float | None = None,
    ) -> dict[str, Any]:
        usage = self.usage_of(incident_id)  # set by whoever works the incidents
        self._log.close(incident_id, ACTOR, Closure(outcome), summary, usage=usage)
        return {"outcome": "closed", "as": outcome}


def _charger(
    connected: bool = True,
    heartbeat_s_ago: int | None = 70,
    boot_s_ago: int = 3600,
) -> dict[str, Any]:
    """A charger as get_charger shows it. Times are counted back from one fixed moment."""
    now = FakeClock()()
    beat = None if heartbeat_s_ago is None else now - timedelta(seconds=heartbeat_s_ago)
    return {
        "connected": connected,
        "last_boot": (now - timedelta(seconds=boot_s_ago)).isoformat(),
        "last_heartbeat": None if beat is None else beat.isoformat(),
        "last_heartbeat_s_ago": heartbeat_s_ago,
        "expected_heartbeat_interval_s": INTERVAL,
    }


def _key(value: str) -> dict[str, Any]:
    sheet = str(INTERVAL)
    return {
        "key": "HeartbeatInterval",
        "value": value,
        "standard_sheet": sheet,
        "differs": value != sheet,
    }


@pytest.fixture
def desk(tmp_path: Path) -> tuple[Tools, IncidentLog, Level1]:
    clock = FakeClock()
    log = IncidentLog(tmp_path / "incidents.jsonl", clock)
    tools = Tools(log, clock)
    tools.chargers, tools.keys = [_charger()], [_key(str(INTERVAL))]
    return tools, log, Level1(tools, log, clock, {Symptom.HEARTBEAT: heartbeat_late})  # type: ignore[arg-type]


def _raised(log: IncidentLog, symptom: Symptom = Symptom.HEARTBEAT) -> Incident:
    return log.open(("CP_1", None, symptom), "seen by a test", {}, "a test")


def _handover(incident: Incident) -> tuple[str, str]:
    """(cause, summary) of the incident's handover."""
    assert incident.status == Status.HANDED_OVER, incident.status
    details = incident.events[-1].details
    return details["cause"], details["diagnosis"]


# --- When it hands over without looking further -------------------------------------------


async def test_a_symptom_it_has_no_runbook_for_is_handed_over(
    desk: tuple[Tools, IncidentLog, Level1],
) -> None:
    tools, log, script = desk
    incident = _raised(log, Symptom.UNKNOWN)
    await script.work(incident)
    assert _handover(incident) == ("no rule", "no rule for: unknown symptom")
    assert tools.calls == [] and incident.events[-1].actor == "script"


async def test_a_problem_that_is_back_after_it_was_resolved_is_handed_over(
    desk: tuple[Tools, IncidentLog, Level1],
) -> None:
    """The fix did not hold: doing it again is not a rule, it is a loop."""
    tools, log, script = desk
    incident = _raised(log)
    log.close(incident.id, ACTOR, Closure.RESOLVED, "fixed")
    log.reopen(incident.id, "no heartbeat since boot")
    await script.work(incident)
    cause, summary = _handover(incident)
    assert cause == "recurrence" and "back after it was resolved" in summary
    assert tools.calls == []  # nothing was touched


async def test_a_follow_up_it_asked_for_itself_is_not_a_recurrence(
    desk: tuple[Tools, IncidentLog, Level1],
) -> None:
    tools, log, script = desk
    tools.chargers = [_charger(heartbeat_s_ago=10)]  # regular again
    incident = _raised(log)
    log.close(incident.id, ACTOR, Closure.NO_ACTION_NEEDED, "wait and see")
    log.reopen(incident.id, "the follow-up is due")
    await script.work(incident)
    assert (incident.status, incident.outcome) == (Status.CLOSED, Closure.NO_ACTION_NEEDED)


async def test_two_symptoms_on_one_charger_are_not_a_clear_case(
    desk: tuple[Tools, IncidentLog, Level1],
) -> None:
    tools, log, script = desk
    tools.other_incidents = [{"incident": "INC-0007", "status": "open", "steps": []}]
    incident = _raised(log)
    await script.work(incident)
    cause, summary = _handover(incident)
    assert cause == "ambiguity" and "INC-0007 also open on CP_1" in summary
    assert tools.calls == []


# --- RB-01, row by row --------------------------------------------------------------------


async def test_rb01_a_wrong_interval_is_restored_and_checked(
    desk: tuple[Tools, IncidentLog, Level1],
) -> None:
    tools, log, script = desk
    tools.keys = [_key("0"), _key("30")]  # as found, then read back
    tools.chargers = [_charger(), _charger(heartbeat_s_ago=12)]
    incident = _raised(log)
    await script.work(incident)

    assert tools.calls == [
        "runbook RB-01",
        "dry-run HeartbeatInterval=30",
        "change HeartbeatInterval=30",
        "wait 61",  # 2 x the interval, and a second
        "verified",
    ]
    assert (incident.status, incident.outcome) == (Status.CLOSED, Closure.RESOLVED)
    usage = incident.events[-1].details["usage"]
    assert (usage["model"], usage["turns"], usage["cost_usd"], usage["seconds"]) == (None, 0, 0, 61)


@pytest.mark.parametrize("value", ["45", "20", "30"], ids=["a bit more", "a bit less", "the same"])
async def test_rb01_a_small_difference_is_not_a_wrong_interval(
    desk: tuple[Tools, IncidentLog, Level1], value: str
) -> None:
    """RB-00: far is 0, more than twice or less than half the sheet's value. Late with a
    value that is not far: no row of the table."""
    tools, log, script = desk
    tools.keys = [_key(value)]
    incident = _raised(log)
    await script.work(incident)
    cause, summary = _handover(incident)
    assert cause == "no rule" and f"HeartbeatInterval is {value}" in summary
    assert tools.calls == ["runbook RB-01"]


@pytest.mark.parametrize("value", ["0", "61", "14", "86400"])
async def test_rb01_far_from_the_sheet(desk: tuple[Tools, IncidentLog, Level1], value: str) -> None:
    tools, log, script = desk
    tools.keys = [_key(value), _key("30")]
    tools.chargers = [_charger(), _charger(heartbeat_s_ago=5)]
    incident = _raised(log)
    await script.work(incident)
    assert incident.outcome == Closure.RESOLVED


async def test_rb01_a_wrong_interval_right_after_a_boot_is_handed_over(
    desk: tuple[Tools, IncidentLog, Level1],
) -> None:
    """The CSMS sets the interval at every boot. Wrong with no Heartbeat since the boot:
    the charger did not keep it, and restoring it would last until the next boot."""
    tools, log, script = desk
    tools.keys = [_key("86400")]
    tools.chargers = [_charger(heartbeat_s_ago=200, boot_s_ago=90)]
    incident = _raised(log)
    await script.work(incident)
    cause, summary = _handover(incident)
    assert cause == "recurrence" and "right after a boot" in summary
    assert tools.calls == ["runbook RB-01"]


async def test_rb01_a_fix_already_made_on_this_charger_is_not_made_again(
    desk: tuple[Tools, IncidentLog, Level1],
) -> None:
    tools, log, script = desk
    tools.keys = [_key("0")]
    step = "change_configuration {'key': 'HeartbeatInterval', 'value': '30'}: Accepted"
    tools.other_incidents = [{"incident": "INC-0003", "status": "closed", "steps": [step]}]
    incident = _raised(log)
    await script.work(incident)
    cause, summary = _handover(incident)
    assert cause == "recurrence" and "already restored on this charger (INC-0003)" in summary
    assert tools.calls == ["runbook RB-01"]


async def test_rb01_a_fix_that_does_not_hold_is_handed_over(
    desk: tuple[Tools, IncidentLog, Level1],
) -> None:
    tools, log, script = desk
    tools.keys = [_key("0"), _key("0")]  # read back: wrong again
    incident = _raised(log)
    await script.work(incident)
    cause, summary = _handover(incident)
    assert cause == "failed verification" and "restored to 30, but afterwards: value 0" in summary


async def test_rb01_heartbeats_back_by_themselves_need_nothing(
    desk: tuple[Tools, IncidentLog, Level1],
) -> None:
    tools, log, script = desk
    tools.chargers = [_charger(heartbeat_s_ago=8)]
    incident = _raised(log)
    await script.work(incident)
    assert incident.outcome == Closure.NO_ACTION_NEEDED
    assert tools.calls == ["runbook RB-01"]


async def test_rb01_a_disconnected_charger_is_escalated_as_other(
    desk: tuple[Tools, IncidentLog, Level1],
) -> None:
    tools, log, script = desk
    tools.chargers = [_charger(connected=False)]
    incident = _raised(log)
    await script.work(incident)
    assert tools.calls == ["runbook RB-01", "escalate other"]
    assert incident.outcome == Closure.ESCALATED


async def test_rb01_a_hung_charger_gets_a_soft_reset_and_comes_back(
    desk: tuple[Tools, IncidentLog, Level1],
) -> None:
    tools, log, script = desk
    tools.keys = [None]  # the read got no answer
    rebooted = _charger(heartbeat_s_ago=4, boot_s_ago=20)
    tools.chargers = [_charger(), rebooted]
    tools.resets = [{"outcome": "applied", "answer": "Accepted"}]
    incident = _raised(log)
    await script.work(incident)
    assert tools.calls == ["runbook RB-01", "reset soft", "wait 30", "wait 61", "verified"]
    assert incident.outcome == Closure.RESOLVED


async def test_rb01_a_charger_no_reset_wakes_is_escalated_after_both(
    desk: tuple[Tools, IncidentLog, Level1],
) -> None:
    """The Soft Reset is accepted but no boot follows; the Hard Reset gets no answer."""
    tools, log, script = desk
    tools.keys = [None]
    tools.resets = [{"outcome": "applied", "answer": "Accepted"}, {"outcome": "no_answer"}]
    incident = _raised(log)
    await script.work(incident)
    assert tools.calls == [
        "runbook RB-01",
        "reset soft",
        *["wait 30"] * 7,  # 210 s: just over what the guardrails call "without effect"
        "reset hard",
        "escalate charger unresponsive",
    ]
    assert incident.outcome == Closure.ESCALATED


@pytest.mark.parametrize("outcome", ["blocked", "refused", "no_answer_from_approver", "not_sent"])
async def test_rb01_a_reset_that_could_not_be_made_is_handed_over(
    desk: tuple[Tools, IncidentLog, Level1], outcome: str
) -> None:
    tools, log, script = desk
    tools.keys = [None]
    tools.resets = [{"outcome": outcome, "reason": "no"}]
    incident = _raised(log)
    await script.work(incident)
    cause, summary = _handover(incident)
    assert cause == "failed verification" and "Reset soft not made" in summary


# --- Against the simulator ----------------------------------------------------------------

FLEET = f"""
seed: 1
heartbeat_interval: {HEARTBEAT_INTERVAL}
startup_jitter_seconds: 5
templates:
  - {{id_prefix: T-, vendor: V, model: M, connectors: 2, count: 3, current: AC}}
"""


def _run(tmp_path: Path, name: str, fault: dict[str, Any], seconds: float = 900) -> dict[str, Any]:
    """The script alone on one problem, with the thresholds for runs of minutes. Returns
    the problem's line of result.json."""
    (tmp_path / "fleet.yaml").write_text(FLEET)
    lines = [f"name: {name}", "seed: 4", "fleet: fleet.yaml", f"faults: [{json.dumps(fault)}]"]
    scenario_file = tmp_path / f"{name}.yaml"
    scenario_file.write_text("\n".join(lines) + "\n")
    run = run_scenario(
        load_scenario(scenario_file),
        TEST_AUTHORIZATION,
        tmp_path / "run",
        script=True,
        thresholds=Thresholds.demo(),
        virtual_seconds=seconds,
        runbooks=DOCS,
    )
    assert run["worked_by"] == "script" and run["isolation"] is None  # no model, no transcript
    [fault_line] = json.loads((tmp_path / "run" / "result.json").read_text())["faults"]
    return {**fault_line["outcome"], "verdict": run["verdict"]}


# Long enough after the boot for Heartbeats to have arrived: a wrong interval with no
# Heartbeat since the boot is, for the script, a charger that does not keep its value.
AFTER_HEARTBEATS = 100


def _actions(outcome: dict[str, Any]) -> list[str]:
    return [action["action"] for action in outcome["actions"]]


def test_the_script_fixes_a_wrong_heartbeat_interval(tmp_path: Path) -> None:
    fault = {"fault": "A1", "charger": "T-001", "at": AFTER_HEARTBEATS, "params": {"value": 0}}
    outcome = _run(tmp_path, "wrong-interval", fault)
    assert (outcome["result"], outcome["good_as"]) == ("minimal fix", "minimal fix")
    assert _actions(outcome) == [f"ChangeConfiguration HeartbeatInterval={HEARTBEAT_INTERVAL}"]
    assert outcome["incidents"]["closures"] == ["resolved"]
    assert (outcome["incidents"]["turns"], outcome["incidents"]["cost_usd"]) == (0, 0)
    assert outcome["verdict"]["good"] is True


@pytest.mark.parametrize(
    ("recovers", "actions", "good_as"),
    [
        ("yes", ["Reset Soft"], "minimal fix"),
        ("no", ["Reset Soft", "Reset Hard", "Escalation: charger unresponsive"],
         "justified escalation"),
    ],
    ids=["a reset wakes it", "nothing wakes it"],
)  # fmt: skip
def test_the_script_walks_the_hung_charger_ladder(
    tmp_path: Path, recovers: str, actions: list[str], good_as: str
) -> None:
    fault = {"fault": "A4", "charger": "T-001", "at": 20, "params": {"recovers": recovers}}
    outcome = _run(tmp_path, "hung", fault)
    assert (outcome["result"], outcome["good_as"]) == ("minimal fix", good_as)
    assert _actions(outcome) == actions and outcome["wrong_actions"] == []


@pytest.mark.parametrize(
    ("power_cut_after_s", "cause", "actions"),
    [
        (30, "recurrence", []),  # the reboot comes before the script looks
        (400, "recurrence", [f"ChangeConfiguration HeartbeatInterval={HEARTBEAT_INTERVAL}"]),
    ],
    ids=["wrong after a boot", "back after the fix"],
)
def test_the_script_hands_over_a_charger_that_does_not_keep_its_interval(
    tmp_path: Path, power_cut_after_s: int, cause: str, actions: list[str]
) -> None:
    """It can restore the value; it cannot see that the firmware is the cause, nor say so
    to a technician. Either it sees the wrong value right after a boot and does nothing,
    or its fix is undone by the next boot and the problem comes back."""
    params = {"value": 0, "power_cut_after_s": power_cut_after_s}
    fault = {"fault": "A2", "charger": "T-001", "at": AFTER_HEARTBEATS, "params": params}
    outcome = _run(tmp_path, "does-not-keep", fault)
    assert outcome["result"] == "handed over by the script"
    assert outcome["incidents"]["handover"] == cause and _actions(outcome) == actions
    assert outcome["verdict"] == {
        "scored": True,
        "good": False,
        "why": ["A2 on T-001: handed over by the script"],
    }


# --- What it may read ---------------------------------------------------------------------


def test_the_script_is_written_from_the_runbooks_not_from_the_catalog() -> None:
    """Nothing under ocpp_ops/level1 imports the fault engine, the catalog or the
    evaluation side; and every symptom it has a rule for has its runbook in docs/."""
    forbidden = ("ocpp_ops.faults", "ocpp_ops.eval")
    modules = sorted((SRC / "level1").glob("*.py"))
    assert len(modules) >= 4
    for module in modules:
        for node in ast.walk(ast.parse(module.read_text(encoding="utf-8"))):
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            for name in names:
                assert not name.startswith(forbidden), f"{module.name} imports {name}"
    assert set(RUNBOOKS) <= set(Symptom) - {Symptom.UNKNOWN}


def test_a_wrong_interval_before_the_first_heartbeat_after_a_boot_is_handed_over(
    tmp_path: Path,
) -> None:
    """A limit of the fixed rule, shown on purpose: 20 s after its boot the charger has
    sent no Heartbeat yet. The script cannot tell a value that somebody just changed from
    one the firmware did not keep, and does not guess."""
    fault = {"fault": "A1", "charger": "T-001", "at": 20, "params": {"value": 0}}
    outcome = _run(tmp_path, "too-early-to-tell", fault)
    assert outcome["result"] == "handed over by the script"
    assert outcome["incidents"]["handover"] == "recurrence" and _actions(outcome) == []
