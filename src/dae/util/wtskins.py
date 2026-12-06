"""Import WT UserSkins (replace_tex / set_tex) ZIPs and built-in/downloadable WT camouflages as Source $texturegroup families."""
import csv
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from io import BytesIO, StringIO
import hashlib
import json
import re
import subprocess
import zipfile

import numpy as np
from PIL import Image
from parse.material import DDSx, DDSxTexturePack2, MaterialData
from util.assetcacher import AssetCacher
from util.enums import TEXTURE_NORMAL
from util.misc import ROOT_FOLDER
from util.vromfs import VROMFS, blkList


DLDATA_CDN_URLS = (
	"https://dldata-aws.warthunder.com/production",
	"https://dldata-warthunder.cdn.gaijin.net/production",
)
DOWNLOADABLE_SKINS_INDEX_URLS = (
	"https://cdn.jsdelivr.net/gh/gszabi99/War-Thunder-Datamine@master/regional.vromfs.bin_u/dldata/downloadable_skins.blkx",
	"https://fastly.jsdelivr.net/gh/gszabi99/War-Thunder-Datamine@master/regional.vromfs.bin_u/dldata/downloadable_skins.blkx",
	"https://raw.githubusercontent.com/gszabi99/War-Thunder-Datamine/master/regional.vromfs.bin_u/dldata/downloadable_skins.blkx",
)
_DOWNLOADABLE_INDEX_CACHE: dict[tuple[str, float, int], dict] = {}

_TOKEN = re.compile(r'\s+|//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|[A-Za-z_][A-Za-z_0-9]*|[{}:=;]', re.S)


def skinDirectives(text) -> list[tuple[str, str, str]]:
	"""Parse replace_tex and set_tex (with param) directives from a UserSkin BLK; never silently ignore directives."""
	tokens, end = [], 0
	cleaned = text.lstrip('\ufeff')
	for match in _TOKEN.finditer(cleaned):
		if match.start() != end:
			raise ValueError("Unsupported UserSkin BLK syntax")
		end = match.end()
		token = match[0]
		if not token.isspace() and not token.startswith(('//', '/*')) and token != ';':
			tokens.append(token)
	if end != len(cleaned):
		raise ValueError("Unsupported UserSkin BLK syntax")
	result, i = [], 0
	while i < len(tokens):
		if tokens[i:i + 4] == ['name', ':', 't', '=']:
			if i + 4 >= len(tokens) or not tokens[i + 4].startswith('"'):
				raise ValueError("Invalid UserSkin name")
			i += 5
			continue
		if i + 1 >= len(tokens) or tokens[i] not in ('replace_tex', 'set_tex') or tokens[i + 1] != '{':
			raise ValueError("Only replace_tex and set_tex UserSkins are supported (not includes)")
		directive = tokens[i]
		i += 2
		fields = {}
		while i < len(tokens) and tokens[i] != '}':
			key = tokens[i]
			if key not in ('from', 'to', 'param') or key in fields or tokens[i + 1:i + 4] != [':', 't', '='] or i + 4 >= len(tokens):
				raise ValueError(f"Invalid {directive} entry")
			try:
				fields[key] = json.loads(tokens[i + 4])
			except (ValueError, TypeError) as exc:
				raise ValueError(f"Invalid {directive} filename") from exc
			if not isinstance(fields[key], str) or not fields[key]:
				raise ValueError(f"Empty {directive} filename")
			i += 5
		if i >= len(tokens) or not {'from', 'to'} <= set(fields):
			raise ValueError(f"Incomplete {directive} entry")
		if directive == 'set_tex' and not fields.get('param'):
			raise ValueError("set_tex entry requires a param field")
		param = fields['param'] if directive == 'set_tex' else ""
		result.append((fields['from'].lower(), fields['to'], param))
		i += 1
	if not result:
		raise ValueError("No replace_tex entries in UserSkin")
	return result


def replacements(text):
	"""Strict subset used by downloadable UserSkins; returns (from_pattern, to_file) tuples."""
	return [(pattern, target) for pattern, target, _ in skinDirectives(text)]


def safePath(name):
	name = name.replace('\\', '/')
	p = PurePosixPath(name)
	if p.is_absolute() or '..' in p.parts or ':' in name or '\x00' in name:
		raise ValueError(f"Unsafe UserSkin path: {name!r}")
	return p


