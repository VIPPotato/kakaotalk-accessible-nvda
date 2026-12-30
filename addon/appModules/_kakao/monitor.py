"""Read UIA in an owned MTA, never on NVDA's speech/focus thread.

Only the foreground chat is sampled. A bounded scan of new KakaoTalk windows
also recognises incoming calls by the vendor's receive/reject button labels.
Only an explicit answer request can invoke the matching receive-call button.
"""

from __future__ import annotations

from collections.abc import Callable
import ctypes
from ctypes import wintypes
from pathlib import Path
from queue import Empty, Full, Queue
import threading
import time
from types import ModuleType
from typing import TYPE_CHECKING, cast
import weakref
import xml.etree.ElementTree as ET

from .calls import Evidence, Hint, screen_labels
from .emoticons import EMPTY, Catalog, generic_message, load_catalog
from .state import CallTarget, Message, Section, Snapshot, is_message

if TYPE_CHECKING:
	from typing import Protocol

	# comtypes creates these interfaces at runtime. Only the worker touches them.
	class _Invoke(Protocol):
		def Invoke(self) -> None: ...

	class _Pattern(Protocol):
		def QueryInterface(self, interface: object) -> _Invoke: ...

	class _Element(Protocol):
		CurrentAutomationId: str
		CurrentControlType: int
		CurrentHelpText: str
		CurrentIsEnabled: bool
		CurrentIsOffscreen: bool
		CurrentName: str
		CurrentNativeWindowHandle: int
		CurrentProcessId: int

		def GetCurrentPattern(self, pattern: int) -> _Pattern | None: ...
		def GetCurrentPropertyValueEx(self, propertyId: int, ignoreDefaultValue: bool) -> object: ...
		def GetRuntimeId(self) -> tuple[int, ...] | None: ...

	class _Walker(Protocol):
		def GetParentElement(self, obj: _Element) -> _Element | None: ...
		def GetLastChildElement(self, obj: _Element) -> _Element | None: ...
		def GetFirstChildElement(self, obj: _Element) -> _Element | None: ...
		def GetNextSiblingElement(self, obj: _Element) -> _Element | None: ...
		def GetPreviousSiblingElement(self, obj: _Element) -> _Element | None: ...

	class _Client(Protocol):
		ConnectionTimeout: int
		TransactionTimeout: int
		RawViewWalker: _Walker

		def CheckNotSupported(self, value: object) -> int: ...
		def CompareElements(self, first: _Element, second: _Element) -> int: ...
		def ElementFromHandle(self, hwnd: int) -> _Element | None: ...
		def GetFocusedElement(self) -> _Element | None: ...


_RECEIVE = "IDS_GROUPFACETALK_TOOLTIP_RECEIVECALL"
_REJECT = "IDS_GROUPFACETALK_TOOLTIP_CALLDENY"
_LIST_CLASS = "EVA_VH_ListControl_Dblclk"
_BUTTON = 50000
_TEXT = 50020
_LIST_ITEM = 50007
_LIST = 50008
_SCROLLBAR = 50014
_TAB_CONTROL = 50018
_TAB = 50019
_PANE = 50033
# Exact localized controls in the desktop client's string_merge.xml.
_PICKER_TABS = (
	{"Emoticon Tab", "Mini Emoticon Tab"},
	{"이모티콘탭", "미니 이모티콘탭"},
	{"スタンプタブ", "ミニスタンプタブ"},
)
_MANAGE = {"Manage chatroom folders", "채팅방 폴더 관리", "トークルームフォルダ管理"}
_NAME = 30005
_HELP_TEXT = 30013
_ITEM_STATUS = 30026
_VALUE_VALUE = 30045
_RANGE_VALUE = 30047
_FULL_DESCRIPTION = 30159
_INVOKE = 10000
# Do not descend into edits, history, trees, menus or document content when looking for a call.
_SKIP = frozenset({50004, 50007, 50008, 50009, 50023, 50028, 50030})
# Standalone menu bars/items, tooltips, tree/data items could conceal a duplicate pair.
_UNSAFE = frozenset({50010, 50011, 50022, 50024, 50029})
# Only take status text and control names directly under the window or structural containers.
_CONTAINERS = frozenset({50017, 50021, 50025, 50026, 50033})


