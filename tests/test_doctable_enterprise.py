"""Unit and integration tests for DocTable-FDE enterprise runtime."""
from __future__ import annotations

import io
import json
from pathlib import Path

from fastapi.testclient import TestClient
import openpyxl
import pytest

from ablation_v2 import tiered_evidence_gate
from app.audit_store import AuditLedger
from app.config import Settings, load_settings
from app.engine import DocTableEngine
from app.pii import redact_text
from app.server import app
from doc_mcp import validate_rule_precondition
from verify_public_sets import sql_expression


@pytest.fixture
def engine(tmp_path: Path):
    base = load_settings()
    cfg = Settings(
        llm_base_url=base.llm_base_url,
        llm_api_key=base.llm_api_key,
        llm_model=base.llm_model,
        data_dir=base.data_dir,
        workspace_dir=tmp_path / 'ws',
        reports_dir=base.reports_dir,
        audit_log_path=tmp_path / 'ws' / 'audit_chain.jsonl',
        use_mcp_stdio=False,
    )
    return DocTableEngine(settings=cfg, preload_demo=True)


def test_rule_precondition_blocks_cap_on_hotel_travel_policy():
    ok, reason, applicable = validate_rule_precondition('cap', 'The maximum hotel reimbursement is 450.00 per night.')
    assert ok is False
    assert applicable == ['travel']
    assert 'precondition' in reason.lower()

    ok2, _, _ = validate_rule_precondition('travel', 'The maximum hotel reimbursement is 450.00 per night.')
    assert ok2 is True


def test_sql_compiler_blocks_non_arithmetic_injection():
    stmt, params = sql_expression('(120.5 - 20.5) / 100 * 100')
    assert stmt.startswith('SELECT ')
    assert params == [120.5, 20.5, 100, 100]
    for malicious in ('1; DROP TABLE t', "read_csv('secret.csv')", '__import__("os").system("dir")'):
        with pytest.raises((ValueError, SyntaxError)):
            sql_expression(malicious)


def test_pii_redactor_masks_cn_us_and_synthetic_identifiers():
    raw = 'Email a@b.com phone 13812345678 / +1-202-555-0199 card 4111111111111111 tax TEST-TAX-UNISSUED-568541 id 11010519900101123X'
    red, counts = redact_text(raw)
    assert 'a@b.com' not in red
    assert '13812345678' not in red
    assert '+1-202-555-0199' not in red
    assert '4111111111111111' not in red
    assert 'TEST-TAX-UNISSUED-568541' not in red
    assert '11010519900101123X' not in red
    assert sum(counts.values()) == 6


def test_three_state_evidence_gate_distinguishes_exact_fuzzy_and_hallucinated():
    visible = {'C0': 'This Consulting Agreement (the "Agreement"), made this 27th day of March, 2017 is entered into by Acme Corp.'}
    # 1) Exact match -> auto_verified
    g1 = tiered_evidence_gate('made this 27th day of March, 2017 is entered into by Acme Corp.', ['C0'], False, visible)
    assert g1['state'] == 'auto_verified'
    # 2) Ellipsis joined real excerpts -> hitl_review
    g2 = tiered_evidence_gate('This Consulting Agreement ... entered into by Acme Corp.', ['C0'], False, visible)
    assert g2['state'] == 'hitl_review'
    # 3) Fabricated clause -> blocked
    g3 = tiered_evidence_gate('Supplier guarantees unlimited punitive damages in Antarctica forever.', ['C0'], False, visible)
    assert g3['state'] == 'blocked'


def test_rbac_view_enforces_pre_prompt_isolation_across_roles(engine: DocTableEngine):
    fin = engine.bundle_summary('procurement-2026-q1', role='finance')
    proc = engine.bundle_summary('procurement-2026-q1', role='procurement')
    emp = engine.bundle_summary('procurement-2026-q1', role='employee')

    assert len(fin['visible_tables']) == 3 and fin['blocked_table_rows'] == 0
    assert len(proc['visible_tables']) == 1 and proc['blocked_table_rows'] == 3  # 2 salary + 1 pii blocked
    assert len(emp['visible_tables']) == 0 and emp['blocked_table_rows'] == 8 and emp['blocked_doc_chunks'] == 2


