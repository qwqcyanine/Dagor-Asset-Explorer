"""Auto-detect and assemble War Thunder pkg_infantry character models."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from glob import glob
import hashlib
from io import BytesIO
from os import listdir, makedirs, path, remove, rmdir
import re
import shutil
from subprocess import Popen
from threading import Event
import numpy as np
from PIL import Image, ImageDraw, ImageFilter

import util.log as log
from parse.gameres import GameResDesc, GameResourcePack
from parse.material import DDSx, DDSxTexturePack2, MaterialData, getBestTex
from parse.realres import CollisionGeom, DynModel, GeomNodeTree, Model, SourceModel
from util.assetcacher import AssetCacher
from util.enums import TEXTURE_NORMAL, VTF_FORMAT_DXT5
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
	("weapon", "Weapon (held)"),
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
_WEAPON_GRPS = {
	"weapons_modern.grp",
	"weapons_usa.grp",
	"weapons_ussr.grp",
	"weapons_cold.grp",
	"weapons_germany.grp",
	"lewis_gun.grp",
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
		self._fallbackTexIndexed: bool = False
		self._texIndex: dict[str, DDSx] = {}
		self._bakeCache: dict[str, tuple[str, DDSx]] = {}
		self._decodedBaseCache: dict[tuple[str, int], tuple[np.ndarray, np.ndarray, int, int]] = {}
		self._decodedCamoCache: dict[str, np.ndarray] = {}
		self._partModelCache: dict[tuple[str, int], Model] = {}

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
		equipGrps = _WEARABLE_EQUIP_GRPS | _WEAPON_GRPS
		sources = [
			(path.join(self.pkgRoot, "res", "pkg_infantry_characters"), lambda fn: fn not in _SKIP_CHAR_GRPS),
			(path.join(self.pkgRoot, "res", "pkg_infantry_equipment"), lambda fn: fn in equipGrps),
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
			self._populateWeaponOptions(bySlot)
			self.slotOptions = bySlot
			self._loadOfficialPresets(vfs)
		else:
			self._buildFallbackCatalog()

	def _populateWeaponOptions(self, bySlot: dict[str, list[tuple[str, str]]]):
		weaponStems = {stem for stem, grpFn in self.stemGrpFile.items() if grpFn in _WEAPON_GRPS}
		if not weaponStems:
			return
		bestByStem: dict[str, tuple[int, str, str]] = {}
		for tname in sorted(self.rawTemplates):
			r = self.resolveTemplate(tname)
			res = r.get("animchar__res")
			if not isinstance(res, str):
				continue
			stem = _modelStem(res)
			if stem not in weaponStems:
				continue
			isGun = r.get("gun_attach__slot") == "weapon" or tname.endswith("_gun")
			hasSlot = bool(r.get("item__weapSlots:array")) or "melee" in tname
			if not (isGun or hasSlot):
				continue
			rank = 2 if isGun else 1
			loc = r.get("gun__locName")
			label = loc.strip() if isinstance(loc, str) and loc.strip() else stem.replace("_", " ")
			prev = bestByStem.get(stem)
			if prev is None or rank > prev[0]:
				bestByStem[stem] = (rank, tname, label)
		opts: list[tuple[str, str]] = []
		for stem in sorted(weaponStems):
			if stem in bestByStem:
				_, tname, label = bestByStem[stem]
				opts.append((tname, label))
			else:
				opts.append((stem, stem.replace("_", " ")))
		opts.sort(key=lambda x: x[1].lower())
		bySlot["weapon"] = opts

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
			elif grpFn in _WEAPON_GRPS:
				slot = "weapon"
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

	def _indexPackFiles(self, packs: list[str]):
		for fp in packs:
			try:
				for tex in DDSxTexturePack2(fp).getPackedFiles():
					prev = self._texIndex.get(tex.name)
					if prev is None or tex.getPixelCnt() > prev.getPixelCnt():
						self._texIndex[tex.name] = tex
			except Exception:
				continue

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
		self._indexPackFiles(packs)

	def _buildFallbackTextureIndex(self):
		if self._fallbackTexIndexed:
			return
		self._fallbackTexIndexed = True
		packs = [
			p for p in (
				path.join(self.pkgRoot, "res", "pkg_infantry_zzz-tq_pack.dxp.bin"),
				path.join(self.gameRoot, "content", "base", "res", "zzz-tq_pack.dxp.bin") if self.gameRoot else "",
			)
			if p and path.isfile(p)
		]
		self._indexPackFiles(packs)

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
		# Only scan the huge global zzz-tq_pack fallbacks if a requested texture is missing from infantry packs
		if any(n not in self._texIndex for n in need):
			self._buildFallbackTextureIndex()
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


# 8-bit / 12-bit sRGB LUTs: np.power on 1024² float arrays is ~10x slower
_LUT_IN = (np.arange(256, dtype=np.float32) / 255.0) ** 2.2
_LUT_OUT = np.rint((np.arange(4096, dtype=np.float32) / 4095.0) ** (1.0 / 2.2) * 255.0).astype(np.uint8)


def _decodeBaseTex(baseDDS: bytes, maxSize: int) -> tuple[np.ndarray, np.ndarray, int, int]:
	with Image.open(BytesIO(baseDDS)) as img:
		img = img.convert("RGBA")
		# shortcut: bake capped at maxSize px, raise if 2K texels matter
		if max(img.size) > maxSize:
			k = maxSize / max(img.size)
			img = img.resize((max(1, round(img.width * k)), max(1, round(img.height * k))), Image.Resampling.BOX)
		base = np.asarray(img)
	h, w = base.shape[:2]
	baseLin = _LUT_IN[base[..., :3]]
	alpha = base[..., 3:4].astype(np.float32) * np.float32(1.0 / 255.0)
	return baseLin, alpha, w, h


def _decodeCamoTex(camoDDS: bytes) -> np.ndarray:
	with Image.open(BytesIO(camoDDS)) as cimg:
		camo = np.asarray(cimg.convert("RGB"))
	return _LUT_IN[camo]


def _bakeSheenCamoArrays(
	baseLin: np.ndarray,
	alpha: np.ndarray,
	w: int,
	h: int,
	camoLin: np.ndarray | None = None,
	scaleOffset: tuple[float, float, float, float] = (1.0, 1.0, 0.0, 0.0),
	solidColor: tuple[float, ...] | None = None,
	colorMult: float = 1.0,
	encodeDDS: bool = True,
) -> tuple[bytes | None, int, int, Image.Image]:
	invAlpha = (np.float32(1.0) - alpha) * np.float32(colorMult)
	if camoLin is not None:
		ch, cw = camoLin.shape[:2]
		su, sv, ou, ov = scaleOffset
		us = np.floor(((np.linspace(0.0, 1.0, w, endpoint=False) * su + ou) % 1.0) * cw).astype(np.int32) % cw
		vs = np.floor(((np.linspace(0.0, 1.0, h, endpoint=False) * sv + ov) % 1.0) * ch).astype(np.int32) % ch
		buf = camoLin[vs[:, None], us[None, :]]
		buf *= invAlpha
		buf += alpha
		buf *= baseLin
	elif solidColor is not None:
		tintLin = np.power(np.clip(np.asarray(solidColor[:3], dtype=np.float32), 0.0, 1.0), 2.2)
		buf = invAlpha * tintLin
		buf += alpha
		buf *= baseLin
	else:
		raise ValueError("Either camoLin or solidColor is required")

	np.clip(buf, 0.0, 1.0, out=buf)
	buf *= np.float32(4095.0)
	np.rint(buf, out=buf)
	out = np.empty((h, w, 4), dtype=np.uint8)
	out[..., :3] = _LUT_OUT[buf.astype(np.int32)]
	out[..., 3] = 255

	image = Image.fromarray(out, "RGBA")
	ddsBytes = DDSx.packUncompressedDDS(out) if encodeDDS else None
	return ddsBytes, w, h, image


def bakeSheenCamoDDS(
	baseDDS: bytes,
	camoDDS: bytes | None = None,
	scaleOffset: tuple[float, float, float, float] = (1.0, 1.0, 0.0, 0.0),
	solidColor: tuple[float, ...] | None = None,
	colorMult: float = 1.0,
	maxSize: int = 1024,
	encodeDDS: bool = True,
) -> tuple[bytes | None, int, int, Image.Image | None]:
	"""Composite Dagor dynamic_sheen_camo in linear RGB (alpha=0 receives camo/solid, alpha=1 keeps base)."""
	baseLin, alpha, w, h = _decodeBaseTex(baseDDS, maxSize)
	camoLin = _decodeCamoTex(camoDDS) if camoDDS is not None else None
	if camoLin is None and solidColor is None:
		return baseDDS, w, h, None
	return _bakeSheenCamoArrays(
		baseLin, alpha, w, h,
		camoLin=camoLin,
		scaleOffset=scaleOffset,
		solidColor=solidColor,
		colorMult=colorMult,
		encodeDDS=encodeDDS,
	)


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


def _extractSheenRecipe(clone: MaterialData, tmpl: dict):
	"""Return (camoName, scaleOffset, solidColor, colorMult) for dynamic_sheen_camo, or None if plain."""
	if clone.cls != "dynamic_sheen_camo" or clone.diffuse is None:
		return None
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
	camoName = MaterialData.getTexFileName(camoTex) if camoTex else ""
	if not camoName and solidColor is None:
		return None
	return (camoName, tuple(round(float(x), 4) for x in scaleOffset), tuple(round(float(x), 4) for x in solidColor[:3]) if solidColor else None, round(float(colorMult), 4))


def _rasterizeUvMask(faces: list[tuple[int, int, int]], uvs, w: int, h: int, pad: int = 3) -> np.ndarray:
	"""Rasterize face UVs into a boolean (h, w) mask with gutter padding to prevent mipmap seam bleeding."""
	# Rasterize at <=256px so MaxFilter dilation runs in ~5ms instead of ~250ms at 1024², then upscale nearest
	mw, mh = min(w, 256), min(h, 256)
	im = Image.new("L", (mw, mh), 0)
	draw = ImageDraw.Draw(im)
	wf, hf = float(mw - 1), float(mh - 1)
	for f in faces:
		u0, v0 = uvs[f[0]]
		u1, v1 = uvs[f[1]]
		u2, v2 = uvs[f[2]]
		y0, y1, y2 = 1.0 - v0, 1.0 - v1, 1.0 - v2
		du = float(int(min(u0, u1, u2) // 1.0))
		dy = float(int(min(y0, y1, y2) // 1.0))
		u0 -= du; u1 -= du; u2 -= du
		y0 -= dy; y1 -= dy; y2 -= dy
		draw.polygon(((u0 * wf, y0 * hf), (u1 * wf, y1 * hf), (u2 * wf, y2 * hf)), fill=255)
		wrapU = max(u0, u1, u2) > 1.0
		wrapY = max(y0, y1, y2) > 1.0
		if wrapU:
			draw.polygon((((u0 - 1.0) * wf, y0 * hf), ((u1 - 1.0) * wf, y1 * hf), ((u2 - 1.0) * wf, y2 * hf)), fill=255)
		if wrapY:
			draw.polygon(((u0 * wf, (y0 - 1.0) * hf), (u1 * wf, (y1 - 1.0) * hf), (u2 * wf, (y2 - 1.0) * hf)), fill=255)
		if wrapU and wrapY:
			draw.polygon((((u0 - 1.0) * wf, (y0 - 1.0) * hf), ((u1 - 1.0) * wf, (y1 - 1.0) * hf), ((u2 - 1.0) * wf, (y2 - 1.0) * hf)), fill=255)
	if pad >= 3:
		im = im.filter(ImageFilter.MaxFilter(pad))
	if (mw, mh) != (w, h):
		im = im.resize((w, h), Image.Resampling.NEAREST)
	return np.asarray(im) > 0


def _bakeAtlasGroup(
	baseName: str,
	repClone: MaterialData,
	zoneEntries: list[tuple[tuple | None, list[tuple[int, int, int]]]],
	uvs,
	catalog: InfantryCatalog,
	maxTexSize: int,
) -> tuple[str, str] | None:
	"""Composite one or more material_id recipes sharing a UV atlas into a single cached baked DDSx."""
	# Order zones by descending face count so the largest zone paints the full background/gutters
	zoneEntries = sorted(zoneEntries, key=lambda e: -len(e[1]))
	sigParts = [f"{baseName}|{maxTexSize}"]
	for recipe, faces in zoneEntries:
		sigParts.append(f"{recipe}:{len(faces)}")
	digest = hashlib.sha1("|".join(sigParts).encode("utf-8")).hexdigest()[:8]
	bakedTexName = f"{baseName}_a{digest}"

	bakeCache = catalog._bakeCache
	if bakedTexName in bakeCache:
		bakedDDSx = bakeCache[bakedTexName][1]
		if not AssetCacher.getCachedAsset(DDSx, bakedTexName):
			AssetCacher.cacheAsset(bakedDDSx)
		return bakedTexName, digest

	baseKey = (baseName, maxTexSize)
	baseDecoded = catalog._decodedBaseCache.get(baseKey)
	if baseDecoded is None:
		baseCached = AssetCacher.getCachedAsset(DDSx, baseName)
		if not baseCached:
			return None
		baseDecoded = _decodeBaseTex(getBestTex(repClone, baseCached).getDDS(), maxTexSize)
		catalog._decodedBaseCache[baseKey] = baseDecoded
	baseLin, alpha, w, h = baseDecoded

	def getCamoLin(camoName: str):
		if not camoName:
			return None
		c = catalog._decodedCamoCache.get(camoName)
		if c is None:
			cc = AssetCacher.getCachedAsset(DDSx, camoName)
			if cc:
				c = _decodeCamoTex(getBestTex(repClone, cc).getDDS())
				catalog._decodedCamoCache[camoName] = c
		return c

	def evalFull(recipe):
		if recipe is None:
			out = np.empty((h, w, 4), dtype=np.uint8)
			out[..., :3] = _LUT_OUT[np.rint(np.clip(baseLin, 0.0, 1.0) * 4095.0).astype(np.int32)]
			out[..., 3] = 255
			return out
		camoName, scaleOffset, solidColor, colorMult = recipe
		camoLin = getCamoLin(camoName)
		if camoLin is None and solidColor is None:
			return evalFull(None)
		_, _, _, img = _bakeSheenCamoArrays(
			baseLin, alpha, w, h,
			camoLin=camoLin,
			scaleOffset=scaleOffset,
			solidColor=solidColor,
			colorMult=colorMult,
			encodeDDS=False,
		)
		return np.asarray(img).copy()

	# Paint majority zone across the full atlas, then overlay secondary material_id zones on their UV islands
	out = evalFull(zoneEntries[0][0])
	for recipe, faces in zoneEntries[1:]:
		if not faces:
			continue
		mask = _rasterizeUvMask(faces, uvs, w, h)
		if not mask.any():
			continue
		if recipe is None:
			out[mask, :3] = _LUT_OUT[np.rint(np.clip(baseLin[mask], 0.0, 1.0) * 4095.0).astype(np.int32)]
			continue
		camoName, scaleOffset, solidColor, colorMult = recipe
		camoLin = getCamoLin(camoName)
		if camoLin is None and solidColor is None:
			out[mask, :3] = _LUT_OUT[np.rint(np.clip(baseLin[mask], 0.0, 1.0) * 4095.0).astype(np.int32)]
			continue
		aM = alpha[mask]
		invA = (np.float32(1.0) - aM) * np.float32(colorMult)
		if camoLin is not None:
			ch, cw = camoLin.shape[:2]
			su, sv, ou, ov = scaleOffset
			ys, xs = np.nonzero(mask)
			us = np.floor(((xs.astype(np.float32) / float(w) * su + ou) % 1.0) * cw).astype(np.int32) % cw
			vs = np.floor(((ys.astype(np.float32) / float(h) * sv + ov) % 1.0) * ch).astype(np.int32) % ch
			buf = camoLin[vs, us] * invA
		else:
			tintLin = np.power(np.clip(np.asarray(solidColor[:3], dtype=np.float32), 0.0, 1.0), 2.2)
			buf = invA * tintLin
		buf += aM
		buf *= baseLin[mask]
		np.clip(buf, 0.0, 1.0, out=buf)
		buf *= np.float32(4095.0)
		np.rint(buf, out=buf)
		out[mask, :3] = _LUT_OUT[buf.astype(np.int32)]

	bakedImg = Image.fromarray(out, "RGBA")
	bakedDDSx = DDSx.fromDDS(bakedTexName, None, w, h, parentName="infantry_camo", image=bakedImg)
	if not AssetCacher.getCachedAsset(DDSx, bakedTexName):
		AssetCacher.cacheAsset(bakedDDSx)
	bakeCache[bakedTexName] = (bakedTexName, bakedDDSx)
	return bakedTexName, digest


def _buildPartMaterials(
	partModel: Model,
	activeObjs: list,
	tmpl: dict,
	applyCamo: bool,
	catalog: InfantryCatalog,
	maxTexSize: int = 1024,
) -> tuple[dict[str, str], list[MaterialData]]:
	"""Apply template overrides and merge multi-material_id sheen_camo zones sharing one UV atlas into one material."""
	matFaces: dict[str, list[tuple[int, int, int]]] = {}
	for obj in activeObjs:
		starts = sorted(obj.materials)
		for k, s in enumerate(starts):
			e = starts[k + 1] if k + 1 < len(starts) else obj.faceCount
			if e > s:
				matFaces.setdefault(obj.materials[s], []).extend(obj.faces[s:e])

	texReplace = tmpl.get("animchar__objTexReplace:object")
	texRepDict = texReplace if isinstance(texReplace, dict) else None

	# Group opaque materials sharing the same (baseTex, normalTex) atlas
	groups: dict[tuple, list[tuple[str, MaterialData, tuple | None]]] = {}
	passthrough: list[tuple[str, MaterialData]] = []

	for mat in (partModel.materials or ()):
		origName = mat.getName()
		if origName not in matFaces:
			continue
		clone = _cloneMaterial(mat, texRepDict)
		params = clone.getParams()
		isSpecial = ("glass" in clone.cls) or ("alpha_blend" in clone.cls) or ("atest" in clone.cls) or ("atest" in params and params["atest"] != "128")
		if not applyCamo or isSpecial or clone.diffuse is None:
			passthrough.append((origName, clone))
			continue
		baseName = MaterialData.getTexFileName(clone.diffuse)
		normName = MaterialData.getTexFileName(clone.normal) if clone.normal else ""
		recipe = _extractSheenRecipe(clone, tmpl)
		groups.setdefault((baseName, normName), []).append((origName, clone, recipe))

	matRename: dict[str, str] = {}
	outMats: list[MaterialData] = []
	for origName, clone in passthrough:
		matRename[origName] = clone.getName()
		outMats.append(clone)

	for (baseName, normName), items in groups.items():
		if not any(recipe is not None for _, _, recipe in items):
			# Plain non-camo group: deduplicate identical (base, normal) materials
			repClone = items[0][1]
			for origName, _, _ in items:
				matRename[origName] = repClone.getName()
			outMats.append(repClone)
			continue

		# Merge faces by identical recipe (so identical m1/m2 zones don't duplicate work)
		byRecipe: dict[tuple | None, list[tuple[int, int, int]]] = {}
		for origName, _, recipe in items:
			byRecipe.setdefault(recipe, []).extend(matFaces[origName])

		repClone = next((c for _, c, r in items if r is not None), items[0][1])
		baked = _bakeAtlasGroup(baseName, repClone, list(byRecipe.items()), partModel.uvs, catalog, maxTexSize)
		if baked is None:
			for origName, clone, _ in items:
				matRename[origName] = clone.getName()
				outMats.append(clone)
			continue

		bakedTexName, digest = baked
		bakedMat = MaterialData()
		bakedMat.cls = "dynamic_sheen_camo"
		bakedMat.par = repClone.par
		bakedMat.diff = repClone.diff
		bakedMat.amb = repClone.amb
		bakedMat.emis = repClone.emis
		bakedMat.spec = repClone.spec
		for idx, tex in enumerate(repClone.getTextureSlots()):
			if tex is None or idx == 4:
				continue
			bakedMat.addTexSlot(f"t{idx}", f"{bakedTexName}*" if idx == 0 else tex)
		# Strip _mN suffix from material name since this atlas covers all material_id zones on baseName
		baseStem = re.sub(r"_tex_d$", "", baseName)
		unifiedName = f"{baseStem}_{digest}"
		bakedMat.setName(unifiedName)
		for origName, _, _ in items:
			matRename[origName] = unifiedName
		outMats.append(bakedMat)

	return matRename, outMats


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
	maxTexSize: int = 1024,
	progress=None,
) -> Model:
	"""Assemble selected infantry wearable and weapon slots onto the base biped skeleton."""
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
		isWeapon = sl == "weapon"
		pSlot = parentSlot.get(sl)
		pWtmMap = posedWtmsByName[pSlot] if pSlot and pSlot in posedWtmsByName else baseWtmByName
		pBaseMap = baseBoneByName[pSlot] if pSlot and pSlot in baseBoneByName else baseIdxByName
		ov = resolvedSlots[sl].get("animchar_attach__overrideNodes:object") or {}
		if isWeapon and "weapon" in baseWtmByName:
			ov = {"weaponRoot": "weapon", "weapon": "weapon", **(ov if isinstance(ov, dict) else {})}

		wtms: list[np.ndarray] = [None] * len(nodes)
		remapped: set[int] = set()
		nodeBaseIdx: dict[int, int] = {}

		for n in nodes:
			# Weapon skeletons store IK hand/finger reference nodes named Bip01*; don't remap them onto the body
			if isWeapon and n.name.startswith("Bip01"):
				continue
			target = ov.get(n.name, n.name) if isinstance(ov, dict) else n.name
			if target in pWtmMap:
				wtms[n.idx] = pWtmMap[target].copy()
				remapped.add(n.idx)
			if target in pBaseMap:
				nodeBaseIdx[n.idx] = pBaseMap[target]
			elif not isWeapon and n.name in baseIdxByName:
				nodeBaseIdx[n.idx] = baseIdxByName[n.name]

		# Recalc non-remapped branches from their remapped ancestors (node order is parent-before-child)
		weaponFallback = baseIdxByName.get("weapon", 0) if isWeapon else 0
		for n in nodes:
			if n.idx not in remapped:
				if n.parent is not None and wtms[n.parent.idx] is not None:
					wtms[n.idx] = wtms[n.parent.idx] @ np.asarray(n.tm, dtype=np.float64)
				else:
					wtms[n.idx] = np.asarray(n.wtm, dtype=np.float64)
			if n.idx not in nodeBaseIdx:
				anc = n.parent
				mapped = weaponFallback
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
	totalSlots = len(order)

	for stepIdx, sl in enumerate(order, 1):
		if progress is not None:
			progress(stepIdx, totalSlots, sl)
		stem = partStems[sl]
		dm = catalog.dynModels[stem]
		useLod = min(max(0, lod), max(0, dm.lodCount - 1))
		pmKey = (stem, useLod)
		partModel = catalog._partModelCache.get(pmKey)
		if partModel is None:
			partModel = dm.getModel(useLod)
			catalog._partModelCache[pmKey] = partModel
		if partModel.vertCnt == 0 or partModel.getFaceCount() == 0:
			continue

		isWeapon = sl == "weapon"
		sk = catalog.skeletons.get(stem)
		wtms = posedWtmsByIdx.get(sl)
		boneToBase = baseBoneMapBySlot.get(sl, {})
		deltaArr = None
		if sk is not None and wtms is not None:
			skNodes = sk.getNodes()
			deltaArr = np.empty((len(skNodes), 3, 4), dtype=np.float64)
			for n in skNodes:
				orig = np.asarray(n.wtm, dtype=np.float64)
				try:
					deltaArr[n.idx] = (wtms[n.idx] @ np.linalg.inv(orig))[:3]
				except np.linalg.LinAlgError:
					deltaArr[n.idx] = np.eye(3, 4, dtype=np.float64)

		# Skip hidden weapon submeshes (WT hides spare mags like ammo_2/mag_full_mesh via 0.01 node scale)
		activeObjs = []
		for obj in partModel:
			if isWeapon and not obj.skinned and sk is not None and wtms is not None:
				pNode = sk.getNodeByName(obj.name)
				if pNode is not None and np.linalg.norm(wtms[pNode.idx][:3, 0]) < 0.05:
					continue
			activeObjs.append(obj)
		if not activeObjs:
			continue

		# Apply template overrides & composite multi-material_id sheen_camo zones onto one atlas per base texture
		matRename, partNewMats = _buildPartMaterials(partModel, activeObjs, resolvedSlots[sl], applyCamo, catalog, maxTexSize=maxTexSize)
		newMats: list[MaterialData] = []
		for updated in partNewMats:
			newName = updated.getName()
			if newName not in addedMatNames:
				addedMatNames.add(newName)
				newMats.append(updated)
		if newMats:
			assembled.appendMaterials(newMats)

		# Transform vertices and remap skin links onto baseSkeleton (vectorized)
		vOfs = assembled.vertCnt
		pts = np.asarray(partModel.vertices, dtype=np.float64).copy()
		newSkin: dict[int, tuple[tuple[int, float], ...]] = {}

		if partModel.skin:
			skinItems = list(partModel.skin.items())
			skinVids = np.fromiter((vi for vi, _ in skinItems), dtype=np.int64, count=len(skinItems))
			if deltaArr is not None:
				nDeltas = len(deltaArr)
				sPts = pts[skinVids]
				sOut = np.zeros_like(sPts)
				maxK = max(len(ls) for _, ls in skinItems)
				for k in range(maxK):
					bCol = np.fromiter((ls[k][0] if k < len(ls) else -1 for _, ls in skinItems), dtype=np.int64, count=len(skinItems))
					wCol = np.fromiter((ls[k][1] if k < len(ls) else 0.0 for _, ls in skinItems), dtype=np.float64, count=len(skinItems))
					valid = (bCol >= 0) & (bCol < nDeltas) & (wCol != 0.0)
					if valid.any():
						mk = deltaArr[bCol[valid]]
						sOut[valid] += wCol[valid, None] * (np.einsum("nij,nj->ni", mk[:, :, :3], sPts[valid]) + mk[:, :, 3])
					fallback = ~valid & (wCol != 0.0)
					if fallback.any():
						sOut[fallback] += wCol[fallback, None] * sPts[fallback]
				pts[skinVids] = sOut

			for vi, links in skinItems:
				if len(links) == 1:
					newSkin[vOfs + vi] = ((boneToBase.get(links[0][0], 0), links[0][1]),)
				else:
					mergedLinks: dict[int, float] = {}
					for bi, w in links:
						baseIdx = boneToBase.get(bi, 0)
						mergedLinks[baseIdx] = mergedLinks.get(baseIdx, 0.0) + w
					newSkin[vOfs + vi] = tuple(mergedLinks.items())

		# Unskinned (rigid) objects inside a wearable/weapon part: bake posed node WTM and bind 1.0 to base bone
		weaponBoneFallback = baseIdxByName.get("weapon", 0) if isWeapon else 0
		for obj in activeObjs:
			if obj.skinned or not obj.faces:
				continue
			pNode = sk.getNodeByName(obj.name) if sk is not None else None
			pMat = wtms[pNode.idx] if (pNode is not None and wtms is not None) else None
			baseIdx = boneToBase.get(pNode.idx, weaponBoneFallback) if pNode is not None else weaponBoneFallback
			uniq = np.unique(np.asarray(obj.faces, dtype=np.int64))
			if partModel.skin:
				rigidIds = np.fromiter((int(vi) for vi in uniq.tolist() if int(vi) not in partModel.skin), dtype=np.int64)
			else:
				rigidIds = uniq
			if rigidIds.size == 0:
				continue
			if pMat is not None:
				pts[rigidIds] = pts[rigidIds] @ pMat[:3, :3].T + pMat[:3, 3]
			link = ((baseIdx, 1.0),)
			for vi in rigidIds.tolist():
				newSkin[vOfs + vi] = link

		assembled.appendVerts([tuple(p) for p in pts.tolist()], partModel.uvs, scale=False)
		assembled.skin.update(newSkin)

		for obj in activeObjs:
			objName = f"weapon_{obj.name}" if isWeapon else obj.name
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


# Standard 16-bone GMod/Source ragdoll skeleton subset matching soldier_base_model_collision hulls
INFANTRY_RAGDOLL_BONES = (
	"Bip01 Pelvis",
	"Bip01 Spine",
	"Bip01 Spine1",
	"Bip01 Head",
	"Bip01 L Thigh",
	"Bip01 L Calf",
	"Bip01 L Foot",
	"Bip01 R Thigh",
	"Bip01 R Calf",
	"Bip01 R Foot",
	"Bip01 L UpperArm",
	"Bip01 L Forearm",
	"Bip01 L Hand",
	"Bip01 R UpperArm",
	"Bip01 R Forearm",
	"Bip01 R Hand",
)

# Joint limits in rotation-free $upaxis Y SMD bone space (X=pitch/flex, Y=yaw/twist, Z=roll/abduct)
_RAGDOLL_CONSTRAINTS = (
	("Bip01 Spine", (-25, 35), (-30, 30), (-25, 25)),
	("Bip01 Spine1", (-25, 35), (-30, 30), (-25, 25)),
	("Bip01 Head", (-40, 40), (-60, 60), (-30, 30)),
	("Bip01 L Thigh", (-95, 40), (-35, 35), (-15, 55)),
	("Bip01 L Calf", (-10, 125), (-5, 5), (-5, 5)),
	("Bip01 L Foot", (-35, 45), (-20, 20), (-20, 20)),
	("Bip01 R Thigh", (-95, 40), (-35, 35), (-55, 15)),
	("Bip01 R Calf", (-10, 125), (-5, 5), (-5, 5)),
	("Bip01 R Foot", (-35, 45), (-20, 20), (-20, 20)),
	("Bip01 L UpperArm", (-90, 90), (-75, 75), (-85, 85)),
	("Bip01 L Forearm", (-120, 10), (-45, 45), (-10, 10)),
	("Bip01 L Hand", (-45, 45), (-35, 35), (-25, 25)),
	("Bip01 R UpperArm", (-90, 90), (-75, 75), (-85, 85)),
	("Bip01 R Forearm", (-120, 10), (-45, 45), (-10, 10)),
	("Bip01 R Hand", (-45, 45), (-35, 35), (-25, 25)),
)


def infantryKeepBones(skeleton: GeomNodeTree | None) -> set[str]:
	"""Keep Bip01 humanoid bones (+ weapon mount), staying well within Source's 128-bone limit."""
	if skeleton is None:
		return set()
	return {n.name for n in skeleton.getNodes() if n.name.startswith("Bip01") or n.name == "weapon"}


