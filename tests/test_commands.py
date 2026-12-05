"""Outbound commands (CSMS -> charger) against a fake charger over a real WebSocket."""

import asyncio
import itertools
import json
from pathlib import Path
from typing import Any

import pytest
from ocpp.v16.enums import AvailabilityType, ConfigurationStatus, ResetStatus, ResetType
from websockets.asyncio.client import connect

from fakes import (
    OCPP16,
    CsmsHarness,
    fake_charger,
    hold_validation,
    running_csms,
    wait_until,
)
from ocpp_ops.csms.commands import (
    ChargerCallError,
    ChargerNotConnectedError,
    CommandTimeoutError,
)
from ocpp_ops.csms.handlers import CsmsChargePoint
from ocpp_ops.csms.registry import ChargerState, ConfigurationKey
from ocpp_ops.message_log import LogRecord, read_log
from ocpp_ops.virtual_time import FakeClock


def _charger(csms: CsmsHarness, charger_id: str = "CP_1") -> ChargerState:
    charger = csms.registry.get(charger_id)
    assert charger is not None, f"{charger_id} not in registry"
    return charger


# --- GetConfiguration -------------------------------------------------------------


async def test_get_all_configuration(csms: CsmsHarness) -> None:
    async with fake_charger(csms.url) as cp:
        await cp.boot()

        result = await csms.central_system.get_configuration("CP_1")

        assert {item.key: item.value for item in result.configuration} == cp.config
        assert result.unknown_keys == []


async def test_get_selected_configuration_with_unknown_key(csms: CsmsHarness) -> None:
    async with fake_charger(csms.url) as cp:
        await cp.boot()

        result = await csms.central_system.get_configuration(
            "CP_1", ["NumberOfConnectors", "NoSuchKey"]
        )

        assert result.configuration == [
            ConfigurationKey(key="NumberOfConnectors", readonly=True, value="2")
        ]
        assert result.unknown_keys == ["NoSuchKey"]


async def test_get_configuration_updates_known_config(csms: CsmsHarness) -> None:
    async with fake_charger(csms.url) as cp:
        await cp.boot()
        await csms.central_system.get_configuration("CP_1")
        assert set(_charger(csms).known_config) == set(cp.config)

        # The charger no longer knows a key: the next read forgets it.
        del cp.config["WebSocketPingInterval"]
        await csms.central_system.get_configuration("CP_1", ["WebSocketPingInterval"])

        known_config = _charger(csms).known_config
        assert "WebSocketPingInterval" not in known_config
        assert known_config["HeartbeatInterval"].value == "60"
        assert known_config["NumberOfConnectors"].readonly


# --- ChangeConfiguration ----------------------------------------------------------


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("HeartbeatInterval", ConfigurationStatus.accepted),
        ("NumberOfConnectors", ConfigurationStatus.rejected),
        ("WebSocketPingInterval", ConfigurationStatus.reboot_required),
        ("NoSuchKey", ConfigurationStatus.not_supported),
    ],
)
async def test_change_configuration_returns_and_records_answer(
    csms: CsmsHarness, key: str, expected: ConfigurationStatus
) -> None:
    async with fake_charger(csms.url) as cp:
        await cp.boot()

        result = await csms.central_system.change_configuration("CP_1", key, "30")

        assert (result.key, result.value, result.status) == (key, "30", expected)
        change = _charger(csms).config_changes[key]
        assert (change.value, change.status, change.at) == ("30", expected, csms.clock())


async def test_accepted_change_does_not_touch_known_config(csms: CsmsHarness) -> None:
    async with fake_charger(csms.url) as cp:
        await cp.boot()
        await csms.central_system.get_configuration("CP_1", ["HeartbeatInterval"])

        await csms.central_system.change_configuration("CP_1", "HeartbeatInterval", "30")
        # known_config is what the charger last *reported*, not what we asked for.
        assert _charger(csms).known_config["HeartbeatInterval"].value == "60"

        await csms.central_system.get_configuration("CP_1", ["HeartbeatInterval"])
        assert _charger(csms).known_config["HeartbeatInterval"].value == "30"


# --- Reset ------------------------------------------------------------------------


@pytest.mark.parametrize("reset_type", [ResetType.soft, ResetType.hard])
async def test_reset(csms: CsmsHarness, reset_type: ResetType) -> None:
    async with fake_charger(csms.url) as cp:
        await cp.boot()

        result = await csms.central_system.reset("CP_1", reset_type)

        assert (result.type, result.status) == (reset_type, ResetStatus.accepted)
        assert cp.resets == [reset_type.value]


# --- ChangeAvailability ----------------------------------------------------------
# Answers of the real virtual charger: test_reset_and_availability.py.


async def test_change_availability_with_a_charger_lacking_it_raises(csms: CsmsHarness) -> None:
    """The fake charger has no ChangeAvailability handler: ocpp answers NotImplemented."""
    async with fake_charger(csms.url) as cp:
        await cp.boot()

        with pytest.raises(ChargerCallError) as failed:
            await csms.central_system.change_availability("CP_1", 1, AvailabilityType.inoperative)

        assert (failed.value.action, failed.value.error_code) == (
            "ChangeAvailability",
            "NotImplemented",
        )


