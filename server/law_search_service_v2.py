"""fmzy 法条查询服务 — SQLite 为主，向量检索可选（LAW_SEARCH_MODE=semantic）。

端口: 8001
数据库:
  - SQLite:   /home/fumin/law_ingest/law_data.db (FTS 全文检索 + 精确查找 + 法条校验)
  - ChromaDB: /home/fumin/lawyer_model/legal_vector_db (仅语义模式加载)
端点:
  GET  /api/law/search?q=X&k=Y&type=Z&status=S&offset=N&region=R
       法条检索（默认 sql 只查 SQLite；status=effective/pending/repealed/all，offset 分页）
  GET  /api/law/article?law_name=X&article_num=Y  精确条号查找（可 include_history=true）
  POST /api/law/verify                         法条批量校验（失败项带 renumber_candidates）
  GET  /api/law/versions?law_name=X            版本沿革（公布/施行/状态/条数）
  GET  /api/law/references?law_name=X&article_num=Y  条文的法条引用及有效性
  GET  /api/law/diff?law_name=X                两版条文增删改（默认现行 vs 上一版）
  GET  /api/law/name-suggest?q=X               法名建议（0 结果的 did_you_mean）
  GET  /api/law/meta                           库版本/数据截止日/分级条数
  GET  /api/law/metrics?days=7                 调用量/零结果率/耗时汇总
  GET  /api/law/stats                          库统计信息
  GET  /api/health                             健康检查（免认证）

认证（v2.2 起强制）：
  - 每渠道独立 Bearer Token，配置于 /home/fumin/law_api_keys.json
  - 启动时读入；token 校验失败 → 401
  - 环境变量 LAW_API_ENFORCE=0 可临时切回软认证（带 token 记来源，不带 token 放行记 unknown）
  - /api/health 始终免认证（监控用）

渠道分级（v2.2 新增）：
  - tier=private（默认）：不限流
  - tier=public：按 IP 限流（rate_limit_per_min + rate_limit_per_day），超过 429+Retry-After
  - 公网分发版律师团用 public 桶（明显标记的 token + 限流），私域版用 private 桶

统计：
  - 每次调用写一条 JSONL 至 /home/fumin/law_call_log.jsonl
  - 字段：ts, client_id, endpoint, query, result_count, elapsed_ms, status, ip, ua
"""

import datetime
import difflib
import json
import logging
import os
import re
import sqlite3
import threading
import time
from collections import defaultdict, deque
from typing import Any

# 离线模式：fmzy 服务器无外网，模型已缓存在本地
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request

from pydantic import BaseModel

import law_state  # 条文状态唯一实现，与 china-law-search-api/server/law_state.py 同源

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(levelname)s: %(message)s")
logger = logging.getLogger("law_search")

# ============================================================
# 配置
# ============================================================

DB_PATH = os.getenv("LAW_DB_PATH", "/home/fumin/law_ingest/law_data_20261108.db")
CHROMA_PATH = "/home/fumin/lawyer_model/legal_vector_db"
COLLECTION_NAME = "chinese_laws"
# 增量补缺集合（独立路径，绝不写入现有损坏库）
GAP_CHROMA_PATH = "/home/fumin/law_ingest/legal_vector_db_gap"
GAP_COLLECTION_NAME = "chinese_laws_gap"
GJGZK_CHROMA_PATH = "/home/fumin/law_ingest/legal_vector_db_gjgzk"
GJGZK_COLLECTION_NAME = "chinese_laws_gjgzk"
EMBEDDING_MODEL = "BAAI/bge-large-zh-v1.5"

# 检索模式：sql = 只查 SQLite（默认，MCP 法条核对场景）；semantic = 向量为主 + SQLite 兜底。
# 可用环境变量 LAW_SEARCH_MODE 覆盖，非法值回落 sql。
_RAW_SEARCH_MODE = (os.getenv("LAW_SEARCH_MODE", "sql") or "sql").strip().lower()
DEFAULT_SEARCH_MODE = _RAW_SEARCH_MODE if _RAW_SEARCH_MODE in ("sql", "semantic") else "sql"

# 认证与统计
API_KEYS_FILE = "/home/fumin/law_api_keys.json"
CALL_LOG_PATH = "/home/fumin/law_call_log.jsonl"
# 强制模式：1=无 token/错 token → 401；0=软认证（仅记来源，不挡）
API_ENFORCE = os.environ.get("LAW_API_ENFORCE", "1") not in ("0", "false", "False", "")


# ============================================================
# API Key 加载与校验
# ============================================================