class SkinArchive:
	def __init__(self, filename, modelName=None):
		self.path = Path(filename)
		self.name = self.path.stem
		with zipfile.ZipFile(self.path) as archive:
			files = {}
			for info in archive.infolist():
				p = safePath(info.filename)
				if info.is_dir():
					continue
				if info.file_size > 512 * 1024 * 1024 or info.flag_bits & 1:
					raise ValueError("Oversized/encrypted UserSkin file")
				key = str(p).lower()
				if key in files:
					raise ValueError("Duplicate UserSkin file")
				files[key] = info
			manifests = [k for k in files if k.endswith('.blk')]
			if len(manifests) != 1:
				matches = [m for m in manifests if modelName and PurePosixPath(m).stem == modelName.lower()]
				if len(matches) != 1:
					raise ValueError(f"Cannot uniquely select UserSkin BLK for {modelName or '(unknown model)'}; candidates: {', '.join(manifests) or '(none)'}")
				manifest = matches[0]
			else:
				manifest = manifests[0]
			self.manifest = files[manifest].filename
			if files[manifest].file_size > 1024 * 1024:
				raise ValueError("Oversized UserSkin BLK")
			self.rules = []
			self.ruleSpecs = []
			for pattern, target, param in skinDirectives(archive.read(files[manifest]).decode('utf-8-sig')):
				ref = str(PurePosixPath(manifest).parent / safePath(target)).lower()
				if ref not in files or PurePosixPath(ref).suffix not in ('.dds', '.tga', '.png'):
					raise ValueError(f"Missing/unsupported UserSkin texture: {target}")
				self.rules.append((pattern, files[ref].filename))
				self.ruleSpecs.append((pattern, files[ref].filename, param))


def _openVromfs(gameRoot: Path, name: str):
	for p in sorted((gameRoot / "cache").glob(f"binary.*/{name}"), reverse=True):
		if p.is_file():
			try:
				return VROMFS(str(p))
			except Exception:
				pass
	for p in (gameRoot / name, gameRoot / "ui" / name, gameRoot / "content" / name):
		if p.is_file():
			try:
				return VROMFS(str(p))
			except Exception:
				pass
	return None


def _findUnitBlks(gameRoot: Path, modelName: str, grpPath=None) -> list[tuple[str, str, dict]]:
	"""Find all War Thunder unit BLKs matching modelName, ordered with grpPath's unit name first when available."""
	vfs = _openVromfs(gameRoot, "aces.vromfs.bin")
	if vfs is None or not modelName:
		return []
	low = modelName.lower()
	norm = low.replace("-", "_")
	grpStem = Path(grpPath).stem.lower() if grpPath else ""
	matches = []
	seenPaths = set()

	def _add(pathStr: str, blkData: dict, priority: int):
		if pathStr in seenPaths or not isinstance(blkData, dict):
			return
		seenPaths.add(pathStr)
		matches.append((priority, Path(pathStr).stem.lower(), pathStr, blkData))

	tankFiles = [f for f in vfs.files if f.startswith("gamedata/units/tankmodels/") and f.count("/") == 3 and f.endswith(".blk")]
	if grpStem:
		exactGrp = f"gamedata/units/tankmodels/{grpStem}.blk"
		if exactGrp in vfs.files:
			try:
				blk = vfs.readBlk(exactGrp)
				if str(blk.get("model", "")).lower() == low or grpStem == low or grpStem.endswith(f"_{low}"):
					_add(exactGrp, blk, 0)
			except Exception:
				pass
	for f in tankFiles:
		stem = Path(f).stem.lower()
		if stem == low or stem.endswith(f"_{low}") or (grpStem and stem == grpStem):
			try:
				blk = vfs.readBlk(f)
			except Exception:
				continue
			if stem == low or str(blk.get("model", "")).lower() == low:
				prio = 0 if (grpStem and stem == grpStem) else (1 if stem == low else 2)
				_add(f, blk, prio)
	for f in tankFiles:
		if f in seenPaths:
			continue
		try:
			blk = vfs.readBlk(f)
		except Exception:
			continue
		if str(blk.get("model", "")).lower() == low:
			prio = 0 if (grpStem and Path(f).stem.lower() == grpStem) else 3
			_add(f, blk, prio)

	if not matches:
		fmFiles = [f for f in vfs.files if f.startswith("gamedata/flightmodels/") and f.count("/") == 2 and f.endswith(".blk")]
		exact = f"gamedata/flightmodels/{low}.blk"
		cand = exact if exact in vfs.files else next((f for f in fmFiles if Path(f).stem.lower().replace("-", "_") == norm), None)
		if cand:
			try:
				_add(cand, vfs.readBlk(cand), 0)
			except Exception:
				pass
		for f in fmFiles:
			if f in seenPaths:
				continue
			try:
				blk = vfs.readBlk(f)
			except Exception:
				continue
			if str(blk.get("model", "")).lower().replace("-", "_") == norm:
				_add(f, blk, 1)

	matches.sort(key=lambda item: (item[0], item[1]))
	return [(u, p, b) for _, u, p, b in matches]


