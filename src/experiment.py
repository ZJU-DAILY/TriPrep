"""Command-line entry point for TriPrep experiments."""

import argparse
import signal
import sys
from pathlib import Path

from method.registry import METHODS
from runtime.experiment import run_experiment
from runtime.process_tree import install_experiment_interrupt, stop_experiment_processes


def _method_parallelism(text: str) -> tuple[str, int]:
    name, separator, value = text.partition("=")
    if not separator or name not in METHODS or not value.isascii() or not value.isdigit() or int(value) < 1:
        raise argparse.ArgumentTypeError("expected a registered method and positive count, e.g. triprep=4")
    return name, int(value)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="experiment")
    parser.add_argument('--config-dir', type=Path, required=True,
                        help='directory containing config.toml and triprep.toml')
    parser.add_argument(
        "--method",
        "-m",
        nargs="+",
        choices=sorted(METHODS),
        help="methods to run; omit for all registered methods",
    )
    parser.add_argument(
        "--case",
        nargs="+",
        help="case ids to run; omit for all cases under src/cases/",
    )
    parser.add_argument('--method-parallelism', nargs='+', type=_method_parallelism,
                        help='independent case limits per method, e.g. triprep=4')
    parser.add_argument(
        "--stage", choices=("all", "generate", "evaluate"), default="all",
        help="run both stages (default), generate pipelines only, or evaluate saved pipelines only",
    )
    parser.add_argument(
        "--reevaluate", action="store_true",
        help="rerun official evaluation of saved pipelines, replacing the previous evaluation",
    )
    args = parser.parse_args(argv)
    if args.reevaluate and args.stage == "generate":
        parser.error("--reevaluate cannot be used with --stage generate")
    method_names = list(dict.fromkeys(args.method or sorted(METHODS)))
    method_parallelism = dict(args.method_parallelism or [])
    if len(method_parallelism) != len(args.method_parallelism or []):
        parser.error("--method-parallelism must not repeat a method")
    if set(method_parallelism) - set(method_names):
        parser.error("--method-parallelism may only name selected methods")
    return run_experiment(
        method_names,
        list(dict.fromkeys(args.case)) if args.case else None,
        stage=args.stage,
        reevaluate=args.reevaluate,
        config_dir=args.config_dir,
        method_parallelism=method_parallelism or None,
    )


if __name__ == "__main__":
    install_experiment_interrupt()
    signal.signal(signal.SIGINT, lambda signum, frame: stop_experiment_processes())
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, lambda signum, frame: stop_experiment_processes())
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, lambda signum, frame: stop_experiment_processes())
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        stop_experiment_processes()
