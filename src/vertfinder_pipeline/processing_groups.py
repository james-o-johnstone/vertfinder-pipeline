import fcntl
import hashlib
import json
import re
import subprocess
import uuid
from pathlib import Path
from typing import Any

from . import process
from . import regional_build as rb
from .models import JsonObject
from .osm_acquisition import osm_timestamp
from .osm_extract import _report_digest, extract_fingerprint
from .source_ownership import audit_ownership, ownership_signature


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def load_group_manifest(manifest: str | Path) -> JsonObject:
    path = Path(manifest).resolve()
    manifest_hash = rb.hash_file(path)
    config: JsonObject = rb.read_json(path)
    rb._fields(
        config,
        {
            'version',
            'regions_manifest',
            'expected_timestamp',
            'output_root',
            'build_output_root',
            'output_manifest',
            'groups',
        },
        {'min_free_disk_gib', 'max_rss_gib'},
        'processing groups',
    )
    if type(config['version']) is not int or config['version'] != 1:
        raise ValueError('Group manifest version must be 1')
    if not isinstance(config['expected_timestamp'], str) or not re.fullmatch(
        r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ', config['expected_timestamp']
    ):
        raise ValueError('Expected timestamp must be UTC ISO 8601')
    for name, default, positive in (('min_free_disk_gib', 30, False), ('max_rss_gib', 6, True)):
        value = config.setdefault(name, default)
        if not rb._finite(value) or value < 0 or (positive and value == 0):
            raise ValueError(f'Invalid {name}')
    for name in ('regions_manifest', 'output_root', 'build_output_root', 'output_manifest'):
        candidate = (path.parent / rb._text(config[name], name)).absolute()
        if name == 'output_manifest' and (candidate.is_symlink() or (candidate.exists() and not candidate.is_file())):
            raise ValueError('Compiled output must be an unaliased file')
        config[name] = str(candidate.resolve())
    region_path = Path(config['regions_manifest'])
    parsed_hashes = {str(path): manifest_hash, str(region_path): rb.hash_file(region_path)}
    raw_regions = rb.read_json(region_path)
    if isinstance(raw_regions, dict) and isinstance(raw_regions.get('regions'), list):
        for region in raw_regions['regions']:
            if isinstance(region, dict) and 'coverage' in region:
                coverage = rb._path(region['coverage'], region_path.parent)
                parsed_hashes[str(coverage)] = rb.hash_file(coverage)
    source = rb.load_manifest(region_path)
    if any(rb.hash_file(file) != digest for file, digest in parsed_hashes.items()):
        raise RuntimeError('Manifest or coverage changed while parsing')
    members = {region['id']: region for region in source['regions']}
    groups = config['groups']
    if not isinstance(groups, list) or not groups:
        raise ValueError('Processing groups must be nonempty')
    identifiers, assigned = set(), []
    for group in groups:
        rb._fields(group, {'id', 'members'}, set(), 'processing group')
        identifier = rb._text(group['id'], 'group id')
        if not re.fullmatch(r'[a-z0-9][a-z0-9_-]*', identifier) or identifier in identifiers:
            raise ValueError('Invalid or duplicate processing group id')
        identifiers.add(identifier)
        if (
            not isinstance(group['members'], list)
            or not group['members']
            or any(not isinstance(member, str) or member not in members for member in group['members'])
        ):
            raise ValueError('Group contains missing or unknown members')
        assigned.extend(group['members'])
        group['members'] = sorted(group['members'])
    if len(assigned) != len(set(assigned)) or set(assigned) != set(members):
        raise ValueError('Every source region must belong to exactly one processing group')
    roots = [Path(config[name]) for name in ('output_root', 'build_output_root')]
    others = [Path(source[name]) for name in ('output_root', 'elevation_cache')]
    if any(
        a.is_relative_to(b) or b.is_relative_to(a)
        for a, b in [(roots[0], roots[1]), *[(root, other) for root in roots for other in others]]
    ):
        raise ValueError('Preparation, build and cache roots must be disjoint')
    protected = [path, Path(config['regions_manifest']), *rb.SOURCE_FILES]
    protected.extend(
        rb.ROOT / name
        for name in subprocess.check_output(['git', 'ls-files', '-z'], cwd=rb.ROOT).decode().split('\0')
        if name
    )
    for region in members.values():
        protected.extend(Path(region[name]) for name in ('osm_file', 'coverage') if name in region)
    if any(
        rb.ROOT.is_relative_to(root) or any(file.resolve().is_relative_to(root) for file in protected) for root in roots
    ):
        raise ValueError('Output root contains protected source/implementation files')
    output = Path(config['output_manifest'])
    if any(output.is_relative_to(root) for root in roots + others):
        raise ValueError('Compiled manifest must be outside preparation/build/cache roots')
    process._validate_output_paths(protected, [output, output.with_name(output.name + '.report.json')])
    report_path = output.with_name(output.name + '.report.json')
    if report_path.is_symlink() or any(file.exists() and file.stat().st_nlink != 1 for file in (output, report_path)):
        raise ValueError('Compiled outputs must be unaliased regular files')
    if output.exists() or report_path.exists():
        if not report_path.is_file():
            raise ValueError('Existing compiled output has no ownership report')
        report = rb.read_json(report_path)
        if (
            not isinstance(report, dict)
            or report.get('build_kind') != 'processing_groups'
            or report.get('group_manifest') != str(path)
            or report.get('report_sha256') != _report_digest(report)
        ):
            raise ValueError('Existing compiled report is unowned or corrupt')
    config.update(
        groups=sorted(groups, key=lambda group: group['id']),
        source=source,
        members=members,
        manifest_path=str(path),
        parsed_hashes=parsed_hashes,
    )
    return config


