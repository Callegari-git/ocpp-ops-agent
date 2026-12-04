"""The bounded read views: what each one shows, what it says it cut, and that none exceeds
the size limit on the worst inputs."""

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from ocpp.v16.enums import AuthorizationStatus, Reason
from ocpp.v16.enums import ChargePointErrorCode as E
from ocpp.v16.enums import ChargePointStatus as S

from ocpp_ops.agent.incidents import Closure, Event, IncidentLog, Symptom
from ocpp_ops.agent.views import (
    MAX_MESSAGES,
    MAX_RESULT_CHARS,
    charger_view,
    configuration_view,
    fleet_view,
    incident_history_view,
    maintenance_view,
    message_view,
    runbook_index,
    runbook_view,
    sheet_view,
    size,
    transaction_view,
)
from ocpp_ops.csms.commands import GetConfigurationResult
from ocpp_ops.csms.maintenance import MaintenanceWindow
from ocpp_ops.csms.registry import (
    ENERGY_REGISTER,
    POWER,
    ConfigurationKey,
    Registry,
)
from ocpp_ops.fleet.config import ChargerSpec
from ocpp_ops.fleet.reference import standard_sheet
from ocpp_ops.fleet.status_rows import rows_from_registry
from ocpp_ops.message_log import LogRecord
from ocpp_ops.virtual_time import FakeClock

RUNBOOKS = Path(__file__).parent.parent / "docs" / "runbooks"
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
SHEET = standard_sheet(2, 30, {"MeterValueSampleInterval": "10"})


def _spec(charger_id: str) -> ChargerSpec:
    return ChargerSpec(id=charger_id, vendor="V", model="M", connectors=2, max_power_w=11_000)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(NOW)


def _booted(registry: Registry, charger_id: str) -> None:
    registry.connect(charger_id)
    registry.record_boot(charger_id, "V", "M")
    for connector_id in range(3):
        registry.record_status(charger_id, connector_id, S.available, E.no_error)
    registry.record_heartbeat(charger_id)


def _record(
    seconds: float,
    action: str | None,
    payload: Any,
    kind: str = "CALL",
    direction: str | None = "in",
    message_id: str | None = None,
    charger_id: str = "CP_1",
) -> LogRecord:
    return LogRecord(
        timestamp=NOW + timedelta(seconds=seconds),
        charger_id=charger_id,
        direction=direction,  # type: ignore[arg-type]
        message_type=kind,  # type: ignore[arg-type]
        message_id=message_id or f"id-{seconds}-{kind}",
        action=action,
        payload=payload,
    )


def _status(seconds: float, connector_id: int, status: str) -> LogRecord:
    payload = {"connectorId": connector_id, "errorCode": "NoError", "status": status}
    return _record(seconds, "StatusNotification", payload)


def _meter(seconds: float, transaction_id: int, register: int, connector_id: int = 1) -> LogRecord:
    sampled = [
        {"value": str(register), "measurand": ENERGY_REGISTER, "unit": "Wh"},
        {"value": "11000", "measurand": POWER, "unit": "W"},
    ]
    stamp = (NOW + timedelta(seconds=seconds)).isoformat()
    payload = {
        "connectorId": connector_id,
        "transactionId": transaction_id,
        "meterValue": [{"timestamp": stamp, "sampledValue": sampled}],
    }
    return _record(seconds, "MeterValues", payload)


# --- Message history ----------------------------------------------------------------------


def test_message_history_shows_the_last_20_and_says_how_many_there_are() -> None:
    records = [_status(second, 1, "Available") for second in range(143)]
    view = message_view(records, "CP_1")

    assert view["shown"] == "143 messages, 20 shown"
    assert [line["at"] for line in view["messages"]] == [
        (NOW + timedelta(seconds=second)).isoformat(timespec="seconds")
        for second in range(123, 143)
    ]  # the most recent, oldest first
    assert view["messages"][-1] == {
        "at": "2026-12-01T12:02:22+00:00",
        "type": "CALL",
        "direction": "from charger",
        "action": "StatusNotification",
        "payload": {"connectorId": 1, "errorCode": "NoError", "status": "Available"},
    }


