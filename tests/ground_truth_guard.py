"""The patterns that keep ground truth out of what the agent can see: no catalog id, no word
of the simulator's own vocabulary. Shared by every guard test (the CSMS surfaces, the
runbooks, and the agent's own surfaces).

They live in src/ (ocpp_ops/eval/isolation.py) since `make e2e` checks the transcripts of
its real runs with them; the tests keep importing them from here."""

from ocpp_ops.eval.isolation import (
    ENGINE_WORDS,
    FAULT_IDS,
    ground_truth_in,
    ground_truth_in_jsonl,
    strings,
)

__all__ = ["ENGINE_WORDS", "FAULT_IDS", "ground_truth_in", "ground_truth_in_jsonl", "strings"]
