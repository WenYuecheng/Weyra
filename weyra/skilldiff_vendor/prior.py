"""SkillDiff draft-only prompts, label validation and coverage counting.

Adapted under MIT from LitaoGuo/How-Self-Evolution-Reshapes-Skills
db2cdbde29e752ebc9cc81817f17400b64056c40, experiments/generate.py,
experiments/judge.py and experiments/model.py. Weyra owns model transport.
"""

import json
import re

DRAFT_COUNT = 10
DRAFT_LABELS = {"SAME", "DIFF", "ABSENT"}
OUTPUT_RULE = (
    "Output ONLY the resulting document, with no preamble, no commentary, and no "
    "code fence around the whole thing. Write it in the same language as the input."
)
WORD = re.compile(r"[A-Za-z0-9_\-./]+")
DRAFT_RULES = (
    "SAME means the candidate conveys the same content, including equivalent code. "
    "DIFF means it addresses the same point with different content. ABSENT means it "
    "does not address the point. Shared nouns, file names or numbers without the same "
    "content do not count as SAME."
)


def draft_prompt(topic: str, original: str) -> str:
    """Use the upstream topic-only prompt and original word-count budget."""
    length = f"Length: about {len(WORD.findall(original))} words.\n\n"
    return (
        f'On the topic "{topic}", write a skill document for an AI agent.\n\n'
        + length
        + OUTPUT_RULE
    )


def judge_prompt(items: list[dict], document: str) -> str:
    """Batch all expert items against one independent draft."""
    return (
        "Compare every original item below with the candidate skill document.\n"
        + DRAFT_RULES
        + '\nReturn a JSON array with one {"id": "...", "v": "..."} per item.\n'
        + "ORIGINAL ITEMS\n"
        + json.dumps(items, ensure_ascii=False)
        + "\nCANDIDATE DOCUMENT\n"
        + document
    )


def draft_labels(text: str, items: list[dict]) -> dict[str, str]:
    """Validate the official array format and every expected ID before counting."""
    if text.startswith("```") and text.endswith("```"):
        text = text[3:-3].strip()
        first_line, newline, payload = text.partition("\n")
        if newline and re.fullmatch(r"[\w+-]+", first_line.strip()):
            text = payload
    verdicts = json.loads(text)
    if not isinstance(verdicts, list) or len(verdicts) != len(items):
        raise ValueError("Incomplete SkillDiff judgments")
    if any(
        not isinstance(entry, dict)
        or not isinstance(entry.get("id"), str)
        or not isinstance(entry.get("v"), str)
        or entry["v"] not in DRAFT_LABELS
        for entry in verdicts
    ):
        raise ValueError("Invalid SkillDiff judgments")
    labels = {entry["id"]: entry["v"] for entry in verdicts}
    if set(labels) != {item["id"] for item in items}:
        raise ValueError("Invalid SkillDiff judgment IDs")
    return labels


def prior_counts(drafts: list[dict[str, str]], items: list[dict]) -> dict[str, int]:
    """Count only SAME across the ten validated prior samples."""
    if len(drafts) != DRAFT_COUNT:
        raise ValueError("SkillDiff requires ten complete verdicts")
    return {item["id"]: sum(draft[item["id"]] == "SAME" for draft in drafts) for item in items}
