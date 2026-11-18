from bisect import bisect_left
import heapq
import math

from . import process


def should_reverse(nodes, latitudes, longitudes, elevations):
    first, last = nodes[0], nodes[-1]
    reverse = (float(elevations[last]), float(longitudes[last]), float(latitudes[last])) < (
        float(elevations[first]), float(longitudes[first]), float(latitudes[first]))
    if elevations[first] == elevations[last] and longitudes[first] == longitudes[last] and latitudes[first] == latitudes[last]:
        coordinates = [(float(longitudes[n]), float(latitudes[n])) for n in nodes]
        reverse = tuple(coordinates[::-1]) < tuple(coordinates)
    return reverse


def _cores(way, latitudes, longitudes, elevations, min_grad, min_segment_m):
    nodes = list(way['nodes'])
    reverse = should_reverse(nodes, latitudes, longitudes, elevations)
    ordered = nodes[::-1] if reverse else nodes
    segments = process._way_segments({**way, 'nodes': ordered}, latitudes, longitudes, elevations, None)
    ends, distances, absolute = [0], [0.0], [0.0]
    for end, gradient_distance, distance in segments:
        ends.append(end)
        distances.append(distances[-1] + distance)
        absolute.append(absolute[-1] + abs(gradient_distance))
    count = len(segments)
    if not count or round(distances[-1], 1) < process.CLIMB_MIN_DIST_M:
        return []
    if min_segment_m is not None:
        maximum = 0.0
        for a, b in zip(ordered, ordered[1:]):
            length = process.haversine(latitudes[a], longitudes[a], latitudes[b], longitudes[b])
            rise = abs(float(elevations[b]) - float(elevations[a]))
            if length:
                maximum = max(maximum, rise / length * 100)
            elif rise:
                maximum = math.inf
                break
        if math.isfinite(maximum) and round(maximum + 1e-7, 1) < process.CLIMB_MIN_GRAD - .005:
            return []
    scores = [round(float(elevations[ordered[end]]) - float(elevations[ordered[0]]) - distance * min_grad / 100, 9)
              for end, distance in zip(ends, distances)]
    floor = process.CLIMB_MIN_GRAD - .005
    potential = [gain - floor * distance for gain, distance in zip(absolute, distances)]

    def original_interval(a, b):
        return (len(nodes) - 1 - ends[b], len(nodes) - 1 - ends[a]) if reverse else (ends[a], ends[b])

    def best(lo, hi):
        if round(distances[hi] - distances[lo], 1) < process.CLIMB_MIN_DIST_M:
            return None
        ranks = sorted(range(lo + 1, hi + 1), key=lambda b: (-scores[b], b))
        suffix = potential[:hi + 1]
        for index in range(hi - 1, lo - 1, -1):
            suffix[index] = max(suffix[index], suffix[index + 1])
        heap = []

        def push(a, rank):
            minimum = bisect_left(distances, distances[a] + process.CLIMB_MIN_DIST_M - .0500001, a + 1, hi + 1)
            if minimum > hi or (min_segment_m is None and suffix[minimum] + 1e-7 < potential[a]):
                return
            while rank < len(ranks):
                b = ranks[rank]
                profit = round(scores[b] - scores[a], 9)
                if profit <= 0:
                    return
                if (b >= minimum and round(distances[b] - distances[a], 1) >= process.CLIMB_MIN_DIST_M
                        and (min_segment_m is not None or potential[b] + 1e-7 >= potential[a])):
                    heapq.heappush(heap, (-profit, a, b, rank))
                    return
                rank += 1

        for a in range(lo, hi):
            push(a, 0)
        while heap:
            negative, a, b, rank = heapq.heappop(heap)
            start, end = original_interval(a, b)
            child = process._sub_way(way, way['id'], start, end)
            features = process._way_features(child, latitudes, longitudes, elevations, min_segment_m)
            if features:
                process._annotate_way_stats(features)
                properties = features[0]['properties']
                if process.meets_climb_minimum(properties['wayDist'], properties['wayAvgGrad']):
                    return -negative, a, b
            push(a, rank + 1)
        return None

    selected, pending = [], [(0, count)]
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


def trim_ways(ways, latitudes, longitudes, elevations, min_grad, min_segment_m=None, *, quiet=False):
    result, trimmed = [], 0
    for way in ways:
        if process.all_steps(way) or any(math.isnan(float(elevations[n])) for n in way['nodes']):
            result.append(way)
            continue
        cores = _cores(way, latitudes, longitudes, elevations, min_grad, min_segment_m)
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
                result.append({**process._sub_way(way, f'{way["id"]}_t{gaps}', pos, start), 'climb': False})
                gaps += 1
            if core is best:
                identifier = way['id']
            else:
                extra += 1
                identifier = f'{way["id"]}_c{extra}'
            result.append(process._sub_way(way, identifier, start, end))
            pos = end
        if pos < last:
            result.append({**process._sub_way(way, f'{way["id"]}_t{gaps}', pos, last), 'climb': False})
        trimmed += 1
    if not quiet:
        print(f'    {trimmed:,} ways trimmed to native-node cores → {len(result):,} ways total')
    return result
