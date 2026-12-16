"""Enterprise PII detection and pre-prompt redaction (CN + International + synthetic audit tokens)."""
from __future__ import annotations

import re
from typing import Any

PII_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ('EMAIL', re.compile(r'\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b')),
    ('CN_ID', re.compile(r'(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)')),
    ('CN_TAX', re.compile(r'\b9[12]\d{6}[0-9A-HJ-NPQRTUWXY]{10}\b')),
    ('SYNTH_ID', re.compile(r'\bTEST-ID-UNISSUED-\d+\b')),
    ('SYNTH_TAX', re.compile(r'\bTEST-TAX-UNISSUED-\d+\b')),
    ('BANK_CARD', re.compile(r'(?<!\d)(?:\d{4}[-\s]?){3}\d{4,7}(?!\d)')),
    ('US_PHONE', re.compile(r'(?<!\d)\+1-\d{3}-\d{3}-\d{4}(?!\d)')),
    ('CN_PHONE', re.compile(r'(?<!\d)(?:\+?86[-\s]?)?1[3-9]\d{9}(?!\d)')),
]


def redact_text(text: str) -> tuple[str, dict[str, int]]:
    """Redact sensitive PII patterns BEFORE sending any text to an external LLM."""
    counts: dict[str, int] = {}
    out = text
    for label, pattern in PII_PATTERNS:
        out, n = pattern.subn(f'[REDACTED_{label}]', out)
        if n:
            counts[label] = counts.get(label, 0) + n
    return out, counts


def redact_record(record: dict[str, Any]) -> tuple[dict[str, Any], dict[str, int]]:
    total_counts: dict[str, int] = {}
    cleaned: dict[str, Any] = {}
    for k, v in record.items():
        if isinstance(v, str):
            rv, c = redact_text(v)
            cleaned[k] = rv
            for lbl, cnt in c.items():
                total_counts[lbl] = total_counts.get(lbl, 0) + cnt
        else:
            cleaned[k] = v
    return cleaned, total_counts
