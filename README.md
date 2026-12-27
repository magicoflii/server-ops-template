# server-ops-template · 离线运维与持续接管母版 v1.1

**这不是一台已部署的服务器。** 母版只保存通用工具、空声明和文档。实例化后，在这里补上本机标签、服务用途、启动次序、验收与联系人。设计依据见 [DESIGN.md](DESIGN.md)，实际能力和限制以下文为准。

**换人、换 Agent 或中断后：** 核对工作目录、[接管规则](AGENTS.md)、机器和当前授权。只在已审查的实例运行 `./ops resume`，按[接管手册](handover/RESUME.md)核实未决事务与现场。无需业务服务、联网、Docker 或原聊天历史。工具不会替你执行记录中的命令。

**从旧版升级：** 先读[迁移与回退说明](UPGRADE.md)，不要将母版直接覆盖到实例。新实例默认是独立节点；角色只影响项目记录，不影响服务依赖。

## 1. 工程师：从已审查的提交创建实例

在母版根目录运行下列 Bash 命令。目标必须不存在；不用 `cp -r`，不带母版的 Git 历史、远端和本机未跟踪文件。仅在正式选定目标机和路径后执行。

```bash
(
  set -euo pipefail
  umask 077
  target="$HOME/server-ops"
  rev=$(git rev-parse --verify HEAD)
  mkdir -m 700 "$target"
  git archive "$rev" | tar -x -C "$target"
  git -C "$target" init -b main
  printf '请将母版提交 %s 记入实例 ARCHITECTURE.md\n' "$rev"
)
```

实例内需要 Linux、Python ≥3.11（只用标准库）、Git、iproute2。容器需要本机 Docker Engine 和现代 Compose 插件，支持 `config --no-env-resolution --format json`、`config --hash '*'` 及 `up --wait`。原生服务用 systemd；涉及挂载时需 findmnt；加密操作需 age。只连接 `/var/run/docker.sock`，不改代理或安装依赖。Docker 权限等同于主机高权限，先审查仓库和镜像。

```bash
cd ~/server-ops
./ops --help
# 示例值，不能直接用作真实部署。也可只执行 ./ops init，随后手动填写。
./ops init --id node01 --interface eth0 --ip 192.0.2.11
./ops resume
```

`init` 显示架构、运行身份、空间和缺失工具，补齐空字段和目录，独占创建权限为 0600 的 `secrets.toml`。有 ID 时建立独立工作记录；已填身份、地址、凭据和进度不会被重置。请另按 [宿主机清单](deployments/host.md) 确认设备、数据归属与运行环境。不要在母版中初始化真实机器。

多机场景在首次初始化时另选以下一条（分别在两个全新实例执行，业务网卡和地址另填）：

```bash
./ops init --id node01 --role coordinator --project-id demo
./ops init --id node02 --role member --project-id demo --coordinator node01
```

协调节点维护总计划和其他节点已核实的提交引用；成员保留本机事实、适用授权和独立恢复步骤。不会自动连接、同步或继承对端权限。开始工作前填写[项目目标](project/PROJECT.md)、[决策](project/DECISIONS.md)、[授权边界](project/AUTHORIZATION.md)及[实施计划](project/PLAN.md)。工作版本只保存在本机；审查 `./ops handover` 后用 `./ops memory snapshot --reviewed` 固化正式快照。命令和中断处理见[工作记录指南](state/README.md)。

## 2. 填写本机方案

