"""Java 故障排查与补丁验证助手的 FastAPI 接口。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from threading import Event
from typing import Literal

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse

from patch_assistant.mcp_client import fetch_log, failure_text
from patch_assistant.mcp_stream import MessageStream
from patch_assistant.process_scope import cancellation_scope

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

    async def diagnose(body: RepairRequest, request: Request) -> RepairRunResponse:
        cancel = Event()

        def run():
            with cancellation_scope(cancel):
                return workflow.start(body)

        task = asyncio.create_task(asyncio.to_thread(run))
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=0.15)
                if not task.done() and await request.is_disconnected():
                    cancel.set()
            return task.result()
        except (ValueError, FileNotFoundError) as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        except RuntimeError as error:
            if cancel.is_set():
                raise HTTPException(499, "诊断已取消") from error
            raise
        finally:
            cancel.set()
            if not task.done():
                await asyncio.gather(task, return_exceptions=True)

    @app.post("/runs", response_model=RepairRunResponse)
    async def start_run(body: RepairRequest, request: Request) -> RepairRunResponse:
        return await diagnose(body, request)

    @app.post("/runs/live-mcp", response_model=RepairRunResponse)
    async def live_failure(request: Request, transport: Literal["stdio", "sse"],
                           test_target: str) -> RepairRunResponse:
        task = asyncio.create_task(asyncio.wait_for(fetch_log(transport), timeout=15))
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=0.1)
                if await request.is_disconnected():
                    raise HTTPException(499, "已取消工具读取")
            body = RepairRequest(failure_text=task.result(), test_target=test_target)
        except (asyncio.TimeoutError, httpx.TimeoutException) as error:
            raise HTTPException(504, "MCP 日志读取超时") from error
        except (httpx.HTTPError, OSError, ValueError, RecursionError) as error:
            raise HTTPException(422, "请核对本机 MCP 配置、日志和工具响应") from error
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        return await diagnose(body, request)

    @app.post("/runs/from-mcp", response_model=RepairRunResponse)
    async def import_failure(request: Request, transport: Literal["stdio", "sse"],
                             request_id: str, test_target: str) -> RepairRunResponse:
        """Import a captured tools/call test log. It cannot supply an action or approval."""
        decoder = MessageStream(transport)
        found = None
        total = 0
        try:
            async for chunk in request.stream():
                total += len(chunk)
                if total > decoder.limit:
                    raise HTTPException(413, "工具响应过大")
                for message in decoder.feed(chunk):
                    if "method" in message or "id" not in message or str(message["id"]) != request_id:
                        continue
                    if found is not None or "error" in message:
                        raise ValueError("重复或错误响应")
                    found = failure_text(message["result"])
            decoder.finish()
            if not found or not found.strip():
                raise ValueError("未找到测试日志")
            body = RepairRequest(failure_text=found, test_target=test_target)
        except (ValueError, KeyError, RecursionError) as error:
            raise HTTPException(422, "请核对 MCP 消息边界、请求编号和测试日志") from error
        finally:
            decoder.close()
        return await diagnose(body, request)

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
