#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
NEXUS Agent API
================
FastAPI backend that runs a ReAct loop against a DeepSeek-compatible API and
streams the loop to the browser over SSE.

Security notes
--------------
* DEEPSEEK_API_KEY is read from the environment only.
* calculator never calls eval(); it uses a small recursive-descent parser.
* execute_python uses a separate Python process, restricted builtins, a Python
  audit hook, a private temporary working directory, a clean environment, and
  a hard 3-second process timeout. This is defense in depth, NOT a hardened
  sandbox for hostile code. A container/VM with a read-only filesystem and no
  network is still required for genuinely untrusted input.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime
from typing import Any, AsyncGenerator, Dict, List

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from openai import AsyncOpenAI
from pydantic import BaseModel, Field

load_dotenv()

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("nexus.agent")

DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "").strip()
DEEPSEEK_BASE_URL = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com").strip()
DEEPSEEK_MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-chat").strip()
MAX_ITERATIONS = int(os.getenv("MAX_ITERATIONS", "8"))
REQUEST_TIMEOUT_SECONDS = float(os.getenv("REQUEST_TIMEOUT_SECONDS", "120"))

if not DEEPSEEK_API_KEY:
    logger.warning("DEEPSEEK_API_KEY is not set; /api/agent/chat will return 500 until it is configured.")

client = AsyncOpenAI(
    api_key=DEEPSEEK_API_KEY or "missing-key",
    base_url=DEEPSEEK_BASE_URL,
    timeout=REQUEST_TIMEOUT_SECONDS,
    max_retries=0,
)

SYSTEM_PROMPT = """你是一个会使用工具的智能助手，代号 NEXUS。
先判断问题是否需要工具；需要时直接发起工具调用，不要用文字伪造工具调用或工具结果。
收到工具结果后继续推理，信息足够时直接用自然语言回答。
调用工具时只传必要参数。优先用最少步骤完成。
不要编造工具结果；工具失败时如实说明并尝试其他方案。"""

TOOLS: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_time",
            "description": "获取服务器当前日期与时间。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "calculator",
            "description": "安全计算只包含数字、+ - * /、括号和小数的数学表达式；不使用 eval。",
            "parameters": {
                "type": "object",
                "properties": {
                    "expression": {
                        "type": "string",
                        "description": "数学表达式，例如 (137*29)+48/2.5。",
                    }
                },
                "required": ["expression"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "execute_python",
            "description": "在受限子进程中执行 Python 代码并返回 stdout。禁用文件、导入、网络和进程操作，超时 3 秒。",
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {
                        "type": "string",
                        "description": "要执行的 Python 代码。使用 print(...) 输出结果。",
                    }
                },
                "required": ["code"],
            },
        },
    },
]


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=20000)
    history: List[Dict[str, Any]] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Safe calculator
# ---------------------------------------------------------------------------
_SAFE_EXPRESSION_RE = re.compile(r"^[\d+\-*/().\s]+$")
_NUMBER_RE = re.compile(r"(?:\d+(?:\.\d*)?|\.\d+)")


def calculate(expression: str) -> str:
    """Evaluate + - * / ( ) with a hand-written parser. Never uses eval()."""
    source = str(expression or "").strip()
    if not source:
        raise ValueError("表达式为空")
    if len(source) > 240:
        raise ValueError("表达式过长，最多 240 个字符")
    if not _SAFE_EXPRESSION_RE.fullmatch(source):
        raise ValueError("表达式不合法：只允许数字、+ - * /、括号、小数和空格")

    compact = re.sub(r"\s+", "", source)
    position = 0

    def parse_primary() -> float:
        nonlocal position
        if position < len(compact) and compact[position] == "(":
            position += 1
            value = parse_expression()
            if position >= len(compact) or compact[position] != ")":
                raise ValueError("表达式不合法：括号不匹配")
            position += 1
            return value

        match = _NUMBER_RE.match(compact, position)
        if not match:
            raise ValueError("表达式不合法")
        position = match.end()
        return float(match.group(0))

    def parse_unary() -> float:
        nonlocal position
        if position < len(compact) and compact[position] == "+":
            position += 1
            return parse_unary()
        if position < len(compact) and compact[position] == "-":
            position += 1
            return -parse_unary()
        return parse_primary()

    def parse_term() -> float:
        nonlocal position
        value = parse_unary()
        while position < len(compact) and compact[position] in "*/":
            operator = compact[position]
            position += 1
            right = parse_unary()
            if operator == "/" and right == 0:
                raise ValueError("除数不能为零")
            value = value * right if operator == "*" else value / right
        return value

    def parse_expression() -> float:
        nonlocal position
        value = parse_term()
        while position < len(compact) and compact[position] in "+-":
            operator = compact[position]
            position += 1
            right = parse_term()
            value = value + right if operator == "+" else value - right
        return value

    try:
        value = parse_expression()
    except ZeroDivisionError as exc:
        raise ValueError("除数不能为零") from exc

    if position != len(compact):
        raise ValueError("表达式不合法")
    if not math.isfinite(value):
        raise ValueError("计算结果不是有限数字")

    rounded = float(f"{value:.12g}")
    return f"{source} = {rounded:g}"