async def test_change_availability_to_an_unknown_charger_raises(csms: CsmsHarness) -> None:
    with pytest.raises(ChargerNotConnectedError):
        await csms.central_system.change_availability("CP_404", 0, AvailabilityType.operative)


# --- Errors -----------------------------------------------------------------------


async def test_unknown_charger_raises(csms: CsmsHarness) -> None:
    with pytest.raises(ChargerNotConnectedError, match="'CP_404' is not connected"):
        await csms.central_system.reset("CP_404", ResetType.soft)


async def test_disconnected_charger_raises(csms: CsmsHarness) -> None:
    async with fake_charger(csms.url) as cp:
        await cp.boot()
        await cp.websocket.close()
    await wait_until(lambda: not _charger(csms).connected)

    with pytest.raises(ChargerNotConnectedError):
        await csms.central_system.get_configuration("CP_1")


async def test_silent_charger_times_out(csms: CsmsHarness) -> None:
    async with fake_charger(csms.url) as cp:
        await cp.boot()
        cp.mode = "silent"

        with pytest.raises(CommandTimeoutError) as timed_out:
            await csms.central_system.get_configuration("CP_1")

        assert (timed_out.value.charger_id, timed_out.value.action) == ("CP_1", "GetConfiguration")
        assert "HeartbeatInterval" not in _charger(csms).known_config


async def test_call_error_from_charger_raises(csms: CsmsHarness) -> None:
    async with fake_charger(csms.url) as cp:
        await cp.boot()
        cp.mode = "error"

        with pytest.raises(ChargerCallError) as failed:
            await csms.central_system.change_configuration("CP_1", "HeartbeatInterval", "30")

        assert failed.value.error_code == "InternalError"
        assert "HeartbeatInterval" not in _charger(csms).config_changes


async def test_commands_go_to_the_newest_connection(csms: CsmsHarness) -> None:
    async with fake_charger(csms.url, "CP_1") as old, fake_charger(csms.url, "CP_1") as new:
        await old.boot()
        await new.boot()

        await csms.central_system.reset("CP_1", ResetType.soft)
        assert (old.resets, new.resets) == ([], ["Soft"])

        await old.websocket.close()
        await wait_until(lambda: len(csms.registry.disconnect_calls) == 1)
        await csms.central_system.reset("CP_1", ResetType.hard)
        assert new.resets == ["Soft", "Hard"]


