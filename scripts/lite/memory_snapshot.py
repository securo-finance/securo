#!/usr/bin/env python3
"""Per-process memory (PSS/RSS) inside each Lite container, largest first.

`docker stats` reports zero on the Pi 3 kernel (no cgroup memory
controller), so this reads each process's /proc/<pid>/smaps_rollup
through the container's own shell instead. PSS splits shared pages
between the processes sharing them; RSS counts them in every sharer and
excludes swapped-out pages. Run it at the same points as the host
benchmarks (idle, warmed idle, mid-sync) to attribute a peak to a
process: backend, worker, Postgres, Redis or Nginx.
"""
from __future__ import annotations

import argparse
import subprocess
from pathlib import Path

REMOTE = """
for d in /proc/[0-9]*; do
  pid=${d#/proc/}
  comm=$(cat "$d/comm" 2>/dev/null)
  pss=$(awk '/^Pss:/ {print $2}' "$d/smaps_rollup" 2>/dev/null)
  if [ -n "$pss" ]; then
    rss=$(awk '/^Rss:/ {print $2}' "$d/smaps_rollup" 2>/dev/null)
  else
    # Postgres and Redis processes refuse smaps_rollup even to container
    # root (ptrace scope: open denied though the file tests readable);
    # statm's resident pages are the readable fallback, counted as PSS
    # though shared pages may double-count.
    rss=$(awk '{print $2 * 4}' "$d/statm" 2>/dev/null)
    pss=$rss
  fi
  [ -n "$rss" ] || continue
  printf '%s %s %s %s\\n' "$pid" "$comm" "$rss" "$pss"
done
"""


def parse(lines: list[str]) -> list[tuple[int, str, int, int]]:
    rows = []
    for line in lines:
        parts = line.split()
        if len(parts) != 4:
            continue
        pid, comm, rss, pss = parts
        rows.append((int(pid), comm, int(rss), int(pss)))
    return sorted(rows, key=lambda row: row[3], reverse=True)


def local_rows() -> list[tuple[int, str, int, int]]:
    rows = []
    for proc in Path("/proc").glob("[0-9]*"):
        rss = pss = 0
        try:
            for line in (proc / "smaps_rollup").read_text().splitlines():
                if line.startswith("Rss:"):
                    rss = int(line.split()[1])
                elif line.startswith("Pss:"):
                    pss = int(line.split()[1])
        except (PermissionError, FileNotFoundError):
            # Another user's process (Postgres, system services): statm
            # resident pages are readable when smaps_rollup is not.
            try:
                rss = int((proc / "statm").read_text().split()[1]) * 4
                pss = rss
            except (PermissionError, FileNotFoundError, IndexError, ValueError):
                continue
        try:
            comm = (proc / "comm").read_text().strip()
        except (PermissionError, FileNotFoundError):
            continue
        rows.append((int(proc.name), comm, rss, pss))
    return sorted(rows, key=lambda row: row[3], reverse=True)


def container_rows(project: str, env_file: str) -> dict[str, list[tuple[int, str, int, int]]]:
    compose = ["docker", "compose", "-p", project, "--env-file", env_file,
               "-f", "docker-compose.lite.yml", "--profile", "on-demand"]
    names = subprocess.run(
        [*compose, "ps", "-q"], check=True, capture_output=True, text=True, timeout=60,
    ).stdout.split()
    out: dict[str, list[tuple[int, str, int, int]]] = {}
    for container in names:
        label = subprocess.run(
            ["docker", "inspect", "--format", "{{.Name}}", container],
            check=True, capture_output=True, text=True, timeout=60,
        ).stdout.strip().removeprefix("/")
        text = subprocess.run(
            ["docker", "exec", container, "sh", "-c", REMOTE],
            check=True, capture_output=True, text=True, timeout=60,
        ).stdout
        out[label] = parse(text.splitlines())
    return out


def show(label: str, rows: list[tuple[int, str, int, int]]) -> None:
    print(f"== {label}")
    for pid, comm, rss, pss in rows[:15]:
        print(f"  pid={pid:<8} {comm:<16} RSS {rss / 1024:8.1f} MiB  PSS {pss / 1024:8.1f} MiB")
    total_pss = sum(row[3] for row in rows)
    print(f"  total PSS {total_pss / 1024:.1f} MiB across {len(rows)} processes")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", default="securo-lite")
    parser.add_argument("--env-file", default=".env.lite")
    parser.add_argument("--host", action="store_true", help="Snapshot this host's processes instead of the containers")
    args = parser.parse_args()
    if args.host:
        show("host", local_rows())
        return
    for label, rows in container_rows(args.project, args.env_file).items():
        show(label, rows)


if __name__ == "__main__":
    main()
