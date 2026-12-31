package main

import (
	"context"
	"errors"
	"fmt"
	"log"
	"net"
	"net/url"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"time"
)

// postgresManager 管理随安装包分发的 PostgreSQL 19 实例。
//
// 数据库目录与日志放在用户数据目录，二进制来自安装包资源目录；只监听
// 127.0.0.1 的专用端口，首次启动时自动 initdb 并创建 aquest 数据库。
type postgresManager struct {
	rootDir       string
	binDir        string
	dataDir       string
	pgDataDir     string
	port          int
	password      string
	logger        *log.Logger
	proc          *childProcess
	restrictedJob *platformHandle
}

// newPostgresManager 创建 PostgreSQL 管理器。
func newPostgresManager(rootDir, dataDir string, port int, logger *log.Logger) *postgresManager {
	return &postgresManager{
		rootDir:   rootDir,
		binDir:    filepath.Join(rootDir, "bin"),
		dataDir:   dataDir,
		pgDataDir: filepath.Join(dataDir, "pgdata"),
		port:      port,
		logger:    logger,
	}
}

func (m *postgresManager) logf(format string, args ...any) {
	if m.logger != nil {
		m.logger.Printf(format, args...)
	}
}

func (m *postgresManager) binary(name string) string {
	// PostgreSQL 工具按 ANSI 代码页解析自身路径，Windows 下统一通过短路径启动。
	return shortPathArg(filepath.Join(m.binDir, name+exeSuffix()))
}

// env 构造 PostgreSQL 工具的运行环境。
func (m *postgresManager) env() []string {
	env := make([]string, 0, 4)
	pathValue := shortPathArg(m.binDir)
	if current := os.Getenv("PATH"); current != "" {
		pathValue += string(os.PathListSeparator) + current
	}
	env = append(env, "PATH="+pathValue)

	libDir := filepath.Join(m.rootDir, "lib")
	if runtime.GOOS == "darwin" {
		// 打包后的 dylib 位于 postgres/lib，显式加入加载路径，避免依赖安装位置。
		value := libDir
		if current := os.Getenv("DYLD_LIBRARY_PATH"); current != "" {
			value += ":" + current
		}
		env = append(env, "DYLD_LIBRARY_PATH="+value)
	} else if runtime.GOOS != "windows" {
		value := libDir
		if current := os.Getenv("LD_LIBRARY_PATH"); current != "" {
			value += ":" + current
		}
		env = append(env, "LD_LIBRARY_PATH="+value)
	}
	return env
}

// initialize 加载密码并初始化或校验数据目录版本。
func (m *postgresManager) initialize(ctx context.Context) error {
	password, err := ensurePostgresPassword(m.dataDir)
	if err != nil {
		return err
	}
	m.password = password

	versionPath := filepath.Join(m.pgDataDir, "PG_VERSION")
	existingVersion, err := os.ReadFile(versionPath)
	if err == nil {
		return m.checkExistingVersion(ctx, strings.TrimSpace(string(existingVersion)))
	}
	if !errors.Is(err, os.ErrNotExist) {
		return fmt.Errorf("检查 PostgreSQL 数据目录失败: %w", err)
	}
	if err := os.MkdirAll(filepath.Dir(m.pgDataDir), 0o755); err != nil {
		return fmt.Errorf("创建 PostgreSQL 数据父目录失败: %w", err)
	}

	passwordFile, err := os.CreateTemp(m.dataDir, "pg-pass-*")
	if err != nil {
		return fmt.Errorf("创建临时密码文件失败: %w", err)
	}
	passwordPath := passwordFile.Name()
	defer os.Remove(passwordPath)
	_ = passwordFile.Chmod(0o600)
	if _, err := passwordFile.WriteString(m.password); err != nil {
		_ = passwordFile.Close()
		return fmt.Errorf("写入临时密码文件失败: %w", err)
	}
	if err := passwordFile.Close(); err != nil {
		return fmt.Errorf("关闭临时密码文件失败: %w", err)
	}

	stagingDir, err := os.MkdirTemp(m.dataDir, "pgdata-init-")
	if err != nil {
		return err
	}
	defer os.RemoveAll(stagingDir)
	stagingData := filepath.Join(stagingDir, "data")
	m.logf("首次运行：初始化 PostgreSQL 数据目录 %s", m.pgDataDir)
	output, err := runCommand(ctx, m.binary("initdb"), []string{
		"-D", shortPathArg(stagingData),
		"-U", "aquest",
		"--pwfile", shortPathArg(passwordPath),
		"--auth-host=scram-sha-256",
		"--auth-local=trust",
		"--encoding=UTF8",
		"--no-locale",
	}, m.env(), 2*time.Minute)
	if err != nil {
		return fmt.Errorf("初始化 PostgreSQL 失败: %w%s", err, outputSuffix(output))
	}

	return os.Rename(stagingData, m.pgDataDir)
}

