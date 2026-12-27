"""离线任务账本与接管报告；不执行记录里的指令，不接触业务凭据。"""

from copy import deepcopy
import os
from pathlib import Path
import re
import subprocess
import tomllib
from uuid import uuid4

from . import journal as j
from .model import load, matches, require


COMMANDS = ('resume', 'handover', 'progress', 'task', 'checkpoint', 'transaction', 'jobs', 'memory')
PAUSES = {'block': 'blocked', 'wait': 'waiting_user', 'partial': 'partial', 'defer': 'deferred', 'fail': 'failed'}
READ = ('list', 'show', 'check', 'report')


def arguments(commands, init):
    init.add_argument('--role', choices=j.ROLES)
    init.add_argument('--project-id')
    init.add_argument('--coordinator', help='仅成员节点填协调机逻辑 ID')
    for name, help_text in [('resume', '只读接管摘要'), ('handover', '只读完整交接报告'), ('progress', '任务总进度')]:
        commands.add_parser(name, help=help_text).set_defaults(action='report')

    def group(name, help_text, default=None):
        parser = commands.add_parser(name, help=help_text)
        if default:
            parser.set_defaults(action=default)
        return parser.add_subparsers(dest='action', required=not default)

    def change(group, name, *ids):
        sub = group.add_parser(name)
        for key in ids:
            sub.add_argument(key)
        sub.add_argument('--expect', type=int, help='仅在工作版本仍为此值时登记')
        return sub

    task = group('task', '登记任务状态，不执行实际变更')
    task.add_parser('list')
    task.add_parser('show').add_argument('id')
    add = change(task, 'add', 'id', 'title')
    add.add_argument('--accept', required=True, help='验收条件')
    add.add_argument('--depends', action='append', default=[], help='前置任务 ID，可重复')
    add.add_argument('--risk', choices=['normal', 'high'], default='normal')
    add.add_argument('--authorization', default='', help='高风险任务的唯一授权引用，不是凭据')
    change(task, 'ready', 'id')
    start = change(task, 'start', 'id')
    start.add_argument('--confirm', help='核实真实授权后复述其引用，不代表本工具授予权限')
    start.add_argument('--target', help='高风险操作的已核验目标及回退引用')
    start.add_argument('--operation', choices=j.OPERATIONS, help='指定一次性操作类型，默认 external')
    change(task, 'verify', 'id')
    change(task, 'complete', 'id').add_argument('--evidence', required=True)
    for action in PAUSES:
        change(task, action, 'id').add_argument('--reason', required=True)
    tx = group('transaction', '核查或登记高风险事务')
    tx.add_parser('list')
    change(tx, 'begin', 'id').add_argument('--confirm', required=True)
    resolve = change(tx, 'resolve', 'id')
    resolve.add_argument('--outcome', choices=['applied', 'unchanged', 'rolled_back'], required=True)
    resolve.add_argument('--evidence', required=True)
    cp = group('checkpoint', '查询或记录工作断点', 'show')
    cp.add_parser('show')
    save = change(cp, 'save', 'id')
    save.add_argument('--note', required=True, help='最后已执行步骤及已生效范围')
    save.add_argument('--next', required=True, help='下一步只读核验及禁止重复事项')
    jobs = group('jobs', '登记本机长任务；不启动或终止进程', 'list')
    jobs.add_parser('list')
    job = change(jobs, 'add', 'name', 'id')
    job.add_argument('--pid', type=int, required=True)
    job.add_argument('--probe', required=True, help='版本、输出及验收方式，不填命令或敏感值')
    close = change(jobs, 'close', 'name')
    close.add_argument('--outcome', choices=['done', 'failed'], required=True)
    close.add_argument('--evidence', required=True)
    mem = group('memory', '检查工作状态、固化审查后的正式快照')
    check = mem.add_parser('check')
    check.add_argument('--staged', action='store_true', help='另检查 Git 暂存的记忆文档和快照')
    change(mem, 'snapshot').add_argument('--reviewed', action='store_true', required=True)
    mem.add_parser('restore').add_argument('--reconciled', action='store_true', required=True,
                                          help='本地状态缺失且已独立核实上次操作及实况后，恢复正式快照')


def enabled(server):
    return 'memory_id' in server or os.path.lexists(j.LIVE.parent) or os.path.lexists(j.SNAPSHOT)


