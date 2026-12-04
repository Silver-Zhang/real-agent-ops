"""Read cgroup v2 peaks during a disposable guest's parallel Worker test."""
import json
from pathlib import Path
import sys
import time


def counters(path):
    return {key: int(value) for key, value in (line.split() for line in path.read_text().splitlines())}


def populated(group):
    try:
        return counters(group / "cgroup.events")["populated"]
    except FileNotFoundError:
        return 0  # The unit exited while its slice was being sampled.


group, probe = map(Path, sys.argv[1:3])
workers = threads = 0
reply_overlap = False
overlap_samples = 0
cpu_peak = 0.0
started = previous = time.monotonic()
before_cpu = counters(group / "cpu.stat")
previous_usage = before_cpu["usage_usec"]
(probe / "ready").touch()
while not (probe / "done").exists():
    time.sleep(.1)
    active = sum(populated(unit) for unit in group.glob("real-agent-worker@*.service"))
    workers = max(workers, active)
    overlap_samples += active >= 2
    reply_overlap |= bool(active and any(populated(unit) for unit in group.glob("real-agent-worker-reply@*.service")))
    threads = max(threads, int((group / "pids.current").read_text()))
    now = time.monotonic()
    usage = counters(group / "cpu.stat")["usage_usec"]
    cpu_peak = max(cpu_peak, (usage - previous_usage) / ((now - previous) * 10000))
    previous, previous_usage = now, usage

cpu = counters(group / "cpu.stat")
memory = counters(group / "memory.events")
pids = group / "pids.peak"
result = {
    "memory_peak_bytes": int((group / "memory.peak").read_text()),
    "memory_max_bytes": int((group / "memory.max").read_text()),
    "threads_peak": int(pids.read_text()) if pids.exists() else threads,
    "threads_peak_source": "kernel" if pids.exists() else "100ms samples",
    "threads_max": int((group / "pids.max").read_text()),
    "cpu_peak_percent_100ms": round(cpu_peak, 1),
    "cpu_quota_usec_and_period_usec": (group / "cpu.max").read_text().strip(),
    "cpu_usage_usec": cpu["usage_usec"] - before_cpu["usage_usec"],
    "cpu_throttled_periods": cpu["nr_throttled"] - before_cpu["nr_throttled"],
    "seconds": round(time.monotonic() - started, 2),
    "memory_oom": memory["oom"],
    "memory_oom_kill": memory["oom_kill"],
    "pids_limit_events": counters(group / "pids.events")["max"],
    "max_parallel_workers": workers,
    "parallel_samples_100ms": overlap_samples,
    "analysis_and_reply_overlap": reply_overlap,
}
label = "RA_REHEARSAL_REVIEW_SLICE" if sys.argv[3] == "review" else "RA_REHEARSAL_WORKER_SLICE"
print(label + "=" + json.dumps(result, sort_keys=True), flush=True)
assert workers == 2, result
assert sys.argv[3] != "mcp" or reply_overlap, result
