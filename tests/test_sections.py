"""Exercise the monitor and queued focus hints with synthetic UIA and NVDA boundaries."""

import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from test_focus import MODULES, kakao


def node(kind, name="", *, host=0, marker="", children=()):
	item = SimpleNamespace(
		CurrentControlType=kind,
		CurrentName=name,
		CurrentProcessId=42,
		CurrentNativeWindowHandle=host,
		CurrentAutomationId=marker,
		CurrentIsEnabled=True,
		CurrentIsOffscreen=False,
		CurrentHasKeyboardFocus=True,
		first=None,
		next=None,
		parent=None,
	)
	for child in reversed(children):
		child.parent = item
		child.next = item.first
		item.first = child
	return item


class SectionTests(unittest.TestCase):
	def setUp(self):
		self.messages = []
		self.queue = []
		self.host = 12
		self.focus = SimpleNamespace(processID=42, windowHandle=12, role=0)
		self.recent = node(50000, "Recent/Favorites")
		self.pack = node(50000, "Example pack")
		self.packs = node(50033, host=12, marker="Emoticon pane", children=(self.recent, self.pack))
		self.tiles = node(50008)
		self.grid = node(50033, host=13, children=(self.tiles,))
		self.tab = node(50019, "Emoticon Tab")
		self.mini = node(50019, "Mini Emoticon Tab")
		self.tabs = node(50018, children=(self.tab, self.mini))
		self.root = node(
			50032,
			host=10,
			marker="Emoticon popup",
			children=(
				node(50033, children=(self.packs, self.grid)),
				node(50000, "Close"),
				self.tabs,
				node(50000, "Emoticon Store"),
			),
		)
		self.active = self.packs
		self.lookup = Mock(side_effect=lambda: self.active)
		for obj, attr, value in (
			(MODULES["api"], "getFocusObject", lambda: self.focus),
			(MODULES["eventHandler"], "isPendingEvents", lambda name: False),
			(MODULES["ui"], "message", self.messages.append),
			(
				MODULES["winUser"],
				"getGUIThreadInfo",
				lambda tid: SimpleNamespace(hwndFocus=self.host, hwndMenuOwner=0, flags=0),
			),
			(MODULES["winUser"], "GUI_INMENUMODE", 4),
			(MODULES["winUser"], "GUI_SYSTEMMENUMODE", 8),
			(MODULES["winUser"], "GUI_POPUPMENUMODE", 16),
			(MODULES["queueHandler"], "eventQueue", object()),
			(MODULES["queueHandler"], "queueFunction", lambda q, f, *a: self.queue.append((f, a))),
			(kakao.AppModule, "processID", 42),
			(kakao.AppModule, "appPath", None),
		):
			p = patch.object(obj, attr, value, create=True)
			p.start()
			self.addCleanup(p.stop)
		with patch.object(threading.Thread, "start"):
			self.app = kakao.AppModule()
		self.monitor = self.app._monitor
		self.monitor._pid = lambda h: 42
		self.monitor._class = lambda h: "EVA_Window_Dblclk"
		self.monitor._client = SimpleNamespace(
			ElementFromHandle=lambda h: self.root,
			GetFocusedElement=self.lookup,
			CompareElements=lambda a, b: a is b,
		)
		self.monitor._walker = SimpleNamespace(
			GetFirstChildElement=lambda obj: obj.first,
			GetNextSiblingElement=lambda obj: obj.next,
			GetParentElement=lambda obj: obj.parent,
		)
		self.monitor._user = SimpleNamespace(GetForegroundWindow=lambda: 10, IsWindowVisible=lambda h: True)

	def folder_view(self):
		self.scroll = node(50014, host=13)
		self.manage = node(50000, "Manage chatroom folders")
		self.unread = node(50000, "Unread")
		self.folders = node(
			50033, host=12, children=(node(50000, "All"), self.unread, self.manage, self.scroll)
		)
		self.page = node(50033, host=14, children=(self.folders, node(50008)))
		self.root = node(50032, host=10, marker="KakaoTalk Dialog", children=(self.page,))
		self.active = self.folders

	def sample(self, *, background=False):
		self.monitor._publish(self.monitor._read_window(10, history=not background))

	def deliver(self):
		while self.queue:
			f, args = self.queue.pop(0)
			f(*args)

	def poll(self):
		self.sample()
		self.deliver()

	def test_pack_pane_and_list_do_not_use_conflicting_focus_flags(self):
		self.poll()
		self.poll()
		self.assertEqual(self.messages, ["Emoticon packs"])
		self.host = self.focus.windowHandle = 13
		self.active = self.tiles
		self.tiles.first = object()
		self.poll()
		self.poll()
		self.assertEqual(self.messages, ["Emoticon packs", "Emoticons"])

	def test_only_a_focused_pack_has_a_name_and_nvda_keeps_its_own_button_speech(self):
		self.active = self.pack
		self.poll()
		self.poll()
		self.assertEqual(self.messages, ["Example pack"])
		self.active = self.recent
		self.focus.role = MODULES["controlTypes"].Role.BUTTON
		self.focus.name = "Recent/Favorites"
		self.poll()
		self.assertEqual(self.messages, ["Example pack"])

	def test_pack_and_list_require_the_native_tabs_not_a_store_title(self):
		self.mini.CurrentName = "Different tab"
		self.poll()
		self.active = self.tiles
		self.host = self.focus.windowHandle = 13
		self.poll()
		self.assertEqual(self.messages, [])

	def test_virtual_list_and_pack_pane_may_have_non_eva_child_hosts(self):
		# The pane and the list have the same generic heading when the list exposes a child.
		self.tiles.first = object()
		with patch.object(MODULES["winUser"], "getClassName", return_value="OtherNativeClass"):
			self.poll()
			self.host = self.focus.windowHandle = 13
			self.active = self.grid
			self.poll()
			self.assertEqual(self.messages, ["Emoticon packs", "Emoticons"])
			self.active = self.tiles
			self.poll()
		self.assertEqual(self.messages, ["Emoticon packs", "Emoticons"])

	def test_marked_pack_pane_does_not_require_the_regular_recent_button(self):
		# Vary the pack controls in the known regular shape; this is not a Mini capture.
		self.recent.CurrentName = "Another pack"
		self.poll()
		self.poll()
		self.assertEqual(self.messages, ["Emoticon packs"])
		self.active = self.recent
		self.poll()
		self.assertEqual(self.messages, ["Emoticon packs", "Another pack"])

	def test_marked_pane_with_matching_host_but_not_in_the_picker_is_rejected(self):
		self.active = node(
			50033, host=12, marker="Emoticon pane", children=(node(50000, "Recent/Favorites"),)
		)
		self.poll()
		self.assertEqual(self.messages, [])

	def test_focused_pack_requires_membership_in_a_complete_pane_read(self):
		self.active = node(50000, "Other button")
		self.active.parent = self.packs
		self.sample()
		self.assertIsNone(self.queue[-1][1][0].section)

		self.active = self.pack
		self.pack.next = self.pack
		self.sample()
		self.assertIsNone(self.queue[-1][1][0].section)
		self.pack.next = None
		self.poll()
		self.assertEqual(self.messages, ["Example pack"])

	def test_only_the_focused_list_can_report_no_exposed_items(self):
		self.host = self.focus.windowHandle = 13
		self.active = self.grid
		self.sample()
		heading = self.queue[-1][1][0].section
		self.assertEqual(heading.kind, "emoticons")
		self.assertFalse(getattr(heading, "itemsNotExposed", False))

		self.active = self.tiles
		self.sample()
		status = self.queue[-1][1][0].section
		self.assertEqual(status.kind, "emoticons")
		self.assertTrue(getattr(status, "itemsNotExposed", False))

		# Only the existence of a UIA child is probed, not any of its data.
		self.tiles.first = object()
		self.sample()
		withChild = self.queue[-1][1][0].section
		self.assertEqual(withChild.kind, "emoticons")
		self.assertFalse(withChild.itemsNotExposed)

	def test_unexposed_tiles_report_the_accessibility_limit_once(self):
		self.host = self.focus.windowHandle = 13
		self.focus.role = MODULES["controlTypes"].Role.LIST
		self.active = self.tiles
		self.poll()
		self.poll()
		self.assertEqual(self.messages, ["NVDA cannot read individual emoticons in this list."])

	def test_unexposed_tiles_do_not_interrupt_new_native_item_focus_on_same_host(self):
		self.host = self.focus.windowHandle = 13
		self.focus.role = MODULES["controlTypes"].Role.LIST
		self.active = self.tiles
		self.sample()
		self.focus.role = MODULES["controlTypes"].Role.LISTITEM
		self.deliver()
		self.assertEqual(self.messages, [])

	def test_picker_does_not_probe_a_list_missing_from_its_reported_pane(self):
		self.host = self.focus.windowHandle = 13
		self.active = node(50008)
		self.active.parent = self.grid
		firstChild = self.monitor._walker.GetFirstChildElement

		def deny_unverified_list(target):
			if target is self.active:
				self.fail("Child lookup on a list outside the pane's current children")
			return firstChild(target)

		self.monitor._walker.GetFirstChildElement = deny_unverified_list
		self.sample()
		self.assertIsNone(self.queue[-1][1][0].section)

	def test_failed_list_child_lookup_is_not_evidence_of_unexposed_items(self):
		self.host = self.focus.windowHandle = 13
		self.active = self.tiles

		def first_child(target):
			if target is self.tiles:
				raise OSError
			return target.first

		self.monitor._walker.GetFirstChildElement = Mock(side_effect=first_child)
		self.sample()
		self.assertTrue(
			any(args[0] is self.tiles for args, _ in self.monitor._walker.GetFirstChildElement.call_args_list)
		)
		heading = self.queue[-1][1][0].section
		self.assertEqual(heading.kind, "emoticons")
		self.assertFalse(getattr(heading, "itemsNotExposed", False))

	def test_stale_focus_on_a_different_button_does_not_hide_the_new_name(self):
		self.active = self.pack
		self.focus.role = MODULES["controlTypes"].Role.BUTTON
		self.focus.UIAElement = SimpleNamespace(cachedName="Recent/Favorites")
		self.poll()
		self.assertEqual(self.messages, ["Example pack"])

	def test_native_host_checked_again_when_focus_moves_within_popup(self):
		def change(target):
			self.host = 13
			return target.first

		self.monitor._walker.GetFirstChildElement = change
		self.sample()
		self.assertIsNone(self.queue[0][1][0].section)

	def test_picker_discards_a_focus_change_between_buttons_on_the_same_host(self):
		self.active = self.pack

		def change(target):
			self.active = self.recent
			return target.first

		self.monitor._walker.GetFirstChildElement = change
		self.sample()
		self.assertIsNone(self.queue[-1][1][0].section)
		self.poll()
		self.assertEqual(self.messages, ["Recent/Favorites"])

	def test_picker_discards_a_stale_label_even_when_focus_identity_matches(self):
		self.active = self.pack

		def changed_label():
			if self.lookup.call_count == 2:
				self.pack.CurrentName = "Refreshed pack"
			return self.pack

		self.lookup.side_effect = changed_label
		self.sample()
		self.assertIsNone(self.queue[-1][1][0].section)
		self.poll()
		self.assertEqual(self.messages, ["Refreshed pack"])

	def test_slow_or_looping_tab_providers_cannot_turn_into_a_positive_match(self):
		self.mini.next = self.mini
		self.poll()
		self.assertEqual(self.messages, [])

	def test_focus_on_picker_edit_fails_closed_before_traversal(self):
		self.active = node(50004, "ignored", host=12)
		self.monitor._walker.GetFirstChildElement = Mock(side_effect=AssertionError)
		self.poll()
		self.assertEqual(self.messages, [])

	def test_foreign_or_unmarked_pack_group_is_not_recognized(self):
		self.recent.CurrentProcessId = 99
		self.poll()
		self.recent.CurrentProcessId = 42
		self.packs.CurrentAutomationId = "other"
		self.poll()
		self.assertEqual(self.messages, [])

	def test_localized_tabs_and_recent(self):
		self.root.CurrentAutomationId = "スタンプ"
		self.packs.CurrentAutomationId = "スタンプ"
		self.tab.CurrentName = "スタンプタブ"
		self.mini.CurrentName = "ミニスタンプタブ"
		self.recent.CurrentName = "最近使用/お気に入り"
		self.poll()
		self.assertEqual(self.messages, ["Emoticon packs"])

	def test_focus_in_folder_pane_and_its_scrollbar_not_the_buttons(self):
		self.folder_view()
		self.poll()
		self.active = self.unread
		self.poll()
		self.active = self.scroll
		self.host = self.focus.windowHandle = 13
		self.poll()
		self.active = self.manage
		self.host = self.focus.windowHandle = 12
		self.poll()
		self.assertEqual(self.messages, ["Chatroom folders", "Chatroom folders scroll bar"])

	def test_main_page_with_folder_group_is_distinct_from_unrelated_pane(self):
		self.folder_view()
		self.active = self.page
		self.page.CurrentNativeWindowHandle = 13
		self.host = self.focus.windowHandle = 13
		self.manage.CurrentName = "Other"
		self.poll()
		self.assertEqual(self.messages, [])
		self.manage.CurrentName = "Manage chatroom folders"
		self.poll()
		self.assertEqual(self.messages, ["Chats"])

	def test_wrong_owner_pending_focus_and_stale_target_remain_silent(self):
		self.sample()
		self.host = 13
		self.deliver()
		self.host = 12
		self.focus.processID = 99
		self.poll()
		self.focus.processID = 42
		with patch.object(MODULES["eventHandler"], "isPendingEvents", return_value=True):
			self.poll()
		with patch.object(kakao, "isLockScreenModeActive", return_value=True):
			self.poll()
		self.sample()
		self.app.event_appModule_loseFocus()
		self.deliver()
		self.assertEqual(self.messages, [])

	def test_later_sample_invalidates_queued_pane_even_on_same_host(self):
		self.sample()
		self.active = self.pack
		self.sample()
		self.deliver()
		self.assertEqual(self.messages, ["Example pack"])

	def test_open_native_menu_over_pane_blocks_lookup_and_queued_speech(self):
		self.sample()
		self.lookup.reset_mock()
		menu = SimpleNamespace(hwndFocus=12, hwndMenuOwner=10, flags=4)
		with patch.object(MODULES["winUser"], "getGUIThreadInfo", return_value=menu):
			self.deliver()
			self.poll()
			self.lookup.assert_not_called()
		self.assertEqual(self.messages, [])
		self.poll()
		self.assertEqual(self.messages, ["Emoticon packs"])

	def test_background_menu_and_message_lists_do_not_read_global_focus(self):
		self.sample(background=True)
		self.folder_view()
		self.host = 11
		self.poll()
		with patch.object(MODULES["winUser"], "getClassName", return_value="EVA_Menu"):
			self.host = 12
			self.poll()
		self.lookup.assert_not_called()
		self.assertEqual(self.messages, [])

	def test_failed_or_slow_lookup_does_not_replace_the_actual_focus(self):
		self.lookup.side_effect = OSError
		self.poll()
		self.lookup.side_effect = None
		self.lookup.return_value = self.packs
		self.sample()
		with patch.object(kakao.time, "monotonic", return_value=10**10):
			self.deliver()
		self.assertEqual(self.messages, [])
