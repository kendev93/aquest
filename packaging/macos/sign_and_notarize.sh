#!/usr/bin/env bash
# 对 AQuest.app 做签名/公证并生成带拖拽引导界面的 dmg。
#
# 用法：
#   packaging/macos/sign_and_notarize.sh <AQuest.app> <输出 dmg> [卷名] [使用手册路径]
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
  echo "用法: $0 <AQuest.app> <输出 dmg> [卷名] [使用手册路径]" >&2
  exit 2
fi

APP_PATH="$1"
DMG_PATH="$2"
VOLUME_NAME="${3:-AQuest}"
MANUAL_PATH="${4:-}"
SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ENTITLEMENTS="$SCRIPT_DIR/aquest-backend.entitlements"
BACKGROUND_IMAGE="$SCRIPT_DIR/dmg-background.png"
APP_ICON="$APP_PATH/Contents/Resources/AQuest.icns"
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
WORK_DIR=$(mktemp -d "${TMPDIR:-/tmp}/aquest-dmg.XXXXXX")
STAGE_DIR="$WORK_DIR/stage"
RW_DMG="$WORK_DIR/aquest-rw.dmg"
MOUNT_POINT=""
LAYOUT_SCRIPT="$WORK_DIR/layout.applescript"

cleanup() {
  if [ -n "$MOUNT_POINT" ] && [ -d "$MOUNT_POINT" ]; then
    hdiutil detach "$MOUNT_POINT" -quiet 2>/dev/null \
      || hdiutil detach "$MOUNT_POINT" -force -quiet 2>/dev/null \
      || true
  fi
  rm -rf "$WORK_DIR"
}
trap cleanup EXIT

mkdir -p "$STAGE_DIR/.background"
ditto "$APP_PATH" "$STAGE_DIR/AQuest.app"
ln -s /Applications "$STAGE_DIR/Applications"
if [ -n "$MANUAL_PATH" ]; then
  cp "$MANUAL_PATH" "$STAGE_DIR/AQuest-平台使用手册.txt"
fi
cp "$BACKGROUND_IMAGE" "$STAGE_DIR/.background/background.png"
if [ -f "$APP_ICON" ]; then
  cp "$APP_ICON" "$STAGE_DIR/.VolumeIcon.icns"
fi

# 先创建可写 dmg，挂载后写入卷图标与 Finder 窗口布局，再压缩成最终 UDZO。
hdiutil create \
  -volname "$VOLUME_NAME" \
  -srcfolder "$STAGE_DIR" \
  -fs HFS+ \
  -format UDRW \
  -ov \
  "$RW_DMG" >/dev/null

ATTACH_OUTPUT=$(hdiutil attach -readwrite -noverify -noautoopen "$RW_DMG")
MOUNT_POINT=$(printf '%s\n' "$ATTACH_OUTPUT" | tail -n 1 | cut -f3-)
if [ -z "$MOUNT_POINT" ] || [ ! -d "$MOUNT_POINT" ]; then
  echo "无法确定磁盘映像挂载目录：$ATTACH_OUTPUT" >&2
  exit 1
fi

mkdir -p "$MOUNT_POINT/.background"
cp "$BACKGROUND_IMAGE" "$MOUNT_POINT/.background/background.png"
# 如果系统里已经挂载了同名卷，hdiutil 会把新卷命名为 "AQuest 0.5.0 1"，
# Finder 脚本必须使用实际挂载卷名，否则会操作到旧卷上。
MOUNTED_VOLUME_NAME=$(basename -- "$MOUNT_POINT")

