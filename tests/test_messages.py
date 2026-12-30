"""Policy checks using the provider's observed row shape and invented text."""

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "addon"))
from appModules._kakao.state import Message, MessageTracker, is_message


def message(identity, text="hello"):
	return Message((42, 100, 4, identity), f"[Sender] , {text} [2:44 PM]")


class MessageTests(unittest.TestCase):
	def setUp(self):
		self.tracker = MessageTracker()

	def test_opening_chat_does_not_read_history(self):
		self.assertEqual(self.tracker.update(10, (message(1), message(2))), ())

	def test_appended_message_is_announced(self):
		self.tracker.update(10, (message(1),))
		self.assertEqual(self.tracker.update(10, (message(1), message(2))), (message(2).text,))

	def test_read_receipt_change_does_not_repeat_message(self):
		self.tracker.update(10, (message(1),))
		self.assertEqual(self.tracker.update(10, (message(1, "hello, Unread 1"),)), ())

	def test_identical_messages_with_distinct_ids_in_separate_polls_are_not_lost(self):
		self.tracker.update(10, (message(1),))
		self.assertEqual(self.tracker.update(10, (message(1), message(2))), (message(2).text,))
		self.assertEqual(self.tracker.update(10, (message(1), message(2), message(3))), (message(3).text,))

	def test_seen_rows_must_not_disguise_a_batch_as_a_single_arrival(self):
		a, b, c, d = (message(i) for i in range(1, 5))
		self.tracker.update(10, (a, b))
		self.assertEqual(self.tracker.update(10, (a,)), ())
		self.assertEqual(self.tracker.update(10, (a, b, c)), ())
		self.assertEqual(self.tracker.update(10, (a, b, c, d)), (d.text,))

	def test_scrolling_back_then_restoring_a_row_with_a_fresh_id_is_silent(self):
		a, b = message(1, "older"), message(2, "history")
		restored = message(3, "history")
		self.tracker.update(10, (a, b))
		self.assertEqual(self.tracker.update(10, (a,)), ())
		self.assertEqual(self.tracker.update(10, (a, restored)), ())
		self.assertEqual(self.tracker.update(10, (a, restored, message(4))), (message(4).text,))

	def test_single_new_id_after_a_reordered_or_rebuilt_page_is_not_an_append(self):
		a, b, c, d, e = (message(i) for i in range(1, 6))
		for replacement in ((b, a, c, d), (e, b, c, d), (c, a, d), (a, c, d)):
			with self.subTest(page=replacement):
				self.tracker.reset()
				self.tracker.update(10, (a, b, c))
				self.assertEqual(self.tracker.update(10, replacement), ())

	def test_a_full_sliding_history_can_still_announce_one_new_tail(self):
		rows = tuple(message(i) for i in range(33))
		self.tracker.update(10, rows[:-1])
		self.assertEqual(self.tracker.update(10, rows[1:]), (rows[-1].text,))

	def test_multiple_new_rows_consumed_even_after_stable_empty_history(self):
		self.tracker.update(10, ())
		self.tracker.update(10, ())
		self.assertEqual(self.tracker.update(10, (message(1), message(2))), ())
		self.assertEqual(self.tracker.update(10, (message(1), message(2))), ())
		self.assertEqual(self.tracker.update(10, (message(1), message(2), message(3))), (message(3).text,))

	def test_switching_chats_does_not_read_backlog(self):
		self.tracker.update(10, (message(1),))
		self.assertEqual(self.tracker.update(20, (message(2),)), ())

	def test_history_page_replacement_rebaselines(self):
		self.tracker.update(10, (message(100),))
		self.assertEqual(self.tracker.update(10, (message(1), message(2))), ())

	def test_scrolling_back_to_the_tail_does_not_repeat_visible_messages(self):
		self.tracker.update(10, (message(1), message(2), message(3)))
		self.assertEqual(self.tracker.update(10, (message(1), message(2))), ())
		self.assertEqual(self.tracker.update(10, (message(2), message(3))), ())
		self.assertEqual(self.tracker.update(10, (message(2), message(3), message(4))), (message(4).text,))

	def test_a_reordered_page_does_not_reannounce_old_rows(self):
		self.tracker.update(10, (message(1), message(2)))
		self.assertEqual(self.tracker.update(10, (message(2), message(1))), ())

	def test_missing_or_duplicate_identity_is_not_an_arrival(self):
		for bad in (Message((), message(2).text), message(2)):
			with self.subTest(bad=bad):
				self.tracker.reset()
				self.tracker.update(10, (message(1),))
				self.assertEqual(self.tracker.update(10, (message(1), bad, message(2))), ())
				self.assertEqual(self.tracker.update(10, (message(1), message(2))), ())

	def test_resuming_after_leaving_app_does_not_read_backlog(self):
		self.tracker.update(10, (message(1),))
		self.tracker.reset()
		self.assertEqual(self.tracker.update(10, (message(1), message(2))), ())

	def test_empty_history_rebaselines(self):
		self.tracker.update(10, (message(1),))
		self.tracker.update(10, ())
		self.assertEqual(self.tracker.update(10, (message(1), message(2))), ())

	def test_first_message_after_observing_empty_chat_is_announced(self):
		self.tracker.update(10, ())
		self.tracker.update(10, ())
		self.assertEqual(self.tracker.update(10, (message(1),)), (message(1).text,))

	def test_dates_and_uncharacterised_typing_rows_are_not_messages(self):
		for text in ("Saturday, October 24, 2026", "Sender ", "", "Sender is typing", "[Sender]"):
			with self.subTest(text=text):
				self.assertFalse(is_message(text))

	def test_multiline_and_localized_messages_keep_their_text(self):
		self.assertTrue(is_message("[친구] , 안녕\n반가워 [오후 2:44]"))
		self.assertTrue(is_message("[Sender] , Emoticon [2:44 PM]"))

	def test_brackets_in_body_and_empty_status_placeholder(self):
		self.assertTrue(is_message("[Sender] , wait [for me] [1:30 PM]"))
		self.assertFalse(is_message("[Sender] ,   [1:30 PM]"))
		self.assertFalse(is_message("[Sender] , [1:30 PM]"))


if __name__ == "__main__":
	unittest.main()
