
import sys
from os import path

sys.path.append(path.dirname(path.dirname(path.abspath(__file__))))

from PyQt5.QtCore import QLocale
from PyQt5.QtWidgets import QWidget, QAction, QAbstractButton, QLabel, QLineEdit, QTabWidget, QMenu, QGroupBox
from util.settings import SETTINGS
from util.enums import SETTINGS_LANGUAGE

LANG_AUTO = "auto"
LANG_EN = "en"
LANG_ZH_CN = "zh_CN"

# English source text -> translation. Placeholders use str.format named fields.
_ZH_CN = {
	"Native choices per slot; cross-slot restrictions and payload limits are not checked.": "仅列出该挂点的原生选项；暂不检查跨挂点限制与总载荷上限。",
	"Geometry preview only; Source shaders and animations are not simulated.": "仅预览几何与基础贴图，不模拟 Source 着色器和动画。",
	"Air-to-air missile": "空对空导弹",
	"Air-to-ground missile": "空对地导弹",
	"Bomb": "炸弹",
	"Rocket": "火箭弹",
	"Gun pod": "机炮吊舱",
	"Weapon pod ({count} × {weapon})": "武器吊舱（{count} × {weapon}）",
	"Hardpoints: yellow = loaded, blue = empty (shown through model)": "挂点编号：黄色＝已挂载，蓝色＝空挂点（透视标记）",
	"Empty hardpoint": "空挂点",
	"Hardpoint {slot}": "挂点 {slot}",
	"Custom hardpoints": "自定义挂点",
	"Gun reload time": "机炮装填时间",
	"Missile reload time": "导弹装填时间",
	"Bomb reload time": "炸弹装填时间",
	"WT default": "WT 默认",
	"Preview selected loadout": "预览当前挂载模型",
	"No external weapons": "不挂载外部武器",
	"Weapon loadout (export-time)": "武器挂载（导出时固定）",
	"MDL skins": "MDL 涂装（皮肤组）",
	"Original paint is skin 0; imported ZIPs become skins 1, 2, ...": "默认涂装保留为皮肤 0；导入 ZIP 依次为皮肤 1、2……",
	"Import WT skin ZIP...": "导入 WT 涂装 ZIP…",
	"Add built-in skin": "添加内置涂装",
	"Add all built-in skins": "添加全部内置涂装",
	"Remove selected skin": "移除选中涂装",
	"Skin import failed": "涂装导入失败",
	"Battlefield infantry model assembly": "战地模式步兵模型组装",
	"Open pkg_infantry folder": "打开 pkg_infantry 目录",
	"Path to pkg_infantry": "pkg_infantry 路径",
	"Preset": "预设",
	"Variant": "外观变体",
	"Slot": "槽位",
	"Part": "部件",
	"Preview assembly": "预览组装",
	"Export assembly...": "导出组装…",
	"Export infantry assembly": "导出步兵组装模型",
	"Format": "导出格式",
	"Source Engine (SMD / QC / MDL)": "Source 引擎（SMD / QC / MDL）",
	"Wavefront OBJ (.obj / .mtl)": "Wavefront OBJ（.obj / .mtl）",
	"Detail level (LOD)": "细节层级（LOD）",
	"LOD 0 (High detail)": "LOD 0（高精度）",
	"LOD 1 (Recommended for Source / GMod)": "LOD 1（Source / GMod 推荐）",
	"LOD 2 (Low poly)": "LOD 2（低面数）",
	"Source model folder": "Source 模型子目录",
	"Collision": "碰撞体",
	"Ragdoll physics ($collisionjoints)": "布娃娃物理（$collisionjoints）",
	"Static hull ($collisionmodel)": "静态碰撞体（$collisionmodel）",
	"None": "无",
	"Weapon (held)": "手持武器",
	"(none)": "（无）",
	"Loading infantry catalog...": "正在载入步兵资源…",
	"Assembling soldier...": "正在组装角色…",
	"Assembling ({step}/{total}): {part}...": "正在组装（{step}/{total}）：{part}…",
	"Building 3D preview...": "正在生成 3D 预览…",
	"Exporting OBJ and textures...": "正在导出 OBJ 与贴图…",
	"Exporting QC, SMD and VMT...": "正在导出 QC、SMD 和 VMT…",
	"Compiling MDL with StudioMDL...": "正在使用 StudioMDL 编译 MDL…",
	"Exporting DDS textures...": "正在导出 DDS 贴图…",
	"Exported OBJ to:\n{path}": "已导出 OBJ 到：\n{path}",
	"Exported Source model to:\n{path}": "已导出 Source 模型到：\n{path}",
	"Not a pkg_infantry folder": "不是 pkg_infantry 目录",
	"No infantry presets found": "未找到步兵预设",
	"No infantry parts selected": "没有选中任何部件",
	# Main window
	"Asset tree": "资源树",
	"Search...": "搜索…",
	"Map prop layout exporter": "地图道具布局导出",
	"File": "文件",
	"View": "视图",
	"Toolbar": "工具栏",
	"Open asset folder": "打开资源文件夹",
	"Open assets": "打开资源文件",
	"Open level file": "打开关卡文件",
	"Collapse all": "全部折叠",
	"Expand all": "全部展开",
	"Unmount all assets": "卸载所有资源",
	"Close": "退出",
	"Settings...": "设置…",
	"All supported files": "所有支持的文件",
	"Dagor Binary Level Data": "Dagor 二进制关卡数据",
	"Mounting assets": "正在挂载资源",
	"Loading files...": "正在加载文件…",
	"Expanding items...": "正在展开项目…",
	"Loading {path}": "正在加载 {path}",
	"Loading map...": "正在加载地图…",
	"Loading map data...": "正在加载地图数据…",
	"Loading cell entities...": "正在加载单元格实体…",
	"Writing DPL": "正在写入 DPL",
	"Exporting assets": "正在导出资源",
	"An error occured during the process. Check the console for details.": "处理过程中发生错误，详情请查看控制台。",
	"Ready": "就绪",

	# Progress / message box
	"Progress status": "进度状态",
	"Cancel": "取消",
	"Unfunny!": "出错了！",

	# Tree view
	"Name": "名称",
	"Type": "类型",
	"Size": "大小",
	"Folder": "文件夹",
	"Drag and drop files here or open assets through the \"File\" menu": "将文件拖放到此处，或通过“文件”菜单打开资源",
	"Export LOD...": "导出 LOD…",
	"Failed to compute preliminary data. Check the console for details.": "预计算数据失败，详情请查看控制台。",
	"Open file location": "打开文件所在位置",
	"Open parent location": "打开父级文件所在位置",
	"Copy path to clipboard": "复制路径到剪贴板",
	"Copy name to clipboard": "复制名称到剪贴板",
	"Save to": "保存到",
	"Extract": "提取",
	"Extracting {file}": "正在提取 {file}",
	"Extract all": "全部提取",
	"Extracting files from {file}": "正在从 {file} 提取文件",
	"Export to DDS": "导出为 DDS",
	"Exporting to {file}": "正在导出到 {file}",
	"Export all to DDS": "全部导出为 DDS",
	"Exporting files from {file} to DDS": "正在将 {file} 中的文件导出为 DDS",
	"Preview LOD {lod}": "预览 LOD {lod}",
	"Previewing {file}": "正在预览 {file}",
	"Export LOD {lod} to Source engine": "导出 LOD {lod} 到 Source 引擎",
	"Exporting LOD {lod} to {file}": "正在导出 LOD {lod} 到 {file}",
	"Generating model data": "正在生成模型数据",
	"Exporting model data to QC, SMD and VMT": "正在导出模型数据为 QC、SMD 和 VMT",
	"Compiling": "正在编译",
	"Exporting textures": "正在导出纹理",
	"Converting textures to VTF": "正在将纹理转换为 VTF",
	"Export all LODs to Source engine": "导出所有 LOD 到 Source 引擎",
	"Exporting all LODs from {name} to Source engine": "正在将 {name} 的所有 LOD 导出到 Source 引擎",
	"Export LOD {lod} to {format}": "导出 LOD {lod} 为 {format}",
	"Exporting LOD to {file}": "正在导出 LOD 到 {file}",
	"Export all LODs to {format}": "导出所有 LOD 为 {format}",
	"Exporting all LODs from {name} to {format}": "正在将 {name} 的所有 LOD 导出为 {format}",
	"Exporting {name}": "正在导出 {name}",
	"Export all models to LOD 0 {format}": "将所有模型导出为 LOD 0 {format}",
	"Exporting LOD 0 models from {file} to {format}": "正在将 {file} 中的 LOD 0 模型导出为 {format}",
	"Export skeleton to {file}": "导出骨骼到 {file}",
	"Exporting skeleton to {file}": "正在导出骨骼到 {file}",

	# Settings
	"Dagor Asset Explorer - Settings": "Dagor Asset Explorer - 设置",
	"General": "常规",
	"Create a folder when batch-extracting packed files": "批量提取打包文件时创建文件夹",
	"Create a folder when batch-exporting packed files": "批量导出打包文件时创建文件夹",
	"Convert textures to DXT5": "将纹理转换为 DXT5",
	"VTF texture format": "VTF 贴图格式",
	"Disable \"Save to...\" dialog and save everything to the \"output\" folder": "禁用“保存到…”对话框，全部保存到 “output” 文件夹",
	"Do not export textures when exporting models": "导出模型时不导出纹理",
	"Expand all items by default": "默认展开所有项目",
	"Streamlining": "Source 引擎流程",
	"<b>WIP / DEMO</b> - Streamline model production to the Source Engine": "<b>开发中 / 演示</b> - 简化导出到 Source 引擎的模型制作流程",
	"Features basic VMT, VTF, QC and SMD generation + skeleton support (max 128 bones)": "支持基础的 VMT、VTF、QC、SMD 生成以及骨骼（最多 128 根骨骼）",
	"Browse...": "浏览…",
	"Export SMDs": "导出 SMD",
	"Export collision models": "导出碰撞模型",
	"Do not compile to .mdl": "不编译为 .mdl",
	"Export to the game's \"models\" and \"materials\" folders": "导出到游戏的 “models” 和 “materials” 文件夹",
	"Do not export existing textures": "不导出已存在的纹理",
	"Blender DMF / DPL importer": "Blender DMF / DPL 导入插件",
	"Select StudioMDL binary": "选择 StudioMDL 可执行文件",
	"Set a valid {tool} file in Settings before exporting. Current path: {path}": "请在设置中选择有效的 {tool} 文件后再导出。当前路径：{path}",
	"Select VTFCmd binary": "选择 VTFCmd 可执行文件",
	"Export to Gmod Glide addon": "导出为 Gmod Glide 插件",
	"Exporting {file} to Gmod Glide": "正在将 {file} 导出到 Gmod Glide",
	"Writing Glide addon": "正在写入 Glide 插件",
	"Looking for HQ textures": "正在查找高清贴图",
	"Extracting War Thunder sounds": "正在提取 War Thunder 音效",
	"Glide export options": "Glide 导出选项",
	"Vehicle type": "载具类型",
	"Ground vehicle": "地面载具",
	"Fixed-wing aircraft": "固定翼飞机",
	"Helicopter": "直升机",
	"Transmission": "传动",
	"Single differential (pivot on one track)": "单流传动（单侧履带制动转向）",
	"Double differential (neutral steer)": "双流传动（原地中心转向）",
	"Mass": "质量",
	"Max forward speed": "最大前进速度",
	"Max reverse speed": "最大倒车速度",
	"Suspension sag": "悬挂静压缩（软硬）",
	"Suspension damping": "悬挂阻尼比",
	"Auto-filled from War Thunder. Smaller = stiffer spring (5–9 cm stiff, 10–15 cm medium/MBT, 18–30+ cm soft).": "已根据战雷数据自动填入；数值越小弹簧越硬（5–9 cm 偏硬，10–15 cm 主战坦克适中，18–30+ cm 偏软）。",
	"Auto-filled from War Thunder. Larger = firmer shock absorption & less bounce (20–35% soft/bouncy, 45–65% medium, 70–100% firm).": "已根据战雷数据自动填入；数值越大吸震越强、越不易弹跳（20–35% 偏软易弹，45–65% 适中，70–100% 偏硬紧绷）。",
	"Sag (smaller = stiffer): 5–9 cm stiff | 10–15 cm medium | 18–30+ cm soft\nDamping (larger = firmer): 20–35% bouncy | 45–65% medium | 70–100% firm": "静压缩（越小弹簧越硬）：5–9 cm 偏硬 ｜ 10–15 cm 适中 ｜ 18–30+ cm 偏软\n阻尼比（越大吸震越硬）：20–35% 偏软易弹 ｜ 45–65% 适中 ｜ 70–100% 偏硬紧绷",
	"Max flight speed": "最大飞行速度",
	"Engine thrust": "引擎推力",
	"Armor kit": "装甲套件",
	"Upgraded (all modifications researched)": "改进型（已研发全部改装）",
	"Stock": "原始型",
	"Select gameinfo.txt": "选择 gameinfo.txt",
	"Appearance": "外观",
	"Language": "语言",
	"Theme": "主题",
	"System default": "跟随系统",
	"Dark": "深色",
	"Light": "浅色",
	"Language changes take effect after restarting the application.": "语言更改将在重启程序后生效。",

	# Map tab
	"Dagor Asset Explorer - Per-cell map prop layout export": "Dagor Asset Explorer - 按单元格导出地图道具布局",
	"Path to map file": "地图文件路径",
	"Map info...": "地图信息…",
	"Enlisted map": "Enlisted 地图",
	"Export vegetation": "导出植被",
	"Export non-vegetation": "导出非植被",
	"Export loaded assets": "导出已加载的资源",
	"Export to DPL...": "导出为 DPL…",
	"{models} unique models\n{props} props\n{veg} vegetation": "{models} 个独立模型\n{props} 个道具\n{veg} 个植被",
	"Total cell count: {count}": "单元格总数：{count}",
	"Exportable cells count: {count}": "可导出单元格数：{count}",
	"Cell size: {width}x{height}": "单元格尺寸：{width}x{height}",
	"Total prop count: {count}": "道具总数：{count}",
	"Total vegetation count: {count}": "植被总数：{count}",
	# Auto-mount & VTFLib++ QoL
	"War Thunder folder": "战争雷霆游戏目录",
	"Select War Thunder folder": "选择战争雷霆游戏目录",
	"Auto-detect": "自动检测",
	"Auto-load game folder on startup": "冷启动自动加载游戏目录",
	"Mount War Thunder": "快速挂载战雷",
	"No War Thunder installation found automatically.": "未自动检测到战争雷霆安装目录。",
	"BC7 (VTFLib++)": "BC7（VTFLib++ 高质量）",
	# Official downloadable WT skins
	"[Official DL]": "[官方下载]",
	"[Built-in]": "[内置迷彩]",
	"Refresh online": "刷新在线涂装",
	"Fetch official downloadable War Thunder skins index (e.g. digital camouflage)": "拉取战争雷霆官方可下载涂装索引（例如数码迷彩等）",
	"Refreshing online skin index...": "正在拉取官方在线涂装索引…",
	"Online skin index ready ({dl} official downloadable skins for this vehicle)": "官方在线涂装索引已就绪（当前载具共 {dl} 套官方可下载涂装）",
	"Online skin index refresh failed: {error}": "拉取官方在线涂装索引失败：{error}",
	"Importing skins": "正在导入与合成涂装",
}

