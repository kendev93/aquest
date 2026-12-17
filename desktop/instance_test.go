package main

import "testing"

func TestAcquireInstanceLockPreventsSecondInstance(t *testing.T) {
	dataDir := t.TempDir()
	release, running, err := acquireInstanceLock(dataDir)
	if err != nil {
		t.Fatalf("首次获取锁失败: %v", err)
	}
	if running {
		t.Fatal("首次获取锁不应判定为已有实例")
	}

	releaseSecond, running, err := acquireInstanceLock(dataDir)
	if err != nil {
		t.Fatalf("第二次获取锁调用失败: %v", err)
	}
	if !running {
		t.Fatal("已有实例运行时第二次获取锁必须返回 running=true")
	}
	if releaseSecond != nil {
		t.Fatal("未拿到锁时不应返回释放函数")
	}

	release()
	releaseAgain, runningAgain, err := acquireInstanceLock(dataDir)
	if err != nil {
		t.Fatalf("释放后重新获取锁失败: %v", err)
	}
	if runningAgain {
		t.Fatal("释放锁后应允许新实例获取")
	}
	releaseAgain()
}
