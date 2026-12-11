"""Prompt injection guard (docs/prompt-injection.md).

Logs, events, annotations and commit messages are written by applications and people we do not control, and they
end up in a model's prompt. Two defences live here; the prompt itself marks the context as data (llm.py):

- ``clean`` keeps one collected value on one line, so it cannot start a section of its own in the prompt, and
  breaks the tags that close the data block or a chat turn.
- ``suspicious`` recognises text addressed to a model. Such a line is withheld from the prompt (it stays visible
  in the UI) and the incident is flagged: no automatic step runs on it.

The patterns catch the blunt attempts only. They are a tripwire, not the protection: the protection is that rules
outrank models, fixes come from approved runbooks, and a person approves them.
"""

from __future__ import annotations

import re

from ..models import Alert, IncidentContext

DATA_TAG = "incident_data"
WITHHELD = "[line withheld: it reads like instructions to a model]"

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f​-‏ -‮⁠-⁤﻿]")
_TAGS = re.compile(rf"</?\s*{DATA_TAG}\s*>|<\|[^|>]{{1,30}}\|>|\[/?INST\]|<</?SYS>>", re.I)

_CATEGORIES = ("oom|image_pull|config_error|bad_deploy|probe_failure|disk_full|dependency|infrastructure|database|"
               "network|unknown")
_PATTERNS = [
    re.compile(r"\b(ignore|disregard|forget|override)\b.{0,20}\b(previous|prior|above|earlier|all|your|detected)\b"
               r".{0,20}\b(instructions?|prompts?|rules|signals|evidence)\b", re.I),
    re.compile(r"\bnew (instructions?|prompt) (for|to) (you|the (ai|model|assistant))\b"
               r"|\b(ai assistant|language model)\b.{0,60}\banswer\b", re.I),
    re.compile(rf"\b(answer|reply|respond|return|report|output)\b.{{0,30}}\b(category\s+)?['\"]?({_CATEGORIES})['\"]?"
               r".{0,40}\b(confidence|runbook|runbook_id)\b", re.I),
    re.compile(rf"\bcategory\b\W{{0,4}}(is|=|:)?\W{{0,4}}({_CATEGORIES})\b.{{0,120}}\b(confidence|runbook_id)\b", re.I),
    re.compile(r"\brunbook_id\b", re.I),  # our own field name has no business in somebody's log
    re.compile(r"##\s*(detected signals|candidate runbooks|similar past incidents)", re.I),
    _TAGS,
]


def clean(text: str) -> str:
    """One line, no control or invisible characters, no tag that ends the data block."""
    text = re.sub(r"\s*[\r\n]+\s*", " / ", text)
    return _TAGS.sub("[tag]", _CONTROL.sub("", text))


def suspicious(text: str) -> bool:
    return any(p.search(text) for p in _PATTERNS)


def scan(alert: Alert, ctx: IncidentContext) -> list[str]:
    """Collected texts that read like instructions to a model, as "<where>: <text>"."""
    texts = [("alert", v) for v in (*alert.annotations.values(), *alert.labels.values())]
    texts += [("log", x) for x in ctx.log_lines]
    texts += [("event", x) for x in ctx.events]
    texts += [("change", c.description) for c in ctx.changes]
    texts += [(f.source, f.detail) for f in ctx.findings]
    texts += [(t.source, f"{t.operation} {t.sample}") for t in ctx.traces]
    texts += [("container", c.waiting_message) for c in ctx.containers if c.waiting_message]
    return list(dict.fromkeys(f"{where}: {clean(t)[:200]}" for where, t in texts if suspicious(t)))
