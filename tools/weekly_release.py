# 壹律从简  www.yilvai.com
# 作者：网络小菜鸟
# 微信：pmfumin

"""每周法规更新编排：定时出对照清单，人工下载并写库后，一条命令打包发版。

两种运行方式：

  定时（launchd 每周日 10:00，只读、不下载）
      python3 tools/weekly_release.py --report
      → tools/mirror_checklist.py 对照镜像/本库/已下载目录
      → 输出「未下载 / 已下载未入库 / 可能缺版本」清单 → 通知

  人工流程（在终端里执行）
      1. 看清单，自己到国家法律法规数据库手下载
      2. python3 tools/import_flk.py --src <下载目录> --inbox inbox/flk
      3. python3 tools/update.py --inbox inbox/flk      # 生成 changes-*.plan.json
      4. python3 tools/weekly_release.py --approve reports/changes-<时间>.plan.json
         → 备份库 → update.py --apply → 增量包 → G1–G11 门禁打包 → gh release 上传

定时任务永远不会下载、也不会改库；写库必须显式带计划文件。
发版任何一步失败都会把库、变更账本、dist 恢复到执行前，不留半成品。

用法：
  python3 tools/weekly_release.py --report
  python3 tools/weekly_release.py --approve reports/changes-20261207T1000.plan.json
  python3 tools/weekly_release.py --approve <plan> --dry-run      # 只跑安全阀和预演
  python3 tools/weekly_release.py --resume                        # 续跑上次未完成的发版
  python3 tools/weekly_release.py --status                        # 查看最后一次状态

环境变量：
  GH_TOKEN / GITHUB_TOKEN   上传 Release 用；未设置时沿用 gh 自己的登录态
"""
from __future__ import annotations

import argparse
import datetime
import glob
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)

PY = sys.executable
DB = os.path.join(_ROOT, "data", "law_data.db")
DIST = os.path.join(_ROOT, "dist")
REPORTS = os.path.join(_ROOT, "reports")
STATE = os.path.join(_ROOT, "state", "weekly-status.json")
LAST_RELEASE = os.path.join(_ROOT, "state", "last-release.json")
LEDGER = os.path.join(_ROOT, "state", "change-ledger.json")
LOG_DIR = os.path.join(_ROOT, "logs")

KEEP_RELEASES = 3

# 安全阀：超过任一阈值就停下等人工，不自动写库。
MAX_NEW_LAWS = 300
MAX_UPDATED_LAWS = 300
MAX_ADDED_ARTICLES = 8000
MAX_REMOVED_ARTICLES = 1500
MAX_FAILED_FILES = 5
MAX_SINGLE_LAW_REMOVED_RATIO = 0.5


# ---------------------------------------------------------------- 基础设施

_LOG_FILE = ""


