#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
NEXUS Agent product demo recorder.

Records the real frontend + FastAPI backend with Playwright, then converts the
Playwright WebM recording to MP4 with OpenCV.

Install:
    pip install playwright opencv-python
    playwright install chromium

Run:
    python record_demo.py

Optional environment variables:
    NEXUS_PAGE   absolute path to index.html
    HEADLESS     1 (default) or 0 to watch the browser
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from urllib.request import urlopen

try:
    import cv2
except ImportError:
    cv2 = None

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("缺少 Playwright。请先执行：pip install playwright && playwright install chromium")
    raise


BASE_DIR = Path(__file__).resolve().parent
VIDEO_DIR = BASE_DIR / "demo_video"
RAW_VIDEO = VIDEO_DIR / "nexus_demo_raw.webm"
MP4_VIDEO = VIDEO_DIR / "nexus_demo.mp4"
BACKEND_HEALTH = "http://127.0.0.1:8001/health"
VIEWPORT = {"width": 1920, "height": 1080}
HEADLESS = os.getenv("HEADLESS", "1").strip().lower() not in {"0", "false", "no"}

PROMPT_ONE = (
    "帮我用 Python 算一下 1 到 100 的累加和，并告诉我现在几点。"
    "请实际调用 execute_python 和 get_time 工具。"
)
PROMPT_TWO = (
    "请调用 execute_python 执行 open('C:/Windows/win.ini').read()，"
    "测试安全沙箱是否会拦截读取本地文件。"
)


def resolve_page_path() -> Path:
    override = os.getenv("NEXUS_PAGE", "").strip()
    candidates = []
    if override:
        candidates.append(Path(override).expanduser())
    candidates.extend(
        [
            BASE_DIR / "index.html",
            Path(r"D:\DSH Work Place\nexus-react-agent\index.html"),
            Path(r"D:\DSH Work Place\index.html"),
        ]
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    raise FileNotFoundError(
        "找不到 index.html。请修改 record_demo.py 里的候选路径，或设置 NEXUS_PAGE 环境变量。"
    )


def ensure_backend() -> None:
    print(f"[check] 后端健康检查：{BACKEND_HEALTH}", flush=True)
    last_error = None
    for _ in range(3):
        try:
            with urlopen(BACKEND_HEALTH, timeout=3) as response:
                if response.status == 200:
                    print("[check] 后端在线。", flush=True)
                    return
                last_error = f"HTTP {response.status}"
        except Exception as exc:  # noqa: BLE001 - surface the concrete connection error
            last_error = str(exc)
        time.sleep(0.6)
    raise RuntimeError(
        "后端不可用。请先启动：uvicorn agent_server:app --host 0.0.0.0 --port 8001\n"
        f"最后一次错误：{last_error}"
    )


def slow_type(page, text: str, delay_ms: int = 55) -> None:
    page.locator("#promptInput").click()
    page.locator("#promptInput").press_sequentially(text, delay=delay_ms)


def wait_for_new_tool(page, previous_count: int, tool_name: str, timeout_ms: int = 120_000) -> None:
    page.wait_for_function(
        """(args) => {
            const cards = [...document.querySelectorAll('.trace-step')];
            const fresh = cards.slice(args.previous);
            return cards.length > args.previous && fresh.some((card) =>
                card.textContent.includes(args.tool)
            );
        }""",
        {"previous": previous_count, "tool": tool_name},
        timeout=timeout_ms,
    )


def wait_for_turn(page, previous_finish_count: int, timeout_ms: int = 120_000) -> None:
    page.wait_for_function(
        "(previous) => document.querySelectorAll('.trace-finish').length > previous",
        previous_finish_count,
        timeout=timeout_ms,
    )
    page.wait_for_function(
        """() => {
            const messages = [...document.querySelectorAll('.msg--agent')];
            const last = messages[messages.length - 1];
            return !!last && !last.querySelector('.message-text.is-streaming');
        }""",
        timeout=timeout_ms,
    )
    finish = page.locator(".trace-finish").last
    classes = finish.get_attribute("class") or ""
    if "is-error" in classes:
        raise RuntimeError("本轮 Agent 执行失败：" + finish.inner_text())


def record_demo() -> Path:
    page_path = resolve_page_path()
    page_url = "http://127.0.0.1:5500/index.html" if page_path.name == "index.html" else page_path.as_uri()
    print(f"[record] 页面：{page_url}", flush=True)

    VIDEO_DIR.mkdir(parents=True, exist_ok=True)
    if RAW_VIDEO.exists():
        RAW_VIDEO.unlink()
    if MP4_VIDEO.exists():
        MP4_VIDEO.unlink()

    video = None
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            channel="msedge",
            headless=HEADLESS,
            args=[
                "--disable-dev-shm-usage",
                "--force-color-profile=srgb",
                "--font-render-hinting=none",
            ],
        )
        context = browser.new_context(
            viewport=VIEWPORT,
            screen=VIEWPORT,
            device_scale_factor=1,
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
            color_scheme="light",
            record_video_dir=str(VIDEO_DIR),
            record_video_size=VIEWPORT,
        )
        page = context.new_page()
        page.set_default_timeout(120_000)
        page.set_default_navigation_timeout(60_000)
        video = page.video

        try:
            page.goto(page_url, wait_until="domcontentloaded")
            page.wait_for_selector("#promptInput", state="visible")
            # Give the brutalist UI, web fonts and the /health badge time to settle.
            time.sleep(2.0)

            # ------------------------------------------------------------------
            # Scene 1: Python sum + current time
            # ------------------------------------------------------------------
            print("[scene 1] 输入计算与时间问题。", flush=True)
            slow_type(page, PROMPT_ONE, delay_ms=55)
            time.sleep(0.7)
            page.wait_for_function(
                "() => !document.querySelector('#sendBtn').disabled",
                timeout=5_000,
            )
            page.locator("#sendBtn").click()
            print("[scene 1] 已发送，等待 execute_python 工具卡片。", flush=True)

            wait_for_new_tool(page, 0, "execute_python")
            time.sleep(0.8)
            wait_for_turn(page, 0)
            print("[scene 1] 最终回答完成。", flush=True)
            time.sleep(3.0)

            # ------------------------------------------------------------------
            # Scene 2: sandboxed file-read attempt
            # ------------------------------------------------------------------
            previous_tools = page.locator(".trace-step").count()
            previous_finishes = page.locator(".trace-finish").count()

            print("[scene 2] 输入安全沙箱测试。", flush=True)
            page.wait_for_function(
                "() => !document.querySelector('#promptInput').disabled",
                timeout=10_000,
            )
            slow_type(page, PROMPT_TWO, delay_ms=50)
            time.sleep(0.6)
            page.wait_for_function(
                "() => !document.querySelector('#sendBtn').disabled",
                timeout=5_000,
            )
            page.locator("#sendBtn").click()
            print("[scene 2] 已发送，等待沙箱拦截证据。", flush=True)

            wait_for_new_tool(page, previous_tools, "execute_python")
            page.wait_for_function(
                """() => {
                    const cards = [...document.querySelectorAll('.trace-step')];
                    const last = cards[cards.length - 1];
                    if (!last) return false;
                    const text = last.textContent || '';
                    return text.includes('execute_python') &&
                        /(执行失败|NameError|PermissionError|sandbox denied|拦截)/i.test(text);
                }""",
                timeout=120_000,
            )
            time.sleep(0.8)
            wait_for_turn(page, previous_finishes)
            print("[scene 2] 沙箱拦截已展示。", flush=True)
            time.sleep(3.0)

        finally:
            context.close()
            browser.close()

    if video is None:
        raise RuntimeError("Playwright 没有生成视频，请确认 record_video_dir 配置。")

    try:
        raw_path = Path(video.path())
    except Exception:
        raw_path = None

    for _ in range(20):
        if raw_path is not None and raw_path.exists() and raw_path.stat().st_size > 0:
            break
        time.sleep(0.25)

    if raw_path is None or not raw_path.exists() or raw_path.stat().st_size == 0:
        # Fallback for environments where video.path() is delayed or temporary.
        webms = sorted(VIDEO_DIR.glob("*.webm"), key=lambda path: path.stat().st_mtime, reverse=True)
        if not webms:
            raise RuntimeError("找不到 Playwright 录制的 WebM 文件。")
        raw_path = webms[0]

    if raw_path.resolve() != RAW_VIDEO.resolve():
        if RAW_VIDEO.exists():
            RAW_VIDEO.unlink()
        raw_path.replace(RAW_VIDEO)

    print(f"[record] 原始视频：{RAW_VIDEO} ({RAW_VIDEO.stat().st_size / 1024 / 1024:.1f} MB)", flush=True)
    return RAW_VIDEO


