"""Join OSM ways into continuous routes through shared nodes, keeping source sections and stopping at forks."""

import array
import itertools
import operator
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np
import numpy.typing as npt

from .models import IntArray, SourcePart, Tags, Way, WayId, WayProperties

type UInt32Array = npt.NDArray[np.uint32]
type NodeArray = npt.NDArray[np.integer[Any]]
type Chain = tuple[array.array[int], list[SourcePart]]

TRAIL_HIGHWAYS = {'footway', 'path', 'track', 'bridleway', 'cycleway', 'steps'}
PEDESTRIAN_RESTRICTIONS = ('oneway:foot', 'foot:forward', 'foot:backward', 'foot:conditional', 'access:conditional')
PEDESTRIAN_RESTRICTION_PREFIXES = ('oneway:foot:', 'foot:forward:', 'foot:backward:')
UINT32_MAX = (1 << 32) - 1


@dataclass(slots=True)
class Section:
    way_id: WayId
    source_start: int
    source_end: int
    nodes: NodeArray
    tags: Tags
    pavement: bool
    overlapping: bool = False


def id_key(way_id: object) -> tuple[int, Any]:
    return (0, int(way_id)) if isinstance(way_id, (int, np.integer)) else (1, str(way_id))


def _section_key(section: Section) -> tuple[tuple[int, Any], int, int]:
    return (id_key(section.way_id), section.source_start, section.source_end)


def source_properties(parts: Sequence[SourcePart]) -> WayProperties:
    named = [part for part in parts if part['tags'].get('name')]
    representative = min(named or parts, key=lambda part: (id_key(part['way_id']), part['source_start']))
    return {
        'name': representative['tags'].get('name', ''),
        'highway': representative['tags']['highway'],
        'pavement': all(part['pavement'] for part in parts),
    }


def slice_source_parts(parts: Iterable[SourcePart], lo: int, hi: int) -> list[SourcePart]:
    if lo < 0 or hi < lo:
        raise ValueError('Invalid source slice')
    result: list[SourcePart] = []
    for part in parts:
        start, end = max(lo, part['start']), min(hi, part['end'])
        if start >= end:
            continue
        if part['reversed']:
            source_start = part['source_end'] - (end - part['start'])
            source_end = part['source_end'] - (start - part['start'])
        else:
            source_start = part['source_start'] + start - part['start']
            source_end = part['source_start'] + end - part['start']
        result.append(
            {**part, 'start': start - lo, 'end': end - lo, 'source_start': source_start, 'source_end': source_end}
        )
    return result


def source_sections(ways: Iterable[Way]) -> list[Section]:
    grouped: defaultdict[WayId, list[Section]] = defaultdict(list)
    for way in ways:
        nodes = np.asarray(way['nodes'])
        if nodes.ndim != 1 or nodes.dtype.kind not in 'iu':
            if len(nodes) == 0:
                continue
            raise ValueError('Nodes must be one-dimensional integer indices')
        if (nodes < 0).any() or (nodes > UINT32_MAX).any():
            raise ValueError('Node indices must fit uint32')
        nodes = nodes.astype(np.uint32, copy=False)
        if len(nodes) < 2:
            continue
        parts = way.get('source_parts')
        if parts is None:
            tags = {'highway': way['highway'], 'name': way.get('name', ''), **way.get('tags', {})}
            parts = [
                {
                    'way_id': way['id'],
                    'start': 0,
                    'end': len(nodes) - 1,
                    'source_start': 0,
                    'source_end': len(nodes) - 1,
                    'reversed': False,
                    'tags': tags,
                    'pavement': way.get('pavement', False),
                }
            ]
        for part in parts:
            try:
                start, end, source_start, source_end = (
                    operator.index(part[key]) for key in ('start', 'end', 'source_start', 'source_end')
                )
            except TypeError as exc:
                raise ValueError('Source ranges must be integers') from exc
            if not (
                0 <= start < end < len(nodes)
                and 0 <= source_start < source_end
                and end - start == source_end - source_start
            ):
                raise ValueError('Invalid source ranges')
            source_nodes = nodes[start : end + 1]
            if part['reversed']:
                source_nodes = source_nodes[::-1]
            grouped[part['way_id']].append(
                Section(
                    part['way_id'],
                    source_start,
                    source_end,
                    source_nodes,
                    part['tags'],
                    part.get('pavement', way.get('pavement', False)),
                )
            )
    result: list[Section] = []
    for way_id in sorted(grouped, key=id_key):
        covered: list[Section] = []
        for section in sorted(grouped[way_id], key=lambda item: (item.source_start, -item.source_end)):
            cursor = section.source_start
            additions: list[Section] = []
            for previous in covered:
                low = max(previous.source_start, section.source_start)
                high = min(previous.source_end, section.source_end)
                if low >= high:
                    continue
                previous_nodes = previous.nodes[low - previous.source_start : high - previous.source_start + 1]
                current_nodes = section.nodes[low - section.source_start : high - section.source_start + 1]
                if (
                    not np.array_equal(previous_nodes, current_nodes)
                    or previous.tags != section.tags
                    or previous.pavement != section.pavement
                ):
                    raise ValueError(f'conflicting source section for way {way_id}')
                if cursor < low:
                    additions.append(_source_slice(section, cursor, low))
                cursor = max(cursor, high)
            if cursor < section.source_end:
                additions.append(_source_slice(section, cursor, section.source_end))
            covered.extend(additions)
            covered.sort(key=lambda item: item.source_start)
        result.extend(covered)
    return result


