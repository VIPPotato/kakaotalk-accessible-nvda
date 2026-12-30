from __future__ import annotations

from _ctypes import COMError
from pathlib import Path
import time
from typing import TYPE_CHECKING, cast

import addonHandler
import appModuleHandler
import api as _api
import config
import controlTypes
import languageHandler
import queueHandler
import speech
import ui
import vision
import review
from logHandler import log
from scriptHandler import script
import NVDAObjects.UIA
import NVDAObjects.IAccessible
import eventHandler
import winUser as _winUser

from appModules._kakao.emoticons import Catalog
from appModules._kakao.monitor import Monitor, picker_marker
from appModules._kakao.state import CallScreen, CallTarget, MessageTracker, Section, Snapshot, TypingTracker

if TYPE_CHECKING:
	from gettext import gettext as _
	from typing import Protocol

	class _CachedElement(Protocol):
		cachedControlType: int
		cachedAutomationId: str | None
		cachedName: str | None

		def getCachedPropertyValue(self, prop: int) -> tuple[int, ...] | None: ...

	class _WindowObject(Protocol):
		processID: int
		windowHandle: int
		windowClassName: str
		windowControlID: int
		role: int
		UIAElement: _CachedElement

	class _ThreadInfo(Protocol):
		hwndFocus: int | None
		hwndMenuOwner: int | None
		flags: int

	class _FocusAPI(Protocol):
		def getFocusObject(self) -> _WindowObject | None: ...
		def getFocusAncestors(self) -> list[_WindowObject]: ...

	class _Windows(Protocol):
		GA_ROOT: int
		GUI_INMENUMODE: int
		GUI_SYSTEMMENUMODE: int
		GUI_POPUPMENUMODE: int

		def getGUIThreadInfo(self, threadID: int) -> _ThreadInfo: ...
		def getForegroundWindow(self) -> int: ...
		def getWindowThreadProcessID(self, hwnd: int) -> tuple[int, int]: ...
		def getAncestor(self, hwnd: int, flags: int) -> int: ...
		def getClassName(self, hwnd: int) -> str: ...
		def getControlID(self, hwnd: int) -> int: ...
		def isWindowVisible(self, hwnd: int) -> bool: ...
		def isDescendantWindow(self, parent: int, child: int) -> bool: ...

	class _CatalogOwner(Protocol):
		@property
		def emoticons(self) -> Catalog: ...
		def ownsEmoticonWindow(self, window: int, pid: int) -> bool: ...
		def callButtonName(self, obj: _WindowObject) -> str: ...


try:
	from winAPI.sessionTracking import isLockScreenModeActive
except ImportError:  # Older NVDA versions do not expose sessionTracking.

	def isLockScreenModeActive() -> bool:
		return False


api = cast("_FocusAPI", _api)
winUser = cast("_Windows", _winUser)
addonHandler.initTranslation()

# Only fixed, localized descriptions cross into speech. Controls are not connection or toggle states.
_CALL_CUES = {
	("incoming", ""): _("Incoming KakaoTalk call."),
	("incoming", "voice"): _("Incoming KakaoTalk voice call."),
	("incoming", "video"): _("Incoming KakaoTalk video call."),
	("calling", "voice"): _("Outgoing KakaoTalk voice call."),
	("calling", "video"): _("Outgoing KakaoTalk video call."),
	("connecting", ""): _("KakaoTalk: connecting call."),
	("connecting", "voice"): _("KakaoTalk: connecting voice call."),
	("connecting", "video"): _("KakaoTalk: connecting video call."),
	("ongoing", ""): _("KakaoTalk: ongoing call."),
	("ongoing", "voice"): _("KakaoTalk: ongoing voice call."),
	("ongoing", "video"): _("KakaoTalk: ongoing video call."),
	("controls", ""): _("KakaoTalk call controls."),
	("controls", "voice"): _("KakaoTalk voice call controls."),
	("controls", "video"): _("KakaoTalk video call controls."),
}
_CALL_ACTIONS = {
	"receive": _("Receive call"),
	"reject": _("Reject call"),
	"end": _("End call"),
	"mic": _("Microphone"),
	"camera": _("Camera"),
	"share": _("Screen sharing"),
	"settings": _("Call settings"),
}

# Window classes that are known to require UIA for proper accessibility.
# EVA_VH_ListControl_Dblclk: Main list control (contacts, chats, messages).
#   Returning False for this class causes the window to lose focus entirely.
_GOOD_UIA_WINDOW_CLASSES = frozenset(
	{
		"EVA_VH_ListControl_Dblclk",
	}
)


