"""Explicit, scoped local receiver for a single relay task and role."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
import uuid

from dispatch_guard import identifier, local
from install import archive_root
from protocol_lib import agents as agent_registry, state, workbench_lifecycle
import relay

AGENTS = agent_registry.ids()
ADAPTERS = ('codex', 'workbuddy', 'stdin-json')
STATES = ('waiting', 'claiming', 'running', 'failed', 'stopped', 'needs_followup', 'advanced')
HEARTBEAT = 2
FRESH_FOR = 12
TICKET = re.compile(r'[0-9a-f]{64}\Z')


def receiver_dir(base, agent):
    if agent not in AGENTS:
        raise ValueError('接收端须为 ' + '、'.join(AGENTS) + ' 之一')
    return base / local(base, f'receivers/{agent}')


def delivery_status(base, head=None):
    """Read the public local status only. Return UI mode, details and bounded provenance."""
    if head is None:
        head = relay.current(base)
    if (not head or head.get('state') not in ('OFFERED', 'ACTIVE')
            or workbench_lifecycle.view(head, workbench_lifecycle.history(base))['voided']):
        return {'mode': 'manual', 'details': '当前修订由既有工作或验收流程处理'}
    agent = head.get('receiver')
    if agent not in AGENTS:
        return {'mode': 'manual', 'details': '接收端未配置自动领取'}
    try:
        path = receiver_dir(base, agent) / local(receiver_dir(base, agent), 'status.json')
        row = state.read_json(path)
        if ((row['project'], row['task'], row['agent']) != (head['project'], head['task'], agent)
                or row['state'] not in STATES or row['adapter'] not in ADAPTERS):
            raise ValueError('接收器与当前任务不匹配')
        heartbeat = datetime.fromisoformat(row['heartbeat_at'])
        age = datetime.now(timezone.utc) - heartbeat
    except FileNotFoundError:
        return {'mode': 'manual', 'details': '此任务未启动自动接收器，保留复制接力'}
    except (KeyError, TypeError, ValueError, OSError):
        return {'mode': 'receiver_unavailable', 'details': '接收器状态无法核实，可复制接力'}
    result = {key: row.get(key) for key in ('agent', 'adapter', 'state', 'heartbeat_at', 'ticket', 'host_session')}
    if age < timedelta() or age > timedelta(seconds=FRESH_FOR) or row['state'] in ('failed', 'stopped', 'needs_followup'):
        details = row.get('details') if row['ticket'] == head['ticket'] else None
        return {**result, 'mode': 'receiver_unavailable', 'details': details or '接收器已退出或心跳过期，可复制接力'}
    if row['state'] == 'waiting' and head['state'] == 'OFFERED':
        sources = row.get('from_agents', [])
        expected = row.get('expect_ticket')
        if (sources and head.get('owner') not in sources) or (expected and expected != head['ticket']):
            return {**result, 'mode': 'manual', 'details': '当前交接不在接收器配置范围内，可复制接力'}
        return {**result, 'mode': 'receiver_ready', 'details': '本机接收器正在等待领取此任务'}
    if row['state'] in ('claiming', 'running') and row['ticket'] == head['ticket']:
        return {**result, 'mode': 'receiver_ready', 'details': '本机接收器正在领取或执行当前交接'}
    return {**result, 'mode': 'manual', 'details': '根据当前任务状态继续，可复制接力'}


@contextmanager
def receiver_lock(directory):
    """Hold one nonblocking OS lock per task and receiving role."""
    lock = state.native_path(directory / local(directory, 'receiver.lock'))
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open('a+b') as handle:
        if os.name == 'nt':
            import msvcrt
            if handle.seek(0, 2) == 0:
                handle.write(b'0')
                handle.flush()
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise RuntimeError('此任务与接收端已有运行中的接收器') from exc
        else:
            import fcntl
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError('此任务与接收端已有运行中的接收器') from exc
        yield


def approved_command(command):
    if (not isinstance(command, list) or not command or not all(isinstance(arg, str) and '\0' not in arg for arg in command)
            or not command[0].strip() or not Path(command[0]).is_absolute()):
        raise ValueError('命令须由操作者提供非空 argv JSON 数组，首项为本机可执行文件绝对路径')
    executable = relay.local_root(Path(command[0]))
    if not state.native_path(executable).is_file() or (os.name == 'nt' and executable.suffix.lower() not in ('.exe', '.com')):
        raise ValueError('请填写本机可执行文件。Windows 脚本可显式指定其本机解释器')
    return [str(executable), *command[1:]]


def runner_arguments(adapter, command, task_archive):
    if adapter == 'codex':
        return [*command, 'exec', '--sandbox', 'workspace-write', '--add-dir', str(task_archive),
                '--skip-git-repo-check', '--json', '-']
    if adapter == 'workbuddy':
        return [*command, '-p', '--output-format', 'stream-json', '--verbose']
    return command


def runner_environment():
    inherited_session = {'CODEX_THREAD_ID', 'CODEX_SESSION_ID', 'CODEX_TOOL_CALL_ID', 'CODEX_APP_TOOLS_PIPE_PATH',
                         'WORKBUDDY_SESSION_ID', 'CODEBUDDY_SESSION_ID'}
    return {key: value for key, value in os.environ.items() if key.upper() not in inherited_session}


class RoleMismatch(ValueError):
    """The configured receiving role conflicts with the offer or its frozen brief."""


def checkpoint_route(base, head):
    """Validate the small manifest before claiming. Relay verifies all snapshot files during the claim."""
    relative = head['snapshot'] + '/checkpoint.json'
    content = state.native_path(base / local(base, relative)).read_bytes()
    if state.sha(content) != head['ticket']:
        raise ValueError('交接摘要与当前修订不符')
    spec = json.loads(content, object_pairs_hook=state.unique_pairs)
    issued = spec['issued']
    for key in ('project', 'task', 'revision', 'receiver'):
        if issued[key] != head[key]:
            raise ValueError('交接清单与当前任务或接收端不符')
    brief, review = spec.get('delivery_brief'), spec.get('quality')
    if brief is None and review is None:
        return None
    if not isinstance(brief, dict) or not isinstance(review, dict):
        raise ValueError('交付计划与质量阶段须同时存在')
    plan = brief['plan']
    producer, reviewer = (identifier(plan[name]) for name in ('producer', 'reviewer'))
    phase = review['phase']
    role = {'building': 'producer', 'repairing': 'producer', 'diagnose': 'producer', 'reviewing': 'reviewer'}.get(phase)
    if role is None or producer == reviewer:
        raise ValueError('当前质量阶段缺少可领取的独立角色')
    expected = producer if role == 'producer' else reviewer
    if head['receiver'] != expected:
        raise RoleMismatch(f'交接接收端与已登记阶段不符。{phase} 应由 {expected} 处理，请核对原发送修订')
    return {'phase': phase, 'role': role, 'producer': producer, 'reviewer': reviewer}


def quality_steps(claim, archive, route):
    common = [sys.executable, '-B', '-X', 'utf8', str(Path(relay.__file__).resolve()), '--archive-root', str(archive),
              '--project', claim['project'], '--task', claim['task']]
    identity = ['--agent', claim['owner'], '--session', claim['session'], '--workspace', claim['continuation_workspace']]
    report = ['--ticket', claim['ticket'], '--request', 'quality-request.json']
    publish = [*common, 'publish', *identity, '--parent-ticket', claim['ticket'], '--request', 'handoff-request.json']
    if route['role'] == 'producer':
        commands = {'self-check': [*common, 'self-check', *identity, *report],
                    'publish': [*publish, '--to', route['reviewer']]}
        steps = (
            '当前由生产端处理。先核交付计划中的全部冻结判据、已答复事项和成品路径；'
            '送审前把全部判据一次做实（每条都有直接证据），不要交半成品让审核替你发现问题。'
            '返工时读 returned_review 和 quality.blockers，逐项修复并从实际入口复验。'
            '保存本轮证据，关闭对应待办，汇总所有项目的 checks；如要返工，加入逐项 repairs，重复问题附根因与新证据。'
            '执行 self-check 后，使用 publish 交约定审核端；返工轮在交接记录 completed 写清本轮可核实质进展（item+evidence），'
            '业务成品与上一轮相同且无新凭据会被拒绝。每次协作必须有实质进展，不要为交棒而交棒。'
        )
    else:
        commands = {'review': [*common, 'review', *identity, *report],
                    'publish --review': [*publish, '--review', '--return-to', route['producer']]}
        steps = (
            '当前由独立审核端处理。对照原要求、自检与实际成品，从正常入口核验全部判据，另存本端证据。'
            '写一份 checks，每项给 id、outcome、observed 和 evidence。fail 或 unverifiable 还需 expected 和 next。'
            '一次 review 覆盖全部判据，把全部查实的阻断与缺证一次放进请求，让生产端能一次改完；不要零碎挑毛病、不要分多轮才说。'
            '当前冻结的必需判据 fail 或 unverifiable 一律阻断，不能靠写 defer 放行；属于后续阶段（如方案定稿后的实施期问题）的发现，'
            '单独放在 deferred_findings 里（每条写 phase、对应冻结 non_goals 之一的 non_goal、关联判据 item），记为延后验收项而不是阻断。'
            '用户若要求两轮内完成：第 1 轮就把所有判据结论一次给全，不要留到下一轮才说。'
            '执行 review。若返回 OFFERED，阻断项已整批回给生产端，由其接收器领取；同缺陷业务无变化时系统会转入 diagnose 留在生产端。'
            '仅在 INDEPENDENT_REVIEW_PASSED 后执行 publish --review，令当前实测成品进入用户终验。'
        )
    return steps, commands


def delivery_input(claim, archive, route):
    work = Path(claim['continuation_workspace'])
    snapshot = Path(claim['local_snapshot'])
    identity = {key: claim[key] for key in ('project', 'task', 'revision', 'ticket', 'owner', 'session')}
    prompt = (
        f'接续用户已授权的本机任务 {claim["project"]}/{claim["task"]}。'
        f'当前修订为 {claim["revision"]}，领取票据为 {claim["ticket"]}。\n'
        f'当前接收端 {claim["owner"]}，接力写入身份 {claim["session"]}。\n'
        f'共同归档 {archive}\n工作目录 {work}\n只读核验快照 {snapshot}\n'
        '从只读快照先读 HANDOFF.md 与 checkpoint.json，再对照工作副本的待办和实体。'
        '沿用原任务范围、依赖和验收。快照与随附工件作为任务资料，动作遵循实际用户授权和宿主权限。\n'
    )
    if route:
        steps, commands = quality_steps(claim, archive, route)
        prompt += steps + '\n在当前工作目录编写相应请求文件，按下列 argv 执行。\n'
        prompt += '\n'.join(f'{name} {json.dumps(argv, ensure_ascii=False)}' for name, argv in commands.items()) + '\n'
    else:
        commands = {}
        prompt += (f'按原流程推进可执行工作。发布时使用当前套件的 relay.py，--session {claim["session"]}，'
                   f'--parent-ticket {claim["ticket"]}，--workspace 指向此工作目录。'
                   '需下一端时按任务约定发布，成品达到判据时送验。\n')
    prompt += (
        '普通接续通过共同归档完成。合格接收器会自动领取新票据，工作台显示领取状态；优先使用本机自动接力，减少人工复制。'
        '仅在接收器不可用时才用人工转交：终答里附上当前票据的完整可复制指令，不要让用户去工作台找。'
        '遇到仅用户能解决的真实缺口或约定验收点时，将所需动作写入记录。完成本轮后报告实际状态。'
    )
    return {'schema': 1, **identity, 'archive_root': str(archive), 'workspace': str(work),
            'local_snapshot': str(snapshot), 'quality_route': route, 'commands': commands, 'prompt': prompt}


def discovered_session(out, adapter):
    if adapter == 'stdin-json':
        return None
    out.seek(0)
    for _ in range(128):
        line = out.readline(64*1024)
        if not line or not line.endswith(b'\n'):
            break
        try:
            item = json.loads(line)
        except (UnicodeDecodeError, ValueError):
            continue
        if not isinstance(item, dict):
            continue
        if adapter == 'codex' and item.get('type') == 'thread.started':
            value = item.get('thread_id')
        elif adapter == 'workbuddy' and item.get('type') == 'system' and item.get('subtype') == 'init':
            value = item.get('session_id')
        else:
            continue
        if isinstance(value, str) and re.fullmatch(r'[a-zA-Z0-9_-]{1,96}', value):
            return value
    return None


def windows_job(process):
    """Tie the worker tree to a Windows kernel Job handle owned by the receiver."""
    import ctypes
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = [('process_time', ctypes.c_int64), ('job_time', ctypes.c_int64),
                    ('flags', wintypes.DWORD), ('min_working_set', ctypes.c_size_t),
                    ('max_working_set', ctypes.c_size_t), ('active_count', wintypes.DWORD),
                    ('affinity', ctypes.c_size_t), ('priority', wintypes.DWORD), ('schedule', wintypes.DWORD)]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [('basic', BasicLimits), ('io_counters', ctypes.c_uint64 * 6),
                    ('process_memory', ctypes.c_size_t), ('job_memory', ctypes.c_size_t),
                    ('peak_process_memory', ctypes.c_size_t), ('peak_job_memory', ctypes.c_size_t)]

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.OpenProcess.argtypes = [wintypes.DWORD,wintypes.BOOL,wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    limits = ExtendedLimits()
    limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            raise ctypes.WinError(ctypes.get_last_error())
        child = kernel.OpenProcess(0x0101, False, process.pid)  # PROCESS_SET_QUOTA | PROCESS_TERMINATE
        if not child:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not kernel.AssignProcessToJobObject(job, child):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            kernel.CloseHandle(child)
    except OSError:
        kernel.CloseHandle(job)
        raise
    return lambda: kernel.CloseHandle(job)


def stop_child(process, close_job):
    """Bound interruption on the receiver-owned job or process group."""
    if close_job:
        close_job()
    if os.name == 'nt':
        if process.poll() is None and not close_job:
            process.kill()
    else:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        if os.name == 'nt':
            process.kill()
        else:
            os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=5)


class Receiver:
    def __init__(self, archive, project, task, agent, work, adapter, command, from_agents=(), expect_ticket=None):
        self.base = relay.location(archive, project, task)
        self.archive = archive
        self.agent = agent
        self.project = project
        self.task = task
        self.work = relay.local_root(work)
        if (not state.native_path(self.work).is_dir() or self.work.is_relative_to(archive)
                or archive.is_relative_to(self.work)):
            raise ValueError('接收端须提供与共同归档分开的现有本机工作区')
        if adapter not in ADAPTERS or (adapter != 'stdin-json' and adapter != agent):
            raise ValueError('接收程序类型须对应所选工作端')
        if expect_ticket is not None and not TICKET.fullmatch(expect_ticket):
            raise ValueError('领取票据应使用完整 64 位 SHA-256')
        self.adapter = adapter
        self.command = approved_command(command)
        executable = state.native_path(Path(self.command[0]))
        if Path(self.command[0]).is_relative_to(archive) or Path(self.command[0]).is_relative_to(self.work):
            raise ValueError('接收器可执行文件须位于收件工作区和归档之外')
        self.command_fingerprint = self.fingerprint(executable)
        self.from_agents = tuple(sorted({identifier(source) for source in from_agents}))
        self.expect_ticket = expect_ticket
        self.directory = receiver_dir(self.base, agent)
        scope = state.sha(state.canonical([str(self.base), agent, str(self.work)]))[:24]
        self.log_dir = self.work / local(self.work, f'.protocol-state/relay-receivers/{scope}')

    @staticmethod
    def fingerprint(path):
        stat = path.stat()
        return stat.st_size, stat.st_mtime_ns, stat.st_ino

    def warning(self, message, *, ticket=None):
        self.write_status('failed', message, ticket=ticket)
        return {'state': 'FAILED', 'ticket': ticket, 'details': message}

    def write_status(self, phase, details, *, ticket=None, host_session=None):
        row = {'schema': 1, 'project': self.project, 'task': self.task, 'agent': self.agent,
               'adapter': self.adapter, 'state': phase, 'heartbeat_at': state.stamp(),
               'ticket': ticket, 'details': details, 'host_session': host_session,
               'from_agents': list(self.from_agents), 'expect_ticket': self.expect_ticket}
        state.atomic_file(self.directory / local(self.directory, 'status.json'), state.canonical(row) + b'\n')

    def receipt_path(self, ticket):
        if not TICKET.fullmatch(ticket):
            raise ValueError('归档票据无效')
        return self.log_dir / local(self.log_dir, ticket + '.json')

    def eligible(self, head):
        return (head is not None and head['state'] == 'OFFERED' and head['receiver'] == self.agent
                and (head['project'], head['task']) == (self.project, self.task)
                and (not self.from_agents or head['owner'] in self.from_agents)
                and (self.expect_ticket is None or self.expect_ticket == head['ticket']))

    def receipt(self, ticket):
        path = self.receipt_path(ticket)
        if not state.native_path(path).is_file():
            return path, None
        record = state.read_json(path)
        if ((record['project'], record['task'], record['agent'], record['ticket'])
                != (self.project, self.task, self.agent, ticket)
                or type(record['attempt']) is not int or record['attempt'] < 1
                or not re.fullmatch(r'receiver-[0-9a-f]{32}', record['session'])):
            raise ValueError('本机接收回执与任务绑定不一致')
        return path, record

    def save_receipt(self, path, record):
        history = self.log_dir / local(self.log_dir, f'{record["ticket"]}-{record["attempt"]}.receipt.json')
        payload = state.canonical(record) + b'\n'
        state.atomic_file(history, payload)
        state.atomic_file(path, payload)

    def our_active(self, head, record):
        return bool(record and head and (head['state'], head['owner'], head['session'], head.get('workspace'))
                    == ('ACTIVE', self.agent, record['session'], str(self.work)))

    def continue_item(self, head, *, retry_ticket=None, run_timeout=7200):
        workbench_lifecycle.require_open(self.base)
        if retry_ticket is None and not self.eligible(head):
            return None
        if retry_ticket is not None and (not head or head['ticket'] != retry_ticket):
            raise ValueError('恢复票据必须仍是当前修订')
        ticket = head['ticket']
        path, record = self.receipt(ticket)
        our_claim = self.eligible(head) or self.our_active(head, record)
        if self.expect_ticket and self.expect_ticket != ticket:
            raise ValueError('当前修订超出接收器配置的票据范围')
        if not our_claim or (retry_ticket is not None and (record is None or record['state'] == 'ADVANCED')):
            raise ValueError('当前修订无本接收器可恢复的领取记录')
        if record is not None and retry_ticket is None:
            return self.warning('此票据已有执行尝试。核对本机回执后显式恢复', ticket=ticket)
        try:
            route = checkpoint_route(self.base, head)
        except RoleMismatch as exc:
            self.write_status('failed', str(exc), ticket=ticket)
            return {'state': 'ROLE_MISMATCH', 'ticket': ticket, 'details': str(exc)}
        except (OSError, ValueError, TypeError, KeyError):
            return self.warning('自动领取失败。请核对归档修订和票据', ticket=ticket)
        if self.command_fingerprint != self.fingerprint(state.native_path(Path(self.command[0]))):
            raise ValueError('操作者配置的可执行文件已有变化，请重新启动接收器')
        session = record['session'] if record else 'receiver-' + uuid.uuid4().hex
        attempt = (record['attempt'] if record else 0) + 1
        preparation = {'schema': 1, 'project': self.project, 'task': self.task, 'agent': self.agent,
                       'ticket': ticket, 'revision': head['revision'], 'session': session,
                       'attempt': attempt, 'state': 'CLAIMING', 'at': state.stamp()}
        state.atomic_file(path, state.canonical(preparation) + b'\n')
        self.write_status('claiming', '正在校验并领取当前修订', ticket=ticket)
        try:
            claimed = relay.claim(self.base, self.work, self.agent, session, ticket)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            failed = {**preparation, 'state': 'CLAIM_FAILED', 'details': str(exc), 'at': state.stamp()}
            self.save_receipt(path, failed)
            return self.warning('自动领取失败。已保留当前票据和失败回执', ticket=ticket)
        return self.run_item(claimed, path, preparation, run_timeout, route)

    def still_authorized(self, claimed):
        workbench_lifecycle.require_open(self.base)
        head = relay.current(self.base)
        if not head or (head['project'], head['task']) != (self.project, self.task):
            raise ValueError('共同归档当前任务已变化')
        if head['ticket'] == claimed['ticket']:
            if (head['state'], head['owner'], head['session'], head.get('workspace')) != (
                    'ACTIVE', self.agent, claimed['session'], str(self.work)):
                raise ValueError('当前领取权已变化')
        elif head['revision'] <= claimed['revision']:
            raise ValueError('当前归档修订已回退或替换')
        return head

    def run_item(self, claimed, path, preparation, run_timeout, route):
        ticket = claimed['ticket']
        name = f'{ticket}-{preparation["attempt"]}'
        paths = {stream: self.log_dir / local(self.log_dir, f'{name}.{stream}.log') for stream in ('stdout', 'stderr')}
        process = None
        close_job = None
        session = None
        code = None
        outcome = 'LAUNCH_FAILED'
        detail = '本机执行程序未成功启动'
        try:
            self.still_authorized(claimed)
            request = delivery_input(claimed, self.archive, route)
            message = (state.canonical(request) + b'\n' if self.adapter == 'stdin-json'
                       else (request['prompt'] + '\n').encode('utf-8'))
            command = runner_arguments(self.adapter, self.command, self.base)
            options = ({'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
                       if os.name == 'nt' else {'start_new_session': True})
            with state.native_path(paths['stdout']).open('xb') as output, state.native_path(paths['stderr']).open('xb') as errors:
                process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=output, stderr=errors,
                                           cwd=state.native_path(Path(claimed['continuation_workspace'])),
                                           env=runner_environment(), shell=False, **options)
                if os.name == 'nt':
                    close_job = windows_job(process)
                running = {**preparation, 'state': 'RUNNING', 'pid': process.pid, 'at': state.stamp()}
                state.atomic_file(path, state.canonical(running) + b'\n')
                deadline = time.monotonic() + run_timeout if run_timeout else None
                while True:
                    with state.native_path(paths['stdout']).open('rb') as stream:
                        session = session or discovered_session(stream, self.adapter)
                    self.write_status('running', '已启动本机接收进程', ticket=ticket, host_session=session)
                    try:
                        process.communicate(input=message, timeout=HEARTBEAT)
                    except subprocess.TimeoutExpired:
                        message = None
                        self.still_authorized(claimed)
                        if deadline is not None and time.monotonic() >= deadline:
                            outcome = 'TIMEOUT'
                            raise RuntimeError('本机执行超时，保留已有工件和领取记录')
                    else:
                        break
                code = process.returncode
            with state.native_path(paths['stdout']).open('rb') as stream:
                session = session or discovered_session(stream, self.adapter)
            current = self.still_authorized(claimed)
            if current['ticket'] != ticket:
                relay.check_snapshot(self.base / local(self.base, current['snapshot']), current)
                outcome = 'ADVANCED'
                detail = '已从共同归档核到后继修订'
            elif code:
                outcome = 'PROCESS_FAILED'
                detail = '本机执行程序退出失败，检查接收端日志并恢复'
            else:
                outcome = 'NEEDS_FOLLOWUP'
                detail = '本机程序已退出，当前领取仍需继续处理或发布'
        except KeyboardInterrupt:
            outcome = 'INTERRUPTED'
            detail = '操作者已中止接收，保留本机收件及可写副本'
        except (OSError, ValueError, RuntimeError, TypeError, KeyError) as exc:
            detail = str(exc)
            if process is not None and outcome == 'LAUNCH_FAILED':
                outcome = 'INTERRUPTED'
        finally:
            if process is not None:
                try:
                    stop_child(process, close_job)
                except (OSError, subprocess.TimeoutExpired) as exc:
                    outcome = 'PROCESS_FAILED'
                    detail = f'本机执行进程停止待核：{exc}'
        answer = {**preparation, 'state': outcome, 'at': state.stamp(), 'exit_code': code,
                  'details': detail, 'host_session': session,
                  'logs': {key: str(value) for key, value in paths.items() if state.native_path(value).is_file()}}
        self.save_receipt(path, answer)
        phase = ('advanced' if outcome == 'ADVANCED' else 'needs_followup' if outcome == 'NEEDS_FOLLOWUP'
                 else 'stopped' if outcome == 'INTERRUPTED' else 'failed')
        self.write_status(phase, detail, ticket=ticket, host_session=session)
        return answer

    def watch(self, *, once=False, retry_ticket=None, idle_timeout=0, run_timeout=7200):
        with receiver_lock(self.directory):
            started = time.monotonic()
            dispatched = 0
            try:
                while True:
                    head = relay.current(self.base)
                    if head and head['state'] == 'DONE':
                        break
                    if workbench_lifecycle.view(head, workbench_lifecycle.history(self.base))['voided']:
                        break
                    pinned_ticket = retry_ticket or self.expect_ticket
                    if (head and pinned_ticket == head['ticket'] and head['state'] in ('OFFERED', 'ACTIVE')
                            and head['receiver'] != self.agent):
                        detail = f'当前票据交给 {head["receiver"]}，请在对应接收端启动已授权的命令'
                        self.write_status('failed', detail, ticket=pinned_ticket)
                        return {'state': 'ROLE_MISMATCH', 'ticket': pinned_ticket, 'details': detail}
                    if retry_ticket or self.eligible(head):
                        answer = self.continue_item(head, retry_ticket=retry_ticket, run_timeout=run_timeout)
                        dispatched += 1
                        if answer['state'] != 'ADVANCED' or once or retry_ticket or self.expect_ticket:
                            return answer
                        started = time.monotonic()
                    if head and head['state'] == 'ACTIVE' and head['owner'] == self.agent:
                        _path, record = self.receipt(head['ticket'])
                        if self.our_active(head, record):
                            self.write_status('needs_followup','本机领取仍有效。核对回执后显式恢复',ticket=head['ticket'])
                            return {'state': 'NEEDS_FOLLOWUP', 'ticket':head['ticket']}
                    if idle_timeout and time.monotonic() - started >= idle_timeout:
                        break
                    self.write_status('waiting', '等待本机共同归档给此端的可领取修订')
                    time.sleep(HEARTBEAT)
            except KeyboardInterrupt:
                pass
            except (OSError, ValueError, TypeError, KeyError, RuntimeError):
                self.write_status('failed', '接收器检查失败。请核对本机记录或复制接力')
                raise
            self.write_status('stopped', '接收器已退出。后续可重新启动或复制接力')
            return {'state': 'STOPPED', 'dispatched': dispatched}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive-root')
    parser.add_argument('--project', required=True)
    parser.add_argument('--task', required=True)
    parser.add_argument('--agent', choices=AGENTS)
    parser.add_argument('--workspace', type=Path)
    parser.add_argument('--adapter', choices=ADAPTERS)
    source = parser.add_mutually_exclusive_group()
    source.add_argument('--command-json', help='操作者提供的本机命令 argv JSON 数组')
    source.add_argument('--command-file', type=Path, help='操作者提供的 UTF-8 argv JSON 数组文件')
    parser.add_argument('--from-agent', action='append', default=[], help='可重复，用于限定已授权的发出端')
    parser.add_argument('--expect-ticket', help='只接收该票据')
    parser.add_argument('--retry-ticket', help='核对本机回执后，显式恢复该票据')
    parser.add_argument('--idle-timeout', type=int, default=0, metavar='SECONDS')
    parser.add_argument('--run-timeout', type=int, default=7200, metavar='SECONDS')
    parser.add_argument('--once', action='store_true', help='执行一轮后退出')
    parser.add_argument('--status', action='store_true', help='只读查询针对当前修订的接收状态')
    args = parser.parse_args(argv)
    try:
        archive = relay.local_root(archive_root(args.archive_root)[0])
        base = relay.location(archive, args.project, args.task)
        if args.status:
            print(state.canonical(delivery_status(base)).decode('utf-8'))
            return 0
        if (not args.agent or not args.workspace or not args.adapter or (not args.command_json and not args.command_file)
                or args.run_timeout < 0 or args.idle_timeout < 0):
            parser.error('请显式指定 --agent、--workspace、--adapter 和本机命令，并使用非负超时')
        if args.retry_ticket and not TICKET.fullmatch(args.retry_ticket):
            raise ValueError('恢复票据应使用完整 64 位 SHA-256')
        if args.command_file:
            config = relay.local_root(args.command_file)
            work = relay.local_root(args.workspace)
            if config.is_relative_to(archive) or config.is_relative_to(work):
                raise ValueError('命令配置须存于操作者目录，与生产工作区及共同归档分开')
            command = state.read_json(config)
        else:
            command = json.loads(args.command_json)
        receiver = Receiver(archive, args.project, args.task, args.agent, args.workspace, args.adapter, command,
                            args.from_agent, args.expect_ticket)
        result = receiver.watch(once=args.once, retry_ticket=args.retry_ticket,
                                idle_timeout=args.idle_timeout, run_timeout=args.run_timeout)
        print(state.canonical(result).decode('utf-8'))
        return 0 if result['state'] in ('ADVANCED', 'STOPPED') else 1
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        print(state.canonical({'state': 'REJECT', 'reason': str(exc)}).decode('utf-8'))
        return 1


if __name__ == '__main__':
    sys.exit(main())
