"""Disposable two-node Garnet test. Python 3.9+, set DOTNET_ROOT if needed."""

import argparse
import binascii
import collections
import os
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path


def wire(*args):
    parts = [str(x).encode() for x in args]
    return b"*%d\r\n" % len(parts) + b"".join(
        b"$%d\r\n" % len(x) + x + b"\r\n" for x in parts
    )


class Error(str):
    pass


class Conn:
    def __init__(self, port):
        self.s = socket.create_connection(("127.0.0.1", port), 3)
        self.f = self.s.makefile("rb")

    def read(self):
        line = self.f.readline()
        if not line:
            raise EOFError
        t, v = line[:1], line[1:-2]
        if t == b"-":
            return Error(v.decode())
        if t == b"+":
            return v.decode()
        if t == b":":
            return int(v)
        n = int(v)
        if n == -1:
            return None
        if t == b"*":
            return [self.read() for _ in range(n)]
        assert t == b"$"
        return self.f.read(n + 2)[:-2].decode()

    def cmd(self, *args):
        self.s.sendall(wire(*args))
        return self.read()

    def close(self):
        self.f.close()
        self.s.close()


def main(a, root, procs):
    src, dst = a.port, a.port + 1

    def start(port):
        folder = Path(root) / str(port)
        folder.mkdir(exist_ok=True)
        flags = [
            "--bind",
            "127.0.0.1",
            "--cluster",
            "--cluster-address",
            "127.0.0.1",
            "--storage-tier",
            "--logdir",
            "data",
            "--checkpointdir",
            "data",
            "--memory",
            "64m",
            "--index",
            "4m",
            "--page",
            "1m",
            "--segment",
            "16m",
            "--aof",
            "--aof-memory",
            "32m",
            "--aof-page-size",
            "4m",
            "--aof-segment-size",
            "32m",
            "--recover",
        ]
        with (folder / "server.log").open("a") as log:
            p = subprocess.Popen(
                [a.server, "--port", str(port), *flags],
                cwd=folder,
                stdout=log,
                stderr=log,
            )
        procs.append(p)
        for _ in range(300):
            time.sleep(0.05)
            if p.poll() is not None:
                break
            try:
                c = Conn(port)
                if c.cmd("PING") == "PONG" and p.poll() is None:
                    return c
            except OSError:
                pass
        raise RuntimeError((folder / "server.log").read_text()[-1000:])

    def ok(v):
        assert v == "OK", v

    def transaction(key, fields, values, expiry):
        return (
            wire("MULTI")
            + wire("HSET", key, *[x for pair in zip(fields, values) for x in pair])
            + wire("HPEXPIREAT", key, expiry, "FIELDS", len(fields), *fields)
            + wire("EXEC")
        )

    def send(c, payload):
        c.s.sendall(payload)
        return [c.read() for _ in range(4)]

    for port in (src, dst):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", port))
    c = start(src)
    ok(c.cmd("CLUSTER", "SET-CONFIG-EPOCH", 1))
    ok(c.cmd("CLUSTER", "ADDSLOTSRANGE", 0, 16383))
    fs = ["F_" + str(1000 + i) for i in range(30)]
    keys = [str(i).zfill(32) for i in range(a.count)]
    moved = [k for k in keys if binascii.crc_hqx(k.encode(), 0) % 16384 < 8192]

    def stamp():
        return int(time.time() * 1000)

    # Both fields start with a short TTL. Renew just one before either expires.
    probe_key = "ttl-probe"
    assert send(c, transaction(probe_key, fs[:2], ["a", "b"], stamp() + 800))[-1] == [
        2,
        [1, 1],
    ]
    time.sleep(0.2)
    renewed = stamp() + 60000
    assert send(c, transaction(probe_key, fs[:1], ["new"], renewed))[-1] == [0, [1]]
    time.sleep(0.8)
    assert c.cmd("HMGET", probe_key, *fs[:2]) == ["new", None]
    assert c.cmd("HPEXPIRETIME", probe_key, "FIELDS", 2, *fs[:2]) == [renewed, -2]
    assert c.cmd("DEL", probe_key) == 1
    print("Independent field expiry and renewal verified", flush=True)

    expiry = stamp() + 1800000
    print("seed", len(keys), "moving", len(moved), flush=True)
    for k in keys:
        result = send(c, transaction(k, fs, [k + f + "x" * 26 for f in fs], expiry))
        assert result[-1] == [30, [1] * 30], result

    def disk(c):
        print(
            [
                v
                for v in c.cmd("INFO", "STORE").splitlines()
                if v.startswith(
                    ("Log.HeadAddress", "Log.FlushedUntilAddress", "Log.TailAddress")
                )
            ],
            flush=True,
        )

    disk(c)
    b = start(dst)
    ok(b.cmd("CLUSTER", "SET-CONFIG-EPOCH", 2))
    ok(c.cmd("CLUSTER", "MEET", "127.0.0.1", dst))
    for _ in range(100):
        time.sleep(0.1)
        if all(x.cmd("CLUSTER", "NODES").count("connected") == 2 for x in [b, c]):
            break
    else:
        raise RuntimeError("meet failed")
    k = moved[-1]
    assert c.cmd("HPEXPIRE", k, 3000, "FIELDS", 1, fs[2]) == [1]
    stats = collections.Counter()
    lat = collections.defaultdict(list)
    latest = {}
    phase = "before"
    stop = threading.Event()

    def worker(write):
        con = {p: Conn(p) for p in (src, dst)}
        route = {}
        i = 0
        try:
            while not stop.is_set():
                group = phase
                key = moved[i % len(moved)]
                i += 1
                t = time.monotonic()
                val = str(i)
                deadline = stamp() + 600000
                for attempt in range(6):
                    if a.backoff and attempt >= 2:
                        time.sleep(0.002 * (attempt - 1))
                    conn = con[route.get(key, src)]
                    if write:
                        result = send(conn, transaction(key, fs[:1], [val], deadline))
                        reply = result[-1]
                        if reply == [0, [1]]:
                            latest[key] = (val, deadline)
                            break
                        reply = next((v for v in result if isinstance(v, Error)), reply)
                    else:
                        reply = conn.cmd("HGET", key, fs[1])
                        if reply == key + fs[1] + "x" * 26:
                            break
                    if isinstance(reply, Error) and reply.startswith(
                        ("MOVED ", "ASK ")
                    ):
                        stats[reply.split()[0]] += 1
                        route[key] = int(reply.split(":")[-1])
                        if reply.startswith("ASK "):
                            ok(con[route[key]].cmd("ASKING"))
                    elif isinstance(reply, Error) and reply.startswith("TRYAGAIN"):
                        stats["retry"] += 1
                        time.sleep(0.001)
                    else:
                        stats["error " + str(reply)[:75]] += 1
                        break
                else:
                    stats["exhausted"] += 1
                lat[group, write].append(1000 * (time.monotonic() - t))
                if a.pause_ms:
                    time.sleep(a.pause_ms / 1000)
        except (OSError, EOFError, ValueError, AssertionError, KeyError) as e:
            stats["worker " + repr(e)] += 1
        finally:
            for conn in con.values():
                conn.close()

    threads = [
        threading.Thread(target=worker, args=(w,), daemon=True) for w in (False, True)
    ]
    for thread in threads:
        thread.start()
    time.sleep(0.6)
    phase = "during"
    t = time.monotonic()
    for lo in range(0, 8192, a.batch):
        hi = lo + a.batch - 1
        ok(c.cmd("MIGRATE", "127.0.0.1", dst, "", 0, -1, "SLOTSRANGE", lo, hi))
        for _ in range(600):
            time.sleep(0.05)
            if c.cmd("CLUSTER", "MTASKS") == 0 and " 0-" + str(hi) in b.cmd(
                "CLUSTER", "NODES"
            ):
                break
        else:
            raise RuntimeError("migration did not finish")
    print("migration seconds", round(time.monotonic() - t, 3), flush=True)
    phase = "after"
    time.sleep(1)
    stop.set()
    for thread in threads:
        thread.join()
    for (ph, w), times in lat.items():
        print(
            ph,
            "write" if w else "read",
            len(times),
            "p99/max ms",
            round(sorted(times)[int(0.99 * len(times))], 3),
            round(max(times), 3),
            "over200",
            sum(x >= 200 for x in times),
        )
    print(
        stats.most_common(8),
        "updated",
        len(latest),
        "sizes",
        c.cmd("DBSIZE"),
        b.cmd("DBSIZE"),
        flush=True,
    )
    time.sleep(2)

    def verify(conn):
        errors = collections.Counter()
        for key in moved:
            values = conn.cmd("HMGET", key, *fs)
            ttls = conn.cmd("HPEXPIRETIME", key, "FIELDS", 30, *fs)
            if not isinstance(values, list) or not isinstance(ttls, list):
                errors["bad reply"] += 1
                continue
            if all(value is None for value in values):
                errors["empty hashes"] += 1
                if (
                    conn.cmd("CLUSTER", "KEYSLOT", key)
                    == binascii.crc_hqx(key.encode(), 0) % 16384
                ):
                    errors["confirmed slot"] += 1
                old = c.cmd("HGET", key, fs[1])
                if isinstance(old, Error) and old.startswith("MOVED "):
                    errors["source redirected"] += 1
            for j, f in enumerate(fs):
                v, ex = key + f + "x" * 26, expiry
                if j == 0 and key in latest:
                    v, ex = latest[key]
                if j == 2 and key == k:
                    v, ex = None, -2
                if values[j] != v:
                    errors["wrong value"] += 1
                if ttls[j] != ex:
                    errors["wrong expiry"] += 1
        print("checked fields", 30 * len(moved), errors, flush=True)
        return errors

    first = verify(b)
    disk(b)
    b.close()
    p = procs[-1]
    p.terminate()
    p.wait(timeout=10)
    b = start(dst)
    time.sleep(1)
    second = verify(b)
    assert len(keys) == c.cmd("DBSIZE") + b.cmd("DBSIZE")
    assert not first and not second and not (set(stats) - {"MOVED", "ASK", "retry"})
    assert all(lat["during", w] for w in (True, False))


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Run without -O so assertions are active")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("server", type=os.path.abspath)
    parser.add_argument("--port", type=int, default=28641)
    parser.add_argument("--count", type=int, default=30000)
    parser.add_argument(
        "--batch",
        type=int,
        default=8192,
        choices=[128, 256, 512, 1024, 2048, 4096, 8192],
    )
    parser.add_argument("--backoff", action="store_true")
    parser.add_argument(
        "--pause-ms", type=float, default=0, help="Sleep between requests per worker"
    )
    a = parser.parse_args()
    procs = []
    with tempfile.TemporaryDirectory() as root:
        try:
            main(a, root, procs)
        finally:
            for p in procs:
                if p.poll() is None:
                    p.terminate()
                    p.wait(timeout=10)
