from xml.etree.ElementTree import Element, SubElement, ElementTree

import osmium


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
