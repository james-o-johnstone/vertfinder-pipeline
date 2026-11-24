"""Coverage polygons from GeoJSON or Osmosis .poly files, with buffering for whole-way extracts."""

import json
from typing import Any, Self

from shapely.geometry import mapping, shape
from shapely.geometry.base import BaseGeometry

from .models import JsonObject
from .validation import is_finite, validate_coverage


class Geometry:
    geometry: BaseGeometry

    def __init__(self, value: JsonObject) -> None:
        if value.get('type') == 'Feature':
            value = value['geometry']
        if value.get('type') in ('Polygon', 'MultiPolygon'):
            validate_coverage(value)
        self.geometry = shape(value)
        if not self.geometry.is_valid:
            raise ValueError('Invalid geometry')

    @classmethod
    def _result(cls, geometry: BaseGeometry) -> Self:
        result = cls.__new__(cls)
        result.geometry = geometry
        return result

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
        if not is_finite(distance) or distance < 0:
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
    for excluded, value in sections:
        part = Geometry(value)
        result = result.difference(part) if excluded else result.union(part)
    if result.is_empty():
        raise ValueError('Empty provider polygon')
    return result.json()
