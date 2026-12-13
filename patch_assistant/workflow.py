"""LangGraph诊断、审批和受控执行工作流。"""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
from threading import Lock, RLock
from typing import Any, TypedDict
from uuid import uuid4

import httpx
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from patch_assistant.process_scope import check_cancelled
from patch_assistant.models import (
    ApprovalRequest,
    PatchProposal,
    RepairRequest,
    RepairRunResponse,
    RunStatus,
    TestResult,
    ToolTrace,
)
from patch_assistant.planner import PatchPlanner, PlannerOutcome, RuleBasedPatchPlanner
from patch_assistant.investigation import investigate
from patch_assistant.sandbox import SandboxUnavailable
from patch_assistant.tools import CodeTools, SafePatchApplier


class RepairState(TypedDict, total=False):
    run_id: str
    failure_text: str
    test_target: str
    status: str
    candidate_files: list[str]
    proposal: dict[str, Any]
    diff_preview: str
    approved: bool
    trial_snapshot: dict[str, Any]
    baseline_test_result: dict[str, Any]
    test_result: dict[str, Any]
    trace: list[dict[str, Any]]
    error: str


class RepairWorkflow:
    def __init__(
        self,
        code_tools: CodeTools,
        planner: PatchPlanner,
        applier: SafePatchApplier,
        *,
        checkpoint_path: str | Path = ":memory:",
    ) -> None:
        self.code_tools = code_tools
        self.planner = planner
        self.trial_gate = None
        self.applier = applier
        # Single workflow instance only; cross-process ownership needs a shared
        # transactional execution/approval store rather than Python locks.
        self._run_locks: dict[str, RLock] = {}
        self._run_locks_guard = Lock()
        if checkpoint_path != ":memory:":
            checkpoint = Path(checkpoint_path)
            checkpoint.parent.mkdir(parents=True, exist_ok=True)
            checkpoint_path = checkpoint
        self._checkpoint_connection = sqlite3.connect(
            str(checkpoint_path), check_same_thread=False
        )
        self._checkpointer = SqliteSaver(self._checkpoint_connection)
        self.graph = self._build_graph()

    def close(self) -> None:
        self._checkpoint_connection.close()
        self.applier.close()

    @staticmethod
    def _event(state: RepairState, tool: str, summary: str) -> list[dict[str, Any]]:
        trace = list(state.get("trace", []))
        trace.append(ToolTrace(step=len(trace) + 1, tool=tool, summary=summary).model_dump())
        return trace

    def _locate(self, state: RepairState) -> dict[str, Any]:
        candidates = self.code_tools.locate_stack_files(state["failure_text"])
        return {
            "candidate_files": candidates,
            "trace": self._event(state, "locate_stack_files",
                                 f"定位到{len(candidates)}个候选文件"
                                 if candidates else "未定位到堆栈文件，后续需搜索源码"),
        }

    def _propose(self, state: RepairState) -> dict[str, Any]:
        try:
            check_cancelled()
            planned = self.planner.propose(
                failure_text=state["failure_text"],
                candidate_files=state["candidate_files"],
                test_target=state["test_target"],
                baseline_result=TestResult.model_validate(state["baseline_test_result"]),
            )
            if self.trial_gate:
                candidate = planned.proposal if isinstance(planned, PlannerOutcome) else planned
                trial_snapshot = self.trial_gate.verify(candidate)
            check_cancelled()
        except httpx.HTTPStatusError as error:
            status = error.response.status_code
            return {
                "status": RunStatus.FAILED.value,
                "error": f"MODEL_UNAVAILABLE: HTTP {status}",
                "trace": self._event(state, "model_unavailable", f"模型服务返回 HTTP {status}"),
            }
        except httpx.RequestError:
            return {
                "status": RunStatus.FAILED.value,
                "error": "MODEL_UNAVAILABLE: request failed",
                "trace": self._event(state, "model_unavailable", "模型服务请求失败"),
            }
        except (ValueError, RuntimeError) as error:
            return {
                "status": RunStatus.FAILED.value,
                "error": f"DIAGNOSIS_FAILED: {error}",
                "trace": self._event(state, "diagnosis_failed", str(error)[:150]),
            }
        proposal = planned.proposal if isinstance(planned, PlannerOutcome) else planned
        trace = list(state.get("trace", []))
        if isinstance(self.planner, RuleBasedPatchPlanner):
            evidence = investigate(self.code_tools.policy, state["failure_text"])
            if evidence:
                trace.append(ToolTrace(step=len(trace) + 1, tool="static_evidence",
                                       summary=json.dumps(evidence, ensure_ascii=False)[:2000]).model_dump())
        if isinstance(planned, PlannerOutcome):
            for tool, summary in planned.events:
                trace.append(ToolTrace(step=len(trace) + 1, tool=tool,
                                       summary=summary).model_dump())
        if self.trial_gate:
            trace.append(ToolTrace(step=len(trace) + 1, tool="regression_gate",
                                   summary=f"隔离试修通过，已回放 {len(trial_snapshot['targets'])} 项测试").model_dump())
        trace.append(ToolTrace(step=len(trace) + 1, tool="propose_patch",
                               summary=proposal.explanation).model_dump())
        return {
            **({"trial_snapshot": trial_snapshot} if self.trial_gate else {}),
            "proposal": proposal.model_dump(),
            "diff_preview": self.applier.preview(proposal),
            "status": RunStatus.WAITING_APPROVAL.value,
            "trace": trace,
        }

    def _verify_failure(self, state: RepairState) -> dict[str, Any]:
        try:
            result = self.applier.runner.run(state["test_target"])
        except SandboxUnavailable:
            return {
                "status": RunStatus.FAILED.value,
                "error": "SANDBOX_UNAVAILABLE",
                "trace": self._event(
                    state, "sandbox_unavailable",
                    "受限测试容器不可用，未在宿主机回退执行",
                ),
            }
        reproduced = not result.passed
        return {
            "baseline_test_result": result.model_dump(),
            "status": (
                RunStatus.DIAGNOSING.value
                if reproduced
                else RunStatus.NOT_REPRODUCED.value
            ),
            "error": None if reproduced else "FAILURE_NOT_REPRODUCED",
            "trace": self._event(
                state,
                "run_targeted_test",
                "已复现测试失败" if reproduced else "测试已经通过，停止自动修复",
            ),
        }

    @staticmethod
    def _after_verify(state: RepairState) -> str:
        return "propose" if state["status"] == RunStatus.DIAGNOSING.value else "done"

    def _approval(self, state: RepairState) -> dict[str, Any]:
        proposal = PatchProposal.model_validate(state["proposal"])
        raw_decision = interrupt({
            "run_id": state["run_id"],
            "proposal_id": proposal.proposal_id,
            "proposal_digest": proposal.proposal_digest,
            "diff_preview": state["diff_preview"],
        })
        decision = ApprovalRequest.model_validate(raw_decision)
        if decision.proposal_digest != proposal.proposal_digest:
            raise ValueError("确认绑定的补丁指纹不匹配")
        return {
            "approved": decision.approved,
            "status": RunStatus.DIAGNOSING.value if decision.approved else RunStatus.CANCELED.value,
            "trace": self._event(
                state,
                "human_approval",
                "用户批准补丁" if decision.approved else "用户拒绝补丁",
            ),
        }

    @staticmethod
    def _after_approval(state: RepairState) -> str:
        return "apply" if state.get("approved") else "canceled"

    @staticmethod
    def _after_propose(state: RepairState) -> str:
        return "approval" if state["status"] == RunStatus.WAITING_APPROVAL.value else "done"

    def _apply(self, state: RepairState) -> dict[str, Any]:
        proposal = PatchProposal.model_validate(state["proposal"])
        try:
            result, rolled_back = self.applier.apply_and_test(
                proposal, execution_id=state["run_id"],
            )
        except Exception as error:
            # 写入开始后异常时不能猜测结果，停止自动重试并交给人工核对。
            return {
                "status": RunStatus.RESULT_UNKNOWN.value,
                "error": f"RESULT_UNKNOWN: {type(error).__name__}: {error}",
                "trace": self._event(
                    state,
                    "apply_patch_and_test",
                    "执行未形成完成回执，需要人工检查工作区",
                ),
            }
        status = RunStatus.COMPLETED if result.passed else RunStatus.FAILED
        summary = "补丁通过定向测试" if result.passed else (
            "测试失败，已自动回滚" if rolled_back else "测试失败"
        )
        return {
            "test_result": result.model_dump(),
            "status": status.value,
            "error": None if result.passed else "PATCH_TEST_FAILED_AND_ROLLED_BACK",
            "trace": self._event(state, "apply_patch_and_test", summary),
        }

    def _canceled(self, state: RepairState) -> dict[str, Any]:
        return {"trace": self._event(state, "cancel_patch", "未修改任何文件")}

    def _build_graph(self):
        builder = StateGraph(RepairState)
        builder.add_node("locate", self._locate)
        builder.add_node("verify_failure", self._verify_failure)
        builder.add_node("propose", self._propose)
        builder.add_node("approval", self._approval)
        builder.add_node("apply", self._apply)
        builder.add_node("canceled", self._canceled)
        builder.add_edge(START, "locate")
        builder.add_edge("locate", "verify_failure")
        builder.add_conditional_edges(
            "verify_failure",
            self._after_verify,
            {"propose": "propose", "done": END},
        )
        builder.add_conditional_edges(
            "propose", self._after_propose, {"approval": "approval", "done": END}
        )
        builder.add_conditional_edges(
            "approval", self._after_approval, {"apply": "apply", "canceled": "canceled"}
        )
        builder.add_edge("apply", END)
        builder.add_edge("canceled", END)
        return builder.compile(checkpointer=self._checkpointer)

    @staticmethod
    def _config(run_id: str) -> dict[str, Any]:
        return {"configurable": {"thread_id": run_id}}

    def _run_lock(self, run_id: str) -> RLock:
        with self._run_locks_guard:
            return self._run_locks.setdefault(run_id, RLock())

    def start(self, request: RepairRequest, *, run_id: str | None = None) -> RepairRunResponse:
        run_id = run_id or f"run-{uuid4().hex}"
        with self._run_lock(run_id):
            if self.graph.get_state(self._config(run_id)).values:
                raise ValueError("run_id已存在，不能重置已有执行身份")
            self.graph.invoke({
                "run_id": run_id,
                "failure_text": request.failure_text,
                "test_target": request.test_target,
                "status": RunStatus.DIAGNOSING.value,
                "candidate_files": [],
                "trace": [],
            }, config=self._config(run_id))
            return self.get(run_id)

    def resume(self, run_id: str, approval: ApprovalRequest) -> RepairRunResponse:
        with self._run_lock(run_id):
            return self._resume_locked(run_id, approval)

    def _resume_locked(self, run_id: str, approval: ApprovalRequest) -> RepairRunResponse:
        current = self.get(run_id)
        snapshot = self.graph.get_state(self._config(run_id))
        if current.proposal and approval.proposal_digest != current.proposal.proposal_digest:
            raise ValueError("确认绑定的补丁指纹不匹配")
        accepted = snapshot.values.get("approved")
        if accepted is not None and approval.approved != accepted:
            raise ValueError("审批决定已确定，不能提交相反决定")
        if current.status in {
            RunStatus.COMPLETED,
            RunStatus.CANCELED,
            RunStatus.FAILED,
            RunStatus.RESULT_UNKNOWN,
            RunStatus.NOT_REPRODUCED,
        }:
            return current
        if accepted is True and current.status == RunStatus.DIAGNOSING and snapshot.next:
            # Recover after a persisted approval. The execution-scoped receipt
            # returns a completed result or blocks an uncertain prior write.
            self.graph.invoke(None, config=self._config(run_id))
            return self.get(run_id)
        if current.status != RunStatus.WAITING_APPROVAL or current.proposal is None:
            raise ValueError("当前任务不在等待确认状态")
        if approval.approved:
            frozen = snapshot.values.get("trial_snapshot")
            if self.trial_gate:
                self.trial_gate.replay(current.proposal, frozen)
            elif frozen is not None:
                raise ValueError("回归配置发生变化，请重新诊断")
        self.graph.invoke(Command(resume=approval.model_dump()), config=self._config(run_id))
        return self.get(run_id)

    def get(self, run_id: str) -> RepairRunResponse:
        snapshot = self.graph.get_state(self._config(run_id))
        if not snapshot.values:
            raise KeyError(run_id)
        state = snapshot.values
        return RepairRunResponse(
            run_id=run_id,
            status=RunStatus(state["status"]),
            candidate_files=state.get("candidate_files", []),
            proposal=PatchProposal.model_validate(state["proposal"]) if state.get("proposal") else None,
            diff_preview=state.get("diff_preview"),
            baseline_test_result=(
                TestResult.model_validate(state["baseline_test_result"])
                if state.get("baseline_test_result")
                else None
            ),
            test_result=TestResult.model_validate(state["test_result"]) if state.get("test_result") else None,
            trace=[ToolTrace.model_validate(item) for item in state.get("trace", [])],
            error=state.get("error"),
        )
