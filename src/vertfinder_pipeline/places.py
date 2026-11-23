"""Annotate a finished climbs.db with where each climb is: nearest settlement, enclosing named area
and the walking/cycling route it belongs to. Runs after any build or regional assembly, since it
only needs the climbs table and OSM extracts covering it."""

import math
import sqlite3
from collections.abc import Iterable, Sequence
from contextlib import closing
from pathlib import Path
from typing import Any

import numpy as np
import numpy.typing as npt
import osmium
import shapely
from shapely import STRtree

from .models import Float64Array, TagLookup

type Place = tuple[float, float, int, str]

PLACE_WEIGHTS = {'city': 3, 'town': 3, 'suburb': 2, 'village': 2, 'quarter': 1, 'neighbourhood': 1, 'hamlet': 1}
MAX_LOCALITY_M = 10_000

NAMED_AREA_TAGS = [
    ('leisure', 'park'),
    ('leisure', 'nature_reserve'),
    ('leisure', 'common'),
    ('landuse', 'forest'),
    ('landuse', 'recreation_ground'),
    ('natural', 'wood'),
    ('natural', 'heath'),
    ('boundary', 'national_park'),
]
# UK national parks and National Landscapes are protected_area class 5 and US National Forests class 6;
# class 4 includes every SSSI.
LANDSCAPE_PROTECT_CLASSES = {'2', '5', '6'}

ROUTE_TYPES = {'hiking', 'foot', 'walking', 'running', 'bicycle', 'mtb'}
NETWORK_RANK = {'iwn': 0, 'nwn': 0, 'rwn': 1, 'ncn': 2, 'icn': 2, 'rcn': 3, 'lwn': 4, 'lcn': 5}
NETWORK_PREFIX = {'ncn': 'NCN', 'rcn': 'Regional Route', 'lcn': 'Route'}

EARTH_RADIUS_M = 6371000.0


def base_way_id(way_id: object) -> int:
    return int(str(way_id).split('_')[0])


def english_name(tags: TagLookup) -> str | None:
    return tags.get('name:en') or tags.get('name')


def route_label(tags: TagLookup) -> str | None:
    name = english_name(tags)
    if name:
        return name
    ref = tags.get('ref')
    if not ref:
        return None
    prefix = NETWORK_PREFIX.get(tags.get('network') or '')
    return f'{prefix} {ref}' if prefix else ref


class PlaceCollector(osmium.SimpleHandler):
    def __init__(self, way_ids: set[int], points: npt.NDArray[np.object_]) -> None:
        super().__init__()
        self.way_ids = way_ids
        self.points = points
        self.tree = STRtree(points)
        self.wkb = osmium.geom.WKBFactory()
        self.places: list[Place] = []
        self.routes: dict[int, tuple[int, str]] = {}
        self.areas: dict[int, tuple[float, str]] = {}

    def node(self, n: osmium.osm.Node) -> None:
        name = english_name(n.tags)
        weight = PLACE_WEIGHTS.get(n.tags.get('place') or '')
        if name and weight:
            self.places.append((n.location.lat, n.location.lon, weight, name))

    def relation(self, r: osmium.osm.Relation) -> None:
        if r.tags.get('type') != 'route' or r.tags.get('route') not in ROUTE_TYPES:
            return
        label = route_label(r.tags)
        if not label:
            return
        rank = NETWORK_RANK.get(r.tags.get('network') or '', 6)
        for m in r.members:
            if m.type == 'w' and m.ref in self.way_ids:
                best = self.routes.get(m.ref)
                if best is None or (rank, label) < best:
                    self.routes[m.ref] = (rank, label)

    def area(self, a: osmium.osm.Area) -> None:
        name = english_name(a.tags)
        if not name or not (
            a.tags.get('protect_class') in LANDSCAPE_PROTECT_CLASSES
            or any(a.tags.get(k) == v for k, v in NAMED_AREA_TAGS)
        ):
            return
        try:
            polygon = shapely.from_wkb(self.wkb.create_multipolygon(a))
            inside = self.tree.query(polygon, predicate='contains')
        except (RuntimeError, osmium.InvalidLocationError, shapely.errors.GEOSException):
            return
        size = float(polygon.area)
        for i in map(int, inside):
            best = self.areas.get(i)
            if best is None or size < best[0]:
                self.areas[i] = (size, name)


