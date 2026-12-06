"""Generate a Glide (gmod-glide, base_glide_tank) addon around a compiled War Thunder tank model."""
import json
import re
from math import pi, sqrt, isfinite, atan2, degrees, hypot
from os import path, makedirs
from statistics import median
import util.log as log
from util.enums import JET_PLUME_V
from util.vromfs import VROMFS

VERTEX_SCALE = 40 # same as parse.realres

# names absent from a skeleton are ignored by GeomNodeTree.getReducedBones
GLIDE_KEEP_BONES = {
	"bone_turret", "bone_turret_01", "bone_gun", "bone_gun_barrel", "emtr_gun_flame", "emtr_gun_flame_01", "bone_camera_driver",
	"bone_mg_aa_h", "bone_mg_aa_v", # unnumbered roof machine gun mount (e.g. cm_34, leopard_2a7v)
	*(f"bone_mg_aa_{a}_{i:02d}" for a in "hv" for i in range(1, 3)), # numbered roof machine gun mount
	*(f"{s}_{i:02d}" for s in "lr" for i in range(1, 21)),
	*(f"bone_wheel_{s}_{i:02d}" for s in "lr" for i in range(1, 21)),
	# the wheel meshes spin on their own bones: the track is skinned to bone_wheel_*, which only follows the suspension
	*(f"wheel_{s}_{i:02d}" for s in "lr" for i in range(1, 21)),
	*(f"wheel_{s}_{part}" for s in "lr" for part in ("drive", "front", "back", "top")),
	*(f"wheel_{s}_{part}_{i:02d}" for s in "lr" for part in ("drive", "front", "back", "top") for i in range(1, 21)),
}

def tankKeepBones(blk:dict = None):
	"""Return GLIDE_KEEP_BONES augmented with any turret/MG/emitter bones declared in the tank's weapon blocks."""
	bones = set(GLIDE_KEEP_BONES)
	for w in tankAllWeapons(blk or {}, True):
		tur = w.get("turret")
		if isinstance(tur, dict):
			for key in ("head", "gun", "barrel"):
				name = tur.get(key)
				if isinstance(name, str) and name:
					bones.add(name)
	return bones

TRACK_R_SUFFIX = "_r"
GLIDE_KMH = 0.06858 # Glide's speedometer: km/h per unit/s
GLIDE_WEIGHT = 9.0 # Glide spring force per kg of mass at rest (sv_gravity 600 * 0.015 tick), measured in game
# stiff tank suspension: springs sag REST_COMPRESSION under the hull's weight (enough droop to follow bumps
# without leaving half the track airborne) and wheels can rise BUMP_TRAVEL above rest
REST_COMPRESSION = 5.0
# track rolling resistance (fraction of weight) on hard ground at top speed; Glide's is car tyre sized, ~0.1% for a tank
TRACK_ROLLING = 0.05
# Glide applies the front/rear power split twice (share / wheel count * share of torque): with PowerDistribution 0
# the wheels get 0.5 * 0.5 + 0.5 * 0.5 of the engine output, measured in game
GLIDE_POWER_SPLIT = 0.5
BUMP_TRAVEL = 9.0
DEFAULT_DAMPING_PCT = 50.0

def tankSuspension(blk:dict, wheelCount:int = None):
	"""(sagCm, bumpCm, dampingPct) from VehiclePhys.suspension, or defaults when absent."""
	susp = ((blk or {}).get("VehiclePhys") or {}).get("suspension") or {}
	soff = susp.get("suspensionOffsets")
	wheeled = isWheeled(blk)

	if isinstance(soff, (list, tuple)) and len(soff) >= 3:
		s0, s2 = abs(float(soff[0])), abs(float(soff[2]))
		sagCm = min(max(s0 * 100.0, 6.0), 22.0)
		bumpCm = min(max(s2 * 100.0, 14.0), 35.0)
	else:
		sagCm = REST_COMPRESSION / VERTEX_SCALE * 100.0
		bumpCm = BUMP_TRAVEL / VERTEX_SCALE * 100.0

	wc = max(int(wheelCount or (8 if wheeled else 12)), 1)
	comp = float(susp.get("dampeningCompressionRatio") or 0.0)
	relax = float(susp.get("dampeningRelaxationRatio") or 0.0)
	if comp > 0 or relax > 0:
		eff = (0.4 * comp + 0.6 * relax) if (comp > 0 and relax > 0) else max(comp, relax)
		dampingPct = min(max(round(eff * sqrt(wc) * 45.0 + 25.0, 1), 35.0), 85.0)
	else:
		dampingPct = DEFAULT_DAMPING_PCT

	return round(sagCm, 1), round(bumpCm, 1), dampingPct

def tankGearSpeeds(blk:dict):
	"""(maxFwdKmh, maxRevKmh) from WT gearbox kinematics, or (None, None) when incomplete."""
	phys = (blk or {}).get("VehiclePhys") or {}
	eng = phys.get("engine") or {}
	mech = phys.get("mechanics") or {}
	ratios = (mech.get("gearRatios") or {}).get("ratio") or []
	rpm = float(eng.get("maxRPM") or 0)
	rad = float(mech.get("driveGearRadius") or 0)
	dr = float(mech.get("mainGearRatio") or 0) * float(mech.get("sideGearRatio") or 0)

	if rpm <= 0 or rad <= 0 or dr <= 0 or not ratios:
		return None, None

	kmh = lambda r: round(rpm / (r * dr) * (2 * pi * rad) * 0.06, 1)
	pos = [float(r) for r in ratios if float(r) > 0]
	neg = [-float(r) for r in ratios if float(r) < 0]

	return (kmh(min(pos)) if pos else None), (kmh(min(neg)) if neg else None)

def defaultOptions(blk:dict, skeleton = None):
	"""Export options the user can edit, prefilled from the War Thunder vehicle blk."""
	if isAircraft(blk):
		fm = (blk or {}).get("fm") or {}

		return {
			"aircraft": True,
			"helicopter": isHelicopter(blk),
			"mass": aircraftMass(fm),
			"maxSpeed": 2400.0,
			"engineForce": 350.0,
		}

	blk = blk or {}
	phys = blk.get("VehiclePhys", {})
	mech = phys.get("mechanics") or {}
	mass = phys.get("Mass", {}).get("TakeOff", blk.get("mass", 20000))
	wheelCount = len(getWheels(skeleton)) if skeleton is not None else None
	sagCm, _, dampingPct = tankSuspension(blk, wheelCount)
	gearFwd, gearRev = tankGearSpeeds(blk)

	return {
		# WT tanks with neutralGearRatio (e.g. ZTZ-99A, Leopard 2, Abrams) have dual-flow neutral counter-rotation;
		# older clutch_braking / side_final_drive tanks without it pivot around the braked inner track
		"singleFlow": mech.get("neutralGearRatio") is None and mech.get("steerType", "clutch_braking") not in ("differential", "double_differential"),
		"mass": min(float(mass), 50000), # GMod clamps physics mass to 50000
		"maxFwdSpeed": gearFwd if gearFwd is not None else float(blk.get("maxFwdSpeed", 60)),
		"maxRevSpeed": gearRev if gearRev is not None else float(blk.get("maxRevSpeed", 15)),
		"suspensionSag": sagCm,
		"suspensionDamping": dampingPct,
		"upgraded": True,
		"wheeled": isWheeled(blk),
	}

def isWheeled(blk:dict):
	"""Wheeled vehicle (armoured car, wheeled tank destroyer) rather than a tracked tank"""
	return (((blk or {}).get("VehiclePhys") or {}).get("mechanics") or {}).get("tracked") is False

def steering(blk:dict):
	"""{wheel mesh node: (bone it steers with, max deflection in degrees)} from the blk's suspension"""
	susp = ((blk or {}).get("VehiclePhys") or {}).get("suspension") or {}
	nodes = susp.get("steeringNodes") or {}

	return {k: (str(nodes.get(k, "")), float(v)) for k, v in (susp.get("steeringDeflection") or {}).items() if k.startswith("wheel_") and float(v)}

def steeringSpeed(blk:dict):
	"""WT steering deflection speed (rad/s-like response factor) from VehiclePhys.suspension.steeringDeflection."""
	susp = ((blk or {}).get("VehiclePhys") or {}).get("suspension") or {}
	sd = susp.get("steeringDeflection") or {}
	spd = float(sd.get("steeringSpd") or 0.0)
	return spd if spd > 0 else 1.2

def drivenWheels(blk:dict):
	"""Optional {wheel mesh/bone name: bool} from VehiclePhys.suspension.driven, or None when all wheels are driven."""
	susp = ((blk or {}).get("VehiclePhys") or {}).get("suspension") or {}
	driven = susp.get("driven")
	if isinstance(driven, dict) and driven:
		return {str(k): bool(v) for k, v in driven.items()}
	return None

def hiddenNodes(blk:dict, upgraded:bool = True):
	"""Model nodes War Thunder hides for this modification state. Both armor kits are in the model on top of each other,
	so exporting all of them z-fights: `effects` hides the stock parts once a mod is researched, `disableModEffects` the mod parts before."""
	hidden = set()

	for mod in (blk or {}).get("modifications", {}).values():
		nodes = ((mod or {}).get("effects" if upgraded else "disableModEffects") or {}).get("hideNodes", {}).get("node", [])
		hidden.update([nodes] if isinstance(nodes, str) else nodes)

	return hidden

def glideCollisionNodes(names:list[str]):
	"""WT's simple cls_* hulls when present (the *_dm damage parts are too many convex pieces, studiomdl merges them into one hull), never the gun."""
	names = [n for n in names if n.startswith("cls_")] or names

	return {n for n in names if "gun" not in n}

def trackScroll(model, objs):
	"""Signed SMD V change per forward unit along the ground run of a track (0 if unknown)."""
	skeleton = model.skeleton
	faces = []

	for obj in objs:
		bone = skeleton.getNodeByName(obj.name) if skeleton is not None and not obj.skinned else None

		for f in obj.faces:
			faces.append([(*model.getVertex(i, True, bone), *model.getUV(i)) for i in f])

	if not faces:
		return 0.0

	# x is forward, y is up, uv at [3], [4]
	low = min(c[1] for f in faces for c in f)
	high = max(c[1] for f in faces for c in f)
	ratios = []

	for f in faces:
		if max(c[1] for c in f) > low + (high - low) * 0.25:
			continue

		for a, b in ((0, 1), (1, 2), (2, 0)):
			dx = f[b][0] - f[a][0]

			if abs(dx) > 0.5 and abs(f[b][3] - f[a][3]) < 1e-3:
				ratios.append((f[b][4] - f[a][4]) / dx)

	return median(ratios) if ratios else 0.0

def splitTrackMaterials(model):
	"""Rename right track materials (+TRACK_R_SUFFIX) so each side gets its own Source material. Returns {"l"|"r": (materials, vPerUnit)}."""
	tracks = {}

	for side in "lr":
		objs = [o for o in model if o.name.startswith(f"track_{side}")]

		if side == "r":
			for o in objs:
				o.materials = {k:v + TRACK_R_SUFFIX for k, v in o.materials.items()}

		tracks[side] = (sorted({v for o in objs for v in o.materials.values()}), trackScroll(model, objs))

	return tracks

def findGameRoot(assetPath:str):
	"""War Thunder install folder above an asset file, or None."""
	d = path.dirname(path.abspath(assetPath))

	while not path.exists(path.join(d, "aces.vromfs.bin")):
		parent = path.dirname(d)

		if parent == d:
			return None

		d = parent

	return d

def cacheHQTextures(gameRoot:str, textures:list[str]):
	"""Cache the full resolution copies War Thunder keeps in content.hq (and starter *-hq packs in content/base); the export picks the largest cached DDSx per name."""
	from glob import glob
	from parse.material import DDSxTexturePack2
	from util.assetcacher import AssetCacher

	want = {t.split("*")[0] for t in textures or ()}
	found = 0
	packs = (
		glob(path.join(gameRoot or "", "content.hq", "*", "res", "**", "*.dxp.bin"), recursive = True) +
		glob(path.join(gameRoot or "", "content", "base", "res", "**", "*-hq.dxp.bin"), recursive = True)
	) if want else ()

	for f in packs:
		try:
			for tex in DDSxTexturePack2(f).getPackedFiles():
				# re-exports would cache the same copy again
				if tex.name in want and all(c.getPixelCnt() < tex.getPixelCnt() for c in AssetCacher.getCachedAsset(type(tex), tex.name) or ()):
					AssetCacher.cacheAsset(tex)
					found += 1
		except Exception as e: # a broken pack only costs its textures
			log.log(f"Skipping {f}: {e}")

	return found

_GRP_COUNTRY = {"usa": "us", "se": "sw"}

def findTankBlk(assetPath:str, modelName:str):
	"""Walk up from the asset file to the War Thunder root and read the tank blk whose model matches. Returns None if not found.
	Each weapon also gets "weaponBlk" (its gamedata blk) when readable."""
	d = findGameRoot(assetPath)

	if d is None:
		return None

	vfs = VROMFS(path.join(d, "aces.vromfs.bin"))
	low = modelName.lower()
	compact = low.replace("_", "")
	stem = path.splitext(path.basename(assetPath))[0].lower()
	country = _GRP_COUNTRY.get(stem.split("_", 1)[0], stem.split("_", 1)[0]) if "_" in stem else ""

	tankBlks = [f for f in vfs.files if f.startswith("gamedata/units/tankmodels/") and f.count("/") == 3 and f.endswith(".blk")]

	# check exact suffix, then substring (e.g. us_m1a2_sep3_abrams.blk -> m1a2_sep3), then full scan; prefer matching country
	def rank(f):
		base = f.rsplit("/", 1)[-1][:-4]
		if base == low or base.endswith(f"_{low}"):
			tier = 0
		elif low in base or compact in base.replace("_", ""):
			tier = 1
		else:
			tier = 2
		return (tier, base == "aaa_dummy", not (country and base.startswith(f"{country}_")), base)

	for f in sorted(tankBlks, key = rank):
		try:
			blk = vfs.readBlk(f)
		except Exception:
			continue

		if str(blk.get("model", "")).lower() == low:
			for w in tankAllWeapons(blk):
				try:
					w["weaponBlk"] = vfs.readBlk(str(w.get("blk", "")).lower())
				except Exception:
					pass

			return blk

	return None

def gamePos(node):
	# WT is Y-up with +z left; Source is Z-up with +y left
	return (node.wtm[0][3] * VERTEX_SCALE, node.wtm[2][3] * VERTEX_SCALE, node.wtm[1][3] * VERTEX_SCALE)

def tankMassCenter(blk:dict, skeleton = None):
	"""Source-space (x, y, z) center of mass from VehiclePhys.Mass.CenterOfGravity (or road-wheel midpoint fallback).
	Clamps CoG safely inside the wheel support polygon and caps CoG height so vehicles without CenterOfGravityClampY
	(e.g. tall 8x8 IFVs) remain physically stable rather than top-heavy."""
	mass = ((blk or {}).get("VehiclePhys") or {}).get("Mass") or {}
	cog = mass.get("CenterOfGravity")
	wheels = getWheels(skeleton) if skeleton is not None else ()

	if isinstance(cog, (list, tuple)) and len(cog) >= 3:
		x, y, z = float(cog[0]), float(cog[1]), float(cog[2])
		clampY = mass.get("CenterOfGravityClampY")

		if isinstance(clampY, (list, tuple)) and len(clampY) >= 2:
			y = min(max(y, float(clampY[0])), float(clampY[1]))

		if all(isfinite(v) for v in (x, y, z)):
			sx, sy, sz = x * VERTEX_SCALE, z * VERTEX_SCALE, y * VERTEX_SCALE

			if wheels:
				xs = [w[1][0] for w in wheels]
				ys = [w[1][1] for w in wheels]
				zs = [w[1][2] for w in wheels]
				spanX = max(xs) - min(xs)
				trackW = max(ys) - min(ys)
				avgZ = sum(zs) / len(zs)

				if spanX > 10.0:
					sx = min(max(sx, min(xs) + 0.15 * spanX), max(xs) - 0.15 * spanX)

				maxZ = max(avgZ * 1.15, trackW * (0.38 if isWheeled(blk) else 0.45))
				minZ = max(avgZ * 0.45, 8.0)
				sz = min(max(sz, minZ), maxZ)

			return (sx, sy, sz)

	if wheels:
		return (sum(w[1][0] for w in wheels) / len(wheels), 0.0, max(wheels[0][1][2], 5.0))

	return None

def wheelLoadFactors(wheels:list, massCenter):
	"""Static equilibrium load share per wheel (mean 1.0) so off-center CoG sits level at rest instead of nose-diving or squatting."""
	n = len(wheels)
	if n == 0:
		return []
	if massCenter is None or n < 2:
		return [1.0] * n

	xs = [w[1][0] for w in wheels]
	ys = [w[1][1] for w in wheels]
	meanX = sum(xs) / n
	meanY = sum(ys) / n
	sxx = sum((x - meanX) ** 2 for x in xs)
	syy = sum((y - meanY) ** 2 for y in ys)
	dx = massCenter[0] - meanX
	dy = massCenter[1] - meanY

	factors = []
	for x, y in zip(xs, ys):
		f = 1.0
		if sxx > 1.0:
			f += n * dx * (x - meanX) / sxx
		if syy > 1.0:
			f += n * dy * (y - meanY) / syy
		factors.append(min(max(f, 0.35), 2.25))

	total = sum(factors)
	if total > 0:
		scale = n / total
		factors = [round(f * scale, 4) for f in factors]
	return factors

def vec(p):
	return f"Vector({p[0]:.1f}, {p[1]:.1f}, {p[2]:.1f})"

def weapons(blk:dict):
	w = (blk or {}).get("commonWeapons", {}).get("Weapon")

	return [x for x in (w if isinstance(w, list) else [w]) if isinstance(x, dict)]

def tankAllWeapons(blk:dict, upgraded:bool = True):
	"""Base weapons plus modification-provided weapons (such as smoke grenade launchers)."""
	out = list(weapons(blk))
	if upgraded:
		for mod in ((blk or {}).get("modifications") or {}).values():
			if isinstance(mod, dict):
				mw = ((mod.get("effects") or {}).get("commonWeapons") or {}).get("Weapon")
				out.extend(x for x in (mw if isinstance(mw, list) else [mw]) if isinstance(x, dict))
	return out

def tankSmokeWeapon(blk:dict, upgraded:bool = True):
	"""First ejection-type smoke grenade launcher (excludes rear drop-off smoke barrels/candles)."""
	for w in tankAllWeapons(blk, upgraded):
		if w.get("triggerGroup") != "smoke":
			continue
		wb = w.get("weaponBlk") or {}
		rocket = wb.get("rocket") or {}
		mesh = wb.get("mesh")
		if rocket.get("bulletType") != "smoke_grenade_tank" or not isinstance(mesh, str) or not mesh:
			continue
		if "smoke_barrel" in mesh or mesh == "smoke_generator_no8":
			continue
		if float(rocket.get("startSpeed", 0) or 0) < 5.0:
			continue
		return w
	return None

def findTankSmoke(blk:dict, skeleton, upgraded:bool = True):
	"""Resolve ejection smoke grenade launcher geometry, emitters and flight/smoke parameters."""
	w = tankSmokeWeapon(blk, upgraded)
	if w is None or skeleton is None:
		return None
	bounds, fmt = w.get("emitterGenRange"), w.get("emitterGenFmt")
	if isinstance(bounds, (list, tuple)) and len(bounds) == 2 and isinstance(fmt, str):
		names = [fmt % i for i in range(int(bounds[0]), int(bounds[1]) + 1)]
	elif isinstance(w.get("emitter"), str):
		names = [w["emitter"]]
	else:
		return None
	nodes = [n for name in names if (n := skeleton.getNodeByName(name)) is not None]
	if not nodes:
		return None

	turret = skeleton.getNodeByName("bone_turret")
	turretPos = gamePos(turret) if turret is not None else (0.0, 0.0, 0.0)
	emitters = []
	for emtr in nodes:
		bone = emtr.parent
		while bone is not None and bone.name not in GLIDE_KEEP_BONES:
			bone = bone.parent
		boneName = bone.name if bone is not None and bone.name in GLIDE_KEEP_BONES else "_ROOT"
		isTurret = boneName == "bone_turret"
		pos = gamePos(emtr)
		if isTurret:
			pos = [a - b for a, b in zip(pos, turretPos)]
		dx, dy, dz = emtr.wtm[0][0], emtr.wtm[2][0], emtr.wtm[1][0]
		norm = sqrt(dx * dx + dy * dy + dz * dz) or 1.0
		emitters.append({
			"name": emtr.name,
			"bone": boneName,
			"turret": isTurret,
			"pos": pos,
			"dir": (dx / norm, dy / norm, dz / norm),
		})

	wb = w["weaponBlk"]
	rocket = wb["rocket"]
	rawMaxDist = rocket.get("maxDistance", 0.0)
	if isinstance(rawMaxDist, (list, tuple)):
		rawMaxDist = next((float(v) for v in rawMaxDist if float(v) > 0), 0.0)
	maxDistM = float(rawMaxDist or 0.0)
	startSpeedM = max(float(rocket.get("startSpeed", 12.0) or 12.0), float(rocket.get("endSpeed", 12.0) or 12.0))
	activateTime = max(0.2, float(rocket.get("smokeActivateTime", 2.0) or 2.0))
	explosionEffect = str(rocket.get("explosionEffect") or "")
	airburst = (0.0 < maxDistM < 100.0) or ("smoke" in explosionEffect.lower() and "explosion" in explosionEffect.lower())
	burstDistance = maxDistM * VERTEX_SCALE if 0.0 < maxDistM < 100.0 else 0.0
	if airburst:
		burstTime = min(maxDistM / max(startSpeedM, 1.0), activateTime) if 0.0 < maxDistM < 100.0 else min(0.85, activateTime)
		burstTime = max(0.25, round(burstTime, 3))
	else:
		burstTime = activateTime
	return {
		"weapon": w,
		"mesh": wb["mesh"],
		"emitters": emitters,
		"salvo": max(1, int(w.get("salvo", 2) or 2)),
		"salvoDelay": max(0.1, float(w.get("salvoDelay", 0.5) or 0.5)),
		"reloadTime": max(1.0, float(wb.get("reloadTime", 8.0) or 8.0)),
		"speed": startSpeedM * VERTEX_SCALE,
		"activateTime": activateTime,
		"burstTime": burstTime,
		"burstDistance": round(burstDistance, 1),
		"airburst": airburst,
		"smokeTime": max(2.0, float(rocket.get("smokeTime", 20.0) or 20.0)),
		"smokeRadius": max(40.0, float(rocket.get("smokeShellRad", 9.0) or 9.0) * VERTEX_SCALE),
	}

def _loadTankAuxDynModel(gameRoot:str, meshName:str, label:str = "auxiliary model"):
	"""Load a WT ground-vehicle auxiliary DynModel (smoke grenade, tank shell, etc.) from tanks.grp and cache its textures."""
	from pathlib import Path
	from parse.gameres import GameResourcePack, GameResDesc
	from parse.material import DDSx, DDSxTexturePack2, MaterialData
	from parse.realres import DynModel, GeomNodeTree
	from util.assetcacher import AssetCacher

	res = Path(gameRoot) / "content/base/res"
	desc = GameResDesc(str(res / "dynModelDesc.bin"))
	desc.loadDataBlock()
	AssetCacher.appendGameResDesc(desc)

	model = None
	packs = [res / "tanks/tanks.grp"] + sorted(p for p in res.rglob("*.grp") if p != res / "tanks/tanks.grp")
	for grpPath in packs:
		if not grpPath.is_file():
			continue
		pack = GameResourcePack(str(grpPath))
		assets = pack.getPackedFiles()
		wanted = next((a for a in assets if isinstance(a, DynModel) and a.name == meshName), None)
		if wanted is None:
			continue
		for asset in assets:
			if isinstance(asset, GeomNodeTree):
				AssetCacher.cacheAsset(asset)
		model = wanted.getModel(0)
		break
	if model is None:
		raise ValueError(f"Missing WT {label}: {meshName}")

	textures = {t for mat in (model.materials or ()) for t in mat.textures}
	missing = {MaterialData.getTexFileName(t) for t in textures if not AssetCacher.getCachedAsset(DDSx, MaterialData.getTexFileName(t))}
	gmPack = res / "tanks/gm.dxp.bin"
	if missing and gmPack.is_file():
		for tex in DDSxTexturePack2(str(gmPack)).getPackedFiles():
			if tex.name in missing:
				AssetCacher.cacheAsset(tex)
				missing.remove(tex.name)
	if missing:
		from util.wtloadout import cacheTextures
		cacheTextures(gameRoot, [model])
	else:
		cacheHQTextures(gameRoot, textures)
	return model

def loadSmokeGrenade(gameRoot:str, meshName:str):
	"""Load a WT smoke grenade DynModel from tanks.grp (fallback: any res/*.grp) and cache its textures."""
	return _loadTankAuxDynModel(gameRoot, meshName, "smoke grenade model")

SHELL_MODEL_ALIASES = {
	"tank_bullet_he": "tank_shell_he",
	"tank_bullet_heat": "tank_shell_heat",
	"tank_bullet_shrapnel": "tank_shell_shrapnel",
	"tank_bullet_ball": "tank_shell_ap",
}

def resolveShellMesh(bullet:dict, calMm:float = 0.0):
	"""Map a WT bullet block's modelName / bulletType to a native tank_shell_* / ac_* DynModel name."""
	if not isinstance(bullet, dict):
		return "tank_shell_ap"

	rawModel = bullet.get("modelName")
	if isinstance(rawModel, list):
		rawModel = next((m for m in rawModel if isinstance(m, str) and m), None)
	if isinstance(rawModel, str) and rawModel:
		return SHELL_MODEL_ALIASES.get(rawModel, rawModel)

	btype = str(bullet.get("bulletType") or "").lower()
	isAc = 0.0 < calMm <= 45.0
	if "apds_fs" in btype or "apfsds" in btype:
		return "ac_apdsfs" if isAc else "tank_shell_apdsfs_long"
	if "apds" in btype:
		return "ac_apds" if isAc else "tank_shell_apds"
	if "heat_fs" in btype or "heat_mp" in btype:
		return "tank_shell_heat_fs_w"
	if "heat" in btype:
		return "tank_shell_heat"
	if "hesh" in btype:
		return "tank_shell_hesh"
	if "apcr" in btype:
		return "tank_shell_apcr"
	if "apcbc" in btype:
		return "tank_shell_apcbc"
	if "apbc" in btype:
		return "tank_shell_apbc"
	if "he_vt" in btype or "he_frag_radio" in btype:
		return "ac_he_vt" if isAc else "tank_shell_he_vt"
	if "he_tf" in btype or "he_frag_dist" in btype:
		return "tank_shell_he_tf"
	if "he_frag_fs" in btype:
		return "tank_shell_he_fs"
	if btype.startswith("he"):
		return "ac_he" if isAc else "tank_shell_he"
	return "ac_ap" if isAc else "tank_shell_ap"

def primaryBullet(weapon:dict, upgraded:bool = True):
	"""Select the active primary bullet block from a tank cannon weaponBlk (prefers APFSDS mod when upgraded=True)."""
	wb = (weapon or {}).get("weaponBlk") or {}
	base = wb.get("bullet")
	if isinstance(base, list):
		base = next((b for b in base if isinstance(b, dict)), None)

	if upgraded:
		bestApfsds = None
		for k, v in wb.items():
			if not isinstance(v, dict) or k == "bullet":
				continue
			cand = v.get("bullet")
			if isinstance(cand, list):
				cand = next((b for b in cand if isinstance(b, dict)), None)
			if isinstance(cand, dict) and "apds_fs" in str(cand.get("bulletType") or "").lower():
				if bestApfsds is None or float(cand.get("speed") or 0) > float(bestApfsds.get("speed") or 0):
					bestApfsds = cand
		if bestApfsds is not None:
			return bestApfsds

	return base if isinstance(base, dict) else {}

