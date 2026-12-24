"""Stage timings for benchmark failures. Labels contain only names and counts."""

import time


class BenchmarkProgress:
    def __init__(self, label, initial):
        self.label = label
        self.started = time.perf_counter()
        self.stage(initial)

    def stage(self, name):
        self.current = name
        print(
            f"{self.label} +{time.perf_counter() - self.started:.2f}s {name}",
            flush=True,
        )

    def failure_detail(self, error, *, include_message=True):
        elapsed = time.perf_counter() - self.started
        detail = (
            f"{self.label} at {self.current} ({elapsed:.1f}s elapsed): "
            f"{type(error).__name__}"
        )
        return f"{detail}: {error}" if include_message and str(error) else detail