def nearest_localities(lats: Sequence[float], lons: Sequence[float], places: Sequence[Place]) -> list[str | None]:
    """Nearest place per point, with bigger places allowed proportionally further away."""
    result: list[str | None] = [None] * len(lats)
    if not places:
        return result
    p_lat = np.array([p[0] for p in places])
    p_lon = np.array([p[1] for p in places])
    weights = np.array([p[2] for p in places], dtype=float)
    cell = MAX_LOCALITY_M / 111_000
    grid: dict[tuple[int, int], list[int]] = {}
    for j, (la, lo) in enumerate(zip(p_lat, p_lon, strict=True)):
        grid.setdefault((int(la // cell), int(lo // cell)), []).append(j)
    for i, (lat, lon) in enumerate(zip(lats, lons, strict=True)):
        gy, gx = int(lat // cell), int(lon // cell)
        lon_reach = math.ceil(1 / max(math.cos(math.radians(lat)), 0.1))
        candidates = [
            j for dy in (-1, 0, 1) for dx in range(-lon_reach, lon_reach + 1) for j in grid.get((gy + dy, gx + dx), ())
        ]
        if not candidates:
            continue
        idx = np.array(candidates)
        dist = haversine_m(lat, lon, p_lat[idx], p_lon[idx])
        score = np.where(dist <= MAX_LOCALITY_M, dist / weights[idx], np.inf)
        k = int(np.argmin(score))
        if np.isfinite(score[k]):
            result[i] = places[idx[k]][3]
    return result


def haversine_m(lat1: float, lon1: float, lat2: Float64Array, lon2: Float64Array) -> Float64Array:
    f1, f2 = np.radians(lat1), np.radians(lat2)
    h = np.sin((f2 - f1) / 2) ** 2 + np.cos(f1) * np.cos(f2) * np.sin(np.radians(lon2 - lon1) / 2) ** 2
    distance: Float64Array = EARTH_RADIUS_M * 2 * np.arcsin(np.sqrt(h))
    return distance


def annotate_places(db_path: str | Path, osm_files: Iterable[str | Path]) -> tuple[int, int]:
    with closing(sqlite3.connect(db_path)) as db:
        rows = db.execute('SELECT way_id, lat, lon FROM climbs ORDER BY rowid').fetchall()
    way_ids = {base_way_id(r[0]) for r in rows}
    lats = [r[1] for r in rows]
    lons = [r[2] for r in rows]
    collector = PlaceCollector(way_ids, shapely.points(lons, lats))
    places = osmium.filter.KeyFilter('place')
    places.enable_for(osmium.osm.NODE)
    areas = osmium.filter.TagFilter(*NAMED_AREA_TAGS, ('boundary', 'protected_area'))
    areas.enable_for(osmium.osm.AREA)
    filters: list[object] = [places, osmium.filter.EntityFilter(~osmium.osm.WAY), areas]
    for osm_file in osm_files:
        print(f'    Reading {osm_file} …')
        collector.apply_file(str(osm_file), locations=True, filters=filters)
    localities = nearest_localities(lats, lons, collector.places)

    records: list[tuple[Any, ...]] = []
    for i, (way_id, _, _) in enumerate(rows):
        area = collector.areas.get(i)
        route = collector.routes.get(base_way_id(way_id))
        record = (way_id, localities[i], area and area[1], route and route[1])
        if any(record[1:]):
            records.append(record)
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute('DROP TABLE IF EXISTS climb_places')
        db.execute("""
            CREATE TABLE climb_places (
                way_id   TEXT PRIMARY KEY,
                locality TEXT,
                area     TEXT,
                route    TEXT
            )
        """)
        db.executemany('INSERT INTO climb_places VALUES (?,?,?,?)', records)
    return len(rows), len(records)
