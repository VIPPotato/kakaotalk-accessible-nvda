"""Regression tests for the existing add-on's event/focus boundaries.

NVDA and COM are unavailable to a normal Python test runner. These doubles
exercise the actual overlay methods, not Windows UIA or speech scheduling.
"""

import importlib.util
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch


class COMError(Exception):
	pass


class BaseUIA:
	def __getattr__(self, name):
		# Model NVDA's getter cache for one core pump. Explicit fixture attributes
		# (e.g. states) still win. The cache key is the getter, not its result.
		getter = getattr(type(self), "_get_" + name, None)
		if getter is None or name == "states":
			raise AttributeError(name)
		if not getattr(type(self), "_cache_" + name, True):
			return getter(self)
		cache = vars(self).setdefault("_propertyCache", {})
		if getter not in cache:
			cache[getter] = getter(self)
		return cache[getter]

	def _get_states(self):
		return set(self.states)

	def _get_name(self):
		return ""

	def _get_value(self):
		return vars(self).get("value")

	def event_UIA_elementSelected(self):
		self.baseSelected = True
		self.event_selection()

	def event_selection(self):
		# NVDAObject.event_selection can also report a controlled descendant
		# itself, before the state update and our overlay's gainFocus.
		if getattr(self, "controlled", False):
			self.reportFocus()
		self.event_stateChange()

	def event_stateChange(self):
		self.stateChanged = True


class BaseAppModule:
	sleepMode = False

	def getScript(self, gesture):
		# Match NVDA's ScriptableObject lookup over an already bound gesture map.
		for identifier in gesture.normalizedIdentifiers:
			if identifier in self._gestureMap:
				return self._gestureMap[identifier].__get__(self, type(self))
		return None


def script(**kwargs):
	def decorate(function):
		function.gestures = ([kwargs["gesture"]] if kwargs.get("gesture") else []) + kwargs.get(
			"gestures", []
		)
		return function

	return decorate


class FakeWinUser(types.ModuleType):
	def getForegroundWindow(self):
		return 10

	def getWindowThreadProcessID(self, hwnd):
		# NVDA returns (processID, threadID), not the Win32 API's return order.
		return (42 if hwnd in (10, 11, 12, 13, 14) else 99, 7)

	def getGUIThreadInfo(self, threadID):
		return types.SimpleNamespace(hwndFocus=11)

	def getAncestor(self, hwnd, flag):
		return 10 if hwnd in (11, 12, 13) else hwnd

	def isDescendantWindow(self, parent, child):
		return parent == child or (parent == 10 and child in (11, 12, 13))

	def getClassName(self, hwnd):
		return "EVA_VH_ListControl_Dblclk" if hwnd == 11 else "EVA_Window_Dblclk"

	def getControlID(self, hwnd):
		return 100 if hwnd == 11 else 0

	def isWindowVisible(self, hwnd):
		return hwnd in (10, 11, 12, 13, 14)


MODULES = {}
for name in (
	"appModuleHandler",
	"api",
	"controlTypes",
	"languageHandler",
	"speech",
	"vision",
	"review",
	"logHandler",
	"NVDAObjects",
	"NVDAObjects.window",
	"NVDAObjects.UIA",
	"NVDAObjects.IAccessible",
	"eventHandler",
	"scriptHandler",
	"addonHandler",
	"ui",
	"config",
	"queueHandler",
):
	MODULES[name] = types.ModuleType(name)
