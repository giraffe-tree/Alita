"""Single-node Kvrocks locality test, Python 3.9+. Synthetic data only."""

import argparse
import csv
import hashlib
import json
import random
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from garnet_scale import Conn, wire

FIELDS = [f"F_{i}" for i in range(1000, 1030)]
LAYOUTS = ("hash", "uid", "field")


def uid(i):
    return hashlib.sha256(str(i).encode()).hexdigest()[:32]


def value(u, f):
    return hashlib.sha256((u + f).encode()).hexdigest()


def key(layout, u, f):
    return u + ":" + f if layout == "uid" else f + ":" + u


def check(v, w):
    if v != w:
        raise RuntimeError((str(v)[:140], str(w)[:140]))


def load(c, layout, n):
    end = int(time.time() * 1000) + 86400000
    for start in range(0, n, 32):
        requests = []
        for i in range(start, min(n, start + 32)):
            u = uid(i)
            if layout == "hash":
                requests.append(
                    wire(
                        "HSETEX",
                        u,
                        "PXAT",
                        end,
                        "FIELDS",
                        30,
                        *(a for f in FIELDS for a in (f, value(u, f))),
                    )
                )
            else:
                requests.extend(
                    wire("SET", key(layout, u, f), value(u, f), "PXAT", end)
                    for f in FIELDS
                )
        c.s.sendall(b"".join(requests))
        for _ in requests:
            check(c.read(), 1 if layout == "hash" else "OK")
    check(c.cmd("FLUSHMEMTABLE"), "OK")
    check(c.cmd("COMPACT"), "OK")
    for _ in range(1200):
        time.sleep(0.1)
        if "is_compacting:no" in c.cmd("INFO", "rocksdb").replace(" ", ""):
            break
    else:
        raise TimeoutError(c.cmd("INFO", "rocksdb"))
    u = uid(0)
    if layout == "hash":
        check(c.cmd("HPEXPIRETIME", u, "FIELDS", 30, *FIELDS), [end] * 30)
    else:
        for f in FIELDS:
            check(c.cmd("PEXPIRETIME", key(layout, u, f)), end)


def query(layout, u, fs):
    if layout == "hash":
        req = wire("HMGET", u, *fs)
    else:
        req = wire("MGET", *(key(layout, u, f) for f in fs))
    return req, wire(*(value(u, f) for f in fs))


def execute(c, pairs):
    times = []
    for req, expected in pairs:
        t = time.perf_counter_ns()
        c.s.sendall(req)
        data = c.s.recv(len(expected))
        while len(data) < len(expected):
            if not data or data.startswith(b"-"):
                raise RuntimeError(data[:120])
            part = c.s.recv(len(expected) - len(data))
            if not part:
                raise EOFError
            data += part
        times.append((time.perf_counter_ns() - t) / 1000)
        check(data, expected)
    return times


def counters(c):
    s = json.loads(c.cmd("STATS"))
    return [s["rocksdb.block.cache.data." + k] for k in ("miss", "hit", "bytes.insert")]


def bench(c, a, layout, size, sst, writer):
    for n in (1, 5, 10, 30):
        lat = []
        counts = [0, 0, 0]
        for r in range(a.rounds):
            rng = random.Random(880 + r)
            pairs = [
                query(layout, uid(i), sorted(rng.sample(FIELDS, n)))
                for i in rng.sample(range(a.entities), a.samples)
            ]
            check(c.cmd("FLUSHBLOCKCACHE"), "OK")
            execute(c, pairs)
            before = counters(c)
            lat += execute(c, pairs)
            counts = [v + x - y for v, x, y in zip(counts, counters(c), before)]
        lat.sort()
        writer.writerow(
            [
                layout,
                size,
                n,
                len(lat),
                sst,
                len(pairs[0][0]),
                *[round(v / len(lat), 3) for v in counts],
                round(statistics.median(lat), 2),
                round(lat[int(0.99 * len(lat))], 2),
                round(1e6 / statistics.mean(lat)),
            ]
        )
        sys.stdout.flush()


def run(a, d, layout, size, writer):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    config = d / "kvrocks.conf"
    config.write_text(f"""bind 127.0.0.1
port {port}
dir {d}
workers 2
rocksdb.block_cache_size {size}
rocksdb.block_size 16384
rocksdb.compression lz4
rocksdb.write_buffer_size 64
hash-encoding-mode field-expiration
""")
    with (d / "output").open("w") as log:
        p = subprocess.Popen(
            [str(a.binary.resolve()), "-c", str(config)], stdout=log, stderr=log
        )
        try:
            for _ in range(200):
                if p.poll() is not None:
                    raise RuntimeError((d / "output").read_text()[-1000:])
                try:
                    c = Conn(port)
                    break
                except OSError:
                    time.sleep(0.05)
            else:
                raise TimeoutError("startup")
            c.s.settimeout(10)
            c.s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            check(c.cmd("PING"), "PONG")
            if size == 4:
                load(c, layout, a.entities)
            sst = sum(f.stat().st_size for f in d.rglob("*.sst"))
            if not sst:
                raise RuntimeError("No SST")
            bench(c, a, layout, size, sst, writer)
            c.close()
        finally:
            if p.poll() is None:
                p.terminate()
                p.wait(30)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--entities", type=int, default=10000)
    parser.add_argument("--samples", type=int, default=1000)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--layouts", nargs="+", choices=LAYOUTS, default=LAYOUTS)
    a = parser.parse_args()
    w = csv.writer(sys.stdout, lineterminator="\n")
    w.writerow(
        [
            "layout",
            "cache_MiB",
            "fields",
            "requests",
            "sst_bytes",
            "request_bytes",
            "miss_per_req",
            "hit_per_req",
            "insert_bytes_per_req",
            "p50_us",
            "p99_us",
            "serial_qps",
        ]
    )
    for layout in a.layouts:
        with tempfile.TemporaryDirectory() as folder:
            for cache in (4, 128):
                run(a, Path(folder), layout, cache, w)
