"""
Selected code from Alibaba skill-up plugins/codex-skill-up/scripts/observer.py
at 4eac9f12eae1e8267d3c9e65a4ad24f97cc6806f, under Apache License 2.0.
REDACTION_RULES, redact and assign_observation_id are copied as-is.
The candidate case field generation is adapted to return structured data for
Weyra instead of serializing the upstream YAML and validating a Codex hook record.
See SKILL_UP_LICENSE.txt and THIRD_PARTY_NOTICES.md.
"""

import hashlib
import re
from typing import Any

REDACTION_RULES = (
    ("bearer_token", re.compile(r"\bbearer\s+[a-z0-9._~+/=-]{12,}", re.IGNORECASE)),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")),
    ("provider_key", re.compile(r"\b(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{12,}|AIza[A-Za-z0-9_-]{20,})\b")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")),
    (
        "secret_assignment",
        re.compile(
            r"\b(?:[A-Za-z_][A-Za-z0-9_]*_)?(?:api[_-]?key|token|secret|password|passwd|pwd)"
            r"\s*[:=]\s*(?:\"(?:\\.|[^\"\\\r\n])*\"|'(?:\\.|[^'\\\r\n])*'|[^\s,;'\"`]+)",
            re.IGNORECASE,
        ),
    ),
)


def redact(value: Any) -> tuple[str, list[str]]:
    text = "" if value is None else str(value)
    categories: set[str] = set()
    for name, pattern in REDACTION_RULES:
        if pattern.search(text):
            text = pattern.sub("[REDACTED]", text)
            categories.add(name)
    return text, sorted(categories)


def assign_observation_id(observation: dict[str, Any]) -> str:
    material = "\0".join(
        (
            observation["host"]["name"],
            observation["skill"]["name"],
            observation["skill"].get("version", ""),
            observation["attribution"]["method"],
            observation["input"]["text"],
            observation["outcome"]["status"],
            observation["outcome"].get("final_message", ""),
            observation["correlation"]["session_id"],
            observation["correlation"].get("turn_id", ""),
        )
    )
    return "obs_" + hashlib.sha256(material.encode()).hexdigest()[:24]


def candidate_case_fields(observation: dict[str, Any]) -> tuple[str, str, str]:
    """Return the upstream case ID, description and prompt for a Weyra draft."""
    skill_name = observation["skill"]["name"]
    base = re.sub(r"[^a-z0-9-]+", "-", skill_name.lower().replace("_", "-")).strip("-") or "skill"
    case_id = f"observed-{base}-{observation['id'].removeprefix('obs_')[:8]}"
    description = (
        f"Candidate regression case from local observation {observation['id']}. "
        "Review the prompt and add concrete expectations before relying on it as a release gate."
    )
    feedback = observation.get("feedback", {}).get("comment", "")
    if feedback:
        description += f" User feedback: {feedback}"
    return case_id, description, observation["input"]["text"]