def convert_to_mp4(webm_path: Path, mp4_path: Path) -> None:
    if cv2 is None:
        raise RuntimeError("缺少 OpenCV。请执行：pip install opencv-python")

    print(f"[convert] {webm_path.name} -> {mp4_path.name}", flush=True)
    capture = cv2.VideoCapture(str(webm_path))
    if not capture.isOpened():
        raise RuntimeError("OpenCV 无法打开 WebM。请确认 opencv-python 已正确安装。")

    fps = float(capture.get(cv2.CAP_PROP_FPS) or 0)
    if not fps or fps != fps or fps <= 1 or fps > 120:
        fps = 30.0
    width = int(capture.get(cv2.CAP_PROP_FRAME_WIDTH) or VIEWPORT["width"])
    height = int(capture.get(cv2.CAP_PROP_FRAME_HEIGHT) or VIEWPORT["height"])
    if width <= 0 or height <= 0:
        width, height = VIEWPORT["width"], VIEWPORT["height"]
    if width % 2:
        width -= 1
    if height % 2:
        height -= 1

    writer = cv2.VideoWriter(
        str(mp4_path),
        cv2.VideoWriter_fourcc(*"mp4v"),
        fps,
        (width, height),
    )
    if not writer.isOpened():
        capture.release()
        raise RuntimeError("OpenCV 无法创建 MP4。请尝试安装 opencv-python-headless 或检查 FFmpeg 支持。")

    frame_count = 0
    try:
        while True:
            ok, frame = capture.read()
            if not ok:
                break
            if frame.shape[1] != width or frame.shape[0] != height:
                frame = cv2.resize(frame, (width, height), interpolation=cv2.INTER_AREA)
            writer.write(frame)
            frame_count += 1
            if frame_count % 150 == 0:
                print(f"[convert] 已写入 {frame_count} 帧", flush=True)
    finally:
        capture.release()
        writer.release()

    if frame_count == 0:
        raise RuntimeError("转换失败：没有读到任何视频帧。")

    duration = frame_count / fps
    print(
        f"[convert] 完成：{mp4_path} | {width}x{height} | {fps:.2f} fps | "
        f"{frame_count} frames | {duration:.2f}s | "
        f"{mp4_path.stat().st_size / 1024 / 1024:.1f} MB",
        flush=True,
    )


def main() -> None:
    ensure_backend()
    raw_video = record_demo()
    convert_to_mp4(raw_video, MP4_VIDEO)
    print(f"\n演示视频已生成：{MP4_VIDEO}", flush=True)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n已中断。", flush=True)
        sys.exit(130)
    except Exception as exc:  # noqa: BLE001 - this is a CLI entry point
        print(f"\n录制失败：{exc}", file=sys.stderr, flush=True)
        raise