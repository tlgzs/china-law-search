#!/usr/bin/env bash
# 把本地 data/law_data.db 推到 yilvai，并切换线上「法规检索服务」（mcp.yilvai.com/law/mcp 的数据源）
#
# 用法：
#   tools/deploy_online_db.sh            # 上传 + 校验 + 切换 + 冒烟
#   tools/deploy_online_db.sh --check    # 只校验远端是否已是最新，不动服务
#
# 前置：本机可 `ssh yilvai`（root）；本地库已通过 release_gate（G1–G3 等）自检。
# 回滚：脚本结尾会打印具体命令；旧库文件不删除，改回 unit 里 LAW_DB_PATH 重启即可。
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
DB="${DB:-$ROOT/data/law_data.db}"
HOST="${HOST:-yilvai}"
DIR="${DIR:-/home/fumin/law_search/data}"
UNIT="${UNIT:-/etc/systemd/system/yilvai-law-search.service}"
SERVICE="${SERVICE:-yilvai-law-search}"
CHECK_ONLY=0
[[ "${1:-}" == "--check" ]] && CHECK_ONLY=1

[[ -f "$DB" ]] || { echo "找不到本地库：$DB" >&2; exit 1; }

VERSION="$(sqlite3 "$DB" "SELECT value FROM corpus_meta WHERE key='corpus_version'")"
[[ -n "$VERSION" ]] || { echo "读不到 corpus_version" >&2; exit 1; }
NAME="law_data_$(echo "$VERSION" | awk -F. '{printf "%s%s%s\n", $1,$2,$3}').db"   # 2026.12.07.1 -> law_data_20261207.db（同日多版共用名，覆盖前须确认）
SHA="$(shasum -a 256 "$DB" | awk '{print $1}')"
SIZE="$(stat -f%z "$DB" 2>/dev/null || stat -c%s "$DB")"

echo "== 本地 =="
echo "库      $DB"
echo "版本    $VERSION"
echo "sha256  $SHA"
echo "大小    $SIZE"

remote_check() {
  ssh -o ConnectTimeout=15 "$HOST" "cd '$DIR' && ls -l '$NAME' 2>/dev/null | awk '{print \$5}' && sha256sum '$NAME' | awk '{print \$1}'"
}

if [[ $CHECK_ONLY == 1 ]]; then
  out="$(remote_check || true)"
  rsize="$(echo "$out" | head -1)"; rsha="$(echo "$out" | tail -1)"
  if [[ "$rsha" == "$SHA" ]]; then echo "远端已是最新（$SIZE bytes）"; exit 0; fi
  echo "远端不一致：size=$rsize sha=$rsha"; exit 1
fi

echo "== 上传（rsync，断点续传）=="
rsync -az --partial --progress -e "ssh -o ConnectTimeout=20 -o ServerAliveInterval=30" \
  "$DB" "$HOST:$DIR/$NAME.tmp"
echo "== 远端校验 =="
ssh -o ConnectTimeout=15 "$HOST" "cd '$DIR' && r=\$(sha256sum '$NAME.tmp' | awk '{print \$1}') && [ \"\$r\" = '$SHA' ] && echo '  sha256 ok' && /home/fumin/yilvai-skills/venv/bin/python - '$NAME.tmp' <<'PY'
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
print('  quick_check:', c.execute('pragma quick_check').fetchone()[0])
print('  corpus_version:', c.execute(\"select value from corpus_meta where key='corpus_version'\").fetchone()[0])
print('  articles:', c.execute('select count(*) from law_articles').fetchone()[0])
print('  effective_laws:', c.execute(\"select count(distinct norm_name) from law_versions where status='effective'\").fetchone()[0])
PY"

echo "== 切换 =="
ssh -o ConnectTimeout=15 "$HOST" "set -e
cd '$DIR'
chown fumin:fumin '$NAME.tmp' && chmod 644 '$NAME.tmp' && mv '$NAME.tmp' '$NAME'
cp -a '$UNIT' '$UNIT.bak-$(date +%Y%m%d%H%M%S)'
sed -i -E 's#^Environment=LAW_DB_PATH=.*#Environment=LAW_DB_PATH=$DIR/$NAME#' '$UNIT'
systemctl daemon-reload && systemctl restart '$SERVICE'
sleep 6
systemctl is-active '$SERVICE'
curl -s localhost:8001/health"

echo
echo "== 回滚 =="
echo "ssh $HOST \"ls -t $UNIT.bak-* | head -1\"   # 找到备份"
echo "ssh $HOST \"cp -a <备份> $UNIT && systemctl daemon-reload && systemctl restart $SERVICE\""
echo "旧库文件保留在 $DIR，未删除。"
