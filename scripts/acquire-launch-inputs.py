import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pipeline.launch_acquisition import acquire_manifest


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Acquire pinned, timestamp-verified launch inputs')
    parser.add_argument('--manifest', required=True)
    args = parser.parse_args()
    acquire_manifest(args.manifest)
