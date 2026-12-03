"""The compact live grid: layout, colors, attention list, and the refresh loop."""

import asyncio
import io
import itertools
import os
import re
from contextlib import suppress

import pytest
from ocpp.v16.enums import ChargePointErrorCode as E
from ocpp.v16.enums import ChargePointStatus as S

from fakes import wait_until
from ocpp_ops.fleet.status_grid import (
    BLUE,
    GRAY,
    GREEN,
    RED,
    YELLOW,
    cells_per_line,
    duration_text,
    grid,
    render,
    show_status,
    summary,
    summary_lines,
)
from ocpp_ops.fleet.status_rows import ChargerRow
from ocpp_ops.virtual_time import ManualTime
from status_helpers import NOW, row

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def _plain(text: str) -> str:
    return ANSI.sub("", text)


def _paint(text: str, code: str) -> str:
    return f"\x1b[{code}m{text}\x1b[0m"


def _fleet(count: int, connectors: int = 2) -> list[ChargerRow]:
    statuses = (S.available,) * (connectors + 1)
    return [row(f"VTX-AC-{n:03d}", statuses) for n in range(1, count + 1)]


# --- Layout --------------------------------------------------------------------------------


@pytest.mark.parametrize(("width", "expected"), [(100, 6), (46, 3), (30, 2), (29, 1), (10, 1)])
def test_cells_per_line(width: int, expected: int) -> None:
    # "VTX-AC-001 ●●●" is 14 columns wide, plus a 2-column gap between cells.
    assert cells_per_line(width, cell_width=14) == expected


def test_grid_wraps_to_the_width_and_cells_line_up() -> None:
    rows = _fleet(7, connectors=3)
    lines = grid(rows, width=46, color=False)
    assert lines == [
        "VTX-AC-001 AAA  VTX-AC-002 AAA  VTX-AC-003 AAA",
        "VTX-AC-004 AAA  VTX-AC-005 AAA  VTX-AC-006 AAA",
        "VTX-AC-007 AAA",
    ]
    # With colors, the visible text is the same width: codes take no room on screen.
    colored = grid(rows, width=46, color=True)
    assert [len(_plain(line)) for line in colored] == [len(line) for line in lines]


def test_cells_are_padded_to_the_longest_id_and_most_connectors() -> None:
    rows = [row("A", (S.available, S.available)), row("LONG-ID", (S.available,) * 4)]
    assert grid(rows, width=100, color=False) == ["A       A    LONG-ID AAA"]


def test_letters_for_each_status_without_colors() -> None:
    statuses = (S.available, S.available, S.charging, S.finishing, S.unavailable, S.faulted, None)
    assert grid([row("CP", statuses)], 100, color=False) == ["CP ABBUF-"]


def test_render_fits_100_by_30_with_50_chargers() -> None:
    lines = render(_fleet(50, connectors=3), NOW, width=100, color=True).splitlines()
    assert len(lines) <= 30
    assert max(len(_plain(line)) for line in lines) <= 100


# --- Colors --------------------------------------------------------------------------------


def test_connector_dot_colors() -> None:
    statuses = (S.available, S.available, S.preparing, S.suspended_ev, S.unavailable, S.faulted)
    [line] = grid([row("CP", statuses)], 100, color=True)
    assert line == "CP " + "".join(_paint("●", code) for code in (GREEN, BLUE, BLUE, YELLOW, RED))


def test_offline_or_not_booted_charger_is_all_gray() -> None:
    for offline in (row("CP", connected=False), row("CP", booted=False)):
        [line] = grid([offline], 100, color=True)
        assert line == _paint("CP", GRAY) + " " + _paint("●", GRAY) * 2


def test_connector_0_drives_the_id_color() -> None:
    faulted = row("CP", (S.faulted, S.available), errors={0: E.ground_failure})
    unavailable = row("CP", (S.unavailable, S.available))
    available = row("CP", (S.available, S.available))
    assert grid([faulted], 100, color=True)[0].startswith(_paint("CP", RED))
    assert grid([unavailable], 100, color=True)[0].startswith(_paint("CP", YELLOW))
    # Available: default color, no code before the id.
    assert grid([available], 100, color=True)[0].startswith("CP ")


