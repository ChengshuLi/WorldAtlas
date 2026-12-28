"""Check fingerprints of saved boundary sections."""

import hashlib
import unittest

from worldatlas.shared.files import compact_json_bytes
from worldatlas.source_imports.boundaries.sections import make_section_breaks


class BoundarySectionTests(unittest.TestCase):
    def test_only_calculation_inputs_affect_the_section_digest(self):
        geometry = {"type": "LineString", "coordinates": [[0, 0], [1, 1], [2, 2]]}
        args = {"joins": [{"near": [1, 1]}]}
        pins = {"front": "a" * 64}
        original = make_section_breaks(args, pins, geometry, [1])
        cited = dict(args, evidence_sources=["study"])
        self.assertEqual(
            make_section_breaks(cited, pins, geometry, [1]), original
        )
        self.assertEqual(cited["evidence_sources"], ["study"])
        changed = dict(cited, joins=[{"near": [1.1, 1]}])
        self.assertNotEqual(
            make_section_breaks(changed, pins, geometry, [1]), original
        )

    def test_section_digest_normalizes_only_signed_coordinate_zeros(self):
        args = {"offset": -0.0, "label": "-0.0"}
        geometry = {
            "type": "LineString",
            "coordinates": [
                (-0.0, -1e-24), (1.0, 0), [1e-24, -0.0], [-0.0, -0.0],
            ],
        }
        stored = {
            "type": "LineString",
            "coordinates": [
                [0.0, -1e-24], [1.0, 0], [1e-24, 0.0], [0.0, 0.0],
            ],
        }
        original = compact_json_bytes([args, geometry])
        digest = hashlib.sha256(
            compact_json_bytes([args, {}, stored, [1]])
        ).hexdigest()
        expected = {"after_edges": [1], "sha256": digest}
        self.assertEqual(make_section_breaks(args, {}, geometry, [1]), expected)
        self.assertEqual(make_section_breaks(args, {}, stored, [1]), expected)
        self.assertEqual(compact_json_bytes([args, geometry]), original)
