"""Workspace-level hook wrapper for WorkBuddy Craft.

The project hooks in ``<root>/.codebuddy/settings.json`` only fire when the host starts in
the project root. WorkBuddy Craft users open a workspace folder (for example
``...\\SkillA``) and work inside subdirectories. This wrapper is installed as a
*different* command so it never collides with the project's own ``task_guard`` hook:
it reads the same stdin event, routes a write by its absolute/relative target to the nearest
sub-project even when the event ``cwd`` is the parent workspace, and forwards the complete event to
that project's ``task_guard.py --hook`` (same dispatch gate as the project-root entry).

Usage:
    python -B -X utf8 scripts/hooks.py --cli            # print the JSON hooks block
    python -B -X utf8 scripts/hooks.py --print-wb-hook  # project root variant (task_guard)
"""
import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
from protocol_lib import state  # noqa: E402

# running from inside a protocol project: never treat the release's own scripts/.. as a task
_SELF_PROJECT = HERE.parent if (HERE.parent / 'SKILL.md').is_file() and (HERE.parent / 'VERSION').is_file() else None


def _is_project(folder):
    """Recognise a project by valid TASK_FLOW/PENDING state, never by folder name == task_id.

    Continuation work copies (directory name r00NN-*), renamed folders and parent workspaces all
    route to the same complete task_guard hook for the project that owns the written target.
    """
    if not ((folder / 'TASK_FLOW.json').is_file() and (folder / 'PENDING.md').is_file()):
        return False
    try:
        data = json.loads((folder / 'TASK_FLOW.json').read_text('utf-8-sig'))
    except Exception:
        return False
    return (isinstance(data, dict) and isinstance(data.get('task_id'), str) and bool(data['task_id'].strip())
            and data.get('mode', 'full') == 'full')


def nearest_project(path):
    """Project directory for a workspace or file path, identified by its task state files."""
    if path is None:
        return None
    target = Path(path).resolve()
    start = target if target.is_dir() else target.parent
    for folder in [start, *start.parents]:
        if _is_project(folder):
            return folder
    return None


def triage_decision(folder, event):
    """Return a PreToolUse deny dict when every open item needs triage, else None."""
    if folder is None:
        return None
    scripts = Path(__file__).resolve().parent
    for extra in (str(scripts), str(folder)):
        if extra not in sys.path:
            sys.path.insert(0, extra)
    try:
        from check_pending import parse_items
        from protocol_lib import intake
        plan = state.read_json(folder / 'TASK_FLOW.json')
        open_ids = {r['id'] for r in parse_items((folder / 'PENDING.md').read_text('utf-8-sig')) if not r['done']}
        triage = set(intake.unresolved_triage(folder, plan, open_ids))
        if triage and open_ids <= triage:
            message = ('待分流输入 ' + '、'.join(sorted(triage)) + ' 先核语境与已有原件；确认后在同一输入事件用 '
                       'task_guard.py --plan-for 转为可执行待办，再写入业务文件。')
            return {'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
                                           'permissionDecisionReason': message}}
    except (OSError, ValueError, TypeError, KeyError, ImportError):
        return None
    return None


def hook_command(host='ide'):
    scripts = Path(__file__).resolve().parent
    cmd = [Path(sys.executable).resolve().as_posix(), '-B', '-X', 'utf8', (scripts / 'hooks.py').as_posix(), '--hook', '--hook-host', host]
    if os.name == 'nt' and host == 'ide':
        return subprocess.list2cmdline(cmd)
    import shlex
    return shlex.join(cmd)


def hooks_block(host='ide'):
    names = ('UserPromptSubmit', 'Stop', 'PreToolUse')
    hooks = {n: [{'hooks': [{'type': 'command', 'command': hook_command(host)}]}] for n in names}
    hooks['PreToolUse'][0]['matcher'] = '^(Write|Edit|MultiEdit|NotebookEdit|NotebookWrite|Task|Agent|write_to_file|replace_in_file|task)$'
    return {'hooks': hooks}


def _event_root(event):
    cwd = event.get('cwd') or os.getcwd()
    path = Path(cwd)
    if not path.is_absolute():
        path = Path(os.getcwd()) / path
    return path.resolve()


def _event_destination(event, cwd_root):
    inputs = event.get('tool_input') if isinstance(event.get('tool_input'), dict) else {}
    for name in ('file_path', 'path', 'notebook_path'):
        value = inputs.get(name)
        if isinstance(value, str) and value:
            target = Path(value)
            return (target.resolve() if target.is_absolute() else (cwd_root / target).resolve()), name
    return None, None


def _forward_guard(root, event, host):
    """Run the same complete project task_guard hook used by the project-root entry."""
    guard = Path(__file__).resolve().parent / 'task_guard.py'
    proc = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(guard), '--root', str(root), '--hook',
                           '--hook-host', host], input=json.dumps(event), capture_output=True, text=True,
                          encoding='utf-8')
    out = proc.stdout.strip()
    if proc.returncode == 2:
        sys.stderr.write(proc.stderr or '')
        print(out)
        return 2
    if out:
        print(out)
        return 0
    print(json.dumps({'continue': True}))
    return 0


def handle(event, host='ide'):
    """Process one host hook event; route writes by target project, not only by event cwd."""
    cwd_root = _event_root(event)
    name = event.get('hook_event_name')
    if name == 'PreToolUse':
        resolved, key_name = _event_destination(event, cwd_root)
        if resolved is not None:
            folder = nearest_project(resolved)
            if folder is not None and folder != cwd_root:
                forwarded = dict(event)
                forwarded['cwd'] = str(folder)
                inputs = dict(event.get('tool_input') or {})
                inputs[key_name] = str(resolved)
                forwarded['tool_input'] = inputs
                return _forward_guard(folder, forwarded, host)
    folder = nearest_project(cwd_root)
    if name == 'Stop':
        # Always forward Stop (including subdirectory cwd or non-project workspace cwd) so
        # task_guard's stop_handoff_precheck can catch relay-outgoing / generic handoff gaps.
        target_root = folder if folder is not None else cwd_root
        return _forward_guard(target_root, event, host)
    if folder is not None and folder == cwd_root:
        return _forward_guard(folder, event, host)
    print(json.dumps({'continue': True}))
    return 0

def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--cli', action='store_true', help='print hooks JSON block to paste into project .codebuddy/settings.json')
    cli.add_argument('--hook-host', choices=('cli', 'ide'), default='ide')
    cli.add_argument('--hook', action='store_true', help='run as a host hook reading one event from stdin')
    cli.add_argument('--erp-hook', action='store_true', help='标记由严谨研发协议全局安装的 hook 项（仅作安装器识别标识）')
    cli.add_argument('--print-wb-hook', action='store_true')
    args = cli.parse_args(argv)
    if args.print_wb_hook or args.cli:
        print(json.dumps(hooks_block(args.hook_host), ensure_ascii=False, indent=2))
        return 0
    if args.hook:
        try:
            event = json.load(sys.stdin)
        except ValueError:
            event = {}
        return handle(event if isinstance(event, dict) else {}, args.hook_host)
    cli.print_help()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
