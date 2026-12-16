"""FastAPI enterprise server for DocTable-FDE workbench and API."""
from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse, Response
from pydantic import BaseModel, Field

from app.engine import DocTableEngine

STATIC_DIR = Path(__file__).resolve().parent / 'static'
_engine: DocTableEngine | None = None


def get_engine() -> DocTableEngine:
    global _engine
    if _engine is None:
        _engine = DocTableEngine(preload_demo=True)
    return _engine


@asynccontextmanager
async def lifespan(_app: FastAPI):
    eng = get_engine()
    try:
        eng.start_mcp()
    except Exception:
        # Graceful fail-closed degradation to in-process DuckDB verifier
        pass
    try:
        yield
    finally:
        eng.stop_mcp()


app = FastAPI(
    title='DocTable-FDE Enterprise Audit API',
    version='2.0.0',
    description='Permission-aware (RBAC) Document + Table Cross-Source Verification Agent with DuckDB MCP, PII Redaction, 3-State Evidence Gate, HITL Approval, and Hash-Chained Audit Ledger.',
    lifespan=lifespan,
)


class AuditRunRequest(BaseModel):
    role: Literal['finance', 'procurement', 'legal', 'employee'] = 'finance'
    include_llm_review: bool = True


class AskRequest(BaseModel):
    role: Literal['finance', 'procurement', 'legal', 'employee'] = 'finance'
    question: str = Field(..., min_length=2, max_length=1000)


class HitlRequest(BaseModel):
    role: Literal['finance', 'procurement', 'legal', 'employee'] = 'finance'
    decision: Literal['approved', 'rejected', 'pending']
    note: str = ''


@app.get('/', include_in_schema=False)
def index():
    return FileResponse(STATIC_DIR / 'index.html')


@app.get('/api/health')
def api_health():
    return get_engine().health()


@app.get('/api/bundles')
def api_list_bundles(role: str = Query('finance')):
    try:
        return {'role': role, 'bundles': get_engine().list_bundles(role)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@app.post('/api/bundles/upload')
async def api_upload_bundle(
    bundle_id: str = Form(...),
    title: str = Form(''),
    scope: str = Form('purchasing'),
    role: str = Form('finance'),
    files: list[UploadFile] = File(...),
):
    payloads: list[tuple[str, bytes, str]] = []
    for f in files:
        content = await f.read()
        if len(content) > 15 * 1024 * 1024:
            raise HTTPException(status_code=413, detail=f'File too large: {f.filename}')
        payloads.append((f.filename or 'upload.bin', content, scope))
    try:
        return get_engine().create_or_upload(bundle_id=bundle_id, title=title, files=payloads, role=role)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@app.post('/api/bundles/{bundle_id}/audit')
def api_run_audit(bundle_id: str, req: AuditRunRequest):
    try:
        return get_engine().run_bundle_audit(bundle_id, role=req.role, include_llm_review=req.include_llm_review)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@app.get('/api/bundles/{bundle_id}/findings')
def api_get_findings(bundle_id: str):
    try:
        b = get_engine()._require_bundle(bundle_id)
        return {'bundle_id': bundle_id, 'findings': [f.__dict__ for f in b.findings]}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None


@app.post('/api/bundles/{bundle_id}/findings/{finding_id}/hitl')
def api_hitl_decision(bundle_id: str, finding_id: str, req: HitlRequest):
    try:
        return get_engine().record_hitl_decision(bundle_id, finding_id, req.decision, req.note, req.role)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@app.post('/api/bundles/{bundle_id}/ask')
def api_ask(bundle_id: str, req: AskRequest):
    try:
        return get_engine().ask(bundle_id, role=req.role, question=req.question)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@app.get('/api/bundles/{bundle_id}/export/excel')
def api_export_excel(bundle_id: str, role: str = Query('finance')):
    try:
        data = get_engine().export_annotated_excel(bundle_id, role=role)
        return Response(
            content=data,
            media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            headers={'Content-Disposition': f'attachment; filename="{bundle_id}-{role}-audit.xlsx"'},
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@app.get('/api/bundles/{bundle_id}/export/markdown')
def api_export_md(bundle_id: str, role: str = Query('finance'), download: bool = False):
    try:
        md = get_engine().export_audit_markdown(bundle_id, role=role)
        if download:
            return PlainTextResponse(
                md,
                media_type='text/markdown; charset=utf-8',
                headers={'Content-Disposition': f'attachment; filename="{bundle_id}-{role}-report.md"'},
            )
        return {'bundle_id': bundle_id, 'markdown': md}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None


@app.get('/api/audit/ledger')
def api_ledger(limit: int = Query(100, ge=1, le=500)):
    eng = get_engine()
    return {
        'chain': eng.ledger.verify_chain(),
        'cost_by_role': eng.ledger.cost_by_role(),
        'events': list(reversed(eng.ledger.read_all(limit=limit))),
    }


@app.get('/api/evals')
def api_evals():
    return get_engine().eval_reports()
