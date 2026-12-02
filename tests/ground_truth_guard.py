"""The patterns that keep ground truth out of what the agent can see: no catalog id, no word
of the simulator's own vocabulary. Shared by every guard test (the CSMS surfaces, the
runbooks, and the agent's own surfaces)."""

import re

from ocpp_ops.faults.catalog import FAULTS

# Our own identifiers, matched as whole words: OCPP's own vocabulary (status "Faulted",
# errorCode "ConnectorLockFailure") must not trip it.
FAULT_IDS = re.compile(rf"(?<![A-Za-z0-9])({'|'.join(FAULTS)})(?![A-Za-z0-9])")
ENGINE_WORDS = re.compile(
    r"\b(faults?|inject(ed|ion)?|scenarios?|ground[ _]truth|FaultEngine|quiet)\b", re.IGNORECASE
)


def ground_truth_in(text: str) -> list[str]:
    """Every catalog id or engine word found in `text` (empty: nothing leaks)."""
    ids = [match.group(0) for match in FAULT_IDS.finditer(text)]
    words = [match.group(0) for match in ENGINE_WORDS.finditer(text)]
    return ids + words
