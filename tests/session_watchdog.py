"""A session-level watchdog: if the whole test run takes longer than a limit, print every
thread's stack and exit, instead of hanging until the CI job's cap kills it silently.

pytest-timeout (per test) and pytest's own faulthandler_timeout both cancel their timer as
soon as a test fails (pytest_exception_interact), so a teardown after a failure runs with no
timeout at all. This timer is ours: nothing cancels it before the session ends.

Like pytest-timeout's "thread" method: a daemon timer thread suspends pytest's output
capture (or the stacks would go into the capture file), dumps, and exits the process.
"""

import faulthandler
import os
import sys
import threading

import pytest

# The suite takes about 1-2 min; the CI job is capped at 15 min.
DEFAULT_LIMIT_S = 600.0
_TIMER = pytest.StashKey[threading.Timer]()


def _limit() -> float:
    return float(os.environ.get("SESSION_WATCHDOG_SECONDS", DEFAULT_LIMIT_S))


def pytest_sessionstart(session: pytest.Session) -> None:
    limit = _limit()
    capture = session.config.pluginmanager.getplugin("capturemanager")

    def expire() -> None:
        if capture is not None:
            capture.suspend_global_capture(in_=True)
        sys.stderr.write(f"\n+++ session watchdog: the run took over {limit:g} s +++\n")
        sys.stderr.flush()
        faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
        sys.stderr.flush()
        os._exit(1)

    timer = threading.Timer(limit, expire)
    timer.daemon = True
    timer.start()
    session.config.stash[_TIMER] = timer


def pytest_sessionfinish(session: pytest.Session) -> None:
    timer = session.config.stash.get(_TIMER, None)
    if timer is not None:
        timer.cancel()
