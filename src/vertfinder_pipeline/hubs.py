"""Build "Hills to run in {city}" hubs: pick OSM cities, towns and big districts, and for each the hardest
runnable climbs nearby by surface. Writes the `hubs`, `hub_climbs` and `hub_facts` tables into a finished
climbs.db that already has `climb_places`."""

import json
import math
import re
import sqlite3
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import osmium
import requests

from .places import haversine_m

SECTIONS = ('road', 'pavement', 'trail')
MIN_GAIN_M = 15
MAX_GRAD = 25
PER_SECTION = 5
MIN_SECTION = 3
EXCLUDED_HIGHWAYS = {'service', 'road', 'sidewalk'}
BUSY_HIGHWAYS = {'motorway', 'trunk', 'primary', 'secondary'}
TRAIL_HIGHWAYS = {'footway', 'path', 'track', 'bridleway', 'cycleway', 'steps'}
HUB_PLACES = {'city', 'town', 'suburb', 'borough'}
MIN_TOWN_POPULATION = 50_000
MIN_DISTRICT_POPULATION = 150_000
CITY_RADIUS_KM = 10
OTHER_RADIUS_KM = 6
WIKIDATA_URL = 'https://query.wikidata.org/sparql'
WIKIDATA_BATCH = 300
WIKIDATA_USER_AGENT = 'vertfinder-pipeline/1.0'
QID = re.compile(r'^Q\d+$')
MIN_HUB_CLIMBS = 20
TOP_PLACES = 5
MIN_PLACE_CLIMBS = 2
PLACE_BATCH = 900
MAX_OVERLAP = 0.5
SAME_PLACE_KM = 3

type Fact = tuple[str, str, int, int]
type Fetch = Callable[[Sequence[str]], dict[str, int | None]]


@dataclass(frozen=True)
class Climb:
    way_id: str
    highway: str
    pavement: bool
    dist_m: float
    avg_grad: float
    lat: float
    lon: float


@dataclass
class Candidate:
    osm_id: int
    name: str
    place: str
    population: int | None
    wikidata: str | None
    lat: float
    lon: float
    region: str


@dataclass
class Hub:
    name: str
    place: str
    population: int | None
    lat: float
    lon: float
    region: str
    climb_count: int
    osm_id: int
    picks: dict[str, list[str]]
    picked: set[str]
    facts: list[Fact]
    biggest: str
    slug: str = ''


def gain_m(c: Climb) -> float:
    return c.dist_m * c.avg_grad / 100


def hardness(c: Climb) -> float:
    return gain_m(c) ** 2 / c.dist_m


def passes_filter(c: Climb) -> bool:
    if c.highway in EXCLUDED_HIGHWAYS:
        return False
    if c.highway in BUSY_HIGHWAYS and not c.pavement:
        return False
    if gain_m(c) < MIN_GAIN_M - 1e-9:
        return False
    return c.avg_grad <= MAX_GRAD


def climb_section(c: Climb) -> str:
    if c.highway in TRAIL_HIGHWAYS:
        return 'trail'
    return 'pavement' if c.pavement else 'road'


def climbs_within(db: sqlite3.Connection, lat: float, lon: float, radius_km: float) -> list[Climb]:
    dlat = radius_km / 111.0
    dlon = radius_km / (111.0 * max(math.cos(math.radians(lat)), 0.01))
    rows = db.execute(
        'SELECT c.way_id, c.highway, c.pavement, c.dist_m, c.avg_grad, c.lat, c.lon '
        'FROM climbs_rtree t JOIN climbs c ON c.rowid = t.id '
        'WHERE t.max_lat >= ? AND t.min_lat <= ? AND t.max_lon >= ? AND t.min_lon <= ?',
        (lat - dlat, lat + dlat, lon - dlon, lon + dlon),
    )
    climbs = [
        c for c in (Climb(str(w), h or '', bool(p), d, g, la, lo) for w, h, p, d, g, la, lo in rows) if passes_filter(c)
    ]
    if not climbs:
        return []
    distances = haversine_m(lat, lon, np.array([c.lat for c in climbs]), np.array([c.lon for c in climbs]))
    return sorted((c for c, d in zip(climbs, distances, strict=True) if d <= radius_km * 1000), key=lambda c: c.way_id)


def pick_sections(climbs: Iterable[Climb]) -> dict[str, list[str]]:
    by_section: dict[str, list[Climb]] = {}
    for c in climbs:
        by_section.setdefault(climb_section(c), []).append(c)
    picks = {}
    for section in SECTIONS:
        members = by_section.get(section, [])
        if len(members) < MIN_SECTION:
            continue
        ranked = sorted(members, key=lambda c: (-hardness(c), c.way_id))
        picks[section] = [c.way_id for c in ranked[:PER_SECTION]]
    return picks


def parse_population(value: str | None) -> int | None:
    if not value:
        return None
    digits = ''.join(ch for ch in value.split(';')[0] if ch.isdigit())
    return int(digits) if digits else None


