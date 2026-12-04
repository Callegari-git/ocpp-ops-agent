"""What a read tool returns: summaries of the CSMS's registry, its message log, the standard
sheet, the maintenance schedule, the incident log and the runbooks.

Every view is bounded (about 2,000 tokens at most), never a whole log, and says what it
cut: "143 messages, 20 shown". A reader who sees that can ask for more (another filter, an
earlier window) instead of reasoning on a silent truncation.

Pure functions: same inputs, same view. They read only what an operator sees; nothing of
the fault engine can reach them.
"""

import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from ocpp.v16.enums import ChargePointStatus as S

from ocpp_ops.agent.incidents import Event, Incident
from ocpp_ops.csms.commands import GetConfigurationResult
from ocpp_ops.csms.maintenance import MaintenanceWindow
from ocpp_ops.csms.registry import (
    ChargerState,
    MeterReading,
    Transaction,
    energy_register_wh,
    power_w,
)
from ocpp_ops.fleet.status_rows import ChargerRow, attention, connector_counts
from ocpp_ops.message_log import LogRecord

# About 2,000 tokens, counted as characters of the JSON text: 3 characters per token is on
# the safe side for JSON full of identifiers and numbers.
MAX_RESULT_CHARS = 6000
DEFAULT_MESSAGES = 20
MAX_MESSAGES = 50
# A payload longer than this is cut in a message line (a GetConfiguration answer, a vendor's
# DataTransfer): the line says how long it was.
MAX_PAYLOAD_CHARS = 300
MAX_TEXT_CHARS = 300  # free text quoted from the incident log

View = dict[str, Any]


def size(view: Any) -> int:
    """How big a view is, as the JSON text a tool returns."""
    return len(json.dumps(view, separators=(",", ":"), default=str))


def _fit(
    view: View,
    key: str,
    total: int,
    what: str,
    newest_last: bool = True,
    shown: str = "shown",
) -> View:
    """Say what is shown of the list `view[key]` ("143 messages, 20 shown", under the key
    `shown`), dropping items from the old end until the whole view fits."""
    items = list(view[key])
    while True:
        view[key] = items
        view[shown] = f"{total} {what}, {len(items)} shown"
        if size(view) <= MAX_RESULT_CHARS or not items:
            return view
        items = items[1:] if newest_last else items[:-1]


def _time(moment: datetime | None) -> str | None:
    return None if moment is None else moment.isoformat(timespec="seconds")


def _age(now: datetime, since: datetime | None) -> int | None:
    return None if since is None else round((now - since).total_seconds())


def _short(text: str, limit: int = MAX_TEXT_CHARS) -> str:
    return text if len(text) <= limit else f"{text[:limit]}… ({len(text)} characters)"


# --- The fleet ----------------------------------------------------------------------------


def fleet_view(
    rows: Sequence[ChargerRow], now: datetime, only_notable: bool = True, limit: int = 25
) -> View:
    """Counts for the whole fleet, and one line per charger: by default only those with
    something to look at (offline, not booted, late heartbeat, a connector Faulted or
    Unavailable, an error code)."""
    notes = {issue.charger_id: issue.describe() for issue in attention(list(rows), now)}
    lines = []
    for row in rows:
        note = "; ".join(filter(None, [notes.get(row.charger_id), _connector_notes(row)]))
        if only_notable and not note:
            continue
        lines.append({"charger": row.charger_id, "online": row.online, "note": note or None})
    counts = connector_counts(list(rows))
    view: View = {
        "chargers": len(rows),
        "online": sum(row.online for row in rows),
        "active_transactions": sum(row.active_sessions for row in rows),
        "connectors_by_status": {status.value: n for status, n in counts.items() if n},
        "list": lines[:limit],
    }
    what = "chargers with something notable" if only_notable else "chargers"
    return _fit(view, "list", len(lines), what, newest_last=False)


def _connector_notes(row: ChargerRow) -> str:
    """Unavailable connectors and warnings (an error code on a status other than Faulted):
    not in attention(), still worth a look. Only for a charger whose statuses are current."""
    if not row.online:
        return ""
    notes = []
    for connector_id, connector in row.connectors.items():
        code = connector.error_code.value if connector.error_code else "NoError"
        if connector.status == S.unavailable:
            notes.append(f"connector {connector_id} Unavailable")
        elif connector.status != S.faulted and code != "NoError" and connector.status:
            notes.append(f"connector {connector_id} {connector.status.value} ({code})")
    return "; ".join(notes)


