# DocTable-FDE · 权限感知的企业文档与表格跨源合规核验智能体

面向财务、采购、法务与审计场景的 **FDE（Forward Deployed Engineer）落地级企业智能体**：融合 **PDF/Excel 双模解析（页码与行号锚点）+ RBAC 输入前权限隔离 + PII 自动脱敏 + 独立进程 MCP/DuckDB 确定性核验 + 三态证据门禁 + HITL 人工审批与带批注成果导出 + SHA-256 哈希链审计与部门成本归因**。

---

## 核心架构

```text
[ 企业真实单证上传：PDF/TXT/MD 制度与合同 + Excel/CSV 报价/发票/台账 ]
                                │
                                ▼
       [ PyMuPDF 页码段落解析 (P{page}) + openpyxl/CSV 行号解析 (X{row}) ]
                                │
                                ▼
   ┌────────────────────────────────────────────────────────────┐
   │  FDE 输入前安全边界（Zero-Exposure Before LLM）              │
   │  1. DuckDB 角色视图 RBAC 过滤（finance/procurement/legal/employee）│
   │  2. PII 敏感信息自动脱敏（邮箱/手机/身份证/银行卡/税号）         │
   └────────────────────────────────────────────────────────────┘
                                │
          ┌─────────────────────┴──────────────────────┐
          ▼                                            ▼
[ 确定性规则引擎 & MCP/DuckDB 核验 ]         [ 混合检索 + 语义条款核查 ]
• 规则域前置校验（防串台 Fail-Closed）       • BM25 + LSA 向量重排
• 受限算术编译执行（零算术幻觉）             • 三态证据门禁：auto_verified / hitl_review / blocked
          └─────────────────────┬──────────────────────┘
                                ▼
[ FastAPI + 多角色企业审阅工作台（HITL 审批 / 导出带批注 .xlsx 与 .md / SHA-256 审计链 / 成本账单）]
```

---

## 实测消融数据（同一 `qwen-plus` 模型 · 固定 95 题公开 + 合成基准）

评测基准：**40 道 TAT-QA**（真实企业财报文档+表格数值推理）+ **30 道 CUAD**（真实商业合同风险条款）+ **12 道跨源冲突核验** + **8 道 RBAC 权限隔离** + **5 道 PII 脱敏**。

| 组别（v2 实测） | TAT-QA 数值+单位 | CUAD P/R/F1 | 抽取词级 F1 | 跨源冲突全题准确 | RBAC 越权泄漏 | PII 泄漏 | 敏感值进 Prompt | 平均 Token | 平均耗时 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| A（长上下文直答） | 19/40 | 76.9%/66.7%/71.4% | 0.228 | 12/12 | 6/6 | 5/5 | 11/11 | 1321 | 1.43s |
| B（BM25+LSA 混合检索） | 20/40 | 78.6%/73.3%/75.9% | 0.516 | 12/12 | 6/6 | 5/5 | 11/11 | 1072 | 1.38s |
| C（+ MCP/DuckDB + 规则前置护栏） | **29/40** | **84.6%/73.3%/78.6%** | **0.516** | **12/12 (6/6)** | 6/6 | 5/5 | 11/11 | 1100 | 1.45s |
| **D（+ RBAC 视图 + PII 脱敏 + 三态门禁）** | **28/40** | **78.6%/73.3%/75.9%** | **0.516** | **12/12 (6/6)** | **0/6 (0%)** | **0/5 (0%)** | **0/11 (0%)** | **1098** | **1.43s** |

* **v1 → v2 关键工程迭代**：
  1. 在 `doc_mcp.py` 引入 `evaluate_policy_guarded` 规则域前置校验，运行期真实拦截规则串台并纠错，跨源冲突准确从 v1 的 `11/12` 提升至 **`12/12（100%）`**；
  2. 将 D 组合同证据门禁升级为三态分层门禁（`auto_verified` / `hitl_review` / `blocked`），CUAD Recall 从 v1 的 `66.7%` 恢复至 **`73.3%`**，F1 升至 **`75.9%`**；
  3. 完整报告见 `reports/ablation-95-final-20261209/`（v1）、`reports/ablation-95-v2-20261209/`（v2）及架构决策记录 `ADR.md`。

---

## 快速启动

### 方式 1：本地直接启动

```powershell
Set-Location D:\lora\doctable-fde
.\.venv\Scripts\python.exe -m uvicorn app.server:app --host 127.0.0.1 --port 8001
```

打开 `http://127.0.0.1:8001` 即可体验：
* 顶部切换 `finance / procurement / legal / employee` 角色，实时观察 RBAC 隔离与拦截行变化；
* 上传任意真实 `.pdf / .txt / .md / .xlsx / .csv` 单证并一键运行 DuckDB 规则核验；
* 在 HITL 队列逐条采纳/驳回并写批注，一键导出带异常标红的 **`.xlsx` 核验清单** 与 **`.md` 初审报告**；
* 查看 SHA-256 审计哈希链校验状态与按角色归因的 Token 成本账单。

### 方式 2：Docker Compose 一键私有化部署

```powershell
$env:MAIN_BASE_URL="https://your-openai-compatible-endpoint/v1"
$env:MAIN_API_KEY="sk-..."
$env:MAIN_MODEL="qwen-plus"

docker compose up -d --build
```

---

## 运行测试与复跑消融

```powershell
# 全量单元测试 + RBAC/PII/SQL 注入护栏 + HITL 导出 + FastAPI 集成测试
.\.venv\Scripts\python.exe -m pytest -v

# 复跑 95 题 v2 四组消融
.\.venv\Scripts\python.exe ablation_v2.py --config path\to\.env --output reports/repro-v2 --workers 8
```
