"""Join ways into continuous routes on disk, inside a GraphStore, so country-sized graphs fit in little RAM."""

import array
import itertools
import json
from collections import Counter
from collections.abc import Iterable, Iterator
from functools import lru_cache
from pathlib import Path

import numpy as np

from .disk_graph import GraphStore, pack_nodes, unpack_nodes
from .models import SourcePart, Way
from .way_chaining import Section, compatible_ends, id_key, source_properties, source_sections


def _schema(store: GraphStore) -> None:
    store.db.executescript("""
        CREATE TABLE fragments (
            id INTEGER PRIMARY KEY, way_key TEXT, kind INTEGER, number INTEGER, text TEXT,
            lo INTEGER, hi INTEGER, nodes BLOB, tags TEXT, pavement INTEGER
        );
        CREATE INDEX fragment_order ON fragments(kind,number,text,lo,hi);
        CREATE TABLE sources (
            id INTEGER PRIMARY KEY, way_key TEXT, lo INTEGER, hi INTEGER,
            nodes BLOB, tags TEXT, pavement INTEGER, overlapping INTEGER DEFAULT 0
        );
        CREATE TABLE edges (lo INTEGER, hi INTEGER, owner TEXT, PRIMARY KEY(lo,hi,owner)) WITHOUT ROWID;
        CREATE TABLE sections (
            id INTEGER PRIMARY KEY, way_key TEXT, lo INTEGER, hi INTEGER,
            nodes BLOB, tags TEXT, pavement INTEGER, overlapping INTEGER,
            visited INTEGER DEFAULT 0
        );
        CREATE TABLE ports (port INTEGER PRIMARY KEY, node INTEGER);
        CREATE INDEX ports_by_node ON ports(node,port);
        CREATE TABLE proposals (port INTEGER PRIMARY KEY, other INTEGER);
        CREATE TABLE pairs (port INTEGER PRIMARY KEY, other INTEGER);
        CREATE TABLE walk (port INTEGER PRIMARY KEY);
        CREATE TABLE chain_edges (lo INTEGER, hi INTEGER, PRIMARY KEY(lo,hi)) WITHOUT ROWID;
        CREATE TABLE chains (
            id INTEGER PRIMARY KEY, base_key TEXT, kind INTEGER, number INTEGER, text TEXT,
            nodes BLOB, parts TEXT, trace TEXT
        );
    """)


def _identity(identifier: object) -> tuple[str, int, int, str]:
    kind, value = id_key(identifier)
    return json.dumps(int(value) if kind == 0 else value), kind, value if kind == 0 else 0, value if kind else ''


