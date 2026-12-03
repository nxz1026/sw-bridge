#!/bin/bash
# 给 nginx 加 /bridge/ 反代（需要 sudo）
#
# 用法：
#   sudo bash /home/ubuntu/DSH/sw-miniprogram/deploy/apply-nginx.sh
#
# 做三件事：备份配置 → 插入 location 块 → nginx -t 通过才 reload

set -euo pipefail

CONF=/etc/nginx/sites-enabled/dsh-web
SNIPPET=/home/ubuntu/DSH/sw-miniprogram/deploy/nginx-bridge.conf
STAMP=$(date +%Y%m%d-%H%M%S)

if [ "$(id -u)" -ne 0 ]; then
  echo "需要 root：sudo bash $0" >&2
  exit 1
fi

if grep -q "location /bridge/" "$CONF"; then
  echo "已存在 /bridge/ 配置，跳过插入（如需重装先手动删除旧块）"
else
  cp "$CONF" "$CONF.bak-$STAMP"
  echo "已备份：$CONF.bak-$STAMP"

  python3 - "$CONF" "$SNIPPET" <<'PY'
import sys
from pathlib import Path

conf_path, snippet_path = Path(sys.argv[1]), Path(sys.argv[2])
text = conf_path.read_text(encoding="utf-8")
snippet = snippet_path.read_text(encoding="utf-8")

anchor = "    location = /sw-api { return 301 /sw-api/; }"
if anchor not in text:
    sys.exit("找不到 /sw-api 锚点，请手动插入")

block = f"""
    # ── 社工小程序桥接服务（{Path(snippet_path).name}）──
{snippet}
"""
text = text.replace(anchor, block.lstrip("\n") + "\n" + anchor, 1)
conf_path.write_text(text, encoding="utf-8")
print("插入完成")
PY
fi

nginx -t
systemctl reload nginx
echo "已 reload"
echo "验证：curl -s https://127.0.0.1/bridge/health -k"
