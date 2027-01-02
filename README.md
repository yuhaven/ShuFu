# ShuFu（鼠符）

ShuFu 是一个小型、可验证的开源模型运行、记忆中继和调用层。Windows 与 Linux 可以在本机运行星期五；Android 继续通过既有节点协议调用；ESP32 通过 ESP-IDF SDK 调用节点，不在 MCU 本地运行大语言模型。

当前源码仍兼容 v0.4 节点协议。新的日常入口是星期五 CLI：先 `shufu init`，然后直接说一句话。不必先手动 `shufu serve`，也不必复制内部 UUID。

这是开发预览。模型是否可用取决于本机是否已有 Ollama、llama-server、GGUF 或你显式配置的 OpenAI 兼容接口。没有可用模型时，CLI 会给出中文说明和下一步，不会打印 Python traceback。

## 快速开始

```powershell
python -m pip install -e .
shufu init
shufu "现在室温多少"
```

`shufu init` 会准备数据目录。之后任意一句自然语言都会在需要时自动拉起本机 `shufud`，并以流式方式显示回复。

记住和查看内容：

```powershell
shufu "记住晚上11点静默"
shufu memory
shufu memory forget 1
```

高风险动作会停在审批，不会直接执行：

```powershell
shufu "请打开台灯"
shufu approve APR-1
shufu reject APR-1
```

配对局域网设备：

```powershell
shufu pair
shufu nodes
```

`shufu pair` 显示 60 秒内有效、只能使用一次的 6 位配对码。`shufu nodes` 用可读名称列出本机核心和已配对设备。

检查本机环境：

```powershell
shufu doctor
```

接入 Grok Bot 时，先打印接入文字：

```powershell
shufu paste
```

把输出整段粘贴到 Grok Bot。这段文字要求检查并安装 ShuFu、运行 `shufu init` 和 `shufu doctor`、列出已在线节点、在你确认后再配对，以及之后用 `/shufu` 或 `shufu` 开头的话调用所有已连接设备的能力。

## 模型探测顺序

星期五按下面的顺序寻找可用后端，并尽量使用真 token 流式输出：

1. 本机已运行的 Ollama
2. llama-server 或本地 GGUF
3. 你显式配置的 OpenAI 兼容远程备用接口

可用环境变量包括 `SHUFU_OLLAMA_URL`、`SHUFU_LLAMA_SERVER_URL`、`SHUFU_GGUF_PATH`、`SHUFU_OPENAI_BASE_URL` 和 `OPENAI_API_KEY`。未配置远程接口时，ShuFu 不会自行改用未授权的远程服务。

## 旧命令兼容

下面这些 v0.4 命令仍然可用：

```powershell
shufu doctor
shufu run "你好，鼠符"
shufu serve
shufu invoke "从另一进程调用模型" --session project-a
shufu sync --url http://192.168.1.20:7878 --token replace-me --session project-a
shufu memory list --session project-a
shufu memory export project-a-memory.json --session project-a
shufu memory import project-a-memory.json
```

默认 `shufu serve` 只监听 `127.0.0.1:7878`。开放局域网必须显式执行：

```powershell
shufu serve --host 0.0.0.0 --allow-lan --token "replace-me"
```

流式调用旧节点：

```powershell
shufu invoke "流式返回内容" --stream --session project-a
```

## 本地模型

安装可选依赖后，旧 `run` 命令仍可直接加载 GGUF：

```powershell
python -m pip install -e ".[llama]"
shufu run "你好" --runtime llama --model-path C:\models\model.gguf
```

## Agent Lite 与摘要记忆

先查看原始消息 ID，再创建可追溯摘要：

```powershell
shufu memory messages --session project-a
shufu summary add "用户正在完善设备协议" --session project-a `
  --source-message-id MESSAGE_ID
