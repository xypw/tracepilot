# Java 故障调查与试修验证

## 三种验证分别回答什么问题

| 检查 | 实际执行 | 证据 |
|---|---|---|
| 真实模型能否提出可通过测试的补丁 | 一个 Java 空值故障。临时仓库中复现、读取源码与测试、生成补丁、Docker 试修，随后停在等待审批 | [首轮失败](local-java-initial.json) · [修正后成功](local-java-verified.json) |
| 已知故障的流程能否复现 | 规则生成动作，录制使用真实 JDK，回放复用冻结反馈。目标 1 例、存量 11 例，均通过 | [逐例摘要](trial-replay.json) · [用例](../evaluation_data/cases.json) |
| 取消与错误发生时是否释放资源 | 实际 stdio 子进程与本机 HTTP/SSE，另对中途取消、超时及异常退出注入故障 | [实时流测试](../tests/test_live_log.py) · [子进程测试](../tests/test_investigation_stream.py) |

首轮本地试验耗尽 6 次请求，只得到 1 个可用读取动作。修订后把堆栈明确指向的生产源码与测试片段预先放入只读观察记录，简化动作结构，再用同一故障验证。模型用一次请求将空值分支修正为测试期待的返回值。该结果只能说明这个样例通过了。12 类离线故障单独计分。

[核对源码与 Git 历史](../patch_assistant/investigation.py) → [模型与工具交互](../patch_assistant/planner.py) → [审批前回归](../patch_assistant/trial_gate.py) → [审批与正式复测](../patch_assistant/workflow.py)。

如已准备好本地 qwen3-vl:4b、Docker 与 eclipse-temurin:17-jdk-jammy 镜像，可在项目根目录运行以下命令。脚本只复制内置虚构样例，创建一次临时 Git 提交。报告里的 Git 哈希属于临时仓库。每次运行请使用新的输出路径。

```powershell
python -m scripts.verify_local_trial --requests 3 --output reports/local-check.tmp.json
```

## 从测试日志到审批

在 /demo 选择「从 MCP 测试日志导入」，或调用 `POST /runs/from-mcp?transport=sse&request_id=1&test_target=demo.CustomerServiceTest`。请求体为捕获的 stdio 换行消息或 SSE 事件流，限 32 MiB。仅提取指定编号 tools/call 结果中的文本，超长日志保留首尾。重复响应、工具错误、截断等均拒绝。导入不建立远程 MCP 会话，也不能代替人工审批。

也可选择「直接读取服务端配置的本机 MCP 测试日志」。`POST /runs/live-mcp?transport=stdio&test_target=demo.CustomerServiceTest` 执行初始化、通知和 read_test_failure 工具调用。支持 MCP 2025-11-25。

- stdio 启动随项目提供的只读进程，读取服务端 PATCH_ASSISTANT_MCP_LOG 指定的 UTF-8 测试日志。文件上限 16 MiB。
- sse 连接服务端 PATCH_ASSISTANT_MCP_URL 指定的本机地址，格式为 http://127.0.0.1:端口/mcp。支持 Streamable HTTP 的 JSON 和 SSE 回复。浏览器不能传入任意命令、路径或地址。
- 日志读取限时 15 秒，取消、超时或异常时关闭数据流并清理子进程或结束 MCP 会话。只将测试日志传给诊断流程，仍须人工审批补丁。

失败堆栈给出文件、方法和行号。静态分析在可读 Java 源码中最多追踪三跳调用方和被调用方，Git 根据文件与方法相关差异返回最多三个提交哈希。无 Git 历史时继续检查源码。该调用图基于词法分析，跳过歧义候选，无法完整解析重载、继承或反射。模型模式由 java-test-triage Skill 约束调查顺序，结合源码和定向测试结果提出补丁。

服务端可设置 `PATCH_ASSISTANT_REGRESSION_TARGETS`，用英文逗号分隔最多 12 个可信测试类名。服务在临时副本测试目标和额外指定的存量类，失败阻止审批。未配置时只试修目标类。审批前按源码、补丁和测试范围冻结测试返回并回放。用户确认时重新核对快照，源码或测试变动会阻止提交。取消诊断时浏览器中止请求，服务端标记取消并在检查点停止。测试进程通过 Windows Job Object 或 POSIX 进程组收回，Docker 测试另按对应容器 ID 清理。同步模型调用可能需要等待请求返回或超时。

## 离线复现

在仓库根目录激活虚拟环境，使用本机 JDK 和仓库自带的可信用例。每次录制请选择新路径。

```powershell
python -m scripts.replay_trials record reports/new-trial.tmp.json --target null-customer-name
python -m scripts.replay_trials replay reports/new-trial.tmp.json --target null-customer-name
python -m scripts.benchmark_mcp --rounds 20 --chunk 262144
```

录制使用规则生成的动作模拟模型，在临时副本用 javac/java 复现失败和验证试修。回放按源码指纹和测试目标匹配工具结果，检查动作、提示词摘要、测试记录和提案指纹。12 类故障分为 1 个目标和 11 个存量。任一失败返回非零状态。该流程不写正式仓库，不能衡量真实模型的自主修复率。离线快照回放和线上审批前真实复测分别执行。

## 解析基准

[本机原始结果](mcp-stream-local.json) 使用同一 ASCII 工具返回，按 256 KiB 切片。每组测时 20 次，P95 取第 19 个顺序统计量。另测一次 tracemalloc 峰值，不计已经构造好的输入帧。对照实现逐片拼接并重新扫描边界，增量实现按块扫描并在消息边界合并，均解码并逐次校验内容。

| 16 MiB 正文 | 对照 P95 | 增量 P95 | Python 峰值额外分配 |
|---|---:|---:|---:|
| stdio | 224.7 ms | 34.2 ms | 约 64 → 32 MiB |
| SSE | 316.7 ms | 37.5 ms | 约 80 → 32 MiB |

该实验对比两种解析算法，不含网络、模型和编译时间，也未测量进程总内存。
