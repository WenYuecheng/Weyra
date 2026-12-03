"""Mark 0/10 prior-coverage body items in the original skill with **[FOCUS]**.

Adapted from `LitaoGuo/How-Self-Evolution-Reshapes-Skills` (`experiments/skilldiff.py`,
MIT License) at commit `db2cdbde29e752ebc9cc81817f17400b64056c40` (CLI omitted; Weyra adds idempotent annotation).
"""

import re

from .items import split_document, split_items

MARK = "**[FOCUS]**"
NOTE = (
    "> **Items marked `[FOCUS]`.** Pay particular attention to the items marked `[FOCUS]` below. "
    "When you plan the corresponding steps, carry their specific procedures, tools, parameters, "
    "conditions, and exceptions into your plan as written, instead of simplifying them to a "
    "generic approach."
)
BODY_TYPES = {"list entry", "paragraph", "code block", "table"}
LIST = re.compile(r"^(\s*(?:>\s*)*)([-*+]|\d+[.)])(\s+)(\[[ xX]\]\s+)?")


def mark(original, items, coverage, *, include_note=True):
    newline = "\r\n" if "\r\n" in original else "\n"
    front, body = split_document(original)
    first = re.search(r"\S", body)
    position = len(front) + (first.start() if first else 0)
    title = re.match(r"#[ \t]+[^\r\n]*(?:\r?\n|$)", original[position:])
    if title:
        position += title.end()
    edits = [(position, newline + NOTE + newline + newline)] if include_note else []
    for item in items:
        if item["type"] not in BODY_TYPES or coverage.get(item["id"], 0) != 0:
            continue
        position = item["start"]
        if original[position:item["end"]] != item["text"]:
            raise ValueError(f"Original item {item['id']} no longer matches.")
        marker = LIST.match(item["text"]) if item["type"] == "list entry" else None
        if marker:
            edits.append((position + marker.end(), MARK + " "))
        else:
            indentation = re.match(r"[ \t]*", item["text"]).group()
            edits.append((position, indentation + MARK + newline + newline))
    # Insert only. Removing these insertions recovers the original bytes.
    result = original
    for position, text in reversed(sorted(edits, key=lambda edit: edit[0])):
        result = result[:position] + text + result[position:]
    return result


def marked_items(items):
    """Associate existing inline and standalone markers with their body items."""
    protected = {}
    pending = False
    for item in items:
        text = item["text"].rstrip("\r\n")
        if item["type"] == "paragraph" and text.strip() == MARK:
            pending = True
            continue
        if item["type"] in BODY_TYPES:
            marker = LIST.match(text) if item["type"] == "list entry" else None
            if marker and text[marker.end():].startswith(MARK + " "):
                protected[item["id"]] = text[:marker.end()] + text[marker.end() + len(MARK) + 1:]
            elif pending:
                protected[item["id"]] = text
            elif MARK in text:
                cleaned = " ".join(text.replace(MARK, "").split())
                if cleaned:
                    protected[item["id"]] = cleaned
        pending = False
    return protected


def mark_new_items(original, coverage):
    """Apply the upstream insertions only where a covered marker is absent."""
    items = split_items(original)
    existing = marked_items(items)
    pending = [
        item for item in items
        if item["type"] in BODY_TYPES and item["text"].strip() not in {MARK, NOTE}
        and item["id"] not in existing and coverage.get(item["id"]) == 0
    ]
    if not pending:
        return original
    return mark(original, pending, coverage, include_note=NOTE not in original.splitlines())
