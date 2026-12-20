package main

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"net"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
)

const (
	// 默认端口与 Docker Compose 部署保持一致；PostgreSQL 使用专用端口避免与本机已有实例冲突。
	defaultWebPort      = 5173
	defaultAPIPort      = 8123
	defaultPostgresPort = 55432
	configFileName      = "config.json"
	passwordFileName    = "postgres-password"
	tokenFileName       = "strategy-worker-token"
)

// Config 是桌面端持久化在用户数据目录里的运行配置。
type Config struct {
	WebPort      int  `json:"web_port"`
	APIPort      int  `json:"api_port"`
	PostgresPort int  `json:"postgres_port"`
	OpenBrowser  bool `json:"open_browser"`
	StartWorker  bool `json:"start_worker"`
}

// defaultConfig 返回首次运行使用的默认配置。
func defaultConfig() Config {
	return Config{
		WebPort:      defaultWebPort,
		APIPort:      defaultAPIPort,
		PostgresPort: defaultPostgresPort,
		OpenBrowser:  true,
		StartWorker:  true,
	}
}

// exeSuffix 返回当前平台可执行文件扩展名。
func exeSuffix() string {
	if runtime.GOOS == "windows" {
		return ".exe"
	}
	return ""
}

// resolveDataDir 返回桌面端用户数据目录。
//
// 优先级：命令行参数 > 环境变量 AQEST_DATA_DIR > 平台标准用户目录。
// 数据不放在安装目录/解压目录，避免替换程序时丢数据，也避免只读安装目录写失败。
func resolveDataDir(override string) (string, error) {
	if override = strings.TrimSpace(override); override == "" {
		override = strings.TrimSpace(os.Getenv("AQEST_DATA_DIR"))
	}
	if override != "" {
		return filepath.Abs(override)
	}

	switch runtime.GOOS {
	case "darwin":
		home, err := os.UserHomeDir()
		if err != nil {
			return "", fmt.Errorf("无法确定用户主目录: %w", err)
		}
		return filepath.Join(home, "Library", "Application Support", "Aquest"), nil
	case "windows":
		return resolveWindowsDataDir(), nil
	default:
		home, err := os.UserHomeDir()
		if err != nil {
			return "", fmt.Errorf("无法确定用户主目录: %w", err)
		}
		return filepath.Join(home, ".aquest"), nil
	}
}

// resolveWindowsDataDir 返回 Windows 默认数据目录（纯英文、不含用户名）。
//
// 使用 %ProgramData%\AQuest 而不是 %LOCALAPPDATA%\Aquest，避免中文用户名导致路径
// 包含非 ASCII 字符；若新目录尚不存在而旧版目录存在，会尝试整体迁移，迁移失败时
// 继续使用旧目录，保证已有数据可用。
func resolveWindowsDataDir() string {
	programData := strings.TrimSpace(os.Getenv("ProgramData"))
	if programData == "" {
		programData = `C:\ProgramData`
	}
	target := filepath.Join(programData, "AQuest")
	legacy := legacyWindowsDataDir()
	if legacy == "" || legacy == target {
		return target
	}
	if _, err := os.Stat(target); err == nil {
		return target
	}
	if _, err := os.Stat(legacy); err != nil {
		return target
	}
	if err := moveDirectory(legacy, target); err != nil {
		// 迁移失败时继续使用旧目录，保证已有数据仍可访问。
		return legacy
	}
	return target
}

// moveDirectory 尝试整体移动目录；跨盘等原因重命名失败时退回复制并删除源目录。
func moveDirectory(source, target string) error {
	if err := os.Rename(source, target); err == nil {
		return nil
	}
	if err := copyDirectory(source, target); err != nil {
		_ = os.RemoveAll(target)
		return err
	}
	// 复制成功后旧目录删除失败不影响使用新目录，残留数据可稍后手动清理。
	_ = os.RemoveAll(source)
	return nil
}

// copyDirectory 递归复制目录并保留文件权限位。
func copyDirectory(source, target string) error {
	return filepath.WalkDir(source, func(path string, entry fs.DirEntry, walkErr error) error {
		if walkErr != nil {
			return walkErr
		}
		relative, err := filepath.Rel(source, path)
		if err != nil {
			return err
		}
		destination := filepath.Join(target, relative)
		if entry.IsDir() {
			return os.MkdirAll(destination, 0o755)
		}
		info, err := entry.Info()
		if err != nil {
			return err
		}
		return copyFile(path, destination, info.Mode().Perm())
	})
}

// copyFile 复制单个文件并应用权限位。
func copyFile(source, target string, mode fs.FileMode) error {
	input, err := os.Open(source)
	if err != nil {
		return err
	}
	defer input.Close()
	if err := os.MkdirAll(filepath.Dir(target), 0o755); err != nil {
		return err
	}
	output, err := os.OpenFile(target, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, mode)
	if err != nil {
		return err
	}
	if _, err := io.Copy(output, input); err != nil {
		_ = output.Close()
		return err
	}
	return output.Close()
}

