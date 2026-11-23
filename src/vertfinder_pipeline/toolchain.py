"""The source checkout and external tools that regional builds depend on and record in their reports."""

import functools
import importlib.metadata
import shutil
import subprocess
import sys
from pathlib import Path

from .files import read_json
from .models import JsonObject

PACKAGE = Path(__file__).resolve().parent
ROOT = PACKAGE.parents[1]
PYTHON_DEPENDENCIES = ('osmium', 'numpy', 'rasterio', 'requests', 'tqdm')
PMTILES_PACKAGE = ROOT / 'node_modules/pmtiles/package.json'


def require_checkout() -> None:
    if not (ROOT / '.git').exists() or not (ROOT / 'package-lock.json').is_file():
        raise RuntimeError(
            'Regional commands record and protect the source tree, so they must run from a git checkout '
            f'of vertfinder-pipeline (expected one at {ROOT}); see README.md'
        )


def tracked_files() -> list[Path]:
    require_checkout()
    output = subprocess.check_output(['git', 'ls-files', '-z'], cwd=ROOT)
    return [ROOT / name for name in output.decode().split('\0') if name]


def _on_path(name: str) -> Path:
    executable = shutil.which(name)
    if not executable:
        raise RuntimeError(f'Required executable is missing: {name}')
    return Path(executable)


@functools.cache
def node_executable() -> Path:
    """The real Node.js binary, so version-manager shims cannot pick a different version per directory."""
    result = subprocess.run(
        [str(_on_path('node')), '-p', 'process.execPath'], cwd=ROOT, check=True, capture_output=True, text=True
    )
    return Path(result.stdout.strip()).resolve()


def _version(executable: Path) -> str:
    result = subprocess.run(
        [str(executable), '--version'],
        cwd=ROOT,
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    return result.stdout.strip()


def tool_versions() -> JsonObject:
    versions: JsonObject = {'python': sys.version, 'python_executable': sys.executable}
    for name in PYTHON_DEPENDENCIES:
        versions[name] = importlib.metadata.version(name)
    for name, executable in (('node', node_executable()), ('tippecanoe', _on_path('tippecanoe').resolve())):
        versions[name] = _version(executable)
        versions[f'{name}_path'] = str(executable)
    if not PMTILES_PACKAGE.is_file():
        raise RuntimeError('PMTiles validation needs Node dependencies: run npm ci')
    versions['pmtiles'] = read_json(PMTILES_PACKAGE)['version']
    return versions