def test_message_history_filters() -> None:
    records = [
        _status(0, 1, "Preparing"),
        _status(1, 2, "Unavailable"),
        _record(2, "Heartbeat", {}),
        _record(3, None, {"reason": "network_drop"}, kind="DISCONNECTED", direction=None),
        _record(4, "Heartbeat", {}, charger_id="CP_2"),
        _status(5, 2, "Available"),
    ]

    def shown(**filters: Any) -> list[tuple[str, Any]]:
        view = message_view(records, "CP_1", **filters)
        return [
            (line.get("action") or line["type"], line["at"][-14:-6]) for line in view["messages"]
        ]

    assert len(shown()) == 5  # another charger's message is never there
    assert shown(connector_id=2) == [
        ("StatusNotification", "12:00:01"),
        ("StatusNotification", "12:00:05"),
    ]
    assert shown(types=["heartbeat", "DISCONNECTED"]) == [
        ("Heartbeat", "12:00:02"),
        ("DISCONNECTED", "12:00:03"),
    ]
    assert shown(since=NOW + timedelta(seconds=2), until=NOW + timedelta(seconds=3)) == [
        ("Heartbeat", "12:00:02"),
        ("DISCONNECTED", "12:00:03"),
    ]
    assert message_view(records, "CP_1", limit=2)["shown"] == "5 messages, 2 shown"
    assert message_view(records, "CP_1", limit=10_000)["shown"] == "5 messages, 5 shown"
    assert message_view(records, "CP_9")["shown"] == "0 messages, 0 shown"


def test_a_connector_s_history_includes_its_transactions_and_the_answers() -> None:
    """StopTransaction carries no connector: it is found through the StartTransaction answer."""
    start = {"connectorId": 2, "idTag": "TAG", "meterStart": 0}
    records = [
        _record(0, "StartTransaction", start, message_id="start"),
        _record(0, "StartTransaction", {"transactionId": 7}, "CALLRESULT", "out", "start"),
        _meter(10, 7, 30, connector_id=2),
        _record(20, "StopTransaction", {"transactionId": 7, "meterStop": 60}, message_id="stop"),
        _record(20, "StopTransaction", {}, "CALLRESULT", "out", "stop"),
        _record(21, "StopTransaction", {"transactionId": 8, "meterStop": 9}, message_id="other"),
    ]
    view = message_view(records, "CP_1", connector_id=2)
    assert [(line["type"], line["action"]) for line in view["messages"]] == [
        ("CALL", "StartTransaction"),
        ("CALLRESULT", "StartTransaction"),
        ("CALL", "MeterValues"),
        ("CALL", "StopTransaction"),
        ("CALLRESULT", "StopTransaction"),
    ]
    assert view["messages"][2]["payload"] == {
        "connectorId": 2,
        "transactionId": 7,
        "samples": [
            {
                "at": "2026-12-01T12:00:10+00:00",
                "Energy.Active.Import.Register": "30 Wh",
                "Power.Active.Import": "11000 W",
            }
        ],
    }


def test_long_payloads_are_cut_and_say_so() -> None:
    keys = [{"key": f"Key{i}", "readonly": False, "value": "x" * 20} for i in range(40)]
    records = [
        _record(0, "GetConfiguration", {"configurationKey": keys}, "CALLRESULT", "out"),
        _record(1, "DataTransfer", {"vendorId": "V", "data": "z" * 5000}),
    ]
    first, second = message_view(records, "CP_1")["messages"]
    assert first["payload"] == {"keys": 40}
    assert re.fullmatch(
        r'\{"vendorId":"V","data":"z{276}… \(50\d\d characters\)', second["payload"]
    )


# --- Charger, fleet, transactions ---------------------------------------------------------


def test_charger_view(clock: FakeClock) -> None:
    registry = Registry(clock)
    _booted(registry, "CP_1")
    registry.record_status("CP_1", 2, S.finishing, E.connector_lock_failure)
    transaction = registry.start_transaction(
        "CP_1", 1, "TAG-OK", AuthorizationStatus.accepted, 100, clock()
    )
    clock.advance(40)
    view = charger_view(registry.get("CP_1"), 30, clock())

    assert (view["model"], view["connected"], view["last_heartbeat_s_ago"]) == ("V M", True, 40)
    assert view["connectors"][2] == {
        "connector": 2,
        "status": "Finishing",
        "error_code": "ConnectorLockFailure",
        "info": None,
        "in_this_status_for_s": 40,
    }
    assert view["active_transactions"] == [
        {
            "transaction": transaction,
            "connector": 1,
            "id_tag": "TAG-OK",
            "started_at": "2026-12-01T12:00:00+00:00",
            "energy_wh": 0.0,
            "last_sample": None,
        }
    ]
    assert view["shown"] == "0 anomalies recorded, 0 shown"
    assert charger_view(None, 30, clock()) == {
        "known": False,
        "note": "this charger has never connected",
    }


