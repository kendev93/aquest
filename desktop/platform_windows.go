//go:build windows

package main

import (
	"encoding/base64"
	"fmt"
	"os"
	"os/exec"
	"strings"
	"unicode/utf16"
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

func encodeUTF16LEBase64(text string) string {
	codeUnits := utf16.Encode([]rune(text))
	payload := make([]byte, 0, len(codeUnits)*2)
	for _, unit := range codeUnits {
		payload = append(payload, byte(unit), byte(unit>>8))
	}
	return base64.StdEncoding.EncodeToString(payload)
}
