"""Read-only numeric and policy verification tools, launched locally over MCP stdio."""
from __future__ import annotations

import re
from mcp.server.fastmcp import FastMCP

from ablation import RULE_SQL, rule_params, rule_tool, run_formula

server = FastMCP('doc-table-numeric-tools')

RULE_PRECONDITIONS = {
    'subtotal': (r'(?:subtotal|unit\s*price|quantity)', r'(?!)'),
    'cap': (r'(?:total|purchas|contractual|aggregate|limit|exceed)', r'(?:hotel|per\s*night|nightly|lodging|travel)'),
    'date': (r'(?:sign|signature|precede|predate|date)', r'(?!)'),
    'duplicate': (r'(?:unique|duplicate|identifier)', r'(?!)'),
    'travel': (r'(?:hotel|per\s*night|nightly|lodging|reimbursement|travel)', r'(?!)'),
    'currency': (r'(?:currency|settlement)', r'(?!)'),
}


def matching_rules_for_policy(policy: str) -> list[str]:
    text = policy or ''
    matched = []
    for name, (must_re, forbid_re) in RULE_PRECONDITIONS.items():
        if re.search(must_re, text, re.I) and not re.search(forbid_re, text, re.I):
            if rule_params(name, text) is not None:
                matched.append(name)
    return matched


def validate_rule_precondition(rule: str, policy: str) -> tuple[bool, str, list[str]]:
    applicable = matching_rules_for_policy(policy)
    if rule not in RULE_SQL:
        return False, f'Unknown rule "{rule}".', applicable
    if applicable and rule not in applicable:
        return (
            False,
            f'Rule "{rule}" violates domain precondition for this policy; applicable rules: {applicable}.',
            applicable,
        )
    if rule_params(rule, policy) is None:
        return False, f'Policy does not contain required parameters for rule "{rule}".', applicable
    return True, 'ok', applicable


@server.tool()
def evaluate_formula(expression: str, visible: dict[str, str], values: dict[str, tuple[str, float]]) -> dict:
    """Calculate a whitelisted arithmetic expression against visible cell values."""
    value, evidence = run_formula(expression, visible, values)
    return {'value': value, 'evidence': evidence}


@server.tool()
def evaluate_policy(rule: str, policy: str, rows: list[dict]) -> dict:
    """Run a fixed DuckDB policy query using workbook rows and an extracted clause."""
    return {'conflict': rule_tool(rule, policy, rows)}


@server.tool()
def evaluate_policy_guarded(rule: str, policy: str, rows: list[dict]) -> dict:
    """Run a fixed DuckDB policy query ONLY after passing deterministic rule-domain preconditions."""
    ok, reason, applicable = validate_rule_precondition(rule, policy)
    if not ok:
        return {'conflict': None, 'precondition_ok': False, 'reason': reason, 'applicable_rules': applicable}
    return {
        'conflict': rule_tool(rule, policy, rows),
        'precondition_ok': True,
        'reason': 'ok',
        'applicable_rules': applicable,
    }


if __name__ == '__main__':
    server.run(transport='stdio')
