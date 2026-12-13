"""Java 故障排查与补丁验证助手 本地演示 API 入口。"""

from __future__ import annotations

import os
from pathlib import Path

from patch_assistant.api import create_app
from patch_assistant.factory import build_model_workflow, build_offline_workflow


workspace_root = os.environ.get("PATCH_ASSISTANT_WORKSPACE_ROOT")
if not workspace_root:
    raise RuntimeError("请设置 PATCH_ASSISTANT_WORKSPACE_ROOT 为待诊断 Java 示例仓库")

state_dir = os.environ.get(
    "PATCH_ASSISTANT_STATE_DIR",
    str(Path(workspace_root) / ".patch_assistant"),
)
regression = os.environ.get("PATCH_ASSISTANT_REGRESSION_TARGETS", "").strip()
regression_targets = tuple(name.strip() for name in regression.split(",")) if regression else ()
planner_mode = os.environ.get("PATCH_ASSISTANT_PLANNER", "offline")
if planner_mode == "model":
    required = {
        "PATCH_ASSISTANT_MODEL_BASE_URL": os.environ.get("PATCH_ASSISTANT_MODEL_BASE_URL"),
        "PATCH_ASSISTANT_MODEL_API_KEY": os.environ.get("PATCH_ASSISTANT_MODEL_API_KEY"),
        "PATCH_ASSISTANT_MODEL": os.environ.get("PATCH_ASSISTANT_MODEL"),
    }
    if (required["PATCH_ASSISTANT_MODEL_BASE_URL"] or "").rstrip("/") == "http://127.0.0.1:11434/v1":
        required["PATCH_ASSISTANT_MODEL_API_KEY"] = "local-only"
    missing = [name for name, value in required.items() if not value]
    if missing:
        raise RuntimeError(f"真实模型模式缺少环境变量: {', '.join(missing)}")
    workflow, model_caller = build_model_workflow(
        workspace_root,
        state_dir=state_dir,
        regression_targets=regression_targets,
        base_url=required["PATCH_ASSISTANT_MODEL_BASE_URL"],
        api_key=required["PATCH_ASSISTANT_MODEL_API_KEY"],
        model=required["PATCH_ASSISTANT_MODEL"],
        java_executable=os.environ.get("PATCH_ASSISTANT_JAVA", "java"),
        javac_executable=os.environ.get("PATCH_ASSISTANT_JAVAC", "javac"),
        sandbox_image=os.environ.get(
            "PATCH_ASSISTANT_SANDBOX_IMAGE", "eclipse-temurin:17-jdk-jammy"
        ),
    )
elif planner_mode == "offline":
    workflow = build_offline_workflow(
        workspace_root,
        state_dir=state_dir,
        regression_targets=regression_targets,
        java_executable=os.environ.get("PATCH_ASSISTANT_JAVA", "java"),
        javac_executable=os.environ.get("PATCH_ASSISTANT_JAVAC", "javac"),
        trusted_local_runner=os.environ.get("PATCH_ASSISTANT_TRUSTED_LOCAL_RUNNER") == "1",
        sandbox_image=os.environ.get(
            "PATCH_ASSISTANT_SANDBOX_IMAGE", "eclipse-temurin:17-jdk-jammy"
        ),
    )
else:
    raise RuntimeError("PATCH_ASSISTANT_PLANNER 只允许 offline 或 model")
app = create_app(workflow)
