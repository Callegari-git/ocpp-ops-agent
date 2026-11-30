"""Live terminal view of the fleet: a compact grid, one cell per charger, one dot per connector.

Plain text and ANSI escape codes, no extra library. render() is pure (rows, time, width and
color in, text out); show_status() is the refresh loop around it.
"""

import os
import shutil
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import TextIO

from ocpp.v16.enums import ChargePointStatus as S

from ocpp_ops.charger.state_machine import IN_USE
from ocpp_ops.clock import Clock, Sleep
from ocpp_ops.fleet.status_rows import (
    ChargerRow,
    ConnectorView,
    Issue,
    SessionTotals,
    attention,
    connector_counts,
    sessions_and_power,
)

GAP = "  "  # between grid cells
SEP = " · "  # between the parts of a summary line
_CONNECTORS = "Connectors: "
MAX_LIST_LINES = 5  # entries per list (Attention, Out of service), then "… N more"
DOT = "●"

# ANSI SGR color codes (the basic 16 colors work in every terminal). 90 is "bright black",
# which terminals show as gray.
GREEN, BLUE, YELLOW, RED, GRAY = "32", "34", "33", "31", "90"
_RESET = "\x1b[0m"

# Order of the per-status counts in the summary line.
_STATUS_ORDER = [
    S.available,
    S.preparing,
    S.charging,
    S.suspended_ev,
    S.suspended_evse,
    S.finishing,
    S.reserved,
    S.unavailable,
    S.faulted,
]

# ANSI cursor/screen codes (VT100). The alternate screen is a separate buffer, as used by
# `top` or `less`: redraws don't flood the scrollback, and the shell comes back on exit.
_ENTER_ALT_SCREEN = "\x1b[?1049h"
_LEAVE_ALT_SCREEN = "\x1b[?1049l"
_CURSOR_HOME = "\x1b[H"
_CLEAR_TO_LINE_END = "\x1b[K"
_CLEAR_TO_SCREEN_END = "\x1b[J"


# --- Pure rendering ------------------------------------------------------------------------


def render(rows: list[ChargerRow], now: datetime, width: int, color: bool) -> str:
    """Summary, legend, grid, then the Attention list and the Out of service list."""
    lines = [*summary_lines(rows, now, width), legend(color), ""]
    lines += grid(rows, width, color)
    lines.append("")
    lines += status_lines(attention(rows, now), out_of_service(rows), now, color)
    return "\n".join(lines)


def summary_lines(rows: list[ChargerRow], now: datetime, width: int) -> list[str]:
    """The screen's summary: the overview, then the connector counts. Each fits `width`:
    the counts wrap at a separator if they don't (never with today's demo statuses)."""
    return [_overview(rows, now), *_wrap(_CONNECTORS, _connector_parts(rows), width)]


def summary(rows: list[ChargerRow], now: datetime) -> str:
    """The same as one line, for pipes (one line per refresh, easy to grep) and the
    scrollback on exit: no screen width to fit there."""
    return _overview(rows, now) + SEP + _CONNECTORS + SEP.join(_connector_parts(rows))


def _overview(rows: list[ChargerRow], now: datetime) -> str:
    """e.g. `12:00:00 UTC · 50/50 connected, 50 booted · 41 sessions, 1900.0 kW`."""
    connected = sum(row.connected for row in rows)
    booted = sum(row.online for row in rows)
    return (
        f"{now:%H:%M:%S} UTC{SEP}{connected}/{len(rows)} connected, {booted} booted"
        f"{SEP}{_sessions_text(sessions_and_power(rows))}"
    )


def _connector_parts(rows: list[ChargerRow]) -> list[str]:
    """Non-zero counts in status order, e.g. ["69 Available", "3 Preparing"]."""
    counts = connector_counts(rows)
    parts = [f"{counts[s]} {s.value}" for s in _STATUS_ORDER if counts.get(s)]
    return parts or ["none online"]


def _wrap(prefix: str, parts: list[str], width: int) -> list[str]:
    """`prefix` + parts joined by SEP, starting a new line (indented under the first part)
    before a part that would go past `width`."""
    indent = " " * len(prefix)
    lines = [prefix + parts[0]]
    for part in parts[1:]:
        if len(lines[-1] + SEP + part) <= width:
            lines[-1] += SEP + part
        else:
            lines.append(indent + part)
    return lines


