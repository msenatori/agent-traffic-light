"""Linux preflight and cooperative launch reservations."""
import argparse
import datetime as dt
import fcntl
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time

# Metric, unit, limit, wait. Descending thresholds indicate free resources.
DEFAULTS = {
    "cpu": [70, 90], "ram": [6, 3], "psi_cpu": [10, 25],
    "psi_memory": [1, 5], "psi_io": [5, 15], "root": [20, 8],
    "data": [40, 15], "thermal": [80, 90], "slots": [1, 2],
}
CODES = {"go": 0, "limit": 1, "wait": 2, "unknown": 3}


def config():
    env = os.environ
    if not env["CAP_UUID"].strip() or not all(Path(env[k]).is_absolute() for k in ("CAP_DATA", "CAP_STATE")):
        raise ValueError("missing path")
    thresholds = DEFAULTS | json.loads(env.get("CAP_THRESHOLDS", "{}"))
    if thresholds.keys() != DEFAULTS.keys():
        raise ValueError("unknown threshold")
    for key, (a, b) in thresholds.items():
        if not all(type(n) in (int, float) and math.isfinite(n) and n >= 0 for n in (a, b)):
            raise ValueError("invalid threshold")
        if a == b or (a > b) != (key in ("ram", "root", "data")):
            raise ValueError("threshold order")
    age = float(env.get("CAP_MAX_AGE", 10))
    label = env.get("CAP_LABEL", "Local")
    if not (1 <= age <= 3600 and label.isprintable() and 0 < len(label) <= 24):
        raise ValueError("invalid age or label")
    return dict(data=Path(env["CAP_DATA"]).resolve(strict=True),
                state=Path(env["CAP_STATE"]).resolve(strict=True),
                uuid=env["CAP_UUID"], root=Path(env.get("CAP_ROOT", "/")),
                thresholds=thresholds, age=age, label=label)


def on_root(path):
    return path.stat().st_dev == Path("/").stat().st_dev


def verify(c):
    if not c["state"].is_relative_to(c["data"]):
        raise WrongMount()
    paths = [c["data"], Path.cwd(), c["state"]]
    if "CAP_WORKSPACE" in os.environ:
        workspace = Path(os.environ["CAP_WORKSPACE"])
        if not workspace.is_absolute():
            raise ValueError("invalid workspace")
        paths.append(workspace.resolve(strict=True))
    for path in dict.fromkeys(paths):
        if not path.is_dir():
            raise FileNotFoundError()
        if on_root(path):
            raise WrongMount()
        uuid = subprocess.check_output(
            ["findmnt", "-n", "-o", "UUID", "-T", str(path)],
            timeout=2, text=True, stderr=subprocess.DEVNULL).strip()
        if not uuid:
            raise FileNotFoundError()
        if uuid != c["uuid"]:
            raise WrongMount()


def ticks():
    fields = Path("/proc/stat").read_text().splitlines()[0].split()
    numbers = list(map(int, fields[1:9]))
    if fields[0] != "cpu" or len(numbers) != 8:
        raise ValueError("cpu fields")
    return sum(numbers), numbers[3] + numbers[4]


def busy(start, end):
    total, idle = (b - a for a, b in zip(start, end))
    if total <= 0 or not 0 <= idle <= total:
        raise ValueError("cpu sample")
    return 100 * (total - idle) / total


def thermal():
    values = []
    for hw in Path("/sys/class/hwmon").glob("hwmon*"):
        try:
            driver = (hw / "name").read_text().strip()
            for path in hw.glob("temp*_label"):
                label = path.read_text().strip()
                if ((driver == "k10temp" and label == "Tctl") or
                        (driver == "coretemp" and label.startswith("Package id "))):
                    value = int(path.with_name(path.name.replace("_label", "_input")).read_text()) / 1000
                    if 0 < value < 150:
                        values.append(value)
        except (OSError, ValueError):
            continue
    return max(values, default=None)


