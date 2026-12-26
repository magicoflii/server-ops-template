"""单机凭据。age 密文的明文为来源注释行 + 原始 TOML，不是来源签名。

仅信任人工核验过的本机配置、项目公钥、临时身份和交付快照。调用方负责
工作目录、互斥和 umask；不执行参考仓库代码，不把 age 的输出转交日志。
"""

import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import tomllib


PLAIN = Path('secrets.toml')
BACKUP = Path('secrets.toml.age')
INBOX = Path('import')
IDENTITY = INBOX / 'age.key'
NAME = r'[a-zA-Z0-9_-]+'


def _name(value, pattern=NAME):
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError('凭据标识不合法，请检查设备、服务、用途和字段名')
    return value


def _server(catalog):
    return _name(catalog['server']['id'], r'[a-z][a-z0-9]*')


def _file(path, *, private=False, optional=False):
    # 路径仅由固定名称和已验证的设备 ID 构成；拒绝引用目录中任何一层链接。
    if any(not stat.S_ISDIR(p.lstat().st_mode) for p in reversed(path.parents)):
        raise ValueError('凭据路径不能经过符号链接')
    try:
        info = path.lstat()
    except FileNotFoundError:
        if optional:
            return False
        raise ValueError(f'缺少 {path}') from None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(f'{path} 必须是独立普通文件，不能使用链接')
    if private and (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) not in (0o400, 0o600)):
        raise ValueError(f'{path} 须属当前用户，权限为 0600 或 0400')
    return True


def _read(path, **options):
    return path.read_bytes() if _file(path, **options) else b''


def _write(path, data):
    # 与目标同目录；.env.* 已在模板中忽略。仅在全部检查通过后写入。
    tmp = tempfile.NamedTemporaryFile(dir='.', prefix='.secrets.', delete=False)
    try:
        with tmp:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name, path)
    except BaseException:
        Path(tmp.name).unlink(missing_ok=True)
        raise


def _parse(raw):
    try:
        return tomllib.loads(raw.decode('utf-8'))
    except (ValueError, RecursionError):
        raise ValueError('凭据文件或参考服务目录不是有效的 UTF-8 TOML') from None


def _groups(raw, *, example=False):
    """将两种凭据表统一为 {('local', 服务, 用途): {字段: 值}, ...}。"""
    groups = {}

    def walk(node, path, depth):
        if not isinstance(node, dict):
            raise ValueError('凭据表层级错误，请核对 local / remote 结构')
        if depth:
            for key, child in node.items():
                walk(child, (*path, _name(key)), depth - 1)
        else:
            for key, value in node.items():
                _name(key)
                if not isinstance(value, str) or (example and value != ''):
                    raise ValueError('凭据须为字符串，secrets.example.toml 中所有值必须为空字符串')
            groups[path] = node

    for scope, table in _parse(raw).items():
        if scope not in ('local', 'remote'):
            raise ValueError('凭据须分别放入 local 或 remote 表')
        walk(table, (scope,), 2 if scope == 'local' else 3)
    return groups


def _exports(service):
    auth = service.get('auth')
    if auth is None or auth == 'none' or auth.get('type') == 'none':
        return {}
    fields = auth['fields']
    uses = auth['credentials']
    if not (auth['type'] and isinstance(fields, list) and fields and isinstance(uses, dict) and uses):
        raise ValueError('服务认证须声明认证方式、字段列表和可用用途')
    names = {_name(key) for key in fields}
    if len(names) != len(fields):
        raise ValueError('认证字段重复')
    return {_name(use): names for use in uses}


def _match(service, purpose, fields):
    if _exports(service).get(purpose) != set(fields):
        raise ValueError('服务未提供指定用途，或声明字段与本机空值模板不符')


