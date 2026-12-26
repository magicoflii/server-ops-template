"""读取实例声明，将实际依赖解析成无密的 Compose 变量及挂载文件。"""

import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import tempfile
import tomllib


def require(condition, message):
    if not condition:
        raise ValueError(message)


def matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def machine(value):
    require(matches(r"[a-z][a-z0-9]*", value), "机器 ID 应为小写字母开头的字母数字串")
    return value


def address(value):
    try:
        ip = ipaddress.IPv4Address(value) if isinstance(value, str) else None
    except ipaddress.AddressValueError:
        ip = None
    require(ip and not (ip.is_loopback or ip.is_multicast or ip.is_reserved or
                        ip.is_unspecified or ip.is_link_local or ip.packed[0] == 0),
            "需填写有效的业务网 IPv4 地址，不能使用回环、保留或通配地址")
    return str(ip)


def regular(path):
    path = Path(path)
    require(path.is_file() and not path.is_symlink(), f"需要普通文件：{path}")
    return path


def load(path):
    try:
        return tomllib.loads(regular(path).read_text(encoding="utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError):
        raise ValueError(f"{path} 不是有效的 UTF-8 TOML，请检查语法及重复键") from None


def write_changed(path, data, *, private_dir=None):
    """同目录原子替换；不跟随文件或父目录链接。"""
    path = Path(path)
    if private_dir is not None:
        require(path.parent == private_dir and not path.parent.is_symlink(), '非法运行凭据路径')
    else:
        require(not path.is_absolute() and '..' not in path.parts, "非法输出路径")
        for parent in reversed(path.parents):
            require(not parent.is_symlink(), f"目录不可为符号链接：{parent}")
            parent.mkdir(mode=0o700, exist_ok=True)
    if path.exists() or path.is_symlink():
        if regular(path).read_bytes() == data:
            return False
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        try:
            tmp.write(data)
            tmp.flush()
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    return True


def endpoint_url(endpoint, host):
    scope = endpoint.get('scope')
    require(scope in ('lan', 'loopback'), "endpoint.scope 必须为 lan 或 loopback")
    proto, port, path = endpoint.get('protocol'), endpoint.get('port'), endpoint.get('base_path', '')
    require(matches(r'[a-z][a-z0-9+.-]*', proto) and type(port) is int and 0 < port < 65536,
            "请检查 endpoint 的协议和端口")
    require(matches(r'(/[a-zA-Z0-9_./~-]*)?', path), "base_path 只接受路径，不可包含认证或查询参数")
    require(endpoint.get('transport', 'tcp') in ('tcp', 'udp'), '仅支持 TCP 或 UDP 发布')
    if 'health_path' in endpoint:
        require(proto in ('http', 'https') and matches(r'/[a-zA-Z0-9_./~-]*', endpoint['health_path']),
                'health_path 仅允许 HTTP(S) 的无密绝对路径')
    return f"{proto}://{host if scope == 'lan' else '127.0.0.1'}:{port}{path}"


def catalog():
    cfg = load('services.toml')
    require(isinstance(cfg.get('server'), dict) and cfg['server'].get('id'),
            "尚未实例化：请在实例中设置 services.toml 的 [server].id")
    host = machine(cfg['server']['id'])
    services = cfg.get('services')
    require(isinstance(services, dict) and services, "尚未定义业务服务，空母版不能用于部署")
    targets = set()
    for name, item in services.items():
        require(matches(r'[a-z][a-z0-9_]*', name) and isinstance(item, dict), '服务 ID 或结构错误')
        if item.get('runtime') == 'compose':
            item.setdefault('compose_service', name)
            target = item['compose_service']
            require(matches(r'[a-z0-9][a-z0-9_.-]*', target), f'{name} 的 Compose 服务名无效')
        else:
            target = item.get('unit')
            require(item.get('runtime') == 'systemd' and matches(r'[\w@.:-]+\.service', target),
                    f'{name} 需声明 runtime=compose 或 systemd 及对应单元')
        require(target not in targets, f'多个服务指向同一对象：{target}')
        targets.add(target)
        if 'endpoint' in item:
            endpoint_url(item['endpoint'], 'HOST_IP')
        if 'internal' in item:
            internal = item['internal']
            require(matches(r'[a-z0-9][a-z0-9_.-]*', internal.get('hostname')) and
                    type(internal.get('port')) is int and 0 < internal['port'] < 65536,
                    f'{name} internal 缺少合法 hostname 或 port')
        for dep in item.get('dependencies', {}).values():
            peer = machine(dep.get('server'))
            require(matches(r'[a-z][a-z0-9_]*', dep.get('service')), f'{name} 的依赖缺少合法 service')
            if peer == host:
                require(dep['service'] in services, f'{name} 引用了不存在的本机服务')
            if dep.get('protocol') in ('smb', 'nfs') and 'share' in dep:
                require(dep.get('mount'), f'{name} 共享依赖必须指定宿主机挂载点')
            if 'mount' in dep:
                require(type(dep.get('read_only', False)) is bool and type(dep.get('min_free_bytes', 1)) is int
                        and dep.get('min_free_bytes', 1) >= 0, f'{name} read_only 或 min_free_bytes 格式错误')
    return cfg


def resolve(cfg):
    """只展开实际使用的 ID；额外的有效地址不会成为部署依赖。"""
    host = cfg['server']['id']
    book = load('network.toml')
    compose = regular('compose.yaml').read_text(encoding='utf-8')
    needed = {host}
    for item in cfg['services'].values():
        needed.update(d['server'] for d in item.get('dependencies', {}).values())
    files, templates = {}, {}
    root = Path('configs')
    require(not root.is_symlink(), 'configs 不可为链接')
    for path in sorted(root.rglob('*')):
        require(not path.is_symlink(), f'配置不可为符号链接：{path}')
        if path.is_file() and path.suffix == '.tmpl':
            dest = Path('generated') / path.relative_to(root).with_suffix('')
            require(dest.parts[1] in cfg['services'] and len(dest.parts) >= 3,
                    '模板需位于 configs/<服务ID>/ 下')
            require(cfg['services'][dest.parts[1]]['runtime'] == 'compose', '原生服务配置须单独审查应用')
            templates[dest] = path.read_text(encoding='utf-8')
    for text in [compose, *templates.values()]:
        needed.update(m.lower() for m in re.findall(r'(?:\$\{?|\{\{\s*)IP_([A-Z][A-Z0-9]*)\b', text))
    for key in needed:
        require(book.get(key), f'network.toml 缺少必需地址：{key}')
    for key, value in book.items():
        machine(key)
        if value != '' or key in needed:
            address(value)
    for key in needed:
        require(list(book.values()).count(book[key]) == 1, f'{key} 地址与其他机器冲突')
    env = {'HOST_IP': book[host]}
    env.update({f'IP_{k.upper()}': book[k] for k in sorted(needed - {host})})
    hashes = {}
    for dest, text in templates.items():
        def replace(m):
            require(m[1] in env, f'{dest} 存在未定义地址变量')
            return env[m[1]]
        result = re.sub(r'\{\{\s*([A-Z0-9_]+)\s*\}\}', replace, text)
        require('{{' not in result, f'{dest} 存在未解析模板标记')
        try:
            if dest.suffix == '.toml':
                tomllib.loads(result)
            elif dest.suffix == '.json':
                json.loads(result)
        except ValueError:
            raise ValueError(f'渲染后格式错误：{dest}') from None
        files[dest] = result.encode()
        digest = hashes.setdefault(dest.parts[1], hashlib.sha256())
        digest.update(str(dest).encode() + b'\0' + files[dest] + b'\0')
    for key, digest in hashes.items():
        env[f'CONFIG_HASH_{key.upper()}'] = digest.hexdigest()
    for path in files:
        require(not path.is_symlink() and all(not p.is_symlink() for p in path.parents),
                f'生成文件路径不可含符号链接：{path}')
    return env, files
