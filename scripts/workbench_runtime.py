"""Resolve only registered window identifiers against read-only local host metadata."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import re
import sqlite3

CODEX_STATE = 'Codex state_5.sqlite / threads'
CODEX_TURNS = 'Codex thread_history_1.sqlite / thread_turns'
WB_STATE = 'WorkBuddy workbuddy.db / sessions'
WB_HOOK = 'WorkBuddy 项目宿主钩子'
RECENT_ACTIVITY = timedelta(seconds=45)
SESSION_ID = re.compile(r'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z')


def local_index(root, name):
    """Open only a fixed database under the configured host home; keep WAL visibility."""
    path = root / name
    marker_paths = (path, path.with_name(name + '-wal'), path.with_name(name + '-shm'))
    if (any(p.is_symlink() for p in marker_paths) or not path.is_file()
            or path.resolve().parent != root):
        raise OSError('本机会话索引不可用')
    db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0.2)
    try:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        db.execute('PRAGMA trusted_schema=OFF')
    except BaseException:
        db.close()
        raise
    return closing(db)


def query(root, database, sql, parameters):
    try:
        with local_index(root, database) as db:
            rows = db.execute(sql, parameters).fetchmany(2)
    except (OSError, sqlite3.Error, ValueError):
        return None, '本机索引缺失、不可读或版本不受支持'
    if len(rows) != 1:
        return None, '未找到唯一对应的本机会话或执行轮次'
    return rows[0], None


def observed_time(raw, *, milliseconds=False):
    if type(raw) not in (int, float) or raw <= 0:
        return None
    try:
        value = raw / 1000 if milliseconds else raw
        return datetime.fromtimestamp(value, timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def formatted(value):
    return value.isoformat(timespec='milliseconds') if value is not None else None


def display(value, limit=160):
    if not isinstance(value, str):
        return None
    cleaned = ' '.join(value.split())
    if any(ord(char) < 32 for char in cleaned):
        return None
    return cleaned[:limit] or None


def normalized(path):
    if path.startswith('\\\\?\\'):
        path = path[4:]
    value = Path(path).expanduser()
    if str(value).startswith(('\\\\', '//')) or not value.is_absolute():
        raise ValueError('只接受绝对本机工作区')
    return Path(os.path.normpath(value))

def scope_matches(row, participant):
    # The host can run from the registered workspace or one of its parent task roots.
    host_cwd = row['cwd']
    workspace = participant.get('host_scope') or participant.get('workspace')
    if not isinstance(host_cwd, str) or not isinstance(workspace, str) or not host_cwd or not workspace:
        return False
    try:
        host_path = normalized(host_cwd)
        task_path = normalized(workspace)
        return (host_path != Path(host_path.anchor) and task_path != Path(task_path.anchor)
                and (host_path.is_relative_to(task_path) or task_path.is_relative_to(host_path)))
    except (OSError, RuntimeError, ValueError):
        return False


def unknown(source, reason, *, observed_at=None):
    return {'title': None, 'status': 'unknown', 'observed_at': formatted(observed_at),
            'source': source, 'evidence': None, 'details': reason}


def read_codex(root, session, participant, now):
    # Explicit display names only. Generic `title` can duplicate the complete first prompt.
    row, failure = query(root, 'state_5.sqlite',
                         'SELECT name,cwd,archived,model,reasoning_effort,updated_at_ms,thread_source '
                         'FROM threads WHERE id=?', (session,))
    if failure:
        return unknown(CODEX_STATE, failure)
    if not scope_matches(row, participant):
        return unknown(CODEX_STATE, '宿主会话与登记工作区不匹配')
    result = {'title': display(row['name']), 'model': display(row['model']),
              'reasoning_effort': display(row['reasoning_effort']),
              'window_kind': '子智能体会话' if row['thread_source'] == 'subagent' else 'Codex 会话',
              'host_workspace': row['cwd'], 'recorded_at': formatted(observed_time(row['updated_at_ms'], milliseconds=True))}
    evidence = {'session': session, 'recorded_at': result['recorded_at']}
    if row['archived'] == 1:
        return {**unknown(CODEX_STATE, '宿主会话已归档'), **result, 'status': 'archived', 'evidence': evidence}
    turn, failure = query(root, 'thread_history_1.sqlite',
                          'SELECT turn_id,status,started_at,completed_at FROM thread_turns '
                          'WHERE thread_id=? ORDER BY rollout_ordinal DESC LIMIT 1', (session,))
    if failure:
        return {**unknown(CODEX_STATE, failure), **result, 'evidence': evidence}
    started = observed_time(turn['started_at'])
    ended = observed_time(turn['completed_at'])
    evidence.update(turn=turn['turn_id'], host_status=turn['status'], started_at=formatted(started),
                    ended_at=formatted(ended))
    if (turn['status'] in ('completed', 'failed', 'interrupted') and started is not None
            and ended is not None and started <= ended <= now):
        return {**result, 'status': 'idle', 'observed_at': formatted(ended), 'source': CODEX_TURNS,
                'evidence': evidence, 'details': '最新宿主轮次已结束'}
    if turn['status'] != 'inProgress' or ended is not None or started is None or started > now:
        return {**unknown(CODEX_TURNS, '宿主轮次缺少一致的起止记录'), **result, 'evidence': evidence}
    # Persisted inProgress can remain for days after interruptions. Require a fresh action in that exact turn.
    recent, _ = query(root, 'thread_history_1.sqlite',
                      'SELECT MAX(COALESCE(completed_at_ms,started_at_ms,created_at_ms)) AS at '
                      'FROM thread_items WHERE thread_id=? AND turn_id=? '
                      "AND item_type IN ('commandExecution','mcpToolCall','dynamicToolCall','fileChange','webSearch')",
                      (session, turn['turn_id']))
    last_action = observed_time(recent['at'], milliseconds=True) if recent is not None else None
    if last_action is None or last_action < started or last_action > now:
        last_action = started
    evidence['last_activity_at'] = formatted(last_action)
    if now - last_action <= RECENT_ACTIVITY:
        return {**result, 'status': 'running', 'observed_at': formatted(last_action),
                'source': CODEX_TURNS + ' 与 thread_items', 'evidence': evidence,
                'details': '当前轮次仍开放且有 45 秒内的宿主开始或工具事件'}
    return {**unknown(CODEX_TURNS, '宿主保留未结束轮次，近期活动待核', observed_at=last_action),
            **result, 'evidence': evidence}


def workbuddy_event(participant, session, now):
    """A bound host PreToolUse establishes activity at its timestamp; Stop may only be a request."""
    event = participant.get('signal')
    if (not isinstance(event, dict) or event.get('agent') != 'workbuddy' or event.get('session') != session
            or event.get('host') not in ('cli', 'ide')):
        return None
    stamp = event.get('at')
    try:
        seen = datetime.fromisoformat(stamp) if isinstance(stamp, str) else None
    except ValueError:
        return None
    if seen is None or seen.tzinfo is None or seen > now:
        return None
    seen = seen.astimezone(timezone.utc)
    name = event.get('event')
    if name not in ('PreToolUse', 'PostToolUse', 'UserPromptSubmit', 'Stop'):
        return None
    event_id = display(event.get('event_id'), 160)
    evidence = {'session': session, 'host_event': name, 'hook_host': event['host'], 'event_id': event_id}
    if name in ('PreToolUse', 'PostToolUse') and now - seen <= RECENT_ACTIVITY:
        return {'status': 'recent_activity', 'observed_at': formatted(seen), 'source': WB_HOOK,
                'evidence': evidence, 'details': '45 秒内观测到该窗口的宿主工具事件，执行轮次是否仍在继续待核'}
    return {'status': 'unknown', 'observed_at': formatted(seen), 'source': WB_HOOK,
            'evidence': evidence, 'details': '已记录最近宿主事件，当前窗口运行状态待核'}


def read_workbuddy(root, session, participant, now):
    row, failure = query(root, 'workbuddy.db',
                         'SELECT custom_title,CASE WHEN length(title)<=160 AND instr(title,char(10))=0 '
                         'AND instr(title,char(13))=0 THEN title END AS title,cwd,status,mode,model,source_mode,thought_level,'
                         'last_activity_at,updated_at FROM sessions WHERE id=? AND deleted_at IS NULL '
                         "AND transport='local'", (session,))
    if failure:
        return unknown(WB_STATE, failure)
    if not scope_matches(row, participant):
        return unknown(WB_STATE, '宿主会话与登记工作区不匹配')
    last_action = observed_time(row['last_activity_at'], milliseconds=True)
    last_action = last_action if last_action is not None and last_action <= now else None
    # WorkBuddy Craft titles are in the session index. Process heartbeats and `active` are not turn evidence.
    result = {'title': display(row['custom_title'] or row['title']), 'model': display(row['model']),
              'reasoning_effort': display(row['thought_level']),
              'window_kind': display(row['mode'] or row['source_mode']), 'host_workspace': row['cwd'],
              'recorded_at': formatted(observed_time(row['updated_at'], milliseconds=True)),
              'source': WB_STATE, 'observed_at': formatted(last_action),
              'evidence': {'session': session, 'host_status': display(row['status']),
                           'last_activity_at': formatted(last_action)}}
    if row['status'] == 'archived':
        return {**result, 'status': 'archived', 'details': '宿主会话已归档'}
    if row['status'] == 'completed':
        return {**result, 'status': 'idle', 'details': '宿主记录该会话已结束'}
    latest = workbuddy_event(participant, session, now)
    if latest and (last_action is None or latest['observed_at'] >= formatted(last_action)):
        return {**result, **latest, 'window_source': WB_STATE}
    return {**result, 'status': 'unknown', 'details': '宿主会话索引已匹配，当前执行轮次状态待核'}


def observe(participants, *, codex_home=None, workbuddy_home=None, now=None):
    """Return host observations keyed by (agent, session), limited to supplied task participants."""
    now = now or datetime.now(timezone.utc)
    home = Path.home()
    readers = {'codex': (codex_home or os.environ.get('CODEX_HOME') or home / '.codex', read_codex),
               'workbuddy': (workbuddy_home or os.environ.get('WORKBUDDY_HOME') or home / '.workbuddy', read_workbuddy)}
    roots = {}
    for agent, (path, _reader) in readers.items():
        try:
            roots[agent] = normalized(os.fspath(path))
        except (OSError, RuntimeError, ValueError):
            continue
    results = {}
    conflicts = set()
    for participant in participants:
        agent, session = participant.get('agent'), participant.get('session')
        if not isinstance(agent, str) or not isinstance(session, str):
            continue
        identity = agent, session
        if identity in conflicts:
            continue
        if agent not in readers:
            results[identity] = unknown(None, '该宿主尚未配置窗口状态接口')
        elif not SESSION_ID.fullmatch(session):
            results[identity] = unknown(None, '登记值缺可关联的宿主会话 ID')
        elif agent not in roots:
            results[identity] = unknown(None, '宿主数据目录不可用')
        else:
            reader = readers[agent][1]
            value = reader(roots[agent], session, participant, now)
            # The same window can appear in several tasks. Conflicting registrations must not prove scope.
            prior = results.get(identity)
            ambiguous = prior is not None and prior.get('host_workspace') != value.get('host_workspace')
            if ambiguous:
                conflicts.add(identity)
                results[identity] = unknown(None, '会话对应多个不一致的工作区')
            else:
                results[identity] = value
    return results
