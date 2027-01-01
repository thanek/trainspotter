from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, ParamSpec, TypeVar

P = ParamSpec("P")
T = TypeVar("T")

# SQLite releases the GIL on every row, so parallel threads slow each other down instead of sharing work.
_single_lane = ThreadPoolExecutor(max_workers=1, thread_name_prefix="compute")


async def compute(fn: Callable[P, T], *args: P.args) -> T:
    return await asyncio.get_running_loop().run_in_executor(_single_lane, fn, *args)