def sample(c):
    start = ticks()
    time.sleep(.35)
    values = {"cpu": busy(start, ticks()), "thermal": thermal()}
    mem = Path("/proc/meminfo").read_text()
    values["ram"] = int(re.findall(r"^MemAvailable:\s+(\d+) kB$", mem, re.M)[0]) / 2**20
    for name in ("cpu", "memory", "io"):
        raw = Path("/proc/pressure", name).read_text()
        values["psi_" + name] = float(re.findall(r"^some avg10=([\d.]+) ", raw, re.M)[0])
    for disk in ("root", "data"):
        values[disk] = shutil.disk_usage(c[disk]).free / 2**30
    return values


def classify(value, limit, wait):
    low = limit > wait
    if (value <= wait if low else value >= wait):
        return "wait"
    if (value <= limit if low else value >= limit):
        return "limit"
    return "go"


def evaluate(values, age, c):
    reasons, status = [], "go"
    if not 0 <= age < c["age"]:
        return "unknown", ["stale sample"]
    for key, (limit, wait) in c["thresholds"].items():
        value = values.get(key)
        if key == "thermal" and value is None:
            continue
        if (value is None or not math.isfinite(value) or value < 0 or
                ((key.startswith("psi_") or key == "cpu") and value > 100)):
            return "unknown", ["invalid " + key]
        low = limit > wait
        level = classify(value, limit, wait)
        if level != "go":
            reasons.append(f"{key} {'<=' if low else '>='} {wait if level == 'wait' else limit}")
            if CODES[level] > CODES[status]:
                status = level
    return status, reasons


def clock():
    return time.clock_gettime(time.CLOCK_BOOTTIME)


QUEUE_LIMIT = 32
ACTIONS = ("check", "reserve", "release", "enqueue", "status", "cancel", "claim")


class WrongMount(Exception):
    pass


def failure(code, reason, step="Correct the configuration before requesting a turn."):
    return dict(status="unknown", reason_codes=[code], reasons=[reason], next_step=step)


def valid_key(key):
    return isinstance(key, str) and re.fullmatch("[0-9a-f]{32}", key) is not None


def read_state(path, boot, now):
    try:
        doc = json.loads(path.read_text())
    except FileNotFoundError:
        return {}, []
    if not isinstance(doc["boot"], str) or not doc["boot"]:
        raise ValueError("invalid boot")
    leases = doc["leases"]
    queue = doc.get("queue", [])  # Lease-only state from earlier versions.
    if not isinstance(queue, list) or len(queue) > QUEUE_LIMIT:
        raise ValueError("invalid queue")
    requests, tickets = set(), set()
    for item in queue:
        request, ticket, end = item
        if (not isinstance(item, list) or not valid_key(request) or not valid_key(ticket)
                or request in requests or ticket in tickets or not math.isfinite(end)
                or end > now + 3600 and doc["boot"] == boot):
            raise ValueError("invalid turn")
        requests.add(request)
        tickets.add(ticket)
    for key, end in leases.items():
        if not valid_key(key) or not math.isfinite(end):
            raise ValueError("invalid reservation")
    if doc["boot"] != boot:
        return {}, []
    return ({k: v for k, v in leases.items() if v > now},
            [item for item in queue if item[2] > now])


def save(path, boot, leases, queue, fd):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as tmp:
        try:
            json.dump(dict(boot=boot, leases=leases, queue=queue), tmp)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
            os.fsync(fd)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def preflight(c, values, start, timestamp, slots, ahead):
    values["slots"] = slots
    age = clock() - start
    status, reasons = evaluate(values, age, c)
    if status == "unknown":
        code = "metrics_stale" if reasons == ["stale sample"] else "metrics_unavailable"
        return failure(code, reasons[0], "Restore fresh metrics before requesting a turn.")
    levels = {k: classify(v, *c["thresholds"][k])
              for k, v in values.items() if v is not None}
    codes, observed = [], []
    for key, level in levels.items():
        if level == "go":
            continue
        code = "slot_contention" if key == "slots" else "resource_pressure"
        if code not in codes:
            codes.append(code)
        unit = " GiB" if key in ("ram", "root", "data") else (
            " °C" if key == "thermal" else "" if key == "slots" else "%")
        observed.append(f"{key}={values[key]:.6g}{unit}")
    if ahead:
        codes.append("queue_contention")
        reasons.append(f"{ahead} ahead")
        status = "wait"
    return dict(status=status, reasons=reasons, reason_codes=codes, observed=observed,
                next_step=("Reserve before launching." if status == "go" else
                           "Do not launch. Request a turn or defer."),
                label=c["label"], sampled_at=timestamp, age_s=round(age, 3),
                max_age_s=c["age"], metrics=values, thresholds=c["thresholds"], levels=levels)


