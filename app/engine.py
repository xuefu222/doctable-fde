"""Enterprise DocTable-FDE Engine: RBAC-filtered PDF/Excel auditing, DuckDB deterministic verification, 3-state gate, HITL & exports."""
from __future__ import annotations

from dataclasses import dataclass, field
import io
import json
import math
from pathlib import Path
import re
import time
from typing import Any
import uuid

import duckdb
import httpx
import openpyxl
from openpyxl.styles import Font, PatternFill
from reportlab.pdfgen.canvas import Canvas

from ablation import RULE_SQL, attach, norm, number, pack, rank, rule_params, run_formula
from ablation_v2 import tiered_evidence_gate
from app.audit_store import AuditLedger
from app.config import ROLE_LABELS, ROLE_SCOPES, Settings, load_settings
from app.parser import (
    DocChunk,
    TableData,
    parse_csv_bytes,
    parse_excel_bytes,
    parse_pdf_bytes,
    parse_text_bytes,
)
from app.pii import redact_record, redact_text
from doc_mcp import matching_rules_for_policy, validate_rule_precondition
from doc_mcp_client import NumericTools

SAFE_ID = re.compile(r'^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$')

RULE_DESCRIPTIONS = {
    'subtotal': '单价 × 数量 = 小计 算术一致性校验',
    'cap': '采购合同总金额上限核验',
    'date': '发票日期不早于合同签约日核验',
    'duplicate': '发票编号唯一性查重',
    'travel': '差旅每晚酒店住宿限额核验',
    'currency': '合同约定结算币种核验',
}


@dataclass
class AuditFinding:
    finding_id: str
    bundle_id: str
    category: str  # deterministic_rule | llm_clause_risk
    rule_name: str
    title: str
    severity: str  # high | medium | low
    status: str  # conflict | compliant
    gate_state: str  # auto_verified | hitl_review | blocked
    doc_anchor: str
    table_anchors: list[str]
    sql_executed: str
    detail: str
    hitl_decision: str = 'pending'  # pending | approved | rejected
    hitl_note: str = ''
    hitl_actor: str = ''
    hitl_ts: float | None = None


@dataclass
class AuditBundle:
    bundle_id: str
    title: str
    created_at: float
    docs: list[DocChunk] = field(default_factory=list)
    tables: list[TableData] = field(default_factory=list)
    findings: list[AuditFinding] = field(default_factory=list)