def mergeInfantryObjectsForSource(model: Model) -> Model:
	"""Merge slot submeshes into body (+ optional weapon) sorted by material to stay under StudioMDL's 32-bodypart cap."""
	merged = Model(model.name, skeleton=model.skeleton, materials=model.materials, exportName=model.exportName)
	merged.appendVerts(model.vertices, model.uvs, scale=False)
	merged.skin.update(model.skin)

	buckets: dict[str, dict[str, list[tuple[int, int, int]]]] = {}
	for obj in model:
		group = "weapon" if obj.name.startswith("weapon_") else "body"
		matFaces = buckets.setdefault(group, {})
		starts = sorted(obj.materials)
		for k, start in enumerate(starts):
			end = starts[k + 1] if k + 1 < len(starts) else obj.faceCount
			if end > start:
				matFaces.setdefault(obj.materials[start], []).extend(obj.faces[start:end])

	for groupName in ("body", "weapon"):
		matFaces = buckets.get(groupName)
		if not matFaces:
			continue
		dst = merged.newObject(groupName, skinned=True)
		for matName in sorted(matFaces):
			dst.appendMaterial(matName, dst.faceCount)
			for f in matFaces[matName]:
				dst.appendFace(f)
	return merged


def buildInfantryRagdollCollision(baseCollision: CollisionGeom, baseSkeleton: GeomNodeTree) -> tuple[Model, list[str]]:
	"""Build a per-bone weighted ragdoll collision Model and $collisionjoints QC lines from soldier_base_model_collision."""
	rawCol = baseCollision.getModel(singleMesh=False)
	ragdollSet = set(INFANTRY_RAGDOLL_BONES)

	colMdl = Model(f"{baseCollision.name}_ragdoll", skeleton=baseSkeleton)
	colObj = colMdl.newObject("ragdoll", skinned=True)
	# StudioMDL $collisionjoints multiplies convex pieces across distinct SMD materials; use one material for all hulls
	colObj.appendMaterial("phys", 0)
	includedBones: set[str] = set()
	vOfs = 0

	for srcObj in rawCol:
		if srcObj.name not in ragdollSet or srcObj.faceCount == 0:
			continue
		bone = baseSkeleton.getNodeByName(srcObj.name)
		if bone is None:
			continue
		uniq, inv = np.unique(np.asarray(srcObj.faces, dtype=np.int64).reshape(-1), return_inverse=True)
		verts = [rawCol.getVertex(int(i)) for i in uniq.tolist()]
		colMdl.appendVerts(verts, [(0.0, 0.0)] * len(verts), scale=False)
		link = ((bone.idx, 1.0),)
		for j in range(len(verts)):
			colMdl.skin[vOfs + j] = link
		remapped = inv.reshape(-1, 3) + vOfs
		for f in remapped.tolist():
			colObj.appendFace((f[0], f[1], f[2]))
		vOfs += len(verts)
		includedBones.add(srcObj.name)

	if not includedBones:
		raise ValueError("No matching Bip01 collision hulls found for ragdoll")

	lines = [
		"$mass 85.0",
		"$inertia 10.00",
		"$damping 0.01",
		"$rotdamping 1.50",
		'$rootbone "Bip01 Pelvis"',
	]
	for boneName, limX, limY, limZ in _RAGDOLL_CONSTRAINTS:
		if boneName not in includedBones:
			continue
		lines.append(f'$jointconstrain "{boneName}" x limit {limX[0]} {limX[1]} 0')
		lines.append(f'$jointconstrain "{boneName}" y limit {limY[0]} {limY[1]} 0')
		lines.append(f'$jointconstrain "{boneName}" z limit {limZ[0]} {limZ[1]} 0')
	return colMdl, lines