_MENU_ROLES = (
	controlTypes.Role.MENU,
	controlTypes.Role.MENUITEM,
	controlTypes.Role.MENUBAR,
	controlTypes.Role.POPUPMENU,
)
_LIST_ROLES = (
	controlTypes.Role.LIST,
	controlTypes.Role.LISTITEM,
	controlTypes.Role.TREEVIEW,
	controlTypes.Role.TREEVIEWITEM,
)


def _menuActive(gui: _ThreadInfo) -> bool:
	return bool(
		gui.hwndMenuOwner
		or gui.flags & (winUser.GUI_INMENUMODE | winUser.GUI_SYSTEMMENUMODE | winUser.GUI_POPUPMENUMODE)
	)


def _sectionHost(window: int, pid: int) -> int:
	"""Read only native window metadata, also safe on the monitor's worker thread."""
	if not window or winUser.getForegroundWindow() != window:
		return 0
	gui = winUser.getGUIThreadInfo(0)
	host = gui.hwndFocus
	if (
		not host
		or _menuActive(gui)
		or winUser.getWindowThreadProcessID(host)[0] != pid
		or winUser.getAncestor(host, winUser.GA_ROOT) != window
		or not winUser.isWindowVisible(host)
		or winUser.getClassName(host) in ("EVA_Menu", "EVA_VH_ListControl_Dblclk", "RICHEDIT50W", "Edit")
	):
		return 0
	return host


def _pickerCandidate(obj: _WindowObject) -> bool:
	# Asking NVDA for a button's role can query TogglePattern synchronously.
	# UIA caches the control type: Button, Image, ListItem and DataItem.
	try:
		return obj.windowClassName.startswith(("EVA_Window", "EVA_ChildWindow")) and (
			obj.UIAElement.cachedControlType in (50000, 50006, 50007, 50029)
		)
	except (AttributeError, COMError, OSError):
		return False


def _pickerAncestor(window: int, pid: int, ancestors: list[_WindowObject]) -> bool:
	# Use NVDA's existing ancestor chain, never a new synchronous provider walk.
	found = False
	for obj in ancestors:
		if getattr(obj, "windowHandle", None) != window or getattr(obj, "processID", None) != pid:
			continue
		element = getattr(obj, "UIAElement", None)
		owner = getattr(element, "cachedAutomationId", "") or ""
		if owner.startswith("ChatDlg - "):
			return False
		if picker_marker(owner):
			found = True
	return found


class KakaoUIABase(NVDAObjects.UIA.UIA):
	"""Base overlay for ALL KakaoTalk UIA objects.

	Disables UIA cache prefetching to prevent cross-process COM blocking.

	The core issue: _prefetchUIACacheForPropertyIDs calls
	UIAElement.buildUpdatedCache(), a synchronous cross-process COM call.
	When KakaoTalk's UI thread is busy (context menu modal loop, message
	list scrolling, etc.), this call blocks the NVDA main thread for the
	full COM timeout (~8-22 seconds).

	Apply this to all KakaoTalk UIA objects so containers and menus do not
	use that prefetch path either.
	Individual property reads can still block; this does not provide a
	timeout for the provider or make arbitrary UIA tree walks safe.
	"""

	def _prefetchUIACacheForPropertyIDs(self, IDs):
		"""Skip UIA cache prefetching entirely for KakaoTalk objects."""
		return

	if TYPE_CHECKING:
		appModule: _CatalogOwner
		processID: int
		windowHandle: int
		windowClassName: str
		windowControlID: int
		UIAElement: _CachedElement

	def _emoticonName(self, name: str) -> str:
		try:
			app = self.appModule
			catalog = app.emoticons
			if not catalog.aliases:
				return name
			history = self.windowClassName == "EVA_VH_ListControl_Dblclk" and self.windowControlID == 100
			if not history and not catalog.possible_item(name):
				return name
			window = winUser.getAncestor(self.windowHandle, winUser.GA_ROOT)
			if not window or not app.ownsEmoticonWindow(window, self.processID):
				return name
			# An ID from a previously cached tile must not rename a new row.
			hint = ""
			try:
				if self.UIAElement.cachedName == name:
					hint = self.UIAElement.cachedAutomationId or ""
			except (AttributeError, COMError):
				pass
			if history:
				return catalog.message(name, (hint,))
			if _pickerAncestor(window, self.processID, api.getFocusAncestors()):
				return catalog.item(name, (hint,))
		except (AttributeError, COMError, OSError, TypeError):
			# Missing cache properties must not suppress the client's original label.
			pass
		return name


