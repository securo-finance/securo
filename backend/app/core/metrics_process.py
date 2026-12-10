"""Launch a private multiprocess collector or initialize its writer directory."""

import argparse
import os
from pathlib import Path


def prepare_directory(directory: Path) -> None:
    # A directory belongs to one service instance. Only its writer generation
    # is allowed to reset it, before spawning any workers.
    directory.mkdir(parents=True, exist_ok=True)
    for pattern in ("counter_*.db", "histogram_*.db", "gauge_*.db", "summary_*.db"):
        for file in directory.glob(pattern):
            file.unlink()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    launch = commands.add_parser("run")
    launch.add_argument("directory", type=Path)
    launch.add_argument("command", nargs=argparse.REMAINDER)
    serve = commands.add_parser("serve")
    serve.add_argument("directory", type=Path)
    serve.add_argument("--host", default="0.0.0.0")
    serve.add_argument("--port", type=int, default=9100)
    args = parser.parse_args()
    if args.action == "run":
        command = args.command
        if command[:1] == ["--"]:
            command = command[1:]
        if not command:
            launch.error("a command is required")
        try:
            prepare_directory(args.directory)
        except OSError:
            # Keep the service operational if the metrics volume is unavailable.
            import logging

            logging.exception("Could not initialize the metrics directory")
            os.environ["METRICS_ENABLED"] = "false"
        else:
            # prometheus_client inspects this at import time in every writer.
            os.environ["PROMETHEUS_MULTIPROC_DIR"] = str(args.directory)
        os.execvp(command[0], command)

    from prometheus_client import CollectorRegistry, multiprocess, start_http_server

    registry = CollectorRegistry()
    multiprocess.MultiProcessCollector(registry, path=str(args.directory))
    server, thread = start_http_server(args.port, args.host, registry)
    try:
        thread.join()
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