def test_no_escape_codes_at_all_without_colors() -> None:
    rows = [row("A"), row("B", connected=False), row("C", (S.faulted, S.faulted))]
    assert "\x1b" not in render(rows, NOW, width=100, color=False)


# --- Summary and attention -----------------------------------------------------------------


def test_summary_line() -> None:
    rows = [
        row("A", (S.available, S.available, S.charging), sessions=1, power_w=7_400),
        row("B", (S.available, S.faulted), errors={1: E.ground_failure}),
        # Offline: its last known sessions may be stale, so they are not counted.
        row("C", connected=False, sessions=2, power_w=22_000),
        row("D", booted=False),
    ]
    # On screen: two lines, each short enough for 100 columns.
    assert summary_lines(rows, NOW, width=100) == [
        "12:00:00 UTC · 3/4 connected, 2 booted · 1 session, 7.4 kW",
        "Connectors: 1 Available · 1 Charging · 1 Faulted",
    ]
    # In a pipe: the same as one line, one per refresh.
    assert summary(rows, NOW) == (
        "12:00:00 UTC · 3/4 connected, 2 booted · 1 session, 7.4 kW"
        " · Connectors: 1 Available · 1 Charging · 1 Faulted"
    )
    two = [row("A", sessions=1, power_w=11_000), row("B", sessions=1, power_w=150_000)]
    assert summary_lines(two, NOW, 100)[0].endswith(" · 2 sessions, 161.0 kW")
    assert summary_lines([row(connected=False)], NOW, 100)[1] == "Connectors: none online"


def test_connector_counts_wrap_at_a_separator() -> None:
    """Every status at once (Suspended* included, which the simulator never produces yet)
    on a narrow terminal: new lines start under the first count, never mid-count."""
    every = (S.available, S.available, S.preparing, S.charging, S.suspended_ev,
             S.suspended_evse, S.finishing, S.unavailable, S.faulted)  # fmt: skip
    rows = [row("CP", every, errors={8: E.ground_failure})]
    assert summary_lines(rows, NOW, width=60)[1:] == [
        "Connectors: 1 Available · 1 Preparing · 1 Charging",
        "            1 SuspendedEV · 1 SuspendedEVSE · 1 Finishing",
        "            1 Unavailable · 1 Faulted",
    ]


def test_summary_counts_sessions_without_a_reading_apart() -> None:
    """A session whose power is not known yet adds no 0 kW: it is counted apart."""
    rows = [
        row("A", sessions=20, power_w=1_000_000, awaiting=3),
        row("B", sessions=9, power_w=268_000, awaiting=2),
    ]
    [overview, _] = summary_lines(rows, NOW, 100)
    assert overview.endswith(" · 29 sessions, 1268.0 kW (5 awaiting first reading)")
    just_started = [row("A", sessions=1, awaiting=1)]
    [overview, _] = summary_lines(just_started, NOW, 100)
    assert overview.endswith(" · 1 session, 0.0 kW (1 awaiting first reading)")


def test_render_layout_with_attention_list() -> None:
    rows = [
        row("CP-1"),
        row("CP-2", (S.available, S.faulted, S.available), errors={1: E.ground_failure}),
        row("CP-3", connected=False),
    ]
    lines = render(rows, NOW, width=100, color=False).splitlines()
    assert lines[0].startswith("12:00:00 UTC · 2/3 connected, 2 booted")
    assert lines[1] == "Connectors: 3 Available · 1 Faulted"
    assert lines[2].startswith("A Available  B In use")  # legend
    assert lines[3:] == [
        "",
        "CP-1 AA  CP-2 FA  CP-3 --",
        "",
        "Attention (2)",
        "  CP-3  offline",
        "  CP-2  connector 1 Faulted (GroundFailure)",
    ]


def test_attention_list_is_truncated_after_five() -> None:
    rows = [row(f"OFF-{n}", connected=False) for n in range(1, 9)]
    lines = render(rows, NOW, width=100, color=False).splitlines()
    start = lines.index("Attention (8)")
    assert lines[start + 1 :] == [
        "  OFF-1  offline",
        "  OFF-2  offline",
        "  OFF-3  offline",
        "  OFF-4  offline",
        "  OFF-5  offline",
        "  … 3 more",
    ]