def configure(args, cfg, text):
    server = cfg['server']
    fields = {k: getattr(args, k) for k in ('role', 'project_id', 'coordinator') if getattr(args, k) is not None}
    require(server.get('id') or not fields, '请先设置实例 ID')
    existing = enabled(server)
    if server.get('id') and not existing:
        fields['memory_id'] = uuid4().hex
    for key, value in fields.items():
        require(matches(j.ID, value) and server.get(key, value) == value, '协作参数无效或与原声明冲突')
        if key not in server:
            text = re.sub(r'(?m)^[ \t]*\[server\][ \t]*(?:#.*)?$', rf'\g<0>\n{key} = "{value}"', text, count=1)
            server[key] = value
            require(tomllib.loads(text) == cfg, '无法安全填写，请手动补充 [server]')
    if existing:
        data, _ = j.current(j.identity(server))
        require(not j.unresolved(data), '存在未决事务，不能初始化')
    elif server.get('id'):
        j.identity(server)
        j.check_path(j.SNAPSHOT)
    return text


def initialize(server):
    owner = j.identity(server)
    if not os.path.lexists(j.SNAPSHOT):
        data = j.empty(owner)
        j.write(j.SNAPSHOT, data)
        j.write(j.LIVE, data)


def operation_options(parser):
    parser.add_argument('--transaction', help='使用已准备的同类型高风险事务 ID，只可执行一次')
    parser.add_argument('--confirm', help='复述已核实的授权引用')


def guard(server, args):
    # 未迁移旧实例不改变原有部署行为；启用后丢失任一层不能静默降级。
    key = getattr(args, 'transaction', None)
    confirm = getattr(args, 'confirm', None)
    if not enabled(server):
        require(key is None and confirm is None, '该实例尚未迁移，请先核查旧记录')
        return
    data, formal = j.current(j.identity(server))
    if key is not None or confirm is not None:
        operation = 'apply' if args.command == 'apply' else 'secrets-' + args.action
        require(key in j.unresolved(data), '未找到对应的待执行事务，不可重放')
        previous = deepcopy(data)
        begin(data['tasks'][key], confirm, operation)
        j.advance(data, previous)
        print('事务已登记 executing；无论命令成功与否，须先核实结果，禁止直接重试。')
        return
    require(not j.unresolved(data), '尚有未决高风险事务，先核实结果，不可重复应用')
    if getattr(args, 'delivery', False):
        require(data == formal and not j.active_jobs(data), '先核实后台任务并审查最新交接快照')


def stamp(pid):
    require(type(pid) is int and pid > 0, '需要本机有效 PID')
    try:
        # 不读命令行或环境；启动批次和进程起始时钟共同防止 PID 复用误判。
        fields = Path(f'/proc/{pid}/stat').read_bytes().rsplit(b') ', 1)[1].split()
        if fields[0] not in (b'Z', b'X'):
            return Path('/proc/sys/kernel/random/boot_id').read_text().strip() + ':' + str(int(fields[19]))
    except (OSError, IndexError, ValueError):
        pass
    return None


def update_job(args, data):
    jobs = data['jobs']
    if args.action == 'add':
        require(args.name not in jobs and data['tasks'].get(args.id, {}).get('status') == 'running',
                '作业名重复或任务未在执行')
        require(data['tasks'][args.id]['transaction'].get('status') != 'prepared', '事务尚未进入执行阶段')
        token = stamp(args.pid)
        require(token, '不能核实进程，请保留现场')
        jobs[args.name] = dict(task=args.id, pid=args.pid, stamp=token, probe=args.probe,
                               updated=j.now(), status='open', result='')
    else:
        require(args.name in j.active_jobs(data), '作业不存在或已关闭')
        job = jobs[args.name]
        require(stamp(job['pid']) != job['stamp'], '登记进程仍存在，请先确认实际结束')
        job.update(pid=0, stamp='', updated=j.now(), status=args.outcome, result=args.evidence)


def begin(task, confirm, operation):
    tx = task['transaction']
    require(tx['status'] == 'prepared' and confirm == task['authorization'] and operation == tx['operation'],
            '不可重复开始，或操作类型、授权引用不符')
    tx['status'] = 'executing'
    task['updated'] = j.now()


def transaction(args, task):
    tx = task['transaction']
    require(tx.get('status') in j.OPEN, '事务不存在或已关闭，不得重放')
    if args.action == 'begin':
        begin(task, args.confirm, 'external')
    else:
        require(tx['status'] == 'executing' or args.outcome == 'unchanged', '准备阶段只能核实未变更后取消')
        tx.update(status=args.outcome, evidence=args.evidence)
        task['status'] = {'applied': 'verifying', 'unchanged': 'failed', 'rolled_back': 'rolled_back'}[args.outcome]
        task['result'] = args.evidence