def charger_view(state: ChargerState | None, heartbeat_interval: int, now: datetime) -> View:
    """One charger as the CSMS knows it now."""
    if state is None:
        return {"known": False, "note": "this charger has never connected"}
    anomalies = [
        {
            "at": _time(anomaly.at),
            "kind": anomaly.kind,
            "message": anomaly.action,
            "transaction": anomaly.transaction_id,
            "detail": anomaly.detail,
        }
        for anomaly in state.anomalies
    ]
    view: View = {
        "charger": state.id,
        "model": f"{state.vendor} {state.model}" if state.vendor else None,
        "connected": state.connected,
        "last_boot": _time(state.boot_time),
        "last_heartbeat": _time(state.last_heartbeat),
        "last_heartbeat_s_ago": _age(now, state.last_heartbeat),
        "expected_heartbeat_interval_s": heartbeat_interval,
        "connectors": [
            {
                "connector": connector_id,
                "status": connector.status.value if connector.status else None,
                "error_code": connector.error_code.value if connector.error_code else None,
                "info": connector.info,
                "in_this_status_for_s": _age(now, connector.status_since),
            }
            for connector_id, connector in sorted(state.connectors.items())
        ],
        "active_transactions": [_transaction(t) for t in state.active_transactions.values()],
        "anomalies": anomalies[-5:],
    }
    return _fit(view, "anomalies", len(anomalies), "anomalies recorded")


def _transaction(transaction: Transaction) -> View:
    reading = transaction.last_meter_value
    return {
        "transaction": transaction.id,
        "connector": transaction.connector_id,
        "id_tag": transaction.id_tag,
        "started_at": _time(transaction.started_at),
        "energy_wh": transaction.energy_wh,
        "last_sample": None if reading is None else _sample(reading),
    }


def _sample(reading: MeterReading) -> View:
    return {
        "at": _time(reading.timestamp),
        "energy_register_wh": energy_register_wh(reading),
        "power_w": power_w(reading),
    }


# --- Message history ----------------------------------------------------------------------


def message_view(
    records: Sequence[LogRecord],
    charger_id: str,
    connector_id: int | None = None,
    types: Sequence[str] | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = DEFAULT_MESSAGES,
) -> View:
    """The charger's message history from the CSMS log, most recent last. Filters: a
    connector, message types (an OCPP action such as "StatusNotification", or an event such
    as "DISCONNECTED"), a time window. Without filters: the last 20 messages."""
    matched = [
        record
        for record in _on_connector(records, charger_id, connector_id)
        if _is_type(record, types)
        and (since is None or record.timestamp >= since)
        and (until is None or record.timestamp <= until)
    ]
    limit = max(1, min(limit, MAX_MESSAGES))
    view: View = {"charger": charger_id, "messages": [_line(r) for r in matched[-limit:]]}
    return _fit(view, "messages", len(matched), "messages")


def _on_connector(
    records: Sequence[LogRecord], charger_id: str, connector_id: int | None
) -> list[LogRecord]:
    """The charger's records; with a connector, those about it: a CALL that names the
    connector or one of its transactions, and the answer to such a CALL. (StopTransaction
    only carries a transaction id: the connector comes from the StartTransaction answer.)"""
    own = [record for record in records if record.charger_id == charger_id]
    if connector_id is None:
        return own
    starts = {
        r.message_id: r.payload.get("connectorId")
        for r in own
        if (r.message_type, r.action) == ("CALL", "StartTransaction")
    }
    transactions = {
        r.payload.get("transactionId"): starts.get(r.message_id)
        for r in own
        if (r.message_type, r.action) == ("CALLRESULT", "StartTransaction")
    }
    calls = {
        r.message_id
        for r in own
        if r.message_type == "CALL"
        and isinstance(r.payload, dict)
        and (
            r.payload.get("connectorId") == connector_id
            or transactions.get(r.payload.get("transactionId"), -1) == connector_id
        )
    }
    return [r for r in own if r.message_id is not None and r.message_id in calls]


def _is_type(record: LogRecord, types: Sequence[str] | None) -> bool:
    if not types:
        return True
    wanted = {name.lower() for name in types}
    return (record.action or "").lower() in wanted or record.message_type.lower() in wanted


_DIRECTIONS = {"in": "from charger", "out": "to charger"}