cat > "$LAYOUT_SCRIPT" <<'APPLESCRIPT'
on run argv
  set volumeName to item 1 of argv
  set mountPath to item 2 of argv
  tell application "Finder"
    tell disk volumeName
      open
      set current view of container window to icon view
      set toolbar visible of container window to false
      set statusbar visible of container window to false
      set the bounds of the container window to {200, 160, 840, 580}
      set viewOptions to the icon view options of container window
      set arrangement of viewOptions to not arranged
      set icon size of viewOptions to 96
      set text size of viewOptions to 13
      set background picture of viewOptions to POSIX file (mountPath & "/.background/background.png")
      set position of item "AQuest.app" of container window to {170, 205}
      set position of item "Applications" of container window to {470, 205}
      if exists item "AQuest-平台使用手册.txt" of container window then
        set position of item "AQuest-平台使用手册.txt" of container window to {320, 325}
      end if
      update without registering applications
      delay 1
      close
    end tell
  end tell
end run
APPLESCRIPT

# Finder 自动化在无 GUI 的 CI 上可能失败或卡住，设置超时并允许降级继续完成打包。
run_with_timeout() {
  local timeout_seconds="$1"
  shift
  "$@" &
  local child_pid=$!
  (
    sleep "$timeout_seconds"
    kill -TERM "$child_pid" 2>/dev/null || true
  ) &
  local watcher_pid=$!
  local status=0
  wait "$child_pid" || status=$?
  kill "$watcher_pid" 2>/dev/null || true
  wait "$watcher_pid" 2>/dev/null || true
  return "$status"
}

if ! run_with_timeout 30 osascript "$LAYOUT_SCRIPT" "$MOUNTED_VOLUME_NAME" "$MOUNT_POINT"; then
  echo "警告：设置 Finder 窗口布局失败，仍会生成带背景与卷图标的 dmg" >&2
fi

# 等 Finder 把窗口位置与背景写入卷根的 .DS_Store 后再卸载。
sleep 1
# 在布局完成后再写入卷图标：Finder 的 update 操作在某些 macOS 版本上会移除
# 已存在的 .VolumeIcon.icns，必须在它之后补回并设置自定义图标标志。
if [ -f "$APP_ICON" ]; then
  cp "$APP_ICON" "$MOUNT_POINT/.VolumeIcon.icns"
  if command -v SetFile >/dev/null 2>&1; then
    SetFile -a C "$MOUNT_POINT"
  fi
fi
sleep 1
sync
if [ ! -f "$MOUNT_POINT/.DS_Store" ]; then
  echo "警告：未生成 .DS_Store，Finder 可能不会自动应用窗口布局" >&2
fi
hdiutil detach "$MOUNT_POINT" -quiet \
  || hdiutil detach "$MOUNT_POINT" -quiet \
  || hdiutil detach "$MOUNT_POINT" -force -quiet
MOUNT_POINT=""

rm -f "$DMG_PATH"
hdiutil convert "$RW_DMG" -format UDZO -imagekey zlib-level=9 -o "$DMG_PATH" >/dev/null

# 给 dmg 文件本身设置品牌图标（Finder 中看到的是这个图标，而不是通用磁盘映像图标）。
# 通过 NSWorkspace 写入 FinderInfo/ResourceFork，且必须放在 codesign/公证之前。
apply_dmg_file_icon() {
  local icon_path="$APP_ICON"
  if [ ! -f "$icon_path" ]; then
    icon_path="$SCRIPT_DIR/../../assets/branding/aquest-mark.png"
  fi
  if [ ! -f "$icon_path" ]; then
    echo "警告：找不到 dmg 图标资源" >&2
    return 0
  fi
  if ! osascript -l JavaScript - "$icon_path" "$DMG_PATH" >/dev/null 2>&1 <<'JS'
ObjC.import('AppKit');
function run(argv) {
  const image = $.NSImage.alloc.initWithContentsOfFile(argv[0]);
  if (!image || image.isNil()) {
    throw new Error('无法读取 dmg 图标');
  }
  if (!$.NSWorkspace.sharedWorkspace.setIconForFileOptions(image, argv[1], 0)) {
    throw new Error('无法写入 dmg 图标');
  }
}
JS
  then
    echo "警告：设置 dmg 文件图标失败" >&2
  fi
}

apply_dmg_file_icon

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