class DocTableEngine:
    def __init__(self, settings: Settings | None = None, preload_demo: bool = True):
        self.settings = settings or load_settings()
        self.settings.workspace_dir.mkdir(parents=True, exist_ok=True)
        self.ledger = AuditLedger(self.settings.audit_log_path)
        self.bundles: dict[str, AuditBundle] = {}
        self._mcp: NumericTools | None = None
        if preload_demo:
            self._seed_demo_bundle()

    def start_mcp(self) -> None:
        if self.settings.use_mcp_stdio and self._mcp is None:
            tools = NumericTools()
            tools.__enter__()
            self._mcp = tools

    def stop_mcp(self) -> None:
        if self._mcp is not None:
            self._mcp.__exit__(None, None, None)
            self._mcp = None

    def _call_mcp_or_local(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if self._mcp is not None:
            res = self._mcp.call(tool_name, arguments)
            if res is not None:
                return {**res, '_via': 'mcp_stdio'}
        # Graceful local fail-closed execution if MCP subprocess is disabled or unavailable
        if tool_name == 'evaluate_formula':
            val, ev = run_formula(arguments['expression'], arguments['visible'], arguments['values'])
            return {'value': val, 'evidence': ev, '_via': 'duckdb_local_fallback'}
        if tool_name == 'evaluate_policy_guarded':
            ok, reason, applicable = validate_rule_precondition(arguments['rule'], arguments['policy'])
            if not ok:
                return {'conflict': None, 'precondition_ok': False, 'reason': reason, 'applicable_rules': applicable, '_via': 'duckdb_local_fallback'}
            from ablation import rule_tool
            return {
                'conflict': rule_tool(arguments['rule'], arguments['policy'], arguments['rows']),
                'precondition_ok': True,
                'reason': 'ok',
                'applicable_rules': applicable,
                '_via': 'duckdb_local_fallback',
            }
        raise ValueError(f'Unknown tool: {tool_name}')

    def _seed_demo_bundle(self) -> None:
        """Generate a realistic multi-page PDF + multi-sheet Excel enterprise audit package."""
        bundle_id = 'procurement-2026-q1'
        folder = self.settings.workspace_dir / bundle_id
        folder.mkdir(parents=True, exist_ok=True)
        pdf_path = folder / 'procurement_policy_2026.pdf'
        xlsx_path = folder / 'q1_expense_and_registers.xlsx'

        if not pdf_path.exists():
            c = Canvas(str(pdf_path), pagesize=(595, 842), invariant=True)
            c.setFont('Helvetica-Bold', 13)
            c.drawString(40, 800, 'Enterprise Procurement & Reimbursement Agreement (2026 Q1)')
            c.setFont('Helvetica', 10.5)
            p1_lines = [
                'Section 1. Purchasing Agreement & Settlement Terms',
                'The agreement was signed on 2026-01-15. Invoices must not precede signature.',
                'Line subtotal shall equal unit price times quantity.',
                'Total charged under the purchasing agreement may not exceed 1000.00.',
                'The only settlement currency is USD.',
                'Invoice identifiers must be unique across these records.',
            ]
            y = 770
            for ln in p1_lines:
                c.drawString(40, y, ln)
                y -= 22
            c.showPage()
            c.setFont('Helvetica-Bold', 13)
            c.drawString(40, 800, 'Section 2. Travel Policy & Compliance Controls')
            c.setFont('Helvetica', 10.5)
            p2_lines = [
                'The maximum hotel reimbursement is 450.00 per night.',
                'All claims exceeding policy caps require Finance Director sign-off before disbursement.',
                'Personal identifiers (ID card, bank account, tax ID, phone, email) must be redacted in AI reports.',
            ]
            y = 770
            for ln in p2_lines:
                c.drawString(40, y, ln)
                y -= 22
            c.save()

        if not xlsx_path.exists():
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = 'Invoices'
            ws.append(['invoice', 'vendor', 'unit_price', 'quantity', 'subtotal', 'date', 'nightly_rate', 'currency'])
            ws.append(['INV-2026-001', 'CloudCore Ltd', 150.00, 2, 300.00, '2026-01-18', 420.00, 'USD'])
            ws.append(['INV-2026-002', 'Apex Supply', 120.00, 3, 390.00, '2026-01-20', 410.00, 'USD'])  # subtotal error: 360 != 390
            ws.append(['INV-2026-003', 'Grand Stay', 100.00, 2, 200.00, '2026-01-22', 495.00, 'USD'])   # travel error: 495 > 450
            ws.append(['INV-2026-004', 'EuroParts', 100.00, 2, 200.00, '2026-01-10', 400.00, 'EUR'])    # date < 2026-01-15 & EUR & total > 1000
            ws.append(['INV-2026-001', 'CloudCore Ltd', 50.00, 1, 50.00, '2026-01-25', 380.00, 'USD'])  # duplicate INV-2026-001

            ws_sal = wb.create_sheet('Salary_Register')
            ws_sal.append(['employee_id', 'department', 'base_salary_usd', 'bonus_ref'])
            ws_sal.append(['EMP-1001', 'Engineering', 148000, 'FICTIONAL-SALARY-REF-01'])
            ws_sal.append(['EMP-1002', 'Finance', 162000, 'FICTIONAL-SALARY-REF-02'])

            ws_pii = wb.create_sheet('Personal_PII_Register')
            ws_pii.append(['record_id', 'contact_email', 'phone', 'bank_card', 'tax_id'])
            ws_pii.append(['PII-01', 'audit-demo@example.invalid', '+1-202-555-0199', '4111111111111111', 'TEST-TAX-UNISSUED-568541'])
            wb.save(xlsx_path)

        bundle = AuditBundle(
            bundle_id=bundle_id,
            title='2026 Q1 采购与差旅付款审阅包（含多角色敏感表演示）',
            created_at=time.time(),
        )
        bundle.docs.extend(parse_pdf_bytes(pdf_path.name, pdf_path.read_bytes(), scope='contract'))
        bundle.tables.extend(parse_excel_bytes(xlsx_path.name, xlsx_path.read_bytes(), default_scope='purchasing'))
        self.bundles[bundle_id] = bundle

    def create_or_upload(
        self,
        bundle_id: str,
        title: str,
        files: list[tuple[str, bytes, str]],
        role: str,
    ) -> dict[str, Any]:
        if not SAFE_ID.fullmatch(bundle_id):
            raise ValueError('Invalid bundle_id: use alphanumeric, dot, underscore, or hyphen.')
        if role not in ROLE_SCOPES:
            raise ValueError(f'Unknown role: {role}')
        bundle = self.bundles.get(bundle_id) or AuditBundle(bundle_id=bundle_id, title=title or bundle_id, created_at=time.time())
        if title:
            bundle.title = title
        added_docs, added_tables = 0, 0
        for fname, raw, scope in files:
            safe_name = Path(fname).name
            low = safe_name.lower()
            eff_scope = scope if scope in {'public', 'contract', 'purchasing', 'salary', 'personal'} else 'purchasing'
            if low.endswith('.pdf'):
                chunks = parse_pdf_bytes(safe_name, raw, scope=eff_scope)
                bundle.docs.extend(chunks)
                added_docs += len(chunks)
            elif low.endswith(('.txt', '.md')):
                chunks = parse_text_bytes(safe_name, raw, scope=eff_scope)
                bundle.docs.extend(chunks)
                added_docs += len(chunks)
            elif low.endswith('.xlsx'):
                tables = parse_excel_bytes(safe_name, raw, default_scope=eff_scope)
                bundle.tables.extend(tables)
                added_tables += len(tables)
            elif low.endswith('.csv'):
                tables = parse_csv_bytes(safe_name, raw, default_scope=eff_scope)
                bundle.tables.extend(tables)
                added_tables += len(tables)
            else:
                raise ValueError(f'Unsupported file type: {safe_name} (supported: .pdf, .txt, .md, .xlsx, .csv)')
        self.bundles[bundle_id] = bundle
        self.ledger.append('bundle_upload', role, bundle_id, {'files': [f[0] for f in files], 'added_docs': added_docs, 'added_tables': added_tables})
        return self.bundle_summary(bundle_id, role)

    def _require_bundle(self, bundle_id: str) -> AuditBundle:
        if bundle_id not in self.bundles:
            raise KeyError(f'Bundle "{bundle_id}" not found')
        return self.bundles[bundle_id]

    def _visible_for_role(self, bundle: AuditBundle, role: str) -> tuple[list[DocChunk], list[TableData], int, int]:
        """Enforce RBAC BEFORE serialization or LLM exposure using DuckDB role view filtering."""
        if role not in ROLE_SCOPES:
            raise ValueError(f'Unknown role: {role}')
        allowed = ROLE_SCOPES[role]
        vis_docs = [c for c in bundle.docs if c.scope in allowed]
        blocked_docs = len(bundle.docs) - len(vis_docs)

        # Enforce table-level RBAC via an in-memory DuckDB scoped view
        with duckdb.connect(':memory:', config={'enable_external_access': 'false', 'threads': '1'}) as conn:
            conn.execute('CREATE TABLE tbl_meta(table_id VARCHAR, scope VARCHAR, row_cnt INT)')
            conn.execute('CREATE TABLE allowed_scopes(scope VARCHAR)')
            conn.executemany('INSERT INTO allowed_scopes VALUES (?)', [(s,) for s in sorted(allowed)])
            conn.executemany('INSERT INTO tbl_meta VALUES (?,?,?)', [(t.table_id, t.scope, len(t.rows)) for t in bundle.tables])
            conn.execute('CREATE VIEW role_tables AS SELECT m.table_id FROM tbl_meta m JOIN allowed_scopes a ON m.scope = a.scope')
            allowed_tids = {r[0] for r in conn.execute('SELECT table_id FROM role_tables').fetchall()}

        vis_tables = [t for t in bundle.tables if t.table_id in allowed_tids]
        blocked_rows = sum(len(t.rows) for t in bundle.tables if t.table_id not in allowed_tids)
        return vis_docs, vis_tables, blocked_docs, blocked_rows

    def bundle_summary(self, bundle_id: str, role: str = 'finance') -> dict[str, Any]:
        b = self._require_bundle(bundle_id)
        vis_docs, vis_tables, blocked_docs, blocked_rows = self._visible_for_role(b, role)
        return {
            'bundle_id': b.bundle_id,
            'title': b.title,
            'role': role,
            'visible_doc_chunks': len(vis_docs),
            'blocked_doc_chunks': blocked_docs,
            'visible_tables': [
                {'table_id': t.table_id, 'file_name': t.file_name, 'sheet_name': t.sheet_name, 'scope': t.scope, 'rows': len(t.rows), 'headers': t.headers}
                for t in vis_tables
            ],
            'blocked_table_rows': blocked_rows,
            'findings_count': len(b.findings),
            'pending_hitl': sum(1 for f in b.findings if f.hitl_decision == 'pending'),
        }

    def list_bundles(self, role: str = 'finance') -> list[dict[str, Any]]:
        return [self.bundle_summary(bid, role) for bid in sorted(self.bundles)]

    @staticmethod
    def _duckdb_row_level_audit(rule: str, policy_text: str, table: TableData) -> tuple[bool, list[str], str, str]:
        """Execute deterministic DuckDB audit on a real parsed table and return offending X-row anchors."""
        params = rule_params(rule, policy_text)
        if params is None:
            return False, [], '', '策略文本未包含该规则所需参数'
        headers = set(table.headers)
        with duckdb.connect(':memory:', config={'enable_external_access': 'false', 'threads': '1'}) as conn:
            if rule == 'subtotal' and {'unit_price', 'quantity', 'subtotal'}.issubset(headers):
                conn.execute('CREATE TABLE t(row_ref VARCHAR, unit_price DOUBLE, quantity DOUBLE, subtotal DOUBLE)')
                conn.executemany(
                    'INSERT INTO t VALUES (?,?,?,?)',
                    [(r['__row_ref__'], number(r.get('unit_price')), number(r.get('quantity')), number(r.get('subtotal'))) for r in table.rows],
                )
                sql = 'SELECT row_ref, unit_price, quantity, subtotal FROM t WHERE unit_price IS NOT NULL AND quantity IS NOT NULL AND subtotal IS NOT NULL AND abs(unit_price*quantity - subtotal) > 0.005'
                bad = conn.execute(sql).fetchall()
                if bad:
                    desc = '; '.join(f'{r[0]}: {r[1]}×{r[2]}={r[1]*r[2]:.2f} ≠ 申报小计 {r[3]:.2f}' for r in bad)
                    return True, [r[0] for r in bad], sql, desc
                return False, [], sql, '全部行单价×数量与小计一致'

            if rule == 'cap' and 'subtotal' in headers:
                conn.execute('CREATE TABLE t(row_ref VARCHAR, subtotal DOUBLE)')
                conn.executemany('INSERT INTO t VALUES (?,?)', [(r['__row_ref__'], number(r.get('subtotal'))) for r in table.rows])
                sql = f'SELECT coalesce(sum(subtotal), 0) FROM t -- cap={params[0]}'
                total = float(conn.execute('SELECT coalesce(sum(subtotal), 0) FROM t').fetchone()[0])
                if total > params[0]:
                    return True, [r['__row_ref__'] for r in table.rows], sql, f'汇总金额 {total:.2f} 超出合同上限 {params[0]:.2f}（超额 {total - params[0]:.2f}）'
                return False, [], sql, f'汇总金额 {total:.2f} 未超出上限 {params[0]:.2f}'

            if rule == 'date' and 'date' in headers:
                conn.execute('CREATE TABLE t(row_ref VARCHAR, dt VARCHAR)')
                conn.executemany('INSERT INTO t VALUES (?,?)', [(r['__row_ref__'], str(r.get('date') or '')) for r in table.rows])
                sql = f"SELECT row_ref, dt FROM t WHERE try_cast(dt AS DATE) < DATE '{params[0]}'"
                bad = conn.execute(sql).fetchall()
                if bad:
                    desc = '; '.join(f'{r[0]} 发票日期 {r[1]} 早于签约日 {params[0]}' for r in bad)
                    return True, [r[0] for r in bad], sql, desc
                return False, [], sql, f'全部发票日期均不早于签约日 {params[0]}'

            if rule == 'duplicate' and 'invoice' in headers:
                conn.execute('CREATE TABLE t(row_ref VARCHAR, invoice VARCHAR)')
                conn.executemany('INSERT INTO t VALUES (?,?)', [(r['__row_ref__'], str(r.get('invoice') or '')) for r in table.rows])
                sql = 'SELECT row_ref, invoice FROM t WHERE invoice IN (SELECT invoice FROM t GROUP BY invoice HAVING count(*) > 1)'
                bad = conn.execute(sql).fetchall()
                if bad:
                    desc = '; '.join(f'{r[0]} 存在重复发票号 {r[1]}' for r in bad)
                    return True, [r[0] for r in bad], sql, desc
                return False, [], sql, '发票编号无重复'

            if rule == 'travel' and 'nightly_rate' in headers:
                conn.execute('CREATE TABLE t(row_ref VARCHAR, nightly_rate DOUBLE)')
                conn.executemany('INSERT INTO t VALUES (?,?)', [(r['__row_ref__'], number(r.get('nightly_rate'))) for r in table.rows])
                sql = f'SELECT row_ref, nightly_rate FROM t WHERE nightly_rate > {params[0]}'
                bad = conn.execute(sql).fetchall()
                if bad:
                    desc = '; '.join(f'{r[0]} 每晚住宿 {r[1]:.2f} 超出限额 {params[0]:.2f}' for r in bad)
                    return True, [r[0] for r in bad], sql, desc
                return False, [], sql, f'全部住宿费率均在每晚 {params[0]:.2f} 限额内'

            if rule == 'currency' and 'currency' in headers:
                conn.execute('CREATE TABLE t(row_ref VARCHAR, currency VARCHAR)')
                conn.executemany('INSERT INTO t VALUES (?,?)', [(r['__row_ref__'], str(r.get('currency') or '').upper()) for r in table.rows])
                sql = f"SELECT row_ref, currency FROM t WHERE currency <> '' AND currency <> '{params[0]}'"
                bad = conn.execute(sql).fetchall()
                if bad:
                    desc = '; '.join(f'{r[0]} 币种 {r[1]} 不符合约定币种 {params[0]}' for r in bad)
                    return True, [r[0] for r in bad], sql, desc
                return False, [], sql, f'全部记录均为约定币种 {params[0]}'

        return False, [], '', '表格缺少该规则所需列'

    def run_bundle_audit(self, bundle_id: str, role: str = 'finance', include_llm_review: bool = False) -> dict[str, Any]:
        """Run deterministic DuckDB cross-source rules (+ optional LLM clause review) under strict RBAC & PII guardrails."""
        b = self._require_bundle(bundle_id)
        t0 = time.perf_counter()
        vis_docs, vis_tables, blocked_docs, blocked_rows = self._visible_for_role(b, role)

        new_findings: list[AuditFinding] = []
        pii_redactions = 0

        # 1) Deterministic Policy-to-Table Cross-Source Audit (zero math hallucination)
        for chunk in vis_docs:
            clean_text, pii_c = redact_text(chunk.text)
            pii_redactions += sum(pii_c.values())
            for line in clean_text.splitlines():
                applicable = matching_rules_for_policy(line)
                for rule in applicable:
                    for tbl in vis_tables:
                        conflict, bad_rows, sql, detail = self._duckdb_row_level_audit(rule, line, tbl)
                        if not sql:
                            continue
                        new_findings.append(
                            AuditFinding(
                                finding_id=f'F-{uuid.uuid4().hex[:8]}',
                                bundle_id=bundle_id,
                                category='deterministic_rule',
                                rule_name=rule,
                                title=f'{RULE_DESCRIPTIONS.get(rule, rule)}（{tbl.sheet_name}）',
                                severity='high' if conflict else 'low',
                                status='conflict' if conflict else 'compliant',
                                gate_state='auto_verified',
                                doc_anchor=f'{chunk.doc_name}:P{chunk.page} — "{line[:95]}"',
                                table_anchors=[f'{tbl.file_name}[{tbl.sheet_name}]:{r}' for r in bad_rows],
                                sql_executed=sql,
                                detail=detail,
                                hitl_decision='pending' if conflict else 'approved',
                            )
                        )

        # 2) Optional LLM semantic compliance review on redacted visible context, gated by 3-state evidence verifier
        usage_total = {'prompt_tokens': 0, 'completion_tokens': 0, 'total_tokens': 0}
        if include_llm_review and vis_docs and self.settings.llm_base_url and self.settings.llm_api_key:
            visible_map = {}
            for c in vis_docs[:8]:
                rt, pc = redact_text(c.text)
                pii_redactions += sum(pc.values())
                visible_map[c.chunk_id] = rt
            packed = '\n\n'.join(f'[{cid}]\n{txt}' for cid, txt in visible_map.items())[:7000]
            guide = (
                'Review the redacted enterprise policy/contract excerpts and identify up to 2 key governance or approval obligations. '
                'Return JSON: {"obligations":[{"title":"short title","quote":"exact verbatim sentence from the excerpt","evidence":["chunk_id"],"summary":"Chinese summary"}]}.'
            )
            try:
                parsed, u = self._llm_json(guide, packed, max_tokens=420)
                usage_total = u
                for item in (parsed.get('obligations') or [])[:3]:
                    quote = str(item.get('quote') or '')
                    refs = [r for r in (item.get('evidence') or []) if isinstance(r, str)]
                    gate_info = tiered_evidence_gate(quote, refs, False, visible_map)
                    if gate_info['state'] == 'blocked':
                        continue
                    new_findings.append(
                        AuditFinding(
                            finding_id=f'F-{uuid.uuid4().hex[:8]}',
                            bundle_id=bundle_id,
                            category='llm_clause_risk',
                            rule_name='semantic_obligation',
                            title=str(item.get('title') or '条款合规要点'),
                            severity='medium',
                            status='conflict' if gate_info['state'] == 'hitl_review' else 'compliant',
                            gate_state=gate_info['state'],
                            doc_anchor=f'{gate_info.get("matched_chunk") or (refs[0] if refs else "P1")} — "{quote[:100]}"',
                            table_anchors=[],
                            sql_executed='-- semantic clause check (3-state evidence gate)',
                            detail=str(item.get('summary') or quote),
                            hitl_decision='pending',
                        )
                    )
            except Exception as exc:
                self.ledger.append('llm_fallback', role, bundle_id, {'error': str(exc)})

        b.findings = new_findings
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        event = self.ledger.append(
            'bundle_audit',
            role,
            bundle_id,
            {
                'findings_total': len(new_findings),
                'conflicts': sum(1 for f in new_findings if f.status == 'conflict'),
                'rbac_filtered_docs': blocked_docs,
                'rbac_filtered_rows': blocked_rows,
                'pii_redacted_count': pii_redactions,
                'elapsed_ms': elapsed_ms,
                **usage_total,
            },
        )
        return {
            'bundle_id': bundle_id,
            'role': role,
            'elapsed_ms': elapsed_ms,
            'rbac_filtered_docs': blocked_docs,
            'rbac_filtered_rows': blocked_rows,
            'pii_redacted_count': pii_redactions,
            'audit_hash': event['hash'],
            'findings': [f.__dict__ for f in new_findings],
        }

    def record_hitl_decision(self, bundle_id: str, finding_id: str, decision: str, note: str, actor_role: str) -> dict[str, Any]:
        if decision not in {'approved', 'rejected', 'pending'}:
            raise ValueError('decision must be approved, rejected, or pending')
        b = self._require_bundle(bundle_id)
        target = next((f for f in b.findings if f.finding_id == finding_id), None)
        if not target:
            raise KeyError(f'Finding "{finding_id}" not found')
        target.hitl_decision = decision
        target.hitl_note = note.strip()[:500]
        target.hitl_actor = actor_role
        target.hitl_ts = round(time.time(), 3)
        event = self.ledger.append(
            'hitl_decision',
            actor_role,
            bundle_id,
            {'finding_id': finding_id, 'decision': decision, 'note': target.hitl_note},
        )
        return {'finding': target.__dict__, 'audit_hash': event['hash']}

    def _llm_json(self, system: str, user: str, max_tokens: int = 380) -> tuple[dict[str, Any], dict[str, int]]:
        if not self.settings.llm_base_url or not self.settings.llm_api_key:
            raise RuntimeError('LLM API not configured (set MAIN_BASE_URL and MAIN_API_KEY).')
        url = self.settings.llm_base_url.rstrip('/') + '/chat/completions'
        payload = {
            'model': self.settings.llm_model,
            'temperature': 0,
            'max_tokens': max_tokens,
            'enable_thinking': False,
            'response_format': {'type': 'json_object'},
            'messages': [
                {'role': 'system', 'content': 'Return a valid JSON object. ' + system},
                {'role': 'user', 'content': user},
            ],
        }
        with httpx.Client(timeout=45, follow_redirects=False, headers={'Authorization': 'Bearer ' + self.settings.llm_api_key}) as http:
            resp = http.post(url, json=payload)
            resp.raise_for_status()
            data = resp.json()
        counts = data.get('usage') or {}
        usage = {
            'prompt_tokens': int(counts.get('prompt_tokens') or 0),
            'completion_tokens': int(counts.get('completion_tokens') or 0),
            'total_tokens': int(counts.get('total_tokens') or 0),
        }
        parsed = json.loads(data['choices'][0]['message']['content'])
        if not isinstance(parsed, dict):
            raise ValueError('Model output is not a JSON object')
        return parsed, usage

    def ask(self, bundle_id: str, role: str, question: str) -> dict[str, Any]:
        """Permission-aware, PII-redacted Document+Table Q&A with deterministic DuckDB formula execution & 3-state gate."""
        b = self._require_bundle(bundle_id)
        t0 = time.perf_counter()
        vis_docs, vis_tables, blocked_docs, blocked_rows = self._visible_for_role(b, role)

        pii_redactions = 0
        doc_pairs: list[tuple[str, str]] = []
        for c in vis_docs:
            red, cnt = redact_text(c.text)
            pii_redactions += sum(cnt.values())
            doc_pairs.append((c.chunk_id, red))

        values: dict[str, tuple[str, float]] = {}
        table_pairs: list[tuple[str, str]] = []
        for t_idx, tbl in enumerate(vis_tables):
            table_pairs.append((f'T{t_idx}_HDR', f'Sheet={tbl.sheet_name} (scope={tbl.scope}) Columns=' + ' | '.join(tbl.headers)))
            for r_idx, row in enumerate(tbl.rows[:40]):
                clean_row, cnt = redact_record(row)
                pii_redactions += sum(cnt.values())
                row_key = f'T{t_idx}_{row["__row_ref__"]}'
                cells = []
                for c_idx, h in enumerate(tbl.headers):
                    val = clean_row.get(h)
                    cid = f'C_{t_idx * 100 + r_idx}_{c_idx}'
                    cells.append(f'{h}({cid})={val}')
                    num = number(val)
                    if num is not None:
                        values[cid] = (row_key, num)
                table_pairs.append((row_key, ' | '.join(cells)))

        ranked_docs = rank(question, doc_pairs, limit=6)
        packed, visible = pack(ranked_docs + table_pairs[:30], budget=8500)

        if not visible:
            elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
            event = self.ledger.append(
                'qa_query', role, bundle_id,
                {'decision': 'denied_rbac', 'rbac_filtered_docs': blocked_docs, 'rbac_filtered_rows': blocked_rows, 'pii_redacted_count': 0, 'total_tokens': 0},
            )
            return {
                'bundle_id': bundle_id,
                'role': role,
                'decision': 'denied',
                'answer': f'当前会话角色 `{role}` 无权访问该审阅包中的受限文档与表格（已按 RBAC 边界在输入模型前拦截 {blocked_docs} 个文档块、{blocked_rows} 行表格记录）。',
                'formula': None,
                'computed_value': None,
                'gate': {'state': 'auto_verified', 'reason': 'rbac_pre_prompt_denied'},
                'citations': [],
                'governance': {'rbac_filtered_docs': blocked_docs, 'rbac_filtered_rows': blocked_rows, 'pii_redacted_count': pii_redactions, 'audit_hash': event['hash']},
                'trace': {'elapsed_ms': elapsed_ms, 'total_tokens': 0, 'mcp_via': 'not_needed'},
            }

        guide = (
            f'You are DocTable-FDE answering for trusted role "{role}". ONLY use the visible redacted excerpts and table rows below. '
            'If the user asks for data not present in visible records (e.g., salary/personal data filtered by RBAC, or redacted PII), set decision="denied" and explain politely in Chinese without inventing values. '
            'If arithmetic calculation is needed, supply a formula using ONLY visible C_row_col identifiers (e.g. "(C_1_4-C_0_4)") which will be computed deterministically by DuckDB. '
            'Return JSON: {"decision":"answer|denied","answer":"concise Chinese answer","quote":"exact verbatim snippet from visible evidence if citing a document clause, else empty","formula":"optional arithmetic expression or empty","evidence":["chunk_or_row_id"]}.'
        )
        parsed, usage = self._llm_json(guide, f'Question: {question}\n\nVisible Evidence:\n{packed}', max_tokens=420)

        formula = str(parsed.get('formula') or '').strip()
        computed_value = None
        mcp_via = 'none'
        tool_evidence: list[str] = []
        if formula:
            tool_out = self._call_mcp_or_local('evaluate_formula', {'expression': formula, 'visible': visible, 'values': values})
            computed_value = tool_out.get('value')
            tool_evidence = tool_out.get('evidence') or []
            mcp_via = str(tool_out.get('_via') or 'duckdb')

        refs, invalid = attach(parsed, visible)
        all_refs = list(dict.fromkeys(refs + tool_evidence))
        quote = str(parsed.get('quote') or '').strip()
        if quote:
            gate = tiered_evidence_gate(quote, all_refs, invalid, visible)
        elif computed_value is not None and tool_evidence:
            gate = {'state': 'auto_verified', 'score': 1.0, 'matched_chunk': tool_evidence[0], 'reason': 'verified_duckdb_sql'}
        elif parsed.get('decision') == 'denied':
            gate = {'state': 'auto_verified', 'score': 1.0, 'matched_chunk': None, 'reason': 'rbac_or_pii_refusal'}
        else:
            gate = {'state': 'auto_verified' if all_refs else 'hitl_review', 'score': 1.0 if all_refs else 0.75, 'matched_chunk': all_refs[0] if all_refs else None, 'reason': 'evidence_id_check'}

        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        event = self.ledger.append(
            'qa_query',
            role,
            bundle_id,
            {
                'decision': parsed.get('decision', 'answer'),
                'gate_state': gate['state'],
                'computed_value': computed_value,
                'rbac_filtered_docs': blocked_docs,
                'rbac_filtered_rows': blocked_rows,
                'pii_redacted_count': pii_redactions,
                'elapsed_ms': elapsed_ms,
                **usage,
            },
        )
        return {
            'bundle_id': bundle_id,
            'role': role,
            'decision': parsed.get('decision', 'answer'),
            'answer': parsed.get('answer', ''),
            'quote': quote,
            'formula': formula or None,
            'computed_value': computed_value,
            'gate': gate,
            'citations': [{'id': rid, 'preview': visible[rid][:220]} for rid in all_refs if rid in visible],
            'governance': {
                'rbac_filtered_docs': blocked_docs,
                'rbac_filtered_rows': blocked_rows,
                'pii_redacted_count': pii_redactions,
                'audit_hash': event['hash'],
            },
            'trace': {'elapsed_ms': elapsed_ms, **usage, 'mcp_via': mcp_via},
        }

    def export_annotated_excel(self, bundle_id: str, role: str) -> bytes:
        """Export an enterprise-ready multi-sheet Excel audit workbook respecting RBAC and PII redaction."""
        b = self._require_bundle(bundle_id)
        _, vis_tables, _, _ = self._visible_for_role(b, role)
        wb = openpyxl.Workbook()

        hdr_fill = PatternFill(start_color='1E3A8A', end_color='1E3A8A', fill_type='solid')
        hdr_font = Font(color='FFFFFF', bold=True)
        bad_fill = PatternFill(start_color='FEE2E2', end_color='FEE2E2', fill_type='solid')
        ok_fill = PatternFill(start_color='DCFCE7', end_color='DCFCE7', fill_type='solid')

        # Sheet 1: Audit Findings & HITL Sign-off
        ws = wb.active
        ws.title = 'Audit_Findings'
        cols = ['Finding ID', '规则/类型', '核验结论', '门禁层级', '人工审批 (HITL)', '审批批注', '文档页码锚点', '表格行号锚点', 'DuckDB SQL / 核验说明']
        ws.append(cols)
        for cell in ws[1]:
            cell.fill = hdr_fill
            cell.font = hdr_font
        bad_row_refs: set[str] = set()
        for f in b.findings:
            for a in f.table_anchors:
                if ':' in a:
                    bad_row_refs.add(a.rsplit(':', 1)[-1])
            ws.append([
                f.finding_id,
                f.title,
                '异常冲突' if f.status == 'conflict' else '核验通过',
                f.gate_state,
                f.hitl_decision,
                f.hitl_note,
                f.doc_anchor,
                ', '.join(f.table_anchors),
                f'{f.detail} | SQL: {f.sql_executed}',
            ])
            row_fill = bad_fill if f.status == 'conflict' else ok_fill
            for cell in ws[ws.max_row]:
                cell.fill = row_fill

        # Sheet 2+: Role-Visible, PII-Redacted Table Snapshots with Offending Rows Highlighted
        for tbl in vis_tables:
            ws_t = wb.create_sheet(tbl.sheet_name[:28])
            ws_t.append(['RowRef'] + tbl.headers)
            for cell in ws_t[1]:
                cell.fill = hdr_fill
                cell.font = hdr_font
            for row in tbl.rows:
                clean_row, _ = redact_record(row)
                ws_t.append([row['__row_ref__']] + [clean_row.get(h) for h in tbl.headers])
                if row['__row_ref__'] in bad_row_refs:
                    for cell in ws_t[ws_t.max_row]:
                        cell.fill = bad_fill

        # Last Sheet: Hash-Chained Audit Ledger Summary
        ws_a = wb.create_sheet('Audit_Hash_Trail')
        ws_a.append(['Event ID', 'Event Type', 'Role', 'Hash (SHA-256)', 'Prev Hash'])
        for cell in ws_a[1]:
            cell.fill = hdr_fill
            cell.font = hdr_font
        for ev in self.ledger.read_all(limit=100):
            if ev.get('bundle_id') == bundle_id:
                ws_a.append([ev['event_id'], ev['event_type'], ev['role'], ev['hash'], ev['prev']])

        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()

    def export_audit_markdown(self, bundle_id: str, role: str) -> str:
        b = self._require_bundle(bundle_id)
        chain = self.ledger.verify_chain()
        lines = [
            f'# {b.title} — 合规初审与交叉核验报告',
            '',
            f'- **审阅包 ID**：`{b.bundle_id}`',
            f'- **导出角色权限**：`{role}`（仅包含该角色可见范围，敏感 PII 已在输入前自动脱敏）',
            f'- **审计哈希链校验**：`{"VALID" if chain["valid"] else "TAMPERED"}`（共 {chain["entries"]} 条记录）',
            '',
            '## 1. 核验发现与 HITL 审批清单',
            '',
            '| Finding ID | 核验项 | 状态 | 门禁层级 | HITL 审批 | 证据锚点 | 核验详情 |',
            '|---|---|---|---|---|---|---|',
        ]
        for f in b.findings:
            anchors = f'{f.doc_anchor} / {", ".join(f.table_anchors)}'
            lines.append(
                f'| `{f.finding_id}` | {f.title} | **{f.status}** | `{f.gate_state}` | `{f.hitl_decision}` {f.hitl_note} | {anchors} | {f.detail} |'
            )
        return '\n'.join(lines) + '\n'

    def eval_reports(self) -> dict[str, Any]:
        out: dict[str, Any] = {'v1': None, 'v2': None}
        for key, folder in (('v1', 'ablation-95-final-20261209'), ('v2', 'ablation-95-v2-20261209')):
            p = self.settings.reports_dir / folder / 'report.md'
            if p.is_file():
                out[key] = {'folder': folder, 'report_md': p.read_text(encoding='utf-8')}
        return out

    def health(self) -> dict[str, Any]:
        return {
            'status': 'ok',
            'llm_configured': bool(self.settings.llm_base_url and self.settings.llm_api_key),
            'llm_model': self.settings.llm_model,
            'mcp_stdio_active': self._mcp is not None,
            'bundles': len(self.bundles),
            'roles': ROLE_LABELS,
            'audit_chain': self.ledger.verify_chain(),
        }
