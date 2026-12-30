"""Exercise the complete incoming-call button scan and explicit answer path with UIA doubles."""

import ctypes
from io import BytesIO
from pathlib import Path
from queue import Queue
import sys
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "addon"))
from appModules._kakao.monitor import Monitor, call_labels
from appModules._kakao import monitor
from appModules._kakao.state import CallTarget, Snapshot


class Button:
	CurrentControlType = 50000
	CurrentProcessId = 42
	CurrentIsEnabled = True
	CurrentIsOffscreen = False
	CurrentHelpText = ""

	def __init__(self, identity, name):
		self.identity = (42, 10, 4, identity)
		self.CurrentName = name
		self.invoker = Mock()
		self.pattern = SimpleNamespace(QueryInterface=lambda iid: self.invoker)

	def GetRuntimeId(self):
		return self.identity

	def GetCurrentPattern(self, pid):
		return self.pattern if pid == 10000 else None


class AnswerTests(unittest.TestCase):
	def setUp(self):
		self.reader = Monitor.__new__(Monitor)
		self.reader.pid = 42
		self.reader._stop = threading.Event()
		self.reader._wake = threading.Event()
		self.reader._commands = Queue(maxsize=1)
		self.reader._thread = SimpleNamespace(is_alive=lambda: True)
		self.reader._answered = None
		self.reader._nextScan = {}
		self.reader._seenCalls = {}
		self.reader._windows = lambda: [10]
		self.results = []
		self.reader._publish = self.results.append
		self.reader._pid = lambda hwnd: 42
		self.reader._class = lambda hwnd: "EVA_Window_Dblclk"
		self.reader._user = SimpleNamespace(
			GetForegroundWindow=lambda: 10,
			IsWindowVisible=lambda hwnd: True,
			IsWindowEnabled=lambda hwnd: True,
		)
		self.reader._uia = SimpleNamespace(IUIAutomationInvokePattern=object())
		self.reader._labels = frozenset({("receive call", "reject call"), ("통화 수락", "통화 거절")})
		self.root = SimpleNamespace(CurrentControlType=50032, CurrentProcessId=42, CurrentAutomationId="")
		self.reader._client = SimpleNamespace(ElementFromHandle=lambda hwnd: self.root)
		self.receive = Button(1, "Receive Call")
		self.reject = Button(2, "Reject call")
		self.other = Button(3, "More")
		self.items = [self.other, self.reject, self.receive]
		self.reader._walker = SimpleNamespace(
			GetFirstChildElement=lambda obj: self.items[0] if obj is self.root and self.items else None,
			GetNextSiblingElement=lambda obj: next(iter(self.items[self.items.index(obj) + 1 :]), None),
		)
		self.target = CallTarget(10, self.receive.identity, self.reject.identity)

	def assert_no_action(self):
		for button in (self.other, self.reject, self.receive):
			button.invoker.Invoke.assert_not_called()

	def answer(self):
		return self.reader._answer(self.target, time.monotonic())

	def test_only_the_two_specific_buttons_arm_answer(self):
		self.assertEqual(self.reader._read_window(10).call, self.target)
		self.assert_no_action()
		self.assertFalse(hasattr(self.reader, "activate"))
		self.assertTrue(self.answer())
		self.receive.invoker.Invoke.assert_called_once_with()
		self.reject.invoker.Invoke.assert_not_called()
		self.other.invoker.Invoke.assert_not_called()

	def test_installed_labels_are_paired_by_locale_not_mixed(self):
		data = (
			'<Items><String ID="IDS_GROUPFACETALK_TOOLTIP_RECEIVECALL"><en>Receive Call</en>'
			'<ko>통화 수락</ko></String><String ID="IDS_GROUPFACETALK_TOOLTIP_CALLDENY">'
			"<en>Reject call</en><ko>통화 거절</ko></String></Items>"
		)

		with patch.object(Path, "open", return_value=BytesIO(data.encode())):
			self.assertEqual(call_labels(Path("unused")), self.reader._labels)
		self.receive.CurrentName = "통화 수락"
		self.assertFalse(self.answer())
		self.assert_no_action()
		self.reject.CurrentName = "통화 거절"
		self.assertTrue(self.answer())

	def test_ambiguous_pairs_are_refused(self):
		for label in ("Receive Call", "Reject call"):
			with self.subTest(label=label):
				duplicate = Button(4, label)
				self.items.append(duplicate)
				self.assertFalse(self.answer())
				self.assertIsNone(self.reader._read_window(10).call)
				duplicate.invoker.Invoke.assert_not_called()
				self.items.pop()
		self.assert_no_action()

	def test_contradictory_accessible_labels_never_answer(self):
		self.receive.CurrentHelpText = "Reject call"
		self.assertIsNone(self.reader._read_window(10).call)
		self.assertFalse(self.answer())
		self.assert_no_action()

	def test_localized_pair_can_use_tooltips_on_unnamed_buttons(self):
		self.receive.CurrentHelpText = self.receive.CurrentName
		self.reject.CurrentHelpText = self.reject.CurrentName
		self.receive.CurrentName = self.reject.CurrentName = ""
		self.assertEqual(self.reader._read_window(10).call, self.target)
		self.assert_no_action()

	def test_partial_or_truncated_tree_cannot_arm_a_call(self):
		self.items.extend(Button(i, "Extra") for i in range(10, 120))
		self.assertFalse(self.answer())
		self.assert_no_action()

	def test_missing_reject_button_is_not_an_incoming_call(self):
		self.items.remove(self.reject)
		self.assertFalse(self.answer())
		self.assert_no_action()

	def test_same_name_replacement_of_either_button_is_not_invoked(self):
		for button in (self.receive, self.reject):
			with patch.object(button, "identity", (42, 10, 4, 999)):
				self.assertFalse(self.answer())
		self.assert_no_action()

	def test_ambiguous_or_unusable_identity_cannot_arm_answer(self):
		for value in (self.reject.identity, None, ()):
			with patch.object(self.receive, "identity", value):
				self.assertIsNone(self.reader._read_window(10).call)
				self.assertFalse(self.answer())
		self.assert_no_action()

	def test_buttons_must_be_enabled_visible_invokable_and_owned(self):
		for button in (self.receive, self.reject):
			for key, value in (
				("CurrentIsEnabled", False),
				("CurrentIsOffscreen", True),
				("CurrentProcessId", 99),
				("CurrentName", "Incoming Call"),
				("pattern", None),
			):
				with self.subTest(key=key), patch.object(button, key, value):
					self.assertFalse(self.answer())
		self.assert_no_action()

	def test_never_invoke_from_a_chat_main_window_or_menu(self):
		for appId in ("ChatDlg - fixture", "KakaoTalk Dialog"):
			with patch.object(self.root, "CurrentAutomationId", appId):
				self.assertFalse(self.answer())
		self.reader._class = lambda hwnd: "EVA_Menu"
		self.assertFalse(self.answer())
		self.assert_no_action()

	def test_other_process_or_foreground_refuses_action(self):
		for name, value in (
			("GetForegroundWindow", 20),
			("IsWindowVisible", False),
			("IsWindowEnabled", False),
		):
			with patch.object(self.reader._user, name, return_value=value):
				self.assertFalse(self.answer())
		self.reader._pid = lambda hwnd: 99
		self.assertFalse(self.answer())
		self.assert_no_action()

	def test_stop_or_expired_keypress_cannot_invoke(self):
		self.assertFalse(self.reader._answer(self.target, time.monotonic() - 10))
		self.reader.stop()
		self.assertFalse(self.answer())
		self.assertFalse(self.reader.answer(self.target, time.monotonic()))
		self.assert_no_action()

	def test_focus_changes_during_scan(self):
		def changed(root):
			self.reader._user.GetForegroundWindow = lambda: 20
			return self.items[0] if root is self.root else None

		self.reader._walker.GetFirstChildElement = changed
		self.assertFalse(self.answer())
		self.assert_no_action()

	def test_call_window_repurposed_as_picker_before_invoke(self):
		def change(iid):
			self.root.CurrentAutomationId = "Emoticon popup"
			return self.receive.invoker

		self.receive.pattern.QueryInterface = change
		self.assertFalse(self.answer())
		self.assertFalse(self.answer())
		self.assert_no_action()

	def test_stop_during_pattern_lookup(self):
		def lookup(pid):
			self.reader.stop()
			return self.receive.pattern

		self.receive.GetCurrentPattern = lookup
		self.assertFalse(self.answer())
		self.assert_no_action()

	def test_stop_during_interface_resolution(self):
		def resolve(iid):
			self.reader.stop()
			return self.receive.invoker

		self.receive.pattern.QueryInterface = resolve
		self.assertFalse(self.answer())
		self.assert_no_action()

	def test_reject_button_disappears_during_interface_resolution(self):
		def resolve(iid):
			self.reject.CurrentIsEnabled = False
			return self.receive.invoker

		self.receive.pattern.QueryInterface = resolve
		self.assertFalse(self.answer())
		self.assert_no_action()

	def test_answer_submission_is_bounded_and_only_wakes_the_worker(self):
		self.assertTrue(self.reader.answer(self.target, time.monotonic()))
		self.assertTrue(self.reader._wake.is_set())
		self.assertFalse(self.reader.answer(self.target, time.monotonic()))
		self.assert_no_action()

	def test_unchanged_call_rings_once_and_another_call_can_reuse_the_window(self):
		self.reader._poll((OSError,))
		self.reader._poll((OSError,))
		self.other.CurrentName = "Receive Call"
		self.reader._poll((OSError,))
		self.other.CurrentName = "More"
		self.reader._poll((OSError,))
		self.assertEqual([s.ring for s in self.results if s.ring], [self.target, self.target])
		self.assert_no_action()

	def test_background_error_does_not_invalidate_active_history(self):
		active = Snapshot(window=10, history=11)

		def read(hwnd, history=True):
			if hwnd == 10:
				return active
			self.assertFalse(history)
			raise OSError("window gone")

		self.reader._windows = lambda: [10, 13]
		self.reader._read_window = read
		self.reader._poll((OSError,))
		self.assertEqual(self.results, [active])
		self.assertEqual(self.reader.lastError, "OSError")

	def test_already_answered_pair_is_not_rearmed_while_still_visible(self):
		self.reader._answered = self.target
		self.reader._seenCalls = {10: self.target}
		self.reader._poll((OSError,))
		self.assertEqual(self.results, [Snapshot(window=10)])
		self.assert_no_action()

	def run_worker_once(self):
		# Exercise queue consumption, provider error reporting and apartment cleanup.
		# Both native boundaries are replaced before the worker starts.
		fakeCom = Mock(COMError=RuntimeError)
		self.reader._client.RawViewWalker = self.reader._walker
		fakeCom.CoCreateInstance.return_value = self.reader._client
		self.reader._automation = self.reader._uia
		self.reader._automation.CUIAutomation8 = SimpleNamespace(_reg_clsid_="fixture")
		self.reader._automation.IUIAutomation6 = object()
		self.reader._strings = None
		self.reader._seenCalls = {10: self.target}
		user = Mock()
		user.GetForegroundWindow.return_value = 10
		user.IsWindowVisible.return_value = True
		user.IsWindowEnabled.return_value = True
		self.reader._wake.wait = lambda timeout: self.reader.stop()
		with (
			patch.dict(sys.modules, {"comtypes": fakeCom}),
			patch.object(ctypes, "WinDLL", create=True, return_value=user),
			patch.object(ctypes, "WINFUNCTYPE", create=True),
			patch.object(monitor, "call_labels", return_value=self.reader._labels),
		):
			self.assertTrue(self.reader.answer(self.target, time.monotonic()))
			self.reader._run()
		fakeCom.CoInitializeEx.assert_called_once_with(fakeCom.COINIT_MULTITHREADED)
		fakeCom.CoUninitialize.assert_called_once_with()
		self.assertIsNone(self.reader._client)
		self.assertIsNone(self.reader._walker)
		self.reject.invoker.Invoke.assert_not_called()
		self.other.invoker.Invoke.assert_not_called()

	def test_worker_reports_a_request_without_claiming_connection_or_rearming(self):
		self.run_worker_once()
		self.receive.invoker.Invoke.assert_called_once_with()
		self.assertEqual(self.results, [Snapshot(window=10, actionResult="requested"), Snapshot(window=10)])

	def test_worker_does_not_retry_a_failed_invoke(self):
		self.receive.invoker.Invoke.side_effect = RuntimeError("provider failure")
		self.run_worker_once()
		self.receive.invoker.Invoke.assert_called_once_with()
		self.assertEqual(self.results[0], Snapshot(window=10, actionResult="unavailable", error=True))
		self.assertEqual(self.reader.lastError, "RuntimeError")
