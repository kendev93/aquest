//go:build windows

package main

import (
	"os/exec"
	"syscall"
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
		uint32(cmd.Process.Pid),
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
	return &platformHandle{job: job, pid: cmd.Process.Pid}, nil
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
