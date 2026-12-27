"""Check fingerprints of saved boundary sections."""

import hashlib
import unittest

from worldatlas.shared.files import compact_json_bytes
from worldatlas.source_imports.shared.boundary_sections import section_breaks_digest


class BoundarySectionTests(unittest.TestCase):
    def test_section_digest_normalizes_only_signed_coordinate_zeros(self):
        args = {"offset": -0.0, "label": "-0.0"}
        geometry = {
            "type": "MultiLineString",
            "coordinates": [
                ((-0.0, -1e-24), (180.0, 0)),
                [[-180.0, 0], [1e-24, -0.0], [-0.0, -0.0]],
            ],
        }
        stored = {
            "type": "MultiLineString",
            "coordinates": [
                [[0.0, -1e-24], [180.0, 0]],
                [[-180.0, 0], [1e-24, 0.0], [0.0, 0.0]],
            ],
        }
        original = compact_json_bytes([args, geometry])
        expected = hashlib.sha256(
            compact_json_bytes([args, {}, stored, [1], {}])
        ).hexdigest()
        self.assertEqual(section_breaks_digest(args, {}, geometry, [1], {}), expected)
        self.assertEqual(section_breaks_digest(args, {}, stored, [1], {}), expected)
        self.assertEqual(compact_json_bytes([args, geometry]), original)
