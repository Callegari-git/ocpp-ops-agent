"""The isolation check again, on the transcripts of a campaign already run.

  python -m ocpp_ops.eval.recheck runs/dev-haiku

For a change of the guard (eval/isolation.py) that must apply to runs already made:
nothing is run again. Each run's transcript is read back and checked with the code as it
is now; where the verdict differs, run.json gets the new `isolation`, and
`isolation_rechecked` keeps the one written at the run and the commit that changed it.
Then the tables are written again (eval/results.py), since a run whose check failed is
left out of them.
"""

import argparse
import gzip
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ocpp_ops.eval import results
from ocpp_ops.eval.campaign import is_set_aside, read_run
from ocpp_ops.eval.isolation import check_transcript
from ocpp_ops.eval.run import RUN, git
from ocpp_ops.eval.world import TRANSCRIPT
from ocpp_ops.faults.ground_truth import write_ground_truth


@dataclass(frozen=True)
class Rechecked:
    """A run whose check gives another record now."""

    folder: str  # in the campaign's folder
    before: dict[str, Any]
    now: dict[str, Any]

    def line(self) -> str:
        return f"- {self.folder}: {_verdict(self.before)} -> {_verdict(self.now)}"


def recheck(folder: Path) -> list[Rechecked]:
    """Check every finished run of the campaign again, and rewrite the run.json of each
    run whose record changed (its verdict, or only what the model said)."""
    changed = []
    for path in sorted(folder.glob("*/*/*/rep-*")):
        if not path.is_dir() or is_set_aside(path):
            continue  # set aside: not in the tables
        run = read_run(path)
        transcript = path / f"{TRANSCRIPT}.gz"
        if run is None or run.get("isolation") is None or not transcript.exists():
            continue  # not finished, or no model (a copy of the script's run included)
        with gzip.open(transcript, "rt", encoding="utf-8") as lines:
            now = check_transcript(lines.read(), [run["scenario"]]).record()
        before = run["isolation"]
        if now == before:
            continue
        run["isolation"] = now
        run["isolation_rechecked"] = {"before": before, "commit": git("rev-parse", "HEAD")}
        write_ground_truth(path / RUN, run)
        changed.append(Rechecked(str(path.relative_to(folder)), before, now))
    return changed


def _verdict(isolation: dict[str, Any]) -> str:
    return "clean" if isolation["clean"] else f"LEAK ({', '.join(isolation['sent'])})"


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="python -m ocpp_ops.eval.recheck",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("folder", type=Path, help="a campaign's folder")
    args = parser.parse_args(argv)
    if not args.folder.is_dir():
        sys.exit(f"python -m ocpp_ops.eval.recheck: no folder {args.folder}")
    changed = recheck(args.folder)
    if not changed:
        print("Isolation check: no run changed.")
        return
    verdicts = [run.line() for run in changed if run.before["clean"] != run.now["clean"]]
    print(f"Isolation check: {len(changed)} run.json rewritten.")
    print(f"Verdict changed in {len(verdicts)}:", *verdicts, sep="\n")
    print(f"What the model said, only, in the other {len(changed) - len(verdicts)}.")
    results.write(args.folder)
    print(f"Tables written again in {args.folder}: results.md, audit.md, results.json.")


if __name__ == "__main__":
    main()
