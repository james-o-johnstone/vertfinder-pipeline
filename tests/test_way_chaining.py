import array
import copy
import itertools
import unittest

from vertfinder_pipeline.way_chaining import chain_ways as chain_ways
from vertfinder_pipeline.way_chaining import slice_source_parts


def _way(way_id, nodes, name='', highway='path', pavement=False, tags=None):
    source_tags = {'highway': highway, **({'name': name} if name else {}), **(tags or {})}
    return {
        'id': way_id,
        'nodes': array.array('I', nodes),
        'name': name,
        'highway': highway,
        'pavement': pavement,
        'source_parts': [
            {
                'way_id': way_id,
                'start': 0,
                'end': len(nodes) - 1,
                'source_start': 0,
                'source_end': len(nodes) - 1,
                'reversed': False,
                'tags': source_tags,
                'pavement': pavement,
            }
        ],
    }


class ChainWaysTest(unittest.TestCase):
    def nodes(self, ways):
        return sorted(tuple(way['nodes']) for way in ways)

    def test_joins_clear_continuation_across_names(self):
        result = chain_ways([_way(101, [1, 2], name='Oak'), _way(102, [2, 3], name='Maple'), _way(103, [3, 4])])
        self.assertEqual(len(result), 1)
        self.assertEqual(list(result[0]['nodes']), [1, 2, 3, 4])
        self.assertEqual([part['way_id'] for part in result[0]['source_parts']], [101, 102, 103])

    def test_different_node_identity_never_joins(self):
        self.assertEqual(self.nodes(chain_ways([_way(1, [1, 2]), _way(2, [3, 4])])), [(1, 2), (3, 4)])

    def test_trail_types_join_but_road_boundary_stops(self):
        self.assertEqual(self.nodes(chain_ways([_way(1, [1, 2]), _way(2, [2, 3], highway='cycleway')])), [(1, 2, 3)])
        self.assertEqual(
            self.nodes(chain_ways([_way(1, [1, 2]), _way(2, [2, 3], highway='residential')])), [(1, 2), (2, 3)]
        )

    def test_steps_connect_paths_without_joining_roads(self):
        ways = [_way(1, [1, 2]), _way(2, [2, 3], highway='steps'), _way(3, [3, 4], highway='footway')]
        self.assertEqual(self.nodes(chain_ways(ways)), [(1, 2, 3, 4)])
        self.assertEqual(
            self.nodes(chain_ways([_way(1, [1, 2], highway='steps'), _way(2, [2, 3], highway='residential')])),
            [(1, 2), (2, 3)],
        )

    def test_pavements_do_not_join_trails(self):
        self.assertEqual(
            self.nodes(chain_ways([_way(1, [1, 2], highway='footway'), _way(2, [2, 3], highway='sidewalk')])),
            [(1, 2), (2, 3)],
        )

    def test_surface_and_allowed_difficulty_changes_do_not_split(self):
        ways = [
            _way(1, [1, 2], tags={'surface': 'gravel', 'sac_scale': 'hiking'}),
            _way(2, [2, 3], tags={'surface': 'dirt', 'sac_scale': 'mountain_hiking'}),
        ]
        self.assertEqual(self.nodes(chain_ways(ways)), [(1, 2, 3)])

    def test_unnamed_fork_stays_separate(self):
        result = chain_ways([_way(1, [1, 2]), _way(2, [2, 3]), _way(3, [2, 4])])
        self.assertEqual(self.nodes(result), [(1, 2), (2, 3), (2, 4)])

    def test_unique_name_pair_joins_at_fork(self):
        result = chain_ways([_way(1, [1, 2], name='Oak'), _way(2, [2, 3], name='Oak'), _way(3, [2, 4], name='Birch')])
        self.assertEqual(self.nodes(result), [(1, 2, 3), (2, 4)])

    def test_same_name_fork_with_multiple_matches_stops(self):
        result = chain_ways([_way(1, [1, 2], name='Oak'), _way(2, [2, 3], name='Oak'), _way(3, [2, 4], name='Oak')])
        self.assertEqual(self.nodes(result), [(1, 2), (2, 3), (2, 4)])

    def test_interior_junction_preserves_original_continuation(self):
        result = chain_ways([_way(1, [1, 2, 3]), _way(2, [2, 4])])
        self.assertEqual(self.nodes(result), [(1, 2, 3), (2, 4)])
        main = next(way for way in result if way['id'] == 1)
        self.assertEqual(
            [(part['source_start'], part['source_end']) for part in main['source_parts']], [(0, 1), (1, 2)]
        )

    def test_original_continuity_requires_mutual_selection(self):
        first = _way(1, [1, 2], name='Oak')
        second = _way(1, [2, 3], name='Birch')
        second['source_parts'][0].update(source_start=1, source_end=2)
        third = _way(3, [4, 2], name='Oak')
        result = chain_ways([first, second, third])
        self.assertEqual(self.nodes(result), [(1, 2, 3), (4, 2)])

    def test_repeated_node_visits_keep_original_occurrence_order(self):
        result = chain_ways([_way(1, [1, 2, 3, 2, 4], name='Oak'), _way(2, [2, 5], name='Oak')])
        self.assertEqual(self.nodes(result), [(1, 2, 3), (2, 5), (3, 2, 4)])
        self.assertEqual(sum(part['end'] - part['start'] for way in result for part in way['source_parts']), 5)

    def test_immediate_backtracking_splits_even_when_turn_node_has_external_neighbor(self):
        result = chain_ways([_way(1, [1, 2, 1, 3], name='Oak'), _way(2, [2, 4], name='Birch')])
        for way in result:
            edges = [(min(a, b), max(a, b)) for a, b in itertools.pairwise(way['nodes']) if a != b]
            self.assertEqual(len(edges), len(set(edges)))
        self.assertEqual(sum(part['end'] - part['start'] for way in result for part in way['source_parts']), 4)

    def test_backtracking_cycle_split_can_resume_from_reversed_closing_source(self):
        result = chain_ways(
            [_way(1, [0, 1], name='Oak'), _way(5, [1, 2, 3, 2, 4], name='Oak'), _way(3, [0, 4], name='Oak')]
        )
        self.assertEqual(self.nodes(result), [(0, 1, 2, 3), (0, 4, 2, 3)])
        self.assertEqual(sum(part['end'] - part['start'] for way in result for part in way['source_parts']), 6)

    def test_reversal_preserves_original_tags_and_offsets(self):
        first = _way(1, [1, 2])
        second = _way(2, [3, 2], tags={'incline': 'up', 'oneway': 'yes'})
        original = copy.deepcopy(second)
        (result,) = chain_ways([first, second])
        self.assertEqual(list(result['nodes']), [1, 2, 3])
        part = result['source_parts'][1]
        self.assertEqual(
            (part['start'], part['end'], part['source_start'], part['source_end'], part['reversed']), (1, 2, 0, 1, True)
        )
        self.assertEqual(part['tags']['incline'], 'up')
        self.assertEqual(second, original)

    def test_prepend_and_both_ends_follow_anchor_original_direction(self):
        (result,) = chain_ways([_way(1, [2, 3]), _way(2, [2, 1]), _way(3, [4, 3])])
        self.assertEqual(list(result['nodes']), [1, 2, 3, 4])
        self.assertEqual([part['way_id'] for part in result['source_parts']], [2, 1, 3])
        self.assertEqual([part['reversed'] for part in result['source_parts']], [True, False, True])

    def test_bridge_portion_does_not_label_approaches(self):
        (result,) = chain_ways([_way(1, [1, 2]), _way(2, [2, 3], tags={'bridge': 'yes'}), _way(3, [3, 4])])
        self.assertEqual(
            [(part['start'], part['end']) for part in result['source_parts'] if part['tags'].get('bridge') == 'yes'],
            [(1, 2)],
        )

    def test_pavement_requires_every_contributing_portion(self):
        (result,) = chain_ways([_way(1, [1, 2], pavement=True), _way(2, [2, 3], pavement=False)])
        self.assertFalse(result['pavement'])
        (result,) = chain_ways([_way(1, [1, 2], pavement=True), _way(2, [2, 3], pavement=True)])
        self.assertTrue(result['pavement'])

    def test_closed_source_loop_is_used_once(self):
        (result,) = chain_ways([_way(1, [1, 2, 3, 1])])
        self.assertEqual(list(result['nodes']), [1, 2, 3, 1])
        self.assertEqual(sum(part['end'] - part['start'] for part in result['source_parts']), 3)

    def test_multi_way_cycle_terminates_after_each_section_once(self):
        (result,) = chain_ways([_way(1, [1, 2]), _way(2, [2, 3]), _way(3, [3, 1])])
        self.assertEqual(list(result['nodes']), [1, 2, 3, 1])
        self.assertEqual([part['way_id'] for part in result['source_parts']], [1, 2, 3])

    def test_identical_node_pair_stays_aligned(self):
        (result,) = chain_ways([_way(1, [1, 1, 2]), _way(2, [2, 3])])
        self.assertEqual(list(result['nodes']), [1, 1, 2, 3])
        self.assertEqual(sum(part['end'] - part['start'] for part in result['source_parts']), 3)

    def test_filtered_gap_is_never_a_graph_edge(self):
        way = _way(1, [1, 3, 4])
        way['source_parts'][0].update(start=1, end=2, source_start=2, source_end=3)
        (result,) = chain_ways([way])
        self.assertEqual(list(result['nodes']), [3, 4])
        self.assertEqual(result['source_parts'][0]['source_start'], 2)

    def test_same_source_nonadjacent_ordinals_do_not_bridge_gap(self):
        first = _way(1, [1, 2])
        second = _way(1, [2, 3])
        second['source_parts'][0].update(source_start=3, source_end=4)
        self.assertEqual(self.nodes(chain_ways([first, second])), [(1, 2), (2, 3)])

    def test_exact_duplicate_is_used_once(self):
        first = _way(1, [1, 2, 3])
        (result,) = chain_ways([first, copy.deepcopy(first)])
        self.assertEqual(list(result['nodes']), [1, 2, 3])

    def test_conflicting_source_copy_is_rejected(self):
        for conflicting in (_way(1, [1, 4, 3]), _way(1, [1, 2, 3], tags={'surface': 'dirt'})):
            with self.subTest(conflicting=conflicting), self.assertRaisesRegex(ValueError, 'conflict'):
                chain_ways([_way(1, [1, 2, 3]), conflicting])

    def test_partial_duplicate_source_intervals_are_deduplicated(self):
        first = _way(1, [1, 2, 3])
        second = _way(1, [2, 3, 4])
        second['source_parts'][0].update(source_start=1, source_end=3)
        (result,) = chain_ways([first, second])
        self.assertEqual(list(result['nodes']), [1, 2, 3, 4])

    def test_distinct_source_overlap_does_not_form_backtracking_chain(self):
        result = chain_ways([_way(1, [1, 2], name='Oak'), _way(2, [2, 1], name='Oak')])
        self.assertEqual(self.nodes(result), [(1, 2), (2, 1)])

    def test_overlap_cannot_rejoin_indirectly_through_clean_approaches(self):
        result = chain_ways(
            [
                _way(1, [1, 2, 3, 4], name='Oak'),
                _way(2, [3, 2, 5], name='Oak'),
                _way(3, [4, 5], name='Oak'),
                _way(4, [3, 6], name='Birch'),
            ]
        )
        self.assertEqual(self.nodes(result), [(1, 2, 3, 4), (3, 2, 5), (3, 6), (4, 5)])

    def test_pedestrian_restrictions_stop_cross_source_join(self):
        for tags in (
            {'oneway:foot': 'yes'},
            {'foot:forward': 'no'},
            {'foot:backward': 'no'},
            {'foot:conditional': 'yes @ daylight'},
            {'access:conditional': 'no @ night'},
            {'oneway:foot:conditional': 'yes @ (Mo-Fr)'},
            {'foot:forward:conditional': 'no @ (Mo-Fr)'},
            {'foot:backward:conditional': 'no @ (Mo-Fr)'},
        ):
            with self.subTest(tags=tags):
                self.assertEqual(
                    self.nodes(chain_ways([_way(1, [1, 2], tags=tags), _way(2, [2, 3])])), [(1, 2), (2, 3)]
                )

    def test_conditional_pedestrian_direction_does_not_reverse_second_source(self):
        for key in ('oneway:foot:conditional', 'foot:backward:conditional'):
            with self.subTest(key=key):
                self.assertEqual(
                    self.nodes(chain_ways([_way(1, [0, 1]), _way(2, [2, 1], tags={key: 'yes @ (Mo-Fr)'})])),
                    [(0, 1), (2, 1)],
                )

    def test_motor_only_conditional_restrictions_do_not_stop_pedestrian_join(self):
        for tags in ({'oneway:bicycle:conditional': 'yes @ (Mo-Fr)'}, {'motor_vehicle:conditional': 'no @ night'}):
            with self.subTest(tags=tags):
                self.assertEqual(self.nodes(chain_ways([_way(1, [1, 2], tags=tags), _way(2, [2, 3])])), [(1, 2, 3)])

    def test_conditional_restriction_keeps_original_way_continuity(self):
        self.assertEqual(
            self.nodes(
                chain_ways([_way(1, [1, 2, 3], tags={'oneway:foot:conditional': 'yes @ (Mo-Fr)'}), _way(2, [2, 4])])
            ),
            [(1, 2, 3), (2, 4)],
        )

    def test_motor_vehicle_oneway_does_not_stop_pedestrian_join(self):
        self.assertEqual(
            self.nodes(chain_ways([_way(1, [1, 2], tags={'oneway': 'yes'}), _way(2, [2, 3])])), [(1, 2, 3)]
        )

    def test_restricted_original_way_continuity_remains(self):
        result = chain_ways([_way(1, [1, 2, 3], tags={'oneway:foot': 'yes'}), _way(2, [2, 4])])
        self.assertEqual(self.nodes(result), [(1, 2, 3), (2, 4)])

    def test_input_order_does_not_change_geometry_identity_or_trace(self):
        ways = [_way(1, [2, 3]), _way(2, [2, 1]), _way(3, [4, 3]), _way(4, [3, 5])]
        expected = chain_ways(ways)
        for permutation in itertools.permutations(ways):
            self.assertEqual(chain_ways(list(permutation)), expected)

    def test_fragmented_base_id_gets_unique_deterministic_join_ids(self):
        first = _way(1, [1, 2])
        second = _way(1, [3, 4])
        second['source_parts'][0].update(source_start=3, source_end=4)
        result = chain_ways([second, first])
        self.assertEqual([way['id'] for way in result], ['1_j0', '1_j1'])

    def test_legacy_way_dictionaries_remain_processable(self):
        first = _way(1, [1, 2], name='Oak')
        second = _way(2, [2, 3], name='Birch')
        del first['source_parts'], second['source_parts']
        self.assertEqual(self.nodes(chain_ways([first, second])), [(1, 2, 3)])

    def test_empty_input_and_ways_without_source_edges(self):
        self.assertEqual(chain_ways([]), [])
        way = _way(1, [1, 3])
        way['source_parts'] = []
        self.assertEqual(chain_ways([way]), [])


