"""
Shared word-boundary-safe keyword matching, used by both the Day 9 product
quality filter and the Day 18 ad copy compliance filter.

Plain substring containment (`keyword in text`) is the wrong primitive for
this: short or common keywords match inside unrelated words -- "apple"
inside "pineapple", "nike" inside "unikey" -- turning a real trademark/
compliance check into a source of false positives on completely unrelated
products. `\\b` word-boundary regex anchors on the whole matched phrase
(works the same for single-word and multi-word keywords like "louis
vuitton"), which is the identical fix already applied to
app/services/whatsapp_state_machine.py's reply classifier for the same
class of bug.
"""
from __future__ import annotations

import re


def find_matching_keyword(text: str, keywords: frozenset[str]) -> str | None:
    """Returns the first keyword that appears as a whole-word/phrase match in `text` (case-insensitive), else None."""
    lowered = text.lower()
    for keyword in keywords:
        if re.search(rf"\b{re.escape(keyword)}\b", lowered):
            return keyword
    return None
