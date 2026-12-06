import sys
import math
import re
from os import path
from ctypes import cdll
from typing import Iterable
from PyQt5.QtCore import QDir, Qt
from PyQt5.QtWidgets import QFileDialog, QDialog

# def getPath(relativePath:str):
# 	return path.abspath(path.join(path.dirname(__file__), relativePath))

def getParentDir(filePath:str, level:int = 1):
	if level <= 0:
		return filePath
	else:
		return getParentDir(path.dirname(filePath), level - 1)

if getattr(sys, "frozen", False):
	ROOT_FOLDER = path.dirname(sys.executable)
else:
	ROOT_FOLDER = getParentDir(path.abspath(__file__), 4)

RES_FOLDER = path.join(ROOT_FOLDER, "res")
LIB_FOLDER = path.join(ROOT_FOLDER, "lib")
UI_FOLDER = path.join(ROOT_FOLDER, "ui")

def getResPath(fileName:str):
	return path.join(RES_FOLDER, fileName)

def loadDLL(name:str):
	dllPath = path.join(LIB_FOLDER, name)

	if not path.exists(dllPath):
		return None
	else:
		return cdll.LoadLibrary(dllPath)

def getUIPath(fileName:str):
	return path.join(UI_FOLDER, fileName)


def matrixMul(A, B):
	if len(A[0]) != len(B):
		raise ValueError("Matrix dimensions do not match")
	
	result = [[0] * len(B[0]) for _ in range(len(A))]
	
	for i in range(len(A)):
		for j in range(len(B[0])):
			for k in range(len(B)):
				result[i][j] += A[i][k] * B[k][j]
	
	return result

def vectorTransform(matrix, vector):
	result = [0] * 3

	for i in range(3):
		for j in range(3):
			result[i] += matrix[i][j] * vector[j]
	
	result[0] += matrix[0][3]
	result[1] += matrix[1][3]
	result[2] += matrix[2][3]

	return result

def matrixToEuler(matrix):
	r11, r12, r13 = matrix[0][:3]
	r21, r22, r23 = matrix[1][:3]

	yaw = math.atan2(r13, math.sqrt(r11**2 + r12**2))

	pitch = math.atan2(-r23, math.sqrt(r21**2 + r22**2))

	roll = math.atan2(r21, r22)

	return pitch, roll, yaw



def openFile(window = None, title:str = "", nameFilters:Iterable = None, shouldAccept = lambda x: True, fileMode:int = QFileDialog.ExistingFiles):
	selectedFolderValid = False

	while not selectedFolderValid:
		dialog = QFileDialog()
		dialog.setWindowTitle(title)
		dialog.setDirectory(QDir.currentPath())
		dialog.setFileMode(fileMode)
		
		# dialog.setOption(QFileDialog.Option.DontUseNativeDialog,True)

		# listView = dialog.findChild(QListView,name = "listView")
		
		# if listView != None:
		#     listView.setSelectionMode(QAbstractItemView.SelectionMode.MultiSelection)
		
		# treeView = dialog.findChild(QTreeView)

		# if treeView != None:
		#     treeView.setSelectionMode(QAbstractItemView.SelectionMode.MultiSelection)
		
		if nameFilters != None:
			dialog.setNameFilters(nameFilters)

		if dialog.exec_() == QDialog.Accepted:
			selectedFolderValid = shouldAccept(dialog)
		else:
			return None
	
	if window != None:
		window.setWindowState(window.windowState() & ~Qt.WindowMinimized | Qt.WindowActive)
		window.activateWindow()
	
	return dialog


powerLabels = (
	" B",
	" KB",
	" MB"
)
powerLabelCnt = len(powerLabels)
power = 2**10

def formatBytes(size):
	n = 0

	while size > power and n < powerLabelCnt:
		size /= power
		n += 1
	
	return str(round(size)) + powerLabels[n]