def call_labels(path: Path | None, screens: dict[str, Hint] | None = None) -> frozenset[tuple[str, str]]:
	"""Read exact pairs for the same language from the installed client, never from chat data."""
	if not path:
		return frozenset()
	try:
		with path.open("rb") as source:
			data = source.read(4 * 1024 * 1024 + 1)
		# The vendor file is UTF-8. Reject alternative encodings, DTDs and entities
		# before parsing; no external resource or message XML is required.
		if (
			len(data) > 4 * 1024 * 1024
			or b"\0" in data
			or b"<!DOCTYPE" in data.upper()
			or b"<!ENTITY" in data.upper()
		):
			return frozenset()
		root = ET.fromstring(data.decode("utf-8-sig"))
		if screens is not None:
			screens.update(screen_labels(root))
		pairs: set[tuple[str, str]] = set()
		for language in ("en", "ko", "ja"):
			receive = root.findtext(f"String[@ID='{_RECEIVE}']/{language}", "").strip().casefold()
			reject = root.findtext(f"String[@ID='{_REJECT}']/{language}", "").strip().casefold()
			if receive != reject and not {receive, reject}.intersection({"", "tbd"}):
				pairs.add((receive, reject))
		return frozenset(pairs)
	except (OSError, UnicodeError, ET.ParseError):
		return frozenset()


def picker_marker(identifier: str) -> bool:
	return any(token in identifier.casefold() for token in ("emoticon", "이모티콘", "スタンプ"))


def _pack_name(element: _Element) -> str:
	name = (element.CurrentName or "").strip()
	return name if 0 < len(name) <= 100 and name.isprintable() else ""