def _sessions_text(totals: SessionTotals) -> str:
    """e.g. `29 sessions, 1268.0 kW (5 awaiting first reading)`. A session without a power
    reading yet is not shown as 0 kW: the kW would look far too low right after starts."""
    sessions = totals.sessions
    text = f"{sessions} session{'' if sessions == 1 else 's'}, {totals.power_w / 1000:.1f} kW"
    if totals.awaiting_power:
        text += f" ({totals.awaiting_power} awaiting first reading)"
    return text


def legend(color: bool) -> str:
    entries = [
        (GREEN, "A", "Available"),
        (BLUE, "B", "In use (Preparing…Finishing)"),
        (YELLOW, "U", "Unavailable"),
        (RED, "F", "Faulted"),
        (GRAY, "-", "Offline / not booted"),
    ]
    return GAP.join(
        f"{_paint(DOT, code) if color else letter} {label}" for code, letter, label in entries
    )


def cells_per_line(width: int, cell_width: int) -> int:
    """As many cells as fit in `width` columns, GAP between them; always at least one."""
    return max(1, (width + len(GAP)) // (cell_width + len(GAP)))


def grid(rows: list[ChargerRow], width: int, color: bool) -> list[str]:
    if not rows:
        return []
    # Every cell has the same width, so the columns line up. Widths are counted on the
    # plain text: color codes take no room on screen.
    id_width = max(len(row.charger_id) for row in rows)
    marks_width = max(len(_physical(row)) for row in rows)
    per_line = cells_per_line(width, id_width + 1 + marks_width)
    cells = [_cell(row, id_width, marks_width, color) for row in rows]
    return [GAP.join(cells[i : i + per_line]) for i in range(0, len(cells), per_line)]


@dataclass(frozen=True)
class OutOfService:
    """A connector (or a whole charger) Unavailable: not a problem by itself (it may be
    planned maintenance), so not in attention(), but not "healthy" either."""

    charger_id: str
    connector_id: int  # 0: the whole charger
    since: datetime | None  # None: unknown (charger-side view)

    def describe(self, now: datetime) -> str:
        what = "whole charger" if self.connector_id == 0 else f"connector {self.connector_id}"
        text = f"{what} Unavailable"
        if self.since is not None:
            text += f" for {duration_text((now - self.since).total_seconds())}"
        return text


def out_of_service(rows: list[ChargerRow]) -> list[OutOfService]:
    """Unavailable connectors of online chargers, in fleet order. An offline charger is
    already in Attention, and its statuses may be stale. Connector 0 Unavailable gives one
    entry for the whole charger: its connectors all follow it."""
    stopped = []
    for row in rows:
        if not row.online:
            continue
        unavailable = {
            i: c.since for i, c in sorted(row.connectors.items()) if c.status == S.unavailable
        }
        if 0 in unavailable:
            stopped.append(OutOfService(row.charger_id, 0, unavailable[0]))
            continue
        stopped += [OutOfService(row.charger_id, i, since) for i, since in unavailable.items()]
    return stopped


def duration_text(seconds: float) -> str:
    """e.g. 45 s, 12 min, 2 h 05 min."""
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds} s"
    if seconds < 3600:
        return f"{seconds // 60} min"
    return f"{seconds // 3600} h {seconds % 3600 // 60:02d} min"


def status_lines(
    issues: list[Issue], stopped: list[OutOfService], now: datetime, color: bool
) -> list[str]:
    """ "All chargers healthy" only when nothing needs attention and nothing is out of
    service. Out of service is neutral (no color): it may well be planned."""
    if not issues and not stopped:
        return [_paint("All chargers healthy", GREEN) if color else "All chargers healthy"]
    if issues:
        lines = attention_lines(issues)
        if stopped:
            lines.append("")
    else:
        lines = [f"No problem detected · {_out_of_service_count(stopped)} out of service"]
    if stopped:
        lines += _capped(
            f"Out of service ({len(stopped)})",
            [(s.charger_id, s.describe(now)) for s in stopped],
        )
    return lines


def attention_lines(issues: list[Issue]) -> list[str]:
    return _capped(
        f"Attention ({len(issues)})", [(issue.charger_id, issue.describe()) for issue in issues]
    )