def buildInfantrySourceModel(
	model: Model,
	catalog: InfantryCatalog,
	ragdoll: bool = True,
	staticCollision: bool = False,
	maxSmdVerts: int | None = None,
) -> SourceModel:
	"""Wrap an assembled infantry Model into a SourceModel ready for GMod/Source compilation."""
	merged = mergeInfantryObjectsForSource(model)
	keep = infantryKeepBones(merged.skeleton)
	smdl = SourceModel(
		merged.name,
		merged,
		collision=catalog.baseCollision if (staticCollision and not ragdoll) else None,
		keepBones=keep or None,
	)
	smdl.surfaceProp = "flesh"
	smdl.mostlyOpaque = any(
		("glass" in m.cls) or ("alpha_blend" in m.cls) or ("atest" in m.getParams())
		for m in (merged.materials or ())
	)
	if maxSmdVerts:
		smdl.maxSmdVerts = maxSmdVerts
	else:
		# Keep total $body SMD count well under StudioMDL's 32-bodypart cap even at high-poly LOD 0 (body + weapon)
		budget = max(1, 29 - sum(1 for _ in merged))
		totalFaces = merged.getFaceCount()
		if totalFaces * 3 > budget * 11000:
			smdl.maxSmdVerts = ((totalFaces * 3) // budget) + 3
	if ragdoll and catalog.baseCollision is not None and merged.skeleton is not None:
		colMdl, ragLines = buildInfantryRagdollCollision(catalog.baseCollision, merged.skeleton)
		smdl.collisionModel = colMdl
		smdl.ragdollLines = ragLines
	elif staticCollision and catalog.baseCollision is not None:
		smdl.collisionNodeFilter = lambda names: {n for n in names if not n.startswith("dm_")}
	return smdl


def exportInfantryObj(
	model: Model,
	outputDir: str,
	exportTexture: bool = True,
	forceConvert: bool = False,
) -> str:
	"""Export an assembled infantry Model to {outputDir}/{model.name}/{model.name}.obj (+ .mtl + textures)."""
	targetDir = path.join(outputDir, model.name)
	makedirs(targetDir, exist_ok=True)
	model.exportObj(targetDir, exportTexture=exportTexture, forceConvert=forceConvert)
	return path.join(targetDir, f"{model.exportName}.obj")


def validateInfantrySourceTools(
	exportSMDs: bool = True,
	compileMdl: bool = True,
	exportTextures: bool = True,
	exportToGame: bool = False,
	compiler: str = "",
	gameInfo: str = "",
	vtfCmd: str = "",
):
	required = []
	if exportSMDs and compileMdl:
		required.append(("StudioMDL", compiler))
	if (exportSMDs and compileMdl) or exportToGame:
		required.append(("gameinfo.txt", gameInfo))
	if exportTextures:
		required.append(("VTFCmd", vtfCmd))
	for label, fp in required:
		if not fp or not path.isfile(fp):
			raise ValueError(f"Set a valid {label} file in Settings before exporting. Current path: {fp!r}")


def exportInfantrySource(
	model: Model,
	catalog: InfantryCatalog,
	outputDir: str,
	modelPath: str = "wt_infantry",
	ragdoll: bool = True,
	exportCollision: bool = True,
	exportSMDs: bool = True,
	compileMdl: bool = True,
	exportTextures: bool = True,
	exportToGame: bool = False,
	dontReplaceTex: bool = False,
	forceConvert: bool = False,
	vtfFormat: str = VTF_FORMAT_DXT5,
	compiler: str = "",
	gameInfo: str = "",
	vtfCmd: str = "",
	maxSmdVerts: int | None = None,
	statusCb=None,
) -> dict[str, str | None]:
	"""Export an assembled infantry Model to Source Engine QC/SMD/VMT/VTF and optionally compile to .mdl."""
	validateInfantrySourceTools(exportSMDs, compileMdl, exportTextures, exportToGame, compiler, gameInfo, vtfCmd)

	if statusCb:
		statusCb("Exporting QC, SMD and VMT...")
	smdl = buildInfantrySourceModel(
		model,
		catalog,
		ragdoll=ragdoll and exportCollision,
		staticCollision=(not ragdoll) and exportCollision,
		maxSmdVerts=maxSmdVerts,
	)
	qc, texturePaths = smdl.export(outputDir, modelPath, exportCollision, exportSMDs)

	modelOutDir = path.join(outputDir, smdl.name)
	sourceExport = path.join(modelOutDir, "source_export")
	makedirs(sourceExport, exist_ok=True)
	gamePath = path.dirname(gameInfo) if gameInfo else ""
	compiledMdl = None

	if exportSMDs and compileMdl:
		if statusCb:
			statusCb("Compiling MDL with StudioMDL...")
		proc = Popen([compiler, "-nop4", "-verbose", "-game", gamePath, str(qc)])
		if proc.wait() != 0:
			raise RuntimeError(f"StudioMDL compile failed ({smdl.name}): return code {proc.returncode}")
		if exportToGame:
			compiledMdl = path.join(gamePath, "models", modelPath, f"{smdl.name}.mdl")
		else:
			dstDir = path.join(sourceExport, "models", modelPath)
			makedirs(dstDir, exist_ok=True)
			for f in glob(path.join(gamePath, f"models/{modelPath}/{smdl.name}.*")):
				shutil.move(f, path.join(dstDir, path.basename(f)))
			compiledMdl = path.join(dstDir, f"{smdl.name}.mdl")

	materialsPath = path.join(sourceExport, "materials")
	if exportTextures and texturePaths is not None:
		if statusCb:
			statusCb("Exporting DDS textures...")
		smdl.model.exportTextures(modelOutDir, texturePaths=texturePaths, forceConvert=forceConvert)

		texDict = texturePaths.getDict()
		jobs = []
		for texName in texDict.keys():
			texFile = path.join(modelOutDir, f"textures/{texName}.dds")
			if not path.exists(texFile):
				continue
			tex = texturePaths.get(texName)
			texOutPath = path.normpath(path.join(materialsPath, tex.texPath))
			vtfFile = path.join(texOutPath, f"{texName}.vtf")
			if dontReplaceTex and path.exists(vtfFile):
				continue
			makedirs(texOutPath, exist_ok=True)
			if path.exists(vtfFile):
				remove(vtfFile)
			jobs.append((texName, texFile, texOutPath, vtfFile, tex.texType))

		if jobs:
			stop = Event()

			def convertOne(job):
				texName, texFile, texOutPath, vtfFile, texType = job
				if stop.is_set():
					return False
				cmd = [
					vtfCmd, "-file", path.normpath(texFile), "-output", texOutPath,
					"-format", vtfFormat, "-alphaformat", vtfFormat,
				]
				if texType == TEXTURE_NORMAL:
					cmd += ["-flag", "NORMAL"]
				ret = Popen(cmd).wait()
				if ret != 0 or not path.isfile(vtfFile):
					stop.set()
					raise RuntimeError(f"VTFCmd failed for {texName} (return code {ret})")
				return True

			done = 0
			with ThreadPoolExecutor(max_workers=min(4, len(jobs))) as pool:
				futs = [pool.submit(convertOne, j) for j in jobs]
				for fut in as_completed(futs):
					fut.result()
					done += 1
					if statusCb:
						statusCb(f"Converting textures to VTF ({done}/{len(jobs)})...")

	if exportToGame and path.exists(materialsPath):
		shutil.copytree(materialsPath, path.join(gamePath, "materials"), dirs_exist_ok=True)
		shutil.rmtree(materialsPath)

	if path.isdir(sourceExport) and not listdir(sourceExport):
		rmdir(sourceExport)

	return {"outDir": modelOutDir, "qc": qc, "mdl": compiledMdl, "sourceExport": sourceExport}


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
