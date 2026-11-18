import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pipeline.launch_extract import _report_digest
from pipeline.processing_groups import prepare_groups
from pipeline.regional_build import atomic_json, read_json
from pipeline.source_ownership import audit_ownership


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Prepare graph-disjoint processing groups')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--manifest')
    mode.add_argument('--worker-audit', help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker_audit:
        request = read_json(args.worker_audit)
        attempt = Path(request['attempt'])
        report = {'status': 'running', 'stage': 'ownership-audit', 'fingerprint': request['fingerprint']}
        atomic_json(attempt / 'report.json', report)
        try:
            report.update(audit_ownership(request['groups'], attempt / 'ownership.db',
                                         request['expected_timestamp'], request['min_free_disk_gib']))
            report['report_sha256'] = _report_digest(report)
            atomic_json(attempt / 'report.json', report)
        except BaseException as error:
            report.update(status='failed', error=f'{type(error).__name__}: {error}')
            atomic_json(attempt / 'report.json', report)
            raise
    else:
        print(json.dumps(prepare_groups(args.manifest), indent=2))
