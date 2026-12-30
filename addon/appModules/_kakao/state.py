"""Policies for bounded UIA snapshots. No NVDA or Windows dependencies."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Literal


@dataclass(frozen=True)
class Message:
	identity: tuple[int, ...]
	text: str


@dataclass(frozen=True)
class CallTarget:
	"""The two distinct UIA buttons seen together in one incoming-call window."""

	window: int
	receive: tuple[int, ...]
	reject: tuple[int, ...]


@dataclass(frozen=True)
class Section:
	"""One focused control, never a guess based on a sibling's selection."""

	host: int
	kind: Literal["packs", "pack", "emoticons", "folders", "folderScroll", "chats"]
	pack: str = ""
	# A successful UIA child lookup on the focused list found no child. This is
	# about accessibility exposure at the sampled stop, not the picker contents.
	itemsNotExposed: bool = False


@dataclass(frozen=True)
class CallScreen:
	"""Read-only evidence, never authority to answer. No provider text or objects."""

	phase: str
	media: str
	unnamed: tuple[tuple[tuple[int, ...], str], ...] = ()


@dataclass(frozen=True)
class Snapshot:
	window: int = 0
	history: int = 0
	messages: tuple[Message, ...] = ()
	call: CallTarget | None = None
	ring: CallTarget | None = None
	actionResult: str = ""
	error: bool = False
	historyTimedOut: bool = False
	# A possible typing indicator is separate from the message identities.
	typingRow: tuple[int, ...] = ()
	otherTail: bool = False
	section: Section | None = None
	callScreen: CallScreen | None = None


@dataclass
class TypingTracker:
	"""Recognize a new, persistent blank item below an otherwise unchanged history."""

	_idle: tuple[int, int, tuple[tuple[int, ...], ...]] | None = None
	pending: tuple[int, ...] = ()

	def reset(self) -> None:
		self._idle = None
		self.pending = ()

	def update(self, snapshot: Snapshot) -> bool:
		if not snapshot.history or snapshot.historyTimedOut or snapshot.otherTail:
			self.reset()
			return False
		ids = tuple(message.identity for message in snapshot.messages)
		if not all(ids) or len(set(ids)) != len(ids) or snapshot.typingRow in ids:
			self.reset()
			return False
		page = (snapshot.window, snapshot.history, ids)
		if not snapshot.typingRow:
			self._idle = page
			self.pending = ()
			return False
		if page != self._idle:
			# Never infer a start on entry, after scrolling, or alongside a new message.
			self.reset()
			return False
		if not self.pending:
			self.pending = snapshot.typingRow
			return False
		# Ignore one-poll placeholders. After confirmation (or an ID change),
		# wait for a normal list end before allowing another announcement.
		confirmed = self.pending == snapshot.typingRow
		self.reset()
		return confirmed


# Observed provider format: [sender] , body [time]. Date separators and
# non-message rows (including uncharacterised typing rows) must not be arrivals.
_SENDER = re.compile(r"^\[[^\]\r\n]+\]\s*,")
_TIME = re.compile(r"[^\]\r\n]+\]\s*")


def message_body(text: str) -> tuple[int, int] | None:
	# Split at the final bracket so body text can contain brackets and line breaks.
	prefix, separator, timestamp = text.rpartition("[")
	if not separator or not _TIME.fullmatch(timestamp):
		return None
	sender = _SENDER.match(prefix)
	if not sender:
		return None
	body = prefix[sender.end() :]
	start = len(prefix) - len(body.lstrip())
	end = len(prefix.rstrip())
	return (start, end) if start < end else None


def is_message(text: str) -> bool:
	return message_body(text) is not None


@dataclass
class MessageTracker:
	"""Announce only a single new tail on a continuous history page."""

	window: int = 0
	last: tuple[int, ...] | None = None
	_page: tuple[tuple[int, ...], ...] = ()
	_recent: tuple[tuple[int, ...], ...] = ()
	_knownEmpty: bool = False

	def reset(self) -> None:
		self.window = 0
		self.last = None
		self._page = ()
		self._recent = ()
		self._knownEmpty = False

	def update(
		self, window: int, messages: tuple[Message, ...], *, timedOut: bool = False, statusOnly: bool = False
	) -> tuple[str, ...]:
		if window != self.window:
			self.reset()
		if not window or timedOut:
			# An incomplete read can neither confirm an append nor supply its anchor.
			# Keep the last complete page until a later scan can compare against it.
			return ()
		if not messages:
			# A loading chat can briefly look empty. Require a second observation.
			# A typing row on entry cannot establish an empty chat by itself.
			if statusOnly and not self.window:
				return ()
			self._knownEmpty = self.window == window and not self._recent
			self.window = window
			self.last = None
			self._page = ()
			return ()
		identities = tuple(message.identity for message in messages)
		if not all(identities) or len(set(identities)) != len(identities):
			# An ambiguous or partially constructed page cannot be used as an anchor.
			self.reset()
			return ()
		previous = self._page
		anchor = self.last
		seen = self._recent
		knownEmpty = self._knownEmpty
		# Consume even a suppressed batch so the next single message can be heard.
		self.window = window
		self._page = identities
		if not previous or identities[-1] != previous[-1]:
			# An older row at the bottom means the list moved backwards. Do not
			# treat a restored row with a different provider ID as a new message.
			self.last = None if identities[-1] in previous else identities[-1]
		self._recent = tuple(dict.fromkeys(identities + seen))[:64]
		self._knownEmpty = False
		if not previous:
			return (messages[-1].text,) if knownEmpty and len(messages) == 1 else ()
		if anchor is None or identities[-1] in seen or len(identities) < len(previous):
			return ()
		# Check the order before filtering seen IDs. The old tail must be directly
		# before the new row, even when a bounded page drops its oldest entry.
		prefix = identities[:-1]
		overlap = min(len(previous), len(prefix))
		if not overlap or prefix[-overlap:] != previous[-overlap:]:
			return ()
		if any(identity not in seen for identity in prefix[:-overlap]):
			return ()
		return (messages[-1].text,)
