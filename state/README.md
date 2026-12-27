# 工作记录指南 · 格式 1

只在可信实例操作。**以下命令仅登记和核查，不执行任务、不调度进程、不授予权限。** 参数会进入命令历史和输出，只写脱敏短句、无密证据引用。工作记录使用标准库 JSON，兼顾离线可读和安全往返；声明仍用 TOML。不要手改带校验值的 JSON。

## 一次任务

```bash
./ops resume
./ops task add 01 '核对样例清单' --accept '条目和版本一致'
./ops task add 02 '复核样例' --depends 01 --accept '复核记录齐全'
./ops task ready 01
./ops task start 01
./ops checkpoint save 01 --note '已查本机清单，未改服务' --next '只读核对交付版本'
# 独立实施后，先验证结果，再登记证据
./ops task verify 01
./ops task complete 01 --evidence '隔离样例核对一致，详见对应事件'
./ops progress
```

- `./ops task list`、`./ops task show 01`、`./ops checkpoint` 查询。`--depends` 可重复。任务按本机登记；跨机前置条件引用计划中的机器和已核实提交，不自动远程查询。
- `pending → ready → running → verifying → completed`。`ready` 检查全部依赖。普通任务可用 `task block|wait|partial|defer|fail 编号 --reason 说明` 记录阻塞、待确认、部分完成、推迟、失败。保全问题和结果，重新核实条件及授权后才可手动 `ready`；已完成任务不重开。修订需求使用新编号。
- 登记时本机仓库独占锁防止同时写入；接管或多人轮换时对变更命令追加 `--expect 工作版本号` 防止使用过期判断。目录锁不覆盖两次命令之间的外部工作，仍须指定唯一实施者。
- 开始阶段、切机、长任务、变更前后、异常或离开前，主动保存手记；它是最后一条人工说明，不覆盖任务状态。检查点不会自动捕获 Shell 操作。重要事实另写 `operations/`；不要把历史仅留在滚动工作版。

## 不可逆操作与中断

先独立核验[真实授权](../project/AUTHORIZATION.md)、作用对象、备份、停点和恢复通道。示例仅用于临时虚构实例，**不是实际授权**：

```bash
./ops task add H1 '模拟变更' --risk high --authorization DEMO-1 --accept '隔离样例一致'
./ops task ready H1
./ops task start H1 --target '模拟对象及回退记录引用' --confirm DEMO-1
./ops transaction list
./ops transaction begin H1 --confirm DEMO-1
# executing 落盘后才可在已获授权的范围内单独执行一次；重新只读检查实况
./ops transaction resolve H1 --outcome applied --evidence '目标已核实，进入验收'
./ops task complete H1 --evidence '隔离样例实测通过'
```

`start` 记为 `prepared`；`begin` 只允许一次，进入 `executing`。恢复见到任一状态均停止其他变更，**不得由记录推断实际命令是否执行**。不清楚结果就保持未决，先查实况。准备阶段可在已核实未变更后用 `unchanged` 取消。执行后 `resolve` 可登记 `applied`（进入 verifying）、`unchanged`（failed）、`rolled_back`（已独立回退核实）。一次性事务不重开。部分生效时保持未决并记录手记，不假称回退；另行取得恢复授权。高风险编号和授权引用都不重用。

未决事务阻止普通 `apply`、凭据写入、交付检查和固化快照；不可用关闭事务绕过保护。对需要由本工具直接实施的高风险变更，先正常只读预检，再在 `task start` 时追加 `--operation apply` 或 `secrets-backup`、`secrets-import`、`secrets-restore`。此时**不用** `transaction begin`，而是在已经单独获准的对应原命令后追加 `--transaction H1 --confirm DEMO-1`。这是实际业务命令，不是演练！工具在同一把锁内核对类型与引用，先落盘 `executing` 再进入原命令，保留其原有检查和确认。即使预检失败也不能重试，须核实后单独 `resolve`。不带事务的原命令仍兼容普通流程；工具不会推断风险，操作人必须按授权登记，不得将高风险降为普通任务。引用不能证明批准，工具不拦截系统命令或同权限手工篡改。

## 长任务与失联

仅对 `running` 任务，用 `./ops jobs add 作业名 任务编号 --pid 本机PID --probe '版本、产物及核查办法'` 登记。`./ops jobs` 比对本次启动标识与进程起始时钟，不读命令行和环境。进程消失或身份变化时保持未决，不推断成功。独立检查退出结果和实际产物后用 `./ops jobs close 作业名 --outcome done --evidence '核验引用'`；失败填 `failed`，另登记任务失败及后续安排。不会启动、重试或终止进程。远端任务在其本机登记。

## 正式交接与备份

1. `./ops memory check` 校验本机与快照版本、结构及依赖；`./ops handover` 审查全部任务、结果、最新手记与作业。未关闭的事务和作业不得进入快照。先脱敏，疑似秘密不入命令行。
2. `./ops memory snapshot --reviewed --expect 工作版本号` 将本机记录固化至 `state/tasks.json`，**包括手记及已结案事务的对象与证据**。只在获准的实例私库按范围暂存；不要提交到通用母版。保持正式快照、声明、运维记录与实际部署同步。
3. 暂存后 `./ops memory check --staged` 核对正式快照、禁止私有状态并对索引中的 project、state、handover、operations 文本做常见敏感格式筛查。不是全仓扫描，不扫描 Git 历史，不能识别任意秘密。仍须人工检查全部候选差异和导出范围，按授权提交及普通推送。
4. `.local-state/` 仅本人读写，不入 Git。工作版 `checkpoint.json` 与 `previous.json` 使用同目录原子替换、落盘同步与内容校验；同盘前一版不等于独立备份。按许可另存受保护的恢复副本，尤其在不可逆操作之前。Git 和快照都不能还原设备或业务数据。

## 记录损坏或缺失

立即停止写入，保全当前和上一检查点、正式快照及相关版本。`./ops resume` 报错时显示可核验的候选版本；上一版可能早于真实变更，不能自动回退。检查权限、实例标识、授权、设备实况、作业及未完成事务。不同来源冲突时交由负责人处理。摘要只检测意外损坏，不认证来源。

若仅从已核实提交重建**同一个实例**，本机私有目录完全缺失且已人工核清快照之后的变更，可运行 `./ops memory restore --reconciled`，再 `./ops resume`，补记差异并复验。不会覆盖已有目录或恢复业务。若本机仍有残留，先由负责人保全并在隔离副本验证匹配的恢复资料；禁止直接清空、强行重建或重放。首次初始化会在 `services.toml` 写入随机 `memory_id`，防止串用同名实例或两层丢失后静默重置。不能将完整身份声明复制给另一台机器；该标识不是硬件认证。