def _requirements(catalog, schema):
    """校验所有本机声明；仅明确的跨机依赖可触发导入，不从空表反推授权。"""
    current = _server(catalog)
    services = catalog.get('services', {})
    requests = {}
    for consumer, service in services.items():
        _name(consumer)
        for use, fields in _exports(service).items():
            if fields != set(schema.get(('local', consumer, use), {})):
                raise ValueError(f'请核对模板中的 local.{consumer}.{use} 及认证字段')
        for dep in service.get('dependencies', {}).values():
            if dep.get('auth') == 'none':
                if 'credential' in dep:
                    raise ValueError('免认证依赖不能同时指定凭据用途')
                continue
            host = _name(dep['server'], r'[a-z][a-z0-9]*')
            target = _name(dep['service'])
            purpose = _name(dep.get('credential', 'default'))
            if host == current:
                _match(services[target], purpose, schema.get(('local', target, purpose), {}))
            else:
                path = ('remote', host, target, purpose)
                if not schema.get(path):
                    raise ValueError(f'secrets.example.toml 缺少 {".".join(path)} 的空值结构')
                requests.setdefault(path, set()).add(consumer)
    return requests


def _validate(groups, schema):
    for path, fields in schema.items():
        for field in fields:
            if not groups.get(path, {}).get(field, '').strip():
                raise ValueError(f'必需凭据为空或缺失：{".".join(path)}.{field}')


def _public(root=Path('.')):
    lines = _read(root / 'age.pub').decode('utf-8').splitlines()
    keys = [line.strip() for line in lines if line.strip() and not line.lstrip().startswith('#')]
    if len(keys) != 1 or not re.fullmatch(r'age1[a-z0-9]{58}', keys[0]):
        raise ValueError('age.pub 应仅含一把已核验的原生 age X25519 公钥')
    return keys[0]


def _age(args, data):
    try:
        proc = subprocess.run(['age', *args], input=data, capture_output=True)
    except FileNotFoundError:
        raise ValueError('找不到 age，请先按本机离线部署说明准备 age') from None
    if proc.returncode or not proc.stdout:
        raise ValueError('age 操作失败，请核对密钥、密文及交互终端')
    return proc.stdout


def _header(host, key):
    return f'# server-ops/v1 {host} {key}\n'.encode('ascii')


def _decrypt(path, host, key):
    _file(IDENTITY, private=True)
    raw = _age(['-d', '-i', str(IDENTITY)], _read(path))
    header = _header(host, key)
    if not raw.startswith(header):
        raise ValueError(f'{host} 备份的来源设备、项目公钥或格式版本不符')
    return raw[len(header):]


def _confirm(yes, message):
    if not yes and input(message + ' [y/N] ').strip().lower() not in ('y', 'yes'):
        raise ValueError('操作已取消')


def _merge(raw, existing, changes):
    """仅定点补写标准表头下的空字符串/缺失字段；复解析对比，绝不重排原文。"""
    text = raw.decode('utf-8')
    newline = '\r\n' if '\r\n' in text else '\n'
    lines = text.split(newline)
    for path, fields in changes.items():
        label = '.'.join(path)
        header = re.compile(rf'^\s*\[{re.escape(label)}\]\s*(?:#.*)?$')
        start = next((i for i, line in enumerate(lines) if header.match(line)), None)
        if start is None:
            start = len(lines)
            lines.append(f'[{label}]')
        end = next((i for i in range(start + 1, len(lines)) if lines[i].lstrip().startswith('[')), len(lines))
        for field, value in fields.items():
            quoted = json.dumps(value, ensure_ascii=False).replace('\x7f', r'\u007f')
            if field not in existing.get(path, {}):
                lines.insert(start + 1, f'{field} = {quoted}')
                end += 1
            else:
                empty = re.compile(rf'''^(\s*{field}\s*=\s*)(?:""|'')(\s*(?:#.*)?)$''')
                for i in range(start + 1, end):
                    match = empty.match(lines[i])
                    if match:
                        lines[i] = match[1] + quoted + match[2]
                        break
        existing.setdefault(path, {}).update(fields)
    result = newline.join(lines).encode('utf-8')
    if _groups(result) != existing:
        raise ValueError('无法无损补写此格式，请改用标准 TOML 表头和空字符串')
    return result


