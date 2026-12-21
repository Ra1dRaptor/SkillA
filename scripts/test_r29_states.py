"""r29 V-02 six ledger-derived concurrency states, CLI parity and pending-dispatch regression."""
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from protocol_lib import state
import dispatch_guard


def self_test():
    script = Path(__file__).with_name('dispatch_guard.py').resolve()
    labels = {
        'DECIDED_PENDING_DISPATCH': '\u5df2\u5224\u5b9a\u5f85\u6d3e\u9063',
        'DISPATCHED_RUNNING': '\u5df2\u6d3e\u9063\u6216\u8fd0\u884c\u4e2d',
        'AWAITING_REPORTS': '\u7b49\u5f85\u5b50 Agent \u56de\u62a5',
        'AWAITING_PARENT_REVIEW': '\u7b49\u5f85\u7236\u7ea7\u590d\u6838',
        'REVIEWED_RECLAIMED': '\u5df2\u590d\u6838\u56de\u6536',
        'WITHDRAWN': '\u5df2\u64a4\u56de',
    }
    checks = []

    def check(name, ok, detail=''):
        checks.append(bool(ok))
        print('[PASS]' if ok else '[FAIL]', name, detail)

    with tempfile.TemporaryDirectory(prefix='r29-state-') as tmp:
        base = Path(tmp).resolve()

        def fresh(name):
            root = base / name
            root.mkdir()
            (root / 'price.csv').write_bytes(b'price,days\n37,8\n')
            state.atomic_file(root / 'TASK_FLOW.json', state.canonical({'task_id': 'demo'}))
            (root / 'PENDING.md').write_text(
                '- [ ] a 目标a\n  - 验收判据：A exact\n  - 依赖：无\n  - 写集：out/a.md\n'
                '- [ ] b 目标b\n  - 验收判据：B exact\n  - 依赖：无\n  - 写集：out/b.md\n',
                encoding='utf-8')
            items = [{'id': 'a', 'criterion': 'A exact', 'writes': ['out/a.md'], 'depends_on': []},
                     {'id': 'b', 'criterion': 'B exact', 'writes': ['out/b.md'], 'depends_on': []}]
            dispatch_guard.update(root, 'decide', {
                'task_id': 'demo', 'wave_id': 'w', 'items': items,
                'host': {'platform': 'fixture-host', 'subagent_tool': 'Agent', 'available': True,
                         'max_slots': 4, 'evidence': ['host tool list']},
                'model': {'name': 'fixture-model', 'tier': 'fixture-tier', 'evidence': ['record'], 'verify': ''},
                'authorization': {'parallel': True, 'source': 'fixture', 'evidence': ['prompt']},
                'decision': 'parallel', 'evidence': ['price.csv']})
            return root

        def plan(root):
            dispatch_guard.update(root, 'plan', {
                'task_id': 'demo', 'wave_id': 'w', 'parent': 'owner', 'sources': ['price.csv'],
                'branches': [
                    {'id': 'a', 'question': 'QA', 'criterion': 'A exact', 'writes': ['out/a.md']},
                    {'id': 'b', 'question': 'QB', 'criterion': 'B exact', 'writes': ['out/b.md']}]})

        def report(root, bid):
            rel = '_work/w/%s/out/%s.md' % (bid, bid)
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_bytes(b'ok-' + bid.encode())
            dispatch_guard.update(root, 'report', {
                'task_id': 'demo', 'wave_id': 'w', 'branch_id': bid,
                'conclusion': bid + ' done', 'met': True, 'evidence': ['price.csv']})

        def verify(root, code):
            view = dispatch_guard.concurrency_view(root)
            cli = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(script), '--root', str(root), '--status'],
                                 capture_output=True, encoding='utf-8', timeout=30)
            cli_view = json.loads(cli.stdout).get('concurrency', {})
            check(code + '-api', view.get('state_code') == code and view.get('state_label') == labels[code],
                  str(view.get('state_code')) + ' / ' + str(view.get('state_label')))
            check(code + '-cli-parity', cli_view == view, 'CLI concurrency view equals API view')
            nxt = view.get('next') or ''
            if code == 'DECIDED_PENDING_DISPATCH':
                check('PENDING-label-is-not-reclaimed', labels[code] in nxt and '\u5df2\u590d\u6838' not in nxt
                      and '\u5df2\u56de\u6536' not in nxt and '\u5df2\u5b8c\u6210' not in nxt, nxt)
            return view

        verify(fresh('s1'), 'DECIDED_PENDING_DISPATCH')
        r2 = fresh('s2'); plan(r2); verify(r2, 'DISPATCHED_RUNNING')
        r3 = fresh('s3'); plan(r3); report(r3, 'a'); verify(r3, 'AWAITING_REPORTS')
        r4 = fresh('s4'); plan(r4); report(r4, 'a'); report(r4, 'b'); verify(r4, 'AWAITING_PARENT_REVIEW')
        r5 = fresh('s5'); plan(r5); report(r5, 'a'); report(r5, 'b')
        dispatch_guard.update(r5, 'review', {
            'task_id': 'demo', 'wave_id': 'w', 'parent': 'owner', 'decision': 'accept',
            'note': 'parent verified both', 'originals': ['price.csv'],
            'checks': {'a': 'A exact', 'b': 'B exact'}})
        verify(r5, 'REVIEWED_RECLAIMED')
        r6 = fresh('s6'); plan(r6)
        dispatch_guard.update(r6, 'review', {
            'task_id': 'demo', 'wave_id': 'w', 'parent': 'owner', 'decision': 'withdraw',
            'note': 'host stopped before work', 'host_event': 'host-stop-1'})
        verify(r6, 'WITHDRAWN')
    total = len(checks)
    passed = sum(checks)
    print('R29-state %d/%d' % (passed, total))
    return 0 if passed == total else 1


if __name__ == '__main__':
    sys.exit(self_test())
