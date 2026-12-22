package main

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

// errLauncherStopped 表示启动流程被用户退出或系统信号中断。
var errLauncherStopped = errors.New("启动器正在退出")

// launcherOptions 命令行与测试注入的运行参数。
type launcherOptions struct {
	dataDir     string
	webDir      string
	runtimeExe  string
	postgresDir string
	resourceDir string
	noBrowser   bool
}

// launcherPaths 是解析完成后的运行时路径集合。
type launcherPaths struct {
	dataDir     string
	logsDir     string
	configPath  string
	runtimeExe  string
	postgresDir string
	webDir      string
}

// launcher 编排 PostgreSQL、后端、worker 和本地 Web 服务。
type launcher struct {
	opts   launcherOptions
	cfg    Config
	paths  launcherPaths
	logger *log.Logger

	pg      *postgresManager
	backend *childProcess
	worker  *childProcess
	web     *webServer

	ctx          context.Context
	cancel       context.CancelFunc
	stopOnce     sync.Once
	stopping     atomic.Bool
	startStarted atomic.Bool
	startDone    chan struct{}
	mu           sync.Mutex
}

// resolvePaths 解析数据目录、后端可执行文件与 PostgreSQL 资源路径。
func resolvePaths(opts launcherOptions, dataDir string) (launcherPaths, error) {
	logsDir := filepath.Join(dataDir, "logs")
	if err := os.MkdirAll(logsDir, 0o755); err != nil {
		return launcherPaths{}, fmt.Errorf("创建日志目录失败: %w", err)
	}

	resourceRoot := strings.TrimSpace(opts.resourceDir)
	if resourceRoot == "" {
		resourceRoot = strings.TrimSpace(os.Getenv("AQEST_RESOURCE_DIR"))
	}
	if resourceRoot == "" {
		exePath, err := os.Executable()
		if err != nil {
			return launcherPaths{}, fmt.Errorf("无法确定可执行文件路径: %w", err)
		}
		resourceRoot = defaultResourceRoot(filepath.Dir(exePath))
	}

	runtimeExe := strings.TrimSpace(opts.runtimeExe)
	if runtimeExe == "" {
		runtimeExe = strings.TrimSpace(os.Getenv("AQEST_RUNTIME_EXE"))
	}
	if runtimeExe == "" {
		runtimeExe = filepath.Join(resourceRoot, "runtime", "aquest-backend"+exeSuffix())
	}

	postgresRoot := strings.TrimSpace(opts.postgresDir)
	if postgresRoot == "" {
		postgresRoot = strings.TrimSpace(os.Getenv("AQEST_POSTGRES_DIR"))
	}
	if postgresRoot == "" {
		postgresRoot = filepath.Join(resourceRoot, "postgres")
	}

	webDir := strings.TrimSpace(opts.webDir)
	if webDir == "" {
		webDir = strings.TrimSpace(os.Getenv("AQEST_WEB_DIR"))
	}

	return launcherPaths{
		dataDir:     dataDir,
		logsDir:     logsDir,
		configPath:  filepath.Join(dataDir, configFileName),
		runtimeExe:  runtimeExe,
		postgresDir: postgresRoot,
		webDir:      webDir,
	}, nil
}

// defaultResourceRoot 识别打包后的资源根目录。
//
// macOS .app 的结构是 Contents/MacOS/AQuest 与 Contents/Resources；
// Windows zip 解压后则是 AQuest.exe 与同级的 runtime/、postgres/。
func defaultResourceRoot(exeDir string) string {
	candidates := []string{
		exeDir,
		filepath.Join(exeDir, "..", "Resources"),
	}
	for _, candidate := range candidates {
		info, err := os.Stat(filepath.Join(candidate, "runtime"))
		if err == nil && info.IsDir() {
			return candidate
		}
	}
	return exeDir
}

// newLauncher 创建启动器实例。
func newLauncher(opts launcherOptions, cfg Config, paths launcherPaths, logger *log.Logger) *launcher {
	ctx, cancel := context.WithCancel(context.Background())
	return &launcher{
		opts:      opts,
		cfg:       cfg,
		paths:     paths,
		logger:    logger,
		ctx:       ctx,
		cancel:    cancel,
		startDone: make(chan struct{}),
	}
}

func (l *launcher) appURL() string {
	return fmt.Sprintf("http://127.0.0.1:%d/market-data", l.cfg.WebPort)
}

func (l *launcher) apiURL() string {
	return fmt.Sprintf("http://127.0.0.1:%d", l.cfg.APIPort)
}

// validatePaths 在启动前确认打包资源齐全，给出明确缺失路径。
func (l *launcher) validatePaths() error {
	info, err := os.Stat(l.paths.runtimeExe)
	if err != nil || info.IsDir() {
		return fmt.Errorf("找不到后端可执行文件: %s", l.paths.runtimeExe)
	}
	postgresBinary := filepath.Join(l.paths.postgresDir, "bin", "postgres"+exeSuffix())
	info, err = os.Stat(postgresBinary)
	if err != nil || info.IsDir() {
		return fmt.Errorf("找不到内嵌 PostgreSQL 可执行文件: %s", postgresBinary)
	}
	return validateNativePaths(l.paths.dataDir, l.paths.runtimeExe, l.paths.postgresDir)
}

