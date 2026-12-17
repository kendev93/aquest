package main

import (
	"flag"
	"fmt"
	"os"
	"os/signal"
	"path/filepath"
)

// version 由构建脚本通过 -ldflags -X main.version=<版本号> 注入。
var version = "dev"

func main() {
	var opts launcherOptions
	var showVersion bool
	flag.StringVar(&opts.dataDir, "data-dir", "", "用户数据目录（默认使用系统标准目录）")
	flag.StringVar(&opts.webDir, "web-dir", "", "前端 dist 目录（默认使用内嵌资源）")
	flag.StringVar(&opts.runtimeExe, "runtime-exe", "", "后端可执行文件路径")
	flag.StringVar(&opts.postgresDir, "postgres-dir", "", "PostgreSQL 根目录（包含 bin 子目录）")
	flag.StringVar(&opts.resourceDir, "resource-dir", "", "资源根目录（包含 runtime 与 postgres）")
	flag.BoolVar(&opts.noBrowser, "no-browser", false, "启动后不自动打开浏览器")
	flag.BoolVar(&showVersion, "version", false, "打印版本号并退出")
	flag.Parse()

	if showVersion {
		fmt.Printf("AQuest %s\n", version)
		return
	}
	if err := run(opts); err != nil {
		fmt.Fprintf(os.Stderr, "AQuest 启动失败: %v\n", err)
		os.Exit(1)
	}
}

// run 准备数据目录、配置与单实例锁，然后进入托盘事件循环。
func run(opts launcherOptions) error {
	dataDir, err := resolveDataDir(opts.dataDir)
	if err != nil {
		return err
	}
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

	release, running, err := acquireInstanceLock(dataDir)
	if err != nil {
		return err
	}
	if running {
		logger.Printf("已有 AQuest 实例在运行，直接打开浏览器")
		_ = openBrowser(fmt.Sprintf("http://127.0.0.1:%d/aquest", cfg.WebPort))
		return nil
	}
	defer release()

	l := newLauncher(opts, cfg, paths, logger)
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
