"""RB-05, transaction anomaly, with fixed triggers
(docs/runbooks/RB-05-transaction-anomaly.md). Never a Reset here: it does not repair the
CSMS's records, and it interrupts real sessions.

- two active transactions on the connector, the same idTag, started close together, a
  "start on a busy connector" anomaly, and no meter sample for the older one since the
  newer started: the charger sent the same start twice. Close the older in the CSMS;
- one active transaction on a connector that is no longer in a session, no meter sample
  since, and the charger reconnected meanwhile: its StopTransaction never arrived. Once
  the charger has had the time to give up (it retries a few times), close it in the CSMS,
  with its last known reading.

The stop arrived meanwhile: nothing to do. Handed over: the charger is offline, or the
transactions fit neither row.
"""

from datetime import datetime

from ocpp_ops.agent.incidents import Closure, EscalationCause
from ocpp_ops.agent.views import View
from ocpp_ops.level1.script import IN_SESSION, LOOK_AGAIN_S, Case

SAME_START_WITHIN_S = 300  # a repeated start follows the first one closely
# How long a charger goes on trying to deliver a StopTransaction, with the standard
# settings: 3 attempts, 60 s then 120 s apart, each given 30 s to be answered.
GIVEN_UP_AFTER_S = 300


async def transaction_anomaly(case: Case) -> None:
    await case.choose("RB-05", "an active transaction that does not match its connector")
    charger = await case.charger()
    if not charger["connected"]:
        case.stop(EscalationCause.NO_RULE, "the charger is offline: its stop may still arrive")
    active = await case.transactions()
    if not active:
        await case.close(Closure.NO_ACTION_NEEDED, "no active transaction left on the connector")
    elif len(active) == 2:
        await _repeated_start(case, charger, active[0], active[1])
    elif len(active) == 1:
        await _stop_never_received(case, active[0])
    else:
        case.stop(EscalationCause.NO_RULE, f"{len(active)} active transactions on one connector")


async def _repeated_start(case: Case, charger: View, older: View, newer: View) -> None:
    apart = _seconds(older["started_at"], newer["started_at"])
    flagged = any(a["kind"] == "start_on_busy_connector" for a in charger["anomalies"])
    silent = all(_at(sample["at"]) <= _at(newer["started_at"]) for sample in older["last_samples"])
    same_tag = older["id_tag"] == newer["id_tag"]
    if not (same_tag and flagged and silent and apart <= SAME_START_WITHIN_S):
        case.stop(
            EscalationCause.NO_RULE,
            f"two active transactions ({older['transaction']}, {newer['transaction']}) "
            f"that are not plainly one start sent twice: same idTag {same_tag}, {apart:.0f} s "
            f"apart, anomaly recorded {flagged}, older one silent since {silent}",
        )
    await _close(
        case,
        older["transaction"],
        f"transaction {older['transaction']} is an orphan: the same start ({older['id_tag']}) "
        f"came again {apart:.0f} s later as {newer['transaction']}, and only that one gets "
        "meter values",
    )


async def _stop_never_received(case: Case, transaction: View) -> None:
    number = transaction["transaction"]
    connector = await case.connector()
    if connector["status"] in IN_SESSION:
        case.stop(EscalationCause.NO_RULE, f"transaction {number}: its connector is in a session")
    # The stop may still be on its way: the charger retries. Wait until it has given up.
    for _ in range(GIVEN_UP_AFTER_S // LOOK_AGAIN_S):
        connector = await case.connector()
        if connector["in_this_status_for_s"] >= GIVEN_UP_AFTER_S:
            break
        await case.wait(LOOK_AGAIN_S, "the charger may still deliver its StopTransaction")
    if not any(one["transaction"] == number for one in await case.transactions()):
        await case.close(Closure.NO_ACTION_NEEDED, f"the stop of transaction {number} arrived")
        return
    out_for = connector["in_this_status_for_s"]
    reconnects = await case.events("CONNECTED", last_minutes=out_for / 60 + 1)
    last = transaction["last_samples"][-1]["at"] if transaction["last_samples"] else None
    if not reconnects or connector["status"] in IN_SESSION:
        case.stop(
            EscalationCause.NO_RULE,
            f"transaction {number} active, connector {connector['status']} for {out_for} s, "
            f"{len(reconnects)} reconnect(s) since: not plainly a stop that never arrived",
        )
    await _close(
        case,
        number,
        f"transaction {number}: its connector has been {connector['status']} for {out_for} s, "
        f"no meter sample since {last}, and the charger reconnected {len(reconnects)} time(s) "
        "meanwhile: its StopTransaction never arrived",
    )


async def _close(case: Case, transaction_id: int, reason: str) -> None:
    await case.not_done_before("close_transaction", "closing a transaction in the CSMS")
    await case.close_transaction(transaction_id, reason)
    left = [one["transaction"] for one in await case.transactions()]
    if transaction_id in left:
        case.stop(EscalationCause.FAILED_VERIFICATION, f"transaction {transaction_id} still active")
    await case.verified(
        f"transaction {transaction_id} is closed in the CSMS; still active here: {left or 'none'}",
        reason,
    )


def _at(text: str) -> datetime:
    return datetime.fromisoformat(text)


def _seconds(start: str, end: str) -> float:
    return (_at(end) - _at(start)).total_seconds()
