import asyncio
import time

from tests.support.virtual_loop import run_virtual


def test_worker_thread_finishes_before_virtual_timeout():
    def delayed():
        time.sleep(0.2)
        return "done"

    async def go():
        async with asyncio.timeout(10):
            assert await asyncio.to_thread(delayed) == "done"
        assert asyncio.get_running_loop().time() == 0

    run_virtual(go())