# ---------------------------------------------------------------------------
# Python sandbox runner
# ---------------------------------------------------------------------------
# The runner itself imports what it needs, then replaces __builtins__ before
# exec(). User code never receives the real builtins. A Python audit hook
# blocks file/import/network/process primitives even if code attempts an
# object-introspection escape. The parent kills the process after 3 seconds.
PYTHON_SANDBOX_RUNNER = r'''
import contextlib
import io
import json
import sys


def _make_builtins(output):
    def safe_print(*args, sep=" ", end="\n"):
        text = sep.join(str(arg) for arg in args) + end
        remaining = 20000 - output.tell()
        if remaining > 0:
            output.write(text[:remaining])

    safe = {
        "abs": abs,
        "all": all,
        "any": any,
        "bool": bool,
        "chr": chr,
        "dict": dict,
        "divmod": divmod,
        "enumerate": enumerate,
        "filter": filter,
        "float": float,
        "format": format,
        "frozenset": frozenset,
        "hash": hash,
        "hex": hex,
        "int": int,
        "isinstance": isinstance,
        "issubclass": issubclass,
        "iter": iter,
        "len": len,
        "list": list,
        "map": map,
        "max": max,
        "min": min,
        "next": next,
        "oct": oct,
        "ord": ord,
        "pow": pow,
        "print": safe_print,
        "range": range,
        "repr": repr,
        "reversed": reversed,
        "round": round,
        "set": set,
        "slice": slice,
        "sorted": sorted,
        "str": str,
        "sum": sum,
        "tuple": tuple,
        "zip": zip,
        "Exception": Exception,
        "ValueError": ValueError,
        "TypeError": TypeError,
        "ZeroDivisionError": ZeroDivisionError,
        "True": True,
        "False": False,
        "None": None,
    }
    return safe


def main():
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except Exception:
        payload = {}
    code = str(payload.get("code", ""))
    output = io.StringIO()
    safe_builtins = _make_builtins(output)

    blocked_events = {
        "open",
        "import",
        "os.system",
        "os.exec",
        "os.spawn",
        "os.remove",
        "os.rename",
        "os.rmdir",
        "os.mkdir",
        "os.listdir",
        "os.scandir",
        "os.chdir",
        "os.chmod",
        "os.chown",
        "os.link",
        "os.symlink",
        "os.kill",
        "os.fork",
        "os.posix_spawn",
        "os.putenv",
        "os.unsetenv",
        "subprocess.Popen",
        "ctypes.dlopen",
        "ctypes.dlsym",
        "socket.__new__",
        "socket.connect",
        "socket.bind",
        "socket.getaddrinfo",
        "urllib.Request",
        "http.client.connect",
        "webbrowser.open",
    }

    def audit_hook(event, args):
        if event in blocked_events:
            raise PermissionError("sandbox denied: " + event)
        if event.startswith(("subprocess.", "socket.", "ctypes.")):
            raise PermissionError("sandbox denied: " + event)

    sys.addaudithook(audit_hook)
    scope = {"__builtins__": safe_builtins, "__name__": "__nexus_sandbox__"}
    try:
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            exec(compile(code, "<nexus-sandbox>", "exec"), scope, scope)
        result = {"ok": True, "output": output.getvalue()}
    except BaseException as exc:
        result = {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "output": output.getvalue(),
        }
    sys.__stdout__.write(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
'''