def test_fleet_view_lists_what_is_notable(clock: FakeClock) -> None:
    registry = Registry(clock)
    specs = [_spec(f"CP_{n}") for n in range(1, 6)]
    for spec in specs[:4]:
        _booted(registry, spec.id)
    registry.record_status("CP_2", 1, S.faulted, E.ground_failure)
    registry.record_status("CP_3", 2, S.unavailable, E.no_error)
    registry.record_status("CP_4", 1, S.finishing, E.connector_lock_failure)
    view = fleet_view(rows_from_registry(specs, registry, 30), clock())

    assert (view["chargers"], view["online"]) == (5, 4)
    assert view["shown"] == "4 chargers with something notable, 4 shown"
    assert view["list"] == [
        {"charger": "CP_2", "online": True, "note": "connector 1 Faulted (GroundFailure)"},
        {"charger": "CP_3", "online": True, "note": "connector 2 Unavailable"},
        {"charger": "CP_4", "online": True, "note": "connector 1 Finishing (ConnectorLockFailure)"},
        {"charger": "CP_5", "online": False, "note": "offline (never connected)"},
    ]
    everyone = fleet_view(rows_from_registry(specs, registry, 30), clock(), only_notable=False)
    assert everyone["shown"] == "5 chargers, 5 shown"
    assert everyone["list"][0] == {"charger": "CP_1", "online": True, "note": None}


def test_transaction_view_with_the_last_samples(clock: FakeClock) -> None:
    registry = Registry(clock)
    _booted(registry, "CP_1")
    done = registry.start_transaction("CP_1", 2, "TAG-A", AuthorizationStatus.accepted, 0, clock())
    registry.stop_transaction("CP_1", done, 900, clock() + timedelta(minutes=5), Reason.local)
    running = registry.start_transaction(
        "CP_1", 1, "TAG-B", AuthorizationStatus.accepted, 0, clock()
    )
    records = [_meter(10 * n, running, 30 * n) for n in range(1, 9)] + [_meter(5, done, 1)]
    view = transaction_view(registry.get("CP_1"), records)

    [active] = view["active"]
    assert (active["transaction"], active["connector"]) == (running, 1)
    assert [sample["Energy.Active.Import.Register"] for sample in active["last_samples"]] == [
        "120 Wh",
        "150 Wh",
        "180 Wh",
        "210 Wh",
        "240 Wh",
    ]
    assert view["finished"] == [
        {
            "transaction": done,
            "connector": 2,
            "id_tag": "TAG-A",
            "started_at": "2026-12-01T12:00:00+00:00",
            "stopped_at": "2026-12-01T12:05:00+00:00",
            "stop_reason": "Local",
            "energy_wh": 900,
            "closed_by_the_csms": None,
            "estimated": False,
        }
    ]
    assert view["shown"] == "1 finished transactions, 1 shown"
    assert view["active_shown"] == "1 active transactions, 1 shown"
    assert transaction_view(registry.get("CP_1"), records, connector_id=1)["finished"] == []


@pytest.mark.parametrize("taken", [1, 2, 3, 4, 5, 6])
def test_transaction_view_shows_every_sample_when_there_are_fewer_than_five(
    clock: FakeClock, taken: int
) -> None:
    """With 4 samples it showed the last one only, with 3 the last two: a session's first
    minutes looked emptier than they were (a frozen register needs 3 samples to be seen)."""
    registry = Registry(clock)
    _booted(registry, "CP_1")
    running = registry.start_transaction(
        "CP_1", 1, "TAG-B", AuthorizationStatus.accepted, 0, clock()
    )
    records = [_meter(10 * n, running, 30 * n) for n in range(1, taken + 1)]
    [active] = transaction_view(registry.get("CP_1"), records)["active"]
    assert len(active["last_samples"]) == min(taken, 5)


@pytest.mark.parametrize("ended", [1, 3, 4, 7])
def test_transaction_view_shows_every_finished_transaction_up_to_five(
    clock: FakeClock, ended: int
) -> None:
    registry = Registry(clock)
    _booted(registry, "CP_1")
    for _ in range(ended):
        done = registry.start_transaction(
            "CP_1", 1, "TAG-A", AuthorizationStatus.accepted, 0, clock()
        )
        registry.stop_transaction("CP_1", done, 900, clock(), Reason.local)
    view = transaction_view(registry.get("CP_1"), [])
    assert len(view["finished"]) == min(ended, 5)
    assert view["shown"] == f"{ended} finished transactions, {min(ended, 5)} shown"


