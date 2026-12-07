# 增量更新流水线设计

法规会修订、会废止、会出新版本。这个文档说明本项目的更新机制为什么这样设计，
以及每一步实际做了什么。

## 三条设计前提

**一、旧版本必须留。**

律师办的是过去发生的案子，引用的常常是**行为时**的条文。一条 2020 年的合同纠纷，
要引 2012 年版《劳动合同法》第八十二条，而不是现在这一版。所以「新版本入库、旧版本删除」
是不可接受的设计——旧条文必须能在库里查到，并明确标注失效日期和被谁取代。

**二、人工闸门不可省。**

法条一个字之差足以改变裁判结果。流水线可以自动比对、自动生成报告、自动写库，
但**不能自动决定采纳**。因此写库必须显式带 `--approve`，缺了这个参数一律拒绝。

**三、SQLite 是唯一真源。**

向量库只是索引，可以随时重建。早期版本是「先入 Chroma，再从 Chroma 元数据反建 SQLite」，
主从关系是反的——向量库损坏就会丢数据。现在反过来：先落 SQLite，再从 SQLite 生成向量。

## 数据模型

```
law_versions            一部法规的「一个版本」（公布日期 + 施行日期 + 来源文件）
  ├ id                  版本主键
  ├ law_name/norm_name  名称与归一化名称（去掉「中华人民共和国」前缀等）
  ├ publish_date        公布日期，判新旧的主键之一
  ├ article_count       该版本条文数
  ├ status              effective / superseded
  ├ superseded_by       被哪个版本取代
  └ batch_id            哪一批写入的

law_articles            条文，通过 version_id 归属到某个版本
  ├ version_id          → law_versions.id
  ├ article_number_num  条号数字（第八十二条 → 82）
  ├ article_suffix      增补后缀（之一 / 之二），与条号组成复合主键
  ├ content_hash        正文哈希，比对时用它判断是否改动
  └ status              effective / repealed（单条级失效）

ingest_batches          每次写库的审计记录（批次、时间、各项计数、依据的 plan 文件）
ingest_files            文件指纹表，sha256 → 版本，用于幂等
corpus_meta             键值表，存 schema_version 与 corpus_version
```

**条文主键是 `(version_id, article_number_num, article_suffix)`。** 加了后缀这一维，
「第一百三十三条」和「第一百三十三条之一」才不会被当成同一条而互相覆盖。

## 流水线

```
① 投放      把新版文件放进 inbox/
② 转换      doc/docx → Markdown（pandoc + libreoffice，可跳过）
③ 解析      逐份解析出法规名、公布/施行日期、条号、章节、正文
④ 比对      与库内同名法规的最新版本逐条对账（按条号+后缀为主键，正文比 content_hash）
⑤ 报告      生成 HTML（人看的）与 plan.json（机器用的），不写库
⑥ 确认      人逐条看过报告，加 --approve
⑦ 写库      单事务：插新版本 → 旧版本置 superseded → 旧条目标 repealed → 写审计
⑧ 索引      只重建本次涉及法规的向量，不碰全库
⑨ 自检      条数一致、条号不重、正文不为空；不一致直接报出来
```

### 第一步·投放

文件按 `sha256` 建指纹，重复投放同一份文件不会重复入库（幂等）。
所以「不确定某个文件导过没有」时，直接再放一次即可，不会产生重复版本。

### 第四步·比对

三类法规级结果：

| 动作 | 判定 |
|---|---|
| `new` | 库里没有这部法规 |
| `updated` | 同名法规已有版本，且内容或元数据有差异 |
| `skip` | 同名同版本且逐条一致（含元数据），不动 |

条文级三类差异：新增条、修改条（附左右对照与字符级差异）、删除条。
**删除条不物理删除**，写库时置为 `repealed`。

### 施行日口径：为什么「修改」型版本要覆盖一列

`law_versions.effective_date` 一个字段同时承担两件事：

1. **版本生效日** —— G3 门禁排序、按时间点选版、`/api/laws?date=` 这类查询都靠它；
2. **法规自身施行日** —— 导入时从正文附则抽取，文件名里也写这个值。

对「修订」型版本两者相同；对**「修改」型版本天然不同**：修改后的文本里附则仍保留
原法施行日（例如「自 2017 年 1 月 1 日起施行」），而这一版实际自**修改决定**施行日
起才生效。如果照抄附则，新版会出现「2026 年公布、2017 年生效」的倒挂，G3 直接拦。

处理原则：

- **源文件不改**（`inbox/**/*.md`、文件名里的施行日是文档事实，改了无法回溯）；
- **导入侧显式覆盖**，占一行、可审计、可撤销：

```json
{
  "衢州市城市市容和环境卫生管理条例|2026-11-02": {
    "effective_date": "2026-11-02",
    "reason": "本版为“修改”型：正文附则写的是原法施行日，不是本版生效日；按修改决定的施行日取值",
    "source": "…等四件地方性法规的决定…｜L87 本决定自公布之日起施行",
    "source_file": "衢州市城市市容和环境卫生管理条例_公布日期2026-11-02_施行日期2017-01-01_法律法规分类地方性法规.md"
  }
}
```

