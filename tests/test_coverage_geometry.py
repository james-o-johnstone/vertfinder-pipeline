import unittest

from vertfinder_pipeline.coverage_geometry import Geometry, parse_poly


def rectangle(west, south, east, north):
    return {
        'type': 'Polygon',
        'coordinates': [[[west, south], [east, south], [east, north], [west, north], [west, south]]],
    }


def point(x, y):
    return {'type': 'Point', 'coordinates': [x, y]}


class CoverageGeometryTest(unittest.TestCase):
    def test_intersection_removes_unsupported_area_without_expansion(self):
        source = Geometry(rectangle(1, -1, 4, 2))
        result = Geometry(rectangle(0, 0, 3, 3)).intersection(source)
        self.assertTrue(result.intersects(Geometry(point(2, 1))))
        self.assertFalse(result.intersects(Geometry(point(0.5, 1))))
        self.assertTrue(result.difference(source).is_empty())
        self.assertEqual(result.json()['type'], 'Polygon')

    def test_holes_multiparts_and_boundary_contact(self):
        shape = rectangle(0, 0, 4, 4)
        shape['coordinates'].append(rectangle(1, 1, 3, 3)['coordinates'][0])
        result = Geometry(shape).union(Geometry(rectangle(6, 0, 8, 2)))
        self.assertEqual(result.json()['type'], 'MultiPolygon')
        for coordinate, expected in [((2, 2), False), ((0, 1), True), ((7, 1), True), ((5, 1), False)]:
            self.assertEqual(result.intersects(Geometry(point(*coordinate))), expected)

    def test_buffer_preserves_product_and_adds_context(self):
        core = Geometry(rectangle(0, 0, 1, 1))
        context = core.buffer(0.05)
        self.assertTrue(context.intersects(Geometry(point(-0.04, 0.5))))
        self.assertFalse(context.intersects(Geometry(point(-0.1, 0.5))))
        self.assertTrue(core.difference(context).is_empty())

    def test_invalid_and_nonfinite_rings_are_rejected(self):
        for shape in [
            {'type': 'Polygon', 'coordinates': [[[0, 0], [1, 0], [1, 1], [0, 1]]]},
            rectangle(0, 0, float('nan'), 1),
        ]:
            with self.assertRaises(ValueError):
                Geometry(shape)

    def test_poly_parser_retains_holes_and_multiple_outer_rings(self):
        text = (
            'test\n1\n0 0\n4 0\n4 4\n0 4\n0 0\nEND\n'
            '!hole\n1 1\n3 1\n3 3\n1 3\n1 1\nEND\n'
            '2\n6 0\n8 0\n8 2\n6 2\n6 0\nEND\nEND\n'
        )
        result = Geometry(parse_poly(text))
        for coordinate, expected in [((2, 2), False), ((0.5, 0.5), True), ((7, 1), True)]:
            self.assertEqual(result.intersects(Geometry(point(*coordinate))), expected)
        with self.assertRaises(ValueError):
            parse_poly('test\n1\n0 0\n1 0\n1 1\n')

    def test_poly_section_order_preserves_positive_island_inside_hole(self):
        text = (
            'test\nouter\n0 0\n10 0\n10 10\n0 10\n0 0\nEND\n'
            '!hole\n2 2\n8 2\n8 8\n2 8\n2 2\nEND\n'
            'island\n4 4\n6 4\n6 6\n4 6\n4 4\nEND\nEND\n'
        )
        result = Geometry(parse_poly(text))
        for coordinate, expected in [((1, 1), True), ((3, 3), False), ((5, 5), True)]:
            self.assertEqual(result.intersects(Geometry(point(*coordinate))), expected)
