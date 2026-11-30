from __future__ import annotations

import asyncio
import atexit
import gc
import multiprocessing
import os
from concurrent.futures import ProcessPoolExecutor
from functools import partial

import pymupdf as fitz

_pool: ProcessPoolExecutor | None = None


def _run_and_shrink(function, args):
    try:
        return function(*args)
    finally:
        fitz.TOOLS.store_shrink(100)
        gc.collect()


def shutdown_pdf_pool() -> None:
    global _pool
    pool = _pool
    _pool = None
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
    global _pool
    if _pool is None:
        _pool = ProcessPoolExecutor(
            max_workers=max(1, int(os.getenv("PROSPECTUS_PDF_WORKERS", "2"))),
            mp_context=multiprocessing.get_context("spawn"),
            max_tasks_per_child=max(1, int(os.getenv("PROSPECTUS_PDF_MAX_TASKS", "8"))),
        )
    return await asyncio.get_running_loop().run_in_executor(_pool, partial(_run_and_shrink, function, args))
