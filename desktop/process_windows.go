//go:build windows

package main

import (
	"context"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"time"
	"unsafe"

	"golang.org/x/sys/windows"
)

const createNoWindowFlag = 0x08000000

// configureCommand 隐藏子进程控制台窗口，避免双击启动时弹出多个黑框。
func configureCommand(cmd *exec.Cmd) {
	cmd.SysProcAttr = &syscall.SysProcAttr{
		HideWindow:    true,
		CreationFlags: createNoWindowFlag,
	}
}

// platformHandle 保存子进程所属的 Job Object 句柄。
type platformHandle struct {
	job windows.Handle
	pid int
}

// attachPlatform 把子进程加入 Job Object，并设置启动器退出时自动结束子进程。
func attachPlatform(cmd *exec.Cmd) (*platformHandle, error) {
	return attachWindowsPID(cmd.Process.Pid)
}

func attachWindowsPID(pid int) (*platformHandle, error) {
	job, err := windows.CreateJobObject(nil, nil)
	if err != nil {
		return nil, err
	}
	info := windows.JOBOBJECT_EXTENDED_LIMIT_INFORMATION{
		BasicLimitInformation: windows.JOBOBJECT_BASIC_LIMIT_INFORMATION{
			LimitFlags: windows.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
		},
	}
	if _, err := windows.SetInformationJobObject(
		job,
		windows.JobObjectExtendedLimitInformation,
		uintptr(unsafe.Pointer(&info)),
		uint32(unsafe.Sizeof(info)),
	); err != nil {
		_ = windows.CloseHandle(job)
		return nil, err
	}
	processHandle, err := windows.OpenProcess(
		windows.PROCESS_SET_QUOTA|windows.PROCESS_TERMINATE,
		false,
		uint32(pid),
	)
	if err != nil {
		_ = windows.CloseHandle(job)
		return nil, err
	}
	defer windows.CloseHandle(processHandle)
	if err := windows.AssignProcessToJobObject(job, processHandle); err != nil {
		_ = windows.CloseHandle(job)
		return nil, err
	}
	return &platformHandle{job: job, pid: pid}, nil
}

// killTree 强制结束 Job Object 里的全部进程。
func (h *platformHandle) killTree() {
	if h == nil || h.job == 0 {
		return
	}
	_ = windows.TerminateJobObject(h.job, 1)
}

// close 释放 Job Object 句柄；KILL_ON_JOB_CLOSE 会顺带清理残留子进程。
func (h *platformHandle) close() {
	if h == nil || h.job == 0 {
		return
	}
	_ = windows.CloseHandle(h.job)
	h.job = 0
}

// pg_ctl starts PostgreSQL with a restricted token when the launcher is elevated.
func (m *postgresManager) startElevatedPostgres(ctx context.Context, logPath string) (bool, error) {
	if !windows.GetCurrentProcessToken().IsElevated() {
		return false, nil
	}
	logFile, err := os.OpenFile(logPath, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o600)
	if err != nil {
		return true, err
	}
	if err := logFile.Close(); err != nil {
		return true, err
	}
	controlLog, err := os.OpenFile(filepath.Join(filepath.Dir(logPath), "pg_ctl.log"),
		os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o600)
	if err != nil {
		return true, err
	}
	defer controlLog.Close()

	startCtx, cancel := context.WithTimeout(ctx, 35*time.Second)
	defer cancel()
	cmd := exec.CommandContext(startCtx, m.binary("pg_ctl"),
		"start", "-D", shortPathArg(m.pgDataDir), "-l", shortPathArg(logPath),
		"-o", fmt.Sprintf("-h 127.0.0.1 -p %d", m.port), "-w", "-t", "30",
	)
	cmd.Env = append(os.Environ(), m.env()...)
	// PostgreSQL can inherit pg_ctl's output handles on Windows. A file lets
	// Wait return when pg_ctl exits, even while the database remains running.
	cmd.Stdout = controlLog
	cmd.Stderr = controlLog
	configureCommand(cmd)
	if err := cmd.Run(); err != nil {
		_ = m.stop()
		if startCtx.Err() != nil {
			err = startCtx.Err()
		}
		return true, fmt.Errorf("pg_ctl 启动 PostgreSQL 失败，详见 %s: %w", controlLog.Name(), err)
	}
	pidFile, err := os.ReadFile(filepath.Join(m.pgDataDir, "postmaster.pid"))
	if err == nil {
		var pid int
		pid, err = strconv.Atoi(strings.TrimSpace(strings.SplitN(string(pidFile), "\n", 2)[0]))
		if err == nil && pid > 0 {
			m.restrictedJob, err = attachWindowsPID(pid)
		} else if err == nil {
			err = fmt.Errorf("无效的 PostgreSQL PID: %d", pid)
		}
	}
	if err != nil {
		_ = m.stop()
		return true, fmt.Errorf("托管 PostgreSQL 进程失败: %w", err)
	}
	return true, nil
}
