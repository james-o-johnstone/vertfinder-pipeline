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
        with Geometry(rectangle(0, 0, 3, 3)) as product, Geometry(rectangle(1, -1, 4, 2)) as source:
            with product.intersection(source) as result:
                with Geometry(point(2, 1)) as inside, Geometry(point(0.5, 1)) as outside:
                    self.assertTrue(result.intersects(inside))
                    self.assertFalse(result.intersects(outside))
                with result.difference(source) as unsupported:
                    self.assertTrue(unsupported.is_empty())
                self.assertEqual(result.json()['type'], 'Polygon')

    def test_holes_multiparts_and_boundary_contact(self):
        shape = rectangle(0, 0, 4, 4)
        shape['coordinates'].append(rectangle(1, 1, 3, 3)['coordinates'][0])
        with Geometry(shape) as first, Geometry(rectangle(6, 0, 8, 2)) as second, first.union(second) as result:
            self.assertEqual(result.json()['type'], 'MultiPolygon')
            for coordinate, expected in [((2, 2), False), ((0, 1), True), ((7, 1), True), ((5, 1), False)]:
                with Geometry(point(*coordinate)) as probe:
                    self.assertEqual(result.intersects(probe), expected)

    def test_buffer_preserves_product_and_adds_context(self):
        with Geometry(rectangle(0, 0, 1, 1)) as core, core.buffer(0.05) as context:
            with Geometry(point(-0.04, 0.5)) as nearby, Geometry(point(-0.1, 0.5)) as distant:
                self.assertTrue(context.intersects(nearby))
                self.assertFalse(context.intersects(distant))
            with core.difference(context) as missing:
                self.assertTrue(missing.is_empty())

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
        with Geometry(parse_poly(text)) as result:
            for coordinate, expected in [((2, 2), False), ((0.5, 0.5), True), ((7, 1), True)]:
                with Geometry(point(*coordinate)) as probe:
                    self.assertEqual(result.intersects(probe), expected)
        with self.assertRaises(ValueError):
            parse_poly('test\n1\n0 0\n1 0\n1 1\n')

    def test_poly_section_order_preserves_positive_island_inside_hole(self):
        text = (
            'test\nouter\n0 0\n10 0\n10 10\n0 10\n0 0\nEND\n'
            '!hole\n2 2\n8 2\n8 8\n2 8\n2 2\nEND\n'
            'island\n4 4\n6 4\n6 6\n4 6\n4 4\nEND\nEND\n'
        )
        with Geometry(parse_poly(text)) as result:
            for coordinate, expected in [((1, 1), True), ((3, 3), False), ((5, 5), True)]:
                with Geometry(point(*coordinate)) as probe:
                    self.assertEqual(result.intersects(probe), expected)
