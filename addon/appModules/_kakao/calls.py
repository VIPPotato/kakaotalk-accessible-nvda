"""Recognize a small set of call screens, independently of invocation policy."""

from __future__ import annotations

from collections.abc import Mapping
import xml.etree.ElementTree as ET

from .state import CallScreen, CallTarget

# Language, meaning and explicit media type. A camera button is not a video call.
Hint = tuple[str, str, str]
_ACTIONS = {
	"IDS_GROUPFACETALK_TOOLTIP_RECEIVECALL": ("receive", ""),
	"IDS_GROUPFACETALK_TOOLTIP_CALLDENY": ("reject", ""),
	"IDS_GROUPFACETALK_TOOLTIP_ENDCALL": ("end", ""),
	"IDS_VOICETALK_100129": ("end", "voice"),
	"IDS_VOICETALK_100130": ("end", "video"),
	"IDS_GROUPFACETALK_TOOLTIP_SET_MIC_ON": ("mic", ""),
	"IDS_GROUPFACETALK_TOOLTIP_SET_MIC_OFF": ("mic", ""),
	"IDS_GROUPFACETALK_TOOLTIP_SET_CAMERA_ON": ("camera", ""),
	"IDS_GROUPFACETALK_TOOLTIP_SET_CAMERA_OFF": ("camera", ""),
	"IDS_GROUPFACETALK_TOOLTIP_SCREENSHARE_ENABLED": ("share", ""),
	"IDS_GROUPFACETALK_TOOLTIP_SCREENSHARE_DISABLED": ("share", ""),
	"IDS_GROUPFACETALK_TOOLTIP_SETTINGS": ("settings", ""),
}
_TEXT = {
	"IDS_VOICETALK_100019": ("type", "voice"),
	"IDS_VOICETALK_100092": ("type", "video"),
	"IDS_GROUPFACETALK_100024": ("calling", "voice"),
	"IDS_GROUPFACETALK_100025": ("calling", "video"),
	"IDS_GROUPFACETALK_100016": ("connecting", "voice"),
	"IDS_GROUPFACETALK_100000": ("connecting", "video"),
	"IDS_VOICETALK_100008": ("connecting", ""),
	"IDS_VOICETALK_100082": ("connecting", ""),
	"IDS_GROUPFACETALK_100119": ("ongoing", ""),
	"IDS_GROUPFACETALK_100120": ("otherDevice", ""),
	"IDS_GROUPFACETALK_100079": ("ended", ""),
	"IDS_GROUPFACETALK_100117": ("ended", ""),
	"IDS_VOICETALK_100009": ("incoming", ""),
	"IDS_VOICETALK_100087": ("incoming", ""),
}
_BUTTONS = frozenset(action for action, _ in _ACTIONS.values())


def screen_labels(root: ET.Element) -> dict[str, Hint]:
	labels: dict[str, Hint] = {}
	ambiguous: set[str] = set()
	resources = _ACTIONS | _TEXT
	for row in root.iterfind("String"):
		resource = resources.get(row.get("ID", ""))
		if not resource:
			continue
		role, media = resource
		for language in ("en", "ko", "ja"):
			label = row.findtext(language, "").strip().casefold()
			if label in ("", "tbd"):
				continue
			# In particular, Japanese "Video Call" and "Video Calling..." are identical.
			meaning = "type" if role == "calling" and language != "en" else role
			hint = (language, meaning, media)
			if labels.setdefault(label, hint) != hint:
				ambiguous.add(label)
	return {label: hint for label, hint in labels.items() if label not in ambiguous}


class Evidence:
	"""One foreground walk. Only a complete, unambiguous scan may set result."""

	def __init__(self, labels: Mapping[str, Hint]):
		super().__init__()
		self.labels = labels
		self.hints: set[Hint] = set()
		self.buttons: dict[str, tuple[int, ...]] = {}
		self.unnamed: dict[tuple[int, ...], str] = {}
		self.invalid = False
		self.result: CallScreen | None = None

	def add(self, hint: Hint, identity: tuple[int, ...] | None, unnamed: bool) -> None:
		_, role, _ = hint
		if (role in _BUTTONS) != (identity is not None):
			return
		if identity is not None:
			if not identity or role in self.buttons or identity in self.buttons.values():
				self.invalid = True
				return
			self.buttons[role] = identity
			if unnamed:
				self.unnamed[identity] = role
		self.hints.add(hint)

	def finish(self, target: CallTarget | None) -> None:
		if self.invalid or len({lang for lang, _, _ in self.hints}) != 1:
			return
		media = {kind for _, _, kind in self.hints if kind}
		texts = {role for _, role, _ in self.hints if role not in _BUTTONS}
		phases = texts - {"type"}
		if len(media) > 1 or len(phases) > 1 or phases & {"otherDevice", "ended"}:
			return
		if target:
			if (
				self.buttons.get("receive") != target.receive
				or self.buttons.get("reject") != target.reject
				or "end" in self.buttons
				or phases - {"incoming"}
			):
				return
			phase = "incoming"
		else:
			if (
				"end" not in self.buttons
				or "incoming" in phases
				or self.buttons.keys() & {"receive", "reject"}
			):
				return
			# Two independent clues. Actions alone can only identify a control surface.
			if not texts and not self.buttons.keys() & {"mic", "camera"}:
				return
			phase = next(iter(phases), "controls")
		self.result = CallScreen(phase, next(iter(media), ""), tuple(self.unnamed.items()))
