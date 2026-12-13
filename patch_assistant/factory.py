"""根据工作区配置组装 Java 故障排查与补丁验证助手 的运行时依赖。"""

from __future__ import annotations

from pathlib import Path

from patch_assistant.planner import AgenticPatchPlanner, RuleBasedPatchPlanner
from patch_assistant.providers import OpenAICompatibleModelCaller
from patch_assistant.sandbox import DockerJavacSandboxRunner
from patch_assistant.security import WorkspacePolicy
from patch_assistant.tools import CodeTools, JavacMainTestRunner, SafePatchApplier
from patch_assistant.workflow import RepairWorkflow
from patch_assistant.trial_gate import TrialGate


def build_offline_workflow(
    workspace_root: str | Path,
    *,
    state_dir: str | Path,
    java_executable: str = "java",
    javac_executable: str = "javac",
    trusted_local_runner: bool = False,
    sandbox_image: str = "eclipse-temurin:17-jdk-jammy",
    regression_targets: tuple[str, ...] = (),
) -> RepairWorkflow:
    """离线规划器不调用模型；宿主机执行仅限显式信任的样例。"""
    state_root = Path(state_dir)
    state_root.mkdir(parents=True, exist_ok=True)
    policy = WorkspacePolicy(workspace_root)
    tools = CodeTools(policy)
    def make_runner(root):
        if trusted_local_runner:
            return JavacMainTestRunner(root, java_executable=java_executable,
                                       javac_executable=javac_executable)
        return DockerJavacSandboxRunner(root, image=sandbox_image)

    runner = make_runner(workspace_root)
    applier = SafePatchApplier(
        policy,
        runner,
        receipt_path=str(state_root / "receipts.sqlite3"),
    )
    planner = RuleBasedPatchPlanner(policy)
    workflow = RepairWorkflow(
        tools,
        planner,
        applier,
        checkpoint_path=state_root / "checkpoints.sqlite3",
    )
    workflow.trial_gate = TrialGate(policy, make_runner, regression_targets)
    return workflow


def build_model_workflow(
    workspace_root: str | Path,
    *,
    state_dir: str | Path,
    base_url: str,
    api_key: str,
    model: str,
    java_executable: str = "java",
    javac_executable: str = "javac",
    sandbox_image: str = "eclipse-temurin:17-jdk-jammy",
    regression_targets: tuple[str, ...] = (),
) -> tuple[RepairWorkflow, OpenAICompatibleModelCaller]:
    """真实模型的基线、试修和正式复测均须使用 Docker 沙箱。"""
    state_root = Path(state_dir)
    state_root.mkdir(parents=True, exist_ok=True)
    policy = WorkspacePolicy(workspace_root)
    runner = DockerJavacSandboxRunner(workspace_root, image=sandbox_image)
    applier = SafePatchApplier(
        policy,
        runner,
        receipt_path=str(state_root / "receipts.sqlite3"),
    )
    caller = OpenAICompatibleModelCaller(
        base_url=base_url,
        api_key=api_key,
        model=model,
    )
    workflow = RepairWorkflow(
        CodeTools(policy),
        AgenticPatchPlanner(
            policy, caller,
            lambda trial_root: DockerJavacSandboxRunner(
                trial_root, image=sandbox_image,
            ),
            prime_sources=base_url.rstrip("/") == "http://127.0.0.1:11434/v1",
        ),
        applier,
        checkpoint_path=state_root / "checkpoints.sqlite3",
    )
    workflow.trial_gate = TrialGate(policy, workflow.planner.runner_factory, regression_targets)
    return workflow, caller
