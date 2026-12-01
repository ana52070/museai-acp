"""Warm thread pool tests: prewarm, leasing, cleanup, and leak guarantees."""

from __future__ import annotations

import asyncio

import pytest

from museai_acp.config import Config, load_config
from museai_acp.mock_gateway import MockUpstream
from museai_acp.thread_pool import WARMUP_MESSAGE, WarmThreadPool


@pytest.fixture
def config() -> Config:
    cfg = load_config()
    cfg.warm_pool_size = 1
    return cfg


class RecordingUpstream(MockUpstream):
    """Mock that records which calls the pool made."""

    def __init__(self, config: Config) -> None:
        super().__init__(config)
        self.created: list[str] = []
        self.deleted: list[str] = []
        self.messages: list[tuple[str, str]] = []

    async def create_thread(self, title: str) -> str:
        thread = await super().create_thread(title)
        self.created.append(thread)
        return thread

    async def close_thread(self, thread_id: str) -> bool:
        self.deleted.append(thread_id)
        return await super().close_thread(thread_id)

    async def send(self, thread_id, text, on_chunk=None, cancel=None):
        self.messages.append((thread_id, text))
        return await super().send(thread_id, text, on_chunk=on_chunk, cancel=cancel)


async def _wait_until(predicate, *, timeout: float = 3.0, interval: float = 0.01) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(interval)
    return False


# --------------------------------------------------------------------------- #
# warming
# --------------------------------------------------------------------------- #


async def test_pool_warms_to_target(config: Config):
    upstream = RecordingUpstream(config)
    await upstream.start()
    pool = WarmThreadPool(upstream, config)

    await pool.start()
    warmed = await _wait_until(lambda: pool.stats().ready == 1)
    assert warmed, f"pool never warmed: {pool.stats().describe()}"

    assert len(upstream.created) == 1
    # The warm-up must send the throwaway message; that is what removes the
    # 20-40s cold-start penalty.
    assert upstream.messages
    assert upstream.messages[0][1] == WARMUP_MESSAGE

    await pool.aclose()
    await upstream.aclose()


async def test_pool_size_zero_disables_warming(config: Config):
    config.warm_pool_size = 0
    upstream = RecordingUpstream(config)
    await upstream.start()
    pool = WarmThreadPool(upstream, config)

    await pool.start()
    await asyncio.sleep(0.2)

    assert pool.stats().ready == 0
    assert upstream.created == []
    assert await pool.acquire() is None

    await pool.aclose()
    await upstream.aclose()


async def test_pool_caps_size_at_two(config: Config):
    config.warm_pool_size = 99
    upstream = RecordingUpstream(config)
    await upstream.start()
    pool = WarmThreadPool(upstream, config)

    assert pool.target == 2
    await pool.start()
    await _wait_until(lambda: pool.stats().ready == 2, timeout=5)

    assert pool.stats().ready <= 2
    await pool.aclose()
    await upstream.aclose()


async def test_acquire_returns_none_when_empty(config: Config):
    config.warm_pool_size = 0
    upstream = RecordingUpstream(config)
    await upstream.start()
    pool = WarmThreadPool(upstream, config)

    assert await pool.acquire() is None

    await pool.aclose()
    await upstream.aclose()


# --------------------------------------------------------------------------- #
# leasing
# --------------------------------------------------------------------------- #


async def test_acquire_loans_a_warm_thread(config: Config):
    upstream = RecordingUpstream(config)
    await upstream.start()
    pool = WarmThreadPool(upstream, config)
    await pool.start()
    await _wait_until(lambda: pool.stats().ready == 1)

    pooled = await pool.acquire()
    assert pooled is not None
    assert pooled.thread_id in upstream.created
    assert pool.stats().loaned == 1
    assert pool.stats().ready == 0

    await pool.aclose()
    await upstream.aclose()


async def test_loaned_thread_is_never_handed_out_twice(config: Config):
    upstream = RecordingUpstream(config)
    await upstream.start()
    pool = WarmThreadPool(upstream, config)
    await pool.start()
    await _wait_until(lambda: pool.stats().ready == 1)

    first = await pool.acquire()
    second = await pool.acquire()
    assert first is not None
    assert second is None or second.thread_id != first.thread_id

    await pool.aclose()
    await upstream.aclose()


async def test_release_deletes_the_thread(config: Config):
    upstream = RecordingUpstream(config)
    await upstream.start()
    pool = WarmThreadPool(upstream, config)
    await pool.start()
    await _wait_until(lambda: pool.stats().ready == 1)

    pooled = await pool.acquire()
    assert pooled is not None
    ok = await pool.release(pooled.thread_id, delete=True)

    assert ok is True
    assert pooled.thread_id in upstream.deleted
    assert pool.stats().loaned == 0

    await pool.aclose()
    await upstream.aclose()