_TABLES = {
	LANG_ZH_CN: _ZH_CN,
}

def resolveLanguage(lang:str) -> str:
	if lang == LANG_AUTO:
		return LANG_ZH_CN if QLocale.system().name().startswith("zh") else LANG_EN
	
	return lang if lang in _TABLES else LANG_EN

# Language is fixed for the lifetime of the process (changing it requires a restart)
LANGUAGE = resolveLanguage(SETTINGS.getValue(SETTINGS_LANGUAGE))
_TABLE = _TABLES.get(LANGUAGE, {})

def tr(text:str, **kwargs) -> str:
	text = _TABLE.get(text, text)

	return text.format(**kwargs) if kwargs else text

def translateUi(root:QWidget):
	"""Translate the static strings of a widget tree loaded from a .ui file"""

	if not _TABLE:
		return
	
	for w in [root] + root.findChildren(QWidget):
		if w.isWindow() and w.windowTitle():
			w.setWindowTitle(tr(w.windowTitle()))
		
		if isinstance(w, (QAbstractButton, QLabel)) and w.text():
			w.setText(tr(w.text()))
		elif isinstance(w, QLineEdit) and w.placeholderText():
			w.setPlaceholderText(tr(w.placeholderText()))
		elif isinstance(w, QTabWidget):
			for i in range(w.count()):
				w.setTabText(i, tr(w.tabText(i)))
		elif isinstance(w, (QMenu, QGroupBox)):
			w.setTitle(tr(w.title()))
	
	for a in root.findChildren(QAction):
		a.setText(tr(a.text()))
