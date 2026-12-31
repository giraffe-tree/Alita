"""Disposable two-node String TTL regression for Kvrocks. Python 3.9+."""

import argparse
import collections
import concurrent.futures
import socket
import subprocess
import tempfile
import time
from pathlib import Path

from garnet_scale import Conn, Error, wire
from kvrocks_scale import now, ok, slot


def check(x, y):
    if x != y:
        raise RuntimeError((x, y))


def run(binary, root, procs, compact):
    ports = []
    for _ in range(2):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            ports.append(s.getsockname()[1])
    if ports[0] == ports[1]:
        raise RuntimeError("duplicate port")

    def start(i):
        d = root / str(i)
        d.mkdir(exist_ok=True)
        conf = d / "kvrocks.conf"
        conf.write_text(f"""bind 127.0.0.1
port {ports[i]}
dir {d}
workers 2
cluster-enabled yes
persist-cluster-nodes-enabled yes
rocksdb.block_cache_size 32
rocksdb.write_buffer_size 8
migrate-batch-rate-limit-mb 1
""")
        with (d / "server.log").open("ab") as log:
            p = subprocess.Popen([str(binary), "-c", str(conf)], stdout=log, stderr=log)
        procs.append(p)
        for _ in range(200):
            if p.poll() is not None:
                raise RuntimeError((d / "server.log").read_text()[-400:])
            try:
                c = Conn(ports[i])
            except OSError:
                time.sleep(0.05)
                continue
            check(c.cmd("PING"), "PONG")
            c.s.settimeout(60)
            return c
        raise TimeoutError("startup")

    a, b = "a" * 40, "b" * 40
    src = start(0)
    ok(src, "CLUSTERX", "SETNODEID", a)
    topo = f"{a} 127.0.0.1 {ports[0]} master - 0-16383"
    ok(src, "CLUSTERX", "SETNODES", topo, 1)
    tags = collections.defaultdict(list)
    for i in range(100000):
        u = str(i).zfill(32)
        tags[slot(u)].append(u)

    def key(u, j):
        return "{" + u + "}:F_" + str(1000 + j)

    groups = []
    expected = {}
    deadline = now() + 600000
    for lo in (0, 2048, 4096, 6144, 8192):
        us = (
            [tags[lo][0]]
            + [tags[i][0] for i in range(lo + 2, lo + 2002, 5) if tags[i]]
            + [tags[lo + 2047][0]]
        )
        groups.append(us)
        for u in us:
            batch = []
            for j in range(30):
                k = key(u, j)
                v = u + str(j).zfill(32)
                expected[k] = (v, deadline)
                batch.append(wire("SET", k, v, "PXAT", deadline))
            src.s.sendall(b"".join(batch))
            for _ in batch:
                check(src.read(), "OK")
    ok(src, "FLUSHMEMTABLE")
    dst = start(1)
    ok(dst, "CLUSTERX", "SETNODEID", b)
    topo += f"\n{b} 127.0.0.1 {ports[1]} master -"
    for c in (src, dst):
        ok(c, "CLUSTERX", "SETNODES", topo, 2)
    print("keys", len(expected), "groups", list(map(len, groups)))
    admin = Conn(ports[0])
    admin.s.settimeout(120)
    log = root / "0" / "server.log"
    events = collections.Counter()
    controls = []

    def verify(c, keys, label):
        errors = collections.Counter()
        for i in range(0, len(keys), 100):
            ks = keys[i : i + 100]
            c.s.sendall(b"".join(wire("GET", k) + wire("PEXPIRETIME", k) for k in ks))
            for k in ks:
                val, expiry = expected[k]
                if c.read() != val:
                    errors["value"] += 1
                if c.read() != expiry:
                    errors["deadline"] += 1
        print(label, len(keys), dict(errors))
        return sum(errors.values())

    failures = 0
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        for part, us in enumerate(groups[:-1]):
            lo = part * 2048
            span = f"{lo}-{lo + 2047}"
            probes = [key(u, j) for u in (us[0], us[-1]) for j in range(30)]
            h = "{" + us[-1] + "}:control"
            controls.append(h)
            check(src.cmd("HSET", h, "f", "v"), 1)
            old = now() + 600
            for k in probes + [h]:
                check(src.cmd("PEXPIREAT", k, old), 1)
            t = time.monotonic()
            job = pool.submit(ok, admin, "CLUSTERX", "MIGRATE", span, b, "SYNC")
            while f"Migrating snapshot of slot(s) {span} " not in log.read_text():
                if job.done() or now() >= old:
                    raise RuntimeError("snapshot not observed in time")
                time.sleep(0.002)
            time.sleep(0.12)
            for i, k in enumerate(probes):
                end = deadline + 1000 + i
                if i % 3 == 0:
                    check(src.cmd("PEXPIREAT", k, end), 1)
                    expected[k] = (expected[k][0], end)
                elif i % 3 == 1:
                    v = "new" + str(i).zfill(61)
                    ok(src, "SET", k, v, "PXAT", end)
                    expected[k] = (v, end)
                else:
                    expected[k] = (None, -2)
            check(src.cmd("PEXPIREAT", h, deadline), 1)
            margin = old - now()
            if margin <= 0:
                raise RuntimeError("missed renewal window")
            verified = False
            n = 0
            while not job.done():
                if not verified and now() > old + 50:
                    failures += verify(src, probes, "source after old deadline")
                    check(src.cmd("HGET", h, "f"), "v")
                    if (
                        job.done()
                        or f"Succeed to migrate snapshot range, slot(s): {span},"
                        in log.read_text()
                    ):
                        raise RuntimeError("snapshot already finished")
                    if compact:
                        for node in (src, dst):
                            ok(node, "FLUSHMEMTABLE")
                            ok(node, "COMPACT")
                        print(
                            "compaction requested during snapshot",
                            not job.done()
                            and f"Succeed to migrate snapshot range, slot(s): {span},"
                            not in log.read_text(),
                        )
                    verified = True
                u = us[1 + n % (len(us) - 2)]
                k = key(u, n % 30)
                val = str(n + 1).zfill(64)
                expiry = now() + 900000
                c = src
                for _ in range(500):
                    r = c.cmd("SET", k, val, "PXAT", expiry)
                    if not isinstance(r, Error):
                        check(r, "OK")
                        expected[k] = (val, expiry)
                        events["writes"] += 1
                        break
                    code = r.split()[0]
                    events[code] += 1
                    if code == "TRYAGAIN":
                        time.sleep(0.001)
                    elif code == "MOVED" and r.endswith(":" + str(ports[1])):
                        c = dst
                    else:
                        raise RuntimeError(r)
                else:
                    raise TimeoutError("write retries")
                time.sleep(0.001)
                n += 1
            job.result()
            if not verified:
                raise RuntimeError("insufficient migration duration")
            for c in (src, dst):
                ok(c, "CLUSTERX", "SETSLOT", span, "NODE", b, 3 + part)
            if not str(src.cmd("GET", probes[0])).startswith("MOVED "):
                raise RuntimeError("old route")
            print(
                span,
                "elapsed",
                round(time.monotonic() - t, 3),
                "renewal margin ms",
                margin,
            )
            failures += verify(dst, probes, "destination after cutover")
    print("load", dict(events))
    admin.close()

    def allkeys(gs):
        return [key(u, j) for us in gs for u in us for j in range(30)]

    def target(c):
        check(str(c.cmd("CLUSTERX", "VERSION")), "6")
        print(
            "hash controls",
            [
                (c.cmd("PEXPIRETIME", h) == deadline, c.cmd("HGET", h, "f"))
                for h in controls
            ],
        )
        return verify(c, allkeys(groups[:-1]), "moved")

    failures += verify(src, allkeys(groups[-1:]), "retained")
    failures += target(dst)
    ok(dst, "FLUSHMEMTABLE")
    dst.close()
    procs[-1].terminate()
    procs[-1].wait(30)
    dst = start(1)
    failures += target(dst)
    dst.close()
    src.close()
    check(failures, 0)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--compact", action="store_true")
    args = parser.parse_args()
    ps = []
    with tempfile.TemporaryDirectory() as folder:
        try:
            run(args.binary.resolve(), Path(folder), ps, args.compact)
        finally:
            for p in ps:
                if p.poll() is None:
                    p.terminate()
                    p.wait(30)
