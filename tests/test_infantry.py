import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "dae"))

from parse.material import DDSx, MaterialData
from parse.realres import Model
from util.assetcacher import AssetCacher
from util.infantry import (
	InfantryCatalog,
	InfantryPreset,
	_buildPartMaterials,
	assembleCharacter,
	bakeSheenCamoDDS,
	buildInfantryRagdollCollision,
	buildInfantrySourceModel,
	exportInfantryObj,
	infantryKeepBones,
	mergeInfantryObjectsForSource,
	resolveAttachParents,
)


def dds(rgba):
	buf = io.BytesIO()
	Image.fromarray(np.asarray(rgba, dtype=np.uint8), "RGBA").save(buf, format="DDS")
	return buf.getvalue()


def _makeNode(idx, name, pos=(0.0, 0.0, 0.0), scale=1.0, parent=None):
	tm = (
		(scale, 0.0, 0.0, pos[0]),
		(0.0, scale, 0.0, pos[1]),
		(0.0, 0.0, scale, pos[2]),
		(0.0, 0.0, 0.0, 1.0),
	)
	node = SimpleNamespace(idx=idx, name=name, tm=tm, wtm=tm, parent=parent, children=[])
	if parent is not None:
		parent.children.append(node)
		pw = np.asarray(parent.wtm, dtype=np.float64) @ np.asarray(tm, dtype=np.float64)
		node.wtm = tuple(tuple(float(v) for v in row) for row in pw)
	return node