class KakaoPickerItem(KakaoUIABase):
	"""Name native tiles and buttons without replacing navigation or invoking them."""

	def _get_name(self) -> str:
		name = cast(str, super()._get_name())
		# The button may predate the first complete call scan. Match when NVDA
		# asks for its name, not just once during overlay selection.
		if not name:
			try:
				if label := self.appModule.callButtonName(self):
					return label
			except (AttributeError, COMError, OSError):
				pass
		return self._emoticonName(name)


class KakaoBrailleSuppressed(KakaoUIABase):
	"""KakaoTalk UIA objects that should not output to braille.

	Used for menu containers and items to prevent braille handler from
	querying 15+ UIA properties via COM (NVDAObjectRegion.update()),
	which can contribute to or worsen freezes during context menu display.

	Speech output is preserved; only braille is suppressed.
	"""

	def getBrailleRegions(self, review=False):
		"""Return empty regions to suppress braille output."""
		return []

	def event_gainFocus(self):
		"""Report focus via speech only, skip braille to reduce UIA queries."""
		self.reportFocus()
		# Skip braille.handler.handleGainFocus(self) and
		# brailleInput.handler.handleGainFocus(self) to avoid
		# triggering UIA COM property queries from braille handler.
		vision.handler.handleGainFocus(self)


class KakaoListItem(KakaoUIABase):
	"""Custom list item to ensure selection events handle focus correctly.

	Applied to LISTITEM and TREEVIEWITEM elements within the
	EVA_VH_ListControl_Dblclk window class.
	"""

	def _listOwnsFocus(self) -> bool:
		# Several virtual buttons can claim keyboard focus at the same time.
		# A pending native transition takes precedence over list selection.
		if eventHandler.isPendingEvents("gainFocus"):
			return False
		try:
			focus = api.getFocusObject()
			return bool(
				focus
				and focus.processID == self.processID
				and focus.windowHandle == self.windowHandle
				and focus.role in _LIST_ROLES
				and winUser.isDescendantWindow(winUser.getForegroundWindow(), self.windowHandle)
				and winUser.getGUIThreadInfo(0).hwndFocus == self.windowHandle
				and not eventHandler.isPendingEvents("gainFocus")
			)
		except (COMError, OSError):
			return False

	def event_selection(self) -> None:
		# UIA.elementSelected calls this hook. NVDA's default can also reportFocus
		# for a controllerFor descendant. Keep the state update; the guarded
		# gainFocus below owns the row announcement, not both paths.
		self.event_stateChange()

	def event_UIA_elementSelected(self):
		if not self._listOwnsFocus():
			return
		try:
			super().event_UIA_elementSelected()
			# The base handler and provider can take time. Do not enqueue an
			# unconditional gainFocus behind a newer Tab or Shift+Tab event.
			# UIAHandler reuses the focus object for matching events. Test identity,
			# not labels or UIA equality (which calls CompareElements).
			if (
				controlTypes.State.SELECTED in self.states
				and self._listOwnsFocus()
				and api.getFocusObject() is not self
			):
				eventHandler.executeEvent("gainFocus", self)
		except COMError:
			log.debugWarning("KakaoTalk list item disappeared during selection", exc_info=True)

	def _get_states(self):
		try:
			states = super()._get_states()
		except COMError:
			log.debugWarning("COM error getting states", exc_info=True)
			return set()
		# Only synthesize focus while the keyboard still belongs to this list.
		if controlTypes.State.SELECTED in states and self._listOwnsFocus():
			states.add(controlTypes.State.FOCUSED)
		return states

	if TYPE_CHECKING:
		_rowFields: dict[str, str | None]

	def _get__rowFields(self) -> dict[str, str | None]:
		# NVDA caches this auto-property per object for one core pump. Compare
		# only complete fields already requested, never query UIA for a match.
		return {}

	def _rawRowValue(self) -> str | None:
		fields = self._rowFields
		if "value" not in fields:
			try:
				fields["value"] = cast(str | None, super()._get_value())
			except COMError:
				fields["value"] = None
		return fields["value"]

	def _get_name(self) -> str:
		try:
			name = cast(str, super()._get_name()) or self._rawRowValue() or ""
		except COMError:
			log.debugWarning("COM error getting name", exc_info=True)
			return ""
		spoken = self._emoticonName(name)
		self._rowFields.update(raw=name, name=spoken)
		return spoken

	# A change event may read a secondary field before focus speech reads
	# name, value, description. Recheck the comparison, not the provider:
	# raw value above and NVDA's UIAFullDescription/UIAHelpText stay cached.
	_cache_value = False
	_cache_description = False

	def _get_value(self) -> str | None:
		value = self._rawRowValue()
		fields = self._rowFields
		if value and value in (fields.get("raw"), fields.get("name")):
			return None
		return value

	def _get_description(self) -> str:
		try:
			description = cast(str, super()._get_description())
		except COMError:
			return ""
		return "" if description in self._rowFields.values() else description