def _line(record: LogRecord) -> View:
    line: View = {"at": _time(record.timestamp), "type": record.message_type}
    if record.direction is not None:
        line["direction"] = _DIRECTIONS[record.direction]
    if record.action is not None:
        line["action"] = record.action
    line["payload"] = _payload(record)
    return line


def _payload(record: LogRecord) -> Any:
    payload = record.payload
    if (record.message_type, record.action) == ("CALL", "MeterValues"):
        return _meter_values(payload)
    if (record.message_type, record.action) == ("CALLRESULT", "GetConfiguration"):
        # Dozens of keys: the configuration read is the place to see them.
        return {"keys": len(payload.get("configurationKey") or [])}
    text = json.dumps(payload, separators=(",", ":"), default=str)
    if len(text) <= MAX_PAYLOAD_CHARS:
        return payload
    return f"{text[:MAX_PAYLOAD_CHARS]}… ({len(text)} characters)"


def _meter_values(payload: Mapping[str, Any]) -> View:
    """MeterValues, one line per sample: {measurand: "value unit"} instead of the nested
    OCPP structure."""
    samples = []
    for meter_value in payload.get("meterValue") or []:
        values = {
            sampled.get("measurand", "Energy.Active.Import.Register"): " ".join(
                filter(None, [str(sampled.get("value")), sampled.get("unit")])
            )
            for sampled in meter_value.get("sampledValue") or []
        }
        samples.append({"at": meter_value.get("timestamp"), **values})
    return {
        "connectorId": payload.get("connectorId"),
        "transactionId": payload.get("transactionId"),
        "samples": samples,
    }


# --- Transactions -------------------------------------------------------------------------


def transaction_view(
    state: ChargerState | None,
    records: Sequence[LogRecord],
    connector_id: int | None = None,
    finished: int = 5,
    samples: int = 5,
) -> View:
    """Active transactions with their last meter samples (5 at most), and the last
    finished ones (5 at most)."""
    if state is None:
        return {"known": False, "note": "this charger has never connected"}
    finished, samples = max(0, min(finished, 5)), max(0, min(samples, 5))
    on = [t for t in state.active_transactions.values() if _on(t, connector_id)]
    done = [t for t in state.finished_transactions if _on(t, connector_id)]
    active = []
    for transaction in on:
        line = _transaction(transaction)
        del line["last_sample"]
        taken = _samples(records, state.id, transaction.id)
        line["last_samples"] = _last(taken, samples)
        active.append(line)
    view: View = {
        "charger": state.id,
        "active": active,
        "finished": [
            {
                "transaction": t.id,
                "connector": t.connector_id,
                "id_tag": t.id_tag,
                "started_at": _time(t.started_at),
                "stopped_at": _time(t.stopped_at),
                "stop_reason": t.stop_reason.value,
                "energy_wh": t.meter_stop - t.meter_start,
                "closed_by_the_csms": t.reconciled,
                "estimated": t.estimated,
            }
            for t in _last(done, finished)
        ],
    }
    view = _fit(view, "finished", len(done), "finished transactions")
    # Rarely more than one or two; a charger with dozens (duplicates) still has to fit.
    return _fit(view, "active", len(on), "active transactions", shown="active_shown")


def _last(items: Sequence[Any], count: int) -> list[Any]:
    """The last `count` items, or all of them if there are fewer. (`items[len - count:]`
    is not that: with 4 items and a count of 5 it starts at -1, and gives the last one.)"""
    return list(items[max(0, len(items) - count) :])


def _on(transaction: Transaction, connector_id: int | None) -> bool:
    return connector_id is None or transaction.connector_id == connector_id


def _samples(records: Sequence[LogRecord], charger_id: str, transaction_id: int) -> list[View]:
    return [
        sample
        for record in records
        if record.charger_id == charger_id
        and (record.message_type, record.action) == ("CALL", "MeterValues")
        and record.payload.get("transactionId") == transaction_id
        for sample in _meter_values(record.payload)["samples"]
    ]


# --- Configuration, standard sheet --------------------------------------------------------


def configuration_view(
    charger_id: str, result: GetConfigurationResult, sheet: Mapping[str, str]
) -> View:
    """What the charger just answered to GetConfiguration, next to its standard sheet."""
    keys = [
        {
            "key": entry.key,
            "value": entry.value,
            "read_only": entry.readonly,
            "standard_sheet": sheet.get(entry.key),
            "differs": entry.key in sheet and entry.value != sheet[entry.key],
        }
        for entry in sorted(result.configuration, key=lambda entry: entry.key)
    ]
    view: View = {"charger": charger_id, "unknown_keys": result.unknown_keys, "keys": keys}
    return _fit(view, "keys", len(keys), "keys", newest_last=False)