async def test_release_without_delete_returns_to_pool(config: Config):
    config.warm_pool_size = 1
    upstream = RecordingUpstream(config)
    await upstream.start()
    pool = WarmThreadPool(upstream, config)
    await pool.start()
    await _wait_until(lambda: pool.stats().ready == 1)

    pooled = await pool.acquire()
    assert pooled is not None
    await pool.release(pooled.thread_id, delete=False)

    assert pool.stats().ready == 1
    assert pooled.thread_id not in upstream.deleted

    await pool.aclose()
    await upstream.aclose()


async def test_pool_refills_after_a_loan(config: Config):
    upstream = RecordingUpstream(config)
    await upstream.start()
    pool = WarmThreadPool(upstream, config)
    await pool.start()
    await _wait_until(lambda: pool.stats().ready == 1)

    await pool.acquire()
    refilled = await _wait_until(lambda: pool.stats().ready == 1, timeout=5)
    assert refilled, "pool did not replace the loaned thread"
    assert len(upstream.created) == 2

    await pool.aclose()
    await upstream.aclose()


# --------------------------------------------------------------------------- #
# cleanup / leaks
# --------------------------------------------------------------------------- #


async def test_close_deletes_all_owned_threads(config: Config):
    upstream = RecordingUpstream(config)
    await upstream.start()
    pool = WarmThreadPool(upstream, config)
    await pool.start()
    await _wait_until(lambda: pool.stats().ready == 1)

    loaned = await pool.acquire()
    assert loaned is not None

    await pool.aclose()

    # Both the warm thread and the loaned one must be gone.
    assert set(upstream.created) <= set(upstream.deleted)
    assert pool.owned_thread_ids() == []

    await upstream.aclose()


async def test_register_external_threads_are_cleaned_up(config: Config):
    config.warm_pool_size = 0
    upstream = RecordingUpstream(config)
    await upstream.start()
    pool = WarmThreadPool(upstream, config)

    external = await upstream.create_thread("external")
    pool.register_external(external)

    assert external in pool.owned_thread_ids()

    await pool.aclose()
    assert external in upstream.deleted
    assert pool.owned_thread_ids() == []

    await upstream.aclose()


async def test_clear_removes_warm_threads_and_refills(config: Config):
    upstream = RecordingUpstream(config)
    await upstream.start()
    pool = WarmThreadPool(upstream, config)
    await pool.start()
    await _wait_until(lambda: pool.stats().ready == 1)

    first = list(upstream.created)
    removed = await pool.clear()

    assert removed == 1
    assert set(first) <= set(upstream.deleted)

    refilled = await _wait_until(lambda: pool.stats().ready == 1, timeout=5)
    assert refilled

    await pool.aclose()
    await upstream.aclose()


async def test_failed_warmup_is_counted_not_fatal(config: Config):
    class FailingUpstream(RecordingUpstream):
        async def send(self, thread_id, text, on_chunk=None, cancel=None):
            from museai_acp.transport import UpstreamError

            raise UpstreamError("simulated upstream refusal")

    upstream = FailingUpstream(config)
    await upstream.start()
    pool = WarmThreadPool(upstream, config)

    await pool.start()
    assert await _wait_until(lambda: pool.stats().failures >= 1)
    assert pool.stats().ready == 0
    assert upstream.deleted == upstream.created
    assert pool.owned_thread_ids() == []

    await pool.aclose()
    await upstream.aclose()


async def test_failed_delete_keeps_thread_tracked(config: Config):
    """A deletion failure must not silently forget the thread."""
    class StubbornUpstream(RecordingUpstream):
        async def close_thread(self, thread_id: str) -> bool:
            return False

    upstream = StubbornUpstream(config)
    await upstream.start()
    pool = WarmThreadPool(upstream, config)
    await pool.start()
    await _wait_until(lambda: pool.stats().ready == 1)

    owned_before = pool.owned_thread_ids()
    assert owned_before

    await pool.aclose()

    # Because deletion failed, the ids are still known (so a later pass, or a
    # human, can clean them up) and the failure is counted.
    assert pool.owned_thread_ids() == owned_before
    assert pool.stats().failures > 0

    await upstream.aclose()


async def test_create_thread_failure_does_not_wedge_the_pool(config: Config):
    class BrokenCreate(RecordingUpstream):
        async def create_thread(self, title: str) -> str:
            from museai_acp.transport import UpstreamError

            raise UpstreamError("cannot create")

    upstream = BrokenCreate(config)
    await upstream.start()
    pool = WarmThreadPool(upstream, config)

    await pool.start()
    await asyncio.sleep(0.2)

    assert pool.stats().ready == 0
    assert pool.stats().failures >= 1
    # And the pool must still be usable (acquire returns None, not an exception).
    assert await pool.acquire() is None

    await pool.aclose()
    await upstream.aclose()


