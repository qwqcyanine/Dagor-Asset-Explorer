"""Auto-detect and assemble War Thunder pkg_infantry character models."""
from dataclasses import dataclass, field
from glob import glob
import hashlib
from io import BytesIO
from os import listdir, path
import re
import numpy as np
from PIL import Image

import util.log as log
from parse.gameres import GameResDesc, GameResourcePack
from parse.material import DDSx, DDSxTexturePack2, MaterialData, getBestTex
from parse.realres import CollisionGeom, DynModel, GeomNodeTree, Model
from util.assetcacher import AssetCacher
from util.glide import findGameRoot
from util.vromfs import VROMFS


# Slot display order & human-readable labels (English keys translated via i18n.tr in GUI)
SLOT_SPECS = (
	("face", "Face / Head"),
	("hands", "Hands / Arms"),
	("tunic", "Tunic / Jacket"),
	("pants", "Pants"),
	("boots", "Boots"),
	("gloves", "Gloves"),
	("helmet", "Helmet / Hat"),
	("helmet_cover_attachment", "Helmet cover"),
	("helmet_front_attachment", "Helmet front (NVG)"),
	("helmet_back_attachment", "Helmet back"),
	("helmet_left_attachment", "Helmet left (Light)"),
	("helmet_headset_attachment", "Helmet headset"),
	("goggles_attachment", "Helmet goggles"),
	("face_goggles", "Face goggles"),
	("face_mask", "Face mask"),
	("scarf", "Scarf"),
	("chest_armor", "Chest armor"),
	("chest_vest", "Chest vest / Rig"),
	("cape", "Cape / Ghillie"),
	("backpack", "Backpack"),
	("belt", "Belt"),
	("holster_on_leg", "Leg holster"),
	("knee", "Kneepads"),
	("front_belt_l", "Front belt pouch L"),
	("front_belt_r", "Front belt pouch R"),
	("side_belt_l", "Side belt pouch L"),
	("side_belt_r", "Side belt pouch R"),
	("rear_belt_l", "Rear belt pouch L"),
	("rear_belt_c", "Rear belt pouch C"),
	("rear_belt_r", "Rear belt pouch R"),
)
SLOT_ORDER = tuple(s for s, _ in SLOT_SPECS)
SLOT_LABELS = dict(SLOT_SPECS)

_WEARABLE_EQUIP_GRPS = {
	"backpacks.grp",
	"boots.grp",
	"gloves.grp",
	"hands.grp",
	"helmets.grp",
	"helmets_attachments.grp",
	"jackets.grp",
	"pants.grp",
	"plate_carriers.grp",
	"pouches.grp",
	"scarfs.grp",
}
_SKIP_CHAR_GRPS = {
	"game_logic.grp",
	"characters.grp",
	"order_stance_previews.grp",
	"shooting_range_dummy.grp",
}
_GRP_FALLBACK_SLOT = {
	"backpacks.grp": "backpack",
	"boots.grp": "boots",
	"gloves.grp": "gloves",
	"hands.grp": "hands",
	"helmets.grp": "helmet",
	"helmets_attachments.grp": "helmet_cover_attachment",
	"jackets.grp": "tunic",
	"pants.grp": "pants",
	"plate_carriers.grp": "chest_armor",
	"pouches.grp": "rear_belt_r",
	"scarfs.grp": "scarf",
}
_MAP_LABELS = {
	"granitograd_infantry_skins": "Granitograd",
	"al_massa_infantry_skins": "Al Massa",
	"africa_large_infantry_skins": "Africa",
}


@dataclass
class InfantryPreset:
	id: str
	label: str
	baseSlots: dict[str, str]
	variants: dict[str, dict[str, str]] = field(default_factory=dict)

	def effectiveSlots(self, variant: str = "default") -> dict[str, str]:
		slots = {k: v for k, v in self.baseSlots.items() if v}
		if variant and variant != "default":
			for k, v in self.variants.get(variant, {}).items():
				if v:
					slots[k] = v
				else:
					slots.pop(k, None)
		return slots


def _stripObjKey(key: str) -> str:
	return key[:-7] if key.endswith(":object") else key


def _asList(val) -> list:
	if val is None:
		return []
	if isinstance(val, list):
		return val
	if isinstance(val, tuple):
		return list(val)
	return [val]


def _modelStem(name: str) -> str:
	for suf in ("_dynmodel", "_skeleton", "_char"):
		if name.endswith(suf):
			return name[:-len(suf)]
	return name


def _niceTemplateLabel(tmplName: str, stem: str = "") -> str:
	s = tmplName
	if s.startswith("attachable_wear_"):
		s = s[len("attachable_wear_"):]
	if s.endswith("_item"):
		s = s[:-5]
	return s.replace("_", " ").strip() or stem or tmplName


def _niceVariantLabel(variant: str) -> str:
	if variant == "default":
		return "Default"
	m = re.match(r"appearance(Armor|Ghillie)(\d+)", variant)
	if m:
		return f"{m.group(1)} {int(m.group(2)):02d}"
	return variant


def detectInfantryRoot(paths) -> tuple[str, str | None] | None:
	"""Detect (pkg_infantry_root, game_root) from any mounted path(s)."""
	if isinstance(paths, str):
		paths = (paths,)
	for raw in paths or ():
		if not raw:
			continue
		cur = path.abspath(str(raw))
		if path.isfile(cur):
			cur = path.dirname(cur)
		# Check direct child content/pkg_infantry first (e.g. WT game root or content/)
		for cand in (
			cur,
			path.join(cur, "content", "pkg_infantry"),
			path.join(cur, "pkg_infantry"),
		):
			if _isPkgInfantryDir(cand):
				return cand, findGameRoot(cand)
		# Walk ancestors up to 6 levels
		probe = cur
		for _ in range(6):
			if _isPkgInfantryDir(probe):
				return probe, findGameRoot(probe)
			if path.basename(probe).lower() == "res" and (
				path.isdir(path.join(probe, "pkg_infantry_characters"))
				or path.isdir(path.join(probe, "pkg_infantry_equipment"))
			):
				parent = path.dirname(probe)
				return parent, findGameRoot(parent)
			parent = path.dirname(probe)
			if parent == probe:
				break
			probe = parent
		gameRoot = findGameRoot(cur)
		if gameRoot:
			pkg = path.join(gameRoot, "content", "pkg_infantry")
			if _isPkgInfantryDir(pkg):
				return pkg, gameRoot
	return None


