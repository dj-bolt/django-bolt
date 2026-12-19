"""Check delivery from the database reactor to an ordinary asyncio loop."""

from __future__ import annotations

import asyncio
import threading

from django_bolt import _orm_runtime


class _Loop(asyncio.SelectorEventLoop):
    def __init__(self):
        super().__init__()
        self.wakes = 0

    def call_soon_threadsafe(self, *args, **kwargs):
        self.wakes += 1
        return super().call_soon_threadsafe(*args, **kwargs)


def test_replies_share_a_wakeup_and_run_on_the_loop_in_order():
    loop = _Loop()
    try:
        # Connections on the same loop share its wakeup.
        schedules = [_orm_runtime.scheduler(loop) for _ in range(4)]
        replies = []
        failures = []
        loop.set_exception_handler(lambda _, info: failures.append(info["exception"]))

        def receive(token, rows, seconds):
            if token == 3:
                raise ValueError("one callback failed")
            if token == 5:
                raise asyncio.CancelledError("another callback was cancelled")
            replies.append((token, threading.get_ident()))

        def send():
            for token in range(8):
                schedules[token % len(schedules)](receive, token, None, None)

        for i in (1, 2):
            reactor = threading.Thread(target=send)
            reactor.start()
            reactor.join()
            loop.run_until_complete(asyncio.sleep(0))
            assert [str(error) for error in failures] == ["one callback failed", "another callback was cancelled"] * i
            assert replies == [(token, threading.get_ident()) for token in range(8) if token not in (3, 5)] * i
            assert loop.wakes == i
    finally:

        async def stop():
            _orm_runtime.close_loop_connections()
            await asyncio.sleep(0)

        loop.run_until_complete(stop())
        loop.close()