def _input_state(config: JsonObject) -> dict[str, str]:
    files = {config['manifest_path'], config['regions_manifest']}
    for region in config['members'].values():
        files.update(region[name] for name in ('osm_file', 'coverage') if name in region)
    state = {str(Path(file)): rb.hash_file(file) for file in sorted(files)}
    if any(state.get(file) != digest for file, digest in config['parsed_hashes'].items()):
        raise RuntimeError('Manifest or coverage changed after parsing')
    for region in config['members'].values():
        if osm_timestamp(region['osm_file']) != config['expected_timestamp']:
            raise ValueError(f'Source timestamp mismatch: {region["id"]}')
    return state


def _attempt_from_pointer(directory: Path, fingerprint: str, name: str = 'completed.json') -> Path | None:
    pointer = directory / name
    if pointer.is_symlink() or not pointer.is_file():
        return None
    try:
        value = rb.read_json(pointer)
        relative = Path(value['attempt'])
        if (
            value.get('fingerprint') != fingerprint
            or relative.is_absolute()
            or len(relative.parts) != 2
            or relative.parts[0] != 'attempts'
        ):
            return None
        attempt = directory / relative
        if attempt.resolve() != attempt or not attempt.is_dir():
            return None
        return attempt
    except (ValueError, KeyError, TypeError, OSError):
        return None


def _merge_valid(attempt: Path, fingerprint: str, hashes: dict[str, str], timestamp: str) -> bool:
    path = attempt / 'input.osm.pbf'
    report_path = path.with_name(path.name + '.report.json')
    if path.is_symlink() or report_path.is_symlink():
        return False
    try:
        report: object = rb.read_json(report_path)
        return (
            isinstance(report, dict)
            and report.get('status') == 'completed'
            and report.get('fingerprint') == fingerprint
            and report.get('report_sha256') == _report_digest(report)
            and report.get('sources') == hashes
            and report.get('osm_timestamp') == timestamp
            and report.get('selection_mode') == 'all_highways'
            and report.get('coverage') is None
            and report.get('context_degrees') == 0
            and report.get('output_sha256') == rb.hash_file(path)
            and osm_timestamp(path) == timestamp
        )
    except (ValueError, OSError, TypeError, RuntimeError):
        return False


def _run(config: JsonObject, attempt: Path, lock_fd: int, command: list[str]) -> None:
    observations: dict[str, Any] = {}
    try:
        code, _ = rb._run_child(
            command,
            attempt,
            lock_fd,
            min_free_disk_gib=config['min_free_disk_gib'],
            max_rss_gib=config['max_rss_gib'],
            observations=observations,
        )
        if code or observations.get('stop_reason'):
            raise RuntimeError(f'Processing failed ({observations.get("stop_reason")}); see {attempt / "build.log"}')
        observations['status'] = 'completed'
    except BaseException as error:
        observations.update(status='failed', error=f'{type(error).__name__}: {error}')
        raise
    finally:
        rb.atomic_json(attempt / 'supervisor.json', observations)


