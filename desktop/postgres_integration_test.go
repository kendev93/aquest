package main

import (
	"context"
	"net"
	"os"
	"testing"
	"time"
)

// TestPostgresManagerLifecycle 用真实内嵌二进制验证 initdb → 启动 → 停止全流程。
// 需要设置 DESKTOP_TEST_POSTGRES_ROOT 指向准备好的 PostgreSQL 资源目录。
func TestPostgresManagerLifecycle(t *testing.T) {
	root := os.Getenv("DESKTOP_TEST_POSTGRES_ROOT")
	if root == "" {
		t.Skip("未设置 DESKTOP_TEST_POSTGRES_ROOT，跳过真实 PostgreSQL 生命周期测试")
	}

	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	port := listener.Addr().(*net.TCPAddr).Port
	_ = listener.Close()

	dataDir := t.TempDir()
	manager := newPostgresManager(root, dataDir, port, nil)
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
	defer cancel()

	if err := manager.start(ctx); err != nil {
		t.Fatalf("启动 PostgreSQL 失败: %v", err)
	}
	if !manager.isReady(ctx) {
		t.Fatal("启动完成后 PostgreSQL 应处于就绪状态")
	}
	if manager.dsn() == "" {
		t.Fatal("DSN 不能为空")
	}

	if err := manager.stop(); err != nil {
		t.Fatalf("停止 PostgreSQL 失败: %v", err)
	}
	stopCtx, stopCancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer stopCancel()
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		if !manager.isReady(stopCtx) {
			return
		}
		time.Sleep(100 * time.Millisecond)
	}
	t.Fatal("停止后 PostgreSQL 仍可连接")
}
