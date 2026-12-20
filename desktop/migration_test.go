package main

import (
	"os"
	"path/filepath"
	"testing"
)

func TestWindowsDataMigrationRequiresStoppedInstance(t *testing.T) {
	source := t.TempDir()
	target := filepath.Join(t.TempDir(), "AQuest")
	pgdata := filepath.Join(source, "pgdata")
	if err := os.Mkdir(pgdata, 0o755); err != nil {
		t.Fatal(err)
	}
	sample := filepath.Join(pgdata, "PG_VERSION")
	if err := os.WriteFile(sample, []byte("19"), 0o600); err != nil {
		t.Fatal(err)
	}
	release, running, err := acquireInstanceLock(source)
	if err != nil || running {
		t.Fatalf("获取旧版实例锁失败: %v", err)
	}
	migrationErr := migrateWindowsData(source, target)
	release()
	if migrationErr == nil {
		t.Fatal("旧版运行时应拒绝迁移")
	}
	pidPath := filepath.Join(pgdata, "postmaster.pid")
	if err := os.WriteFile(pidPath, []byte("1234"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := migrateWindowsData(source, target); err == nil {
		t.Fatal("数据库未关闭时应拒绝迁移")
	}
	if _, err := os.Stat(target); !os.IsNotExist(err) {
		t.Fatalf("迁移未完成时目标目录不应可见: %v", err)
	}
	if err := os.Remove(pidPath); err != nil {
		t.Fatal(err)
	}
	if err := migrateWindowsData(source, target); err != nil {
		t.Fatal(err)
	}
	for _, path := range []string{sample, filepath.Join(target, "pgdata", "PG_VERSION")} {
		got, err := os.ReadFile(path)
		if err != nil || string(got) != "19" {
			t.Fatalf("迁移前后的数据均应保留: %s: %v", path, err)
		}
	}
}

func TestArchiveNonUTF8LogRetainsOriginalBytes(t *testing.T) {
	path := filepath.Join(t.TempDir(), "backend.log")
	if err := os.WriteFile(path, []byte{0xd6, 0xd0}, 0o600); err != nil {
		t.Fatal(err)
	}
	if err := archiveNonUTF8Log(path); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(path); !os.IsNotExist(err) {
		t.Fatalf("旧日志应已归档: %v", err)
	}
	archives, err := filepath.Glob(path + ".legacy-*")
	if err != nil || len(archives) != 1 {
		t.Fatalf("归档日志缺失: %v", err)
	}
	got, err := os.ReadFile(archives[0])
	if err != nil || string(got) != "\xd6\xd0" {
		t.Fatalf("原日志字节未保留: %v", err)
	}
}