// checkExistingVersion 确保已有数据目录与当前内置 PostgreSQL 大版本一致。
//
// 同大版本可以复用原数据目录；跨大版本需要 pg_upgrade，桌面端不自动执行，
// 直接拒绝启动并提示用户备份迁移，避免把数据目录写坏。
func (m *postgresManager) checkExistingVersion(ctx context.Context, existing string) error {
	output, err := runCommand(
		ctx,
		m.binary("postgres"),
		[]string{"--version"},
		m.env(),
		10*time.Second,
	)
	if err != nil {
		return fmt.Errorf("读取内置 PostgreSQL 版本失败: %w", err)
	}
	expected, err := parsePostgresMajor(output)
	if err != nil {
		return err
	}
	actual := strings.Split(strings.TrimSpace(existing), ".")[0]
	if actual != expected {
		return fmt.Errorf(
			"PostgreSQL 数据目录版本为 %s，当前内置版本为 %s；跨大版本升级需要先备份并迁移数据",
			actual,
			expected,
		)
	}
	return nil
}

// parsePostgresMajor 从 “postgres --version“ 输出中提取大版本号。
func parsePostgresMajor(output string) (string, error) {
	for _, field := range strings.Fields(output) {
		if field == "" || field[0] < '0' || field[0] > '9' {
			continue
		}
		parts := strings.Split(field, ".")
		if len(parts) >= 2 {
			return parts[0], nil
		}
	}
	return "", fmt.Errorf("无法解析 PostgreSQL 版本: %s", strings.TrimSpace(output))
}

// start 启动 PostgreSQL；如果上次异常退出留下同数据目录的实例则直接复用。
func (m *postgresManager) start(ctx context.Context) error {
	logPath := filepath.Join(m.dataDir, "logs", "postgres.log")
	if m.proc != nil && !m.proc.hasExited() {
		return m.waitReady(ctx, logPath)
	}
	if err := m.initialize(ctx); err != nil {
		return err
	}
	if m.reuseExisting(ctx) {
		m.logf("检测到上次未退出的 PostgreSQL 实例，等待数据库就绪后复用")
		return m.waitReady(ctx, logPath)
	}

	m.logf("启动 PostgreSQL（127.0.0.1:%d）", m.port)
	if handled, err := m.startElevatedPostgres(ctx, logPath); handled {
		if err != nil {
			return err
		}
		if err := m.waitReady(ctx, logPath); err != nil {
			_ = m.stop()
			return err
		}
		return nil
	}
	proc, err := startChild(childOptions{
		name:       "postgres",
		executable: m.binary("postgres"),
		args: []string{
			"-D", shortPathArg(m.pgDataDir),
			"-p", strconv.Itoa(m.port),
			"-h", "127.0.0.1",
		},
		env:     m.env(),
		logPath: logPath,
	})
	if err != nil {
		return err
	}
	m.proc = proc
	if err := m.waitReady(ctx, logPath); err != nil {
		_ = m.stop()
		return err
	}
	return nil
}

func (m *postgresManager) waitReady(ctx context.Context, logPath string) error {
	deadline := time.Now().Add(30 * time.Second)
	for time.Now().Before(deadline) {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		if m.proc != nil && m.proc.hasExited() {
			return fmt.Errorf("PostgreSQL 启动后立即退出，详见 %s", logPath)
		}
		if m.isReady(ctx) {
			return nil
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(250 * time.Millisecond):
		}
	}
	return fmt.Errorf("等待 PostgreSQL 就绪超时，详见 %s", logPath)
}