MODULES["winUser"] = FakeWinUser("winUser")
MODULES["winUser"].GA_ROOT = 2
MODULES["appModuleHandler"].AppModule = BaseAppModule
MODULES["NVDAObjects"].UIA = MODULES["NVDAObjects.UIA"]
MODULES["NVDAObjects"].window = MODULES["NVDAObjects.window"]
MODULES["NVDAObjects"].IAccessible = MODULES["NVDAObjects.IAccessible"]
MODULES["NVDAObjects.UIA"].UIA = BaseUIA
MODULES["NVDAObjects.IAccessible"].IAccessible = type("IAccessible", (), {})
MODULES["logHandler"].log = types.SimpleNamespace(debugWarning=lambda *a, **kw: None)
MODULES["controlTypes"].Role = types.SimpleNamespace(
	MENUITEM=1,
	MENU=2,
	POPUPMENU=3,
	EDITABLETEXT=4,
	LISTITEM=5,
	TREEVIEWITEM=6,
	LIST=7,
	TREEVIEW=8,
	TAB=9,
	BUTTON=10,
	TABCONTROL=11,
	MENUBAR=12,
)
MODULES["languageHandler"].getLanguage = lambda: "en"
MODULES["controlTypes"].State = types.SimpleNamespace(SELECTED=1, FOCUSED=2, MULTILINE=3)
MODULES["scriptHandler"].script = script
MODULES["addonHandler"].initTranslation = lambda: None
MODULES["config"].conf = {"presentation": {"reportDynamicContentChanges": True}}
MODULES["api"].getFocusAncestors = lambda: []

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "addon"))
with (
	patch.dict(sys.modules, MODULES),
	patch("_ctypes.COMError", COMError, create=True),
	patch("builtins._", lambda text: text, create=True),
):
	path = Path(__file__).resolve().parents[1] / "addon" / "appModules" / "kakaotalk.py"
	spec = importlib.util.spec_from_file_location("kakao_under_test", path)
	kakao = importlib.util.module_from_spec(spec)
	spec.loader.exec_module(kakao)
kakao._ = lambda text: text


