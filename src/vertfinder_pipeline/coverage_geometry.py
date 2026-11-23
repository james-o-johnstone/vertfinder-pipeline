import json

from shapely.geometry import mapping, shape

from .regional_build import _finite, validate_coverage


class Geometry:
    def __init__(self, value):
        if value.get('type') == 'Feature':
            value = value['geometry']
        if value.get('type') in ('Polygon', 'MultiPolygon'):
            validate_coverage(value)
        self._geometry = shape(value)
        if not self._geometry.is_valid:
            raise ValueError('Invalid geometry')

    @classmethod
    def _result(cls, geometry):
        result = cls.__new__(cls)
        result._geometry = geometry
        return result

    def close(self):
        self._geometry = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def json(self):
        return json.loads(json.dumps(mapping(self._geometry), allow_nan=False))

    def is_empty(self):
        return self._geometry.is_empty

    def intersects(self, other):
        return self._geometry.intersects(other._geometry)

    def intersection(self, other):
        return self._result(self._geometry.intersection(other._geometry))

    def union(self, other):
        return self._result(self._geometry.union(other._geometry))

    def difference(self, other):
        return self._result(self._geometry.difference(other._geometry))

    def buffer(self, distance):
        if not _finite(distance) or distance < 0:
            raise ValueError('Context distance must be finite and nonnegative')
        return self._result(self._geometry.buffer(distance, quad_segs=8))


def parse_poly(text):
    lines = iter(text.splitlines())
    next(lines, None)
    sections = []
    ended = False
    for name in lines:
        name = name.strip()
        if not name:
            continue
        if name == 'END':
            ended = True
            break
        ring = []
        for line in lines:
            if line.strip() == 'END':
                break
            values = [float(value) for value in line.split()]
            if len(values) != 2:
                raise ValueError('Provider polygon positions require two coordinates')
            ring.append(values)
        else:
            raise ValueError('Unterminated provider polygon ring')
        value = {'type': 'Polygon', 'coordinates': [ring]}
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
