"""Run only against a disposable local server started by this script."""
import argparse
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path


def check(run):
    key = "u" * 32
    run("HSETEX", key, "EX", 94608000, "FIELDS", 1, "phone", "demo")
    assert int(run("HTTL", key, "FIELDS", 1, "phone")) > 94607990
    run("HSETEX", key, "EX", 60, "FIELDS", 1, "phone", "demo")
    run("HSETEX", key, "PX", 700, "FIELDS", 1, "username", "A")
    time.sleep(.2)
    before = int(run("HPTTL", key, "FIELDS", 1, "phone"))
    run("HSETEX", key, "PX", 1500, "FIELDS", 1, "username", "B")
    remaining, other = map(int, run("HPTTL", key, "FIELDS", 2, "username", "phone").split())
    assert 700 < remaining <= 1500 and 0 < other <= before
    time.sleep(.6)
    assert run("HGET", key, "username") == "B"
    time.sleep(1)
    assert run("HTTL", key, "FIELDS", 1, "username") == "-2"
    assert run("HGET", key, "phone") == "demo"
    run("HSET", key, "phone", "changed")
    assert run("HTTL", key, "FIELDS", 1, "phone") == "-1"
    run("HEXPIRE", key, 60, "FIELDS", 1, "phone")
    run("PEXPIRE", key, 100)
    time.sleep(.2)
    assert run("EXISTS", key) == "0"
    run("HSETEX", key, "PX", 100, "FIELDS", 1, "username", "C")
    time.sleep(.2)
    assert run("HLEN", key) == "0" and run("EXISTS", key) == "0"
    print("PASS renewal / independent expiry / HSET clears TTL / parent expiry / last field")


def measure(run):
    def used():
        return int(next(line.split(":")[1] for line in run("INFO", "memory").splitlines()
                        if line.startswith("used_memory:")))
    # Synthetic data only. Every field has a separate expiration command.
    script = """
    for i=1,1000 do
      local key=string.format('%032d',i)
      for j=1,tonumber(ARGV[1]) do
        local field=string.format('f%07d',j)
        redis.call('HSETEX',key,'EX',86400+j,'FIELDS',1,field,string.rep('x',tonumber(ARGV[2])))
      end
    end
    return 1
    """
    for n, size in [(1,64), (5,64), (10,64), (20,64), (10,65)]:
        run("FLUSHALL", "SYNC")
        used()
        start = used()
        assert run("EVAL", script, 0, n, size) == "1"
        end = used()
        print(n, size, run("OBJECT", "ENCODING", "0"*31+"1"), round((end-start)/(1000*n), 1), "B/field")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("server", help="redis-server or valkey-server executable")
    args = parser.parse_args()
    server = Path(shutil.which(args.server) or args.server).absolute()
    cli = server.with_name(server.name.replace("-server", "-cli"))
    with tempfile.TemporaryDirectory(dir="/tmp") as root:
        def run(*args):
            return subprocess.check_output([str(cli), "-s", "test.sock", "--raw", *map(str, args)],
                                           cwd=root, text=True).strip()
        proc = subprocess.Popen([str(server), "--port", "0", "--unixsocket", "test.sock",
                                 "--save", "", "--appendonly", "no"], cwd=root,
                                stdout=subprocess.DEVNULL)
        try:
            for _ in range(100):
                if os.path.exists(os.path.join(root, "test.sock")):
                    break
                time.sleep(.05)
            check(run)
            measure(run)
        finally:
            proc.terminate()
            proc.wait(timeout=10)


if __name__ == "__main__":
    main()
