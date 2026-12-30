"""Nonvisual catalog, chat and native picker boundaries, without a desktop."""

from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_focus import BaseUIA, MODULES, kakao
import test_history_reader as history

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "addon"))
from appModules._kakao import emoticons


_XML = """<EmoticonInfoModel xmlns="urn:test"><Items>
<EmoticonInfo><CodeNum>1003</CodeNum><English>(shocked)</English>
<Korean>(우와)</Korean><Japanese>(わぉ)</Japanese></EmoticonInfo>
<EmoticonInfo><CodeNum>1005</CodeNum><English>(wornout)</English><English2>(weary)</English2>
<Korean>(힘듦)</Korean><Japanese>(やば)</Japanese></EmoticonInfo>
</Items></EmoticonInfoModel>"""
_GENERIC = "[Sender] , Emoticon [2:00 PM]"
_SHOCKED = "[Sender] , shocked emoticon [2:00 PM]"


class CatalogTests(unittest.TestCase):
	def setUp(self):
		self.catalog = emoticons.Catalog.parse(_XML.encode(), "en_GB")

	def test_installation_relative_catalog_including_alternate_alias(self):
		with tempfile.TemporaryDirectory() as folder:
			path = Path(folder) / "resource" / "basic_emoticon" / "EmoticonInfoModel.xml"
			path.parent.mkdir(parents=True)
			path.write_text(_XML, encoding="utf-8-sig")
			catalog = emoticons.load_catalog(Path(folder), "pl")
			self.assertEqual(catalog.item("(weary)"), "worn out emoticon")
			self.assertEqual(catalog.item("(우와)"), "shocked emoticon")

	def test_native_language_preference_is_not_the_input_language(self):
		for language, name in (("ko_KR", "우와 이모티콘"), ("ja-JP", "わぉ スタンプ")):
			with self.subTest(language=language):
				catalog = emoticons.Catalog.parse(_XML.encode(), language)
				self.assertEqual(catalog.item("(shocked)"), name)
				self.assertEqual(
					catalog.message(_GENERIC, ("(shocked)",)), _GENERIC.replace("Emoticon", name)
				)

	def test_duplicate_ambiguous_malformed_or_missing_catalog_fails_closed(self):
		with tempfile.TemporaryDirectory() as folder:
			base = Path(folder)
			path = base / "resource" / "basic_emoticon" / "EmoticonInfoModel.xml"
			path.parent.mkdir(parents=True)
			for xml in (
				None,
				"<!DOCTYPE x>" + _XML,
				_XML.replace("(weary)", "(shocked)"),
				_XML.replace("1005", "1003"),
				_XML.replace("(shocked)", "(bad\nname)"),
				_XML[:100],
				" " * 262145 + _XML,
			):
				if xml is not None:
					path.write_text(xml, encoding="utf-8")
				self.assertEqual(emoticons.load_catalog(base, "en").item("(shocked)"), "(shocked)")

	def test_only_the_body_changes_in_alias_only_messages(self):
		row = "[(shocked)]  , (우와)(weary) [2:00 PM]"
		self.assertEqual(
			self.catalog.message(row), "[(shocked)]  , shocked emoticon, worn out emoticon [2:00 PM]"
		)
		for body in ("(unknown)", "say (shocked)", "[Emoticon]", "1003", "(shocked)(unknown)", "😮", "ok"):
			row = _GENERIC.replace("Emoticon", body)
			self.assertEqual(self.catalog.message(row, ("(shocked)",)), row)

	def test_no_guess_from_position_generic_text_or_conflicting_labels(self):
		for fields in (
			(),
			("1003", "3", _GENERIC),
			("Kakao Friends", "Ryan waving", "Emoticon"),
			("(shocked)", "(weary)"),
			("[Other] , (shocked) [2:00 PM]",),
		):
			self.assertEqual(self.catalog.message(_GENERIC, fields), _GENERIC)
		self.assertEqual(self.catalog.message(_GENERIC, ("(shocked)", "(우와)")), _SHOCKED)

	def test_only_alias_or_scoped_generic_tile_can_be_renamed(self):
		for name in ("Recent/Favorites", "Apeach waves", "1003", "Search", "shocked"):
			self.assertEqual(self.catalog.item(name, ("(shocked)",)), name)
		self.assertEqual(self.catalog.item("Emoticon", ("1003",)), "Emoticon")
		self.assertEqual(self.catalog.item("", ("(우와)",)), "shocked emoticon")