def _import_fragments(store: GraphStore, ways: Iterable[Way]) -> None:
    for way in ways:
        parts = way.get('source_parts')
        if parts is None:
            parts = [
                {
                    'way_id': way['id'],
                    'start': 0,
                    'end': len(way['nodes']) - 1,
                    'source_start': 0,
                    'source_end': len(way['nodes']) - 1,
                    'reversed': False,
                    'tags': {'highway': way['highway'], 'name': way.get('name', ''), **way.get('tags', {})},
                    'pavement': way.get('pavement', False),
                }
            ]
        for part in parts:
            start, end = part['start'], part['end']
            if not (
                0 <= start < end < len(way['nodes'])
                and 0 <= part['source_start'] < part['source_end']
                and end - start == part['source_end'] - part['source_start']
            ):
                if len(way['nodes']) < 2:
                    continue
                raise ValueError('Invalid source ranges')
            nodes = way['nodes'][start : end + 1]
            if part['reversed']:
                nodes = nodes[::-1]
            store.db.execute(
                """INSERT INTO fragments
                (way_key,kind,number,text,lo,hi,nodes,tags,pavement) VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    *_identity(part['way_id']),
                    part['source_start'],
                    part['source_end'],
                    pack_nodes(nodes),
                    json.dumps(part['tags'], sort_keys=True),
                    int(part.get('pavement', way.get('pavement', False))),
                ),
            )
            store.checkpoint('join: importing source fragments', len(nodes))
    store.db.commit()


def _canonical_sources(store: GraphStore) -> None:
    rows = store.db.execute(
        'SELECT way_key,lo,hi,nodes,tags,pavement FROM fragments ORDER BY kind,number,text,lo,hi DESC'
    )
    count = 0
    for key, group in itertools.groupby(rows, key=lambda row: row[0]):
        originals: list[int] = []
        compact: dict[int, int] = {}
        ways: list[Way] = []
        way_id = json.loads(key)
        for _, low, high, blob, tags, pavement in group:
            indices = array.array('I')
            for node in unpack_nodes(blob):
                if node not in compact:
                    compact[node] = len(originals)
                    originals.append(node)
                indices.append(compact[node])
            part_tags = json.loads(tags)
            ways.append(
                {
                    'id': way_id,
                    'name': part_tags.get('name', ''),
                    'highway': part_tags.get('highway', ''),
                    'nodes': indices,
                    'pavement': bool(pavement),
                    'source_parts': [
                        {
                            'way_id': way_id,
                            'start': 0,
                            'end': len(indices) - 1,
                            'source_start': low,
                            'source_end': high,
                            'reversed': False,
                            'tags': part_tags,
                            'pavement': bool(pavement),
                        }
                    ],
                }
            )
        for section in source_sections(ways):
            nodes = [originals[int(n)] for n in section.nodes]
            store.db.execute(
                'INSERT INTO sources(way_key,lo,hi,nodes,tags,pavement) VALUES (?,?,?,?,?,?)',
                (
                    key,
                    section.source_start,
                    section.source_end,
                    pack_nodes(nodes),
                    json.dumps(section.tags, sort_keys=True),
                    int(section.pavement),
                ),
            )
            store.db.executemany(
                'INSERT OR IGNORE INTO edges VALUES (?,?,?)',
                ((min(a, b), max(a, b), key) for a, b in itertools.pairwise(nodes) if a != b),
            )
            count += 1
            store.checkpoint(f'join: {count:,} canonical source sections', len(nodes))
    store.db.commit()
    print(f'    join: {count:,} canonical source sections; building global degrees', flush=True)
    store.db.executescript("""
        CREATE TABLE physical_edges AS SELECT lo,hi,count(*) AS owners FROM edges GROUP BY lo,hi;
        CREATE UNIQUE INDEX physical_edge_key ON physical_edges(lo,hi);
        CREATE TABLE degree AS SELECT node,count(*) AS degree FROM (
            SELECT lo AS node FROM physical_edges UNION ALL SELECT hi AS node FROM physical_edges
        ) GROUP BY node;
        CREATE UNIQUE INDEX degree_node ON degree(node);
        CREATE TABLE overlapping AS SELECT DISTINCT e.owner FROM edges e
            JOIN physical_edges p ON p.lo=e.lo AND p.hi=e.hi WHERE p.owners>1;
        CREATE UNIQUE INDEX overlapping_owner ON overlapping(owner);
        UPDATE sources SET overlapping=1 WHERE way_key IN (SELECT owner FROM overlapping);
    """)
    store.check_disk()


def _split_sections(store: GraphStore) -> None:
    count = 0
    for _, key, low, _, blob, tags, pavement, overlap in store.db.execute('SELECT * FROM sources ORDER BY id'):
        nodes = unpack_nodes(blob)
        repeated = {n for n, c in Counter(nodes).items() if c > 1}
        junctions: set[int] = set()
        for start in range(0, len(nodes), 500):
            batch = nodes[start : start + 500]
            marks = ','.join('?' for _ in batch)
            junctions.update(
                n
                for n, degree in store.db.execute(f'SELECT node,degree FROM degree WHERE node IN ({marks})', batch)
                if degree != 2
            )
        cuts = [
            0,
            *[
                i
                for i in range(1, len(nodes) - 1)
                if nodes[i] in junctions or nodes[i] in repeated or nodes[i - 1] == nodes[i + 1]
            ],
            len(nodes) - 1,
        ]
        for lo, hi in itertools.pairwise(cuts):
            cursor = store.db.execute(
                """INSERT INTO sections(way_key,lo,hi,nodes,tags,pavement,overlapping)
                VALUES (?,?,?,?,?,?,?)""",
                (key, low + lo, low + hi, pack_nodes(nodes[lo : hi + 1]), tags, pavement, overlap),
            )
            index = cursor.lastrowid
            if index is None:
                raise RuntimeError('Section insert did not return a row id')
            store.db.executemany('INSERT INTO ports VALUES (?,?)', ((2 * index, nodes[lo]), (2 * index + 1, nodes[hi])))
            count += 1
        store.checkpoint(f'join: {count:,} graph sections', len(nodes))
    store.db.commit()


def _section(store: GraphStore, identifier: int) -> Section:
    key, lo, hi, blob, tags, pavement, overlapping = store.db.execute(
        'SELECT way_key,lo,hi,nodes,tags,pavement,overlapping FROM sections WHERE id=?', (identifier,)
    ).fetchone()
    return Section(
        json.loads(key),
        lo,
        hi,
        np.asarray(unpack_nodes(blob), dtype=np.int64),
        json.loads(tags),
        bool(pavement),
        bool(overlapping),
    )


def _continuations(store: GraphStore) -> int:
    @lru_cache(maxsize=4096)
    def load(identifier: int) -> Section:
        return _section(store, identifier)

    maximum = 0
    for (node,) in store.db.execute('SELECT DISTINCT node FROM ports ORDER BY node'):
        ports = [p for (p,) in store.db.execute('SELECT port FROM ports WHERE node=? ORDER BY port', (node,))]
        maximum = max(maximum, len(ports))
        row = store.db.execute('SELECT degree FROM degree WHERE node=?', (node,)).fetchone()
        degree = row[0] if row else 0
        for port in ports:
            first, side = load(port // 2), port % 2
            compatible = [
                other for other in ports if other != port and compatible_ends(first, side, load(other // 2), other % 2)
            ]
            original = [other for other in compatible if load(other // 2).way_id == first.way_id]
            other: int | None = None
            if len(original) == 1:
                other = original[0]
            elif not original and degree == 2 and len(ports) == 2 and len(compatible) == 1:
                other = compatible[0]
            elif not original and first.tags.get('name'):
                named = [other for other in compatible if load(other // 2).tags.get('name') == first.tags['name']]
                if len(named) == 1:
                    other = named[0]
            if other is not None:
                store.db.execute('INSERT INTO proposals VALUES (?,?)', (port, other))
        store.checkpoint('join: matching endpoint continuations', len(ports))
    store.db.execute("""INSERT INTO pairs SELECT a.port,a.other FROM proposals a
        JOIN proposals b ON a.other=b.port AND b.other=a.port""")
    store.db.commit()
    return maximum


def _pair(store: GraphStore, port: int) -> int | None:
    row = store.db.execute('SELECT other FROM pairs WHERE port=?', (port,)).fetchone()
    return int(row[0]) if row else None


def _visited(store: GraphStore, section: int) -> bool:
    return bool(store.db.execute('SELECT visited FROM sections WHERE id=?', (section,)).fetchone()[0])


def _start(store: GraphStore, seed: int) -> int:
    store.db.execute('DELETE FROM walk')
    port = seed * 2
    while (other := _pair(store, port)) is not None:
        if _visited(store, other // 2):
            return port
        if store.db.execute('SELECT 1 FROM walk WHERE port=?', (port,)).fetchone():
            return seed * 2
        store.db.execute('INSERT INTO walk VALUES (?)', (port,))
        port = other ^ 1
    return port


def _assemble(store: GraphStore) -> tuple[int, int]:
    count = maximum = 0
    for (seed,) in store.db.execute('SELECT id FROM sections ORDER BY id'):
        if _visited(store, seed):
            continue
        port = _start(store, seed)
        nodes = array.array('q')
        parts: list[SourcePart] = []
        store.db.execute('DELETE FROM chain_edges')
        while not _visited(store, port // 2):
            index, side = port // 2, port % 2
            section = _section(store, index)
            values: list[int] = section.nodes[::-1].tolist() if side else section.nodes.tolist()
            edges = [(min(a, b), max(a, b)) for a, b in itertools.pairwise(values) if a != b]
            if len(set(edges)) != len(edges):
                raise ValueError('Source section repeats a physical edge')
            duplicate = any(
                store.db.execute('SELECT 1 FROM chain_edges WHERE lo=? AND hi=?', edge).fetchone() for edge in edges
            )
            if duplicate:
                previous = _pair(store, port)
                store.db.execute('DELETE FROM pairs WHERE port IN (?,?)', (port, previous))
                break
            store.db.executemany('INSERT INTO chain_edges VALUES (?,?)', edges)
            store.db.execute('UPDATE sections SET visited=1 WHERE id=?', (index,))
            start = len(nodes) - 1 if nodes else 0
            if nodes and nodes[-1] != values[0]:
                raise ValueError('Noncontiguous source join')
            nodes.extend(values[1:] if nodes else values)
            parts.append(
                {
                    'way_id': section.way_id,
                    'start': start,
                    'end': len(nodes) - 1,
                    'source_start': section.source_start,
                    'source_end': section.source_end,
                    'reversed': side == 1,
                    'tags': section.tags,
                    'pavement': section.pavement,
                }
            )
            other = _pair(store, 2 * index + (side ^ 1))
            if other is None:
                break
            port = other
        base = min((p['way_id'] for p in parts), key=id_key)
        trace = [[p['way_id'], p['source_start'], p['source_end'], p['reversed']] for p in parts]
        store.db.execute(
            'INSERT INTO chains(base_key,kind,number,text,nodes,parts,trace) VALUES (?,?,?,?,?,?,?)',
            (*_identity(base), pack_nodes(nodes), json.dumps(parts), json.dumps(trace)),
        )
        maximum = max(maximum, len(nodes))
        count += 1
        store.checkpoint(f'join: {count:,} assembled chains', len(nodes))
    store.db.commit()
    return count, maximum


def build_chains(store: GraphStore, ways: Iterable[Way] | None = None) -> dict[str, int]:
    _schema(store)
    _import_fragments(store, store.iter_source_ways() if ways is None else ways)
    _canonical_sources(store)
    _split_sections(store)
    maximum_ports = _continuations(store)
    count, maximum = _assemble(store)
    return {'joined_ways': count, 'max_chain_nodes': maximum, 'max_endpoint_ports': maximum_ports}


def iter_chains(store: GraphStore) -> Iterator[Way]:
    def compare(first: str, second: str) -> int:
        def key(encoded: str) -> tuple[tuple[object, ...], ...]:
            return tuple(
                (id_key(identifier), start, end, reverse) for identifier, start, end, reverse in json.loads(encoded)
            )

        a, b = key(first), key(second)
        return (a > b) - (a < b)

    store.db.create_collation('source_order', compare)
    rows = store.db.execute("""SELECT base_key,nodes,parts,
        count(*) OVER (PARTITION BY base_key) AS total,
        row_number() OVER (PARTITION BY base_key ORDER BY trace COLLATE source_order) AS ordinal
        FROM chains ORDER BY kind,number,text,trace COLLATE source_order""")
    for base, blob, encoded, total, index in rows:
        identifier = json.loads(base)
        parts: list[SourcePart] = json.loads(encoded)
        properties = source_properties(parts)
        yield {
            'id': f'{identifier}_j{index - 1}' if total > 1 else identifier,
            'nodes': unpack_nodes(blob),
            'source_parts': parts,
            'name': properties['name'],
            'highway': properties['highway'],
            'pavement': properties['pavement'],
        }


def chain_ways_on_disk(ways: Iterable[Way], directory: str | Path, *, batch_size: int = 4096) -> list[Way]:
    with GraphStore(Path(directory) / 'graph.sqlite', batch_size=batch_size, min_free_disk_gib=0) as store:
        build_chains(store, ways)
        return list(iter_chains(store))
