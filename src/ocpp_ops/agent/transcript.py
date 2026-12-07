"""The transcript of a run: what the model was sent and what it answered, one JSON line per
request.

The incident log says what was read, done and concluded. The transcript is the model's own
words: for reading a run back by hand (did it reason from the evidence? where did it go
wrong?). One file per run, under logs/ (git-ignored).

It holds what the model saw and said, and nothing else: no API key (the client is never
serialized) and nothing of the ground truth, which the agent's side cannot reach anyway. A
guard test checks both.

Lines:
- {"kind": "run", ...}: once, the model, its effort, the system prompt and the tools.
- {"kind": "request", ...}: per model request: the incident, the turn, the messages sent
  since the previous request (new ones only), the reply (its text, its content blocks as
  returned, reasoning included, its tool calls), why it stopped, the usage, the cost.
"""

import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from types import TracebackType
from typing import Any, Self

from ocpp_ops.agent.model import ModelTurn, ToolSpec


class Transcript:
    """Append-only JSONL file, written and flushed line by line like the other logs."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._file = path.open("a", encoding="utf-8")

    def close(self) -> None:
        self._file.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def run(
        self, at: datetime, model: str, effort: str | None, system: str, tools: Sequence[ToolSpec]
    ) -> None:
        self._write(
            {
                "kind": "run",
                "at": at.isoformat(),
                "model": model,
                "effort": effort,
                "system": system,
                "tools": [
                    {
                        "name": tool.name,
                        "description": tool.description,
                        "input_schema": dict(tool.input_schema),
                    }
                    for tool in tools
                ],
            }
        )

    def request(
        self,
        at: datetime,
        incident_id: str,
        turn: int,
        sent: Sequence[Mapping[str, Any]],
        reply: ModelTurn | None,
        cost_usd: float,
        latency_s: float,
        error: str | None = None,
        sent_at_wall: datetime | None = None,
    ) -> None:
        """`reply` is None when the request failed (`error` says how). `latency_s`: how
        long the request took in *real* seconds, retries included; `sent_at_wall`: when it
        left, by the machine's real clock. The only two values here that are not on the
        run's clock: on a virtual clock a turn costs a fixed time, and they say what it
        really took and the pace of requests across runs in parallel (eval/pace.py)."""
        line: dict[str, Any] = {
            "kind": "request",
            "at": at.isoformat(),
            "incident_id": incident_id,
            "turn": turn,
            "latency_s": round(latency_s, 3),
            "sent_at_wall": None if sent_at_wall is None else sent_at_wall.isoformat(),
            "sent": list(sent),
        }
        if reply is None:
            line["error"] = error
        else:
            line |= {
                "reply": {
                    "text": reply.text,
                    "blocks": [_plain(block) for block in reply.content],
                    "tool_calls": [
                        {"id": call.id, "name": call.name, "arguments": dict(call.arguments)}
                        for call in reply.tool_calls
                    ],
                },
                "stop_reason": reply.stop_reason or reply.stop.value,
                "usage": {
                    "input_tokens": reply.usage.input_tokens,
                    "cache_write_tokens": reply.usage.cache_write_tokens,
                    "cache_read_tokens": reply.usage.cache_read_tokens,
                    "output_tokens": reply.usage.output_tokens,
                },
                "cost_usd": round(cost_usd, 6),
            }
        self._write(line)

    def _write(self, line: Mapping[str, Any]) -> None:
        self._file.write(json.dumps(line, default=str) + "\n")
        self._file.flush()


def _plain(block: Any) -> Any:
    """A content block as plain data, as the model returned it (the SDK's block objects
    know how to dump themselves; a test's blocks are already dictionaries)."""
    return block.model_dump(mode="json") if hasattr(block, "model_dump") else block
