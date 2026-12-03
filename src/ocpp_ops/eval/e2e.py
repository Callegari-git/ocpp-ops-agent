"""`make e2e MODEL=<model>`: the first end-to-end runs with a real model.

Four scenarios in parallel, each a real-time run of the fleet with the agent: a wrong
configuration (A1), a Reset that needs approval (B1), a connector left out of service
after its maintenance window (B5, with a 1-minute window) and planned maintenance that
must be left alone (N2). The approver is the simulated one; thresholds are the demo ones.

Results go to one folder per model and run, e2e/<model>/<time>/<scenario>/ (git-ignored):
the CSMS log, the incident log and the model transcript under logs/, the result file under
truth/, the run's own output in run.out. A summary table is printed at the end, and under
it the isolation check: each run's transcript is read back, and nothing the model was sent
may name what was planted (no catalog id, no engine word, no scenario name).

These runs call the API and cost money (cents with Haiku, a dollar or so with Sonnet). The
key is read from OCPP_OPS_ANTHROPIC_KEY, by the runs themselves: it is never printed, nor
written anywhere.
"""

import argparse
import asyncio
import json
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ocpp_ops.agent.anthropic_model import MODELS, MissingKeyError, key_from_environment
from ocpp_ops.eval.isolation import check_transcript, counted

SCENARIOS = (
    "a1-wrong-heartbeat",
    "b1-software-faulted",
    "b5-left-unavailable-short-window",
    "n2-planned-maintenance",
)
# Seconds per run. The slowest is B5: its incident opens about 2 min 25 s after the boot
# (Unavailable for 120 s), and the agent then needs a few turns, an approval and a wait.
DURATION_S = 480


def command(scenario: Path, model: str, folder: Path, duration: float) -> list[str]:
    """One run: the fleet CLI with the agent, as anybody would type it."""
    return [
        sys.executable, "-m", "ocpp_ops.fleet",
        "--scenario", str(scenario),
        "--agent", "--model", model,
        "--approver", "simulated",
        "--thresholds", "demo",
        "--duration", f"{duration:g}",
        "--port", "0",
        "--log-dir", str(folder / "logs"),
        "--ground-truth-dir", str(folder / "truth"),
    ]  # fmt: skip


async def run_all(
    model: str, run_dir: Path, scenarios_dir: Path, duration: float
) -> dict[str, int]:
    """Every scenario at once, each in its own process and folder. Returns their exit codes."""

    async def one(name: str) -> int:
        folder = run_dir / name
        folder.mkdir(parents=True, exist_ok=True)
        arguments = command(scenarios_dir / f"{name}.yaml", model, folder, duration)
        with (folder / "run.out").open("wb") as output:
            process = await asyncio.create_subprocess_exec(
                *arguments, stdout=output, stderr=asyncio.subprocess.STDOUT
            )
            return await process.wait()

    codes = await asyncio.gather(*(one(name) for name in SCENARIOS))
    return dict(zip(SCENARIOS, codes, strict=True))


@dataclass(frozen=True)
class Row:
    scenario: str
    result: str
    closed_as: str = ""
    turns: int = 0
    tokens: int = 0
    cost_usd: float = 0.0
    work_s: float = 0.0
    queue_wait_s: float = 0.0
    blocked: str = ""  # safety / process
    wrong_actions: int = 0


def rows(run_dir: Path, exit_codes: Mapping[str, int]) -> list[Row]:
    """One row per scenario, from its result file (the existing evaluation's)."""
    found = []
    for name in SCENARIOS:
        files = sorted((run_dir / name / "truth").glob("*.json"))
        if not files:
            code = exit_codes.get(name)
            found.append(Row(name, f"no result file (exit code {code}): see {name}/run.out"))
            continue
        [fault] = json.loads(files[-1].read_text(encoding="utf-8"))["faults"]
        found.append(_row(name, fault.get("outcome") or {}))
    return found


def _row(name: str, outcome: Mapping[str, Any]) -> Row:
    worked = outcome.get("incidents")
    if not worked:
        return Row(
            name, str(outcome.get("result")), wrong_actions=len(outcome.get("wrong_actions", []))
        )
    closed = ", ".join(worked["closures"]) or (worked["handover"] or "still open")
    blocked = f"{len(worked['blocked_safety'])} / {len(worked['blocked_process'])}"
    return Row(
        name,
        str(outcome["result"]),
        closed,
        worked["turns"],
        worked["tokens"],
        worked["cost_usd"],
        worked["seconds"],
        worked["queue_wait_s"],
        blocked,
        len(outcome["wrong_actions"]),
    )


