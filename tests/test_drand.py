"""The test set's seed from a public randomness beacon (eval/drand.py). No network here:
the answers are files, recorded from the two relays on 2026-12-04."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ocpp_ops.eval import drand
from ocpp_ops.eval.drand import QUICKNET, RELAYS, Chain, DrandError

DATA = Path(__file__).parent / "data" / "drand"
ROUND = 34536862
RANDOMNESS = "00a872b7712772f10986163b51327a829dbb83eb73df3e369a6750c1ebb4708f"
COMMIT = "0123456789abcdef0123456789abcdef01234567"


def _recorded(url: str) -> bytes:
    """What the relays answered, from the files. Anything else is a round not out yet."""
    relay = url.split("/")[2]
    if url.endswith("/info"):
        return (DATA / "info.json").read_bytes()
    if url.endswith(f"/public/{ROUND}"):
        return (DATA / f"round-{ROUND}-{relay}.json").read_bytes()
    raise DrandError(f"{url}: HTTP 425 (Requested future beacon)")


def test_the_chain_says_how_rounds_and_times_go_together() -> None:
    """Read from /info, not written here: genesis and period. The latest round was fetched
    at 1796413952 (Unix time): the formula gives that round, and its time is before."""
    chain = drand.chain_info(_recorded)
    assert (chain.hash, chain.genesis_time, chain.period) == (QUICKNET, 1692803367, 3)
    fetched = datetime.fromtimestamp(1796413952, UTC)
    assert chain.round_at(fetched) == ROUND
    published = chain.time_of(ROUND)
    assert timedelta(0) <= fetched - published < timedelta(seconds=3)
    # A round lasts from its time to just before the next one's.
    assert chain.round_at(published) == ROUND
    assert chain.round_at(published - timedelta(seconds=1)) == ROUND - 1
    assert chain.round_at(published + timedelta(seconds=3)) == ROUND + 1


def test_a_round_is_what_both_relays_say() -> None:
    """The two relays write the same values in another order: it is the values that are
    compared, and the randomness must be the SHA-256 of the signature."""
    one, other = (
        (DATA / f"round-{ROUND}-{relay.split('/')[2]}.json").read_bytes() for relay in RELAYS
    )
    assert one != other and json.loads(one) == json.loads(other)
    found = drand.beacon(ROUND, _recorded)
    assert (found.round, found.randomness) == (ROUND, RANDOMNESS)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"randomness": "ff" * 32}, "the relays disagree"),
        ({"round": ROUND + 1}, "the relays disagree"),
        ({"signature": "00" * 48}, "the relays disagree"),
    ],
)
def test_relays_that_disagree_are_not_believed(change: dict[str, object], message: str) -> None:
    def second_relay_differs(url: str) -> bytes:
        body = json.loads(_recorded(url))
        if RELAYS[1] in url and not url.endswith("/info"):
            body |= change
        return json.dumps(body).encode()

    with pytest.raises(DrandError, match=message):
        drand.beacon(ROUND, second_relay_differs)


def test_a_made_up_value_that_both_relays_serve_is_still_refused() -> None:
    def made_up(url: str) -> bytes:
        return json.dumps({**json.loads(_recorded(url)), "randomness": "ab" * 32}).encode()

    with pytest.raises(DrandError, match="not the hash of the signature"):
        drand.beacon(ROUND, made_up)


def test_another_round_than_the_one_asked_for_is_refused() -> None:
    def always_the_same(url: str) -> bytes:
        return _recorded(url.rsplit("/", 1)[0] + f"/{ROUND}")

    with pytest.raises(DrandError, match=f"asked for round {ROUND + 5}, got round {ROUND}"):
        drand.beacon(ROUND + 5, always_the_same)


def test_a_round_that_is_not_out_yet_cannot_be_fetched() -> None:
    with pytest.raises(DrandError, match="future beacon"):
        drand.beacon(ROUND + 1000, _recorded)


def test_a_relay_that_answers_for_another_chain_or_with_nonsense() -> None:
    with pytest.raises(DrandError, match="another chain"):
        drand.chain_info(_recorded, chain_hash="00" * 32)
    with pytest.raises(DrandError, match="not JSON"):
        drand.chain_info(lambda url: b"<html>busy</html>")


def test_the_seed_belongs_to_the_frozen_code_and_to_the_round() -> None:
    seed = drand.seed_from(COMMIT, RANDOMNESS)
    assert seed == drand.seed_from(COMMIT, RANDOMNESS) and 0 <= seed < 2**64
    assert seed != drand.seed_from(COMMIT.replace("0", "1", 1), RANDOMNESS)  # another commit
    assert seed != drand.seed_from(COMMIT, "ff" * 32)  # another round


def test_the_record_says_everything_needed_to_check_the_seed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "test_set" / "drand.json"
    arguments = ["seed", "--round", str(ROUND), "--commit", COMMIT, "--out", str(out)]
    drand.main(arguments, get=_recorded)

    record = json.loads(out.read_text())
    assert record["chain_hash"] == QUICKNET and record["round"] == ROUND
    assert record["round_time"] == "2026-12-04T19:52:30+00:00"
    assert (record["randomness"], len(record["signature"])) == (RANDOMNESS, 96)
    assert record["relays"] == [
        f"https://api.drand.sh/{QUICKNET}/public/{ROUND}",
        f"https://drand.cloudflare.com/{QUICKNET}/public/{ROUND}",
    ]
    assert record["freeze_commit"] == COMMIT
    assert record["test_seed"] == drand.seed_from(COMMIT, RANDOMNESS)
    assert record["check_with"] == f"curl https://api.drand.sh/{QUICKNET}/public/{ROUND}"
    assert f"round {ROUND}" in capsys.readouterr().out


def test_the_round_named_at_the_freeze_is_at_least_an_hour_ahead(
    capsys: pytest.CaptureFixture[str],
) -> None:
    now = Chain(QUICKNET, 1692803367, 3).time_of(ROUND)
    drand.main(["round", "--minutes", "90"], get=_recorded, now=now)
    named = capsys.readouterr().out
    ahead = ROUND + 90 * 60 // 3
    assert f"drand quicknet round {ahead}, published at" in named and QUICKNET in named
    with pytest.raises(SystemExit, match="at least 60 minutes ahead"):
        drand.main(["round", "--minutes", "30"], get=_recorded, now=now)