def _findUnitBlk(gameRoot: Path, modelName: str, grpPath=None):
	found = _findUnitBlks(gameRoot, modelName, grpPath)
	return found[0] if found else (None, None, None)


def downloadableSkinsCachePath(gameRoot=None) -> Path:
	"""Return the preferred on-disk cache path for the downloadable_skins.blkx index."""
	if gameRoot:
		root = Path(gameRoot)
		if root.is_dir():
			return root / "cache" / "dae_downloadable_skins.blkx"
	return Path(ROOT_FOLDER) / "cache" / "dae_downloadable_skins.blkx"


def _downloadableSkinsCandidatePaths(gameRoot=None) -> list[Path]:
	paths = []
	if gameRoot:
		root = Path(gameRoot)
		if root.is_dir():
			paths.append(root / "cache" / "dae_downloadable_skins.blkx")
	fallback = Path(ROOT_FOLDER) / "cache" / "dae_downloadable_skins.blkx"
	if fallback not in paths:
		paths.append(fallback)
	return paths


def hasLocalDownloadableSkins(gameRoot) -> bool:
	"""Check whether regional.vromfs.bin or a cached downloadable_skins.blkx index is available locally."""
	if not gameRoot:
		return False
	root = Path(gameRoot)
	if not root.is_dir():
		return False
	if _openVromfs(root, "regional.vromfs.bin") is not None:
		return True
	return any(p.is_file() for p in _downloadableSkinsCandidatePaths(root))


def _loadCachedDownloadableSkins(gameRoot) -> dict | None:
	for p in _downloadableSkinsCandidatePaths(gameRoot):
		if not p.is_file():
			continue
		try:
			st = p.stat()
			cacheKey = (str(p), st.st_mtime, st.st_size)
			if cacheKey in _DOWNLOADABLE_INDEX_CACHE:
				return _DOWNLOADABLE_INDEX_CACHE[cacheKey]
			data = json.loads(p.read_text(encoding="utf-8"))
			if isinstance(data, dict):
				_DOWNLOADABLE_INDEX_CACHE.clear()
				_DOWNLOADABLE_INDEX_CACHE[cacheKey] = data
				return data
		except Exception:
			continue
	return None


def refreshDownloadableSkinsIndex(gameRoot=None, timeout: int = 25) -> int:
	"""Download the latest War Thunder downloadable_skins.blkx index from mirrors and cache it locally."""
	import requests
	lastErr = None
	data = None
	raw = None
	for url in DOWNLOADABLE_SKINS_INDEX_URLS:
		try:
			resp = requests.get(url, timeout=timeout)
			resp.raise_for_status()
			parsed = json.loads(resp.text)
			if isinstance(parsed, dict) and parsed:
				data = parsed
				raw = resp.content
				break
		except Exception as exc:
			lastErr = exc
	if data is None or raw is None:
		raise RuntimeError(f"Failed to download War Thunder downloadable_skins index: {lastErr}")

	written = False
	for target in _downloadableSkinsCandidatePaths(gameRoot):
		try:
			target.parent.mkdir(parents=True, exist_ok=True)
			tmp = target.with_suffix(".blkx.tmp")
			tmp.write_bytes(raw)
			tmp.replace(target)
			st = target.stat()
			_DOWNLOADABLE_INDEX_CACHE.clear()
			_DOWNLOADABLE_INDEX_CACHE[(str(target), st.st_mtime, st.st_size)] = data
			written = True
			break
		except OSError:
			continue
	if not written:
		raise OSError("Unable to write downloadable_skins cache file")
	return len(data)


