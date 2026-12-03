"""Stats add-on for the test app: wrappers that record what the app does not.

The add-on patches redis-py and two app modules when they are imported. It
never changes what a call does; each wrapper calls the original and records
what happened.

Environment:
    STATS_ADDON_OUT              output directory, one per app process (required)
    STATS_ADDON_SAMPLE_INTERVAL  seconds between gauge samples (default 1)
    STATS_ADDON_REDIS_OTEL       "1" also turns on redis-py's own OTel metrics,
                                 exported through the app's OTLP MeterProvider

Output files in STATS_ADDON_OUT:
    timeseries.jsonl  one "c" row per second with counters, one "g" row per
                      sample with gauges
    events.jsonl      maintenance notifications and app lifecycle events
    summary.json      totals, the installed hooks, and the end snapshots

Hooks, all guarded so a missing method is skipped and logged, not fatal:
    metrics.MetricsCollector.record_operation      ops, errors by type, latency
    test_runner runners: stop / _stop / _output_final_summary   lifecycle
    AbstractConnection (sync, async): connect_check_health, disconnect,
        send_packed_command, read_response         sockets, errors on the wire
    ConnectionPool (sync, async), asyncio ClusterNode: __init__   pool registry
    Retry.call_with_retry (sync, async)            failed attempts by caller
    maintenance notification handlers (sync, async) notifications, handoffs
"""

import atexit
import contextvars
import functools
import importlib.abc
import json
import math
import os
import sys
import threading
import time
import traceback
import weakref
from collections import Counter
from pathlib import Path

OUT_DIR = Path(os.environ.get("STATS_ADDON_OUT", "stats_addon_out"))
SAMPLE_INTERVAL = float(os.environ.get("STATS_ADDON_SAMPLE_INTERVAL", "1"))
REDIS_OTEL = os.environ.get("STATS_ADDON_REDIS_OTEL") == "1"

# Latency histogram: log buckets 2% wide, in microseconds
_LAT_BASE = math.log(1.02)


def lat_bucket(seconds: float) -> int:
    us = seconds * 1e6
    return 0 if us < 1 else int(math.log(us) / _LAT_BASE)


def bucket_ms(index: int) -> float:
    """Middle of a latency bucket, in milliseconds."""
    return (1.02 ** (index + 0.5)) / 1000


def _peer(conn) -> str:
    host = getattr(conn, "host", None)
    if host is None:
        return str(getattr(conn, "path", "?"))
    return f"{host}:{getattr(conn, 'port', '?')}"


def _is_connected(conn) -> bool:
    try:
        return bool(conn.is_connected)
    except Exception:
        return getattr(conn, "_sock", None) is not None


class _Second:
    """Counters for one wall-clock second."""

    __slots__ = (
        "ops",
        "ok",
        "failed",
        "lat",
        "max_ms",
        "recovered",
        "wire_errors",
        "retry_failures",
        "connects",
        "connect_failures",
        "disconnects",
        "notifications",
    )

    def __init__(self):
        self.ops = 0
        self.ok = 0
        self.failed = Counter()
        self.lat = Counter()
        self.max_ms = 0.0
        self.recovered = 0
        self.wire_errors = Counter()
        self.retry_failures = Counter()
        self.connects = Counter()
        self.connect_failures = Counter()
        self.disconnects = 0
        self.notifications = Counter()

    def row(self, t: int) -> dict:
        return {
            "k": "c",
            "t": t,
            "ops": self.ops,
            "ok": self.ok,
            "failed": dict(self.failed),
            "lat": {str(k): v for k, v in self.lat.items()},
            "max_ms": round(self.max_ms, 3),
            "recovered": self.recovered,
            "wire_errors": dict(self.wire_errors),
            "retry_failures": dict(self.retry_failures),
            "connects": dict(self.connects),
            "connect_failures": dict(self.connect_failures),
            "disconnects": self.disconnects,
            "notifications": dict(self.notifications),
        }


