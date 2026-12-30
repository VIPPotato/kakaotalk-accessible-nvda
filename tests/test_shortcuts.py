"""App-local binding and queued-command checks through the production AppModule.

NVDA/Win32 doubles cover declared bindings and foreground ownership, not the
actual keyboard hook, provider behavior, focus delivery or audible speech.
"""

import types
import unittest
from unittest.mock import Mock, patch

from test_focus import MODULES, kakao
from appModules._kakao.state import CallTarget, MessageTracker, Snapshot


class ShortcutTests(unittest.TestCase):
	def setUp(self):
		self.spoken = []
		self.foreground = 10
		self.app = kakao.AppModule.__new__(kakao.AppModule)
		self.app.processID = 42
		self.app._terminated = False
		self.app._announceMessages = True
		self.app._call = None
		self.app._messageTracker = MessageTracker()
		self.app._typingTracker = kakao.TypingTracker()
		self.app._monitor = Mock()
		self.app._monitor.answer.return_value = True
		self.target = CallTarget(10, (42, 10, 4, 100), (42, 10, 4, 101))
		self.app._gestureMap = {
			identifier.lower(): method
			for name, method in vars(kakao.AppModule).items()
			if name.startswith("script_")
			for identifier in getattr(method, "gestures", ())
		}
		for target, name, value in (
			(MODULES["ui"], "message", self.spoken.append),
			(MODULES["winUser"], "getForegroundWindow", lambda: self.foreground),
			(
				MODULES["winUser"],
				"getWindowThreadProcessID",
				lambda hwnd: (42 if hwnd in (10, 30, 40) else 99, 7),
			),
			# NVDA can still hold the old focus object after another app becomes foreground.
			(MODULES["api"], "getFocusObject", lambda: types.SimpleNamespace(processID=42, windowHandle=12)),
		):
			patcher = patch.object(target, name, value, create=True)
			patcher.start()
			self.addCleanup(patcher.stop)

	def gesture_for(self, name):
		# Use the currently declared key so ownership checks also reach the old
		# production lookup in the expected-failing baseline.
		identifier = next(
			identifier for identifier, method in self.app._gestureMap.items() if method.__name__ == name
		)
		return types.SimpleNamespace(normalizedIdentifiers=[identifier])

	def commands(self):
		return (self.app.script_toggleAnnouncements,)

	def test_only_session_toggle_and_explicit_answer_are_bound(self):
		self.assertEqual(
			{identifier: method.__name__ for identifier, method in self.app._gestureMap.items()},
			{
				"kb:alt+m": "script_toggleAnnouncements",
				"kb:alt+shift+a": "script_answerCall",
			},
		)

	def test_lookup_resolves_in_each_window_of_the_same_process(self):
		for hwnd in (10, 30, 40):
			self.foreground = hwnd
			for command in self.commands():
				with self.subTest(window=hwnd, command=command.__name__):
					self.assertEqual(self.app.getScript(self.gesture_for(command.__name__)), command)

	def test_lookup_yields_in_another_process_even_with_stale_kakao_focus(self):
		self.foreground = 20
		for command in self.commands():
			with self.subTest(command=command.__name__):
				self.assertIsNone(self.app.getScript(self.gesture_for(command.__name__)))

	def test_lookup_yields_without_a_foreground_window_or_a_known_process(self):
		for hwnd in (0, 99):
			self.foreground = hwnd
			with self.subTest(window=hwnd):
				self.assertIsNone(self.app.getScript(self.gesture_for("script_toggleAnnouncements")))

	def test_terminated_module_yields_all_bound_commands(self):
		self.app._terminated = True
		for command in self.commands():
			with self.subTest(command=command.__name__):
				self.assertIsNone(self.app.getScript(self.gesture_for(command.__name__)))

	def test_extra_modifiers_native_keys_and_retired_bindings_are_unclaimed(self):
		for identifier in (
			"kb:alt+k",
			"kb:alt+l",
			"kb:tab",
			"kb:shift+tab",
			"kb:alt+shift+a",  # No active incoming call.
			"kb:control+l",
			"kb:alt+n",
			"kb:alt+x",
			"kb:alt+shift+l",
			"kb:alt+control+k",
			"kb:alt+windows+m",
			"kb:alt+nvda+k",
			"kb:alt+nvda+l",
			"kb:alt+nvda+m",
			"kb:alt+nvda+uparrow",
			"kb:alt+nvda+downarrow",
			"kb:alt+uparrow",
			"kb:alt+downarrow",
		):
			with self.subTest(identifier=identifier):
				gesture = types.SimpleNamespace(normalizedIdentifiers=[identifier])
				self.assertIsNone(self.app.getScript(gesture))

	def test_commands_queued_before_switching_apps_have_no_effect(self):
		commands = [self.app.getScript(self.gesture_for(command.__name__)) for command in self.commands()]
		self.assertTrue(all(commands))
		self.foreground = 20
		for command in commands:
			command(None)
		self.assertEqual(self.spoken, [])
		self.assertTrue(self.app._announceMessages)

	def test_commands_queued_before_termination_have_no_effect(self):
		commands = [self.app.getScript(self.gesture_for(command.__name__)) for command in self.commands()]
		self.assertTrue(all(commands))
		self.app._terminated = True
		for command in commands:
			command(None)
		self.assertEqual(self.spoken, [])
		self.assertTrue(self.app._announceMessages)

	def test_toggle_still_operates_in_kakao(self):
		self.app.script_toggleAnnouncements(None)
		self.app.script_toggleAnnouncements(None)
		self.assertTrue(self.app._announceMessages)
		self.assertEqual(self.spoken, ["Automatic chat announcements off", "Automatic chat announcements on"])

	def test_removed_review_commands_are_not_available_for_rebinding(self):
		self.assertFalse(hasattr(self.app, "script_controls"))
		self.assertFalse(hasattr(self.app, "script_latestMessage"))
		self.assertFalse(hasattr(self.app, "script_previousMessage"))
		self.assertFalse(hasattr(self.app, "script_nextMessage"))

	def lookup_answer(self):
		gesture = types.SimpleNamespace(normalizedIdentifiers=["kb:alt+shift+a"])
		command = self.app.getScript(gesture)
		self.assertIsNotNone(command)
		return command, gesture

	def test_ring_notice_alone_never_arms_answer_or_reads_a_title(self):
		with patch.dict(MODULES["config"].conf["presentation"], {"reportDynamicContentChanges": True}):
			self.app._handleSnapshot(Snapshot(ring=self.target))
		self.assertEqual(self.spoken, ["Incoming KakaoTalk call."])
		self.assertIsNone(self.app._call)
		self.app._monitor.answer.assert_not_called()

	def test_only_explicit_keypress_requests_answer_for_matching_foreground_pair(self):
		self.app._handleSnapshot(Snapshot(window=10, call=self.target))
		command, gesture = self.lookup_answer()
		self.app._monitor.answer.assert_not_called()
		self.assertEqual(self.spoken, [])
		command(gesture)
		self.app._monitor.answer.assert_called_once()
		self.assertEqual(self.app._monitor.answer.call_args.args[0], self.target)
		self.assertIsNone(self.app.getScript(types.SimpleNamespace(normalizedIdentifiers=["kb:alt+shift+a"])))

	def test_call_gesture_cannot_transfer_to_a_different_or_reopened_call(self):
		for cause in ("other process", "other window", "error", "replacement", "end", "reopen", "stop"):
			with self.subTest(cause=cause):
				self.foreground = 10
				self.app._terminated = False
				self.app._handleSnapshot(Snapshot(window=10, call=self.target))
				command, gesture = self.lookup_answer()
				if cause in ("other process", "other window"):
					self.foreground = 20 if cause == "other process" else 30
				elif cause == "stop":
					self.app._terminated = True
				elif cause == "error":
					self.app._handleSnapshot(Snapshot(error=True))
				elif cause == "replacement":
					self.app._handleSnapshot(Snapshot(window=10, call=CallTarget(10, (1,), (2,))))
				else:
					self.app._handleSnapshot(Snapshot(window=10))
					if cause == "reopen":
						self.app._handleSnapshot(
							Snapshot(window=10, call=CallTarget(10, (42, 10, 4, 100), (42, 10, 4, 101)))
						)
				command(gesture)
				self.app._monitor.answer.assert_not_called()

	def test_no_answer_lookup_after_leaving_the_window(self):
		self.app._handleSnapshot(Snapshot(window=10, call=self.target))
		for hwnd in (30, 20, 0):
			self.foreground = hwnd
			gesture = types.SimpleNamespace(normalizedIdentifiers=["kb:alt+shift+a"])
			self.assertIsNone(self.app.getScript(gesture))

	def test_failed_answer_reports_failure_and_invalidates_old_state(self):
		self.app._handleSnapshot(Snapshot(window=10, call=self.target))
		self.app._handleSnapshot(Snapshot(window=10, error=True, actionResult="unavailable"))
		self.assertIsNone(self.app._call)
		self.assertEqual(self.spoken, ["Could not answer the KakaoTalk call."])


if __name__ == "__main__":
	unittest.main()
