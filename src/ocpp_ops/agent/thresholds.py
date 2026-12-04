"""When a symptom counts as one: the "Default thresholds" table of the general runbook
(docs/runbooks/RB-00-general-rules.md), as data.

The defaults are the runbook's. They can be changed for a deployment: the simulator's
sessions last minutes, not hours, so a run of a few minutes uses the `demo` values. Whoever
works an incident is told the values in force (they are in the incident's opening line).
"""

from typing import Self

from pydantic import BaseModel, ConfigDict, Field


class Thresholds(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    # Heartbeat late: no Heartbeat for more than this many intervals. Not a field: it is
    # the rule of fleet.status_rows.attention(), which the detector reuses as is.

    # A charger offline, or connected but not booted, for longer than this. The runbooks
    # give no figure: a single short outage is normal, so this is a grace period.
    offline_grace_s: float = Field(default=300, gt=0)
    # Preparing too long: more than this many times the standard sheet's ConnectionTimeOut.
    preparing_timeouts: float = Field(default=2, gt=0)
    # Finishing too long with no active transaction: after one ended, or with a cable
    # plugged in and never authorized (OCPP 1.6 §4.9 B6 leads there).
    finishing_s: float = Field(default=300, gt=0)
    # Unavailable too long. Counted from when the connector went Unavailable, whatever the
    # maintenance schedule says: telling planned work from a forgotten connector is the job
    # of whoever works the incident, with the schedule in hand.
    unavailable_s: float = Field(default=600, gt=0)
    # ... and how long after the end of its maintenance window it counts as left out of
    # service. Not used by the detector (it does not read the schedule): for whoever works
    # the incident, who is told the values in force.
    unavailable_after_window_s: float = Field(default=600, gt=0)
    # An active transaction on a connector that is not charging for longer than this (its
    # StopTransaction may still be on its way).
    orphan_transaction_s: float = Field(default=300, gt=0)
    # No MeterValues for more than this many times the sheet's MeterValueSampleInterval.
    meter_silence_intervals: float = Field(default=2, gt=0)
    # Meter frozen: the energy register unchanged over this many consecutive samples while
    # the power is above 0.
    frozen_samples: int = Field(default=3, ge=2)
    # Flapping: at least this many Faulted episodes on a connector within the window. Not
    # used by the detector (one Faulted is enough to open an incident): for whoever works it.
    flapping_episodes: int = Field(default=2, ge=2)
    flapping_window_s: float = Field(default=1800, gt=0)
    # How often the detector looks.
    period_s: float = Field(default=5, gt=0)

    @classmethod
    def rb00(cls) -> Self:
        """The runbook's defaults."""
        return cls()

    @classmethod
    def demo(cls) -> Self:
        """For runs of a few minutes on the default fleet. Above its normal delays: drivers
        stay up to 60 s after a stop, and present their tag within the ConnectionTimeOut."""
        return cls(
            offline_grace_s=60,
            finishing_s=120,
            unavailable_s=120,
            unavailable_after_window_s=30,
            orphan_transaction_s=60,
            flapping_window_s=600,
        )