def resolveBulletIcon(bullet:dict) -> str:
	"""Map a WT bullet block's iconType / bulletType to a ui/atlases.vromfs.bin gameuiskin/*.avif icon key."""
	if not isinstance(bullet, dict):
		return "ap_tank"

	rawIcon = str(bullet.get("iconType") or "").strip().lower()
	if rawIcon:
		return rawIcon.replace(".avif", "").replace(".svg", "").split("/")[-1]

	btype = str(bullet.get("bulletType") or "").lower()
	if "apds_fs" in btype or "apfsds" in btype:
		return "apdsfs_tank"
	if "apds" in btype:
		return "apds_tank"
	if "heat_fs" in btype or "heat_mp" in btype:
		return "heat_fs_tank"
	if "heat" in btype:
		return "heat_tank"
	if "hesh" in btype:
		return "hesh_tank"
	if "atgm" in btype:
		return "atgm"
	if "smoke" in btype:
		return "smoke_tank"
	if "shrapnel" in btype:
		return "shrapnel_dist_fuse_tank" if "dist" in btype else "shrapnel_tank"
	if "he_frag_base" in btype:
		return "he_frag_base_fuse_tank"
	if btype.startswith("he"):
		return "he_frag_tank"
	if "apcr" in btype:
		return "apcr_tank"
	if "aphebc" in btype:
		return "aphebc_tank"
	if "aphe" in btype:
		return "aphe_tank"
	if "apcbc" in btype:
		return "apcbc_tank"
	if "apbc" in btype:
		return "apbc_tank"
	if "apc" in btype:
		return "apc_tank"
	if "sapbc" in btype:
		return "sapbc_tank"
	if "sap" in btype:
		return "sap_tank"
	return "ap_tank"


def _shellTypeTag(btype:str) -> str:
	bt = (btype or "").lower()
	if "apds_fs" in bt or "apfsds" in bt:
		return "APDS-FS"
	if "apds" in bt:
		return "APDS"
	if "heat_mp" in bt:
		return "HEAT-MP"
	if "heat_fs" in bt:
		return "HEAT-FS"
	if "heat" in bt:
		return "HEAT"
	if "hesh" in bt:
		return "HESH"
	if "he_frag_radio" in bt or "he_vt" in bt:
		return "HE-VT"
	if "he_frag_dist" in bt or "he_tf" in bt:
		return "HE-TF"
	if "he_frag_fs" in bt:
		return "HE-FS"
	if "he_i_t" in bt:
		return "HEI-T"
	if "he_or" in bt:
		return "HE-OR"
	if bt.startswith("he"):
		return "HE"
	if "apcr" in bt:
		return "APCR"
	if "aphebc" in bt:
		return "APHEBC"
	if "aphe" in bt:
		return "APHE"
	if "apcbc" in bt:
		return "APCBC"
	if "apbc" in bt:
		return "APBC"
	if "apc" in bt:
		return "APC"
	if "smoke" in bt:
		return "Smoke"
	if "shrapnel" in bt:
		return "Shrapnel"
	return "AP"


def _shellRoleBucket(btype:str) -> str:
	bt = (btype or "").lower()
	if "apds_fs" in bt or "apfsds" in bt or "apds" in bt or "apcr" in bt:
		return "sabot"
	if "heat" in bt:
		return "heat"
	if "hesh" in bt:
		return "hesh"
	if "he_vt" in bt or "radio_fuse" in bt or "dist_fuse" in bt or "he_tf" in bt:
		return "he_fuze"
	if bt.startswith("he"):
		return "he"
	if "smoke" in bt:
		return "smoke"
	return "ap"


def formatShellName(bullet:dict, calMm:float = 0.0) -> str:
	"""Format a WT bulletName + bulletType into a clean HUD weapon label (e.g. 'MK258 (APDS-FS)')."""
	raw = str((bullet or {}).get("bulletName") or "").strip()
	tag = _shellTypeTag(str((bullet or {}).get("bulletType") or ""))
	if not raw:
		return f"{calMm:.0f}mm {tag}" if calMm > 0 else tag

	# Strip leading caliber prefix like "30mm_" or "125mm_"
	cleaned = re.sub(r"^\d+(?:[._]\d+)?mm[_\-\s]*", "", raw, flags = re.I)
	# Normalize "mk_266" -> "MK266", "dm_11" -> "DM11", "dtc10_125" -> "DTC10-125"
	cleaned = re.sub(r"\b(mk|dm|bm|of|bk|br|pb|ap|he|m)_(\d+)", r"\1\2", cleaned, flags = re.I)
	cleaned = cleaned.replace("_", "-").strip("-").upper()
	if not cleaned:
		return f"{calMm:.0f}mm {tag}" if calMm > 0 else tag
	return f"{cleaned} ({tag})"


def _buildShellEntry(w:dict, wb:dict, bullet:dict, blk:dict, options:dict = None, key:str = "default") -> dict:
	rawCal = float(bullet.get("caliber") or 0.0)
	calMm = rawCal * 1000.0 if 0.0 < rawCal < 1.0 else (rawCal if rawCal >= 1.0 else caliber(w))
	if calMm <= 0.0:
		calMm = 105.0

	shotFreq = float(w.get("shotFreq") or wb.get("shotFreq") or 0.5)
	fireDelay = 1.0 / max(shotFreq, 0.05)
	cartridge = int(wb.get("bulletsCartridge") or 0)
	isAutocannon = shotFreq >= 1.0 and cartridge > 1
	maxAmmo = cartridge if isAutocannon else 0
	reloadDelay = max(1.0, float(wb.get("reloadTime") or 8.0)) if isAutocannon else 0.0

	speedMs = float(bullet.get("speed") or 900.0)
	speed = min(max(speedMs * VERTEX_SCALE, 4000.0), 45000.0)
	gravity = 9.81 * VERTEX_SCALE
	shellMass = float(bullet.get("mass") or max(0.00018 * (calMm ** 2.3), 0.15))
	explosiveMass = float(bullet.get("explosiveMass") or 0.0)

	btype = str(bullet.get("bulletType") or "").lower()
	isKinetic = explosiveMass <= 0.001 and not any(k in btype for k in ("he", "heat", "hesh", "shrapnel", "smoke", "atgm", "missile"))
	isSmallBlast = (not isKinetic) and (explosiveMass < 0.5 or calMm <= 45.0)
	impactScale = min(max(calMm / 60.0, 0.5), 2.5)

	if calMm <= 45.0:
		damage = min(max(round(calMm * 3.0 + explosiveMass * 400.0), 45), 220)
		blastRadius = 0 if isKinetic else min(max(round(calMm * 2.5 + explosiveMass * 800.0), 50), 180)
	else:
		damage = min(max(round(200.0 + calMm * 3.0 + explosiveMass * 60.0), 320), 950)
		blastRadius = 0 if isKinetic else min(max(round(140.0 + calMm * 1.2 + explosiveMass * 35.0), 180), 480)

	phys = (blk or {}).get("VehiclePhys") or {}
	wtMass = float((phys.get("Mass") or {}).get("TakeOff") or (blk or {}).get("mass") or (options or {}).get("mass") or 30000.0)
	# Include propellant gas impulse alongside projectile momentum so sub-caliber APFSDS still feels punchy
	effMass = shellMass + 0.0004 * (calMm ** 2)
	recoilForce = min(max(effMass * speedMs / max(wtMass, 5000.0) * VERTEX_SCALE * 2.2, 2.0), 90.0)

	rawRecoil = float(w.get("recoilOffset") or 0.0)
	barrelRecoil = min(max(rawRecoil * VERTEX_SCALE if rawRecoil > 0 else calMm * 0.10, 1.5), 18.0)
	muzzleScale = min(max(calMm / 105.0, 0.35), 1.5)
	viewPunch = min(max(recoilForce / 140.0, 0.04), 0.35)

	if "apds_fs" in btype or "apds" in btype:
		smokeColor = (210, 210, 200)
	elif "heat" in btype:
		smokeColor = (210, 145, 70)
	elif btype.startswith("he"):
		smokeColor = (140, 130, 120)
	else:
		smokeColor = (120, 120, 120)

	return {
		"key": key,
		"name": formatShellName(bullet, calMm),
		"icon": resolveBulletIcon(bullet),
		"mesh": resolveShellMesh(bullet, calMm),
		"bulletType": btype,
		"isKinetic": isKinetic,
		"isSmallBlast": isSmallBlast,
		"impactScale": round(impactScale, 2),
		"caliberMm": round(calMm, 1),
		"fireDelay": round(fireDelay, 3),
		"isAutocannon": isAutocannon,
		"maxAmmo": maxAmmo,
		"reloadDelay": round(reloadDelay, 1),
		"speed": round(speed, 1),
		"gravity": round(gravity, 1),
		"damage": int(damage),
		"blastRadius": int(blastRadius),
		"recoilForce": round(recoilForce, 1),
		"barrelRecoil": round(barrelRecoil, 2),
		"muzzleScale": round(muzzleScale, 2),
		"viewPunch": round(viewPunch, 3),
		"smokeColor": smokeColor,
	}


def tankAmmoTypes(blk:dict, options:dict = None, upgraded:bool = True, maxTypes:int = 4) -> list[dict]:
	"""Extract distinct selectable WT main cannon ammo types (e.g. CM34 MK258 APDS-FS + MK266 HEI-T)."""
	w = firstWeapon(blk)
	wb = w.get("weaponBlk") or {}
	mods = set(((blk or {}).get("modifications") or {}).keys())

	candidates = []

	def pickBullet(val):
		if isinstance(val, list):
			return next((b for b in val if isinstance(b, dict)), None)
		return val if isinstance(val, dict) else None

	baseBullet = pickBullet(wb.get("bullet"))
	if baseBullet:
		candidates.append(("bullet", baseBullet, False))

	if upgraded:
		for k, v in wb.items():
			if not isinstance(v, dict) or k == "bullet":
				continue
			# Only include ammo sets unlocked by this vehicle's modifications (or all sets if blk has no modifications block)
			if mods and (k not in mods) and (f"{k}_ammo_pack" not in mods):
				continue
			cand = pickBullet(v.get("bullet"))
			if not isinstance(cand, dict):
				continue
			btype = str(cand.get("bulletType") or "").lower()
			if not cand.get("speed") or "practice" in btype or "atgm" in btype or "missile" in btype:
				continue
			candidates.append((k, cand, True))

	if not candidates:
		return [_buildShellEntry(w, wb, {}, blk, options, key = "default")]

	# Keep the best round per distinct tactical role (preferring upgraded rounds, APFSDS over APDS, higher speed/filler)
	bestByBucket = {}
	bucketOrder = []

	def score(entry):
		_, b, isMod = entry
		bt = str(b.get("bulletType") or "").lower()
		s = 10000.0 if isMod else 0.0
		if "apds_fs" in bt:
			s += 5000.0
		spd = float(b.get("speed") or 0.0)
		massB = float(b.get("mass") or 1.0)
		s += spd + massB * spd * 0.15 + float(b.get("explosiveMass") or 0.0) * 500.0
		return s

	for cand in candidates:
		btype = str(cand[1].get("bulletType") or "").lower()
		if "practice" in btype:
			continue
		bucket = _shellRoleBucket(btype)
		if bucket not in bestByBucket:
			bestByBucket[bucket] = cand
			bucketOrder.append(bucket)
		elif score(cand) > score(bestByBucket[bucket]):
			bestByBucket[bucket] = cand

	if not bestByBucket:
		return [_buildShellEntry(w, wb, baseBullet or {}, blk, options, key = "bullet")]

	# Prefer primary kinetic/sabot first, then HEAT, then HE/HE-fuze, then AP/other
	priority = {"sabot": 0, "ap": 1, "heat": 2, "hesh": 3, "he": 4, "he_fuze": 5, "smoke": 6}
	orderedBuckets = sorted(bucketOrder, key = lambda bk: (priority.get(bk, 9), bucketOrder.index(bk)))
	out = []
	seenNames = set()
	for bk in orderedBuckets:
		k, b, _ = bestByBucket[bk]
		entry = _buildShellEntry(w, wb, b, blk, options, key = k)
		if entry["name"] in seenNames:
			continue
		seenNames.add(entry["name"])
		out.append(entry)
		if len(out) >= maxTypes:
			break
	return out or [_buildShellEntry(w, wb, baseBullet or {}, blk, options, key = "bullet")]