def position(queue, i, now):
    return dict(position=i+1, queue_size=len(queue), remaining_s=math.ceil(queue[i][2]-now),
                next_step=("Claim with a fresh preflight when authorized." if i == 0 else
                           "Wait for earlier turns or cancel. Do not poll."))


def measure(c):
    start = clock()
    timestamp = dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds")
    return start, timestamp, sample(c)


def transaction(action, ttl, key, c, fd, reading):
    path = Path(f"/proc/self/fd/{fd}") / ".capacity.json"
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError("unsafe state")
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    if not boot:
        raise ValueError("no boot identifier")
    now = clock()
    leases, queue = read_state(path, boot, now)

    def commit():
        save(path, boot, leases, queue, fd)

    if action == "release":
        released = leases.pop(key, None) is not None
        if released:
            commit()
        return dict(released=released)
    if action in ("cancel", "status", "claim"):
        index = next((i for i, row in enumerate(queue) if row[1] == key), None)
        if index is None:
            return failure("ticket_inactive", "Turn absent, consumed or expired.",
                           "Stop. Confirm ownership and request a new turn if needed.")
        if action == "cancel":
            queue.pop(index)
            commit()
            return dict(cancelled=True, next_step="Turn removed. Do not launch.")
        if action == "status" or index:
            return dict(status="wait", reason_codes=["queue_contention"] if index else ["claim_required"],
                        reasons=[f"{index} ahead" if index else "Head of queue. No slot reserved."],
                        **position(queue, index, now))
    if action == "enqueue":
        for i, row in enumerate(queue):
            if row[0] == key:
                return dict(status="wait", ticket=row[1], reason_codes=["queued"],
                            reasons=["Turn already recorded."], **position(queue, i, now))
        if len(queue) >= QUEUE_LIMIT:
            return dict(status="wait", reason_codes=["queue_full"], reasons=["Queue at capacity."],
                        next_step="Defer. No ticket issued.")

    # Claim samples under lock. Read-only dashboard refreshes sample outside it.
    try:
        start, timestamp, values = reading or measure(c)
    except (OSError, ValueError, IndexError, KeyError, TypeError, OverflowError):
        return failure("metrics_unavailable", "Required sample unavailable.",
                       "Check metric sources before requesting a turn.")
    verify(c)
    if not os.path.samestat(os.fstat(fd), c["state"].stat()):
        raise WrongMount()
    now = clock()
    leases = {k: v for k, v in leases.items() if v > now}
    queue = [row for row in queue if row[2] > now]
    if action == "claim" and (not queue or queue[0][1] != key):
        return failure("ticket_inactive", "Turn expired during sampling.", "Request a new turn.")
    report = preflight(c, values, start, timestamp, len(leases), 0 if action == "claim" else len(queue))
    if report["status"] == "unknown":
        return report
    if action == "enqueue":
        ticket = secrets.token_hex(16)
        queue.append([key, ticket, now + ttl])
        commit()
        saved_at = clock()
        if saved_at >= now + ttl:
            return failure("ticket_inactive", "Turn expired during save.", "Defer launch.")
        queue = [row for row in queue if row[2] > saved_at]
        report.update(status="wait", ticket=ticket, **position(queue, len(queue)-1, saved_at))
        report["reason_codes"].append("queued")
        report["reasons"].append("Turn recorded. No slot reserved.")
    elif action == "claim" and report["status"] != "go":
        report.update(position(queue, 0, now))
        report["next_step"] = "Keep the turn until expiry or cancel. Defer launch."
    elif action in ("claim", "reserve") and report["status"] == "go":
        token = secrets.token_hex(16)
        leases[token] = now + ttl
        old_queue = queue[:]
        if action == "claim":
            queue.pop(0)
        commit()
        saved_at = clock()
        elapsed = saved_at - start
        expired = action == "claim" and saved_at >= old_queue[0][2]
        if expired or elapsed >= min(ttl, c["age"]):
            del leases[token]
            queue = old_queue
            commit()
            if expired:
                return failure("ticket_inactive", "Turn expired during save.", "Defer launch.")
            return failure("metrics_stale", "Admission expired during save.", "Defer launch.")
        report.update(token=token, ttl_s=ttl, age_s=round(elapsed, 3),
                      next_step="Launch once if authorized. Release on completion or launch failure.")
    return report


