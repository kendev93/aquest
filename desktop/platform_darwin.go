//go:build darwin

package main

import (
	"fmt"
	"os"
	"os/exec"
	"strings"
	"syscall"
)

// openBrowser 使用系统默认浏览器打开地址。
func openBrowser(target string) error {
	return exec.Command("open", target).Start()
}

// openPath 使用 Finder 打开目录。
func openPath(target string) error {
	return exec.Command("open", target).Start()
}

// shutdownSignals 返回需要响应并为服务收尾的退出信号。
func shutdownSignals() []os.Signal {
	return []os.Signal{os.Interrupt, syscall.SIGTERM}
}

// showError 通过系统弹窗告知用户启动失败原因。
func showError(title, message string) {
	escape := strings.NewReplacer(`\`, `\\`, `"`, `\"`, "\n", " ").Replace(message)
	script := fmt.Sprintf(`display alert "%s" message "%s" as critical`, title, escape)
	_ = exec.Command("osascript", "-e", script).Run()
}
