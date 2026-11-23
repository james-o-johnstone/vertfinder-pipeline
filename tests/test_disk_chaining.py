import random
import tempfile
from unittest.mock import patch

from tests import test_way_chaining as reference
from vertfinder_pipeline.way_chaining import chain_ways


class DiskChainCases(reference.ChainWaysTest):
    def setUp(self):
        super().setUp()

        def checked(ways):
            from vertfinder_pipeline.disk_chaining import chain_ways_on_disk

            with tempfile.TemporaryDirectory() as directory:
                try:
                    expected = chain_ways(ways)
                except ValueError:
                    with self.assertRaises(ValueError):
                        chain_ways_on_disk(ways, directory, batch_size=1)
                    raise
                actual = chain_ways_on_disk(ways, directory, batch_size=1)
            self.assertEqual(actual, expected)
            return actual

        replacement = patch.object(reference, 'chain_ways', checked)
        replacement.start()
        self.addCleanup(replacement.stop)

    def test_order_and_batch_size_do_not_change_outputs(self):
        from vertfinder_pipeline.disk_chaining import chain_ways_on_disk

        ways = [
            reference._way(1, [2, 3]),
            reference._way(2, [2, 1]),
            reference._way(3, [4, 3]),
            reference._way(10, [3, 5]),
        ]
        expected = chain_ways(ways)
        for batch_size in (1, 4096):
            random.Random(batch_size).shuffle(ways)
            with tempfile.TemporaryDirectory() as directory:
                self.assertEqual(chain_ways_on_disk(ways, directory, batch_size=batch_size), expected)

    def test_high_degree_junction_keeps_mutual_proposals(self):
        ways = [reference._way(i, [i + 10, 1], name='Oak' if i < 4 else 'Birch') for i in range(1, 30)]
        self.assertEqual(reference.chain_ways(ways), chain_ways(ways))

    def test_generated_networks_match_reference(self):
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
            self.assertEqual(reference.chain_ways(ways), chain_ways(ways))
