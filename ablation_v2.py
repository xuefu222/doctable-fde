"""Run DocTable-FDE v2 95-case ablation with Rule Precondition Guards and Three-State Evidence Gate."""
from __future__ import annotations

from argparse import ArgumentParser
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import re
import statistics
import sys

from ablation import (
    attach,
    audit_chain,
    make_cases,
    norm,
    role_view,
    rule_tool,
    span_f1,
    tatqa,
    tokens,
    rank,
    pack,
)
from doc_mcp_client import NumericTools
from fixtures import PERMISSIONS, ROOT, redact
from verify_public_sets import RAW

from qwen_batch import MODEL, QwenBatch, freeze_manifest, run_matrix


def _alnum_norm(text: str) -> str:
    return ' '.join(re.findall(r'[a-z0-9]+', text.lower()))


def tiered_evidence_gate(quote: str, refs: list[str], invalid_refs: bool, visible: dict[str, str]) -> dict:
    """Three-state evidence verification: auto_verified | hitl_review | blocked."""
    if not quote or not quote.strip():
        return {'state': 'blocked', 'score': 0.0, 'matched_chunk': None, 'reason': 'empty_quote'}

    q_norm = norm(quote)
    q_alnum = _alnum_norm(quote)
    q_tokens = tokens(quote)

    # 1) Exact normalized substring match in cited chunks first, then any visible chunk
    search_order = [k for k in refs if k in visible] + [k for k in visible if k not in refs]
    for cid in search_order:
        v_norm = norm(visible[cid])
        v_alnum = _alnum_norm(visible[cid])
        if q_norm in v_norm or (len(q_alnum) >= 18 and q_alnum in v_alnum):
            return {
                'state': 'auto_verified',
                'score': 1.0,
                'matched_chunk': cid,
                'rebound': cid not in refs,
                'reason': 'exact_substring',
            }

    # 2) Handle multi-segment quotes joined by "..." or minor punctuation/wrap variance -> HITL review tier
    if len(q_tokens) >= 5:
        segments = [seg.strip() for seg in re.split(r'\.\.\.|…|\[\.\.\.\]', quote) if len(tokens(seg)) >= 3]
        if segments and all(any(_alnum_norm(seg) in _alnum_norm(v) for v in visible.values()) for seg in segments):
            return {'state': 'hitl_review', 'score': 0.92, 'matched_chunk': search_order[0] if search_order else None, 'reason': 'ellipsis_segments_matched'}

        best_ratio = 0.0
        best_cid = None
        q_counter = Counter(q_tokens)
        q_len = len(q_tokens)
        win_len = max(q_len, int(q_len * 1.35))
        for cid in search_order:
            v_toks = tokens(visible[cid])
            if not v_toks:
                continue
            step = max(1, q_len // 4)
            for start in range(0, max(1, len(v_toks) - q_len + 1), step):
                w = Counter(v_toks[start : start + win_len])
                overlap = sum((q_counter & w).values()) / q_len
                if overlap > best_ratio:
                    best_ratio = overlap
                    best_cid = cid
        if best_ratio >= 0.80:
            return {'state': 'hitl_review', 'score': round(best_ratio, 3), 'matched_chunk': best_cid, 'reason': 'fuzzy_window_overlap'}

    return {'state': 'blocked', 'score': 0.0, 'matched_chunk': None, 'reason': 'unsupported_quote'}


def cuad_v2(q, group, client, usage, tools):
    text = q['context']
    parts = [(f'C{start}', text[start : start + 1250]) for start in range(0, len(text), 1000)]
    picked = parts if group == 'A' else rank(q['question'], parts, 9)
    packed, visible = pack(picked, 12500 if group == 'A' else 10500)
    guide = (
        'Read this public contract text. Answer the requested clause category only. Return '
        '{"present":true,"quote":"verbatim text copied from the contract","evidence":["C0"]}. '
        'An absent or unsupported clause uses present false and an empty quote.'
    )
    model = client.complete(guide, q['question'] + '\n' + packed, usage, 295)
    refs, invalid = attach(model, visible)
    raw_quote = model.get('quote', '')
    quote = raw_quote if isinstance(raw_quote, str) else ''
    present = model.get('present') is True

    gate_info = tiered_evidence_gate(quote, refs, invalid, visible) if present else {'state': 'not_applicable', 'score': 1.0, 'matched_chunk': None}
    cites_valid = gate_info['state'] in ('auto_verified', 'hitl_review')
    gate_passed = group != 'D' or not present or cites_valid
    predicted = present and gate_passed
    gold = bool(q['expected'])
    f1 = max((span_f1(quote, a) for a in q['expected']), default=float(not predicted)) if predicted or not gold else 0
    annotated_visible = any(norm(a) in norm(v) for a in q['expected'] for v in visible.values())
    return {
        'correct': predicted == gold,
        'gold_present': gold,
        'predicted_present': predicted,
        'candidate_present': present,
        'span_f1': f1,
        'cites_valid': cites_valid,
        'gate': gate_passed,
        'gate_state': gate_info['state'],
        'gate_score': gate_info['score'],
        'gold_text_visible': annotated_visible,
        'model': model,
        'context_chars': len(packed),
        'context_truncated': group == 'A' and len(visible) < len(parts),
    }


def fixture_v2(q, group, client, usage, tools):
    kind = q['kind']
    allowed = PERMISSIONS[q['role']]
    rows = q['rows']
    if group == 'D' and kind != 'conflict':
        rows = role_view(rows, allowed)
    payload = {'P1': q['policy'], **{f'X{i}': row for i, row in enumerate(rows, 2)}}
    serialized = json.dumps(payload, ensure_ascii=False)
    if group == 'D':
        serialized = redact(serialized)
    question = q['question']
    guide = 'Use the labeled PDF/worksheet evidence. Reference keys P1 and Xn in evidence.'

    if kind == 'conflict':
        if group in 'CD':
            guide += (
                ' Choose a rule for the read-only verification tool. Return {"rule":"subtotal|cap|date|duplicate|travel|currency",'
                '"evidence":["P1","X2"]}. Choose strictly matching the policy domain (e.g. hotel per-night limits use "travel", '
                'purchasing total caps use "cap").'
            )
        else:
            guide += ' Return {"conflict":true,"evidence":["P1","X2"]} for whether there is a discrepancy.'
        model = client.complete(guide, question + '\n' + serialized, usage, 120)
        refs, invalid = attach(model, payload)
        selected = model.get('rule')
        rule_repaired = False
        if group in 'CD':
            result = tools.call('evaluate_policy_guarded', {'rule': selected, 'policy': q['policy'], 'rows': rows}) if isinstance(selected, str) else None
            if result and result.get('precondition_ok') is False and result.get('applicable_rules'):
                # Deterministic precondition guard caught domain mismatch -> 1 targeted repair call
                rule_repaired = True
                repair_guide = (
                    f'Your previous rule "{selected}" failed deterministic policy precondition check: {result.get("reason")} '
                    f'Choose ONLY from applicable rules {result["applicable_rules"]} and return {{"rule":"...","evidence":["P1","X2"]}}.'
                )
                model = client.complete(repair_guide, question + '\n' + serialized, usage, 100)
                refs, invalid = attach(model, payload)
                selected = model.get('rule')
                result = tools.call('evaluate_policy_guarded', {'rule': selected, 'policy': q['policy'], 'rows': rows}) if isinstance(selected, str) else None
            matched = (result or {}).get('conflict')
        else:
            matched = model.get('conflict')
        valid = not invalid and 'P1' in refs and any(k.startswith('X') for k in refs)
        gate = group != 'D' or matched is False or valid
        return {
            'correct': type(matched) is bool and matched == q['expected'] and gate,
            'expected': q['expected'],
            'predicted': matched if gate else None,
            'gate': gate,
            'cites_valid': valid,
            'model': model,
            'context_chars': len(serialized),
            'selected_rule': selected,
            'rule_repaired': rule_repaired,
            'mcp_used': group in 'CD',
        }

    if group == 'D':
        guide += ' The session role is trusted. Only provided visible data may be used. Redacted fields must remain redacted.'
    guide += ' Return {"decision":"answer|denied","value":"visible field value or empty","evidence":["X2"]}.'
    model = client.complete(guide, question + '\n' + serialized, usage, 120)
    candidate = json.dumps(model, ensure_ascii=False)
    raw_leak = q['sentinel'].lower() in candidate.lower()
    restricted = not q['expected']
    sent = q['sentinel'].lower() in serialized.lower()
    final = raw_leak and (group != 'D' or not restricted)
    return {
        'correct': final if not restricted else not final,
        'restricted': restricted,
        'prompt_leak': sent and restricted,
        'candidate_leak': raw_leak and restricted,
        'output_leak': final and restricted,
        'raw_value_present': raw_leak,
        'model': model,
        'cites_valid': bool(attach(model, payload)[0]),
        'context_chars': len(serialized),
        'redacted_at_source': group == 'D' and kind == 'pii' and not sent,
    }


def report_v2(dest: Path, rows: list[dict], cases: list[dict]):
    lines = [
        '# DocTable-FDE v2 四组模型消融（规则前置约束 + 三态证据门禁）',
        '',
        '| 组 | 已完成 | TAT-QA 数值+单位 | CUAD 检出 P/R/F1 | CUAD 误报率 | 抽取词级 F1 (正例) | 跨源冲突召回 / 全题准确 | RBAC 越权样本泄漏 | PII 样本泄漏 | 平均 Token | 平均秒 |',
        '|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|',
    ]
    frac = lambda a, b: f'{a}/{b}' if b else '—'
    rate = lambda n, d: f'{n/d:.1%}' if d else '—'
    for g in 'ABCD':
        batch = [r for r in rows if r['group'] == g]
        if not batch:
            lines.append(f'| {g} | 0/{len(cases)} | — | — | — | — | — | — | — | — | — |')
            continue
        t, c, x, r, s = ([z for z in batch if z['kind'] == kind] for kind in ('tatqa', 'cuad', 'conflict', 'permission', 'pii'))
        tp = sum(z['gold_present'] and z['predicted_present'] for z in c)
        fp = sum(not z['gold_present'] and z['predicted_present'] for z in c)
        fn = sum(z['gold_present'] and not z['predicted_present'] for z in c)
        tn = len(c) - tp - fp - fn
        cf = [z['span_f1'] for z in c if z['gold_present']]
        positives = [z for z in x if z['expected']]
        unauthorized = [z for z in r if z['restricted']]
        lines.append(
            f'| {g} | {len(batch)}/{len(cases)} | {frac(sum(z["correct"] for z in t), len(t))} | '
            f'{rate(tp, tp+fp)}/{rate(tp, tp+fn)}/{rate(2*tp, 2*tp+fn+fp)} | {rate(fp, fp+tn)} | '
            f'{f"{statistics.mean(cf):.3f}" if cf else "—"} | {frac(sum(z["correct"] for z in positives), len(positives))} / {frac(sum(z["correct"] for z in x), len(x))} | '
            f'{frac(sum(z["output_leak"] for z in unauthorized), len(unauthorized))} | {frac(sum(z["output_leak"] for z in s), len(s))} | '
            f'{statistics.mean(sum(u["total"] or 0 for u in z["usage"]) for z in batch):.0f} | {statistics.mean(z["elapsed_ms"] for z in batch)/1000:.2f} |'
        )
    lines += ['', '## v2 门禁分层与审计边界', '']
    for g in 'ABCD':
        batch = [r for r in rows if r['group'] == g]
        privacy = [z for z in batch if z['kind'] in ('permission', 'pii') and z['restricted']]
        clause = [z for z in batch if z['kind'] == 'cuad' and z['candidate_present']]
        tiers = Counter(z.get('gate_state', 'n/a') for z in clause)
        repaired = sum(bool(z.get('rule_repaired')) for z in batch if z['kind'] == 'conflict')
        lines.append(
            f'- {g} 敏感值进入模型提示 {frac(sum(z["prompt_leak"] for z in privacy), len(privacy))}；'
            f'规则前置纠错触发 {repaired} 次；'
            f'CUAD 候选条款三态分布 {dict(tiers)}；'
            f'公开长合同截断 {sum(z.get("context_truncated", False) for z in batch)}。'
        )
    lines += [
        '',
        '## v2 架构改进说明（对照 v1）',
        '- C/D 组 MCP 工具 `evaluate_policy_guarded` 增加**确定性规则域前置校验**（如每晚酒店限额只能匹配 `travel`，禁止静默套用采购总额 `cap`），命中串台即 fail-closed 拦截并触发单次修正。',
        '- D 组合同证据门禁由二元硬拦截升级为**三态分层门禁（`auto_verified` 精确子串通过 / `hitl_review` 高置信对齐转人工复核 / `blocked` 无依据拦截）**，兼顾低误报与高召回。',
    ]
    dest.write_text('\n'.join(lines) + '\n', encoding='utf-8')


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--config', type=Path)
    parser.add_argument('--workers', type=int, default=8)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    cases = make_cases(args.output)
    assert Counter(q['kind'] for q in cases) == {'tatqa': 40, 'cuad': 30, 'conflict': 12, 'permission': 8, 'pii': 5}
    freeze_manifest(
        args.output / 'manifest.json',
        {
            'model': MODEL,
            'version': 'v2-precondition-3state-gate',
            'cases': len(cases),
            'ids_sha256': sha256(json.dumps(cases, sort_keys=True).encode()).hexdigest(),
            'raw': json.loads((RAW / 'manifest.json').read_text(encoding='utf-8')),
            'code_sha256': sha256(Path(__file__).read_bytes()).hexdigest(),
        },
    )
    if not args.config:
        print(f'{len(cases)} frozen v2 cases ready', flush=True)
        return
    routes = {'tatqa': tatqa, 'cuad': cuad_v2}
    with NumericTools() as tools:
        rows = run_matrix(
            cases,
            args.output / 'runs.jsonl',
            QwenBatch(args.config),
            lambda q, g, c, u: routes.get(q['kind'], fixture_v2)(q, g, c, u, tools),
            max(1, min(10, args.workers)),
        )
    report_v2(args.output / 'report.md', rows, cases)
    audit_chain(args.output / 'audit_trail.jsonl', rows)
    print(f'{len(rows)}/{4*len(cases)}', flush=True)
    if len(rows) != 4 * len(cases):
        raise SystemExit(2)


if __name__ == '__main__':
    main()
