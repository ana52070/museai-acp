"""Warm thread pool, modelled on muse2api's keep-hot design.

The problem it solves: a brand-new muse.ai thread takes 20-40s to answer its
first message, while an already-warmed thread answers in ~5s. So instead of
creating a thread at `session/new` and making the user wait, we keep a small
pool of pre-created, pre-touched side chats ready to hand out.

Invariants:
  * At most ``MUSEAI_WARM_POOL_SIZE`` (0-2) threads are held.
  * A loaned thread belongs to exactly one ACP session; it is never shared.
  * Threads we create are scratch. They are deleted on release/close/exit so the
    user's real muse.ai conversation list is not polluted.
  * Every thread we create is tracked in ``_owned`` until deletion succeeds, so
    a failed cleanup is retried at shutdown rather than silently leaked.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from .config import Config
from .transport import AuthRequired, Upstream

log = logging.getLogger("museai_acp.pool")

# The throwaway message that forces muse.ai to spin up the thread's context.
WARMUP_MESSAGE = "Reply with the single word: ready"


@dataclass(slots=True)
class PooledThread:
    """One warm (or loaned) thread."""

    thread_id: str
    created_at: float
    title: str
    ready: bool = False
    loaned: bool = False
    error: str | None = None
    warmup_seconds: float | None = None
    reserved: bool = field(default=False)


@dataclass(slots=True)
class PoolStats:
    """Snapshot for `/status`."""

    target: int
    ready: int
    loaned: int
    pending: int
    created: int
    deleted: int
    failures: int
    halted_reason: str | None = None

    def describe(self) -> str:
        return (
            f"target={self.target} ready={self.ready} loaned={self.loaned} "
            f"pending={self.pending} created={self.created} "
            f"deleted={self.deleted} failures={self.failures}"
            + (f" halted={self.halted_reason}" if self.halted_reason else "")
        )


class WarmThreadPool:
    """Keeps N threads pre-warmed and hands them out instantly."""

    def __init__(self, upstream: Upstream, config: Config,
                 *, on_change: Callable[[], None] | None = None) -> None:
        self._upstream = upstream
        self._config = config
        self._target = max(0, min(2, config.warm_pool_size))
        self._on_change = on_change

        self._ready: list[PooledThread] = []
        self._loaned: dict[str, PooledThread] = {}
        self._pending: asyncio.Task | None = None

        # Every thread this pool created, keyed by id, until deletion succeeds.
        self._owned: dict[str, float] = {}
        self._created = 0
        self._deleted = 0
        self._failures = 0
        self._halted_reason: str | None = None
        self._consecutive_failures = 0
        self._max_consecutive_failures = 5
        self._backoff_base_sec = 2.0
        self._backoff_max_sec = 60.0
        self._reaper: asyncio.Task | None = None
        self._sweep: asyncio.Task | None = None

        self._lock = asyncio.Lock()
        self._closed = False

    # -- properties ---------------------------------------------------------

    @property
    def target(self) -> int:
        return self._target

    def stats(self) -> PoolStats:
        return PoolStats(
            target=self._target,
            ready=len(self._ready),
            loaned=len(self._loaned),
            pending=1 if self._pending and not self._pending.done() else 0,
            created=self._created,
            deleted=self._deleted,
            failures=self._failures,
            halted_reason=self._halted_reason,
        )

    # -- lifecycle ----------------------------------------------------------

    async def start(self) -> None:
        """Begin maintaining the pool. Returns immediately."""
        if self._closed:
            return
        if self._upstream.name != "mock" and self._sweep is None:
            self._sweep = asyncio.create_task(self._sweep_at_start(), name="museai-orphan-sweep")
        if self._target == 0:
            log.info("warm pool disabled (MUSEAI_WARM_POOL_SIZE=0)")
            return
        if self._config.warm_pool_idle_ttl_sec > 0 and self._reaper is None:
            self._reaper = asyncio.create_task(self._reaper_loop(), name="museai-pool-reaper")
        self._kick()

    async def aclose(self) -> None:
        """Stop refilling, then delete every thread we still own."""
        self._closed = True

        tasks = [task for task in (self._pending, self._reaper, self._sweep) if task is not None]
        self._pending = self._reaper = self._sweep = None
        for task in tasks:
            if not task.done():
                task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

        async with self._lock:
            to_delete = list(self._owned.keys())
            self._ready.clear()
            self._loaned.clear()

        for thread_id in to_delete:
            await self._delete_owned(thread_id)

        log.info(
            "warm pool closed: created=%d deleted=%d failures=%d",
            self._created, self._deleted, self._failures,
        )

    # -- acquisition --------------------------------------------------------

    async def acquire(self) -> PooledThread | None:
        """Hand out a warm thread, or None when none is ready.

        Never blocks on warming: an ACP session that arrives before the pool is
        ready creates its own thread and the pool refills in the background.
        """
        while not self._closed:
            async with self._lock:
                if not self._ready:
                    self._kick()
                    return None
                candidate = self._ready.pop(0)
                expired = self._is_expired(candidate)
                if not candidate.error and not expired:
                    candidate.loaned = True
                    self._loaned[candidate.thread_id] = candidate
                    log.info("warm pool: loaned %s", candidate.thread_id)
                    self._changed()
                    self._kick()
                    return candidate
            log.info("discarding expired or unusable warm thread %s", candidate.thread_id)
            await self._delete_owned(candidate.thread_id)
            self._kick()
        return None

    def register_external(self, thread_id: str) -> None:
        """Track a thread created outside the pool so it is cleaned up too."""
        self._owned[thread_id] = time.time()
        self._created += 1

    # -- release ------------------------------------------------------------

    async def release(self, thread_id: str, *, delete: bool = True) -> bool:
        """Return a loaned thread: delete it (default) or make it warm again."""
        async with self._lock:
            pooled = self._loaned.pop(thread_id, None)

        if pooled is None:
            # Not loaned from us: still honour deletion for externally created
            # threads that we registered.
            if delete and thread_id in self._owned:
                return await self._delete_owned(thread_id)
            return False

        if not delete:
            pooled.loaned = False
            async with self._lock:
                self._ready.append(pooled)
            self._changed()
            return True

        return await self._delete_owned(thread_id)

    async def clear(self) -> int:
        """Delete every warm thread and rebuild. Used by `/clear-pool`."""
        async with self._lock:
            warm = list(self._ready)
            self._ready.clear()

        removed = 0
        for pooled in warm:
            if await self._delete_owned(pooled.thread_id):
                removed += 1

        self._halted_reason = None
        self._consecutive_failures = 0
        self._kick()
        return removed

    # -- internals ----------------------------------------------------------

    def _changed(self) -> None:
        if self._on_change is not None:
            try:
                self._on_change()
            except Exception as exc:  # noqa: BLE001
                log.debug("pool on_change callback raised: %s", exc)

    def _kick(self) -> None:
        """Ensure a background warm-up task is running."""
        if self._closed or self._target == 0 or self._halted_reason is not None:
            return
        if self._pending is not None and not self._pending.done():
            return
        self._pending = asyncio.create_task(self._maintain(), name="museai-warm-pool")

    async def _maintain(self) -> None:
        """Warm one thread if the ready count is below target.

        ``target`` counts *available* threads only. A loaned thread belongs to
        a live session and no longer serves the next one, so it is replaced --
        that is what keeps every new session instant instead of just the
        first.
        """
        try:
            while not self._closed and self._halted_reason is None:
                async with self._lock:
                    need = self._target - len(self._ready)
                if need <= 0:
                    return
                try:
                    await self._warm_one()
                except AuthRequired as exc:
                    self._failures += 1
                    self._consecutive_failures += 1
                    self._halted_reason = str(exc)
                    log.warning("warm-up auth failed; halting pool refill: %s", exc)
                    return
                except Exception as exc:  # noqa: BLE001
                    self._failures += 1
                    self._consecutive_failures += 1
                    if self._consecutive_failures >= self._max_consecutive_failures:
                        self._halted_reason = (
                            f"circuit open after {self._consecutive_failures} consecutive failures: {exc}"
                        )
                        log.warning("%s", self._halted_reason)
                        return
                    delay = min(
                        self._backoff_base_sec * (2 ** (self._consecutive_failures - 1)),
                        self._backoff_max_sec,
                    )
                    log.warning("warm-up failed; retrying in %.2fs: %s", delay, exc)
                    if self._closed:
                        return
                    await asyncio.sleep(delay)
                else:
                    self._consecutive_failures = 0
        finally:
            self._changed()

    async def _warm_one(self) -> None:
        """Create a thread, send a throwaway message, then park it as ready."""
        title = f"museai-acp scratch {time.strftime('%H:%M:%S')}"
        started = time.monotonic()

        thread_id = await self._upstream.create_thread(title)
        self.register_external(thread_id)
        pooled = PooledThread(thread_id=thread_id, created_at=time.time(), title=title)

        try:
            timeout = self._config.warm_pool_ready_timeout_sec
            if timeout > 0:
                await asyncio.wait_for(self._upstream.send(thread_id, WARMUP_MESSAGE), timeout)
            else:
                await self._upstream.send(thread_id, WARMUP_MESSAGE)
        except (Exception, asyncio.CancelledError):
            await self._delete_owned(thread_id)
            raise

        pooled.ready = True
        pooled.warmup_seconds = time.monotonic() - started

        if self._closed:
            await self._delete_owned(thread_id)
            return

        async with self._lock:
            self._ready.append(pooled)
        log.info(
            "warm pool: %s ready in %.1fs (ready=%d/%d)",
            thread_id, pooled.warmup_seconds, len(self._ready), self._target,
        )
        self._changed()

    def _is_expired(self, pooled: PooledThread) -> bool:
        ttl = self._config.warm_pool_idle_ttl_sec
        return ttl > 0 and time.time() - pooled.created_at > ttl

    async def _reaper_loop(self) -> None:
        """周期回收空闲超期线程，借出线程不参与回收。"""
        interval = min(60.0, max(1.0, self._config.warm_pool_idle_ttl_sec / 2))
        while not self._closed:
            await asyncio.sleep(interval)
            async with self._lock:
                expired = [pooled for pooled in self._ready if self._is_expired(pooled)]
                expired_ids = {pooled.thread_id for pooled in expired}
                self._ready = [pooled for pooled in self._ready if pooled.thread_id not in expired_ids]
            for pooled in expired:
                log.info("reaping expired warm thread %s", pooled.thread_id)
                await self._delete_owned(pooled.thread_id)
            if expired:
                self._changed()
                self._kick()

    async def _sweep_at_start(self) -> None:
        try:
            await self.sweep_orphans(
                min_age_sec=max(self._config.warm_pool_idle_ttl_sec, 600.0),
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("startup orphan sweep failed: %s", exc)

    async def sweep_orphans(self, *, min_age_sec: float = 600.0) -> tuple[int, int]:
        """删除超过指定年龄且不属于本进程的临时会话，返回成功数和失败数。"""
        items = await self._upstream.list_scratch_threads()
        deleted = failed = 0
        now_ms = time.time() * 1000
        for item in items:
            thread_id = str(item.get("session_id") or item.get("id") or "")
            if not thread_id or thread_id in self._owned or self._closed:
                continue
            timestamp = item.get("updated_at_ms") or item.get("created_at_ms")
            if min_age_sec > 0:
                try:
                    if not timestamp or (now_ms - float(timestamp)) / 1000 <= min_age_sec:
                        continue
                except (TypeError, ValueError, OverflowError):
                    continue
            try:
                if await self._upstream.close_thread(thread_id):
                    deleted += 1
                else:
                    failed += 1
            except Exception as exc:  # noqa: BLE001
                log.warning("failed to delete orphan thread %s: %s", thread_id, exc)
                failed += 1
        return deleted, failed

    async def _delete_owned(self, thread_id: str) -> bool:
        """Delete a thread we created. Keeps it in `_owned` if deletion fails."""
        if thread_id not in self._owned:
            return False
        try:
            ok = await self._upstream.close_thread(thread_id)
        except Exception as exc:  # noqa: BLE001
            log.warning("delete of %s raised: %s", thread_id, exc)
            ok = False

        if ok:
            self._owned.pop(thread_id, None)
            self._deleted += 1
            self._changed()
        else:
            self._failures += 1
            log.warning("could not delete scratch thread %s; will retry on shutdown",
                        thread_id)
        return ok

    # -- leak reporting -----------------------------------------------------

    def owned_thread_ids(self) -> list[str]:
        """Thread ids we created that are not yet confirmed deleted."""
        return sorted(self._owned)