class SliceSourcePartsTest(unittest.TestCase):
    def test_forward_slice_at_source_junction(self):
        first = _way(1, [1, 2, 3])['source_parts'][0]
        second = _way(2, [3, 4, 5])['source_parts'][0]
        second.update(start=2, end=4)
        sliced = slice_source_parts([first, second], 1, 3)
        self.assertEqual(
            [(part['start'], part['end'], part['source_start'], part['source_end']) for part in sliced],
            [(0, 1, 1, 2), (1, 2, 0, 1)],
        )
        self.assertEqual(first['start'], 0)

    def test_reversed_slice_keeps_original_ordinal_direction(self):
        part = _way(7, [1, 2, 3, 4, 5], tags={'incline': 'up'})['source_parts'][0]
        part.update(start=2, end=6, source_start=10, source_end=14, reversed=True)
        sliced = slice_source_parts([part], 3, 5)
        self.assertEqual(
            [
                (item['start'], item['end'], item['source_start'], item['source_end'], item['reversed'])
                for item in sliced
            ],
            [(0, 2, 11, 13, True)],
        )
        self.assertEqual(sliced[0]['tags']['incline'], 'up')

    def test_empty_intersections_and_shared_boundary_node(self):
        first = _way(1, [1, 2, 3])['source_parts'][0]
        second = _way(2, [3, 4, 5])['source_parts'][0]
        second.update(start=2, end=4)
        self.assertEqual([part['way_id'] for part in slice_source_parts([first, second], 0, 2)], [1])
        self.assertEqual([part['way_id'] for part in slice_source_parts([first, second], 2, 4)], [2])
        self.assertEqual(slice_source_parts([first, second], 2, 2), [])
