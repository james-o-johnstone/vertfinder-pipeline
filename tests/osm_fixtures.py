import array
import tempfile
from contextlib import closing
from pathlib import Path
from xml.etree.ElementTree import Element, ElementTree, SubElement

import numpy as np
import osmium

from vertfinder_pipeline import process
from vertfinder_pipeline.disk_chaining import build_chains, iter_chains
from vertfinder_pipeline.disk_graph import GraphStore, extract_graph


def write_osm(path, nodes, ways, *, node_tags=None, relations=()):
    document = Element('osm', version='0.6', generator='unit-test')
    for node_id, (lat, lon) in nodes.items():
        element = SubElement(document, 'node', id=str(node_id), lat=str(lat), lon=str(lon), version='1')
        for key, value in (node_tags or {}).get(node_id, {}).items():
            SubElement(element, 'tag', k=key, v=value)
    for way in ways:
        element = SubElement(document, 'way', id=str(way['id']), version='1')
        for node_id in way['nodes']:
            SubElement(element, 'nd', ref=str(node_id))
        for key, value in way.get('tags', {}).items():
            SubElement(element, 'tag', k=key, v=value)
    for relation in relations:
        element = SubElement(document, 'relation', id=str(relation['id']), version='1')
        for member_type, ref, role in relation['members']:
            SubElement(element, 'member', type=member_type, ref=str(ref), role=role)
        for key, value in relation.get('tags', {}).items():
            SubElement(element, 'tag', k=key, v=value)
    ElementTree(document).write(path, encoding='utf-8', xml_declaration=True)
    return path


class Collector(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.nodes = {}
        self.ways = {}

    def node(self, node):
        self.nodes[node.id] = (node.location.lat, node.location.lon)

    def way(self, way):
        self.ways[way.id] = {'nodes': [node.ref for node in way.nodes], 'tags': dict(way.tags)}


def rectangle(west, south, east, north):
    return {
        'type': 'Polygon',
        'coordinates': [[[west, south], [east, south], [east, north], [west, north], [west, south]]],
    }


def extract_ways(path, bbox=None):
    """Eligible ways with nodes as indexes into the returned latitude and longitude arrays."""
    with tempfile.TemporaryDirectory() as directory:
        with GraphStore(Path(directory) / 'graph.sqlite', min_free_disk_gib=0) as store:
            extract_graph(path, store, bbox=bbox)
            ways = list(store.iter_source_ways())
            references = sorted({node for way in ways for node in way['nodes']})
            coordinates = store.coordinates(references)
    index = {node: position for position, node in enumerate(references)}
    for way in ways:
        way['nodes'] = array.array('I', (index[node] for node in way['nodes']))
    latitudes = np.array([coordinates[node][0] for node in references], dtype=np.float64)
    longitudes = np.array([coordinates[node][1] for node in references], dtype=np.float64)
    return ways, latitudes, longitudes


def chain_ways(ways, batch_size=4096):
    with (
        tempfile.TemporaryDirectory() as directory,
        GraphStore(Path(directory) / 'graph.sqlite', batch_size=batch_size, min_free_disk_gib=0) as store,
    ):
        build_chains(store, ways)
        return list(iter_chains(store))


def build_climbs_database(ways, latitudes, longitudes, elevations, path):
    with closing(process.open_climbs_db(Path(path))) as db:
        written = sum(process.write_climb_if_qualifying(db, way, latitudes, longitudes, elevations) for way in ways)
        db.commit()
    return {'hill_count': written}