def _skinLocAliases(gameRoot: Path) -> dict[str, str]:
	"""Read aces.vromfs.bin config/skins_localization.blk mapping 'unit/skin' -> localization key."""
	vfs = _openVromfs(gameRoot, "aces.vromfs.bin")
	if vfs is None or "config/skins_localization.blk" not in vfs.files:
		return {}
	try:
		blk = vfs.readBlk("config/skins_localization.blk")
	except Exception:
		return {}
	if not isinstance(blk, dict):
		return {}
	return {str(k).strip().lower(): str(v).strip().lower() for k, v in blk.items() if isinstance(v, str) and v.strip()}


def _skinLocTable(gameRoot: Path, language: str = "en") -> dict[str, str]:
	out = {}
	wantCol = "<Chinese>" if language == "zh_CN" else "<English>"
	for vname, csvPath in (("lang.vromfs.bin", "lang/unlocks_skins.csv"), ("regional-lang.vromfs.bin", "lang/regional_skins.csv")):
		vfs = _openVromfs(gameRoot, vname)
		if vfs is None or csvPath not in vfs.files:
			continue
		try:
			rows = csv.reader(StringIO(vfs.read(csvPath).decode("utf-8", "replace")), delimiter=";")
			header = next(rows, [])
			col = header.index(wantCol) if wantCol in header else (header.index("<English>") if "<English>" in header else 1)
			for row in rows:
				if len(row) > col and row[0]:
					val = row[col].replace("\u200b", "").replace("\\t", "").replace("\t", " ").strip()
					if val:
						out[row[0].strip().lower()] = val
		except Exception:
			pass
	return out


def _resolveSkinTitle(loc: dict[str, str], locAliases: dict[str, str], unit: str, sid: str, locId: str = "") -> str:
	sidLow = sid.lower()
	unitKey = f"{unit}/{sidLow}"
	aliasKey = locAliases.get(unitKey, "")
	return (
		loc.get(unitKey)
		or (loc.get(aliasKey) if aliasKey else None)
		or (loc.get(locId.lower()) if locId else None)
		or loc.get(f"skin/{sidLow}")
		or sid
	)


def _extractDownloadableRules(entry: dict) -> list[tuple[str, str, str]]:
	ruleMap = {}
	for k, v in entry.items():
		if isinstance(v, dict):
			h = v.get("lod0") or v.get("lod1") or v.get("lod2")
			if h:
				ruleMap[k.lower()] = (k.lower(), f"dldata:{h}", str(v.get("param") or ""))
	return list(ruleMap.values())