def load_api_keys() -> dict[str, dict]:
    """读取配置，反转为 {token: meta} 映射。

    两种格式兼容：
      A) {"client_id": "raw_token_string"}      → private tier，不限流
      B) {"client_id": {"token": "...",        → 完整 meta
                        "tier": "public"|"private",
                        "rate_limit_per_min": int,
                        "rate_limit_per_day": int}}

    返回 meta: {client_id, tier, rate_limit_per_min, rate_limit_per_day}
    """
    out: dict[str, dict] = {}
    try:
        with open(API_KEYS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        logger.warning("Failed to load API keys from %s: %s", API_KEYS_FILE, e)
        return out

    for client_id, value in data.items():
        # 跳过以 _ 开头的元数据字段（如 _comment）
        if client_id.startswith("_"):
            continue
        if isinstance(value, str) and value:
            # 旧格式：client_id → raw token，默认 private
            out[value] = {
                "client_id": client_id,
                "tier": "private",
                "rate_limit_per_min": 0,
                "rate_limit_per_day": 0,
            }
        elif isinstance(value, dict):
            tok = value.get("token", "")
            if isinstance(tok, str) and tok:
                out[tok] = {
                    "client_id": client_id,
                    "tier": value.get("tier", "private"),
                    "rate_limit_per_min": int(value.get("rate_limit_per_min", 0)),
                    "rate_limit_per_day": int(value.get("rate_limit_per_day", 0)),
                }
    return out


# ============================================================
# 按 IP 限流（tier=public 才生效）
# ============================================================

# {ip: deque[float]} — 滑动窗口时间戳
_rate_window_min: dict[str, deque] = defaultdict(deque)
_rate_window_day: dict[str, deque] = defaultdict(deque)


def _check_rate_limit(ip: str, per_min: int, per_day: int) -> tuple[bool, int]:
    """返回 (是否通过, retry_after_seconds)。

    - per_min=0 且 per_day=0 → 无限流
    - 超过窗口 → 不通过，retry_after=窗口剩余时间
    - 通过则同时记入两个窗口
    """
    if per_min <= 0 and per_day <= 0:
        return True, 0
    now = time.time()
    # 清过期
    wmin = _rate_window_min[ip]
    wday = _rate_window_day[ip]
    while wmin and now - wmin[0] > 60:
        wmin.popleft()
    while wday and now - wday[0] > 86400:
        wday.popleft()
    # 命中限流
    if per_min and len(wmin) >= per_min:
        return False, max(1, int(60 - (now - wmin[0])))
    if per_day and len(wday) >= per_day:
        return False, max(1, int(86400 - (now - wday[0])))
    # 通过 + 记入
    wmin.append(now)
    wday.append(now)
    return True, 0


# 兼容旧用法：保留 API_KEYS 反向索引（client_id → token 集合）
API_KEYS: dict[str, dict] = load_api_keys()
logger.info(
    "API keys loaded: %d client(s)=%s; enforce=%s",
    len(API_KEYS),
    sorted({m["client_id"] for m in API_KEYS.values()}),
    API_ENFORCE,
)
PUBLIC_CLIENTS = [m["client_id"] for m in API_KEYS.values() if m["tier"] == "public"]
if PUBLIC_CLIENTS:
    logger.info("Public-tier clients (IP rate limited): %s", PUBLIC_CLIENTS)


def _extract_bearer(authorization: str | None) -> str:
    if not authorization:
        return ""
    s = authorization.strip()
    return s[7:] if s.lower().startswith("bearer ") else ""


def verify_token(
    request: Request,
    authorization: str | None = Header(default=None),
) -> str:
    """FastAPI 依赖：从 Authorization 头校验 token，返回 client_id。

    - 强制模式：未带/带错 token → 401
    - 软认证模式（LAW_API_ENFORCE=0）：未带 token → "unknown"；带错 token → 401
    - tier=public 的 client 命中 IP 限流 → 429 + Retry-After
    """
    token = _extract_bearer(authorization)
    if token and token in API_KEYS:
        meta = API_KEYS[token]
        # 公开 tier 走 IP 限流
        if meta["tier"] == "public":
            ip = request.client.host if request.client else "unknown"
            ok, retry = _check_rate_limit(
                ip, meta["rate_limit_per_min"], meta["rate_limit_per_day"]
            )
            if not ok:
                logger.info(
                    "Rate-limited: client=%s ip=%s retry_after=%ds",
                    meta["client_id"], ip, retry,
                )
                raise HTTPException(
                    status_code=429,
                    detail=f"调用频次超限（每 IP {meta['rate_limit_per_min']}/min, "
                           f"{meta['rate_limit_per_day']}/day），请 {retry}s 后重试",
                    headers={"Retry-After": str(retry)},
                )
        return meta["client_id"]

    if API_ENFORCE or token:
        # 强制模式，或软认证下带了错 token（避免错 token 被静默放过）
        raise HTTPException(status_code=401, detail="缺少或无效的 API Token")
    # 软认证 + 未带 token
    return "unknown"


_ARTICLE_TAIL_PATTERN = re.compile(r"第\s*[0-9零〇一二三四五六七八九十百千两]+\s*条.*$")


def _extract_law_name(query: Any) -> str:
    """从查询串中取法名：去书名号和「第X条」及其后的条号描述。"""
    if not isinstance(query, str):
        return ""
    text = normalize_law_name(query)
    return _ARTICLE_TAIL_PATTERN.sub("", text).strip()


def _resolve_matched_law_id(query: Any) -> int | None:
    """查询归因：法名归一化后与 law_name 或 norm_name 任一相等即取现行版 id。

    与 law_state 的版本解析口径一致（law_name / norm_name 任一命中），
    同名歧义时按「现行版优先、生效日期新优先」确定性取一条。
    """
    name = _extract_law_name(query)
    if not name:
        return None
    row = db.execute(
        """SELECT id FROM law_versions
           WHERE law_name = ? OR norm_name = ?
           ORDER BY CASE WHEN status = 'effective' THEN 0 ELSE 1 END,
                    COALESCE(effective_date, publish_date, '') DESC, id DESC
           LIMIT 1""",
        (name, name),
    ).fetchone()
    return int(row["id"]) if row else None


def log_call(
    *,
    client_id: str,
    endpoint: str,
    query: Any,
    result_count: int,
    elapsed_ms: int,
    status: int = 200,
) -> None:
    """追加一条结构化调用日志（JSONL）。失败仅记录 warning，不抛异常。"""
    entry = {
        "ts": datetime.datetime.utcnow().isoformat() + "Z",
        "client_id": client_id,
        "endpoint": endpoint,
        "query": (str(query)[:200] if query is not None else ""),
        "result_count": int(result_count),
        "elapsed_ms": int(elapsed_ms),
        "status": int(status),
        "ip": "",  # 由 uvicorn access log 记录，此处不重复
        # 统计归因：简称与全称都能归到同一条法规记录
        "matched_law_id": _resolve_matched_law_id(query),
    }
    try:
        with open(CALL_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as e:
        logger.warning("Failed to write call log: %s", e)


# ============================================================
# 中文数字转换
# ============================================================

_CN_DIGIT_MAP = {"零": 0, "一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
                  "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNIT_MAP = {"十": 10, "百": 100, "千": 1000, "万": 10000}


def chinese_to_arabic(text: str) -> int:
    result = 0
    temp = 0
    for char in text:
        if char in _CN_DIGIT_MAP:
            temp = _CN_DIGIT_MAP[char]
        elif char in _CN_UNIT_MAP:
            if temp == 0:
                temp = 1
            result += temp * _CN_UNIT_MAP[char]
            temp = 0
    return result + temp


def parse_article_number(text: str) -> int:
    """从条号文本中解析阿拉伯数字，支持中文和阿拉伯数字。"""
    text = text.strip()
    if text.isdigit():
        return int(text)
    match = re.search(r"第?([\u4e00-\u9fa5]+)条?", text)
    if match:
        return chinese_to_arabic(match.group(1))
    match = re.search(r"\d+", text)
    if match:
        return int(match.group(0))
    return 0


def normalize_law_name(name: str) -> str:
    """标准化法律名称，去除书名号。"""
    return name.strip().replace("《", "").replace("》", "").replace("〈", "").replace("〉", "")


# ============================================================
# SQLite 数据库
# ============================================================

def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


db = get_db()


# ============================================================
# ChromaDB 向量库（懒加载）
# ============================================================

_chroma_collection = None
_chroma_gap_collection = None
_chroma_gjgzk_collection = None
_embedding_model = None
_chroma_init_attempted = False
_chroma_available = False


def init_chromadb():
    """懒加载 ChromaDB 和 embedding 模型。只在第一次搜索时初始化。"""
    global _chroma_collection, _chroma_gap_collection, _chroma_gjgzk_collection, _embedding_model, _chroma_init_attempted, _chroma_available

    if _chroma_init_attempted:
        return

    _chroma_init_attempted = True

    if not os.path.exists(CHROMA_PATH):
        logger.warning("ChromaDB path not found: %s", CHROMA_PATH)
        return

    try:
        import chromadb
        from sentence_transformers import SentenceTransformer
        import torch

        device = "cuda" if torch.cuda.is_available() else "cpu"
        logger.info("Initializing ChromaDB (device=%s)...", device)

        client = chromadb.PersistentClient(path=CHROMA_PATH)
        _chroma_collection = client.get_collection(name=COLLECTION_NAME)

        # 增量补缺集合：独立路径，避免写入现有库
        gap_count = 0
        if os.path.exists(GAP_CHROMA_PATH):
            try:
                gap_client = chromadb.PersistentClient(path=GAP_CHROMA_PATH)
                _chroma_gap_collection = gap_client.get_collection(name=GAP_COLLECTION_NAME)
                gap_count = _chroma_gap_collection.count()
            except Exception as gap_err:
                logger.warning("Gap collection unavailable: %s", gap_err)
                _chroma_gap_collection = None

        gjgzk_count = 0
        if os.path.exists(GJGZK_CHROMA_PATH):
            try:
                gjgzk_client = chromadb.PersistentClient(path=GJGZK_CHROMA_PATH)
                _chroma_gjgzk_collection = gjgzk_client.get_collection(name=GJGZK_COLLECTION_NAME)
                gjgzk_count = _chroma_gjgzk_collection.count()
            except Exception as gjgzk_err:
                logger.warning("GJGZK collection unavailable: %s", gjgzk_err)
                _chroma_gjgzk_collection = None

        _embedding_model = SentenceTransformer(EMBEDDING_MODEL, device=device)

        count = _chroma_collection.count()
        _chroma_available = True
        logger.info("ChromaDB ready: %d records (+gap %d, +gjgzk %d), model=%s",
                    count, gap_count, gjgzk_count, EMBEDDING_MODEL)

    except Exception as e:
        logger.warning("ChromaDB initialization failed: %s (falling back to SQLite FTS)", e)
        _chroma_available = False


# ============================================================
# FastAPI 应用
# ============================================================

app = FastAPI(title="FMZY Law Search", version="2.1.0")

# ============================================================
# 库元信息缓存 / 法名建议
# ============================================================

_CORPUS_META_CACHE: dict[str, Any] = {"loaded_at": 0.0, "data": {}}
_LAW_NAMES_CACHE: dict[str, Any] = {"loaded_at": 0.0, "names": []}


def _corpus_meta() -> dict[str, str]:
    """读取 corpus_meta（60 秒缓存；库文件被整库替换后最多 60 秒生效）。"""
    now = time.time()
    if now - float(_CORPUS_META_CACHE.get("loaded_at") or 0.0) < 60 and _CORPUS_META_CACHE["data"]:
        return dict(_CORPUS_META_CACHE["data"])
    try:
        rows = db.execute("SELECT key, value FROM corpus_meta").fetchall()
        data = {r["key"]: r["value"] for r in rows}
    except Exception:
        data = {}
    _CORPUS_META_CACHE.update({"loaded_at": now, "data": data})
    return dict(data)


def _all_law_names() -> list[tuple[str, str]]:
    """(法定全称, 简称) 列表，1 小时缓存，供法名建议用。"""
    now = time.time()
    if now - float(_LAW_NAMES_CACHE.get("loaded_at") or 0.0) < 3600 and _LAW_NAMES_CACHE["names"]:
        return list(_LAW_NAMES_CACHE["names"])
    try:
        rows = db.execute(
            "SELECT DISTINCT law_name, norm_name FROM law_versions "
            "WHERE law_name IS NOT NULL AND law_name != ''"
        ).fetchall()
        names = [(r["law_name"], r["norm_name"] or "") for r in rows]
    except Exception:
        names = []
    _LAW_NAMES_CACHE.update({"loaded_at": now, "names": names})
    return list(names)


def _law_name_suggestions(q: str, limit: int = 5) -> list[str]:
    """0 结果时给出「库里相近的法名」：先包含匹配，再按相似度排序。"""
    raw = normalize_law_name(q or "")
    if not raw:
        return []
    stripped = raw.replace("中华人民共和国", "")
    names = _all_law_names()
    seen: set[str] = set()
    scored: list[tuple[float, str]] = []
    for law_name, norm in names:
        short = norm or law_name
        base = short.replace("中华人民共和国", "")
        if short in seen:
            continue
        haystack = f"{short} {law_name} {base}"
        if stripped and stripped in haystack:
            ratio = 1.0
        elif abs(len(base) - len(stripped)) > 8:
            continue
        else:
            ratio = difflib.SequenceMatcher(None, stripped, base).ratio()
        if ratio < 0.45:
            continue
        seen.add(short)
        scored.append((ratio, law_name if len(law_name) <= 40 else short))
    scored.sort(key=lambda item: (-item[0], len(item[1])))
    out: list[str] = []
    for _, name in scored:
        if name not in out:
            out.append(name)
        if len(out) >= limit:
            break
    return out


# ============================================================
# API: 库元信息 / 版本沿革 / 法名建议 / 法条引用 / 版本差异
# ============================================================

_ARTICLE_COUNTS: dict[str, Any] = {"data": None, "loading": False, "loaded_at": 0.0}
_ARTICLE_COUNTS_LOCK = threading.Lock()


def _load_article_counts() -> None:
    """后台线程统计条文状态分布：1.39M 行全表扫描约 10-15 秒，不能阻塞请求。"""
    import sqlite3

    with _ARTICLE_COUNTS_LOCK:
        if _ARTICLE_COUNTS["loading"]:
            return
        _ARTICLE_COUNTS["loading"] = True
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS c FROM law_articles GROUP BY status"
            ).fetchall()
            data = {(row["status"] or "unknown"): int(row["c"]) for row in rows}
        finally:
            conn.close()
        _ARTICLE_COUNTS.update({"data": data, "loaded_at": time.time()})
    except Exception as exc:  # 统计失败不影响版本/截止日返回
        logger.warning("article counts failed: %s", exc)
    finally:
        _ARTICLE_COUNTS["loading"] = False


def _ensure_article_counts() -> dict[str, int] | None:
    data = _ARTICLE_COUNTS["data"]
    if data is not None:
        return data  # type: ignore[return-value]
    if not _ARTICLE_COUNTS["loading"]:
        threading.Thread(target=_load_article_counts, daemon=True).start()
    return None


@app.get("/api/law/meta")
async def law_meta(client_id: str = Depends(verify_token)):
    """库版本、数据截止日与分级条数，供调用方标注数据时效。"""
    meta = _corpus_meta()
    article_counts = _ensure_article_counts()
    law_counts = {
        (row["status"] or "unknown"): int(row["c"])
        for row in db.execute(
            "SELECT status, COUNT(DISTINCT norm_name) AS c FROM law_versions GROUP BY status"
        )
    }
    return {
        "corpus_version": meta.get("corpus_version", ""),
        "data_cutoff": meta.get("data_cutoff", ""),
        "snapshot_date": meta.get("snapshot_date", ""),
        "schema_version": meta.get("schema_version", ""),
        "article_counts": article_counts,
        "article_total": sum(article_counts.values()) if article_counts else None,
        "article_counts_ready": article_counts is not None,
        "law_counts": law_counts,
        "law_total": sum(law_counts.values()),
        "server_time": datetime.datetime.now().isoformat(timespec="seconds"),
    }


@app.get("/api/law/versions")
async def law_versions(
    law_name: str = Query(..., min_length=1),
    client_id: str = Depends(verify_token),
):
    """一部法的版本沿革：各版公布/施行/状态/条数/是否现行。"""
    law = law_state.classify_law(db, _law_name_candidates(law_name))
    if not law:
        return {
            "error": "not_found",
            "law_name": law_name,
            "candidates": _law_name_suggestions(law_name, 5),
        }
    return {
        "law_name": law["law_name"],
        "law_status": law["law_status"],
        "repeal_date": law.get("repeal_date") or "",
        "repeal_reason": law.get("repeal_reason") or "",
        "current_version_id": (law.get("current_version") or {}).get("version_id"),
        "versions": law["versions"],
    }


@app.get("/api/law/name-suggest")
async def law_name_suggest(
    q: str = Query(..., min_length=1),
    limit: int = Query(default=5, ge=1, le=10),
    client_id: str = Depends(verify_token),
):
    """法名建议（0 结果的 did_you_mean）。"""
    return {"query": q, "candidates": _law_name_suggestions(q, limit)}


_LAW_REF_PATTERN = re.compile(
    r"《([^》]{2,60})》\s*第\s*([0-9零〇一二三四五六七八九十百千两]+)\s*条"
)
_SELF_REF_PATTERN = re.compile(
    r"本(?:法|条例|规定|办法|规则|决定)第\s*([0-9零〇一二三四五六七八九十百千两]+)\s*条"
)
_LAW_TITLE_PATTERN = re.compile(r"《([^》]{2,60})》")


def _resolve_target_article(law_name: str, article_num: int, fallback_name: str) -> dict:
    law = law_state.classify_law(db, _law_name_candidates(law_name))
    if not law:
        return {"target_law_name": fallback_name, "resolved": False}
    current = law.get("current_version") or {}
    row = None
    if current.get("version_id"):
        row = db.execute(
            "SELECT article_number FROM law_articles "
            "WHERE version_id = ? AND article_number_num = ? "
            "AND (status IS NULL OR status != 'repealed') LIMIT 1",
            (current["version_id"], article_num),
        ).fetchone()
    return {
        "target_law_name": law["law_name"],
        "target_article_number": row["article_number"] if row else "",
        "resolved": bool(row),
        "target_law_status": law["law_status"],
    }


@app.get("/api/law/references")
async def law_references(
    law_name: str = Query(..., min_length=1),
    article_num: int = Query(..., ge=1),
    client_id: str = Depends(verify_token),
):
    """某一条文引用了哪些《法》第X条 / 本法第X条，并校验被引条文是否存在。"""
    item = law_state.resolve_article(
        db,
        _law_name_candidates(law_name),
        article_num,
        "",
        include_history=True,
        article_number_text=f"第{article_num}条",
    )
    if not item or item.get("error") == "not_found":
        return {
            "error": "not_found",
            "law_name": law_name,
            "article_num": article_num,
            "candidates": _law_name_suggestions(law_name, 5),
        }

    content = item.get("content") or ""
    refs: list[dict] = []
    seen: set[tuple[str, int]] = set()

    for match in _LAW_REF_PATTERN.finditer(content):
        target = match.group(1).strip()
        num = parse_article_number(match.group(2))
        key = (normalize_law_name(target), num)
        if num <= 0 or key in seen:
            continue
        seen.add(key)
        resolved = _resolve_target_article(target, num, target)
        refs.append(
            {
                "kind": "other_law",
                "raw": match.group(0),
                "target_law_name": resolved["target_law_name"],
                "target_article_num": num,
                "target_article_number": resolved.get("target_article_number", ""),
                "resolved": resolved["resolved"],
                "target_law_status": resolved.get("target_law_status", ""),
            }
        )

    for match in _SELF_REF_PATTERN.finditer(content):
        num = parse_article_number(match.group(1))
        if num <= 0 or num == article_num:
            continue
        key = (normalize_law_name(item["law_name"]), num)
        if key in seen:
            continue
        seen.add(key)
        version = item.get("version") or {}
        row = db.execute(
            "SELECT article_number, status FROM law_articles "
            "WHERE version_id = ? AND article_number_num = ? LIMIT 1",
            (version.get("version_id"), num),
        ).fetchone()
        refs.append(
            {
                "kind": "same_law",
                "raw": match.group(0),
                "target_law_name": item["law_name"],
                "target_article_num": num,
                "target_article_number": row["article_number"] if row else "",
                "resolved": bool(row) and (row["status"] or "effective") != "repealed",
                "target_law_status": item.get("law_status", ""),
            }
        )

    # 只引法名、没写条号的引用也列出来（知道引了哪部法本身有用）
    for match in _LAW_TITLE_PATTERN.finditer(content):
        target = match.group(1).strip()
        tail = content[match.end(): match.end() + 8]
        if re.match(r"\s*第\s*[0-9零〇一二三四五六七八九十百千两]+\s*条", tail):
            continue  # 已由 _LAW_REF_PATTERN 处理
        key = (normalize_law_name(target), 0)
        if key in seen:
            continue
        seen.add(key)
        resolved = _resolve_target_article(target, 0, target)
        refs.append(
            {
                "kind": "law_citation",
                "raw": match.group(0),
                "target_law_name": resolved["target_law_name"],
                "target_article_num": None,
                "target_article_number": "",
                "resolved": bool(law_state.classify_law(db, _law_name_candidates(target))),
                "target_law_status": resolved.get("target_law_status", ""),
            }
        )

    return {
        "law_name": item["law_name"],
        "article_number": item["article_number"],
        "article_status": item.get("article_status", ""),
        "citation_valid": item.get("citation_valid"),
        "count": len(refs),
        "references": refs,
    }


_METRICS_TAIL_BYTES = 8 * 1024 * 1024


def _read_call_log_tail(max_bytes: int = _METRICS_TAIL_BYTES) -> list[dict]:
    """只读调用日志尾部（默认 8 MB），避免把整年日志读进内存。"""
    path = os.environ.get("LAW_CALL_LOG_PATH", CALL_LOG_PATH)
    try:
        size = os.path.getsize(path)
    except OSError:
        return []
    try:
        with open(path, "rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                fh.readline()  # 丢掉半行
            raw = fh.read()
    except OSError:
        return []
    entries: list[dict] = []
    for line in raw.splitlines():
        try:
            entry = json.loads(line)
        except Exception:
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    return entries


@app.get("/api/law/metrics")
async def law_metrics(
    days: int = Query(default=7, ge=1, le=90),
    client_id: str = Depends(verify_token),
):
    """调用量/零结果率/耗时的按日、按端点汇总，供周报与异常发现。"""
    now = datetime.datetime.now(datetime.timezone.utc)
    since = now - datetime.timedelta(days=days)
    entries = _read_call_log_tail()

    by_day: dict[str, dict] = {}
    by_endpoint: dict[str, dict] = {}
    for entry in entries:
        raw_ts = entry.get("ts")
        if not isinstance(raw_ts, str):
            continue
        try:
            ts = datetime.datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
        except ValueError:
            continue
        if ts < since:
            continue
        day = ts.date().isoformat()
        endpoint = str(entry.get("endpoint") or "unknown")
        status = int(entry.get("status") or 200)
        count = int(entry.get("result_count") or 0)
        elapsed = int(entry.get("elapsed_ms") or 0)
        for bucket in (by_day.setdefault(day, {}), by_endpoint.setdefault(endpoint, {})):
            bucket["calls"] = bucket.get("calls", 0) + 1
            bucket["zero_result"] = bucket.get("zero_result", 0) + (1 if count == 0 else 0)
            bucket["errors"] = bucket.get("errors", 0) + (1 if status >= 400 else 0)
            bucket["elapsed_ms_total"] = bucket.get("elapsed_ms_total", 0) + elapsed
        by_day[day]["elapsed_ms_total"] = by_day[day].get("elapsed_ms_total", 0)
        by_endpoint[endpoint]["elapsed_ms_total"] = by_endpoint[endpoint].get("elapsed_ms_total", 0)

    def finalize(bucket: dict) -> dict:
        calls = bucket.get("calls", 0) or 1
        return {
            "calls": bucket.get("calls", 0),
            "zero_result": bucket.get("zero_result", 0),
            "zero_result_rate": round(bucket.get("zero_result", 0) / calls, 4),
            "errors": bucket.get("errors", 0),
            "avg_elapsed_ms": round(bucket.get("elapsed_ms_total", 0) / calls, 1),
        }

    meta = _corpus_meta()
    return {
        "window_days": days,
        "since": since.isoformat(timespec="seconds"),
        "data_version": meta.get("corpus_version", ""),
        "log_tail_entries": len(entries),
        "by_day": {day: finalize(bucket) for day, bucket in sorted(by_day.items())},
        "by_endpoint": {name: finalize(bucket) for name, bucket in by_endpoint.items()},
        "totals": finalize(
            {
                key: sum(bucket.get(key, 0) for bucket in by_endpoint.values())
                for key in ("calls", "zero_result", "errors", "elapsed_ms_total")
            }
        ),
        "generated_at": now.isoformat(timespec="seconds"),
    }


def _preview(text: str | None, limit: int = 80) -> str:
    value = (text or "").strip().replace("\n", " ")
    return value if len(value) <= limit else value[:limit] + "…"


def _version_article_map(version_id: int) -> dict[tuple[int, str], dict]:
    rows = db.execute(
        "SELECT article_number, article_number_num, article_suffix, content, status "
        "FROM law_articles WHERE version_id = ?",
        (version_id,),
    ).fetchall()
    out: dict[tuple[int, str], dict] = {}
    for row in rows:
        num = row["article_number_num"]
        if num is None:
            continue
        out[(int(num), row["article_suffix"] or "")] = {
            "article_number": row["article_number"],
            "content": row["content"] or "",
            "status": row["status"] or "effective",
        }
    return out


@app.get("/api/law/diff")
async def law_diff(
    law_name: str = Query(..., min_length=1),
    from_id: int | None = Query(default=None),
    to_id: int | None = Query(default=None),
    max_items: int = Query(default=200, ge=1, le=1000),
    client_id: str = Depends(verify_token),
):
    """两个版本之间条文的增、删、改。默认比较最新版与上一版。"""
    law = law_state.classify_law(db, _law_name_candidates(law_name))
    if not law:
        return {
            "error": "not_found",
            "law_name": law_name,
            "candidates": _law_name_suggestions(law_name, 5),
        }
    versions = sorted(law["versions"], key=lambda v: (v["publish_date"] or "", v["version_id"]))
    by_id = {v["version_id"]: v for v in versions}
    to_version = by_id.get(to_id) if to_id else (law.get("current_version") or versions[-1])
    if to_version is None:
        return {"error": "version_not_found", "law_name": law["law_name"]}
    if from_id:
        from_version = by_id.get(from_id)
    else:
        index = versions.index(to_version)
        from_version = versions[index - 1] if index > 0 else None
    if from_version is None:
        others = [v for v in versions if v["version_id"] != to_version["version_id"]]
        if others:
            latest_other = others[-1]
            hint = (
                "默认比较「当前现行版」与它的上一版；当前版本没有上一版。"
                f"该法另有 {len(others)} 个版本（如 version_id={latest_other['version_id']}"
                f"，status={latest_other['status']}，公布 {latest_other['publish_date'] or '未知'}"
                f"、施行 {latest_other['effective_date'] or '未知'}）。"
                "如需对比，请显式传 from_version_id / to_version_id（接口参数 from_id / to_id）。"
            )
        else:
            hint = "该法只有一个版本，没有可对比的版本。"
        return {
            "error": "no_previous_version",
            "law_name": law["law_name"],
            "to": to_version,
            "available_versions": versions,
            "hint": hint,
        }

    old = _version_article_map(from_version["version_id"])
    new = _version_article_map(to_version["version_id"])

    added_keys = [k for k in new if k not in old]
    removed_keys = [k for k in old if k not in new]
    changed_keys = [
        k for k in new
        if k in old and (new[k]["content"] or "") != (old[k]["content"] or "")
    ]

    def order(keys: list[tuple[int, str]]) -> list[tuple[int, str]]:
        return sorted(keys)[:max_items]

    added = [
        {
            "article_number": new[k]["article_number"],
            "num": k[0],
            "preview": _preview(new[k]["content"]),
        }
        for k in order(added_keys)
    ]
    removed = [
        {
            "article_number": old[k]["article_number"],
            "num": k[0],
            "preview": _preview(old[k]["content"]),
        }
        for k in order(removed_keys)
    ]
    changed = [
        {
            "article_number": new[k]["article_number"],
            "num": k[0],
            "from_preview": _preview(old[k]["content"]),
            "to_preview": _preview(new[k]["content"]),
        }
        for k in order(changed_keys)
    ]
    return {
        "law_name": law["law_name"],
        "from": from_version,
        "to": to_version,
        "summary": {
            "added": len(added_keys),
            "removed": len(removed_keys),
            "changed": len(changed_keys),
            "old_articles": len(old),
            "new_articles": len(new),
        },
        "added": added,
        "removed": removed,
        "changed": changed,
        "truncated": {
            "added": len(added_keys) > len(added),
            "removed": len(removed_keys) > len(removed),
            "changed": len(changed_keys) > len(changed),
        },
    }



@app.get("/health")
async def health():
    """健康检查 — 返回双库状态。免认证。"""
    result: dict[str, Any] = {
        "status": "ok",
        "version": "2.2.0",
        "api_enforce": API_ENFORCE,
        "clients": sorted({m["client_id"] for m in API_KEYS.values()}),
        "public_clients": PUBLIC_CLIENTS,
    }

    # SQLite 状态
    try:
        sqlite_count = db.execute("SELECT COUNT(*) FROM law_articles").fetchone()[0]
        result["sqlite"] = {"status": "ok", "count": sqlite_count}
    except Exception as e:
        result["sqlite"] = {"status": "error", "message": str(e)}
        result["status"] = "degraded"

    # ChromaDB 状态
    if _chroma_available and _chroma_collection:
        try:
            chroma_count = _chroma_collection.count()
            result["chromadb"] = {"status": "ok", "count": chroma_count}
        except Exception as e:
            result["chromadb"] = {"status": "error", "message": str(e)}
            result["status"] = "degraded"
    else:
        result["chromadb"] = {"status": "not_initialized"}

    if _chroma_gap_collection is not None:
        try:
            result["chromadb_gap"] = {"status": "ok", "count": _chroma_gap_collection.count()}
        except Exception as e:
            result["chromadb_gap"] = {"status": "error", "message": str(e)}
    else:
        result["chromadb_gap"] = {"status": "not_initialized"}

    if _chroma_gjgzk_collection is not None:
        try:
            result["chromadb_gjgzk"] = {"status": "ok", "count": _chroma_gjgzk_collection.count()}
        except Exception as e:
            result["chromadb_gjgzk"] = {"status": "error", "message": str(e)}
    else:
        result["chromadb_gjgzk"] = {"status": "not_initialized"}

    result["embedding_model"] = EMBEDDING_MODEL if _chroma_available else None
    return result


# ============================================================
# 整部法规查询：纯法名分档返回
# ============================================================

# 纯法名识别口径与 yilvai law_service.is_law_title_query 保持一致
_TITLE_SUFFIX_PATTERN = re.compile(r"(法典|法|条例|规定|办法|通则|细则|规则|决定|解释|准则)$")
_TITLE_DECORATION_PATTERN = re.compile(r"[《》〈〉\s]")
_TITLE_SENTENCE_PATTERN = re.compile(r"[，,。；;：:、？！?!]")
_TITLE_MAX_LENGTH = 60

# 分档与出口闸：现行版 ≤20 条且正文合计 ≤8000 字符才整部返回；
# 其余一律目录模式，目录最多列 50 条并附总条数，避免整部返回超长响应。
TITLE_FULL_MAX_ARTICLES = 20
TITLE_FULL_MAX_CONTENT_CHARS = 8000
TITLE_OUTLINE_MAX_ITEMS = 50


def _is_law_title_query(q: str) -> bool:
    """只包含法规名称（无句读、以法规后缀结尾）时返回 True。"""
    cleaned = _TITLE_DECORATION_PATTERN.sub("", q or "")
    if len(cleaned) < 3 or len(cleaned) > _TITLE_MAX_LENGTH:
        return False
    if _TITLE_SENTENCE_PATTERN.search(cleaned):
        return False
    return bool(_TITLE_SUFFIX_PATTERN.search(cleaned))


def _first_sentence(content: str, limit: int = 60) -> str:
    """目录用正文首句：取首个句读，超长再截断，避免目录本身过长。"""
    text = (content or "").strip()
    if not text:
        return ""
    match = re.search(r"[。；;！!？?]", text)
    sentence = text[:match.start() + 1] if match else text
    return sentence if len(sentence) <= limit else sentence[:limit] + "…"


def _canonical_law_name(name: str) -> str:
    """把库内简称换成全称；未命中返回原名，保证简称与全称检索结果一致。"""
    row = db.execute(
        """SELECT law_name FROM law_versions
           WHERE law_name = ? OR norm_name = ?
           ORDER BY CASE WHEN status = 'effective' THEN 0 ELSE 1 END,
                    COALESCE(effective_date, publish_date, '') DESC, id DESC
           LIMIT 1""",
        (name, name),
    ).fetchone()
    return row["law_name"] if row else name


def _law_name_variants(law_name: str) -> set[str]:
    """法名的可比形态：库内全称与简称（norm_name）都算精确命中。

    norm_name 是法规表自带的常用简称（如「民法典」），无需额外别名表。
    """
    variants = {normalize_law_name(law_name)}
    row = db.execute(
        """SELECT norm_name FROM law_versions
           WHERE law_name = ?
           ORDER BY CASE WHEN status = 'effective' THEN 0 ELSE 1 END,
                    COALESCE(effective_date, publish_date, '') DESC, id DESC
           LIMIT 1""",
        (law_name,),
    ).fetchone()
    if row and row["norm_name"]:
        variants.add(normalize_law_name(row["norm_name"]))
    variants.discard("")
    return variants


def _search_title_in_sqlite(q: str) -> dict | None:
    """纯法名查询：按现行版本整部返回或返回目录。

    返回 None 表示无法在库内精确定位该法名，调用方回退普通 FTS 检索，
    行为与改动前一致。
    """
    title = normalize_law_name(q)
    law = law_state.classify_law(db, _law_name_candidates(title))
    # 只认精确法名：库内全称或 norm_name 简称都算命中；模糊名仍走原检索，
    # 避免「城市绿化管理条例」随便命中某市条例
    if not law or title not in _law_name_variants(law["law_name"]):
        return None
    current = law.get("current_version")
    if not current:
        return None

    rows = db.execute(
        """SELECT article_number, article_number_num, chapter, section, content,
                  publish_date, effective_date
           FROM law_articles
           WHERE version_id = ? AND (status IS NULL OR status != 'repealed')
           ORDER BY article_number_num ASC, COALESCE(article_suffix, '') ASC""",
        (current["version_id"],),
    ).fetchall()
    if not rows:
        return None

    meta_row = db.execute(
        "SELECT law_type, law_type_label FROM law_articles WHERE version_id = ? "
        "ORDER BY id DESC LIMIT 1",
        (current["version_id"],),
    ).fetchone()
    law_type = (meta_row["law_type"] or "") if meta_row else ""
    law_type_label = (meta_row["law_type_label"] or "") if meta_row else ""

    info = {
        "law_name": law["law_name"],
        "version_publish_date": current.get("publish_date", ""),
        "version_effective_date": current.get("effective_date", ""),
        "article_count": len(rows),
        "law_status": law["law_status"],
    }

    total_chars = sum(len(r["content"] or "") for r in rows)
    full = (
        len(rows) <= TITLE_FULL_MAX_ARTICLES
        and total_chars <= TITLE_FULL_MAX_CONTENT_CHARS
    )
    # 目录模式最多列 50 条，总条数始终放在 metadata / notice 里
    listed_rows = rows if full else rows[:TITLE_OUTLINE_MAX_ITEMS]

    items: list[dict] = []
    for index, r in enumerate(listed_rows):
        item = {
            "law_name": law["law_name"],
            "law_type": law_type,
            "law_type_label": law_type_label,
            "article_number": r["article_number"],
            "article_num": r["article_number_num"],
            "chapter": r["chapter"] or "",
            "section": r["section"] or "",
            "content": (r["content"] or "") if full else None,
            "publish_date": r["publish_date"] or current.get("publish_date", ""),
            "effective_date": r["effective_date"] or current.get("effective_date", ""),
            "score": None,
        }
        if full:
            # 全文模式条数有限，逐条带法规元信息，任一条都能独立说明出处
            item["metadata"] = {**info, "return_mode": "full"}
        else:
            # 目录模式不返回全文，首句只放 metadata，避免被当成完整条文引用
            first_sentence = _first_sentence(r["content"])
            if index == 0:
                item["metadata"] = {**info, "first_sentence": first_sentence, "return_mode": "outline"}
            else:
                item["metadata"] = {"first_sentence": first_sentence}
        items.append(item)

    if full:
        notice = None
    elif len(listed_rows) < len(rows):
        notice = (
            f"《{law['law_name']}》现行版共 {len(rows)} 条，"
            f"目录仅列前 {len(listed_rows)} 条；要看哪条请给条号。"
        )
    else:
        notice = f"《{law['law_name']}》现行版共 {len(rows)} 条，已列目录；要看哪条请给条号。"

    return {
        "items": items,
        "total": len(rows),
        "engine": "sqlite_title_full" if full else "sqlite_title_outline",
        "notice": notice,
    }


# ============================================================
# API: 语义检索
# ============================================================

@app.get("/api/law/search")
async def search_laws(
    q: str = Query(..., min_length=1),
    k: int = Query(default=10, ge=1, le=100),
    type: str | None = Query(default=None),
    mode: str | None = Query(default=None, pattern="^(sql|semantic)$"),
    status: str | None = Query(default=None, pattern="^(effective|pending|repealed|all)$"),
    offset: int = Query(default=0, ge=0),
    region: str | None = Query(default=None),
    client_id: str = Depends(verify_token),
):
    """法条检索。默认 sql 模式只查 SQLite；semantic 模式向量为主 + SQLite 兜底。

    status: effective（默认，只查现行）/ pending / repealed / all
    offset/region: 分页；region 按省份、城市或法规名过滤
    """
    start = time.time()
    effective_mode = (mode or DEFAULT_SEARCH_MODE).strip().lower()
    if effective_mode not in ("sql", "semantic"):
        effective_mode = "sql"
    # 语义索引只有现行版；查待生效/废止/全部时强制走 SQL
    if (status or "effective").strip().lower() not in ("", "effective"):
        effective_mode = "sql"

    items: list[dict] = []
    engine = "sqlite_fts"
    notice: str | None = None
    total = 0

    if effective_mode == "sql":
        # 纯法名查询走整部分档返回；定位不到精确法名时回退普通 FTS。
        want_status = _normalize_status(status)
        title_payload = (
            _search_title_in_sqlite(q)
            if want_status == "effective" and _is_law_title_query(q)
            else None
        )
        if title_payload is not None and not (region or "").strip():
            # 目录模式最多 50 条，分页在已返回的条目上切片，total 仍是现行版真实条数
            items = title_payload["items"][offset: offset + k]
            engine = title_payload["engine"]
            notice = title_payload["notice"]
            # 目录模式 items 已截断，total 必须是现行版真实条数
            total = title_payload["total"]
        else:
            # MCP 法条核对场景：完全跳过 ChromaDB 与 embedding，只查 SQLite
            items, total = _search_via_sqlite(
                q, k, type, status=status, offset=offset, region=region
            )
    else:
        # 尝试 ChromaDB 向量检索
        if _chroma_available:
            try:
                items = _search_via_chromadb(q, k, type)
                items = _keep_current_articles(items)
                if len(items) < k:
                    items = _merge_sqlite_items(items, q, k, type)
                engine = "chromadb+sqlite"
            except Exception as e:
                logger.warning("ChromaDB search failed, falling back to SQLite: %s", e)

        if not items:
            items, total = _search_via_sqlite(
                q, k, type, status=status, offset=offset, region=region
            )

    elapsed_ms = int((time.time() - start) * 1000)
    log_call(
        client_id=client_id,
        endpoint="/api/law/search",
        query=q,
        result_count=len(items),
        elapsed_ms=elapsed_ms,
    )
    meta = _corpus_meta()
    return {
        "items": items,
        "total": total or len(items),
        "offset": offset,
        "status": _normalize_status(status),
        "query": q,
        "elapsed_ms": elapsed_ms,
        "engine": engine,
        "notice": notice,
        "data_version": meta.get("corpus_version", ""),
        "data_cutoff": meta.get("data_cutoff", ""),
        # 供调用方按法规维度归因（简称与全称返回同一 id）
        "matched_law_id": _resolve_matched_law_id(q),
    }


def _search_via_chromadb(q: str, k: int, law_type: str | None) -> list[dict]:
    """使用 ChromaDB 向量检索；主集合 + 增量补缺集合合并去重。"""
    # 生成查询向量
    query_embedding = _embedding_model.encode(
        [q], normalize_embeddings=True,
    )

    # 构建 filter
    where_filter = None
    if law_type:
        where_filter = {"law_type": law_type}

    def _query_one(coll) -> list[dict]:
        results = coll.query(
            query_embeddings=query_embedding.tolist(),
            n_results=k,
            where=where_filter,
        )
        out = []
        for meta, dist in zip(results["metadatas"][0], results["distances"][0]):
            out.append({
                "law_name": meta.get("law_name", ""),
                "law_type": meta.get("law_type", ""),
                "law_type_label": meta.get("law_type_label", ""),
                "article_number": meta.get("article_number", ""),
                "article_num": meta.get("article_number_num", 0),
                "chapter": meta.get("chapter", ""),
                "section": meta.get("section", ""),
                "content": meta.get("content", ""),
                "publish_date": meta.get("publish_date", ""),
                "effective_date": meta.get("effective_date", ""),
                "score": round(1 - dist, 4),
            })
        return out

    items = _query_one(_chroma_collection)
    if _chroma_gap_collection is not None:
        try:
            items.extend(_query_one(_chroma_gap_collection))
        except Exception as e:
            logger.warning("Gap collection search failed: %s", e)

    if _chroma_gjgzk_collection is not None:
        try:
            items.extend(_query_one(_chroma_gjgzk_collection))
        except Exception as e:
            logger.warning("GJGZK collection search failed: %s", e)

    # 按 (法规名, 条号) 去重，保留得分更高的
    best: dict[tuple[str, str], dict] = {}
    for it in items:
        key = (it["law_name"], it["article_number"])
        if key not in best or it["score"] > best[key]["score"]:
            best[key] = it
    merged = sorted(best.values(), key=lambda x: x["score"], reverse=True)
    return merged[:k]


_ITEM_COLUMNS = ("law_name, law_type, law_type_label, article_number, article_number_num, "
                 "chapter, section, content, publish_date, effective_date")


def _row_to_item(row: Any, score: float) -> dict:
    """把 SQLite 行转成接口字段。"""
    return {
        "law_name": row["law_name"] or "",
        "law_type": row["law_type"] or "",
        "law_type_label": row["law_type_label"] or "",
        "article_number": row["article_number"] or "",
        "article_num": row["article_number_num"] or 0,
        "chapter": row["chapter"] or "",
        "section": row["section"] or "",
        "content": row["content"] or "",
        "publish_date": row["publish_date"] or "",
        "effective_date": row["effective_date"] or "",
        "status": (row["status"] if "status" in row.keys() else None) or "effective",
        "version_id": row["version_id"] if "version_id" in row.keys() else None,
        "citation": f"《{row['law_name'] or ''}》{row['article_number'] or ''}",
        "score": score,
    }


def _keep_current_articles(items: list[dict]) -> list[dict]:
    """按法规名+条号回查现行条文，丢弃废止/已下线结果并覆盖为现行正文。

    向量库是历史快照，document 可能是旧版文本；检索出口统一以 SQLite 为准。
    """
    fresh: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for item in items:
        key = (item.get("law_name", ""), item.get("article_number", ""))
        if not all(key) or key in seen:
            continue
        row = db.execute(
            f"SELECT {_ITEM_COLUMNS} FROM law_articles "
            "WHERE law_name = ? AND article_number = ? AND status = 'effective' "
            "ORDER BY id DESC LIMIT 1", key).fetchone()
        if row is None:
            continue
        seen.add(key)
        fresh.append(_row_to_item(row, item.get("score", 0.0)))
    return fresh


def _merge_sqlite_items(items: list[dict], q: str, k: int,
                        law_type: str | None) -> list[dict]:
    """向量结果不足 k 条时用 FTS 补位，覆盖尚未进入向量库的新收录条文。"""
    seen = {(i.get("law_name", ""), i.get("article_number", "")) for i in items}
    for item in _search_via_sqlite(q, k, law_type)[0]:
        key = (item.get("law_name", ""), item.get("article_number", ""))
        if key in seen:
            continue
        seen.add(key)
        items.append(item)
        if len(items) >= k:
            break
    return items


_ARTICLE_REF_PATTERN = re.compile(
    r"第\s*[0-9零〇一二三四五六七八九十百千两]+\s*条(?:之[0-9零〇一二三四五六七八九十]+)?"
)


_TRIGRAM_MIN_TERM = 3
_SQLITE_ITEM_COLUMNS = (
    "law_name, law_type, law_type_label, article_number, article_number_num, "
    "chapter, section, content, publish_date, effective_date, source_file, "
    "version_id, status"
)
_SQLITE_ITEM_COLUMNS_ALIASED = (
    "a.law_name, a.law_type, a.law_type_label, a.article_number, a.article_number_num, "
    "a.chapter, a.section, a.content, a.publish_date, a.effective_date, a.source_file, "
    "a.version_id, a.status"
)


def _query_terms(q: str, limit: int = 8) -> list[str]:
    """把查询切成可进 trigram FTS 的词；不足 3 字的词 trigram 无法命中，跳过。"""
    terms: list[str] = []
    for token in re.split(r"[\s，。；;：:、,\.！!？?（）()《》]+", q or ""):
        token = token.strip()
        if len(token) < _TRIGRAM_MIN_TERM or token in terms:
            continue
        terms.append(token)
        if len(terms) >= limit:
            break
    return terms


def _leading_law_name(q: str) -> str | None:
    """查询以一部已收录法规开头时返回库内全称，用于把召回收敛到该法规。"""
    normalized = normalize_law_name(q)
    if len(normalized) < _TRIGRAM_MIN_TERM:
        return None
    row = db.execute(
        """SELECT law_name FROM law_versions
           WHERE ? LIKE law_name || '%'
           ORDER BY LENGTH(law_name) DESC LIMIT 1""",
        (normalized,),
    ).fetchone()
    return row["law_name"] if row else None


def _article_leading_law_name(q: str) -> str | None:
    """「简称 + 第X条」时把简称换成库内全称，供条文限定检索收敛。"""
    match = _ARTICLE_REF_PATTERN.search(q or "")
    if not match:
        return None
    prefix = normalize_law_name(q[: match.start()]).strip()
    if len(prefix) < 2:
        return None
    canonical = _canonical_law_name(prefix)
    return canonical if canonical != prefix else None


def _article_number_from_query(q: str) -> int | None:
    match = _ARTICLE_REF_PATTERN.search(q or "")
    if not match:
        return None
    number = re.search(r"[0-9零〇一二三四五六七八九十百千两]+", match.group(0))
    if not number:
        return None
    try:
        return chinese_to_arabic(number.group(0))
    except Exception:
        return None


def _rows_to_items(rows: list[sqlite3.Row]) -> list[dict]:
    return [
        {
            "law_name": r["law_name"],
            "law_type": r["law_type"],
            "law_type_label": r["law_type_label"],
            "article_number": r["article_number"],
            "article_num": r["article_number_num"],
            "chapter": r["chapter"],
            "section": r["section"],
            "content": r["content"],
            "publish_date": r["publish_date"] or "",
            "effective_date": r["effective_date"] or "",
            "status": r["status"] or "effective",
            "version_id": r["version_id"],
            "citation": f"《{r['law_name']}》{r['article_number']}",
            # SQLite 路径没有相关度分数；返回 None 让调用方按「无分数」保留，
            # 而不是当成 0 分被语义阈值过滤掉。
            "score": None,
        }
        for r in rows
    ]


def _normalize_status(status: str | None) -> str:
    """条文状态：effective（默认）/ pending / repealed / all。"""
    value = (status or "effective").strip().lower()
    return value if value in ("effective", "pending", "repealed", "all") else "effective"


def _region_filter(region: str | None, prefix: str = "") -> tuple[str, list[Any]]:
    """地区过滤：省份、城市或法规名包含该词。"""
    value = (region or "").strip()
    if not value:
        return "", []
    like = f"%{value}%"
    cols = [f"{prefix}law_province", f"{prefix}law_city", f"{prefix}law_name"]
    return " AND (" + " OR ".join(f"{c} LIKE ?" for c in cols) + ")", [like, like, like]


def _scoped_law_rows(
    law_name: str,
    terms: list[str],
    k: int,
    law_type: str | None,
    article_num: int | None,
    status: str | None = "effective",
    offset: int = 0,
    region: str | None = None,
) -> tuple[list[sqlite3.Row], int]:
    """在指定法规内检索：条号精确命中优先，其次关键词命中数多的条文。

    支持状态过滤（effective/pending/repealed/all）、分页与地区过滤。
    返回 (rows, total)：total 是全量命中数，不受 k/offset 影响。
    """
    want = _normalize_status(status)
    conds = ["law_name = ?"]
    params: list[Any] = [law_name]
    if want != "all":
        conds.append("status = ?")
        params.append(want)
    if law_type:
        conds.append("law_type = ?")
        params.append(law_type)
    region_sql, region_args = _region_filter(region)
    if region_sql:
        conds.append(region_sql[5:])  # 去掉前导 " AND "
        params.extend(region_args)
    if article_num is not None:
        conds.append("article_number_num = ?")
        params.append(article_num)
    where = " AND ".join(conds)

    total_row = db.execute(f"SELECT COUNT(*) FROM law_articles WHERE {where}", tuple(params)).fetchone()
    total = int(total_row[0]) if total_row else 0

    order_parts: list[str] = []
    order_params: list[Any] = []
    if article_num is not None:
        order_parts.append("CASE WHEN article_number_num = ? THEN 0 ELSE 1 END")
        order_params.append(article_num)
    if terms:
        hits = " + ".join(["CASE WHEN content LIKE ? THEN 1 ELSE 0 END"] * len(terms))
        order_parts.append(f"({hits}) DESC")
        order_params.extend(f"%{term}%" for term in terms)
    order_parts.extend(
        ["COALESCE(article_number_num, 999999) ASC", "LENGTH(content) ASC", "id ASC"]
    )
    rows = db.execute(
        f"""SELECT {_SQLITE_ITEM_COLUMNS}
            FROM law_articles
            WHERE {where}
            ORDER BY {", ".join(order_parts)}
            LIMIT ? OFFSET ?""",
        tuple(params + order_params + [k, offset]),
    ).fetchall()
    return rows, total

def _search_via_sqlite(
    q: str,
    k: int,
    law_type: str | None,
    status: str | None = "effective",
    offset: int = 0,
    region: str | None = None,
) -> tuple[list[dict], int]:
    """使用 SQLite FTS 全文搜索（默认检索路径）。返回 (items, total)。

    查询开头是已收录法规时，先在该法规内按条号/关键词排序召回；否则走 FTS。
    多词查询全部命中为 0 时退一步做 OR 召回并按 bm25 排序，避免长查询全空。
    status/offset/region 对三条路径一致生效；total 为全量命中数。
    """
    want = _normalize_status(status)
    type_filter = ""
    params: list[Any] = []
    if want != "all":
        type_filter += " AND status = ?"
        params.append(want)
    if law_type:
        type_filter += " AND law_type = ?"
        params.append(law_type)
    region_sql, region_args = _region_filter(region)

    terms = _query_terms(q)
    title = _leading_law_name(q)
    if not title:
        title = _article_leading_law_name(q)
    if title:
        title_norm = normalize_law_name(title)
        scoped_terms = []
        for term in terms:
            term_norm = normalize_law_name(term)
            # 查询里的法名（「民法典」/「中华人民共和国民法典」）不算正文关键词
            if term_norm and (term_norm in title_norm or title_norm in term_norm):
                continue
            scoped_terms.append(term)
        article_num = _article_number_from_query(q)
        rows, total = _scoped_law_rows(
            title, scoped_terms, k, law_type, article_num,
            status=want, offset=offset, region=region,
        )
        if not rows and scoped_terms and offset == 0:
            rows, total = _scoped_law_rows(
                title, [], k, law_type, article_num,
                status=want, offset=offset, region=region,
            )
        return _rows_to_items(rows), total

    order_by = (
        "ORDER BY COALESCE(article_number_num, 999999) ASC, "
        "LENGTH(content) ASC, id ASC"
    )
    try:
        total_row = db.execute(
            f"""SELECT COUNT(*) FROM law_articles
                WHERE id IN (SELECT rowid FROM law_articles_fts WHERE law_articles_fts MATCH ?)
                {type_filter} {region_sql}""",
            (q, *params, *region_args),
        ).fetchone()
        rows = db.execute(
            f"""SELECT {_SQLITE_ITEM_COLUMNS}
                FROM law_articles
                WHERE id IN (SELECT rowid FROM law_articles_fts WHERE law_articles_fts MATCH ?)
                {type_filter} {region_sql}
                {order_by}
                LIMIT ? OFFSET ?""",
            (q, *params, *region_args, k, offset),
        ).fetchall()
    except Exception:
        # FTS 不可用时降级为 LIKE（正文或法名命中）
        like = f"%{q}%"
        total_row = db.execute(
            f"""SELECT COUNT(*) FROM law_articles
                WHERE (content LIKE ? OR law_name LIKE ?)
                {type_filter} {region_sql}""",
            (like, like, *params, *region_args),
        ).fetchone()
        rows = db.execute(
            f"""SELECT {_SQLITE_ITEM_COLUMNS}
                FROM law_articles
                WHERE (content LIKE ? OR law_name LIKE ?)
                {type_filter} {region_sql}
                {order_by}
                LIMIT ? OFFSET ?""",
            (like, like, *params, *region_args, k, offset),
        ).fetchall()
    total = int(total_row[0]) if total_row else 0
    if rows:
        return _rows_to_items(rows), total

    if len(terms) > 1:
        match_expr = " OR ".join('"' + term.replace('"', '""') + '"' for term in terms)
        aliased_filter = type_filter.replace("law_type", "a.law_type").replace(
            "status", "a.status"
        )
        aliased_region = region_sql.replace("law_province", "a.law_province").replace(
            "law_city", "a.law_city"
        ).replace("law_name", "a.law_name")
        try:
            count_row = db.execute(
                f"""SELECT COUNT(*) FROM law_articles a
                    WHERE a.id IN (SELECT rowid FROM law_articles_fts WHERE law_articles_fts MATCH ?)
                    {aliased_filter} {aliased_region}""",
                (match_expr, *params, *region_args),
            ).fetchone()
            rows = db.execute(
                f"""SELECT {_SQLITE_ITEM_COLUMNS_ALIASED}
                    FROM law_articles a
                    JOIN law_articles_fts ON law_articles_fts.rowid = a.id
                    WHERE law_articles_fts MATCH ? {aliased_filter} {aliased_region}
                    ORDER BY bm25(law_articles_fts),
                             COALESCE(a.article_number_num, 999999) ASC, a.id ASC
                    LIMIT ? OFFSET ?""",
                (match_expr, *params, *region_args, k, offset),
            ).fetchall()
            return _rows_to_items(rows), int(count_row[0]) if count_row else len(rows)
        except Exception:
            return [], total
    return _rows_to_items(rows), total

def _law_name_candidates(law_name: str) -> list[str]:
    """把用户写的法名换成库内全称：先精确，再按包含匹配（跳过司法解释）。"""
    raw = (law_name or "").strip()
    normalized = normalize_law_name(raw)
    names: list[str] = []
    for n in (raw, normalized):
        if n and n not in names:
            names.append(n)
    if not normalized:
        return names
    rows = db.execute(
        """SELECT DISTINCT law_name FROM law_versions
           WHERE law_name LIKE ?
           ORDER BY LENGTH(law_name) ASC LIMIT 8""",
        (f"%{normalized}%",),
    ).fetchall()
    for r in rows:
        name = r["law_name"] or ""
        if not name or "解释" in name or name in names:
            continue
        names.append(name)
    return names


# ============================================================
# API: 精确条号查找
# ============================================================

@app.get("/api/law/article")
async def get_law_article(
    law_name: str = Query(..., min_length=1),
    article_num: int = Query(..., ge=1),
    client_id: str = Depends(verify_token),
):
    """根据法律名称和条号获取法条正文。支持模糊匹配法律名称。"""
    start = time.time()
    normalized_name = normalize_law_name(law_name)
    logger.info("Looking up: law_name=%s (normalized=%s), article_num=%d",
                law_name, normalized_name, article_num)

    # 状态判定统一交给 law_state：版本、条文状态、能否引用一次算清
    item = law_state.resolve_article(
        db, _law_name_candidates(law_name), article_num, "",
        include_history=True,
        article_number_text=f"第{article_num}条",
    )

    elapsed_ms = int((time.time() - start) * 1000)
    if not item or item.get("error") == "not_found":
        log_call(
            client_id=client_id,
            endpoint="/api/law/article",
            query=f"{law_name}#{article_num}",
            result_count=0,
            elapsed_ms=elapsed_ms,
        )
        logger.warning("Not found: law_name=%s, article_num=%d", normalized_name, article_num)
        return {"error": "not_found", "law_name": law_name, "article_num": article_num}

    # law_type / source_file 只在版本表上，补齐给既有调用方
    meta = {}
    version_id = (item.get("version") or {}).get("version_id")
    if version_id:
        mrow = db.execute(
            "SELECT law_type, law_type_label, source_file FROM law_versions WHERE id = ?",
            (version_id,),
        ).fetchone()
        if mrow:
            meta = {
                "law_type": mrow["law_type"] or "",
                "law_type_label": mrow["law_type_label"] or "",
                "source_file": mrow["source_file"] or "",
            }

    result = {
        "law_name": item["law_name"],
        "law_type": meta.get("law_type", ""),
        "law_type_label": meta.get("law_type_label", ""),
        "article_number": item["article_number"],
        "article_num": item["article_num"],
        "chapter": item["chapter"],
        "section": item["section"],
        "article": item["article"],
        "content": item["content"],
        "publish_date": item["publish_date"] or "",
        "effective_date": item["effective_date"] or "",
        "status": item["status"] or "effective",
        "repeal_date": item["repeal_date"] or "",
        "repeal_reason": item["repeal_reason"] or "",
        "replaced_by": item["replaced_by"] or "",
        "is_principle_clause": bool(item["is_principle_clause"]),
        "source_file": meta.get("source_file", ""),
        # 本次统一后的判据：能不能引只看 citation_valid
        "law_status": item["law_status"],
        "article_status": item["article_status"],
        "citation_valid": item["citation_valid"],
        "version": item["version"],
        "message": item.get("message"),
        "previous_version": item.get("previous_version"),
        "previous_content": item.get("previous_content"),
        "previous_article_number": item.get("previous_article_number"),
        "renumber_candidates": item.get("renumber_candidates") or [],
    }
    log_call(
        client_id=client_id,
        endpoint="/api/law/article",
        query=f"{law_name}#{article_num}",
        result_count=1,
        elapsed_ms=elapsed_ms,
    )
    logger.info("Found: law_name=%s, article=%s, article_status=%s, citation_valid=%s",
                item["law_name"], item["article_number"], item["article_status"],
                item["citation_valid"])
    return result


@app.get("/api/law/version-titles")
async def law_version_titles(
    ids: str = Query(..., min_length=1),
    client_id: str = Depends(verify_token),
):
    """批量把法规版本 id 换成法定全称（后台归因展示用）。"""
    law_ids: list[int] = []
    for part in ids.split(","):
        part = part.strip()
        if part.isdigit() and int(part) > 0 and int(part) not in law_ids:
            law_ids.append(int(part))
        if len(law_ids) >= 50:
            break
    if not law_ids:
        return {"titles": {}}
    placeholders = ",".join("?" for _ in law_ids)
    rows = db.execute(
        f"SELECT id, law_name FROM law_versions WHERE id IN ({placeholders})",
        tuple(law_ids),
    ).fetchall()
    return {
        "titles": {str(row["id"]): row["law_name"] for row in rows if row["law_name"]}
    }


# ============================================================
# API: 法条批量校验
# ============================================================

class CitationItem(BaseModel):
    law_name: str
    article_number: str


class VerifyRequest(BaseModel):
    """支持两种 citations 格式：
    1. 字符串列表: ["《民法典》第六百八十条", ...]
    2. 对象列表: [{"law_name": "民法典", "article_number": "第六百八十条"}, ...]
    """
    citations: list[Any]
    case_category: str | None = None


@app.post("/api/law/verify")
async def verify_law_citations(payload: VerifyRequest, client_id: str = Depends(verify_token)):
    """法条批量校验 — 返回完整校验状态（存在性、法律状态、废止信息、原则性条款、多版本歧义）。"""
    start = time.time()
    results = []

    for citation in payload.citations:
        # 解析引用
        if isinstance(citation, dict):
            law_name = citation.get("law_name", "").strip()
            article_number_str = citation.get("article_number", "").strip()
            article_num = parse_article_number(article_number_str)
        elif isinstance(citation, str):
            parsed = _parse_citation_string(citation)
            law_name = parsed["law_name"]
            article_num = parsed["article_num"]
            article_number_str = parsed.get("article_number", "")
        else:
            results.append(_build_verify_result(
                law_name=str(citation), article_number="",
                verified=False, error="invalid_citation_format",
            ))
            continue

        if not law_name or article_num <= 0:
            results.append(_build_verify_result(
                law_name=law_name, article_number=article_number_str,
                verified=False, error="parse_failed",
            ))
            continue

        # 状态判定统一交给 law_state，与 /api/law/article 共用同一套规则
        item = law_state.resolve_article(
            db, _law_name_candidates(law_name), article_num, "",
            include_history=False,
            article_number_text=article_number_str or f"第{article_num}条",
        )
        if item is None or item.get("error") == "not_found":
            results.append(_build_verify_result(
                law_name=(item or {}).get("law_name") or law_name,
                article_number=article_number_str,
                verified=False,
                error=(item or {}).get("message") or "未找到该法条",
                law_status=(item or {}).get("law_status"),
                version=(item or {}).get("version"),
                # 未命中也要给「最接近的现行条号」，供调用方提示改用正确条号
                renumber_candidates=(item or {}).get("renumber_candidates"),
                candidates=(item or {}).get("candidates"),
            ))
            continue

        article_status = item.get("article_status")
        common = {
            "law_name": item["law_name"],
            "article_number": item["article_number"],
            "article_suffix": item["article_suffix"],
            "status": item["status"],
            "effective_date": item["effective_date"],
            "repeal_date": item["repeal_date"],
            "repeal_reason": item["repeal_reason"],
            "replaced_by": item["replaced_by"],
            "is_principle_clause": item["is_principle_clause"],
            "has_multiple_versions": item["has_multiple_versions"],
            "law_status": item["law_status"],
            "article_status": article_status,
            "citation_valid": item["citation_valid"],
            "version": item["version"],
            "message": item.get("message"),
            "previous_version": item.get("previous_version"),
            "previous_content": item.get("previous_content"),
            "previous_article_number": item.get("previous_article_number"),
            "renumber_candidates": item.get("renumber_candidates"),
        }

        if article_status == law_state.ARTICLE_IN_FORCE:
            results.append(_build_verify_result(
                verified=True, actual_content=item["content"], **common,
            ))
            continue

        errors = {
            law_state.ARTICLE_REMOVED: "现行版已删除该条",
            law_state.ARTICLE_RENUMBERED: "该条号已在现行版调整",
            law_state.ARTICLE_REPEALED: (
                "该法规已废止"
                if item["law_status"] == law_state.LAW_REPEALED else "该条文已废止"
            ),
            law_state.ARTICLE_UNKNOWN: "未收录现行版，无法确认",
        }
        results.append(_build_verify_result(
            verified=False, error=errors.get(article_status, "未找到该法条"), **common,
        ))

    elapsed_ms = int((time.time() - start) * 1000)
    log_call(
        client_id=client_id,
        endpoint="/api/law/verify",
        query=f"{len(payload.citations)}条",
        result_count=len(results),
        elapsed_ms=elapsed_ms,
    )
    meta = _corpus_meta()
    return {
        "results": results,
        "total": len(results),
        "verified_count": sum(1 for r in results if r.get("verified")),
        "failed_count": sum(1 for r in results if not r.get("verified")),
        "data_version": meta.get("corpus_version", ""),
        "data_cutoff": meta.get("data_cutoff", ""),
    }


def _parse_citation_string(citation: str) -> dict:
    """解析字符串引用格式: "《法律名称》第X条" 或 "法律名称第X条"。"""
    name_match = re.match(r"[《]?(.+?)[》]?第", citation)
    article_match = re.search(r"第([\u4e00-\u9fa5]+)条", citation)

    if name_match and article_match:
        return {
            "law_name": name_match.group(1).strip(),
            "article_number": f"第{article_match.group(1)}条",
            "article_num": chinese_to_arabic(article_match.group(1)),
        }

    # 尝试提取数字
    num_match = re.search(r"(\d+)", citation)
    if num_match:
        return {
            "law_name": citation.split(str(num_match.group(1)))[0]
                        .replace("《", "").replace("》", "").replace("第", "").strip(),
            "article_number": f"第{num_match.group(1)}条",
            "article_num": int(num_match.group(1)),
        }

    return {"law_name": "", "article_number": "", "article_num": 0}


def _build_verify_result(
    law_name: str,
    article_number: str,
    verified: bool,
    article_suffix: str = "",
    actual_content: str | None = None,
    error: str | None = None,
    status: str | None = None,
    effective_date: str | None = None,
    repeal_date: str | None = None,
    repeal_reason: str | None = None,
    replaced_by: str | None = None,
    is_principle_clause: bool = False,
    has_multiple_versions: bool = False,
    law_status: str | None = None,
    article_status: str | None = None,
    citation_valid: bool = False,
    version: dict | None = None,
    message: str | None = None,
    previous_version: dict | None = None,
    previous_content: str | None = None,
    previous_article_number: str | None = None,
    renumber_candidates: list | None = None,
) -> dict:
    """构建校验结果，确保所有字段都返回。

    新旧字段并存：status / verified 保持旧调用方可用，
    law_status / article_status / citation_valid / version 是唯一判据。
    """
    pending = status == "pending"

    if message:
        warning = message
    elif pending:
        warning = (f"该条文已公布但尚未生效，{effective_date} 起施行，"
                   "不得作为现行有效依据引用") if effective_date else \
                  "该条文已公布但尚未生效，不得作为现行有效依据引用"
    elif status == "repealed" and law_status != law_state.LAW_EFFECTIVE:
        # 整部法废止才说「该法规已废止」；条文单独废止不能说成整部法废止
        basis = repeal_reason or ""
        if basis.startswith("被") and basis.endswith("废止"):
            basis = basis[1:-2]
        if basis:
            warning = (f"该法规已于 {repeal_date} 废止，依据：{basis}，不得作为现行依据引用"
                       if repeal_date else
                       f"该法规已废止，依据：{basis}，不得作为现行依据引用")
        else:
            warning = "该法规已废止，不得作为现行依据引用"
    elif status == "repealed":
        warning = "该条文已被单独废止，不得作为现行有效依据引用"
    else:
        warning = None

    return {
        "law_name": law_name,
        "article_number": article_number,
        "article_suffix": article_suffix,
        "verified": verified,
        "actual_content": actual_content,
        "error": error,
        "status": status,
        "is_pending": pending,
        "warning": warning,
        "effective_date": effective_date,
        "repeal_date": repeal_date,
        "repeal_reason": repeal_reason,
        "replaced_by": replaced_by,
        "is_principle_clause": is_principle_clause,
        "has_multiple_versions": has_multiple_versions,
        # 本次统一后的语义字段
        "law_status": law_status,
        "article_status": article_status,
        "citation_valid": citation_valid,
        "version": version,
        "previous_version": previous_version,
        "previous_content": previous_content,
        "previous_article_number": previous_article_number,
        "renumber_candidates": renumber_candidates or [],
    }


# ============================================================
# API: 库统计
# ============================================================

@app.get("/api/law/stats")
async def law_stats(client_id: str = Depends(verify_token)):
    """返回法规库统计信息。"""
    start = time.time()
    # SQLite 统计
    try:
        total = db.execute("SELECT COUNT(*) FROM law_articles").fetchone()[0]
        type_rows = db.execute(
            """SELECT law_type, law_type_label, COUNT(*) as count
               FROM law_articles
               GROUP BY law_type, law_type_label
               ORDER BY count DESC"""
        ).fetchall()

        by_type = {}
        for r in type_rows:
            by_type[r["law_type"]] = {
                "count": r["count"],
                "label": r["law_type_label"] or r["law_type"],
            }
    except Exception as e:
        log_call(
            client_id=client_id,
            endpoint="/api/law/stats",
            query="",
            result_count=0,
            elapsed_ms=int((time.time() - start) * 1000),
            status=500,
        )
        return {"error": str(e)}

    # ChromaDB 统计
    chromadb_status = "not_initialized"
    chromadb_count = 0
    if _chroma_available and _chroma_collection:
        try:
            chromadb_count = _chroma_collection.count()
            chromadb_status = "ok"
        except Exception:
            chromadb_status = "error"

    elapsed_ms = int((time.time() - start) * 1000)
    log_call(
        client_id=client_id,
        endpoint="/api/law/stats",
        query="",
        result_count=1,
        elapsed_ms=elapsed_ms,
    )
    return {
        "total_articles": total,
        "by_type": by_type,
        "chromadb_status": chromadb_status,
        "chromadb_count": chromadb_count,
        "sqlite_status": "ok",
        "embedding_model": EMBEDDING_MODEL if _chroma_available else None,
    }


# ============================================================
# 启动事件
# ============================================================

@app.on_event("startup")
async def startup_event():
    """服务启动时初始化 ChromaDB（如果可用）。"""
    logger.info("Law Search Service v2.1 starting...")
    logger.info("SQLite: %s", DB_PATH)
    logger.info("Search mode: %s (LAW_SEARCH_MODE=%s)", DEFAULT_SEARCH_MODE, _RAW_SEARCH_MODE)
    logger.info("API keys: %d loaded, enforce=%s", len(API_KEYS), API_ENFORCE)
    logger.info("Call log: %s", CALL_LOG_PATH)

    if DEFAULT_SEARCH_MODE == "sql":
        # 只查库模式：不加载 SentenceTransformer、不打开 ChromaDB，避免占满内存。
        logger.info("SQL-only mode: skip ChromaDB and embedding model loading")
    else:
        logger.info("ChromaDB: %s", CHROMA_PATH)
        init_chromadb()
        if _chroma_available:
            logger.info("Vector search enabled (ChromaDB)")
        else:
            logger.info("Vector search disabled, using SQLite FTS fallback")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8001)