def update_task(args, data):
    tasks, key, action = data['tasks'], args.id, args.action
    if action == 'add':
        require(key not in tasks, '已有同名任务')
        tasks[key] = dict(title=args.title, accept=args.accept, depends=args.depends, risk=args.risk,
                          authorization=args.authorization, status='pending', updated=j.now(), transaction={}, result='')
        return
    require(key in tasks, '任务不存在')
    task = tasks[key]
    state = task['status']
    require(not any(data['jobs'][k]['task'] == key for k in j.active_jobs(data)), '先核验该任务的后台作业')
    task['updated'] = j.now()
    if args.command == 'transaction':
        return transaction(args, task)
    require(not j.unresolved(data), '先核实未决事务，禁止继续推进')
    require(state not in ('completed', 'rolled_back'), '终态任务不能重复执行')
    if action == 'ready':
        require(state in ('pending', *PAUSES.values()) and not task['transaction'], '不能重复登记或重用事务')
        task.update(status='ready', result='')
    elif action == 'start':
        require(state == 'ready', '仅 ready 的任务可开始')
        if task['risk'] == 'high':
            require(args.target and args.confirm == task['authorization'] and not j.active_jobs(data)
                    and not any(t['status'] in ('running', 'verifying') for t in tasks.values()),
                    '高风险操作必须先核实目标与授权引用，且无其他活动任务')
            task['transaction'] = dict(target=args.target, status='prepared', evidence='', operation=args.operation or 'external')
        else:
            require(not args.confirm and not args.target and not args.operation, '请先登记为高风险任务')
        task['status'] = 'running'
    elif action == 'verify':
        require(state == 'running', '只有已执行任务可进入验证')
        task['status'] = 'verifying'
    elif action == 'complete':
        require(state == 'verifying', '先验证，后完成')
        task.update(status='completed', result=args.evidence)
        data['last_completed'] = key
    else:
        require(not task['transaction'] or (state == 'verifying' and action == 'fail'), '不得重用已结束的事务')
        task.update(status=PAUSES[action], result=args.reason)


def git(*args):
    if not Path('.git').exists():
        return None
    try:
        cmd = ['git', '--no-optional-locks', '-c', 'core.fsmonitor=false', *args]
        env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
        proc = subprocess.run(cmd, capture_output=True, timeout=10, stdin=subprocess.DEVNULL,
                              env=dict(env, GIT_NO_LAZY_FETCH='1', GIT_ALLOW_PROTOCOL=''))
        if not proc.returncode:
            return proc.stdout
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def check_staged():
    paths = git('ls-files', '-z', '--', '.local-state', 'state', 'project', 'handover', 'operations')
    require(paths is not None, '无法核实暂存区')
    for name in filter(None, paths.decode().split('\0')):
        require(not name.startswith(('.local-state', 'state/.writing-')), '暂存区包含本机私有工作状态')
        content = git('cat-file', 'blob', ':' + name)
        require(content is not None, '无法核实暂存内容，检查冲突')
        j.safe(content.decode())
    for path in (j.SNAPSHOT, Path('services.toml')):
        require(git('cat-file', 'blob', ':' + str(path)) == path.read_bytes(), '暂存区缺少正式快照或机器声明，或与工作区不一致')


