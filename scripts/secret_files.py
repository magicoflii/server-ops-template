"""按服务拆分必需字段。只把路径和文件版本传给 Compose，绝不传值或值的哈希。"""

import hashlib
import os
from pathlib import Path
import stat

from .model import load, matches, require, write_changed


def directory(host, name):
    return Path('/dev/shm') / f'server-ops-{os.geteuid()}-{host}-{name}'


def _secure(path, folder=False):
    info = path.lstat()
    mode = stat.S_IFDIR | 0o700 if folder else stat.S_IFREG | 0o600
    require(info.st_uid == os.geteuid() and info.st_mode == mode and (folder or info.st_nlink == 1),
            '运行凭据路径类型、所有者或权限异常')
    return info


def _allowed(item, name, host):
    yield ('local', name)
    for d in item.get('dependencies', {}).values():
        if d.get('auth') != 'none':
            prefix = ('local',) if d['server'] == host else ('remote', d['server'])
            yield (*prefix, d['service'], d.get('credential', 'default'))


def prepare(cfg, env, *, publish=()):
    """预检时不写文件。实际应用前只更新选中容器的字段。"""
    host = cfg['server']['id']
    for name, item in cfg['services'].items():
        refs = item.get('secret_files', {})
        if not refs:
            continue
        require(item['runtime'] == 'compose', '原生服务凭据需按专用方案配置')
        folder = directory(host, name)
        if os.path.lexists(folder):
            _secure(folder, True)
            require(not {p.name for p in folder.iterdir()} - refs.keys(),
                    f'{name} 凭据目录存在旧文件，请先按撤销流程清理')
        write = item['compose_service'] in publish
        if write:
            folder.mkdir(mode=0o700, exist_ok=True)
            _secure(folder, True)
        versions = hashlib.sha256()
        missing = False
        schema, actual = load('secrets.example.toml'), load('secrets.toml')
        for filename, ref in sorted(refs.items()):
            require(matches(r'[a-z][a-z0-9_-]*', filename), 'secret_files 的文件名无效')
            parts = tuple(ref.split('.'))
            require(any(parts[:len(prefix)] == prefix for prefix in _allowed(item, name, host)),
                    f'{name} 试图使用未声明依赖的凭据')
            field, value = schema, actual
            for key in parts:
                field, value = field[key], value[key]
            require(field == '' and value.strip(), f'{name} 所需凭据字段未就绪')
            path = folder / filename
            if os.path.lexists(path):
                _secure(path)
            data = value.encode('utf-8')
            if write:
                write_changed(path, data, private_dir=folder)
            if not path.exists() or path.read_bytes() != data:
                missing = True
            else:
                info = _secure(path)
                versions.update(f'{filename}:{info.st_ino}:{info.st_ctime_ns};'.encode())
        env[f'SECRET_DIR_{name.upper()}'] = str(folder)
        env[f'SECRET_VERSION_{name.upper()}'] = 'pending' if missing else versions.hexdigest()
