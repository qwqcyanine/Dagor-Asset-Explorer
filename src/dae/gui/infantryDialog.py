
from functools import partial
import sys
from os import path
from traceback import format_exc

sys.path.append(path.dirname(path.dirname(path.abspath(__file__))))

import util.log as log
from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtWidgets import QWidget, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton, QComboBox, \
	QTableWidget, QTableWidgetItem, QFileDialog, QMessageBox, QHeaderView, QApplication, QAbstractItemView
from util.i18n import tr
from gui.previewDialog import PreviewDialog, buildMeshParts
from util.infantry import SLOT_LABELS, SLOT_ORDER, assembleCharacter, clearCatalogs, detectInfantryRoot, getCatalog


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

		presetRow.addWidget(QLabel(tr("Preset")))
		presetRow.addWidget(self.presetCombo, 1)
		presetRow.addWidget(QLabel(tr("Variant")))
		presetRow.addWidget(self.variantCombo, 1)
		presetRow.addWidget(self.previewButton)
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

		self.presetCombo.setEnabled(False)
		self.variantCombo.setEnabled(False)
		self.previewButton.setEnabled(False)

		self.loaded.connect(self.catalogLoaded)

	def setBusy(self, busy:bool, status:str = None):
		self.busy = busy

		for w in (self.browseButton, self.presetCombo, self.variantCombo, self.slotTable):
			w.setEnabled(not busy)

		self.previewButton.setEnabled(not busy and self.catalog is not None)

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
			item = QTableWidgetItem(SLOT_LABELS.get(slot, slot))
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

	def preview(self):
		preset = self.currentPreset()

		if preset is None or self.catalog is None or self.mainWindow is None:
			return

		slots = self.currentSlots()

		if not slots:
			QMessageBox.warning(self, tr("Preview assembly"), tr("No infantry parts selected"))

			return

		self.setBusy(True, tr("Assembling soldier..."))
		QApplication.processEvents() # repaint the status label before the freeze

		# shortcut: assembled on the UI thread (~40 s freeze); a QThreadPool worker crashed natively in testing
		try:
			parts = buildMeshParts(assembleCharacter(self.catalog, slots, name = preset.id))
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
