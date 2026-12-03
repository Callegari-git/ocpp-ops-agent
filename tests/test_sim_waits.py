"""The rule for waits that count sleeps under virtual time, and the guard that keeps it.

Answer timeouts run on the injected clock (timed_calls.py), so "N sleeps pending" can be
true while an answer is still on its way: the answer timer stands in for the task that
made the call. sim.asleep() is the one place that compares the count, and it also checks
that no CALL is in flight unless the caller says an answer timer is expected.
"""

import re
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from ocpp_ops.charger.charger import VirtualCharger
from ocpp_ops.csms.central_system import CentralSystem
from ocpp_ops.virtual_time import ManualTime
from sim import asleep

TESTS = Path(__file__).parent
# The count compared directly, either way round: `sleeper_count == n`, `n != ...sleeper_count`.
BARE_COUNT = re.compile(r"sleeper_count\s*[=!]=|[=!]=\s*[\w.]*sleeper_count")
# sim.py holds the helper; this file holds the pattern; test_manual_time.py tests the
# counter itself, with no charger and no CALL that could be in flight.
ALLOWED = {"sim.py", Path(__file__).name, "test_manual_time.py"}


class _Charger:
    """Just what asleep() reads from a charger."""

    def __init__(self, pending_call: str | None) -> None:
        self.pending_call = pending_call


def _charger(pending_call: str | None = None) -> VirtualCharger:
    return cast(VirtualCharger, _Charger(pending_call))


class _Sleepers(ManualTime):
    """A ManualTime that reports a fixed number of pending sleeps."""

    def __init__(self, count: int) -> None:
        super().__init__()
        self._count = count

    @property
    def sleeper_count(self) -> int:
        return self._count


def test_asleep_needs_the_count_and_no_call_in_flight() -> None:
    time = _Sleepers(2)
    assert asleep(time, 2, _charger(), _charger())
    assert not asleep(time, 1, _charger())  # another count
    # The count matches, but one charger waits for an answer: one of the two sleeps is
    # its answer timer, not the task that made the call.
    assert not asleep(time, 2, _charger(), _charger(pending_call="id-1"))


def test_asleep_counts_an_answer_timer_only_when_told_to() -> None:
    time = _Sleepers(1)
    assert asleep(time, 1, _charger(pending_call="id-1"), answer_timer_expected=True)
    assert asleep(time, 1, answer_timer_expected=True)  # e.g. a CSMS command's own timer
    assert not asleep(time, 2, answer_timer_expected=True)  # the count still has to match


def test_asleep_with_a_csms_sees_its_commands_in_flight() -> None:
    """A command the CSMS has sent and not got an answer to has its answer timer asleep
    too: with the CSMS given, that is not "at rest" (the agent's tools send commands)."""
    time = _Sleepers(1)
    busy = cast(CentralSystem, SimpleNamespace(commands_in_flight=1))
    idle = cast(CentralSystem, SimpleNamespace(commands_in_flight=0))
    assert not asleep(time, 1, _charger(), central_system=busy)
    assert asleep(time, 1, _charger(), central_system=idle)
    assert asleep(time, 1, central_system=idle)  # a CSMS alone is somebody to check
    assert asleep(time, 1, central_system=busy, answer_timer_expected=True)


def test_asleep_refuses_to_check_nobody() -> None:
    """Without chargers there is nothing to check: that must be said, not happen silently."""
    with pytest.raises(AssertionError, match="name the chargers"):
        asleep(_Sleepers(0), 0)


def test_no_test_compares_the_sleeper_count_by_itself() -> None:
    """Every fixed-count wait goes through sim.asleep(). A new `time.sleeper_count == n`
    would bring back the bug it prevents (see the module docstring)."""
    offenders = [
        f"{path.name}:{number}: {line.strip()}"
        for path in sorted(TESTS.glob("*.py"))
        if path.name not in ALLOWED
        for number, line in enumerate(path.read_text().splitlines(), start=1)
        if BARE_COUNT.search(line)
    ]
    assert offenders == [], "use sim.asleep(time, count, *chargers) instead:\n" + "\n".join(
        offenders
    )


@pytest.mark.parametrize(
    "line",
    [
        "await wait_until(lambda: time.sleeper_count == 1)",
        "assert time.sleeper_count==0",
        "return delivered and time.sleeper_count != expected",
        "ok = len(members) == time.sleeper_count",
    ],
)
def test_the_guard_pattern_catches_a_bare_comparison(line: str) -> None:
    assert BARE_COUNT.search(line)


@pytest.mark.parametrize(
    "line",
    [
        "await wait_until(lambda: asleep(time, 1, charger))",
        "sleepers = time.sleeper_count",
        "await wait_until(lambda: time.sleeper_count > 0)",  # "something sleeps": no fixed count
        'f"sleepers {time.sleeper_count}, expected {expected}"',
    ],
)
def test_the_guard_pattern_leaves_other_uses_alone(line: str) -> None:
    assert not BARE_COUNT.search(line)
