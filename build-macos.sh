#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"

PYTHON="${PYTHON:-$ROOT/.venv/bin/python}"
DIST_DIR="$ROOT/dist-macos"
WORK_DIR="$ROOT/build-macos"

echo "=== [1/4] 语法检查 (JS & Python) ==="
if command -v node >/dev/null 2>&1; then
  node --check ntqq/ui/app.js
  node --check ntqq/ui/settings.js
  echo "JS 语法检查通过"
fi
"$PYTHON" -m py_compile desktop_main.py ntqq/*.py
echo "Python 语法检查通过"

echo "=== [2/4] 生成 macOS 应用图标 (.icns) ==="
mkdir -p "$WORK_DIR"
ICONSET="$WORK_DIR/Shijian.iconset"
rm -rf "$ICONSET"
mkdir -p "$ICONSET"
if command -v sips >/dev/null 2>&1 && command -v iconutil >/dev/null 2>&1 && [ -f ntqq/ui/app.ico ]; then
  BASE_PNG="$WORK_DIR/app_base.png"
  if sips -s format png ntqq/ui/app.ico --out "$BASE_PNG" >/dev/null 2>&1; then
    for sz in 16 32 128 256 512; do
      sips -z "$sz" "$sz" "$BASE_PNG" --out "$ICONSET/icon_${sz}x${sz}.png" >/dev/null 2>&1 || true
      sz2=$((sz * 2))
      sips -z "$sz2" "$sz2" "$BASE_PNG" --out "$ICONSET/icon_${sz}x${sz}@2x.png" >/dev/null 2>&1 || true
    done
    iconutil -c icns "$ICONSET" -o "$WORK_DIR/Shijian.icns" >/dev/null 2>&1 && echo "图标已生成: $WORK_DIR/Shijian.icns" || true
  fi
fi

echo "=== [3/4] PyInstaller 打包 Shijian.app ==="
"$PYTHON" -m PyInstaller --noconfirm --clean \
  --distpath "$DIST_DIR" \
  --workpath "$WORK_DIR" \
  Shijian-macOS.spec

APP_PATH="$DIST_DIR/Shijian.app"
echo "=== [4/4] ad-hoc 签名与冒烟验证 ==="
codesign --force --deep --sign - "$APP_PATH"
codesign --verify --deep --strict "$APP_PATH"

APP_BIN="$APP_PATH/Contents/MacOS/Shijian"
"$APP_BIN" --self-test
printf '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"smoke","version":"1.0"}}}\n' | "$APP_BIN" --mcp | grep -q '"serverInfo"'

ARCH="$(uname -m)"
DMG_NAME="Shijian-macOS-${ARCH}.dmg"
DMG_PATH="$DIST_DIR/$DMG_NAME"
DMG_STAGE="$WORK_DIR/dmg-staging"

echo "=== [5/5] 生成 DMG 分发镜像与 SHA-256 校验 ==="
rm -rf "$DMG_STAGE" "$DMG_PATH"
mkdir -p "$DMG_STAGE"
cp -R "$APP_PATH" "$DMG_STAGE/Shijian.app"
ln -s /Applications "$DMG_STAGE/Applications"
hdiutil create -volname "Shijian" -srcfolder "$DMG_STAGE" -ov -format UDZO "$DMG_PATH" >/dev/null
rm -rf "$DMG_STAGE"

(cd "$DIST_DIR" && shasum -a 256 "$DMG_NAME" > SHA256SUMS-macos.txt)

echo "打包与冒烟验证全部通过！"
echo "应用位置: $APP_PATH"
echo "镜像位置: $DMG_PATH"
cat "$DIST_DIR/SHA256SUMS-macos.txt"
du -sh "$APP_PATH" "$DMG_PATH"