def isWarThunderDir(folder:str) -> bool:
	"""Return True if folder looks like a War Thunder install root."""
	if not folder or not path.isdir(folder):
		return False
	return (
		path.isfile(path.join(folder, "aces.vromfs.bin"))
		or path.isdir(path.join(folder, "content", "base", "res"))
	)


def defaultMountSubdir(gameDir:str) -> str:
	"""Resolve the best mountable asset subfolder inside a War Thunder directory (fast cold start)."""
	if not gameDir or not path.isdir(gameDir):
		return ""
	for rel in (path.join("content", "base", "res"), "content"):
		cand = path.join(gameDir, rel)
		if path.isdir(cand):
			return cand
	return gameDir


def findWarThunderRootFromPath(anyPath:str) -> str:
	"""Walk upward from an opened asset folder to find the enclosing War Thunder root, or ''."""
	cur = path.abspath(anyPath) if anyPath else ""
	if cur and path.isfile(cur):
		cur = path.dirname(cur)
	for _ in range(8):
		if not cur:
			break
		if isWarThunderDir(cur):
			return cur
		parent = path.dirname(cur)
		if parent == cur:
			break
		cur = parent
	return ""


def _steamLibraryPaths() -> list[str]:
	"""Return Steam library root folders discovered from Windows registry + libraryfolders.vdf."""
	steamRoots = []
	try:
		import winreg
		for hive, subkey, valName in (
			(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
			(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
			(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", "InstallPath"),
		):
			try:
				with winreg.OpenKey(hive, subkey) as key:
					val, _ = winreg.QueryValueEx(key, valName)
					if isinstance(val, str) and path.isdir(val):
						norm = path.normpath(val)
						if norm not in steamRoots:
							steamRoots.append(norm)
			except OSError:
				pass
	except ImportError:
		pass

	for fallback in (r"C:\Program Files (x86)\Steam", r"C:\Program Files\Steam", r"D:\Steam", r"D:\SteamLibrary"):
		if path.isdir(fallback) and path.normpath(fallback) not in steamRoots:
			steamRoots.append(path.normpath(fallback))

	libs = list(steamRoots)
	for root in list(steamRoots):
		vdf = path.join(root, "steamapps", "libraryfolders.vdf")
		if not path.isfile(vdf):
			continue
		try:
			with open(vdf, "r", encoding = "utf-8", errors = "ignore") as f:
				text = f.read()
			for m in re.finditer(r'"path"\s+"([^"]+)"', text):
				libPath = path.normpath(m.group(1).replace("\\\\", "\\"))
				if path.isdir(libPath) and libPath not in libs:
					libs.append(libPath)
		except OSError:
			pass
	return libs


def detectWarThunderDir() -> str:
	"""Auto-detect local War Thunder installation directory via Steam libraries, Gaijin registry, and common paths."""
	for lib in _steamLibraryPaths():
		cand = path.join(lib, "steamapps", "common", "War Thunder")
		if isWarThunderDir(cand):
			return path.normpath(cand)

	try:
		import winreg
		for hive, subkey, valName in (
			(winreg.HKEY_CURRENT_USER, r"Software\Gaijin\WarThunder", "install_dir"),
			(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Steam App 236390", "InstallLocation"),
			(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\Steam App 236390", "InstallLocation"),
		):
			try:
				with winreg.OpenKey(hive, subkey) as key:
					val, _ = winreg.QueryValueEx(key, valName)
					if isinstance(val, str) and isWarThunderDir(val):
						return path.normpath(val)
			except OSError:
				pass
	except ImportError:
		pass

	for drive in ("C", "D", "E", "F"):
		for sub in (
			r"WarThunder",
			r"War Thunder",
			r"Games\WarThunder",
			r"Games\War Thunder",
			r"SteamLibrary\steamapps\common\War Thunder",
		):
			cand = f"{drive}:\\{sub}"
			if isWarThunderDir(cand):
				return path.normpath(cand)

	return ""