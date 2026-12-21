#!/usr/bin/env bash
set -euo pipefail

if [ $# -lt 1 ]; then
  echo "用法: ./release-macos.sh <版本号，如 1.0.3> [更新说明]"
  exit 2
fi

VER="${1#v}"
VER="${VER%-macos}"
TAG="v${VER}-macos"
NOTES="${2:-macOS Apple Silicon (arm64) 常规更新。}"
REPO="${SHIJIAN_RELEASE_REPO:-QianheYoung/shijian}"

ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"

if ! command -v gh >/dev/null 2>&1; then
  echo "未检测到 gh，请先运行: brew install gh && gh auth login"
  exit 1
fi

echo "=== [1/4] 更新版本号到 $VER ==="
.venv/bin/python -c "
from pathlib import Path
import re
p1 = Path('ntqq/updater.py')
p1.write_text(re.sub(r'APP_VERSION\s*=\s*\"[^\"]+\"', f'APP_VERSION = \"$VER\"', p1.read_text('utf-8')), 'utf-8')
p2 = Path('Shijian-macOS.spec')
s2 = p2.read_text('utf-8')
s2 = re.sub(r'(\"CFBundleShortVersionString\":\s*)\"[^\"]+\"', rf'\1\"$VER\"', s2)
s2 = re.sub(r'(\"CFBundleVersion\":\s*)\"[^\"]+\"', rf'\1\"$VER\"', s2)
p2.write_text(s2, 'utf-8')
"

if ! git diff --quiet ntqq/updater.py Shijian-macOS.spec; then
  git add ntqq/updater.py Shijian-macOS.spec
  git commit -m "chore(release): bump macOS version to $VER"
fi

echo "=== [2/4] 本地极速打包 Shijian.app & DMG ==="
./build-macos.sh

echo "=== [3/4] 推送代码与标签 $TAG ==="
git tag -f "$TAG"
git push fork feat/macos
git push -f fork "$TAG"

echo "=== [4/4] 发布到 GitHub Releases ($REPO) ==="
DMG="dist-macos/Shijian-macOS-$(uname -m).dmg"
SHA="dist-macos/SHA256SUMS-macos.txt"
FULL_NOTES="$NOTES

首次打开如遇未公证提示，在终端执行一次：
\`\`\`bash
xattr -cr /Applications/Shijian.app
\`\`\`"

if gh release view "$TAG" --repo "$REPO" >/dev/null 2>&1; then
  gh release upload "$TAG" "$DMG" "$SHA" --repo "$REPO" --clobber
  gh release edit "$TAG" --repo "$REPO" --title "拾笺 Shijian v$VER (macOS)" --notes "$FULL_NOTES" --latest
else
  gh release create "$TAG" "$DMG" "$SHA" \
    --repo "$REPO" \
    --title "拾笺 Shijian v$VER (macOS)" \
    --notes "$FULL_NOTES" \
    --latest
fi

echo "完成！已发布 https://github.com/$REPO/releases/tag/$TAG"
