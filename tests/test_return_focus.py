"""Exercise the app's gainFocus hook in a modeled list -> chat -> list round trip.

NVDA sets focus and foreground before calling the app handler. The doubles
observe which object continues to the next handler, not real native focus.
"""

from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from test_focus import BaseUIA, MODULES, kakao


LIST_CLASS = "EVA_VH_ListControl_Dblclk"
ROLE = MODULES["controlTypes"].Role


class ReturnFocusTests(unittest.TestCase):
	def setUp(self):
		self.app = kakao.AppModule.__new__(kakao.AppModule)
		self.app.processID = 42
		self.app._terminated = False
		self.main = self.root(10, "KakaoTalk Dialog")
		self.chat = self.root(20, "ChatDlg - fixture")
		self.editor = SimpleNamespace(
			processID=42, windowHandle=21, windowClassName="RICHEDIT50W", role=ROLE.EDITABLETEXT
		)
		self.roots = {11: 10, 21: 20}
		self.visible = {10, 11}
		self.gui = SimpleNamespace(hwndFocus=11, hwndActive=10, flags=0, hwndMenuOwner=0)
		self.front = self.main
		self.focus = None
		self.events = []
		self.reported = []
		self.queued = Mock()
		for boundary, attrs in (
			(kakao, {"isLockScreenModeActive": lambda: False}),
			(
				MODULES["api"],
				{"getFocusObject": lambda: self.focus, "getForegroundObject": lambda: self.front},
			),
			(
				MODULES["eventHandler"],
				{
					"executeEvent": self.execute,
					"queueEvent": self.queued,
					"isPendingEvents": lambda name: False,
				},
			),
			(
				MODULES["winUser"],
				{
					"getForegroundWindow": lambda: self.gui.hwndActive,
					"getGUIThreadInfo": lambda tid: self.gui,
					"getWindowThreadProcessID": lambda hwnd: (42, 7),
					"getAncestor": lambda hwnd, flag: self.roots.get(hwnd, hwnd),
					"isDescendantWindow": lambda parent, child: self.roots.get(child) == parent,
					"isWindowVisible": lambda hwnd: hwnd in self.visible,
					"isWindowEnabled": lambda hwnd: True,
					"getClassName": lambda hwnd: LIST_CLASS if hwnd == 11 else "EVA_Window",
					"GUI_INMENUMODE": 4,
					"GUI_SYSTEMMENUMODE": 8,
					"GUI_POPUPMENUMODE": 16,
				},
			),
		):
			self.enterContext(patch.multiple(boundary, create=True, **attrs))
		self.row = self.list_object(ROLE.LISTITEM)
		self.row.states = {MODULES["controlTypes"].State.SELECTED}
		self.row.UIASelectionItemPattern = SimpleNamespace(CurrentIsSelected=True)
		identity = (42, 11, 4, 17)
		self.row.UIAElement.GetRuntimeId = Mock(return_value=identity)
		self.row.UIAElement.getCachedPropertyValue = Mock(return_value=identity)
		self.row.UIAElement.CurrentIsOffscreen = False
		self.row.UIAElement.CurrentIsEnabled = True
		self.container = self.list_object(ROLE.LIST)
		self.container.UIAElement.CurrentHasKeyboardFocus = True
		selection = SimpleNamespace(Length=1, GetElement=lambda index: self.row.UIAElement)
		self.read_selection = Mock(return_value=selection)
		self.container.UIASelectionPattern = SimpleNamespace(GetCurrentSelection=self.read_selection)

	@staticmethod
	def root(hwnd, identifier):
		return SimpleNamespace(
			processID=42,
			windowHandle=hwnd,
			UIAElement=SimpleNamespace(cachedNativeWindowHandle=hwnd, cachedAutomationId=identifier),
		)

	def list_object(self, role):
		info = BaseUIA()
		info.role = role
		info.windowClassName = LIST_CLASS
		info.UIAElement = SimpleNamespace(
			cachedControlType={ROLE.LISTITEM: 50007, ROLE.LIST: 50008, ROLE.BUTTON: 50000}[role],
			cachedNativeWindowHandle=11 if role == ROLE.LIST else 0,
		)
		classes = []
		self.app.chooseNVDAObjectOverlayClasses(info, classes)
		obj = classes[0]()
		obj.__dict__.update(vars(info))
		obj.windowHandle = 11
		obj.processID = 42
		obj.appModule = self.app
		return obj

	def dispatch(self, obj):
		self.focus = obj
		handler = getattr(self.app, "event_gainFocus", lambda obj, nextHandler: nextHandler())
		handler(obj, lambda: self.reported.append(obj))

	def execute(self, event, obj):
		self.events.append((event, obj))
		self.assertEqual(event, "gainFocus")
		self.dispatch(obj)

	def enter_chat(self):
		self.dispatch(self.row)
		self.visible.update((20, 21))
		self.front = self.chat
		self.gui.hwndActive = 20
		self.gui.hwndFocus = 21
		self.dispatch(self.editor)

	def close_chat_to(self, obj):
		self.visible.difference_update((20, 21))
		self.front = self.main
		self.gui.hwndActive = 10
		self.gui.hwndFocus = obj.windowHandle
		self.dispatch(obj)

	def assert_native_focus(self, *expected):
		self.assertEqual(self.events, [])
		self.queued.assert_not_called()
		self.assertEqual(self.reported, list(expected))
		self.assertIs(self.focus, expected[-1])

	def test_opening_chat_keeps_editor_without_reading_the_previous_row(self):
		self.enter_chat()
		self.assert_native_focus(self.row, self.editor)
		self.row.UIAElement.getCachedPropertyValue.assert_not_called()
		self.read_selection.assert_not_called()

	def test_return_to_native_list_does_not_replay_the_selected_row(self):
		self.enter_chat()
		self.close_chat_to(self.container)
		self.assert_native_focus(self.row, self.editor, self.container)
		self.read_selection.assert_not_called()

	def test_return_to_a_different_native_row_keeps_that_row(self):
		new_row = self.list_object(ROLE.LISTITEM)
		self.enter_chat()
		self.close_chat_to(new_row)
		self.assert_native_focus(self.row, self.editor, new_row)
		self.read_selection.assert_not_called()

	def test_native_filter_keeps_focus_and_later_list_entry_is_unmodified(self):
		filter_button = self.list_object(ROLE.BUTTON)
		self.enter_chat()
		self.close_chat_to(filter_button)
		self.assert_native_focus(self.row, self.editor, filter_button)
		self.dispatch(self.container)
		self.assert_native_focus(self.row, self.editor, filter_button, self.container)
		self.read_selection.assert_not_called()

	def test_list_selection_still_delivers_one_row_focus_event(self):
		self.dispatch(self.container)
		self.row.event_UIA_elementSelected()
		self.assertEqual(self.events, [("gainFocus", self.row)])
		self.assertEqual(self.reported, [self.container, self.row])
		self.assertTrue(self.row.stateChanged)
		self.assertIs(self.focus, self.row)
		self.queued.assert_not_called()