```

运行本地 Agent Lite。只有通过 `--artifact-id` / `--summary-id` 明确选择的数据才会进入本次上下文；写入产物等副作用每次都会询问批准：

```powershell
shufu agent "根据已选文档给出下一步" --session project-a `
  --artifact-id ARTIFACT_ID --summary-id SUMMARY_ID `
  --runtime openai --base-url http://127.0.0.1:11434
```

默认 `echo` runtime 不是 JSON planner，因此 Agent 命令要求显式选择 `llama` 或 `openai` runtime。

## ESP32

ESP-IDF 组件位于 `esp32/components/shufu`，仅调用 ShuFu Node，不在 MCU 本地运行大语言模型。示例、接入方式和硬件验证边界见 [esp32/README.md](esp32/README.md)。当前固件仍走既有节点客户端路径。双向控制协议属于后续独立变更。

## Android

Android 工程位于 `android/`，包含：

- `shufu-sdk`：模型调用、发现、记忆、同步、模型管理和 llama.cpp JNI；
- `app`：可直接安装的极简示例 App。

构建：

```powershell
cd android
.\gradlew.bat testDebugUnitTest :shufu-sdk:assembleDebug :app:assembleDebug
```

如果 CI 已缓存 llama.cpp 官方归档：

```powershell
.\gradlew.bat assembleDebug -PshufuLlamaArchive=C:\cache\llama.cpp-b9722.zip
```

详细说明见 [android/README.md](android/README.md)。Android 在本阶段继续通过兼容层使用 v0.2 到 v0.4 协议。

## 测试

```powershell
python -m unittest discover -s tests -v
```

星期五 CLI 专项：

```powershell
python -m unittest tests/test_v2_cli.py tests/test_v2_paste.py tests/test_cli_health.py tests/test_v04_cli.py -v
```

分别运行 v0.3 / v0.4 专项：

```powershell
python -m unittest discover -s tests -p "test_v03*.py" -v
python -m unittest discover -s tests -p "test_v04*.py" -v
```

只运行冻结的 v0.1 兼容契约：

```powershell
python -m unittest discover -s tests -p test_v01_compat.py -v
```

Android 的 `PythonNodeInteropTest` 需要显式提供 Python 和仓库路径，否则该用例会跳过：

```powershell
$env:SHUFU_PYTHON = (Get-Command python).Source
$env:SHUFU_REPO_ROOT = (Resolve-Path .).Path
cd android
.\gradlew.bat :shufu-sdk:testDebugUnitTest --rerun-tasks
```

## 文档导航

| 版本 | 产品文档 | 设计说明 | 协议 | 测试报告 | 机器可读验证 |
| --- | --- | --- | --- | --- | --- |
| v0.1 | [详细产品文档](docs/product-v0.1.md) | [设计](docs/v0.1-design.md) | [Protocol v0.1](docs/protocol-v0.1.md) | [测试报告](docs/test-report-v0.1.md) | [验证 JSON](outputs/v0.1-verification.json) |
| v0.2 | [详细产品文档](docs/product-v0.2.md) | [设计](docs/v0.2-design.md) | [Protocol v0.2](docs/protocol-v0.2.md) | [测试报告](docs/test-report-v0.2.md) | [验证 JSON](outputs/v0.2-verification.json) |
| v0.3 | [详细产品文档](docs/product-v0.3.md) | [设计](docs/v0.3-design.md) | [Protocol v0.3](docs/protocol-v0.3.md) | [测试报告](docs/test-report-v0.3.md) | [验证 JSON](outputs/v0.3-verification.json) |
| v0.4 | [详细产品文档](docs/product-v0.4.md) | [设计](docs/v0.4-design.md) | [Protocol v0.4](docs/protocol-v0.4.md) | [测试报告](docs/test-report-v0.4.md) | [验证 JSON](outputs/v0.4-verification.json) |

v0.1 是冻结兼容基线。当前源码继续提供 `/shufu/v1/*`、Schema 1，以及 v0.2/v0.3 的兼容能力。星期五 CLI 是新的默认入口，旧子命令仍走兼容路径。
