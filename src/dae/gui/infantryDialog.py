
from functools import partial
import re
import sys
from os import path
from traceback import format_exc

sys.path.append(path.dirname(path.dirname(path.abspath(__file__))))

import util.log as log
from PyQt5.QtCore import QEventLoop, Qt, pyqtSignal
from PyQt5.QtWidgets import QWidget, QVBoxLayout, QHBoxLayout, QFormLayout, QLabel, QLineEdit, QPushButton, QComboBox, \
	QTableWidget, QTableWidgetItem, QFileDialog, QMessageBox, QHeaderView, QApplication, QAbstractItemView, \
	QDialog, QDialogButtonBox
from util.enums import SETTINGS_DONT_EXPORT_EXISTING_TEXTURES, SETTINGS_EXPORT_GAMEINFO, SETTINGS_EXPORT_SMD, \
	SETTINGS_FORCE_DDS_CONVERSION, SETTINGS_GAMEINFO_PATH, SETTINGS_NO_MDL, SETTINGS_NO_TEX_EXPORT, \
	SETTINGS_OUTPUT_FOLDER, SETTINGS_STUDIOMDL_PATH, SETTINGS_VTFCMD_PATH, SETTINGS_VTF_FORMAT, \
	VTF_FORMAT_BC7, VTF_FORMAT_DXT5, VTF_FORMAT_RGBA8888
from util.i18n import tr
from util.misc import LIB_FOLDER
from util.settings import SETTINGS
from util.vtf import detectVtfCmd
from gui.previewDialog import PreviewDialog, buildMeshParts
from util.infantry import SLOT_LABELS, SLOT_ORDER, assembleCharacter, clearCatalogs, detectInfantryRoot, \
	exportInfantryObj, exportInfantrySource, getCatalog, validateInfantrySourceTools

VTFCMD_PATH = path.join(LIB_FOLDER, "VTFcmd.exe")


class InfantryExportDialog(QDialog):
	def __init__(self, parent, hasCollision:bool):
		super().__init__(parent)
		self.setWindowTitle(tr("Export infantry assembly"))

		layout = QVBoxLayout(self)
		form = QFormLayout()

		self.formatCombo = QComboBox()
		self.formatCombo.addItem(tr("Source Engine (SMD / QC / MDL)"), "source")
		self.formatCombo.addItem(tr("Wavefront OBJ (.obj / .mtl)"), "obj")
		form.addRow(tr("Format"), self.formatCombo)

		self.lodCombo = QComboBox()
		self.lodCombo.addItem(tr("LOD 0 (High detail)"), 0)
		self.lodCombo.addItem(tr("LOD 1 (Recommended for Source / GMod)"), 1)
		self.lodCombo.addItem(tr("LOD 2 (Low poly)"), 2)
		self.lodCombo.setCurrentIndex(1)
		form.addRow(tr("Detail level (LOD)"), self.lodCombo)

		self.modelPathEdit = QLineEdit("wt_infantry")
		form.addRow(tr("Source model folder"), self.modelPathEdit)

		self.collisionCombo = QComboBox()
		if hasCollision:
			self.collisionCombo.addItem(tr("Ragdoll physics ($collisionjoints)"), "ragdoll")
			self.collisionCombo.addItem(tr("Static hull ($collisionmodel)"), "static")
		self.collisionCombo.addItem(tr("None"), "none")
		form.addRow(tr("Collision"), self.collisionCombo)

		self.vtfFormatCombo = QComboBox()
		self.vtfFormatCombo.addItem("DXT5", VTF_FORMAT_DXT5)
		self.vtfFormatCombo.addItem("RGBA8888", VTF_FORMAT_RGBA8888)
		self.vtfFormatCombo.addItem(tr("BC7 (VTFLib++)"), VTF_FORMAT_BC7)
		curVtf = SETTINGS.getValue(SETTINGS_VTF_FORMAT) or VTF_FORMAT_DXT5
		vtfIdx = self.vtfFormatCombo.findData(curVtf)
		self.vtfFormatCombo.setCurrentIndex(vtfIdx if vtfIdx >= 0 else 0)
		form.addRow(tr("VTF texture format"), self.vtfFormatCombo)

		layout.addLayout(form)

		buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
		buttons.accepted.connect(self.accept)
		buttons.rejected.connect(self.reject)
		layout.addWidget(buttons)

		self.formatCombo.currentIndexChanged.connect(self._onFormatChanged)
		self._onFormatChanged()

	def _onFormatChanged(self):
		isSource = self.formatCombo.currentData() == "source"
		self.lodCombo.setCurrentIndex(1 if isSource else 0)
		for w in (self.modelPathEdit, self.collisionCombo, self.vtfFormatCombo):
			w.setEnabled(isSource)

	def values(self) -> dict:
		return {
			"format": self.formatCombo.currentData(),
			"lod": self.lodCombo.currentData(),
			"modelPath": self.modelPathEdit.text().strip().strip("/\\") or "wt_infantry",
			"collision": self.collisionCombo.currentData(),
			"vtfFormat": self.vtfFormatCombo.currentData(),
		}


