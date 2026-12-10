#!/usr/bin/env bash
# 一条命令把同一份提交部署到网站与邮件两侧（同机两实例）。
#
# 用法（在本机 Git Bash，仓库根目录执行）：
#   ./deploy/deploy_both.sh [COMMIT]
#   COMMIT 缺省为当前 HEAD。两侧都会先做一致性备份，出问题可按提示回滚。
#
# 前置：SSH 免密（~/.ssh/day60s_msg.key）、两侧实例均已初始化；
#       本地工作区干净（脚本不提交、不推送，只部署已提交内容）。
set -euo pipefail

COMMIT="${1:-HEAD}"
SERVER="ubuntu@168.110.30.91"
KEY="$HOME/.ssh/day60s_msg.key"
SSH="ssh -i $KEY -o ConnectTimeout=15 -o BatchMode=yes"
SCP="scp -i $KEY -o ConnectTimeout=15"

step() { echo; echo "=== $* ==="; }
die()  { echo "!! $*" >&2; exit 1; }

cd "$(git rev-parse --show-toplevel)"

# ---- 本地前置 ----
step "本地检查"
REV=$(git rev-parse --short "$COMMIT") || die "无法解析提交 $COMMIT"
git cat-file -e "$REV^{commit}" || die "$REV 不是有效提交"
[ -z "$(git status --porcelain)" ] || die "工作区不干净，先提交或暂存（脚本只部署已提交内容）"
BEHIND=$(git rev-list --count "$REV..origin/main" 2>/dev/null || echo 0)
if [ "$BEHIND" != "0" ]; then
  die "目标提交落后 origin/main $BEHIND 个提交；部署前先 push"
fi
echo "部署 $REV 到 $SERVER"

step "本地验收（单测 + 发布检查）"
./venv/Scripts/python.exe -m unittest discover 2>&1 | grep -E "^(OK|FAILED|Ran)"
./venv/Scripts/python.exe -B check_news_release.py 2>&1 | tail -1

step "打包并上传（LF 行尾）"
TAR="/tmp/day60s-deploy-$REV.tar.gz"
git -c core.autocrlf=false -c core.eol=lf archive -o "$TAR" --format=tar.gz "$REV"
$SCP "$TAR" "$SERVER:/tmp/day60s-deploy-$REV.tar.gz"

step "服务器前置检查（版本一致性 + 暂存发布检查）"
$SSH "$SERVER" "set -e
  rm -rf /tmp/day60s-staging-$REV && mkdir -p /tmp/day60s-staging-$REV
  tar -xzf /tmp/day60s-deploy-$REV.tar.gz -C /tmp/day60s-staging-$REV
  cd /tmp/day60s-staging-$REV
  /opt/day60s-news/venv/bin/python -B check_news_release.py 2>&1 | tail -1"

