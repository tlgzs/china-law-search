#!/usr/bin/env python3
"""打印法条 API/MCP 调用周报（Markdown），数据取自 /api/law/metrics。

用法:
    LAW_API_BASE=https://law.yilvai.com LAW_API_TOKEN=xxx \
        python3 tools/mcp_metrics_report.py --days 7
    python3 tools/mcp_metrics_report.py --base http://127.0.0.1:8001 --days 1
"""
from __future__ import annotations

import argparse
import json
import os
import urllib.parse
import urllib.request


def fetch(base: str, token: str, days: int) -> dict:
    url = f"{base.rstrip('/')}/api/law/metrics?" + urllib.parse.urlencode({"days": days})
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(request, timeout=30) as resp:
        return json.load(resp)


def render(report: dict) -> str:
    lines = [f"# 法条服务调用周报（近 {report.get('window_days')} 天）", ""]
    totals = report.get("totals") or {}
    lines += [
        f"- 总调用：{totals.get('calls', 0)}",
        f"- 零结果：{totals.get('zero_result', 0)}（{totals.get('zero_result_rate', 0):.1%}）",
        f"- 错误：{totals.get('errors', 0)}",
        f"- 平均耗时：{totals.get('avg_elapsed_ms', 0):.0f} ms",
        "",
        "| 日期 | 调用 | 零结果 | 零结果率 | 错误 | 平均耗时(ms) |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for day in report.get("days") or []:
        lines.append(
            f"| {day.get('date')} | {day.get('calls', 0)} | {day.get('zero_result', 0)} | "
            f"{day.get('zero_result_rate', 0):.1%} | {day.get('errors', 0)} | {day.get('avg_elapsed_ms', 0):.0f} |"
        )
    lines += ["", "| 端点 | 调用 | 零结果 | 错误 |", "| --- | ---: | ---: | ---: |"]
    for ep in report.get("endpoints") or []:
        lines.append(
            f"| {ep.get('endpoint')} | {ep.get('calls', 0)} | {ep.get('zero_result', 0)} | {ep.get('errors', 0)} |"
        )
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default=os.getenv("LAW_API_BASE", "http://127.0.0.1:8001"))
    parser.add_argument("--token", default=os.getenv("LAW_API_TOKEN", ""))
    parser.add_argument("--days", type=int, default=7)
    args = parser.parse_args()
    print(render(fetch(args.base, args.token, args.days)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
