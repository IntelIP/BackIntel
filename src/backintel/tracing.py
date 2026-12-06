"""Operator-facing links for BackIntel root runs."""

import asyncio

from langsmith import utils
from langsmith.run_trees import RunTree


def _link(run: RunTree, status: str, *, url: str | None = None) -> dict:
    return {"trace_id": str(run.id), "project": run.session_name, "url": url, "status": status}


def trace_link(run: RunTree) -> dict:
    try:
        if utils.tracing_is_enabled() is True:
            return _link(run, "linked", url=run.get_url())
        return _link(run, "tracing_disabled")
    except Exception as error:
        return {**_link(run, "url_unavailable"), "error_type": type(error).__name__}


async def trace_link_async(run: RunTree) -> dict:
    try:
        async with asyncio.timeout(10):
            return await asyncio.to_thread(trace_link, run)
    except Exception as error:
        return {**_link(run, "url_unavailable"), "error_type": type(error).__name__}


def cancelled_trace_link(run: RunTree) -> dict:
    return {**_link(run, "url_unavailable"), "error_type": "cancelled"}