def _isPkgInfantryDir(d: str) -> bool:
	res = path.join(d, "res")
	return path.isdir(path.join(res, "pkg_infantry_characters")) or path.isdir(path.join(res, "pkg_infantry_equipment"))


def _openAcesVromfs(gameRoot: str | None):
	if not gameRoot:
		return None
	candidates = sorted(glob(path.join(gameRoot, "cache", "binary.*", "aces.vromfs.bin")), reverse=True)
	candidates.append(path.join(gameRoot, "aces.vromfs.bin"))
	for p in candidates:
		if path.isfile(p):
			try:
				return VROMFS(p)
			except Exception:
				pass
	return None


def _resolveTemplate(name: str, rawTemplates: dict[str, dict], cache: dict[str, dict], visiting: set[str] | None = None) -> dict:
	if name in cache:
		return cache[name]
	if visiting is None:
		visiting = set()
	if name in visiting or name not in rawTemplates:
		return {}
	visiting.add(name)
	d = rawTemplates[name]
	out = {}
	for parent in _asList(d.get("_use")):
		if isinstance(parent, str):
			base = _resolveTemplate(parent, rawTemplates, cache, visiting)
			for bk, bv in base.items():
				if bk == "equipment__scaleAttaches:object" and bk in out and isinstance(out[bk], dict) and isinstance(bv, dict):
					merged = dict(out[bk])
					for sk, sv in bv.items():
						if sk in merged and isinstance(merged[sk], dict) and isinstance(sv, dict):
							sub = dict(merged[sk])
							sub.update(sv)
							merged[sk] = sub
						else:
							merged[sk] = sv
					out[bk] = merged
				else:
					out[bk] = bv
	for k, val in d.items():
		if k == "_use":
			continue
		if k == "equipment__scaleAttaches:object" and k in out and isinstance(out[k], dict) and isinstance(val, dict):
			merged = dict(out[k])
			for sk, sv in val.items():
				if sk in merged and isinstance(merged[sk], dict) and isinstance(sv, dict):
					sub = dict(merged[sk])
					sub.update(sv)
					merged[sk] = sub
				else:
					merged[sk] = sv
			out[k] = merged
		else:
			out[k] = val
	visiting.discard(name)
	cache[name] = out
	return out


def _ensureDescLoaded(descPath: str):
	if not path.isfile(descPath):
		return
	norm = path.normcase(path.abspath(descPath))
	existing = getattr(AssetCacher, "_AssetCacher__modelsDesc", {})
	if any(path.normcase(path.abspath(p)) == norm for p in existing):
		return
	grd = GameResDesc(descPath)
	grd.loadDataBlock()
	AssetCacher.appendGameResDesc(grd)