class KakaoMenuItem(KakaoBrailleSuppressed):
	"""Custom UIA menu item to allow focus events in KakaoTalk context menus.

	KakaoTalk menu items report HasKeyboardFocus as False,
	causing NVDA to drop UIA focus change events.
	See: NVDA UIAHandler/__init__.py:912, NVDAObjects/UIA/__init__.py:1579-1583

	Inherits braille suppression from KakaoBrailleSuppressed.
	"""

	# Allow focus events even when HasKeyboardFocus is False.
	shouldAllowUIAFocusEvent = True


class KakaoTalkMessageEdit(NVDAObjects.IAccessible.IAccessible):
	"""Overlay for KakaoTalk message input field (RICHEDIT50W).

	Aggressively suppresses braille and most NVDA events to prevent
	focus jumping and character composition breakage during Korean
	IME input.  Speech output is preserved where possible.
	"""

	def initOverlayClass(self):
		self.shouldAllowIAccessibleTextChangeEvent = True
		self.hasIAccessibleTextObject = True
		self.braille_role = None
		self.hasBraille = False
		self.excludeFromBraille = True

	def _get_role(self):
		# The chat composer is an edit field. Braille suppression must not mask
		# its role for speech, input composition or the native provider.
		return controlTypes.Role.EDITABLETEXT

	def _get_roleText(self):
		return None

	def _get_brailleRoleText(self):
		return None

	def _get_roleDescription(self):
		return None

	def _get_states(self):
		states = super()._get_states()
		states.discard(controlTypes.State.MULTILINE)
		return states

	def _get_brailleText(self):
		return ""

	def _get_brailleName(self):
		return ""

	def _get_brailleDescription(self):
		return ""

	def _get_brailleRegions(self):
		return []

	def event_brailleRegionChanged(self):
		pass

	def event_brailleDisplayChanged(self):
		pass

	def event_brailleSettingsChanged(self):
		pass

	def event_brailleViewportChanged(self):
		pass

	def shouldAcceptEvent(self, event):
		if event.eventName.startswith("braille"):
			return False
		return True

	def getBrailleRegions(self, review=False):
		return []

	def routeTo(self, braillePos):
		pass

	def braillePosToScreenPos(self, braillePos):
		return None

	def screenPosToBraillePos(self, screenPos):
		return None

	def event_gainFocus(self):
		"""Report focus via speech only, skip braille."""
		self.reportFocus()
		vision.handler.handleGainFocus(self)

	def event_valueChange(self):
		"""Handle value change with speech only, skip braille."""
		if self is api.getFocusObject():
			speech.speakObjectProperties(self, value=True, reason=controlTypes.OutputReason.CHANGE)
		vision.handler.handleUpdate(self, property="value")

	def event_caret(self):
		"""Handle caret move without braille update."""
		if self is api.getFocusObject() and not eventHandler.isPendingEvents("gainFocus"):
			vision.handler.handleCaretMove(self)
			review.handleCaretMove(self)