def _import(requests, schema, raw, existing, yes):
    if not requests:
        print('未声明需要导入的外部凭据')
        return
    key = _public()
    if not stat.S_ISDIR(INBOX.lstat().st_mode):
        raise ValueError('import 必须是本地目录')
    sources = {}
    for folder in INBOX.iterdir():
        if folder.is_symlink():
            raise ValueError('导入目录内禁止使用链接')
        if not folder.is_dir():
            continue
        _name(folder.name, r'[a-z][a-z0-9]*')
        src = _parse(_read(folder / 'services.toml'))
        host = _server(src)
        if host != folder.name or host in sources or _public(folder) != key:
            raise ValueError('参考仓库 ID 重复、与目录不符或项目公钥不一致')
        sources[host] = src.get('services', {})

    for path, consumers in requests.items():
        _, host, target, purpose = path
        if target not in sources.get(host, {}):
            raise ValueError(f'缺少参考服务 {host}.{target}')
        _match(sources[host][target], purpose, schema[path])
        print(f'{host}.{target}.{purpose}：{", ".join(schema[path])} → {", ".join(sorted(consumers))}')
    _confirm(yes, '已核验来源和授权，确认解密并导入上述字段？')

    changes = {}
    for host in sorted({path[1] for path in requests}):
        source = _groups(_decrypt(INBOX / host / BACKUP, host, key))
        for path in requests:
            if path[1] != host:
                continue
            offered = source.get(('local', *path[2:]), {})
            for field in schema[path]:
                value = offered.get(field, '')
                old = existing.get(path, {}).get(field, '')
                if not value.strip() or (old and old != value):
                    raise ValueError(f'来源缺值或已有值冲突：{".".join(path)}.{field}，未写入')
                if not old:
                    changes.setdefault(path, {})[field] = value
    if changes:
        _write(PLAIN, _merge(raw, existing, changes))
        print(f'已补齐 {len(changes)} 组凭据；请验证实际认证并更新加密备份')
    else:
        print('凭据一致，无需写入')


def check(catalog):
    """只验证本机，不依赖 age、公钥、参考仓库或网络。"""
    run('check', catalog)


def run(action, catalog, yes=False):
    try:
        schema = _groups(_read(Path('secrets.example.toml')), example=True)
        requests = _requirements(catalog, schema)
        host = _server(catalog)
        if action == 'restore':
            _file(PLAIN, private=True, optional=True)
            _confirm(yes, f'确认从本机备份完整恢复 {host}，替换 secrets.toml？')
            raw = _decrypt(BACKUP, host, _public())
            _validate(_groups(raw), schema)
            _write(PLAIN, raw)
            return

        raw = _read(PLAIN, private=True)
        groups = _groups(raw)
        if action == 'import':
            _import(requests, schema, raw, groups, yes)
            return
        _validate(groups, schema)
        if action == 'backup':
            key = _public()
            if _file(BACKUP, optional=True):
                _confirm(yes, '确认替换已有加密备份？')
            encrypted = _age(['-r', key], _header(host, key) + raw)
            if not encrypted.startswith(b'age-encryption.org/v1\n'):
                raise ValueError('age 未生成预期密文，未写入')
            _write(BACKUP, encrypted)
            print('已生成加密副本；尚需独立验证可恢复性')
        elif action != 'check':
            raise ValueError('不支持的凭据操作')
    except (OSError, EOFError, UnicodeError):
        raise ValueError('凭据操作失败，请检查文件路径、权限、编码及终端') from None
    except (AttributeError, TypeError, KeyError):
        raise ValueError('凭据声明结构不完整，请核对服务、认证方式、用途和依赖') from None
