from pathlib import Path
from PyQt5.QtCore import Qt, QThread, pyqtSignal
from PyQt5.QtWidgets import QWidget, QVBoxLayout, QHBoxLayout, QListWidget, QListWidgetItem, QPushButton, QFileDialog, QMessageBox, QLabel, QComboBox
from util.i18n import tr, LANGUAGE
from util.wtskins import SkinArchive, builtinSkins, hasLocalDownloadableSkins, refreshDownloadableSkinsIndex
from zipfile import BadZipFile


_ACTIVE_WORKERS = set()


class _SkinIndexWorker(QThread):
	finishedOk = pyqtSignal(int)
	failed = pyqtSignal(str)

	def __init__(self, gameRoot):
		super().__init__(None)
		self.gameRoot = gameRoot

	def run(self):
		try:
			count = refreshDownloadableSkinsIndex(self.gameRoot)
		except Exception as exc:
			self.failed.emit(str(exc))
			return
		self.finishedOk.emit(count)


class SkinImportWidget(QWidget):
	"""Ordered ZIPs and built-in/downloadable WT skins become MDL skins 1..N; skin 0 remains the original."""
	def __init__(self, parent=None, modelName=None, gameRoot=None, grpPath=None):
		super().__init__(parent)
		self.modelName = modelName
		self.gameRoot = gameRoot
		self.grpPath = grpPath
		self._indexWorker = None
		self._alive = True
		self.destroyed.connect(self._markDead)
		self.builtins = builtinSkins(gameRoot, modelName, LANGUAGE, grpPath=grpPath) if gameRoot and modelName else []
		layout = QVBoxLayout(self)
		layout.addWidget(QLabel(tr("Original paint is skin 0; imported ZIPs become skins 1, 2, ...")))
		self.builtinRow = QWidget(self)
		builtinLayout = QHBoxLayout(self.builtinRow)
		builtinLayout.setContentsMargins(0, 0, 0, 0)
		self.builtinCombo = QComboBox(self.builtinRow)
		builtinLayout.addWidget(self.builtinCombo, 1)
		self.addBuiltinBtn = QPushButton(tr("Add built-in skin"), self.builtinRow)
		self.addBuiltinBtn.clicked.connect(self.addBuiltinSkin)
		builtinLayout.addWidget(self.addBuiltinBtn)
		self.addAllBuiltinBtn = QPushButton(tr("Add all built-in skins"), self.builtinRow)
		self.addAllBuiltinBtn.clicked.connect(self.addAllBuiltinSkins)
		builtinLayout.addWidget(self.addAllBuiltinBtn)
		self.refreshOnlineBtn = QPushButton(tr("Refresh online"), self.builtinRow)
		self.refreshOnlineBtn.setToolTip(tr("Fetch official downloadable War Thunder skins index (e.g. digital camouflage)"))
		self.refreshOnlineBtn.clicked.connect(self.refreshOnlineSkins)
		builtinLayout.addWidget(self.refreshOnlineBtn)
		self.builtinRow.setVisible(bool(self.builtins) or bool(gameRoot and modelName))
		layout.addWidget(self.builtinRow)
		self.statusLabel = QLabel("", self)
		self.statusLabel.setProperty("muted", True)
		self.statusLabel.setVisible(False)
		layout.addWidget(self.statusLabel)
		self._populateBuiltins(self.builtins)
		self.files = QListWidget()
		layout.addWidget(self.files)
		buttons = QHBoxLayout()
		for label, callback in (("Import WT skin ZIP...", self.addSkins), ("Remove selected skin", self.removeSkin)):
			button = QPushButton(tr(label))
			button.clicked.connect(callback)
			buttons.addWidget(button)
		layout.addLayout(buttons)
		if gameRoot and modelName and Path(gameRoot).is_dir() and not hasLocalDownloadableSkins(gameRoot):
			self.refreshOnlineSkins()

	def _formatBuiltinLabel(self, skin: dict) -> str:
		label = skin["label"]
		source = skin.get("source")
		if source == "download":
			return f"{tr('[Official DL]')} {label}"
		if source == "local":
			return f"{tr('[Built-in]')} {label}"
		return label

	def _populateBuiltins(self, skins: list[dict]):
		self.builtins = list(skins)
		prevId = self.builtinCombo.currentData()
		self.builtinCombo.clear()
		for skin in self.builtins:
			self.builtinCombo.addItem(self._formatBuiltinLabel(skin), skin["id"])
		if prevId:
			idx = self.builtinCombo.findData(prevId)
			if idx >= 0:
				self.builtinCombo.setCurrentIndex(idx)
		hasItems = bool(self.builtins)
		self.addBuiltinBtn.setEnabled(hasItems)
		self.addAllBuiltinBtn.setEnabled(hasItems)
		self.builtinRow.setVisible(hasItems or bool(self.gameRoot and self.modelName))

	def _markDead(self):
		self._alive = False

	def refreshOnlineSkins(self):
		if not self.gameRoot or not self.modelName:
			return
		if self._indexWorker is not None and self._indexWorker.isRunning():
			return
		self.refreshOnlineBtn.setEnabled(False)
		self.statusLabel.setText(tr("Refreshing online skin index..."))
		self.statusLabel.setVisible(True)
		worker = _SkinIndexWorker(self.gameRoot)
		_ACTIVE_WORKERS.add(worker)
		worker.finishedOk.connect(self._onIndexRefreshed)
		worker.failed.connect(self._onIndexFailed)
		worker.finished.connect(lambda w=worker: (_ACTIVE_WORKERS.discard(w), w.deleteLater()))
		self._indexWorker = worker
		worker.start()

	def _onIndexRefreshed(self, count: int):
		if not self._alive:
			return
		self._indexWorker = None
		self.refreshOnlineBtn.setEnabled(True)
		skins = builtinSkins(self.gameRoot, self.modelName, LANGUAGE, grpPath=self.grpPath)
		self._populateBuiltins(skins)
		dlCount = sum(1 for s in skins if s.get("source") == "download")
		self.statusLabel.setText(tr("Online skin index ready ({dl} official downloadable skins for this vehicle)", dl=dlCount))
		self.statusLabel.setVisible(True)

	def _onIndexFailed(self, error: str):
		if not self._alive:
			return
		self._indexWorker = None
		self.refreshOnlineBtn.setEnabled(True)
		self.statusLabel.setText(tr("Online skin index refresh failed: {error}", error=error))
		self.statusLabel.setVisible(True)

	def _appendSkinItem(self, text: str, value: str):
		if not value or value in self.paths():
			return
		item = QListWidgetItem(text)
		item.setData(Qt.UserRole, value)
		item.setToolTip(text)
		self.files.addItem(item)

	def addBuiltinSkin(self):
		idx = self.builtinCombo.currentIndex()
		if idx >= 0:
			self._appendSkinItem(f"[WT] {self.builtinCombo.itemText(idx)}", self.builtinCombo.itemData(idx))

	def addAllBuiltinSkins(self):
		for idx in range(self.builtinCombo.count()):
			self._appendSkinItem(f"[WT] {self.builtinCombo.itemText(idx)}", self.builtinCombo.itemData(idx))

	def addSkins(self):
		files, _ = QFileDialog.getOpenFileNames(self, tr("Import WT skin ZIP..."), "", "War Thunder UserSkin (*.zip)")
		for filename in files:
			if filename in self.paths():
				continue
			try:
				skin = SkinArchive(filename, self.modelName)
			except (ValueError, OSError, UnicodeError, BadZipFile) as exc:
				QMessageBox.warning(self, tr("Skin import failed"), str(exc))
				continue
			item = QListWidgetItem(f"{filename} → {skin.manifest}")
			item.setData(Qt.UserRole, filename)
			item.setToolTip(item.text())
			self.files.addItem(item)

	def removeSkin(self):
		self.files.takeItem(self.files.currentRow())

	def paths(self):
		return [self.files.item(i).data(Qt.UserRole) or self.files.item(i).text() for i in range(self.files.count())]