def test_all_chargers_healthy() -> None:
    assert render(_fleet(3), NOW, 100, color=False).splitlines()[-1] == "All chargers healthy"
    assert render(_fleet(3), NOW, 100, color=True).splitlines()[-1] == _paint(
        "All chargers healthy", GREEN
    )


# --- Out of service --------------------------------------------------------------------------

U, A = S.unavailable, S.available


def _bottom(rows: list[ChargerRow], color: bool = False) -> list[str]:
    """Everything after the grid."""
    lines = render(rows, NOW, width=100, color=color).splitlines()
    after_legend = lines.index("")
    return lines[lines.index("", after_legend + 1) + 1 :]


def test_unavailable_alone_is_not_healthy_and_not_a_problem() -> None:
    """Unavailable may be planned maintenance: neutral, never green, never in Attention."""
    rows = [row("CP-1"), row("NWT-AC-002", (A, A, U), since_ago={2: 12 * 60 + 5})]
    expected = [
        "No problem detected · 1 connector out of service",
        "Out of service (1)",
        "  NWT-AC-002  connector 2 Unavailable for 12 min",
    ]
    assert _bottom(rows) == expected
    assert _bottom(rows, color=True) == expected  # no color: neutral
    assert "healthy" not in render(rows, NOW, 100, color=False)


def test_whole_charger_is_one_entry() -> None:
    """Connector 0 Unavailable: its connectors all follow it, so one line, not N + 1."""
    rows = [
        row("CP-1", (U, U, U), since_ago={0: 2 * 3600 + 5 * 60}),
        row("CP-2", (A, U, U), since_ago={1: 45}),  # duration unknown on connector 2
    ]
    assert _bottom(rows) == [
        "No problem detected · 1 charger, 2 connectors out of service",
        "Out of service (3)",
        "  CP-1  whole charger Unavailable for 2 h 05 min",
        "  CP-2  connector 1 Unavailable for 45 s",
        "  CP-2  connector 2 Unavailable",
    ]


def test_attention_first_then_out_of_service() -> None:
    rows = [
        row("CP-1", (A, U, A), since_ago={1: 600}),
        row("CP-2", (A, S.faulted, A), errors={1: E.ground_failure}),
        # Offline: in Attention only; its last statuses may be stale.
        row("CP-3", (A, U, A), connected=False),
    ]
    assert _bottom(rows) == [
        "Attention (2)",
        "  CP-3  offline",
        "  CP-2  connector 1 Faulted (GroundFailure)",
        "",
        "Out of service (1)",
        "  CP-1  connector 1 Unavailable for 10 min",
    ]


def test_out_of_service_is_truncated_after_five() -> None:
    rows = [row(f"CP-{n}", (A, U), since_ago={1: 30}) for n in range(1, 8)]
    lines = _bottom(rows)
    assert lines[0] == "No problem detected · 7 connectors out of service"
    assert lines[1] == "Out of service (7)"
    assert lines[2:] == [f"  CP-{n}  connector 1 Unavailable for 30 s" for n in range(1, 6)] + [
        "  … 2 more"
    ]


@pytest.mark.parametrize(
    ("seconds", "text"),
    [(0, "0 s"), (59.9, "59 s"), (60, "1 min"), (3599, "59 min"), (3600, "1 h 00 min"),
     (90061, "25 h 01 min"), (-3, "0 s")],
)  # fmt: skip
def test_duration_text(seconds: float, text: str) -> None:
    assert duration_text(seconds) == text


