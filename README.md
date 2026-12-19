# NEXUS Agent

一个后端驱动的 ReAct Agent 演示项目：FastAPI 负责模型推理、工具调用和 SSE 流式输出，静态前端负责对话渲染与执行轨迹展示。

![NEXUS Agent UI](docs/preview.png)

## 架构

```text
Browser (index.html)
   │  POST /api/agent/chat  { message, history }
   │  text/event-stream
   ▼
FastAPI (agent_server.py)
   │  ReAct loop / tool calls
   ├── DeepSeek OpenAI-compatible API
   ├── get_time
   ├── calculator (safe parser)
   └── execute_python (restricted child process)
```

前端不保存、不发送 `DEEPSEEK_API_KEY`。密钥只存在于后端环境变量中。

## 功能

- `agent-chat` 风格的流式对话前端，支持 Markdown、代码高亮、停止生成和复制回答。
- 后端 ReAct 循环：模型返回 `tool_calls` 时执行工具，把 observation 放回 messages，继续推理直到最终回答。
- SSE 事件：
  - `thought`：模型文本片段
  - `action`：工具调用
  - `observation`：工具结果
  - `answer`：本轮最终回答
- `calculator` 使用手写递归下降解析器，不使用 `eval()`。
- `execute_python` 在独立子进程中运行，使用受限 `__builtins__`、审计钩子、临时工作目录、干净环境变量和 3 秒硬超时。
- `record_demo.py` 使用 Playwright 自动录制 1920×1080 演示视频，并用 OpenCV 转为 MP4。
- `NEXUS-Agent.yml`：Dify `agent-chat` DSL 参考文件。

## 快速开始

要求：Python 3.10+。

```bash
python -m venv .venv
# Windows PowerShell
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

复制环境变量模板并填入真实 Key：

```bash
copy .env.example .env
```

`.env`：

```env
DEEPSEEK_API_KEY=sk-your-deepseek-api-key
DEEPSEEK_BASE_URL=https://api.deepseek.com
DEEPSEEK_MODEL=deepseek-chat
MAX_ITERATIONS=8
REQUEST_TIMEOUT_SECONDS=120
PORT=8001
LOG_LEVEL=INFO
```

启动后端：

```bash
uvicorn agent_server:app --host 0.0.0.0 --port 8001
```

健康检查：

```bash
curl http://127.0.0.1:8001/health
```

直接打开 `index.html`，或使用任意静态文件服务器。前端默认连接 `http://127.0.0.1:8001/api/agent/chat`。

## API

### `POST /api/agent/chat`

请求：

```json
{
  "message": "帮我用 Python 算一下 1 到 100 的累加和，并告诉我现在几点。",
  "history": [
    { "role": "user", "content": "上一轮问题" },
    { "role": "assistant", "content": "上一轮回答" }
  ]
}
```

响应为 `text/event-stream`：

```text
data: {"type":"thought","content":"..."}
data: {"type":"action","tool":"execute_python","args":"{\"code\":\"print(sum(range(1,101)))\"}"}
data: {"type":"observation","content":"5050"}
data: {"type":"answer","content":"1 到 100 的累加和是 5050。"}
```

## 工具

| 工具 | 说明 |
|---|---|
| `get_time` | 返回服务器当前时间 |
| `calculator` | 只支持数字、`+ - * /`、括号和小数的安全表达式解析 |
| `execute_python` | 受限 Python 子进程，捕获 stdout，3 秒超时 |

> `execute_python` 是纵深防御，不是面向恶意代码的强沙箱。生产环境应将不可信代码放入无网络、只读文件系统、非特权用户的容器或 VM。

## 演示录制

安装录制依赖：

```bash
pip install -r requirements-demo.txt
playwright install chromium
```

运行：

```bash
python record_demo.py
```

输出：

```text
demo_video/nexus_demo_raw.webm
demo_video/nexus_demo.mp4
```

想观看浏览器操作：

```powershell
$env:HEADLESS="0"
python record_demo.py
```

## Dify DSL

`NEXUS-Agent.yml` 是 Dify 1.16+ 的 `agent-chat` DSL 参考配置。

注意：

- `time` 是 Dify 内置工具。
- `calculator`、`duckduckgo` 需要工作区安装对应插件。
- `save_memory`、`video_manager` 是自定义 API 工具引用；Dify App DSL 不能创建 API Tool Provider，需要先在 Dify 中创建工具并替换 YAML 中的占位 provider ID。
- `agent-chat` 使用 `pre_prompt` 作为系统提示词。

## 目录

```text
.
├── agent_server.py          # FastAPI ReAct 后端
├── index.html               # 静态前端
├── NEXUS-Agent.yml          # Dify DSL
├── record_demo.py           # Playwright 录制 + OpenCV 转 MP4
├── requirements.txt         # 后端依赖
├── requirements-demo.txt    # 录制依赖
├── .env.example
└── docs/preview.png
```