def builtinSkins(gameRoot, modelName, language: str = "en", grpPath=None, fetchOnline: bool = False) -> list[dict]:
	"""Discover War Thunder built-in skins (downloadable_skins + unit BLK skin entries) for modelName."""
	if not gameRoot or not modelName:
		return []
	root = Path(gameRoot)
	if not root.is_dir():
		return []
	unitMatches = _findUnitBlks(root, modelName, grpPath)
	if unitMatches:
		units = [u for u, _, _ in unitMatches]
	else:
		units = [modelName.lower()]
		if grpPath:
			gs = Path(grpPath).stem.lower()
			if gs and gs not in units:
				units.insert(0, gs)
	unitOrder = {u: idx for idx, u in enumerate(units)}
	loc = _skinLocTable(root, language)
	locAliases = _skinLocAliases(root)
	out, seen = [], set()

	def _collectDownloadable(dl: dict, sourceFile: str):
		if not isinstance(dl, dict):
			return
		matchedEntries = []
		for key, entry in dl.items():
			if not isinstance(entry, dict):
				continue
			u = str(entry.get("modelName") or (key.split("#", 1)[0] if "#" in key else "")).lower()
			if u not in unitOrder:
				continue
			matchedEntries.append((unitOrder[u], u, key, entry))
		matchedEntries.sort(key=lambda item: (item[0], item[2]))
		for _, u, key, entry in matchedEntries:
			sid = str(entry.get("mangledID") or entry.get("name") or (key.split("#", 1)[1] if "#" in key else key))
			dedupKey = (u, sid.lower()) if len(units) > 1 else sid.lower()
			if not sid or dedupKey in seen or sid.lower() in seen:
				continue
			rules = _extractDownloadableRules(entry)
			if not rules:
				continue
			title = _resolveSkinTitle(loc, locAliases, u, sid)
			label = f"{title} ({sid})" if title.lower() != sid.lower() else sid
			if len(units) > 1 and u != units[0]:
				label = f"[{u}] {label}"
			seen.add(dedupKey)
			if u == units[0]:
				seen.add(sid.lower())
			out.append({
				"id": f"wt:{u}#{sid}",
				"name": sid,
				"label": label,
				"source": "download",
				"blk": f"{sourceFile}#{u}#{sid}",
				"rules": rules,
			})

	regVfs = _openVromfs(root, "regional.vromfs.bin")
	foundDlSource = False
	if regVfs is not None:
		for blkFile in ("dldata/downloadable_skins.blk", "config/skins_ext.blk"):
			if blkFile not in regVfs.files:
				continue
			try:
				dl = regVfs.readBlk(blkFile)
				foundDlSource = True
				_collectDownloadable(dl, blkFile)
			except Exception:
				continue

	if not foundDlSource:
		cachedDl = _loadCachedDownloadableSkins(root)
		if cachedDl is None and fetchOnline:
			try:
				refreshDownloadableSkinsIndex(root)
				cachedDl = _loadCachedDownloadableSkins(root)
			except Exception:
				cachedDl = None
		if cachedDl is not None:
			_collectDownloadable(cachedDl, "dldata/downloadable_skins.blkx")

	for unit, unitPath, blk in unitMatches:
		if not isinstance(blk, dict):
			continue
		for s in blkList(blk.get("default_skin")) + blkList(blk.get("skin")):
			if not isinstance(s, dict):
				continue
			sid = str(s.get("name") or "default")
			dedupKey = (unit, sid.lower()) if len(units) > 1 else sid.lower()
			if not sid or dedupKey in seen or sid.lower() in seen:
				continue
			ruleMap = {}
			for r in blkList(s.get("replace_tex")):
				if isinstance(r, dict) and r.get("from") and r.get("to"):
					pat = str(r["from"]).lower()
					ruleMap[pat] = (pat, f"dxp:{str(r['to']).split('*')[0]}", "")
			for r in blkList(s.get("set_tex")):
				if isinstance(r, dict) and r.get("from") and r.get("to"):
					pat = str(r["from"]).lower()
					ruleMap[pat] = (pat, f"dxp:{str(r['to']).split('*')[0]}", str(r.get("param") or ""))
			if not ruleMap:
				continue
			locId = str(s.get("nameLocId") or "").lower()
			title = _resolveSkinTitle(loc, locAliases, unit, sid, locId)
			label = f"{title} ({sid})" if title.lower() != sid.lower() else sid
			if len(units) > 1 and unit != units[0]:
				label = f"[{unit}] {label}"
			seen.add(dedupKey)
			if unit == units[0]:
				seen.add(sid.lower())
			out.append({
				"id": f"wt:{unit}#{sid}",
				"name": sid,
				"label": label,
				"source": "local",
				"blk": f"{unitPath}#{sid}",
				"rules": list(ruleMap.values()),
			})

	return out


def _cacheBuiltinSkinTextures(gameRoot: Path, want: set[str], modelName: str = ""):
	missing = lambda: {n for n in want if not any(c.getPixelCnt() > 4096 for c in AssetCacher.getCachedAsset(DDSx, n) or ())}
	if not gameRoot or not missing():
		return
	root = Path(gameRoot)
	stem = (modelName or "").lower()
	priority = [
		root / "content/base/res/tanks/gm-hq.dxp.bin",
		root / "content/base/res/tanks/gm.dxp.bin",
		*(sorted((root / "content.hq/hq_tex/res").rglob(f"*{stem}*.dxp.bin")) if stem else ()),
		*sorted((root / "content/base/res/tanks").glob("*.dxp.bin")),
		*sorted((root / "content/base/res/aircrafts").glob("*.dxp.bin")),
	]
	visited = set()
	for p in priority:
		if not missing():
			break
		if not p.is_file() or p.name == "zzz-tq_pack.dxp.bin" or p in visited:
			continue
		visited.add(p)
		try:
			for tex in DDSxTexturePack2(str(p)).getPackedFiles():
				if tex.name in want and all(c.getPixelCnt() < tex.getPixelCnt() for c in AssetCacher.getCachedAsset(DDSx, tex.name) or ()):
					AssetCacher.cacheAsset(tex)
		except Exception:
			pass


