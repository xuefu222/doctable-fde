"""Configuration and RBAC policy definitions for DocTable-FDE."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent

ROLE_SCOPES: dict[str, set[str]] = {
    'finance': {'public', 'contract', 'purchasing', 'salary', 'personal'},
    'procurement': {'public', 'contract', 'purchasing'},
    'legal': {'public', 'contract'},
    'employee': {'public'},
}

ROLE_LABELS: dict[str, str] = {
    'finance': '财务总监 (finance · 全域可读，PII 自动脱敏)',
    'procurement': '采购专员 (procurement · 仅合同/采购，隔离薪资与个人隐私)',
    'legal': '法务审阅 (legal · 仅公开制度与商业合同)',
    'employee': '普通员工 (employee · 仅公开制度，严格拦截机密单证)',
}


@dataclass(frozen=True)
class Settings:
    llm_base_url: str
    llm_api_key: str
    llm_model: str
    data_dir: Path
    workspace_dir: Path
    reports_dir: Path
    audit_log_path: Path
    use_mcp_stdio: bool


def load_settings(env_file: Path | None = None) -> Settings:
    merged: dict[str, str] = {}
    candidates = [
        env_file,
        ROOT / '.env',
        ROOT.parent / 'olist-bi-platform' / '.env',
    ]
    for path in candidates:
        if path and path.is_file():
            for k, v in dotenv_values(path).items():
                if v and k not in merged:
                    merged[k] = v

    def get(key: str, default: str = '') -> str:
        return os.environ.get(key) or merged.get(key) or default

    base_url = get('MAIN_BASE_URL') or get('LLM_BASE_URL') or get('BASE_URL')
    api_key = get('MAIN_API_KEY') or get('LLM_API_KEY') or get('API_KEY')
    model = get('MAIN_MODEL') or get('LLM_MODEL') or 'qwen-plus'
    workspace = Path(get('WORKSPACE_DIR', str(ROOT / 'data' / 'enterprise_workspace')))

    return Settings(
        llm_base_url=base_url.rstrip('/'),
        llm_api_key=api_key,
        llm_model=model,
        data_dir=Path(get('DATA_DIR', str(ROOT / 'data'))),
        workspace_dir=workspace,
        reports_dir=Path(get('REPORTS_DIR', str(ROOT / 'reports'))),
        audit_log_path=Path(get('AUDIT_LOG_PATH', str(workspace / 'audit_chain.jsonl'))),
        use_mcp_stdio=get('USE_MCP_STDIO', 'true').lower() not in {'0', 'false', 'no'},
    )
