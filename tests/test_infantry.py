import io
import sys
import unittest
from pathlib import Path

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "dae"))

from util.infantry import InfantryPreset, bakeSheenCamoDDS, resolveAttachParents


def dds(rgba):
	buf = io.BytesIO()
	Image.fromarray(np.asarray(rgba, dtype=np.uint8), "RGBA").save(buf, format="DDS")
	return buf.getvalue()


class InfantryTests(unittest.TestCase):
	def test_bake_alpha_zero_takes_tint_alpha_one_keeps_base(self):
		base = np.zeros((4, 4, 4), dtype=np.uint8)
		base[..., :3] = 128
		base[:, 2:, 3] = 255
		out, w, h, img = bakeSheenCamoDDS(dds(base), solidColor=(1.0, 0.0, 0.0), colorMult=1.0)
		px = np.asarray(img)
		self.assertEqual((w, h), (4, 4))
		self.assertEqual(tuple(px[0, 0, :3]), (128, 0, 0)) # tinted
		self.assertEqual(tuple(px[0, 3, :3]), (128, 128, 128)) # untouched
		self.assertTrue((px[..., 3] == 255).all())

	def test_bake_caps_size(self):
		base = np.full((64, 32, 4), 200, dtype=np.uint8)
		_, w, h, _ = bakeSheenCamoDDS(dds(base), solidColor=(1, 1, 1), maxSize=16)
		self.assertEqual((w, h), (8, 16))

	def test_attach_order_parent_first_and_cycle_safe(self):
		aff = "skeleton_attach__remapAffectSlots:list<t>"
		par = "skeleton_attach__remapParentSlots:list<t>"
		slots = {"belt": {aff: {}}, "rear_belt_l": {par: {"slot": ["belt"]}}}
		parents, order = resolveAttachParents(slots)
		self.assertEqual(parents, {"rear_belt_l": "belt"})
		self.assertLess(order.index("belt"), order.index("rear_belt_l"))
		slots = {"a": {aff: {}, par: {"slot": ["b"]}}, "b": {aff: {}, par: {"slot": ["a"]}}}
		self.assertEqual(sorted(resolveAttachParents(slots)[1]), ["a", "b"])

	def test_preset_variant_override_and_removal(self):
		p = InfantryPreset("x", "x", {"helmet": "h1", "tunic": "t1"}, {"v": {"helmet": "h2", "tunic": ""}})
		self.assertEqual(p.effectiveSlots(), {"helmet": "h1", "tunic": "t1"})
		self.assertEqual(p.effectiveSlots("v"), {"helmet": "h2"})


if __name__ == "__main__":
	unittest.main()
