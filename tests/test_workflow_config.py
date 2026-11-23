import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
SNAKEFILE = ROOT / 'workflow' / 'Snakefile'
MD5 = '0123456789abcdef0123456789abcdef'
URL = 'https://download.example.org/europe/area-261014.osm.pbf'
SNAPSHOT = '2026-10-14T20:21:12Z'


def jobs(output):
    return set(re.findall(r'^rule (\w+):', output, re.MULTILINE))


def job_outputs(output):
    return re.findall(r'^\s+output: (.+)$', output, re.MULTILINE)


class WorkflowConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        (self.root / 'data').mkdir()
        for name in ('a', 'b'):
            (self.root / 'data' / f'{name}.osm.pbf').write_bytes(b'')

    def dry_run(self, config, *extra):
        path = self.root / 'config.yaml'
        path.write_text(yaml.safe_dump(config) if isinstance(config, dict) else config)
        return subprocess.run(
            [
                sys.executable,
                '-m',
                'snakemake',
                '--snakefile',
                str(SNAKEFILE),
                '--directory',
                str(self.root),
                '--configfile',
                str(path),
                '--dry-run',
                '--cores',
                '1',
                *extra,
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )

    def config(self, **groups):
        return {
            'sources': {
                'a': {'path': 'data/a.osm.pbf'},
                'b': {'path': 'data/b.osm.pbf'},
                'remote': {'url': URL, 'bytes': 10, 'md5': MD5},
            },
            'groups': groups or {'alpha': {'sources': ['a']}},
        }

    def assert_rejected(self, config, *fragments):
        result = self.dry_run(config)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        for fragment in fragments:
            self.assertIn(fragment, result.stdout + result.stderr)

    def test_example_config_dry_runs(self):
        (self.root / 'data' / 'bristol.osm.pbf').write_bytes(b'')
        result = self.dry_run((ROOT / 'config' / 'config.yaml').read_text())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('all', jobs(result.stdout))

    def test_given_config_is_not_merged_with_example_config(self):
        (self.root / 'config').mkdir()
        (self.root / 'config' / 'config.yaml').write_text((ROOT / 'config' / 'config.yaml').read_text())
        (self.root / 'data' / 'bristol.osm.pbf').write_bytes(b'')
        result = self.dry_run(self.config())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('bristol', result.stdout)

    def test_schema_rejects_unknown_field(self):
        self.assert_rejected({**self.config(), 'typo': 1}, 'typo')

    def test_schema_rejects_bad_md5(self):
        config = self.config()
        config['sources']['remote']['md5'] = 'not-an-md5'
        self.assert_rejected(config, 'not-an-md5')

    def test_url_group_requires_snapshot(self):
        self.assert_rejected(self.config(fetched={'sources': ['remote']}), 'fetched', 'snapshot')

    def test_groups_sharing_a_download_must_agree_on_snapshot(self):
        config = self.config(
            west={'sources': ['remote'], 'snapshot': SNAPSHOT},
            east={'sources': ['remote'], 'snapshot': '2026-10-13T20:21:12Z'},
        )
        self.assert_rejected(config, 'remote', 'east', 'west')

    def test_unknown_source_reference_names_group(self):
        self.assert_rejected(self.config(broken={'sources': ['missing']}), 'broken', 'missing')

    def test_context_without_coverage_rejected(self):
        self.assert_rejected(self.config(edge={'sources': ['a'], 'context_degrees': 0.1}), 'edge', 'coverage')

    def test_single_source_group_has_no_group_input_job(self):
        result = self.dry_run(self.config())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('group_input', jobs(result.stdout))
        self.assertIn('graph', jobs(result.stdout))

    def test_multi_source_group_has_group_input_job(self):
        result = self.dry_run(self.config(pair={'sources': ['a', 'b']}))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('group_input', jobs(result.stdout))
        self.assertIn('results/groups/pair/input.osm.pbf', ' '.join(job_outputs(result.stdout)))

    def test_url_source_is_downloaded_once_for_its_group(self):
        result = self.dry_run(self.config(fetched={'sources': ['remote'], 'snapshot': SNAPSHOT}))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('resources/osm/remote.osm.pbf', ' '.join(job_outputs(result.stdout)))

    def test_heavy_rules_declare_memory_and_profile_caps_total(self):
        profile = yaml.safe_load((ROOT / 'workflow' / 'profiles' / 'default' / 'profile.yaml').read_text())
        self.assertIn('mem_mb', profile['resources'])
        result = self.dry_run(self.config(), '--printshellcmds')
        self.assertEqual(result.returncode, 0, result.stderr)
        graph = result.stdout[result.stdout.index('rule graph:') :]
        graph = graph[: graph.index('\n\n')]
        self.assertIn('mem_mb=6144', graph)

    def test_audit_runs_first_and_gates_merge_not_graph(self):
        result = self.dry_run(self.config(), '--printshellcmds')
        self.assertEqual(result.returncode, 0, result.stderr)
        audit = result.stdout[result.stdout.index('rule audit:') :]
        self.assertRegex(audit[: audit.index('\n\n')], r'priority: \d+')
        graph = result.stdout[result.stdout.index('rule graph:') :]
        graph = graph[: graph.index('\n\n')]
        self.assertNotIn('ownership.json', graph)
        merge = result.stdout[result.stdout.index('rule merge:') :]
        self.assertIn('results/ownership.json', merge[: merge.index('\n\n')])

    def test_missing_local_source_fails_before_running(self):
        config = self.config()
        config['sources']['a']['path'] = 'data/absent.osm.pbf'
        self.assert_rejected(config, 'data/absent.osm.pbf')
        self.assertFalse((self.root / 'results').exists())
