import math
import re
from pathlib import Path
from typing import TypeGuard, cast

from .models import JsonObject

DEFAULT_MIN_FREE_DISK_GIB = 30
DEFAULT_MAX_RSS_GIB = 6
_IDENTIFIER = re.compile(r'[a-z0-9][a-z0-9_-]*')
_UTC_TIMESTAMP = re.compile(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ')


def require_fields(value: object, required: set[str], optional: set[str], label: str) -> None:
    if not isinstance(value, dict) or not required <= value.keys() or value.keys() - required - optional:
        raise ValueError(f'Invalid fields in {label}; required: {sorted(required)}, optional: {sorted(optional)}')


def require_version(config: JsonObject, label: str) -> None:
    if type(config['version']) is not int or config['version'] != 1:
        raise ValueError(f'{label} version must be 1')


def nonempty_text(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{label} must be a nonempty string')
    return value


def resolve_path(value: object, parent: Path) -> Path:
    return (parent / nonempty_text(value, 'path')).resolve()


def is_finite(value: object) -> bool:
    return type(value) in (float, int) and math.isfinite(cast(float, value))


def is_identifier(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and _IDENTIFIER.fullmatch(value) is not None


def is_utc_timestamp(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and _UTC_TIMESTAMP.fullmatch(value) is not None


def apply_resource_limits(config: JsonObject) -> None:
    reserve = config.setdefault('min_free_disk_gib', DEFAULT_MIN_FREE_DISK_GIB)
    if not is_finite(reserve) or reserve < 0:
        raise ValueError('min_free_disk_gib must be finite and nonnegative')
    budget = config.setdefault('max_rss_gib', DEFAULT_MAX_RSS_GIB)
    if not is_finite(budget) or budget <= 0:
        raise ValueError('max_rss_gib must be finite and positive')


def validate_coverage(value: object) -> None:
    if not isinstance(value, dict):
        raise ValueError('Coverage must be GeoJSON Polygon/MultiPolygon')
    kind = value.get('type')
    if kind == 'FeatureCollection':
        features = value.get('features')
        if not isinstance(features, list) or not features:
            raise ValueError('Coverage FeatureCollection must be nonempty')
        for feature in features:
            if not isinstance(feature, dict) or feature.get('type') != 'Feature':
                raise ValueError('Coverage collection contains a non-Feature')
            validate_coverage(feature)
        return
    if kind == 'Feature':
        validate_coverage(value.get('geometry'))
        return
    if kind not in ('Polygon', 'MultiPolygon'):
        raise ValueError('Coverage must contain Polygon/MultiPolygon geometry')
    polygons = [value.get('coordinates')] if kind == 'Polygon' else value.get('coordinates')
    if not isinstance(polygons, list) or not polygons:
        raise ValueError('Coverage polygons must be nonempty')
    for polygon in polygons:
        if not isinstance(polygon, list) or not polygon:
            raise ValueError('Coverage polygon must contain rings')
        for ring in polygon:
            if not isinstance(ring, list) or len(ring) < 4 or ring[0] != ring[-1]:
                raise ValueError('Coverage ring must be closed with at least four positions')
            for position in ring:
                if (
                    not isinstance(position, list)
                    or len(position) not in (2, 3)
                    or not all(is_finite(number) for number in position)
                    or not -180 <= position[0] <= 180
                    or not -90 <= position[1] <= 90
                ):
                    raise ValueError('Coverage coordinate must be finite WGS84')
