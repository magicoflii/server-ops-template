"""针对本机的只读检查和离线 Compose 应用。仅处理受信任且已审查的本机仓库。"""

import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess

from . import credentials, secret_files
from .model import endpoint_url, load, regular, require, resolve, write_changed


def run(args, *, env=None, timeout=30):
    # 不要转发可能包含插值结果、SQL、凭据或业务日志的工具输出。
    try:
        p = subprocess.run(args, input=b'', capture_output=True, timeout=timeout, env=env)
    except FileNotFoundError:
        raise ValueError(f'缺少工具 {args[0]}，请先准备离线依赖') from None
    except subprocess.TimeoutExpired:
        raise ValueError(f'{args[0]} 超时，请检查本机状态') from None
    return p.returncode, p.stdout.decode(errors='replace'), p.stderr


def output(args, error, **options):
    code, text, _ = run(args, **options)
    require(code == 0, error)
    return text


def interface(ip, name):
    require(name, '请在 services.toml 指定 [server].interface 业务网卡')
    links = json.loads(output(['ip', '-j', '-4', 'addr', 'show', 'up'], '无法核实本机接口'))
    owners = [link['ifname'] for link in links if any(a['local'] == ip for a in link['addr_info'])]
    require(owners == [name], 'HOST_IP 未唯一分配到指定且已启用的业务网卡；请人工核对')


def mount_guard(dep, env, host):
    mount, share = dep.get('mount'), dep.get('share')
    require(isinstance(mount, str) and mount.startswith('/') and mount != '/' and
            Path(mount).resolve() == Path(mount), '挂载点必须为非根的真实绝对路径')
    ip = env['HOST_IP' if dep['server'] == host else 'IP_' + dep['server'].upper()]
    require(share and '..' not in share.split('/'), '远程挂载缺少合法 share')
    proto = dep.get('protocol')
    require(proto in ('smb', 'nfs'), '仅支持核验 smb 或 nfs 挂载')
    source = f'//{ip}/{share.strip("/")}' if proto == 'smb' else f'{ip}:/{share.strip("/")}'
    types = ('cifs', 'smb3') if proto == 'smb' else ('nfs', 'nfs4')
    raw = output(['findmnt', '-J', '-M', mount, '-o', 'TARGET,SOURCE,FSTYPE,OPTIONS'],
                 f'{mount} 不是已挂载的独立文件系统，禁止回退本地')
    entries = json.loads(raw)['filesystems']
    require(len(entries) == 1 and entries[0]['target'] == mount and entries[0]['source'] == source
            and entries[0]['fstype'] in types, f'{mount} 实际挂载来源或类型与声明不符')
    if not dep.get('read_only', False):
        require('rw' in entries[0]['options'].split(','), f'{mount} 挂载不可写')
    require(shutil.disk_usage(mount).free >= dep.get('min_free_bytes', 1), f'{mount} 可用空间不足')


def delivery(strict=False):
    require(Path('.git').exists(), '请先在实例根目录建立独立 Git 仓库')
    tracked = output(['git', 'ls-files', '-z'], 'Git 清单检查失败').split('\0')
    require(not any(p.startswith(('import/', 'generated/', '.local-state/', 'state/.writing-')) or
                    p in ('import', 'generated', '.local-state') or
                    Path(p).name in ('secrets.toml', '.env') or p.endswith(('.key', '.p12', '.pfx')) or
                    (Path(p).name.startswith('.env.') and Path(p).name != '.env.example') or
                    (Path(p).name.startswith('secrets.toml.') and p != 'secrets.toml.age')
                    for p in tracked), 'Git 已跟踪敏感或生成文件；请立即停止交付并核查历史')
    leftovers = any(os.path.lexists(p) for p in ('import', 'age.key', '.env'))
    if strict:
        leftovers |= any(path.suffix in ('.key', '.pfx', '.p12') or path.name.startswith('.env.ops-') or
                         (path.name == 'secrets.toml' and path != Path('secrets.toml'))
                         for path in Path('.').rglob('*') if '.git' not in path.parts)
    if leftovers:
        print('警告：发现 import/、私钥或 .env；须由保管人手动清理后交付。')
    if strict:
        require(not leftovers, '存在临时敏感资料，不可移交')
        if load('secrets.toml'):
            credentials._public()
            data = regular('secrets.toml.age').read_bytes()
            require(data.startswith(b'age-encryption.org/v1\n'), '未找到有效格式的 age 备份')
            require(Path('secrets.toml.age').stat().st_mtime_ns >= Path('secrets.toml').stat().st_mtime_ns,
                    '明文文件比密文新，需重新核验备份')
            print('发现加密备份；仍须在受控环境实测恢复并人工核查 Git 历史。')


