import random
from unittest.mock import patch

from tests import test_way_chaining as reference
from tests.osm_fixtures import chain_ways


class SmallBatchChainCases(reference.ChainWaysTest):
    """Every chaining case again, committing after every row."""

    def setUp(self):
        super().setUp()
        replacement = patch.object(reference, 'chain_ways', lambda ways: chain_ways(ways, batch_size=1))
        replacement.start()
        self.addCleanup(replacement.stop)

    def test_order_and_batch_size_do_not_change_outputs(self):
        ways = [
            reference._way(1, [2, 3]),
            reference._way(2, [2, 1]),
            reference._way(3, [4, 3]),
            reference._way(10, [3, 5]),
        ]
        expected = chain_ways(ways)
        for batch_size in (1, 4096):
            random.Random(batch_size).shuffle(ways)
            self.assertEqual(chain_ways(ways, batch_size=batch_size), expected)

    def test_high_degree_junction_keeps_mutual_proposals(self):
        ways = [reference._way(i, [i + 10, 1], name='Oak' if i < 4 else 'Birch') for i in range(1, 30)]
        self.assertEqual(reference.chain_ways(ways), chain_ways(ways))

    def test_generated_networks_do_not_depend_on_order_or_batch_size(self):
        randomizer = random.Random(130)
        for _ in range(20):
            ways = [
                reference._way(
                    i,
                    [randomizer.randrange(12) for _ in range(randomizer.randrange(2, 7))],
                    name=randomizer.choice(['', 'Oak', 'Birch']),
                    highway=randomizer.choice(['path', 'steps', 'residential']),
                )
                for i in range(1, 25)
            ]
            try:
                expected = chain_ways(ways)
            except ValueError:
                with self.assertRaises(ValueError):
                    reference.chain_ways(list(reversed(ways)))
                continue
            self.assertEqual(reference.chain_ways(list(reversed(ways))), expected)
