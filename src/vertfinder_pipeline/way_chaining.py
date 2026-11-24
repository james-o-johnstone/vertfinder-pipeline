"""Rules for joining OSM ways: source sections, canonical slices and which way ends may continue each other."""

import operator
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np
import numpy.typing as npt

from .models import SourcePart, Tags, Way, WayId, WayProperties

type NodeArray = npt.NDArray[np.integer[Any]]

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
