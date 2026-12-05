"""RB-06, meter values missing or wrong, with fixed triggers
(docs/runbooks/RB-06-meter-values.md).

Configuration first, as it is evidence at any time:
- MeterValueSampleInterval far from the standard sheet (0: sampling is off): restore it,
  wait 2 x the interval, check that samples arrive;
- MeterValuesSampledData without something the sheet lists (the energy register): restore
  it, wait, check that the next samples carry the energy register.
Then the samples of the session:
- every session's last sample is recent and carries the energy register, and the meter
  is not frozen: values are back (the same cause was fixed under another incident, or a
  session that had none has ended). Nothing to do;
- SuspendedEV with the power at 0: the vehicle paused or is full. Nothing to do;
- Charging, power above 0, the energy register unchanged over 3 samples: the meter is
  frozen. Escalate *meter failure*, then ask for the approval to take the connector out of
  service, so that no other session runs uncounted. No Reset, no remote stop.

Handed over: the configuration is as on the sheet and the samples fit no row.
"""

from collections.abc import Callable
from datetime import datetime

from ocpp_ops.agent.incidents import Closure, EscalationCause
from ocpp_ops.agent.views import View
from ocpp_ops.level1.script import Case, far_from_sheet

INTERVAL, SAMPLED = "MeterValueSampleInterval", "MeterValuesSampledData"
REGISTER, POWER = "Energy.Active.Import.Register", "Power.Active.Import"
WAIT_INTERVALS = 2  # RB-00: wait 2 x the relevant interval before judging
FROZEN_SAMPLES = 3  # RB-00: unchanged over 3 consecutive samples while power is above 0


async def meter_values(case: Case) -> None:
    await case.choose("RB-06", "a session with no meter values, or with values that are wrong")
    interval, sampled = await case.key(INTERVAL), await case.key(SAMPLED)
    if interval is None or sampled is None:
        case.stop(EscalationCause.NO_RULE, "the charger did not answer a read of its configuration")
    every = int(interval["standard_sheet"])  # how often a sample is due, once all is well
    if far_from_sheet(interval["value"], interval["standard_sheet"]):
        await _restore(case, interval, every, "samples arrive", lambda sample: True)
    elif _missing(sampled):
        await _restore(case, sampled, every, "samples carry the energy register", _has_register)
    else:
        await _samples(case, every)


# --- Configuration ---------------------------------------------------------------------------


def _missing(sampled: View) -> list[str]:
    """What the sheet's MeterValuesSampledData lists and the charger's does not."""
    held = set(sampled["value"].split(","))
    return [item for item in sampled["standard_sheet"].split(",") if item not in held]


def _has_register(sample: View) -> bool:
    return REGISTER in sample


async def _restore(
    case: Case, held: View, every: int, expect: str, good: Callable[[View], bool]
) -> None:
    """Restore the key, wait 2 sample intervals, then every session on the connector must
    have a last sample that is `good`."""
    key, sheet = held["key"], held["standard_sheet"]
    await case.not_done_before("change_configuration", f"restoring {key}", about=f"'{key}'")
    await case.restore(key, sheet)
    await case.wait(WAIT_INTERVALS * every + 1, f"{WAIT_INTERVALS} x {INTERVAL}")
    now = await case.key(key)
    if now is None or now["differs"]:
        case.stop(EscalationCause.FAILED_VERIFICATION, f"{key} restored, but reads {now}")
    sessions = await case.transactions()
    last = [one["last_samples"][-1] for one in sessions if one["last_samples"]]
    if len(last) < len(sessions) or not all(good(sample) for sample in last):
        case.stop(
            EscalationCause.FAILED_VERIFICATION,
            f"{key} restored to {sheet}, but not every session's last sample shows that {expect}",
        )
    checked = f"{key} reads {sheet}" + (
        f"; {len(sessions)} session(s) on the connector: {expect}"
        if sessions
        else "; no session on the connector now: the configuration is all that can be checked"
    )
    await case.verified(checked, f"{key} was {held['value']}; restored to the sheet's {sheet}")


# --- The samples of the session ------------------------------------------------------------


async def _samples(case: Case, every: int, waited: bool = False) -> None:
    connector = await case.connector()
    sessions = await case.transactions()
    samples = sessions[-1]["last_samples"] if sessions else []
    if all(_sampled_lately(case, one, every) for one in sessions) and not _frozen(samples):
        await case.close(
            Closure.NO_ACTION_NEEDED,
            f"{len(sessions)} session(s) on the connector, each with a recent sample that "
            "carries the energy register: meter values are back",
        )
    elif connector["status"] == "SuspendedEV" and samples and _number(samples[-1], POWER) == 0:
        await case.close(
            Closure.NO_ACTION_NEEDED, "SuspendedEV with the power at 0: the vehicle paused"
        )
    elif connector["status"] == "Charging" and _frozen(samples):
        await _frozen_meter(case, sessions[-1], samples)
    elif not waited:
        # RB-00: a value just restored only shows after 2 x its interval (it may have
        # been restored a moment ago, under another connector's incident). Look once more.
        await case.wait(WAIT_INTERVALS * every + 1, f"{WAIT_INTERVALS} x {INTERVAL}")
        await _samples(case, every, waited=True)
    else:
        case.stop(
            EscalationCause.NO_RULE,
            f"the configuration is as on the standard sheet; connector {connector['status']}, "
            f"{len(samples)} recent sample(s): no row of the table",
        )


def _sampled_lately(case: Case, session: View, every: int) -> bool:
    """Its last sample is less than 2 intervals old and carries the energy register."""
    if not session["last_samples"]:
        return False
    last = session["last_samples"][-1]
    age = (case.now() - datetime.fromisoformat(last["at"])).total_seconds()
    return age <= WAIT_INTERVALS * every and _has_register(last)


def _number(sample: View, measurand: str) -> float | None:
    """A sample's value ("11000 W"), or None if the sample does not carry it."""
    text = sample.get(measurand)
    return None if text is None else float(str(text).split()[0])


def _frozen(samples: list[View]) -> bool:
    last = samples[-FROZEN_SAMPLES:]
    registers = {_number(sample, REGISTER) for sample in last}
    powers = [_number(sample, POWER) for sample in last]
    return (
        len(last) == FROZEN_SAMPLES
        and len(registers) == 1
        and None not in registers
        and all(power is not None and power > 0 for power in powers)
    )


async def _frozen_meter(case: Case, session: View, samples: list[View]) -> None:
    where = f"connector {case.incident.connector_id} of {case.charger_id}"
    await case.escalate(
        "meter failure",
        f"{where}: the energy register is frozen at {samples[-1][REGISTER]} since "
        f"{samples[-FROZEN_SAMPLES]['at']} while the power reads {samples[-1][POWER]} "
        f"(transaction {session['transaction']}). The energy of this session is not counted. "
        "The driver is left to finish: no Reset, no remote stop.",
        close=False,
    )
    # The driver finishes (the charger answers Scheduled during a session); then nobody
    # else charges there uncounted until a technician has come.
    answer = await case.set_availability(
        False, "frozen meter: no other session should run uncounted on this connector"
    )
    if answer not in ("Accepted", "Scheduled"):
        case.stop(EscalationCause.FAILED_VERIFICATION, f"ChangeAvailability answered {answer}")
    await case.close(
        Closure.ESCALATED, f"meter frozen on {where}; out of service ({answer}) for a technician"
    )
