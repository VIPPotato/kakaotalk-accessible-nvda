"""One bounded UIA scan through queued call speech, without NVDA, Win32 or a call."""

from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import test_controls as controls
from test_focus import BaseUIA, MODULES, kakao
from appModules._kakao import monitor


# A subset of the installed en/ko/ja table, not a dependency on a local installation.
_STRINGS = {
	"TOOLTIP_RECEIVECALL": ("Receive Call", "통화 수락", "通話を承諾"),
	"TOOLTIP_CALLDENY": ("Reject call", "통화 거절", "通話拒否"),
	"TOOLTIP_ENDCALL": ("End call", "통화 종료", "通話を終了"),
	"TOOLTIP_SET_MIC_ON": ("Microphone ON", "마이크 켜기", "マイクをオン"),
	"TOOLTIP_SET_MIC_OFF": ("Microphone OFF", "마이크 끄기", "マイクをオフ"),
	"TOOLTIP_SET_CAMERA_ON": ("Camera ON", "카메라 켜기", "カメラをオン"),
	"100024": ("Calling...", "보이스톡 해요.", "無料通話"),
	"100025": ("Video Calling...", "페이스톡 해요.", "ビデオ通話"),
	"100016": ("Connecting to Voice Call.", "보이스톡 연결 중 입니다.", "音声通話を開始します。"),
	"100119": ("Ongoing call", "참여 중인 통화", "参加中の通話"),
	"100117": ("Ended call", "종료된 통화", "終了した通話"),
	"100120": ("You’re already on this call from another device.", "", ""),
	"VOICETALK_100019": ("Voice Call", "보이스톡", "音声通話"),
	"VOICETALK_100092": ("Video Call", "페이스톡", "ビデオ通話"),
	"VOICETALK_100129": ("End voice call", "보이스톡 종료", "音声通話を終了"),
	"VOICETALK_100130": ("End video call", "페이스톡 종료", "ビデオ通話を終了"),
}


def strings():
	rows = []
	for key, (en, ko, ja) in _STRINGS.items():
		if not key.startswith("VOICETALK_"):
			key = "GROUPFACETALK_" + key
		rows.append(f'<String ID="IDS_{key}"><en>{en}</en><ko>{ko}</ko><ja>{ja}</ja></String>')
	return BytesIO(("<Items>" + "".join(rows) + "</Items>").encode())


def text(name, helpText=""):
	return SimpleNamespace(
		CurrentControlType=50020,
		CurrentProcessId=42,
		CurrentIsOffscreen=False,
		CurrentName=name,
		CurrentHelpText=helpText,
	)


def button(identity, name="", helpText=""):
	obj = controls.Button(identity, name)
	obj.CurrentHelpText = helpText
	return obj