HEADERS = (
    "Scenario", "Result", "Closed as", "Turns", "Tokens", "Cost", "Work", "Queue",
    "Blocked (safety / process)", "Wrong actions",
)  # fmt: skip


def table(found: Sequence[Row], model: str) -> str:
    """The summary, as a Markdown table (it also reads well in a terminal)."""
    lines = [
        [
            row.scenario,
            row.result,
            row.closed_as,
            str(row.turns),
            f"{row.tokens:,}",
            f"${row.cost_usd:.4f}",
            f"{row.work_s:.0f} s",
            f"{row.queue_wait_s:.0f} s",
            row.blocked,
            str(row.wrong_actions),
        ]
        for row in found
    ]
    turns = sum(row.turns for row in found)
    tokens = sum(row.tokens for row in found)
    cost = sum(row.cost_usd for row in found)
    lines.append(["Total", "", "", str(turns), f"{tokens:,}", f"${cost:.4f}", "", "", "", ""])
    widths = [max(len(line[i]) for line in [list(HEADERS), *lines]) for i in range(len(HEADERS))]

    def render(cells: Sequence[str]) -> str:
        padded = (cell.ljust(width) for cell, width in zip(cells, widths, strict=True))
        return "| " + " | ".join(padded) + " |"

    ruler = "|" + "|".join("-" * (width + 2) for width in widths) + "|"
    return "\n".join([f"Model: {model}", "", render(HEADERS), ruler, *map(render, lines)])


def isolation(run_dir: Path) -> tuple[str, bool]:
    """Each run's transcript against the isolation guard: the lines to show, and whether
    every model request was clean. What the model wrote itself is shown apart: its own
    words are not a leak, but they are worth a look."""
    lines = ["Isolation check (what the model was sent, read back from each transcript):"]
    clean = True
    for name in SCENARIOS:
        files = sorted((run_dir / name / "logs").glob("transcript-*.jsonl"))
        if not files:
            lines.append(f"- {name}: no transcript")
            continue
        check = check_transcript(files[-1].read_text(encoding="utf-8"), SCENARIOS)
        line = f"- {name}: {check.requests} request{'' if check.requests == 1 else 's'}, "
        if check.sent:
            clean = False
            line += f"LEAK: {counted(check.sent)}"
        else:
            line += "nothing of the ground truth"
        if check.said:
            line += f"; in the model's own words (not a leak): {counted(check.said)}"
        lines.append(line)
    return "\n".join(lines), clean


Launch = Callable[[str, Path, Path, float], Awaitable[dict[str, int]]]


def main(argv: list[str] | None = None, launch: Launch = run_all) -> None:
    parser = argparse.ArgumentParser(prog="python -m ocpp_ops.eval.e2e", description=__doc__)
    parser.add_argument("--model", choices=MODELS, required=True)
    parser.add_argument("--scenarios", type=Path, default=Path("scenarios"))
    parser.add_argument("--out", type=Path, default=Path("e2e"), help="where run folders go")
    parser.add_argument("--duration", type=float, default=DURATION_S, help="seconds per run")
    args = parser.parse_args(argv)
    try:
        key_from_environment()  # fail now, not four times in four run.out files
    except MissingKeyError as error:
        sys.exit(f"make e2e: {error}")
    run_dir = args.out / args.model / f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}"
    print(f"{len(SCENARIOS)} runs of {args.duration:g} s with {args.model}, in {run_dir}/ ...")
    exit_codes = asyncio.run(launch(args.model, run_dir, args.scenarios, args.duration))
    checked, clean = isolation(run_dir)
    summary = table(rows(run_dir, exit_codes), args.model) + "\n\n" + checked
    (run_dir / "summary.md").write_text(summary + "\n", encoding="utf-8")
    print(summary)
    print(f"\nLogs, transcripts and result files: {run_dir}/")
    if not clean:
        # A run whose model was told what was planted measures nothing.
        sys.exit("make e2e: the isolation check failed, these results must not be used")


if __name__ == "__main__":
    main()
