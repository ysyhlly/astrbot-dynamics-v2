"""Coalesce identical source requests within a service and event loop."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from functools import wraps
from typing import Any


class Flights:
    def __init__(self, limit: int = 64):
        self.limit = limit
        self.tasks: dict[tuple, asyncio.Task] = {}

    async def run(self, key: tuple, factory, *, copy_result: bool = True):
        task = self.tasks.get(key)
        if task is None:
            if len(self.tasks) >= self.limit:
                # Preserve the normal request contract without growing the registry.
                return await factory()
            task = asyncio.create_task(factory())
            self.tasks[key] = task

            def finished(done):
                self.tasks.pop(key, None)
                if not done.cancelled():
                    done.exception()  # The last waiter may have been cancelled.

            task.add_done_callback(finished)
        result = await asyncio.shield(task)
        return deepcopy(result) if copy_result else result

    async def close(self):
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def singleflight(method):
    @wraps(method)
    async def wrapped(self, *args: Any, **kwargs: Any):
        key = (asyncio.get_running_loop(), method, args, tuple(sorted(kwargs.items())))
        return await self._flights.run(key, lambda: method(self, *args, **kwargs))

    return wrapped