// legacyWindowsDataDir 返回旧版 Windows 默认数据目录 %LOCALAPPDATA%\Aquest。
func legacyWindowsDataDir() string {
	local := strings.TrimSpace(os.Getenv("LOCALAPPDATA"))
	if local == "" {
		home, err := os.UserHomeDir()
		if err != nil {
			return ""
		}
		local = filepath.Join(home, "AppData", "Local")
	}
	return filepath.Join(local, "Aquest")
}

// loadConfig 读取用户配置；首次运行时自动选择可用端口并写入配置文件。
func loadConfig(dataDir string) (Config, error) {
	if err := os.MkdirAll(dataDir, 0o755); err != nil {
		return Config{}, fmt.Errorf("创建数据目录失败: %w", err)
	}
	configPath := filepath.Join(dataDir, configFileName)
	payload, err := os.ReadFile(configPath)
	if errors.Is(err, os.ErrNotExist) {
		cfg := defaultConfig()
		used := make(map[int]bool)
		cfg.WebPort = nextAvailablePort(cfg.WebPort, used)
		if cfg.WebPort == 0 {
			return Config{}, errors.New("找不到可用的前端端口")
		}
		used[cfg.WebPort] = true
		cfg.APIPort = nextAvailablePort(cfg.APIPort, used)
		if cfg.APIPort == 0 {
			return Config{}, errors.New("找不到可用的后端端口")
		}
		used[cfg.APIPort] = true
		cfg.PostgresPort = nextAvailablePort(cfg.PostgresPort, used)
		if cfg.PostgresPort == 0 {
			return Config{}, errors.New("找不到可用的 PostgreSQL 端口")
		}
		if err := saveConfig(dataDir, cfg); err != nil {
			return Config{}, err
		}
		return cfg, nil
	}
	if err != nil {
		return Config{}, fmt.Errorf("读取配置失败: %w", err)
	}

	cfg := defaultConfig()
	if err := json.Unmarshal(payload, &cfg); err != nil {
		return Config{}, fmt.Errorf("解析配置失败: %w", err)
	}
	if err := cfg.validate(); err != nil {
		return Config{}, err
	}
	return cfg, nil
}

// validate 检查端口范围以及三个端口是否互不冲突。
func (c Config) validate() error {
	ports := []struct {
		name string
		port int
	}{
		{"前端", c.WebPort},
		{"后端", c.APIPort},
		{"PostgreSQL", c.PostgresPort},
	}
	seen := make(map[int]string, len(ports))
	for _, item := range ports {
		if item.port < 1 || item.port > 65535 {
			return fmt.Errorf("%s端口无效: %d", item.name, item.port)
		}
		if other, exists := seen[item.port]; exists {
			return fmt.Errorf("%s端口与%s端口不能相同: %d", item.name, other, item.port)
		}
		seen[item.port] = item.name
	}
	return nil
}

// saveConfig 原子写入配置文件。
func saveConfig(dataDir string, cfg Config) error {
	payload, err := json.MarshalIndent(cfg, "", "  ")
	if err != nil {
		return fmt.Errorf("序列化配置失败: %w", err)
	}
	payload = append(payload, '\n')
	configPath := filepath.Join(dataDir, configFileName)
	tempPath := configPath + ".tmp"
	if err := os.WriteFile(tempPath, payload, 0o600); err != nil {
		return fmt.Errorf("写入配置失败: %w", err)
	}
	if err := os.Rename(tempPath, configPath); err != nil {
		return fmt.Errorf("保存配置失败: %w", err)
	}
	return nil
}

// nextAvailablePort 从起始端口开始寻找既空闲又未被其他配置占用的端口。
func nextAvailablePort(start int, used map[int]bool) int {
	for port := start; port <= 65535; port++ {
		if used[port] {
			continue
		}
		if portAvailable("127.0.0.1", port) {
			return port
		}
	}
	return 0
}

// portAvailable 尝试监听指定地址，用于启动前检测端口是否空闲。
func portAvailable(host string, port int) bool {
	listener, err := net.Listen("tcp", net.JoinHostPort(host, strconv.Itoa(port)))
	if err != nil {
		return false
	}
	_ = listener.Close()
	return true
}

// ensurePostgresPassword 读取或生成内嵌 PostgreSQL 的超级用户密码。
func ensurePostgresPassword(dataDir string) (string, error) {
	passwordPath := filepath.Join(dataDir, passwordFileName)
	if payload, err := os.ReadFile(passwordPath); err == nil {
		if password := strings.TrimSpace(string(payload)); password != "" {
			return password, nil
		}
	} else if !errors.Is(err, os.ErrNotExist) {
		return "", fmt.Errorf("读取 PostgreSQL 密码失败: %w", err)
	}

	randomBytes := make([]byte, 32)
	if _, err := rand.Read(randomBytes); err != nil {
		return "", fmt.Errorf("生成 PostgreSQL 密码失败: %w", err)
	}
	password := hex.EncodeToString(randomBytes)
	if err := os.WriteFile(passwordPath, []byte(password), 0o600); err != nil {
		return "", fmt.Errorf("保存 PostgreSQL 密码失败: %w", err)
	}
	return password, nil
}