class FocusTests(unittest.TestCase):
	def setUp(self):
		self.queued = []
		self.item = kakao.KakaoListItem()
		self.item.windowHandle = 11
		self.item.processID = 42
		self.item.states = {1}
		MODULES["eventHandler"].queueEvent = lambda event, obj: self.queued.append((event, obj))
		MODULES["eventHandler"].executeEvent = lambda event, obj: self.queued.append((event, obj))
		MODULES["eventHandler"].isPendingEvents = lambda *a, **kw: False
		self.set_focus(11, 7)

	def set_focus(self, hwnd, role, pid=42):
		MODULES["api"].getFocusObject = lambda: types.SimpleNamespace(
			windowHandle=hwnd, role=role, processID=pid
		)

	def test_selected_item_still_announced_inside_own_list(self):
		with patch.object(MODULES["eventHandler"], "queueEvent") as staleQueue:
			self.item.event_UIA_elementSelected()
			staleQueue.assert_not_called()
		self.assertEqual(self.queued, [("gainFocus", self.item)])

	def test_controlled_row_reports_only_through_gain_focus(self):
		self.item.controlled = True
		self.item.reportFocus = lambda: self.queued.append(("reportFocus", self.item))
		self.item.event_UIA_elementSelected()
		self.assertTrue(self.item.stateChanged)
		self.assertEqual(self.queued, [("gainFocus", self.item)])

	def test_selection_redirected_to_current_focus_only_updates_state(self):
		self.item.role = MODULES["controlTypes"].Role.LISTITEM
		MODULES["api"].getFocusObject = lambda: self.item
		self.item.event_UIA_elementSelected()
		self.assertTrue(self.item.stateChanged)
		self.assertEqual(self.queued, [])

	def test_same_label_on_distinct_rows_and_returning_to_a_row_are_not_replays(self):
		other = kakao.KakaoListItem()
		for obj in (self.item, other):
			obj.windowHandle = 11
			obj.processID = 42
			obj.role = MODULES["controlTypes"].Role.LISTITEM
			obj.states = {MODULES["controlTypes"].State.SELECTED}
			obj.name = "Sample row"
		for current, target in ((self.item, other), (other, self.item)):
			MODULES["api"].getFocusObject = lambda current=current: current
			target.event_UIA_elementSelected()
		self.assertEqual(self.queued, [("gainFocus", other), ("gainFocus", self.item)])

	def test_focus_pending_during_state_update_cancels_the_synthetic_focus(self):
		def pending(obj):
			MODULES["eventHandler"].isPendingEvents = lambda name: name == "gainFocus"

		with patch.object(BaseUIA, "event_stateChange", pending):
			self.item.event_UIA_elementSelected()
		self.assertEqual(self.queued, [])

	def test_windows_has_moved_to_folder_bar_before_nvda_catches_up(self):
		with patch.object(
			MODULES["winUser"], "getGUIThreadInfo", return_value=types.SimpleNamespace(hwndFocus=14)
		):
			self.item.event_UIA_elementSelected()
			self.assertNotIn(MODULES["controlTypes"].State.FOCUSED, self.item._get_states())
		self.assertEqual(self.queued, [])

	def test_editor_keeps_focus(self):
		self.set_focus(12, 4)
		self.item.event_UIA_elementSelected()
		self.assertEqual(self.queued, [])

	def test_selection_cannot_override_a_pending_tab_transition(self):
		MODULES["eventHandler"].isPendingEvents = lambda name: name == "gainFocus"
		self.item.event_UIA_elementSelected()
		self.assertEqual(self.queued, [])
		self.assertFalse(hasattr(self.item, "baseSelected"))

	def test_filter_and_list_sharing_the_same_window_do_not_share_focus(self):
		for role in (9, 10, 11, 12, 4):
			with self.subTest(role=role):
				self.set_focus(11, role)
				self.item.event_UIA_elementSelected()
				self.assertEqual(self.queued, [])
				self.assertNotIn(MODULES["controlTypes"].State.FOCUSED, self.item._get_states())

	def test_focus_moves_during_a_selection_callback(self):
		with patch.object(BaseUIA, "event_UIA_elementSelected", lambda obj: self.set_focus(11, 9)):
			self.item.event_UIA_elementSelected()
		self.assertEqual(self.queued, [])

	def test_selected_list_and_tree_rows_remain_readable(self):
		for role in (5, 6, 7, 8):
			with self.subTest(role=role):
				self.set_focus(11, role)
				self.assertIn(MODULES["controlTypes"].State.FOCUSED, self.item._get_states())

	def test_menu_keeps_focus(self):
		self.set_focus(13, 1)
		self.item.event_UIA_elementSelected()
		self.assertEqual(self.queued, [])

	def test_another_application_keeps_focus(self):
		self.set_focus(20, 4, pid=99)
		self.item.event_UIA_elementSelected()
		self.assertEqual(self.queued, [])

	def test_another_list_keeps_focus(self):
		self.set_focus(14, 7)
		self.item.event_UIA_elementSelected()
		self.assertEqual(self.queued, [])

	def test_stale_value_is_contained(self):
		with patch.object(BaseUIA, "_get_value", autospec=True, side_effect=COMError("Unavailable")) as read:
			self.assertEqual(self.item.name, "")
			self.assertIsNone(self.item.value)
			read.assert_called_once_with(self.item)

	def test_value_name_fallback_is_preserved(self):
		self.item.value = "Message text"
		self.assertEqual(self.item._get_name(), "Message text")

	def test_message_editor_reports_native_edit_role_and_keeps_ime_guard(self):
		editor = kakao.KakaoTalkMessageEdit()
		editor.windowClassName = "RICHEDIT50W"
		editor.windowControlID = 1006
		editor.name = "Enter a message"
		module = kakao.AppModule.__new__(kakao.AppModule)
		classes = []
		module.chooseNVDAObjectOverlayClasses(editor, classes)
		self.assertEqual(classes, [kakao.KakaoTalkMessageEdit])
		editor._accRole = 42
		editor.initOverlayClass()
		editor.role = editor._get_role()
		self.assertEqual(editor.role, MODULES["controlTypes"].Role.EDITABLETEXT)
		self.assertEqual(editor._accRole, 42)
		self.assertEqual(editor.getBrailleRegions(), [])
		events = []
		for locale in ("ko_KR", "en_US"):
			with patch("locale.getdefaultlocale", return_value=(locale, "utf8")):
				module.event_inputComposition(editor, lambda: events.append(locale))
		self.assertEqual(events, ["en_US"])

	def test_other_rich_edit_controls_keep_default_handling(self):
		editor = MODULES["NVDAObjects.IAccessible"].IAccessible()
		editor.windowClassName = "RICHEDIT50W"
		editor.windowControlID = 1007
		classes = []
		kakao.AppModule.__new__(kakao.AppModule).chooseNVDAObjectOverlayClasses(editor, classes)
		self.assertEqual(classes, [])


class RowProvider(BaseUIA):
	"""Stand in for the native UIA class after the app overlay in NVDA's MRO."""

	def _get_name(self):
		self.reads.append("name")
		return self.rawName

	def _get_value(self):
		self.reads.append("value")
		return self.rawValue

	def _get_description(self):
		return self.UIAFullDescription or self.UIAHelpText

	def _get_UIAFullDescription(self):
		self.reads.append("full")
		return self.full

	def _get_UIAHelpText(self):
		self.reads.append("help")
		return self.helpText


