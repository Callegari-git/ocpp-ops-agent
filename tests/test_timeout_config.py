"""The per-test timeout (pytest-timeout) is on, and a hung test fails clearly."""

from pathlib import Path

import pytest

pytest_plugins = ["pytester"]


def test_global_timeout_is_configured(pytestconfig: pytest.Config) -> None:
    assert pytestconfig.getini("timeout") == "30"
    assert pytestconfig.getini("timeout_method") == "signal"


def test_a_hung_async_test_fails_and_the_run_goes_on(pytester: pytest.Pytester) -> None:
    """The kind of hang we have had: a task stuck after swallowing its cancellation.
    It must fail with pytest-timeout's message, and the next test must still run."""
    pytester.makepyfile(
        """
        import asyncio
        from contextlib import suppress

        async def test_stuck_task():
            async def stubborn():
                with suppress(asyncio.CancelledError):
                    await asyncio.Event().wait()
                await asyncio.Event().wait()

            task = asyncio.create_task(stubborn())
            await asyncio.sleep(0)
            task.cancel()
            await task

        async def test_after():
            pass
        """
    )
    result = pytester.runpytest_subprocess(
        "-p",
        "no:cacheprovider",
        "-o",
        "asyncio_mode=auto",
        "-o",
        "asyncio_default_fixture_loop_scope=function",
        "--timeout=1",
        "--timeout-method=signal",
    )
    result.assert_outcomes(failed=1, passed=1)
    result.stdout.fnmatch_lines(
        [
            "E * Failed: Timeout (>1.0s) from pytest-timeout.",
            "FAILED *::test_stuck_task*",
        ]
    )


def test_a_csms_left_blocked_after_a_failure_does_not_hang_the_run(
    pytester: pytest.Pytester,
) -> None:
    """pytest-timeout cancels its timer as soon as a test fails (pytest_exception_interact,
    pytest-timeout 2.4), so a teardown after a failure runs with no timeout. A CSMS whose
    connection handler the test left blocked made its fixture's teardown wait forever: the
    server waits for its handlers. The fixture must give up after a bound, loudly."""
    pytester.makepyfile(
        """
        import asyncio

        import ocpp.charge_point
        import pytest
        from websockets.asyncio.client import connect

        from fakes import running_csms
        from ocpp_ops.virtual_time import FakeClock

        @pytest.fixture
        async def csms(tmp_path):
            async with running_csms(FakeClock(), tmp_path / "log.jsonl") as harness:
                yield harness

        async def test_fails_while_a_handler_is_blocked(csms, monkeypatch):
            async def blocked(message, ocpp_version):
                await asyncio.Event().wait()

            monkeypatch.setattr(ocpp.charge_point, "validate_payload", blocked)
            async with connect(f"{csms.url}/CP_1", subprotocols=["ocpp1.6"]) as websocket:
                await websocket.send('[2, "a", "Heartbeat", {}]')
                await asyncio.sleep(0.2)  # the CSMS's handler is now stuck on it
            assert False, "the test fails, the handler is still blocked"
        """
    )
    result = pytester.runpytest_subprocess(
        "-p",
        "no:cacheprovider",
        "-o",
        "asyncio_mode=auto",
        "-o",
        "asyncio_default_fixture_loop_scope=function",
        "-o",
        f"pythonpath={Path(__file__).parent}",
        timeout=30,  # hung: pytester fails this test instead of hanging the whole run
    )
    result.assert_outcomes(failed=1, errors=1)
    result.stdout.fnmatch_lines(["*the CSMS still had a connection handler running*"])


def test_the_session_watchdog_dumps_stacks_and_exits(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whatever hangs, even where no per-test timeout reaches, the run ends with every
    thread's stack in the log."""
    monkeypatch.setenv("SESSION_WATCHDOG_SECONDS", "1")
    pytester.makepyfile(
        """
        import time

        def test_never_ends():
            time.sleep(60)
        """
    )
    result = pytester.runpytest_subprocess(
        "-p",
        "no:cacheprovider",
        "-p",
        "no:timeout",  # nothing else stops it
        "-p",
        "session_watchdog",
        "-o",
        f"pythonpath={Path(__file__).parent}",
        timeout=30,
    )
    result.stderr.fnmatch_lines(["*session watchdog: the run took over 1 s*", "*test_never_ends*"])
    assert result.ret != 0