# Errors a command saw on the wire since the context's last recorded operation.
# One mutable box per thread or task; child tasks share their parent's box.
_scope: contextvars.ContextVar = contextvars.ContextVar("stats_addon_scope")


class Recorder:
    def __init__(self):
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._seconds: dict[int, _Second] = {}
        self.totals = Counter()
        self.first_failure: float | None = None
        self.last_failure: float | None = None
        self.connects_total = 0
        self.disconnects_total = 0
        self.live = weakref.WeakSet()  # connections that opened a socket
        self.pools = weakref.WeakSet()
        self.strong_pools: list = []  # pool objects that cannot be weak-referenced
        self.hooks: list[str] = []
        self.skipped: list[str] = []
        self.snapshots: dict[str, dict] = {}
        self.started = time.time()
        self._finished = False
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        self._ts = open(OUT_DIR / "timeseries.jsonl", "a", buffering=1)
        self._ev = open(OUT_DIR / "events.jsonl", "a", buffering=1)

    # -- counters, called on the hot path -------------------------------------

    def _now(self) -> tuple[float, _Second]:
        now = time.time()
        sec = int(now)
        s = self._seconds.get(sec)
        if s is None:
            s = self._seconds[sec] = _Second()
        return now, s

    def operation(self, duration: float, success: bool, error_type: str | None):
        box = _scope.get(None)
        recovered = success and box is not None and box[0] > 0
        if box is None:
            _scope.set([0])
        else:
            box[0] = 0
        with self._lock:
            now, s = self._now()
            s.ops += 1
            ms = duration * 1000
            s.lat[lat_bucket(duration)] += 1
            if ms > s.max_ms:
                s.max_ms = ms
            if success:
                s.ok += 1
                if recovered:
                    s.recovered += 1
            else:
                s.failed[error_type or "unknown"] += 1
                if self.first_failure is None:
                    self.first_failure = now
                self.last_failure = now

    def wire_error(self, error: BaseException):
        if getattr(error, "_stats_addon_seen", False):
            return
        try:
            setattr(error, "_stats_addon_seen", True)
        except Exception:
            pass
        box = _scope.get(None)
        if box is None:
            _scope.set([1])
        else:
            box[0] += 1
        with self._lock:
            self._now()[1].wire_errors[type(error).__name__] += 1

    def retry_failure(self, caller: str):
        with self._lock:
            self._now()[1].retry_failures[caller] += 1

    def connected(self, conn):
        try:
            self.live.add(conn)
        except TypeError:
            pass
        with self._lock:
            self.connects_total += 1
            self._now()[1].connects[_peer(conn)] += 1

    def connect_failed(self, conn, error: BaseException):
        self.wire_error(error)
        with self._lock:
            self._now()[1].connect_failures[type(error).__name__] += 1

    def disconnected(self):
        with self._lock:
            self.disconnects_total += 1
            self._now()[1].disconnects += 1

    def add_pool(self, pool):
        try:
            self.pools.add(pool)
        except TypeError:
            self.strong_pools.append(pool)

    # -- events ---------------------------------------------------------------

    def event(self, kind: str, **fields):
        row = {"k": "e", "t": round(time.time(), 6), "event": kind, **fields}
        with self._write_lock:
            if not self._ev.closed:
                self._ev.write(json.dumps(row, default=str) + "\n")

    def notification(self, handler: str, notification, peer: str | None, **extra):
        name = type(notification).__name__
        with self._lock:
            self._now()[1].notifications[name] += 1
        self.event(
            "notification",
            handler=handler,
            type=name,
            id=getattr(notification, "id", None),
            ttl=getattr(notification, "ttl", None),
            peer=peer,
            **extra,
        )

    # -- gauges ---------------------------------------------------------------

    def gauges(self) -> dict:
        pooled_ids = set()
        pool_idle = pool_in_use = connected_idle = connected_in_use = 0
        pools = list(self.pools) + self.strong_pools
        for pool in pools:
            try:
                free, used = _pool_connections(pool)
            except Exception:
                continue
            pool_idle += len(free)
            pool_in_use += len(used)
            for c in free:
                pooled_ids.add(id(c))
                connected_idle += _is_connected(c)
            for c in used:
                pooled_ids.add(id(c))
                connected_in_use += _is_connected(c)
        connected = outside = relaxed = moving = 0
        for _ in range(3):
            try:
                live = list(self.live)
                break
            except RuntimeError:  # the set changed while copying
                continue
        else:
            live = []
        for c in live:
            if not _is_connected(c):
                continue
            connected += 1
            if id(c) not in pooled_ids:
                outside += 1
            state = getattr(getattr(c, "maintenance_state", None), "name", None)
            if state == "MAINTENANCE":
                relaxed += 1
            elif state == "MOVING":
                moving += 1
        return {
            "connected": connected,
            "connected_in_use": connected_in_use,
            "connected_idle": connected_idle,
            "connected_outside_pools": outside,
            "open_sockets_counter": self.connects_total - self.disconnects_total,
            "pool_in_use": pool_in_use,
            "pool_idle_objects": pool_idle,
            "pools": len(pools),
            "maintenance_state": relaxed,
            "moving_state": moving,
        }

    def snapshot(self, name: str, details: bool = False):
        g = self.gauges()
        g["t"] = round(time.time(), 6)
        if details:
            g["connected_peers"] = dict(
                Counter(_peer(c) for c in list(self.live) if _is_connected(c))
            )
        self.snapshots[name] = g
        self.event("snapshot", name=name, **g)

    # -- output ---------------------------------------------------------------

    def flush(self, include_current: bool = False):
        now = int(time.time())
        with self._lock:
            done = sorted(t for t in self._seconds if include_current or t < now)
            rows = [(t, self._seconds.pop(t)) for t in done]
        with self._write_lock:
            for t, s in rows:
                self._accumulate(s)
                if not self._ts.closed:
                    self._ts.write(json.dumps(s.row(t)) + "\n")

    def _accumulate(self, s: _Second):
        self.totals["ops"] += s.ops
        self.totals["ok"] += s.ok
        self.totals["failed"] += sum(s.failed.values())
        self.totals["recovered"] += s.recovered
        for name, counter in (
            ("failed", s.failed),
            ("wire_errors", s.wire_errors),
            ("retry_failures", s.retry_failures),
            ("connect_failures", s.connect_failures),
            ("notifications", s.notifications),
        ):
            for key, n in counter.items():
                self.totals[f"{name}:{key}"] += n

    def sample_forever(self):
        while not self._finished:
            time.sleep(SAMPLE_INTERVAL)
            try:
                row = {"k": "g", "t": round(time.time(), 3), **self.gauges()}
                with self._write_lock:
                    if not self._ts.closed:
                        self._ts.write(json.dumps(row) + "\n")
                self.flush()
            except Exception:
                self.event("addon_error", where="sampler", error=traceback.format_exc())

    def finish(self, reason: str):
        if self._finished:
            return
        self._finished = True
        self.flush(include_current=True)
        totals = dict(self.totals)
        summary = {
            "pid": os.getpid(),
            "reason": reason,
            "started": self.started,
            "finished": time.time(),
            "totals": totals,
            "connects_total": self.connects_total,
            "disconnects_total": self.disconnects_total,
            "first_failure": self.first_failure,
            "last_failure": self.last_failure,
            "snapshots": self.snapshots,
            "hooks": self.hooks,
            "skipped_hooks": self.skipped,
            "redis_py": _redis_version(),
        }
        (OUT_DIR / "summary.json").write_text(json.dumps(summary, indent=2))
        with self._write_lock:
            self._ts.close()
            self._ev.close()