// reuseExisting 判断当前端口是否属于同一数据目录的存活实例，恢复中的实例也可以复用。
func (m *postgresManager) reuseExisting(ctx context.Context) bool {
	pidPath := filepath.Join(m.pgDataDir, "postmaster.pid")
	payload, err := os.ReadFile(pidPath)
	if err != nil {
		return false
	}
	lines := strings.Split(string(payload), "\n")
	if len(lines) < 4 || strings.TrimSpace(lines[3]) != strconv.Itoa(m.port) {
		return false
	}
	runningDir := strings.TrimSpace(lines[1])
	if runningDir == "" {
		return false
	}
	if runtime.GOOS == "windows" {
		// postmaster.pid 记录的是启动时传入的 8.3 短路径，需要与原始路径和转换后的路径都做比较。
		cleaned := filepath.Clean(runningDir)
		if !strings.EqualFold(cleaned, filepath.Clean(m.pgDataDir)) &&
			!strings.EqualFold(cleaned, filepath.Clean(shortPathArg(m.pgDataDir))) {
			return false
		}
	} else if filepath.Clean(runningDir) != filepath.Clean(m.pgDataDir) {
		return false
	}
	return m.isListening(ctx)
}

// PostgreSQL 在恢复期间也会监听端口。只有 postmaster.pid 的状态为 ready，
// 才能继续执行需要写入的数据库初始化。
func (m *postgresManager) isReady(ctx context.Context) bool {
	payload, err := os.ReadFile(filepath.Join(m.pgDataDir, "postmaster.pid"))
	if err != nil {
		return false
	}
	lines := strings.Split(string(payload), "\n")
	return len(lines) >= 8 && strings.TrimSpace(lines[7]) == "ready" && m.isListening(ctx)
}

func (m *postgresManager) isListening(ctx context.Context) bool {
	connection, err := net.DialTimeout(
		"tcp",
		net.JoinHostPort("127.0.0.1", strconv.Itoa(m.port)),
		500*time.Millisecond,
	)
	if err != nil {
		return false
	}
	_ = connection.Close()
	_, err = runCommand(
		ctx,
		m.binary("pg_ctl"),
		[]string{"status", "-D", shortPathArg(m.pgDataDir)},
		m.env(),
		5*time.Second,
	)
	return err == nil
}

// dsn 返回后端与 worker 使用的本地 PostgreSQL 连接串。
func (m *postgresManager) dsn() string {
	u := &url.URL{
		Scheme: "postgresql",
		User:   url.UserPassword("aquest", m.password),
		Host:   net.JoinHostPort("127.0.0.1", strconv.Itoa(m.port)),
		Path:   "/aquest",
	}
	return u.String()
}

// stop 优先通过 pg_ctl 优雅停止 PostgreSQL，超时或失败时再强制结束进程。
func (m *postgresManager) stop() error {
	if m == nil {
		return nil
	}
	if m.restrictedJob != nil {
		defer m.restrictedJob.close()
		m.restrictedJob = nil
	}
	if m.proc != nil && m.proc.hasExited() {
		m.proc = nil
		return nil
	}
	if m.proc == nil {
		if _, err := os.Stat(filepath.Join(m.pgDataDir, "postmaster.pid")); err != nil {
			return nil
		}
	}
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	output, err := runCommand(
		ctx,
		m.binary("pg_ctl"),
		[]string{"-D", shortPathArg(m.pgDataDir), "stop", "-m", "fast"},
		m.env(),
		30*time.Second,
	)
	if err != nil {
		m.logf("pg_ctl 停止失败: %v%s", err, outputSuffix(output))
		if m.proc != nil {
			_ = m.proc.terminate(5 * time.Second)
		}
		m.proc = nil
		return nil
	}
	if m.proc != nil && !m.proc.waitExited(10*time.Second) {
		_ = m.proc.terminate(5 * time.Second)
	}
	m.proc = nil
	return nil
}
