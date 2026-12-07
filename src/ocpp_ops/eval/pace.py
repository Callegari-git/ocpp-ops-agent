"""A campaign in real time: how long its runs took on the machine, and the pace of its
model requests across the runs that ran in parallel. What a pilot measures before the
dev and test campaigns (step 15): the wall time sets how long a campaign lasts; the
requests per minute, at the campaign's 6 workers, are what the API's rate limits see.

Wall time is run.json's `wall_seconds` (a run copied from the script's is not counted:
it was not run). Requests are read from the transcripts: each request line says when it
left, by the machine's clock (`sent_at_wall`; older transcripts do not, and are skipped).
"""

import gzip
import json
from collections.abc import Sequence
from datetime import datetime, timedelta
from statistics import fmean

from ocpp_ops.eval.tally import Campaign, Column, number, table
from ocpp_ops.eval.world import TRANSCRIPT

WINDOW = timedelta(minutes=1)


def wall_seconds(campaign: Campaign, column: Column) -> list[float]:
    return [
        float(run.run["wall_seconds"])
        for run in campaign.runs
        if run.column == column and not run.run.get("copied_from")
    ]


def sent_times(campaign: Campaign) -> list[datetime]:
    """When every model request of the campaign left, in order."""
    times = []
    for run in campaign.runs:
        path = campaign.folder / run.folder / f"{TRANSCRIPT}.gz"
        if run.run.get("copied_from") or not path.exists():
            continue
        with gzip.open(path, "rt", encoding="utf-8") as lines:
            for line in lines:
                request = json.loads(line)
                if request["kind"] == "request" and request.get("sent_at_wall"):
                    times.append(datetime.fromisoformat(request["sent_at_wall"]))
    return sorted(times)


def peak(times: Sequence[datetime], window: timedelta = WINDOW) -> int:
    """The most requests that left within any one window (a minute by default)."""
    most, start = 0, 0
    for end, moment in enumerate(times):
        while moment - times[start] >= window:
            start += 1
        most = max(most, end - start + 1)
    return most


def per_minute(times: Sequence[datetime]) -> float | None:
    """On average, from the first request to the last; None: fewer than two."""
    if len(times) < 2:
        return None
    minutes = (times[-1] - times[0]).total_seconds() / 60
    return None if minutes == 0 else len(times) / minutes


def pace(campaign: Campaign, columns: Sequence[Column]) -> list[str]:
    rows = []
    for column in columns:
        seconds = wall_seconds(campaign, column)
        rows.append(
            [
                column.label,
                str(len(seconds)),
                number(fmean(seconds) if seconds else None, "{:.0f} s"),
                number(max(seconds) if seconds else None, "{:.0f} s"),
            ]
        )
    times = sent_times(campaign)
    said = (
        f"Model requests: {len(times)}; at most {peak(times)} in one minute; "
        f"{number(per_minute(times), '{:.1f}')} per minute on average, from the first to "
        "the last (all arms together: they share the API)."
    )
    header = ["Arm", "Runs made", "Wall time per run (mean)", "Wall time per run (max)"]
    return [*table(header, rows), said, ""]