class SpeechTests(unittest.TestCase):
	def setUp(self):
		self.catalog = emoticons.Catalog.parse(_XML.encode(), "en")
		self.app = kakao.AppModule.__new__(kakao.AppModule)
		self.app._monitor = SimpleNamespace(emoticons=self.catalog)
		self.app._terminated = False
		self.app.processID = 42
		self.name = _GENERIC
		self.owner = SimpleNamespace(
			processID=42, windowHandle=10, UIAElement=SimpleNamespace(cachedAutomationId="Emoticon picker")
		)
		self.ancestors = [self.owner]
		for p in (
			patch.object(BaseUIA, "_get_name", lambda obj: self.name),
			patch.object(MODULES["api"], "getFocusAncestors", lambda: self.ancestors),
			patch.object(MODULES["winUser"], "getForegroundWindow", lambda: 10),
		):
			p.start()
			self.addCleanup(p.stop)

	def item(self, history, alias, role=5):
		cls = []
		info = BaseUIA()
		info.windowClassName = "EVA_VH_ListControl_Dblclk" if history else "EVA_Window_Dblclk"
		info.role = role
		info.UIAElement = SimpleNamespace(cachedControlType=50000 if role == 10 else 50007)
		self.app.chooseNVDAObjectOverlayClasses(info, cls)
		obj = cls[0]()
		obj.windowHandle = 11 if history else 10
		obj.windowControlID = 100 if history else 0
		obj.windowClassName = info.windowClassName
		obj.role = role
		obj.processID = 42
		obj.appModule = self.app
		obj.UIAElement = SimpleNamespace(
			cachedAutomationId=alias,
			cachedControlType=info.UIAElement.cachedControlType,
			cachedName=self.name,
		)
		return obj

	def test_chat_on_focus_and_value_fallback(self):
		obj = self.item(True, "(우와)")
		self.assertEqual(obj._get_name(), _SHOCKED)
		self.name = ""
		obj.value = _GENERIC.replace("Emoticon", "(shocked)")
		self.assertEqual(obj._get_name(), _SHOCKED)
		obj.windowControlID = 200
		self.ancestors = []
		self.assertEqual(obj._get_name(), obj.value)

	def test_native_selector_not_a_new_window_or_a_new_shortcut(self):
		for role in (5, 10):
			self.name = "Emoticon"
			obj = self.item(False, "(우와)", role)
			self.assertEqual(obj._get_name(), "shocked emoticon")
			self.name = "(weary)"
			obj.UIAElement.cachedAutomationId = "11765401"
			self.assertEqual(obj._get_name(), "worn out emoticon")
			self.name = "Emoticon Tab"
			self.assertEqual(obj._get_name(), self.name)

	def test_same_alias_in_other_windows_is_not_a_picker(self):
		self.name = "(shocked)"
		obj = self.item(False, "1234", 10)
		self.owner.UIAElement.cachedAutomationId = "ChatDlg - Emoticon picker"
		self.assertEqual(obj._get_name(), self.name)
		self.owner.UIAElement.cachedAutomationId = "Emoticon picker"
		self.owner.processID = 77
		self.assertEqual(obj._get_name(), self.name)
		self.owner.processID = 42
		self.owner.windowHandle = 22
		self.assertEqual(obj._get_name(), self.name)
		self.ancestors = []
		self.assertEqual(obj._get_name(), self.name)

	def test_chat_ancestor_beats_embedded_emoticon_pane(self):
		self.name = "(shocked)"
		obj = self.item(False, "", 10)
		self.ancestors.insert(
			0,
			SimpleNamespace(
				processID=42, windowHandle=10, UIAElement=SimpleNamespace(cachedAutomationId="ChatDlg - X")
			),
		)
		self.assertEqual(obj._get_name(), self.name)

	def test_overlay_selection_must_not_request_an_uncached_role(self):
		class Tile(BaseUIA):
			windowClassName = "EVA_Window_Dblclk"
			UIAElement = SimpleNamespace(cachedControlType=50000)

			@property
			def role(self):
				raise AssertionError("NVDA can query TogglePattern when resolving a button role")

		classes = []
		self.app.chooseNVDAObjectOverlayClasses(Tile(), classes)
		self.assertEqual(classes, [kakao.KakaoPickerItem])

	def test_wrong_or_absent_cached_name_is_not_a_valid_hint(self):
		obj = self.item(True, "(우와)")
		obj.UIAElement.cachedName = "[Other] , Emoticon [2:00 PM]"
		self.assertEqual(obj._get_name(), _GENERIC)
		self.name = _GENERIC.replace("Emoticon", "(우와)")
		del obj.UIAElement.cachedAutomationId
		self.assertEqual(obj._get_name(), _SHOCKED)

	def test_unidentified_messages_and_disabled_module_keep_original_name(self):
		obj = self.item(True, _GENERIC)
		self.assertEqual(obj._get_name(), _GENERIC)
		obj.UIAElement.cachedAutomationId = "(shocked)"
		self.app._terminated = True
		self.assertEqual(obj._get_name(), _GENERIC)
		self.app._terminated = False
		self.app.sleepMode = True
		self.assertEqual(obj._get_name(), _GENERIC)

	def test_actual_reader_announces_one_label_and_leaves_plain_text_alone(self):
		t = history.HistoryReaderTests("test_chat_scan_does_not_depend_on_a_button_tree")
		t.setUp()
		t.reader.emoticons = self.catalog
		a, b, c = t.first, t.next_row(2), t.next_row(3)
		b.CurrentName = _GENERIC
		b.CurrentAutomationId = "(우와)"
		c.CurrentName = "[Sender] , (weary) [2:01 PM]"
		self.assertEqual(
			t.hear([a], [a, b], [a, b], [a, b, c]),
			[(), (_SHOCKED,), (), ("[Sender] , worn out emoticon [2:01 PM]",)],
		)
		self.assertEqual(
			t.run_polls([([a], False, True), ([a, b], False, False), ([a, b], False, True)]), [()] * 3
		)

	def test_generic_row_property_failure_never_loses_the_arrival(self):
		t = history.HistoryReaderTests("test_chat_scan_does_not_depend_on_a_button_tree")
		t.setUp()
		t.reader.emoticons = self.catalog
		row = t.next_row(2)
		row.CurrentName = _GENERIC
		self.assertEqual(t.hear([t.first], [t.first, row]), [(), (_GENERIC,)])

	def test_worker_uses_the_same_row_only_and_preserves_a_generic_label_on_conflict(self):
		t = history.HistoryReaderTests("test_chat_scan_does_not_depend_on_a_button_tree")
		t.setUp()
		t.reader.emoticons = self.catalog
		row = t.next_row(2)
		row.CurrentName = _GENERIC
		row.CurrentHelpText = "(우와)"
		self.assertEqual(t.hear([t.first], [t.first, row]), [(), (_SHOCKED,)])
		row.CurrentAutomationId = "(weary)"
		self.assertEqual(t.hear([t.first], [t.first, row]), [(), (_GENERIC,)])
		row.CurrentAutomationId = "(우와)"
		self.assertEqual(t.reader._message_text(row, _GENERIC, (99,)), _GENERIC)
