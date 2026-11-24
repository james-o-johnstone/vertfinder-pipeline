"""Per-stage code hashes: import closure, data files, lockfile and tools, used as Snakemake rerun params."""

import ast
import hashlib
import sys
from collections.abc import Iterator, Sequence
from pathlib import Path

from .files import hash_file
from .toolchain import PACKAGE, ROOT, tool_versions


def _imports(path: Path, package: str) -> Iterator[str]:
    for node in ast.walk(ast.parse(path.read_text(), str(path))):
        if isinstance(node, ast.Import):
            for alias in node.names:
                prefix, _, rest = alias.name.partition('.')
                if prefix == package and rest:
                    yield rest.split('.')[0]
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ''
            if node.level == 1:
                base = module
            elif node.level == 0 and (module == package or module.startswith(f'{package}.')):
                base = module.removeprefix(package).lstrip('.')
            else:
                continue
            if base:
                yield base.split('.')[0]
            else:
                yield from (alias.name for alias in node.names)


def module_closure(entry: str, package: Path = PACKAGE) -> list[Path]:
    seen: set[Path] = set()
    pending = [entry]
    while pending:
        path = package / f'{pending.pop()}.py'
        if path in seen or not path.is_file():
            continue
        seen.add(path)
        pending.extend(_imports(path, package.name))
    return sorted(seen)


def stage_code_hash(
    entries: Sequence[str],
    *,
    data_files: Sequence[str] = (),
    tools: Sequence[str] = (),
    package: Path = PACKAGE,
    lockfile: Path = ROOT / 'uv.lock',
) -> str:
    digest = hashlib.sha256()
    files = sorted({path for entry in entries for path in module_closure(entry, package)})
    for path in [*files, *(package / name for name in data_files)]:
        digest.update(f'{path.relative_to(package)}\0{hash_file(path)}\n'.encode())
    digest.update(f'lock\0{hash_file(lockfile)}\npython\0{sys.version}\n'.encode())
    versions = tool_versions() if tools else {}
    for name in tools:
        digest.update(f'{name}\0{versions[name]}\n'.encode())
    return digest.hexdigest()