def _pool_connections(pool) -> tuple[list, list]:
    """Free and in-use connection objects of a pool or an asyncio ClusterNode."""
    if hasattr(pool, "_get_in_use_connections"):
        free = [c for c in list(pool._get_free_connections()) if c is not None]
        used = [c for c in list(pool._get_in_use_connections()) if c is not None]
        return free, used
    if hasattr(pool, "_connections") and hasattr(pool, "_free"):
        free = list(pool._free)
        free_ids = {id(c) for c in free}
        used = [c for c in list(pool._connections) if id(c) not in free_ids]
        return free, used
    return [], []


def _redis_version() -> str | None:
    mod = sys.modules.get("redis")
    if mod is None:
        return None
    return f"{getattr(mod, '__version__', '?')} {getattr(mod, '__file__', '?')}"


# Set by install(); every hook runs only after that
REC: Recorder = None  # type: ignore[assignment]


# -- patch helpers ------------------------------------------------------------


def _wrap(cls, name: str, make):
    """Replace cls.<name> (defined on cls itself) with make(original)."""
    label = f"{cls.__module__}.{cls.__qualname__}.{name}" if cls else name
    orig = cls.__dict__.get(name) if cls is not None else None
    if orig is None:
        REC.skipped.append(label)
        return
    if getattr(orig, "__stats_addon__", False):
        return
    wrapped = make(orig)
    functools.update_wrapper(wrapped, orig)
    wrapped.__stats_addon__ = True
    setattr(cls, name, wrapped)
    REC.hooks.append(label)


