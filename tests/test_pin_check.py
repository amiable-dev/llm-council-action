import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import pin_check as pc  # noqa: E402

FILE = [{"yanked": False}]


class TestPinCheck(unittest.TestCase):
    def test_the_real_action_yml_has_a_readable_default(self):
        self.assertIsNotNone(pc.default_pin((ROOT / "action.yml").read_text()))

    def test_only_one_three_part_default_exists(self):
        # The core repo's sync job rewrites every `default: 'N.N.N'` line.
        import re

        text = (ROOT / "action.yml").read_text()
        self.assertEqual(len(re.findall(r"default: '[0-9]+\.[0-9]+\.[0-9]+'", text)), 1)

    def test_latest_ignores_prereleases_yanked_and_empty(self):
        releases = {
            "1.2.0": FILE,
            "1.3.0rc1": FILE,
            "2.0.0a1": FILE,
            "1.4.0": [{"yanked": True}],
            "1.5.0": [],
            "1.10.0": FILE,
        }
        self.assertEqual(pc.latest_stable(releases), (1, 10, 0))

    def test_same_or_one_minor_behind_passes(self):
        self.assertTrue(pc.check((1, 2, 0), (1, 2, 5))[0])
        self.assertTrue(pc.check((1, 2, 0), (1, 3, 0))[0])

    def test_two_minors_behind_fails(self):
        self.assertFalse(pc.check((1, 2, 0), (1, 4, 0))[0])

    def test_a_different_major_fails_either_way(self):
        self.assertFalse(pc.check((1, 9, 0), (2, 0, 0))[0])
        self.assertFalse(pc.check((2, 0, 0), (1, 9, 0))[0])

    def test_unknown_fails(self):
        self.assertFalse(pc.check(None, (1, 0, 0))[0])
        self.assertFalse(pc.check((1, 0, 0), None)[0])


if __name__ == "__main__":
    unittest.main()