def docker(args):
    # 不继承 DOCKER_HOST、COMPOSE_*、代理、Shell 同名变量或用户的远端上下文。
    return ['docker', '--host', 'unix:///var/run/docker.sock', *args]


def toolenv(env=None):
    return {'PATH': os.environ['PATH'], 'HOME': str(Path.home()), 'COMPOSE_DISABLE_ENV_FILE': '1',
            **(env or {})}


def compose(args, env, profiles, *, apply=False):
    cli = ['compose', '--project-name', 'server-ops', '-f', 'compose.yaml',
           '--env-file', 'generated/compose.env' if apply else '/dev/null']
    for profile in profiles:
        cli += ['--profile', profile]
    rc, out, err = run(docker(cli + args), env=toolenv(env), timeout=240 if apply else 30)
    require(not rc, 'Compose 启动未完成，可能已部分变更；检查 status 和本机日志，按恢复方案处理'
            if apply else 'Compose 解析失败；检查本机插件、YAML、Profile 和变量声明')
    require(b'is not set' not in err, 'Compose 引用了未定义变量')
    return out


def validate_bindings(key, item, service, env, files):
    endpoint = item.get('endpoint')
    expect = []
    if endpoint:
        ip = env['HOST_IP'] if endpoint['scope'] == 'lan' else '127.0.0.1'
        expect = [(ip, str(endpoint['port']), endpoint.get('transport', 'tcp'))]
    ports = service.get('ports', [])
    actual = [(port.get('host_ip'), port.get('published'), port.get('protocol', 'tcp')) for port in ports]
    require(actual == expect, f'{key} 发布端口、访问范围或协议与 endpoint 不符（禁止全网卡）')
    if ports and 'port' in item.get('internal', {}):
        require(ports[0]['target'] == item['internal']['port'], f'{key} 内部端口不符')
    require(not any(service.get(k) for k in ('network_mode', 'privileged', 'build', 'volumes_from', 'env_file')),
            f'{key} 禁止自定义 network_mode、特权、构建、volumes_from 和 env_file')
    image = service.get('image', '')
    require((':' in image.split('/')[-1] and not image.endswith(':latest')) and
            service.get('pull_policy') == 'never', f'{key} 需固定镜像版本并声明 pull_policy: never')
    root = Path.cwd()
    expected = {(root / path).resolve() for path in files if path.parts[1] == key}
    secret_paths = set()
    if item.get('secret_files'):
        secret_paths = {Path(env[f'SECRET_DIR_{key.upper()}']) / fname for fname in item['secret_files']}
        require(service.get('labels', {}).get('ops.secret-version') == env[f'SECRET_VERSION_{key.upper()}'],
                f'{key} 需要 ops.secret-version 标签跟随运行凭据版本')
    if expected:
        require(service.get('labels', {}).get('ops.config-hash') == env[f'CONFIG_HASH_{key.upper()}'],
                f'{key} 需在 labels 引用对应 CONFIG_HASH 以响应配置变化')
    mounts = {Path(d['mount']): d.get('read_only', False) for d in item.get('dependencies', {}).values() if 'mount' in d}
    bound = set()
    for volume in service.get('volumes', []):
        if volume['type'] != 'bind':
            continue
        path = Path(volume['source']).resolve()
        if path in mounts:
            require(mounts[path] == volume.get('read_only', False), f'{key} 共享读写方式与声明不符')
        if path.is_relative_to('/dev/shm') or path in Path('/dev/shm').parents:
            require(path in secret_paths and volume.get('read_only'), f'{key} 仅允许只读挂载自身声明的凭据文件')
        sock = Path('/var/run/docker.sock').resolve()
        require(path != root and path not in root.parents and path != sock and path not in sock.parents,
                f'{key} 禁止挂载仓库、上级目录或 Docker 套接字')
        if path.is_relative_to(root):
            require(volume.get('read_only') and (path in expected or
                    (path.is_relative_to(root / 'configs') and path.is_file())),
                    f'{key} 仓库内仅允许只读挂载本服务生成文件或静态配置文件')
        require(volume.get('bind', {}).get('create_host_path') is False,
                f'{key} 需用长格式显式指定 bind.create_host_path: false')
        require(path in expected or path in secret_paths or path.exists(), f'{key} 缺少预先准备的挂载源')
        bound.add(path)
    require(expected <= bound, f'{key} 生成的配置未作为文件逐一只读挂载')
    require(secret_paths <= bound, f'{key} 必须逐一挂载选定的凭据文件')
    require(mounts.keys() <= bound, f'{key} 必须显式绑定声明的远程挂载点')
    if mounts or secret_paths:
        require(service.get('restart', 'no') == 'no' and
                not service.get('deploy', {}).get('restart_policy'),
                f'{key} 受保护的启动步骤不得被 Docker 自动重启绕过')


