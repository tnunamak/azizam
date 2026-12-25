"""When a client is told to ask again for a result that is still being made."""

import pytest

from gateway.job_times import POLL_MAX_S, POLL_MIN_S, POLL_S, ask_again_after_s


@pytest.mark.parametrize(("typical", "started", "now", "wait"), [
    (60, None, 1000, 60),                       # waiting: the whole usual time
    (60, 980, 1000, 40),                        # being made: what is left of it
    (60, 942, 1000, POLL_MIN_S),                # nearly done
    (60, 900, 1000, POLL_S),                    # longer than usual: no estimate left
    (900, 1000, 1000, POLL_MAX_S),
    (60, 1010, 1000, 60),                       # a clock that stepped back
    (None, 990, 1000, POLL_S), (0, 990, 1000, POLL_S), ("60", 990, 1000, POLL_S), (float("nan"), 990, 1000, POLL_S),
])
def test_ask_again_after(typical, started, now, wait):
    assert ask_again_after_s(typical, started, now) == wait
