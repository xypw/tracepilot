# Java 故障排查与补丁验证助手

[复现指南](reports/trial-verification.md) · [真实模型补丁与执行轨迹](reports/local-java-verified.json) · [12 类离线回放](reports/trial-replay.json) · [MCP 解析基准](reports/mcp-stream-local.json)

[![CI](https://github.com/xypw/tracepilot/actions/workflows/ci.yml/badge.svg)](https://github.com/xypw/tracepilot/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/xypw/tracepilot)](https://github.com/xypw/tracepilot/releases/tag/v1.0.0)

输入 Java 测试失败日志和定向测试类，助手会在隔离副本中复现故障、调查源码并验证候选补丁。试修通过后，开发者可以查看差异并审批。确认后系统再次核对文件指纹，在正式工作区写入并复测，失败时回滚。

模型每轮只能选择受限的 `search`、`read`、`patch` 或 `stop` 动作；搜索、读取、隔离试修、路径校验、确认绑定、正式写入、测试、回滚和幂等回执都由确定性代码执行。离线模式仍使用固定规则规划器，仅用于安全流程回归。

## 快速验证

安装 requirements.txt 中的依赖，使用 Python 3.11+、Git 和 JDK 17。在仓库根目录执行下列命令，可验证同一次故障的录制与回放、审批前零写入，以及审批后重读源码的行为。测试使用仓库内置的可信 Java 用例，不调用外部模型。

```sh
python -m pytest tests/test_investigation_stream.py tests/test_live_log.py
python -m scripts.replay_trials record reports/quick.tmp.json --target null-customer-name
python -m scripts.replay_trials replay reports/quick.tmp.json --target null-customer-name
```

录制拒绝覆盖已有快照。重新录制时给两条命令换用同一个新文件名。

## 解决的问题

- 测试日志很长，开发者需要先定位可能出错的源码。
- 模型要根据源码和隔离测试反馈调整调查路径，且不能未经确认修改正式仓库。
- 确认后源文件可能已变化，旧补丁必须失效。
- 测试失败时不能留下半成品修改。
- 服务重启后要找回待确认任务；重复确认不能重复执行。

## 工作流

```mermaid
flowchart LR
    A[测试失败日志] --> B[定位候选 Java 文件]
    B --> C[复现白名单定向测试]
    C -- 未复现 --> K[停止修复]
    C -- 已复现 --> D[模型选择搜索或阅读]
    D --> E[隔离副本尝试单文件补丁]
    E --> F{隔离测试通过?}
    F -- 否且未达上限 --> D
    F -- 否且达上限 --> K
    F -- 是 --> G[展示最终 diff 并绑定源码指纹]
    G --> H{人工确认}
    H -- 拒绝 --> K
    H -- 通过 --> I[正式工作区受限写入]
    I --> J[再次运行定向测试]
    J -- 通过 --> L[保存完成回执]
    J -- 失败 --> M[回滚正式源码]
```

LangGraph 负责审批和执行状态，SQLite 保存检查点与幂等回执；FastAPI 提供启动、查询和确认接口。真实模型模式最多调查 12 步、隔离试修 3 次。模型只提出结构化动作，没有直接文件写入或命令执行能力；工具在受限副本运行测试。

## 安全边界

- 只接受使用 `/` 的仓库内相对路径；读取、搜索共用路径检查，拒绝隐藏路径、构建目录、控制字符、`..`、绝对路径、符号链接和 Windows 重解析点。
- 只读取允许的文本类型，只修改 `src/main/java/**/*.java`。
- Java 编译仅收集 `src/main/java/` 和 `src/test/java/`，共用文件大小、数量与链接检查；显式限制类路径、源码路径并禁用注解处理和隐式源码编译。
- 测试目标必须是 Java 类名格式；模型不能提交 Shell 命令，容器执行器仅调用固定的编译与测试脚本。
- 模型只访问文件白名单；试修副本不复制 `.git`、环境文件或其他不允许读取的仓库内容。
- 补丁同时绑定源文件 SHA-256 与提案 SHA-256；确认后源文件变化则拒绝执行。
- 测试失败自动恢复原文件；执行回执状态不明确时停止自动重试并要求人工检查。

项目的开发验证 Skill 位于 [java-patch-regression](.agents/skills/java-patch-regression/SKILL.md)，用于根据代码改动选择回归与解释验证证据。它不参与模型运行时的权限判定。

模型调查时，`AgenticPatchPlanner` 从安装包固定位置加载 [java-test-triage](patch_assistant/skills/java-test-triage/SKILL.md)，将调查规程加入每轮请求。被调查仓库的同名文件不能覆盖此规程；缺失或无效的 Skill 配置会明确失败。Skill 指导如何调查，文件范围、审批和执行权限仍由程序决定。

正式执行回执绑定工作区、任务编号和补丁摘要；同一任务重试复用回执，新任务不能复用旧任务的成功结果。单个工作流实例对同一任务的审批串行处理，已接受的决定不能被相反决定覆盖。正式测试结束后再次核对目标文件，源码在测试期间变化则保留外部编辑并返回 `RESULT_UNKNOWN`。这些锁仅覆盖当前单实例用法，不构成跨进程审批保障。

历史 [审批与 Skill 修复验证](docs/review-fixes-20261005.md) 记录了 101 项通过、11 项明确跳过，以及 12 类离线故障的逐例断言；该次记录仅覆盖离线场景。

统一文件与编译边界后的本机复核见[操作边界回归记录](docs/operation-boundaries-20261002.md)：59 项相关回归通过，10 项符号链接创建权限受限而跳过；另有真实 Windows 目录联接与 Docker 探针验证，以及 12 类固定离线故障的[逐例结果](reports/operation-boundaries-20261002.json)。

## 本地运行

要求 Python 3.11+。默认测试执行器还要求本机 Docker 已运行，且事先由用户准备可信的 `eclipse-temurin:17-jdk-jammy` 镜像；运行时使用 `--pull=never`，不会自动下载镜像，也不会在沙箱不可用时回退到宿主机。只有显式选择可信本地样例运行器时才需要宿主机 JDK 17+。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
$env:PATCH_ASSISTANT_WORKSPACE_ROOT = "C:\path\to\java-project"
$env:PATCH_ASSISTANT_STATE_DIR = "C:\path\to\patch_assistant-state"
.\.venv\Scripts\python.exe -m uvicorn patch_assistant.main:app --port 8020
```

打开 `http://127.0.0.1:8020/docs` 查看 FastAPI 接口文档。默认 `PATCH_ASSISTANT_PLANNER=offline`，用于无外部 API 的可复现演示。
打开 [本机故障排查工作台](http://127.0.0.1:8020/demo)，可提交失败日志、查看补丁差异并选择确认或拒绝。

也可以使用 Docker Compose 启动内置的虚构 Java 故障样例。该 Compose 明确使用容器内的可信本地运行器，不挂载宿主机仓库或 Docker Socket；它不是接收陌生仓库的入口：

```powershell
docker compose up --build
```

若仅在本机对自己信任的 Java 样例使用旧运行器，可显式设置 `PATCH_ASSISTANT_TRUSTED_LOCAL_RUNNER=1`，同时配置 `PATCH_ASSISTANT_JAVA`、`PATCH_ASSISTANT_JAVAC`。不要对陌生项目启用这个开关。真实模型路径始终要求独立测试容器；不要为了让容器内的 API 使用 Docker 而向其挂载 Docker Socket。

准备好镜像后，可显式运行一条真实容器验收。该测试使用虚构 Java 源码，检查非 root、无外部网络接口、只读源码和根目录、私有环境变量隔离以及资源限制，不调用模型：

```powershell
$env:PATCH_ASSISTANT_DOCKER_TESTS = "1"
.\.venv\Scripts\python.exe -m pytest tests/test_sandbox_integration.py -q
Remove-Item Env:PATCH_ASSISTANT_DOCKER_TESTS
```

普通单元测试会跳过这条需要 Docker 的验收；它的通过结果不能替代容器运行时本身的安全审计。

真实模型模式还需要：

```powershell
$env:PATCH_ASSISTANT_PLANNER = "model"
$env:PATCH_ASSISTANT_MODEL_BASE_URL = "https://provider.example/v1"
$env:PATCH_ASSISTANT_MODEL_API_KEY = "your-key"
$env:PATCH_ASSISTANT_MODEL = "your-model"
```

不要把密钥写入仓库。发送到模型的内容包含失败日志、模型主动读取的允许文件片段及隔离测试输出，使用真实业务代码前应完成数据分级和供应商授权。

## API

- `POST /runs`：提交失败日志与白名单测试类，生成待确认补丁。
- `GET /runs/{run_id}`：查询状态、补丁、diff、工具轨迹和测试结果。
- `POST /runs/{run_id}/approval`：提交 `approved` 与补丁摘要；摘要必须与当前提案一致。

## 测试与评测

```powershell
.\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\python.exe -m scripts.run_evaluation `
  --java "C:\path\to\java.exe" `
  --javac "C:\path\to\javac.exe" `
  --output reports\offline-evaluation.json
```

固定评测集包含 12 类 Java 故障：空指针、边界条件、整数除法、字符串引用比较、BigDecimal 精度语义、空集合、循环越界、大小写、布尔条件和整数溢出等。每个案例都从原始夹具复制到临时目录，因此评测不会修改夹具。

当前离线报告见 [`reports/offline-evaluation.json`](reports/offline-evaluation.json)：12/12 原始案例先失败；12/12 定位并提出预期文件补丁；12/12 确认前零写入、重启后恢复、确认后测试通过，重复确认保持幂等。这里使用的是确定性规则规划器，**不能解释为真实大模型修复成功率**。

真实模型评测入口为 `scripts/run_model_evaluation.py`。它会把失败日志、模型主动读取的源码和试修测试输出发送给配置的模型供应商，必须先确认数据授权；报告记录模型、地址、逐例结果和延迟，但不会记录 API Key。

2026-09-15 获得虚构数据外发授权后，对 GLM-4.7-Flash 发起固定案例评测。第一批 12 条因 Windows 下 SQLite 连接未在临时目录清理前释放而全部成为评测器错误；修复资源关闭顺序后，1 条冒烟请求又收到供应商 HTTP 429，因此仍没有可用于统计模型准确率的有效样本。脱敏汇总见 [`reports/model-evaluation-summary-zhipu-20260915.json`](reports/model-evaluation-summary-zhipu-20260915.json)；含本机临时路径的原始排错报告仅本地保留且被 Git 忽略。这些结果只用于暴露评测基础设施和外部依赖问题，**不作为模型修复准确率，也不写入简历成果**。

GitHub Actions 会运行 Python 测试、12 类离线端到端评测并构建 Docker 镜像，阻止工作流、安全边界、修复行为或容器构建回归。

2026-09-23 本地 Python 回归 26/26 通过，其中新增路径使用固定模型动作回放，并在一项测试中运行真实 `javac/java` 验证隔离试修、审批与正式执行。12 类固定 Java 故障的离线规则规划器评测重新运行，12/12 任务成功、定向测试通过、确认前零写入、检查点恢复及重复确认幂等。新模型调查路径仍未进行外部真实模型批量评测，不能把规则基线或动作回放写成模型准确率。

同日获准的 1 条虚构故障真实模型冒烟返回供应商 HTTP 429，图安全地结束为 `MODEL_UNAVAILABLE`，无有效补丁样本；报告见 [`reports/model-smoke-20260923.json`](reports/model-smoke-20260923.json)。因此仍无新增 Agent 调查路径的真实模型成功率。

## 简历证据索引

2026-09-24 完成 30/30 本机 Python 回归，并对本机离线服务验证审批阻断、错误提案拒绝、真实 Java 测试及重复批准不再写入。步骤与范围见 [部署验收](reports/deployment-20260924.md)。

| 表述 | 证据 | 限制 |
| --- | --- | --- |
| 12 类故障基线全部修复 | `evaluation_data/cases.json`、`reports/offline-evaluation.json` | 确定性规划器，不是模型成功率 |
| 确认前零写入、重启恢复、重复确认幂等均为 12/12 | 同一逐例报告 | 固定虚构故障集 |
| 30 项 Python 测试通过 | `tests/`、GitHub Actions 与 2026-09-24 部署报告 | 包含固定模型动作回放和真实 Java 测试，不是外部模型成功率 |
| OpenAI 兼容模型入口 | `providers.py`、`run_model_evaluation.py` | 真实指标必须实际外部评测后再写 |

## 项目边界

- 默认执行器仅复制允许范围内的 Java 源码，使用独立 Docker 容器运行基线测试、隔离试修和确认后复测；容器禁网、非 root、只读根文件系统、只读源码挂载、临时编译目录，并限制内存、CPU 和进程数。不挂载 Docker Socket，不传递模型凭据；输出采用有界缓冲和 1 MB 总预算，禁用容器日志，超时或输出超限按本次创建的 ID 停止容器。沙箱或镜像不可用时返回失败，不在宿主机降级执行。
- 这些措施降低了陌生 Java 代码接触宿主机数据和网络的风险，但不保证能防住容器运行时漏洞、恶意镜像或所有资源攻击；不能宣称“运行任何不可信仓库都绝对安全”。内置 Compose 演示仍使用固定的可信虚构样例。模型只能提出结构化动作，不能提交任意 Shell；Javac 禁用隐式注解处理。
- 2026-09-24 小范围验证：执行器、环境边界与模型动作回放相关 14 项测试通过；没有新增外部真实模型修复成功率。
- 2026-10-02 沙箱验证：33 项定向回归通过；1 条真实 Docker Java 探针通过，检查非 root、网络与文件隔离、私有环境变量及资源上限。范围与复现方式见[容器验收记录](docs/sandbox-validation-20261002.md)。
- 当前真实模型调查路径使用单模块 Javac 主类测试与单文件补丁，尚未覆盖多模块构建图和多文件联合修复。
- 真实模型接口与批量评测入口已实现；外部模型结果必须在获得明确数据授权并实际运行后才能作为项目指标。
- SQLite 适合个人演示；多实例服务应改用共享检查点与分布式执行回执。

## 历史验收记录

历史报告中的项目名、命令和路径已统一为现名，评测数值沿用原记录。[核对原始报告和当时的源码](https://github.com/xypw/tracepilot/tree/ef0605e1cc8a27a8070c1e083bd88863ae9b4446)。

## 既有任务升级

将 PATCH_ASSISTANT_STATE_DIR 指向原检查点与回执所在目录。重建旧演示容器前，停止写入并导出其 /workspace/state，再将该目录持久挂载到新容器的同一路径。恢复任务时同时保留检查点、回执和关联工作区。