文件位置 `config/effective_overrides.json`（跟着代码走版本，不进 `data/`），键为 `{norm_name}|{publish_date}`。
`tools/diff_articles.build_plan()` 在读完 inbox 后套用（版本行与条文明细行都套，
因为 `law_articles` 也双存日期）；计划顶层记 `effective_overrides.applied/unused`，
匹配不上的键会打警告——防止改了法名或日期后静默失效。

写库前先预演门禁：

```bash
python tools/g3_preview.py            # 读最新 plan，用 release_gate 同一套函数跑 G1/G2/G3
```

判定口径与发版门禁完全一致（`release_gate.check_g1/2/3` 直接调用），失败退出码 1。
修复存量错配（`superseded_at` 归一、按决定原文回填）用 `tools/fix_g3_dates.py`，
它现在会自动扫描 `inbox/flk*`、`下载的法条/*` 下的决定原文，也支持 `--dirs` 指定。

### 第五步·报告

`reports/changes-<时间>.html` 是给人读的，直接双击打开：

- 每部法规一张卡，标出动作（新增/修订/无变化）
- 修订的条文左右并排，改动的字以颜色标出
- 顶部汇总：新增几部、修订几部、新增条、修改条、删除条

同目录的 `.plan.json` 是写库依据，不手改。

### 第七步·写库

整个过程在一个事务里完成，任何一步抛异常全部回滚，不会留下半更新的库。

写库前会核对 `base_corpus_version`：plan 基于库版本 A 生成、而当前库已是版本 B 时，
直接拒绝执行，要求重新生成报告。这是为了防止「看着旧报告、写进新库」导致误覆盖。
确实需要用旧报告覆盖时加 `--force`。

### 第九步·自检

对每部涉及的法规检查：

- 生效版本的条文数与版本记录里的 `article_count` 是否一致
- 版本内是否有重号（同条号同后缀出现多次）
- 是否有空正文

任何一项不过，命令输出「自检：发现问题」并列出具体法规，不会静默通过。

## 增量包与发版

```
make_delta.py   → delta-<版本>.json     只含本次变更的法规（新增/修订的完整条文 + 失效条号）
apply_delta.py  → 老用户应用，事务执行，应用后与源库逐条比对一致
make_release.py → 全量库 .db.zst + 增量包 .json.zst + manifest.json（含 sha256）
```

老用户升级路径：下增量包 → `apply_delta.py` → 分钟级完成。
新用户路径：下全量库（1 GB 级）→ 解开即用。

增量包的四个口径，改之前先看这段：

1. **包是「每部法最终态全文」，不是补丁。** 账本里改过的每部法都放一份完整正文，
   所以包体随「改过多少部法」增长，不随发版次数叠加；同一部法改过多次也只存最终态。
2. **`min_version` 是能应用的下限，不是「上一版」。** 本地版本 ≥ 它就能应用；
   低于它必须走全量（中间隔着好几轮变更，补这一包会漏改动）。当前下限是 2026.11.08.5。
3. **应用必须降级旧版。** 包里只有新版全文，旧版从 `effective` 变 `superseded` 是
   库内状态变化，不进包。`apply_delta.py` 落完新版后按写库同一套规则
   （`update.supersede_old`）降级旧版，并把旧版条文标 `repealed`、失效日取新版施行日；
   新版还是 `pending` 时**不动**旧版（此刻旧版仍是现行法）。
   漏了这步会怎样：同一部法挂两个「现行」版本，检索取到哪版不确定，发布门禁 G2 直接阻断。
   这步幂等，已被旧包坑过的库重跑同一个包即自愈。
4. **发版记录在 `state/last-release.json`。** 记 version / tag / 发布时间 / db_sha256 /
   上一版 / 增量包起点与条目数。下次 `weekly_release.py --approve` 会先打印「上一版 → 本次」，
   没有这条记录就别发版——增量包的起点全靠它和账本的 `min_version` 对齐。

用户侧怎么知道有新包：`tools/check_update.py`。命令行、网页提示条
（`/api/law/update-status`）、macOS 双击脚本三个入口共用这一份判断逻辑，
不各写一套 —— 两边各写，迟早出现「网页说有新版、命令行说没有」。
它读 Release 的 `manifest.json` 比 `corpus_version`；程序版本另走 tag `app-v*`，
两者刻意分开：程序改个错别字不该逼用户重下 600 MB 数据包。

Release tag 统一为 `data-<corpus_version>`（如 `data-2026.12.07.1`），保留最近三个版本，
删除旧版全量包时保留其 manifest，避免老用户手上的 manifest 指向空。

### 上线同步（yilvai，2026-12-07 起）

GitHub 发版之后再同步线上检索库——MCP（`mcp.yilvai.com/law/mcp`）的数据源就是 yilvai 本机这份 SQLite：

```bash
cd china-law-search-api
tools/deploy_online_db.sh          # 上传 → 远端 sha/quick_check/条数校验 → 切 unit → 重启 → health
tools/deploy_online_db.sh --check  # 只比对远端是否已是最新
```