def region_of(path: str | Path) -> str:
    return Path(path).name.split('.')[0]


def read_candidates(osm_files: Iterable[str | Path]) -> list[Candidate]:
    found: dict[int, Candidate] = {}
    for path in sorted(osm_files, key=lambda p: Path(p).name):
        region = region_of(path)
        nodes = osmium.FileProcessor(str(path), osmium.osm.NODE).with_filter(osmium.filter.KeyFilter('place'))
        for node in nodes:
            if not isinstance(node, osmium.osm.Node):
                continue
            place = node.tags.get('place')
            name = node.tags.get('name:en') or node.tags.get('name')
            if place not in HUB_PLACES or not name or node.id in found:
                continue
            wikidata = node.tags.get('wikidata')
            found[node.id] = Candidate(
                node.id,
                name,
                place,
                parse_population(node.tags.get('population')),
                wikidata if wikidata and QID.match(wikidata) else None,
                node.location.lat,
                node.location.lon,
                region,
            )
    return list(found.values())


def radius_km(place: str) -> int:
    return CITY_RADIUS_KM if place == 'city' else OTHER_RADIUS_KM


def qualifies_by_population(c: Candidate) -> bool:
    if c.place == 'city':
        return True
    if c.place == 'town':
        return (c.population or 0) >= MIN_TOWN_POPULATION
    return (c.population or 0) >= MIN_DISTRICT_POPULATION


def fetch_wikidata_populations(qids: Sequence[str]) -> dict[str, int | None]:
    values = ' '.join(f'wd:{q}' for q in qids if QID.match(q))
    query = (
        'SELECT ?item ?pop ?date WHERE { VALUES ?item { ' + values + ' } '
        '?item p:P1082 ?st . ?st ps:P1082 ?pop . OPTIONAL { ?st pq:P585 ?date } }'
    )
    try:
        response = requests.post(
            WIKIDATA_URL,
            data={'query': query, 'format': 'json'},
            headers={'User-Agent': WIKIDATA_USER_AGENT, 'Accept': 'application/sparql-results+json'},
            timeout=120,
        )
        response.raise_for_status()
        bindings = response.json()['results']['bindings']
    except (requests.RequestException, ValueError, KeyError) as e:
        raise RuntimeError(f'Wikidata population lookup failed: {e}') from e
    best: dict[str, tuple[tuple[str, int], int]] = {}
    for b in bindings:
        qid = b['item']['value'].rsplit('/', 1)[-1]
        try:
            pop = int(float(b['pop']['value']))
        except ValueError:
            continue
        key = (b.get('date', {}).get('value', ''), pop)
        if qid not in best or key > best[qid][0]:
            best[qid] = (key, pop)
    return {q: best[q][1] if q in best else None for q in qids}


def fill_populations(
    candidates: Sequence[Candidate], cache_path: str | Path, fetch: Fetch = fetch_wikidata_populations
) -> None:
    cache_path = Path(cache_path)
    cache: dict[str, int | None] = json.loads(cache_path.read_text()) if cache_path.exists() else {}
    needed = sorted(
        {c.wikidata for c in candidates if c.population is None and c.wikidata} - cache.keys(),
        key=lambda q: int(q[1:]),
    )
    for start in range(0, len(needed), WIKIDATA_BATCH):
        batch = needed[start : start + WIKIDATA_BATCH]
        fetched = fetch(batch)
        cache.update({q: fetched.get(q) for q in batch})
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(cache, sort_keys=True))
    for c in candidates:
        if c.population is None and c.wikidata:
            c.population = cache.get(c.wikidata)


def slugify(name: str) -> str:
    ascii_name = unicodedata.normalize('NFKD', name).encode('ascii', 'ignore').decode().lower().replace("'", '')
    return re.sub(r'[^a-z0-9]+', '-', ascii_name).strip('-')


def assign_slugs(hubs: Sequence[Hub]) -> None:
    taken: set[str] = set()
    for hub in sorted(hubs, key=lambda h: (-(h.population or 0), h.osm_id)):
        base = slugify(hub.name)
        for slug in (base, f'{base}-{hub.region}', f'{base}-{hub.region}-{hub.osm_id}'):
            if slug not in taken:
                break
        hub.slug = slug
        taken.add(slug)


def _require_inputs(db: sqlite3.Connection) -> None:
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='climb_places'").fetchone():
        raise ValueError('climbs.db has no climb_places table; run vertfinder-pipeline places first')


def _overlap(a: set[str], b: set[str]) -> float:
    return len(a & b) / len(a | b) if a | b else 0.0


def _same_place_kept(c: Candidate, found: Sequence[Hub]) -> bool:
    same = [kept for kept in found if slugify(kept.name) == slugify(c.name)]
    if not same:
        return False
    distances = haversine_m(c.lat, c.lon, np.array([k.lat for k in same]), np.array([k.lon for k in same]))
    return bool((distances <= SAME_PLACE_KM * 1000).any())