def _register_on_init(cls):
    def make(orig):
        def __init__(self, *args, **kwargs):
            orig(self, *args, **kwargs)
            REC.add_pool(self)

        return __init__

    _wrap(cls, "__init__", make)


def _caller(do) -> str:
    name = getattr(do, "__qualname__", None) or type(do).__name__
    return name.replace(".<locals>.<lambda>", "").replace(".<locals>", "")


# -- redis-py patches ---------------------------------------------------------


def _patch_sync_connection(mod):
    conn_cls = getattr(mod, "AbstractConnection", None)

    def make_connect(orig):
        def connect_check_health(self, *args, **kwargs):
            was = _is_connected(self)
            try:
                result = orig(self, *args, **kwargs)
            except Exception as e:
                if not was:
                    REC.connect_failed(self, e)
                raise
            if not was and _is_connected(self):
                REC.connected(self)
            return result

        return connect_check_health

    def make_disconnect(orig):
        def disconnect(self, *args, **kwargs):
            was = _is_connected(self)
            try:
                return orig(self, *args, **kwargs)
            finally:
                if was and not _is_connected(self):
                    REC.disconnected()

        return disconnect

    def make_io(orig):
        def io(self, *args, **kwargs):
            try:
                return orig(self, *args, **kwargs)
            except Exception as e:
                REC.wire_error(e)
                raise

        return io

    _wrap(conn_cls, "connect_check_health", make_connect)
    _wrap(conn_cls, "disconnect", make_disconnect)
    _wrap(conn_cls, "send_packed_command", make_io)
    _wrap(conn_cls, "read_response", make_io)
    _register_on_init(getattr(mod, "ConnectionPool", None))


def _patch_async_connection(mod):
    conn_cls = getattr(mod, "AbstractConnection", None)

    def make_connect(orig):
        async def connect_check_health(self, *args, **kwargs):
            was = _is_connected(self)
            try:
                result = await orig(self, *args, **kwargs)
            except Exception as e:
                if not was:
                    REC.connect_failed(self, e)
                raise
            if not was and _is_connected(self):
                REC.connected(self)
            return result

        return connect_check_health

    def make_disconnect(orig):
        async def disconnect(self, *args, **kwargs):
            was = _is_connected(self)
            try:
                return await orig(self, *args, **kwargs)
            finally:
                if was and not _is_connected(self):
                    REC.disconnected()

        return disconnect

    def make_io(orig):
        async def io(self, *args, **kwargs):
            try:
                return await orig(self, *args, **kwargs)
            except Exception as e:
                REC.wire_error(e)
                raise

        return io

    _wrap(conn_cls, "connect_check_health", make_connect)
    _wrap(conn_cls, "disconnect", make_disconnect)
    _wrap(conn_cls, "send_packed_command", make_io)
    _wrap(conn_cls, "read_response", make_io)
    _register_on_init(getattr(mod, "ConnectionPool", None))