class CallScreenTests(unittest.TestCase):
	def setUp(self):
		self.fixture = controls.AnswerTests()
		self.fixture.setUp()
		self.reader = self.fixture.reader
		self.reader._screenLabels = {}
		with patch.object(Path, "open", return_value=strings()):
			self.reader._labels = monitor.call_labels(Path("unused"), self.reader._screenLabels)
		self.items = self.fixture.items
		self.clock = 10.0
		self.spoken = []
		self.pending = []
		self.foreground = 10
		self.app = kakao.AppModule.__new__(kakao.AppModule)
		self.app.processID = 42
		self.app._terminated = False
		self.app._call = None
		self.app._monitor = self.reader
		self.app._messageTracker = kakao.MessageTracker()
		self.app._typingTracker = kakao.TypingTracker()
		self.reader._publish = self.app._enqueueSnapshot
		self.reader._user.GetForegroundWindow = lambda: self.foreground
		self.reader.answer = Mock()
		self.reader._client.ElementFromHandle = Mock(return_value=self.fixture.root)
		self.end = button(10, "End call")
		self.mic = button(11, helpText="Microphone ON")
		self.items[:] = [self.end, self.mic]
		for owner, key, value in (
			(kakao, "time", SimpleNamespace(monotonic=lambda: self.clock)),
			(MODULES["ui"], "message", self.spoken.append),
			(MODULES["winUser"], "getForegroundWindow", lambda: self.foreground),
			(MODULES["winUser"], "getGUIThreadInfo", lambda tid: SimpleNamespace(hwndFocus=10)),
			(MODULES["eventHandler"], "isPendingEvents", lambda event: False),
			(MODULES["queueHandler"], "eventQueue", object()),
			(MODULES["queueHandler"], "queueFunction", lambda q, f, *a: self.pending.append((f, a))),
		):
			self.enterContext(patch.object(owner, key, value, create=True))
		self.enterContext(
			patch.dict(MODULES["config"].conf["presentation"], reportDynamicContentChanges=True)
		)

	def tearDown(self):
		self.reader.answer.assert_not_called()
		self.fixture.assert_no_action()
		self.end.invoker.Invoke.assert_not_called()
		self.mic.invoker.Invoke.assert_not_called()

	def poll(self, *, hold=False):
		self.reader._poll((OSError, ValueError))
		if not hold:
			self.drain()

	def drain(self):
		while self.pending:
			fn, args = self.pending.pop(0)
			fn(*args)

	def test_incoming_pair_identifies_media_once_without_a_second_announcement(self):
		self.items[:] = [self.fixture.receive, self.fixture.reject, text("Video Call")]
		self.poll()
		self.poll()
		self.assertEqual(self.app._call, self.fixture.target)
		self.assertEqual(self.spoken, ["Incoming KakaoTalk video call."])

	def test_one_walk_per_poll_speaks_transitions_not_names_timers_or_toggle_states(self):
		self.items.extend([text("Video Calling..."), text("Private name"), text("1:45")])
		self.poll()
		self.assertEqual(self.spoken, ["Outgoing KakaoTalk video call."])
		self.items[-1] = text("1:46")
		self.mic.CurrentHelpText = "Microphone OFF"
		self.poll()
		self.items[2] = text("", "Ongoing call")
		self.end.CurrentName = "End video call"
		self.poll()
		self.poll()
		self.assertEqual(self.spoken, ["Outgoing KakaoTalk video call.", "KakaoTalk: ongoing video call."])
		self.assertEqual(self.reader._client.ElementFromHandle.call_count, 4)
		self.assertIsNone(self.app._call)

	def test_two_controls_identify_controls_not_a_connected_call(self):
		self.poll()
		self.poll()
		self.assertEqual(self.spoken, ["KakaoTalk call controls."])
		self.assertIsNone(self.app._call)

	def test_ring_and_pair_disappearing_before_delivery_are_stale(self):
		self.items[:] = [self.fixture.receive, self.fixture.reject]
		self.poll(hold=True)
		self.items.clear()
		self.poll(hold=True)
		self.drain()
		self.assertEqual(self.spoken, [])
		self.assertIsNone(self.app._call)
		self.items[:] = [self.fixture.receive, self.fixture.reject]
		self.poll()
		self.assertEqual(self.spoken, ["Incoming KakaoTalk call."])

	def test_only_the_last_queued_transition_speaks_even_at_the_same_tick(self):
		self.items[:] = [self.end, text("Calling...")]
		self.poll(hold=True)
		self.items[1] = text("Connecting to Voice Call.")
		self.poll(hold=True)
		self.poll()
		self.assertEqual(self.spoken, ["KakaoTalk: connecting voice call."])
		self.items.clear()
		self.poll()
		self.items[:] = [self.end, text("Calling...")]
		self.poll()
		self.assertEqual(self.spoken[-1], "Outgoing KakaoTalk voice call.")

	def test_matching_locale_required_and_plain_media_title_is_not_calling(self):
		self.items[:] = [button(20, helpText="보이스톡 종료"), text("참여 중인 통화")]
		self.poll()
		self.items[:] = [button(21, "通話を終了"), text("ビデオ通話")]
		self.poll()
		self.assertEqual(self.spoken, ["KakaoTalk: ongoing voice call.", "KakaoTalk video call controls."])

	def test_labels_alone_mixed_scopes_and_contradictions_are_not_a_call_screen(self):
		otherDevice = text("You’re already on this call from another device.")
		for controlsOnly in (
			[text("Ongoing call")],
			[self.end],
			[self.mic, button(3, "Camera ON")],
			[self.end, text("Ongoing call for Person")],
			[self.end, text("Private name", "Ongoing call")],
			[self.end, text("Ongoing call", "Calling...")],
			[self.end, button(3, "Ongoing call")],
			[text("End call"), text("Ongoing call")],
			[self.end, text("참여 중인 통화")],
			[self.end, text("Ongoing call"), otherDevice],
			[self.end, text("Ongoing call"), text("Calling...")],
			[self.end, self.mic, self.fixture.receive],
			[self.end, self.mic, button(3, "End voice call")],
			[self.end, self.mic, button(4, "Microphone OFF")],
			[self.end, button(10, "Camera ON")],
			[button(4, "End voice call"), text("Video Calling...")],
		):
			self.items[:] = controlsOnly
			self.assertIsNone(self.reader._read_window(10).callScreen)
			self.assertIsNone(self.reader._read_window(10).call)

	def test_no_foreign_hidden_disabled_oversized_or_background_screen(self):
		for key, value in (
			("CurrentIsOffscreen", True),
			("CurrentIsEnabled", False),
			("CurrentProcessId", 8),
		):
			with patch.object(self.end, key, value):
				self.assertIsNone(self.reader._read_window(10).callScreen)
		self.assertIsNone(self.reader._read_window(10, history=False).callScreen)
		self.reader._history_handle = lambda h: 0
		for owner in ("ChatDlg - fixture", "KakaoTalk Dialog"):
			with patch.object(self.fixture.root, "CurrentAutomationId", owner):
				self.assertIsNone(self.reader._read_window(10).callScreen)
		self.items.extend(button(i, "Other") for i in range(100))
		self.assertIsNone(self.reader._read_window(10).callScreen)

	def test_text_under_a_button_or_excluded_branch_is_not_a_status(self):
		for kind in (50000, 50007, 50008, 50009, 50011, 50022, 50030, 50032):
			branch = button(3, "Other")
			branch.CurrentControlType = kind
			status = text("Ongoing call")
			self.items[:] = [self.end, branch]
			children = {id(self.fixture.root): self.end, id(branch): status}
			self.reader._walker.GetFirstChildElement = lambda o: children.get(id(o))
			self.reader._walker.GetNextSiblingElement = lambda o: branch if o is self.end else None
			self.poll()
		self.assertEqual(self.spoken, [])

	def test_held_ring_for_a_reused_pair_or_answered_target_is_cancelled(self):
		self.items[:] = [self.fixture.receive, self.fixture.reject]
		self.poll(hold=True)
		self.items.clear()
		self.poll(hold=True)
		self.items[:] = [self.fixture.receive, self.fixture.reject, text("Voice Call")]
		self.poll()
		self.assertEqual(self.spoken, ["Incoming KakaoTalk voice call."])
		self.items.clear()
		self.poll()
		self.items[:] = [self.fixture.receive, self.fixture.reject]
		self.poll(hold=True)
		self.reader._answered = self.fixture.target
		self.drain()
		self.assertEqual(self.spoken, ["Incoming KakaoTalk voice call."])
		self.assertIsNone(self.app._call)

	def test_preference_expiry_ownership_and_lock_are_checked_at_delivery(self):
		for cause in ("muted", "pending", "expired", "switch", "hidden", "foreign", "lock", "sleep", "lost"):
			self.app._resetChat()
			self.foreground = 10
			self.poll(hold=True)
			if cause == "lost":
				self.app.event_appModule_loseFocus()
			if cause == "expired":
				self.clock += 3
			if cause == "switch":
				self.foreground = 14
			with (
				self.subTest(cause=cause),
				patch.dict(
					MODULES["config"].conf["presentation"], reportDynamicContentChanges=cause != "muted"
				),
				patch.object(MODULES["eventHandler"], "isPendingEvents", return_value=cause == "pending"),
				patch.object(MODULES["winUser"], "isWindowVisible", return_value=cause != "hidden"),
				patch.object(
					MODULES["winUser"],
					"getWindowThreadProcessID",
					return_value=(99 if cause == "foreign" else 42, 7),
				),
				patch.object(kakao, "isLockScreenModeActive", return_value=cause == "lock"),
				patch.object(self.app, "sleepMode", cause == "sleep"),
			):
				self.drain()
				self.assertEqual(self.spoken, [])

	def test_retired_or_conflicting_call_cannot_ring_arm_or_pass_answer_revalidation(self):
		for status in (self.end, text("Calling..."), text("Ongoing call"), text("Ended call")):
			with self.subTest(kind=status.CurrentName):
				self.items[:] = [self.fixture.receive, self.fixture.reject, status]
				self.poll()
				self.assertIsNone(self.app._call)
				self.assertIsNone(self.app._callScreen)
				self.assertEqual(self.spoken, [])
				self.assertIsNone(self.reader._read_window(10, history=False).call)
				self.assertFalse(self.fixture.answer())

	def test_no_ongoing_cue_for_an_ended_call_with_lingering_controls(self):
		self.items.append(text("Ended call"))
		self.poll()
		self.assertEqual(self.spoken, [])
		self.assertIsNone(self.app._callScreen)

	def test_call_screen_waits_for_the_focus_change_before_announcing_once(self):
		self.items.append(text("Ongoing call"))
		with patch.object(MODULES["eventHandler"], "isPendingEvents", return_value=True):
			self.poll()
			self.assertEqual(self.spoken, [])
		self.poll()
		self.poll()
		self.assertEqual(self.spoken, ["KakaoTalk: ongoing call."])

	def test_conflicting_action_cannot_hide_a_duplicate_receive_button(self):
		ambiguous = button(3, "Receive Call", "End call")
		self.items[:] = [self.fixture.receive, self.fixture.reject, ambiguous]
		self.assertIsNone(self.reader._read_window(10).call)
		self.assertIsNone(self.reader._call_buttons(self.fixture.root, 10)[0])
		self.items.remove(self.fixture.receive)
		self.assertIsNone(self.reader._read_window(10).call)
		self.assertIsNone(self.reader._call_buttons(self.fixture.root, 10)[0])

	def test_foreground_status_does_not_interrupt_native_list_or_another_window(self):
		for focus in (11, 14):
			self.app._resetChat()
			with patch.object(
				MODULES["winUser"], "getGUIThreadInfo", return_value=SimpleNamespace(hwndFocus=focus)
			):
				self.poll()
			self.assertEqual(self.spoken, [])

	def test_background_pair_still_rings_once_without_naming_a_call_type_or_arming(self):
		self.foreground = 0
		self.items[:] = [self.fixture.receive, self.fixture.reject, text("Video Call")]
		self.poll(hold=True)
		self.reader._nextScan.clear()
		self.poll()
		self.assertEqual(self.spoken, ["Incoming KakaoTalk call."])
		self.assertIsNone(self.app._call)
		self.assertIsNone(self.app._callScreen)

	def overlay(self, obj):
		info = BaseUIA()
		info.appModule = self.app
		info.windowHandle = 10
		info.windowClassName = "EVA_Window_Dblclk"
		info.processID = 42
		info.UIAElement = SimpleNamespace(
			cachedControlType=50000,
			cachedName="",
			getCachedPropertyValue=lambda prop: obj.identity if prop == 30000 else None,
		)
		classes = []
		self.app.chooseNVDAObjectOverlayClasses(info, classes)
		result = classes[0]()
		vars(result).update(vars(info))
		return result

	def test_only_matching_cached_unnamed_actions_get_names_never_toggle_states(self):
		self.poll()
		buttonOverlay = self.overlay(self.mic)
		self.assertEqual(buttonOverlay._get_name(), "Microphone")
		self.assertEqual(self.overlay(self.end)._get_name(), "")  # The worker saw a native name.
		with patch.object(BaseUIA, "_get_name", return_value="Native name"):
			self.assertEqual(buttonOverlay._get_name(), "Native name")
		with patch.object(buttonOverlay.UIAElement, "getCachedPropertyValue", return_value=(999,)):
			self.assertEqual(buttonOverlay._get_name(), "")
		with patch.object(buttonOverlay.UIAElement, "cachedName", "New name"):
			self.assertEqual(buttonOverlay._get_name(), "")
		with patch.object(buttonOverlay, "processID", 99):
			self.assertEqual(buttonOverlay._get_name(), "")
		self.clock += 3
		self.assertEqual(buttonOverlay._get_name(), "")
		self.poll()
		self.assertEqual(buttonOverlay._get_name(), "Microphone")
		self.items.clear()
		self.poll(hold=True)
		self.assertEqual(buttonOverlay._get_name(), "")

	def test_button_created_before_first_poll_can_acquire_and_lose_its_label(self):
		early = self.overlay(self.mic)
		self.assertEqual(early._get_name(), "")
		self.poll()
		self.assertEqual(early._get_name(), "Microphone")
		self.items.clear()
		self.poll()
		self.assertEqual(early._get_name(), "")

	def test_localized_help_text_can_name_both_incoming_buttons_only_with_a_valid_pair(self):
		receive = button(1, helpText="通話を承諾")
		reject = button(2, helpText="通話拒否")
		self.items[:] = [receive, reject, text("音声通話")]
		self.poll()
		self.assertEqual(self.spoken, ["Incoming KakaoTalk voice call."])
		self.assertEqual(self.overlay(receive)._get_name(), "Receive call")
		self.assertEqual(self.overlay(reject)._get_name(), "Reject call")
		reject.pattern = None
		self.poll()
		self.assertIsNone(self.app._call)
		self.assertEqual(self.overlay(receive)._get_name(), "")
