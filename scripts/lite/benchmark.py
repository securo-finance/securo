#!/usr/bin/env python3
"""Capture Linux host memory, swapping and memory pressure for a Lite scenario."""
from __future__ import annotations

import argparse
import csv
import math
import os
import platform
import subprocess
import time
from pathlib import Path

FIELDS = (
    "elapsed_s", "mem_total_kib", "mem_used_kib", "mem_available_kib", "swap_used_kib",
    "swap_in_pages", "swap_out_pages", "major_faults", "oom_kills", "psi_some_us", "psi_full_us",
)


def proc_values(path: str) -> dict[str, int]:
    return {fields[0].rstrip(":"): int(fields[1])
            for line in Path(path).read_text().splitlines() if len(fields := line.split()) >= 2}


def memory_pressure() -> dict[str, int]:
    path = Path("/proc/pressure/memory")
    if not path.exists():
        return {}
    return {parts[0]: int(next(field.split("=")[1] for field in parts[1:] if field.startswith("total=")))
            for line in path.read_text().splitlines() if (parts := line.split())}


def sample(elapsed: float) -> dict:
    memory = proc_values("/proc/meminfo")
    vm = proc_values("/proc/vmstat")
    pressure = memory_pressure()
    return {
        "elapsed_s": round(elapsed, 3),
        "mem_total_kib": memory["MemTotal"],
        "mem_used_kib": memory["MemTotal"] - memory["MemAvailable"],
        "mem_available_kib": memory["MemAvailable"],
        "swap_used_kib": memory["SwapTotal"] - memory["SwapFree"],
        "swap_in_pages": vm["pswpin"],
        "swap_out_pages": vm["pswpout"],
        "major_faults": vm["pgmajfault"],
        "oom_kills": vm.get("oom_kill", ""),
        "psi_some_us": pressure.get("some", ""),
        "psi_full_us": pressure.get("full", ""),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="New CSV path outside the repository")
    parser.add_argument("--interval", type=float, default=0.5)
    parser.add_argument("--seconds", type=float, help="Timed sampling window for browser or idle tests")
    parser.add_argument("--limit-mb", type=float, help="Fail if peak host memory reaches this decimal MB limit")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="Optionally delimit an operation with -- command")
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    limits = (args.interval, args.seconds, args.limit_mb)
    if any(not math.isfinite(value) or value <= 0 for value in limits if value is not None):
        parser.error("interval, seconds and memory limit must be finite and positive")
    if (args.seconds is None) == (not command):
        parser.error("provide either --seconds or -- command")
    if platform.system() != "Linux":
        parser.error("Linux /proc is required")

    # Use a fresh private file. The CSV never contains command arguments, logs,
    # responses, service identifiers or authentication data.
    fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=FIELDS)
        writer.writeheader()
        started = time.monotonic()
        first = sample(0)
        last = first
        peak = first["mem_used_kib"]
        writer.writerow(first)
        output.flush()
        process = subprocess.Popen(command) if command else None
        while True:
            elapsed = time.monotonic() - started
            remaining = args.seconds - elapsed if args.seconds is not None else args.interval
            if process is not None and process.poll() is None:
                try:
                    process.wait(timeout=args.interval)
                except subprocess.TimeoutExpired:
                    pass
            elif process is None and remaining > 0:
                time.sleep(min(args.interval, remaining))
            elapsed = time.monotonic() - started
            last = sample(elapsed)
            writer.writerow(last)
            output.flush()
            peak = max(peak, last["mem_used_kib"])
            if (process is not None and process.poll() is not None) or (args.seconds is not None and elapsed >= args.seconds):
                break

    oom = last["oom_kills"] - first["oom_kills"] if isinstance(first["oom_kills"], int) else "unavailable"
    print(f"{platform.machine()} Linux {platform.release()}, {elapsed:.1f} s, page size {os.sysconf('SC_PAGESIZE')} B")
    print(f"Host used: start {first['mem_used_kib'] / 1024:.1f} MiB, "
          f"peak {peak / 1024:.1f} MiB, end {last['mem_used_kib'] / 1024:.1f} MiB")
    print(f"Swap input/output: {last['swap_in_pages'] - first['swap_in_pages']}/"
          f"{last['swap_out_pages'] - first['swap_out_pages']} pages. Kernel OOM kills: {oom}.")
    if process is not None and (exit_code := process.wait()):
        raise SystemExit(exit_code)
    if args.limit_mb is not None and peak * 1024 >= args.limit_mb * 1_000_000:
        parser.exit(1, f"Peak reached the {args.limit_mb:g} MB host-memory limit.\n")
    if isinstance(oom, int) and oom > 0:
        parser.exit(1, "Kernel recorded at least one OOM kill during sampling.\n")


if __name__ == "__main__":
    main()