async def test_command_cancelled_as_the_answer_arrives_raises_cancelled(
    csms: CsmsHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On Python 3.11, ocpp's call() could return the answer of a cancelled command:
    its wait_for swallowed the cancellation of the task awaiting it (CPython gh-86296).
    ocpp's call() now runs in a task of its own (timed_calls.py), and the command waits in
    asyncio.wait, which never swallows. Recreated on every version: the command is
    cancelled just as the answer arrives, and must still raise."""
    original_call = CsmsChargePoint.call

    async def call_cancelling_the_command(
        self: CsmsChargePoint, payload: Any, *args: Any, **kwargs: Any
    ) -> Any:
        response = await original_call(self, payload, *args, **kwargs)
        command.cancel()  # the answer is here, and the command is cancelled at once
        return response

    async with fake_charger(csms.url) as cp:
        await cp.boot()
        monkeypatch.setattr(CsmsChargePoint, "call", call_cancelling_the_command)
        command = asyncio.create_task(csms.central_system.get_configuration("CP_1"))
        with pytest.raises(asyncio.CancelledError):
            await command


# --- Order of commands on the wire -------------------------------------------------


async def test_concurrent_commands_go_out_in_request_order(
    csms: CsmsHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two commands to one charger at once (the week-3 agent may do this): the one asked
    first goes out first, even when its payload takes longer to validate."""
    async with fake_charger(csms.url) as cp:
        await cp.boot()
        hold_validation(
            monkeypatch, lambda c: c.action == "GetConfiguration", lambda: asyncio.sleep(0.05)
        )

        await asyncio.gather(
            csms.central_system.get_configuration("CP_1", ["HeartbeatInterval"]),
            csms.central_system.change_configuration("CP_1", "HeartbeatInterval", "30"),
        )

    records = [
        LogRecord.model_validate_json(line) for line in csms.log_path.read_text().splitlines()
    ]
    sent = [r.action for r in records if r.direction == "out" and r.message_type == "CALL"]
    assert sent == ["GetConfiguration", "ChangeConfiguration"]


# --- A charger that answers, then closes at once -------------------------------------


async def test_an_answer_sent_just_before_a_close_is_not_lost(
    csms: CsmsHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The charger answers our Reset and closes at once (it reboots), while the CSMS is
    still answering one of the charger's own CALLs. That answer cannot be sent any more;
    the Reset answer, already received, must still be read.

    Deterministic: the CSMS's validation of the Heartbeat is held until the charger has
    answered and the close handshake is over (close() returns once the CSMS echoed it)."""
    gate = asyncio.Event()
    hold_validation(monkeypatch, lambda c: c.action == "Heartbeat", gate.wait)
    async with connect(f"{csms.url}/CP_1", subprotocols=[OCPP16]) as websocket:
        await wait_until(lambda: csms.registry.get("CP_1") is not None)
        reset = asyncio.create_task(csms.central_system.reset("CP_1", ResetType.soft))
        message_type, reset_id, action, _ = json.loads(await websocket.recv())
        assert (message_type, action) == (2, "Reset")

        await websocket.send(json.dumps([2, "hb-1", "Heartbeat", {}]))
        await websocket.send(json.dumps([3, reset_id, {"status": "Accepted"}]))
        await websocket.close()
    gate.set()

    result = await reset
    assert result.status == ResetStatus.accepted
    records = [
        LogRecord.model_validate_json(line) for line in csms.log_path.read_text().splitlines()
    ]
    answer = [r for r in records if r.message_id == reset_id and r.direction == "in"]
    assert [(r.message_type, r.action) for r in answer] == [("CALLRESULT", "Reset")]
    # Our answer to the Heartbeat never left, and the log says so.
    heartbeat = [(r.direction, r.message_type, r.action) for r in records
                 if r.message_id == "hb-1"]  # fmt: skip
    assert heartbeat == [
        ("in", "CALL", "Heartbeat"),
        ("out", "CALLRESULT", "Heartbeat"),
        ("out", "SEND_FAILED", "Heartbeat"),
    ]
    assert records[-1].message_type == "DISCONNECTED"
    assert records[-1].payload["reason"] == "clean"  # the charger's own close, not an error


# --- Command ids -------------------------------------------------------------------

_LOG_NUMBERS = itertools.count()


async def _command_ids(
    tmp_path: Path, seed: int | None, sent_to: list[str], reconnect_after: int | None = None
) -> dict[str, list[str]]:
    """A CSMS with this seed sends one GetConfiguration to each charger of `sent_to`, in
    that order. Returns the message ids it used, per charger, read from its log.
    `reconnect_after`: CP_1 drops its connection and comes back after that many commands."""
    path = tmp_path / f"csms-{next(_LOG_NUMBERS)}.jsonl"  # one log per CSMS
    split = len(sent_to) if reconnect_after is None else reconnect_after
    async with (
        running_csms(FakeClock(), path, command_id_seed=seed) as csms,
        fake_charger(csms.url, "CP_2") as cp_2,
    ):
        await cp_2.boot()
        for batch in (sent_to[:split], sent_to[split:]):  # CP_1 connects anew for each
            async with fake_charger(csms.url, "CP_1") as cp_1:
                await cp_1.boot()
                for charger_id in batch:
                    await csms.central_system.get_configuration(charger_id)
            await wait_until(lambda: not _charger(csms, "CP_1").connected)
    ids: dict[str, list[str]] = {"CP_1": [], "CP_2": []}
    for record in read_log(path):
        if (record.direction, record.message_type) == ("out", "CALL"):
            assert record.message_id is not None
            ids[record.charger_id].append(record.message_id)
    return ids


async def test_the_same_seed_gives_the_same_command_ids(tmp_path: Path) -> None:
    """The CSMS's own message ids are part of a seeded run, like the chargers'."""
    one = await _command_ids(tmp_path, 7, ["CP_1", "CP_1", "CP_2"])
    again = await _command_ids(tmp_path, 7, ["CP_1", "CP_1", "CP_2"])
    other_seed = await _command_ids(tmp_path, 8, ["CP_1", "CP_1", "CP_2"])

    assert one == again
    everything = one["CP_1"] + one["CP_2"]
    assert len(set(everything)) == 3  # no id used twice, across chargers either
    assert set(everything).isdisjoint(other_seed["CP_1"] + other_seed["CP_2"])


async def test_command_ids_of_a_charger_do_not_depend_on_the_other_chargers(
    tmp_path: Path,
) -> None:
    """One id stream per charger: commands to CP_2 in between shift nothing for CP_1."""
    alone = await _command_ids(tmp_path, 7, ["CP_1", "CP_1", "CP_1"])
    mixed = await _command_ids(tmp_path, 7, ["CP_2", "CP_1", "CP_2", "CP_1", "CP_2", "CP_1"])

    assert mixed["CP_1"] == alone["CP_1"]


async def test_command_ids_are_not_used_again_after_a_reconnect(tmp_path: Path) -> None:
    """The stream belongs to the charger, not to a connection: the evaluation matches a
    command and its SEND_FAILED line by id over the whole log."""
    straight = await _command_ids(tmp_path, 7, ["CP_1", "CP_1"])
    reconnected = await _command_ids(tmp_path, 7, ["CP_1", "CP_1"], reconnect_after=1)

    assert reconnected["CP_1"] == straight["CP_1"]
    assert len(set(reconnected["CP_1"])) == 2


async def test_without_a_seed_command_ids_are_random(tmp_path: Path) -> None:
    """A CSMS for real chargers (no seed) must not send the same ids after a restart."""
    one = await _command_ids(tmp_path, None, ["CP_1"])
    again = await _command_ids(tmp_path, None, ["CP_1"])

    assert one["CP_1"] != again["CP_1"]