def _patch_async_cluster(mod):
    _register_on_init(getattr(mod, "ClusterNode", None))


def _patch_retry(mod, is_async: bool):
    def make(orig):
        if is_async:

            async def call_with_retry(self, do, fail, *args, **kwargs):
                caller = _caller(do)

                def counting_fail(*fail_args):
                    REC.retry_failure(caller)
                    return fail(*fail_args)

                return await orig(self, do, counting_fail, *args, **kwargs)

        else:

            def call_with_retry(self, do, fail, *args, **kwargs):
                caller = _caller(do)

                def counting_fail(*fail_args):
                    REC.retry_failure(caller)
                    return fail(*fail_args)

                return orig(self, do, counting_fail, *args, **kwargs)

        return call_with_retry

    _wrap(getattr(mod, "Retry", None), "call_with_retry", make)


def _notification_wrapper(kind: str, is_async: bool, pool_handler: bool):
    def details(handler, notification):
        conn = getattr(handler, "connection", None)
        peer = _peer(conn) if conn is not None else None
        extra = {}
        if pool_handler:
            # Handler copies per connection share the pool: a handoff is one
            # (pool, MOVING id) pair, however many connections receive it
            extra["pool"] = id(getattr(handler, "pool", None))
        return peer, extra

    def make(orig):
        if is_async:

            async def handle_notification(self, notification, *args, **kwargs):
                try:
                    peer, extra = details(self, notification)
                    REC.notification(kind, notification, peer, **extra)
                except Exception:
                    pass
                return await orig(self, notification, *args, **kwargs)

        else:

            def handle_notification(self, notification, *args, **kwargs):
                try:
                    peer, extra = details(self, notification)
                    REC.notification(kind, notification, peer, **extra)
                except Exception:
                    pass
                return orig(self, notification, *args, **kwargs)

        return handle_notification

    return make


def _patch_maint(mod, is_async: bool):
    prefix = "Async" if is_async else ""
    for cls_name, kind, pool_handler in (
        ("MaintNotificationsPoolHandler", "pool", True),
        ("MaintNotificationsConnectionHandler", "connection", False),
        ("OSSMaintNotificationsHandler", "oss_cluster", False),
    ):
        cls = getattr(mod, prefix + cls_name, None)
        label = ("async_" if is_async else "") + kind
        _wrap(
            cls,
            "handle_notification",
            _notification_wrapper(label, is_async, pool_handler),
        )


# -- app patches --------------------------------------------------------------


def _patch_metrics(mod):
    collector = getattr(mod, "MetricsCollector", None)

    def make_record(orig):
        def record_operation(
            self, operation, duration, success, error_type=None, *args, **kwargs
        ):
            result = orig(
                self, operation, duration, success, error_type, *args, **kwargs
            )
            REC.operation(duration, success, error_type)
            return result

        return record_operation

    _wrap(collector, "record_operation", make_record)

    if REDIS_OTEL:

        def make_init(orig):
            def __init__(self, *args, **kwargs):
                orig(self, *args, **kwargs)
                try:
                    from redis.observability import (
                        OTelConfig,
                        get_observability_instance,
                    )

                    get_observability_instance().init(OTelConfig())
                    REC.event("redis_otel_enabled")
                except Exception as e:
                    REC.event("addon_error", where="redis_otel", error=repr(e))

            return __init__

        _wrap(collector, "__init__", make_init)


