package main

import (
	"context"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"
)

// childOptions 描述一个由启动器托管的长期子进程。
type childOptions struct {
	name       string
	executable string
	args       []string
	env        []string
	dir        string
	logPath    string
}

// childProcess 封装启动器托管的子进程及其退出状态。
type childProcess struct {
	name     string
	cmd      *exec.Cmd
	stdin    io.WriteCloser
	logFile  *os.File
	exited   chan struct{}
	exitErr  error
	platform *platformHandle
}

// startChild 启动子进程，stdout/stderr 追加到日志文件。
func startChild(opts childOptions) (*childProcess, error) {
	if err := os.MkdirAll(filepath.Dir(opts.logPath), 0o755); err != nil {
		return nil, fmt.Errorf("创建 %s 日志目录失败: %w", opts.name, err)
	}
	logFile, err := os.OpenFile(opts.logPath, os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o644)
	if err != nil {
		return nil, fmt.Errorf("打开 %s 日志失败: %w", opts.name, err)
	}

	cmd := exec.Command(opts.executable, opts.args...)
	if opts.dir != "" {
		cmd.Dir = opts.dir
	}
	// 后追加的环境变量覆盖继承来的同名变量，保证桌面端注入的配置生效。
	cmd.Env = append(os.Environ(), opts.env...)
	cmd.Stdout = logFile
	cmd.Stderr = logFile
	stdin, err := cmd.StdinPipe()
	if err != nil {
		_ = logFile.Close()
		return nil, fmt.Errorf("创建 %s 控制管道失败: %w", opts.name, err)
	}

	configureCommand(cmd)
	if err := cmd.Start(); err != nil {
		_ = stdin.Close()
		_ = logFile.Close()
		return nil, fmt.Errorf("启动 %s 失败: %w", opts.name, err)
	}

	handle, err := attachPlatform(cmd)
	if err != nil {
		_ = cmd.Process.Kill()
		_ = stdin.Close()
		_ = logFile.Close()
		return nil, fmt.Errorf("托管 %s 进程失败: %w", opts.name, err)
	}

	process := &childProcess{
		name:     opts.name,
		cmd:      cmd,
		stdin:    stdin,
		logFile:  logFile,
		exited:   make(chan struct{}),
		platform: handle,
	}
	go func() {
		process.exitErr = cmd.Wait()
		if process.platform != nil {
			process.platform.close()
		}
		_ = process.logFile.Close()
		close(process.exited)
	}()
	return process, nil
}

// hasExited 非阻塞判断子进程是否已经结束。
func (p *childProcess) hasExited() bool {
	if p == nil {
		return true
	}
	select {
	case <-p.exited:
		return true
	default:
		return false
	}
}

// waitExited 在指定超时内等待子进程结束。
func (p *childProcess) waitExited(timeout time.Duration) bool {
	if p == nil {
		return true
	}
	if timeout <= 0 {
		return p.hasExited()
	}
	select {
	case <-p.exited:
		return true
	case <-time.After(timeout):
		return false
	}
}

// stopGracefully 通过 stdin 控制通道通知子进程退出，超时后强制结束进程树。
func (p *childProcess) stopGracefully(timeout time.Duration) error {
	if p == nil || p.hasExited() {
		return nil
	}
	if p.stdin != nil {
		_, _ = io.WriteString(p.stdin, "shutdown\n")
		_ = p.stdin.Close()
		p.stdin = nil
	}
	if p.waitExited(timeout) {
		return nil
	}
	p.killTree()
	if !p.waitExited(5 * time.Second) {
		return fmt.Errorf("等待 %s 退出超时", p.name)
	}
	return nil
}

// killTree 强制结束子进程及其后代进程。
func (p *childProcess) killTree() {
	if p == nil || p.platform == nil {
		return
	}
	p.platform.killTree()
}

// terminate 强制结束子进程并等待回收。
func (p *childProcess) terminate(timeout time.Duration) error {
	if p == nil || p.hasExited() {
		return nil
	}
	p.killTree()
	if !p.waitExited(timeout) {
		return fmt.Errorf("%s 未能在 %s 内退出", p.name, timeout)
	}
	return nil
}

// runCommand 执行一次性命令并返回合并后的输出。
func runCommand(
	ctx context.Context,
	executable string,
	args []string,
	env []string,
	timeout time.Duration,
) (string, error) {
	return runCommandWithInput(ctx, executable, args, env, timeout, "")
}

// runCommandWithInput 执行一次性命令，可选地把 input 写入标准输入。
func runCommandWithInput(
	ctx context.Context,
	executable string,
	args []string,
	env []string,
	timeout time.Duration,
	input string,
) (string, error) {
	commandCtx := ctx
	var cancel context.CancelFunc
	if timeout > 0 {
		commandCtx, cancel = context.WithTimeout(ctx, timeout)
		defer cancel()
	}

	cmd := exec.CommandContext(commandCtx, executable, args...)
	cmd.Env = append(os.Environ(), env...)
	if input != "" {
		cmd.Stdin = strings.NewReader(input)
	}
	configureCommand(cmd)
	output, err := cmd.CombinedOutput()
	text := string(output)
	if ctx.Err() != nil {
		return text, ctx.Err()
	}
	if commandCtx.Err() == context.DeadlineExceeded {
		return text, fmt.Errorf("%s 执行超时（%s）", filepath.Base(executable), timeout)
	}
	if err != nil {
		return text, fmt.Errorf("%s 执行失败: %w%s", filepath.Base(executable), err, outputSuffix(text))
	}
	return text, nil
}

// outputSuffix 截取命令输出的末尾，附在错误信息里方便定位问题。
func outputSuffix(output string) string {
	trimmed := strings.TrimSpace(output)
	if trimmed == "" {
		return ""
	}
	const limit = 600
	if len(trimmed) > limit {
		trimmed = "…" + trimmed[len(trimmed)-limit:]
	}
	return "：" + trimmed
}