def _prepare_group(config: JsonObject, group: JsonObject, state: dict[str, str], lock_fd: int) -> JsonObject:
    identifier = group['id']
    members = [config['members'][name] for name in group['members']]
    sources = sorted({member['osm_file'] for member in members})
    if len(sources) == 1:
        member = members[0]
        return {
            'status': 'referenced',
            'osm_file': member['osm_file'],
            'members': group['members'],
            'sha256': state[member['osm_file']],
            **({'coverage': member['coverage']} if len(members) == 1 and 'coverage' in member else {}),
        }
    hashes = {source: state[source] for source in sources}
    fingerprint = extract_fingerprint(hashes, None, 0, config['expected_timestamp'], True)
    directory = rb._safe_directory(Path(config['output_root']) / 'groups' / identifier, Path(config['output_root']))
    attempt = _attempt_from_pointer(directory, fingerprint)
    if attempt is None or not _merge_valid(attempt, fingerprint, hashes, config['expected_timestamp']):
        attempt = _attempt_from_pointer(directory, fingerprint, 'candidate.json')
    if attempt is not None and _merge_valid(attempt, fingerprint, hashes, config['expected_timestamp']):
        status = 'reused'
    else:
        attempts = rb._safe_directory(directory / 'attempts', Path(config['output_root']))
        attempt = attempts / uuid.uuid4().hex
        attempt.mkdir()
        command = rb.cli_command(
            'prepare-extract',
            '--all-highways',
            '--output',
            str(attempt / 'input.osm.pbf'),
            '--expected-timestamp',
            config['expected_timestamp'],
            '--min-free-disk-gib',
            str(config['min_free_disk_gib']),
        )
        for source in sources:
            command.extend(['--source', source])
        _run(config, attempt, lock_fd, command)
        if not _merge_valid(attempt, fingerprint, hashes, config['expected_timestamp']):
            raise RuntimeError(f'Merged source verification failed: {identifier}')
        rb.atomic_json(
            directory / 'candidate.json', {'attempt': str(attempt.relative_to(directory)), 'fingerprint': fingerprint}
        )
        status = 'built'
    path = attempt / 'input.osm.pbf'
    return {
        'status': status,
        'osm_file': str(path),
        'members': group['members'],
        'sha256': rb.hash_file(path),
        'attempt': str(attempt),
        'fingerprint': fingerprint,
    }


def run_audit_worker(request_path: str | Path) -> None:
    request = rb.read_json(request_path)
    attempt = Path(request['attempt'])
    report: JsonObject = {'status': 'running', 'stage': 'ownership-audit', 'fingerprint': request['fingerprint']}
    rb.atomic_json(attempt / 'report.json', report)
    try:
        report.update(
            audit_ownership(
                request['groups'], attempt / 'ownership.db', request['expected_timestamp'], request['min_free_disk_gib']
            )
        )
        report['report_sha256'] = _report_digest(report)
        rb.atomic_json(attempt / 'report.json', report)
    except BaseException as error:
        report.update(status='failed', error=f'{type(error).__name__}: {error}')
        rb.atomic_json(attempt / 'report.json', report)
        raise


def _audit(config: JsonObject, prepared: dict[str, JsonObject], lock_fd: int) -> JsonObject:
    groups = [{'id': identifier, 'osm_file': value['osm_file']} for identifier, value in sorted(prepared.items())]
    hashes = {value['osm_file']: value['sha256'] for value in prepared.values()}
    signature = ownership_signature()
    fingerprint = _digest(
        {'groups': groups, 'hashes': hashes, 'timestamp': config['expected_timestamp'], 'eligibility': signature}
    )
    root = Path(config['output_root'])
    directory = rb._safe_directory(root / 'ownership-audit', root)
    attempt = _attempt_from_pointer(directory, fingerprint)
    if attempt is None:
        attempt = _attempt_from_pointer(directory, fingerprint, 'candidate.json')
    if attempt is not None:
        try:
            report = rb.read_json(attempt / 'report.json')
            if (
                isinstance(report, dict)
                and not (attempt / 'report.json').is_symlink()
                and not (attempt / 'ownership.db').is_symlink()
                and report.get('status') == 'completed'
                and report.get('fingerprint') == fingerprint
                and report.get('source_hashes') == hashes
                and report.get('eligibility_signature') == signature
                and report.get('report_sha256') == _report_digest(report)
                and report.get('database_sha256') == rb.hash_file(attempt / 'ownership.db')
            ):
                return {'status': 'reused', 'attempt': str(attempt), 'report': report}
        except (ValueError, OSError, TypeError):
            pass
    attempts = rb._safe_directory(directory / 'attempts', root)
    attempt = attempts / uuid.uuid4().hex
    attempt.mkdir()
    request = attempt / 'request.json'
    rb.atomic_json(
        request,
        {
            'groups': groups,
            'expected_timestamp': config['expected_timestamp'],
            'min_free_disk_gib': config['min_free_disk_gib'],
            'fingerprint': fingerprint,
            'attempt': str(attempt),
        },
    )
    _run(config, attempt, lock_fd, rb.cli_command('prepare-groups', '--worker-audit', str(request)))
    report = rb.read_json(attempt / 'report.json')
    if (
        report.get('status') != 'completed'
        or report.get('source_hashes') != hashes
        or report.get('eligibility_signature') != signature
        or report.get('fingerprint') != fingerprint
        or report.get('report_sha256') != _report_digest(report)
        or report.get('database_sha256') != rb.hash_file(attempt / 'ownership.db')
    ):
        raise RuntimeError('Ownership audit verification failed')
    rb.atomic_json(
        directory / 'candidate.json', {'attempt': str(attempt.relative_to(directory)), 'fingerprint': fingerprint}
    )
    return {'status': 'built', 'attempt': str(attempt), 'report': report}