class InfantryCatalog:
	def __init__(self, pkgRoot: str, gameRoot: str | None = None):
		self.pkgRoot = path.abspath(pkgRoot)
		self.gameRoot = path.abspath(gameRoot) if gameRoot else findGameRoot(self.pkgRoot)
		self.dynModels: dict[str, DynModel] = {}
		self.skeletons: dict[str, GeomNodeTree] = {}
		self.stemGrpFile: dict[str, str] = {}
		self.baseSkeleton: GeomNodeTree | None = None
		self.baseCollision: CollisionGeom | None = None
		self.rawTemplates: dict[str, dict] = {}
		self.resolvedTemplates: dict[str, dict] = {}
		self.slotOptions: dict[str, list[tuple[str, str]]] = {}
		self.presets: list[InfantryPreset] = []
		self.hasTemplates: bool = False
		self._texPacksIndexed: bool = False
		self._texIndex: dict[str, DDSx] = {}

	@classmethod
	def fromRoot(cls, pkgRoot: str, gameRoot: str | None = None) -> "InfantryCatalog":
		cat = cls(pkgRoot, gameRoot)
		cat._loadDescs()
		cat._scanGrps()
		cat._loadTemplatesAndPresets()
		return cat

	def _loadDescs(self):
		_ensureDescLoaded(path.join(self.pkgRoot, "res", "dynModelDesc.bin"))
		if self.gameRoot:
			_ensureDescLoaded(path.join(self.gameRoot, "content", "base", "res", "dynModelDesc.bin"))

	def _scanGrps(self):
		sources = [
			(path.join(self.pkgRoot, "res", "pkg_infantry_characters"), lambda fn: fn not in _SKIP_CHAR_GRPS),
			(path.join(self.pkgRoot, "res", "pkg_infantry_equipment"), lambda fn: fn in _WEARABLE_EQUIP_GRPS),
		]
		if self.gameRoot:
			sources.append((
				path.join(self.gameRoot, "content", "base", "res", "characters"),
				lambda fn: fn == "basic_char.grp" or fn == "game_logic.grp" or fn.startswith("s_male_head_"),
			))

		for folder, pred in sources:
			if not path.isdir(folder):
				continue
			for fn in sorted(listdir(folder)):
				if not fn.endswith(".grp") or not pred(fn):
					continue
				fp = path.join(folder, fn)
				try:
					pack = GameResourcePack(fp)
				except Exception as err:
					log.log(f"Infantry: failed to read {fp}: {err}", 1)
					continue
				for f in pack.getPackedFiles():
					if isinstance(f, GeomNodeTree):
						stem = _modelStem(f.name)
						self.skeletons[stem] = f
						if not AssetCacher.isCached(f):
							AssetCacher.cacheAsset(f)
						if f.name == "soldier_base_model_skeleton":
							self.baseSkeleton = f
					elif isinstance(f, DynModel):
						if f.name == "soldier_base_model_dynmodel":
							continue
						stem = _modelStem(f.name)
						self.dynModels[stem] = f
						self.stemGrpFile[stem] = fn
					elif isinstance(f, CollisionGeom) and f.name == "soldier_base_model_collision":
						self.baseCollision = f

		# Fallback base skeleton if content/base/res/characters/basic_char.grp is unavailable
		if self.baseSkeleton is None and self.skeletons:
			self.baseSkeleton = max(
				self.skeletons.values(),
				key=lambda sk: sum(1 for n in sk.getNodes() if n.name.startswith("Bip01")),
			)

	def _loadTemplatesAndPresets(self):
		vfs = _openAcesVromfs(self.gameRoot)
		if vfs is not None:
			for fn in sorted(k for k in vfs.files if k.startswith("templates/inf/") and k.endswith(".blk")):
				try:
					blk = vfs.readBlk(fn)
				except Exception:
					continue
				if isinstance(blk, dict):
					for k, val in blk.items():
						if isinstance(val, dict):
							self.rawTemplates[k] = val

		if self.rawTemplates:
			self.hasTemplates = True
			bySlot: dict[str, list[tuple[str, str]]] = {}
			for tname in sorted(self.rawTemplates):
				r = self.resolveTemplate(tname)
				res = r.get("animchar__res")
				eq = r.get("item__equipToSlots:array")
				if not isinstance(res, str) or not isinstance(eq, dict):
					continue
				stem = _modelStem(res)
				if stem not in self.dynModels:
					continue
				for sl in _asList(eq.get("slot")):
					if isinstance(sl, str) and sl in SLOT_LABELS:
						bySlot.setdefault(sl, []).append((tname, _niceTemplateLabel(tname, stem)))
			self.slotOptions = bySlot
			self._loadOfficialPresets(vfs)
		else:
			self._buildFallbackCatalog()

	def resolveTemplate(self, name: str) -> dict:
		if not name:
			return {}
		if name in self.rawTemplates:
			return _resolveTemplate(name, self.rawTemplates, self.resolvedTemplates)
		stem = _modelStem(name)
		if stem in self.dynModels:
			return {"animchar__res": f"{stem}_char"}
		return {}

	def _filterSlots(self, rawSlots: dict[str, str]) -> dict[str, str]:
		out = {}
		for sl, item in rawSlots.items():
			if sl not in SLOT_LABELS or not isinstance(item, str):
				continue
			if not item:
				out[sl] = ""
				continue
			r = self.resolveTemplate(item)
			res = r.get("animchar__res")
			if isinstance(res, str) and _modelStem(res) in self.dynModels:
				out[sl] = item
		return out

	def _loadOfficialPresets(self, vfs: VROMFS):
		presets: list[InfantryPreset] = []

		# 1. Modern human_units.blk presets (deduplicated)
		if "templates/inf/human_units.blk" in vfs.files:
			try:
				hu = vfs.readBlk("templates/inf/human_units.blk")
			except Exception:
				hu = {}
			seenSigs = set()
			for k in sorted(hu):
				r = self.resolveTemplate(k)
				wear = r.get("human_equipment__wearTemplates:object")
				if not isinstance(wear, dict):
					continue
				filtered = self._filterSlots({sk: sv for sk, sv in wear.items() if isinstance(sv, str) and sv})
				if len(filtered) < 4:
					continue
				sig = tuple(sorted(filtered.items()))
				if sig in seenSigs:
					continue
				seenSigs.add(sig)
				pretty = "US Modern — Woodland" if "woodland" in str(sig) else "US Modern — Multicam"
				if len(seenSigs) > 2:
					pretty = f"Unit — {k.replace('_', ' ')}"
				presets.append(InfantryPreset(id=f"unit_{k}", label=pretty, baseSlots=filtered))

		# 2. Infantry skins per map / team / tier / soldier
		for fn in sorted(k for k in vfs.files if k.startswith("templates/infantry_skins/") and k.endswith(".blk")):
			try:
				blk = vfs.readBlk(fn)
			except Exception:
				continue
			if not isinstance(blk, dict) or not blk:
				continue
			rootKey = next(iter(blk))
			mapLabel = _MAP_LABELS.get(rootKey, rootKey.replace("_infantry_skins", "").replace("_", " ").title())
			teamSkins = blk[rootKey].get("infantry_equipment__teamSkins:object", {})
			if not isinstance(teamSkins, dict):
				continue
			for teamKey, tiers in sorted(teamSkins.items()):
				if not isinstance(tiers, dict):
					continue
				teamNum = _stripObjKey(teamKey).replace("team_", "T")
				for tierKey, envs in sorted(tiers.items()):
					if not isinstance(envs, dict):
						continue
					tierName = _stripObjKey(tierKey).replace("_squad", "").replace("_", " ").title()
					for envKey, soldiers in sorted(envs.items()):
						if not isinstance(soldiers, dict):
							continue
						envName = _stripObjKey(envKey)
						for sKey, sData in sorted(soldiers.items()):
							if not isinstance(sData, dict):
								continue
							sName = _stripObjKey(sKey)
							base = self._filterSlots({k: v for k, v in sData.items() if isinstance(v, str) and v})
							if not base:
								continue
							variants = {}
							csp = sData.get("commonSkinPreset:object")
							if isinstance(csp, dict):
								for vpKey, vpVal in sorted(csp.items()):
									if isinstance(vpVal, dict):
										vName = _stripObjKey(vpKey)
										variants[vName] = self._filterSlots({k: v for k, v in vpVal.items() if isinstance(v, str)})
							envTag = f" ({envName})" if envName != "default" else ""
							pid = f"{rootKey.replace('_infantry_skins', '')}_{teamNum.lower()}_{_stripObjKey(tierKey).replace('_squad', '')}_{sName}"
							label = f"{mapLabel} — {teamNum} {tierName}{envTag} / {sName.replace('_', ' ').title()}"
							presets.append(InfantryPreset(id=pid, label=label, baseSlots=base, variants=variants))

		# 3. Showroom visitor civilian if assets present
		if "templates/inf/controlled_showroom_visitor_equipment.blk" in vfs.files:
			try:
				cv = vfs.readBlk("templates/inf/controlled_showroom_visitor_equipment.blk")
			except Exception:
				cv = {}
			unit = cv.get("controlled_showroom_visitor_unit") if isinstance(cv, dict) else None
			if isinstance(unit, dict):
				initEq = unit.get("human_equipment__initialEquip:object")
				if isinstance(initEq, dict):
					slots = self._filterSlots({v: k for k, v in initEq.items() if isinstance(k, str) and isinstance(v, str)})
					if len(slots) >= 3:
						presets.append(InfantryPreset(id="civilian_visitor", label="Civilian Visitor", baseSlots=slots))

		self.presets = presets

	def _buildFallbackCatalog(self):
		"""When aces.vromfs.bin is absent, classify parts directly from GRP filenames."""
		bySlot: dict[str, list[tuple[str, str]]] = {}
		for stem, grpFn in sorted(self.stemGrpFile.items()):
			if stem.startswith("s_male_head_"):
				slot = "face"
			elif "knee" in grpFn or "knee" in stem:
				slot = "knee"
			elif grpFn == "pouches.grp":
				if "holster" in stem:
					slot = "holster_on_leg"
				elif "belt" in stem or "webbing" in stem:
					slot = "belt"
				elif "rig" in stem or "vest" in stem:
					slot = "chest_vest"
				else:
					slot = "rear_belt_r"
			else:
				slot = _GRP_FALLBACK_SLOT.get(grpFn)
			if slot:
				bySlot.setdefault(slot, []).append((stem, stem.replace("_", " ")))
		self.slotOptions = bySlot

		defaultSlots = {}
		for sl in ("face", "hands", "tunic", "pants", "boots", "gloves", "helmet", "chest_armor", "backpack"):
			opts = bySlot.get(sl)
			if opts:
				defaultSlots[sl] = opts[0][0]
		if defaultSlots:
			self.presets = [InfantryPreset(id="auto_default", label="Auto-assembled soldier", baseSlots=defaultSlots)]

	def findSlotForStem(self, stem: str) -> tuple[str | None, str | None]:
		"""Locate (slot, templateOrStem) matching a DynModel stem."""
		stem = _modelStem(stem)
		for sl in SLOT_ORDER:
			for item, _ in self.slotOptions.get(sl, ()):
				res = self.resolveTemplate(item).get("animchar__res", "")
				if _modelStem(res) == stem or item == stem:
					return sl, item
		return None, None

	def _buildTextureIndex(self):
		if self._texPacksIndexed:
			return
		self._texPacksIndexed = True
		packDirs = [
			path.join(self.pkgRoot, "res", "pkg_infantry_characters"),
			path.join(self.pkgRoot, "res", "pkg_infantry_equipment"),
		]
		if self.gameRoot:
			packDirs.extend([
				path.join(self.gameRoot, "content.hq", "pkg_infantry_hq", "res", "pkg_infantry_hq_characters"),
				path.join(self.gameRoot, "content.hq", "pkg_infantry_hq", "res", "pkg_infantry_hq_equipment"),
				path.join(self.gameRoot, "content.hq", "hq_tex", "res", "hq_tex_characters"),
				path.join(self.gameRoot, "content", "base", "res", "characters"),
			])
		packs = []
		for d in packDirs:
			if path.isdir(d):
				for fn in sorted(listdir(d)):
					if fn.endswith(".dxp.bin"):
						packs.append(path.join(d, fn))
		for fallback in (
			path.join(self.pkgRoot, "res", "pkg_infantry_zzz-tq_pack.dxp.bin"),
			path.join(self.gameRoot, "content", "base", "res", "zzz-tq_pack.dxp.bin") if self.gameRoot else "",
		):
			if fallback and path.isfile(fallback):
				packs.append(fallback)

		for fp in packs:
			try:
				for tex in DDSxTexturePack2(fp).getPackedFiles():
					prev = self._texIndex.get(tex.name)
					if prev is None or tex.getPixelCnt() > prev.getPixelCnt():
						self._texIndex[tex.name] = tex
			except Exception:
				continue

	def ensureTextures(self, wantNames: set[str], preferHQ: bool = True) -> int:
		"""Cache only the textures needed by the assembled character (preferring HQ packs)."""
		want = {MaterialData.getTexFileName(n) for n in wantNames if n}
		if not want:
			return 0
		need = {
			n for n in want
			if not AssetCacher.getCachedAsset(DDSx, n)
			or (preferHQ and max(d.getPixelCnt() for d in AssetCacher.getCachedAsset(DDSx, n)) <= 512 * 512)
		}
		if not need:
			return 0
		self._buildTextureIndex()
		added = 0
		for n in need:
			tex = self._texIndex.get(n)
			if tex is None:
				continue
			existing = AssetCacher.getCachedAsset(DDSx, n) or ()
			if all(c.getPixelCnt() < tex.getPixelCnt() for c in existing):
				AssetCacher.cacheAsset(tex)
				added += 1
		return added


