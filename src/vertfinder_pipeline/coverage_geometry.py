import json
from typing import Any, Self

from shapely.geometry import mapping, shape
from shapely.geometry.base import BaseGeometry

from .models import JsonObject
from .regional_build import _finite, validate_coverage


class Geometry:
    _geometry: BaseGeometry | None

    def __init__(self, value: JsonObject) -> None:
        if value.get('type') == 'Feature':
            value = value['geometry']
        if value.get('type') in ('Polygon', 'MultiPolygon'):
            validate_coverage(value)
        self._geometry = shape(value)
        if not self._geometry.is_valid:
            raise ValueError('Invalid geometry')

    @classmethod
    def _result(cls, geometry: BaseGeometry) -> Self:
        result = cls.__new__(cls)
        result._geometry = geometry
        return result

    def close(self) -> None:
        self._geometry = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    @property
    def geometry(self) -> BaseGeometry:
        if self._geometry is None:
            raise ValueError('Geometry is closed')
        return self._geometry

    def json(self) -> JsonObject:
        value: JsonObject = json.loads(json.dumps(mapping(self.geometry), allow_nan=False))
        return value

    def is_empty(self) -> bool:
        return bool(self.geometry.is_empty)

    def intersects(self, other: 'Geometry') -> bool:
        return bool(self.geometry.intersects(other.geometry))

    def intersection(self, other: 'Geometry') -> Self:
        return self._result(self.geometry.intersection(other.geometry))

    def union(self, other: 'Geometry') -> Self:
        return self._result(self.geometry.union(other.geometry))

    def difference(self, other: 'Geometry') -> Self:
        return self._result(self.geometry.difference(other.geometry))

    def buffer(self, distance: float) -> Self:
        if not _finite(distance) or distance < 0:
            raise ValueError('Context distance must be finite and nonnegative')
        return self._result(self.geometry.buffer(distance, quad_segs=8))


def parse_poly(text: str) -> JsonObject:
    lines = iter(text.splitlines())
    next(lines, None)
    sections: list[tuple[bool, JsonObject]] = []
    ended = False
    for name in lines:
        name = name.strip()
        if not name:
            continue
        if name == 'END':
            ended = True
            break
        ring: list[list[float]] = []
        for line in lines:
            if line.strip() == 'END':
                break
            values = [float(value) for value in line.split()]
            if len(values) != 2:
                raise ValueError('Provider polygon positions require two coordinates')
            ring.append(values)
        else:
            raise ValueError('Unterminated provider polygon ring')
        value: dict[str, Any] = {'type': 'Polygon', 'coordinates': [ring]}
        validate_coverage(value)
        sections.append((name.startswith('!'), value))
    if not ended or not any(not excluded for excluded, _ in sections) or any(line.strip() for line in lines):
        raise ValueError('Incomplete provider polygon')
    result = Geometry({'type': 'GeometryCollection', 'geometries': []})
    try:
        for excluded, value in sections:
            with Geometry(value) as part:
                merged = result.difference(part) if excluded else result.union(part)
            result.close()
            result = merged
        if result.is_empty():
            raise ValueError('Empty provider polygon')
        return result.json()
    finally:
        result.close()
