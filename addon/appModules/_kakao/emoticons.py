"""Resolve KakaoTalk's explicit text aliases, without pixels, network calls or inferred item numbers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
import re
from types import MappingProxyType
import xml.etree.ElementTree as ET

from .state import message_body

_LIMIT = 256 * 1024
_ALIAS = re.compile(r"\([\wぁ-ヿー]{1,48}\)")
_GENERIC = frozenset(
	{"Emoticon", "이모티콘", "スタンプ", "이모티콘을 보냈습니다.", "スタンプを送信しました。"}
)
_FIELDS = ("English", "Korean", "Japanese", "Korean2", "English2")
_WORDS = {
	"wornout": "worn out",
	"showoff": "show off",
	"jawdrop": "jaw drop",
	"crackup": "crack up",
	"inlove": "in love",
	"thumbsup": "thumbs up",
	"ohmy": "oh my",
	"aliengirl": "alien girl",
	"peacesign": "peace sign",
	"kakaotalk": "KakaoTalk",
}


def _label(names: dict[str, str], language: str) -> str:
	if language == "ko" and "Korean" in names:
		return names["Korean"][1:-1] + " 이모티콘"
	if language == "ja" and "Japanese" in names:
		return names["Japanese"][1:-1] + " スタンプ"
	alias = names["English"][1:-1]
	return _WORDS.get(alias, re.sub(r"([a-z])([0-9])", r"\1 \2", alias)) + " emoticon"


@dataclass(frozen=True)
class Catalog:
	"""Read once by the worker; share only the completed, read-only lookup table."""

	aliases: Mapping[str, str]

	@classmethod
	def parse(cls, data: bytes, language: str) -> Catalog:
		# Only the small installed UTF-8 catalog. Exclude alternate encodings,
		# DTDs and entity declarations before ElementTree sees the input.
		if len(data) > _LIMIT or b"<!" in data or b"\x00" in data:
			raise ValueError("Invalid emoticon catalog")
		root = ET.fromstring(data.decode("utf-8-sig"))
		if root.tag.rsplit("}", 1)[-1] != "EmoticonInfoModel":
			raise ValueError("Unexpected catalog type")
		locale = language.lower().replace("-", "_").partition("_")[0]
		aliases: dict[str, str] = {}
		codes: set[int] = set()
		for item in root.findall("{*}Items/{*}EmoticonInfo"):
			code = item.findtext("{*}CodeNum", "")
			if not re.fullmatch("[0-9]{3,5}", code) or int(code) in codes or len(codes) >= 512:
				raise ValueError("Ambiguous emoticon code")
			codes.add(int(code))
			names: dict[str, str] = {}
			for node in item:
				field = node.tag.rsplit("}", 1)[-1]
				if field not in _FIELDS:
					continue
				value = node.text or ""
				if field in names or len(node) or not _ALIAS.fullmatch(value):
					raise ValueError("Invalid emoticon alias")
				names[field] = value
			if "English" not in names or not names["English"][1:-1].isascii():
				raise ValueError("Missing English alias")
			label = _label(names, locale)
			for token in set(names.values()):
				if token in aliases:
					raise ValueError("Conflicting aliases")
				aliases[token] = label
		return cls(MappingProxyType(aliases))

	def _sequence(self, body: str) -> str | None:
		if not body.startswith("(") or len(body) > 1024:
			return None
		words: list[str] = []
		pos = 0
		for match in _ALIAS.finditer(body):
			if body[pos : match.start()].strip() or len(words) >= 32:
				return None
			label = self.aliases.get(match[0])
			if not label:
				return None
			words.append(label)
			pos = match.end()
		return ", ".join(words) if words and pos == len(body) else None

	def item(self, name: str, hints: tuple[str, ...] = ()) -> str:
		"""Only exact aliases count. Never treat a UIA row ID or selection index as an item code."""
		body = name.strip()
		primary = self.aliases.get(body)
		if not primary and body and body not in _GENERIC:
			return name
		labels = {self.aliases[t.strip()] for t in hints if len(t) <= 64 and t.strip() in self.aliases}
		if primary:
			labels.add(primary)
		return next(iter(labels)) if len(labels) == 1 else name

	def possible_item(self, name: str) -> bool:
		return len(name) <= 64 and (not name or name.strip() in _GENERIC or name.strip() in self.aliases)

	def message(self, text: str, hints: tuple[str, ...] = ()) -> str:
		span = message_body(text)
		if span is None:
			return text
		start, end = span
		body = text[start:end]
		label = self.item(body, hints) if body in _GENERIC or body in self.aliases else self._sequence(body)
		if not label or label == body:
			return text
		return text[:start] + label + text[end:]


def generic_message(text: str) -> bool:
	span = message_body(text)
	return span is not None and text[span[0] : span[1]] in _GENERIC


EMPTY = Catalog(MappingProxyType({}))


def load_catalog(base: Path | None, language: str) -> Catalog:
	if base is None or str(base).startswith(("\\\\", "//")):
		return EMPTY
	try:
		path = base / "resource" / "basic_emoticon" / "EmoticonInfoModel.xml"
		if path.is_symlink() or not path.is_file():
			return EMPTY
		with path.open("rb") as source:
			return Catalog.parse(source.read(_LIMIT + 1), language)
	except (OSError, ValueError, ET.ParseError):
		return EMPTY