def _demo_worst_case() -> list[ChargerRow]:
    """The default fleet's shape (25 x 2, 15 x 1, 10 x 3 connectors, 10-character ids), all
    online, at its widest: every session drawing (95 sessions, 3680 kW: every connector at
    full power), every one still awaiting its first reading, the six statuses the simulator
    produces, and both lists overflowing (7 Faulted, 7 Unavailable for hours)."""
    in_use = itertools.cycle([S.preparing, S.charging, S.charging, S.finishing])
    rows: list[ChargerRow] = []
    for prefix, connectors, count in (("VTX-AC-", 2, 25), ("AMP-DC-", 1, 15), ("NWT-AC-", 3, 10)):
        for n in range(1, count + 1):
            k = len(rows)
            statuses = [A] + [next(in_use) for _ in range(connectors)]
            errors: dict[int, E] = {}
            since: dict[int, float] = {}
            if k < 7:
                statuses[1], errors = S.faulted, {1: E.connector_lock_failure}
            elif k < 14:
                statuses[1], since = U, {1: 23 * 3600 + 59 * 60}
            elif k % 3 == 0:
                statuses[1] = A
            totals = {"sessions": 95, "power_w": 3_680_000, "awaiting": 95} if k == 0 else {}
            rows.append(row(f"{prefix}{n:03d}", tuple(statuses), errors=errors,
                            since_ago=since, **totals))  # fmt: skip
    return rows


def test_whole_view_fits_100_by_30_in_the_demo_worst_case() -> None:
    """Summary included: every line of the screen within 100 columns, 30 lines in all."""
    lines = render(_demo_worst_case(), NOW, width=100, color=True).splitlines()
    plain = [_plain(line) for line in lines]

    # It really is the worst case: the long summary parts and both full lists are there.
    assert plain[0].endswith("95 sessions, 3680.0 kW (95 awaiting first reading)")
    assert plain[1].startswith("Connectors: ")
    for status in ("Available", "Preparing", "Charging", "Finishing", "Unavailable", "Faulted"):
        assert f" {status}" in plain[1]
    assert "Attention (7)" in plain and "Out of service (7)" in plain
    assert "  … 2 more" in plain

    assert len(lines) <= 30, len(lines)
    assert max(len(line) for line in plain) <= 100, max(plain, key=len)


# --- Refresh loop --------------------------------------------------------------------------


class _Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


async def _run_refreshes(
    out: io.StringIO,
    rows: list[ChargerRow],
    refreshes: int,
    widths: list[int] | None = None,
    environ: dict[str, str] | None = None,
) -> ManualTime:
    time = ManualTime()
    sizes = iter(widths or [100] * (refreshes + 1))
    task = asyncio.create_task(
        show_status(
            lambda: rows,
            time,
            time.sleep,
            out,
            terminal_size=lambda: os.terminal_size((next(sizes), 30)),
            environ=environ or {},
        )
    )
    for _ in range(refreshes - 1):
        await wait_until(lambda: time.sleeper_count > 0)
        time.advance_to_next()
    await wait_until(lambda: time.sleeper_count > 0)
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task
    return time


async def test_pipe_gets_one_summary_line_per_refresh() -> None:
    out = io.StringIO()  # isatty() is False, like a pipe
    time = await _run_refreshes(out, [row("CP-1")], refreshes=3)
    assert out.getvalue().splitlines() == [
        f"12:00:0{n} UTC · 1/1 connected, 1 booted · 0 sessions, 0.0 kW · Connectors: 2 Available"
        for n in range(3)
    ]
    assert time.requested == [1.0, 1.0, 1.0]


async def test_terminal_gets_the_grid_at_its_current_width() -> None:
    out = _Terminal()
    rows = _fleet(4)
    # The window shrinks between the two refreshes.
    time = await _run_refreshes(out, rows, refreshes=2, widths=[100, 28])
    text = out.getvalue()
    assert text.startswith("\x1b[?1049h\x1b[H")  # alternate screen, cursor home
    first, second = text.split("\x1b[H")[1:]
    assert "VTX-AC-001 ●●  VTX-AC-002 ●●  VTX-AC-003 ●●  VTX-AC-004 ●●" in _plain(first)
    assert "VTX-AC-001 ●●  VTX-AC-002 ●●\n" in _plain(second)
    assert f"\x1b[{GREEN}m" in text
    # On exit: back to the normal screen, with the last summary left behind.
    assert text.endswith("\x1b[?1049l" + summary(rows, time()) + "\n")


async def test_no_color_is_respected_on_a_terminal() -> None:
    out = _Terminal()
    await _run_refreshes(out, _fleet(2), refreshes=1, environ={"NO_COLOR": "1"})
    text = out.getvalue()
    assert "VTX-AC-001 AA" in text
    assert "●" not in text
    assert f"\x1b[{GREEN}m" not in text  # cursor codes yes, color codes no
