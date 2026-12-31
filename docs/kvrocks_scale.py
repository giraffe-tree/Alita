"""Disposable Kvrocks scale-out test. Run with Python 3.9+ without -O."""

import argparse
import binascii
import collections
import concurrent.futures
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from garnet_scale import Conn, Error, wire


def slot(k):
    return binascii.crc_hqx(k.encode(), 0) % 16384


def now():
    return time.time_ns() // 1000000


def ok(c, *args):
    result = c.cmd(*args)
    if result != "OK":
        raise RuntimeError((args, result))


def run(a, root, processes):
    ports = [a.port, a.port + 1]
    ids = ["a" * 40, "b" * 40]

    def start(i):
        port = ports[i]
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", port))
        d = root / str(port)
        d.mkdir(exist_ok=True)
        config = d / "kvrocks.conf"
        config.write_text(
            f"""bind 127.0.0.1
port {port}
dir {d}
workers 2
cluster-enabled yes
persist-cluster-nodes-enabled yes
rocksdb.block_cache_size 32
rocksdb.write_buffer_size 8
migrate-batch-rate-limit-mb {a.rate}
migrate-sequence-gap {a.gap}
"""
            + ("hash-encoding-mode field-expiration\n" if a.hfe else "")
        )
        proc = subprocess.Popen([str(a.binary.resolve()), "-c", str(config)])
        processes.append(proc)
        for _ in range(300):
            if proc.poll() is not None:
                raise RuntimeError("Kvrocks failed to start")
            try:
                c = Conn(port)
            except OSError:
                time.sleep(0.05)
                continue
            c.s.settimeout(120)
            if c.cmd("PING") == "PONG":
                return c
            c.close()
            time.sleep(0.05)
        raise TimeoutError("startup")

    src = start(0)
    topo = f"{ids[0]} 127.0.0.1 {ports[0]} master - 0-16383"
    ok(src, "CLUSTERX", "SETNODEID", ids[0])
    ok(src, "CLUSTERX", "SETNODES", topo, 1)
    fields = [f"F_{1000 + i}" for i in range(30)]
    keys = [str(i).zfill(32) for i in range(a.count)]
    moved = sorted((k for k in keys if slot(k) < 8192), key=slot)
    edge = max((k for k in moved if slot(k) < 2048), key=slot)
    probe = moved[0]
    print("moved", len(moved), "edge slot", slot(edge))

    def put(k, deadline, *pairs):
        return (
            ("HSETEX", k, "PXAT", deadline, "FIELDS", len(pairs) // 2, *pairs)
            if a.hfe
            else ("HSET", k, *pairs)
        )

    def original(k, f):
        return k + f + "x" * 26

    expiry = now() + 600000
    for offset in range(0, len(keys), 100):
        group = keys[offset : offset + 100]
        src.s.sendall(
            b"".join(
                wire(*put(k, expiry, *(v for f in fields for v in (f, original(k, f)))))
                for k in group
            )
        )
        for _ in group:
            result = src.read()
            assert result == (1 if a.hfe else 30), result
    if not a.hfe:
        print(
            "HSETEX",
            src.cmd("HSETEX", probe, "EX", 60, "FIELDS", 1, "extra", "v"),
            "HEXPIRE",
            src.cmd("HEXPIRE", probe, 60, "FIELDS", 1, "extra"),
        )
    ok(src, "FLUSHMEMTABLE")
    dst = start(1)
    ok(dst, "CLUSTERX", "SETNODEID", ids[1])
    topo += f"\n{ids[1]} 127.0.0.1 {ports[1]} master -"
    for c in (src, dst):
        ok(c, "CLUSTERX", "SETNODES", topo, 2)
    expected = {}

    def deadlines(c, k, fs):
        return c.cmd("HPEXPIRETIME", k, "FIELDS", len(fs), *fs)

    if a.hfe:
        assert src.cmd("HPEXPIRE", probe, 800, "FIELDS", 1, fields[-1]) == [1]
        print("probe TTL", deadlines(src, probe, fields[-2:]))

    def renew():
        c = Conn(ports[0])
        time.sleep(0.12)
        result = c.cmd("PEXPIREAT", edge, expiry)
        print("parent renewal", result, c.cmd("PTTL", edge))
        time.sleep(0.6)
        print(
            "after original deadline on source",
            c.cmd("PTTL", edge),
            c.cmd("HGET", edge, fields[0]),
        )
        c.close()
        assert result == 1

    def load(write, targets, stop):
        conns = [Conn(port) for port in ports]
        route = {}
        counts = collections.Counter()
        samples = []
        while not stop.is_set():
            n = len(samples)
            k = targets[n % len(targets)]
            start = time.monotonic()
            value = str(n).zfill(64)
            end = now() + 900000
            cmd = put(k, end, fields[0], value) if write else ("HGET", k, fields[1])
            for _ in range(1000):
                r = conns[route.get(slot(k), 0)].cmd(*cmd)
                if isinstance(r, Error):
                    code = r.split()[0]
                    counts[code] += 1
                    if code == "MOVED" and r.endswith(":" + str(ports[1])):
                        route[slot(k)] = 1
                        continue
                    if code == "TRYAGAIN":
                        time.sleep(0.001)
                        continue
                    raise RuntimeError(r)
                if write:
                    assert r == int(a.hfe), r
                    expected[k] = (value, end)
                elif r != original(k, fields[1]):
                    counts["bad_read"] += 1
                break
            else:
                raise TimeoutError(k)
            samples.append((time.monotonic() - start) * 1000)
            time.sleep(0.0005)
        for c in conns:
            c.close()
        return counts, samples

    stats = [[], []]
    events = [collections.Counter(), collections.Counter()]
    with concurrent.futures.ThreadPoolExecutor(3) as pool:
        for j in range(4):
            lo = 2048 * j
            span = f"{lo}-{lo + 2047}"
            targets = [
                k for k in moved if lo <= slot(k) < lo + 2048 and k not in (edge, probe)
            ]
            stop = threading.Event()
            jobs = [pool.submit(load, w, targets, stop) for w in (False, True)]
            try:
                if not j and a.renew_parent:
                    assert src.cmd("PEXPIRE", edge, 600) == 1
                    renewal = pool.submit(renew)
                t = time.monotonic()
                ok(src, "CLUSTERX", "MIGRATE", span, ids[1], "SYNC")
                elapsed = time.monotonic() - t
                if not j and a.renew_parent:
                    renewal.result()
                for c in (src, dst):
                    ok(c, "CLUSTERX", "SETSLOT", span, "NODE", ids[1], 3 + j)
                print(
                    span, round(elapsed, 3), "s", src.cmd("HGET", targets[0], fields[1])
                )
                time.sleep(0.08)
            finally:
                stop.set()
            for i, job in enumerate(jobs):
                counters, lat = job.result()
                events[i].update(counters)
                stats[i].extend(lat)
    for name, counters, lat in zip(("read", "write"), events, stats):
        lat.sort()
        print(
            name,
            len(lat),
            counters,
            "p99/max ms",
            round(lat[int(0.99 * len(lat))], 2),
            round(max(lat), 2),
            "over200",
            sum(x > 200 for x in lat),
        )
    print("updated", len(expected))
    ok(dst, "FLUSHMEMTABLE")
    print(
        "dst SST bytes",
        sum(p.stat().st_size for p in (root / str(ports[1])).rglob("*.sst")),
    )

    def verify(c, ks):
        bad = collections.Counter()
        for offset in range(0, len(ks), 100):
            batch = ks[offset : offset + 100]
            c.s.sendall(
                b"".join(
                    wire("HMGET", k, *fields)
                    + (wire("HPEXPIRETIME", k, "FIELDS", 30, *fields) if a.hfe else b"")
                    for k in batch
                )
            )
            for k in batch:
                values = [original(k, f) for f in fields]
                ttl = [expiry] * 30
                if k in expected:
                    values[0], ttl[0] = expected[k]
                if a.hfe and k == probe:
                    values[-1], ttl[-1] = None, -2
                for label, want in [("value", values)] + (
                    [("ttl", ttl)] if a.hfe else []
                ):
                    got = c.read()
                    assert isinstance(got, list) and len(got) == 30, got
                    diff = sum(x != y for x, y in zip(got, want))
                    if diff:
                        bad[("parent_" if k == edge else "") + label] += diff
        print(
            "checked",
            len(ks) * 30,
            "mismatches",
            bad,
            "version",
            c.cmd("CLUSTERX", "VERSION"),
        )
        return bad

    print(
        "parent after",
        dst.cmd("PTTL", edge),
        dst.cmd("HLEN", edge),
        dst.cmd("HGET", edge, fields[0]),
    )
    problems = [verify(src, [k for k in keys if slot(k) >= 8192]), verify(dst, moved)]
    dst.close()
    processes[-1].terminate()
    processes[-1].wait(timeout=30)
    dst = start(1)
    problems.append(verify(dst, moved))
    if a.hfe:
        # Separate reproduction for #3635. Avoid HLEN before inserting the new field.
        tmp = "ttl-reuse"
        while slot(tmp) >= 8192:
            tmp += "x"
        assert dst.cmd("HSET", tmp, "old", "v") == 1
        assert dst.cmd("HEXPIRE", tmp, 120, "FIELDS", 1, "old") == [1]
        assert dst.cmd("EXPIRE", tmp, 60) == 1
        assert dst.cmd("HPEXPIRE", tmp, 200, "FIELDS", 1, "old") == [1]
        time.sleep(0.4)
        assert dst.cmd("HGET", tmp, "old") is None
        assert dst.cmd("HSET", tmp, "new", "v") == 1
        print("issue 3635 fresh key PTTL (expect -1)", dst.cmd("PTTL", tmp))
    src.close()
    dst.close()
    if any(problems) or events[0]["bad_read"]:
        raise SystemExit("data mismatch")


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Assertions must be enabled")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--hfe", action="store_true")
    parser.add_argument("--port", type=int, default=17666)
    parser.add_argument("--count", type=int, default=30000)
    parser.add_argument(
        "--renew-parent",
        action="store_true",
        help="exercise upstream PR 3670 timing window",
    )
    parser.add_argument("--gap", type=int, default=10000)
    parser.add_argument("--rate", type=int, default=8)
    processes = []
    with tempfile.TemporaryDirectory() as folder:
        try:
            run(parser.parse_args(), Path(folder), processes)
        finally:
            for proc in processes:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=30)
