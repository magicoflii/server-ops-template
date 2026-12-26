# 宿主机基线 · 待核实

记录设备标签、预期业务接口、OS/内核、CPU 架构、内存、磁盘与挂载、运行 UID/GID、时间同步、访问边界、端口归属、已有服务及冲突。只保存结论，不粘贴整份输出。

只读参考：`uname -mr`、`free -h`、`lsblk -f`、`findmnt`、`ip -brief addr`、`ss -lntu`、`systemctl --failed`。按需核验 `docker version`、`docker compose version`、GPU 驱动与 CDI，记录已验证组合及保留版本。

系统变更单独列出授权、版本、依赖、影响窗口、重启条件、验证与回退。涉及系统启动的服务写明由谁先检查挂载和运行凭据、何时允许启动。`ops` 不安装系统单元。
