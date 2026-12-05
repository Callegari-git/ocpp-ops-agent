"""A random value that nobody could know in advance, and that anybody can check afterwards:
the seed of the held-out test set.

drand is a public randomness beacon: a network of independent parties publishes a new
random value every few seconds, each numbered (a "round") and signed. The freeze commit of
the evaluation names a round that does not exist yet. Once it is out, the test seed is

    sha256(<freeze commit hash> + ":" + <the round's randomness>)

so the test scenarios could not be known, or chosen, by whoever froze the code; and they
belong to that frozen code and to nothing else. To check it, anybody can ask a relay:

    curl https://api.drand.sh/<chain hash>/public/<round>

No signature check here (it would need a BLS library: a new dependency). Instead the round
is fetched from two independent relays, which must agree, and its randomness must be the
SHA-256 of its signature, as drand defines it. Standard library only.
"""

import argparse
import hashlib
import json
import sys
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

# The "quicknet" chain: a round every 3 s, each signed on its own (unchained).
QUICKNET = "52db9ba70e0cc0f6eaf7803dd07447a1f5477735fd3f661792ba94600c84e971"
# Two relays run by different organizations.
RELAYS = ("https://api.drand.sh", "https://drand.cloudflare.com")
# The freeze names a round at least this far ahead of the moment the tag is pushed.
AHEAD = timedelta(hours=1)

Get = Callable[[str], bytes]


class DrandError(Exception):
    """The beacon could not be read, or what was read cannot be trusted."""


def http_get(url: str) -> bytes:
    """One GET, with a generic client name. Raises DrandError."""
    request = urllib.request.Request(url, headers={"User-Agent": "curl"})  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=20) as response:  # noqa: S310
            body: bytes = response.read()
            return body
    except urllib.error.HTTPError as error:
        raise DrandError(
            f"{url}: HTTP {error.code} ({error.read()[:80].decode().strip()})"
        ) from error
    except OSError as error:
        raise DrandError(f"{url}: {error}") from error


@dataclass(frozen=True)
class Chain:
    """What tells a round's number from its time. Read from the chain itself (/info)."""

    hash: str
    genesis_time: int  # Unix seconds: when round 1 was published
    period: int  # seconds between two rounds

    def round_at(self, when: datetime) -> int:
        """The round current at `when`: the last one published by then."""
        return int(when.timestamp() - self.genesis_time) // self.period + 1

    def time_of(self, round_number: int) -> datetime:
        """When a round is (or was) published."""
        seconds = self.genesis_time + (round_number - 1) * self.period
        return datetime.fromtimestamp(seconds, UTC)


@dataclass(frozen=True)
class Beacon:
    round: int
    randomness: str  # 64 hexadecimal characters
    signature: str


def chain_info(get: Get = http_get, relay: str = RELAYS[0], chain_hash: str = QUICKNET) -> Chain:
    info = _json(get(f"{relay}/{chain_hash}/info"), f"{relay}: chain info")
    if info.get("hash") != chain_hash:
        raise DrandError(f"{relay} answered for another chain: {info.get('hash')}")
    return Chain(chain_hash, int(info["genesis_time"]), int(info["period"]))


def beacon(
    round_number: int,
    get: Get = http_get,
    relays: Sequence[str] = RELAYS,
    chain_hash: str = QUICKNET,
) -> Beacon:
    """The round, as every relay gives it: they must all give the same one. (The same
    values: two relays do not write the same JSON, byte for byte.)"""
    answers = [_beacon(get(round_url(relay, chain_hash, round_number)), relay) for relay in relays]
    first = answers[0]
    for relay, other in zip(relays[1:], answers[1:], strict=True):
        if other != first:
            raise DrandError(f"the relays disagree on round {round_number}: {relays[0]} / {relay}")
    if first.round != round_number:
        raise DrandError(f"asked for round {round_number}, got round {first.round}")
    # drand's definition of a round's randomness. Not a proof of who signed (that is the
    # BLS check we do not make), but a value somebody made up would not pass it.
    if hashlib.sha256(bytes.fromhex(first.signature)).hexdigest() != first.randomness:
        raise DrandError(f"round {round_number}: the randomness is not the hash of the signature")
    return first


def round_url(relay: str, chain_hash: str, round_number: int) -> str:
    return f"{relay}/{chain_hash}/public/{round_number}"


def seed_from(commit: str, randomness: str) -> int:
    """The seed of the test set: bound to the frozen code and to the round."""
    digest = hashlib.sha256(f"{commit}:{randomness}".encode()).digest()
    return int.from_bytes(digest[:8], "big")


def _beacon(body: bytes, relay: str) -> Beacon:
    answer = _json(body, f"{relay}: round")
    try:
        return Beacon(int(answer["round"]), str(answer["randomness"]), str(answer["signature"]))
    except KeyError as error:
        raise DrandError(f"{relay}: no {error} in its answer") from error


def _json(body: bytes, what: str) -> dict[str, Any]:
    try:
        answer = json.loads(body)
    except ValueError as error:
        raise DrandError(f"{what}: not JSON ({body[:60]!r})") from error
    if not isinstance(answer, dict):
        raise DrandError(f"{what}: not an object")
    return answer


def record(commit: str, round_number: int, get: Get = http_get) -> dict[str, Any]:
    """Everything needed to check the test seed later, as it goes into test_set/."""
    chain = chain_info(get)
    found = beacon(round_number, get)
    return {
        "chain": "quicknet",
        "chain_hash": chain.hash,
        "round": found.round,
        "round_time": chain.time_of(found.round).isoformat(),
        "randomness": found.randomness,
        "signature": found.signature,
        "relays": [round_url(relay, chain.hash, found.round) for relay in RELAYS],
        "freeze_commit": commit,
        "seed_is": 'the first 8 bytes of sha256(freeze_commit + ":" + randomness), as an integer',
        "test_seed": seed_from(commit, found.randomness),
        "check_with": f"curl {round_url(RELAYS[0], chain.hash, found.round)}",
    }


def main(argv: list[str] | None = None, get: Get = http_get, now: datetime | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m ocpp_ops.eval.drand", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    ahead = commands.add_parser("round", help="the round to name in the freeze commit")
    ahead.add_argument("--minutes", type=float, default=90, help="how far ahead (at least 60)")
    seed = commands.add_parser("seed", help="fetch a round and write the test seed's record")
    seed.add_argument("--round", type=int, required=True)
    seed.add_argument("--commit", required=True, help="the freeze commit's full hash")
    seed.add_argument("--out", type=Path, default=Path("test_set/drand.json"))
    args = parser.parse_args(argv)
    try:
        if args.command == "round":
            print(_round_ahead(chain_info(get), now or datetime.now(UTC), args.minutes))
        else:
            document = record(args.commit, args.round, get)
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
            print(f"round {document['round']} ({document['round_time']}): test seed "
                  f"{document['test_seed']}, recorded in {args.out}")  # fmt: skip
    except DrandError as error:
        sys.exit(f"drand: {error}")


def _round_ahead(chain: Chain, now: datetime, minutes: float) -> str:
    if timedelta(minutes=minutes) < AHEAD:
        raise DrandError("the round must be at least 60 minutes ahead of the freeze")
    number = chain.round_at(now + timedelta(minutes=minutes))
    return (
        f"drand quicknet round {number}, published at {chain.time_of(number).isoformat()} "
        f"(chain {chain.hash})"
    )


if __name__ == "__main__":
    main()