class Monitor:
	interval = 0.75
	emoticons: Catalog = EMPTY
	_nativeFocus: Callable[[int, int], int] | None = None
	_screenLabels: dict[str, Hint] = {}
	_rowErrors: tuple[type[Exception], ...] = (
		OSError,
		ValueError,
		TypeError,
		AttributeError,
		ctypes.ArgumentError,
	)

	def __init__(
		self,
		pid: int,
		callback: Callable[[Snapshot], None],
		strings: Path | None,
		automation: ModuleType | None = None,
		*,
		language: str = "en",
		nativeFocus: Callable[[int, int], int] | None = None,
	) -> None:
		super().__init__()
		self.pid = pid
		self._callback = (
			weakref.WeakMethod(callback) if getattr(callback, "__self__", None) else weakref.ref(callback)
		)
		self._strings = strings
		self._language = language
		self._nativeFocus = nativeFocus
		self._automation = automation
		self._client: _Client | None = None
		self._walker: _Walker | None = None
		self._labels: frozenset[tuple[str, str]] = frozenset()
		self._seenCalls: dict[int, CallTarget] = {}
		self._nextScan: dict[int, float] = {}
		self._answered: CallTarget | None = None
		self._stop = threading.Event()
		self.lastError = ""
		self._wake = threading.Event()
		self._commands: Queue[tuple[CallTarget, float]] = Queue(maxsize=1)
		self._thread = threading.Thread(target=self._run, name="KakaoTalk-accessibility", daemon=True)
		self._thread.start()

	def stop(self) -> None:
		# Do not join a potentially blocked COM provider on NVDA's main thread.
		self._stop.set()
		self._wake.set()

	def answer(self, target: CallTarget, pressed: float) -> bool:
		if self._stop.is_set() or not self._thread.is_alive():
			return False
		try:
			self._commands.put_nowait((target, pressed))
		except Full:
			return False
		self._wake.set()
		return not self._stop.is_set()

	def _publish(self, snapshot: Snapshot) -> None:
		callback = self._callback()
		if callback is None:
			self.stop()
		elif not self._stop.is_set():
			callback(snapshot)

	def _run(self) -> None:
		import comtypes

		comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
		try:
			self._rowErrors += (comtypes.COMError,)
			if self._automation is None:
				from comInterfaces import UIAutomationClient

				self._uia = UIAutomationClient
			else:
				self._uia = self._automation
			self._client = cast(
				"_Client",
				comtypes.CoCreateInstance(
					self._uia.CUIAutomation8._reg_clsid_,
					interface=self._uia.IUIAutomation6,
					clsctx=comtypes.CLSCTX_INPROC_SERVER,
				),
			)
			self._client.ConnectionTimeout = 500
			self._client.TransactionTimeout = 500
			self._walker = self._client.RawViewWalker
			self._user = ctypes.WinDLL("user32", use_last_error=True)
			self._user.GetForegroundWindow.restype = wintypes.HWND
			self._user.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
			self._user.GetClassNameW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
			self._user.GetDlgCtrlID.argtypes = (wintypes.HWND,)
			self._user.IsWindowVisible.argtypes = (wintypes.HWND,)
			self._enumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
			self._user.EnumWindows.argtypes = (self._enumProc, wintypes.LPARAM)
			self._user.EnumChildWindows.argtypes = (wintypes.HWND, self._enumProc, wintypes.LPARAM)
			self._user.IsWindowEnabled.argtypes = (wintypes.HWND,)
			self._screenLabels = {}
			self._labels = call_labels(self._strings, self._screenLabels)
			# The string table lives at <client>/skin/default/resource/string_merge.xml.
			if self._strings and len(self._strings.parents) > 3:
				self.emoticons = load_catalog(self._strings.parents[3], self._language)
			while not self._stop.is_set():
				self._wake.clear()
				try:
					command = self._commands.get_nowait()
				except Empty:
					command = None
				if command:
					target, pressed = command
					try:
						requested = target != self._answered and self._answer(target, pressed)
					except (comtypes.COMError, OSError, ValueError) as exc:
						self.lastError = type(exc).__name__
						self._publish(Snapshot(window=target.window, error=True, actionResult="unavailable"))
					else:
						if requested:
							self._answered = target
						result = "requested" if requested else "unavailable"
						self._publish(Snapshot(window=target.window, actionResult=result))
				self._poll((comtypes.COMError, OSError, ValueError))
				_ = self._wake.wait(self.interval)
		except Exception as exc:
			self.lastError = type(exc).__name__
			self._publish(Snapshot(error=True))
		finally:
			# COM objects must be released in their creating apartment.
			self._walker = None
			self._client = None
			comtypes.CoUninitialize()

	def accepts_call_sample(self, target: CallTarget, *, ring: bool = False) -> bool:
		# The first observation stays in the map until the pair disappears or changes.
		# Identity distinguishes another appearance reusing the very same runtime IDs.
		return (
			not self._stop.is_set()
			and target != self._answered
			and (not ring or self._seenCalls.get(target.window) is target)
		)

	def _poll(self, providerErrors: tuple[type[Exception], ...]) -> None:
		foreground = self._user.GetForegroundWindow()
		try:
			active = self._read_window(foreground) if foreground else Snapshot()
		except providerErrors as exc:
			self.lastError = type(exc).__name__
			active = Snapshot(error=True)
		if active.call is not None and active.call == self._answered:
			self._publish(Snapshot(window=active.window))
		else:
			self._publish(active)
		if not self._labels or self._stop.is_set():
			return
		visible = set(self._windows())
		self._seenCalls = {h: call for h, call in self._seenCalls.items() if h in visible}
		self._nextScan = {h: due for h, due in self._nextScan.items() if h in visible}
		if self._answered and self._answered.window not in visible:
			self._answered = None
		for hwnd in visible:
			if self._stop.is_set() or self._wake.is_set():
				break
			if hwnd == foreground:
				if active.error:
					_ = self._seenCalls.pop(hwnd, None)
					continue
				call = active.call
			else:
				if self._nextScan.get(hwnd, 0) > time.monotonic():
					continue
				# A failing background provider must not reset the foreground chat.
				try:
					call = self._read_window(hwnd, history=False).call
				except providerErrors as exc:
					self.lastError = type(exc).__name__
					_ = self._seenCalls.pop(hwnd, None)
					continue
			delay = self.interval if call or hwnd not in self._nextScan else 5
			self._nextScan[hwnd] = time.monotonic() + delay
			if call is None:
				_ = self._seenCalls.pop(hwnd, None)
				if self._answered and self._answered.window == hwnd:
					self._answered = None
			elif self._seenCalls.get(hwnd) != call:
				self._seenCalls[hwnd] = call
				self._publish(Snapshot(ring=call))

	def _pid(self, hwnd: int) -> int:
		pid = wintypes.DWORD()
		self._user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
		return pid.value

	def _class(self, hwnd: int) -> str:
		buffer = ctypes.create_unicode_buffer(256)
		self._user.GetClassNameW(hwnd, buffer, len(buffer))
		return buffer.value

	def _windows(self) -> list[int]:
		result: list[int] = []

		@self._enumProc
		def collect(hwnd: int, _: int) -> bool:
			if (
				self._pid(hwnd) == self.pid
				and self._user.IsWindowVisible(hwnd)
				and self._class(hwnd).startswith("EVA_Window")
			):
				result.append(hwnd)
			return True

		self._user.EnumWindows(collect, 0)
		return result

	def _history_handle(self, hwnd: int) -> int:
		result: list[int] = []

		@self._enumProc
		def collect(child: int, _: int) -> bool:
			if (
				self._user.GetDlgCtrlID(child) == 100
				and self._class(child) == _LIST_CLASS
				and self._user.IsWindowVisible(child)
				and self._pid(child) == self.pid
			):
				result.append(child)
			return len(result) < 2

		self._user.EnumChildWindows(hwnd, collect, 0)
		return result[0] if len(result) == 1 else 0

	def _blank_item_id(self, row: _Element) -> tuple[int, ...]:
		"""Only called for an unnamed last child, on the UIA worker."""
		try:
			if self._client is None or row.CurrentControlType != _LIST_ITEM or row.CurrentIsOffscreen:
				return ()
			# Ignore UIA defaults: an unsupported name is not an explicitly blank one.
			name = row.GetCurrentPropertyValueEx(_NAME, True)
			if not isinstance(name, str) or name.strip():
				return ()
			# NVDA can fall back to RangeValue. Even zero is a value, not an absent pattern.
			for prop in (_VALUE_VALUE, _RANGE_VALUE, _FULL_DESCRIPTION, _HELP_TEXT, _ITEM_STATUS):
				value = row.GetCurrentPropertyValueEx(prop, True)
				if isinstance(value, str):
					if prop == _RANGE_VALUE or value.strip():
						return ()
				elif value is None or not self._client.CheckNotSupported(value):
					return ()
			return tuple(row.GetRuntimeId() or ())
		except self._rowErrors:
			# A disappearing status item must not discard the messages preceding it.
			return ()

	def _message_text(self, row: _Element, text: str, identity: tuple[int, ...]) -> str:
		if not self.emoticons.aliases:
			return text
		if not generic_message(text):
			return self.emoticons.message(text)
		try:
			# Only known aliases on this exact row count. Never read arbitrary help
			# text aloud or carry provider objects into the NVDA queue.
			hints = (getattr(row, "CurrentAutomationId", ""), getattr(row, "CurrentHelpText", ""))
			label = self.emoticons.message(text, tuple(hint for hint in hints if isinstance(hint, str)))
			if (
				label == text
				or row.CurrentProcessId != self.pid
				or row.CurrentName != text
				or tuple(row.GetRuntimeId() or ()) != identity
			):
				return text
			return label
		except self._rowErrors:
			return text

	def _read_history(self, window: int, hwnd: int) -> Snapshot:
		unavailable = Snapshot(window=window)
		if self._client is None or self._walker is None:
			return unavailable
		root = self._client.ElementFromHandle(hwnd)
		if not root or root.CurrentProcessId != self.pid:
			return unavailable
		row = self._walker.GetLastChildElement(root)
		result: list[Message] = []
		typingRow: tuple[int, ...] = ()
		otherTail = False
		deadline = time.monotonic() + 0.3
		visited = 0
		while row and not self._stop.is_set():
			if row.CurrentProcessId != self.pid:
				return unavailable
			text = row.CurrentName or ""
			if is_message(text):
				identity = row.GetRuntimeId()
				if not identity:
					return unavailable
				# Only the newest row can be spoken. Keep older text out of the NVDA queue.
				text = "" if result else self._message_text(row, text, tuple(identity))
				result.append(Message(tuple(identity), text))
			elif visited == 0:
				if not text.strip():
					typingRow = self._blank_item_id(row)
				otherTail = not typingRow
			elif visited == 1 and typingRow:
				# A stack of separators/placeholders is not a single appended item.
				typingRow = ()
				otherTail = True
			visited += 1
			if visited >= 64 or len(result) >= 32:
				break
			if time.monotonic() >= deadline:
				# The next poll might reach the previous tail. Don't treat this as
				# an empty chat or as a complete replacement history page.
				return Snapshot(window, hwnd, tuple(reversed(result)), historyTimedOut=True)
			row = self._walker.GetPreviousSiblingElement(row)
		if visited and not result and not typingRow:
			# Separators or a loading/status row alone do not prove an empty chat.
			return unavailable
		return Snapshot(window, hwnd, tuple(reversed(result)), typingRow=typingRow, otherTail=otherTail)

	def _section_children(
		self, parent: _Element, kinds: tuple[int, ...], deadline: float
	) -> list[tuple[int, _Element]]:
		"""Only immediate children of a known container. Never descend into list rows."""
		if self._walker is None or self._stop.is_set() or time.monotonic() >= deadline:
			return []
		result: list[tuple[int, _Element]] = []
		child = self._walker.GetFirstChildElement(parent)
		for _index in range(16):
			if not child:
				return result
			if self._stop.is_set() or time.monotonic() >= deadline or child.CurrentProcessId != self.pid:
				return []
			kind = child.CurrentControlType
			if kind in kinds and not child.CurrentIsOffscreen:
				result.append((kind, child))
			child = self._walker.GetNextSiblingElement(child)
		return [] if child else result

	def _focused_section(self, root: _Element, host: int, main: bool, deadline: float) -> Section | None:
		# HasKeyboardFocus was true on four objects at once, including a different list.
		if self._client is None or self._walker is None:
			return None
		focus = self._client.GetFocusedElement()
		if not focus or focus.CurrentProcessId != self.pid:
			return None
		kind = focus.CurrentControlType
		if kind not in ((_PANE, _SCROLLBAR) if main else (_PANE, _LIST, _BUTTON)):
			return None
		if focus.CurrentIsOffscreen or not focus.CurrentIsEnabled:
			return None
		parent = self._walker.GetParentElement(focus) if kind != _PANE else focus
		if not parent or parent.CurrentProcessId != self.pid or parent.CurrentControlType != _PANE:
			return None
		if (focus.CurrentNativeWindowHandle or parent.CurrentNativeWindowHandle) != host:
			return None
		if main:
			# The folder bar and its outer Chats page can each receive native focus.
			if self._has_button(parent, _MANAGE, deadline):
				return Section(host, "folderScroll" if kind == _SCROLLBAR else "folders")
			if kind == _PANE:
				for _, child in self._section_children(parent, (_PANE,), deadline):
					if self._has_button(child, _MANAGE, deadline):
						return Section(host, "chats")
			return None
		section = self._picker_section(root, parent, focus, kind, host, deadline)
		if section is None or self._stop.is_set() or time.monotonic() >= deadline:
			return None
		# Virtual buttons can change focus without changing the native HWND.
		current = self._client.GetFocusedElement()
		if (
			not current
			or not self._client.CompareElements(focus, current)
			or current.CurrentProcessId != self.pid
			or current.CurrentControlType != kind
			or current.CurrentIsOffscreen
			or not current.CurrentIsEnabled
			or (current.CurrentNativeWindowHandle or parent.CurrentNativeWindowHandle) != host
			or (section.kind == "pack" and section.pack != _pack_name(current))
		):
			return None
		return section

	def _picker_owns_pane(self, root: _Element, pane: _Element, deadline: float) -> bool:
		if (
			self._client is None
			or self._walker is None
			or pane.CurrentIsOffscreen
			or not pane.CurrentIsEnabled
		):
			return False
		# Follow only the focused pane's short structural path, not sibling subtrees.
		for _index in range(4):
			if self._stop.is_set() or time.monotonic() >= deadline:
				return False
			parent = self._walker.GetParentElement(pane)
			if not parent or parent.CurrentProcessId != self.pid or parent.CurrentIsOffscreen:
				return False
			if self._client.CompareElements(parent, root):
				return True
			if parent.CurrentControlType != _PANE:
				return False
			pane = parent
		return False

	def _picker_section(
		self, root: _Element, pane: _Element, focus: _Element, kind: int, host: int, deadline: float
	) -> Section | None:
		client, walker = self._client, self._walker
		if client is None or walker is None or not self._picker_owns_pane(root, pane, deadline):
			return None
		# A store window can have the same title as the picker. Require the actual tab pair.
		groups = self._section_children(root, (_TAB_CONTROL,), deadline)
		if len(groups) != 1:
			return None
		tabs = self._section_children(groups[0][1], (_TAB,), deadline)
		if (
			len(tabs) != 2
			or {tab.CurrentName for _, tab in tabs} not in _PICKER_TABS
			or self._stop.is_set()
			or time.monotonic() >= deadline
		):
			return None
		children = self._section_children(pane, (_BUTTON, _LIST), deadline)
		if not children:
			return None
		lists = [child for childKind, child in children if childKind == _LIST]
		if kind == _LIST:
			if (
				len(lists) != 1
				or not client.CompareElements(focus, lists[0])
				or self._stop.is_set()
				or time.monotonic() >= deadline
			):
				return None
			try:
				# Check exposure without reading any row or inferring the contents.
				itemsNotExposed = not walker.GetFirstChildElement(focus)
			except self._rowErrors:
				itemsNotExposed = False
			return Section(host, "emoticons", itemsNotExposed=itemsNotExposed)
		if lists:
			return Section(host, "emoticons") if kind == _PANE and len(lists) == 1 else None
		if not picker_marker(pane.CurrentAutomationId or ""):
			return None
		# The observed pack pane has its own marker and named buttons. No
		# particular pack name (including Recent/Favorites) identifies the pane.
		for _, button in children:
			if self._stop.is_set() or time.monotonic() >= deadline:
				break
			if kind == _BUTTON and not client.CompareElements(focus, button):
				continue
			if button.CurrentIsEnabled and (name := _pack_name(button)):
				return Section(host, "pack", name) if kind == _BUTTON else Section(host, "packs")
		return None

	def _has_button(self, pane: _Element, names: set[str], deadline: float) -> bool:
		for _, child in self._section_children(pane, (_BUTTON,), deadline):
			if time.monotonic() >= deadline:
				break
			if child.CurrentName in names:
				return True
		return False

	def _section(self, root: _Element, hwnd: int, main: bool) -> Section | None:
		if self._nativeFocus is None:
			return None
		try:
			host = self._nativeFocus(hwnd, self.pid)
			if host:
				deadline = time.monotonic() + 0.3
				section = self._focused_section(root, host, main, deadline)
				if (
					section
					and self._nativeFocus(hwnd, self.pid) == host
					and not self._stop.is_set()
					and time.monotonic() < deadline
				):
					return section
		except self._rowErrors:
			pass
		return None

	def _read_window(self, hwnd: int, history: bool = True) -> Snapshot:
		# Exclude context menus before ElementFromHandle can enter their provider.
		if (
			self._stop.is_set()
			or self._pid(hwnd) != self.pid
			or not self._class(hwnd).startswith("EVA_Window")
			or self._client is None
		):
			return Snapshot()
		root = self._client.ElementFromHandle(hwnd)
		if not root or root.CurrentProcessId != self.pid:
			return Snapshot()
		appId = root.CurrentAutomationId or ""
		if appId.startswith("ChatDlg - "):
			if not history or self._user.GetForegroundWindow() != hwnd:
				return Snapshot(window=hwnd)
			handle = self._history_handle(hwnd)
			sample = self._read_history(hwnd, handle) if handle else Snapshot(window=hwnd)
			if (
				self._stop.is_set()
				or self._user.GetForegroundWindow() != hwnd
				or self._pid(hwnd) != self.pid
				or (handle and self._history_handle(hwnd) != handle)
			):
				return Snapshot()
			return sample
		main = appId == "KakaoTalk Dialog"
		if main or picker_marker(appId):
			return Snapshot(window=hwnd, section=self._section(root, hwnd, main) if history else None)
		if not self._labels or not self._call_window(hwnd):
			return Snapshot(window=hwnd)
		if history and self._user.GetForegroundWindow() != hwnd:
			return Snapshot()
		evidence = Evidence(self._screenLabels) if history and self._screenLabels else None
		call, _ = self._call_buttons(root, hwnd, evidence)
		if evidence and (
			self._stop.is_set()
			or self._user.GetForegroundWindow() != hwnd
			or not self._call_window(hwnd)
			or root.CurrentProcessId != self.pid
			or (root.CurrentAutomationId or "") != appId
		):
			return Snapshot()
		return Snapshot(window=hwnd, call=call, callScreen=evidence.result if evidence else None)

	def _call_window(self, hwnd: int) -> bool:
		return bool(
			self._pid(hwnd) == self.pid
			and self._user.IsWindowVisible(hwnd)
			and self._user.IsWindowEnabled(hwnd)
			and self._class(hwnd).startswith("EVA_Window")
		)

	def _button_label(self, element: _Element, evidence: Evidence | None = None) -> str | None:
		if (
			element.CurrentProcessId != self.pid
			or element.CurrentControlType != _BUTTON
			or not element.CurrentIsEnabled
			or element.CurrentIsOffscreen
		):
			return ""
		return self._call_label(element, True, evidence)

	def _call_label(self, element: _Element, button: bool, evidence: Evidence | None) -> str | None:
		name = (element.CurrentName or "").strip().casefold()
		if (
			name
			and not (evidence and name in evidence.labels)
			and not any(name in pair for pair in self._labels)
		):
			return ""
		helpText = (element.CurrentHelpText or "").strip().casefold()
		if evidence and (hint := evidence.labels.get(name or helpText)):
			if name and helpText and name != helpText:
				evidence.invalid = True
			else:
				evidence.add(hint, tuple(element.GetRuntimeId() or ()) if button else None, not name)
		if (
			name
			and helpText
			and name != helpText
			and (helpText in self._screenLabels or any(helpText in pair for pair in self._labels))
		):
			# Ignoring a conflicting action could turn a duplicate into an invokable pair.
			return None
		return name or helpText

	def _call_buttons(
		self, root: _Element, hwnd: int, evidence: Evidence | None = None
	) -> tuple[CallTarget | None, tuple[_Element, _Element] | None]:
		"""Return only a unique, invokable pair. All element references stay on this thread."""
		if self._walker is None:
			return None, None
		# Reject contradictory controls on background and answer-time scans too.
		# Those scans never publish or speak a screen description.
		if evidence is None and self._screenLabels:
			evidence = Evidence(self._screenLabels)
		deadline = time.monotonic() + 0.3
		pending = [(root, 0, True)]
		matches: dict[str, _Element] = {}
		visited = 0
		element = child = sibling = None
		try:
			while pending:
				if visited >= 100 or self._stop.is_set() or time.monotonic() >= deadline:
					return None, None
				element, depth, scope = pending.pop()
				visited += 1
				if depth:
					sibling = self._walker.GetNextSiblingElement(element)
					if sibling:
						pending.append((sibling, depth, scope))
				kind = element.CurrentControlType
				if kind in _SKIP or element.CurrentProcessId != self.pid:
					continue
				if kind in _UNSAFE:
					return None, None
				if kind == _BUTTON:
					label = self._button_label(element, evidence if scope else None)
					if label is None:
						return None, None
					if label and any(label in pair for pair in self._labels):
						if label in matches or not element.GetCurrentPattern(_INVOKE):
							return None, None
						matches[label] = element
				elif evidence and scope and kind == _TEXT and not element.CurrentIsOffscreen:
					_ = self._call_label(element, False, evidence)
				child = self._walker.GetFirstChildElement(element)
				if child:
					if depth >= 6:
						return None, None
					container = kind in _CONTAINERS or (not depth and kind == 50032)
					pending.append((child, depth + 1, scope and container))
			if len(matches) == 2:
				for receive, reject in self._labels:
					if receive not in matches or reject not in matches:
						continue
					answerId = tuple(matches[receive].GetRuntimeId() or ())
					denyId = tuple(matches[reject].GetRuntimeId() or ())
					if answerId and denyId and answerId != denyId and time.monotonic() < deadline:
						target = CallTarget(hwnd, answerId, denyId)
						if evidence:
							evidence.finish(target)
							if evidence.result is None:
								return None, None
						return target, (matches[receive], matches[reject])
			if not matches and evidence and not self._stop.is_set() and time.monotonic() < deadline:
				evidence.finish(None)
			return None, None
		finally:
			# Do not leave COM proxies in cycles or exception tracebacks after this scan.
			matches.clear()
			pending.clear()
			del root, element, child, sibling

	def _can_answer(self, hwnd: int, pressed: float) -> bool:
		return (
			not self._stop.is_set()
			and self._user.GetForegroundWindow() == hwnd
			and self._call_window(hwnd)
			and 0 <= time.monotonic() - pressed <= 2
		)

	def _answer(self, target: CallTarget, pressed: float) -> bool:
		# A user gesture authorizes just one operation on the previously observed pair.
		hwnd = target.window
		if not self._can_answer(hwnd, pressed) or self._client is None:
			return False
		root = self._client.ElementFromHandle(hwnd)
		if not root or root.CurrentProcessId != self.pid:
			return False
		appId = root.CurrentAutomationId or ""
		if appId == "KakaoTalk Dialog" or appId.startswith("ChatDlg - ") or picker_marker(appId):
			return False
		current, buttons = self._call_buttons(root, hwnd)
		if current != target or not buttons or not self._can_answer(hwnd, pressed):
			return False
		receive, reject = buttons
		pattern = receive.GetCurrentPattern(_INVOKE)
		if not pattern:
			return False
		invoker = pattern.QueryInterface(self._uia.IUIAutomationInvokePattern)
		# Even resolving the interface can outlast the ringing window.
		if (
			not invoker
			or (self._button_label(receive), self._button_label(reject)) not in self._labels
			or tuple(receive.GetRuntimeId() or ()) != target.receive
			or tuple(reject.GetRuntimeId() or ()) != target.reject
			or root.CurrentProcessId != self.pid
			or (root.CurrentAutomationId or "") != appId
			or not self._can_answer(hwnd, pressed)
		):
			return False
		invoker.Invoke()
		return True