def _source_slice(section: Section, start: int, end: int) -> Section:
    return Section(
        section.way_id,
        start,
        end,
        section.nodes[start - section.source_start : end - section.source_start + 1],
        section.tags,
        section.pavement,
        section.overlapping,
    )


def _edge_keys(nodes: NodeArray) -> npt.NDArray[np.uint64]:
    a, b = nodes[:-1], nodes[1:]
    distinct = a != b
    low = np.minimum(a[distinct], b[distinct]).astype(np.uint64)
    high = np.maximum(a[distinct], b[distinct]).astype(np.uint64)
    keys: npt.NDArray[np.uint64] = (low << np.uint64(32)) | high
    return keys


def _degree_data(sources: Sequence[Section]) -> tuple[set[int], UInt32Array, IntArray]:
    keys = np.concatenate([_edge_keys(section.nodes) for section in sources])
    if not len(keys):
        return set(), np.array([], dtype=np.uint32), np.array([], dtype=np.intp)
    codes = {way_id: index for index, way_id in enumerate(dict.fromkeys(section.way_id for section in sources))}
    owners = np.concatenate(
        [np.full(len(_edge_keys(section.nodes)), codes[section.way_id], dtype=np.uint32) for section in sources]
    )
    order = np.argsort(keys, kind='stable')
    keys, owners = keys[order], owners[order]
    starts = np.r_[0, np.flatnonzero(keys[1:] != keys[:-1]) + 1]
    unique_keys = keys[starts]
    overlap_groups = np.minimum.reduceat(owners, starts) != np.maximum.reduceat(owners, starts)
    overlapping_codes = set(np.unique(owners[np.repeat(overlap_groups, np.diff(np.r_[starts, len(keys)]))]))
    for section in sources:
        section.overlapping = codes[section.way_id] in overlapping_codes
    nodes, degree = np.unique(np.r_[unique_keys >> 32, unique_keys & UINT32_MAX], return_counts=True)
    return set(map(int, nodes[degree != 2])), nodes.astype(np.uint32), degree


def _split_sections(sources: Iterable[Section], junctions: set[int]) -> list[Section]:
    sections: list[Section] = []
    for source in sources:
        nodes: list[int] = source.nodes.tolist()
        repeated = {node for node, count in Counter(nodes).items() if count > 1}
        cuts = [
            0,
            *[
                index
                for index in range(1, len(nodes) - 1)
                if nodes[index] in junctions or nodes[index] in repeated or nodes[index - 1] == nodes[index + 1]
            ],
            len(nodes) - 1,
        ]
        for low, high in itertools.pairwise(cuts):
            section = _source_slice(source, source.source_start + low, source.source_start + high)
            sections.append(section)
    return sorted(sections, key=_section_key)


def _original_endpoint(section: Section, side: int) -> int:
    return section.source_start if side == 0 else section.source_end


def compatible_ends(first: Section, first_side: int, second: Section, second_side: int) -> bool:
    if (first.tags.get('highway') in TRAIL_HIGHWAYS) != (second.tags.get('highway') in TRAIL_HIGHWAYS):
        return False
    if first.way_id == second.way_id:
        return first_side != second_side and _original_endpoint(first, first_side) == _original_endpoint(
            second, second_side
        )
    if first.overlapping or second.overlapping:
        return False
    return not any(
        value and (key in PEDESTRIAN_RESTRICTIONS or key.startswith(PEDESTRIAN_RESTRICTION_PREFIXES))
        for section in (first, second)
        for key, value in section.tags.items()
    )