def log(message: str) -> None:
    stamp = datetime.datetime.now().strftime("%H:%M:%S")
    line = f"[{stamp}] {message}"
    print(line, flush=True)
    if _LOG_FILE:
        try:
            with open(_LOG_FILE, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass


def _env() -> dict:
    env = os.environ.copy()
    extra = "/opt/homebrew/bin:/opt/homebrew/Caskroom/miniforge/base/bin:/usr/local/bin"
    env["PATH"] = extra + ":" + env.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
    env.setdefault("LANG", "zh_CN.UTF-8")
    return env


def _run(cmd: list[str], label: str) -> tuple[int, str]:
    log(f"{label}：{' '.join(shlex.quote(x) for x in cmd)}")
    proc = subprocess.Popen(
        cmd, cwd=_ROOT, env=_env(), stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True, bufsize=1,
    )
    lines: list[str] = []
    assert proc.stdout is not None
    for raw in proc.stdout:
        text = raw.rstrip()
        lines.append(text)
        log("  " + text)
    code = proc.wait()
    return code, "\n".join(lines)


def _tool(name: str, *args: str) -> list[str]:
    return [PY, os.path.join(_ROOT, "tools", name), *args]


def _load_json(path: str, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return default


def _read_last_release() -> dict:
    """上一版发到哪儿了。增量包的起点、min_version 的来处都靠它留痕。"""
    return _load_json(LAST_RELEASE, {}) or {}


def _write_last_release(version: str, tag: str, prev: dict) -> None:
    """记下本次发版，下一次就知道「最后版本是哪个、包是从哪一版往后累积的」。"""
    manifest = _load_json(os.path.join(DIST, "manifest.json"), {}) or {}
    delta = next((a for a in manifest.get("artifacts") or [] if a.get("kind") == "delta"), {})
    record = {
        "version": version,
        "tag": tag,
        "published_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "db_sha256": manifest.get("db_sha256") or "",
        "law_count": manifest.get("law_count"),
        "article_count": manifest.get("article_count"),
        "prev_version": prev.get("version") or "",
        "prev_tag": prev.get("tag") or "",
        "delta_min_version": delta.get("min_version") or "",
        "delta_law_count": delta.get("law_count"),
    }
    os.makedirs(os.path.dirname(LAST_RELEASE), exist_ok=True)
    with open(LAST_RELEASE, "w", encoding="utf-8") as f:
        json.dump(record, f, ensure_ascii=False, indent=1)
        f.write("\n")


def _write_status(status: dict) -> None:
    status = {"updated_at": datetime.datetime.now().astimezone().replace(
        microsecond=0).isoformat(), **status}
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".weekly-", dir=os.path.dirname(STATE))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(status, f, ensure_ascii=False, indent=1)
        os.replace(tmp, STATE)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _notify(title: str, message: str) -> None:
    safe = message.replace('"', "'").replace("\n", " ")[:180]
    try:
        subprocess.run(
            ["osascript", "-e",
             f'display notification "{safe}" with title "{title}"'],
            capture_output=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _read_version(db: str) -> str:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        row = conn.execute(
            "SELECT value FROM corpus_meta WHERE key='corpus_version'").fetchone()
        return row[0] if row else ""
    finally:
        conn.close()


def _read_meta(db: str, key: str, default: str = "") -> str:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        row = conn.execute("SELECT value FROM corpus_meta WHERE key=?", (key,)).fetchone()
        return (row[0] if row else default) or default
    finally:
        conn.close()


def _plan_applied(db: str, plan: dict) -> bool:
    """计划里的新增/修订文件是否都已入库（按 sha256 查 ingest_files）。"""
    shas = [law.get("sha256") for law in plan.get("laws", [])
            if law.get("action") in ("new", "update") and law.get("sha256")]
    if not shas:
        return True
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        for sha in shas:
            if not conn.execute("SELECT 1 FROM ingest_files WHERE sha256=?", (sha,)).fetchone():
                return False
        return True
    finally:
        conn.close()


def _checkpoint(db: str) -> None:
    """打包/备份前把 WAL 落盘，保证复制出来的是一致快照。"""
    try:
        conn = sqlite3.connect(db, timeout=30)
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.close()
    except sqlite3.Error as exc:
        log(f"  [注意] WAL checkpoint 失败：{exc}")


def _backup(db: str, tag: str) -> str:
    _checkpoint(db)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = f"{db}.{tag}-{stamp}"
    try:
        subprocess.run(["cp", "-c", db, dest], check=True, capture_output=True)
        log(f"备份（APFS 克隆）：{dest}")
    except (OSError, subprocess.CalledProcessError):
        shutil.copyfile(db, dest)
        log(f"备份（复制）：{dest}")
    return dest


def _restore(backup: str, db: str) -> None:
    log(f"回滚数据库：{os.path.basename(backup)} → {db}")
    shutil.copyfile(backup, db)
    for suffix in ("-wal", "-shm"):
        side = db + suffix
        if os.path.exists(side):
            os.remove(side)


def _prune_backups(db: str, keep: int = 3) -> None:
    """只留最近几次发版备份，避免 4 GB 的克隆无限堆积。"""
    backups = sorted(glob.glob(f"{db}.bak-weekly-*"), key=os.path.getmtime, reverse=True)
    for old in backups[keep:]:
        os.remove(old)
        log(f"  清理旧备份：{os.path.basename(old)}")


# ---------------------------------------------------------------- 安全阀

def _safety(plan: dict, fetch_report: dict | None) -> tuple[list[str], list[str]]:
    blockers: list[str] = []
    warnings: list[str] = []
    summary = plan.get("summary") or {}

    if fetch_report:
        failed = fetch_report.get("failed") or []
        no_date = fetch_report.get("no_date") or []
        no_eff = fetch_report.get("no_effective") or []
        if len(failed) > MAX_FAILED_FILES:
            blockers.append(f"转换失败 {len(failed)} 份，超过上限 {MAX_FAILED_FILES}")
        elif failed:
            warnings.append(f"转换失败 {len(failed)} 份，已跳过并记录")
        if no_date:
            warnings.append(f"{len(no_date)} 份取不到公布日期，未写入 inbox")
        if no_eff:
            warnings.append(f"{len(no_eff)} 份取不到施行日期，已用公布日期兜底")

    checks = [
        ("new_laws", "新增法规", MAX_NEW_LAWS),
        ("updated_laws", "修订法规", MAX_UPDATED_LAWS),
        ("added_articles", "新增条文", MAX_ADDED_ARTICLES),
        ("removed_articles", "删除条文", MAX_REMOVED_ARTICLES),
    ]
    for key, label, limit in checks:
        value = summary.get(key) or 0
        if value > limit:
            blockers.append(f"{label} {value} 超过安全阀 {limit}")

    suspicious: list[str] = []
    for law in plan.get("laws") or []:
        if law.get("action") not in ("new", "update"):
            continue
        stats = law.get("stats") or {}
        removed = stats.get("removed") or 0
        total = stats.get("total") or 0
        added = stats.get("added") or 0
        old_count = total - added + removed
        if removed >= 10 and old_count and removed / old_count > MAX_SINGLE_LAW_REMOVED_RATIO:
            suspicious.append(f"{law.get('law_name')}：删 {removed}/旧 {old_count} 条")
    if suspicious:
        blockers.append(
            f"{len(suspicious)} 部法规条文删除比例异常（可能是解析失败），"
            f"例如 {suspicious[0]}")

    stale = summary.get("stale_laws") or 0
    if stale:
        warnings.append(f"{stale} 部镜像文本比库里旧，已按 stale 跳过，不会回退版本")
    return blockers, warnings


# ---------------------------------------------------------------- 报告模式

def stage_report(args: argparse.Namespace) -> int:
    """定时任务：只做对照清单，不下载、不写库。"""
    log("=== 每周法规对照（只读，不下载）===")
    code, out = _run(_tool("mirror_checklist.py", "--out-dir", REPORTS, "--json"),
                     "生成对照清单")
    if code != 0:
        _write_status({"stage": "failed", "error": "对照清单生成失败"})
        _notify("法规周更失败", "对照清单生成失败，详见日志")
        return 1

    summary = None
    for line in reversed(out.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            candidate = json.loads(line)
        except json.JSONDecodeError:
            continue
        if "missing_norms" in candidate:
            summary = candidate
            break
    if not summary:
        _write_status({"stage": "failed", "error": "对照清单未输出摘要"})
        _notify("法规周更失败", "对照清单没有输出摘要")
        return 1

    _write_status({
        "stage": "checklist_ready",
        "db_version": _read_version(DB),
        "checklist": summary,
    })
    log(f"未下载 {summary['missing_norms']} 部；已下载未入库 {summary['downloaded_norms']} 部；"
        f"可能缺版本 {summary['version_gap_norms']} 部；已入库 {summary['covered_norms']} 部")
    log(f"清单：{summary['csv']}")
    log(f"报告：{summary['html']}")
    _notify("法规周更",
            f"未下载 {summary['missing_norms']} 部、可能缺版本 "
            f"{summary['version_gap_norms']} 部，清单已生成")
    return 0


# ---------------------------------------------------------------- 发版模式

def _asset_paths(version: str) -> list[str]:
    names = [
        f"law_data-{version}.db.zst",
        f"law_data-{version}.db.gz",
        f"delta-{version}.json.zst",
        f"delta-{version}.json.gz",
        "manifest.json",
    ]
    paths = [os.path.join(DIST, name) for name in names if os.path.isfile(os.path.join(DIST, name))]
    required = [f"law_data-{version}.db", f"delta-{version}.json", "manifest.json"]
    for name in required:
        if not any(os.path.basename(p).startswith(name) for p in paths):
            raise SystemExit(f"缺少发版资产：dist/{name}*（请先跑 make_release.py）")
    return paths


def _summary_law_sections(plan_path: str | None) -> list[str]:
    """把计划里新增/修订的法规逐部列出来，发版页写明「本次更新内容」。

    发版摘要只给了计数，读的人看不到到底动了哪些法；计划文件里其实有，
    顺手摊开即可。计划缺失或格式不对时静默返回空，不影响发版。
    """
    if not plan_path:
        return []
    try:
        with open(plan_path, encoding="utf-8") as f:
            plan = json.load(f)
    except (OSError, ValueError):
        return []
    laws = plan.get("laws") or []
    new = [x for x in laws if x.get("action") == "new"]
    upd = [x for x in laws if x.get("action") == "update"]
    if not new and not upd:
        return []
    lines = []
    if new:
        lines += ["", "## 新增", ""]
        for x in sorted(new, key=lambda y: y.get("publish_date") or "", reverse=True):
            lines.append(
                f"- **{x.get('norm_name') or ''}**（{x.get('publish_date') or '?'} 公布，"
                f"{x.get('effective_date') or '?'} 施行，{len(x.get('articles') or [])} 条）")
    if upd:
        lines += ["", "## 修订", ""]
        groups: dict[str, list[dict]] = {}
        for x in sorted(upd, key=lambda y: y.get("publish_date") or ""):
            groups.setdefault(x.get("publish_date") or "", []).append(x)
        for day, items in groups.items():
            total = sum((x.get("stats") or {}).get("changed", 0) for x in items)
            lines.append(f"**{day or '公布日未知'} 起施行**（{len(items)} 部，共 {total} 条改动）")
            for x in sorted(items, key=lambda y: y.get("norm_name") or ""):
                changed = (x.get("stats") or {}).get("changed", 0)
                lines.append(f"- {x.get('norm_name') or ''} — {changed} 条")
            lines.append("")
    return lines


def _release_notes(version: str, plan_summary: dict, plan_path: str | None = None) -> str:
    manifest = _load_json(os.path.join(DIST, "manifest.json"), {}) or {}
    cutoff = _read_meta(DB, "data_cutoff", "未知")
    delta_min = ""
    for item in manifest.get("artifacts") or []:
        if item.get("kind") == "delta" and item.get("min_version"):
            delta_min = item["min_version"]
            break
    s = plan_summary or {}
    lines = [
        f"# 数据 {version}",
        "",
        f"条文截至 **{cutoff}**。库内 {manifest.get('law_count_total', '?')} 部法规、"
        f"{manifest.get('article_count_total', '?')} 条条文（含历史版本）；"
        f"其中 {manifest.get('law_count', '?')} 部有现行有效版本，"
        f"非废止条文 {manifest.get('article_count', '?')} 条。",
        "",
        f"本次新增 **{s.get('new_laws', 0)}** 部、修订 **{s.get('updated_laws', 0)}** 部；"
        f"新增条文 {s.get('added_articles', 0)} 条、修改 {s.get('changed_articles', 0)} 条、"
        f"删除 {s.get('removed_articles', 0)} 条。",
    ]
    lines += _summary_law_sections(plan_path)
    if delta_min:
        lines += ["", f"**库停在 {delta_min} 或更晚的，下增量包即可，不必重新下全量。**"]
    lines += ["", "正文来自国家法律法规数据库及其原始镜像，条文文字不改写、不补标点。"]
    return "\n".join(lines)


def _gh(*args: str) -> tuple[int, str]:
    return _run(["gh", *args], "gh")


def _publish(version: str, assets: list[str], plan_summary: dict,
             plan_path: str | None = None) -> str:
    tag = f"data-{version}"
    notes = _release_notes(version, plan_summary, plan_path)
    code, out = _gh("release", "view", tag, "--json", "tagName")
    exists = False
    if code == 0:
        try:
            exists = json.loads(out).get("tagName") == tag
        except json.JSONDecodeError:
            exists = False
    if exists:
        log(f"Release {tag} 已存在，覆盖上传")
        code, _ = _gh("release", "upload", tag, *assets, "--clobber")
        if code != 0:
            raise SystemExit("上传资产失败")
        _gh("release", "edit", tag, "--title", f"数据 {version}", "--notes", notes)
    else:
        code, _ = _gh("release", "create", tag, *assets,
                      "--title", f"数据 {version}", "--notes", notes, "--latest")
        if code != 0:
            # 上传中断可能留下半成品 Release，尽力清掉，避免下轮重名冲突。
            if _gh("release", "view", tag, "--json", "tagName")[0] == 0:
                _gh("release", "delete", tag, "--yes")
                log("  已清理本轮新建的半成品 Release")
            raise SystemExit("创建 Release 失败")
    log(f"已发布 https://github.com/{_repo_slug()}/releases/tag/{tag}")
    return tag


def _repo_slug() -> str:
    code, out = _run(["git", "remote", "get-url", "origin"], "读取远端")
    text = out.strip().splitlines()[-1] if out.strip() else ""
    if not text:
        return "unknown/unknown"
    if ":" in text and "@" in text:  # git@github.com:owner/name.git
        return text.split(":")[-1].removesuffix(".git")
    parts = text.rstrip("/").removesuffix(".git").split("/")
    return "/".join(parts[-2:])


def _retention() -> None:
    code, out = _gh("release", "list", "--limit", "100", "--json", "tagName,createdAt")
    if code != 0:
        log("  [注意] 读取 Release 列表失败，跳过保留策略")
        return
    try:
        releases = [r for r in json.loads(out) if (r.get("tagName") or "").startswith("data-")]
        releases.sort(key=lambda r: r.get("createdAt") or "", reverse=True)
    except json.JSONDecodeError:
        return
    for rel in releases[KEEP_RELEASES:]:
        tag = rel["tagName"]
        code, out = _gh("release", "view", tag, "--json", "assets")
        if code != 0:
            continue
        try:
            assets = json.loads(out).get("assets") or []
        except json.JSONDecodeError:
            continue
        for asset in assets:
            name = asset.get("name") or ""
            if name.startswith("law_data-"):
                _gh("release", "delete-asset", tag, name, "--yes")
                log(f"  保留策略：{tag} 的全量包 {name} 已归档删除")


def stage_approve(args: argparse.Namespace) -> int:
    plan_path = os.path.abspath(args.approve or "")
    if not os.path.isfile(plan_path):
        raise SystemExit(f"计划文件不存在：{plan_path}")
    plan = _load_json(plan_path, {}) or {}
    summary = plan.get("summary") or {}
    if not ((summary.get("new_laws") or 0) + (summary.get("updated_laws") or 0)):
        raise SystemExit("计划里没有新增或修订的法规，无需发版。")
    fetch_report = _load_json("/tmp/lawtext/fetch-mirror-report.json")
    blockers, warnings = _safety(plan, fetch_report)
    for warning in warnings:
        log(f"  [注意] {warning}")
    if blockers and not args.force_large:
        for blocker in blockers:
            log(f"  [阻断] {blocker}")
        raise SystemExit("安全阀未通过；确认数据无误后可加 --force-large 再执行。")

    current = _read_version(DB)
    applied = _plan_applied(DB, plan)

    last = _read_last_release()
    log("=== 人工确认发版 ===")
    log(f"计划：{plan_path}")
    log(f"库版本：{current}；计划基于：{plan.get('base_corpus_version')}；已写库：{applied}")
    if last:
        log(f"上一版：{last.get('version') or '?'}（{last.get('tag') or '?'}），"
            f"增量包起点 {last.get('delta_min_version') or '?'}")
    else:
        log(f"上一版：无记录（{os.path.relpath(LAST_RELEASE, _ROOT)} 尚不存在）")

    # 写库会重建 FTS（update.py 的既有行为），回滚日志 + 打包产物峰值接近 10 GB。
    free_gb = shutil.disk_usage(os.path.dirname(DB)).free / (1024 ** 3)
    log(f"磁盘剩余：{free_gb:.1f} GB（要求至少 {args.min_free_gb} GB）")
    if free_gb < args.min_free_gb and not args.dry_run:
        raise SystemExit(
            f"磁盘不足：剩余 {free_gb:.1f} GB，低于 {args.min_free_gb} GB。\n"
            "  写库时 FTS 重建会产生数 GB 回滚日志，打包还要再占约 5 GB。\n"
            "  请先清理 dist/ 旧包或本机其它大文件再执行。")

    if args.dry_run:
        log("dry-run：安全阀已通过，未写库、未打包、未上传。")
        _write_status({"stage": "dry_run_approve", "plan": plan_path,
                       "summary": summary, "warnings": warnings})
        return 0

    if not applied and current != plan.get("base_corpus_version"):
        raise SystemExit(
            f"计划基于库版本 {plan.get('base_corpus_version')}，当前库是 {current}。\n"
            "  请重新跑 --report 生成新计划，避免用旧报告写进新库。")

    db_backup = ledger_backup = ""
    new_version = current
    delta_path = ""
    dist_before = set(os.listdir(DIST)) if os.path.isdir(DIST) else set()
    manifest_before = os.path.join(DIST, "manifest.json")
    manifest_snapshot = b""
    if os.path.isfile(manifest_before):
        with open(manifest_before, "rb") as f:
            manifest_snapshot = f.read()
    try:
        if not applied:
            db_backup = _backup(DB, "bak-weekly")
            code, _ = _run(_tool("update.py", "--apply", plan_path, "--approve"),
                           "写库")
            if code != 0:
                raise SystemExit("update.py 写库失败")
            new_version = _read_version(DB)
            if not new_version or new_version == current:
                raise SystemExit("写库后版本号没有变化，中止发版")
        else:
            log("检测到计划已入库，跳过写库，直接进入打包。")

        if os.path.exists(LEDGER):
            ledger_backup = f"{LEDGER}.bak-weekly-{datetime.datetime.now():%Y%m%d-%H%M%S}"
            shutil.copyfile(LEDGER, ledger_backup)

        delta_path = os.path.join(DIST, f"delta-{new_version}.json")
        os.makedirs(DIST, exist_ok=True)
        delta_args = ["--plan", plan_path, "--db", DB, "--out", delta_path]
        # 写库前的备份就是用户「上一版」的库状态，拿它当基线，增量包才能带上
        # 旧版降级与历史版修补；没有备份（计划早先已写库）时退回老口径。
        if db_backup and os.path.exists(db_backup):
            delta_args += ["--base-db", db_backup]
            log(f"  增量包基线：{os.path.relpath(db_backup, _ROOT)}")
        code, _ = _run(_tool("make_delta.py", *delta_args), "生成增量包")
        if code != 0:
            raise SystemExit("make_delta.py 失败")

        code, _ = _run(_tool("make_release.py", "--db", DB, "--delta", delta_path,
                             "--out-dir", DIST), "门禁校验与打包")
        if code != 0:
            raise SystemExit("make_release.py 门禁未通过")

        assets = _asset_paths(new_version)
        tag = _publish(new_version, assets, summary, plan_path)
        _write_last_release(new_version, tag, last)
        _retention()

        _prune_backups(DB)
        status = {
            "stage": "done",
            "db_version": new_version,
            "plan": plan_path,
            "summary": summary,
            "tag": tag,
            "assets": [os.path.basename(p) for p in assets],
        }
        _write_status(status)
        log("")
        log(f"发版完成：{tag}，库版本 {new_version}")
        _notify("法规发版完成", f"已发布 {tag}，共 {len(assets)} 个资产")
        if args.commit_ledger:
            _commit_ledger(new_version)
        else:
            log("变更账本未提交。需要留痕时执行：")
            log("  git add -- state/change-ledger.json && "
                f"git commit -m \"data(release): 变更账本 {new_version}\" -- state/change-ledger.json")
        return 0
    except BaseException as exc:  # noqa: BLE001 - 失败必须先回滚再抛出
        log(f"[失败] {exc}")
        if db_backup and os.path.exists(db_backup):
            _restore(db_backup, DB)
        if ledger_backup and os.path.exists(ledger_backup):
            shutil.copyfile(ledger_backup, LEDGER)
            log("变更账本已回滚")
        if delta_path and os.path.exists(delta_path) and new_version != current:
            os.remove(delta_path)
        # 打包/上传失败时把 dist 恢复到执行前：manifest 回退，删掉本轮新产出的
        # 全量/增量包，避免下次打包拿错误的上一个版本做基线。
        if manifest_snapshot:
            with open(manifest_before, "wb") as f:
                f.write(manifest_snapshot)
        for name in os.listdir(DIST) if os.path.isdir(DIST) else []:
            if name not in dist_before and name.startswith(("law_data-", "delta-")):
                try:
                    os.remove(os.path.join(DIST, name))
                except OSError:
                    pass
        _write_status({"stage": "failed", "db_version": _read_version(DB),
                       "plan": plan_path, "error": str(exc)})
        _notify("法规发版失败", str(exc))
        raise


def _commit_ledger(version: str) -> None:
    code, _ = _run(["git", "add", "--", "state/change-ledger.json"], "暂存账本")
    if code != 0:
        return
    code, _ = _run(["git", "commit", "-m", f"data(release): 变更账本 {version}",
                    "--", "state/change-ledger.json"], "提交账本")
    if code == 0:
        log("账本已提交（未推送）。")


# ---------------------------------------------------------------- 入口

def main() -> int:
    global _LOG_FILE
    ap = argparse.ArgumentParser(
        description="每周法规更新：定时出对照清单，人工下载并写库后发版",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split("用法：")[1] if "用法：" in __doc__ else None,
    )
    action = ap.add_mutually_exclusive_group()
    action.add_argument("--report", action="store_true",
                        help="定时任务：只出对照清单，不下载、不写库")
    action.add_argument("--approve", metavar="PLAN", help="人工确认：写库、打包、上传")
    action.add_argument("--resume", action="store_true", help="按上次状态续跑")
    action.add_argument("--status", action="store_true", help="查看最后一次状态")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force-large", action="store_true", help="人工确认后放行超出安全阀的变更")
    ap.add_argument("--commit-ledger", action="store_true", help="发版后提交变更账本（不推送）")
    ap.add_argument("--min-free-gb", type=int, default=15,
                    help="发版前要求的最小磁盘剩余空间（GB），默认 15")
    args = ap.parse_args()

    os.makedirs(LOG_DIR, exist_ok=True)
    _LOG_FILE = os.path.join(LOG_DIR, f"weekly-{datetime.date.today():%Y%m%d}.log")

    if args.status:
        print(json.dumps(_load_json(STATE, {"stage": "none"}), ensure_ascii=False, indent=1))
        return 0

    if args.resume:
        state = _load_json(STATE, {}) or {}
        if state.get("stage") == "done":
            print(f"上一轮已发版完成：{state.get('tag')}，无需续跑。")
            return 0
        plan = state.get("plan")
        if not plan or not os.path.isfile(plan):
            raise SystemExit("没有可续跑的计划，请先跑 --report")
        args.approve = plan
        return stage_approve(args)

    if args.approve:
        return stage_approve(args)

    args.report = True
    return stage_report(args)


if __name__ == "__main__":
    sys.exit(main())
