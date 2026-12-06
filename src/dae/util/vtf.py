"""VTF conversion helpers with ficool2 VTFLib / VTFEdit++ (VTFCmd.exe) support."""
import shutil
import subprocess
from os import path

from util.enums import (
	TEXTURE_GENERIC,
	TEXTURE_GLASS,
	TEXTURE_MASKED,
	TEXTURE_NORMAL,
	VTF_FORMAT_BC7,
	VTF_FORMAT_DXT5,
	VTF_FORMAT_RGBA8888,
)
from util.misc import LIB_FOLDER

BUNDLED_VTFCMD = path.join(LIB_FOLDER, "VTFcmd.exe")

# Common install locations for ficool2's VTFEdit++ / VTFLib++ VTFCmd.exe
_VTFCMD_SEARCH_CANDIDATES = (
	r"D:\Source_Tools\02_vtf_tool\VTFEdit++\VTFCmd.exe",
	r"C:\Program Files\VTFEdit++\VTFCmd.exe",
	r"C:\Program Files (x86)\VTFEdit++\VTFCmd.exe",
	r"C:\Tools\VTFEdit++\VTFCmd.exe",
	r"D:\Tools\VTFEdit++\VTFCmd.exe",
)

_FICOOL_CACHE: dict[str, bool] = {}


def detectVtfCmd(configuredPath: str = "") -> str:
	"""Return the best available VTFCmd.exe path (explicit user config > ficool2 VTFEdit++ > PATH > bundled)."""
	if configuredPath and configuredPath.strip():
		return configuredPath.strip()

	# Prefer ficool2 VTFLib++ if installed next to lib/ or in common tool locations
	bundledPlus = path.join(LIB_FOLDER, "VTFEdit++", "VTFCmd.exe")
	for cand in (bundledPlus, *_VTFCMD_SEARCH_CANDIDATES):
		if path.isfile(cand):
			return cand

	onPath = shutil.which("VTFCmd.exe") or shutil.which("vtfcmd")
	if onPath and path.isfile(onPath):
		return onPath

	return BUNDLED_VTFCMD


def isFicoolVtfCmd(vtfCmdPath: str) -> bool:
	"""Detect ficool2's VTFLib++ / VTFEdit++ VTFCmd (supports -normal, -srgb, -dilate, -mfilter, BC7, v7.5)."""
	if not vtfCmdPath or not path.isfile(vtfCmdPath):
		return False
	norm = path.normcase(path.abspath(vtfCmdPath))
	if norm in _FICOOL_CACHE:
		return _FICOOL_CACHE[norm]

	# Fast path: VTFLib++.dll sits next to ficool2's VTFCmd.exe
	folder = path.dirname(norm)
	if path.isfile(path.join(folder, "VTFLib++.dll")):
		_FICOOL_CACHE[norm] = True
		return True

	# Fallback: probe -help output for VTFLib++ features
	detected = False
	try:
		res = subprocess.run(
			[vtfCmdPath, "-help"],
			capture_output = True,
			text = True,
			timeout = 5,
			creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0),
		)
		out = (res.stdout or "") + (res.stderr or "")
		detected = ("-srgb" in out and "BC7" in out)
	except (OSError, subprocess.SubprocessError):
		detected = False

	_FICOOL_CACHE[norm] = detected
	return detected


def normalizeVtfFormat(vtfFormat: str, ficool: bool = False) -> str:
	"""Normalize format string; BC7 falls back to DXT5 on legacy Nem's VTFCmd."""
	fmt = (vtfFormat or VTF_FORMAT_DXT5).upper()
	if fmt == VTF_FORMAT_BC7:
		return VTF_FORMAT_BC7 if ficool else VTF_FORMAT_DXT5
	if fmt in (VTF_FORMAT_DXT5, VTF_FORMAT_RGBA8888, "BGRA8888", "DXT1"):
		return fmt
	return VTF_FORMAT_DXT5


def buildVtfCmdArgs(
	vtfCmd: str,
	srcFile: str,
	outDir: str,
	vtfFormat: str = VTF_FORMAT_DXT5,
	texType: int = TEXTURE_GENERIC,
	uiIcon: bool = False,
) -> list[str]:
	"""Build VTFCmd CLI arguments leveraging ficool2 VTFLib++ quality features when available."""
	ficool = isFicoolVtfCmd(vtfCmd)
	if uiIcon:
		fmt = "BGRA8888" if ficool else VTF_FORMAT_RGBA8888
		cmd = [
			vtfCmd,
			"-file", path.normpath(srcFile),
			"-output", path.normpath(outDir),
			"-format", fmt,
			"-alphaformat", fmt,
			"-nomipmaps",
			"-flag", "CLAMPS",
			"-flag", "CLAMPT",
			"-flag", "NOLOD",
			"-nothumbnail",
			"-noreflectivity",
		]
		if ficool:
			cmd += ["-version", "7.4", "-silent"]
		return cmd

	fmt = normalizeVtfFormat(vtfFormat, ficool = ficool)
	cmd = [
		vtfCmd,
		"-file", path.normpath(srcFile),
		"-output", path.normpath(outDir),
		"-format", fmt,
		"-alphaformat", fmt,
	]

	if ficool:
		# VTF 7.5 is required for BC7; VTF 7.4 maximizes GMod compatibility for DXT5/RGBA8888
		ver = "7.5" if fmt == VTF_FORMAT_BC7 else "7.4"
		cmd += ["-version", ver, "-silent"]
		if texType == TEXTURE_NORMAL:
			cmd += ["-normal", "-flag", "NORMAL"]
		else:
			cmd += ["-mfilter", "KAISER"]
			if texType in (TEXTURE_GENERIC, TEXTURE_MASKED, TEXTURE_GLASS):
				cmd += ["-srgb"]
			if texType == TEXTURE_MASKED:
				cmd += ["-dilate"]
	else:
		if texType == TEXTURE_NORMAL:
			cmd += ["-flag", "NORMAL"]

	return cmd


def convertImageToVtf(
	vtfCmd: str,
	srcFile: str,
	outDir: str,
	vtfFormat: str = VTF_FORMAT_DXT5,
	texType: int = TEXTURE_GENERIC,
	uiIcon: bool = False,
) -> str:
	"""Convert a single image file to .vtf using VTFCmd and return the output .vtf path."""
	vtfBin = detectVtfCmd(vtfCmd)
	cmd = buildVtfCmdArgs(vtfBin, srcFile, outDir, vtfFormat = vtfFormat, texType = texType, uiIcon = uiIcon)
	stem = path.splitext(path.basename(srcFile))[0]
	vtfOut = path.join(outDir, f"{stem}.vtf")
	res = subprocess.run(
		cmd,
		capture_output = True,
		text = True,
		creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0),
	)
	if res.returncode != 0 or not path.isfile(vtfOut):
		raise RuntimeError(f"VTFCmd failed for {srcFile} (rc={res.returncode}): {(res.stderr or res.stdout or '').strip()}")
	return vtfOut
