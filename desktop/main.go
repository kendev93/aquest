package main

import (
	"flag"
	"fmt"
	"io"
	"os"
	"os/signal"
	"path/filepath"
)

// version 由构建脚本通过 -ldflags -X main.version=<版本号> 注入。
var version = "dev"

func main() {
	var opts launcherOptions
	var showVersion, headless bool
	flag.StringVar(&opts.dataDir, "data-dir", "", "用户数据目录（默认使用系统标准目录）")
	flag.StringVar(&opts.webDir, "web-dir", "", "前端 dist 目录（默认使用内嵌资源）")
	flag.StringVar(&opts.runtimeExe, "runtime-exe", "", "后端可执行文件路径")
	flag.StringVar(&opts.postgresDir, "postgres-dir", "", "PostgreSQL 根目录（包含 bin 子目录）")
	flag.StringVar(&opts.resourceDir, "resource-dir", "", "资源根目录（包含 runtime 与 postgres）")
	flag.BoolVar(&opts.noBrowser, "no-browser", false, "启动后不自动打开浏览器")
	flag.BoolVar(&headless, "headless", false, "不启动托盘或浏览器，标准输入关闭时退出")
	flag.BoolVar(&showVersion, "version", false, "打印版本号并退出")
	flag.Parse()

	if showVersion {
		fmt.Printf("AQuest %s\n", version)
		return
	}
	if err := run(opts, headless); err != nil {
		fmt.Fprintf(os.Stderr, "AQuest 启动失败: %v\n", err)
		if !headless {
			// 双击启动时控制台窗口会立即关闭，必须弹窗展示早期启动错误。
			showError("AQuest 启动失败", err.Error())
		}
		os.Exit(1)
	}
}

// run 准备数据目录、配置与单实例锁，然后进入托盘事件循环。
func run(opts launcherOptions, headless bool) error {
	dataDir, err := resolveDataDir(opts.dataDir)
	if err != nil {
		return err
	}
	if err := os.MkdirAll(dataDir, 0o755); err != nil {
		return err
	}
	release, running, err := acquireInstanceLock(dataDir)
	if err != nil {
		return err
	}
	if running {
		if !headless && !opts.noBrowser {
			cfg, err := loadConfig(dataDir)
			if err == nil {
				_ = openBrowser(fmt.Sprintf("http://127.0.0.1:%d/market-data", cfg.WebPort))
			}
		}
		return nil
	}
	defer release()

	logPath := filepath.Join(dataDir, "logs", "launcher.log")
	logger, logFile, err := newLogger(logPath)
	if err != nil {
		return err
	}
	defer logFile.Close()

	cfg, err := loadConfig(dataDir)
	if err != nil {
		return err
	}
	paths, err := resolvePaths(opts, dataDir)
	if err != nil {
		return err
	}
	if err := archiveLegacyPythonLogs(paths.logsDir); err != nil {
		return err
	}

	if headless {
		opts.noBrowser = true
	}
	l := newLauncher(opts, cfg, paths, logger)
	if err := l.selectPorts(); err != nil {
		return err
	}
	if headless {
		defer l.shutdown()
		go func() {
			_, _ = io.Copy(io.Discard, os.Stdin)
			l.shutdown()
		}()
		if err := l.start(); err != nil {
			return err
		}
		<-l.ctx.Done()
		return nil
	}
	signals := make(chan os.Signal, 1)
	signal.Notify(signals, shutdownSignals()...)
	go func() {
		<-signals
		l.shutdown()
		quitTray()
	}()

	runTray(l)
	l.shutdown()
	logger.Printf("启动器退出")
	return nil
}