async def test_stats_describe_is_readable(config: Config):
    config.warm_pool_size = 0
    upstream = RecordingUpstream(config)
    await upstream.start()
    pool = WarmThreadPool(upstream, config)

    described = pool.stats().describe()
    assert "target=" in described
    assert "ready=" in described

    await pool.aclose()
    await upstream.aclose()


@pytest.mark.parametrize("stage", ["create", "send"])
async def test_auth_required_halts_immediately(config, stage):
    from museai_acp.transport import AuthRequired

    class Unauthorized(RecordingUpstream):
        attempts = 0

        async def create_thread(self, title):
            if stage == "create":
                self.attempts += 1
                raise AuthRequired("login required")
            return await super().create_thread(title)

        async def send(self, thread_id, text, on_chunk=None, cancel=None):
            self.attempts += 1
            raise AuthRequired("login required")

    upstream = Unauthorized(config)
    pool = WarmThreadPool(upstream, config)
    try:
        await pool.start()
        assert await _wait_until(lambda: pool.stats().failures > 0)
        await asyncio.sleep(0.05)
        assert upstream.attempts == 1
        assert "halted=" in pool.stats().describe()
        assert not pool.owned_thread_ids()
        await pool.clear()
        assert await _wait_until(lambda: upstream.attempts == 2)
    finally:
        await pool.aclose()


async def test_failures_back_off_then_open_circuit(config, monkeypatch):
    delays = []
    real_sleep = asyncio.sleep

    async def record_sleep(delay):
        if asyncio.current_task().get_name() == "museai-warm-pool":
            delays.append(delay)
        await real_sleep(delay)

    monkeypatch.setattr(asyncio, "sleep", record_sleep)

    class Broken(RecordingUpstream):
        def __init__(self, config):
            super().__init__(config)
            self.attempts = 0

        async def create_thread(self, title):
            self.attempts += 1
            raise RuntimeError("offline")

    upstream = Broken(config)
    pool = WarmThreadPool(upstream, config)
    pool._backoff_base_sec = 0.01
    pool._max_consecutive_failures = 3
    try:
        await pool.start()
        assert await _wait_until(lambda: pool.stats().failures >= 3)
        await asyncio.sleep(0.05)
        assert upstream.attempts == 3
        assert delays == [0.01, 0.02]
        assert "circuit open after 3" in pool.stats().describe()
    finally:
        await pool.aclose()


async def test_warmup_timeout_deletes_thread(config):
    class Hanging(RecordingUpstream):
        async def send(self, thread_id, text, on_chunk=None, cancel=None):
            await asyncio.Event().wait()

    config.warm_pool_ready_timeout_sec = 0.01
    upstream = Hanging(config)
    pool = WarmThreadPool(upstream, config)
    try:
        await pool.start()
        assert await _wait_until(lambda: pool.stats().failures >= 1)
        assert upstream.deleted == upstream.created
        assert not pool.owned_thread_ids()
        assert pool.stats().ready == 0
    finally:
        await pool.aclose()


@pytest.mark.parametrize("periodic", [False, True])
async def test_expired_ready_threads_are_deleted(config, periodic):
    import time

    config.warm_pool_idle_ttl_sec = 0.1
    upstream = RecordingUpstream(config)
    upstream._think_delay = 0
    pool = WarmThreadPool(upstream, config)
    try:
        await pool.start()
        assert await _wait_until(lambda: pool.stats().ready == 1)
        expired = pool._ready[0]
        expired.created_at = time.time() - 10
        if periodic:
            assert await _wait_until(lambda: expired.thread_id in upstream.deleted, timeout=2)
        else:
            assert await pool.acquire() is None
            assert expired.thread_id in upstream.deleted
        assert await _wait_until(lambda: pool.stats().ready == 1)
    finally:
        await pool.aclose()


async def test_sweep_orphans_preserves_owned_recent_and_unknown_age(config):
    import time

    config.warm_pool_size = 0
    upstream = RecordingUpstream(config)
    old = await upstream.create_thread("museai-acp scratch old")
    owned = await upstream.create_thread("museai-acp scratch owned")
    recent = await upstream.create_thread("museai-acp scratch recent")
    unknown = await upstream.create_thread("museai-acp scratch unknown")
    unrelated = await upstream.create_thread("personal")
    upstream._threads[old].created_at = time.time() - 1000
    upstream._threads[old].updated_at = time.time() - 1000
    upstream._threads[owned].created_at = time.time() - 1000
    upstream._threads[owned].updated_at = time.time() - 1000
    upstream._threads[unknown].created_at = 0
    upstream._threads[unknown].updated_at = 0
    pool = WarmThreadPool(upstream, config)
    pool.register_external(owned)
    try:
        assert await pool.sweep_orphans(min_age_sec=600) == (1, 0)
        assert upstream.deleted == [old]
        assert {owned, recent, unknown, unrelated} <= upstream._threads.keys()
        assert await pool.sweep_orphans(min_age_sec=0) == (2, 0)
        assert owned in upstream._threads
    finally:
        await pool.aclose()