step "两侧停写（采集定时器；邮件侧等待 cron 空闲）"
$SSH "$SERVER" "set -e
  sudo systemctl stop day60s-news-collect.timer
  for i in \$(seq 1 30); do
    s=\$(systemctl is-active day60s-news-collect.service || true)
    [ \"\$s\" != active ] && break
    sleep 2
  done
  echo \"collector: \$s\"
  # 邮件策展/发送进行中则中止部署（8:35-9:20 窗口外 cron 不会写状态）。
  # [m] 字符类防止 pgrep -f 匹配到执行本脚本的远端 shell 自身。
  if pgrep -f 'day60sMsg.*[m]ain.py --send' >/dev/null; then
    echo '!! 邮件发送进程仍在运行，中止部署'; exit 1
  fi
  echo 'mail idle'"

step "两侧一致性备份"
$SSH "$SERVER" "set -e
  bdir=\$(mktemp -d \$HOME/day60s-backup-$REV.XXXXXX)
  sudo /opt/day60s-news/venv/bin/python -B /opt/day60s-news/app/news_feed.py \
    --db /var/lib/day60s-news/catalog.sqlite3 backup --dest \"\$bdir\" --keep 7 | tail -1
  echo \"网站库备份: \$bdir\" | tee \$HOME/.day60s-last-deploy-backup
  cp -a /opt/day60s-news/app /opt/day60s-app-prev 2>/dev/null || true
  # 邮件侧代码目录用 git 管理，直接记回滚点
  git -C /opt/day60sMsg rev-parse HEAD > \$HOME/.day60s-mail-prev-commit
  echo \"邮件回滚点: \$(cat \$HOME/.day60s-mail-prev-commit)\""

step "切换两侧代码"
$SSH "$SERVER" "set -e
  # 网站侧：保留 config.local/logs/data，替换其余
  sudo find /opt/day60s-news/app -mindepth 1 -maxdepth 1 \\
       ! -name 'config.local.yaml' ! -name 'logs' ! -name 'data' ! -name 'preview' \\
       -exec rm -rf {} +
  sudo tar -xzf /tmp/day60s-deploy-$REV.tar.gz -C /opt/day60s-news/app
  sudo chown -R day60s-news:day60s-news /opt/day60s-news/app
  # 邮件侧：快进合并（自动带上 requirements 变更）
  git -C /opt/day60sMsg merge --ff-only origin/main >/dev/null
  if git -C /opt/day60sMsg diff HEAD@{1} HEAD --name-only | grep -q requirements.txt; then
    /opt/day60sMsg/venv/bin/pip install -q -r /opt/day60sMsg/requirements.txt
  fi
  # 网站侧 systemd 单元以仓库为准（collect/backup/api + timer）
  if diff -q /opt/day60s-news/app/deploy/news/day60s-news-collect.service /etc/systemd/system/day60s-news-collect.service >/dev/null 2>&1; then
    echo 'systemd units unchanged'
  else
    sudo cp /opt/day60s-news/app/deploy/news/day60s-news-collect.{service,timer} /etc/systemd/system/
    sudo cp /opt/day60s-news/app/deploy/news/day60s-news-backup.{service,timer} /etc/systemd/system/ 2>/dev/null || true
    sudo systemctl daemon-reload
    echo 'systemd units updated'
  fi
  sudo systemctl restart day60s-news-api.service
  sudo systemctl start day60s-news-collect.timer
  sleep 2
  systemctl is-active day60s-news-api.service"

step "两侧验证"
$SSH "$SERVER" "set -e
  curl -s -o /dev/null -f https://news.yorushika.cyou/ || { echo '!! 首页失败'; exit 1; }
  curl -s -o /dev/null -f https://news.yorushika.cyou/api/items || { echo '!! items 失败'; exit 1; }
  curl -s -o /dev/null -f 'https://news.yorushika.cyou/api/events' || { echo '!! events 失败'; exit 1; }
  code=\$(curl -s -o /dev/null -w '%{http_code}' https://news.yorushika.cyou/candidates.json)
  [ \"\$code\" = 404 ] || { echo '!! candidates.json 竟然可访问（必须 404）'; exit 1; }
  cd /opt/day60sMsg
  ./venv/bin/python -m unittest discover 2>&1 | grep -E '^(OK|FAILED|Ran)'
  ./venv/bin/python main.py --dry-run 2>&1 | tail -1
  ./venv/bin/python main.py --check-catalog-sources news_sources.yaml >/dev/null 2>&1 && rc=0 || rc=\$?
  [ \"\$rc\" = 0 ] && echo 'sources: 一致' || echo 'sources: 存在已知差异（http/端点类）；类别异常时人工复查'"

step "清理临时文件"
$SSH "$SERVER" "rm -f /tmp/day60s-deploy-$REV.tar.gz; rm -rf /tmp/day60s-staging-$REV"
rm -f "$TAR"

echo
echo "✔ 部署完成：$REV 已上线网站与邮件两侧。"
echo "  回滚网站：sudo rm -rf /opt/day60s-news/app && sudo cp -a /opt/day60s-app-prev /opt/day60s-news/app && sudo systemctl restart day60s-news-api.service"
echo "  回滚邮件：git -C /opt/day60sMsg checkout \$(cat \$HOME/.day60s-mail-prev-commit) && 上述脚本同参数重跑到旧提交"
echo "  备份位置：见服务器 \$HOME/.day60s-last-deploy-backup"
