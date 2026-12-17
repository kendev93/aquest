#!/usr/bin/env bash
# 对 AQuest.app 做签名/公证并生成 dmg。
#
# 用法：
#   packaging/macos/sign_and_notarize.sh <AQuest.app> <输出 dmg> [卷名]
#
# 环境变量：
#   AQUEST_SIGN_IDENTITY         Developer ID Application 证书名称；留空时使用
#                                ad-hoc 签名（仅用于本地验证，不能通过 Gatekeeper）。
#   AQUEST_NOTARY_PROFILE        notarytool 的 keychain profile（优先）。
#   或同时提供：
#   AQUEST_APPLE_ID              Apple ID
#   AQUEST_APPLE_TEAM_ID         Team ID
#   AQUEST_APPLE_APP_PASSWORD    App 专用密码
#
# 注意：正式发布必须同时签名并公证，否则用户下载后会被 Gatekeeper 拦截。

set -euo pipefail

if [ "$#" -lt 2 ]; then
  echo "用法: $0 <AQuest.app> <输出 dmg> [卷名]" >&2
  exit 2
fi

APP_PATH="$1"
DMG_PATH="$2"
VOLUME_NAME="${3:-AQuest}"
SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ENTITLEMENTS="$SCRIPT_DIR/aquest-backend.entitlements"
IDENTITY="${AQUEST_SIGN_IDENTITY:-}"
SIGNED=0

if [ -z "$IDENTITY" ]; then
  echo "未配置 AQUEST_SIGN_IDENTITY，使用 ad-hoc 签名（仅用于本地验证）" >&2
  IDENTITY="-"
else
  SIGNED=1
fi

sign_file() {
  local file="$1"
  local args=(--force --sign "$IDENTITY")
  if [ "$SIGNED" -eq 1 ]; then
    args+=(--options runtime --timestamp)
    if [ "$(basename -- "$file")" = "aquest-backend" ]; then
      args+=(--entitlements "$ENTITLEMENTS")
    fi
  fi
  codesign "${args[@]}" "$file"
}

sign_nested_macho() {
  # 先签内部的全部 Mach-O，再签外层 bundle；漏签任何一个 dylib/so 都会导致公证失败。
  while IFS= read -r -d '' file; do
    if file "$file" | grep -q 'Mach-O'; then
      sign_file "$file"
    fi
  done < <(find "$APP_PATH/Contents" -type f -print0)
}

sign_nested_macho
if [ "$SIGNED" -eq 1 ]; then
  codesign --force --options runtime --timestamp --sign "$IDENTITY" "$APP_PATH"
else
  codesign --force --sign "$IDENTITY" "$APP_PATH"
fi

mkdir -p "$(dirname -- "$DMG_PATH")"
STAGE_DIR=$(mktemp -d "${TMPDIR:-/tmp}/aquest-dmg.XXXXXX")
cleanup() {
  rm -rf "$STAGE_DIR"
}
trap cleanup EXIT

ditto "$APP_PATH" "$STAGE_DIR/AQuest.app"
ln -s /Applications "$STAGE_DIR/Applications"
rm -f "$DMG_PATH"
hdiutil create -volname "$VOLUME_NAME" -srcfolder "$STAGE_DIR" -ov -format UDZO "$DMG_PATH"

if [ "$SIGNED" -eq 0 ]; then
  exit 0
fi

codesign --force --timestamp --sign "$IDENTITY" "$DMG_PATH"

if [ -n "${AQUEST_NOTARY_PROFILE:-}" ]; then
  xcrun notarytool submit "$DMG_PATH" --keychain-profile "$AQUEST_NOTARY_PROFILE" --wait
elif [ -n "${AQUEST_APPLE_ID:-}" ] && [ -n "${AQUEST_APPLE_TEAM_ID:-}" ] \
  && [ -n "${AQUEST_APPLE_APP_PASSWORD:-}" ]; then
  xcrun notarytool submit "$DMG_PATH" \
    --apple-id "$AQUEST_APPLE_ID" \
    --team-id "$AQUEST_APPLE_TEAM_ID" \
    --password "$AQUEST_APPLE_APP_PASSWORD" \
    --wait
else
  echo "已配置签名证书但缺少公证凭据（AQUEST_NOTARY_PROFILE 或 Apple ID 三元组）" >&2
  exit 1
fi

xcrun stapler staple "$DMG_PATH"
echo "已签名、公证并生成：$DMG_PATH"