class InfantryTab(QWidget):
	"""Assemble a War Thunder infantry soldier from pkg_infantry wearables."""
	loaded = pyqtSignal(object, str)

	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)

		self.mainWindow = None
		self.catalog = None
		self.presets = []
		self.busy = False

		layout = QVBoxLayout(self)

		pathRow = QHBoxLayout()
		self.pathEdit = QLineEdit()
		self.pathEdit.setReadOnly(True)
		self.pathEdit.setPlaceholderText(tr("Path to pkg_infantry"))
		self.browseButton = QPushButton(tr("Open pkg_infantry folder"))
		pathRow.addWidget(self.pathEdit, 1)
		pathRow.addWidget(self.browseButton)
		layout.addLayout(pathRow)

		presetRow = QHBoxLayout()
		self.presetCombo = QComboBox()
		self.variantCombo = QComboBox()
		self.previewButton = QPushButton(tr("Preview assembly"))
		self.previewButton.setProperty("primary", True)
		self.exportButton = QPushButton(tr("Export assembly..."))

		presetRow.addWidget(QLabel(tr("Preset")))
		presetRow.addWidget(self.presetCombo, 1)
		presetRow.addWidget(QLabel(tr("Variant")))
		presetRow.addWidget(self.variantCombo, 1)
		presetRow.addWidget(self.previewButton)
		presetRow.addWidget(self.exportButton)
		layout.addLayout(presetRow)

		self.slotTable = QTableWidget(0, 2)
		self.slotTable.setHorizontalHeaderLabels([tr("Slot"), tr("Part")])
		self.slotTable.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
		self.slotTable.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
		self.slotTable.verticalHeader().setVisible(False)
		self.slotTable.setEditTriggers(QAbstractItemView.NoEditTriggers)
		self.slotTable.setSelectionMode(QAbstractItemView.NoSelection)
		layout.addWidget(self.slotTable, 1)

		self.statusLabel = QLabel(tr("Ready"))
		self.statusLabel.setProperty("muted", True)
		layout.addWidget(self.statusLabel)

		self.browseButton.clicked.connect(self.browse)
		self.presetCombo.currentIndexChanged.connect(self.fillSlots)
		self.variantCombo.currentIndexChanged.connect(self.fillSlots)
		self.previewButton.clicked.connect(self.preview)
		self.exportButton.clicked.connect(self.exportAssembly)

		self.presetCombo.setEnabled(False)
		self.variantCombo.setEnabled(False)
		self.previewButton.setEnabled(False)
		self.exportButton.setEnabled(False)

		self.loaded.connect(self.catalogLoaded)

	def setBusy(self, busy:bool, status:str = None):
		self.busy = busy

		for w in (self.browseButton, self.presetCombo, self.variantCombo, self.slotTable):
			w.setEnabled(not busy)

		self.previewButton.setEnabled(not busy and self.catalog is not None)
		self.exportButton.setEnabled(not busy and self.catalog is not None)

		if status is not None:
			self.statusLabel.setText(status)

		if busy:
			QApplication.setOverrideCursor(Qt.WaitCursor)
		else:
			QApplication.restoreOverrideCursor()

	def clear(self):
		clearCatalogs()

		self.catalog = None
		self.presets = []
		self.pathEdit.clear()
		self.presetCombo.clear()
		self.variantCombo.clear()
		self.slotTable.setRowCount(0)
		self.setBusy(False, tr("Ready"))
		self.presetCombo.setEnabled(False)
		self.variantCombo.setEnabled(False)
		self.previewButton.setEnabled(False)
		self.exportButton.setEnabled(False)

	def browse(self):
		if self.mainWindow is None:
			return

		start = path.dirname(self.pathEdit.text()) if self.pathEdit.text() else ""
		folder = QFileDialog.getExistingDirectory(self, tr("Open pkg_infantry folder"), start)

		if not folder:
			return

		det = detectInfantryRoot(folder)

		if det is None:
			QMessageBox.warning(self, tr("Open pkg_infantry folder"), tr("Not a pkg_infantry folder"))
			return

		self.pathEdit.setText(det[0])
		self.setBusy(True, tr("Loading infantry catalog..."))

		# The catalog scans ~200 GRPs (~3 s), keep it off the UI thread
		self.mainWindow.threadPool.start(partial(self.__load__, det))

	def __load__(self, det):
		try:
			catalog = getCatalog(det[0])
			error = ""
		except Exception as e:
			catalog = None
			error = str(e)

		self.loaded.emit(catalog, error)

	def catalogLoaded(self, catalog, error:str):
		self.setBusy(False, tr("Ready"))

		if catalog is None or not catalog.presets:
			QMessageBox.warning(self, tr("Open pkg_infantry folder"), error or tr("No infantry presets found"))
			return

		self.catalog = catalog
		self.presets = catalog.presets

		self.presetCombo.blockSignals(True)
		self.presetCombo.clear()
		self.presetCombo.addItems([p.label for p in self.presets])
		self.presetCombo.setCurrentIndex(0)
		self.presetCombo.blockSignals(False)
		self.presetCombo.setEnabled(True)
		self.previewButton.setEnabled(True)
		self.exportButton.setEnabled(True)

		self.fillSlots()

	def currentPreset(self):
		idx = self.presetCombo.currentIndex()

		return self.presets[idx] if 0 <= idx < len(self.presets) else None

	def fillSlots(self):
		preset = self.currentPreset()

		if preset is None or self.catalog is None:
			self.slotTable.setRowCount(0)

			return

		variants = ["default", *preset.variants]
		current = self.variantCombo.currentText()

		self.variantCombo.blockSignals(True)
		self.variantCombo.clear()
		self.variantCombo.addItems(variants)
		self.variantCombo.setCurrentText(current if current in variants else "default")
		self.variantCombo.blockSignals(False)
		self.variantCombo.setEnabled(bool(preset.variants))

		selected = preset.effectiveSlots(self.variantCombo.currentText())
		slots = [s for s in SLOT_ORDER if s in selected or self.catalog.slotOptions.get(s)]

		self.slotTable.setRowCount(0)
		self.slotTable.setRowCount(len(slots))

		for row, slot in enumerate(slots):
			item = QTableWidgetItem(tr(SLOT_LABELS.get(slot, slot)))
			item.setData(Qt.UserRole, slot)
			self.slotTable.setItem(row, 0, item)

			combo = QComboBox()
			combo.addItem(tr("(none)"), "")

			for tmplName, label in self.catalog.slotOptions.get(slot, ()):
				combo.addItem(label, tmplName)

			index = combo.findData(selected.get(slot, ""))

			if index < 0 and selected.get(slot):
				combo.addItem(selected[slot], selected[slot])
				index = combo.count() - 1

			combo.setCurrentIndex(max(index, 0))
			self.slotTable.setCellWidget(row, 1, combo)

	def currentSlots(self) -> dict:
		slots = {}

		for row in range(self.slotTable.rowCount()):
			combo = self.slotTable.cellWidget(row, 1)
			item = self.slotTable.item(row, 0)

			if combo is not None and item is not None and combo.currentData():
				slots[item.data(Qt.UserRole)] = combo.currentData()

		return slots

	def _assemblyName(self, preset) -> str:
		variant = self.variantCombo.currentText()
		base = f"{preset.id}_{variant}" if variant and variant != "default" else preset.id
		return re.sub(r"[^A-Za-z0-9_.-]+", "_", base).strip("_") or "infantry_soldier"

	def _updateStatus(self, msg:str):
		self.statusLabel.setText(msg)
		QApplication.processEvents(QEventLoop.ExcludeUserInputEvents)

	def _onAssembleProgress(self, step:int, total:int, slot:str):
		self._updateStatus(tr("Assembling ({step}/{total}): {part}...", step = step, total = total, part = tr(SLOT_LABELS.get(slot, slot))))

	def preview(self):
		preset = self.currentPreset()

		if preset is None or self.catalog is None or self.mainWindow is None:
			return

		slots = self.currentSlots()

		if not slots:
			QMessageBox.warning(self, tr("Preview assembly"), tr("No infantry parts selected"))

			return

		self.setBusy(True, tr("Assembling soldier..."))
		QApplication.processEvents(QEventLoop.ExcludeUserInputEvents)

		try:
			model = assembleCharacter(
				self.catalog,
				slots,
				name = self._assemblyName(preset),
				progress = self._onAssembleProgress,
			)
			self._updateStatus(tr("Building 3D preview..."))
			parts = buildMeshParts(model)
		except Exception as e:
			print(format_exc())

			parts = None
			error = str(e)
		else:
			error = ""
		finally:
			self.setBusy(False, tr("Ready"))

		if parts is None:
			QMessageBox.warning(self, tr("Preview assembly"), error)
			return

		PreviewDialog(self.mainWindow, tr("Previewing {file}", file = preset.id), parts).show()

	def exportAssembly(self):
		preset = self.currentPreset()

		if preset is None or self.catalog is None or self.mainWindow is None:
			return

		slots = self.currentSlots()

		if not slots:
			QMessageBox.warning(self, tr("Export infantry assembly"), tr("No infantry parts selected"))
			return

		dlg = InfantryExportDialog(self, hasCollision = self.catalog.baseCollision is not None)
		if dlg.exec_() != QDialog.Accepted:
			return
		opts = dlg.values()

		exportTex = not SETTINGS.getValue(SETTINGS_NO_TEX_EXPORT)
		forceConvert = bool(SETTINGS.getValue(SETTINGS_FORCE_DDS_CONVERSION))
		exportSMDs = bool(SETTINGS.getValue(SETTINGS_EXPORT_SMD))
		compileMdl = not bool(SETTINGS.getValue(SETTINGS_NO_MDL))
		exportToGame = bool(SETTINGS.getValue(SETTINGS_EXPORT_GAMEINFO))
		compiler = SETTINGS.getValue(SETTINGS_STUDIOMDL_PATH)
		gameInfo = SETTINGS.getValue(SETTINGS_GAMEINFO_PATH)
		vtfCmd = detectVtfCmd(SETTINGS.getValue(SETTINGS_VTFCMD_PATH))

		if opts["format"] == "source":
			SETTINGS.setValue(SETTINGS_VTF_FORMAT, opts["vtfFormat"])
			try:
				validateInfantrySourceTools(exportSMDs, compileMdl, exportTex, exportToGame, compiler, gameInfo, vtfCmd)
			except ValueError as e:
				QMessageBox.warning(self, tr("Export infantry assembly"), str(e))
				return

		if SETTINGS.getValue(SETTINGS_OUTPUT_FOLDER):
			outDir = path.abspath("output")
		else:
			outDir = QFileDialog.getExistingDirectory(self, tr("Save to"), "")
			if not outDir:
				return

		name = self._assemblyName(preset)
		self.setBusy(True, tr("Assembling soldier..."))
		QApplication.processEvents(QEventLoop.ExcludeUserInputEvents)

		try:
			model = assembleCharacter(
				self.catalog,
				slots,
				name = name,
				lod = opts["lod"],
				progress = self._onAssembleProgress,
			)

			if opts["format"] == "obj":
				self._updateStatus(tr("Exporting OBJ and textures..."))
				outFile = exportInfantryObj(model, outDir, exportTexture = exportTex, forceConvert = forceConvert)
				summary = tr("Exported OBJ to:\n{path}", path = outFile)
			else:
				colMode = opts["collision"]

				def onSourceStatus(msg:str):
					if msg.startswith("Converting textures to VTF"):
						self._updateStatus(msg.replace("Converting textures to VTF", tr("Converting textures to VTF"), 1))
					else:
						self._updateStatus(tr(msg))

				res = exportInfantrySource(
					model,
					self.catalog,
					outDir,
					modelPath = opts["modelPath"],
					ragdoll = colMode == "ragdoll",
					exportCollision = colMode != "none",
					exportSMDs = exportSMDs,
					compileMdl = compileMdl,
					exportTextures = exportTex,
					exportToGame = exportToGame,
					dontReplaceTex = bool(SETTINGS.getValue(SETTINGS_DONT_EXPORT_EXISTING_TEXTURES)),
					forceConvert = forceConvert,
					vtfFormat = opts["vtfFormat"],
					compiler = compiler,
					gameInfo = gameInfo,
					vtfCmd = vtfCmd,
					statusCb = onSourceStatus,
				)
				target = res["mdl"] or res["qc"] or res["outDir"]
				summary = tr("Exported Source model to:\n{path}", path = target)
		except Exception as e:
			print(format_exc())
			QMessageBox.warning(self, tr("Export infantry assembly"), str(e))
			return
		finally:
			self.setBusy(False, tr("Ready"))

		QMessageBox.information(self, tr("Export infantry assembly"), summary)
