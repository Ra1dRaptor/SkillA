"""Record reversible workbench task disposition alongside the existing archive."""
import re

from dispatch_guard import local
from . import state

FILE = 'TASK_LIFECYCLE.json'


def history(base):
    path = state.native_path(base / local(base, FILE))
    if not path.is_file():
        return []
    document = state.read_json(path)
    events = document['events']
    if document['schema'] != 1 or not isinstance(events, list):
        raise ValueError('任务作废记录格式无效')
    return events


def view(head, events):
    latest = events[-1] if events else None
    return {'voided': bool(latest and latest['action'] == 'void'),
            'etag': state.sha(state.canonical([head, latest])), 'latest': latest}


def require_open(base):
    events = history(base)
    if events and events[-1]['action'] == 'void':
        raise ValueError('任务已作废，恢复后可继续接力')


def change(base, head, request):
    """Apply under the same task lock used by relay writes."""
    events = history(base)
    current = view(head, events)
    action = request['action']
    etag = request['etag']
    identifier = request['event_id']
    note = request.get('note', '')
    if (action not in ('void', 'restore') or not isinstance(identifier, str)
            or not re.fullmatch('[a-zA-Z0-9_-]{1,80}', identifier)
            or not isinstance(note, str) or len(note) > 1000):
        raise ValueError('请提交有效的任务操作，说明限 1000 字')
    record = {'action': action, 'event_id': identifier, 'etag': etag, 'note': note.strip()}
    repeated = next((event for event in reversed(events) if event['event_id'] == identifier), None)
    if repeated:
        if repeated == current['latest'] and all(repeated[key] == value for key, value in record.items()):
            return current
        raise ValueError('操作编号已使用，请刷新后再提交')
    if etag != current['etag']:
        raise ValueError('任务状态已更新，请刷新后重试')
    if (action == 'void') == current['voided']:
        raise ValueError('任务已处于目标状态，请刷新')
    record.update(at=state.stamp(), ticket=head['ticket'] if head else None)
    events.append(record)
    state.atomic_file(base / FILE, state.canonical({'schema': 1, 'events': events}) + b'\n')
    return view(head, events)
