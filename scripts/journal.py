"""本机单写者工作日志。调用方持有仓库锁；摘要只检测意外损坏，不证明授权。"""

from datetime import datetime, timezone
from graphlib import CycleError, TopologicalSorter
import hashlib
import json
from pathlib import Path
import os
import re
import tempfile

from .model import machine, matches, regular, require


LIVE = Path('.local-state/checkpoint.json')
PREVIOUS = LIVE.with_name('previous.json')
SNAPSHOT = Path('state/tasks.json')
ROLES = ('standalone', 'coordinator', 'member')
STATES = ('pending', 'ready', 'running', 'verifying', 'completed', 'blocked', 'waiting_user',
          'partial', 'deferred', 'failed', 'rolled_back')
OPEN = ('prepared', 'executing')
OPERATIONS = ('external', 'apply', 'secrets-backup', 'secrets-import', 'secrets-restore')
ID = r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}'
SENSITIVE = re.compile(r'-----BEGIN [^\n]*PRIVATE KEY|\b(?:gh[pousr]_|github_pat_|glpat-|AKIA)[\w-]{12,}'
                       r'|\b\w+://[^/\s]+@|\bbearer\s+\S{6,}|AGE-SECRET-KEY-'
                       r'|(?:password|passwd|secret|token|api[_-]?key|密码|令牌)["\']?\s*[:=：]\s*["\']?[^\s"\']+', re.I)


def identity(server):
    host = machine(server['id'])
    require(matches('[0-9a-f]{32}', server.get('memory_id')), '缺少有效实例标识，请核对迁移记录，禁止直接重置')
    project = server.get('project_id', host)
    role = server.get('role', 'standalone')
    leader = server.get('coordinator', '')
    require(matches(ID, project) and role in ROLES, '项目标识或角色无效')
    if role == 'member':
        require(machine(leader) != host, '协调节点不能是成员自己')
        require('project_id' in server, '成员需要声明共同的项目 ID')
    else:
        require(leader == '', '仅成员可引用协调节点')
    owner = dict(host=host, project=project, role=role, coordinator=leader, instance=server['memory_id'])
    for value in owner.values():
        safe(value)
    return owner


def safe(text):
    require(not SENSITIVE.search(text), '疑似含凭据；停止保存或输出，检查并脱敏，必要时撤销凭据')


def line(value):
    require(isinstance(value, str) and 0 < len(value) <= 400 and value.strip() and value.isprintable(),
            '请填写不含控制字符的简短单行记录（最长 400 字符）')
    safe(value)


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def empty(owner):
    return dict(schema=1, owner=owner, revision=0, updated=now(),
                checkpoint={}, tasks={}, jobs={}, last_completed='')