def inspect_config(cfg, env, files, profiles):
    items = {s['compose_service']: (k, s) for k, s in cfg['services'].items() if s['runtime'] == 'compose'}
    if not items:
        lines = [line.strip() for line in regular('compose.yaml').read_text().splitlines()
                 if line.strip() and not line.lstrip().startswith('#')]
        require(not profiles and lines == ['name: server-ops', 'services: {}'],
                '仅原生服务时请保留母版空 Compose 入口，不启用 Profile')
        return {}
    full = json.loads(compose(['config', '--no-env-resolution', '--format', 'json'], env, ['*']))
    require(not full.get('secrets') and not full.get('configs'), '原生 Compose secrets/configs 需独立实施审查')
    require(not any(v.get('driver_opts') or v.get('driver', 'local') != 'local' for v in full.get('volumes', {}).values()),
            '自定义卷驱动及挂载参数需另行审查，请使用明确的 bind')
    services = full['services']
    require(items.keys() == services.keys(), 'Compose 服务与 services.toml 登记项不一致')
    known = {p for s in services.values() for p in s.get('profiles', [])}
    require(set(profiles) <= known, '选择的 Profile 不存在')
    active = {}
    for name, spec in services.items():
        key, item = items[name]
        validate_bindings(key, item, spec, env, files)
        if not spec.get('profiles') or set(spec['profiles']).intersection(profiles):
            active[name] = spec
    require(active or len(items) < len(cfg['services']), '没有可运行服务，请指定 --profile')
    if active:
        compose(['config', '-q'], env, profiles)
    for key, item in cfg['services'].items():
        if item.get('compose_service') not in active and item['runtime'] == 'compose':
            continue
        for dep in item.get('dependencies', {}).values():
            if dep['server'] == cfg['server']['id']:
                target = cfg['services'][dep['service']]
                require(target['runtime'] != 'compose' or target['compose_service'] in active,
                        f'{key} 所需本机服务未启用，请核实 Profile')
    return active