// checkPorts 检查前端与后端端口是否空闲；PostgreSQL 端口由管理器在启动时处理复用。
func (l *launcher) selectPorts() error {
	cfg := l.cfg
	used := make(map[int]bool)
	pg := newPostgresManager(l.paths.postgresDir, l.paths.dataDir, cfg.PostgresPort, l.logger)
	reusingPostgres := pg.reuseExisting(l.ctx)
	if reusingPostgres {
		used[cfg.PostgresPort] = true
	}
	for _, port := range []*int{&cfg.WebPort, &cfg.APIPort, &cfg.PostgresPort} {
		if port == &cfg.PostgresPort && reusingPostgres {
			continue
		}
		selected := nextAvailablePort(*port, used)
		if selected == 0 {
			return fmt.Errorf("找不到可用端口（默认 %d）", *port)
		}
		*port = selected
		used[selected] = true
	}
	if cfg != l.cfg {
		if err := saveConfig(l.paths.dataDir, cfg); err != nil {
			return err
		}
		l.cfg = cfg
	}
	return nil
}

// backendEnv 构造后端与 worker 共用的环境变量。
func (l *launcher) backendEnv() []string {
	cacheDir := filepath.Join(l.paths.dataDir, "cache", "numba")
	_ = os.MkdirAll(cacheDir, 0o755)
	env := []string{
		"AQUEST_DATA_DIR=" + l.paths.dataDir,
		"AQUEST_POSTGRES_STATE_DSN=" + l.pg.dsn(),
		"AQUEST_STRATEGY_WORKER_TOKEN_FILE=" + filepath.Join(l.paths.dataDir, tokenFileName),
		"AQUEST_STRATEGY_WORKER_TOKEN_AUTOGENERATE=1",
		"AQUEST_STRATEGY_WORKER_API_URL=" + l.apiURL(),
		"AQUEST_AUTO_SYNC_ENABLED=1",
		"AQUEST_DISCOVERY_WORKERS=auto",
		"AQUEST_DISCOVERY_MEMORY_BUDGET_MB=auto",
		"AQUEST_POOL_RESEARCH_ENABLED=0",
		"PYTHONDONTWRITEBYTECODE=1",
		"PYTHONIOENCODING=utf-8",
		"NUMBA_CACHE_DIR=" + cacheDir,
		"AQEST_CONTROL_STDIN=1",
	}
	// macOS 上 PyInstaller 冻结后的 OpenSSL 找不到系统 CA 证书，显式指定系统证书包，
	// 避免在线行情等 HTTPS 请求全部报 CERTIFICATE_VERIFY_FAILED。
	if runtime.GOOS == "darwin" && os.Getenv("SSL_CERT_FILE") == "" {
		if _, err := os.Stat("/etc/ssl/cert.pem"); err == nil {
			env = append(env, "SSL_CERT_FILE=/etc/ssl/cert.pem")
		}
	}
	return env
}

// workerEnv 在公共环境之上补充 worker 的并发与线程限制，和 Compose 默认值保持一致。
func (l *launcher) workerEnv() []string {
	env := l.backendEnv()
	return append(env,
		"AQUEST_STRATEGY_POOL_MAX_WORKERS=auto",
		"AQUEST_POOL_NO_STRATEGY_RECHECK_DAYS=7",
		"AQUEST_POOL_WEAK_RECHECK_DAYS=7",
		"AQUEST_POOL_BOTTOM_RECHECK_PERCENT=10",
		"AQUEST_POOL_BOTTOM_RECHECK_DAYS=7",
		"OPENBLAS_NUM_THREADS=1",
		"OMP_NUM_THREADS=1",
		"MKL_NUM_THREADS=1",
		"NUMEXPR_MAX_THREADS=1",
	)
}