def validate(data, owner):
    require(data.keys() == {'schema', 'owner', 'revision', 'updated', 'checkpoint', 'tasks', 'jobs',
                            'last_completed'} and type(data['schema']) is int and data['schema'] == 1,
            '记忆格式或版本不匹配，禁止重置')
    require(data['owner'] == owner, '记录与本机身份、项目或角色不符，禁止跨实例接管')
    require(type(data['revision']) is int and data['revision'] >= 0, '工作版本号无效')
    line(data['updated'])
    tasks = data['tasks']
    require(not data['last_completed'] or tasks[data['last_completed']]['status'] == 'completed', '最近完成任务不符')
    cp = data['checkpoint']
    if cp != {}:
        require(cp.keys() == {'task', 'note', 'next', 'updated'} and cp['task'] in tasks, '检查点任务不匹配')
        for value in cp.values():
            line(value)
    seen_auth = set()
    for key, t in tasks.items():
        require(matches(ID, key) and t.keys() == {'title', 'accept', 'depends', 'status', 'risk', 'authorization',
                'transaction', 'result', 'updated'}, '任务字段错误')
        line(t['title'])
        line(t['accept'])
        line(t['updated'])
        state, deps = t['status'], t['depends']
        require(state in STATES and isinstance(deps, list) and len(set(deps)) == len(deps) and
                all(d in tasks and d != key for d in deps), '状态或依赖无效')
        if state in ('ready', 'running', 'verifying', 'completed'):
            require(all(tasks[d]['status'] == 'completed' for d in deps), '依赖未完成')
        if t['result'] != '' or state in ('completed', 'failed', 'rolled_back', 'blocked', 'waiting_user', 'partial', 'deferred'):
            line(t['result'])
        ref, tx = t['authorization'], t['transaction']
        if t['risk'] == 'high':
            require(matches(ID, ref) and ref not in seen_auth, '高风险任务需独立、不可复用的授权引用')
            seen_auth.add(ref)
            require(tx or state not in ('running', 'verifying', 'completed', 'rolled_back'), '高风险任务缺少事务')
            if tx:
                require(tx.keys() == {'status', 'target', 'evidence', 'operation'} and tx['operation'] in OPERATIONS and tx['status'] in
                        (*OPEN, 'applied', 'unchanged', 'rolled_back'), '事务结构不符')
                line(tx['target'])
                if tx['status'] in OPEN:
                    require(state == 'running' and tx['evidence'] == '', '未决事务不能越过执行阶段')
                else:
                    line(tx['evidence'])
                    expected = {'applied': ('verifying', 'completed', 'failed'), 'unchanged': ('failed',),
                                'rolled_back': ('rolled_back',)}
                    require(state in expected[tx['status']], '事务结果和任务状态不符')
        else:
            require(t['risk'] == 'normal' and ref == '' and tx == {}, '风险类型或事务不符')
    # 即使人工修复了任务，也不能引入依赖环。
    try:
        TopologicalSorter({k: t['depends'] for k, t in tasks.items()}).prepare()
    except CycleError:
        raise ValueError('存在循环任务依赖') from None
    for name, job in data['jobs'].items():
        require(matches(ID, name) and job.keys() == {'task', 'probe', 'status', 'pid', 'stamp', 'result', 'updated'}
                and job['task'] in tasks, '后台任务结构不符')
        line(job['probe'])
        line(job['updated'])
        if job['status'] == 'open':
            require(tasks[job['task']]['status'] == 'running' and type(job['pid']) is int and job['pid'] > 0
                    and not job['result'], '后台任务与实施进度不符')
            line(job['stamp'])
        else:
            require(job['status'] in ('done', 'failed') and job['pid'] == 0 and job['stamp'] == '', '后台结果无效')
            line(job['result'])
    require(len(unresolved(data)) <= 1, '存在重叠的高风险操作')
    safe(json.dumps(data, ensure_ascii=False))


def unresolved(data):
    return [k for k, t in data['tasks'].items() if t['transaction'].get('status') in OPEN]


def active_jobs(data):
    return [k for k, job in data['jobs'].items() if job['status'] == 'open']


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def check_path(path):
    parent = path.parent
    require(not parent.is_symlink() and not path.is_symlink(), '状态路径不允许符号链接')
    if parent.exists():
        require(parent.is_dir(), '状态目录无效')
        if parent == LIVE.parent:
            for item in (parent, path):
                if item.exists():
                    st = item.stat()
                    require(st.st_uid == os.geteuid() and not st.st_mode & 0o077, '本地状态须本人持有且组和其他人无权限')
    if path.exists():
        regular(path)
        require(path.stat().st_nlink == 1, '状态不能为硬链接')


def read(path, owner):
    check_path(path)
    require(path.exists(), f'缺少 {path}，不可自动重置')
    try:
        data = json.loads(path.read_bytes())
        signature = data.pop('checksum')
        require(signature == digest(data), f'{path} 校验失败，保全现场并核查上一版')
        validate(data, owner)
        return data
    except (KeyError, TypeError, AttributeError, UnicodeError, RecursionError, json.JSONDecodeError):
        raise ValueError(f'{path} 记录损坏，禁止重置或自动续跑') from None


def write(path, data):
    check_path(path)
    payload = json.dumps(dict(data, checksum=digest(data)), ensure_ascii=False, indent=2) + '\n'
    path.parent.mkdir(mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.writing-', delete=False) as tmp:
        try:
            tmp.write(payload.encode())
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
            for directory in (path.parent, '.'):
                fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def current(owner):
    formal = read(SNAPSHOT, owner)
    live = read(LIVE, owner)
    require(live == formal or live['revision'] > formal['revision'],
            '快照与本机版本冲突，禁止自动合并')
    if live['revision']:
        prev = read(PREVIOUS, owner)
        require(prev['revision'] in (live['revision'] - 1, live['revision'])
                and (prev['revision'] != live['revision'] or prev == live), '上一检查点身份或版本不符')
    elif os.path.lexists(PREVIOUS):
        require(read(PREVIOUS, owner) == live, '初始检查点与上一版矛盾，禁止重置')
    return live, formal


def advance(data, previous):
    data.update(revision=previous['revision'] + 1, updated=now())
    validate(data, previous['owner'])
    write(PREVIOUS, previous)
    write(LIVE, data)
