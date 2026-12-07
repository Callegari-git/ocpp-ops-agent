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
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from typing import Any

from ocpp_ops.faults.catalog import FAULTS

# Our own identifiers, matched as whole words: OCPP's own vocabulary (status "Faulted",
# errorCode "ConnectorLockFailure") must not trip it.
FAULT_IDS = re.compile(rf"(?<![A-Za-z0-9])({'|'.join(FAULTS)})(?![A-Za-z0-9])")
# The simulator's own words. Not "fault": an operator says it ("no lock fault reported"),
# and it names nothing that was planted; a leak of the engine's text would carry an id,
# "inject", "FaultEngine" or "scenario" with it.
ENGINE_WORDS = re.compile(
    r"\b(inject(ed|ion)?|scenarios?|ground[ _]truth|FaultEngine|quiet)\b", re.IGNORECASE
)
# A word in what the model was sent is the model's own when it sits in at least this many
# characters that the model itself wrote earlier in the run: its summary read back to it
# in the incident history, whole or cut short.
ECHO_CHARS = 40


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
    # In what the model wrote itself (text, reasoning, tool arguments), and in its own
    # words read back to it (a tool showing its earlier summary). Not a leak: it is the
    # model's own vocabulary ("in this scenario"). Shown apart, to be read.
    said: tuple[str, ...]

    def record(self) -> dict[str, Any]:
        """As run.json keeps it."""
        return {
            "requests": self.requests,
            "clean": not self.sent,
            "sent": list(self.sent),  # a leak, if any
            "said": list(self.said),  # the model's own words: not a leak, worth a look
        }


def check_transcript(text: str, names: Sequence[str] = ()) -> TranscriptCheck:
    """`text`: a model transcript (agent/transcript.py). `names`: scenario names, which
    must not appear either (in any case)."""
    sent: list[str] = []
    said: list[str] = []
    written: list[str] = []  # everything the model wrote so far, in plain and JSON form
    requests = 0
    for line in text.splitlines():
        entry = json.loads(line)
        if entry["kind"] == "run":
            sent += _found(strings([entry["system"], entry["tools"]]), names)
            continue
        requests += 1
        # What it was sent is checked against what it wrote *before* this request.
        mine = "\0".join(written)
        for piece in _unpacked(strings(entry["sent"])):
            for word, start, end in _matches(piece, names):
                (said if _echo(piece, start, end, mine) else sent).append(word)
        reply = entry.get("reply") or {}
        # Not the blocks as a whole: a reasoning block's signature is random characters.
        words = [reply.get("text") or ""]
        words += [block.get("thinking") or "" for block in reply.get("blocks", [])]
        words += strings([call["arguments"] for call in reply.get("tool_calls", [])])
        said += _found(words, names)
        # A tool shows a text as it is, or inside a JSON text (a message's payload).
        written += [form for word in words if word for form in (word, json.dumps(word)[1:-1])]
    return TranscriptCheck(requests, tuple(sent), tuple(said))


def _unpacked(texts: Iterable[str]) -> Iterator[str]:
    """Each text, with a JSON value at its start read into its strings: a tool result is
    compact JSON (then the budget line), and a long payload in it is JSON text again."""
    for text in texts:
        if text[:1] not in ("{", "["):
            yield text
            continue
        try:
            value, end = _DECODER.raw_decode(text)
        except ValueError:
            yield text
            continue
        yield from _unpacked(strings(value))
        yield text[end:]


_DECODER = json.JSONDecoder()


def _matches(text: str, names: Sequence[str]) -> list[tuple[str, int, int]]:
    """Each catalog id, engine word and scenario name in `text`, with where it is."""
    found = [
        (match.group(0), match.start(), match.end())
        for pattern in (FAULT_IDS, ENGINE_WORDS)
        for match in pattern.finditer(text)
    ]
    lowered = text.lower()
    for name in names:
        start = lowered.find(name.lower())
        while start != -1:
            found.append((name, start, start + len(name)))
            start = lowered.find(name.lower(), start + 1)
    return found


def _echo(text: str, start: int, end: int, written: str) -> bool:
    """Is text[start:end] inside at least ECHO_CHARS characters the model wrote itself?
    Grown one character at a time, left then right, as long as the model wrote it."""
    if text[start:end] not in written:
        return False
    while start > 0 and text[start - 1 : end] in written:
        start -= 1
    while end < len(text) and text[start : end + 1] in written:
        end += 1
    return end - start >= ECHO_CHARS


def _found(texts: Iterable[str], names: Sequence[str]) -> list[str]:
    return [word for word, _, _ in _matches("\n".join(texts), names)]


def counted(found: Sequence[str]) -> str:
    """`fault x3, A1 x1`: what was found, most frequent first."""
    return ", ".join(f"{word} x{count}" for word, count in Counter(found).most_common())
