//go:build !windows

package main

import (
	"context"
	"os/exec"
	"syscall"
)

// configureCommand 让子进程进入独立进程组，超时强杀时可以清理整棵进程树。
func configureCommand(cmd *exec.Cmd) {
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
}

// platformHandle 记录 Unix 子进程的进程组号。
type platformHandle struct {
	pid int
}

// attachPlatform 记录子进程 pid 作为进程组 leader。
func attachPlatform(cmd *exec.Cmd) (*platformHandle, error) {
	return &platformHandle{pid: cmd.Process.Pid}, nil
}

// killTree 强制结束整个进程组。
func (h *platformHandle) killTree() {
	if h == nil || h.pid <= 0 {
		return
	}
	_ = syscall.Kill(-h.pid, syscall.SIGKILL)
}

// close Unix 下没有额外的系统句柄需要释放。
func (h *platformHandle) close() {}

// shortPathArg 非 Windows 平台直接返回原路径。
func shortPathArg(path string) string {
	return path
}

// validateNativePaths 非 Windows 平台无需校验路径编码。
func validateNativePaths(_, _, _ string) error {
	return nil
}

func (m *postgresManager) startElevatedPostgres(_ context.Context, _ string) (bool, error) {
	return false, nil
}
