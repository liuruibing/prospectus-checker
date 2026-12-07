from __future__ import annotations

import asyncio
import atexit
import gc
import logging
import multiprocessing
import os
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from functools import partial

import pymupdf as fitz

logger = logging.getLogger(__name__)

_pool: ProcessPoolExecutor | None = None
_in_flight: int = 0
_completed_tasks: int = 0


def _run_and_shrink(function, args):
    try:
        return function(*args)
    finally:
        fitz.TOOLS.store_shrink(100)
        gc.collect()


def _get_pdf_pool() -> ProcessPoolExecutor:
    global _pool, _completed_tasks
    if _pool is None:
        _pool = ProcessPoolExecutor(
            max_workers=max(1, int(os.getenv("PROSPECTUS_PDF_WORKERS", "2"))),
            mp_context=multiprocessing.get_context("spawn"),
        )
        _completed_tasks = 0
    return _pool


def shutdown_pdf_pool(target_pool: ProcessPoolExecutor | None = None) -> None:
    global _pool, _completed_tasks
    if target_pool is not None and _pool is not target_pool:
        return
    pool = _pool
    _pool = None
    _completed_tasks = 0
    if pool is None:
        return
    try:
        processes = list((getattr(pool, "_processes", None) or {}).values())
        pool.shutdown(wait=False, cancel_futures=True)
        for proc in processes:
            if proc.is_alive():
                proc.terminate()
    except Exception:
        pass


atexit.register(shutdown_pdf_pool)


async def run_pdf(function, *args):
    """PyMuPDF work must not run concurrently in threads within one process."""
    global _in_flight, _completed_tasks
    timeout_seconds = max(0.05, float(os.getenv("PROSPECTUS_PDF_TIMEOUT_SECONDS", "180")))
    max_tasks = max(1, int(os.getenv("PROSPECTUS_PDF_MAX_TASKS", "8")))
    task_name = getattr(function, "__name__", "pdf_task")

    for attempt in range(2):
        pool = _get_pdf_pool()
        _in_flight += 1
        succeeded = False
        try:
            result = await asyncio.wait_for(
                asyncio.get_running_loop().run_in_executor(pool, partial(_run_and_shrink, function, args)),
                timeout=timeout_seconds,
            )
            succeeded = True
            return result
        except (BrokenProcessPool, asyncio.TimeoutError) as exc:
            logger.warning(
                "PDF worker failure on attempt %d for %s (%s); resetting pool",
                attempt + 1,
                task_name,
                type(exc).__name__,
            )
            shutdown_pdf_pool(pool)
            if attempt == 0:
                continue
            if isinstance(exc, asyncio.TimeoutError):
                raise RuntimeError(f"PDF_WORKER_TIMEOUT: {task_name} exceeded {timeout_seconds:g}s") from exc
            raise
        finally:
            _in_flight = max(0, _in_flight - 1)
            if succeeded and _pool is pool:
                _completed_tasks += 1
                if _in_flight == 0 and _completed_tasks >= max_tasks:
                    shutdown_pdf_pool(pool)
