"""FastAPI server for Biofax-Agent with strict localhost CSP, SSE v2.0, and zero unhandled 500s."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from biofax_agent.schemas.errors import (
    AssumptionsMismatchError,
    AuditFailedError,
    ExportUnsupportedError,
    LiveRunBlockedError,
    PreflightRefusalError,
    RunConflictError,
)
from biofax_agent.service.project_service import ProjectService
from biofax_agent.service.run_manager import LiveConfig
from biofax_agent.service.sse_v2 import SSE_HEADERS

log = logging.getLogger("biofax.web")
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

STRICT_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "font-src 'self' data:; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'"
)


def create_app(
    projects_dir: str | Path = "./biofax_projects",
    max_run_usd: float | None = None,
    live: LiveConfig | None = None,
) -> FastAPI:
    app = FastAPI(title="Biofax-Agent Workspace", version="0.1.0")
    svc = ProjectService(projects_dir=projects_dir, max_run_usd=max_run_usd, live=live)
    app.state.service = svc

    @app.middleware("http")
    async def add_security_headers(request: Request, call_next):
        try:
            response = await call_next(request)
        except PreflightRefusalError as exc:
            response = JSONResponse(status_code=422, content={"error": exc.code, "detail": exc.reason})
        except LiveRunBlockedError as exc:
            response = JSONResponse(status_code=503, content={"error": exc.code, "detail": exc.message, "hint": exc.hint})
        except AssumptionsMismatchError as exc:
            response = JSONResponse(status_code=409, content={"error": "ASSUMPTIONS_DIGEST_MISMATCH", "detail": exc.detail,
                                                              "hint": "Re-run /plan (or re-open the review card) and approve the current ledger."})
        except AuditFailedError as exc:
            response = JSONResponse(status_code=409, content={"error": "AUDIT_FAILED", "detail": exc.detail, "kind": exc.kind,
                                                              "hint": "Restore the workspace; exports are refused until `biofax audit` passes."})
        except RunConflictError as exc:
            msg = str(exc)
            head = msg.split(":", 1)[0]
            code = head if head.isupper() and head.replace("_", "").isalpha() else ("RUN_IN_PROGRESS" if "in progress" in msg else "RUN_STATE_CONFLICT")
            response = JSONResponse(status_code=409, content={"error": code, "detail": msg})
        except ExportUnsupportedError as exc:
            response = JSONResponse(status_code=501, content={"error": "EXPORT_UNSUPPORTED", "detail": str(exc)})
        except FileNotFoundError as exc:
            response = JSONResponse(status_code=404, content={"error": "NOT_FOUND", "detail": str(exc)})
        except ValueError as exc:
            response = JSONResponse(status_code=400, content={"error": "BAD_REQUEST", "detail": str(exc)})
        except Exception as exc:  # unexpected: logged with traceback and reported honestly, never masked as a client error
            log.exception("unhandled error on %s %s", request.method, request.url.path)
            response = JSONResponse(
                status_code=500,
                content={"error": "INTERNAL_ERROR", "detail": f"{type(exc).__name__}: {exc}", "hint": "See the server log for the traceback."},
            )
        response.headers["Content-Security-Policy"] = STRICT_CSP
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.get("/api/v1/capabilities")
    def get_capabilities() -> dict[str, Any]:
        return svc.list_capabilities()

    @app.get("/api/v1/packs")
    def get_packs() -> dict[str, Any]:
        return svc.list_packs()

    @app.get("/api/v1/projects")
    def list_projects(include_trashed: bool = False) -> list[dict[str, Any]]:
        return svc.list_projects(include_trashed=include_trashed)

    @app.post("/api/v1/projects")
    def create_project(payload: dict[str, Any]) -> dict[str, Any]:
        return svc.create_project(
            name=str(payload.get("name", "Untitled Pathway")),
            chassis_profile=str(payload.get("chassis_profile", "ecoli_iML1515")),
            directive=str(payload.get("directive", "Anaerobic glucose to ethanol")),
            spec=payload,
        )

    @app.get("/api/v1/projects/{project_id}")
    def get_project(project_id: str) -> dict[str, Any]:
        proj = svc.get_project(project_id)
        if proj is None:
            raise HTTPException(status_code=404, detail="Project not found")
        return proj

    @app.post("/api/v1/projects/{project_id}/trash")
    def trash_project(project_id: str) -> dict[str, Any]:
        proj = svc.trash_project(project_id)
        if proj is None:
            raise HTTPException(status_code=404, detail="Project not found")
        return proj

    @app.post("/api/v1/projects/{project_id}/undo-trash")
    def undo_trash_project(project_id: str) -> dict[str, Any]:
        proj = svc.undo_trash_project(project_id)
        if proj is None:
            raise HTTPException(status_code=404, detail="Project not found")
        return proj

    @app.post("/api/v1/plan")
    def plan_with_flash(payload: dict[str, Any]) -> dict[str, Any]:
        return svc.plan_with_flash(payload)

    @app.post("/api/v1/runs")
    def start_run(payload: dict[str, Any]) -> dict[str, Any]:
        if not payload.get("project_id"):
            raise ValueError("project_id is required")
        try:
            cap = float(payload.get("budget_cap_usd", 0.75))
        except (TypeError, ValueError) as exc:
            raise ValueError("budget_cap_usd must be a number") from exc
        return svc.start_run(
            project_id=str(payload["project_id"]),
            budget_cap_usd=cap,
            assumptions_approved=bool(payload.get("assumptions_approved", False)),
            assumptions_digest=payload.get("assumptions_digest"),
        )

    @app.post("/api/v1/runs/{run_id}/stop", status_code=202)
    def stop_run(run_id: str) -> dict[str, Any]:
        return svc.stop_run(run_id)

    @app.post("/api/v1/runs/{run_id}/resume")
    def resume_run(run_id: str) -> dict[str, Any]:
        return svc.resume_run(run_id)

    @app.post("/api/v1/runs/{run_id}/approve")
    def approve_run(run_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return svc.approve_run(run_id, payload.get("assumptions_digest"))

    @app.post("/api/v1/intents")
    def run_intent(payload: dict[str, Any]) -> dict[str, Any]:
        return svc.run_intent(payload)

    @app.get("/api/v1/runs/{run_id}")
    def get_run(run_id: str) -> dict[str, Any]:
        run = svc.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        return run

    @app.get("/api/v1/runs/{run_id}/events")
    async def stream_run_events(
        run_id: str,
        last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    ) -> StreamingResponse:
        if not svc.sse.has_run(run_id):
            raise HTTPException(status_code=404, detail="Run not found")
        cursor = int(last_event_id) if last_event_id and last_event_id.isdigit() else 0
        return StreamingResponse(
            svc.sse.stream(
                run_id, last_event_id=cursor,
                is_alive=lambda: svc.runs.is_running(run_id), on_orphan=lambda: svc.orphan_terminal(run_id),
            ),
            headers=SSE_HEADERS,
            media_type="text/event-stream",
        )

    @app.post("/api/v1/projects/{project_id}/spec")
    def generate_spec(project_id: str) -> dict[str, Any]:
        return svc.generate_spec(project_id)

    @app.post("/api/v1/projects/{project_id}/probe")
    def probe_project(project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return svc.probe_project(project_id, payload)

    @app.get("/api/v1/projects/{project_id}/audit")
    def audit_project(project_id: str) -> dict[str, Any]:
        return svc.audit_project(project_id)

    @app.get("/api/v1/projects/{project_id}/export/sbml")
    def export_sbml(project_id: str) -> Response:
        data = svc.export_sbml_bytes(project_id)
        return Response(
            content=data,
            media_type="application/xml",
            headers={"Content-Disposition": f'attachment; filename="{project_id}.sbml.xml"'},
        )

    @app.get("/api/v1/projects/{project_id}/export/bundle")
    def export_bundle(project_id: str) -> Response:
        data = svc.export_bundle_zip_bytes(project_id)
        return Response(
            content=data,
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{project_id}_bundle.zip"'},
        )

    @app.get("/api/v1/projects/{project_id}/export/sim")
    def export_sim(project_id: str, lang: str = "python") -> Response:
        fname, data = svc.export_sim_bytes(project_id, lang=lang)
        return Response(
            content=data,
            media_type="text/plain; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{fname}"'},
        )

    if STATIC_DIR.exists():
        app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")

    return app
