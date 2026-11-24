"""Run one workflow stage as a child process group, stopped if its RSS or free disk crosses the limits."""

import argparse
import signal
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from types import FrameType
from typing import Any

from .build_resources import run_budgeted_child
from .files import atomic_json, read_json


@contextmanager
def interrupt_handlers() -> Iterator[None]:
    def interrupt(signum: int, frame: FrameType | None) -> None:
        raise KeyboardInterrupt(f'Interrupted by signal {signum}')

    previous = {number: signal.signal(number, interrupt) for number in (signal.SIGTERM, signal.SIGINT)}
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog='python -m vertfinder_pipeline.budget')
    parser.add_argument('--record', type=Path, required=True)
    parser.add_argument('--log', type=Path, required=True)
    parser.add_argument('--max-rss-gib', type=float, required=True)
    parser.add_argument('--min-free-disk-gib', type=float, required=True)
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ['--'] else args.command
    if not command:
        parser.error('a command is required after --')
    args.log.parent.mkdir(parents=True, exist_ok=True)
    args.log.unlink(missing_ok=True)
    observations: dict[str, Any] = {}
    try:
        with interrupt_handlers():
            run_budgeted_child(
                command,
                Path.cwd(),
                args.log,
                min_free_disk_gib=args.min_free_disk_gib,
                max_rss_gib=args.max_rss_gib,
                observations=observations,
            )
    except KeyboardInterrupt:
        print(f'Stage interrupted; see {args.log}', file=sys.stderr)
        return 130
    if observations['stop_reason']:
        if not args.log.exists():
            args.log.write_text(f'Stage not started: {observations["stop_reason"]}\n')
        else:
            with args.log.open('a') as log:
                log.write(f'Stage stopped: {observations["stop_reason"]}\n')
        print(f'Stage stopped: {observations["stop_reason"]}; see {args.log}', file=sys.stderr)
        return 1
    if observations['exit_code'] == 0 and args.record.is_file():
        atomic_json(args.record, {**read_json(args.record), 'resources': observations})
    code = int(observations['exit_code'])
    return code if code >= 0 else 1


if __name__ == '__main__':
    raise SystemExit(main())
