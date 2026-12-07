from __future__ import annotations

import asyncio
from concurrent.futures import Future
from concurrent.futures.process import BrokenProcessPool

import pytest

from app import pdf_worker


def _add_one(value: int) -> int:
    return value + 1


class _FakePool:
    def __init__(self, outcome):
        self._outcome = outcome
        self._processes = {}
        self.shutdown_calls: list[tuple[bool, bool]] = []
        self.submit_calls = 0

    def submit(self, fn, /, *args, **kwargs):
        self.submit_calls += 1
        fut: Future = Future()
        if isinstance(self._outcome, Exception):
            fut.set_exception(self._outcome)
        elif self._outcome == "hang":
            pass
        else:
            fut.set_result(self._outcome)
        return fut

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        self.shutdown_calls.append((wait, cancel_futures))


def test_run_pdf_recycles_pool_only_when_idle(monkeypatch):
    pdf_worker.shutdown_pdf_pool()
    monkeypatch.setenv("PROSPECTUS_PDF_WORKERS", "1")
    monkeypatch.setenv("PROSPECTUS_PDF_MAX_TASKS", "2")

    try:
        assert asyncio.run(pdf_worker.run_pdf(_add_one, 1)) == 2
        first_pool = pdf_worker._pool
        assert first_pool is not None
        assert pdf_worker._completed_tasks == 1

        assert asyncio.run(pdf_worker.run_pdf(_add_one, 2)) == 3
        assert pdf_worker._pool is None
        assert pdf_worker._completed_tasks == 0
        assert pdf_worker._in_flight == 0

        assert asyncio.run(pdf_worker.run_pdf(_add_one, 3)) == 4
        assert pdf_worker._pool is not None
        assert pdf_worker._pool is not first_pool
    finally:
        pdf_worker.shutdown_pdf_pool()


def test_run_pdf_recovers_from_broken_process_pool(monkeypatch):
    pdf_worker.shutdown_pdf_pool()
    pool_1 = _FakePool(BrokenProcessPool("worker died"))
    pool_2 = _FakePool(99)
    created_pools = iter([pool_1, pool_2])

    def _fake_get_pool():
        if pdf_worker._pool is None:
            pdf_worker._pool = next(created_pools)
            pdf_worker._completed_tasks = 0
        return pdf_worker._pool

    monkeypatch.setattr(pdf_worker, "_get_pdf_pool", _fake_get_pool)
    monkeypatch.setenv("PROSPECTUS_PDF_MAX_TASKS", "8")

    try:
        result = asyncio.run(pdf_worker.run_pdf(_add_one, 1))
        assert result == 99
        assert pool_1.submit_calls == 1
        assert pool_1.shutdown_calls == [(False, True)]
        assert pool_2.submit_calls == 1
        assert pdf_worker._pool is pool_2
        assert pdf_worker._completed_tasks == 1
        assert pdf_worker._in_flight == 0
    finally:
        pdf_worker.shutdown_pdf_pool()


def test_run_pdf_timeout_retries_once_and_raises_clear_error(monkeypatch):
    pdf_worker.shutdown_pdf_pool()
    monkeypatch.setenv("PROSPECTUS_PDF_TIMEOUT_SECONDS", "0.05")
    monkeypatch.setenv("PROSPECTUS_PDF_MAX_TASKS", "8")

    # (a) Attempt 1 times out, attempt 2 succeeds
    pool_hang = _FakePool("hang")
    pool_ok = _FakePool(123)
    created_pools = iter([pool_hang, pool_ok])

    def _fake_get_pool_recover():
        if pdf_worker._pool is None:
            pdf_worker._pool = next(created_pools)
            pdf_worker._completed_tasks = 0
        return pdf_worker._pool

    monkeypatch.setattr(pdf_worker, "_get_pdf_pool", _fake_get_pool_recover)
    try:
        assert asyncio.run(pdf_worker.run_pdf(_add_one, 1)) == 123
        assert pool_hang.shutdown_calls == [(False, True)]
        assert pool_ok.submit_calls == 1
    finally:
        pdf_worker.shutdown_pdf_pool()

    # (b) Both attempts time out -> raises RuntimeError with PDF_WORKER_TIMEOUT
    pool_hang_1 = _FakePool("hang")
    pool_hang_2 = _FakePool("hang")
    created_hang_pools = iter([pool_hang_1, pool_hang_2])

    def _fake_get_pool_fail():
        if pdf_worker._pool is None:
            pdf_worker._pool = next(created_hang_pools)
            pdf_worker._completed_tasks = 0
        return pdf_worker._pool

    monkeypatch.setattr(pdf_worker, "_get_pdf_pool", _fake_get_pool_fail)
    try:
        with pytest.raises(RuntimeError, match=r"PDF_WORKER_TIMEOUT: _add_one exceeded"):
            asyncio.run(pdf_worker.run_pdf(_add_one, 1))
        assert pool_hang_1.shutdown_calls == [(False, True)]
        assert pool_hang_2.shutdown_calls == [(False, True)]
        assert pdf_worker._pool is None
        assert pdf_worker._in_flight == 0
    finally:
        pdf_worker.shutdown_pdf_pool()
