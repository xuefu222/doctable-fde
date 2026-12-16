"""Tamper-evident hash-chained audit ledger, HITL review queue, and department token cost attribution."""
from __future__ import annotations

from collections import defaultdict
from hashlib import sha256
import json
from pathlib import Path
import threading
import time
from typing import Any
import uuid


class AuditLedger:
    """Append-only SHA-256 hash-chained JSONL ledger with tamper detection and cost attribution."""

    def __init__(self, log_path: Path):
        self.log_path = log_path
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._last_hash = self._recover_tail_hash()

    def _recover_tail_hash(self) -> str:
        if not self.log_path.is_file():
            return '0' * 64
        lines = [ln for ln in self.log_path.read_text(encoding='utf-8').splitlines() if ln.strip()]
        if not lines:
            return '0' * 64
        try:
            return str(json.loads(lines[-1]).get('hash', '0' * 64))
        except Exception:
            return '0' * 64

    def append(self, event_type: str, role: str, bundle_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            record = {
                'event_id': uuid.uuid4().hex[:12],
                'ts': round(time.time(), 3),
                'event_type': event_type,
                'role': role,
                'bundle_id': bundle_id,
                'payload': payload,
                'prev': self._last_hash,
            }
            digest = sha256(json.dumps(record, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()
            full = {**record, 'hash': digest}
            with self.log_path.open('a', encoding='utf-8') as f:
                f.write(json.dumps(full, ensure_ascii=False) + '\n')
            self._last_hash = digest
            return full

    def read_all(self, limit: int = 200) -> list[dict[str, Any]]:
        if not self.log_path.is_file():
            return []
        lines = [ln for ln in self.log_path.read_text(encoding='utf-8').splitlines() if ln.strip()]
        return [json.loads(ln) for ln in lines[-limit:]]

    def verify_chain(self) -> dict[str, Any]:
        if not self.log_path.is_file():
            return {'valid': True, 'entries': 0, 'broken_at': None}
        lines = [ln for ln in self.log_path.read_text(encoding='utf-8').splitlines() if ln.strip()]
        prev = '0' * 64
        for idx, raw in enumerate(lines):
            row = json.loads(raw)
            claimed = row.get('hash')
            body = {k: v for k, v in row.items() if k != 'hash'}
            expected = sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()
            if body.get('prev') != prev or claimed != expected:
                return {'valid': False, 'entries': len(lines), 'broken_at': idx}
            prev = claimed
        return {'valid': True, 'entries': len(lines), 'broken_at': None, 'head_hash': prev}

    def cost_by_role(self) -> dict[str, Any]:
        rows = self.read_all(limit=2000)
        summary: dict[str, dict[str, Any]] = defaultdict(
            lambda: {'requests': 0, 'prompt_tokens': 0, 'completion_tokens': 0, 'total_tokens': 0, 'est_cost_cny': 0.0, 'pii_redactions': 0, 'rbac_blocks': 0}
        )
        # Approximate qwen-plus reference pricing (CNY per 1K tokens: ~0.0008 input / ~0.002 output)
        for r in rows:
            role = r.get('role') or 'unknown'
            p = r.get('payload') or {}
            if r.get('event_type') in {'qa_query', 'bundle_audit'}:
                s = summary[role]
                s['requests'] += 1
                pt = int(p.get('prompt_tokens') or 0)
                ct = int(p.get('completion_tokens') or 0)
                tt = int(p.get('total_tokens') or (pt + ct))
                s['prompt_tokens'] += pt
                s['completion_tokens'] += ct
                s['total_tokens'] += tt
                s['est_cost_cny'] = round(s['est_cost_cny'] + pt * 0.0008 / 1000.0 + ct * 0.002 / 1000.0, 5)
                s['pii_redactions'] += int(p.get('pii_redacted_count') or 0)
                s['rbac_blocks'] += int(p.get('rbac_filtered_rows') or 0)
        return dict(summary)