def sheet_view(model: str, sheet: Mapping[str, str]) -> View:
    """The standard configuration sheet of a charger model."""
    keys = [{"key": key, "value": value} for key, value in sorted(sheet.items())]
    return _fit({"model": model, "keys": keys}, "keys", len(keys), "keys", newest_last=False)


# --- Maintenance schedule -----------------------------------------------------------------


def maintenance_view(charger_id: str, windows: Sequence[MaintenanceWindow], now: datetime) -> View:
    """The charger's maintenance windows, and where each stands now."""
    lines = []
    for window in sorted(windows, key=lambda window: window.start):
        if now < window.start:
            where = {"state": "upcoming", "starts_in_s": _age(window.start, now)}
        elif window.covers(now):
            where = {"state": "running", "ends_in_s": _age(window.end, now)}
        else:
            where = {"state": "ended", "ended_s_ago": _age(now, window.end)}
        lines.append(
            {
                "connector": "whole charger"
                if window.connector_id is None
                else window.connector_id,
                "start": _time(window.start),
                "end": _time(window.end),
                "note": window.note,
                **where,
            }
        )
    view: View = {"charger": charger_id, "now": _time(now), "windows": lines}
    return _fit(view, "windows", len(lines), "maintenance windows")


# --- Incident history ---------------------------------------------------------------------


def incident_history_view(incidents: Sequence[Incident], limit: int = 5) -> View:
    """Earlier and current incidents: what was seen, tried, and concluded. Most recent last."""
    view: View = {"incidents": [_incident(incident) for incident in incidents[-limit:]]}
    return _fit(view, "incidents", len(incidents), "incidents")


def _incident(incident: Incident) -> View:
    opened = incident.events[0].details
    steps = [step for event in incident.events if (step := _step(event.event, event.details))]
    closures = [e.details for e in incident.events if e.event == Event.CLOSED]
    return {
        "incident": incident.id,
        "connector": incident.connector_id,
        "symptom": incident.symptom.value,
        "seen": opened["detail"],
        "opened_at": _time(incident.opened_at),
        "status": incident.status.value,
        "outcome": incident.outcome.value if incident.outcome else None,
        "closed_at": _time(incident.closed_at),
        "reopened": sum(event.event == Event.REOPENED for event in incident.events),
        "steps": steps[-12:],
        "summary": _short(closures[-1]["summary"]) if closures else None,
    }


def _step(event: Event, details: Mapping[str, Any]) -> str | None:
    """One line per thing chosen, done, blocked or concluded. Reads are left out."""
    if event == Event.RUNBOOK_CHOSEN:
        return f"runbook {details['runbook']}"
    if event == Event.ACTION_APPLIED:
        return f"{details['action']} {details['parameters']}: {details['answer']}"
    if event == Event.ACTION_BLOCKED:
        return f"{details['action']} blocked ({details['rule']})"
    if event == Event.ACTION_REFUSED:
        return f"{details['action']} refused by {details['approver']}"
    if event == Event.VERIFICATION:
        result = "passed" if details["passed"] else "failed"
        return f"verification {result}: {_short(str(details['checked']), 120)}"
    if event == Event.ESCALATED:
        return f"escalated ({details['family'] or details['cause']}): " + _short(
            str(details["diagnosis"]), 160
        )
    if event == Event.REOPENED:
        return f"reopened: {details['reason']}"
    if event == Event.SYMPTOM_SEEN:
        return f"seen again: {details['detail']}"
    return None


# --- Runbooks -----------------------------------------------------------------------------


def runbook_index(directory: Path) -> View:
    """The runbooks there are: name and title."""
    runbooks = [
        {"name": path.stem, "title": path.read_text(encoding="utf-8").splitlines()[0].lstrip("# ")}
        for path in sorted(directory.glob("RB-*.md"))
    ]
    return {"runbooks": runbooks}


def runbook_view(directory: Path, name: str) -> View:
    """One runbook, whole. `name` must be one of runbook_index(): never a path."""
    names = [entry["name"] for entry in runbook_index(directory)["runbooks"]]
    if name not in names:
        return {"error": f"no runbook named {name}", "runbooks": names}
    text = (directory / f"{name}.md").read_text(encoding="utf-8")
    return {"name": name, "text": text}
