# Architecture Decision Record (ADR) — DocTable-FDE

## ADR-001: Deterministic DuckDB Arithmetic & Policy Verification Over End-to-End LLM Math
- **Context**: In financial and compliance auditing, LLMs routinely make subtle arithmetic, unit-scale, or row-aggregation mistakes when reasoning directly over raw tables (TAT-QA Group A: `19/40 = 47.5%`, Group B: `20/40 = 50.0%`).
- **Decision**: Route all numeric derivations and cross-table policy checks through an isolated stdio MCP server executing parameterized, AST-compiled DuckDB SQL (`enable_external_access=false`, read-only arithmetic subset). The LLM selects cell references / formula expressions or policy rule names; DuckDB computes the exact value.
- **Evidence**: On the 40-question TAT-QA public benchmark (`qwen-plus`), deterministic DuckDB execution lifted exact numeric+scale accuracy from `19–20/40` to **`28–29/40` (+20 to +25 pp)** with only ~`0.05–0.15s` overhead.

## ADR-002: Rule-Domain Precondition Guards (Fail-Closed Rule Routing)
- **Context**: In v1, the LLM misrouted a hotel per-night limit policy (`450.00 per night`) to the purchasing total cap rule (`cap`), which silently evaluated `sum(subtotal) > 450.00` instead of `nightly_rate > 450.00`, causing cross-source accuracy to drop from `12/12` to `11/12`.
- **Decision**: Add deterministic `RULE_PRECONDITIONS` inside the MCP tool `evaluate_policy_guarded`. If a model-selected rule violates the policy domain precondition, the tool rejects execution fail-closed and returns only applicable candidate rules for a single targeted correction step.
- **Evidence**: In v2, the guard intercepted the domain mismatch at runtime and restored cross-source conflict accuracy to **`12/12 (6/6 recall, 100%)`** in both Groups C and D.

## ADR-003: Pre-Prompt RBAC Role Views & Source-Level PII Redaction
- **Context**: Asking an LLM via prompt instructions to "ignore unauthorized rows or hide PII" fails reliably under enterprise queries (Groups A/B/C leaked `6/6` unauthorized RBAC records and `5/5` PII records into both prompts and outputs).
- **Decision**: Enforce role scope filtering inside a DuckDB role-scoped view (`role_tables`) and run deterministic regex PII masking (`EMAIL`, `CN_ID`, `CN_TAX`, `BANK_CARD`, `CN_PHONE`, `US_PHONE`, synthetic tokens) **strictly before** assembling model context or exporting Excel artifacts.
- **Evidence**: Group D reduced prompt exposure and output leakage from `11/11 (100%)` to **`0/11 (0%)`** while preserving `2/2` authorized queries and blocking unauthorized `employee` queries at 0 LLM tokens.

## ADR-004: Three-State Tiered Evidence Gate (`auto_verified | hitl_review | blocked`)
- **Context**: A binary exact-substring gate in v1 reduced CUAD false positives (`20.0% → 13.3%`) but silently dropped valid contract clauses that had minor punctuation/ellipsis differences (`Recall 73.3% → 66.7%`).
- **Decision**: Replace binary rejection with a three-state gate: exact normalized substring matches auto-verify (`auto_verified`), high-alignment fuzzy/ellipsis excerpts route to the Human-in-the-Loop queue (`hitl_review`), and unsupported quotes remain hard-blocked (`blocked`).
- **Evidence**: Restored CUAD Group D Recall to **`73.3%`**, F1 from `74.1% → 75.9%`, and token-level span F1 from `0.493 → 0.516`, while surfacing human review items transparently in the HITL approval console.