def _parseFloats(val, default):
	if val is None:
		return default
	if isinstance(val, (tuple, list)):
		return tuple(float(x) for x in val)
	try:
		return tuple(float(x) for x in str(val).split(","))
	except ValueError:
		return default


def bakeSheenCamoDDS(
	baseDDS: bytes,
	camoDDS: bytes | None = None,
	scaleOffset: tuple[float, float, float, float] = (1.0, 1.0, 0.0, 0.0),
	solidColor: tuple[float, ...] | None = None,
	colorMult: float = 1.0,
	maxSize: int = 1024,
) -> tuple[bytes, int, int]:
	"""Composite Dagor dynamic_sheen_camo in linear RGB (alpha=0 receives camo/solid, alpha=1 keeps base)."""
	with Image.open(BytesIO(baseDDS)) as img:
		img = img.convert("RGBA")
		# shortcut: bake capped at maxSize px (a 2048² bake costs ~0.7s, ~60 per soldier), raise if 2K texels matter
		if max(img.size) > maxSize:
			k = maxSize / max(img.size)
			img = img.resize((max(1, round(img.width * k)), max(1, round(img.height * k))), Image.Resampling.BOX)
		base = np.asarray(img)
	h, w = base.shape[:2]
	# 8-bit LUTs: np.power on 2048² float arrays is ~10x slower
	lutIn = (np.arange(256, dtype=np.float32) / 255.0) ** 2.2
	lutOut = np.rint((np.arange(4096, dtype=np.float32) / 4095.0) ** (1.0 / 2.2) * 255.0).astype(np.uint8)
	baseLin = lutIn[base[..., :3]]
	alpha = base[..., 3:4].astype(np.float32) / 255.0

	if camoDDS is not None:
		with Image.open(BytesIO(camoDDS)) as cimg:
			camo = np.asarray(cimg.convert("RGB"))
		ch, cw = camo.shape[:2]
		su, sv, ou, ov = scaleOffset
		us = np.floor(((np.linspace(0.0, 1.0, w, endpoint=False) * su + ou) % 1.0) * cw).astype(np.int32) % cw
		vs = np.floor(((np.linspace(0.0, 1.0, h, endpoint=False) * sv + ov) % 1.0) * ch).astype(np.int32) % ch
		tintLin = lutIn[camo[vs[:, None], us[None, :]]]
	elif solidColor is not None:
		tintLin = np.power(np.clip(np.asarray(solidColor[:3], dtype=np.float32), 0.0, 1.0), 2.2)
	else:
		return baseDDS, w, h, None

	outLin = baseLin * tintLin * float(colorMult) * (1.0 - alpha) + baseLin * alpha
	out = np.empty((h, w, 4), dtype=np.uint8)
	out[..., :3] = lutOut[np.rint(np.clip(outLin, 0.0, 1.0) * 4095.0).astype(np.int32)]
	out[..., 3] = 255

	image = Image.fromarray(out, "RGBA")
	buf = BytesIO()
	image.save(buf, format="DDS")
	# PIL reads uncompressed DDS very slowly (~15s at 2048²), so keep the decoded image for previews
	return buf.getvalue(), w, h, image