def _select_hubs(db: sqlite3.Connection, candidates: Sequence[Candidate]) -> list[Hub]:
    found: list[Hub] = []
    for c in sorted(candidates, key=lambda c: (-(c.population or 0), c.osm_id)):
        if not slugify(c.name) or _same_place_kept(c, found):
            continue
        if not qualifies_by_population(c):
            continue
        climbs = climbs_within(db, c.lat, c.lon, radius_km(c.place))
        if len(climbs) < MIN_HUB_CLIMBS:
            continue
        picks = pick_sections(climbs)
        picked = {way_id for ids in picks.values() for way_id in ids}
        if any(_overlap(picked, kept.picked) >= MAX_OVERLAP for kept in found):
            continue
        found.append(
            Hub(
                c.name,
                c.place,
                c.population,
                c.lat,
                c.lon,
                c.region,
                len(climbs),
                c.osm_id,
                picks,
                picked,
                hub_facts(db, climbs),
                max(climbs, key=lambda c: (gain_m(c), c.way_id)).way_id,
            )
        )
    return found


def hub_facts(db: sqlite3.Connection, climbs: Sequence[Climb]) -> list[Fact]:
    facts: list[Fact] = [
        ('section', s, n, SECTIONS.index(s) + 1)
        for s, n in sorted(Counter(climb_section(c) for c in climbs).items(), key=lambda x: SECTIONS.index(x[0]))
    ]
    counts: dict[str, Counter[str]] = {'locality': Counter(), 'area': Counter(), 'route': Counter()}
    ids = [c.way_id for c in climbs]
    for start in range(0, len(ids), PLACE_BATCH):
        batch = ids[start : start + PLACE_BATCH]
        rows = db.execute(
            f'SELECT locality, area, route FROM climb_places WHERE way_id IN ({",".join("?" * len(batch))})', batch
        )
        for row in rows:
            for kind, name in zip(('locality', 'area', 'route'), row, strict=True):
                if name:
                    counts[kind][name] += 1
    for kind, counter in counts.items():
        floor = 1 if kind == 'locality' else MIN_PLACE_CLIMBS
        top = sorted((x for x in counter.items() if x[1] >= floor), key=lambda x: (-x[1], x[0]))[:TOP_PLACES]
        facts += [(kind, name, n, rank) for rank, (name, n) in enumerate(top, start=1)]
    return facts


def build_hubs(
    db_path: str | Path,
    osm_files: Iterable[str | Path],
    wikidata_cache: str | Path,
    fetch: Fetch = fetch_wikidata_populations,
) -> int:
    with closing(sqlite3.connect(db_path)) as db, db:
        _require_inputs(db)
        candidates = read_candidates(osm_files)
        fill_populations(candidates, wikidata_cache, fetch=fetch)
        found = _select_hubs(db, candidates)
        assign_slugs(found)
        for table in ('hub_facts', 'hub_climbs', 'hubs'):
            db.execute(f'DROP TABLE IF EXISTS {table}')
        db.execute("""CREATE TABLE hubs (slug TEXT PRIMARY KEY, name TEXT NOT NULL, place TEXT NOT NULL,
                      population INTEGER, lat REAL NOT NULL, lon REAL NOT NULL, region TEXT NOT NULL,
                      climb_count INTEGER NOT NULL, osm_id INTEGER NOT NULL, biggest_way_id TEXT NOT NULL)""")
        db.execute("""CREATE TABLE hub_facts (hub_slug TEXT NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL,
                      climbs INTEGER NOT NULL, rank INTEGER NOT NULL, PRIMARY KEY (hub_slug, kind, rank))""")
        db.execute("""CREATE TABLE hub_climbs (hub_slug TEXT NOT NULL, section TEXT NOT NULL, rank INTEGER NOT NULL,
                      way_id TEXT NOT NULL, PRIMARY KEY (hub_slug, section, rank))""")
        for hub in sorted(found, key=lambda h: h.slug):
            db.execute(
                'INSERT INTO hubs VALUES (?,?,?,?,?,?,?,?,?,?)',
                (
                    hub.slug,
                    hub.name,
                    hub.place,
                    hub.population,
                    hub.lat,
                    hub.lon,
                    hub.region,
                    hub.climb_count,
                    hub.osm_id,
                    hub.biggest,
                ),
            )
            db.executemany('INSERT INTO hub_facts VALUES (?,?,?,?,?)', [(hub.slug, *fact) for fact in hub.facts])
            db.executemany(
                'INSERT INTO hub_climbs VALUES (?,?,?,?)',
                [
                    (hub.slug, section, rank, way_id)
                    for section in SECTIONS
                    for rank, way_id in enumerate(hub.picks.get(section, []), start=1)
                ],
            )
    return len(found)
