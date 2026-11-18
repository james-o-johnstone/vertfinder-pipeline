import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pipeline.regional_assembly import run_assembly, run_assembly_worker
from pipeline.regional_build import read_json, _interrupt_handlers


def main(argv=None):
    parser = argparse.ArgumentParser(description='Assemble verified regional hill intermediates')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--manifest', type=Path)
    mode.add_argument('--worker', type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        if args.worker:
            request = read_json(args.worker)
            with _interrupt_handlers():
                run_assembly_worker(request['config'], Path(request['attempt']))
        else:
            print(json.dumps(run_assembly(args.manifest), indent=2))
        return 0
    except (Exception, KeyboardInterrupt) as error:
        print(f'{type(error).__name__}: {error}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