class RowSpeechTests(unittest.TestCase):
	def row(self, name, value=None, full="", helpText="", *, tree=False, history=False):
		roles = MODULES["controlTypes"].Role
		info = BaseUIA()
		info.role = roles.TREEVIEWITEM if tree else roles.LISTITEM
		info.windowClassName = "EVA_VH_ListControl_Dblclk"
		classes = [RowProvider]
		app = kakao.AppModule.__new__(kakao.AppModule)
		app.chooseNVDAObjectOverlayClasses(info, classes)
		self.assertIs(classes[0], kakao.KakaoListItem)
		row = type("Row", tuple(classes), {})()
		row.windowClassName = info.windowClassName
		row.windowControlID = 100 if history else 200
		row.windowHandle = 11
		row.processID = 42
		row.rawName, row.rawValue, row.full, row.helpText = name, value, full, helpText
		row.reads = []
		return row

	def fields(self, row):
		# NVDA 2026.2 speech.getObjectPropertiesSpeech reads these in order and
		# removes an exact name/description match on focus, but not a matching value.
		name, value, description = row.name, row.value, row.description
		return [field for field in (name, value, description if description != name else "") if field]

	def test_chat_preview_and_date_are_one_field_not_two(self):
		preview = "Sample room, Calendar reminder, 2030-04-03"
		row = self.row(preview, preview, full=preview)
		self.assertEqual(self.fields(row), [preview])
		self.assertEqual(row.reads, ["name", "value", "full"])

	def test_message_with_repeated_body_is_not_edited(self):
		message = "[Example] , one two one two\none two one two [9:10 AM]"
		row = self.row(message, message, helpText="Delivered", history=True)
		self.assertEqual(self.fields(row), [message, "Delivered"])

	def test_distinct_complete_fields_survive_for_friends_and_trees(self):
		for tree in (False, True):
			with self.subTest(tree=tree):
				fields = ["Sample", "Sample sample", "sample"]
				self.assertEqual(self.fields(self.row(*fields, tree=tree)), fields)
				self.assertEqual(
					self.fields(self.row("Sample", "Away", "Away", tree=tree)), ["Sample", "Away"]
				)
				self.assertEqual(
					self.fields(self.row("Sample", "Sample", "Note", tree=tree)), ["Sample", "Note"]
				)

	def test_native_tree_overlay_with_no_value_keeps_help_text(self):
		# NVDA's TreeviewItem getter already returns an empty value.
		row = self.row("Folder", "", helpText="Shared", tree=True)
		self.assertEqual(self.fields(row), ["Folder", "Shared"])

	def test_value_only_or_description_only_is_not_lost(self):
		row = self.row("", "Value only", helpText="Value only")
		self.assertEqual(self.fields(row), ["Value only"])
		self.assertEqual(row.reads, ["name", "value", "full", "help"])
		self.assertEqual(self.fields(self.row("", None, "Description only")), ["Description only"])

	def test_raw_or_rendered_emoticon_echo_never_rereads_the_row(self):
		raw = "[Example] , (circle) [9:10 AM]"
		spoken = "[Example] , circle emoticon [9:10 AM]"
		for name, value, description in ((raw, raw, raw), ("", raw, raw), (raw, spoken, spoken)):
			with self.subTest(name=name, value=value):
				row = self.row(name, value, description, history=True)
				row.appModule = types.SimpleNamespace(
					emoticons=kakao.Catalog({"(circle)": "circle emoticon"}),
					ownsEmoticonWindow=lambda window, pid: (window, pid) == (10, 42),
				)
				self.assertEqual(self.fields(row), [spoken])
				self.assertEqual(row.reads, ["name", "value", "full"])

	def test_secondary_reads_do_not_query_other_fields_or_freeze_an_early_echo(self):
		row = self.row("Sample", "Sample", "Sample")
		self.assertEqual(row.description, "Sample")
		self.assertEqual(row.reads, ["full"])
		self.assertEqual(row.value, "Sample")
		self.assertEqual(row.reads, ["full", "value"])
		self.assertEqual(self.fields(row), ["Sample"])
		self.assertEqual(row.reads, ["full", "value", "name"])

	def test_name_only_does_not_fetch_secondary_fields_or_suppress_a_later_value(self):
		row = self.row("First", "First", "First")
		self.assertEqual(row.name, "First")
		self.assertEqual(row.reads, ["name"])
		row._propertyCache.clear()
		row.rawName = "Second"
		self.assertEqual(self.fields(row), ["Second", "First"])


if __name__ == "__main__":
	unittest.main()
