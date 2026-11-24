"""Select the steep core of each climb candidate and trim its flat approaches."""

import heapq
import math
from bisect import bisect_left
from collections.abc import Iterable, Sequence

from . import process
from .models import Floats, Way


def should_reverse(nodes: Sequence[int], latitudes: Floats, longitudes: Floats, elevations: Floats) -> bool:
    first, last = nodes[0], nodes[-1]
    reverse = (float(elevations[last]), float(longitudes[last]), float(latitudes[last])) < (
        float(elevations[first]),
        float(longitudes[first]),
        float(latitudes[first]),
    )
    if (
        elevations[first] == elevations[last]
        and longitudes[first] == longitudes[last]
        and latitudes[first] == latitudes[last]
    ):
        coordinates = [(float(longitudes[n]), float(latitudes[n])) for n in nodes]
        reverse = tuple(coordinates[::-1]) < tuple(coordinates)
    return reverse


def _cores(
    way: Way, latitudes: Floats, longitudes: Floats, elevations: Floats, min_grad: float
) -> list[tuple[float, int, int]]:
    nodes = list(way['nodes'])
    reverse = should_reverse(nodes, latitudes, longitudes, elevations)
    ordered = nodes[::-1] if reverse else nodes
    segments = process.way_segments({**way, 'nodes': ordered}, latitudes, longitudes, elevations)
    ends, distances, absolute = [0], [0.0], [0.0]
    for end, gradient_distance, distance in segments:
        ends.append(end)
        distances.append(distances[-1] + distance)
        absolute.append(absolute[-1] + abs(gradient_distance))
    count = len(segments)
    if not count or round(distances[-1], 1) < process.CLIMB_MIN_DIST_M:
        return []
    scores = [
        round(float(elevations[ordered[end]]) - float(elevations[ordered[0]]) - distance * min_grad / 100, 9)
        for end, distance in zip(ends, distances, strict=True)
    ]
    floor = process.CLIMB_MIN_GRAD - 0.005
    potential = [gain - floor * distance for gain, distance in zip(absolute, distances, strict=True)]

    def original_interval(a: int, b: int) -> tuple[int, int]:
        return (len(nodes) - 1 - ends[b], len(nodes) - 1 - ends[a]) if reverse else (ends[a], ends[b])

    def best(lo: int, hi: int) -> tuple[float, int, int] | None:
        if round(distances[hi] - distances[lo], 1) < process.CLIMB_MIN_DIST_M:
            return None
        ranks = sorted(range(lo + 1, hi + 1), key=lambda b: (-scores[b], b))
        suffix = potential[: hi + 1]
        for index in range(hi - 1, lo - 1, -1):
            suffix[index] = max(suffix[index], suffix[index + 1])
        heap: list[tuple[float, int, int, int]] = []

        def push(a: int, rank: int) -> None:
            minimum = bisect_left(distances, distances[a] + process.CLIMB_MIN_DIST_M - 0.0500001, a + 1, hi + 1)
            if minimum > hi or suffix[minimum] + 1e-7 < potential[a]:
                return
            while rank < len(ranks):
                b = ranks[rank]
                profit = round(scores[b] - scores[a], 9)
                if profit <= 0:
                    return
                if (
                    b >= minimum
                    and round(distances[b] - distances[a], 1) >= process.CLIMB_MIN_DIST_M
                    and potential[b] + 1e-7 >= potential[a]
                ):
                    heapq.heappush(heap, (-profit, a, b, rank))
                    return
                rank += 1

        for a in range(lo, hi):
            push(a, 0)
        while heap:
            negative, a, b, rank = heapq.heappop(heap)
            start, end = original_interval(a, b)
            child = process.sub_way(way, way['id'], start, end)
            features = process.way_features(child, latitudes, longitudes, elevations)
            if features:
                process.annotate_way_stats(features)
                properties = features[0]['properties']
                if process.meets_climb_minimum(properties['wayDist'], properties['wayAvgGrad']):
                    return -negative, a, b
            push(a, rank + 1)
        return None

    selected: list[tuple[float, int, int]] = []
    pending = [(0, count)]
    while pending:
        lo, hi = pending.pop()
        candidate = best(lo, hi)
        if candidate is None:
            continue
        score, a, b = candidate
        start, end = original_interval(a, b)
        selected.append((score, start, end))
        pending.extend([(lo, a), (b, hi)])
    return selected


def trim_ways(
    ways: Iterable[Way],
    latitudes: Floats,
    longitudes: Floats,
    elevations: Floats,
    min_grad: float,
    *,
    quiet: bool = False,
) -> list[Way]:
    result: list[Way] = []
    trimmed = 0
    for way in ways:
        if process.all_steps(way) or any(math.isnan(float(elevations[n])) for n in way['nodes']):
            result.append(way)
            continue
        cores = _cores(way, latitudes, longitudes, elevations, min_grad)
        last = len(way['nodes']) - 1
        if not cores:
            result.append({**way, 'climb': False})
            continue
        if len(cores) == 1 and cores[0][1:] == (0, last):
            result.append(way)
            continue
        best = cores[0]
        pos = extra = gaps = 0
        for core in sorted(cores, key=lambda c: c[1]):
            _, start, end = core
            if start > pos:
                result.append({**process.sub_way(way, f'{way["id"]}_t{gaps}', pos, start), 'climb': False})
                gaps += 1
            if core is best:
                identifier = way['id']
            else:
                extra += 1
                identifier = f'{way["id"]}_c{extra}'
            result.append(process.sub_way(way, identifier, start, end))
            pos = end
        if pos < last:
            result.append({**process.sub_way(way, f'{way["id"]}_t{gaps}', pos, last), 'climb': False})
        trimmed += 1
    if not quiet:
        print(f'    {trimmed:,} ways trimmed to native-node cores → {len(result):,} ways total')
    return result
