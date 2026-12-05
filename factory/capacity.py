"""Reserve local Send off capacity before starting an execution stage."""
from contextlib import contextmanager
from pathlib import Path
from threading import Lock


class CapacityWait(RuntimeError):
    pass


def available_memory(path=Path("/proc/meminfo")):
    try:
        for line in path.read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return 0


class Capacity:
    def __init__(self, config, measure=available_memory):
        names = {"headroom_mib", "pool_mib", "model_mib", "verifier_mib"}
        if not isinstance(config, dict) or set(config) != names or any(
            type(value) is not int or value <= 0 for value in config.values()
        ):
            raise ValueError("Capacity requires positive headroom_mib, pool_mib, model_mib and verifier_mib")
        self.headroom = config["headroom_mib"]
        self.pool = config["pool_mib"]
        self.costs = {"model": config["model_mib"], "verifier": config["verifier_mib"]}
        if max(self.costs.values()) > self.pool:
            raise ValueError("A Send off stage cannot exceed the local worker memory pool")
        self.measure = measure
        self.lock = Lock()
        self.reserved = 0

    def fits(self, cost):
        return self.reserved + cost <= self.pool and self.measure() >= self.headroom + cost

    def model_ready(self):
        with self.lock:
            return self.fits(self.costs["model"])

    @contextmanager
    def slot(self, kind):
        cost = self.costs[kind]
        with self.lock:
            if not self.fits(cost):
                raise CapacityWait("Out of capacity on the HackUCF worker")
            self.reserved += cost
        try:
            yield
        finally:
            with self.lock:
                self.reserved -= cost