def run(action="check", ttl=120, token=None):
    if (action not in ACTIONS or type(ttl) is not int or not 1 <= ttl <= 3600
            or action not in ("check", "reserve") and not valid_key(token)):
        return failure("invalid_request", "Invalid action, TTL or private key.")
    stage = "configuration"
    try:
        if "CAP_TARGET" in os.environ and os.environ["CAP_TARGET"] != os.uname().nodename:
            return failure("target_mismatch", "Configured host does not match this system.")
        c = config()
        stage = "mount_unavailable"
        verify(c)
        try:
            reading = measure(c) if action == "check" else None
        except (OSError, ValueError, IndexError, KeyError, TypeError, OverflowError):
            return failure("metrics_unavailable", "Required sample unavailable.",
                           "Check metric sources before requesting a turn.")
        fd = os.open(c["state"], os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            verify(c)
            if not os.path.samestat(os.fstat(fd), c["state"].stat()):
                raise WrongMount()
            stage = "state_unavailable"
            return transaction(action, ttl, token, c, fd, reading)
        finally:
            os.close(fd)
    except WrongMount:
        return failure("mount_mismatch", "Wrong filesystem or root fallback detected.")
    except BlockingIOError:
        return failure("lock_busy", "Another operation holds the state lock.", "Defer without polling.")
    except (FileNotFoundError, NotADirectoryError, subprocess.SubprocessError):
        return failure("mount_unavailable", "Required path or mount verification unavailable.")
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError,
            OverflowError, RecursionError):
        return failure(stage, stage.replace("_", " ") + " failed.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", nargs="?", default="check", choices=(*ACTIONS, "serve"))
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--ttl", type=int, default=120)
    parser.add_argument("--token", help="Legacy release input. Prefer --stdin.")
    parser.add_argument("--stdin", action="store_true", help="Read private request key, ticket or lease.")
    parser.add_argument("--port", type=int, default=8787)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("invalid port")
    if args.action == "serve":
        from dashboard import serve
        serve(args.port, run)
        return 0
    if args.token and (args.stdin or args.action != "release"):
        parser.error("use --stdin for queue commands")
    key = sys.stdin.readline(128).strip() if args.stdin else args.token
    report = run(args.action, args.ttl, key)
    if args.json:
        print(json.dumps(report, allow_nan=False))
    elif "released" in report:
        print("released" if report["released"] else "absent or expired")
    elif "cancelled" in report:
        print(report["next_step"])
    else:
        print(report["status"].upper(), *report["reason_codes"], ", ".join(report["reasons"]))
        if "metrics" in report:
            print(report["label"], report["sampled_at"], report["age_s"], "s")
            for name, value in report["metrics"].items():
                unit = "GiB" if name in ("ram", "root", "data") else (
                    "°C" if name == "thermal" else "" if name == "slots" else "%")
                print(name, "N/A" if value is None else f"{value:.2f} {unit}")
        if "position" in report:
            print("Position", report["position"], "of", report["queue_size"],
                  "expires in", report["remaining_s"], "s")
        print(report["next_step"])
        if "ticket" in report:
            print("ticket", report["ticket"])
        if "token" in report:
            print("token", report["token"], "TTL", report["ttl_s"], "s")
    if "cancelled" in report or "released" in report:
        return 0 if report.get("cancelled") or report.get("released") else 1
    return CODES[report["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
