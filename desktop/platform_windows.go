//go:build windows

package main

import (
	"encoding/base64"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"unicode/utf16"

	"golang.org/x/sys/windows"
)

// openBrowser 使用系统默认浏览器打开地址。
func openBrowser(target string) error {
	cmd := exec.Command("rundll32", "url.dll,FileProtocolHandler", target)
	return cmd.Start()
}

// openPath 使用资源管理器打开目录。
func openPath(target string) error {
	cmd := exec.Command("explorer", target)
	return cmd.Start()
}

// shutdownSignals 返回需要响应并为服务收尾的退出信号。
func shutdownSignals() []os.Signal {
	return []os.Signal{os.Interrupt}
}

// showError 通过 PowerShell 弹出 Windows 消息框告知启动失败原因。
func showError(title, message string) {
	safeTitle := strings.ReplaceAll(title, "'", "''")
	safeMessage := strings.ReplaceAll(message, "'", "''")
	script := fmt.Sprintf(
		"Add-Type -AssemblyName PresentationFramework; "+
			"[System.Windows.MessageBox]::Show('%s', '%s') | Out-Null",
		safeMessage,
		safeTitle,
	)
	encoded := encodeUTF16LEBase64(script)
	cmd := exec.Command("powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded)
	configureCommand(cmd)
	_ = cmd.Run()
}

// shortPathArg 把路径转换为 Windows 8.3 短路径，避免 PostgreSQL 工具按 ANSI
// 代码页解析命令行时无法表示中文等非 ASCII 路径。目标尚未创建时，先转换最近的
// 已存在祖先目录，再拼接剩余的相对片段。
func shortPathArg(path string) string {
	clean := filepath.Clean(path)
	current := clean
	var suffix []string
	for {
		if short, ok := shortPathIfExists(current); ok && isASCII(short) {
			parts := append([]string{short}, suffix...)
			return filepath.Join(parts...)
		}
		parent := filepath.Dir(current)
		if parent == current {
			return path
		}
		suffix = append([]string{filepath.Base(current)}, suffix...)
		current = parent
	}
}

// shortPathIfExists 对已存在的路径调用 GetShortPathNameW；失败时返回 false。
func shortPathIfExists(path string) (string, bool) {
	if _, err := os.Stat(path); err != nil {
		return "", false
	}
	long, err := windows.UTF16PtrFromString(path)
	if err != nil {
		return "", false
	}
	size := uint32(260)
	for attempt := 0; attempt < 2; attempt++ {
		buffer := make([]uint16, size)
		length, err := windows.GetShortPathName(long, &buffer[0], size)
		if err != nil || length == 0 {
			return "", false
		}
		if int(length) < len(buffer) {
			return windows.UTF16ToString(buffer[:length]), true
		}
		size = length + 1
	}
	return "", false
}

// isASCII 判断字符串是否全部由 ASCII 字符组成。
func isASCII(value string) bool {
	for index := 0; index < len(value); index++ {
		if value[index] >= 0x80 {
			return false
		}
	}
	return true
}

func encodeUTF16LEBase64(text string) string {
	codeUnits := utf16.Encode([]rune(text))
	payload := make([]byte, 0, len(codeUnits)*2)
	for _, unit := range codeUnits {
		payload = append(payload, byte(unit), byte(unit>>8))
	}
	return base64.StdEncoding.EncodeToString(payload)
}