def _capped(title: str, entries: list[tuple[str, str]]) -> list[str]:
    """A title, then at most MAX_LIST_LINES entries, then "… N more"."""
    id_width = max(len(charger_id) for charger_id, _ in entries)
    lines = [title]
    for charger_id, text in entries[:MAX_LIST_LINES]:
        lines.append(f"  {charger_id:<{id_width}}  {text}")
    if len(entries) > MAX_LIST_LINES:
        lines.append(f"  … {len(entries) - MAX_LIST_LINES} more")
    return lines


def _out_of_service_count(stopped: list[OutOfService]) -> str:
    """e.g. "1 connector", "2 chargers, 1 connector"."""
    chargers = sum(1 for s in stopped if s.connector_id == 0)
    connectors = len(stopped) - chargers
    parts = [
        f"{n} {noun}{'' if n == 1 else 's'}"
        for n, noun in ((chargers, "charger"), (connectors, "connector"))
        if n
    ]
    return ", ".join(parts)


def _cell(row: ChargerRow, id_width: int, marks_width: int, color: bool) -> str:
    """e.g. "VTX-AC-001 ●●", padded to the common width."""
    marks = []
    for connector in _physical(row):
        code, letter = connector_style(row, connector)
        marks.append(_paint(DOT, code) if color else letter)
    id_code = id_color(row)
    charger_id = _paint(row.charger_id, id_code) if color and id_code else row.charger_id
    id_padding = " " * (id_width - len(row.charger_id))
    marks_padding = " " * (marks_width - len(marks))
    return f"{charger_id}{id_padding} {''.join(marks)}{marks_padding}"


def _physical(row: ChargerRow) -> list[ConnectorView]:
    """Connectors 1..N, in order (connector 0 is shown through the id's color)."""
    return [connector for i, connector in sorted(row.connectors.items()) if i >= 1]


def connector_style(row: ChargerRow, connector: ConnectorView) -> tuple[str, str]:
    """(color code, letter used when colors are off) for one connector's dot."""
    if not row.online or connector.status is None:
        return GRAY, "-"
    if connector.status == S.available:
        return GREEN, "A"
    if connector.status in IN_USE:
        return BLUE, "B"
    if connector.status == S.unavailable:
        return YELLOW, "U"
    if connector.status == S.faulted:
        return RED, "F"
    return GRAY, "?"  # Reserved: reservations are out of scope


def id_color(row: ChargerRow) -> str | None:
    """Color of the charger id, from connector 0. None (default color) when Available: a grid
    of green ids would be hard to read."""
    if not row.online:
        return GRAY
    status = row.connectors[0].status if 0 in row.connectors else None
    if status == S.faulted:
        return RED
    if status == S.unavailable:
        return YELLOW
    return None


def _paint(text: str, code: str) -> str:
    return f"\x1b[{code}m{text}{_RESET}"


# --- Refresh loop ----------------------------------------------------------------------------


def use_color(out: TextIO, environ: Mapping[str, str]) -> bool:
    """Colors only on a terminal, and never when NO_COLOR is set (https://no-color.org)."""
    return out.isatty() and not environ.get("NO_COLOR")


async def show_status(
    rows: Callable[[], list[ChargerRow]],
    now: Clock,
    sleep: Sleep,
    out: TextIO,
    refresh_seconds: float = 1.0,
    terminal_size: Callable[[], os.terminal_size] = shutil.get_terminal_size,
    environ: Mapping[str, str] = os.environ,
) -> None:
    """Redraw every `refresh_seconds` until cancelled.

    On a terminal, the grid is redrawn in place, at the terminal's current width (read at
    every refresh, so resizing the window works). Otherwise (pipe, CI, log file) only the
    summary line is printed, once per refresh, which stays readable as plain lines.
    """
    interactive = out.isatty()
    color = use_color(out, environ)
    if interactive:
        out.write(_ENTER_ALT_SCREEN)
    try:
        while True:
            if interactive:
                screen = render(rows(), now(), terminal_size().columns, color)
                # Overwrite in place (home, clear each line's leftover) rather than clearing
                # the screen first: no flicker.
                screen = screen.replace("\n", _CLEAR_TO_LINE_END + "\n")
                out.write(_CURSOR_HOME + screen + _CLEAR_TO_LINE_END + _CLEAR_TO_SCREEN_END)
            else:
                out.write(summary(rows(), now()) + "\n")
            out.flush()
            await sleep(refresh_seconds)
    finally:
        if interactive:
            # Back to the normal screen, leaving the last summary in the scrollback.
            out.write(_LEAVE_ALT_SCREEN + summary(rows(), now()) + "\n")
            out.flush()