def exportWeaponIcons(gameRoot:str, addonDir:str, iconKeys:list[str], vtfCmd:str = None) -> dict[str, str]:
	"""Extract WT gameuiskin/*.avif icons from ui/atlases.vromfs.bin, pad to 128x128 RGBA, and convert to VTF+VMT."""
	if not gameRoot or not iconKeys:
		return {}
	atlasPath = path.join(gameRoot, "ui", "atlases.vromfs.bin")
	if not path.isfile(atlasPath):
		return {}

	from io import BytesIO
	import tempfile
	from PIL import Image
	from util.vtf import detectVtfCmd, convertImageToVtf

	vtfBin = detectVtfCmd(vtfCmd or "")
	if not path.isfile(vtfBin):
		return {}

	try:
		archive = VROMFS(atlasPath)
	except Exception as e:
		log.log(f"WT UI icon archive unreadable: {e}", 2)
		return {}

	matDir = path.join(addonDir, "materials", "wt_icons")
	exported = {}
	uniqueKeys = []
	for k in iconKeys:
		clean = re.sub(r"[^a-z0-9_]", "_", str(k or "").lower()).strip("_")
		if clean and clean not in uniqueKeys:
			uniqueKeys.append(clean)

	with tempfile.TemporaryDirectory() as tmpDir:
		for key in uniqueKeys:
			arcEntry = f"gameuiskin/{key}.avif"
			if arcEntry not in archive.files:
				continue
			try:
				raw = archive.read(arcEntry)
				with Image.open(BytesIO(raw)) as im:
					rgba = im.convert("RGBA")
					rgba.thumbnail((112, 112), Image.LANCZOS)
					canvas = Image.new("RGBA", (128, 128), (0, 0, 0, 0))
					canvas.paste(rgba, ((128 - rgba.width) // 2, (128 - rgba.height) // 2), rgba)
				makedirs(matDir, exist_ok = True)
				pngPath = path.join(tmpDir, f"{key}.png")
				canvas.save(pngPath)
				convertImageToVtf(vtfBin, pngPath, matDir, uiIcon = True)
				vmtPath = path.join(matDir, f"{key}.vmt")
				with open(vmtPath, "w", encoding = "utf-8") as f:
					f.write(
						'"UnlitGeneric"\n'
						'{\n'
						f'\t"$basetexture" "wt_icons/{key}"\n'
						'\t"$translucent" 1\n'
						'\t"$vertexcolor" 1\n'
						'\t"$vertexalpha" 1\n'
						'\t"$nolod" 1\n'
						'\t"$ignorez" 1\n'
						'}\n'
					)
				exported[key] = f"wt_icons/{key}"
			except Exception as e:
				log.log(f"Skipping WT weapon icon {key}: {e}", 2)
	return exported


def tankCannonStats(blk:dict, options:dict = None, upgraded:bool = True):
	"""Extract universal WT main cannon ballistics, blast, recoil, and shell model metadata (primary round)."""
	return tankAmmoTypes(blk, options = options, upgraded = upgraded)[0]

def prepareTankShell(blk:dict, model, gameRoot:str, upgraded:bool = True):
	"""Load WT cannon shell DynModel(s) for all selectable ammo types and attach their renamed materials."""
	from copy import deepcopy
	if not gameRoot or not blk:
		return None
	ammoList = tankAmmoTypes(blk, upgraded = upgraded)
	stats = dict(ammoList[0])
	meshModels = {}
	matMap = {}
	clonedMats = []
	seenMats = set()

	for entry in ammoList:
		meshName = entry["mesh"]
		if meshName in meshModels:
			continue
		try:
			shellModel = _loadTankAuxDynModel(gameRoot, meshName, "tank shell model")
		except Exception as e:
			if not meshModels:
				raise
			log.log(f"Secondary shell model {meshName} skipped: {e}", 2)
			continue
		meshModels[meshName] = shellModel
		for mat in (shellModel.materials or ()):
			old = mat.getName()
			new = f"shell_{old}" if not old.startswith("shell_") else old
			matMap[old] = new
			if new not in seenMats:
				m = deepcopy(mat)
				m.setName(new)
				clonedMats.append(m)
				seenMats.add(new)

	if clonedMats:
		model.appendMaterials(clonedMats)
	primaryMesh = stats["mesh"]
	stats["shellModel"] = meshModels[primaryMesh]
	stats["shellModels"] = meshModels
	stats["ammoTypes"] = ammoList
	stats["matMap"] = matMap
	return stats

def _compileSingleShellMesh(qcPath, baseModel:str, cdMat:str, shellName:str, mdlPath:str, src, matMap:dict, calMm:float):
	"""Compile one WT shell DynModel into an oriented +X-forward SMD/QC pair."""
	from parse.realres import Model

	allVerts = []
	for o in src:
		b = src.skeleton.getNodeByName(o.name) if src.skeleton and not o.skinned else None
		for face in o.faces:
			for v in face:
				allVerts.append(src.getVertex(v, scale = False, parentBone = b))
	if not allVerts:
		raise ValueError(f"Empty WT shell model: {shellName}")

	spans = [max(v[i] for v in allVerts) - min(v[i] for v in allVerts) for i in range(3)]
	majorAxis = spans.index(max(spans))
	# Scale shell to true caliber in METERS (outModel.getSMD() applies VERTEX_SCALE once when writing SMD)
	calM = max(float(calMm or 105.0) / 1000.0, 0.020)
	minorSpan = max(min(s for i, s in enumerate(spans) if i != majorAxis), 1e-4)
	scaleFactor = calM / minorSpan
	center = [(max(v[i] for v in allVerts) + min(v[i] for v in allVerts)) * 0.5 for i in range(3)]
	# Check tapered nose end along majorAxis so the pointed tip always faces +X
	majLo = min(v[majorAxis] for v in allVerts)
	majHi = max(v[majorAxis] for v in allVerts)
	majSpan = max(majHi - majLo, 1e-4)
	otherAxes = [i for i in range(3) if i != majorAxis]
	radAt = lambda v: sqrt((v[otherAxes[0]] - center[otherAxes[0]]) ** 2 + (v[otherAxes[1]] - center[otherAxes[1]]) ** 2)
	rLo = max((radAt(v) for v in allVerts if v[majorAxis] <= majLo + 0.15 * majSpan), default = 0.0)
	rHi = max((radAt(v) for v in allVerts if v[majorAxis] >= majHi - 0.15 * majSpan), default = 0.0)
	noseSign = -1.0 if rHi > rLo * 1.15 else 1.0

	def orient(pt):
		px, py, pz = (pt[0] - center[0]) * scaleFactor, (pt[1] - center[1]) * scaleFactor, (pt[2] - center[2]) * scaleFactor
		if majorAxis == 1:
			ox, oy, oz = py, -px, pz
		elif majorAxis == 2:
			ox, oy, oz = pz, py, -px
		else:
			ox, oy, oz = px, py, pz
		return (ox * noseSign, oy, oz * noseSign)

	outModel = Model(shellName)
	for o in src:
		b = src.skeleton.getNodeByName(o.name) if src.skeleton and not o.skinned else None
		obj = outModel.newObject(o.name)
		for start, mat in o.materials.items():
			obj.appendMaterial(matMap.get(mat, mat), start)
		idxMap = {}
		for face in o.faces:
			for v in face:
				if v not in idxMap:
					idxMap[v] = outModel.vertCnt
					rawPt = src.getVertex(v, scale = False, parentBone = b)
					outModel.appendVerts([orient(rawPt)], [src.getUV(v)], scale = False)
			obj.appendFace(tuple(idxMap[v] for v in face))

	smdText = "version 1\nnodes\n0 \"root\" -1\nend\nskeleton\ntime 0\n0 0 0 0 0 0 0\nend\n" + "\n".join(s.getString() for s in outModel.getSMD(dontSplit = True))
	(qcPath.parent / f"{shellName}.smd").write_text(smdText)
	shellMass = round(max(0.5, calM * 120.0), 1)
	shellQC = qcPath.parent / f"{shellName}.qc"
	shellQC.write_text(
		f'$upaxis Y\n$origin 0 0 0 -90\n$modelname "{mdlPath}"\n{cdMat}\n'
		f'$body studio "{shellName}.smd"\n$sequence idle "{shellName}.smd"\n'
		f'$collisionmodel "{shellName}.smd"\n{{\n\t$mass {shellMass}\n}}\n'
	)
	return (shellQC, shellName)


def compileShellModel(qcPath, shell:dict):
	"""Generate flying cannon shell model(s) (<stem>_shell.qc + any secondary ammo shell QCs) oriented +X forward."""
	from pathlib import Path

	qcPath = Path(qcPath)
	qcText = qcPath.read_text()
	modelMatch = re.search(r'\$modelname\s+"([^"]+)\.mdl"', qcText)
	cdMatMatch = re.search(r'^\$cdmaterials\s+.+$', qcText, re.M)
	if not modelMatch or not cdMatMatch:
		raise ValueError(f"Invalid tank QC for shell compilation: {qcPath}")

	baseModel = modelMatch[1]
	cdMat = cdMatMatch[0]
	stem = qcPath.stem
	matMap = shell.get("matMap", {})
	calMm = float(shell.get("caliberMm") or 105.0)

	meshModels = shell.get("shellModels") or {shell.get("mesh", "primary"): shell["shellModel"]}
	primaryMesh = shell.get("mesh", next(iter(meshModels)))
	targets = []
	projModels = {}

	# Primary shell keeps the classic <stem>_shell.mdl name; additional distinct meshes get <stem>_shell_<mesh>.mdl
	primaryName = f"{stem}_shell"
	primaryMdl = f"{baseModel}_shell.mdl"
	targets.append(_compileSingleShellMesh(qcPath, baseModel, cdMat, primaryName, primaryMdl, meshModels[primaryMesh], matMap, calMm))
	projModels[primaryMesh] = f"models/{primaryMdl}"

	for meshName, src in meshModels.items():
		if meshName == primaryMesh:
			continue
		safeMesh = re.sub(r"[^a-z0-9_]", "_", meshName.lower())
		secName = f"{stem}_shell_{safeMesh}"
		secMdl = f"{baseModel}_shell_{safeMesh}.mdl"
		targets.append(_compileSingleShellMesh(qcPath, baseModel, cdMat, secName, secMdl, src, matMap, calMm))
		projModels[meshName] = f"models/{secMdl}"

	shell["projModel"] = projModels[primaryMesh]
	shell["projModels"] = projModels
	for entry in shell.get("ammoTypes") or ():
		entry["projModel"] = projModels.get(entry.get("mesh"), shell["projModel"])
	return targets

def prepareTankSmoke(blk:dict, model, gameRoot:str, upgraded:bool = True):
	"""Prepare smoke launcher metadata and attach grenade materials to `model` for VMT/VTF export."""
	from copy import deepcopy
	if not gameRoot:
		return None
	smoke = findTankSmoke(blk, getattr(model, "skeleton", None), upgraded)
	if smoke is None:
		return None
	grenadeModel = loadSmokeGrenade(gameRoot, smoke["mesh"])
	matMap = {}
	clonedMats = []
	for mat in (grenadeModel.materials or ()):
		m = deepcopy(mat)
		old = m.getName()
		new = f"smoke_{old}" if not old.startswith("smoke_") else old
		m.setName(new)
		matMap[old] = new
		clonedMats.append(m)
	model.appendMaterials(clonedMats)
	smoke["grenadeModel"] = grenadeModel
	smoke["matMap"] = matMap
	return smoke

def compileSmokeModels(qcPath, skeleton, smoke:dict):
	"""Generate projectile (<stem>_smoke.qc) and bonemerged rack (<stem>_smoke_rack.qc) targets."""
	from pathlib import Path
	from parse.realres import Model
	from util.wtloadout import mountedModel

	qcPath = Path(qcPath)
	qcText = qcPath.read_text()
	modelMatch = re.search(r'\$modelname\s+"([^"]+)\.mdl"', qcText)
	cdMatMatch = re.search(r'^\$cdmaterials\s+.+$', qcText, re.M)
	if not modelMatch or not cdMatMatch:
		raise ValueError(f"Invalid tank QC for smoke compilation: {qcPath}")

	baseModel = modelMatch[1]
	cdMat = cdMatMatch[0]
	stem = qcPath.stem
	grenade = smoke["grenadeModel"]
	matMap = smoke.get("matMap", {})

	# 1. Single flying projectile model (+X forward, origin at base)
	projName = f"{stem}_smoke"
	projModel = Model(projName)
	for o in grenade:
		b = grenade.skeleton.getNodeByName(o.name) if grenade.skeleton and not o.skinned else None
		obj = projModel.newObject(o.name)
		for start, mat in o.materials.items():
			obj.appendMaterial(matMap.get(mat, mat), start)
		idxMap = {}
		for face in o.faces:
			for v in face:
				if v not in idxMap:
					idxMap[v] = projModel.vertCnt
					projModel.appendVerts([grenade.getVertex(v, scale = False, parentBone = b)], [grenade.getUV(v)], scale = False)
			obj.appendFace(tuple(idxMap[v] for v in face))
	projSmdText = "version 1\nnodes\n0 \"root\" -1\nend\nskeleton\ntime 0\n0 0 0 0 0 0 0\nend\n" + "\n".join(s.getString() for s in projModel.getSMD(dontSplit = True))
	(qcPath.parent / f"{projName}.smd").write_text(projSmdText)
	projQC = qcPath.parent / f"{projName}.qc"
	projQC.write_text(
		f'$upaxis Y\n$origin 0 0 0 -90\n$modelname "{baseModel}_smoke.mdl"\n{cdMat}\n'
		f'$body studio "{projName}.smd"\n$sequence idle "{projName}.smd"\n'
		f'$collisionmodel "{projName}.smd"\n{{\n\t$mass 6.5\n}}\n'
	)

	# 2. Bonemerged launcher rack model (shares kept ancestor bones e.g. _ROOT / bone_turret)
	rackName = f"{stem}_smoke_rack"
	rackKeep = {e["bone"] for e in smoke["emitters"] if e["bone"] != "_ROOT"}
	rackKept, rackMap = skeleton.getReducedBones(rackKeep)
	rackSke = "version 1\n" + skeleton.getReducedSMD(rackKept)

	emitters = smoke["emitters"]
	groupSize = 1 if len(emitters) <= 30 else max(2, (len(emitters) + 29) // 30)
	groups = [emitters[i:i + groupSize] for i in range(0, len(emitters), groupSize)]
	bodygroupLines = []
	bodygroupRanges = []
	for gIdx, group in enumerate(groups):
		part = Model(f"{rackName}_{gIdx:02d}")
		for e in group:
			emtrNode = skeleton.getNodeByName(e["name"])
			parentName = e["bone"]
			boneNode = skeleton.getNodeByName(parentName) if parentName != "_ROOT" else skeleton.getNodes()[0]
			mounted = mountedModel(grenade, emtrNode, f"tube_{e['name']}")
			# Retarget skinning from emitter node idx to its kept ancestor bone & apply renamed materials
			for vIdx in list(mounted.skin):
				mounted.skin[vIdx] = ((boneNode.idx, 1.0),)
			for o in mounted:
				prefix = f"loadout_{grenade.name}_"
				for start, mat in list(o.materials.items()):
					orig = mat[len(prefix):] if mat.startswith(prefix) else mat
					o.materials[start] = matMap.get(orig, orig)
			part.mergeModel(mounted)
		smdFile = f"{rackName}_{gIdx:02d}.smd"
		smdBody = "\n".join(s.getString() for s in part.getSMD(dontSplit = True, boneMap = rackMap))
		(qcPath.parent / smdFile).write_text(rackSke + "\n" + smdBody)
		bodygroupLines.append(f'$bodygroup "smoke_{gIdx:02d}"\n{{\n\tstudio "{smdFile}"\n\tblank\n}}')
		endTube = sum(len(g) for g in groups[:gIdx + 1])
		bodygroupRanges.append((gIdx, endTube))

	rackIdle = f"{rackName}_idle.smd"
	(qcPath.parent / rackIdle).write_text(rackSke)
	rackQC = qcPath.parent / f"{rackName}.qc"
	bonemergeLines = "".join(f'$bonemerge "{b}"\n' for b in sorted(rackKeep))
	rackQC.write_text(
		f'$upaxis Y\n$origin 0 0 0 -90\n$modelname "{baseModel}_smoke_rack.mdl"\n{cdMat}\n'
		+ bonemergeLines
		+ "\n".join(bodygroupLines)
		+ f'\n$sequence "idle" "{rackIdle}" loop\n'
	)

	smoke["projModel"] = f"models/{baseModel}_smoke.mdl"
	smoke["rackModel"] = f"models/{baseModel}_smoke_rack.mdl"
	smoke["bodygroups"] = bodygroupRanges
	return [(projQC, projName), (rackQC, rackName)]

def firstWeapon(blk:dict):
	return next(iter(weapons(blk)), {})

def machineGun(blk:dict, group:str):
	"""First weapon of a trigger group ("coaxial", "machinegun") or {}"""
	return next((w for w in weapons(blk) if w.get("triggerGroup") == group), {})

def weaponEvent(w:dict):
	wb = w.get("weaponBlk", {})

	return f"event:/{wb['sound_pathStudio']}/{wb['sound']}" if "sound_pathStudio" in wb and "sound" in wb else None

SOUND_BANKS = ("tanks_engines", "tanks_weapons", "tanks_effects")
WEAPON_PARAMS = {"on_shot": 1, "guns": 1} # FMOD weapon events only sound while these are set
DEFAULT_RELOAD_SFX = "grd_cannon_reload"
MANUAL_TRAVERSE = 3.0 # deg/s, gameparams.blk difficulty_settings/damageModel/realistic/brokenHorTurretDriveSpeed

def manualTraverseSpeed(gameRoot:str):
	"""Yaw speed (deg/s) of a hand-cranked turret in realistic battles: WT uses it when the turret drive has no power or is broken"""
	try:
		return float(VROMFS(path.join(gameRoot, "aces.vromfs.bin")).readBlk("config/gameparams.blk")["difficulty_settings"]["damageModel"]["realistic"]["brokenHorTurretDriveSpeed"])
	except (OSError, KeyError, TypeError, ValueError):
		return MANUAL_TRAVERSE

def reloadSfx(gameRoot:str, w:dict):
	"""(FMOD event, sound length) of a cannon's reload, from config/sound_studio.blk"""
	from util.vromfs import VROMFS

	reloads = VROMFS(path.join(gameRoot, "aces.vromfs.bin")).readBlk("config/sound_studio.blk").get("reloads", {})
	r = reloads.get(w.get("weaponBlk", {}).get("sfxReloadBullet", DEFAULT_RELOAD_SFX)) or reloads.get(DEFAULT_RELOAD_SFX)

	return (f"event:/{r['path']}/{r['event']}", float(r.get("time", 0))) if r else (None, 0.0)

def cannonReload(w:dict):
	"""Seconds between cannon shots (blk shotFreq is per second, an aced crew / autoloader)"""
	return 1 / max(float(w.get("weaponBlk", {}).get("shotFreq", 0.5)), 0.05)

def soundEvents(blk:dict, soundConfig:dict = None):
	"""{role: FMOD event path} of a tank blk, resolving engine aliases through WT's sound configuration."""
	snd = (blk or {}).get("sound", {})
	engine = str(snd.get("EngineName", ""))
	engine = f"event:/ground/engines/{engine[len('engine_'):] if engine.startswith('engine_') else engine}"
	events = {
		"engine": f"{engine}/engine",
		"start": f"{engine}/engine_start",
		"stop": f"{engine}/engine_stop",
		"tracks": f"event:/{snd.get('TrackSoundPathStudio', 'ground/engines')}/{snd.get('TrackSoundName')}",
		"turret": f"event:/ground/effects/{snd.get('turret_turn')}",
		"cannon": weaponEvent(firstWeapon(blk)),
	}

	cfg = (soundConfig or {}).get(snd.get("EngineName"), {})
	for role, group, keys in (("engine", "outside", ("eventBack", "eventFront")), ("start", "effects", ("eventStart",)), ("stop", "effects", ("eventStop",))):
		mapping = cfg.get(group, {})
		name = next((mapping[k] for k in keys if mapping.get(k)), None)
		if mapping.get("path") and name:
			events[role] = f"event:/{mapping['path']}/{name}"

	for role in ("coaxial", "machinegun"):
		events[role] = weaponEvent(machineGun(blk, role))

	return {k:v for k, v in events.items() if v}

def exportSounds(gameRoot:str, blk:dict, outDir:str, upgraded:bool = True):
	"""Render the tank's WT FMOD events into wavs in outDir (<addon>/sound/...) the way the game mixes them.
	Returns {"engine": [(stem, controllers)], "start": stem, ..., "cannon": [stems], "reload": (stem, delay), "coaxial": ([stems], None)}; {} without banks."""
	from util import wtsound

	soundDir = path.join(gameRoot, "sound")

	if not path.exists(path.join(soundDir, "masterbank.strings.bank")):
		return {}

	guids = wtsound.readStrings(path.join(soundDir, "masterbank.strings.bank"))
	try:
		soundConfig = VROMFS(path.join(gameRoot, "aces.vromfs.bin")).readBlk("config/sound_studio.blk")
	except (OSError, KeyError, ValueError) as e:
		log.log(f"Ground engine sound configuration unavailable: {e}", 2)
		soundConfig = {}
	events = soundEvents(blk, soundConfig)
	reloadEvent, reloadLength = reloadSfx(gameRoot, firstWeapon(blk)) if "cannon" in events else (None, 0.0)

	if reloadEvent:
		events["reload"] = reloadEvent

	banks, roles = {}, {}
	makedirs(outDir, exist_ok = True)

	def find(event):
		guid = guids.get(event)

		for name in SOUND_BANKS if guid else ():
			if name not in banks:
				banks[name] = wtsound.SoundBank(soundDir, name)

			if guid in banks[name].events:
				bank = banks[name]
				bank.decode(bank.walk(guid))
				return bank, guid

		return None, None

	def write(stem, pcm, loop = False, maxSeconds = 15):
		if len(pcm) and float(abs(pcm).max()) > 1e-4:
			wtsound.writeWav(path.join(outDir, f"{stem}.wav"), wtsound.finish(pcm, maxSeconds), wtsound.SOURCE_RATE, loop)
			return stem

	def render(role, params = None, length = None, variants = 1):
		bank, guid = find(events.get(role))

		if not bank:
			return []

		return [stem for v in range(variants) if (stem := write(f"{role}_{v}" if variants > 1 else role, wtsound.Renderer(bank, params, seed = v).event(guid, length, v), length is not None))]

	bank, guid = find(events.get("engine"))

	if bank:
		roles["engine"] = []

		for k, (inst, ctrl) in enumerate(wtsound.engineLayers(bank, guid)):
			stem = write(f"engine_{k}", bank.pcm(bank.instruments[inst]), True, None)

			if stem:
				roles["engine"].append((stem, ctrl))

	for role, params, length in (("start", None, None), ("stop", None, None), ("tracks", {"speed": 50}, 6.0), ("turret", {"velH": 25, "velV": 10}, 6.0)):
		roles[role] = next(iter(render(role, params, length)), None)

	# the turret event plays a hand-crank sub-event while the drive has no power (velH 4: past the start/stop one-shots)
	bank, guid = find(events.get("turret"))
	manual = bank and wtsound.subEvent(bank, guid, "no_power")
	roles["turret_manual"] = manual and write("turret_manual", wtsound.Renderer(bank, {"velH": 4}).event(manual, 6.0), True)

	roles["cannon"] = render("cannon", WEAPON_PARAMS, variants = 3)
	reload = next(iter(render("reload")), None)
	# WT starts the reload sound `time` seconds before the gun (or autocannon belt) is ready
	mainWep = firstWeapon(blk)
	mainWb = mainWep.get("weaponBlk") or {}
	cartridge = int(mainWb.get("bulletsCartridge", 0) or 0)
	if cartridge > 1 and float(mainWb.get("reloadTime") or 0) > 0:
		reloadCycle = float(mainWb["reloadTime"])
	else:
		reloadCycle = cannonReload(mainWep)
	roles["reload"] = reload and (reload, max(reloadCycle - reloadLength, 0.0))

	for role in ("coaxial", "machinegun"):
		roles[role] = (render(role, WEAPON_PARAMS, variants = 6), None)

	if tankSmokeWeapon(blk, upgraded):
		events["smoke_fire"] = "event:/ground/weapon/cannons/grenade_launcher"
		roles["smoke_fire"] = render("smoke_fire", WEAPON_PARAMS, variants = 1)

	return roles

def getWheels(skeleton):
	"""Every road wheel, front to rear per side: [(name, pos, index on side, count on side, node)] left side first.
	All of them are physics wheels, so an obstacle under any road wheel lifts the hull."""
	wheels = []

	for side in "lr":
		# wheeled vehicles name trailing-arm wheels bone_wheel_l_back_03
		nodes = sorted((n for n in skeleton.getNodes() if re.fullmatch(f"bone_wheel_{side}_(back_)?\\d+", n.name)), key = lambda n: -n.wtm[0][3])
		wheels.extend((n.name, gamePos(n), i, len(nodes), n) for i, n in enumerate(nodes))

	return wheels

def gearbox(blk:dict, options:dict):
	"""(fwdGears, revGears, topForce, engineSpec) from WT's VehiclePhys.
	Preserves ALL WT forward and reverse gear ratios (uniformly scaled only if any exceeds Glide.MAX_GEAR_RATIO = 20),
	true MinRPM/MaxRPM, WT quadratic torque curve (non-CVT), and true power-to-weight scaling when wtMass > 50t."""
	phys = (blk or {}).get("VehiclePhys", {}) or {}
	mech = phys.get("mechanics") or {}
	ratios = [float(r) for r in ((mech.get("gearRatios") or {}).get("ratio") or [])]

	fwdGears = sorted((r for r in ratios if r > 0), reverse = True) or [3.0]
	revGears = sorted((-r for r in ratios if r < 0), reverse = True)

	# Keep exact user reverse speed if blk has no reverse gears or user customized maxRevSpeed away from blk kinematics
	topFwd = fwdGears[-1]
	targetTopRev = topFwd * options["maxFwdSpeed"] / max(options["maxRevSpeed"], 1.0)
	if not revGears:
		revGears = [targetTopRev]
	else:
		_, blkRevKmh = tankGearSpeeds(blk)
		if blkRevKmh is None or abs(float(options["maxRevSpeed"]) - blkRevKmh) > 0.5:
			scaleRev = targetTopRev / max(revGears[-1], 1e-4)
			revGears = [r * scaleRev for r in revGears]

	# Uniformly scale ALL ratios if any gear exceeds Glide's MAX_GEAR_RATIO (20.0) so inter-gear spacing stays exact
	maxRatio = max(fwdGears + revGears)
	ratioScale = 20.0 / maxRatio if maxRatio > 20.0 else 1.0
	if ratioScale < 1.0:
		fwdGears = [r * ratioScale for r in fwdGears]
		revGears = [r * ratioScale for r in revGears]

	engine = phys.get("engine") or {}
	minRPM = min(max(float(engine.get("minRPM") or 750.0), 400.0), 3000.0)
	maxRPM = min(max(float(engine.get("maxRPM") or 2600.0), max(minRPM + 400.0, 1200.0)), 8000.0)
	rpmTau = min(max(float(engine.get("rpmTau") or 1.5), 0.3), 5.0)

	rawTorq = engine.get("torqFormula")
	if isinstance(rawTorq, (list, tuple)) and len(rawTorq) >= 3:
		torqFormula = (float(rawTorq[0]), float(rawTorq[1]), float(rawTorq[2]))
	elif str(engine.get("type") or "").lower() == "gasturbine":
		torqFormula = (-0.144, -0.819, 1.963)
	else:
		# Universal WT diesel/piston torque curve: peaks ~1.11x at 71% RPM, 1.00x at redline, dips smoothly toward idle
		torqFormula = (-1.30, 1.85, 0.45)

	hp = engine.get("horsePowers")
	wtMass = float((phys.get("Mass") or {}).get("TakeOff") or (blk or {}).get("mass") or options.get("mass") or 20000.0)
	clampedMass = min(float(options.get("mass", wtMass)), 50000.0)
	massRatio = clampedMass / max(wtMass, 1.0) if wtMass > 50000.0 else 1.0
	force = float(hp) * 745.7 / (options["maxFwdSpeed"] / 3.6) * massRatio if hp else None

	isAuto = str(mech.get("type") or "").lower() == "auto" or len(fwdGears) >= 7 or str(engine.get("type") or "").lower() == "gasturbine"
	shiftTime = 0.08 if isAuto else 0.14
	rawNeutral = float(mech.get("neutralGearRatio") or 0.0)
	neutralRatio = min(rawNeutral * ratioScale, 20.0) if rawNeutral > 0 else fwdGears[0]

	engineSpec = {
		"minRPM": round(minRPM, 1),
		"maxRPM": round(maxRPM, 1),
		"rpmTau": round(rpmTau, 2),
		"torqFormula": torqFormula,
		"shiftTime": shiftTime,
		"neutralRatio": round(neutralRatio, 2),
		"wtMass": wtMass,
		"ratioScale": ratioScale,
	}

	return fwdGears, revGears, force, engineSpec

def spinBone(wheelBone):
	"""Bone to spin for a bone_wheel_*: its wheel mesh node when kept (the track follows bone_wheel_* itself)"""
	mesh = next((c for c in wheelBone.children if re.fullmatch("wheel_[lr]_\\d+", c.name)), None)

	return mesh.name if mesh else wheelBone.name

def suspensionBones(wheels:list):
	"""[(bone_suspension_* name, 1-based index of its road wheel in `wheels`)]"""
	return [(w[4].parent.name, k + 1) for k, w in enumerate(wheels) if w[4].parent is not None and w[4].parent.name.startswith("bone_suspension_")]

def isDescendant(n, ancestor):
	while n is not None:
		if n is ancestor or n.name == ancestor.name:
			return True
		n = n.parent

	return False

def caliber(w:dict):
	"""mm from a weapon blk path like .../12_7mm_NSV...blk (0 if unknown)"""
	m = re.search(r"/(\d+)(?:_(\d+))?mm", str(w.get("blk", "")))

	return float(f"{m[1]}.{m[2] or 0}") if m else 0.0

def engineLayers(engine:list, soundDir:str):
	"""stream:AddLayer lines from exportSounds' engine layers (controllers come from the WT FMOD event)"""
	fmt = lambda c: f'{{"{c[0]}", {c[1]:.3f}, {c[2]:.3f}, "{c[3]}", {c[4]:.3f}, {c[5]:.3f}}}'

	return [f'        stream:AddLayer("{stem}", "{soundDir}/{stem}.wav", {{{", ".join(map(fmt, ctrl))}}})' for stem, ctrl in engine]

def turretLimits(weapon:dict, turretTilt:float = 0.0):
	"""Return (yawMin, yawMax, pitchMin, pitchMax, limitsTable) in WT degrees (yaw clamped to [-180, 180], +yaw right)."""
	limits = weapon.get("limits") or {}
	yaw = limits.get("yaw") or (-180.0, 180.0)
	pitch = limits.get("pitch") or (-8.0, 16.0)
	table = []

	for v in (weapon.get("limitsTable") or {}).values():
		rows = v if v and isinstance(v[0], (list, tuple)) else (v,)

		for row in rows:
			if isinstance(row, (list, tuple)) and len(row) == 4:
				table.append(tuple(float(x) for x in row))

	table.sort(key = lambda r: r[0])

	return float(yaw[0]), float(yaw[1]), float(pitch[0]), float(pitch[1]), table

def _resolveMuzzleNode(skeleton, weapon:dict, barrel, gun):
	"""Find the actual muzzle-flash emitter node (handles emtr_gun_flame, emtr_gun_flame_01, etc.)."""
	node = skeleton.getNodeByName
	emtrName = (weapon or {}).get("emitter")
	if isinstance(emtrName, str) and emtrName.startswith("emtr_"):
		found = node(emtrName)
		if found is not None:
			return found
	for candidate in ("emtr_gun_flame", "emtr_gun_flame_01"):
		found = node(candidate)
		if found is not None:
			return found
	# Fall back to any emtr_gun_flame* node in the skeleton (e.g. emtr_gun_flame_02)
	for n in skeleton.getNodes():
		if n.name.startswith("emtr_gun_flame"):
			return n
	return barrel or gun

def generateLua(className:str, printName:str, modelPath:str, skeleton, blk:dict, tracks:dict = None, options:dict = None, sounds:dict = None, manualYaw:float = MANUAL_TRAVERSE, smoke:dict = None, shell:dict = None, weaponIcons:dict = None):
	node = skeleton.getNodeByName
	weapon = firstWeapon(blk)
	turret = node("bone_turret")
	gun = node("bone_gun")
	barrel = node("bone_gun_barrel")
	muzzle = _resolveMuzzleNode(skeleton, weapon, barrel, gun)
	driver = node("bone_camera_driver")
	turretTilt = degrees(atan2(turret.wtm[0][1], turret.wtm[0][0])) if turret is not None else 0.0
	gunTilt = degrees(atan2(gun.wtm[0][1], gun.wtm[0][0])) if gun is not None else 0.0
	# tilted turret rings (Soviet/Chinese MBTs) raise the gun over the rear deck when rotated 180 deg
	turretTilt = turretTilt if turret is not None and gun is not None and abs(turretTilt) < 15 and abs(gunTilt - turretTilt) < 1 else 0.0
	wtYawMin, wtYawMax, wtPitchMin, wtPitchMax, limitsTable = turretLimits(weapon, turretTilt)
	yawConstrained = wtYawMin > -179.9 or wtYawMax < 179.9
	wheels = getWheels(skeleton)
	options = {**defaultOptions(blk, skeleton), **(options or {})}
	upgraded = bool(options.get("upgraded", True))
	mass = min(float(options["mass"]), 50000.0)
	massScale = mass / 20000.0 # base_glide_tank is tuned for its 20000 kg default
	wheeled = isWheeled(blk)
	steer = steering(blk) if wheeled else {}
	steerSpd = steeringSpeed(blk)
	drivenMap = drivenWheels(blk) if wheeled else None
	maxSteer = max((a for _, a in steer.values()), default = 30.0)
	radius = max(wheels[0][1][2], 5.0) if wheels else 15.0

	fwdGears, revGears, topForce, engSpec = gearbox(blk, options)
	top = fwdGears[-1]
	minRPM = engSpec["minRPM"]
	maxRPM = engSpec["maxRPM"]
	rpmTau = engSpec["rpmTau"]
	torqA, torqB, torqC = engSpec["torqFormula"]
	shiftTime = engSpec["shiftTime"]
	neutralRatio = engSpec["neutralRatio"]

	# Glide couples engine rpm = wheel rpm * gear * differential * 60 / tau, so redline in top gear caps top speed
	maxWheelRPM = options["maxFwdSpeed"] / GLIDE_KMH / radius * 60.0 / (2.0 * pi)
	diff = maxRPM / (top * maxWheelRPM * 60.0 / (2.0 * pi))
	# total wheel force = engine torque * gear * differential; force units are GLIDE_WEIGHT per kg-weight
	topForce = topForce * GLIDE_WEIGHT / 9.81 if topForce else 35000.0 * massScale * 0.75 * 3.0
	maxTorque = topForce / (top * diff * GLIDE_POWER_SPLIT)
	# Glide's rolling resistance is surface value (0.05 hard .. 0.2 dirt) * speed per wheel, in absolute force units
	resistScale = mass * GLIDE_WEIGHT * TRACK_ROLLING / (max(len(wheels), 1) * 0.05 * options["maxFwdSpeed"] / GLIDE_KMH)
	# per wheel forces were calibrated on 6 physics wheels: keep the totals with any wheel count
	perWheel = 6.0 / max(len(wheels), 1)

	# Suspension geometry, damping, and per-wheel static CoG load balance (eliminates nose-heavy/tail-heavy tilt)
	_, bumpCm, _ = tankSuspension(blk, len(wheels) or None)
	restComp = max(float(options["suspensionSag"]), 2.0) / 100.0 * VERTEX_SCALE
	lift = max(bumpCm, 2.0) / 100.0 * VERTEX_SCALE
	zeta = min(max(float(options["suspensionDamping"]) / 100.0, 0.05), 1.0)
	springStrength = mass * GLIDE_WEIGHT / (max(len(wheels), 1) * restComp)
	# glide_wheel's 0.015 damper factor cancels Glide's 0.015 force scale, so c_crit = 2 * sqrt((k / 0.015) * m_wheel)
	springDamper = zeta * 2.0 * sqrt((springStrength / 0.015) * (mass / max(len(wheels), 1)))
	massCenter = tankMassCenter(blk, skeleton)
	loadFactors = wheelLoadFactors(wheels, massCenter)
	wheelMidX = sum(w[1][0] for w in wheels) / len(wheels) if wheels else 0.0

	# Visual travel limits from WT suspensionOffsets so road wheels follow terrain without clipping fenders
	rawSoff = (((blk or {}).get("VehiclePhys") or {}).get("suspension") or {}).get("suspensionOffsets")
	if isinstance(rawSoff, (list, tuple)) and len(rawSoff) >= 3:
		visualDroop = min(max(abs(float(rawSoff[0])) * VERTEX_SCALE * 1.15, restComp * 0.8), restComp * 1.5)
		visualBump = min(max(abs(float(rawSoff[2])) * VERTEX_SCALE * 1.10, 4.0), lift * 1.05)
	else:
		visualDroop = restComp * 1.1
		visualBump = lift

	suspension = suspensionBones(wheels)
	turretPos = gamePos(turret) if turret else (0.0, 0.0, 50.0)
	seatPos = gamePos(driver) if driver else (0.0, 0.0, turretPos[2] * 0.5)

	# Cannon & multi-shell stats (merge compiled native shell model paths when available)
	ammoTypes = [dict(s) for s in tankAmmoTypes(blk, options, upgraded)]
	if shell:
		projModels = shell.get("projModels") or {}
		defaultProj = shell.get("projModel") or ""
		if shell.get("ammoTypes"):
			ammoTypes = [dict(s) for s in shell["ammoTypes"]]
		else:
			ammoTypes[0].update({k: v for k, v in shell.items() if k in ("projModel", "mesh", "caliberMm", "isKinetic", "isSmallBlast", "impactScale", "speed", "gravity", "damage", "blastRadius", "recoilForce", "barrelRecoil", "muzzleScale", "viewPunch", "smokeColor", "fireDelay", "isAutocannon", "maxAmmo", "reloadDelay", "name", "icon")})
		for entry in ammoTypes:
			entry["projModel"] = entry.get("projModel") or projModels.get(entry.get("mesh"), defaultProj)
	cannon = ammoTypes[0]
	weaponIcons = weaponIcons or {}

	wheelLines = []
	wheelDrivenFlags = []

	firstRight = next((k + 1 for k, w in enumerate(wheels) if w[0].startswith("bone_wheel_r_")), 1)
	# middle unsteered road wheels always point along the hull, so neutral turns spin tracks in opposite directions
	leftDrive = next((k + 1 for k, (name, _, i, cnt, _) in enumerate(wheels) if not name.startswith("bone_wheel_r_") and i == cnt // 2), 1)
	rightDrive = next((k + 1 for k, (name, _, i, cnt, _) in enumerate(wheels) if name.startswith("bone_wheel_r_") and i == cnt // 2), firstRight)
	wheelBoneLines = []

	for k, (name, p, i, cnt, n) in enumerate(wheels):
		spin = spinBone(n)
		steerBone, angle = steer.get(spin, ("", 0.0))
		if drivenMap is not None:
			isDriven = drivenMap.get(spin, drivenMap.get(name, True))
		else:
			isDriven = True
		wheelDrivenFlags.append("true" if isDriven else "false")

		# wheeled: War Thunder's per wheel deflection; tracked: Glide's skid steer pushes the outer/adjacent road wheels
		if wheeled:
			mult = round(angle / maxSteer, 3)
		elif i == 0:
			mult = 1
		elif i == cnt - 1:
			mult = -1
		elif cnt >= 5 and i == 1:
			mult = 0.5
		elif cnt >= 5 and i == cnt - 2:
			mult = -0.5
		else:
			mult = 0
		soundOff = ":SetSoundsEnabled(false)" if (mult == 0 if wheeled else abs(mult) < 1) else ""
		wheelLines.append(f"        self:CreateWheel({vec((p[0], p[1], p[2] + lift))}, {{radius = {max(p[2], 5.0):.1f}, steerMultiplier = {mult}}}){soundOff}")
		# a track rolls all its road wheels and texture with its unsteered middle wheel
		drive = k + 1 if wheeled else (rightDrive if name.startswith("bone_wheel_r_") else leftDrive)
		# steering a bone that also spins would turn the axle off the wheel
		steerBone = steerBone or name
		angle = angle if steerBone != spin else 0.0
		wheelBoneLines.append(f'        {{spin = "{spin}", steer = "{steerBone}", wheel = {drive}, angle = {angle:.1f}}},')
	if not wheeled:
		spun = {spinBone(w[4]) for w in wheels}
		for side, drive in (("l", leftDrive), ("r", rightDrive)):
			for n in skeleton.getNodes():
				if n.name not in spun and re.fullmatch(f"wheel_{side}_(?:drive|front|back|top)(?:_\\d+)?", n.name):
					wheelBoneLines.append(f'        {{spin = "{n.name}", steer = "", wheel = {drive}, angle = 0.0}},')

	cdMaterials = modelPath[:-len(".mdl")]
	trackLines = []

	for side, wheelIdx in (("l", leftDrive), ("r", rightDrive)):
		mats, vPerUnit = (tracks or {}).get(side, ((), 0.0))

		if mats and vPerUnit and wheelIdx <= len(wheels):
			# Source flips V (t = 1 - v); wheel spin (degrees) drops as the tank moves forward
			scale = vPerUnit * pi / 180.0 * max(wheels[wheelIdx - 1][1][2], 5.0)
			matList = ", ".join(f'"{cdMaterials}/{m}"' for m in mats)
			trackLines.append(f"        {{wheel = {wheelIdx}, scale = {scale:.6f}, materials = {{{matList}}}}},")

	sounds = sounds or {}
	soundDir = f"wt/{className}"
	soundShared, soundClient, soundServer = [], [], []

	def soundScript(name, stems, level, volume = 1.0):
		waves = ", ".join(f'"){soundDir}/{s}.wav"' for s in stems) # ")" = spatialized
		soundShared.append(f'sound.Add({{name = "{className}.{name}", channel = CHAN_STATIC, volume = {volume}, level = {level}, pitch = {{95, 105}}, sound = {{{waves}}}}})')
		return f"{className}.{name}"

	if sounds.get("engine"):
		soundClient += ["    function ENT:OnCreateEngineStream(stream)", *engineLayers(sounds["engine"], soundDir), "    end"]

	for role, field in (("tracks", "TrackSound"), ("turret", "TurrentMoveSound"), ("turret_manual", "WTTurretManualSound"), ("start", "StartSound"), ("stop", "StoppedSound")):
		if sounds.get(role):
			soundClient.append(f'    ENT.{field} = "{")" if role == "tracks" else ""}{soundDir}/{sounds[role]}.wav"')

	if sounds.get("start"):
		soundClient.append('    ENT.StartedSound = ""')

	if sounds.get("cannon"):
		soundServer.append(f'    ENT.TurretFireSound = "{soundScript("Cannon", sounds["cannon"], 140)}"')

	reloadSound = ""
	reloadSoundDelay = 0.0
	if sounds.get("reload"):
		reloadSound = soundScript("Reload", [sounds["reload"][0]], 75)
		reloadSoundDelay = float(sounds["reload"][1])

	mgSounds = {g: soundScript(g.capitalize(), sounds[g][0], 100, 0.8) if sounds.get(g, ((), None))[0] else "" for g in ("coaxial", "machinegun")}
	smokeFireSound = soundScript("SmokeFire", sounds["smoke_fire"], 120, 0.9) if sounds.get("smoke_fire") else ""

	# coaxial MG: driver secondary weapon, fired along the cannon from its spot on the turret
	coax, aa = machineGun(blk, "coaxial"), machineGun(blk, "machinegun")
	coaxNode = (node(coax.get("flash", "")) or node(coax.get("emitter", ""))) if coax else None
	aaYaw = node(aa.get("turret", {}).get("head", "")) if aa else None
	aaPitch = node(aa.get("turret", {}).get("gun", "")) if aa else None
	aaFlash = (node(aa.get("flash", "")) or node(aa.get("emitter", ""))) if aa else None
	gunPivot = gamePos(gun) if gun else turretPos
	muzzlePos = gamePos(muzzle) if muzzle else (turretPos[0] + 100.0, turretPos[1], turretPos[2])
	turretReach = hypot(muzzlePos[0] - turretPos[0], muzzlePos[1] - turretPos[1]) + 16.0
	rel = lambda n, base: vec([a - b for a, b in zip(gamePos(n), base)])

	# first person from WT's camera tags: the gunner's turns with the turret, the commander's with the roof MG cupola
	gunnerCam = node("bone_camera_gunner") or driver
	commanderCam = node("bone_commander_sight_v")
	commanderCam = commanderCam if commanderCam and aaYaw and isDescendant(commanderCam, aaYaw) else None
	hasTilt = abs(turretTilt) > 0.01
	turretRingSetup = "" if not hasTilt else f'''
local TurretAngles, BoneTurretAngles

do
    local ring_rt = Matrix()
    ring_rt:SetAngles(Angle({turretTilt:.3f}, 0, 0))
    local ring_rti = ring_rt:GetInverse()
    local ring_b = Matrix()
    ring_b:SetAngles(Angle(0, 0, 90))
    local ring_bi = ring_b:GetInverse()
    local ring_yaw, ring_work, yaw_ang = Matrix(), Matrix(), Angle()

    -- Rotate around the tilted turret ring axis in entity space: Rt * Ry(yaw) * Rt^-1
    function TurretAngles(yaw)
        yaw_ang[2] = yaw
        ring_yaw:SetAngles(yaw_ang)
        ring_work:Set(ring_rt)
        ring_work:Mul(ring_yaw)
        ring_work:Mul(ring_rti)

        return ring_work:GetAngles()
    end

    -- Map entity-space ring rotation into bone_turret's Y-up local frame: B^-1 * T(yaw) * B
    function BoneTurretAngles(yaw)
        TurretAngles(yaw)
        ring_yaw:Set(ring_bi)
        ring_yaw:Mul(ring_work)
        ring_yaw:Mul(ring_b)

        return ring_yaw:GetAngles()
    end
end
'''
	fpRotateLine = "    local turret_rot = TurretAngles(fp_yaw[2])\n    fp_pos:Rotate(turret_rot)" if hasTilt else "    fp_pos:Rotate(fp_yaw)"
	firstPerson = [
		"-- First person from War Thunder's camera tags (bone_camera_gunner turns with the turret, bone_commander_sight_v with the roof MG cupola)",
		"local fp_pos, fp_yaw, fp_cupola = Vector(), Angle(), Angle()",
		"",
		"function ENT:GetFirstPersonOffset(seat_index, local_eye_pos)",
		"    fp_yaw[2] = self.currentTurretAng and self.currentTurretAng[2] or self:GetTurretAngle()[2]",
		"",
	]

	if commanderCam:
		firstPerson += [
			"    if seat_index == 2 then",
			"        local mg = self:GetWTMachineGun()",
			f"        fp_pos:Set({rel(commanderCam, gamePos(aaYaw))})",
			"",
			"        if IsValid(mg) then",
			"            fp_cupola[2] = mg:GetLastBodyAngle()[2] - fp_yaw[2]",
			"            fp_pos:Rotate(fp_cupola)",
			"        end",
			"",
			f"        fp_pos:Add({rel(aaYaw, turretPos)})",
			fpRotateLine,
			"        fp_pos:Add(self.TurretOffset)",
			"",
			"        return fp_pos",
			"    end",
			"",
		]

	firstPerson += [
		f"    fp_pos:Set({rel(gunnerCam, turretPos) if gunnerCam else 'Vector(0, 0, 40)'})",
		fpRotateLine,
		"    fp_pos:Add(self.TurretOffset)",
		"",
		"    return fp_pos",
		"end",
	]

	isSingleShotMulti = (not cannon["isAutocannon"]) and len(ammoTypes) > 1
	weaponLines = ["        self.wtLoadedShell = 1"]
	for idx, s in enumerate(ammoTypes, start = 1):
		if s["isAutocannon"] and s["maxAmmo"] > 0:
			fDelay, mAmmo, rDelay = s["fireDelay"], s["maxAmmo"], s["reloadDelay"]
		elif isSingleShotMulti:
			# Single-shot cannon with selectable ammo: MaxAmmo = 1 drives Glide's reload bar on fire & shell switch
			fDelay, mAmmo, rDelay = 0.100, 1, s["fireDelay"]
		else:
			fDelay, mAmmo, rDelay = s["fireDelay"], 0, 0.0

		if idx == 1:
			weaponLines += [
				f"        self.weapons[1].FireDelay = {fDelay:.3f} -- WT fire rate ({s['name']})",
				"        self.weapons[1].wtShellIndex = 1",
			]
			if mAmmo > 0:
				weaponLines += [
					f"        self.weapons[1].MaxAmmo = {mAmmo}",
					f"        self.weapons[1].ammo = {mAmmo}",
					f"        self.weapons[1].ReloadDelay = {rDelay:.2f}",
				]
		else:
			weaponLines.append(
				f'        self:CreateWeapon("base", {{FireDelay = {fDelay:.3f}, MaxAmmo = {mAmmo}, ReloadDelay = {rDelay:.2f}, wtShellIndex = {idx}}})'
			)

	def mgStats(w):
		wb = w.get("weaponBlk", {})
		return 1.0 / max(float(wb.get("shotFreq", 10)), 0.1), int(wb.get("bulletsCartridge", wb.get("bullets", 0)) or 0), float(wb.get("reloadTime", 5)), round(max(caliber(w), 5) * 2.5)

	if coaxNode:
		delay, ammo, reload, damage = mgStats(coax)
		offset = [a - b for a, b in zip(gamePos(coaxNode), gunPivot)] # follows the gun elevation
		weaponLines += [
			f"        self.coaxOffset = {vec(offset)}",
			f'        self:CreateWeapon("base", {{FireDelay = {delay:.3f}, MaxAmmo = {ammo}, ReloadDelay = {reload:.1f}, Damage = {damage}, SingleShotSound = "{mgSounds["coaxial"]}", PrimaryAttack = FireCoaxial}})',
		]

	if aaPitch:
		delay, ammo, reload, damage = mgStats(aa)
		pitchLimits = aa.get("limits", {}).get("pitch", [-10.0, 60.0])
		yawAnchorPos = gamePos(aaYaw) if aaYaw else gamePos(aaPitch)
		pitchAnchorPos = gamePos(aaPitch)
		mgYawOff = [a - b for a, b in zip(yawAnchorPos, turretPos)]
		mgPitchOff = [a - b for a, b in zip(pitchAnchorPos, yawAnchorPos)]
		weaponLines += [
			"",
			"        -- Seat 2: commander on the roof machine gun",
			f"        self:CreateSeat({vec(turretPos)}, Angle(0, 270, 0), Vector(0, -150, 0), true)",
			f"        self.mgYawOffset = {vec(mgYawOff)}",
			f"        self.mgPitchOffset = {vec(mgPitchOff)}",
			"        local mg = Glide.CreateTurret(self, self.TurretOffset + self.mgYawOffset + self.mgPitchOffset, Angle())",
			f"        mg:SetFireDelay({delay:.3f})",
			f"        mg:SetBulletOffset({vec([a - b for a, b in zip(gamePos(aaFlash), pitchAnchorPos)] if aaFlash else (30, 0, 0))})",
			f"        mg:SetMinPitch({-float(pitchLimits[1]):.1f})",
			f"        mg:SetMaxPitch({-float(pitchLimits[0]):.1f})",
			f'        mg:SetSingleShotSound("{mgSounds["machinegun"]}")',
			'        mg:SetShootLoopSound("")',
			f"        mg.BulletDamage = {damage}",
			"        Glide.HideEntity(mg, true)",
			"        Glide.HideEntity(mg:GetGunBody(), true)",
			"        self:SetWTMachineGun(mg)",
		]

	hasSmoke = bool(smoke and smoke.get("emitters") and smoke.get("projModel") and smoke.get("rackModel"))
	smokeSharedSetup = ""
	smokeClientSetup = ""
	smokeClientDraw = ""
	smokeClientActivate = ""
	smokeClientCleanup = ""
	smokeServerSetup = ""
	smokeThinkBlock = ""
	if hasSmoke:
		smokeAirburst = bool(smoke.get("airburst", True))
		smokeBurstTime = float(smoke.get("burstTime", smoke["activateTime"]))
		smokeBurstDist = float(smoke.get("burstDistance", 0.0))
		smokeJson = json.dumps({
			"projModel": smoke["projModel"],
			"rackModel": smoke["rackModel"],
			"bodygroups": smoke.get("bodygroups", []),
			"emitters": [
				{
					"pos": [round(v, 2) for v in e["pos"]],
					"dir": [round(v, 4) for v in e["dir"]],
					"turret": bool(e["turret"]),
				}
				for e in smoke["emitters"]
			],
			"salvo": smoke["salvo"],
			"salvoDelay": smoke["salvoDelay"],
			"reloadTime": smoke["reloadTime"],
			"speed": round(smoke["speed"], 1),
			"activateTime": smoke["activateTime"],
			"burstTime": round(smokeBurstTime, 3),
			"burstDistance": round(smokeBurstDist, 1),
			"airburst": smokeAirburst,
			"smokeTime": smoke["smokeTime"],
			"smokeRadius": round(smoke["smokeRadius"], 1),
		}, separators = (",", ":"))
		smokeSharedSetup = f"\nlocal SMOKE = util.JSONToTable([==[{smokeJson}]==])\n"
		smokeClientSetup = '''
    WTGlide = WTGlide or {}
    WTGlide.SmokeBursts = WTGlide.SmokeBursts or {}

    local function SpawnAirburstBloom(origin, radius)
        local emitter = ParticleEmitter(origin, false)
        if not IsValid(emitter) then return end

        for _ = 1, 12 do
            local dir = VectorRand()
            dir:Normalize()
            local p = emitter:Add("particle/smokesprites_000" .. math.random(1, 9), origin + dir * (radius * 0.08))

            if p then
                p:SetDieTime(math.Rand(4.5, 6.5))
                p:SetStartAlpha(235)
                p:SetEndAlpha(0)
                p:SetStartSize(radius * 0.24)
                p:SetEndSize(radius * 0.78)
                p:SetRoll(math.Rand(-3, 3))
                p:SetRollDelta(math.Rand(-0.6, 0.6))
                p:SetAirResistance(110)
                p:SetGravity(Vector(0, 0, -18))
                p:SetVelocity(dir * math.Rand(radius * 0.7, radius * 1.35))
                p:SetColor(225, 228, 222)
                p:SetLighting(true)
                p:SetCollide(true)
                p:SetBounce(0.1)
            end
        end

        for _ = 1, 8 do
            local spark = emitter:Add("effects/spark", origin)

            if spark then
                local dir = VectorRand()
                dir:Normalize()
                spark:SetDieTime(math.Rand(0.15, 0.32))
                spark:SetStartAlpha(255)
                spark:SetEndAlpha(0)
                spark:SetStartSize(6)
                spark:SetEndSize(1)
                spark:SetStartLength(18)
                spark:SetEndLength(2)
                spark:SetAirResistance(60)
                spark:SetGravity(Vector(0, 0, -280))
                spark:SetVelocity(dir * math.Rand(140, 320))
                spark:SetColor(255, 225, 150)
            end
        end

        emitter:Finish()
    end

    net.Receive("WTGlide.SmokeBurst", function()
        local ent = net.ReadEntity()
        local origin = net.ReadVector()
        local radius = net.ReadFloat()
        local duration = net.ReadFloat()
        local is_airburst = net.ReadBool()
        local now = CurTime()

        if is_airburst then
            SpawnAirburstBloom(origin, radius)
        end

        local tr = util.TraceLine({
            start = origin,
            endpos = origin - Vector(0, 0, radius * 1.4),
            mask = MASK_SOLID_BRUSHONLY
        })
        local floor_z = tr.Hit and (tr.HitPos[3] + radius * 0.22) or (origin[3] - radius * 0.45)

        table.insert(WTGlide.SmokeBursts, {
            Ent = ent,
            Pos = origin,
            FloorZ = floor_z,
            Radius = radius,
            Airburst = is_airburst,
            StartTime = now,
            EndTime = now + duration,
            NextEmit = now
        })
    end)

    hook.Add("Think", "WTGlide.SmokeCurtainThink", function()
        local bursts = WTGlide.SmokeBursts
        local count = #bursts
        if count == 0 then return end

        local now = CurTime()

        for i = count, 1, -1 do
            local b = bursts[i]

            if now > b.EndTime then
                table.remove(bursts, i)
                continue
            end

            if now < b.NextEmit then
                continue
            end

            b.NextEmit = now + 0.22

            if not b.Airburst and IsValid(b.Ent) then
                b.Pos = b.Ent:GetPos()
            end

            local origin = b.Pos
            local radius = b.Radius
            local emitter = ParticleEmitter(origin, false)
            if not IsValid(emitter) then continue end

            local life_frac = Clamp((now - b.StartTime) / Max(b.EndTime - b.StartTime, 0.1), 0, 1)
            local base_z = b.Airburst and Lerp(Clamp(life_frac * 2.5, 0, 1), origin[3], b.FloorZ) or origin[3]
            local puff_count = b.Airburst and 3 or 2

            for _ = 1, puff_count do
                local offset = Vector(math.Rand(-0.55, 0.55) * radius, math.Rand(-0.55, 0.55) * radius, math.Rand(-0.15, 0.45) * radius)
                local spawn_pos = Vector(origin[1] + offset[1], origin[2] + offset[2], base_z + offset[3])
                local p = emitter:Add("particle/smokesprites_000" .. math.random(1, 9), spawn_pos)

                if p then
                    p:SetDieTime(math.Rand(4.0, 6.0))
                    p:SetStartAlpha(b.Airburst and 215 or 175)
                    p:SetEndAlpha(0)
                    p:SetStartSize(radius * (b.Airburst and 0.34 or 0.22))
                    p:SetEndSize(radius * (b.Airburst and 0.85 or 0.62))
                    p:SetRoll(math.Rand(-3, 3))
                    p:SetRollDelta(math.Rand(-0.35, 0.35))
                    p:SetAirResistance(85)
                    p:SetGravity(Vector(0, 0, b.Airburst and -8 or 12))
                    p:SetVelocity(Vector(math.Rand(-35, 35), math.Rand(-35, 35), b.Airburst and math.Rand(-25, 20) or math.Rand(10, 45)))
                    p:SetColor(220, 224, 218)
                    p:SetLighting(true)
                    p:SetCollide(true)
                end
            end

            emitter:Finish()
        end
    end)'''
		smokeRackTurretManip = (
			"self.wtSmokeRack:ManipulateBoneAngles(self.wtSmokeRackTurretBone, BoneTurretAngles(self.currentTurretAng[2]), false)"
			if hasTilt else
			"smoke_rack_ang[1] = self.currentTurretAng[2]\n                self.wtSmokeRack:ManipulateBoneAngles(self.wtSmokeRackTurretBone, smoke_rack_ang, false)"
		)
		smokeClientDraw = f'''
        if IsValid(self.wtSmokeRack) then
            local fired = self:GetNW2Int("WTSmokeFired", 0)

            for _, bg in ipairs(SMOKE.bodygroups) do
                self.wtSmokeRack:SetBodygroup(bg[1], fired >= bg[2] and 1 or 0)
            end

            self.wtSmokeRack:SetPos(self:GetPos())
            self.wtSmokeRack:SetAngles(self:GetAngles())

            if self.wtSmokeRackTurretBone and self.currentTurretAng then
                {smokeRackTurretManip}
            end

            self.wtSmokeRack:SetSkin(self:GetSkin())
            self.wtSmokeRack:SetupBones()
            self.wtSmokeRack:DrawModel()
        end'''
		smokeClientActivate = '''
        if IsValid(self.wtSmokeRack) then self.wtSmokeRack:Remove() end
        self.wtSmokeRack = ClientsideModel(SMOKE.rackModel, RENDERGROUP_OPAQUE)

        if IsValid(self.wtSmokeRack) then
            self.wtSmokeRack:SetNoDraw(true)
            self.wtSmokeRack:SetPos(self:GetPos())
            self.wtSmokeRack:SetAngles(self:GetAngles())
            self.wtSmokeRackTurretBone = self.wtSmokeRack:LookupBone("bone_turret")
            self.wtSmokeRack:SetupBones()
        end'''
		smokeClientCleanup = '''
    function ENT:OnDeactivateMisc()
        BaseClass.OnDeactivateMisc(self)

        if IsValid(self.wtSmokeRack) then
            self.wtSmokeRack:Remove()
            self.wtSmokeRack = nil
        end
    end

    function ENT:OnRemove(full_update)
        if not full_update and IsValid(self.wtSmokeRack) then
            self.wtSmokeRack:Remove()
            self.wtSmokeRack = nil
        end

        return BaseClass.OnRemove(self, full_update)
    end
'''
		smokeRotate = "local turret_ang = TurretAngles(vehicle:GetTurretAngle()[2])" if hasTilt else "smoke_yaw[2] = vehicle:GetTurretAngle()[2]\n        local turret_ang = smoke_yaw"
		smokeServerSetup = f'''    util.AddNetworkString("WTGlide.SmokeBurst")

    local smoke_pos, smoke_dir, smoke_yaw = Vector(), Vector(), Angle()

    local function DetonateSmokeGrenade(entry)
        local proj = entry.Proj
        if entry.HasBurst or not IsValid(proj) then return end

        entry.HasBurst = true

        local burst_pos = proj:GetPos()
        local is_airburst = SMOKE.airburst

        sound.Play("weapons/smokegrenade/sg_explode.wav", burst_pos, is_airburst and 95 or 85, is_airburst and math.random(112, 126) or 100, 0.9)

        net.Start("WTGlide.SmokeBurst")
        net.WriteEntity(is_airburst and game.GetWorld() or proj)
        net.WriteVector(burst_pos)
        net.WriteFloat(SMOKE.smokeRadius)
        net.WriteFloat(SMOKE.smokeTime)
        net.WriteBool(is_airburst)
        net.Broadcast()

        if is_airburst then
            local eff = EffectData()
            eff:SetOrigin(burst_pos)
            eff:SetScale(0.6)
            util.Effect("ManhackSparks", eff, true, true)
            proj:Remove()
        else
            entry.RemoveAt = CurTime() + SMOKE.smokeTime
        end
    end

    local function FireSmoke(weapon)
        local vehicle = weapon.Vehicle
        local fired = vehicle:GetNW2Int("WTSmokeFired", 0)
        local count = Min(SMOKE.salvo, #SMOKE.emitters - fired, weapon.ammo)
        if count <= 0 then return end

        weapon:TakePrimaryAmmo(count)
        weapon:SetNextPrimaryFire(CurTime() + weapon.FireDelay)
        weapon:ShootEffects()
        vehicle:SetNW2Int("WTSmokeFired", fired + count)

        local vel = vehicle:GetVelocity()
        local ang = vehicle:GetAngles()
        {smokeRotate}

        vehicle.wtActiveSmoke = vehicle.wtActiveSmoke or {{}}

        local now = CurTime()
        local burst_dist_sqr = SMOKE.burstDistance > 0 and (SMOKE.burstDistance * SMOKE.burstDistance) or 0

        for k = 1, count do
            local e = SMOKE.emitters[fired + k]
            smoke_pos:SetUnpacked(e.pos[1], e.pos[2], e.pos[3])
            smoke_dir:SetUnpacked(e.dir[1], e.dir[2], e.dir[3])

            if e.turret then
                smoke_pos:Rotate(turret_ang)
                smoke_pos:Add(vehicle.TurretOffset)
                smoke_dir:Rotate(turret_ang)
            end

            local pos = vehicle:LocalToWorld(smoke_pos)
            smoke_dir:Rotate(ang)
            local dir = Vector(smoke_dir)

            local proj = ents.Create("prop_physics")
            if IsValid(proj) then
                proj:SetModel(SMOKE.projModel)
                proj:SetPos(pos)
                proj:SetAngles(dir:Angle())
                proj:SetCollisionGroup(COLLISION_GROUP_PROJECTILE)
                proj:SetOwner(vehicle)
                proj:Spawn()

                util.SpriteTrail(proj, 0, Color(225, 225, 220, 170), false, 6, 1, 0.5, 0.14, "trails/smoke")

                local phys = proj:GetPhysicsObject()
                if IsValid(phys) then
                    phys:Wake()
                    phys:SetVelocityInstantaneous(vel + dir * SMOKE.speed)
                    phys:AddAngleVelocity(Vector(0, 120, 0))
                end

                local entry = {{
                    Proj = proj,
                    LaunchPos = pos,
                    BurstAt = now + SMOKE.burstTime,
                    BurstDistSqr = burst_dist_sqr,
                    HasBurst = false,
                    RemoveAt = now + SMOKE.burstTime + SMOKE.smokeTime
                }}

                if SMOKE.airburst then
                    proj:AddCallback("PhysicsCollide", function()
                        entry.ImpactTriggered = true
                    end)
                end

                table.insert(vehicle.wtActiveSmoke, entry)
            end
        end
    end

'''
		smokeThinkBlock = '''
        local active_smoke = self.wtActiveSmoke

        if active_smoke and #active_smoke > 0 then
            local now = CurTime()

            for i = #active_smoke, 1, -1 do
                local entry = active_smoke[i]
                local proj = entry.Proj

                if not IsValid(proj) then
                    table.remove(active_smoke, i)
                    continue
                end

                if not entry.HasBurst then
                    local dist_hit = SMOKE.airburst and entry.BurstDistSqr > 0 and proj:GetPos():DistToSqr(entry.LaunchPos) >= entry.BurstDistSqr

                    if now >= entry.BurstAt or dist_hit or entry.ImpactTriggered then
                        DetonateSmokeGrenade(entry)
                    end
                elseif now >= entry.RemoveAt then
                    proj:Remove()
                    table.remove(active_smoke, i)
                end
            end
        end'''
		weaponLines += [
			"",
			'        self:SetNW2Int("WTSmokeFired", 0)',
			f'        self:CreateWeapon("base", {{FireDelay = {smoke["salvoDelay"]:.3f}, MaxAmmo = {len(smoke["emitters"])}, ReloadDelay = {smoke["reloadTime"]:.1f}, SingleShotSound = "{smokeFireSound}", PrimaryAttack = FireSmoke}})',
			"        local smoke_weapon = self.weapons[self.weaponCount]",
			"        local smoke_reload = smoke_weapon.Reload",
			"        function smoke_weapon:Reload()",
			"            smoke_reload(self)",
			'            self.Vehicle:SetNW2Int("WTSmokeFired", 0)',
			"        end",
		]

	# Build ENT.WeaponInfo for all slots using Glide's native HUD icons
	weaponInfoEntries = []
	slotCursor = 1
	for s in ammoTypes:
		safeName = str(s["name"]).replace('"', '\\"')
		weaponInfoEntries.append(f'    [{slotCursor}] = {{name = "{safeName}", icon = "glide/icons/rocket.png"}}')
		slotCursor += 1
	if coaxNode:
		coaxCal = caliber(coax)
		coaxLabel = f"{coaxCal:.1f}mm Coaxial MG" if coaxCal > 0 else "Coaxial MG"
		weaponInfoEntries.append(f'    [{slotCursor}] = {{name = "{coaxLabel}", icon = "glide/icons/bullets.png"}}')
		slotCursor += 1
	if hasSmoke:
		weaponInfoEntries.append(f'    [{slotCursor}] = {{name = "Smoke Grenades", icon = "glide/icons/tank.png"}}')
	weaponInfoBlock = "\nENT.WeaponInfo = {\n" + ",\n".join(weaponInfoEntries) + "\n}" if weaponInfoEntries else ""

	hasMultiShell = len(ammoTypes) > 1
	hasTankSecondary = bool(coaxNode or hasSmoke or hasMultiShell)
	tankActivateWeapon = '''

    function ENT:OnActivateWeapon(weapon, slot_index)
        BaseClass.OnActivateWeapon(self, weapon, slot_index)
        weapon.CrosshairImage = ""
    end''' if hasTankSecondary else ""

	reloadLenSec = max(0.0, (cannon["reloadDelay"] if cannon["isAutocannon"] else cannon["fireDelay"]) - reloadSoundDelay) if reloadSound else -1.0
	reloadSwitchBlock = f'''
            local sound_wait = Max(0, delay - {reloadLenSec:.2f})
            self.wtReloadSoundAt = now + sound_wait''' if reloadSound else ""

	selectWeaponBlock = f'''

    local WT_SHELL_SWAP_GRACE = 0.85

    -- Commit a main-cannon ammo change and begin the full breech/belt reload
    function ENT:CommitCannonShellSwap(slot_index, weapon)
        local target_shell = weapon and weapon.wtShellIndex
        if not target_shell then return end

        self.wtPendingCannonSlot = nil
        self.wtPendingSwapAt = nil

        if self.wtLoadedShell == target_shell then return end

        self.wtLoadedShell = target_shell

        -- Keep non-loaded cannon slots in clean standby so cycling past them never triggers a phantom reload
        for _, other in ipairs(self.weapons) do
            if other ~= weapon and other.wtShellIndex and other.MaxAmmo > 0 then
                other.ammo = other.MaxAmmo
                other.isReloading = false
            end
        end

        if weapon.MaxAmmo > 0 then
            local now = CurTime()
            local delay = Max(weapon.ReloadDelay or 1, 0.5)

            weapon.ammo = 0
            weapon.isReloading = true
            weapon.nextReload = now + delay
            weapon.nextFire = weapon.nextReload
            self:MarkWeaponDataAsDirty(){reloadSwitchBlock}
        end
    end

    -- War Thunder shell switching: cycling past another shell to reach MG/smoke never triggers a reload;
    -- lingering on a different shell for WT_SHELL_SWAP_GRACE or pulling the trigger commits the swap.
    function ENT:SelectWeaponIndex(index)
        BaseClass.SelectWeaponIndex(self, index)

        local active_idx = self:GetWeaponIndex()
        local new_w = self.weapons and self.weapons[active_idx]

        if new_w and new_w.wtShellIndex and new_w.wtShellIndex ~= self.wtLoadedShell then
            self.wtPendingCannonSlot = active_idx
            self.wtPendingSwapAt = CurTime() + WT_SHELL_SWAP_GRACE
        else
            self.wtPendingCannonSlot = nil
            self.wtPendingSwapAt = nil
        end
    end''' if hasMultiShell else ""

	pendingSwapCheck = '''        local now = CurTime()
        local active_idx = self.weaponState and self.weaponState.index or 0

        if self.wtPendingCannonSlot then
            local pending_w = self.weapons[active_idx]

            if self.wtPendingCannonSlot == active_idx and pending_w and pending_w.wtShellIndex and pending_w.wtShellIndex ~= self.wtLoadedShell then
                if now >= (self.wtPendingSwapAt or 0) or self:GetInputBool(1, "attack") then
                    self:CommitCannonShellSwap(active_idx, pending_w)
                end
            else
                self.wtPendingCannonSlot = nil
                self.wtPendingSwapAt = nil
            end
        end

''' if hasMultiShell else "        local now = CurTime()\n\n"

	tankWeaponThink = f'''

    -- Glide only thinks the active weapon; handle deferred shell swaps and finish holstered reloads
    function ENT:WeaponThink(self_tbl)
{pendingSwapCheck}        for index, weapon in ipairs(self.weapons) do
            local is_unloaded_alt = weapon.wtShellIndex and weapon.wtShellIndex ~= self.wtLoadedShell

            if not is_unloaded_alt and index ~= self.weaponState.index and weapon.MaxAmmo > 0 and weapon.ammo == 0 and now > weapon.nextReload then
                weapon:Reload()
                weapon.isReloading = false
                self:MarkWeaponDataAsDirty()
            end
        end

        BaseClass.WeaponThink(self, self_tbl)
    end''' if hasTankSecondary else ""

	rollingLines = [] if wheeled else [
		"",
		"        -- Tracks: scale Glide's per-surface rolling resistance up (also for surfaces it has no entry for)",
		"        for id, r in pairs(self.surfaceResistance) do",
		f"            self.surfaceResistance[id] = r * {resistScale:.2f}",
		"        end",
		"",
		f"        setmetatable(self.surfaceResistance, {{__index = function() return {0.05 * resistScale:.3f} end}})",
	]
	suspensionLines = [f'        {{bone = "{name}", wheel = {k}}},' for name, k in suspension]
	nl = "\n"
	limitRows = ", ".join(f"{{{y0:.1f}, {y1:.1f}, {p0:.1f}, {p1:.1f}}}" for y0, y1, p0, p1 in limitsTable)
	limitSetup = []
	if limitsTable or hasTilt:
		limitSetup += [
			"    local wt_yaw = -NormalizeAngle(current_ang[2])",
			f"    local wt_p_min, wt_p_max = {wtPitchMin:.1f}, {wtPitchMax:.1f}",
		]
		if limitsTable:
			limitSetup += [
				f"    for _, lim in ipairs({{{limitRows}}}) do",
				"        if wt_yaw >= lim[1] and wt_yaw <= lim[2] then",
				"            wt_p_min, wt_p_max = lim[3], lim[4]",
				"            break",
				"        end",
				"    end",
			]
		if hasTilt:
			limitSetup.append(f"    local tilt = {turretTilt:.3f} * math.cos(math.rad(wt_yaw))")
		else:
			limitSetup.append("    local tilt = 0")
		limitSetup += [
			"    self.PitchAngMax = -wt_p_max + tilt",
			"    self.PitchAngMin = -wt_p_min + tilt",
		]
	yawClampLines = []
	if yawConstrained:
		yawClampLines = [
			f"    local yaw_min, yaw_max = {-wtYawMax:.1f}, {-wtYawMin:.1f}",
			"    local aim_pos = SERVER and driver:GlideGetAimPos() or Glide.GetCameraAimPos()",
			"    local aim_yaw = NormalizeAngle(self:WorldToLocalAngles((aim_pos - self:LocalToWorld(self.TurretOffset)):Angle())[2])",
			"    if aim_yaw < yaw_min or aim_yaw > yaw_max then is_aiming_at_target = false end",
			"    local cur_yaw = NormalizeAngle(current_ang[2])",
			"    ang[2] = Clamp(cur_yaw + Clamp((Clamp(aim_yaw, yaw_min, yaw_max) - cur_yaw) * self.YawAcceleration * 0.01, -self.MaxYawSpeed, self.MaxYawSpeed) * dt, yaw_min, yaw_max)",
		]

	limitBlock = (nl + nl.join(limitSetup) + nl) if limitSetup else ""
	yawClampBlock = (nl + nl.join(yawClampLines) + nl) if yawClampLines else ""
	mgRotateLine = "        mg_pos:Rotate(TurretAngles(self:GetTurretAngle()[2]))" if hasTilt else "        yaw_ang[2] = self:GetTurretAngle()[2]\n        mg_pos:Rotate(yaw_ang)"
	gunPitchExpr = f"turret_ang[1] - {turretTilt:.3f} * math.cos(math.rad(turret_ang[2]))" if hasTilt else "turret_ang[1]"
	gunYawRotate = "        gun_pos:Rotate(TurretAngles(turret_ang[2]))" if hasTilt else "        turret_yaw[2] = turret_ang[2]\n        gun_pos:Rotate(turret_yaw)"
	turretBoneManip = (
		"    self:ManipulateBoneAngles(self.turretBone, BoneTurretAngles(turret_ang[2]), false)"
		if hasTilt else
		"    -- Bones are Y-up (studiomdl $upaxis Y): yaw is around bone Y (pitch slot), elevation around bone Z (yaw slot)\n"
		"    ang[1] = turret_ang[2]\n"
		"    ang[2] = 0\n"
		"    ang[3] = 0\n\n"
		"    self:ManipulateBoneAngles(self.turretBone, ang, false)"
	)

	# Build WT gear list: multi-reverse [-M..-1], neutral [0], multi-forward [1..N]
	gearLines = []
	for idx in range(len(revGears), 0, -1):
		r = revGears[idx - 1]
		spdKmh = options["maxFwdSpeed"] * top / r
		gearLines.append(f"        [{-idx}] = {r:.3f}, -- R{idx} ({spdKmh:.0f} km/h)")
	gearLines.append("        [0] = 0,")
	for k, g in enumerate(fwdGears):
		spdKmh = options["maxFwdSpeed"] * top / g
		gearLines.append(f"        [{k + 1}] = {g:.3f}, -- {spdKmh:.0f} km/h")

	# Steering cone & lateral grip tuning for WT handling feel
	steerMaxSpeed = max(options["maxFwdSpeed"] / GLIDE_KMH * (0.90 if wheeled else 0.85), 900.0 if wheeled else 500.0)
	steerChangeRate = min(max(steerSpd * (4.5 if wheeled else 3.5), 4.0), 12.0)
	steerMaxAngle = 0.30 if wheeled else 0.45
	counterSteer = 0.35 if wheeled else 0.0
	flywheelMass = round(min(max(55.0 * rpmTau, 30.0), 160.0), 1)
	poweredYawSpeed = float(weapon.get("speedYaw", 50.0) or 50.0)
	poweredPitchSpeed = float(weapon.get("speedPitch", 40.0) or 40.0)
	manualPitchSpeed = manualYaw * poweredPitchSpeed / max(poweredYawSpeed, 1.0)
	recoilRecover = round(min(max(cannon["fireDelay"] * 0.45, 0.14), 0.42), 3)
	shellModel = cannon.get("projModel") or ""
	smokeColorVec = f"Vector({cannon['smokeColor'][0]}, {cannon['smokeColor'][1]}, {cannon['smokeColor'][2]})"

	shellTableRows = []
	for s in ammoTypes:
		sModel = str(s.get("projModel") or "")
		sCol = s["smokeColor"]
		sName = str(s["name"]).replace('"', '\\"')
		sRec = min(max(s["fireDelay"] * 0.65, 0.14), 0.75)
		shellTableRows.append(
			f'    {{\n'
			f'        Name = "{sName}",\n'
			f'        Model = "{sModel}",\n'
			f'        IsKinetic = {"true" if s["isKinetic"] else "false"},\n'
			f'        SmallBlast = {"true" if s["isSmallBlast"] else "false"},\n'
			f'        ImpactScale = {s["impactScale"]:.2f},\n'
			f'        Speed = {s["speed"]:.1f},\n'
			f'        Gravity = {s["gravity"]:.1f},\n'
			f'        Damage = {s["damage"]},\n'
			f'        BlastRadius = {s["blastRadius"]},\n'
			f'        RecoilForce = {s["recoilForce"]:.1f},\n'
			f'        MuzzleScale = {s["muzzleScale"]:.2f},\n'
			f'        ViewPunch = {s["viewPunch"]:.3f},\n'
			f'        SmokeColor = Vector({sCol[0]}, {sCol[1]}, {sCol[2]}),\n'
			f'        BarrelRecoil = {s["barrelRecoil"]:.2f},\n'
			f'        RecoilRecover = {sRec:.3f}\n'
			f'    }}'
		)
	wtShellsLua = "local WT_SHELLS = {\n" + ",\n".join(shellTableRows) + "\n}\nlocal WT_SHELL = WT_SHELLS[1]"

	projectileTrailPatch = '''
    -- Patch Glide's glide_projectile prototype Think so WT tank shell smoke never clips backwards through barrel/turret
    WTGlide = WTGlide or {}

    if (WTGlide.ProjectileTrailVer or 0) < 2 then
        WTGlide.ProjectileTrailVer = 2

        local PROJ_SMOKE_MAT = "particle/smokesprites_000"

        local function wt_proj_think(proj)
            local owner = proj:GetOwner()
            local start_pos = proj:GetNW2Vector("WTMuzzlePos")
            local has_muzzle = start_pos:LengthSqr() > 1
            local is_wt = has_muzzle or (IsValid(owner) and owner.WTGlideTank)

            if not is_wt then
                -- Defer the first few frames while SetOwner / NW2 replicate so tick-0 shells never fire Glide's 240u back-smoke
                if not IsValid(owner) and (CurTime() - proj:GetCreationTime()) < 0.15 then
                    proj:SetNextClientThink(CurTime() + 0.01)

                    return true
                end

                local orig = WTGlide.OrigProjThink
                if orig then
                    return orig(proj)
                end

                return false
            end

            if proj:WaterLevel() > 0 then
                return false
            end

            local model = proj:GetModel()

            if model ~= proj.lastModel then
                proj:UpdateModelRenderMultiply()
            end

            local pos = proj:GetPos()

            if not has_muzzle then
                if not proj.wtStartPos then
                    proj.wtStartPos = pos
                    proj:SetNextClientThink(CurTime() + 0.02)

                    return true
                end

                start_pos = proj.wtStartPos
            else
                proj.wtStartPos = start_pos
            end

            local fwd = proj:GetForward()
            local fwd_dist = (pos - start_pos):Dot(fwd)

            -- Only draw a thin downrange vapor trail strictly > 84 units ahead of the muzzle
            if fwd_dist > 120 then
                local max_back = Min(fwd_dist - 84, 100)
                local step = max_back / 3

                if step > 10 then
                    local emitter = ParticleEmitter(pos, false)

                    if IsValid(emitter) then
                        local col = proj:GetSmokeColor()
                        local r = Clamp(col[1], 0, 255)
                        local g = Clamp(col[2], 0, 255)
                        local b = Clamp(col[3], 0, 255)

                        for i = 1, 3 do
                            local p = emitter:Add(PROJ_SMOKE_MAT .. math.random(1, 9), pos - fwd * (i * step))

                            if p then
                                p:SetDieTime(math.Rand(0.16, 0.34))
                                p:SetStartAlpha(36)
                                p:SetEndAlpha(0)
                                p:SetStartSize(math.Rand(2.5, 4.5))
                                p:SetEndSize(math.Rand(10, 18))
                                p:SetRoll(math.Rand(-1, 1))
                                p:SetRollDelta(math.Rand(-3, 3))
                                p:SetAirResistance(160)
                                p:SetVelocity(VectorRand() * math.Rand(-20, 20))
                                p:SetColor(r, g, b)
                            end
                        end

                        emitter:Finish()
                    end
                end
            end

            proj:SetNextClientThink(CurTime() + 0.02)

            return true
        end

        local function patch_glide_projectile()
            local stored = scripted_ents.GetStored("glide_projectile")
            if not (stored and stored.t) then return end

            if not WTGlide.OrigProjThink and stored.t.Think ~= wt_proj_think then
                WTGlide.OrigProjThink = stored.t.Think
            end

            stored.t.Think = wt_proj_think
        end

        patch_glide_projectile()
        hook.Add("InitPostEntity", "WTGlide.ProjectileTrailInit", patch_glide_projectile)
        hook.Add("OnEntityCreated", "WTGlide.ProjectileTrail", function(ent)
            if not IsValid(ent) or ent:GetClass() ~= "glide_projectile" then return end

            patch_glide_projectile()
            ent.Think = wt_proj_think
        end)
    end'''

	reloadSoundCheck = ""
	if reloadSound:
		reloadSoundCheck = f'''
        if self.wtReloadSoundAt and CurTime() >= self.wtReloadSoundAt then
            self.wtReloadSoundAt = nil
            self:EmitSound("{reloadSound}")
        end'''

	reloadScheduleLine = ""
	if reloadSound:
		if cannon["isAutocannon"] and cannon["maxAmmo"] > 0:
			reloadScheduleLine = f'''
        if weapon.MaxAmmo == 0 or (weapon.ammo or 0) <= 1 then
            self.wtReloadSoundAt = CurTime() + {reloadSoundDelay:.2f}
        end'''
		else:
			reloadScheduleLine = f"\n        self.wtReloadSoundAt = CurTime() + {reloadSoundDelay:.2f}"
	wheelLoadsLiteral = ", ".join(f"{f:.4f}" for f in loadFactors)
	wheelDrivenLiteral = ", ".join(wheelDrivenFlags)

	return f'''AddCSLuaFile()

-- Generated by Dagor Asset Explorer
ENT.Type = "anim"
ENT.Base = "base_glide_tank"
ENT.PrintName = "{printName}"

ENT.GlideCategory = "War Thunder"
ENT.WTGlideTank = true
ENT.ChassisModel = "{modelPath}"{weaponInfoBlock}

ENT.CanSwitchHeadlights = false
ENT.CanSwitchTurnSignals = false

ENT.ChassisMass = {mass:.0f}
ENT.TurretOffset = {vec(turretPos)}
ENT.PitchAngMax = {-wtPitchMax + turretTilt:.2f}
ENT.PitchAngMin = {-wtPitchMin + turretTilt:.2f}
ENT.MaxYawSpeed = {poweredYawSpeed:.1f}
ENT.TurretDamage = {cannon["damage"]}
ENT.TurretBlastRadius = {cannon["blastRadius"]}
ENT.TurretRecoilForce = {cannon["recoilForce"]:.1f}
-- Turning in place uses the raw engine torque, scaled for differential ratio below
ENT.TurnInPlaceTorqueMultiplier = {35000.0 * massScale * 3.0 / maxTorque:.2f}

DEFINE_BASECLASS("base_glide_tank")

local CurTime = CurTime
local IsValid = IsValid
local Clamp = math.Clamp
local Abs = math.abs
local Max = math.max
local Min = math.min
local NormalizeAngle = math.NormalizeAngle

{wtShellsLua}

function ENT:GetGears()
    return {{
{nl.join(gearLines)}
    }}
end

function ENT:IsReversing()
    return self:GetGear() < 0
end

-- Glide's spawn menu only lists categories registered here
list.Set("GlideCategories", "War Thunder", {{name = "War Thunder", icon = "glide/icons/tank.png"}})

function ENT:SetupDataTables()
    BaseClass.SetupDataTables(self)
    self:NetworkVar("Entity", "WTMachineGun")
end

-- Original War Thunder sounds
{nl.join(soundShared)}
{smokeSharedSetup}{turretRingSetup}
{nl.join(firstPerson)}

-- War Thunder: real turret yaw & pitch rates; without engine power the drive falls back to hand-crank speed
ENT.WTManualYawSpeed = {manualYaw:.1f}
ENT.WTManualPitchSpeed = {manualPitchSpeed:.1f}
local POWERED_YAW_SPEED = {poweredYawSpeed:.1f}
local POWERED_PITCH_SPEED = {poweredPitchSpeed:.1f}

function ENT:UpdateTurret(driver, dt, current_ang)
    local powered = self:GetEngineState() == 2
    local last_pitch = current_ang[1]

    self.MaxYawSpeed = powered and POWERED_YAW_SPEED or self.WTManualYawSpeed{limitBlock}

    local ang, is_aiming_at_target = BaseClass.UpdateTurret(self, driver, dt, current_ang){yawClampBlock}

    local pitch_speed = powered and POWERED_PITCH_SPEED or self.WTManualPitchSpeed
    local pitch_step = pitch_speed * dt
    ang[1] = last_pitch + Clamp(NormalizeAngle(ang[1] - last_pitch), -pitch_step, pitch_step)
    ang[1] = Clamp(ang[1], self.PitchAngMax, self.PitchAngMin)

    return ang, is_aiming_at_target
end

if CLIENT then
    ENT.CameraOffset = Vector(-450, 0, {turretPos[2] + 120.0:.1f})
    ENT.WTHideCrew = true
{nl.join(soundClient)}{projectileTrailPatch}{smokeClientSetup}{tankActivateWeapon}

    function ENT:OnPostInitialize()
        BaseClass.OnPostInitialize(self)

        local mins, maxs = self:GetModelBounds()
        mins[1] = Min(mins[1], {turretPos[0] - turretReach:.0f})
        mins[2] = Min(mins[2], {turretPos[1] - turretReach:.0f})
        mins[3] = Min(mins[3], -32)
        maxs[1] = Max(maxs[1], {turretPos[0] + turretReach:.0f})
        maxs[2] = Max(maxs[2], {turretPos[1] + turretReach:.0f})
        self:SetRenderBounds(mins, maxs)
    end

    -- No engine power: replace servo whine with the hand-crank sound (silent if unavailable)
    function ENT:OnUpdateMisc()
        local powered = self:GetEngineState() == 2
        self.WTTurretPoweredSound = self.WTTurretPoweredSound or self.TurrentMoveSound
        local snd = powered and self.WTTurretPoweredSound or self.WTTurretManualSound or self.WTTurretPoweredSound

        if snd ~= self.TurrentMoveSound then
            if self.turretSound then
                self.turretSound:Stop()
                self.turretSound = nil
            end

            self.TurrentMoveSound = snd
        end

        local last_yaw = self.currentTurretAng[2]

        BaseClass.OnUpdateMisc(self)

        -- Glide's volume is tuned for powered speeds (full at 20 deg/s)
        if not powered and self.turretSound then
            local yaw_speed = Abs(NormalizeAngle(self.currentTurretAng[2] - last_yaw)) / Max(FrameTime(), 0.001)
            local volume = self.WTTurretManualSound and Clamp(yaw_speed / self.WTManualYawSpeed, 0, 1) or 0

            self.turretSound:ChangeVolume(volume * self.TurrentMoveVolume)
        end
    end

    -- The crew sits inside the tank
    hook.Add("PrePlayerDraw", "WTGlide.HideCrew", function(ply)
        local vehicle = ply:GlideGetVehicle()

        if IsValid(vehicle) and vehicle.WTHideCrew then return true end
    end)

    local TRACKS = {{
{nl.join(trackLines)}
    }}

    for _, t in ipairs(TRACKS) do
        for i, name in ipairs(t.materials) do
            local mat = Material(name)
            t.materials[i] = not mat:IsError() and mat or nil
        end
    end

    local track_matrix = Matrix()
    local track_offset = Vector()
    local smoke_rack_ang = Angle()

    function ENT:Draw(flags)
        for i, t in ipairs(TRACKS) do
            track_offset[2] = self.trackScroll and self.trackScroll[i] or 0
            track_matrix:SetTranslation(track_offset)

            for _, mat in pairs(t.materials) do
                mat:SetMatrix("$basetexturetransform", track_matrix)
                mat:SetMatrix("$bumptransform", track_matrix)
            end
        end

        BaseClass.Draw(self, flags){smokeClientDraw}
    end

    -- Road wheels ride the ground like War Thunder's suspension (clamped to real fender travel)
    local SUSPENSION = {{
{nl.join(suspensionLines)}
    }}
    local WHEEL_LIFT = {lift:.1f}
    local VISUAL_DROOP = {visualDroop:.2f}
    local VISUAL_BUMP = {visualBump:.2f}
    local suspension_pos = Vector()

    function ENT:UpdateSuspension()
        if not self.suspensionBones then return end

        for i, s in ipairs(SUSPENSION) do
            local bone = self.suspensionBones[i]

            if bone then
                suspension_pos[2] = Clamp(self:GetWheelOffset(s.wheel) + WHEEL_LIFT, -VISUAL_DROOP, VISUAL_BUMP)
                self:ManipulateBonePosition(bone, suspension_pos, false)
            end
        end
    end

    -- spin: rolls with physics wheel `wheel`; steer: turns by `angle` degrees at full steering
    local WHEELS = {{
{nl.join(wheelBoneLines)}
    }}

    function ENT:OnActivateMisc()
        BaseClass.OnActivateMisc(self)

        self.wheelBones = {{}}

        for i, w in ipairs(WHEELS) do
            self.wheelBones[i] = {{spin = self:LookupBone(w.spin), steer = w.angle ~= 0 and self:LookupBone(w.steer) or nil}}
        end

        self.suspensionBones = {{}}

        for i, s in ipairs(SUSPENSION) do
            self.suspensionBones[i] = self:LookupBone(s.bone)
        end

        self.mgYawBone = self:LookupBone("{aaYaw.name if aaYaw else ""}")
        self.mgPitchBone = self:LookupBone("{aaPitch.name if aaPitch else ""}"){smokeClientActivate}
    end
{smokeClientCleanup}
    local spin_ang, steer_ang = Angle(), Angle()
    local mg_ang = Angle()

    function ENT:OnUpdateAnimations()
        if not self.wheelBones then return end

        self.trackScroll = self.trackScroll or {{}}
        self.lastTrackSpin = self.lastTrackSpin or {{}}

        for i, t in ipairs(TRACKS) do
            local spin = self:GetWheelSpin(t.wheel)
            local delta = (spin - (self.lastTrackSpin[i] or spin) + 180) % 360 - 180

            self.trackScroll[i] = ((self.trackScroll[i] or 0) + delta * t.scale) % 1
            self.lastTrackSpin[i] = spin
        end

        self:UpdateSuspension()

        -- Bones are Y-up (studiomdl $upaxis Y): rolling is around bone Z, steering around bone Y (pitch slot)
        local steering = self:GetSteering()

        for i, w in ipairs(WHEELS) do
            local b = self.wheelBones[i]

            if b.spin then
                spin_ang[2] = self:GetWheelSpin(w.wheel)
                self:ManipulateBoneAngles(b.spin, spin_ang, false)
            end

            if b.steer then
                steer_ang[1] = -steering * w.angle
                self:ManipulateBoneAngles(b.steer, steer_ang, false)
            end
        end

        -- Roof machine gun: its body angle is relative to the hull, the bones to the turret
        local mg = self:GetWTMachineGun()

        if IsValid(mg) and (self.mgYawBone or self.mgPitchBone) and self.currentTurretAng then
            local body_ang = mg:GetLastBodyAngle()

            if self.mgYawBone then
                mg_ang[1] = NormalizeAngle(body_ang[2] - self.currentTurretAng[2])
                mg_ang[2] = 0
                mg_ang[3] = 0
                self:ManipulateBoneAngles(self.mgYawBone, mg_ang, false)
            end

            if self.mgPitchBone then
                mg_ang[1] = 0
                mg_ang[2] = -NormalizeAngle(body_ang[1])
                mg_ang[3] = 0
                self:ManipulateBoneAngles(self.mgPitchBone, mg_ang, false)
            end

            if Abs(body_ang[1] - (self.wtShadowMgPitch or 999)) > 0.05 or Abs(NormalizeAngle(body_ang[2] - (self.wtShadowMgYaw or 999))) > 0.05 then
                self.wtShadowMgPitch = body_ang[1]
                self.wtShadowMgYaw = body_ang[2]
                self:MarkShadowAsDirty()
            end
        end
    end
end

if SERVER then
{smokeServerSetup}    local WT_TORQ_A = {torqA:.4f}
    local WT_TORQ_B = {torqB:.4f}
    local WT_TORQ_C = {torqC:.4f}
    local WT_SHIFT_TIME = {shiftTime:.2f}
    local WT_NEUTRAL_RATIO = {neutralRatio:.2f}
    local WHEEL_MID_X = {wheelMidX:.2f}
    local WHEEL_LOADS = {{{wheelLoadsLiteral}}}
    local WHEEL_DRIVEN = {{{wheelDrivenLiteral}}}

    -- War Thunder non-CVT engine torque curve: quadratic torque(rpm / maxRPM) across discrete gears
    function ENT:GetTransmissionTorque(gear, min_torque, max_torque)
        local ratios = self.gearRatios
        local ratio = ratios and ratios[gear]
        if not ratio or ratio == 0 then return 0 end

        local torque = max_torque

        if min_torque ~= max_torque then
            local x = Clamp(self:GetFlywheelRPM() / Max(self:GetMaxRPM(), 1), 0.1, 1.15)
            local curve = Clamp(WT_TORQ_A * x * x + WT_TORQ_B * x + WT_TORQ_C, 0.45, 2.2)
            torque = max_torque * curve
        end

        torque = torque * (1 - self.clutch) * ratio * self:GetDifferentialRatio() * self:GetTransmissionEfficiency()

        return gear < 0 and -torque or torque
    end

    -- Engine RPM from ground speed so wheelspin on slopes/mud never causes premature upshifts
    function ENT:TransmissionToEngineRPM(gear, self_tbl)
        local ratios = self_tbl.gearRatios
        local ratio = ratios and ratios[gear]
        if not ratio then return 0 end

        return self_tbl.forwardSpeed / {radius:.1f} * 60 / (2 * math.pi) * ratio * self:GetDifferentialRatio() * 60 / (2 * math.pi)
    end

    function ENT:GetTransmissionMaxRPM(gear, self_tbl)
        local ratios = self_tbl.gearRatios
        local ratio = self_tbl.isTurningInPlace and WT_NEUTRAL_RATIO or (ratios and ratios[gear] or 1)

        return self:GetFlywheelRPM() / Max(ratio, 0.05) / self:GetDifferentialRatio()
    end

    -- War Thunder discrete multi-gear & multi-reverse automatic gearbox (replaces CVT)
    function ENT:AutoGearSwitch(throttle, self_tbl)
        if (self_tbl.switchCD or 0) > 0 then return end

        local current_gear = self:GetGear()
        local input_throttle = self:GetInputFloat(1, "accelerate", self_tbl)
        local input_brake = self:GetInputFloat(1, "brake", self_tbl)
        local speed = self_tbl.forwardSpeed
        local min_rpm = self:GetMinRPM()
        local max_rpm = self:GetMaxRPM()

        -- Handle direction changes cleanly at low speed
        if current_gear >= 0 then
            if speed < 45 and input_brake > 0.2 and input_throttle < 0.1 then
                self:SwitchGear(-1, 0.12)

                return
            end
        else
            if speed > -45 and input_throttle > 0.2 and input_brake < 0.1 then
                self:SwitchGear(1, 0.12)

                return
            end
        end

        if current_gear == 0 then
            if input_throttle > 0.1 then
                self:SwitchGear(1, 0)
            elseif input_brake > 0.2 then
                self:SwitchGear(-1, 0)
            end

            return
        end

        -- Avoid shifting on severe wheelspin
        if Abs(self_tbl.avgForwardSlip) > 4 then return end

        local now = CurTime()
        local upshift_rpm = max_rpm * 0.94
        local lower_max_rpm = max_rpm * 0.76
        local lower_force_rpm = max_rpm * 0.62
        local hold_active = now < (self_tbl.wtShiftLockUntil or 0)

        if current_gear > 0 then
            local gear_rpm = self:TransmissionToEngineRPM(current_gear, self_tbl)
            local downshift_rpm = min_rpm + (max_rpm - min_rpm) * (input_throttle > 0.1 and 0.40 or 0.25)

            if current_gear < self_tbl.maxGear and input_throttle > 0.1 and speed > 15 and gear_rpm >= upshift_rpm then
                self_tbl.wtShiftLockUntil = now + 0.35
                self:SwitchGear(current_gear + 1, WT_SHIFT_TIME)
            elseif current_gear > 1 then
                -- Only downshift if the lower gear itself sits safely below upshift RPM (prevents 1<->2 hunting on wide steps)
                local lower_rpm = self:TransmissionToEngineRPM(current_gear - 1, self_tbl)

                if lower_rpm <= lower_max_rpm and (not hold_active or lower_rpm <= max_rpm * 0.58) and (gear_rpm <= downshift_rpm or lower_rpm <= lower_force_rpm) then
                    local target = current_gear - 1

                    while target > 1 and self:TransmissionToEngineRPM(target - 1, self_tbl) <= max_rpm * 0.72 do
                        target = target - 1
                    end

                    self:SwitchGear(target, WT_SHIFT_TIME)
                end
            end
        else
            local gear_rpm = -self:TransmissionToEngineRPM(current_gear, self_tbl)
            local downshift_rpm = min_rpm + (max_rpm - min_rpm) * (input_brake > 0.1 and 0.40 or 0.25)

            if current_gear > self_tbl.minGear and input_brake > 0.1 and speed < -15 and gear_rpm >= upshift_rpm then
                self_tbl.wtShiftLockUntil = now + 0.35
                self:SwitchGear(current_gear - 1, WT_SHIFT_TIME)
            elseif current_gear < -1 then
                local lower_rpm = -self:TransmissionToEngineRPM(current_gear + 1, self_tbl)

                if lower_rpm <= lower_max_rpm and (not hold_active or lower_rpm <= max_rpm * 0.58) and (gear_rpm <= downshift_rpm or lower_rpm <= lower_force_rpm) then
                    local target = current_gear + 1

                    while target < -1 and -self:TransmissionToEngineRPM(target + 1, self_tbl) <= max_rpm * 0.72 do
                        target = target + 1
                    end

                    self:SwitchGear(target, WT_SHIFT_TIME)
                end
            end
        end
    end

    -- Discrete WT shift pause with crisp clutch re-engagement so gear changes never stall momentum
    function ENT:SwitchGear(index, cooldown)
        local prev = self:GetGear()
        if prev == index then return end

        if self.minGear and self.maxGear then
            index = Clamp(index, self.minGear, self.maxGear)
            if prev == index then return end
        end

        local dir_change = prev ~= 0 and index ~= 0 and ((prev > 0) ~= (index > 0))
        local delay = cooldown ~= nil and cooldown or WT_SHIFT_TIME

        self.switchCD = index == 0 and 0 or (dir_change and Max(delay, 0.18) or delay)
        self.clutch = (index == 0 or dir_change) and 0.9 or 0.22
        self:SetGear(index)
    end

    -- Per-wheel static CoG load balance: prevents nose-heavy/tail-heavy sag while preserving true WT weight transfer
    function ENT:UpdateWheelParameters()
        BaseClass.UpdateWheelParameters(self)

        local base_spring = self:GetSpringStrength()
        local base_damper = self:GetSpringDamper()
        local base_fwd = self:GetForwardTractionMax()
        local base_side_max = self:GetSideTractionMax()
        local base_side_min = self:GetSideTractionMin()

        for i, w in ipairs(self.wheels) do
            if IsValid(w) then
                local factor = WHEEL_LOADS[i] or 1
                local grip_factor = Clamp(factor, 0.65, 1.35)
                local p = w.params

                p.springStrength = base_spring * factor
                p.springDamper = base_damper * factor
                p.forwardTractionMax = base_fwd * grip_factor
                p.sideTractionMax = base_side_max * grip_factor
                p.sideTractionMin = base_side_min * grip_factor
            end
        end
    end

    -- Balanced front/rear and left/right power distribution honoring WT driven axles and wheel midpoint
    function ENT:UpdatePowerDistribution()
        self.shouldUpdatePowerDistribution = false

        local front_count, rear_count = 0, 0
        local left_count, right_count = 0, 0

        for i, w in ipairs(self.wheels) do
            if IsValid(w) then
                local state = w.state
                local is_driven = WHEEL_DRIVEN[i] ~= false

                state.isFrontWheel = w.params.basePos[1] >= WHEEL_MID_X
                state.isOnRightSide = w.params.basePos[2] > 0

                if is_driven then
                    if state.isFrontWheel then
                        front_count = front_count + 1
                    else
                        rear_count = rear_count + 1
                    end

                    if state.isOnRightSide then
                        right_count = right_count + 1
                    else
                        left_count = left_count + 1
                    end
                end
            end
        end

        local front_share = 0.5 + self:GetPowerDistribution() * 0.5
        local rear_share = 1 - front_share
        local front_dist = front_count > 0 and (front_share / front_count) or 0
        local rear_dist = rear_count > 0 and (rear_share / rear_count) or 0
        local left_dist = left_count > 0 and (0.5 / left_count) or 0
        local right_dist = right_count > 0 and (0.5 / right_count) or 0

        for i, w in ipairs(self.wheels) do
            if IsValid(w) then
                if WHEEL_DRIVEN[i] ~= false then
                    w.state.distributionFactor = w.state.isFrontWheel and front_dist or rear_dist
                    w.sideDistributionFactor = w.state.isOnRightSide and right_dist or left_dist
                else
                    w.state.distributionFactor = 0
                    w.sideDistributionFactor = 0
                end
            end
        end
    end

    ENT.SpawnPositionOffset = Vector(0, 0, 50)
{nl.join(soundServer)}

    function ENT:OnWeaponFire(weapon, slot_index)
        local shell_idx = weapon and weapon.wtShellIndex
        if not shell_idx then
            return true
        end

        if self:WaterLevel() > 2 then
            return false
        end

        if self.isCannonInsideWall then
            weapon.nextFire = 0

            return false
        end

        local shell = WT_SHELLS[shell_idx] or WT_SHELL
        local aim_pos = self:GetTurretAimPosition()
        local projectile_pos = self:GetProjectileStartPos()
        local dir = aim_pos - projectile_pos
        dir:Normalize()

        local projectile = Glide.FireProjectile(projectile_pos, dir:Angle(), self:GetDriver(), self)
        if IsValid(projectile) then
            projectile.damage = shell.Damage
            projectile.radius = shell.BlastRadius
            projectile:SetProjectileSpeed(shell.Speed)
            projectile:SetProjectileGravity(shell.Gravity)
            projectile:SetSmokeColor(shell.SmokeColor)
            projectile:SetNW2Vector("WTMuzzlePos", projectile_pos)

            if shell.Model ~= "" then
                projectile:SetModel(shell.Model)
                projectile:SetMaterial("")
            else
                projectile:SetMaterial("phoenix_storms/concrete0")
            end

            if shell.IsKinetic then
                -- APFSDS / APDS / APCR / solid AP: direct kinetic impact with sparks & momentum, no HE explosion fireball
                local impact_scale = shell.ImpactScale

                function projectile:Explode()
                    if self.hasExploded then return end
                    self.hasExploded = true

                    if CurTime() <= self.lifeTime then
                        local hit_pos = self:GetPos()
                        local vel = self.velocity
                        local hit_dir = (vel and vel:LengthSqr() > 1) and vel:GetNormalized() or self:GetForward()
                        local tr = util.TraceLine({{
                            start = hit_pos - hit_dir * 24,
                            endpos = hit_pos + hit_dir * 32,
                            filter = {{self, self:GetOwner()}},
                            mask = MASK_SHOT
                        }})

                        local pos = tr.Hit and tr.HitPos or hit_pos
                        local normal = tr.Hit and tr.HitNormal or -hit_dir
                        local attacker = IsValid(self.attacker) and self.attacker or self

                        if tr.Hit and IsValid(tr.Entity) then
                            local dmg = DamageInfo()
                            dmg:SetAttacker(attacker)
                            dmg:SetInflictor(self)
                            dmg:SetDamage(self.damage)
                            dmg:SetDamageType(bit.bor(DMG_DIRECT, DMG_AIRBOAT))
                            dmg:SetDamagePosition(pos)
                            dmg:SetDamageForce(hit_dir * self.damage * 45)
                            tr.Entity:TakeDamageInfo(dmg)

                            local hit_phys = tr.Entity:GetPhysicsObject()
                            if IsValid(hit_phys) then
                                hit_phys:ApplyForceOffset(hit_dir * self.damage * 45, pos)
                            end
                        end

                        local mat = tr.Hit and tr.MatType or MAT_CONCRETE
                        local in_water = mat == MAT_SLOSH or bit.band(util.PointContents(pos), CONTENTS_WATER) ~= 0
                        local is_metal = mat == MAT_METAL or mat == MAT_GRATE or mat == MAT_VENT or mat == MAT_COMPUTER

                        if in_water then
                            local splash = EffectData()
                            splash:SetOrigin(pos)
                            splash:SetScale(Clamp(impact_scale * 6, 4, 14))
                            util.Effect("watersplash", splash, true, true)
                            sound.Play("ambient/water/water_splash" .. math.random(1, 3) .. ".wav", pos, 90, math.random(85, 110), 0.95)
                        elseif is_metal then
                            local spark = EffectData()
                            spark:SetOrigin(pos)
                            spark:SetNormal(normal)
                            spark:SetMagnitude(impact_scale)
                            spark:SetScale(impact_scale)
                            spark:SetRadius(impact_scale * 2)
                            util.Effect("MetalSpark", spark, true, true)
                            util.Effect("ManhackSparks", spark, true, true)
                            sound.Play("physics/metal/metal_solid_impact_bullet" .. math.random(1, 4) .. ".wav", pos, 95, math.random(78, 105), 1)
                        elseif mat == MAT_DIRT or mat == MAT_SAND or mat == MAT_GRASS or mat == MAT_FOLIAGE or mat == MAT_SNOW then
                            sound.Play("physics/surfaces/sand_impact_bullet" .. math.random(1, 4) .. ".wav", pos, 90, math.random(82, 108), 0.95)
                        elseif mat == MAT_WOOD then
                            sound.Play("physics/wood/wood_solid_impact_bullet" .. math.random(1, 5) .. ".wav", pos, 90, math.random(85, 108), 0.95)
                        elseif mat == MAT_GLASS then
                            sound.Play("physics/glass/glass_impact_bullet" .. math.random(1, 4) .. ".wav", pos, 90, math.random(85, 108), 0.95)
                        elseif mat == MAT_FLESH or mat == MAT_ALIENFLESH or mat == MAT_BLOODYFLESH or mat == MAT_ANTLION then
                            sound.Play("physics/flesh/flesh_impact_bullet" .. math.random(1, 5) .. ".wav", pos, 88, math.random(85, 108), 0.95)
                        else
                            sound.Play("physics/concrete/concrete_impact_bullet" .. math.random(1, 4) .. ".wav", pos, 92, math.random(80, 105), 0.95)
                        end

                        if tr.Hit and not in_water then
                            local impact = EffectData()
                            impact:SetOrigin(pos)
                            impact:SetStart(pos - hit_dir * 16)
                            impact:SetNormal(normal)
                            impact:SetSurfaceProp(tr.SurfaceProps or 0)
                            impact:SetHitBox(tr.HitBox or 0)
                            impact:SetEntity(tr.Entity)
                            util.Effect("Impact", impact, true, true)
                        end
                    end

                    self.attacker = nil
                    self:Remove()
                end
            elseif shell.SmallBlast then
                -- Small-caliber HE / low-filler APHE: crisp turret burst instead of oversized missile fireball
                function projectile:Explode()
                    if self.hasExploded then return end
                    self.hasExploded = true

                    if CurTime() <= self.lifeTime then
                        Glide.CreateExplosion(self, self.attacker, self:GetPos(), self.radius, self.damage, -self:GetForward(), Glide.EXPLOSION_TYPE.TURRET)
                    end

                    self.attacker = nil
                    self:Remove()
                end
            end
        end

        self:EmitSound(self.TurretFireSound, 100, math.random(95, 105), self.TurretFireVolume)
        self:SetNW2Float("WTRecoilTime", CurTime()){reloadScheduleLine}

        local eff = EffectData()
        eff:SetOrigin(projectile_pos + dir * (16 + shell.MuzzleScale * 14))
        eff:SetNormal(dir)
        eff:SetScale(shell.MuzzleScale)
        util.Effect("glide_tank_cannon", eff)

        local phys = self:GetPhysicsObject()
        if self.hasValidPhysics and IsValid(phys) then
            phys:ApplyForceOffset(dir * phys:GetMass() * -shell.RecoilForce, projectile_pos)
        end

        local driver = self:GetDriver()
        if IsValid(driver) then
            Glide.SendViewPunch(driver, -shell.ViewPunch)
        end

        return false
    end

    local mg_pos, mg_pitch_pos = Vector(), Vector()
    local yaw_ang, mg_yaw_ang = Angle(), Angle()

    -- PrimaryAttack of the coaxial MG VSWEP
    local function FireCoaxial(weapon)
        weapon:TakePrimaryAmmo(1)
        weapon:SetNextPrimaryFire(CurTime() + weapon.FireDelay)
        weapon:ShootEffects()

        local vehicle = weapon.Vehicle

        vehicle:FireBullet({{
            pos = vehicle:GetGunPoint(vehicle.coaxOffset),
            ang = vehicle:GetTurretAimDirection():Angle(),
            attacker = vehicle:GetSeatDriver(1),
            damage = weapon.Damage
        }})
    end

    function ENT:OnUpdateFeatures(dt)
        BaseClass.OnUpdateFeatures(self, dt){reloadSoundCheck}{smokeThinkBlock}

        local mg = self:GetWTMachineGun()
        if not IsValid(mg) then return end

        mg:UpdateUser(self:GetSeatDriver(2))

        -- Exact roof MG kinematic chain: TurretOffset + Rot(mgYawOffset, turret_yaw) + Rot(mgPitchOffset, mg_yaw)
        mg_pos:Set(self.mgYawOffset)
{mgRotateLine}
        mg_pitch_pos:Set(self.mgPitchOffset)
        mg_yaw_ang[2] = mg:GetLastBodyAngle()[2]
        mg_pitch_pos:Rotate(mg_yaw_ang)
        mg_pos:Add(mg_pitch_pos)
        mg_pos:Add(self.TurretOffset)
        mg:SetLocalPos(mg_pos)
    end

    -- The camo is in the textures, skip Glide's random paint
    function ENT:GetSpawnColor()
        return Color(255, 255, 255)
    end

    -- Single-differential (clutch-brake) tanks pivot around the braked inner track instead of counter-rotating both
    ENT.WTSingleFlow = {"true" if options["singleFlow"] else "false"}
    -- Wheeled vehicles steer their axles like an armoured car
    ENT.CanTurnInPlace = {"false" if wheeled else "true"}
    ENT.WTTracked = {"false" if wheeled else "true"}

    -- base_glide_tank requires 100% of wheels grounded for neutral turn, which fails on bumpy terrain
    function ENT:EngineThink(dt, self_tbl)
        if not self_tbl.WTTracked then
            return BaseClass.EngineThink(self, dt, self_tbl)
        end

        local input_throttle = self:GetInputFloat(1, "accelerate", self_tbl)
        local input_brake = self:GetInputFloat(1, "brake", self_tbl)
        local input_steer = self:GetInputFloat(1, "steer", self_tbl)
        local amphibious_mode = self.IsAmphibious and self:GetWaterState() > 0

        self_tbl.isTurningInPlace = self_tbl.CanTurnInPlace and not amphibious_mode
            and self_tbl.groundedCount >= Max(2, math.ceil(self_tbl.wheelCount * 0.5))
            and Abs(self_tbl.forwardSpeed) < 100 and Abs(input_steer) > 0.1
            and Abs(input_throttle + input_brake) < 0.1

        if self_tbl.isTurningInPlace then
            self:SetGear(1)

            local throttle = Glide.ExpDecay(self:GetEngineThrottle(), Abs(input_steer), 4, dt)
            self:SetEngineThrottle(throttle)

            local min_rpm = self:GetMinRPM()
            local rpm_range = self:GetMaxRPM() - min_rpm
            local current_power = (self:GetEngineRPM() - min_rpm) / Max(rpm_range, 1)

            current_power = Glide.ExpDecay(current_power, throttle * 0.55, 2.5, dt)
            self:SetFlywheelRPM(min_rpm + rpm_range * current_power)

            local torque = self:GetMaxRPMTorque() * self_tbl.TurnInPlaceTorqueMultiplier * input_steer * throttle
            self_tbl.availableFrontTorque = torque
            self_tbl.availableRearTorque = -torque
            self_tbl.frontBrake = 0
            self_tbl.rearBrake = 0
        else
            BaseClass.EngineThink(self, dt, self_tbl)
        end
    end

    -- Keep road wheels aligned along the hull during neutral/pivot turns so opposite track torques don't fight
    function ENT:UpdateSteering(dt, self_tbl)
        if self_tbl.WTTracked and self_tbl.isTurningInPlace then
            local input_steer = Glide.ExpDecay(self_tbl.inputSteer, self:GetInputFloat(1, "steer"), 4, dt)

            self:SetSteering(input_steer)
            self_tbl.steerAngle[2] = 0
            self_tbl.inputSteer = input_steer
        else
            BaseClass.UpdateSteering(self, dt, self_tbl)
        end
    end

    function ENT:WheelThink(dt, self_tbl)
        BaseClass.WheelThink(self, dt, self_tbl)

        if not self_tbl.WTTracked then return end

        local max_rpm = self:GetTransmissionMaxRPM(self:GetGear(), self_tbl)

        for _, w in Glide.EntityPairs(self_tbl.wheels) do
            if w:GetRPM() < -max_rpm then w:SetRPM(-max_rpm) end
        end

        -- A track carries sprocket pull to whichever road wheels touch the ground
        local count, grounded, av_sum = {{0, 0}}, {{0, 0}}, {{0, 0}}

        for _, w in Glide.EntityPairs(self_tbl.wheels) do
            local side = w.state.isOnRightSide and 2 or 1
            count[side] = count[side] + 1

            if w.state.isOnGround then
                grounded[side] = grounded[side] + 1
                av_sum[side] = av_sum[side] + w.state.angularVelocity
            end
        end

        local input_steer = self_tbl.inputSteer or 0
        local steer_mag = Abs(input_steer)
        local inner_right = input_steer < 0
        local surface_grip = self_tbl.surfaceGrip
        local speed_factor = Clamp(Abs(self_tbl.forwardSpeed) / 700, 0, 1)

        for _, w in Glide.EntityPairs(self_tbl.wheels) do
            local state = w.state
            local side = state.isOnRightSide and 2 or 1

            if grounded[side] > 0 then
                state.angularVelocity = av_sum[side] / grounded[side]
            end

            if state.isOnGround and grounded[side] < count[side] then
                local scale = count[side] / grounded[side]
                state.torque = state.torque * scale
                state.forwardTractionMult = state.forwardTractionMult * scale
            end

            if self_tbl.isTurningInPlace then
                state.sideTractionMult = state.sideTractionMult * 0.15
            elseif steer_mag > 0.1 then
                local brake_scale = Lerp(speed_factor, 0.28, 0.14)

                if state.isOnRightSide == inner_right then
                    state.torque = state.torque * (1 - 0.85 * steer_mag)
                    state.brake = Max(state.brake, brake_scale * steer_mag)
                else
                    state.torque = state.torque * (1 + 0.45 * steer_mag)
                end

                state.sideTractionMult = state.sideTractionMult * Lerp(speed_factor, 0.50, 0.72)
            end

            if state.isOnGround then
                local grip = surface_grip[state.lastSurfaceId] or 1
                local cap = w.params.forwardTractionMax * grip * state.forwardTractionMult * 0.90
                state.torque = Clamp(state.torque, -cap, cap)
            end
        end

        if not self_tbl.WTSingleFlow or not self_tbl.isTurningInPlace then return end

        for _, w in Glide.EntityPairs(self_tbl.wheels) do
            local state = w.state

            if state.torque < 0 then
                state.torque = 0
                state.brake = 1
            end
        end
    end

    function ENT:CreateFeatures()
        local phys = self:GetPhysicsObject()
        if IsValid(phys) then
            local mins, maxs = phys:GetAABB()
            local sx, sy, sz = (maxs[1] - mins[1]) * 0.0254, (maxs[2] - mins[2]) * 0.0254, (maxs[3] - mins[3]) * 0.0254
            -- x64 cestudiomdl can write 4-12x inflated multi-hull inertia into .phy; cap to tapered hull box inertia
            local m = phys:GetMass() * 0.65 / 12
            local cur = phys:GetInertia()
            phys:SetInertia(Vector(Min(cur[1], m * (sy * sy + sz * sz)), Min(cur[2], m * (sx * sx + sz * sz)), Min(cur[3], m * (sx * sx + sy * sy))))
        end

        self.flywheelMass = {flywheelMass:.1f}
        self:SetMinRPM({minRPM:.0f})
        self:SetMaxRPM({maxRPM:.0f})
        self:SetDifferentialRatio({diff:.3f})
        -- War Thunder non-CVT engine: rated torque at redline with quadratic RPM torque curve (see GetTransmissionTorque)
        self:SetMinRPMTorque({maxTorque * 0.75:.0f})
        self:SetMaxRPMTorque({maxTorque:.0f})
        self.engineBrakeTorque = {maxTorque * 40.0 / 35.0:.0f}
        self:SetBrakePower({20000.0 * massScale * perWheel:.0f})
        -- Suspension calibrated to hull mass, rest sag, and per-wheel static CoG load balance
        self:SetSuspensionLength({restComp + lift:.1f})
        self:SetSpringStrength({springStrength:.0f})
        self:SetSpringDamper({springDamper:.0f})
        -- Traction calibrated for WT feel: tracked avoids wheelies, wheeled avoids rollover while staying planted
        self:SetForwardTractionMax({(16000.0 if not wheeled else 32000.0) * massScale * perWheel:.0f})
        self:SetSideTractionMultiplier({(800.0 if not wheeled else 650.0) * massScale * perWheel:.0f})
        self:SetSideTractionMax({(12000.0 if not wheeled else 10500.0) * massScale * perWheel:.0f})
        self:SetSideTractionMin({(10000.0 if not wheeled else 7500.0) * massScale * perWheel:.0f})

        self:SetMaxSteerAngle({maxSteer:.1f})
        self:SetSteerConeMaxSpeed({steerMaxSpeed:.0f})
        self:SetSteerConeMaxAngle({steerMaxAngle:.2f})
        self:SetSteerConeChangeRate({steerChangeRate:.1f})
        self:SetCounterSteer({counterSteer:.2f})
{nl.join(rollingLines)}

        self:CreateSeat({vec(seatPos)}, Angle(0, 270, 0), Vector(0, 150, 0), true)
{nl.join(weaponLines)}

{nl.join(wheelLines)}

        -- The model already shows wheels and tracks
        for _, w in ipairs(self.wheels) do
            Glide.HideEntity(w, true)

            if self.WTTracked then
                local s = Min(w:GetRadius() * 0.45, 9.5)
                w.state.traceData.mins = Vector(-s, -s, 0)
                w.state.traceData.maxs = Vector(s, s, w:GetRadius() * 0.5)
            end
        end
    end

    -- Muzzle from turret angles: server bone matrices are stale (they read as hull origin)
    local gun_pivot = {vec([a - b for a, b in zip(gunPivot, turretPos)])}
    local muzzle_offset = {vec([a - b for a, b in zip(gamePos(muzzle), gunPivot)] if muzzle else (100, 0, 0))}
    local gun_pos, gun_pitch, turret_yaw = Vector(), Angle(), Angle()

    --- World position of a point given relative to the gun's elevation pivot
    function ENT:GetGunPoint(offset)
        local turret_ang = self:GetTurretAngle()
        gun_pitch[1] = {gunPitchExpr}

        gun_pos:Set(offset)
        gun_pos:Rotate(gun_pitch)
        gun_pos:Add(gun_pivot)
{gunYawRotate}
        gun_pos:Add(self.TurretOffset)

        return self:LocalToWorld(gun_pos)
    end

    function ENT:GetProjectileStartPos()
        return self:GetGunPoint(muzzle_offset)
    end{selectWeaponBlock}{tankWeaponThink}
end

local ang = Angle()
local barrel_recoil_pos = Vector()

function ENT:ManipulateTurretBones(turret_ang)
    if not self.turretBone then
        self.turretBone = self:LookupBone("{turret.name if turret else "bone_turret"}")
        self.gunBone = self:LookupBone("{gun.name if gun else "bone_gun"}")
        self.barrelBone = self:LookupBone("{barrel.name if barrel else "bone_gun_barrel"}")
    end

    if not self.turretBone then return end

{turretBoneManip}

    if CLIENT and (Abs(turret_ang[1] - (self.wtShadowPitch or 999)) > 0.05 or Abs(NormalizeAngle(turret_ang[2] - (self.wtShadowYaw or 999))) > 0.05) then
        self.wtShadowPitch = turret_ang[1]
        self.wtShadowYaw = turret_ang[2]
        self:MarkShadowAsDirty()
    end

    if not self.gunBone then return end

    ang[1] = 0
    ang[2] = -({gunPitchExpr})
    ang[3] = 0

    self:ManipulateBoneAngles(self.gunBone, ang, false)

    if CLIENT and self.barrelBone then
        local elapsed = CurTime() - self:GetNW2Float("WTRecoilTime", -10)
        local recoil_dist = 0

        if elapsed >= 0 and elapsed < (0.05 + WT_SHELL.RecoilRecover) then
            if elapsed < 0.05 then
                recoil_dist = (elapsed / 0.05) * WT_SHELL.BarrelRecoil
            else
                local t = (elapsed - 0.05) / WT_SHELL.RecoilRecover
                recoil_dist = (1 - t) * (1 - t) * WT_SHELL.BarrelRecoil
            end
        end

        barrel_recoil_pos[1] = -recoil_dist
        self:ManipulateBonePosition(self.barrelBone, barrel_recoil_pos, false)
    end
end
'''

# ---- aircraft (base_glide_plane / base_glide_heli) ----

# animated (gear) and Lua driven (controls, wheels, rotors) nodes; the rest follows them
AIRCRAFT_BONE_RE = re.compile(r"gear_\d*[lrc]\d*|wheel\d*_\d*[lrc]|(?:aileron|flaperon)\d*_[lr]|elevator\d*|rudder\d*|prop01_\d+|nozzle\d+_\d+|jet_flame\d*")
# jet nozzle petals and intake ramps (animtree ~nozzle_N: p_nozzle_N over the whole a2d timeline)
AIRCRAFT_NOZZLE_RE = re.compile(r"nozzle\d+_\d+")
# (thrust, p_nozzle) knots: p_nozzle 1 is the closed nozzle (MiG-29 exit r 0.29 m), 0 fully open (0.47 m); closed at idle, opening with thrust
NOZZLE_MAP = ((0.0, 1.0), (1.0, 0.0))
NOZZLE_SAMPLES = 5
AIRCRAFT_GEAR_RE = re.compile(r"gear_\d*[lrc]\d*") # the animtree's p_gear_* nodes; the a2d runs retracted -> extended
# Chute-named bodywork can be compartment covers; respect native HideNodes instead of deleting by name.
AIRCRAFT_HIDDEN_RE = re.compile(r"flare\d+|prop0[23]_\d+|.*_dmg")
# the outer skin of the damage model, not the parts inside it or the moving gear
AIRCRAFT_SKIN_RE = re.compile(r"(fuse|wing|tail|fin|elevator|aileron|flap|rudder|stab|keel|nose)\d*(_[lr])?\d*_dm")
# Glide's GTA V jet (gtav_lazer) is tuned for a ~500 unit long airframe; turning torque must grow with inertia (~length^2)
AIRCRAFT_REF_LENGTH = 500.0
CONTROL_ANGLES = {"GetElevator": 20.0, "GetAileron": 20.0, "GetRudder": 25.0}
SEQ_FPS = 30

def isAircraft(blk:dict):
	return "fm" in (blk or {})

def isHelicopter(blk:dict):
	return "helicopter" in (blk or {})

def hasCountermeasures(blk:dict):
	slots = (blk or {}).get("WeaponSlots")
	if not isinstance(slots, dict):
		return True
	slotList = slots.get("WeaponSlot") or []
	for slot in (slotList if isinstance(slotList, list) else [slotList]):
		if not isinstance(slot, dict):
			continue
		presets = slot.get("WeaponPreset") or []
		for preset in (presets if isinstance(presets, list) else [presets]):
			if not isinstance(preset, dict):
				continue
			ws = preset.get("Weapon") or []
			for w in (ws if isinstance(ws, list) else [ws]):
				if isinstance(w, dict) and w.get("trigger") == "countermeasures":
					return True
	return False

def findAircraftBlk(assetPath:str, modelName:str):
	"""gamedata/flightmodels/<model>.blk with its flight model as "fm" and weapon blks as "weaponBlk", or None"""
	d = findGameRoot(assetPath)

	if d is None:
		return None

	vfs = VROMFS(path.join(d, "aces.vromfs.bin"))
	low = modelName.lower()
	norm = low.replace("-", "_")
	name = f"gamedata/flightmodels/{low}.blk"
	fmFiles = [f for f in vfs.files if f.startswith("gamedata/flightmodels/") and f.count("/") == 2 and f.endswith(".blk")]

	if name not in vfs.files:
		name = next((f for f in fmFiles if path.basename(f)[:-4].replace("-", "_") == norm), None)

	blk = vfs.readBlk(name) if name else None

	if blk is None:
		for f in fmFiles:
			try:
				b = vfs.readBlk(f)
			except Exception:
				continue

			if str(b.get("model", "")).lower().replace("-", "_") == norm:
				name, blk = f, b
				break

	if blk is None:
		return None

	fmFile = str(blk.get("fmFile") or f"fm/{path.basename(name)}").lower()

	try:
		blk["fm"] = vfs.readBlk(f"gamedata/flightmodels/{fmFile}")
	except (KeyError, ValueError):
		blk["fm"] = {}

	from util.wtweapons import reloadTime, ammoCount
	gameplay = vfs.readBlk("config/gameplay.blk")
	for w in aircraftWeapons(blk):
		w["weaponBlk"] = vfs.readBlk(str(w.get("blk", "")).lower())
		if w.get("trigger") in ("cannon", "machinegun", "guns"):
			ammoCount(w)
			w["arcadeReload"] = reloadTime(blk, w, gameplay)

	return blk

def findAircraftCollision(assetPath:str, modelName:str):
	"""Aircraft keep their <model>_collision in a separate *aircraft_logic.grp under res/"""
	from glob import glob
	from parse.gameres import GameResourcePack

	res = path.dirname(path.abspath(assetPath))

	while path.basename(res).lower() != "res":
		if path.dirname(res) == res:
			return None

		res = path.dirname(res)

	for grp in glob(path.join(res, "*aircraft_logic.grp")) + glob(path.join(res, "*", "*aircraft_logic.grp")):
		asset = next((a for a in GameResourcePack(grp).getPackedFiles() if a.name == f"{modelName}_collision"), None)

		if asset is not None:
			return asset

	return None

def builtinPreset(blk:dict):
	"""The first preset of weapon slot 0 (the guns every loadout has)"""
	slots = ((blk or {}).get("WeaponSlots") or {}).get("WeaponSlot") or []
	slot = next((s for s in (slots if isinstance(slots, list) else [slots]) if s.get("index") == 0), {})
	preset = slot.get("WeaponPreset") or {}

	return (preset[0] if isinstance(preset, list) else preset) or {}

def aircraftWeapons(blk:dict):
	w = builtinPreset(blk).get("Weapon") or []

	return [x for x in (w if isinstance(w, list) else [w]) if isinstance(x, dict) and not x.get("dummy")] + (blk or {}).get("loadoutGuns", [])

def aircraftHiddenNodes(names:list[str], blk:dict):
	"""Model nodes to drop: state-only meshes and the pylons/pods of loadouts other than the built-in guns"""
	slots = (blk or {}).get("WeaponSlots") or {}
	asList = lambda v: [v] if isinstance(v, str) else (v or [])
	hidden = set(asList((slots.get("HideNodes") or {}).get("node"))) - set(asList((builtinPreset(blk).get("ShowNodes") or {}).get("node")))

	return hidden | {n for n in names if AIRCRAFT_HIDDEN_RE.fullmatch(n)}

def aircraftCollisionNodes(names:list[str]):
	return {n for n in names if AIRCRAFT_SKIN_RE.fullmatch(n)} or set(names)

def aircraftKeepBones(skeleton):
	return {n.name for n in skeleton.getNodes() if AIRCRAFT_BONE_RE.fullmatch(n.name)} if skeleton else set()

def _mat(tm):
	import numpy as np

	return np.array(tm, dtype = float)

def _qvv(v):
	"""4x4 from an a2d sample (quat xyzw, translation, scale)"""
	import numpy as np

	x, y, z, w = v[:4]
	m = np.eye(4)
	m[:3, :3] = np.array((
		(1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)),
		(2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)),
		(2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)),
	)) * v[7:10]
	m[:3, 3] = v[4:7]

	return m

def poseWorld(skeleton, local:dict, only = None):
	"""{node idx: Dagor world 4x4} with the a2d `local` transforms of nodes matching `only` (bind pose for the rest)"""
	world = {}

	for n in skeleton.getNodes(): # parents come first
		L = _qvv(local[n.name]) if n.name in local and (only is None or only.fullmatch(n.name)) else _mat(n.tm)
		world[n.idx] = world[n.parent.idx] @ L if n.parent is not None else L

	return world

def _euler(R):
	"""SMD rotation (x, y, z radians, R = Rz Ry Rx)"""
	from math import asin, atan2

	return atan2(R[2][1], R[2][2]), asin(max(-1.0, min(1.0, -R[2][0]))), atan2(R[1][0], R[0][0])

def poseSMD(skeleton, kept:list, world:dict):
	"""One SMD skeleton frame of the rotation-free reduced skeleton (GeomNodeTree.getReducedSMD) posed by `world`"""
	import numpy as np

	M = np.diag((1.0, 1.0, -1.0)) # Dagor -> SMD mirror
	bones = {}
	lines = []

	for i, n in enumerate(kept):
		# the bone moves like its node: world delta from the bind pose, applied to the rotation-free rest
		rest = np.eye(4)
		rest[:3, 3] = _mat(n.wtm)[:3, 3]
		bones[n.idx] = world[n.idx] @ np.linalg.inv(_mat(n.wtm)) @ rest
		L = np.linalg.inv(bones[n.parent.idx]) @ bones[n.idx] if n.parent is not None else bones[n.idx]
		R = M @ L[:3, :3] @ M
		p = M @ L[:3, 3] * VERTEX_SCALE
		lines.append(f"{i} {p[0]:.4f} {p[1]:.4f} {p[2]:.4f} " + " ".join(f"{a:.6f}" for a in _euler(R)))

	return lines

def nozzlePoses(skeleton, a2d):
	"""{bone: [(SMD position offset, Source Angle (p, y, r)) per p_nozzle sample]} relative to the rest pose"""
	from math import degrees

	kept = skeleton.getReducedBones(aircraftKeepBones(skeleton))[0]
	parse = lambda line: [float(v) for v in line.split()[1:]]
	rest = [parse(l) for l in poseSMD(skeleton, kept, poseWorld(skeleton, {}))]
	out = {}

	for k in range(NOZZLE_SAMPLES):
		lines = poseSMD(skeleton, kept, poseWorld(skeleton, a2d.sample(a2d.duration * k / (NOZZLE_SAMPLES - 1)), AIRCRAFT_NOZZLE_RE))

		for n, line, r in zip(kept, lines, rest):
			if AIRCRAFT_NOZZLE_RE.fullmatch(n.name):
				v = parse(line)
				# SMD R = Rz Ry Rx is Source's AngleMatrix(pitch = y, yaw = z, roll = x)
				out.setdefault(n.name, []).append((tuple(a - b for a, b in zip(v[:3], r[:3])), (degrees(v[4]), degrees(v[5]), degrees(v[3]))))

	return {k: v for k, v in out.items() if any(abs(x) > 0.01 for p, a in v for x in p + a)}

def exhausts(skeleton):
	"""[(Source centre, radius)] of the nozzles behind the middle of the airframe (nozzle3/4 on the MiG-29 are intakes)"""
	groups = {}

	for n in skeleton.getNodes():
		if AIRCRAFT_NOZZLE_RE.fullmatch(n.name):
			groups.setdefault(n.name.split("_")[0], []).append(gamePos(n))

	out = []

	for pts in groups.values():
		c = tuple(sum(p[i] for p in pts) / len(pts) for i in range(3))

		if c[0] < 0 and len(pts) > 4:
			out.append((c, sum(((p[1] - c[1]) ** 2 + (p[2] - c[2]) ** 2) ** 0.5 for p in pts) / len(pts)))

	return out

def gearDuration(fm:dict, fallback:float = 3.333333):
	"""Normalized actuator travel / rate; the A2D timeline only describes the poses."""
	from math import isfinite
	try:
		speed = float(fm.get("GearActuatorSpeed", 0))
	except (TypeError, ValueError):
		return fallback
	return 1 / speed if isfinite(speed) and 0.01 <= speed <= 100 else fallback


def gearSequences(skeleton, keepBones:set[str], a2d, fm:dict = None):
	"""Glide's LandingGearAnims sequences from the a2d gear nodes (start = retracted, end = extended)"""
	kept = skeleton.getReducedBones(keepBones)[0]
	nodes = skeleton.getReducedSMD(kept).split("skeleton")[0]
	frames = max(round(gearDuration(fm or {}, a2d.duration) * SEQ_FPS), 1)
	# shortcut: WT's relative aileron tracks are centred at 0.5; other controller families need their animtree mapping.
	neutral = {n: v for n, v in a2d.sample(a2d.duration * 0.5).items() if re.fullmatch(r"aileron\d*_[lr]", n)}
	def pose(t):
		local = dict(neutral)
		local.update({n: v for n, v in a2d.sample(t).items() if AIRCRAFT_GEAR_RE.fullmatch(n)})
		return poseSMD(skeleton, kept, poseWorld(skeleton, local))
	poses = [pose(a2d.duration * f / frames) for f in range(frames + 1)]
	smd = lambda seq: nodes + "skeleton\n" + "\n".join(f"time {k}\n" + "\n".join(p) for k, p in enumerate(seq)) + "\nend\n"

	return {
		"idle": smd([poseSMD(skeleton, kept, poseWorld(skeleton, neutral))]),
		"gear_down": smd([poses[-1]]),
		"move_gear_up": smd(poses[::-1]),
		"gear_up": smd([poses[0]]),
		"move_gear_down": smd(poses),
	}

def smdAxis(node, axis = (0.0, 1.0, 0.0)):
	"""A node-local Dagor axis in the reduced skeleton's bone space (model axes, SMD mirrored)"""
	import numpy as np

	a = _mat(node.wtm)[:3, :3] @ np.array(axis)
	a = a / (np.linalg.norm(a) or 1)

	return (float(a[0]), float(a[1]), float(-a[2]))

def controlSurfaces(model):
	"""[(bone, Glide input getter, SMD hinge axis, degrees at full input)]: War Thunder hinges them on their local Y
	(animtree rotateNode dirAxis); the sign makes positive Glide input push the trailing edge the way it should."""
	import numpy as np

	skeleton = model.skeleton
	out = []

	for obj in model:
		m = re.fullmatch(r"(aileron|flaperon)\d*_([lr])|(elevator)\d*|(rudder)\d*", obj.name)
		node = skeleton.getNodeByName(obj.name) if m and skeleton is not None and not obj.skinned else None
		idx = {i for f in obj.faces for i in f}

		if node is None or not idx:
			continue
		# Nested flaperon pieces inherit the hinge; rotating both doubles their travel.
		if m[1] == "flaperon" and node.parent and re.fullmatch(r"flaperon\d*_[lr]", node.parent.name):
			continue

		M = np.array((1.0, 1.0, -1.0))
		centre = np.mean([model.getVertex(i, True, node) for i in idx], axis = 0) - _mat(node.wtm)[:3, 3] * VERTEX_SCALE
		move = np.cross(smdAxis(node), centre * M) # trailing edge motion for a small positive turn (SMD: y up, z right)

		if m[1]: # roll right: left aileron down, right aileron up
			getter, sign = "GetAileron", -np.sign(move[1]) * (1 if m[2] == "l" else -1)
		elif m[3]: # pitch down: trailing edge down
			getter, sign = "GetElevator", -np.sign(move[1])
		else: # yaw right: trailing edge right
			getter, sign = "GetRudder", np.sign(move[2])

		out.append((obj.name, getter, smdAxis(node), float(sign or 1) * CONTROL_ANGLES[getter]))

	return out

def aircraftWheels(skeleton, a2d, fm:dict):
	"""[(wheel node, Source pos with the gear down, radius, steers)] from the wheel_[lrc] nodes and the FM struts"""
	world = poseWorld(skeleton, a2d.sample(a2d.duration), AIRCRAFT_GEAR_RE) if a2d else None
	gear = (fm or {}).get("Gear") or {}
	wheels = []

	for n in skeleton.getNodes():
		m = re.fullmatch(r"wheel_(\d*)([lrc])", n.name)

		if not m:
			continue

		w = world[n.idx] if world else _mat(n.wtm)
		strut = gear.get(f"Strut{m[2].upper()}{m[1]}") or gear.get(f"Strut{m[2].upper()}") or {}
		radius = float(strut.get("WheelRadus", 0.35)) * VERTEX_SCALE
		wheels.append((n.name, (w[0][3] * VERTEX_SCALE, w[2][3] * VERTEX_SCALE, w[1][3] * VERTEX_SCALE), radius, m[2] == "c"))

	return wheels

def aircraftMass(fm:dict):
	mass = (fm or {}).get("Mass") or {}

	return min(float(mass.get("EmptyMass", 5000)) + float(mass.get("MaxFuelMass0", 0)), 50000)

def aircraftGuns(skeleton, blk:dict):
	"""[(class, [Source muzzle positions], fire delay, damage, weapon)] grouped by trigger and weapon."""
	guns = {}

	for w in aircraftWeapons(blk):
		node = skeleton.getNodeByName(str(w.get("emitter", ""))) or skeleton.getNodeByName(str(w.get("flash", "")))

		if w.get("trigger") in ("cannon", "machinegun", "guns", "additional gun"):
			if node is None:
				raise ValueError(f"Missing aircraft gun emitter: {w.get('emitter')}")
			guns.setdefault((w["trigger"], w.get("blk", ""), w.get("emitter") if w["trigger"] == "additional gun" else None), []).append((w, gamePos(node)))

	out = []

	from util.wtweapons import ammoCount
	for trigger, entries in guns.items():
		w = dict(entries[0][0], bullets=sum(ammoCount(w) for w, _ in entries))
		muzzles = [p for _, p in entries]
		wb = w.get("weaponBlk", {})
		bullet = wb.get("bullet") or {}
		cal = float((bullet[0] if isinstance(bullet, list) else bullet).get("caliber", 0.0127)) * 1000 # m
		out.append(("explosive_cannon" if cal >= 20 else "base", muzzles, 1 / (max(float(wb.get("shotFreq", 10)), 0.1) * len(muzzles)), round(max(cal, 5) * 2.5), w))

	return out

def exportAircraftSounds(gameRoot:str, blk:dict, outDir:str):
	"""Resolve exact unit/weapon event references; missing events keep Glide's defaults."""
	from util.wtsound import SoundBank, Renderer, readStrings, writeWav, finish, SOURCE_RATE
	import numpy as np

	soundDir = path.join(gameRoot, "sound")
	if not path.isfile(path.join(soundDir, "masterbank.strings.bank")):
		return {}
	strings = readStrings(path.join(soundDir, "masterbank.strings.bank"))
	stringsLower = {k.lower(): (k, v) for k, v in strings.items()}
	try:
		studio = VROMFS(path.join(gameRoot, "aces.vromfs.bin")).readBlk("config/sound_studio.blk")
	except Exception:
		studio = {}
	makedirs(outDir, exist_ok = True)
	out, banks, sources = {"guns": {}}, {}, {}

	def resolve(bankName, event):
		canonical, guid = stringsLower.get(event.lower(), (event, None))
		if not guid:
			raise ValueError(f"Missing FMOD event {event}")
		if bankName not in banks:
			banks[bankName] = SoundBank(soundDir, bankName)
		bank = banks[bankName]
		bank.decode(bank.walk(guid))
		return bank, guid, canonical

	def save(stem, pcm, loop = False):
		if not len(pcm) or np.max(np.abs(pcm)) < 1e-6:
			raise ValueError(f"Silent FMOD render: {stem}")
		writeWav(path.join(outDir, stem + ".wav"), finish(pcm), SOURCE_RATE, loop)
		return stem

	norm = lambda s: s.lower().replace("_", "").replace("-", "")
	for w in aircraftWeapons(blk):
		ref = w.get("blk", "")
		if ref in out["guns"] or w.get("trigger") not in ("cannon", "machinegun", "guns", "additional gun"):
			continue
		cfg = w.get("weaponBlk", {}).get("gunSound", {})
		event = f'event:/{cfg.get("pathStudio", "")}/{cfg.get("outside", "")}'
		try:
			bank, guid, event = resolve("aircraft_guns", event)
			# shortcut: per-shot close samples, not FMOD's distance/cone/first-last-shot mixer.
			stem = norm(re.sub(r"^(cannon_|gun_)|(_gun)?_outside$", "", str(cfg.get("outside", ""))))
			pairs = [(bank.sample(bank.waves[i.wave])[0], g) for g in bank.walk(guid)
				if (i := bank.instruments.get(g)) and i.wave in bank.waves]
			groups = (
				[p for p in pairs if re.search(r"(?:^|_)(?<!first_)(?<!last_)close-\d+$", p[0])],
				[p for p in pairs if re.search(r"(?:^|_)(?<!start_)(?<!end_)(?<!last_)(?:shot|singleshot|fast)[-_]\d+$", p[0]) and not p[0].startswith("body_")],
				[p for p in pairs if re.search(r"(?:^|_)(?:first_close|start_shot|first|start)[-_]\d+$", p[0]) and "far" not in p[0]],
			)
			shots = []
			for grp in groups:
				if grp:
					shots = sorted([p for p in grp if norm(p[0]).startswith(stem)] or [p for p in grp if norm(p[0]).startswith(stem[:4])] or grp)
					break
			if not shots:
				raise ValueError(f"No single-shot close samples in {event}")
			renderer = Renderer(bank, {"on_shot": 1})
			prefix = f"gun{len(out['guns'])}"
			out["guns"][ref] = [save(f"{prefix}_{n}", renderer.instrument(g)) for n, (_, g) in enumerate(shots[:4])]
			sources[ref] = {"event": event, "samples": [name for name, _ in shots[:4]], "cockpitEvent": cfg.get("cockpit")}
		except Exception as e:
			log.log(f"Aircraft gun sound unavailable ({ref}): {e}", 2)

	engine = (blk.get("Sound") or {}).get("Engine")
	if engine and isHelicopter(blk):
		try:
			cfg = studio[engine]
			loops, provenance = [], []
			for group in ("engines", "propellers"):
				outside = cfg[group]["outside"]
				events = [(key, value) for key, value in outside.items() if key.startswith("event") and isinstance(value, str) and value]
				if not events:
					raise ValueError(f"Missing {group} events for {engine}")
				for key, name in events:
					event = f'event:/{outside["path"]}/{name}'
					bank, guid, event = resolve("aircraft_engines", event)
					# shortcut: healthy nominal-RPM exterior mix; add live FMOD controllers for cockpit/load/distance fidelity.
					params = {"load": 0.5, "broken": 0, "rotor_broken": 0, "depth": -1000, "Distance": 0}
					for layout in bank.events[guid].layouts:
						param = bank.layouts[layout][0]
						pname, lo, hi, default = bank.params.get(param, ("", 0, 0, 0))
						if pname in ("rpm", "rpm2", "rpm_result") or pname.startswith("rpm_result_"):
							params[pname] = hi
					stem = save(f"heli_{len(loops)}", Renderer(bank, params).event(guid, 8), True)
					loops.append(stem)
					provenance.append({"config": f"{engine}/{group}/outside/{key}", "event": event, "params": params})
			# Replace defaults only after both engine and rotor groups have been rendered successfully.
			out["helicopter"] = loops
			sources["helicopter"] = provenance
		except Exception as e:
			log.log(f"Helicopter sound unavailable ({engine}): {e}", 2)
	if engine and not isHelicopter(blk):
		engCfg = (studio.get(engine) or {}) if isinstance(studio.get(engine), dict) else {}
		outside = engCfg.get("outside") or (engCfg.get("engines") or {}).get("outside") or {}
		evName = outside.get("eventBack") or outside.get("eventLod1") or engine
		evPath = outside.get("path", "aircraft/engines")
		event = f"event:/{evPath}/{evName}"
		try:
			bank, guid, event = resolve("aircraft_engines", event)
			# shortcut: three native FMOD operating points crossfaded by power; not the complete RPM/distance simulation.
			loops = {}
			for key, rpm, wep in (("idle", 1000, 0), ("full", 2500, 0), ("wep", 2500, 1)):
				params = {"rpm": rpm, "wep": wep, "distance": 0, "Distance": 0, "depth": -1000, "load": 0.5}
				for layout in bank.events[guid].layouts:
					pname = bank.params.get(bank.layouts[layout][0], ("",))[0]
					if pname.startswith("rpm"):
						params[pname] = rpm
				loops[key] = save(f"engine_{key}", Renderer(bank, params, steadyLoops = True).event(guid, 8), True)
			out["engine"] = loops
			sources["engine"] = {"event": event, "operatingPoints": [[1000, 0], [2500, 0], [2500, 1]], "steadyLoopsOnly": True}
		except Exception as e:
			log.log(f"Aircraft engine sound unavailable ({engine}): {e}", 2)

	try:
		# WT calls the common aircraft landing-gear event 'chasis' (one s).
		event = "event:/" + studio["misc_effects"]["path"] + "/" + studio["misc_effects"]["eventChasis"]
		bank, guid, event = resolve("aircraft_effects", event)
		renderer = Renderer(bank)
		parts = {}
		for g in bank.walk(guid):
			i = bank.instruments.get(g)
			if i and i.wave in bank.waves:
				name = bank.sample(bank.waves[i.wave])[0]
				if name in ("chasis_start", "chasis_loop", "chasis_end"):
					parts[name.removeprefix("chasis_")] = renderer.instrument(g)
		if len(parts) != 3:
			raise ValueError("Incomplete landing gear event")
		# Keep the motor at its native pitch; stop it at the compiled sequence's endpoint.
		out["gear"] = {k: save("gear_" + k, pcm, k == "loop") for k, pcm in parts.items()}
		sources["gear"] = {"event": event, "samples": ["chasis_" + k for k in parts],
			"actuatorSeconds": gearDuration(blk.get("fm") or {})}
	except Exception as e:
		log.log(f"Aircraft landing gear sound unavailable: {e}", 2)

	with open(path.join(outDir, "sources.json"), "w", encoding = "utf-8") as f:
		json.dump(sources, f, indent = 2)
	return out


def jetVolumeRamps(gameRoot:str, volume:dict):
	"""after_burner PS selects four atlas rows per rampTextureOffset (depth/height/radius/rings)."""
	from io import BytesIO
	from PIL import Image
	from parse.material import DDSxTexturePack2

	pack = DDSxTexturePack2(path.join(gameRoot, "content/base/res/fx.dxp.bin"))
	tex = next(t for t in pack.getPackedFiles() if t.name == "afterburneratlastex")
	img = Image.open(BytesIO(tex.getDDS())).convert("RGB")
	row = int(volume["rampTextureOffset"]) * 4
	if row < 0 or row + 4 > img.height:
		raise ValueError("Afterburner ramp outside atlas")
	return [[list(img.getpixel((round(x * (img.width - 1) / 31), y))) for x in range(32)] for y in range(row, row + 4)]


def jetHeatNormal(img):
	"""Convert Dagor RG displacement (neutral 127) to Source normal-map XY; B/A aren't normal/opacity."""
	import numpy as np
	from PIL import Image

	x = np.asarray(img.convert("RGBA"), dtype = np.float32)
	xy = (x[..., :2] - 127) / 255
	z = np.sqrt(np.maximum(0, 1 - (xy * xy).sum(axis = 2)))
	out = np.empty_like(x)
	out[..., :2] = (xy + 1) * 127.5
	out[..., 2] = (z + 1) * 127.5
	out[..., 3] = 255

	return Image.fromarray(np.rint(out).clip(0, 255).astype(np.uint8))

def exportJetHeat(gameRoot:str, addonDir:str, vtfCmd:str):
	"""fx.grp's haze_jet_fx and haze_jet_smooth_fx both reference this distortion texture."""
	from io import BytesIO
	from tempfile import TemporaryDirectory
	from subprocess import run
	from PIL import Image
	from parse.material import DDSxTexturePack2

	pack = DDSxTexturePack2(path.join(gameRoot, "content/base/res/fx.dxp.bin"))
	tex = next(t for t in pack.getPackedFiles() if t.name == "distortion_hot_air_a_tex")
	outDir = path.join(addonDir, "materials/models/wt_glide/fx")
	makedirs(outDir, exist_ok = True)

	with TemporaryDirectory() as temp:
		imgPath = path.join(temp, "distortion_hot_air_a_normal.tga")
		jetHeatNormal(Image.open(BytesIO(tex.getDDS()))).save(imgPath)
		run([vtfCmd, "-file", imgPath, "-output", temp, "-version", "7.2", "-format", "RGBA8888", "-alphaformat", "RGBA8888", "-flag", "NORMAL"], check = True)
		# VTFCmd can report success without writing an image; never emit a dangling material reference.
		from shutil import copyfile
		copyfile(path.join(temp, "distortion_hot_air_a_normal.vtf"), path.join(outDir, "distortion_hot_air_a_normal.vtf"))

	return "models/wt_glide/fx/distortion_hot_air_a_normal"

def aircraftInertia(fm:dict, mass:float):
	"""WT principal moments -> Source kg*m² (WT Y-up, exported at 40 units/m)."""
	values = fm.get("MomentOfInertia")
	empty = float((fm.get("Mass") or {}).get("EmptyMass", 0))
	if not isinstance(values, (list, tuple)) or len(values) != 3 or empty <= 0:
		return None
	values = [float(v) for v in values]
	if not all(isfinite(v) and v > 0 for v in values) or not isfinite(empty):
		return None
	# shortcut: scale the native empty-airframe tensor uniformly for fuel/payload.
	scale = mass / empty * (VERTEX_SCALE * 0.0254) ** 2
	return tuple(values[i] * scale for i in (0, 2, 1))


def generateAircraftLua(className:str, printName:str, modelPath:str, skeleton, blk:dict, a2d = None, surfaces:list = None, heatTexture:str = "", sounds:dict = None, options:dict = None, *, nozzleModel:str = None, weaponBlocks:dict = None):
	fm = blk.get("fm") or {}
	options = {**defaultOptions(blk), **(options or {})}
	sounds = sounds or {}
	soundDir = f"wt/{className}"
	heli = isHelicopter(blk)
	base = "base_glide_heli" if heli else "base_glide_plane"
	node = skeleton.getNodeByName
	mass = min(float(options.get("mass", aircraftMass(fm))), 50000)
	inertia = aircraftInertia(fm, mass) if not heli else None
	inertiaLine = f"        self:GetPhysicsObject():SetInertia({vec(inertia)})" if inertia else ""
	maxSpeed = float(options.get("maxSpeed", 2400))
	engineForce = float(options.get("engineForce", 350))
	positions = [gamePos(n) for n in skeleton.getNodes()]
	length = max(float(fm.get("Length", 0)) * VERTEX_SCALE, max(p[0] for p in positions) - min(p[0] for p in positions), 100.0)
	rot = (length / AIRCRAFT_REF_LENGTH) ** 2
	pilot = node("pilot1") or node("pilot")
	seats = [gamePos(pilot) if pilot else (length * 0.25, 0, 40)] + [gamePos(n) for n in (node("gunner1"),) if n]
	wheels = aircraftWheels(skeleton, a2d, fm)
	suspension = REST_COMPRESSION + BUMP_TRAVEL
	spring = mass * GLIDE_WEIGHT / (max(len(wheels), 1) * REST_COMPRESSION)
	# gtav_lazer's damping ratio (10000 for 1500 spring on a 1500 kg, 3 wheel jet)
	damper = 10000 / sqrt(1500 * 500) * sqrt(spring * mass / max(len(wheels), 1))
	massScale = mass / 1500 # gtav_lazer's mass
	props = [n for n in skeleton.getNodes() if re.fullmatch(r"prop01_\d+", n.name)]
	nl = "\n"

	wheelLines = [
		f"        self:CreateWheel({vec((p[0], p[1], p[2] + BUMP_TRAVEL))}, {{radius = {r:.1f}, steerMultiplier = {1 if steer else 0}, suspensionLength = {suspension:.1f}, "
		f"springStrength = {spring:.0f}, springDamper = {damper:.0f}, brakePower = {2000 * massScale:.0f}, forwardTractionMax = {2600 * massScale:.0f}, sideTractionMultiplier = {250 * massScale:.0f}, "
		f"sideTractionMax = {2400 * massScale:.0f}, sideTractionMin = {800 * massScale:.0f}}})"
		for _, p, r, steer in wheels
	]
	seatLines = [f"        self:CreateSeat({vec(p)}, Angle(0, 270, 10), Vector(0, {length * 0.4:.0f}, 0), true)" for p in seats]
	weaponLines, soundLines = [], []
	for index, (cls, muzzles, delay, damage, weapon) in enumerate(aircraftGuns(skeleton, blk)):
		files = sounds.get("guns", {}).get(weapon.get("blk"), [])
		soundName = f"{className}.Gun{index}"
		if files:
			soundLines.append(f'sound.Add({{name = "{soundName}", channel = CHAN_WEAPON, volume = 1, level = 95, pitch = 100, sound = {{' + ", ".join(json.dumps(f"{soundDir}/{stem}.wav") for stem in files) + '}}})')
		soundOption = f'SingleShotSound = {json.dumps(soundName)}, ' if files else ""
		weaponLines.append(f'        self:CreateWeapon("{cls}", {{MaxAmmo = {weapon["bullets"]}, ReloadDelay = {weapon["arcadeReload"]:.5f}, FireDelay = {delay:.5f}, Damage = {damage}, {soundOption}ProjectileOffsets = {{{", ".join(vec(p) for p in muzzles)}}}}})')
	surfaceLines = [f'        {{bone = "{b}", input = "{g}", axis = Vector({a[0]:.4f}, {a[1]:.4f}, {a[2]:.4f}), angle = {ang:.1f}}},' for b, g, a, ang in surfaces or []]
	# Glide's wheels index in creation order
	spinLines = [f'        {{bone = "{name}", wheel = {k + 1}, axis = Vector({a[0]:.4f}, {a[1]:.4f}, {a[2]:.4f})}},' for k, (name, *_) in enumerate(wheels) for a in [smdAxis(node(name))]]
	# main rotor / propellers spin with power (visual only: Glide's own rotor entities are hidden)
	nozzleLines = [
		f'        {{bone = "{b}", frames = {{' + ", ".join(f"{{Vector({p[0]:.3f}, {p[1]:.3f}, {p[2]:.3f}), Angle({a[0]:.2f}, {a[1]:.2f}, {a[2]:.2f})}}" for p, a in frames) + "}},"
		for b, frames in (nozzlePoses(skeleton, a2d) if a2d else {}).items()
	]
	ex = exhausts(skeleton)
	flameLines = []

	for n in skeleton.getNodes():
		if re.fullmatch(r"jet_flame\d*", n.name):
			c = gamePos(n)
			# Flame-card origins can be inside the fuselage; use the matching physical nozzle.
			c, r = min(ex, key = lambda e: sum((a - b) ** 2 for a, b in zip(e[0], c))) if ex else (c, 20.0)
			flameLines.append(f'        {{bone = "{n.name}", pos = {vec(c)}, radius = {r:.1f}}},')
	exhaustLines = [f"        {{pos = {vec((c[0] - 10, c[1], c[2]))}, scale = {r / 12:.2f}}}," for c, r in ex]
	propLines = [f'        {{bone = "{n.name}", speed = {1500 if n.name == "prop01_1" else 3000}, axis = Vector({a[0]:.4f}, {a[1]:.4f}, {a[2]:.4f})}},' for n in props for a in [smdAxis(n)]]

	if heli:
		props_ = {p.name: p for p in props}
		main, tail = props_.get("prop01_1"), props_.get("prop01_2")
		radius = lambda k, d: float(((fm.get(f"Propeller{k}") or {}).get("Geometry") or {}).get("Radius", d)) * VERTEX_SCALE
		typeLines = [
			f"ENT.MainRotorOffset = {vec(gamePos(main) if main else (0, 0, 120))}",
			f"ENT.TailRotorOffset = {vec(gamePos(tail) if tail else (-length * 0.6, 0, 60))}",
		]
		serverLines = [
			f"    ENT.MainRotorRadius = {radius(0, 6):.0f}",
			f"    ENT.TailRotorRadius = {radius(1, 1):.0f}",
			"    -- The rotor blades are in the chassis model; Glide's rotor entities only do the collisions",
			'    ENT.MainRotorModel = "models/hunter/plates/plate.mdl"',
			'    ENT.MainRotorFastModel = ""',
			'    ENT.TailRotorModel = "models/hunter/plates/plate.mdl"',
			'    ENT.TailRotorFastModel = ""',
			"    ENT.HelicopterParams = {",
			f"        pitchForce = {700 * rot:.0f},",
			f"        yawForce = {700 * rot:.0f},",
			f"        rollForce = {700 * rot:.0f},",
			f"        uprightForce = {1000 * rot:.0f},",
			"    }",
			"",
			"    function ENT:CreateRotors()",
			"        BaseClass.CreateRotors(self)",
			"",
			"        for _, r in ipairs(self.rotors) do",
			"            if IsValid(r) then r:SetNoDraw(true) end",
			"        end",
			"    end",
		]
		clientLines = []
	else:
		typeLines = []
		serverLines = [
			f"    ENT.ReverseTorque = {2000 * massScale:.0f}",
			"    ENT.SteerConeMaxSpeed = 900",
			"    ENT.PlaneParams = {",
			f"        liftAngularDrag = Vector({-20 * rot:.0f}, {-70 * rot:.0f}, {-100 * rot:.0f}), -- (Roll, pitch, yaw)",
			f"        maxSpeed = {maxSpeed:.0f},",
			f"        liftSpeed = {maxSpeed * 0.75:.0f},",
			f"        engineForce = {engineForce:.0f},",
			f"        pitchForce = {5500 * rot:.0f},",
			f"        yawForce = {3500 * rot:.0f},",
			f"        rollForce = {3500 * rot:.0f}",
			"    }",
		]
		# jets sound like gtav_lazer, propeller planes keep base_glide_plane's
		clientLines = [] if props else [
			'    ENT.StartSound = "glide/aircraft/start_4.wav"',
			'    ENT.DistantSoundPath = "glide/aircraft/jet_stream.wav"',
			'    ENT.PropSoundPath = "glide/aircraft/thrust_b11.wav"',
			"    ENT.PropSoundVolume = 0.5",
			"    ENT.PropSoundLevel = 90",
			"    ENT.PropSoundMinPitch = 80",
			"    ENT.PropSoundMaxPitch = 120",
			'    ENT.EngineSoundPath = "glide/aircraft/engine_luxor.wav"',
			"    ENT.EngineSoundLevel = 90",
			"    ENT.EngineSoundVolume = 0.4",
			"    ENT.EngineSoundMinPitch = 103",
			"    ENT.EngineSoundMaxPitch = 132",
			'    ENT.ExhaustSoundPath = "glide/aircraft/distant_laser.wav"',
			"    ENT.ExhaustSoundLevel = 90",
			"    ENT.ExhaustSoundVolume = 0.5",
			"    ENT.ExhaustSoundMinPitch = 55",
			"    ENT.ExhaustSoundMaxPitch = 60",
			'    ENT.ThrustSound = "glide/aircraft/thrust.wav"',
			"    ENT.ThrustSoundMinPitch = 90",
			"    ENT.ThrustSoundMaxPitch = 100",
			"    ENT.ThrustSoundLowVolume = 0.1",
			"    ENT.ThrustSoundHighVolume = 0.4",
		]

	if not hasCountermeasures(blk):
		serverLines.append("    ENT.CountermeasureCount = 0")

	if sounds.get("gear"):
		gear = {k: json.dumps(f"{soundDir}/{v}.wav") for k, v in sounds["gear"].items()}
		serverLines += [
			'    ENT.LandingGearSounds = {[0] = {""}, [1] = {""}, [2] = {""}, [3] = {""}}',
			"",
			"    function ENT:OnLandingGearStateChange(state)",
			"        local moving = state == 1 or state == 3",
			"",
			"        if moving then",
			f'            self:EmitSound({gear["start"]}, 80, 100, 0.7)',
			f'            self.wtGearMotor = self.wtGearMotor or CreateSound(self, {gear["loop"]})',
			"            self.wtGearMotor:PlayEx(0.7, 100)",
			'            self:CallOnRemove("WTGearMotor", function(ent)',
			"                if ent.wtGearMotor then ent.wtGearMotor:Stop() end",
			"            end)",
			"        elseif self.wtGearMoving then",
			"            if self.wtGearMotor then self.wtGearMotor:Stop() end",
			f'            self:EmitSound({gear["end"]}, 80, 100, 0.7)',
			"        end",
			"",
			"        self.wtGearMoving = moving",
			"    end",
		]

	volume = ((blk.get("AfterBurner0") or {}).get("volumetricAfterBurner") or {})
	volumeLua = json.dumps(volume, separators = (",", ":"))
	from util.jetexhaust import rendererLua
	exhaustTexture = blk.get("exhaustTexture", "")
	exhaustRenderer = rendererLua(className, exhaustTexture, volume)
	exhaustFiles = 'AddCSLuaFile("wt_jet_exhaust/volume.lua")\n    AddCSLuaFile("wt_jet_exhaust/exhaust.lua")' if exhaustTexture else ''
	weaponBlocks = weaponBlocks or {}
	weaponInfoLine = f"\n{weaponBlocks['weaponInfo']}" if weaponBlocks.get("weaponInfo") else ""
	clientSetupBlock = f"\n{weaponBlocks['clientSetup']}\n" if weaponBlocks.get("clientSetup") else ""
	nozzleActivate = ""
	nozzleAnimate = ""
	nozzleDraw = ""
	nozzleCleanup = ""
	if nozzleModel:
		nozzleActivate = f'''
        if IsValid(self.wtNozzleModel) then self.wtNozzleModel:Remove() end
        self.wtNozzleModel = ClientsideModel({json.dumps(nozzleModel)}, RENDERGROUP_OPAQUE)

        if IsValid(self.wtNozzleModel) then
            self.wtNozzleModel:SetNoDraw(true)
            self.wtNozzleModel:SetParent(self)
            self.wtNozzleModel:SetLocalPos(vector_origin)
            self.wtNozzleModel:SetLocalAngles(angle_zero)
            self.wtNozzleModel:SetupBones()
        end

        self.wtNozzleBones = {{}}

        for _, n in ipairs(NOZZLES) do
            self.wtNozzleBones[n.bone] = IsValid(self.wtNozzleModel) and self.wtNozzleModel:LookupBone(n.bone) or nil
        end'''
		nozzleAnimate = '''
            local nozzle_bone = self.wtNozzleBones and self.wtNozzleBones[n.bone]

            if IsValid(self.wtNozzleModel) and nozzle_bone then
                self.wtNozzleModel:ManipulateBonePosition(nozzle_bone, LerpVector(t, a[1], b[1]), false)
                self.wtNozzleModel:ManipulateBoneAngles(nozzle_bone, LerpAngle(t, a[2], b[2]), false)
            end'''
		nozzleDraw = '''        if IsValid(self.wtNozzleModel) then
            self.wtNozzleModel:SetSkin(self:GetSkin())
            self.wtNozzleModel:SetupBones()
            self.wtNozzleModel:DrawModel()
        end'''
		nozzleCleanup = '''        if IsValid(self.wtNozzleModel) then
            self.wtNozzleModel:Remove()
            self.wtNozzleModel = nil
        end'''

	drawParts = [p for p in (nozzleDraw, weaponBlocks.get("clientDraw", "")) if p]
	drawMethod = ""
	if drawParts:
		drawMethod = "\n    function ENT:Draw(flags)\n        self:DrawModel(flags)\n\n" + "\n\n".join(drawParts) + "\n    end\n"

	cleanupParts = [p for p in (nozzleCleanup, weaponBlocks.get("clientCleanup", "")) if p]
	cleanupMethods = ""
	if cleanupParts:
		cleanupBody = "\n\n".join(cleanupParts)
		indentedCleanup = "\n".join(("    " + line) if line else "" for line in cleanupBody.splitlines())
		cleanupMethods = (
			"\n    function ENT:OnDeactivateMisc()\n"
			"        BaseClass.OnDeactivateMisc(self)\n\n"
			+ cleanupBody +
			"\n    end\n\n"
			"    function ENT:OnRemove(full_update)\n"
			"        if not full_update then\n"
			+ indentedCleanup +
			"\n        end\n\n"
			"        return BaseClass.OnRemove(self, full_update)\n"
			"    end\n"
		)

	serverSetupBlock = f"\n{weaponBlocks['serverSetup']}\n" if weaponBlocks.get("serverSetup") else ""
	serverCreateFeaturesBlock = f"\n{weaponBlocks['serverCreateFeatures']}" if weaponBlocks.get("serverCreateFeatures") else ""
	serverWeaponThinkBlock = f"\n\n{weaponBlocks['serverWeaponThink']}" if weaponBlocks.get("serverWeaponThink") else ""
	if heli and sounds.get("helicopter"):
		clientLines += [
			'    ENT.StartSound = ""', '    ENT.RotorBeatInterval = 0',
			'',
			'    function ENT:OnActivateSounds()',
			* [f'        self:CreateLoopingSound("wt_heli_{n}", "{soundDir}/{stem}.wav", 85):PlayEx(0, 100)' for n, stem in enumerate(sounds["helicopter"])],
			'    end',
			'',
			'    function ENT:OnUpdateSounds()',
			'        local power = Clamp(self:GetPower(), 0, 1.2)',
			'        local vol = Glide.Config.GetVolume("aircraftVolume") * Clamp(power, 0, 1)',
			'',
			'        for id, snd in pairs(self.sounds) do',
			'            if string.StartWith(id, "wt_heli_") then',
			'                snd:ChangePitch(Clamp(power * 100, 1, 120))',
			'                snd:ChangeVolume(vol)',
			'            end',
			'        end',
			'',
			'        local dying = self:GetIsEngineDying() and LocalPlayer():GlideGetVehicle() == self',
			'',
			'        if dying and not self.sounds.engineWarning and self.EngineFailSound ~= "" then',
			'            self:CreateLoopingSound("engineWarning", self.EngineFailSound, 130):PlayEx(self.EngineFailVolume, 130)',
			'        elseif not dying and self.sounds.engineWarning then',
			'            self.sounds.engineWarning:Stop()',
			'            self.sounds.engineWarning = nil',
			'        end',
			'    end',
		]
	if sounds.get("engine") and not heli:
		clientLines += [f'    ENT.{key} = ""' for key in ("StartSound", "DistantSoundPath", "PropSoundPath", "EngineSoundPath", "ExhaustSoundPath", "ThrustSound")]
		clientLines += [
			"",
			"    function ENT:OnActivateSounds()",
			* [f'        self:CreateLoopingSound("wt_{k}", "{soundDir}/{v}.wav", 90):PlayEx(0, 100)' for k, v in sounds["engine"].items()],
			"    end",
			"",
			"    function ENT:OnUpdateSounds()",
			"        BaseClass.OnUpdateSounds(self)",
			"",
			"        local p = self:GetPower()",
			"        local thrust = Clamp(p - 1, 0, 1)",
			"        local wep = Clamp((thrust - 0.8) / 0.2, 0, 1)",
			'        local volume = Clamp(p, 0, 1) * Glide.Config.GetVolume("aircraftVolume")',
			"        local weights = {idle = 1 - thrust, full = thrust * (1 - wep), wep = wep}",
			"",
			"        for key, weight in pairs(weights) do",
			'            local snd = self.sounds["wt_" .. key]',
			"",
			"            if snd then",
			"                snd:ChangePitch(100)",
			"                snd:ChangeVolume(volume * weight)",
			"            end",
			"        end",
			"    end",
		]

	headerExtras = "\n".join(block for block in (nl.join(typeLines), nl.join(soundLines)) if block)
	headerExtras = f"\n{headerExtras}" if headerExtras else ""
	clientBlock = f"\n{nl.join(clientLines)}" if clientLines else ""
	exhaustBlock = f"{nl.join('    ' + line for line in exhaustFiles.splitlines())}\n" if exhaustFiles else ""
	def _luaTable(rows):
		return "{\n" + nl.join(rows) + "\n    }" if rows else "{}"
	featureBlocks = [b for b in (inertiaLine, nl.join(seatLines), nl.join(weaponLines), serverCreateFeaturesBlock.lstrip("\n"), nl.join(wheelLines)) if b]
	featureBody = "\n\n".join(featureBlocks)
	if featureBody:
		featureBody += "\n\n"

	return f'''AddCSLuaFile()

-- Generated by Dagor Asset Explorer
ENT.Type = "anim"
ENT.Base = "{base}"
ENT.PrintName = "{printName}"

ENT.GlideCategory = "War Thunder"
ENT.ChassisModel = "{modelPath}"{weaponInfoLine}{headerExtras}

DEFINE_BASECLASS("{base}")

local IsValid = IsValid
local Clamp = math.Clamp
local Max = math.max
local Min = math.min

-- Glide's spawn menu only lists categories registered here
list.Set("GlideCategories", "War Thunder", {{name = "War Thunder", icon = "glide/icons/tank.png"}})

if CLIENT then
    ENT.CameraOffset = Vector({-length * 1.2:.0f}, 0, {length * 0.2:.0f})
    ENT.WTHideCrew = false{clientBlock}{clientSetupBlock}

    -- The crew sits inside the cockpit
    hook.Add("PrePlayerDraw", "WTGlide.HideCrew", function(ply)
        local vehicle = ply:GlideGetVehicle()

        if IsValid(vehicle) and vehicle.WTHideCrew then return true end
    end)

    -- bone = turns by `angle` degrees around `axis` at full input (bones are the model's axes, Y up)
    local SURFACES = {_luaTable(surfaceLines)}

    local WHEELS = {_luaTable(spinLines)}

    local PROPS = {_luaTable(propLines)}

    -- Bone pose (offset, angles) at evenly spaced War Thunder p_nozzle values 0..1
    local NOZZLES = {_luaTable(nozzleLines)}

    -- Native nozzle positions; the original cards are hidden and the plume is a three-dimensional mesh.
    local FLAMES = {_luaTable(flameLines)}

    -- Glide afterburner effects at the jet nozzles, for jets without flame meshes
    local EXHAUSTS = {_luaTable(exhaustLines)}

    ENT.ExhaustPositions = {{}}
    ENT.EngineFireOffsets = {{}}

    for _, e in ipairs(EXHAUSTS) do
        ENT.ExhaustPositions[#ENT.ExhaustPositions + 1] = e.pos
        ENT.EngineFireOffsets[#ENT.EngineFireOffsets + 1] = {{offset = e.pos, angle = Angle(270, 0, 0), scale = e.scale * 0.5}}
    end

    local Effect = util.Effect

    function ENT:OnUpdateParticles()
        BaseClass.OnUpdateParticles(self)

        local power = self:GetPower()
        if power < 0.5 or #FLAMES > 0 then return end

        local throttle = self:GetThrottle()
        local eff = EffectData()

        for _, e in ipairs(EXHAUSTS) do
            eff:SetEntity(self)
            eff:SetOrigin(self:LocalToWorld(e.pos))
            eff:SetAngles(self:GetAngles())
            eff:SetScale(e.scale)
            eff:SetMagnitude(power)
            Effect("glide_afterburner", eff, true)

            if throttle > 0.1 then
                eff:SetMagnitude(throttle * power)
                eff:SetRadius(15 * e.scale)
                Effect("glide_afterburner_flame", eff, true)
            end
        end
    end

    local VOLUME = util.JSONToTable([=[{volumeLua}]=])

{exhaustRenderer}
    -- thrust -> p_nozzle
    local NOZZLE_MAP = {{{", ".join(f"{{{a}, {b}}}" for a, b in NOZZLE_MAP)}}}

    local function NozzleParam(x)
        if x <= NOZZLE_MAP[1][1] then return NOZZLE_MAP[1][2] end

        for i = 2, #NOZZLE_MAP do
            local a, b = NOZZLE_MAP[i - 1], NOZZLE_MAP[i]
            if x <= b[1] then return Lerp((x - a[1]) / (b[1] - a[1]), a[2], b[2]) end
        end

        return NOZZLE_MAP[#NOZZLE_MAP][2]
    end

    function ENT:OnActivateMisc()
        BaseClass.OnActivateMisc(self)

        local mins, maxs = self:GetRenderBounds()
        local reach = (VOLUME.maxHeight or 0) * {VERTEX_SCALE}
        self:SetRenderBounds(mins - Vector(reach, 40, 40), maxs + Vector(0, 40, 40))
        self.wtBones = {{}}

        for _, bone_list in ipairs({{SURFACES, WHEELS, PROPS, NOZZLES, FLAMES}}) do
            for _, b in ipairs(bone_list) do
                self.wtBones[b.bone] = self:LookupBone(b.bone)
            end
        end

        self.wtPropSpin = 0{nozzleActivate}
    end
{drawMethod}{cleanupMethods}
    local ang = Angle()

    local function Turn(self, bone, axis, degrees)
        bone = self.wtBones[bone]
        if not bone then return end

        ang:Zero()
        ang:RotateAroundAxis(axis, degrees)
        self:ManipulateBoneAngles(bone, ang, false)
    end

    function ENT:OnUpdateAnimations()
        if not self.wtBones then return end

        for _, s in ipairs(SURFACES) do
            local getter = self[s.input]
            Turn(self, s.bone, s.axis, getter and getter(self) * s.angle or 0)
        end

        for _, w in ipairs(WHEELS) do
            Turn(self, w.bone, w.axis, self:GetWheelSpin(w.wheel) or 0)
        end

        self.wtPropSpin = (self.wtPropSpin + self:GetPower() * FrameTime()) % 360

        for _, p in ipairs(PROPS) do
            Turn(self, p.bone, p.axis, (self.wtPropSpin * p.speed) % 360)
        end

        -- Glide's plane power spools smoothly: 0 off, 1 idle, 2 full throttle (the throttle itself is the raw key input).
        -- The nozzle glows while the engine runs, the plume grows over the last fifth of thrust. Helicopters keep theirs hidden.
        local power = self.GetThrottle and self:GetPower() or 0
        local thrust = Clamp(power - 1, 0, 1)
        self.wtThrust = thrust
        self.wtGlow = Clamp(power, 0, 1) * (0.25 + 0.75 * thrust)

        local target_flame = Clamp((thrust - 0.8) * 5, 0, 1)
        local easing = target_flame > (self.wtFlameScale or 0) and VOLUME.preNominalEasingParams or VOLUME.postNominalEasingParams
        local seconds = Max((easing or {{}}).animationTime or 0.2, 0.01)
        self.wtFlameScale = math.Approach(self.wtFlameScale or 0, target_flame, FrameTime() / seconds)

        for _, f in ipairs(FLAMES) do -- DrawTranslucent draws them instead
            local bone = self.wtBones[f.bone]
            if bone then self:ManipulateBoneScale(bone, vector_origin) end
        end

        if #NOZZLES == 0 then return end

        local f = NozzleParam(thrust) * ({NOZZLE_SAMPLES} - 1)
        if f == self.wtNozzle then return end
        self.wtNozzle = f

        local i = Min(math.floor(f), {NOZZLE_SAMPLES} - 2)
        local t = f - i

        for _, n in ipairs(NOZZLES) do
            local bone = self.wtBones[n.bone]
            local a, b = n.frames[i + 1], n.frames[i + 2]

            if bone then
                self:ManipulateBonePosition(bone, LerpVector(t, a[1], b[1]), false)
                self:ManipulateBoneAngles(bone, LerpAngle(t, a[2], b[2]), false)
            end{nozzleAnimate}
        end
    end
end

if SERVER then
{exhaustBlock}    ENT.ChassisMass = {mass:.0f}
    ENT.SpawnPositionOffset = Vector(0, 0, 60)
    ENT.HasLandingGear = {"true" if a2d else "false"} -- gear_up/gear_down sequences baked from the War Thunder animation
{nl.join(serverLines)}{serverSetupBlock}

    -- The camo is in the textures, skip Glide's random paint
    function ENT:GetSpawnColor()
        return Color(255, 255, 255)
    end

    function ENT:CreateFeatures()
{featureBody}        -- The model's own gear shows the wheels
        for _, w in ipairs(self.wheels) do
            Glide.HideEntity(w, true)
        end

        -- Spawn with the gear down (the bind pose has it retracted)
        if self.HasLandingGear then
            self:ResetSequence("gear_down")
        end
    end{serverWeaponThinkBlock}
end
'''

def writeAddon(addonDir:str, className:str, printName:str, modelPath:str, skeleton, blk:dict, tracks:dict = None, options:dict = None, gameRoot:str = None, a2d = None, surfaces:list = None, vtfCmd:str = None, nozzleModel:str = None, loadout:list = None, labels:dict = None, smoke:dict = None, shell:dict = None):
	entDir = path.join(addonDir, "lua", "entities")
	makedirs(entDir, exist_ok = True)
	sounds = {}

	if isAircraft(blk):
		blk = dict(blk, loadoutGuns=[m["gun"] for m in loadout or [] if "gun" in m])
		volume = (blk.get("AfterBurner0") or {}).get("volumetricAfterBurner")
		if volume and not isHelicopter(blk):
			if not gameRoot:
				raise ValueError("WT HLSL exhaust requires the War Thunder game directory")
			from util.jetexhaust import exportExhaust
			texture = exportExhaust(gameRoot, addonDir, className, volume, vtfCmd)
			blk = dict(blk, exhaustTexture = texture)
		if gameRoot:
			sounds = exportAircraftSounds(gameRoot, blk, path.join(addonDir, "sound", "wt", className))
		from util.wtweapons import aircraftWeaponBlocks
		from util.wtloadout import weaponLabels
		from util.i18n import LANGUAGE
		weaponBlocks = aircraftWeaponBlocks(
			loadout or [],
			(options or {}).get("reloadTimes"),
			guns=[w for _, _, _, _, w in aircraftGuns(skeleton, blk)],
			labels=labels if labels is not None else weaponLabels(gameRoot, LANGUAGE),
		)
		lua = generateAircraftLua(
			className, printName, modelPath, skeleton, blk, a2d, surfaces, "", sounds, options,
			nozzleModel=nozzleModel, weaponBlocks=weaponBlocks,
		)
		with open(path.join(entDir, f"{className}.lua"), "w", encoding = "utf-8") as f:
			f.write(lua)
	elif gameRoot and blk:
		try:
			sounds = exportSounds(gameRoot, blk, path.join(addonDir, "sound", "wt", className), bool((options or {}).get("upgraded", True)))
		except Exception as e: # the addon still works with Glide's default sounds
			log.log(f"War Thunder sound export failed: {e}", 2)

	if not isAircraft(blk):
		manualYaw = manualTraverseSpeed(gameRoot) if gameRoot else MANUAL_TRAVERSE

		with open(path.join(entDir, f"{className}.lua"), "w", encoding = "utf-8") as f:
			f.write(generateLua(className, printName, modelPath, skeleton, blk, tracks, options, sounds, manualYaw, smoke, shell))

	with open(path.join(addonDir, "addon.json"), "w", encoding = "utf-8") as f:
		json.dump({"title": f"[Glide] {printName}", "type": "entity", "tags": ["fun"], "ignore": []}, f, indent = 4)
