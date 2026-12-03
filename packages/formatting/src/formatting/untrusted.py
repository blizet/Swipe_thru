"""Third-party text placed in a model prompt, unable to forge prompt structure.

A prompt marks third-party content with tags (``<evidence>``,
``<untrusted_source>``). Wrapping is not enough on its own: text that contains
``</evidence>`` closes the wrapper early, and whatever follows reads as the
prompt's own structure — a fake tool result, a fake operator note.

``neutralize_markup`` is the guarantee. It replaces every ``<`` that could
begin a tag (``<`` followed by ``!``, ``?``, a letter, or a ``/`` even after
spaces) with ``‹``
(U+2039), so no tag of any name can form inside the text. Ordinary text keeps
its meaning: ``x<5`` and ``a < b`` are untouched, and ``‹div›`` still reads as
what it was. ``wrap_untrusted`` adds a per-wake nonce to the tag name as defence
in depth: even a tag that somehow formed could not name the real closing tag.
"""
from __future__ import annotations

import re
import secrets
from typing import Any

# "<" that could open a tag, a comment/doctype or a PI (``<x``, ``<!``, ``<?``),
# or a closing tag even with spaces before the slash (``< /evidence>``) — a
# model may read that loosely as a close. ``a < b`` stays as written.
_TAG_START = re.compile(r"<(?=\s*/|[!?A-Za-z])")
NEUTRAL_LT = "‹"  # ‹
_ATTR_UNSAFE = re.compile(r'[^A-Za-z0-9 _.:/@+-]')
_NONCE = re.compile(r"[0-9a-f]{4,32}")


def neutralize_markup(text: Any) -> str:
    """``text`` with every tag-opening ``<`` replaced, so it cannot form a tag."""
    return _TAG_START.sub(NEUTRAL_LT, str(text if text is not None else ""))


def attr_value(value: Any, *, max_len: int = 80) -> str:
    """A value safe inside a double-quoted tag attribute (no quotes, no tags)."""
    return _ATTR_UNSAFE.sub("_", str(value if value is not None else ""))[:max_len]


def new_nonce() -> str:
    """A short random tag suffix, fresh per wake."""
    return secrets.token_hex(4)


def untrusted_tag(nonce: str = "") -> str:
    """The wrapper's tag name: ``untrusted_source`` plus the wake's nonce."""
    nonce = str(nonce or "").strip().lower()
    return f"untrusted_source_{nonce}" if _NONCE.fullmatch(nonce) else "untrusted_source"


def wrap_untrusted(kind: Any, body: Any, *, nonce: str = "", index: int | None = None) -> str:
    """``body`` inside an untrusted wrapper it cannot close or impersonate."""
    tag = untrusted_tag(nonce)
    attrs = f' kind="{attr_value(kind)}"'
    if index is not None:
        attrs += f' index="{int(index)}"'
    return f"<{tag}{attrs}>\n{neutralize_markup(body)}\n</{tag}>"
