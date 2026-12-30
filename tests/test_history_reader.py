"""Exercise the monitor's history acquisition without Windows or a UIA provider."""

from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "addon"))
from appModules._kakao import monitor
from appModules._kakao.state import Message, MessageTracker, Snapshot
from test_focus import MODULES, kakao


class HistoryReaderTests(unittest.TestCase):
	def setUp(self):
		self.reader = monitor.Monitor.__new__(monitor.Monitor)
		self.reader.pid = 42
		self.reader._stop = threading.Event()
		self.reader._pid = lambda hwnd: 42
		self.reader._class = lambda hwnd: "EVA_Window_Dblclk"
		self.reader._labels = frozenset()
		self.reader._user = SimpleNamespace(GetForegroundWindow=lambda: 10, IsWindowVisible=lambda h: True)
		self.root = SimpleNamespace(CurrentProcessId=42, CurrentAutomationId="ChatDlg - example")
		self.first = SimpleNamespace(
			CurrentProcessId=42, CurrentName="[Sender] , hello [1:00 PM]", GetRuntimeId=lambda: (42, 11, 4, 1)
		)
		self.tail = self.first
		self.unsupported = object()
		self.reader._client = SimpleNamespace(
			ElementFromHandle=lambda hwnd: self.root, CheckNotSupported=lambda v: v is self.unsupported
		)
		self.reader._walker = SimpleNamespace(
			GetLastChildElement=lambda root: self.tail, GetPreviousSiblingElement=lambda row: None
		)
		self.reader._history_handle = lambda hwnd: 11

	def test_chat_scan_does_not_depend_on_a_button_tree(self):
		snapshot = self.reader._read_window(10)
		self.assertEqual(snapshot.history, 11)
		self.assertEqual(snapshot.messages, (Message(self.first.GetRuntimeId(), self.first.CurrentName),))

	def test_older_rows_only_supply_ids_to_the_speech_queue(self):
		self.tail = self.next_row(2)
		self.reader._walker.GetPreviousSiblingElement = lambda row: self.first if row is self.tail else None
		with patch.object(self.reader, "_message_text", wraps=self.reader._message_text) as describe:
			snapshot = self.reader._read_window(10)
		describe.assert_called_once_with(self.tail, self.tail.CurrentName, self.tail.GetRuntimeId())
		self.assertEqual(
			snapshot.messages,
			(
				Message(self.first.GetRuntimeId(), ""),
				Message(self.tail.GetRuntimeId(), self.tail.CurrentName),
			),
		)

	def test_background_chat_skips_history_and_controls(self):
		self.assertEqual(self.reader._read_window(10, history=False), Snapshot(window=10))

	def test_foreground_switch_while_reading_history_discards_sample(self):
		def name_changed(row):
			self.reader._user.GetForegroundWindow = lambda: 21
			return None

		self.reader._walker.GetPreviousSiblingElement = name_changed
		self.assertEqual(self.reader._read_window(10), Snapshot())

	def test_wrong_owner_never_gets_read_as_this_chat(self):
		self.root.CurrentProcessId = 99
		self.assertEqual(self.reader._read_window(10), Snapshot())

	def test_context_menu_is_not_opened_as_a_chat_or_call_provider(self):
		self.reader._class = lambda hwnd: "EVA_Menu"
		with patch.object(self.reader._client, "ElementFromHandle") as lookup:
			self.assertEqual(self.reader._read_window(10), Snapshot())
			self.assertEqual(self.reader._read_window(10, history=False), Snapshot())
			lookup.assert_not_called()

	def test_partial_history_is_not_an_observed_empty_chat(self):
		self.tail = SimpleNamespace(CurrentProcessId=42, CurrentName="date separator")
		self.reader._walker.GetPreviousSiblingElement = lambda row: self.first
		with patch.object(monitor.time, "monotonic", side_effect=[0, 0.4]):
			self.assertEqual(
				self.reader._read_window(10), Snapshot(window=10, history=11, historyTimedOut=True)
			)

	def test_no_rows_can_establish_an_empty_chat(self):
		self.tail = None
		self.assertEqual(self.reader._read_window(10), Snapshot(window=10, history=11))

	def test_only_non_message_rows_do_not_certify_an_empty_chat(self):
		self.tail = SimpleNamespace(CurrentProcessId=42, CurrentName="loading history")
		self.assertEqual(self.reader._read_window(10), Snapshot(window=10))

	def test_unidentified_and_foreign_rows_are_not_an_empty_chat(self):
		self.first.GetRuntimeId = lambda: None
		self.assertEqual(self.reader._read_window(10), Snapshot(window=10))
		self.first.CurrentProcessId = 43
		self.first.GetRuntimeId = lambda: (42, 11, 4, 1)
		self.assertEqual(self.reader._read_window(10), Snapshot(window=10))

	def test_hidden_or_ambiguous_history_is_not_chosen(self):
		del self.reader._history_handle
		self.reader._enumProc = lambda fn: fn
		self.reader._class = lambda hwnd: "EVA_VH_ListControl_Dblclk"
		self.reader._user.GetDlgCtrlID = lambda hwnd: 100
		self.reader._user.EnumChildWindows = lambda h, callback, arg: [callback(i, arg) for i in (11, 12)]
		self.assertEqual(self.reader._history_handle(10), 0)
		self.reader._user.IsWindowVisible = lambda hwnd: hwnd == 11
		self.assertEqual(self.reader._history_handle(10), 11)
		self.reader._pid = lambda hwnd: 99
		self.assertEqual(self.reader._history_handle(10), 0)

	def run_polls(self, polls):
		"""Send the reader's actual snapshots through the NVDA queue boundary."""
		app = kakao.AppModule.__new__(kakao.AppModule)
		app._terminated = False
		app._call = None
		app.processID = 42
		app._messageTracker = MessageTracker()
		app._typingTracker = kakao.TypingTracker()
		self.reader._answered = None
		self.reader._publish = app._enqueueSnapshot
		queued = []
		spoken = []
		output = []
		focus = SimpleNamespace(processID=42, windowHandle=12, role=4)
		queue = MODULES["queueHandler"]
		with (
			# Queue ordering must work even when adjacent pushes have the same timestamp.
			patch.object(kakao, "time", SimpleNamespace(monotonic=lambda: 10.0)),
			patch.object(queue, "eventQueue", object(), create=True),
			patch.object(queue, "queueFunction", lambda q, f, *a: queued.append((f, a)), create=True),
			patch.object(MODULES["api"], "getFocusObject", return_value=focus, create=True),
			patch.object(MODULES["winUser"], "getForegroundWindow", return_value=10),
			patch.object(MODULES["winUser"], "getGUIThreadInfo", return_value=SimpleNamespace(hwndFocus=12)),
			patch.object(MODULES["eventHandler"], "isPendingEvents", return_value=False, create=True),
			patch.object(MODULES["ui"], "message", spoken.append, create=True),
			patch.dict(MODULES["config"].conf["presentation"], reportDynamicContentChanges=True),
		):
			for rows, timedOut, enabled in polls:
				app._announceMessages = enabled
				self.tail = rows[-1] if rows else None
				previous = {id(row): older for older, row in zip(rows, rows[1:])}
				self.reader._walker.GetPreviousSiblingElement = lambda row: previous.get(id(row))
				clock = [0, 0.4] if timedOut else [0] * (len(rows) + 1)
				with patch.object(monitor, "time", SimpleNamespace(monotonic=iter(clock).__next__)):
					self.reader._poll((OSError, ValueError))
				self.assertEqual(len(queued), 1)
				callback, args = queued.pop()
				callback(*args)
				output.append(tuple(spoken))
				spoken.clear()
		return output

	def test_deadline_before_previous_row_does_not_consume_new_message(self):
		a, b = self.first, self.next_row(2)
		polls = [([a], False, True), ([a, b], True, True), ([a, b], False, True), ([a, b], False, True)]
		self.assertEqual(self.run_polls(polls), [(), (), (b.CurrentName,), ()])

	def test_timeout_at_separator_preserves_previous_row_but_never_means_empty(self):
		a, b = self.first, self.next_row(2)
		separator = SimpleNamespace(CurrentProcessId=42, CurrentName="date separator")
		polls = [([a, separator], True, True), ([a], False, True), ([a, b, separator], True, True)]
		polls.append(([a, b], False, True))
		self.assertEqual(self.run_polls(polls), [(), (), (), (b.CurrentName,)])

	def test_truncated_read_while_muted_cannot_replay_after_unmuting(self):
		a, b, c = self.first, self.next_row(2), self.next_row(3)
		polls = [([a], False, True), ([a, b], True, False), ([a, b, c], False, True)]
		self.assertEqual(self.run_polls(polls), [(), (), (c.CurrentName,)])

	def test_disjoint_replacement_does_not_read_old_rows_after_timeout(self):
		a, b, c, d = (self.next_row(i) for i in range(1, 5))
		polls = [([a], False, True), ([b], True, True), ([b, c], False, True), ([b, c, d], False, True)]
		self.assertEqual(self.run_polls(polls), [(), (), (), (d.CurrentName,)])

	def test_truncated_batch_cannot_be_announced_as_one_row_at_a_time(self):
		a, b, c, d = (self.next_row(i) for i in range(1, 5))
		polls = [([a], False, True), ([a, b], True, True), ([a, b, c], True, True)]
		polls.extend([([a, b, c], False, True), ([a, b, c, d], False, True)])
		self.assertEqual(self.run_polls(polls), [(), (), (), (), (d.CurrentName,)])

	def test_missing_identity_does_not_stop_later_polls(self):
		a, b, c = self.first, self.next_row(2), self.next_row(3)
		bad = self.next_row(2)
		bad.GetRuntimeId = lambda: None
		polls = [([a], False, True), ([a, bad], False, True), ([a, b], False, True), ([a, b, c], False, True)]
		self.assertEqual(self.run_polls(polls), [(), (), (), (c.CurrentName,)])

	def test_multiple_deadlines_before_a_burst_silently_consume_the_whole_batch(self):
		a, b, c, d, e = (self.next_row(i) for i in range(1, 6))
		rows = [a, b, c, d, e]
		polls = [([a], False, True), (rows, True, True), (rows, True, True), (rows, False, True)]
		fresh = self.next_row(6)
		polls.extend([(rows, False, True), (rows + [fresh], False, True)])
		self.assertEqual(self.run_polls(polls), [(), (), (), (), (), (fresh.CurrentName,)])

	def test_empty_or_populated_history_loading_ten_rows_stays_silent(self):
		for base in ([], [self.first]):
			with self.subTest(initial=len(base)):
				rows = base + [self.next_row(i) for i in range(2, 12)]
				fresh = self.next_row(12)
				self.assertEqual(
					self.hear(base, rows, rows, rows + [fresh]), [(), (), (), (fresh.CurrentName,)]
				)

	def test_two_arrivals_are_a_silent_batch_not_a_delayed_single(self):
		a, b, c, d = (self.next_row(i) for i in range(1, 5))
		self.assertEqual(self.hear([a], [a, b, c], [a, b, c], [a, b, c, d]), [(), (), (), (d.CurrentName,)])

	def test_incomplete_page_at_entry_cannot_prime_an_old_row(self):
		a, b, c = self.first, self.next_row(2), self.next_row(3)
		polls = [([a], True, True), ([a, b], False, True), ([a, b, c], False, True)]
		self.assertEqual(self.run_polls(polls), [(), (), (c.CurrentName,)])

	def next_row(self, number):
		return SimpleNamespace(
			CurrentProcessId=42,
			CurrentName=f"[Sender] , message {number} [1:00 PM]",
			GetRuntimeId=lambda: (42, 11, 4, number),
		)

	def blank_item(self, number=90, properties=None, **overrides):
		# A synthetic version of the temporary bottom row reported by the user.
		item = SimpleNamespace(
			CurrentProcessId=42,
			CurrentControlType=50007,
			CurrentName="",
			CurrentIsOffscreen=False,
			CurrentHelpText="",
			CurrentItemStatus="",
			GetRuntimeId=lambda: (42, 11, 4, number),
		)

		def get_property(prop, ignore_default):
			labels = {30005: item.CurrentName, 30013: item.CurrentHelpText, 30026: item.CurrentItemStatus}
			value = (properties or {}).get(prop, labels.get(prop, self.unsupported))
			if not ignore_default and value is self.unsupported:
				return 0.0 if prop == 30047 else ""
			return value

		item.GetCurrentPropertyValueEx = get_property
		item.GetCurrentPropertyValue = lambda prop: item.GetCurrentPropertyValueEx(prop, False)
		vars(item).update(overrides)
		return item

	def hear(self, *pages):
		return self.run_polls([(page, False, True) for page in pages])

	def test_new_bottom_item_announces_typing_once_and_rearms_on_removal(self):
		base = [self.first]
		busy = [self.first, self.blank_item()]
		cue = ("Someone is typing",)
		self.assertEqual(
			self.hear(base, busy, busy, busy, base, busy, busy, base),
			[(), (), cue, (), (), (), cue, ()],
		)

	def test_typing_is_not_a_message_even_when_the_provider_reuses_the_row(self):
		a, b = self.first, self.next_row(2)
		busy = [a, self.blank_item(2, CurrentName=" 	")]
		self.assertEqual(
			self.hear([a], busy, busy, [a, b], [a, b]),
			[(), (), ("Someone is typing",), (b.CurrentName,), ()],
		)

	def test_first_message_after_typing_in_an_observed_empty_chat(self):
		busy = [self.blank_item()]
		self.assertEqual(
			self.hear([], busy, busy, [self.first]),
			[(), (), ("Someone is typing",), (self.first.CurrentName,)],
		)

	def test_existing_blank_on_entry_is_neither_a_typing_start_nor_an_empty_history(self):
		for busy in ([self.blank_item()], [self.first, self.blank_item()]):
			with self.subTest(count=len(busy)):
				self.assertEqual(self.hear(busy, busy, busy, [self.first]), [(), (), (), ()])

	def test_a_short_placeholder_or_message_arriving_with_a_blank_takes_no_typing_turn(self):
		a, b = self.first, self.next_row(2)
		busy = [a, self.blank_item()]
		self.assertEqual(self.hear([a], busy, [a, b]), [(), (), (b.CurrentName,)])
		page = [a, b, self.blank_item()]
		self.assertEqual(self.hear([a], page, page, page), [(), (b.CurrentName,), (), ()])

	def test_ambiguous_nonmessage_rows_are_not_typing(self):
		a, b = self.first, self.next_row(2)
		blank = self.blank_item()
		status = self.blank_item(80, CurrentName="Loading history")
		for page in (
			[blank, a],
			[a, blank, status],
			[a, status, blank],
			[a, self.blank_item(81), blank],
			[b, blank],
			[a, self.blank_item(1)],
			[a, self.blank_item(CurrentName="Sender ")],
			[a, self.blank_item(CurrentName="Sender is typing")],
			[a, self.blank_item(CurrentControlType=50000)],
			[a, self.blank_item(CurrentIsOffscreen=True)],
			[a, self.blank_item(CurrentHelpText="Photo")],
			[a, self.blank_item(CurrentItemStatus="Loading")],
			[a, self.blank_item(properties={30045: "File"})],
			[a, self.blank_item(properties={30159: "Photo"})],
			[a, self.blank_item(GetRuntimeId=lambda: None)],
			[a, self.blank_item(CurrentProcessId=99)],
		):
			with self.subTest(page=page):
				self.assertEqual(self.hear([a], page, page, page), [(), (), (), ()])

	def test_an_unnamed_numeric_range_including_zero_is_not_typing(self):
		base = [self.first]
		for value in (0.0, 42.5):
			with self.subTest(value=value):
				busy = [self.first, self.blank_item(properties={30047: value})]
				self.assertEqual(self.hear(base, busy, busy), [(), (), ()])

	def test_unknown_name_or_unreadable_optional_label_is_not_blank(self):
		base = [self.first]
		for prop, value in (
			(30005, self.unsupported),
			(30005, None),
			(30005, "Photo"),
			(30013, None),
			(30026, None),
			(30045, None),
			(30047, None),
			(30159, None),
			(30159, object()),
		):
			with self.subTest(prop=prop, kind=type(value).__name__):
				busy = [self.first, self.blank_item(properties={prop: value})]
				self.assertEqual(self.hear(base, busy, busy), [(), (), ()])

	def test_an_explicitly_blank_name_with_unsupported_optional_labels_can_be_typing(self):
		properties = dict.fromkeys((30013, 30026, 30045, 30047, 30159), self.unsupported)
		busy = [self.first, self.blank_item(properties=properties)]
		self.assertEqual(self.hear([self.first], busy, busy), [(), (), ("Someone is typing",)])

	def test_muted_typing_is_consumed_and_never_replayed(self):
		base = [self.first]
		busy = [self.first, self.blank_item()]
		for first, second in ((False, True), (True, False)):
			polls = [(base, False, True), (busy, False, first), (busy, False, second)]
			polls.extend((p, False, True) for p in (busy, busy, base, busy, busy))
			with self.subTest(first=first):
				self.assertEqual(self.run_polls(polls), [()] * 7 + [("Someone is typing",)])

	def test_partial_history_does_not_confirm_or_repeat_typing(self):
		base = [self.first]
		busy = [self.first, self.blank_item()]
		polls = [(base, False, True), (busy, False, True), (busy, True, True)]
		polls.extend((p, False, True) for p in (busy, busy, base, busy, busy))
		self.assertEqual(self.run_polls(polls), [()] * 7 + [("Someone is typing",)])

	def test_changing_blank_identity_and_replacing_a_status_are_not_starts(self):
		base = [self.first]
		busy = [self.first, self.blank_item()]
		other = [self.first, self.blank_item(91)]
		status = [self.first, self.blank_item(CurrentName="Loading history")]
		self.assertEqual(self.hear(base, busy, other, other), [()] * 4)
		self.assertEqual(self.hear(base, status, busy, busy), [()] * 4)
		self.assertEqual(self.hear(base, busy, busy, other, other), [(), (), ("Someone is typing",), (), ()])

	def test_failed_optional_property_does_not_drop_the_message_before_it(self):
		def unavailable(prop, ignore_default):
			if prop == 30005:
				return ""
			raise OSError("row disappeared")

		a, b = self.first, self.next_row(2)
		busy = [a, b, self.blank_item(GetCurrentPropertyValueEx=unavailable)]
		self.assertEqual(self.hear([a], busy, busy, [a, b]), [(), (b.CurrentName,), (), ()])