def execute_python_sandbox(code: str) -> str:
    """Run code in an isolated child process with a hard 3 second timeout."""
    source = str(code or "")
    if not source.strip():
        return "执行失败：代码为空"
    if len(source) > 10000:
        return "执行失败：代码过长，最多 10000 个字符"

    with tempfile.TemporaryDirectory(prefix="nexus-python-") as workdir:
        env = {
            "PATH": os.environ.get("PATH", ""),
            "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
            "WINDIR": os.environ.get("WINDIR", ""),
            "TEMP": workdir,
            "TMP": workdir,
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUTF8": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        try:
            completed = subprocess.run(
                [sys.executable, "-I", "-S", "-c", PYTHON_SANDBOX_RUNNER],
                input=json.dumps({"code": source}, ensure_ascii=False),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=3,
                cwd=workdir,
                env=env,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return "执行失败：执行超时（3 秒）"
        except Exception as exc:
            return f"执行失败：{type(exc).__name__}: {exc}"

    raw_stdout = (completed.stdout or "").strip()
    if not raw_stdout:
        detail = (completed.stderr or "").strip()
        return "执行失败：沙箱没有返回结果" + (f"（{detail[:500]}）" if detail else "")

    try:
        result = json.loads(raw_stdout.splitlines()[-1])
    except Exception:
        detail = raw_stdout[-1000:]
        return "执行失败：沙箱返回了无效结果" + (f"（{detail}）" if detail else "")

    output = str(result.get("output", ""))
    if not result.get("ok", False):
        message = f"执行失败：{result.get('error', '未知错误')}"
        if output.strip():
            message += "\n输出：\n" + output.strip()
        return message[:4000]

    return (output.strip() or "执行成功，无输出。")[:4000]


def get_time_text() -> str:
    now = datetime.now().astimezone()
    return now.strftime("%Y-%m-%d %H:%M:%S %Z (UTC%z)")


async def run_tool(name: str, arguments: Dict[str, Any]) -> str:
    """Execute one tool and always return an observation string."""
    try:
        if name == "get_time":
            return get_time_text()
        if name == "calculator":
            expression = arguments.get("expression", "")
            if not isinstance(expression, str):
                raise ValueError("expression 必须是字符串")
            return calculate(expression)
        if name == "execute_python":
            code = arguments.get("code", "")
            if not isinstance(code, str):
                raise ValueError("code 必须是字符串")
            return await asyncio.to_thread(execute_python_sandbox, code)
        return f"未知工具：{name}"
    except Exception as exc:
        logger.warning("tool %s failed: %s", name, exc)
        return f"工具执行失败：{exc}"


# ---------------------------------------------------------------------------
# ReAct + SSE
# ---------------------------------------------------------------------------
def sse(payload: Dict[str, Any]) -> str:
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


def sanitize_history(history: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    """Keep only plain user/assistant history; never accept a client system prompt."""
    cleaned: List[Dict[str, str]] = []
    for item in history[-40:]:
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        if role not in ("user", "assistant"):
            continue
        content = item.get("content", "")
        if content is None:
            content = ""
        if not isinstance(content, str):
            content = json.dumps(content, ensure_ascii=False)
        cleaned.append({"role": role, "content": content[:12000]})
    return cleaned


def _merge_tool_delta(accumulator: Dict[int, Dict[str, Any]], delta: Any) -> None:
    for item in getattr(delta, "tool_calls", None) or []:
        index = getattr(item, "index", 0)
        if not isinstance(index, int):
            index = 0
        entry = accumulator.setdefault(
            index,
            {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
        )
        item_id = getattr(item, "id", None)
        if item_id:
            entry["id"] += item_id
        function = getattr(item, "function", None)
        if function:
            function_name = getattr(function, "name", None)
            function_arguments = getattr(function, "arguments", None)
            if function_name:
                entry["function"]["name"] += function_name
            if function_arguments:
                entry["function"]["arguments"] += function_arguments


async def _stream_model(
    messages: List[Dict[str, Any]],
    request: Request,
    *,
    use_tools: bool,
    tool_choice: str = "auto",
) -> AsyncGenerator[Dict[str, Any], None]:
    """Yield stream metadata events; the caller decides how to send SSE."""
    kwargs: Dict[str, Any] = {
        "model": DEEPSEEK_MODEL,
        "messages": messages,
        "temperature": 0.2,
        "stream": True,
    }
    if use_tools:
        kwargs["tools"] = TOOLS
        kwargs["tool_choice"] = tool_choice

    stream = await client.chat.completions.create(**kwargs)
    content_parts: List[str] = []
    tool_calls: Dict[int, Dict[str, Any]] = {}

    try:
        async for chunk in stream:
            if await request.is_disconnected():
                return
            choices = getattr(chunk, "choices", None) or []
            if not choices:
                continue
            delta = getattr(choices[0], "delta", None)
            if delta is None:
                continue
            text = getattr(delta, "content", None)
            if text:
                content_parts.append(text)
                yield {"type": "thought", "content": text}
            _merge_tool_delta(tool_calls, delta)
    finally:
        close = getattr(stream, "close", None)
        if close is not None:
            try:
                await close()
            except Exception:
                pass

    yield {
        "type": "__done__",
        "content": "".join(content_parts),
        "tool_calls": [tool_calls[i] for i in sorted(tool_calls)],
    }


async def agent_event_stream(request: Request, payload: ChatRequest) -> AsyncGenerator[str, None]:
    message = payload.message.strip()
    if not message:
        yield sse({"type": "answer", "content": "消息不能为空。"})
        return

    messages: List[Dict[str, Any]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        *sanitize_history(payload.history),
        {"role": "user", "content": message},
    ]

    try:
        for iteration in range(MAX_ITERATIONS):
            content = ""
            calls: List[Dict[str, Any]] = []

            async for event in _stream_model(messages, request, use_tools=True):
                if event["type"] == "__done__":
                    content = event["content"]
                    calls = event["tool_calls"]
                    break
                yield sse(event)

            if await request.is_disconnected():
                return

            if not calls:
                answer = content.strip() or "模型没有返回最终答案。"
                yield sse({"type": "answer", "content": answer})
                return

            # Normalize IDs and append the assistant tool-call message.
            normalized_calls: List[Dict[str, Any]] = []
            for index, call in enumerate(calls):
                call_id = call.get("id") or f"call_{iteration}_{index}"
                function = call.get("function") or {}
                normalized_calls.append(
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {
                            "name": str(function.get("name") or ""),
                            "arguments": str(function.get("arguments") or "{}"),
                        },
                    }
                )

            messages.append(
                {
                    "role": "assistant",
                    "content": content or None,
                    "tool_calls": normalized_calls,
                }
            )

            for call in normalized_calls:
                name = call["function"]["name"]
                raw_arguments = call["function"]["arguments"]
                yield sse({"type": "action", "tool": name, "args": raw_arguments})

                try:
                    parsed = json.loads(raw_arguments or "{}")
                    if not isinstance(parsed, dict):
                        raise ValueError("tool arguments must be a JSON object")
                except Exception as exc:
                    observation = f"工具参数解析失败：{exc}"
                else:
                    observation = await run_tool(name, parsed)

                yield sse({"type": "observation", "content": observation})
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call["id"],
                        "content": observation,
                    }
                )

            if await request.is_disconnected():
                return

        # Hard iteration cap: make a final tool-free call to force a summary.
        yield sse(
            {
                "type": "thought",
                "content": f"\n[系统] 已达到最大推理步数 {MAX_ITERATIONS}，正在汇总已有结果。\n",
            }
        )
        final_answer = ""
        async for event in _stream_model(messages, request, use_tools=False):
            if event["type"] == "__done__":
                final_answer = event["content"].strip()
                break
            if event["type"] == "thought":
                yield sse(event)
        yield sse(
            {
                "type": "answer",
                "content": final_answer or "已达到最大推理步数，未能生成最终答案。",
            }
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.exception("agent stream failed")
        yield sse({"type": "answer", "content": f"Agent 执行失败：{type(exc).__name__}: {exc}"})


app = FastAPI(
    title="NEXUS Agent API",
    version="1.0.0",
    description="Backend ReAct agent with SSE streaming.",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"],
    max_age=600,
)


@app.get("/health")
async def health() -> Dict[str, Any]:
    return {
        "status": "ok",
        "model": DEEPSEEK_MODEL,
        "api_key_configured": bool(DEEPSEEK_API_KEY),
    }


@app.post("/api/agent/chat")
async def agent_chat(payload: ChatRequest, request: Request) -> StreamingResponse:
    if not DEEPSEEK_API_KEY:
        raise HTTPException(status_code=500, detail="DEEPSEEK_API_KEY is not configured")

    return StreamingResponse(
        agent_event_stream(request, payload),
        media_type="text/event-stream; charset=utf-8",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


if __name__ == "__main__":
    port = int(os.getenv("PORT", "8001"))
    uvicorn.run("agent_server:app", host="0.0.0.0", port=port, reload=False)