def _continuations(sections: Sequence[Section], degree_nodes: UInt32Array, degree_values: IntArray) -> dict[int, int]:
    adjacency: defaultdict[int, list[int]] = defaultdict(list)
    for index, section in enumerate(sections):
        adjacency[int(section.nodes[0])].append(2 * index)
        adjacency[int(section.nodes[-1])].append(2 * index + 1)
    endpoints = np.asarray(list(adjacency), dtype=np.uint32)
    positions = np.searchsorted(degree_nodes, endpoints)
    degree: dict[int, int] = {}
    for endpoint, position in zip(endpoints, positions, strict=True):
        degree[int(endpoint)] = (
            int(degree_values[position]) if position < len(degree_nodes) and degree_nodes[position] == endpoint else 0
        )
    proposed: dict[int, int] = {}
    for node, ports in adjacency.items():
        for port in ports:
            first, side = sections[port // 2], port % 2
            compatible = [
                other
                for other in ports
                if other != port and compatible_ends(first, side, sections[other // 2], other % 2)
            ]
            original = [other for other in compatible if sections[other // 2].way_id == first.way_id]
            if len(original) == 1:
                proposed[port] = original[0]
            elif not original and degree[node] == 2 and len(ports) == 2 and len(compatible) == 1:
                proposed[port] = compatible[0]
            elif not original and first.tags.get('name'):
                named = [other for other in compatible if sections[other // 2].tags.get('name') == first.tags['name']]
                if len(named) == 1:
                    proposed[port] = named[0]
    return {port: other for port, other in proposed.items() if proposed.get(other) == port}


def _start_port(seed: int, pairs: dict[int, int], used: set[int]) -> int:
    port = seed * 2
    visited: set[int] = set()
    while port in pairs:
        if pairs[port] // 2 in used:
            return port
        if port in visited:
            return seed * 2
        visited.add(port)
        port = pairs[port] ^ 1
    return port


def _assemble(sections: Sequence[Section], pairs: dict[int, int]) -> list[Chain]:
    used: set[int] = set()
    results: list[Chain] = []
    for seed in range(len(sections)):
        if seed in used:
            continue
        port = _start_port(seed, pairs, used)
        nodes = array.array('I')
        parts: list[SourcePart] = []
        seen_edges: set[int] = set()
        while port // 2 not in used:
            index, side = port // 2, port % 2
            section = sections[index]
            reversed_direction = side == 1
            segment = section.nodes[::-1] if reversed_direction else section.nodes
            values: list[int] = segment.tolist()
            edge_keys = [(min(a, b) << 32) | max(a, b) for a, b in itertools.pairwise(values) if a != b]
            section_edges = set(edge_keys)
            if len(section_edges) != len(edge_keys):
                raise ValueError('Source section repeats a physical edge')
            if seen_edges.intersection(section_edges):
                previous = pairs.pop(port)
                pairs.pop(previous)
                break
            seen_edges.update(section_edges)
            used.add(index)
            start = len(nodes) - 1 if nodes else 0
            if nodes:
                if nodes[-1] != values[0]:
                    raise ValueError('Noncontiguous source join')
                nodes.extend(values[1:])
            else:
                nodes.extend(values)
            parts.append(
                {
                    'way_id': section.way_id,
                    'start': start,
                    'end': len(nodes) - 1,
                    'source_start': section.source_start,
                    'source_end': section.source_end,
                    'reversed': reversed_direction,
                    'tags': section.tags,
                    'pavement': section.pavement,
                }
            )
            exit_port = 2 * index + (side ^ 1)
            if exit_port not in pairs:
                break
            port = pairs[exit_port]
        results.append((nodes, parts))
    return results


def chain_ways(ways: Iterable[Way]) -> list[Way]:
    sources = source_sections(ways)
    if not sources:
        return []
    junctions, degree_nodes, degree_values = _degree_data(sources)
    sections = _split_sections(sources, junctions)
    pairs = _continuations(sections, degree_nodes, degree_values)
    by_base: defaultdict[str, list[Way]] = defaultdict(list)
    for nodes, parts in _assemble(sections, pairs):
        base = min((part['way_id'] for part in parts), key=id_key)
        properties = source_properties(parts)
        by_base[str(base)].append(
            {
                'id': base,
                'nodes': nodes,
                'source_parts': parts,
                'name': properties['name'],
                'highway': properties['highway'],
                'pavement': properties['pavement'],
            }
        )
    ordered: list[Way] = []
    for group in sorted(by_base.values(), key=lambda items: id_key(items[0]['id'])):
        group.sort(
            key=lambda way: tuple(
                (id_key(part['way_id']), part['source_start'], part['source_end'], part['reversed'])
                for part in way['source_parts']
            )
        )
        for index, result in enumerate(group):
            if len(group) > 1:
                result['id'] = f'{result["id"]}_j{index}'
            ordered.append(result)
    if len({str(way['id']) for way in ordered}) != len(ordered):
        raise ValueError('Output identity conflict')
    return ordered