def _loadBuiltinTarget(gameRoot: Path, target: str, key: str) -> bytes:
	if target.startswith("dldata:"):
		h = target[7:]
		if not gameRoot:
			raise ValueError(f"Game root required for downloadable skin texture {h}")
		ddsxPath = Path(gameRoot) / "cache/content" / h[:2] / f"{h[2:]}.ddsx"
		if not ddsxPath.is_file():
			import requests, time
			lastErr = None
			content = None
			for attempt in range(3):
				for baseUrl in DLDATA_CDN_URLS:
					url = f"{baseUrl}/{h[:2]}/{h[2:]}.ddsx"
					try:
						resp = requests.get(url, timeout=30)
						resp.raise_for_status()
						content = resp.content
						break
					except Exception as exc:
						lastErr = exc
				if content is not None:
					break
				if attempt < 2:
					time.sleep(0.4 * (attempt + 1))
			if content is None:
				raise lastErr
			ddsxPath.parent.mkdir(parents=True, exist_ok=True)
			tmp = ddsxPath.with_suffix(".ddsx.tmp")
			tmp.write_bytes(content)
			tmp.replace(ddsxPath)
		return DDSx(str(ddsxPath), key).getDDS()
	if target.startswith("dxp:"):
		tname = target[4:]
		cached = AssetCacher.getCachedAsset(DDSx, tname)
		if not cached:
			raise ValueError(f"Missing built-in skin texture: {tname}")
		return max(cached, key=lambda d: d.getPixelCnt()).getDDS()
	raise ValueError(f"Unsupported built-in skin target: {target}")


def _resizeChannels(img: Image.Image, size: tuple[int, int]) -> Image.Image:
	if img.size == size:
		return img
	return Image.merge(img.mode, [ch.resize(size, Image.Resampling.BILINEAR) for ch in img.split()])


def _compositeCamoSkinTex(baseBytes: bytes, skinImg: Image.Image, camoBytes: bytes | None = None, exp: float = 0.25) -> bytes:
	with Image.open(BytesIO(baseBytes)) as baseRaw:
		baseImg = _resizeChannels(baseRaw.convert("RGBA"), skinImg.size)
	baseArr = np.asarray(baseImg, dtype=np.float32) / 255.0
	skinArr = np.asarray(skinImg, dtype=np.float32) / 255.0
	sw = skinArr[..., 3:4]
	bw = baseArr[..., 3:4]
	if camoBytes is not None:
		with Image.open(BytesIO(camoBytes)) as camoRaw:
			camoImg = _resizeChannels(camoRaw.convert("RGBA"), skinImg.size)
		camoArr = np.asarray(camoImg, dtype=np.float32) / 255.0
		camoRgb = camoArr[..., :3] * (1.0 - sw) + skinArr[..., :3] * sw
		combMask = bw + sw * (1.0 - bw)
		det = np.minimum(bw + 0.25, 1.0) ** 4 * 0.5 + 0.5
		det = det + sw * (1.0 - det)
	else:
		camoRgb = skinArr[..., :3]
		combMask = sw
		det = 1.0
	weight = np.power(np.clip(combMask, 0.0, 1.0), exp)
	outArr = np.empty_like(skinArr, dtype=np.uint8)
	outArr[..., :3] = np.rint((baseArr[..., :3] * (1.0 - weight) + camoRgb * det * weight) * 255.0).clip(0, 255).astype(np.uint8)
	outArr[..., 3] = 255
	buf = BytesIO()
	Image.fromarray(outArr, "RGBA").save(buf, format="DDS")
	return buf.getvalue()


