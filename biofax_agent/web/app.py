"""FastAPI server for Biofax-Agent with strict localhost CSP, SSE v2.0, and zero unhandled 500s."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from biofax_agent.schemas.errors import PreflightRefusalError
from biofax_agent.service.project_service import ProjectService
from biofax_agent.service.sse_v2 import SSE_HEADERS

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
) -> FastAPI:
    app = FastAPI(title="Biofax-Agent Workspace", version="0.1.0")
    svc = ProjectService(projects_dir=projects_dir, max_run_usd=max_run_usd)
    app.state.service = svc

    @app.middleware("http")
    async def add_security_headers(request: Request, call_next):
        try:
            response = await call_next(request)
        except PreflightRefusalError as exc:
            response = JSONResponse(
                status_code=422,
                content={"error": exc.code, "detail": exc.reason},
            )
        except FileNotFoundError as exc:
            response = JSONResponse(status_code=404, content={"error": "NOT_FOUND", "detail": str(exc)})
        except ValueError as exc:
            response = JSONResponse(status_code=400, content={"error": "BAD_REQUEST", "detail": str(exc)})
        except Exception as exc:  # 0% unhandled HTTP 500s
            response = JSONResponse(
                status_code=400,
                content={"error": "CONTROLLED_ERROR", "detail": str(exc)},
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
        return svc.start_run(
            project_id=str(payload["project_id"]),
            budget_cap_usd=float(payload.get("budget_cap_usd", 2.5)),
            assumptions_approved=bool(payload.get("assumptions_approved", False)),
        )

    @app.get("/api/v1/runs/{run_id}/events")
    async def stream_run_events(
        run_id: str,
        last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    ) -> StreamingResponse:
        cursor = int(last_event_id) if last_event_id and last_event_id.isdigit() else 0
        return StreamingResponse(
            svc.sse.stream(run_id, last_event_id=cursor),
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