# --- Configuration, sheet, maintenance ----------------------------------------------------


def test_configuration_next_to_the_standard_sheet() -> None:
    result = GetConfigurationResult(
        configuration=[
            ConfigurationKey(key="HeartbeatInterval", readonly=False, value="86400"),
            ConfigurationKey(key="ConnectionTimeOut", readonly=False, value="60"),
            ConfigurationKey(key="VendorThing", readonly=True, value="1"),
        ],
        unknown_keys=["Nope"],
    )
    view = configuration_view("CP_1", result, SHEET)
    assert view["unknown_keys"] == ["Nope"]
    assert view["keys"] == [
        {
            "key": "ConnectionTimeOut",
            "value": "60",
            "read_only": False,
            "standard_sheet": "60",
            "differs": False,
        },
        {
            "key": "HeartbeatInterval",
            "value": "86400",
            "read_only": False,
            "standard_sheet": "30",
            "differs": True,
        },
        {
            "key": "VendorThing",
            "value": "1",
            "read_only": True,
            "standard_sheet": None,
            "differs": False,
        },
    ]
    sheet = sheet_view("V M", SHEET)
    assert {"key": "HeartbeatInterval", "value": "30"} in sheet["keys"]
    assert sheet["shown"] == f"{len(SHEET)} keys, {len(SHEET)} shown"


def test_maintenance_windows_and_where_they_stand() -> None:
    def window(connector_id: int | None, start_min: int, end_min: int) -> MaintenanceWindow:
        return MaintenanceWindow(
            charger_id="CP_1",
            connector_id=connector_id,
            start=NOW + timedelta(minutes=start_min),
            end=NOW + timedelta(minutes=end_min),
            note="maintenance visit",
        )

    windows = [window(None, 30, 90), window(2, -60, -12), window(1, -10, 35)]
    view = maintenance_view("CP_1", windows, NOW)
    assert [(w["connector"], w["state"]) for w in view["windows"]] == [
        (2, "ended"),
        (1, "running"),
        ("whole charger", "upcoming"),
    ]
    assert view["windows"][0]["ended_s_ago"] == 12 * 60
    assert view["windows"][1]["ends_in_s"] == 35 * 60
    assert view["windows"][2]["starts_in_s"] == 30 * 60
    assert view["shown"] == "3 maintenance windows, 3 shown"


# --- Incident history ---------------------------------------------------------------------


def test_incident_history_says_what_was_tried(tmp_path: Path, clock: FakeClock) -> None:
    agent = "agent:test"
    with IncidentLog(tmp_path / "incidents.jsonl", clock) as log:
        incident = log.open(
            ("CP_1", 1, Symptom.FAULTED), "connector 1 Faulted (ConnectorLockFailure)", {}, "any"
        )
        log.record(incident.id, Event.RUNBOOK_CHOSEN, agent, runbook="RB-02", reason="Faulted")
        log.record(
            incident.id, Event.EVIDENCE_READ, agent, tool="get_charger", arguments={}, shown=""
        )
        log.record(
            incident.id, Event.ACTION_BLOCKED, agent, action="reset", rule="some_rule", reason="why"
        )
        log.record(
            incident.id, Event.ACTION_APPLIED, agent, action="reset", parameters={"type": "Soft"},
            answer="Accepted",
        )  # fmt: skip
        log.record(
            incident.id,
            Event.VERIFICATION,
            agent,
            checked="Available",
            passed=True,
            waited_s=60,
            symptom_present=False,
        )
        log.close(incident.id, agent, Closure.RESOLVED, "Available again after a Soft Reset")
        log.reopen(incident.id, "connector 1 Faulted (ConnectorLockFailure)")
        [entry] = incident_history_view(log.for_charger("CP_1"))["incidents"]

    assert entry["incident"] == "INC-0001" and entry["symptom"] == "connector faulted"
    assert (entry["status"], entry["outcome"], entry["reopened"]) == ("open", "resolved", 1)
    assert entry["steps"] == [
        "runbook RB-02",
        "reset blocked (some_rule)",
        "reset {'type': 'Soft'}: Accepted",
        "verification passed: Available",
        "reopened: connector 1 Faulted (ConnectorLockFailure)",
    ]
    assert entry["summary"] == "Available again after a Soft Reset"


# --- Runbooks -----------------------------------------------------------------------------


