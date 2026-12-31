package main

import (
	_ "embed"
	"errors"
	"runtime"

	"fyne.io/systray"
)

//go:embed assets/tray.png
var trayPNG []byte

//go:embed assets/tray.ico
var trayICO []byte

// runTray 在当前进程启动系统托盘，并把菜单操作接到启动器生命周期上。
//
// macOS 要求 UI 运行在主线程，所以主流程直接调用本函数并阻塞在这里；
// 服务启动放在 goroutine 中，避免阻塞托盘事件循环。
func runTray(l *launcher) {
	systray.Run(func() {
		if runtime.GOOS == "windows" {
			systray.SetIcon(trayICO)
		} else {
			systray.SetIcon(trayPNG)
		}
		if runtime.GOOS != "darwin" {
			systray.SetTitle("AQuest")
		}
		systray.SetTooltip("AQuest 本地服务")

		progressItem := systray.AddMenuItem("策略池：正在读取状态…", "")
		progressItem.Disable()
		phaseItem := systray.AddMenuItem("", "")
		phaseItem.Disable()
		phaseItem.Hide()
		systray.AddSeparator()
		go pollTrayPoolStatus(l.ctx, l.apiURL(), func(title, phase string) {
			progressItem.SetTitle(title)
			if phase == "" {
				phaseItem.Hide()
			} else {
				phaseItem.SetTitle(phase)
				phaseItem.Show()
			}
		})

		openItem := systray.AddMenuItem("打开 AQuest", "在默认浏览器中打开")
		dataItem := systray.AddMenuItem("打开数据目录", "查看配置、数据库与日志所在目录")
		logItem := systray.AddMenuItem("打开日志目录", "查看启动与运行日志")
		systray.AddSeparator()
		quitItem := systray.AddMenuItem("退出 AQuest", "停止全部服务并退出")

		go func() {
			for {
				select {
				case <-openItem.ClickedCh:
					if err := openBrowser(l.appURL()); err != nil {
						l.logger.Printf("打开浏览器失败: %v", err)
					}
				case <-dataItem.ClickedCh:
					if err := openPath(l.paths.dataDir); err != nil {
						l.logger.Printf("打开数据目录失败: %v", err)
					}
				case <-logItem.ClickedCh:
					if err := openPath(l.paths.logsDir); err != nil {
						l.logger.Printf("打开日志目录失败: %v", err)
					}
				case <-quitItem.ClickedCh:
					l.shutdown()
					systray.Quit()
					return
				}
			}
		}()

		go l.startWithUI()
	}, func() {
		// 系统注销、托盘被关闭等路径也要确保子进程已清理。
		l.shutdown()
	})
}

// quitTray 请求托盘事件循环退出；供退出菜单与系统信号共用。
func quitTray() {
	systray.Quit()
}

// startWithUI 在托盘就绪后启动服务，失败时记录日志并弹出系统提示。
func (l *launcher) startWithUI() {
	if err := l.start(); err != nil {
		if errors.Is(err, errLauncherStopped) {
			return
		}
		l.logger.Printf("启动失败: %v", err)
		// 启动失败时先停掉已经拉起的子进程，避免错误弹窗期间后台残留服务。
		l.shutdown()
		showError("AQuest 启动失败", err.Error()+"\n\n日志目录："+l.paths.logsDir)
	}
}
