# 壹律从简  www.yilvai.com
"""apply_delta 自测：新版落库后必须把旧现行版降级，不能留两个「现行」。

覆盖三种情形：
  1. 新版已到施行日 → 旧版降 superseded、条文标 repealed，接班指针指向新版；
  2. 重复应用 → 幂等（unchanged，不插重复版本，不重复降级）；
  3. 新版还是 pending → 旧版保持 effective（此刻它仍是现行法）。

用正式库里的真实行做样本（只读），因此不需要造数据。用法：
  python3 tools/apply_delta_selftest.py
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "..", "ingest"))
sys.path.insert(0, _HERE)

from schema import ensure_schema, meta_set  # noqa: E402
from make_delta import _build_version_entry, ARTICLE_FP_FIELDS  # noqa: E402
from apply_delta import apply_delta_file  # noqa: E402

SRC_DB = os.path.normpath(os.path.join(_HERE, "..", "data", "law_data.db"))
NORM = "娄底市仙女寨区域生态环境保护条例"


def _cols(conn, table):
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]


def _copy_version(src, dst, version_id):
    cols = _cols(src, "law_versions")
    row = src.execute(f"SELECT {', '.join(cols)} FROM law_versions WHERE id=?", (version_id,)).fetchone()
    assert row is not None, f"样本版本 {version_id} 不存在"
    dst.execute(f"INSERT INTO law_versions({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", row)
    acols = _cols(src, "law_articles")
    rows = src.execute(f"SELECT {', '.join(acols)} FROM law_articles WHERE version_id=? ORDER BY id",
                       (version_id,)).fetchall()
    dst.executemany(f"INSERT INTO law_articles({', '.join(acols)}) "
                    f"VALUES ({', '.join('?' * len(acols))})", rows)
    return len(rows)


def _reset_effective(conn, version_id):
    """样本行取自正式库，可能已经是 superseded；自测要的是「旧版仍现行」的起点。"""
    conn.execute("UPDATE law_versions SET status='effective', superseded_by=NULL, superseded_at=NULL "
                 "WHERE id=?", (version_id,))
    conn.execute("UPDATE law_articles SET status='effective', repeal_date=NULL, repeal_reason=NULL, "
                 "replaced_by=NULL WHERE version_id=?", (version_id,))


def _mkdb(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    ensure_schema(conn)
    return conn


def main() -> int:
    if not os.path.exists(SRC_DB):
        print(f"跳过：找不到样本库 {SRC_DB}")
        return 0
    src = sqlite3.connect(f"file:{SRC_DB}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    old_id, new_id = 5409, 34456      # 2019 原版 / 2026 修正版
    tmp = tempfile.mkdtemp(prefix="delta-selftest-")
    fails = []
    try:
        # ---------- 情形 1：新版已生效 ----------
        old_db = os.path.join(tmp, "old.db")
        c = _mkdb(old_db)
        n_old = _copy_version(src, c, old_id)
        _reset_effective(c, old_id)
        meta_set(c, "corpus_version", "2026.11.30.1")
        c.commit()

        src2 = _mkdb(os.path.join(tmp, "src.db"))
        _copy_version(src, src2, new_id)
        meta_set(src2, "corpus_version", "2026.12.07.1")
        src2.commit()
        row = src2.execute("SELECT * FROM law_versions WHERE id=?", (new_id,)).fetchone()
        entry = _build_version_entry(src2, row, None)

        delta_path = os.path.join(tmp, "delta.json")
        with open(delta_path, "w", encoding="utf-8") as f:
            json.dump({"schema": 3, "min_version": "2026.11.30.1",
                       "to_version": "2026.12.07.1", "data_cutoff": "2026-11-23",
                       "laws": [entry], "repealed": [], "deleted_versions": [],
                       "summary": {"laws": 1}}, f, ensure_ascii=False)
        res = apply_delta_file(delta_path, old_db, verbose=False)

        c = sqlite3.connect(old_db)
        c.row_factory = sqlite3.Row
        oldv = c.execute("SELECT * FROM law_versions WHERE id=?", (old_id,)).fetchone()
        arts = c.execute("SELECT status, repeal_date, repeal_reason FROM law_articles "
                         "WHERE version_id=?", (old_id,)).fetchall()
        newv = c.execute("SELECT * FROM law_versions WHERE id=?", (new_id,)).fetchone()
        if oldv["status"] != "superseded":
            fails.append(f"旧版未降级：status={oldv['status']!r}")
        if oldv["superseded_by"] != new_id:
            fails.append(f"接班指针不对：{oldv['superseded_by']!r} != {new_id}")
        if not arts or any(a["status"] != "repealed" for a in arts):
            fails.append(f"旧版条文未全部标 repealed：{len(arts)} 条")
        if arts and arts[0]["repeal_date"] != entry["effective_date"]:
            fails.append(f"repeal_date 应为新版施行日，实为 {arts[0]['repeal_date']!r}")
        if newv is None or newv["status"] != "effective":
            fails.append("新版未落成 effective")
        if res.get("demoted_laws") != 1 or res.get("demoted_articles") != n_old:
            fails.append(f"降级计数不对：{res.get('demoted_laws')}/{res.get('demoted_articles')}")

        # ---------- 情形 2：重跑幂等 ----------
        meta_set(c, "corpus_version", "2026.11.30.1")
        c.commit()
        c.close()
        res2 = apply_delta_file(delta_path, old_db, verbose=False)
        c = sqlite3.connect(old_db)
        n_ver = c.execute("SELECT COUNT(*) FROM law_versions WHERE norm_name=?", (NORM,)).fetchone()[0]
        n_eff = c.execute("SELECT COUNT(*) FROM law_versions WHERE norm_name=? AND status='effective'",
                          (NORM,)).fetchone()[0]
        if res2.get("applied") != 0 or res2.get("unchanged") != 1:
            fails.append(f"重跑应为 0 应用/1 跳过，实为 {res2.get('applied')}/{res2.get('unchanged')}")
        if n_ver != 2 or n_eff != 1:
            fails.append(f"重跑后版本数 {n_ver}、现行数 {n_eff} 异常")
        c.close()

        # ---------- 情形 3：新版 pending → 旧版不动 ----------
        pend_db = os.path.join(tmp, "pend.db")
        c = _mkdb(pend_db)
        _copy_version(src, c, old_id)
        _reset_effective(c, old_id)
        meta_set(c, "corpus_version", "2026.11.30.1")
        c.commit()
        pend = json.loads(json.dumps(entry))
        pend["effective_date"] = "2027-06-01"
        pend["status"] = "pending"
        for a in pend["articles"]:
            a["effective_date"] = "2027-06-01"
            a["status"] = "pending"
        pend["version_fp"] = "different-from-local"
        p2 = os.path.join(tmp, "delta-pending.json")
        with open(p2, "w", encoding="utf-8") as f:
            json.dump({"schema": 3, "min_version": "2026.11.30.1",
                       "to_version": "2026.12.07.1", "laws": [pend],
                       "repealed": [], "deleted_versions": []}, f, ensure_ascii=False)
        apply_delta_file(p2, pend_db, verbose=False)
        c = sqlite3.connect(pend_db)
        c.row_factory = sqlite3.Row
        oldv = c.execute("SELECT status FROM law_versions WHERE id=?", (old_id,)).fetchone()
        if oldv["status"] != "effective":
            fails.append(f"pending 新版不应降级旧版，实为 {oldv['status']!r}")
        c.close()
    finally:
        src.close()
        shutil.rmtree(tmp, ignore_errors=True)

    if fails:
        print("自测失败：")
        for f in fails:
            print("  -", f)
        return 1
    print("自测通过：旧版降级 / 重跑幂等 / pending 不动，3 种情形全部符合")
    return 0


if __name__ == "__main__":
    sys.exit(main())
