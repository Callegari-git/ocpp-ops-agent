"""The isolation guard: nothing of the ground truth in what the agent can see.

The patterns: no catalog id, no word of the simulator's own vocabulary. They are shared by
every guard test (the CSMS surfaces, the runbooks, the agent's own surfaces) and by
`make e2e`, which checks the transcripts of its real runs with them.

This module knows the catalog, so it lives on the evaluation's side: nothing under
ocpp_ops/agent/ may import it.
"""

import json
import re
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Any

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


def strings(value: Any) -> Iterator[str]:
    """Every string of decoded JSON, keys included."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from strings(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from strings(item)


def ground_truth_in_jsonl(text: str) -> list[str]:
    """ground_truth_in() for a JSONL log, looked for in its decoded strings. In the raw
    text a word that follows an escaped newline is glued to the escape's letter
    ("\\nquiet" reads as the word "nquiet"), and would be missed."""
    lines = [json.loads(line) for line in text.splitlines() if line.strip()]
    return ground_truth_in("\n".join(strings(lines)))


@dataclass(frozen=True)
class TranscriptCheck:
    """One run's transcript, checked."""

    requests: int
    # In what the model was sent (system prompt, tools, hand-over, tool results): a leak.
    sent: tuple[str, ...]
    # In what the model wrote itself (text, reasoning, tool arguments). Not a leak: it is
    # the model's own vocabulary ("no new fault since"). Shown apart, to be read.
    said: tuple[str, ...]


def check_transcript(text: str, names: Sequence[str] = ()) -> TranscriptCheck:
    """`text`: a model transcript (agent/transcript.py). `names`: scenario names, which
    must not appear either (in any case)."""
    sent: list[str] = []
    said: list[str] = []
    requests = 0
    for line in text.splitlines():
        entry = json.loads(line)
        if entry["kind"] == "run":
            sent += strings([entry["system"], entry["tools"]])
            continue
        requests += 1
        sent += strings(entry["sent"])
        reply = entry.get("reply") or {}
        # Not the blocks as a whole: a reasoning block's signature is random characters.
        said += [reply.get("text", "")]
        said += [block.get("thinking") or "" for block in reply.get("blocks", [])]
        said += strings([call["arguments"] for call in reply.get("tool_calls", [])])
    return TranscriptCheck(requests, _found(sent, names), _found(said, names))


def _found(texts: Sequence[str], names: Sequence[str]) -> tuple[str, ...]:
    text = "\n".join(texts)
    named = [name for name in names if name.lower() in text.lower()]
    return tuple(ground_truth_in(text) + named)


def counted(found: Sequence[str]) -> str:
    """`fault x3, A1 x1`: what was found, most frequent first."""
    return ", ".join(f"{word} x{count}" for word, count in Counter(found).most_common())
