"""Storage architecture benchmark: JSONL variants vs SQLite WAL.

Replays the ACTUAL historical event stream (18 000 events from 45 saved rounds)
and a synthetic stress stream, through four writers, and measures what a storage
choice actually costs a 1-tick-per-second loop:

    sync_jsonl      the shipped JsonlLog: write + flush() per event
    buffered_jsonl  write per event, flush on a byte/time threshold
    async_jsonl     bounded queue + writer thread, batched flushes
    sqlite_wal      sqlite3, WAL, one batched transaction per N events

Metrics: enqueue latency (what the gameplay loop pays), write throughput, CPU
time, RSS delta, disk volume, syscall count (via /proc rchar+wchar), flush
frequency, plus query latency and historical-analysis capability, crash recovery
and data integrity.

Usage: .venv/bin/python tools/benchmark_storage.py [--json-out path]
Nothing here touches a device or the network.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import sqlite3
import statistics
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


# --------------------------------------------------------------------- inputs
def load_historical_events() -> list[dict]:
    """Every event from the saved round/run logs, in file order."""
    events: list[dict] = []
    for d in (ROOT / "logs" / "rounds", ROOT / "logs" / "runs"):
        if not d.exists():
            continue
        for f in sorted(d.glob("*.jsonl")):
            for line in f.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(rec, dict):
                    events.append(rec)
    return events


def synthetic_stress(n: int = 60000) -> list[dict]:
    """A dense, realistic stress stream: no idle gaps, wide payloads."""
    out: list[dict] = []
    kinds = ("state", "action", "serve_verify", "tap", "clock", "decide")
    for i in range(n):
        kind = kinds[i % len(kinds)]
        rec = {"ts": 1795433051.0 + i * 0.25, "kind": kind, "frame": i % 800}
        if kind == "action":
            rec["result"] = {"action": {"type": "SERVE_CUSTOMER", "customer": f"customer_{i % 3}",
                                        "item": "burger"},
                             "ok": True, "duration": 1.9, "dispatch_seconds": 1.1,
                             "verify_seconds": 0.9, "attempts": 1,
                             "deltas": [[f"customer_{j}", {"burger": 1}, False] for j in range(3)]}
        elif kind == "serve_verify":
            rec.update({"customer": f"customer_{i % 3}", "ok": i % 4 != 0,
                        "reason": "customer_slot_0 burger count decreased",
                        "source": "after_frame", "outcome": "probable_success",
                        "evidence": "item_count_decreased", "batch_size": 3})
        elif kind == "clock":
            rec.update({"remaining": 120.0 - i * 0.25, "fraction": 0.9,
                        "confidence": 0.99, "source": "banner_bar"})
        out.append(rec)
    return out


# ------------------------------------------------------------------- writers
class SyncJsonl:
    name = "sync_jsonl"

    def __init__(self, path: Path):
        self.path = path
        self._fh = path.open("w", encoding="utf-8")
        self.flushes = 0

    def write(self, rec: dict) -> None:
        self._fh.write(json.dumps(rec, default=str) + "\n")
        self._fh.flush()
        self.flushes += 1

    def close(self) -> None:
        self._fh.close()


class BufferedJsonl:
    name = "buffered_jsonl"

    def __init__(self, path: Path, flush_bytes: int = 64 * 1024, flush_seconds: float = 1.0):
        self.path = path
        self._fh = path.open("w", encoding="utf-8")
        self.flushes = 0
        self._pending_bytes = 0
        self._last = time.monotonic()
        self._flush_bytes = flush_bytes
        self._flush_seconds = flush_seconds

    def write(self, rec: dict) -> None:
        line = json.dumps(rec, default=str) + "\n"
        self._fh.write(line)
        self._pending_bytes += len(line)
        if (self._pending_bytes >= self._flush_bytes
                or time.monotonic() - self._last >= self._flush_seconds):
            self._fh.flush()
            self.flushes += 1
            self._pending_bytes = 0
            self._last = time.monotonic()

    def close(self) -> None:
        self._fh.flush()
        self.flushes += 1
        self._fh.close()


class AsyncJsonl:
    name = "async_jsonl"

    def __init__(self, path: Path, max_batch: int = 512, flush_seconds: float = 1.0):
        self.path = path
        self._q: collections.deque[str] = collections.deque()
        self._cv = threading.Condition()
        self._stop = False
        self.dropped = 0
        self.max_queue = 20000
        self.flushes = 0
        self._max_batch = max_batch
        self._flush_seconds = flush_seconds
        self._t = threading.Thread(target=self._run, name="jsonl-writer", daemon=True)
        self._t.start()

    def write(self, rec: dict) -> None:
        line = json.dumps(rec, default=str) + "\n"
        with self._cv:
            if len(self._q) >= self.max_queue:
                # Backpressure is observable, never silent.
                self.dropped += 1
                return
            self._q.append(line)
            if len(self._q) == 1:
                self._cv.notify()

    def _run(self) -> None:
        with self.path.open("w", encoding="utf-8") as fh:
            last_flush = time.monotonic()
            while True:
                with self._cv:
                    if not self._q and not self._stop:
                        self._cv.wait(timeout=self._flush_seconds)
                    batch = []
                    while self._q and len(batch) < self._max_batch:
                        batch.append(self._q.popleft())
                    stop = self._stop and not self._q
                if batch:
                    fh.writelines(batch)
                now = time.monotonic()
                if batch and (now - last_flush >= self._flush_seconds or stop):
                    fh.flush()
                    self.flushes += 1
                    last_flush = now
                if stop:
                    fh.flush()
                    self.flushes += 1
                    return

    def close(self) -> None:
        with self._cv:
            self._stop = True
            self._cv.notify()
        self._t.join(timeout=10.0)


class SqliteWal:
    name = "sqlite_wal"
    SCHEMA = """
    CREATE TABLE IF NOT EXISTS events (
        id       INTEGER PRIMARY KEY AUTOINCREMENT,
        ts       REAL    NOT NULL,
        kind     TEXT    NOT NULL,
        frame    INTEGER,
        session  TEXT,
        payload  TEXT    NOT NULL
    );
    CREATE INDEX IF NOT EXISTS events_kind_ts ON events (kind, ts);
    """
    INSERT = "INSERT INTO events (ts, kind, frame, session, payload) VALUES (?, ?, ?, ?, ?)"

    def __init__(self, path: Path, batch: int = 256, flush_seconds: float = 1.0):
        self.path = path
        self._db = sqlite3.connect(str(path), isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.execute("PRAGMA wal_autocheckpoint=1000")
        self._db.executescript(self.SCHEMA)
        self._db.execute("BEGIN")
        self._pending = 0
        self._batch = batch
        self.commits = 0
        self._last_commit = time.monotonic()
        self._flush_seconds = flush_seconds

    def write(self, rec: dict) -> None:
        self._db.execute(self.INSERT, (
            float(rec.get("ts") or 0.0),
            str(rec.get("kind") or "unknown"),
            rec.get("frame"),
            rec.get("session"),
            json.dumps(rec, default=str),
        ))
        self._pending += 1
        if self._pending >= self._batch:
            self._commit()

    def _commit(self) -> None:
        self._db.execute("COMMIT")
        self.commits += 1
        self._db.execute("BEGIN")
        self._pending = 0
        self._last_commit = time.monotonic()

    @property
    def flushes(self) -> int:
        return self.commits

    def close(self) -> None:
        self._commit()
        self._db.close()


# ------------------------------------------------------------------ measuring
def proc_io() -> tuple[int, int]:
    try:
        with open("/proc/self/io") as f:
            vals = {}
            for line in f:
                k, _, v = line.partition(":")
                vals[k.strip()] = int(v.strip())
            return vals.get("rchar", 0), vals.get("wchar", 0)
    except OSError:
        return 0, 0


def rss_kb() -> int:
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1])
    except OSError:
        pass
    return 0


def cpu_seconds() -> float:
    times = os.times()
    return times.user + times.system


def run_writer(cls, path: Path, events: list[dict], **kw) -> dict:
    """Write `events` through one writer and report what it cost."""
    rchar0, wchar0 = proc_io()
    rss0, cpu0 = rss_kb(), cpu_seconds()
    latencies: list[float] = []
    corpus_bytes = 0
    t_start = time.perf_counter()
    w = cls(path, **kw)
    for rec in events:
        t = time.perf_counter()
        w.write(rec)
        latencies.append((time.perf_counter() - t) * 1e6)  # microseconds
    t_wrote = time.perf_counter()
    w.close()
    t_end = time.perf_counter()
    _rchar1, wchar1 = proc_io()
    rss1, cpu1 = rss_kb(), cpu_seconds()

    size = sum(p.stat().st_size for p in path.parent.glob(path.name + "*") if p.is_file())
    lat = sorted(latencies)

    def pct(q: float) -> float:
        return lat[min(len(lat) - 1, int(q * (len(lat) - 1)))]

    return {
        "writer": cls.name,
        "events": len(events),
        "enqueue_p50_us": round(pct(0.50), 2),
        "enqueue_p95_us": round(pct(0.95), 2),
        "enqueue_p99_us": round(pct(0.99), 2),
        "enqueue_max_us": round(lat[-1], 2),
        "wall_seconds": round(t_end - t_start, 3),
        "flush_seconds": round(t_end - t_wrote, 3),
        "events_per_second": round(len(events) / max(1e-9, t_end - t_start), 1),
        "cpu_seconds": round(cpu1 - cpu0, 3),
        "rss_delta_kb": rss1 - rss0,
        "bytes_written": wchar1 - wchar0,
        "disk_bytes": size,
        "flushes": getattr(w, "flushes", 0),
        "dropped": getattr(w, "dropped", 0),
    }


def sqlite_queries(db_path: Path) -> dict:
    """Query latency for the analyses an operator actually runs after a round."""
    db = sqlite3.connect(str(db_path))
    out: dict[str, float] = {}
    queries = {
        "serve_ok_rate": "SELECT kind, COUNT(*) FROM events WHERE kind IN "
                         "('serve_verify','action') GROUP BY kind",
        "per_frame_action_latency": "SELECT AVG(json_extract(payload,'$.result.duration')) "
                                    "FROM events WHERE kind='action'",
        "kind_histogram": "SELECT kind, COUNT(*) FROM events GROUP BY kind ORDER BY 2 DESC",
        "round_timeline": "SELECT MIN(ts), MAX(ts), COUNT(*) FROM events",
    }
    for name, sql in queries.items():
        t = time.perf_counter()
        db.execute(sql).fetchall()
        out[name] = round((time.perf_counter() - t) * 1000, 3)
    db.close()
    return out


def jsonl_queries(path: Path) -> dict:
    """The same analyses over JSONL: every one is a full parse."""
    out: dict[str, float] = {}

    t = time.perf_counter()
    kinds: collections.Counter = collections.Counter()
    serve = action = 0
    durations: list[float] = []
    lo = hi = None
    for line in path.open(encoding="utf-8"):
        if not line.strip():
            continue
        rec = json.loads(line)
        k = rec.get("kind")
        kinds[k] += 1
        if k == "serve_verify":
            serve += 1
        elif k == "action":
            action += 1
            durations.append(((rec.get("result") or {}).get("duration") or 0.0))
        ts = rec.get("ts")
        if isinstance(ts, (int, float)):
            lo = ts if lo is None else min(lo, ts)
            hi = ts if hi is None else max(hi, ts)
    out["kind_histogram + serve/action + latency + timeline (single pass)"] = \
        round((time.perf_counter() - t) * 1000, 3)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--json-out", default="")
    ap.add_argument("--stress-events", type=int, default=60000)
    args = ap.parse_args()

    historical = load_historical_events()
    stress = synthetic_stress(args.stress_events)
    tmp = ROOT / "logs" / "bench" / f"storage-{time.strftime('%Y%m%d-%H%M%S')}"
    tmp.mkdir(parents=True, exist_ok=True)

    print(f"historical events: {len(historical)}")
    print(f"stress events:     {len(stress)}")
    print(f"scratch dir:       {tmp}")

    writers = [
        (SyncJsonl, {}),
        (BufferedJsonl, {}),
        (AsyncJsonl, {}),
        (SqliteWal, {}),
    ]

    report: dict = {"historical": [], "stress": [], "queries": {}, "integrity": {}}

    for label, corpus in (("historical", historical), ("stress", stress)):
        print(f"\n=== {label} ({len(corpus)} events) ===")
        print(f"{'writer':<16}{'enq p50':>9}{'p95':>9}{'p99':>9}{'max':>9}"
              f"{'ev/s':>10}{'cpu s':>8}{'RSS kB':>8}{'disk':>10}{'flushes':>9}{'dropped':>8}")
        for cls, kw in writers:
            path = tmp / f"{label}-{cls.name}.jsonl" if cls is not SqliteWal \
                else tmp / f"{label}-{cls.name}.db"
            res = run_writer(cls, path, corpus, **kw)
            report[label].append(res)
            print(f"{res['writer']:<16}{res['enqueue_p50_us']:>9.1f}"
                  f"{res['enqueue_p95_us']:>9.1f}{res['enqueue_p99_us']:>9.1f}"
                  f"{res['enqueue_max_us']:>9.1f}{res['events_per_second']:>10.0f}"
                  f"{res['cpu_seconds']:>8.2f}{res['rss_delta_kb']:>8.0f}"
                  f"{res['disk_bytes']/1024:>9.0f}K{res['flushes']:>9}{res['dropped']:>8}")

    # ---- query latency on the historical corpus
    print("\n=== query latency (historical corpus) ===")
    hist_jsonl = tmp / "historical-sync_jsonl.jsonl"
    hist_db = tmp / "historical-sqlite_wal.db"
    if hist_jsonl.exists():
        q = jsonl_queries(hist_jsonl)
        report["queries"]["jsonl"] = q
        for k, v in q.items():
            print(f"  jsonl   {k}: {v} ms")
    if hist_db.exists():
        q = sqlite_queries(hist_db)
        report["queries"]["sqlite"] = q
        for k, v in q.items():
            print(f"  sqlite  {k}: {v} ms")

    # ---- integrity: what a truncated tail does to each format
    print("\n=== crash simulation (truncate at 90%) ===")
    integ: dict = {}
    for name, src in (("jsonl", hist_jsonl), ("sqlite", hist_db)):
        if not src.exists():
            continue
        crash = tmp / f"crash-{src.name}"
        data = src.read_bytes()
        crash.write_bytes(data[: int(len(data) * 0.9)])
        if name == "jsonl":
            good = bad = 0
            for line in crash.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line.strip():
                    continue
                try:
                    json.loads(line)
                    good += 1
                except json.JSONDecodeError:
                    bad += 1
            integ["jsonl"] = {"readable_records": good, "corrupt_lines": bad,
                              "recovery": "line-granular (the torn tail is the only loss)"}
            print(f"  jsonl : {good} readable, {bad} corrupt lines")
        else:
            try:
                db = sqlite3.connect(str(crash))
                n = db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
                ok = db.execute("PRAGMA integrity_check").fetchone()[0]
                db.close()
                integ["sqlite"] = {"readable_records": n, "integrity_check": ok}
                print(f"  sqlite: {n} rows readable, integrity_check={ok}")
            except sqlite3.DatabaseError as exc:
                integ["sqlite"] = {"error": str(exc)}
                print(f"  sqlite: UNREADABLE ({exc})")
    report["integrity"] = integ

    if args.json_out:
        Path(args.json_out).write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"\nreport -> {args.json_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