def _cloneMaterial(mat: MaterialData, texReplace: dict[str, str] | None = None) -> MaterialData:
	clone = MaterialData()
	clone.cls = mat.cls
	clone.par = mat.par
	clone.diff = mat.diff
	clone.amb = mat.amb
	clone.emis = mat.emis
	clone.spec = mat.spec
	repLower = {MaterialData.getTexFileName(k).lower(): v for k, v in (texReplace or {}).items()}
	for idx, tex in enumerate(mat.getTextureSlots()):
		if tex is None:
			continue
		if repLower:
			key = MaterialData.getTexFileName(tex).lower()
			if key in repLower:
				tex = repLower[key]
		clone.addTexSlot(f"t{idx}", tex)
	return clone


def _getCamoOverrides(tmpl: dict) -> list[dict]:
	co = tmpl.get("camouflage_override:array")
	if not isinstance(co, dict):
		return []
	return [v for v in co.values() if isinstance(v, dict)]


def _applyMaterialOverrides(
	mat: MaterialData,
	tmpl: dict,
	applyCamo: bool,
	bakeCache: dict[str, tuple[str, DDSx]],
) -> MaterialData:
	texReplace = tmpl.get("animchar__objTexReplace:object")
	clone = _cloneMaterial(mat, texReplace if isinstance(texReplace, dict) else None)
	if not applyCamo or clone.cls != "dynamic_sheen_camo" or clone.diffuse is None:
		return clone

	params = clone.getParams()
	matId = None
	if "material_id" in params:
		try:
			matId = int(float(params["material_id"]))
		except ValueError:
			matId = None

	scaleOffset = _parseFloats(params.get("camouflage_scale_and_offset"), (1.0, 1.0, 0.0, 0.0))
	if len(scaleOffset) < 4:
		scaleOffset = (scaleOffset[0], scaleOffset[1] if len(scaleOffset) > 1 else scaleOffset[0], 0.0, 0.0)
	solidColor = _parseFloats(params.get("solid_fill_color"), None)
	colorMult = float(params.get("color_multiplier") or 1.0)
	forceSolid = str(params.get("force_solid_fill", "")).lower() in ("1", "true", "yes")

	for ov in _getCamoOverrides(tmpl):
		ovId = ov.get("material_id")
		if ovId is not None and matId is not None and int(ovId) != matId:
			continue
		if ovId is not None and matId is None:
			continue
		if "force_solid_fill" in ov:
			forceSolid = bool(ov["force_solid_fill"])
		if "solid_fill_color" in ov:
			solidColor = _parseFloats(ov["solid_fill_color"], solidColor)
		elif "ssolid_fill_color" in ov: # War Thunder typo in several templates
			solidColor = _parseFloats(ov["ssolid_fill_color"], solidColor)
		if "camouflage_scale_and_offset" in ov:
			sc = _parseFloats(ov["camouflage_scale_and_offset"], scaleOffset)
			if len(sc) >= 4:
				scaleOffset = sc[:4]
		if "color_multiplier" in ov:
			colorMult = float(ov["color_multiplier"])

	slots = clone.getTextureSlots()
	camoTex = None if forceSolid else (slots[4] if len(slots) > 4 else None)
	if camoTex is None and solidColor is None:
		return clone

	baseName = MaterialData.getTexFileName(clone.diffuse)
	camoName = MaterialData.getTexFileName(camoTex) if camoTex else ""
	sig = f"{baseName}|{camoName}|{scaleOffset}|{solidColor}|{colorMult:.4f}"
	digest = hashlib.sha1(sig.encode("utf-8")).hexdigest()[:8]
	bakedTexName = f"{baseName}_c{digest}"

	if bakedTexName not in bakeCache:
		baseCached = AssetCacher.getCachedAsset(DDSx, baseName)
		if not baseCached:
			return clone
		camoDDS = None
		if camoName:
			camoCached = AssetCacher.getCachedAsset(DDSx, camoName)
			if camoCached:
				camoDDS = getBestTex(clone, camoCached).getDDS()
		if camoDDS is None and solidColor is None:
			return clone
		ddsBytes, w, h, bakedImg = bakeSheenCamoDDS(
			getBestTex(clone, baseCached).getDDS(),
			camoDDS=camoDDS,
			scaleOffset=scaleOffset,
			solidColor=solidColor,
			colorMult=colorMult,
		)
		bakedDDSx = DDSx.fromDDS(bakedTexName, ddsBytes, w, h, parentName="infantry_camo", image=bakedImg)
		if not AssetCacher.getCachedAsset(DDSx, bakedTexName):
			AssetCacher.cacheAsset(bakedDDSx)
		bakeCache[bakedTexName] = (bakedTexName, bakedDDSx)

	# Build final material with baked diffuse in t0 and cleared camo slot t4 so $detail won't double-apply
	bakedMat = MaterialData()
	bakedMat.cls = clone.cls
	bakedMat.par = clone.par
	bakedMat.diff = clone.diff
	bakedMat.amb = clone.amb
	bakedMat.emis = clone.emis
	bakedMat.spec = clone.spec
	for idx, tex in enumerate(slots):
		if tex is None or idx == 4:
			continue
		bakedMat.addTexSlot(f"t{idx}", f"{bakedTexName}*" if idx == 0 else tex)
	bakedMat.setName(f"{clone.getName()}_{digest}")
	return bakedMat