def test_runbooks_are_read_by_name_never_by_path() -> None:
    index = runbook_index(RUNBOOKS)["runbooks"]
    assert [entry["name"][:5] for entry in index] == [f"RB-0{n}" for n in range(8)]
    assert index[3] == {
        "name": "RB-03-connector-stuck",
        "title": "RB-03 Connector stuck in Preparing or Finishing",
    }
    view = runbook_view(RUNBOOKS, "RB-03-connector-stuck")
    assert view["text"].startswith("# RB-03 Connector stuck")
    for name in ("../faults/catalog", "README", "/etc/passwd", "RB-03-connector-stuck.md"):
        refused = runbook_view(RUNBOOKS, name)
        assert refused["error"] == f"no runbook named {name}" and "text" not in refused


def test_every_runbook_fits_whole() -> None:
    for entry in runbook_index(RUNBOOKS)["runbooks"]:
        assert size(runbook_view(RUNBOOKS, entry["name"])) <= MAX_RESULT_CHARS, entry["name"]


# --- Bounds: the worst inputs -------------------------------------------------------------


def test_no_view_exceeds_the_limit_on_the_worst_inputs(tmp_path: Path, clock: FakeClock) -> None:
    registry = Registry(clock)
    specs = [_spec(f"VERY-LONG-CHARGER-NAME-{n:04d}") for n in range(200)]
    for spec in specs:
        _booted(registry, spec.id)
        for connector_id in (1, 2):
            registry.record_status(spec.id, connector_id, S.faulted, E.other_error, "x" * 50)
    busy = specs[0].id
    for n in range(40):
        transaction = registry.start_transaction(
            busy, 1, f"TAG-{n:016d}", AuthorizationStatus.accepted, 0, clock()
        )
        if n % 2:
            registry.stop_transaction(busy, transaction, 10, clock(), Reason.local)
        registry.stop_transaction(busy, 9000 + n, 10, clock(), Reason.local)  # an anomaly
    records = [_meter(n, 1, n, connector_id=1) for n in range(5000)]
    records += [_record(n, "DataTransfer", {"data": "z" * 4000}) for n in range(5000)]
    records = [r.model_copy(update={"charger_id": busy}) for r in records]
    result = GetConfigurationResult(
        configuration=[
            ConfigurationKey(
                key=f"VendorSpecificConfigurationKey{n:03d}", readonly=False, value="v" * 60
            )
            for n in range(300)
        ],
        unknown_keys=[],
    )
    windows = [
        MaintenanceWindow(charger_id=busy, connector_id=1, start=NOW + timedelta(hours=n),
                          end=NOW + timedelta(hours=n, minutes=30), note="maintenance visit " * 5)
        for n in range(200)
    ]  # fmt: skip
    with IncidentLog(tmp_path / "incidents.jsonl", clock) as log:
        for _ in range(60):
            incident = log.open((busy, 1, Symptom.FAULTED), "d" * 400, {}, "t")
            for _ in range(30):
                log.record(
                    incident.id,
                    Event.ACTION_BLOCKED,
                    "a",
                    action="reset",
                    rule="r" * 40,
                    reason="x",
                )
            log.close(incident.id, "a", Closure.RESOLVED, "s" * 2000)
        incidents = log.for_charger(busy)

    rows = rows_from_registry(specs, registry, 30)
    state = registry.get(busy)
    views = {
        "fleet": fleet_view(rows, clock()),
        "fleet, everyone": fleet_view(rows, clock(), only_notable=False, limit=10_000),
        "charger": charger_view(state, 30, clock()),
        "messages": message_view(records, busy, limit=MAX_MESSAGES),
        "transactions": transaction_view(state, records, finished=1000, samples=1000),
        "configuration": configuration_view(busy, result, SHEET),
        "sheet": sheet_view("V M", {f"Key{n:04d}": "v" * 40 for n in range(400)}),
        "maintenance": maintenance_view(busy, windows, clock()),
        "incidents": incident_history_view(incidents, limit=1000),
    }
    for name, view in views.items():
        assert size(view) <= MAX_RESULT_CHARS, f"{name}: {size(view)} characters"
        assert " shown" in view["shown"], name
    # And each still says how much there was.
    assert views["fleet"]["shown"].startswith("200 chargers with something notable, ")
    assert views["messages"]["shown"].startswith("10000 messages, ")
    assert views["configuration"]["shown"].startswith("300 keys, ")
    assert views["incidents"]["shown"].startswith("60 incidents, ")
