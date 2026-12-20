package main

import (
	"net"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

func TestDefaultConfig(t *testing.T) {
	cfg := defaultConfig()
	if cfg.WebPort != defaultWebPort || cfg.APIPort != defaultAPIPort ||
		cfg.PostgresPort != defaultPostgresPort {
		t.Fatalf("默认端口不符合预期: %+v", cfg)
	}
	if !cfg.OpenBrowser || !cfg.StartWorker {
		t.Fatalf("默认开关应为开启: %+v", cfg)
	}
	if err := cfg.validate(); err != nil {
		t.Fatalf("默认配置应当合法: %v", err)
	}
}

func TestConfigValidateRejectsBadPorts(t *testing.T) {
	cases := []Config{
		{WebPort: 0, APIPort: 8123, PostgresPort: 55432},
		{WebPort: 5173, APIPort: 70000, PostgresPort: 55432},
		{WebPort: 5173, APIPort: 5173, PostgresPort: 55432},
		{WebPort: 5173, APIPort: 8123, PostgresPort: 8123},
	}
	for _, cfg := range cases {
		if err := cfg.validate(); err == nil {
			t.Fatalf("非法配置应当报错: %+v", cfg)
		}
	}
}

func TestLoadConfigCreatesConfigWithAvailablePorts(t *testing.T) {
	dataDir := t.TempDir()
	cfg, err := loadConfig(dataDir)
	if err != nil {
		t.Fatalf("首次加载配置失败: %v", err)
	}
	if err := cfg.validate(); err != nil {
		t.Fatalf("生成的配置不合法: %v", err)
	}
	for name, port := range map[string]int{
		"web": cfg.WebPort, "api": cfg.APIPort, "postgres": cfg.PostgresPort,
	} {
		if !portAvailable("127.0.0.1", port) {
			t.Fatalf("%s 端口 %d 在首次生成后应当可用", name, port)
		}
	}
	if _, err := os.Stat(filepath.Join(dataDir, configFileName)); err != nil {
		t.Fatalf("首次运行应写入配置文件: %v", err)
	}

	// 再次加载必须复用已保存的配置，不能每次重启都换端口。
	again, err := loadConfig(dataDir)
	if err != nil {
		t.Fatalf("再次加载配置失败: %v", err)
	}
	if again != cfg {
		t.Fatalf("重启后配置发生变化: %+v != %+v", again, cfg)
	}
}

func TestLoadConfigReadsExistingFile(t *testing.T) {
	dataDir := t.TempDir()
	want := Config{
		WebPort:      6173,
		APIPort:      9123,
		PostgresPort: 56432,
		OpenBrowser:  false,
		StartWorker:  false,
	}
	if err := saveConfig(dataDir, want); err != nil {
		t.Fatalf("写入配置失败: %v", err)
	}
	got, err := loadConfig(dataDir)
	if err != nil {
		t.Fatalf("读取配置失败: %v", err)
	}
	if got != want {
		t.Fatalf("读取配置不一致: %+v != %+v", got, want)
	}
}

func TestLoadConfigRejectsInvalidJSON(t *testing.T) {
	dataDir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dataDir, configFileName), []byte("{bad"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := loadConfig(dataDir); err == nil {
		t.Fatal("损坏的配置文件应当报错")
	}
}

func TestNextAvailablePortSkipsOccupiedAndUsed(t *testing.T) {
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	occupied := listener.Addr().(*net.TCPAddr).Port

	used := map[int]bool{occupied + 1: true}
	port := nextAvailablePort(occupied, used)
	if port <= occupied+1 {
		t.Fatalf("应跳过已占用和已配置端口，得到 %d", port)
	}
	if !portAvailable("127.0.0.1", port) {
		t.Fatalf("返回端口 %d 不可用", port)
	}
}

func TestEnsurePostgresPasswordIsStable(t *testing.T) {
	dataDir := t.TempDir()
	first, err := ensurePostgresPassword(dataDir)
	if err != nil {
		t.Fatalf("生成密码失败: %v", err)
	}
	if len(first) != 64 {
		t.Fatalf("期望 64 位十六进制密码，得到长度 %d", len(first))
	}
	second, err := ensurePostgresPassword(dataDir)
	if err != nil {
		t.Fatalf("再次读取密码失败: %v", err)
	}
	if first != second {
		t.Fatal("重启后密码必须保持一致")
	}
	// Windows 上 os.WriteFile 的权限位不生效（Stat 固定返回 0666），
	// 文件访问控制由数据目录继承的用户 ACL 保证，因此只在类 Unix 平台断言权限位。
	if runtime.GOOS != "windows" {
		info, err := os.Stat(filepath.Join(dataDir, passwordFileName))
		if err != nil {
			t.Fatal(err)
		}
		if info.Mode().Perm()&0o077 != 0 {
			t.Fatalf("密码文件权限应只允许当前用户访问，实际 %o", info.Mode().Perm())
		}
	}
}

func TestResolveDataDirPrefersExplicitThenEnv(t *testing.T) {
	explicit := filepath.Join(t.TempDir(), "explicit")
	got, err := resolveDataDir(explicit)
	if err != nil {
		t.Fatalf("解析显式数据目录失败: %v", err)
	}
	if got != explicit {
		t.Fatalf("应优先使用显式参数，得到 %s", got)
	}

	envDir := filepath.Join(t.TempDir(), "from-env")
	t.Setenv("AQEST_DATA_DIR", envDir)
	got, err = resolveDataDir("")
	if err != nil {
		t.Fatalf("解析环境变量数据目录失败: %v", err)
	}
	if got != envDir {
		t.Fatalf("应使用 AQEST_DATA_DIR，得到 %s", got)
	}
}

func TestParsePostgresMajor(t *testing.T) {
	cases := map[string]string{
		"postgres (PostgreSQL) 19.0":               "19",
		"postgres (PostgreSQL) 19.2 (Debian 19.2)": "19",
		"postgres (PostgreSQL) 19.0 on x86_64":     "19",
	}
	for input, want := range cases {
		got, err := parsePostgresMajor(input)
		if err != nil {
			t.Fatalf("解析 %q 失败: %v", input, err)
		}
		if got != want {
			t.Fatalf("解析 %q 得到 %q，期望 %q", input, got, want)
		}
	}
	if _, err := parsePostgresMajor("postgres unknown"); err == nil {
		t.Fatal("无法解析的版本输出应当报错")
	}
}

func TestPostgresDSNEscapesPassword(t *testing.T) {
	manager := newPostgresManager(t.TempDir(), t.TempDir(), 55433, nil)
	manager.password = "p@ss word/?#"
	dsn := manager.dsn()
	if !strings.Contains(dsn, "127.0.0.1:55433/aquest") {
		t.Fatalf("DSN 地址不正确: %s", dsn)
	}
	if strings.Contains(dsn, "p@ss word") {
		t.Fatalf("DSN 中的密码应当经过转义: %s", dsn)
	}
	if !strings.Contains(dsn, "postgresql://aquest:") {
		t.Fatalf("DSN 用户不正确: %s", dsn)
	}
}

func TestShortPathArgResolvesNonASCIIPaths(t *testing.T) {
	base := filepath.Join(t.TempDir(), "测试 data")
	if err := os.MkdirAll(base, 0o755); err != nil {
		t.Fatal(err)
	}
	passwordPath := filepath.Join(base, "pg-pass-1")
	if err := os.WriteFile(passwordPath, []byte("secret"), 0o600); err != nil {
		t.Fatal(err)
	}

	got := shortPathArg(passwordPath)
	if payload, err := os.ReadFile(got); err != nil || string(payload) != "secret" {
		t.Fatalf("短路径应能读取原文件: %q %v", got, err)
	}

	// initdb 要创建的多级目录尚不存在，短路径应转换已存在的祖先并保留剩余片段。
	staging := filepath.Join(base, "pgdata-init", "data")
	converted := shortPathArg(staging)
	if !strings.HasSuffix(converted, filepath.Join("pgdata-init", "data")) {
		t.Fatalf("未创建目录的短路径后缀不正确: %q", converted)
	}
	if runtime.GOOS == "windows" {
		for _, r := range converted {
			if r > 127 {
				t.Fatalf("Windows 短路径应只包含 ASCII 字符: %q", converted)
			}
		}
	}
}

func TestResolveDataDirWindowsUsesProgramData(t *testing.T) {
	if runtime.GOOS != "windows" {
		t.Skip("仅 Windows 使用 ProgramData 默认目录")
	}
	programData := t.TempDir()
	t.Setenv("AQEST_DATA_DIR", "")
	t.Setenv("ProgramData", programData)
	t.Setenv("LOCALAPPDATA", t.TempDir())
	got, err := resolveDataDir("")
	if err != nil {
		t.Fatalf("解析默认数据目录失败: %v", err)
	}
	if want := filepath.Join(programData, "AQuest"); got != want {
		t.Fatalf("默认数据目录应为 %s，得到 %s", want, got)
	}
}

func TestResolveDataDirWindowsMigratesLegacyDirectory(t *testing.T) {
	if runtime.GOOS != "windows" {
		t.Skip("仅 Windows 存在旧版数据目录迁移")
	}
	programData := t.TempDir()
	localAppData := t.TempDir()
	legacy := filepath.Join(localAppData, "Aquest")
	if err := os.MkdirAll(legacy, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(legacy, configFileName), []byte("{}"), 0o600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("AQEST_DATA_DIR", "")
	t.Setenv("ProgramData", programData)
	t.Setenv("LOCALAPPDATA", localAppData)
	got, err := resolveDataDir("")
	if err != nil {
		t.Fatalf("解析默认数据目录失败: %v", err)
	}
	want := filepath.Join(programData, "AQuest")
	if got != want {
		t.Fatalf("旧数据目录应迁移到 %s，得到 %s", want, got)
	}
	if _, err := os.Stat(filepath.Join(want, configFileName)); err != nil {
		t.Fatalf("迁移后配置文件应存在: %v", err)
	}
}

func TestValidateNativePathsAcceptsChineseInstallPath(t *testing.T) {
	root := filepath.Join(t.TempDir(), "测试 安装")
	if err := os.MkdirAll(root, 0o755); err != nil {
		t.Fatal(err)
	}
	runtimeExe := filepath.Join(root, "aquest-backend.exe")
	if err := os.WriteFile(runtimeExe, []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}
	postgresDir := filepath.Join(root, "postgres")
	binDir := filepath.Join(postgresDir, "bin")
	if err := os.MkdirAll(binDir, 0o755); err != nil {
		t.Fatal(err)
	}
	initdbPath := filepath.Join(binDir, "initdb.exe")
	if err := os.WriteFile(initdbPath, []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := validateNativePaths(root, runtimeExe, postgresDir); err != nil {
		t.Fatalf("中文安装目录应能通过短路径启动: %v", err)
	}
}

func TestExeSuffix(t *testing.T) {
	suffix := exeSuffix()
	if suffix != "" && suffix != ".exe" {
		t.Fatalf("非法的可执行文件后缀: %q", suffix)
	}
}
