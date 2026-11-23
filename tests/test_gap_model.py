import json
import unittest
from pathlib import Path

from vertfinder_pipeline import gap_model

VECTORS = json.loads(
    (Path(__file__).resolve().parents[1] / 'src' / 'vertfinder_pipeline' / 'gap_model.json').read_text()
)['vectors']


class GapModelTest(unittest.TestCase):
    def test_factors_match_shared_vectors(self):
        for grade, factor in VECTORS['factors']:
            with self.subTest(grade=grade):
                self.assertAlmostEqual(gap_model.gap_factor(grade), factor, places=6)

    def test_distances_match_shared_vectors(self):
        for case in VECTORS['distances']:
            with self.subTest(segments=case['segments']):
                self.assertAlmostEqual(
                    gap_model.gap_dist([tuple(s) for s in case['segments']]), case['gapDistM'], places=6
                )


if __name__ == '__main__':
    unittest.main()