- 服务：`yilvai-law-search.service`（`/home/fumin/law_search`，uvicorn `127.0.0.1:8001`），unit 里 `Environment=LAW_DB_PATH=…` 指库文件。
- MCP 链路：nginx `mcp.yilvai.com /law/mcp` → `127.0.0.1:8000`（yilvai-new-backend，`FMZY_LAW_SEARCH_URL=http://127.0.0.1:8001`）→ 本机法规服务。
- 切换前自动把 unit 备份成 `…service.bak-<时间戳>`；旧库文件不删，回滚只需把 `LAW_DB_PATH` 改回旧路径并重启（脚本结尾会打印命令）。
- 冒烟：`curl -s localhost:8001/health` 的 `count` 应等于新库条文数；`/law/mcp` 用 GET 应回 405（说明路由在、只收 POST）。
- fmzy（`/home/fumin/law_ingest/`）那套是 skills 站用的，**不是 MCP 数据源**，不要同步错。

### 发布说明标准（2026-12-07 起统一）

`weekly_release.py` 生成，每次发版都按这个结构，不再只写部数和条数：

```
# 数据 <corpus_version>

条文截至 **<data_cutoff>**。库内 <总法规> 部法规、<总条文> 条条文（含历史版本）；
其中 <现行法规> 部有现行有效版本，非废止条文 <现行条文> 条。

本次新增 **N** 部、修订 **M** 部；新增条文 a 条、修改 b 条、删除 c 条。

## 新增

- **<法规名>**（<公布日> 公布，<施行日> 施行，<条数> 条）
  ……按公布日倒序，修改决定也列入（条数 1）

## 修订

**<公布日> 起施行**（k 部，共 x 条改动）
- <法规名> — x 条
  ……按公布日分组，组内按法规名排序

**库停在 <min_version> 或更晚的，下增量包即可，不必重新下全量。**

正文来自国家法律法规数据库及其原始镜像，条文文字不改写、不补标点。
```

- 数字口径固定：现行法规 = `status='effective'` 的不同 `norm_name`；现行条文 = 现行版本下非 `repealed` 的条文；两者都不含历史版本。
- 「本次新增/修订」取自计划文件的 `summary`；明细取自计划文件的 `laws`（`action=new/update`，修订条目用 `stats.changed` 计改动条数）。
- 只在确有需要时追加补充说明（例如增量包重出、数据修正），放在「下增量包」提示之前，一段为限。
- 不写代码级细节（改了哪个脚本、内部字段），发布页是给用户的。

## 已知限制

如实列出来，避免误用：

1. **整部法规废止没有独立入口。** 当前模型能表达「某版本被新版本取代」，
   但「这部法规整体废止、无新版本替代」需要人工处理：直接改库
   （`law_versions.status` 置 `repealed`、条文置 `repealed` 并补 `repeal_date`），
   或后续版本补一个 `tools/repeal_law.py`。
2. **只认 Markdown 与 doc/docx。** PDF、扫描件需先 OCR 成文本，再转 Markdown。
3. **条号解析有边界。** 条文以「第X条」开头的正文才能自动切分；
   附件、表格、成段不分条的法规（如部分决定、批复）可能解析不全，需要人工核对报告。
4. **法规名靠归一化匹配。** 「中华人民共和国劳动合同法」与「劳动合同法」视为同一部；
   但简称差异过大（如「民诉法」vs「中华人民共和国民事诉讼法」）不会被自动识别为同一部，
   会被当作新法规导入。投放前请按官方全名命名文件。
5. **首次建库默认只保留每部法规的最新版本。** 官方源目录里同一部法规常有多份
   （不同公布日期），`build_sqlite_from_markdown.py` 默认只取最新一份，并在输出里
   报「跳过历史版本 N 份」。需要连历史版本一起进库时加 `--keep-history`，
   此时旧版本条文会标为 `repealed`、失效日取新版施行日，检索默认不返回。
6. **向量索引是按法规局部重建的。** 若手工改了库里条文而没有走流水线，向量库会与 SQLite 脱节，
   此时应整体重建向量库。

## 日常操作速查

```bash
# 只出报告，反复跑都安全
python tools/update.py --inbox inbox/

# 看报告
open reports/changes-*.html

# 确认写库（顺带重建本次法规的向量）
python tools/update.py --apply reports/changes-xxx.plan.json --approve --vectors

# 只跑比对，不写报告
python tools/diff_articles.py --inbox inbox/

# 打完补丁发版
python tools/make_delta.py --plan reports/changes-xxx.plan.json --db data/law_data.db --out dist/delta-x.json
python tools/make_release.py --db data/law_data.db --delta dist/delta-x.json --out-dir dist/

# 发版后自查：线上看到的版本对不对（用户视角的那条路径）
python tools/check_update.py --json
```

---

**壹律从简** · [www.yilvai.com](https://www.yilvai.com) · 作者：网络小菜鸟 · 微信：`pmfumin`