1. 在 [架构页](ARCHITECTURE.md) 写明实际职责、调用方向、版本和风险，在 `deployments/<服务ID>/README.md` 记录单服务方案。准备好[存储](deployments/storage.md)、[离线资源](deployments/offline.md)及[恢复路径](deployments/recovery.md)。
2. 在 `services.toml` 声明服务，`network.toml` 只保存 `机器ID = "IPv4"`。机器 ID 用小写字母开头的字母数字串，服务 ID 另允许下划线。所有依赖需声明 `server` 和 `service`，同机也用逻辑 ID。依赖默认申请 `default` 用途；免认证须显式 `auth = "none"`。详见 [服务与依赖示例](DESIGN.md#catalog)。
3. 只在根 `compose.yaml` 定义容器。以下是**格式示例**，镜像名为无效占位符。没有业务服务时检查会拒绝部署。

```toml
# 追加到 services.toml
[services.web]
runtime = "compose"
compose_service = "web"
[services.web.endpoint]
scope = "lan"
protocol = "http"
port = 8080
health_path = "/health"
```

```yaml
# 替换 compose.yaml 的空定义
name: server-ops
services:
  web:
    image: example.invalid/web:1.0.0
    pull_policy: never
    ports: ["${HOST_IP:?Missing HOST_IP}:8080:80"]
```

- 每个容器首版支持零或一个发布端口，须与 `endpoint` 相符。`lan` 绑定业务 IP，`loopback` 绑定 127.0.0.1；默认 TCP，可设 `transport = "udp"`。纯内部服务不写 `endpoint`、不发布端口。同机优先用 Compose 服务名。可用 `--profile 名称` 选择按需服务，未选的不自动停止；地址和凭据须覆盖整个目录。手工核实互斥及资源预算。
- 只用经过审查的本地 Compose 文件，禁用远程引用、隐式覆盖、构建和 `env_file`。`ops` 固定项目名 `server-ops`，隔离 Shell 插值；预检使用空环境文件及派生变量，应用时写入 `generated/compose.env`。只包含 `HOST_IP`、已引用的 `IP_<大写机器ID>`、无密版本标记及运行路径。不要直接 `docker compose up` 绕过检查。
- bind 源必须存在或由工具生成，使用长格式 `bind: {create_host_path: false}`。仓库内只允许逐文件只读绑定静态 `configs/` 配置或自身派生文件。普通持久化目录与数据库放在仓库外。不要在 Compose、环境变量、配置模板、标签或日志写密码。
- 动态文件用 `configs/web/site.json.tmpl` → `generated/web/site.json`，仅替换 `{{ HOST_IP }}` 和 `{{ IP_NODE02 }}` 等地址标记，保留 `$host` 等原生变量。JSON/TOML 检查语法，其他格式须在实例增加专用校验。每个生成文件必须单独只读绑定；在对应服务 `labels` 下写 `ops.config-hash: "${CONFIG_HASH_WEB:?Missing}"`，以内容变更触发收敛。静态文件的重载、原生配置和持久化 URL 需按服务方案操作。
- `runtime = "systemd"` 另填 `unit = "smbd.service"`（示例），只检查，不安装或重启。仅原生服务时保留母版原始空 Compose 文件即可，不依赖 Docker 或 GPU。

## 3. 凭据和恢复

先在 `secrets.example.toml` 声明空值结构，已有实例手动无损补齐 `secrets.toml`，不要用示例覆盖。全部模板字段必填。真实值只在可信终端填写，不送入聊天、Git、Shell 历史或命令行参数。`./ops secrets check` 只校验结构及权限，不验证真实登录。

需要向支持文件认证的容器提供单个字段时，在 `[services.web.secret_files]` 中写 `token = "local.web.admin.token"`。也可引用声明过的依赖用途，如 `remote.node02.api.default.token`。对应 Compose 服务增加：

```yaml
    labels:
      ops.secret-version: "${SECRET_VERSION_WEB:?Missing}"
    volumes:
      - type: bind
        source: "${SECRET_DIR_WEB:?Missing}/token"
        target: /run/secrets/token
        read_only: true
        bind: {create_host_path: false}
```

该文件在应用时写入 `/dev/shm` 下本机用户、机器、服务专属目录（0700/0600），不加换行。标签依据文件元数据而非秘密值生成。需自行配置应用读取路径，核实 UID、交换区、重启前重新生成及撤销后的残留清理。需要此类文件或远程挂载时不允许容器自动重启。未实施受控开机顺序前不能交付。

| 命令 | 前提和效果 |
|---|---|
| `./ops secrets backup` | 核验项目 `age.pub`（一把原生 X25519 公钥），用公钥加密完整本机表为 `secrets.toml.age`，覆盖前确认。只在授权私库保存密文。 |
| `./ops secrets restore` | 保管人临时放入 `import/age.key`，确认后完整替换本机表；先在隔离副本里演练。不会修改服务端账号。 |
| `./ops secrets import` | 临时私钥及每份 `import/<来源ID>/{services.toml,age.pub,secrets.toml.age}` 快照。核实提交后，确认用途、字段和使用者，按声明补缺，不覆盖冲突。 |

私钥与本机凭据要求当前用户持有，权限 0600 或 0400。密文内部带设备与公钥标识，用于防止串机，**不是来源签名**。同项目私钥能解开所有可取得的项目备份。只在可信环境操作，不执行快照代码。保管人手动移除整个 `import/`，变更后重新备份并验证实际认证。详见 [凭据规则](DESIGN.md#secrets)。

## 4. 现场操作卡（工程师交付前替换本节占位内容）

**设备标签：待填 · 启动顺序：待填 · 值班联系人：待填 · 业务验收项目：待填。**

1. 按设备标签核对实际网卡地址。改动存储地址或运行中网络前先联系工程师安排停写。只改 `network.toml` 双引号内的地址，分发给有引用的机器，不复制整个仓库。
2. 在各机器仓库按指定顺序执行下列命令。**任一步失败就停下**，记录设备标签和脱敏提示。不要执行清库、重装或强制卸载。

```bash
./ops check
./ops apply --dry-run
# 确认影响范围、备份与维护窗口，获准后：
./ops apply
./ops status
./ops endpoints
```

3. 从其他设备验证实际业务与访问限制。`endpoints` 只是声明地址。`status` 核对本机服务、配置差异、容器运行状态和发布端口，有 `health_path` 时直接请求本机 HTTP(S) 并要求 2xx。预检失败时可能无法列出全部实况，应按恢复页独立查询。
4. 工程师执行 `./ops check --delivery` 核查临时资料、Git 跟踪和密文存在性、格式与时间，另须人工查历史、演练恢复、断外网冷启动和实际业务验收。通过脚本不等于可以交付。记录实测、模拟和未验项，审查后提交，批次标签和离线回传见 [存档规则](DESIGN.md#git)。

### 应用边界和自测

`check --config-only` 适合在研发机校验实例配置，不检查实际网卡、引擎和挂载。`check` 和 `apply --dry-run` 只预检，不启动、不写派生文件。正式应用根据本地镜像 ID、配置哈希和运行状态决定是否调用 `up -d --pull never --no-build --wait`，由 Compose 完成差异收敛；不会 `down`、删除孤立容器或自动回滚。预览不能替代依赖重启评估。多文件与外部服务不是单一事务，失败后可能部分生效，先核查实际状态。

```bash
python3 -B -m unittest discover -s tests -v
```

测试使用临时实例，Compose 仅解析配置，容器变更和主机故障使用模拟。没有 Compose 或 age/age-keygen 会跳过相应真实工具用例。正式交付另做 [首版验收](DESIGN.md#pilot)，不要把单测结果当作现场验证。