def report(args, data, formal):
    tasks = data['tasks']
    cmd = args.command
    owner = data['owner']
    print(f"项目 {owner['project']} · 本机 {owner['host']} · {owner['role']} · 协调引用 {owner['coordinator'] or '-'}")
    print(f"工作版本 {data['revision']} / 正式快照 {formal['revision']} · {data['updated']}")
    if cmd in ('resume', 'handover'):
        head = git('rev-parse', '--verify', 'HEAD')
        dirty = git('status', '--porcelain', '--ignore-submodules=all')
        status = '未知' if dirty is None else '有未提交内容' if dirty else '干净'
        print('Git:', head.decode().strip() if head else '未知或无提交', status, '· 未查询远端')
        print('只读报告，不授予权限。核查 project/PROJECT.md、project/AUTHORIZATION.md、project/DECISIONS.md、handover/RESUME.md。')
    if cmd == 'memory':
        if args.staged:
            require(data == formal, '工作版本尚未固化，先审查交接报告')
            check_staged()
        print('结构及版本核对通过；不证明运行状态、授权或无敏感信息。')
        return
    if cmd in ('resume', 'progress', 'handover', 'task'):
        done = {k for k, t in tasks.items() if t['status'] == 'completed'}
        print(f'已完成 {len(done)}/{len(tasks)}；未决事务 {len(j.unresolved(data))}；待核作业 {len(j.active_jobs(data))}')
        if cmd == 'resume':
            if data['last_completed']:
                last = data['last_completed']
                print('最近完成:', last, tasks[last]['title'], tasks[last]['result'])
            pending = next((k for k, t in tasks.items() if t['status'] == 'pending' and
                            all(d in done for d in t['depends'])), None)
            if pending and not j.unresolved(data):
                print('候选待核（不代表授权）:', pending, tasks[pending]['title'])
        if cmd == 'task' and args.action == 'show':
            require(args.id in tasks, '任务不存在')
        for key, t in tasks.items():
            if cmd == 'task' and args.action == 'show' and key != args.id:
                continue
            if cmd == 'resume' and t['status'] in ('pending', 'completed', 'rolled_back', 'deferred'):
                continue
            print(key, t['status'], t['risk'], t['title'], t['result'])
            if cmd in ('resume', 'handover') or args.action == 'show':
                print('  验收:', t['accept'], '前置:', ','.join(t['depends']) or '-', '授权引用:', t['authorization'] or '-')
    if cmd in ('resume', 'handover', 'checkpoint'):
        cp = data['checkpoint']
        if cp:
            print('最后手记（以当前任务状态为准）:', cp['updated'], cp['task'], cp['note'], '下一步核实:', cp['next'])
        else:
            print('尚无手工检查点；按任务与现场核实，不能推断未执行。')
    if cmd in ('resume', 'handover', 'transaction', 'task'):
        for key, t in tasks.items():
            tx = t['transaction']
            if tx and (cmd != 'task' or args.action != 'show' or args.id == key) and (cmd != 'resume' or tx['status'] in j.OPEN):
                print('事务:', key, tx['status'], tx['operation'], tx['target'], tx['evidence'])
        if j.unresolved(data):
            print('停止变更：先独立核实上述事务结果，不得重复执行。')
    if cmd in ('resume', 'handover', 'jobs'):
        for name, job in data['jobs'].items():
            result = job['result']
            if job['status'] == 'open':
                result = '进程仍在，待验' if stamp(job['pid']) == job['stamp'] else '进程身份未核实，不代表成功'
            elif cmd == 'resume':
                continue
            print('作业:', name, job['task'], job['status'], job['probe'], result)


def run(args):
    server = load('services.toml')['server']
    require(server.get('id'), '尚未实例化，母版没有项目状态')
    owner = j.identity(server)
    if args.command == 'memory' and args.action == 'restore':
        require(not os.path.lexists(j.LIVE.parent), '本机状态目录仍存在，先保全并人工核实，不自动覆盖')
        formal = j.read(j.SNAPSHOT, owner)
        require(not j.unresolved(formal) and not j.active_jobs(formal), '不能用未决快照直接恢复')
        if formal['revision']:
            j.write(j.PREVIOUS, formal)
        j.write(j.LIVE, formal)
        print('仅恢复已核实的正式快照；不代表业务已恢复。')
        return
    try:
        data, formal = j.current(owner)
    except (ValueError, OSError):
        if args.command in ('resume', 'handover', 'memory'):
            print('工作状态不可用。先保全现场，以下候选不是当前状态，不可据此重试：')
            for path in (j.PREVIOUS, j.SNAPSHOT):
                try:
                    candidate = j.read(path, owner)
                    print(path, '版本', candidate['revision'], candidate['updated'], '未决事务', j.unresolved(candidate))
                    if path == j.SNAPSHOT and args.command in ('resume', 'handover'):
                        print('仅供历史核对：以下是快照中的任务和手记；当前实况、授权与最新进度均未知。')
                        for key, task in candidate['tasks'].items():
                            print(key, task['status'], task['title'], task['result'])
                        cp = candidate['checkpoint']
                        if cp:
                            print('历史手记:', cp['task'], cp['note'], cp['next'])
                except (ValueError, OSError):
                    print(path, '不可验证')
        raise
    if args.action in READ or not args.action:
        return report(args, data, formal)
    require(args.expect is None or data['revision'] == args.expect, '工作版本已变，请重新接管')
    if args.command == 'memory':
        require(not j.unresolved(data) and not j.active_jobs(data), '未决事务或后台任务不能进入正式快照')
        j.write(j.SNAPSHOT, data)
        print('已更新正式快照；请审查后再提交。')
        return
    previous = deepcopy(data)
    if args.command == 'checkpoint':
        data['checkpoint'] = dict(task=args.id, note=args.note, next=args.next, updated=j.now())
    elif args.command == 'jobs':
        update_job(args, data)
    else:
        update_task(args, data)
    j.advance(data, previous)
    print('已登记工作版本', data['revision'], '；未执行外部操作。')
