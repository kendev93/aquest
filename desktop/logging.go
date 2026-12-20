package main

import (
	"bufio"
	"errors"
	"fmt"
	"io"
	"log"
	"os"
	"path/filepath"
	"runtime"
	"time"
	"unicode/utf8"
)

// newLogger 创建同时写日志文件与标准错误的启动器日志器。
//
// 日志文件落在用户数据目录，双击启动失败时也能事后查看原因。
func newLogger(logPath string) (*log.Logger, *os.File, error) {
	if err := os.MkdirAll(filepath.Dir(logPath), 0o755); err != nil {
		return nil, nil, fmt.Errorf("创建日志目录失败: %w", err)
	}
	file, err := os.OpenFile(logPath, os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o644)
	if err != nil {
		return nil, nil, fmt.Errorf("打开启动器日志失败: %w", err)
	}
	logger := log.New(io.MultiWriter(file, os.Stderr), "", log.LstdFlags)
	return logger, file, nil
}

// appendLog 把一次性命令的输出追加到日志文件，便于排查初始化失败。
func appendLog(path string, content string) {
	if content == "" {
		return
	}
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return
	}
	file, err := os.OpenFile(path, os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o644)
	if err != nil {
		return
	}
	defer file.Close()
	_, _ = file.WriteString(content)
	if content[len(content)-1] != '\n' {
		_, _ = file.WriteString("\n")
	}
}

func archiveLegacyPythonLogs(logDir string) error {
	if runtime.GOOS != "windows" {
		return nil
	}
	marker := filepath.Join(logDir, ".python-logs-utf8")
	if _, err := os.Stat(marker); !errors.Is(err, os.ErrNotExist) {
		return err
	}
	for _, name := range []string{"backend.log", "worker.log", "init-db.log"} {
		if err := archiveNonUTF8Log(filepath.Join(logDir, name)); err != nil {
			return err
		}
	}
	return os.WriteFile(marker, nil, 0o600)
}

func archiveNonUTF8Log(path string) error {
	file, err := os.Open(path)
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	if err != nil {
		return err
	}
	reader := bufio.NewReader(file)
	for {
		char, size, err := reader.ReadRune()
		if err != nil {
			_ = file.Close()
			if errors.Is(err, io.EOF) {
				return nil
			}
			return err
		}
		if char == utf8.RuneError && size == 1 {
			if err := file.Close(); err != nil {
				return err
			}
			return os.Rename(path, fmt.Sprintf("%s.legacy-%d", path, time.Now().UnixNano()))
		}
	}
}
