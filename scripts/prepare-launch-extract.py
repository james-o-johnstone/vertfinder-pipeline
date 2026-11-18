import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pipeline.launch_extract import prepare_launch_extract


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Prepare whole-way launch inputs from coherent local sources')
    parser.add_argument('--source', action='append', required=True)
    parser.add_argument('--output', required=True)
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument('--coverage')
    selection.add_argument('--all-highways', action='store_true')
    parser.add_argument('--expected-timestamp')
    parser.add_argument('--context-degrees', type=float)
    parser.add_argument('--min-free-disk-gib', type=float, default=30)
    args = parser.parse_args()
    print(json.dumps(prepare_launch_extract(args.source, args.output, args.coverage, args.context_degrees,
                                           args.expected_timestamp, args.min_free_disk_gib,
                                           all_highways=args.all_highways), indent=2))
