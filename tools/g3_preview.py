# 壹律从简  www.yilvai.com
# 作者：网络小菜鸟
# 微信：pmfumin

"""写库前的版本级门禁预演（G1 / G2 / G3）。

为什么需要：G3（施行日倒挂）等门禁要等 `weekly_release.py` 跑到 `make_release.py`
才检查，那时库已经写过了，出问题只能回滚。本工具把库读进内存、按计划模拟写入，
再直接调用 `release_gate` 里**同一套**检查函数，因此判定口径与发版门禁完全一致。

用法：
  python tools/g3_preview.py                       # 预览最新计划
  python tools/g3_preview.py reports/xxx.plan.json
  python tools/g3_preview.py --db data/law_data.db --json

退出码：0 通过；1 有门禁失败。
"""
from __future__ import annotations

import argparse
import datetime
import glob
import json
import os
import sqlite3
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parent
sys.path.insert(0, str(_HERE))

import release_gate as rg  # noqa: E402

_SCHEMA = """
CREATE TABLE law_versions (
    id INTEGER PRIMARY KEY,
    norm_name TEXT,
    law_name TEXT,
    publish_date TEXT,
    effective_date TEXT,
    status TEXT,
    superseded_at TEXT
);
"""

_COLS = "id, norm_name, law_name, publish_date, effective_date, status, superseded_at"


def latest_plan(reports_dir: str) -> str:
    files = sorted(glob.glob(os.path.join(reports_dir, "changes-*.plan.json")))
    if not files:
        raise SystemExit("找不到 reports/changes-*.plan.json，请先跑 tools/update.py")
    return files[-1]


def simulate(db_path: str, plan: dict, today: str) -> tuple[sqlite3.Connection, list[str]]:
    src = sqlite3.connect(f"file:{os.path.abspath(db_path)}?mode=ro", uri=True)
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA)
    rows = src.execute(f"SELECT {_COLS} FROM law_versions").fetchall()
    src.close()
    conn.executemany("INSERT INTO law_versions VALUES (?,?,?,?,?,?,?)", [tuple(r) for r in rows])
    next_id = (conn.execute("SELECT COALESCE(MAX(id), 0) FROM law_versions").fetchone()[0] + 1)
    # 计划可能已经写进库里了。对已落库的条目再模拟一遍 = 同一天出现两版，会造出
    # 假的「同日生效」，所以先剔掉，并明确告知只预演了哪部分。
    existing = {
        (r[0], r[1] or "")
        for r in conn.execute("SELECT norm_name, publish_date FROM law_versions")
    }
    already: list[str] = []

    for law in plan.get("laws", []):
        action = law.get("action")
        if action not in ("new", "update"):
            continue
        if (law.get("norm_name"), law.get("publish_date") or "") in existing:
            already.append(f'{law.get("law_name")}（{law.get("publish_date")}）')
            continue
        old_id = law.get("old_version_id")
        if action == "update" and old_id:
            conn.execute(
                "UPDATE law_versions SET status='superseded', superseded_at=? WHERE id=?",
                (f"{today}T00:00:00Z", old_id),
            )
        elif action == "update":
            # 同名旧版存在但计划里没带 id（理论上不会发生）：按名字兜底
            conn.execute(
                "UPDATE law_versions SET status='superseded', superseded_at=? "
                "WHERE norm_name=? AND status='effective'",
                (f"{today}T00:00:00Z", law.get("norm_name")),
            )
        eff = law.get("effective_date") or ""
        status = "pending" if eff and eff > today else "effective"
        conn.execute(
            "INSERT INTO law_versions VALUES (?,?,?,?,?,?,?)",
            (next_id, law.get("norm_name"), law.get("law_name"),
             law.get("publish_date"), eff, status, None),
        )
        next_id += 1
    conn.commit()
    return conn, already


def run(db_path: str, plan: dict, today: str) -> tuple[list[rg.GateResult], list[str]]:
    conn, already = simulate(db_path, plan, today)
    try:
        return ([rg.check_g1(conn, today), rg.check_g2(conn, today), rg.check_g3(conn, today)], already)
    finally:
        conn.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="写库前预演 G1/G2/G3")
    ap.add_argument("plan", nargs="?", help="计划 JSON；省略则取 reports 下最新一份")
    ap.add_argument("--db", default=str(_ROOT / "data" / "law_data.db"))
    ap.add_argument("--reports-dir", default=str(_ROOT / "reports"))
    ap.add_argument("--today", default=datetime.date.today().isoformat())
    ap.add_argument("--json", action="store_true", help="输出 JSON 而非表格")
    args = ap.parse_args()

    plan_path = args.plan or latest_plan(args.reports_dir)
    plan = json.load(open(plan_path, encoding="utf-8"))
    results, already = run(args.db, plan, args.today)

    if already:
        print(f"注意：计划里 {len(already)} 条已在库内（{already[0]} 等），只预演剩余部分。")
    planned = sum(1 for l in plan.get("laws", []) if l.get("action") in ("new", "update"))
    if already and len(already) >= planned:
        print("结论：该计划已全部写入，无需预演；核对现状用 tools/fix_g3_dates.py 或 release_gate。")
        return 2

    failed = [r for r in results if r.status == rg.FAIL]
    if args.json:
        print(json.dumps({
            "plan": os.path.relpath(plan_path, _ROOT),
            "today": args.today,
            "ok": not failed,
            "gates": [
                {"gate": r.gate, "status": r.status, "message": r.message,
                 "stats": r.stats, "samples": r.samples, "findings": r.findings}
                for r in results
            ],
        }, ensure_ascii=False, indent=2))
        return 1 if failed else 0

    print(f"计划 {os.path.relpath(plan_path, _ROOT)} ｜ 基准日 {args.today}")
    for r in results:
        mark = {"pass": "OK  ", "warn": "WARN", "fail": "FAIL"}.get(r.status, r.status)
        print(f"  [{mark}] {r.gate} {r.title}")
        if r.message:
            print(f"         {r.message}")
        for s in r.samples[:6]:
            print(f"         - {s}")
        if len(r.samples) > 6:
            print(f"         … 另 {len(r.samples) - 6} 条")
    if failed:
        print("结论：写库后会被门禁拦下，先修数据。")
        return 1
    print("结论：G1/G2/G3 预演通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
