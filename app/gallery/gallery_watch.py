"""Gallery watchdog and per-listener counters. Never retain client or request data."""
import http.client
import os
import tempfile
import threading
import time

INCIDENT_DIR = "/dev/shm"
INCIDENT_SLOTS = 8
PROBE_AGENT = "Zorcam-watchdog"
CHECK_INTERVAL = 20
SLOW_PROBE = 10
SLOW_REQUEST = 30
REPORT_INTERVAL = 60


class Activity:
    """Count limited connections separately from HTTP requests (including loopback)."""

    def __init__(self, name, limit):
        self.name = name
        self.limit = limit
        self.lock = threading.Lock()
        self.connected = self.refused = 0
        self.started = {}

    def connection(self, delta):
        with self.lock:
            self.connected += delta

    def reject(self):
        with self.lock:
            self.refused += 1

    def busy(self):
        with self.lock:
            return self.connected * 4 >= self.limit * 3

    def begin(self):
        with self.lock:
            self.started[threading.get_ident()] = time.monotonic()

    def finish(self):
        with self.lock:
            self.started.pop(threading.get_ident(), None)

    def sample(self):
        with self.lock:
            now = time.monotonic()
            oldest = int(now - min(self.started.values(), default=now))
            used, active, refused = self.connected, len(self.started), self.refused
            self.refused = 0
        pressure = refused or oldest >= SLOW_REQUEST or used * 4 >= self.limit * 3
        return pressure, (f"{self.name} slots={used}/{self.limit} active={active} "
                          f"oldest_s={oldest} refused={refused}")


def probe(port, cookie):
    """Normal login dispatch reads users and checks the session lock. No redirects, proxies or credentials."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=90)
    try:
        conn.request("GET", "/healthz", headers={"User-Agent": PROBE_AGENT, "Connection": "close"})
        with conn.getresponse() as response:
            if response.status != 200 or response.read(3) != b"ok":
                return False
        conn.close()
        # Real tokens are 64 hexadecimal characters. An empty cookie would skip the session lock.
        conn.request("GET", "/login", headers={"User-Agent": PROBE_AGENT, "Cookie": f"{cookie}=watchdog", "Connection": "close"})
        with conn.getresponse() as response:
            if response.status == 303:
                return response.getheader("Location") == "/setup"
            if response.status != 200 or response.headers.get_content_type() != "text/html":
                return False
            return response.read().lstrip().lower().startswith(b"<!doctype html>")
    except (OSError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def io_pressure():
    """Linux PSI, percentage of time at least one task was waiting for I/O. Optional on Pi kernels."""
    try:
        with open("/proc/pressure/io", encoding="ascii") as source:
            for line in source:
                if line.startswith("some avg10="):
                    return f"{float(line.split()[1].split('=')[1]):.2f}"
    except (OSError, ValueError):
        pass
    return "unknown"


def proc_value(path, key):
    try:
        with open(path, encoding="ascii") as source:
            for line in source:
                if line.startswith(key + " "):
                    return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return "unknown"


def save_incident(summary):
    """Fixed slots on tmpfs survive a service restart. Never read old contents or follow symlinks."""
    tmp = None
    try:
        available = proc_value("/proc/meminfo", "MemAvailable:")
        blocked = proc_value("/proc/stat", "procs_blocked")
        record = (f"{int(time.time())} {summary} available_kb={available} blocked={blocked} "
                  f"threads={threading.active_count()}\n")
        slots = [os.path.join(INCIDENT_DIR, f"zorcam_incident_{i}.txt") for i in range(INCIDENT_SLOTS)]
        target = min(slots, key=lambda path: os.lstat(path).st_mtime_ns if os.path.lexists(path) else -1)
        with tempfile.NamedTemporaryFile(mode="w", dir=INCIDENT_DIR, prefix="zorcam_incident_", delete=False) as out:
            tmp = out.name
            os.fchmod(out.fileno(), 0o640)
            out.write(record)
        os.replace(tmp, target)
    except OSError:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


class Watchdog:
    def __init__(self, activity, check, notify, log):
        self.activity = activity
        self.check = check
        self.notify = notify
        self.log = log
        self.degraded = False
        self.last_report = float("-inf")

    def report(self, event):
        samples = [port.sample() for port in self.activity]
        if event == "pressure" and not any(busy for busy, _ in samples):
            return
        self.last_report = time.monotonic()
        summary = " ".join(text for _, text in samples)
        details = f"{event} {summary} io_some_10s={io_pressure()}"
        if event in ("slow", "failed", "recovered"):
            save_incident(details)
        self.log(f"gallery watchdog: {details}")

    def tick(self):
        # One outstanding probe. A blocked access-store read must not accumulate threads.
        ready = threading.Event()

        def run():
            if self.check():
                ready.set()

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        worker.join(SLOW_PROBE)
        if worker.is_alive():
            self.report("slow")
            self.degraded = True
            # systemd measures 90 s from the last successful heartbeat, including this wait.
            worker.join()
        if not ready.is_set():
            if not self.degraded or time.monotonic() - self.last_report >= REPORT_INTERVAL:
                self.report("failed")
            self.degraded = True
            return
        self.notify("WATCHDOG=1")
        if self.degraded:
            self.report("recovered")
            self.degraded = False
        elif time.monotonic() - self.last_report >= REPORT_INTERVAL:
            self.report("pressure")

    def loop(self):
        self.notify("READY=1")
        while True:
            self.tick()
            time.sleep(CHECK_INTERVAL)
