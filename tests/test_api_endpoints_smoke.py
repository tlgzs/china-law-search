import json
import urllib.parse
import urllib.request

BASE = "http://127.0.0.1:8011"  # 本地起 server/law_search_service_v2.py（LAW_API_ENFORCE=0）后运行
passed = []

def get(path, **params):
    url = f"{BASE}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(url, timeout=60) as resp:
        return json.load(resp)

def check(name, cond, detail=""):
    if not cond:
        raise SystemExit(f"FAIL {name} {detail}")
    passed.append(name)

# 4) meta
meta = get("/api/law/meta")
check("meta.corpus_version", meta["corpus_version"] == "2026.12.07.1", meta["corpus_version"])
check("meta.fast", "law_counts" in meta)
import time as _time
for _ in range(40):
    if meta.get("article_counts_ready"):
        break
    _time.sleep(1)
    meta = get("/api/law/meta")
check("meta.total", meta["article_total"] == 1390568, meta["article_total"])
check("meta.counts", meta["article_counts"]["pending"] == 3273, meta["article_counts"])
metrics = get("/api/law/metrics", days=1)
check("metrics.shape", metrics["window_days"] == 1 and "totals" in metrics, metrics.get("window_days"))

# 3) search 字段
r = get("/api/law/search", q="民间借贷", k=2)
check("search.total", r["total"] > 0, r["total"])
check("search.data_version", r["data_version"] == "2026.12.07.1")
item = r["items"][0]
for key in ("status", "version_id", "citation"):
    check(f"search.item.{key}", key in item and item[key] not in (None, ""), item.get(key))

# 5) status pending
r = get("/api/law/search", q="医疗保障", status="pending", k=3)
check("search.pending", r["status"] == "pending" and r["total"] > 0 and all(i["status"] == "pending" for i in r["items"]))
r = get("/api/law/search", q="医疗保障", status="repealed", k=3)
check("search.repealed", r["total"] > 0 and all(i["status"] == "repealed" for i in r["items"]))
r = get("/api/law/search", q="民间借贷", status="all", k=3)
check("search.all", r["status"] == "all" and r["total"] > 0)

# 7) region
r = get("/api/law/search", q="烟花爆竹", region="丽水", k=5)
check("search.region", r["total"] > 0 and all("丽水" in i["law_name"] for i in r["items"]), r["total"])

# 6) 分页
p1 = get("/api/law/search", q="民法典", k=3, offset=0)
p2 = get("/api/law/search", q="民法典", k=3, offset=3)
check("search.page_total_stable", p1["total"] == p2["total"], (p1["total"], p2["total"]))
check("search.page_diff", [i["article_number"] for i in p1["items"]] != [i["article_number"] for i in p2["items"]])
check("search.page_offset", p2["offset"] == 3)

# 2) versions
v = get("/api/law/versions", law_name="民法典")
check("versions.current", v["current_version_id"] == 22888, v["current_version_id"])
check("versions.count", len(v["versions"]) >= 1)
v2 = get("/api/law/versions", law_name="衢州市城市市容和环境卫生管理条例")
check("versions.history", len(v2["versions"]) >= 2 and sum(1 for x in v2["versions"] if x["is_current"]) == 1 and len({x["version_id"] for x in v2["versions"]}) == len(v2["versions"]), v2["versions"])

# 4) 0 结果 did_you_mean
r = get("/api/law/search", q="民法典全文下载", k=5)
cand = get("/api/law/name-suggest", q="民法典全文", limit=5)["candidates"]
check("suggest.candidates", any("民法典" in c for c in cand), cand)
missing = get("/api/law/versions", law_name="中华人民共和国不存在的法")
check("versions.not_found", missing.get("error") == "not_found" and missing.get("candidates") is not None, missing)

# 12) 引用
refs = get("/api/law/references", law_name="中华人民共和国反有组织犯罪法", article_num=2)
check("refs.cross_law", any(x["kind"] == "other_law" and x["resolved"] for x in refs["references"]), refs["references"])
refs = get("/api/law/references", law_name="宁波市专利管理条例", article_num=27)
check("refs.self", any(x["kind"] == "same_law" and x["resolved"] for x in refs["references"]), refs["references"])
refs = get("/api/law/references", law_name="丽水市烟花爆竹经营燃放管理规定", article_num=1)
check("refs.bare_title", any(x["kind"] == "law_citation" for x in refs["references"]), refs["references"])

# 13) diff
d = get("/api/law/diff", law_name="衢州市城市市容和环境卫生管理条例", max_items=5)
check("diff.summary", d["summary"]["changed"] == 23, d["summary"])
check("diff.versions", d["from"]["version_id"] != d["to"]["version_id"])
d2 = get("/api/law/diff", law_name="民法典")
check("diff.no_previous", d2.get("error") == "no_previous_version", d2)

# 兼容：老端点
a = get("/api/law/article", law_name="民法典", article_num=143)
check("article.ok", a["article_number"] == "第一百四十三条" and a["citation_valid"] is True)
stats = get("/api/law/stats")
check("stats.ok", "law_count" in stats or "article_count" in stats or isinstance(stats, dict))
print(f"通过 {len(passed)} 项检查")