def importSkins(qc, materials, texturePaths, archives, converter, modelName=None, gameRoot=None, vtfFormat="DXT5", grpPath=None):
	"""Write variant VMT/VTFs and QC before StudioMDL runs; skin 0 is unchanged.
	Returns a manifest including unused rules (e.g. pylons omitted from the model).
	"""
	qc = Path(qc)
	if not archives:
		return []
	text = qc.read_text()
	if '$texturegroup' in text.lower():
		raise ValueError("QC already contains skins; regenerate the export before importing")
	cd = re.search(r'\$cdmaterials\s+"([^"]+)"', text, re.I)
	if not cd or not materials or texturePaths is None:
		raise ValueError("UserSkin import requires exported model materials")
	base = qc.parent / 'source_export/materials' / cd[1]
	base.mkdir(parents=True, exist_ok=True)
	originals = {m.getName(): m.getVMT(texturePaths) for m in materials}
	builtinMap = {}
	if any(isinstance(a, dict) or str(a).startswith("wt:") for a in archives):
		def _indexBuiltins(items):
			for b in items:
				builtinMap[b["id"].lower()] = b
				builtinMap.setdefault(f"wt:{b['name'].lower()}", b)

		_indexBuiltins(builtinSkins(gameRoot, modelName or qc.stem, grpPath=grpPath))
		if any(not isinstance(a, dict) and str(a).startswith("wt:") and str(a).lower() not in builtinMap for a in archives):
			_indexBuiltins(builtinSkins(gameRoot, modelName or qc.stem, grpPath=grpPath, fetchOnline=True))
		wantDxp = set()
		for a in archives:
			b = a if isinstance(a, dict) else builtinMap.get(str(a).lower())
			for pattern, target, param in (b or {}).get("rules", ()):
				if target.startswith("dxp:"):
					wantDxp.add(target[4:])
				if param == "camo_skin_tex":
					for tex in texturePaths.getDict().values():
						if fnmatchcase(tex.tex.lower(), pattern):
							wantDxp.add(tex.tex)
					for m in materials:
						if m.diffuse and fnmatchcase(MaterialData.getTexFileName(m.diffuse).lower(), pattern) and m.mask:
							wantDxp.add(MaterialData.getTexFileName(m.mask))
		_cacheBuiltinSkinTextures(gameRoot, wantDxp, modelName or qc.stem)
	rows, changed, reports = [], set(), []
	for index, filename in enumerate(archives, 1):
		builtin = filename if isinstance(filename, dict) else (builtinMap.get(str(filename).lower()) if str(filename).startswith("wt:") else None)
		if builtin is not None:
			skinName = builtin["name"]
			skinManifest = builtin["blk"]
			skinRules = builtin["rules"]
			digest = hashlib.sha256(skinManifest.encode()).hexdigest()[:12]
			archiveCtx = None
		elif str(filename).startswith("wt:"):
			raise ValueError(f"Unknown built-in skin: {filename}")
		else:
			skin = SkinArchive(filename, modelName or qc.stem)
			skinName = skin.name
			skinManifest = skin.manifest
			skinRules = list(skin.ruleSpecs)
			if gameRoot and any(param == "camo_skin_tex" for _, _, param in skinRules):
				wantDxp = set()
				for pattern, _, param in skinRules:
					if param != "camo_skin_tex":
						continue
					for tex in texturePaths.getDict().values():
						if fnmatchcase(tex.tex.lower(), pattern):
							wantDxp.add(tex.tex)
					for m in materials:
						if m.diffuse and fnmatchcase(MaterialData.getTexFileName(m.diffuse).lower(), pattern) and m.mask:
							wantDxp.add(MaterialData.getTexFileName(m.mask))
				_cacheBuiltinSkinTextures(gameRoot, wantDxp, modelName or qc.stem)
			with skin.path.open('rb') as stream:
				digest = hashlib.file_digest(stream, 'sha256').hexdigest()[:12]
			archiveCtx = skin.path
		namespace = f'skins/{index}_{digest}'
		destination = base / namespace
		destination.mkdir(parents=True, exist_ok=True)
		mapping, camoReplaced, used = {}, set(), set()
		with (zipfile.ZipFile(archiveCtx) if archiveCtx is not None else BytesIO()) as archive:
			for key, tex in texturePaths.getDict().items():
				matches = [(pattern, target, param) for pattern, target, param in skinRules if fnmatchcase(tex.tex.lower(), pattern)]
				if not matches:
					continue
				if len(matches) != 1:
					raise ValueError(f"Ambiguous UserSkin replacement for {tex.tex}")
				pattern, target, param = matches[0]
				mat = next(
					(
						m for m in materials
						if (m.diffuse and MaterialData.getTexFileName(m.diffuse) == tex.tex and ("masked" in m.cls or key == tex.tex))
						or (m.normal and MaterialData.getTexFileName(m.normal) == tex.tex)
					),
					MaterialData(),
				)
				data = archive.read(target) if archiveCtx is not None else _loadBuiltinTarget(gameRoot, target, key)
				if param == "camo_skin_tex":
					with Image.open(BytesIO(data)) as image:
						if image.width * image.height > 8192 * 8192:
							raise ValueError("UserSkin texture exceeds 8192x8192 pixel budget")
						skinImg = image.convert("RGBA")
					if skinImg.getchannel("A").getextrema()[1] == 0:
						used.add((pattern, target))
						continue
					cachedBase = AssetCacher.getCachedAsset(DDSx, tex.tex)
					if cachedBase:
						baseBytes = max(cachedBase, key=lambda d: d.getPixelCnt()).getDDS()
					elif (qc.parent / "textures" / f"{key}.dds").is_file():
						baseBytes = (qc.parent / "textures" / f"{key}.dds").read_bytes()
					else:
						raise ValueError(f"Missing base texture {tex.tex} for camo_skin_tex")
					camoBytes = None
					if mat.mask:
						maskName = MaterialData.getTexFileName(mat.mask)
						maskMatch = next(
							((mp, mt) for mp, mt, mparam in skinRules if mparam != "camo_skin_tex" and fnmatchcase(maskName.lower(), mp)),
							None,
						)
						if maskMatch is not None:
							camoBytes = archive.read(maskMatch[1]) if archiveCtx is not None else _loadBuiltinTarget(gameRoot, maskMatch[1], maskName)
						else:
							cachedCamo = AssetCacher.getCachedAsset(DDSx, maskName)
							if cachedCamo:
								camoBytes = max(cachedCamo, key=lambda d: d.getPixelCnt()).getDDS()
					data = _compositeCamoSkinTex(baseBytes, skinImg, camoBytes, mat.tankCamoExponent() or 0.25)
					camoReplaced.add(f'{tex.texPath}/{key}')
				else:
					with Image.open(BytesIO(data)) as image:
						if image.width * image.height > 8192 * 8192:
							raise ValueError("UserSkin texture exceeds 8192x8192 pixel budget")
						if image.format != 'DDS':
							image.load()
							buf = BytesIO()
							image.save(buf, format='DDS')
							data = buf.getvalue()
					data, _ = mat.convertTex(tex.tex, data, texturePaths, texN=key)
				# Texture names from the model must not become paths supplied by the archive.
				outname = hashlib.sha256(key.encode()).hexdigest()[:16]
				dds = destination / (outname + '.dds')
				dds.write_bytes(data)
				from util.vtf import buildVtfCmdArgs
				vtfArgs = buildVtfCmdArgs(str(converter), str(dds), str(destination), vtfFormat = vtfFormat, texType = tex.texType)
				subprocess.run(vtfArgs, check=True)
				vtf = destination / (outname + '.vtf')
				if not vtf.is_file():
					raise ValueError(f"VTFCmd did not produce {vtf}")
				dds.unlink()
				mapping[f'{tex.texPath}/{key}'] = f'{cd[1]}/{namespace}/{outname}'
				used.add((pattern, target))
		row = {}
		for name, vmt in originals.items():
			new = vmt
			stripDetail = False
			for old, replacement in mapping.items():
				if '"' + old + '"' in new:
					new = new.replace('"' + old + '"', '"' + replacement + '"')
					if old in camoReplaced:
						stripDetail = True
			if stripDetail:
				new = "\n".join(line for line in new.splitlines() if not line.lstrip().lower().startswith("$detail"))
			if new != vmt:
				(base / namespace / (name + '.vmt')).write_text(new)
				row[name] = f'{namespace}/{name}'
				changed.add(name)
		if not row:
			raise ValueError(f"{skinName}: no replacements match this model's exported materials")
		rows.append(row)
		reports.append({'skin': index, 'name': skinName, 'blk': skinManifest, 'materials': sorted(row),
			'unused': [pattern for pattern, target, _ in skinRules if (pattern, target) not in used]})
	names = sorted(changed)
	families = [names] + [[row.get(n, n) for n in names] for row in rows]
	group = '\n$texturegroup "skinfamilies"\n{\n' + ''.join('\t{ ' + ' '.join('"' + n + '"' for n in row) + ' }\n' for row in families) + '}\n'
	qc.write_text(text + group)
	(qc.parent / 'source_export/skins.json').write_text(json.dumps(reports, ensure_ascii=False, indent=2), encoding='utf-8')
	return reports