def live(active):
    """仅查看本机同名项目；拒绝操作不同目录创建的项目。"""
    ids = output(docker(['ps', '-aq', '--filter', 'label=com.docker.compose.project=server-ops']),
                 '无法读取本机 Docker，检查权限和引擎', env=toolenv()).split()
    containers = {}
    if ids:
        # 只读取所需字段，不把环境变量、健康检查日志和启动参数带入进程。
        view = ('{"Config":{"Labels":{{json .Config.Labels}}},"Image":{{json .Image}},'
                '"NetworkSettings":{"Ports":{{json .NetworkSettings.Ports}}},'
                '"State":{"Status":{{json .State.Status}},"Running":{{.State.Running}},'
                '"Paused":{{.State.Paused}},"Restarting":{{.State.Restarting}},'
                '"Health":{"Status":{{with index .State "Health"}}{{json .Status}}{{else}}null{{end}}}}}')
        raw = output(docker(['container', 'inspect', '--format', view, *ids]), '读取容器失败，请重试', env=toolenv())
        for line in raw.splitlines():
            row = json.loads(line)
            labels = row['Config']['Labels']
            require(labels.get('com.docker.compose.project.working_dir') == str(Path.cwd()),
                    '检测到由其他目录创建的同名项目，拒绝接管')
            name = labels['com.docker.compose.service']
            if name not in active:
                print(f'提示：{name} 不在当前选择范围，保留原状。')
                continue
            require(name not in containers, f'{name} 有多个容器，请单独核查')
            containers[name] = row
    return containers


def free_ports(name, spec, row, seen):
    bindings = (row or {}).get('NetworkSettings', {}).get('Ports', {}) or {}
    for port in spec.get('ports', []):
        ip, number, proto = port['host_ip'], port['published'], port['protocol']
        key = (ip, number, proto)
        require(key not in seen, f'{name} 与其他服务端口冲突')
        seen.add(key)
        if any(b['HostIp'] == ip and b['HostPort'] == number for k, v in bindings.items()
               if k.endswith('/' + proto) for b in (v or [])):
            continue
        try:
            with socket.socket(type=socket.SOCK_DGRAM if proto == 'udp' else socket.SOCK_STREAM) as sock:
                sock.bind((ip, int(number)))
        except OSError:
            raise ValueError(f'{name} 无法绑定 {ip}:{number}/{proto}，检查端口占用和权限') from None


def plan(active, env, profiles, dirty):
    rows = live(active)
    hashes = dict(line.split() for line in compose(['config', '--hash', '*'], env, profiles).splitlines())
    changed, seen, repair = [], set(), []
    for name, spec in active.items():
        image = output(docker(['image', 'inspect', '--format', '{{.Id}}', spec['image']]),
                       f'{name} 缺少本机镜像 {spec["image"]}，请按离线清单导入', env=toolenv()).strip()
        row = rows.get(name)
        free_ports(name, spec, row, seen)
        if not row:
            action = '新建'
        elif row['Config']['Labels'].get('com.docker.compose.config-hash') != hashes[name] or row['Image'] != image:
            action = '配置/镜像有差异，可能重建并短暂停机'
        elif name in dirty:
            action = '生成文件漂移，需人工核查挂载后重建'
            repair.append(name)
        elif not row['State']['Running']:
            action = '启动'
        else:
            action = '保持'
        print(f'{name}：{action}')
        if action != '保持':
            changed.append(name)
    require(not repair, '生成文件与现有容器标签不符；请按实例恢复步骤处理，避免旧文件挂载未更新')
    return changed


def verify(active):
    rows = live(active)
    failed = []
    for name, spec in active.items():
        state = rows.get(name, {}).get('State', {})
        health = state.get('Health', {}).get('Status')
        print(f'{name}：{state.get("Status", "不存在")} / {health or "未定义健康检查"}')
        if not state.get('Running') or state.get('Paused') or state.get('Restarting') or health not in (None, 'healthy'):
            failed.append(name)
            continue
        ports = rows[name]['NetworkSettings'].get('Ports') or {}
        bound = {(k, b['HostIp'], b['HostPort']) for k, values in ports.items() for b in values or []}
        expected = {(f"{p['target']}/{p['protocol']}", p['host_ip'], p['published']) for p in spec.get('ports', [])}
        require(bound == expected, f'{name} 实际发布端口与声明不符，请核对暴露范围')
    require(not failed, f'尚未就绪：{", ".join(failed)}；检查本机服务日志和恢复方案')