def _patch_test_runner(mod):
    def make_stop(orig, is_async: bool):
        if is_async:

            async def _stop(self, *args, **kwargs):
                REC.event("stop_start")
                REC.snapshot("at_stop", details=True)
                return await orig(self, *args, **kwargs)

            return _stop

        def stop(self, *args, **kwargs):
            if not self._stop_event.is_set():
                REC.event("stop_start")
                REC.snapshot("at_stop", details=True)
            return orig(self, *args, **kwargs)

        return stop

    def make_final(orig):
        def _output_final_summary(self, *args, **kwargs):
            # Clients are closed by now: anything still connected is leaked
            REC.snapshot("after_close", details=True)
            REC.event("final_summary")
            try:
                return orig(self, *args, **kwargs)
            finally:
                REC.finish("final_summary")

        return _output_final_summary

    _wrap(getattr(mod, "TestRunner", None), "stop", lambda o: make_stop(o, False))
    _wrap(getattr(mod, "AsyncTestRunner", None), "_stop", lambda o: make_stop(o, True))
    _wrap(getattr(mod, "_BaseTestRunner", None), "_output_final_summary", make_final)


def _patch_redis_client(mod):
    # The runners close the clients after the workers stopped: a connection
    # still in use at the first close is stuck.
    def before_close():
        if "before_close" not in REC.snapshots:
            REC.snapshot("before_close", details=True)

    def make_close(orig, is_async: bool):
        if is_async:

            async def close(self, *args, **kwargs):
                before_close()
                return await orig(self, *args, **kwargs)

            return close

        def close(self, *args, **kwargs):
            before_close()
            return orig(self, *args, **kwargs)

        return close

    _wrap(getattr(mod, "RedisClient", None), "close", lambda o: make_close(o, False))
    _wrap(
        getattr(mod, "AsyncRedisClient", None), "close", lambda o: make_close(o, True)
    )


PATCHES = {
    "redis.connection": _patch_sync_connection,
    "redis.asyncio.connection": _patch_async_connection,
    "redis.asyncio.cluster": _patch_async_cluster,
    "redis.retry": lambda m: _patch_retry(m, False),
    "redis.asyncio.retry": lambda m: _patch_retry(m, True),
    "redis.maint_notifications": lambda m: _patch_maint(m, False),
    "redis.asyncio.maint_notifications": lambda m: _patch_maint(m, True),
    "metrics": _patch_metrics,
    "test_runner": _patch_test_runner,
    "redis_client": _patch_redis_client,
}


# -- import hook --------------------------------------------------------------


class _PatchingLoader(importlib.abc.Loader):
    def __init__(self, loader, patch):
        self._loader = loader
        self._patch = patch

    def create_module(self, spec):
        return self._loader.create_module(spec)

    def exec_module(self, module):
        self._loader.exec_module(module)
        try:
            self._patch(module)
        except Exception:
            REC.event(
                "addon_error",
                where=f"patch {module.__name__}",
                error=traceback.format_exc(),
            )

    def __getattr__(self, name):
        return getattr(self._loader, name)


class _PostImportFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        patch = PATCHES.get(name)
        if patch is None:
            return None
        for finder in sys.meta_path:
            if finder is self or not hasattr(finder, "find_spec"):
                continue
            spec = finder.find_spec(name, path, target)
            if spec is not None:
                break
        else:
            return None
        if spec.loader is None:
            return spec
        del PATCHES[name]  # patch once
        spec.loader = _PatchingLoader(spec.loader, patch)
        return spec


def install():
    global REC
    if REC is not None:
        return
    REC = Recorder()
    for name in [n for n in PATCHES if n in sys.modules]:
        PATCHES.pop(name)(sys.modules[name])
    sys.meta_path.insert(0, _PostImportFinder())
    threading.Thread(
        target=REC.sample_forever, name="stats-addon-sampler", daemon=True
    ).start()
    atexit.register(REC.finish, "atexit")
    REC.event("addon_installed", pid=os.getpid(), argv=sys.argv)
