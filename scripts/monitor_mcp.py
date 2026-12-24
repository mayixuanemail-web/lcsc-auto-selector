#!/usr/bin/env python3
"""LCSC MCP 在线服务实时监测与测试记录分析脚本。

用法：
  # 查看最近调用统计与完整 Tool 时间线（默认汇总）
  .venv/bin/python scripts/monitor_mcp.py

  # 仅看最近 30 分钟的外部 Agent 测试记录
  .venv/bin/python scripts/monitor_mcp.py --since 30m

  # 实时跟踪外部 Agent 的 HTTP/OAuth 与 MCP Tool 调用流
  .venv/bin/python scripts/monitor_mcp.py --follow

  # 归档旧日志并开启全新干净的测试会话记录
  .venv/bin/python scripts/monitor_mcp.py --rotate
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

DEFAULT_LOG_PATH = Path(__file__).resolve().parents[1] / "logs" / "mcp_audit.jsonl"
_DURATION_RE = re.compile(r"^(\d+)([smhd])$", re.IGNORECASE)


def _parse_since(spec: str | None) -> datetime | None:
    if not spec:
        return None
    m = _DURATION_RE.match(spec.strip())
    if not m:
        raise SystemExit(f"无效的 --since 格式：{spec!r}（示例：15m、2h、1d）")
    val = int(m.group(1))
    unit = m.group(2).lower()
    delta = {
        "s": timedelta(seconds=val),
        "m": timedelta(minutes=val),
        "h": timedelta(hours=val),
        "d": timedelta(days=val),
    }[unit]
    return datetime.now().astimezone() - delta


def _parse_ts(raw: str) -> datetime | None:
    try:
        return datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None


def _format_event_line(ev: dict[str, Any]) -> str:
    ts = str(ev.get("ts") or "")
    short_ts = ts[11:19] if len(ts) >= 19 else ts
    kind = ev.get("event")
    ip = ev.get("client_ip") or "-"
    sid = (ev.get("mcp_session_id") or "-")[:10]

    if kind == "tool_call":
        tool = ev.get("tool")
        status = str(ev.get("status") or "").upper()
        ms = ev.get("duration_ms")
        args_s = json.dumps(ev.get("args") or {}, ensure_ascii=False)
        if len(args_s) > 180:
            args_s = args_s[:177] + "..."
        if status == "OK":
            res_s = json.dumps(ev.get("result_summary") or {}, ensure_ascii=False)
            if len(res_s) > 220:
                res_s = res_s[:217] + "..."
            return f"[{short_ts}] TOOL  {tool:<26} OK    {ms:>7}ms  ip={ip:<15} sid={sid}  args={args_s} => {res_s}"
        return (
            f"[{short_ts}] TOOL  {tool:<26} ERR   {ms:>7}ms  ip={ip:<15} sid={sid}  "
            f"args={args_s} !! {ev.get('error_type')}: {ev.get('error_message')}"
        )

    if kind == "http_request":
        method = ev.get("method")
        path = ev.get("path")
        code = ev.get("status_code")
        ms = ev.get("duration_ms")
        auth = ev.get("auth_scheme") or "none"
        ua = str(ev.get("user_agent") or "-")[:45]
        return f"[{short_ts}] HTTP  {method:<6} {path:<36} {code}  {ms:>7}ms  ip={ip:<15} auth={auth:<6} sid={sid} ua={ua}"

    return f"[{short_ts}] {kind}: {json.dumps(ev, ensure_ascii=False)[:200]}"


def _check_service_health() -> dict[str, Any]:
    out: dict[str, Any] = {"systemd": "unknown", "local_health": "unreachable"}
    try:
        proc = subprocess.run(
            ["systemctl", "--user", "is-active", "lcsc-mcp.service"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        out["systemd"] = (proc.stdout or proc.stderr or "").strip() or "unknown"
    except OSError:
        out["systemd"] = "unavailable"

    try:
        with urllib.request.urlopen("http://127.0.0.1:8765/health", timeout=3) as resp:
            out["local_health"] = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        out["local_health"] = f"error: {exc}"
    return out


def _load_events(path: Path, since: datetime | None, include_health: bool) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    events: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not include_health and ev.get("event") == "http_request" and ev.get("path") == "/health":
                continue
            if since is not None:
                ts = _parse_ts(str(ev.get("ts") or ""))
                if ts is not None and ts < since:
                    continue
            events.append(ev)
    return events


def _print_summary(path: Path, since: datetime | None, last: int, include_health: bool) -> None:
    health = _check_service_health()
    print("=== LCSC MCP 在线监测面板 ===")
    print(f"服务状态 (systemd --user): {health['systemd']}")
    print(f"本机 /health: {json.dumps(health['local_health'], ensure_ascii=False)}")
    print(f"审计日志路径: {path}")

    events = _load_events(path, since=since, include_health=include_health)
    if not events:
        print("\n暂无匹配的外部调用记录（等待外部 Agent 接入）。")
        return

    http_events = [e for e in events if e.get("event") == "http_request"]
    tool_events = [e for e in events if e.get("event") == "tool_call"]

    print(f"\n--- 概览 (总事件={len(events)} | HTTP={len(http_events)} | MCP Tool={len(tool_events)}) ---")
    if http_events:
        ips = Counter(str(e.get("client_ip") or "-") for e in http_events)
        routes = Counter(f"{e.get('method')} {e.get('path')} [{e.get('status_code')}]" for e in http_events)
        errors_4xx_5xx = [e for e in http_events if int(e.get("status_code") or 0) >= 400]
        print(f"来源 IP 分布: {dict(ips.most_common(10))}")
        print(f"接口状态分布: {dict(routes.most_common(12))}")
        if errors_4xx_5xx:
            print(f"异常 HTTP (4xx/5xx): {len(errors_4xx_5xx)} 次")

    if tool_events:
        by_tool: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for te in tool_events:
            by_tool[str(te.get("tool") or "unknown")].append(te)
        print("\n--- MCP Tool 统计 ---")
        for tname, tlist in sorted(by_tool.items(), key=lambda x: -len(x[1])):
            latencies = [float(x.get("duration_ms") or 0.0) for x in tlist]
            errs = sum(1 for x in tlist if x.get("status") != "ok")
            zeros = sum(
                1
                for x in tlist
                if isinstance(x.get("result_summary"), dict)
                and x["result_summary"].get("zero_results") is True
            )
            avg_ms = sum(latencies) / len(latencies)
            max_ms = max(latencies)
            warn = f"  [0结果={zeros}]" if zeros else ""
            print(f"  {tname:<26} count={len(tlist):<3} err={errs:<2} avg={avg_ms:>6.1f}ms max={max_ms:>6.1f}ms{warn}")

    print(f"\n--- 最近 {min(last, len(events))} 条调用轨迹 ---")
    for ev in events[-last:]:
        print(_format_event_line(ev))


def _follow(path: Path, include_health: bool) -> None:
    print(f"正在实时监听 {path}（按 Ctrl+C 退出）...", flush=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(exist_ok=True)
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        fh.seek(0, 2)
        try:
            while True:
                line = fh.readline()
                if not line:
                    time.sleep(0.25)
                    continue
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not include_health and ev.get("event") == "http_request" and ev.get("path") == "/health":
                    continue
                print(_format_event_line(ev), flush=True)
        except KeyboardInterrupt:
            print("\n已退出实时监听。")


def _rotate(path: Path) -> None:
    if path.is_file() and path.stat().st_size > 0:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        archive = path.with_name(f"{path.stem}.{stamp}{path.suffix}")
        shutil.copy2(path, archive)
        path.write_text("", encoding="utf-8")
        print(f"已归档历史审计日志至：{archive}")
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(exist_ok=True)
        print(f"已准备全新审计日志文件：{path}")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="LCSC MCP 在线服务监测与审计分析工具")
    parser.add_argument("--log", type=Path, default=DEFAULT_LOG_PATH, help="JSONL 审计日志路径")
    parser.add_argument("--since", default=None, help="仅查看最近一段时间（如 15m、2h、1d）")
    parser.add_argument("--last", type=int, default=40, help="时间线最多展示条数，默认 40")
    parser.add_argument("--include-health", action="store_true", help="包含 /health 心跳请求")
    parser.add_argument("-f", "--follow", action="store_true", help="实时流式跟踪外部 Agent 调用")
    parser.add_argument("--rotate", action="store_true", help="归档当前日志并开启干净测试会话")
    args = parser.parse_args(argv)

    if args.rotate:
        _rotate(args.log)
        return
    if args.follow:
        _follow(args.log, include_health=args.include_health)
        return
    _print_summary(
        args.log,
        since=_parse_since(args.since),
        last=max(1, args.last),
        include_health=args.include_health,
    )


if __name__ == "__main__":
    main(sys.argv[1:])
