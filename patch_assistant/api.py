"""Java 故障排查与补丁验证助手的 FastAPI 接口。"""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse

from patch_assistant.models import ApprovalRequest, RepairRequest, RepairRunResponse
from patch_assistant.workflow import RepairWorkflow


def create_app(workflow: RepairWorkflow) -> FastAPI:
    app = FastAPI(title="Java 故障排查与补丁验证助手", version="0.1.0")

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/demo", include_in_schema=False)
    def demo_page() -> FileResponse:
        return FileResponse(Path(__file__).resolve().parents[1] / "static" / "demo.html")

    @app.post("/runs", response_model=RepairRunResponse)
    def start_run(request: RepairRequest) -> RepairRunResponse:
        try:
            return workflow.start(request)
        except (ValueError, FileNotFoundError) as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    @app.get("/runs/{run_id}", response_model=RepairRunResponse)
    def get_run(run_id: str) -> RepairRunResponse:
        try:
            return workflow.get(run_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail="run不存在") from error

    @app.post("/runs/{run_id}/approval", response_model=RepairRunResponse)
    def approve_run(run_id: str, request: ApprovalRequest) -> RepairRunResponse:
        try:
            return workflow.resume(run_id, request)
        except KeyError as error:
            raise HTTPException(status_code=404, detail="run不存在") from error
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    return app