def resolveAttachParents(resolvedSlots: dict[str, dict]) -> tuple[dict[str, str], list[str]]:
	"""Compute parent slot per slot (matching WT skeleton_attach__remapParentSlots) and topological order."""
	parentSlot: dict[str, str] = {}
	for sl, r in resolvedSlots.items():
		rp = r.get("skeleton_attach__remapParentSlots:list<t>")
		cands = _asList(rp.get("slot") if isinstance(rp, dict) else None)
		for cand in cands:
			if cand in resolvedSlots and cand != sl and "skeleton_attach__remapAffectSlots:list<t>" in resolvedSlots[cand]:
				parentSlot[sl] = cand
				break

	# Fallback parent hints when templates aren't present
	if not parentSlot and not any("skeleton_attach__remapParentSlots:list<t>" in r for r in resolvedSlots.values()):
		if "helmet" in resolvedSlots and "face" in resolvedSlots:
			parentSlot["helmet"] = "face"
		if "helmet" in resolvedSlots:
			for sl in resolvedSlots:
				if sl.startswith("helmet_") or sl == "goggles_attachment":
					parentSlot[sl] = "helmet"
		if "belt" in resolvedSlots:
			for sl in resolvedSlots:
				if sl.endswith(("_belt_l", "_belt_r", "_belt_c")):
					parentSlot[sl] = "belt"

	order: list[str] = []
	visited: set[str] = set()
	visiting: set[str] = set()

	def visit(sl: str):
		if sl in visited or sl in visiting:
			return
		visiting.add(sl)
		p = parentSlot.get(sl)
		if p and p not in visiting:
			visit(p)
		elif p in visiting:
			parentSlot.pop(sl, None)
		visiting.discard(sl)
		visited.add(sl)
		order.append(sl)

	for sl in SLOT_ORDER:
		if sl in resolvedSlots:
			visit(sl)
	for sl in sorted(resolvedSlots):
		if sl not in visited:
			visit(sl)
	return parentSlot, order


def _collectScaleAttaches(resolvedSlots: dict[str, dict]) -> dict[str, dict[str, tuple[list[float], bool]]]:
	"""Aggregate equipment__scaleAttaches: targetSlot -> {nodeName: ([sx, sy, sz], recalc)}."""
	scales: dict[str, dict[str, tuple[list[float], bool]]] = {}
	for sl, r in resolvedSlots.items():
		sa = r.get("equipment__scaleAttaches:object")
		if not isinstance(sa, dict):
			continue
		for affectKey, hideData in sa.items():
			targetSlot = _stripObjKey(affectKey)
			if targetSlot == sl or targetSlot not in resolvedSlots or not isinstance(hideData, dict):
				continue
			slotMap = scales.setdefault(targetSlot, {})
			for nodeKey, nodeCfg in hideData.items():
				if not isinstance(nodeCfg, dict):
					continue
				nodeName = _stripObjKey(nodeKey)
				sc = _parseFloats(nodeCfg.get("scale"), (1.0, 1.0, 1.0))
				recalc = bool(nodeCfg.get("recalc", False))
				if nodeName in slotMap:
					prevSc, _ = slotMap[nodeName]
					slotMap[nodeName] = ([min(prevSc[i], sc[i]) for i in range(3)], recalc)
				else:
					slotMap[nodeName] = ([sc[0], sc[1], sc[2]], recalc)
	return scales


