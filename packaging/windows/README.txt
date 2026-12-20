AQuest __VERSION__（Windows 解压即用版）

【运行方式】
1. 将整个压缩包解压到任意可写目录（不要在压缩包内直接双击运行）。
   请尽量解压到纯英文路径（例如 D:\AQuest），不要放在包含中文的文件夹中，
   否则内嵌 PostgreSQL 可能无法启动。
2. 双击 AQuest.exe。首次启动会自动初始化本机 PostgreSQL 数据库，随后自动打开浏览器。
3. 托盘图标常驻；右键托盘图标可以选择“打开 AQuest”“打开数据目录”“打开日志目录”和“退出 AQuest”。

【详细使用说明】
同目录的 AQuest-平台使用手册.txt 包含各功能的操作步骤，可直接上传给 AI 提问。

【退出】
关闭浏览器不会停止服务。需要彻底退出时，请右键托盘图标选择“退出 AQuest”，
启动器会按 worker → 后端 → PostgreSQL 的顺序停止全部进程。

【数据位置】
默认数据目录：%ProgramData%\AQuest（纯英文路径，不包含 Windows 用户名）
包含 config.json、pgdata/、logs/、strategy-worker-token 与 cache/。
旧版本的 %LOCALAPPDATA%\Aquest 会在退出旧版后由新版自动迁移，并保留原目录。
替换解压目录或升级程序不会删除该数据目录。

【升级】
退出 AQuest 后，将新版本 zip 解压覆盖程序目录（或解压到新目录后替换），
用户数据目录保持不变。

【卸载】
退出 AQuest 后删除 AQuest 程序目录即可；如需清理数据，再删除 %ProgramData%\AQuest。

【说明】
- 服务只监听 127.0.0.1，不向局域网或公网开放。
- 若启动失败，请查看数据目录下的 logs 文件夹。