def prepare_groups(path: str | Path) -> JsonObject:
    config = load_group_manifest(path)
    root = Path(config['output_root'])
    root.mkdir(parents=True, exist_ok=True)
    lock_path = root / '.groups.lock'
    if lock_path.is_symlink():
        raise ValueError('Group lock must not be a symlink')
    with lock_path.open('a') as lock, rb._interrupt_handlers():
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError('Another group preparation is active') from error
        state = _input_state(config)
        prepared: dict[str, JsonObject] = {}
        for group in config['groups']:
            rb._check_disk(config, root)
            print(f'groups: preparing {group["id"]}', flush=True)
            prepared[group['id']] = _prepare_group(config, group, state, lock.fileno())
        audit = _audit(config, prepared, lock.fileno())
        if _input_state(config) != state:
            raise RuntimeError('Group inputs or manifests changed during preparation')
        if audit['report']['eligibility_signature'] != ownership_signature():
            raise RuntimeError('Eligibility changed during preparation')
        for value in prepared.values():
            if (
                rb.hash_file(value['osm_file']) != value['sha256']
                or osm_timestamp(value['osm_file']) != config['expected_timestamp']
            ):
                raise RuntimeError('Prepared group changed during verification')
            if 'fingerprint' in value:
                hashes = {
                    config['members'][member]['osm_file']: state[config['members'][member]['osm_file']]
                    for member in value['members']
                }
                if extract_fingerprint(hashes, None, 0, config['expected_timestamp'], True) != value['fingerprint']:
                    raise RuntimeError('Source producer recipe changed during preparation')
        regions = []
        for identifier, value in prepared.items():
            regions.append(
                {
                    'id': identifier,
                    'osm_file': value['osm_file'],
                    'provider': 'Geofabrik',
                    'extract': 'processing-group:' + identifier,
                    'snapshot': config['expected_timestamp'],
                    **({'coverage': value['coverage']} if 'coverage' in value else {}),
                }
            )
        compiled = {
            'version': 1,
            'output_root': config['build_output_root'],
            'elevation_source': config['source']['elevation_source'],
            'elevation_cache': config['source']['elevation_cache'],
            'regions': regions,
            'min_free_disk_gib': config['min_free_disk_gib'],
            'max_rss_gib': config['max_rss_gib'],
        }
        result = {
            'status': 'completed',
            'build_kind': 'processing_groups',
            'group_manifest': config['manifest_path'],
            'groups': prepared,
            'audit': audit,
            'inputs': state,
            'products': config['source']['regions'],
            'output_manifest': config['output_manifest'],
            'production_ready': False,
        }
        output = Path(config['output_manifest'])
        output.parent.mkdir(parents=True, exist_ok=True)
        report_path = output.with_name(output.name + '.report.json')
        result['report_sha256'] = _report_digest(result)
        for identifier, value in prepared.items():
            if 'fingerprint' in value:
                directory = root / 'groups' / identifier
                rb.atomic_json(
                    directory / 'completed.json',
                    {
                        'attempt': str(Path(value['attempt']).relative_to(directory)),
                        'fingerprint': value['fingerprint'],
                    },
                )
        directory = root / 'ownership-audit'
        rb.atomic_json(
            directory / 'completed.json',
            {
                'attempt': str(Path(audit['attempt']).relative_to(directory)),
                'fingerprint': audit['report']['fingerprint'],
            },
        )
        rb.atomic_json(report_path, result)
        rb.atomic_json(output, compiled)
        return result