def _recalcBranch(nodes, wtms: list[np.ndarray], rootIdx: int):
	stack = list(nodes[rootIdx].children)
	while stack:
		child = stack.pop()
		wtms[child.idx] = wtms[child.parent.idx] @ np.asarray(child.tm, dtype=np.float64)
		stack.extend(child.children)


def assembleCharacter(
	catalog: InfantryCatalog,
	slotSelection: dict[str, str],
	name: str = "infantry_soldier",
	lod: int = 0,
	applyCamo: bool = True,
	preferHQ: bool = True,
) -> Model:
	"""Assemble selected infantry wearable slots onto the base biped skeleton."""
	if catalog.baseSkeleton is None:
		raise ValueError("No base skeleton found for infantry character assembly")

	resolvedSlots: dict[str, dict] = {}
	partStems: dict[str, str] = {}
	for sl, item in slotSelection.items():
		if not item:
			continue
		r = catalog.resolveTemplate(item)
		res = r.get("animchar__res")
		if not isinstance(res, str):
			continue
		stem = _modelStem(res)
		if stem in catalog.dynModels:
			resolvedSlots[sl] = r
			partStems[sl] = stem

	if not resolvedSlots:
		raise ValueError("No valid infantry parts selected")

	parentSlot, order = resolveAttachParents(resolvedSlots)
	scaleAttaches = _collectScaleAttaches(resolvedSlots)

	baseSkel = catalog.baseSkeleton
	baseNodes = baseSkel.getNodes()
	baseWtmByName = {n.name: np.asarray(n.wtm, dtype=np.float64) for n in baseNodes}
	baseIdxByName = {n.name: n.idx for n in baseNodes}

	# Pre-collect all referenced + replacement texture names so we load needed .dxp.bin packs once
	wantTextures: set[str] = set()
	for sl in order:
		dm = catalog.dynModels[partStems[sl]]
		dm.computeData()
		dm.generateMaterials()
		for tex in (dm.textures or ()):
			wantTextures.add(tex)
		mats = (dm.materials or ()) or (AssetCacher.getSkinnedMaterials(dm.name) or ())
		for m in mats:
			for tex in m.textures:
				wantTextures.add(tex)
		rep = resolvedSlots[sl].get("animchar__objTexReplace:object")
		if isinstance(rep, dict):
			for v in rep.values():
				if isinstance(v, str):
					wantTextures.add(v)
	catalog.ensureTextures(wantTextures, preferHQ=preferHQ)

	posedWtmsByName: dict[str, dict[str, np.ndarray]] = {}
	posedWtmsByIdx: dict[str, list[np.ndarray]] = {}
	baseBoneMapBySlot: dict[str, dict[int, int]] = {}
	baseBoneByName: dict[str, dict[str, int]] = {}

	# Pass 1: compute posed WTMs & base-bone remapping in attachment topological order
	for sl in order:
		stem = partStems[sl]
		sk = catalog.skeletons.get(stem)
		if sk is None:
			continue
		nodes = sk.getNodes()
		pSlot = parentSlot.get(sl)
		pWtmMap = posedWtmsByName[pSlot] if pSlot and pSlot in posedWtmsByName else baseWtmByName
		pBaseMap = baseBoneByName[pSlot] if pSlot and pSlot in baseBoneByName else baseIdxByName
		ov = resolvedSlots[sl].get("animchar_attach__overrideNodes:object") or {}

		wtms: list[np.ndarray] = [None] * len(nodes)
		remapped: set[int] = set()
		nodeBaseIdx: dict[int, int] = {}

		for n in nodes:
			target = ov.get(n.name, n.name) if isinstance(ov, dict) else n.name
			if target in pWtmMap:
				wtms[n.idx] = pWtmMap[target].copy()
				remapped.add(n.idx)
			if target in pBaseMap:
				nodeBaseIdx[n.idx] = pBaseMap[target]
			elif n.name in baseIdxByName:
				nodeBaseIdx[n.idx] = baseIdxByName[n.name]

		# Recalc non-remapped branches from their remapped ancestors (node order is parent-before-child)
		for n in nodes:
			if n.idx not in remapped:
				if n.parent is not None and wtms[n.parent.idx] is not None:
					wtms[n.idx] = wtms[n.parent.idx] @ np.asarray(n.tm, dtype=np.float64)
				else:
					wtms[n.idx] = np.asarray(n.wtm, dtype=np.float64)
			if n.idx not in nodeBaseIdx:
				anc = n.parent
				mapped = 0
				while anc is not None:
					if anc.idx in nodeBaseIdx:
						mapped = nodeBaseIdx[anc.idx]
						break
					anc = anc.parent
				nodeBaseIdx[n.idx] = mapped

		# Apply equipment__scaleAttaches targeting this slot
		for nodeName, (sc, recalc) in scaleAttaches.get(sl, {}).items():
			nd = sk.getNodeByName(nodeName)
			if nd is None:
				continue
			m = wtms[nd.idx]
			m[:3, 0] *= sc[0]
			m[:3, 1] *= sc[1]
			m[:3, 2] *= sc[2]
			if recalc:
				_recalcBranch(nodes, wtms, nd.idx)

		posedWtmsByIdx[sl] = wtms
		posedWtmsByName[sl] = {n.name: wtms[n.idx] for n in nodes}
		baseBoneMapBySlot[sl] = nodeBaseIdx
		baseBoneByName[sl] = {n.name: nodeBaseIdx[n.idx] for n in nodes}

	# Pass 2: merge all parts into one unified Model bound to baseSkeleton
	assembled = Model(name, skeleton=baseSkel, exportName=name)
	usedObjNames: set[str] = set()
	addedMatNames: set[str] = set()
	bakeCache: dict[str, tuple[str, DDSx]] = {}

	for sl in order:
		stem = partStems[sl]
		dm = catalog.dynModels[stem]
		useLod = min(max(0, lod), max(0, dm.lodCount - 1))
		partModel = dm.getModel(useLod)
		if partModel.vertCnt == 0 or partModel.getFaceCount() == 0:
			continue

		sk = catalog.skeletons.get(stem)
		wtms = posedWtmsByIdx.get(sl)
		boneToBase = baseBoneMapBySlot.get(sl, {})
		deltas: list[np.ndarray] = []
		if sk is not None and wtms is not None:
			for n in sk.getNodes():
				orig = np.asarray(n.wtm, dtype=np.float64)
				try:
					deltas.append(wtms[n.idx] @ np.linalg.inv(orig))
				except np.linalg.LinAlgError:
					deltas.append(np.eye(4, dtype=np.float64))

		# Clone & apply template material overrides / dynamic_sheen_camo baking
		matRename: dict[str, str] = {}
		newMats: list[MaterialData] = []
		for mat in (partModel.materials or ()):
			origName = mat.getName()
			updated = _applyMaterialOverrides(mat, resolvedSlots[sl], applyCamo, bakeCache)
			newName = updated.getName()
			matRename[origName] = newName
			if newName not in addedMatNames:
				addedMatNames.add(newName)
				newMats.append(updated)
		if newMats:
			assembled.appendMaterials(newMats)

		# Transform vertices and remap skin links onto baseSkeleton
		vOfs = assembled.vertCnt
		partVerts = [partModel.getVertex(i) for i in range(partModel.vertCnt)]
		partUVs = [partModel.getUV(i) for i in range(partModel.vertCnt)]
		newVerts = list(partVerts)
		newSkin: dict[int, tuple[tuple[int, float], ...]] = {}

		# Skinned vertices
		for vi, links in partModel.skin.items():
			if deltas:
				px, py, pz = partVerts[vi]
				ax = ay = az = 0.0
				for bi, w in links:
					d = deltas[bi] if 0 <= bi < len(deltas) else None
					if d is not None:
						ax += w * (d[0, 0] * px + d[0, 1] * py + d[0, 2] * pz + d[0, 3])
						ay += w * (d[1, 0] * px + d[1, 1] * py + d[1, 2] * pz + d[1, 3])
						az += w * (d[2, 0] * px + d[2, 1] * py + d[2, 2] * pz + d[2, 3])
					else:
						ax += w * px
						ay += w * py
						az += w * pz
				newVerts[vi] = (ax, ay, az)
			mergedLinks: dict[int, float] = {}
			for bi, w in links:
				baseIdx = boneToBase.get(bi, 0)
				mergedLinks[baseIdx] = mergedLinks.get(baseIdx, 0.0) + w
			newSkin[vOfs + vi] = tuple(mergedLinks.items())

		# Unskinned (rigid) objects inside a wearable part: bake posed node WTM and bind 1.0 to base bone
		for obj in partModel:
			if obj.skinned:
				continue
			pNode = sk.getNodeByName(obj.name) if sk is not None else None
			pMat = wtms[pNode.idx] if (pNode is not None and wtms is not None) else None
			baseIdx = boneToBase.get(pNode.idx, 0) if pNode is not None else 0
			seenRigid: set[int] = set()
			for face in obj.faces:
				for vi in face:
					if vi in seenRigid or vi in partModel.skin:
						continue
					seenRigid.add(vi)
					if pMat is not None:
						px, py, pz = partVerts[vi]
						newVerts[vi] = (
							pMat[0, 0] * px + pMat[0, 1] * py + pMat[0, 2] * pz + pMat[0, 3],
							pMat[1, 0] * px + pMat[1, 1] * py + pMat[1, 2] * pz + pMat[1, 3],
							pMat[2, 0] * px + pMat[2, 1] * py + pMat[2, 2] * pz + pMat[2, 3],
						)
					newSkin[vOfs + vi] = ((baseIdx, 1.0),)

		assembled.appendVerts(newVerts, partUVs, scale=False)
		assembled.skin.update(newSkin)

		for obj in partModel:
			objName = obj.name
			if objName in usedObjNames:
				objName = f"{sl}_{obj.name}"
				k = 2
				while objName in usedObjNames:
					objName = f"{sl}_{obj.name}_{k}"
					k += 1
			usedObjNames.add(objName)
			newObj = assembled.newObject(objName, skinned=True)
			for startIdx, matName in obj.materials.items():
				newObj.appendMaterial(matRename.get(matName, matName), startIdx)
			for face in obj.faces:
				newObj.appendFace((face[0] + vOfs, face[1] + vOfs, face[2] + vOfs))

	return assembled


_CATALOGS: dict[str, InfantryCatalog] = {}


def clearCatalogs():
	_CATALOGS.clear()


def getCatalog(filePath: str) -> InfantryCatalog:
	"""Catalog for the pkg_infantry that owns filePath."""
	det = detectInfantryRoot(filePath)
	if det is None:
		raise ValueError("pkg_infantry root not found")
	# shortcut: never invalidated, restart (or re-mount then restart) after unmounting assets
	if det[0] not in _CATALOGS:
		_CATALOGS[det[0]] = InfantryCatalog.fromRoot(*det)
	return _CATALOGS[det[0]]