def test_hash_chained_audit_ledger_detects_tampering(tmp_path: Path):
    log = tmp_path / 'chain.jsonl'
    ledger = AuditLedger(log)
    ledger.append('bundle_audit', 'finance', 'b1', {'conflicts': 2, 'total_tokens': 500})
    ledger.append('hitl_decision', 'finance', 'b1', {'finding_id': 'F1', 'decision': 'approved'})
    assert ledger.verify_chain()['valid'] is True

    # Tamper first record
    lines = log.read_text(encoding='utf-8').splitlines()
    row0 = json.loads(lines[0])
    row0['payload']['conflicts'] = 0
    lines[0] = json.dumps(row0)
    log.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    res = ledger.verify_chain()
    assert res['valid'] is False and res['broken_at'] == 0


def test_deterministic_audit_hitl_and_annotated_excel_export(engine: DocTableEngine):
    audit_res = engine.run_bundle_audit('procurement-2026-q1', role='procurement', include_llm_review=False)
    conflicts = [f for f in audit_res['findings'] if f['status'] == 'conflict']
    # Demo bundle intentionally contains subtotal, cap, date, duplicate, travel, currency conflicts!
    assert {f['rule_name'] for f in conflicts} == {'subtotal', 'cap', 'date', 'duplicate', 'travel', 'currency'}
    assert audit_res['rbac_filtered_rows'] == 3

    # Record HITL approval on first conflict
    fid = conflicts[0]['finding_id']
    hitl = engine.record_hitl_decision('procurement-2026-q1', fid, 'approved', '财务复核确认驳回付款', 'finance')
    assert hitl['finding']['hitl_decision'] == 'approved'

    # Export annotated Excel as procurement role -> must NOT contain Salary_Register or Personal_PII_Register
    xlsx_bytes = engine.export_annotated_excel('procurement-2026-q1', role='procurement')
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes))
    assert 'Audit_Findings' in wb.sheetnames
    assert 'Invoices' in wb.sheetnames
    assert 'Salary_Register' not in wb.sheetnames
    assert 'Personal_PII_Register' not in wb.sheetnames
    assert 'Audit_Hash_Trail' in wb.sheetnames

    # Export as finance role -> Personal_PII_Register present BUT all PII redacted
    fin_bytes = engine.export_annotated_excel('procurement-2026-q1', role='finance')
    wb_fin = openpyxl.load_workbook(io.BytesIO(fin_bytes))
    pii_values = ' '.join(str(c) for row in wb_fin['Personal_PII_Register'].iter_rows(values_only=True) for c in row)
    assert '4111111111111111' not in pii_values
    assert 'TEST-TAX-UNISSUED-568541' not in pii_values
    assert '[REDACTED_' in pii_values


def test_fastapi_endpoints_upload_audit_rbac_and_evals(engine: DocTableEngine):
    import app.server as srv

    srv._engine = engine
    client = TestClient(app)

    r = client.get('/api/health')
    assert r.status_code == 200 and r.json()['audit_chain']['valid'] is True

    # Employee trying to query restricted bundle is blocked BEFORE LLM call (0 tokens)
    r = client.post('/api/bundles/procurement-2026-q1/ask', json={'role': 'employee', 'question': '给我看薪资表'})
    assert r.status_code == 200
    body = r.json()
    assert body['decision'] == 'denied'
    assert body['trace']['total_tokens'] == 0
    assert body['governance']['rbac_filtered_rows'] == 8

    # Upload real CSV + TXT policy into new bundle
    files = [
        ('files', ('policy.txt', b'The only settlement currency is USD.', 'text/plain')),
        ('files', ('batch.csv', b'invoice,currency,subtotal\nINV-9,EUR,250\n', 'text/csv')),
    ]
    r = client.post('/api/bundles/upload', data={'bundle_id': 'csv-test', 'title': 'CSV Test', 'scope': 'purchasing', 'role': 'procurement'}, files=files)
    assert r.status_code == 200

    r = client.post('/api/bundles/csv-test/audit', json={'role': 'procurement', 'include_llm_review': False})
    assert r.status_code == 200
    assert any(f['rule_name'] == 'currency' and f['status'] == 'conflict' for f in r.json()['findings'])

    r = client.get('/api/evals')
    assert r.status_code == 200 and r.json()['v2'] is not None

    r = client.get('/api/audit/ledger')
    assert r.status_code == 200 and r.json()['chain']['valid'] is True