// start 按顺序拉起 PostgreSQL、初始化数据库、后端、worker 与本地 Web 服务。
func (l *launcher) start() error {
	l.startStarted.Store(true)
	defer close(l.startDone)
	if l.stopping.Load() {
		return errLauncherStopped
	}
	if err := l.validatePaths(); err != nil {
		return err
	}

	l.pg = newPostgresManager(l.paths.postgresDir, l.paths.dataDir, l.cfg.PostgresPort, l.logger)
	if err := l.pg.start(l.ctx); err != nil {
		return err
	}
	if l.stopping.Load() {
		return errLauncherStopped
	}

	if err := l.initializeDatabase(); err != nil {
		return err
	}
	if l.stopping.Load() {
		return errLauncherStopped
	}

	backend, err := startChild(childOptions{
		name:       "backend",
		executable: shortPathArg(l.paths.runtimeExe),
		args: []string{
			"serve",
			"--host", "127.0.0.1",
			"--port", strconv.Itoa(l.cfg.APIPort),
		},
		env:     l.backendEnv(),
		logPath: filepath.Join(l.paths.logsDir, "backend.log"),
	})
	if err != nil {
		return err
	}
	l.mu.Lock()
	l.backend = backend
	l.mu.Unlock()

	l.logger.Printf("等待后端就绪…")
	if err := l.waitBackendReady(); err != nil {
		return err
	}
	if l.stopping.Load() {
		return errLauncherStopped
	}

	if l.cfg.StartWorker {
		worker, err := startChild(childOptions{
			name:       "worker",
			executable: shortPathArg(l.paths.runtimeExe),
			args:       []string{"worker"},
			env:        l.workerEnv(),
			logPath:    filepath.Join(l.paths.logsDir, "worker.log"),
		})
		if err != nil {
			return err
		}
		l.mu.Lock()
		l.worker = worker
		l.mu.Unlock()
		l.logger.Printf("策略 worker 已启动")
	}

	webFS, err := resolveWebFS(l.paths.webDir)
	if err != nil {
		return err
	}
	backendURL, err := url.Parse(l.apiURL())
	if err != nil {
		return fmt.Errorf("解析后端地址失败: %w", err)
	}
	handler := newWebHandler(webFS, backendURL, l.logger)
	web, err := startWebServer("127.0.0.1", l.cfg.WebPort, handler, l.logger)
	if err != nil {
		return err
	}
	l.mu.Lock()
	l.web = web
	l.mu.Unlock()

	l.logger.Printf("AQuest 已就绪：%s", l.appURL())
	if l.cfg.OpenBrowser && !l.opts.noBrowser {
		if err := openBrowser(l.appURL()); err != nil {
			l.logger.Printf("打开浏览器失败: %v", err)
		}
	}
	return nil
}

// initializeDatabase 调用打包后端的 init-db 子命令，幂等创建或校验表结构。
func (l *launcher) initializeDatabase() error {
	l.logger.Printf("校验数据库结构…")
	output, err := runCommand(
		l.ctx,
		shortPathArg(l.paths.runtimeExe),
		[]string{"init-db", "--create-database"},
		l.backendEnv(),
		2*time.Minute,
	)
	appendLog(filepath.Join(l.paths.logsDir, "init-db.log"), output)
	if err != nil {
		return fmt.Errorf("初始化数据库失败: %w%s", err, outputSuffix(output))
	}
	return nil
}

// waitBackendReady 轮询后端 /readyz，确认数据库、池表与缓存初始化完成。
func (l *launcher) waitBackendReady() error {
	client := &http.Client{Timeout: 2 * time.Second}
	deadline := time.Now().Add(5 * time.Minute)
	backendLog := filepath.Join(l.paths.logsDir, "backend.log")
	for {
		if l.stopping.Load() {
			return errLauncherStopped
		}
		if l.ctx.Err() != nil {
			return errLauncherStopped
		}
		l.mu.Lock()
		backend := l.backend
		l.mu.Unlock()
		if backend != nil && backend.hasExited() {
			return fmt.Errorf("后端进程提前退出，详见 %s", backendLog)
		}

		response, err := client.Get(l.apiURL() + "/readyz")
		if err == nil {
			_, _ = io.Copy(io.Discard, response.Body)
			_ = response.Body.Close()
			if response.StatusCode == http.StatusOK {
				return nil
			}
		}
		if time.Now().After(deadline) {
			return fmt.Errorf("等待后端就绪超时，详见 %s", backendLog)
		}
		select {
		case <-l.ctx.Done():
			return errLauncherStopped
		case <-time.After(300 * time.Millisecond):
		}
	}
}

// shutdown 按 worker → 后端 → PostgreSQL 的顺序停止服务，可重复调用。
func (l *launcher) shutdown() {
	l.stopOnce.Do(func() {
		l.stopping.Store(true)
		if l.cancel != nil {
			l.cancel()
		}
		if l.startStarted.Load() {
			select {
			case <-l.startDone:
			case <-time.After(10 * time.Second):
			}
		}
		l.logger.Printf("正在退出 AQuest…")

		l.mu.Lock()
		web := l.web
		worker := l.worker
		backend := l.backend
		l.web = nil
		l.worker = nil
		l.backend = nil
		l.mu.Unlock()

		if web != nil {
			web.shutdown()
		}
		if worker != nil {
			if err := worker.stopGracefully(10 * time.Second); err != nil {
				l.logger.Printf("停止 worker 出错: %v", err)
			}
		}
		if backend != nil {
			if err := backend.stopGracefully(15 * time.Second); err != nil {
				l.logger.Printf("停止后端出错: %v", err)
			}
		}
		if l.pg != nil {
			if err := l.pg.stop(); err != nil {
				l.logger.Printf("停止 PostgreSQL 出错: %v", err)
			}
		}
		l.logger.Printf("AQuest 已退出")
	})
}