def health(cfg, env, active):
    for name, item in cfg['services'].items():
        endpoint = item.get('endpoint', {})
        if 'health_path' not in endpoint or (item['runtime'] == 'compose' and item['compose_service'] not in active):
            continue
        host = env['HOST_IP'] if endpoint['scope'] == 'lan' else '127.0.0.1'
        client = http.client.HTTPSConnection if endpoint['protocol'] == 'https' else http.client.HTTPConnection
        conn = client(host, endpoint['port'], timeout=5)
        try:
            conn.request('GET', endpoint['health_path'])
            require(200 <= conn.getresponse().status < 300, f'{name} 健康接口未返回 2xx')
        except (OSError, http.client.HTTPException):
            raise ValueError(f'{name} 健康接口访问失败，请核实证书、监听地址及就绪状态') from None
        finally:
            conn.close()
        print(f'{name}：本机健康接口通过')


def execute(args, cfg):
    env, files = resolve(cfg)
    if args.command == 'endpoints':
        for key, item in cfg['services'].items():
            ep = item.get('endpoint')
            if ep:
                print(key, ep['scope'], endpoint_url(ep, env['HOST_IP']), '声明地址，未在线验证')
            else:
                print(key, '未声明对外端口')
        return
    credentials.check(cfg)
    strict = getattr(args, 'delivery', False)
    delivery(strict)
    secret_files.prepare(cfg, env)
    profiles = args.profile
    active = inspect_config(cfg, env, files, profiles)
    if getattr(args, 'config_only', False):
        print('静态配置通过；未检查真实网卡、挂载、镜像、进程及在线认证。')
        return
    interface(env['HOST_IP'], cfg['server'].get('interface'))
    for key, item in cfg['services'].items():
        if item['runtime'] == 'compose' and item['compose_service'] not in active:
            continue
        if item.get('secret_files'):
            fs = output(['findmnt', '-n', '-M', '/dev/shm', '-o', 'FSTYPE'], '无法核验 /dev/shm')
            require(fs.strip() == 'tmpfs', '运行凭据目录必须位于 tmpfs')
        for dep in item.get('dependencies', {}).values():
            if 'mount' in dep:
                mount_guard(dep, env, cfg['server']['id'])
        if item['runtime'] == 'systemd':
            output(['systemctl', 'is-active', '--quiet', item['unit']], f'{key} 原生服务未运行，请按实施方案处理')
            print(f'{key}：systemd 单元已运行（只读检查）')
    if not active:
        if strict or args.command == 'status' or (args.command == 'apply' and not args.dry_run):
            health(cfg, env, active)
        print('无待管理容器。原生业务接口仍需专项验证。')
        return
    dirty = {cfg['services'][p.parts[1]]['compose_service'] for p, data in files.items()
             if len(p.parts) > 2 and (not p.is_file() or p.read_bytes() != data)}
    changed = plan(active, env, profiles, dirty)
    if args.command == 'status' or strict:
        verify(active)
        health(cfg, env, active)
        require(not changed, '运行状态与已声明版本存在差异')
    elif args.command == 'apply' and not args.dry_run:
        require(not Path('generated/compose.env').is_symlink(), '生成文件不可为链接')
        secret_files.prepare(cfg, env, publish=active)
        files[Path('generated/compose.env')] = ''.join(f'{k}={v}\n' for k, v in env.items()).encode()
        for path, data in files.items():
            if len(path.parts) == 2 or cfg['services'][path.parts[1]]['compose_service'] in active:
                write_changed(path, data)
        if changed:
            compose(['up', '-d', '--pull', 'never', '--no-build', '--wait', '--wait-timeout', '180'],
                    env, profiles, apply=True)
        verify(active)
        health(cfg, env, active)
    else:
        print('只读预检结束；未启动服务。变更前请核实数据备份和回滚方案。')
    print('业务接口、外部权限与断网重启仍需按实例清单验收。')
