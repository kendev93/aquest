package main

import (
	"net"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestDefaultResourceRootRecognizesMacBundle(t *testing.T) {
	root := t.TempDir()
	resources := filepath.Join(root, "Contents", "Resources")
	if err := os.MkdirAll(filepath.Join(resources, "runtime"), 0o755); err != nil {
		t.Fatal(err)
	}
	macosDir := filepath.Join(root, "Contents", "MacOS")
	if err := os.MkdirAll(macosDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if got := defaultResourceRoot(macosDir); got != resources {
		t.Fatalf("macOS app 资源目录识别错误: %s", got)
	}
}

func TestDefaultResourceRootRecognizesPortableFolder(t *testing.T) {
	root := t.TempDir()
	if err := os.MkdirAll(filepath.Join(root, "runtime"), 0o755); err != nil {
		t.Fatal(err)
	}
	if got := defaultResourceRoot(root); got != root {
		t.Fatalf("Windows 解压目录资源根应指向 exe 所在目录: %s", got)
	}
}

func TestResolvePathsUsesResourceLayout(t *testing.T) {
	root := t.TempDir()
	dataDir := filepath.Join(root, "data")
	resourceDir := filepath.Join(root, "resources")
	paths, err := resolvePaths(launcherOptions{resourceDir: resourceDir}, dataDir)
	if err != nil {
		t.Fatalf("解析路径失败: %v", err)
	}
	wantBackend := filepath.Join(resourceDir, "runtime", "aquest-backend"+exeSuffix())
	if paths.runtimeExe != wantBackend {
		t.Fatalf("后端路径不正确: %s != %s", paths.runtimeExe, wantBackend)
	}
	if paths.postgresDir != filepath.Join(resourceDir, "postgres") {
		t.Fatalf("PostgreSQL 路径不正确: %s", paths.postgresDir)
	}
	if _, err := os.Stat(paths.logsDir); err != nil {
		t.Fatalf("日志目录应已创建: %v", err)
	}
}

func TestLauncherCheckPortsRejectsOccupiedPort(t *testing.T) {
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	occupied := listener.Addr().(*net.TCPAddr).Port

	cfg := defaultConfig()
	cfg.WebPort = occupied
	dataDir := t.TempDir()
	paths, err := resolvePaths(launcherOptions{resourceDir: dataDir}, dataDir)
	if err != nil {
		t.Fatal(err)
	}
	instance := newLauncher(launcherOptions{}, cfg, paths, nil)
	err = instance.checkPorts()
	if err == nil {
		t.Fatal("端口被占用时应当报错")
	}
	if !strings.Contains(err.Error(), "已被占用") {
		t.Fatalf("错误信息不明确: %v", err)
	}
}

func TestBackendEnvContainsRuntimeSettings(t *testing.T) {
	dataDir := t.TempDir()
	paths, err := resolvePaths(launcherOptions{resourceDir: t.TempDir()}, dataDir)
	if err != nil {
		t.Fatal(err)
	}
	instance := newLauncher(launcherOptions{}, defaultConfig(), paths, nil)
	instance.pg = newPostgresManager(t.TempDir(), dataDir, 55432, nil)
	instance.pg.password = "secret"

	env := strings.Join(instance.backendEnv(), "\n")
	expectations := []string{
		"AQUEST_DATA_DIR=" + dataDir,
		"AQUEST_POSTGRES_STATE_DSN=postgresql://aquest:secret@127.0.0.1:55432/aquest",
		"AQUEST_POSTGRES_HISTORY_ENABLED=1",
		"AQUEST_POSTGRES_MARKET_ENABLED=1",
		"AQUEST_STRATEGY_WORKER_TOKEN_FILE=" + filepath.Join(dataDir, tokenFileName),
		"AQUEST_STRATEGY_WORKER_TOKEN_AUTOGENERATE=1",
		"AQUEST_STRATEGY_WORKER_API_URL=" + instance.apiURL(),
		"AQEST_CONTROL_STDIN=1",
	}
	for _, want := range expectations {
		if !strings.Contains(env, want) {
			t.Fatalf("后端环境缺少 %q", want)
		}
	}
	workerEnv := strings.Join(instance.workerEnv(), "\n")
	if !strings.Contains(workerEnv, "AQUEST_STRATEGY_POOL_MAX_WORKERS=1") {
		t.Fatal("worker 环境缺少并发限制")
	}
}
