"""Exercise snapshot delivery through the production AppModule, with NVDA doubles."""

import types
import unittest
from unittest.mock import patch

from test_focus import MODULES, kakao
from appModules._kakao.state import Message, MessageTracker, Snapshot


class AnnouncementTests(unittest.TestCase):
	def setUp(self):
		self.spoken = []
		MODULES["ui"].message = self.spoken.append
		MODULES["eventHandler"].isPendingEvents = lambda *a: False
		MODULES["api"].getFocusObject = lambda: types.SimpleNamespace(processID=42, windowHandle=12, role=4)
		MODULES["winUser"].getForegroundWindow = lambda: 10
		self.nativeFocus = 12
		gui = patch.object(
			MODULES["winUser"],
			"getGUIThreadInfo",
			lambda tid: types.SimpleNamespace(hwndFocus=self.nativeFocus),
		)
		gui.start()
		self.addCleanup(gui.stop)
		MODULES["config"].conf["presentation"]["reportDynamicContentChanges"] = True
		self.app = kakao.AppModule.__new__(kakao.AppModule)
		self.app.processID = 42
		self.app._terminated = False
		self.app._announceMessages = True
		self.app._messageTracker = MessageTracker()
		self.app._typingTracker = kakao.TypingTracker()
		self.app._call = None
		self.first = Message((42, 11, 4, 1), "[Sender] , first [1:00 PM]")
		self.second = Message((42, 11, 4, 2), "[Sender] , second [1:01 PM]")

	def publish(self, messages):
		self.app._handleSnapshot(Snapshot(window=10, history=11, messages=messages))

	def test_arrival_is_spoken_while_composing(self):
		self.publish((self.first,))
		self.publish((self.first, self.second))
		self.assertEqual(self.spoken, [self.second.text])

	def test_page_change_must_not_speak_a_count_or_any_of_the_rows(self):
		for count in (2, 3, 10):
			with self.subTest(count=count):
				self.app._resetChat()
				self.spoken.clear()
				rows = tuple(Message((42, 11, 4, i), f"history {i}") for i in range(2, 2 + count))
				self.publish((self.first,))
				self.publish((self.first, *rows))
				self.publish((self.first, *rows))
				self.assertEqual(self.spoken, [])
				fresh = Message((42, 11, 4, 99), "one new message")
				self.publish((self.first, *rows, fresh))
				self.assertEqual(self.spoken, [fresh.text])

	def typing_sample(self):
		return Snapshot(window=10, history=11, messages=(self.first,), typingRow=(42, 11, 4, 90))

	def test_typing_never_interrupts_or_replays_after_suppression(self):
		busy = self.typing_sample()
		for cause in ("history", "menu", "pending", "dynamic", "lock", "sleep", "hidden"):
			with self.subTest(cause=cause):
				self.app._resetChat()
				self.spoken.clear()
				self.publish((self.first,))
				self.app._handleSnapshot(busy)
				with (
					patch.object(self.app, "sleepMode", cause == "sleep"),
					patch.object(kakao, "isLockScreenModeActive", return_value=cause == "lock"),
					patch.object(MODULES["winUser"], "isWindowVisible", return_value=cause != "hidden"),
					patch.object(MODULES["eventHandler"], "isPendingEvents", return_value=cause == "pending"),
					patch.dict(
						MODULES["config"].conf["presentation"], reportDynamicContentChanges=cause != "dynamic"
					),
					patch.object(
						MODULES["api"],
						"getFocusObject",
						return_value=types.SimpleNamespace(
							processID=42,
							windowHandle=11 if cause == "history" else 12,
							role=1 if cause == "menu" else 4,
						),
					),
				):
					self.app._handleSnapshot(busy)
				self.app._handleSnapshot(busy)
				self.app._handleSnapshot(busy)
				self.assertEqual(self.spoken, [])
				self.publish((self.first,))
				self.app._handleSnapshot(busy)
				self.app._handleSnapshot(busy)
				self.assertEqual(self.spoken, ["Someone is typing"])

	def test_losing_focus_provider_failure_and_expiration_cancel_pending_typing(self):
		busy = self.typing_sample()
		for cause in ("error", "focus", "expired", "window", "no history"):
			with self.subTest(cause=cause):
				self.app._resetChat()
				self.publish((self.first,))
				self.app._handleSnapshot(busy)
				if cause == "error":
					self.app._handleSnapshot(Snapshot(error=True))
				elif cause == "focus":
					self.app.event_appModule_loseFocus()
				elif cause == "expired":
					self.app._handleSnapshot(busy, queuedAt=kakao.time.monotonic() - 3)
				elif cause == "window":
					with patch.object(MODULES["winUser"], "getForegroundWindow", return_value=20):
						self.app._handleSnapshot(busy)
				else:
					self.app._handleSnapshot(Snapshot(window=10))
				self.app._handleSnapshot(busy)
				self.app._handleSnapshot(busy)
				self.assertEqual(self.spoken, [])

	def drain_after_typing(self, latest):
		self.publish((self.first,))
		self.app._handleSnapshot(self.typing_sample())
		pending = []
		queue = MODULES["queueHandler"]
		with (
			patch.object(queue, "eventQueue", object(), create=True),
			patch.object(queue, "queueFunction", lambda q, f, *a: pending.append((f, a)), create=True),
		):
			self.app._enqueueSnapshot(self.typing_sample())
			self.app._enqueueSnapshot(latest)
		self.assertEqual(len(pending), 2)
		for callback, args in pending:
			callback(*args)

	def test_pending_typing_is_silent_if_a_message_was_already_queued(self):
		self.drain_after_typing(Snapshot(window=10, history=11, messages=(self.first, self.second)))
		self.assertEqual(self.spoken, [self.second.text])

	def test_queued_message_takes_priority_if_the_blank_row_is_still_on_screen(self):
		self.drain_after_typing(
			Snapshot(window=10, history=11, messages=(self.first, self.second), typingRow=(42, 11, 4, 90))
		)
		self.assertEqual(self.spoken, [self.second.text])

	def test_disappearing_row_cancels_queued_typing_without_a_message(self):
		self.drain_after_typing(Snapshot(window=10, history=11, messages=(self.first,)))
		self.assertEqual(self.spoken, [])

	def test_queued_typing_speaks_once_while_same_row_is_still_present(self):
		self.drain_after_typing(self.typing_sample())
		self.assertEqual(self.spoken, ["Someone is typing"])

	def test_history_navigation_is_not_interrupted_or_replayed(self):
		self.publish((self.first,))
		MODULES["api"].getFocusObject = lambda: types.SimpleNamespace(processID=42, windowHandle=11, role=5)
		self.publish((self.first, self.second))
		self.assertEqual(self.spoken, [])
		MODULES["api"].getFocusObject = lambda: types.SimpleNamespace(processID=42, windowHandle=12, role=4)
		self.publish((self.first, self.second))
		self.assertEqual(self.spoken, [])

	def test_menu_is_not_interrupted(self):
		self.publish((self.first,))
		MODULES["api"].getFocusObject = lambda: types.SimpleNamespace(processID=42, windowHandle=13, role=1)
		self.publish((self.first, self.second))
		self.assertEqual(self.spoken, [])

	def test_dynamic_content_preference_is_respected(self):
		self.publish((self.first,))
		MODULES["config"].conf["presentation"]["reportDynamicContentChanges"] = False
		self.publish((self.first, self.second))
		self.assertEqual(self.spoken, [])

	def test_session_toggle_consumes_arrivals_while_off(self):
		self.app._announceMessages = False
		self.publish((self.first,))
		self.publish((self.first, self.second))
		self.app._announceMessages = True
		self.publish((self.first, self.second))
		self.assertEqual(self.spoken, [])

	def test_late_callback_after_termination_has_no_effect(self):
		self.app._terminated = True
		self.publish((self.first, self.second))
		self.assertEqual(self.spoken, [])
		self.assertIsNone(self.app._messageTracker.last)

	def test_provider_failure_rebaselines_without_replaying_history(self):
		self.publish((self.first,))
		self.app._handleSnapshot(Snapshot(error=True))
		self.publish((self.first, self.second))
		self.assertEqual(self.spoken, [])

	def test_stale_focus_with_a_reused_handle_cannot_read_this_chat(self):
		self.publish((self.first,))
		MODULES["api"].getFocusObject = lambda: types.SimpleNamespace(processID=42, windowHandle=20, role=4)
		self.publish((self.first, self.second))
		self.assertEqual(self.spoken, [])

	def test_invalid_foreground_sample_must_not_prime_next_chat(self):
		MODULES["winUser"].getForegroundWindow = lambda: 20
		self.publish((self.first,))
		MODULES["winUser"].getForegroundWindow = lambda: 10
		self.publish((self.first, self.second))
		self.assertEqual(self.spoken, [])

	def test_native_focus_in_another_window_of_the_same_process_blocks_speech(self):
		self.publish((self.first,))
		MODULES["api"].getFocusObject = lambda: types.SimpleNamespace(processID=42, windowHandle=14, role=4)
		self.publish((self.first, self.second))
		self.assertEqual(self.spoken, [])

	def test_multiline_arrival_preserves_the_full_text(self):
		self.publish((self.first,))
		text = "[Sender] , first line\nsecond line [1:10 PM]"
		self.publish((self.first, Message((42, 11, 4, 10), text)))
		self.assertEqual(self.spoken, [text])

	def test_session_sleep_does_not_read_or_replay_arrivals(self):
		self.publish((self.first,))
		self.app.sleepMode = True
		self.publish((self.first, self.second))
		self.app.sleepMode = False
		self.publish((self.first, self.second))
		self.assertEqual(self.spoken, [])

	def test_another_process_reusing_the_foreground_handle_cannot_trigger_speech(self):
		self.publish((self.first,))
		with patch.object(MODULES["winUser"], "getWindowThreadProcessID", return_value=(99, 1)):
			self.publish((self.first, self.second))
		self.assertEqual(self.spoken, [])

	def test_absent_history_is_not_an_observed_empty_chat(self):
		self.app._handleSnapshot(Snapshot(window=10, history=0))
		self.publish((self.first, self.second))
		self.assertEqual(self.spoken, [])

	def test_replacing_empty_history_does_not_read_existing_messages(self):
		self.publish(())
		oldMessage = Message((42, 22, 4, 100), "[Sender] , older history [12:00 PM]")
		self.app._handleSnapshot(Snapshot(window=10, history=22, messages=(oldMessage,)))
		self.assertEqual(self.spoken, [])

	def test_first_arrival_in_same_observed_empty_history_is_spoken(self):
		self.publish(())
		self.publish(())
		self.publish((self.first,))
		self.assertEqual(self.spoken, [self.first.text])

	def test_a_single_empty_poll_is_not_proof_the_chat_was_empty(self):
		self.publish(())
		self.publish((self.first,))
		self.publish((self.first, self.second))
		self.assertEqual(self.spoken, [self.second.text])

	def test_pending_transition_does_not_read_or_replay_private_text(self):
		self.publish((self.first,))
		with patch.object(MODULES["eventHandler"], "isPendingEvents", return_value=True):
			self.publish((self.first, self.second))
		self.publish((self.first, self.second))
		self.assertEqual(self.spoken, [])

	def test_native_focus_moved_into_history_before_nvda_focus_event(self):
		self.publish((self.first,))
		self.nativeFocus = 11
		self.publish((self.first, self.second))
		self.assertEqual(self.spoken, [])

	def test_foreground_chat_switch_with_reused_history_handle_rebaselines(self):
		self.publish((self.first,))
		MODULES["winUser"].getForegroundWindow = lambda: 14
		self.nativeFocus = 14
		MODULES["api"].getFocusObject = lambda: types.SimpleNamespace(processID=42, windowHandle=14, role=4)
		self.app._handleSnapshot(Snapshot(window=14, history=11, messages=(self.first, self.second)))
		self.assertEqual(self.spoken, [])

	def test_transient_loss_of_app_focus_discards_queued_message_history(self):
		pending = []
		queue = MODULES["queueHandler"]
		with (
			patch.object(queue, "eventQueue", object(), create=True),
			patch.object(queue, "queueFunction", lambda q, f, *args: pending.append((f, args)), create=True),
		):
			self.app._enqueueSnapshot(Snapshot(window=10, history=11, messages=(self.first,)))
			self.app.event_appModule_loseFocus()
			for function, arguments in pending:
				function(*arguments)
		self.publish((self.first, self.second))
		self.assertEqual(self.spoken, [])

	def test_expired_sample_after_stalled_nvda_cannot_speak_or_prime_arrivals(self):
		self.publish((self.first,))
		with patch.object(kakao.time, "monotonic", return_value=3.1):
			snapshot = Snapshot(window=10, history=11, messages=(self.first, self.second))
			self.app._handleSnapshot(snapshot, 0, 1)
		self.publish((self.first, self.second))
		self.assertEqual(self.spoken, [])

	def test_lock_screen_discards_chat_even_if_focus_has_not_caught_up(self):
		self.publish((self.first,))
		with patch.object(kakao, "isLockScreenModeActive", return_value=True):
			self.publish((self.first, self.second))
		self.publish((self.first, self.second))
		self.assertEqual(self.spoken, [])

	def test_queue_drain_rechecks_history_window_identity_before_speaking(self):
		for method, staleResult in (
			("isWindowVisible", False),
			("getClassName", "EVA_Window"),
			("getControlID", 101),
			("getWindowThreadProcessID", (99, 7)),
		):
			self.app._resetChat()
			self.publish((self.first,))
			original = getattr(MODULES["winUser"], method)
			with (
				self.subTest(method=method),
				patch.object(MODULES["winUser"], method, lambda h: staleResult if h == 11 else original(h)),
			):
				self.publish((self.first, self.second))
				self.assertEqual(self.spoken, [])
				self.assertIsNone(self.app._messageTracker.last)

	def test_reparented_history_cannot_be_announced_under_the_old_chat(self):
		self.publish((self.first,))
		original = MODULES["winUser"].isDescendantWindow
		with patch.object(MODULES["winUser"], "isDescendantWindow", lambda p, c: c != 11 and original(p, c)):
			self.publish((self.first, self.second))
		self.assertEqual(self.spoken, [])

	def test_owner_can_change_while_nvda_reads_focus_properties(self):
		for change in ("app", "history", "focus"):
			with self.subTest(change=change):
				self.app._resetChat()
				self.nativeFocus = 12
				MODULES["winUser"].getForegroundWindow = lambda: 10
				self.publish((self.first,))
				owner = self

				class ChangingFocus:
					processID = 42
					windowHandle = 12

					@property
					def role(self):
						if change == "app":
							MODULES["winUser"].getForegroundWindow = lambda: 20
						elif change == "history":
							MODULES["winUser"].isWindowVisible = lambda h: h != 11
						else:
							owner.nativeFocus = 11
						return 4

				with (
					patch.object(MODULES["api"], "getFocusObject", return_value=ChangingFocus()),
					patch.object(MODULES["winUser"], "isWindowVisible", return_value=True),
				):
					self.publish((self.first, self.second))
				self.assertEqual(self.spoken, [])


if __name__ == "__main__":
	unittest.main()