class AppModule(appModuleHandler.AppModule):
	"""
	App Module for KakaoTalk.
	"""

	scriptCategory = "KakaoTalk"
	if TYPE_CHECKING:
		processID: int
	_focusEpoch = 0
	_chatWindow = 0
	_latestSection: Section | None = None
	_spokenSection: Section | None = None
	_callKey: tuple[int, CallTarget | None, CallScreen | None] | None = None
	_callEpoch = 0
	_callScreen: CallScreen | None = None
	_callScreenAt = 0.0
	_screenEpoch = 0
	_typingEpoch = 0
	_typingKey: tuple[int, int, tuple[int, ...], tuple[int, ...]] | None = None

	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)
		self._terminated = False
		self._announceMessages = True
		self._call: CallTarget | None = None
		self._messageTracker = MessageTracker()
		self._typingTracker = TypingTracker()
		try:
			appPath = self.appPath
		except OSError:
			# Losing access to the label file must not disable list and chat support.
			appPath = None
		self._monitor = Monitor(
			self.processID,
			self._enqueueSnapshot,
			Path(appPath).parent / "skin" / "default" / "resource" / "string_merge.xml" if appPath else None,
			language=languageHandler.getLanguage(),
			nativeFocus=_sectionHost,
		)

	def terminate(self):
		self._terminated = True
		self._monitor.stop()
		self._resetChat()
		super().terminate()

	def _resetChat(self) -> None:
		self._call = None
		self._callScreen = None
		self._chatWindow = 0
		self._spokenSection = None
		self._messageTracker.reset()
		self._typingTracker.reset()

	def event_appModule_loseFocus(self) -> None:
		# A brief visit to another app can take less than one poll interval.
		self._focusEpoch += 1
		self._resetChat()

	def _isForegroundKakao(self, window: int | None = None) -> bool:
		if self._terminated or self.sleepMode:
			return False
		hwnd = winUser.getForegroundWindow()
		return bool(
			hwnd
			and (window is None or hwnd == window)
			and winUser.getWindowThreadProcessID(hwnd)[0] == self.processID
		)

	@property
	def emoticons(self) -> Catalog:
		return self._monitor.emoticons

	def ownsEmoticonWindow(self, window: int, pid: int) -> bool:
		return pid == self.processID and self._isForegroundKakao(window) and not isLockScreenModeActive()

	def getScript(self, gesture):
		if not self._isForegroundKakao():
			return None
		command = super().getScript(gesture)
		if command == self.script_answerCall:
			# NVDA looks up the script before queueing execution. Bind this keypress
			# to this exact appearance of the call, never a later incoming call.
			call = self._call
			if call is None or not self._isForegroundKakao(call.window):
				return None
			gesture._kakaoAnswerRequest = (call, time.monotonic())
		return command

	def _enqueueSnapshot(self, snapshot: Snapshot) -> None:
		# The worker owns all COM objects. Only immutable data crosses into NVDA.
		if self._terminated:
			return
		if not snapshot.ring:
			callKey = None
			if snapshot.call or snapshot.callScreen:
				callKey = (snapshot.window, snapshot.call, snapshot.callScreen)
			if self._callKey != callKey:
				self._callKey = callKey
				self._callEpoch += 1
		if not snapshot.ring and not snapshot.actionResult:
			self._latestSection = snapshot.section
			# A later poll can supersede a queued typing cue before NVDA speaks it.
			# Compare IDs, not timestamps: consecutive polls can share a clock tick.
			key = None
			if snapshot.typingRow:
				last = snapshot.messages[-1].identity if snapshot.messages else ()
				key = (snapshot.window, snapshot.history, last, snapshot.typingRow)
			if self._typingKey != key:
				self._typingKey = key
				self._typingEpoch += 1
		queueHandler.queueFunction(
			queueHandler.eventQueue,
			self._handleSnapshot,
			snapshot,
			self._focusEpoch,
			time.monotonic(),
			self._typingEpoch,
			self._callEpoch,
		)

	def _historyIsCurrent(self, snapshot: Snapshot) -> bool:
		# The client can replace its history without replacing the chat window.
		# These checks use native window metadata, not a UIA walk on NVDA's thread.
		history = snapshot.history
		try:
			return bool(
				history
				and history != snapshot.window
				and winUser.isWindowVisible(history)
				and winUser.getWindowThreadProcessID(history)[0] == self.processID
				and winUser.isDescendantWindow(snapshot.window, history)
				and winUser.getControlID(history) == 100
				and winUser.getClassName(history) == "EVA_VH_ListControl_Dblclk"
			)
		except OSError:
			return False

	def _handleSnapshot(
		self,
		snapshot: Snapshot,
		epoch: int | None = None,
		queuedAt: float | None = None,
		typingEpoch: int | None = None,
		callEpoch: int | None = None,
	) -> None:
		if self._terminated or (epoch is not None and epoch != self._focusEpoch):
			return
		if (
			self.sleepMode
			or isLockScreenModeActive()
			or (queuedAt is not None and time.monotonic() - queuedAt > 2)
		):
			self._resetChat()
			return
		if snapshot.error:
			self._resetChat()
		if snapshot.actionResult:
			if self._isForegroundKakao(snapshot.window):
				if snapshot.actionResult == "requested":
					# Translators: The button was invoked. Connection is not confirmed.
					ui.message(_("KakaoTalk call answer requested."))
				else:
					ui.message(_("Could not answer the KakaoTalk call."))
			return
		if snapshot.error:
			return
		if snapshot.ring:
			# A notification may be in the background. It never authorizes answering.
			hwnd = snapshot.ring.window
			if (
				config.conf["presentation"]["reportDynamicContentChanges"]
				and winUser.getWindowThreadProcessID(hwnd)[0] == self.processID
				and self._visibleCallWindow(hwnd)
				and self._monitor.accepts_call_sample(snapshot.ring, ring=True)
			):
				media = ""
				if (
					self._call == snapshot.ring
					and self._callScreen
					and self._screenEpoch == self._callEpoch
					and self._isForegroundKakao(hwnd)
				):
					media = self._callScreen.media
				ui.message(_CALL_CUES["incoming", media])
			return
		if (snapshot.call or snapshot.callScreen) and (
			(callEpoch is not None and callEpoch != self._callEpoch)
			or not self._visibleCallWindow(snapshot.window)
			or (snapshot.call and not self._monitor.accepts_call_sample(snapshot.call))
		):
			self._resetChat()
			return
		if (
			not snapshot.window
			or not self._isForegroundKakao(snapshot.window)
			or (snapshot.history and not self._historyIsCurrent(snapshot))
		):
			self._resetChat()
			return
		if self._chatWindow != snapshot.window:
			self._resetChat()
			self._chatWindow = snapshot.window
		if self._call != snapshot.call:
			self._call = snapshot.call
		if snapshot.section is None:
			self._spokenSection = None
		elif snapshot.section != self._spokenSection:
			self._announceSection(snapshot.window, snapshot.section, epoch, queuedAt)
		if self._callScreen or snapshot.callScreen:
			self._handleCallScreen(snapshot, queuedAt, callEpoch)
		self._handleHistory(snapshot, epoch, queuedAt, typingEpoch)

	def _announceSection(
		self, window: int, section: Section, epoch: int | None, queuedAt: float | None
	) -> None:
		# Never transfer focus. Windows and UIA identified the same host on the worker.
		noItems = section.kind == "emoticons" and section.itemsNotExposed
		try:
			focus = api.getFocusObject()
			if (
				not focus
				or focus.processID != self.processID
				or not winUser.isDescendantWindow(window, focus.windowHandle)
				or focus.role in _MENU_ROLES
				or _sectionHost(window, self.processID) != section.host
				or section is not self._latestSection
				or (epoch is not None and epoch != self._focusEpoch)
				or (queuedAt is not None and time.monotonic() - queuedAt > 1)
				or eventHandler.isPendingEvents("gainFocus")
				or isLockScreenModeActive()
				or not self._isForegroundKakao(window)
			):
				return
			# An individual item can take NVDA focus without a change of HWND.
			if noItems and (focus.windowHandle != section.host or focus.role != controlTypes.Role.LIST):
				return
			self._spokenSection = section
			if (
				section.kind == "pack"
				and focus.windowHandle == section.host
				and focus.role == controlTypes.Role.BUTTON
			):
				# Compare the cached event label only. Another virtual button can share this host.
				element = getattr(focus, "UIAElement", None)
				if getattr(element, "cachedName", section.pack) == section.pack:
					return
		except (AttributeError, COMError, OSError):
			return
		if noItems:
			# Translators: The focused list exposes no items to accessibility tools; it may not be empty.
			ui.message(_("NVDA cannot read individual emoticons in this list."))
			return
		labels = {
			"packs": _("Emoticon packs"),
			"pack": section.pack,
			"emoticons": _("Emoticons"),
			"folders": _("Chatroom folders"),
			"folderScroll": _("Chatroom folders scroll bar"),
			"chats": _("Chats"),
		}
		ui.message(labels[section.kind])

	def _visibleCallWindow(self, hwnd: int) -> bool:
		try:
			return bool(winUser.isWindowVisible(hwnd) and winUser.getClassName(hwnd).startswith("EVA_Window"))
		except OSError:
			return False

	def _handleCallScreen(self, snapshot: Snapshot, queuedAt: float | None, callEpoch: int | None) -> None:
		previous, screen = self._callScreen, snapshot.callScreen
		self._callScreen = screen
		self._callScreenAt = time.monotonic() if queuedAt is None else queuedAt
		self._screenEpoch = self._callEpoch if callEpoch is None else callEpoch
		# The existing one-shot ring owns incoming speech, even if the notification gets focus.
		if not screen or snapshot.call or snapshot.history:
			return
		cue = (screen.phase, screen.media)
		if previous and (previous.phase, previous.media) == cue:
			return
		try:
			if eventHandler.isPendingEvents("gainFocus"):
				# Retry only from a new, independently validated foreground sample.
				self._callScreen = None
				return
			focus = winUser.getGUIThreadInfo(0).hwndFocus
			if (
				config.conf["presentation"]["reportDynamicContentChanges"]
				and focus
				and winUser.isDescendantWindow(snapshot.window, focus)
				and winUser.getWindowThreadProcessID(focus)[0] == self.processID
				and winUser.getClassName(focus) not in ("EVA_Menu", "EVA_VH_ListControl_Dblclk")
				and not eventHandler.isPendingEvents("gainFocus")
				and self._isForegroundKakao(snapshot.window)
				and self._screenEpoch == self._callEpoch
			):
				ui.message(_CALL_CUES[cue])
		except OSError:
			return

	def callButtonName(self, obj: _WindowObject) -> str:
		screen = self._callScreen
		if not screen or not screen.unnamed:
			return ""
		try:
			if (
				not obj.windowClassName.startswith(("EVA_Window", "EVA_ChildWindow"))
				or obj.processID != self.processID
				or winUser.getAncestor(obj.windowHandle, winUser.GA_ROOT) != self._chatWindow
				or obj.UIAElement.cachedControlType != 50000
				or obj.UIAElement.cachedName != ""
			):
				return ""
			# UIA_RuntimeIdPropertyId from NVDA's existing cache only. Never fetch a missing ID.
			identity = tuple(obj.UIAElement.getCachedPropertyValue(30000) or ())
			if (
				self._screenEpoch == self._callEpoch
				and 0 <= time.monotonic() - self._callScreenAt <= 2
				and self._visibleCallWindow(self._chatWindow)
				and self._isForegroundKakao(self._chatWindow)
				and not isLockScreenModeActive()
			):
				return _CALL_ACTIONS.get(dict(screen.unnamed).get(identity, ""), "")
		except (AttributeError, COMError, OSError, TypeError, ValueError):
			pass
		return ""

	def _handleHistory(
		self, snapshot: Snapshot, epoch: int | None, queuedAt: float | None, typingEpoch: int | None
	) -> None:
		typingStarted = self._typingTracker.update(snapshot)
		# Only defer a partial read if its messages could be spoken now. A muted
		# or navigated row must not be replayed when a later scan fills the gap.
		mutedPartial = snapshot.historyTimedOut and not self._canAnnounce(snapshot, epoch, queuedAt)
		if self._chatWindow != snapshot.window:
			return
		if mutedPartial and not snapshot.messages:
			self._messageTracker.reset()
			return
		arrivals = self._messageTracker.update(
			snapshot.history,
			snapshot.messages,
			timedOut=snapshot.historyTimedOut and not mutedPartial,
			statusOnly=bool(snapshot.typingRow and not snapshot.messages),
		)
		if mutedPartial or not (arrivals or typingStarted or self._typingTracker.pending):
			return
		if not snapshot.historyTimedOut and not self._canAnnounce(snapshot, epoch, queuedAt):
			# Suppress the whole episode if it started while reading history or muted.
			self._typingTracker.reset()
			return
		if arrivals:
			if len(arrivals) != 1:
				return
			text = arrivals[0]
		elif typingStarted and (typingEpoch is None or typingEpoch == self._typingEpoch):
			# Translators: An unnamed temporary list item suggests someone is typing.
			text = _("Someone is typing")
		else:
			return
		ui.message(text)

	def _canAnnounce(self, snapshot: Snapshot, epoch: int | None, queuedAt: float | None) -> bool:
		if not self._announceMessages or not config.conf["presentation"]["reportDynamicContentChanges"]:
			return False
		try:
			focus = api.getFocusObject()
			if (
				not focus
				or focus.processID != self.processID
				or not winUser.isDescendantWindow(snapshot.window, focus.windowHandle)
				or winUser.isDescendantWindow(snapshot.history, focus.windowHandle)
				or focus.role in _MENU_ROLES + _LIST_ROLES
				or eventHandler.isPendingEvents("gainFocus")
			):
				return False
			# Reading focus properties can block. Recheck ownership after that call.
			nativeFocus = winUser.getGUIThreadInfo(0).hwndFocus
			if (
				not self._historyIsCurrent(snapshot)
				or not self._isForegroundKakao(snapshot.window)
				or isLockScreenModeActive()
				or (epoch is not None and epoch != self._focusEpoch)
				or (queuedAt is not None and time.monotonic() - queuedAt > 2)
			):
				self._resetChat()
				return False
			if not nativeFocus or not winUser.isDescendantWindow(snapshot.window, nativeFocus):
				return False
			return not winUser.isDescendantWindow(snapshot.history, nativeFocus)
		except (COMError, OSError):
			return False

	@script(
		description=_("Answer an incoming KakaoTalk call in the foreground call window"),
		gesture="kb:alt+shift+a",
	)
	def script_answerCall(self, gesture):
		if not self._isForegroundKakao() or isLockScreenModeActive():
			return
		call, pressed = getattr(gesture, "_kakaoAnswerRequest", (None, 0))
		if call is None or call is not self._call or not self._isForegroundKakao(call.window):
			ui.message(_("No matching incoming KakaoTalk call."))
			return
		self._call = None
		if not self._monitor.answer(call, pressed):
			ui.message(_("Could not answer the KakaoTalk call."))

	@script(
		description=_("Toggle automatic message and typing announcements in the active chat"),
		gesture="kb:alt+m",
	)
	def script_toggleAnnouncements(self, gesture):
		if not self._isForegroundKakao():
			return
		self._announceMessages = not self._announceMessages
		self._typingTracker.reset()
		# Translators: This toggle lasts until the KakaoTalk app module is reloaded.
		ui.message(
			_("Automatic chat announcements on")
			if self._announceMessages
			else _("Automatic chat announcements off")
		)

	def chooseNVDAObjectOverlayClasses(self, obj: _WindowObject, clsList: list[type[object]]) -> None:
		# Message input field (IAccessible RICHEDIT50W, controlID 1006).
		# Suppress braille during message composition.
		if (
			isinstance(obj, NVDAObjects.IAccessible.IAccessible)
			and obj.windowClassName == "RICHEDIT50W"
			and obj.windowControlID == 1006
		):
			clsList.insert(0, KakaoTalkMessageEdit)
			return

		# Apply prefetch-disabling overlay to ALL KakaoTalk UIA objects.
		# Without this catch-all, container elements (LIST, TREEVIEW,
		# PANE, WINDOW), menu containers (MENU, POPUPMENU), and any
		# UIA objects from windows where UiaHasServerSideProvider
		# returns True would still use the base class buildUpdatedCache,
		# causing 10-22 second freezes.
		if isinstance(obj, NVDAObjects.UIA.UIA):
			if obj.windowClassName == "EVA_VH_ListControl_Dblclk" and obj.role in (
				controlTypes.Role.LISTITEM,
				controlTypes.Role.TREEVIEWITEM,
			):
				clsList.insert(0, KakaoListItem)
			elif obj.windowClassName == "EVA_Menu":
				# All EVA_Menu objects get braille suppression.
				# MENUITEM gets additional shouldAllowUIAFocusEvent.
				if obj.role == controlTypes.Role.MENUITEM:
					clsList.insert(0, KakaoMenuItem)
				else:
					clsList.insert(0, KakaoBrailleSuppressed)
			elif _pickerCandidate(obj):
				clsList.insert(0, KakaoPickerItem)
			else:
				# For all other UIA objects, apply base class to disable prefetch.
				clsList.insert(0, KakaoUIABase)

	def event_inputComposition(self, obj, nextHandler):
		"""Suppress input composition events for Korean locale.

		Without this, Korean IME composition events can cause additional
		braille updates and focus instability in the message input field.
		"""
		import locale

		if obj.role == controlTypes.Role.EDITABLETEXT and (obj.name == "Enter a message" or obj.name is None):
			current_locale, _ = locale.getdefaultlocale()
			if current_locale and current_locale.startswith("ko"):
				return
		nextHandler()

	def isGoodUIAWindow(self, hwnd):
		"""
		Force UIA only for window classes known to require it.

		Previously this returned True unconditionally, which forced UIA on
		EVA_Menu (context menu) windows. KakaoTalk's EVA_Menu provides a
		broken or incomplete UIA provider, causing getNearestWindowHandle
		and buildUpdatedCache to block the main thread with COM errors,
		resulting in 10-20 second freezes.

		By using a whitelist, EVA_Menu and other unknown windows fall back
		to NVDA's core decision logic, which typically selects IAccessible
		for standard Win32 menus -- a far more stable path.
		"""
		windowClassName = winUser.getClassName(hwnd)
		return windowClassName in _GOOD_UIA_WINDOW_CLASSES
