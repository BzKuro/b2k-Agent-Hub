"""Adapters for synchronous Hub operations called by async endpoints."""
import asyncio
from functools import wraps


def offload(func):
    """Run a whole operation, including connection open/commit/close, on one thread."""
    @wraps(func)
    async def run(*args, **kwargs):
        return await asyncio.to_thread(func, *args, **kwargs)
    return run