class _FakeSkel:
	def __init__(self, nodes):
		self._nodes = nodes
		self._byName = {n.name: n for n in nodes}

	def getNodes(self):
		return self._nodes

	def getNodeByName(self, name):
		return self._byName.get(name)

	@property
	def nodeCount(self):
		return len(self._nodes)

	def getReducedBones(self, keepNames):
		keep = {0}
		for n in self._nodes:
			if n.name in keepNames:
				cur = n
				while cur is not None:
					keep.add(cur.idx)
					cur = cur.parent
		kept = [n for n in self._nodes if n.idx in keep]
		newIdx = {n.idx: i for i, n in enumerate(kept)}
		bmap = {}
		for n in self._nodes:
			cur = n
			while cur.idx not in newIdx:
				cur = cur.parent
			bmap[n.idx] = newIdx[cur.idx]
		return kept, bmap

	def getReducedSMD(self, kept):
		newIdx = {n.idx: i for i, n in enumerate(kept)}
		lines = ["nodes"]
		for i, n in enumerate(kept):
			p = newIdx[n.parent.idx] if n.parent is not None else -1
			lines.append(f'{i} "{n.name if n.idx != 0 else "_ROOT"}" {p}')
		lines += ["end", "skeleton", "time 0"]
		for i in range(len(kept)):
			lines.append(f"{i} 0 0 0 0 0 0")
		lines.append("end")
		return "\n".join(lines)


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

	def test_ddsx_lazy_uncompressed_dds_matches_pil(self):
		arr = np.zeros((8, 12, 4), dtype=np.uint8)
		arr[..., 0], arr[..., 1], arr[..., 2], arr[..., 3] = 10, 40, 200, 255
		img = Image.fromarray(arr, "RGBA")
		lazy = DDSx.fromDDS("lazy_tex", None, 12, 8, image=img)
		self.assertEqual(lazy.getDDS(), dds(arr))
		self.assertEqual(lazy.getPixelCnt(), 96)

	def test_atlas_merges_multiple_material_id_zones_into_one_material(self):
		AssetCacher.clearCache()
		self.addCleanup(AssetCacher.clearCache)
		base = np.zeros((16, 16, 4), dtype=np.uint8)
		base[..., :3] = 200 # alpha=0 -> fully tinted
		AssetCacher.cacheAsset(DDSx.fromDDS("jacket_tex_d", dds(base), 16, 16))

		m1 = MaterialData()
		m1.cls = "dynamic_sheen_camo"
		m1.par = "material_id=1\nsolid_fill_color=1,0,0,1\ncolor_multiplier=1"
		m1.addTexSlot("t0", "jacket_tex_d*")
		m2 = MaterialData()
		m2.cls = "dynamic_sheen_camo"
		m2.par = "material_id=2\nsolid_fill_color=0,0,1,1\ncolor_multiplier=1"
		m2.addTexSlot("t0", "jacket_tex_d*")

		# Left half UVs [0..0.4] use m1 (2 faces -> majority), right half [0.6..1.0] uses m2 (1 face)
		mdl = Model("jacket", materials=(m1, m2))
		mdl.appendVerts(
			[(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0), (2, 0, 0), (3, 0, 0), (3, 1, 0)],
			[(0.0, 0.0), (0.4, 0.0), (0.4, 1.0), (0.0, 1.0), (0.6, 0.0), (1.0, 0.0), (1.0, 1.0)],
			scale=False,
		)
		obj = mdl.newObject("body", skinned=True)
		obj.appendMaterial(m1.getName(), 0)
		obj.appendFace((0, 1, 2))
		obj.appendFace((0, 2, 3))
		obj.appendMaterial(m2.getName(), 2)
		obj.appendFace((4, 5, 6))

		cat = InfantryCatalog(".")
		rename, outMats = _buildPartMaterials(mdl, [obj], {}, applyCamo=True, catalog=cat, maxTexSize=16)
		self.assertEqual(len(outMats), 1)
		self.assertEqual(rename[m1.getName()], rename[m2.getName()])
		bakedTex = AssetCacher.getCachedAsset(DDSx, MaterialData.getTexFileName(outMats[0].diffuse))[0]
		px = np.asarray(bakedTex.pilImage)
		self.assertGreater(int(px[8, 2, 0]), 150) # left half red
		self.assertLess(int(px[8, 2, 2]), 20)
		self.assertGreater(int(px[8, 14, 2]), 150) # right half blue
		self.assertLess(int(px[8, 14, 0]), 20)

	def test_weapon_mount_skips_hidden_spare_mag_and_ignores_ik_hands(self):
		root = _makeNode(0, "")
		pelvis = _makeNode(1, "Bip01 Pelvis", (0.0, 0.9, 0.0), parent=root)
		spine = _makeNode(2, "Bip01 Spine1", (0.0, 0.3, 0.0), parent=pelvis)
		weapBone = _makeNode(3, "weapon", (0.0, 0.0, -0.35), parent=spine)
		baseSkel = _FakeSkel([root, pelvis, spine, weapBone])

		# Weapon skeleton: weaponRoot -> receiver_mesh (scale 1), ammo_2 (scale 0.01) -> mag_full_mesh, plus IK Bip01 R Hand
		wRoot = _makeNode(0, "")
		_makeNode(1, "Bip01 R Hand", (-0.01, -0.06, 0.08), parent=wRoot)
		wAttach = _makeNode(2, "weaponRoot", (0.0, 0.0, 0.0), parent=wRoot)
		_makeNode(3, "receiver_mesh", (0.0, 0.0, -0.1), parent=wAttach)
		wHidden = _makeNode(4, "ammo_2", (0.0, -0.05, 0.0), scale=0.01, parent=wAttach)
		_makeNode(5, "mag_full_mesh", (0.0, 0.0, 0.0), parent=wHidden)
		wSkel = _FakeSkel([wRoot, wRoot.children[0], wAttach, wAttach.children[0], wHidden, wHidden.children[0]])

		wMdl = Model("rifle", skeleton=wSkel)
		wMdl.appendVerts([(0, 0, 0), (0, 0, -0.2), (0, 0.1, 0), (0, 0, 0), (1, 0, 0), (0, 1, 0)], [(0, 0)] * 6, scale=False)
		o1 = wMdl.newObject("receiver_mesh", skinned=False)
		o1.appendMaterial("gun_mat", 0)
		o1.appendFace((0, 1, 2))
		o2 = wMdl.newObject("mag_full_mesh", skinned=False)
		o2.appendMaterial("gun_mat", 0)
		o2.appendFace((3, 4, 5))

		cat = InfantryCatalog(".")
		cat.baseSkeleton = baseSkel
		cat.skeletons["rifle"] = wSkel
		cat.dynModels["rifle"] = SimpleNamespace(
			name="rifle_dynmodel", lodCount=1, textures=(), materials=(),
			computeData=lambda: None, generateMaterials=lambda: None, getModel=lambda lod: wMdl,
		)

		assembled = assembleCharacter(cat, {"weapon": "rifle"}, name="soldier_gun", applyCamo=False)
		objNames = [o.name for o in assembled]
		self.assertEqual(objNames, ["weapon_receiver_mesh"])
		# Vertex 0 placed at base weapon (0, 1.2, -0.35) + receiver offset (0, 0, -0.1) = (0, 1.2, -0.45)
		self.assertAlmostEqual(assembled.getVertex(0)[1], 1.2, places=4)
		self.assertAlmostEqual(assembled.getVertex(0)[2], -0.45, places=4)
		# Bound 1.0 to baseSkeleton's weapon bone (idx 3)
		self.assertEqual(assembled.skin[0], ((3, 1.0),))

	def test_source_merge_ragdoll_qc_and_obj_export(self):
		root = _makeNode(0, "")
		pelvis = _makeNode(1, "Bip01 Pelvis", (0.0, 0.9, 0.0), parent=root)
		head = _makeNode(2, "Bip01 Head", (0.0, 0.7, 0.0), parent=pelvis)
		extra = _makeNode(3, "p_slot_1_B", (0.2, 0.2, 0.0), parent=pelvis)
		weap = _makeNode(4, "weapon", (0.0, 0.3, -0.3), parent=pelvis)
		skel = _FakeSkel([root, pelvis, head, extra, weap])

		self.assertEqual(infantryKeepBones(skel), {"Bip01 Pelvis", "Bip01 Head", "weapon"})

		mat = MaterialData()
		mat.cls = "dynamic_sheen_camo"
		mat.par = "atest=1"
		mat.setName("cloth_mat")
		mdl = Model("soldier_test", skeleton=skel, materials=(mat,))
		mdl.appendVerts([(0, 0, 0), (1, 0, 0), (0, 1, 0), (0, 0, 1), (1, 0, 1), (0, 1, 1)], [(0, 0)] * 6, scale=False)
		for i in range(6):
			mdl.skin[i] = ((1, 1.0),)
		o1 = mdl.newObject("helmet_mesh", skinned=True)
		o1.appendMaterial("cloth_mat", 0)
		o1.appendFace((0, 1, 2))
		o2 = mdl.newObject("weapon_gun", skinned=True)
		o2.appendMaterial("cloth_mat", 0)
		o2.appendFace((3, 4, 5))

		merged = mergeInfantryObjectsForSource(mdl)
		self.assertEqual([o.name for o in merged], ["body", "weapon"])

		# Fake CollisionGeom with Pelvis + Head + dm_face (dm_face must be filtered out)
		rawCol = Model("soldier_base_model_collision", skeleton=skel)
		rawCol.appendVerts(
			[(0, 0.9, 0), (0.1, 0.9, 0), (0, 1.0, 0), (0, 1.6, 0), (0.1, 1.6, 0), (0, 1.7, 0), (0, 1.6, 0), (0.1, 1.6, 0), (0, 1.65, 0.1)],
			[(0, 0)] * 9, scale=False,
		)
		for name, face in (("Bip01 Pelvis", (0, 1, 2)), ("Bip01 Head", (3, 4, 5)), ("dm_face", (6, 7, 8))):
			co = rawCol.newObject(name)
			co.appendFace(face)
		fakeCol = SimpleNamespace(name="soldier_base_model_collision", getModel=lambda singleMesh=False: rawCol, getSurfaceProp=lambda: "default")

		colMdl, ragLines = buildInfantryRagdollCollision(fakeCol, skel)
		self.assertEqual(colMdl.getFaceCount(), 2) # Pelvis + Head only
		self.assertEqual(colMdl[0].materials, {0: "phys"})
		self.assertIn('$rootbone "Bip01 Pelvis"', ragLines)
		self.assertTrue(any('$jointconstrain "Bip01 Head"' in ln for ln in ragLines))

		cat = InfantryCatalog(".")
		cat.baseCollision = fakeCol
		smdl = buildInfantrySourceModel(mdl, cat, ragdoll=True)
		with tempfile.TemporaryDirectory() as tmp:
			qcPath, _ = smdl.export(tmp, "wt_infantry", True, True)
			qcText = Path(qcPath).read_text()
			self.assertIn("$mostlyopaque", qcText)
			self.assertIn('$collisionjoints "ragdoll.smd"', qcText)
			self.assertIn('$surfaceprop "flesh"', qcText)
			ragSmd = (Path(tmp) / "soldier_test" / "ragdoll.smd").read_text()
			self.assertTrue(ragSmd.rstrip().endswith("end"))

			objPath = exportInfantryObj(mdl, tmp, exportTexture=False)
			self.assertTrue(os.path.isfile(objPath))
			self.assertTrue(os.path.isfile(Path(objPath).with_suffix(".mtl")))


if __name__ == "__main__":
	unittest.main()
