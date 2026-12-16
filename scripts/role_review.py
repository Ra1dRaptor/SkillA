"""Summarize role fit from existing, independently resolved project work."""

import argparse
import json
import math
import statistics
import tempfile
from collections import defaultdict
from fractions import Fraction
from pathlib import Path

from protocol_lib import state


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def roles(value):
    if not isinstance(value, list) or len(value) != 2 or not all(map(nonempty, value)) or value[0] == value[1]:
        raise ValueError('角色须给出两个不同的生产、审核配置 ID')
    return tuple(value)


def proof(root, reference):
    path = state.runtime_file(root, reference['path'])
    digest = reference['sha256']
    if not path.is_file() or not path.stat().st_size or state.file_sha(path) != digest:
        raise ValueError('记录缺实体或与所登记字节不符')
    return path, digest


def observation(root, row, scope):
    if row.get('purpose') != 'delivery' or row['scope'] != scope:
        raise ValueError('只纳入既有交付，且领域、风险、复杂度、验收和时间口径须一致')
    pair = roles([row['producer'], row['reviewer']])
    if not nonempty(row['resolved_by']) or row['resolved_by'] in pair:
        raise ValueError('裁决须来自已有的客观检查或独立接收证据')
    if not all(map(nonempty, (row['task_id'], row['revision']))):
        raise ValueError('缺任务及修订号')
    if row['first_acceptance'] not in ('PASS', 'REJECT'):
        raise ValueError('本次成品验收仍待核对')
    if any(type(row[k]) is not int or row[k] < 0 for k in ('critical_found', 'critical_missed', 'false_findings')):
        raise ValueError('缺经裁决的发现、漏检或误报数')
    seconds = row.get('seconds')
    if seconds is not None and (type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds <= 0):
        raise ValueError('耗时填实际度量或留空')
    evidence = (proof(root, row['acceptance_record']), proof(root, row['review_record']))
    if evidence[0][1] == evidence[1][1]:
        raise ValueError('成品验收与审核意见需要各自的证据')
    return pair, evidence


def summarize(rows):
    # Count one production verdict per original task. Count critical errors conservatively across its revisions.
    tasks = list(rows.values())
    passes = sum(all(row['first_acceptance'] == 'PASS' for row in revisions) for revisions in tasks)
    misses = sum(max(row['critical_missed'] for row in revisions) for revisions in tasks)
    known = sum(any(row['critical_found'] or row['critical_missed'] for row in revisions) for revisions in tasks)
    false = sum(max(row['false_findings'] for row in revisions) for revisions in tasks)
    durations = [revisions[0].get('seconds') if len(revisions) == 1 else None for revisions in tasks]
    return {'tasks': len(tasks), 'passed_first_acceptance': passes, 'audit_opportunities': known,
            'critical_misses': misses, 'false_findings': false,
            'median_seconds': statistics.median(durations) if all(t is not None for t in durations) else None}


def preferable(candidate, current):
    pairs = [(Fraction(candidate['passed_first_acceptance'], candidate['tasks']),
              Fraction(current['passed_first_acceptance'], current['tasks'])),
             (-Fraction(candidate['false_findings'], candidate['tasks']),
              -Fraction(current['false_findings'], current['tasks']))]
    if any(new < old for new, old in pairs):
        return False
    if current['critical_misses'] or any(new > old for new, old in pairs):
        return True
    new, old = candidate['median_seconds'], current['median_seconds']
    return new is not None and old is not None and new < old


def evaluate(path):
    path = path.resolve()
    plan = state.read_json(path)
    scope = plan['scope']
    if not isinstance(scope, dict) or not all(nonempty(scope.get(k)) for k in ('domain', 'risk', 'difficulty', 'rubric', 'timing_basis')):
        raise ValueError('缺可比业务口径')
    current = roles(plan['current'])
    if not isinstance(plan['runs'], list):
        raise ValueError('runs 须为已有交付记录数组')
    runs = defaultdict(lambda: defaultdict(list))
    seen_proof, seen_run, issues = set(), set(), []
    valid_paths = set()
    for row_number, row in enumerate(plan['runs'], 1):
        try:
            pair, evidence = observation(path.parent, row, scope)
            digests = {digest for _, digest in evidence}
            identity = (pair, row['task_id'], row['revision'])
            if identity in seen_run or seen_proof.intersection(digests):
                raise ValueError('重复引用同一试次或证据')
            seen_run.add(identity)
            seen_proof.update(digests)
            valid_paths.update(p.relative_to(path.parent).as_posix() for p, _ in evidence)
            runs[pair][row['task_id']].append(row)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            issues.append({'row': row_number, 'reason': str(exc)})
    groups = {pair: summarize(tasks) for pair, tasks in runs.items()}
    baseline = groups.get(current)
    result = {'state': 'KEEP_CURRENT', 'current': list(current), 'suggested': None, 'issues': issues,
              'evidence_paths': sorted(valid_paths), 'scope': scope,
              'comparisons': [{'roles': list(pair), **group} for pair, group in sorted(groups.items())],
              'reason': '证据不足或优势尚不明确，沿用当前分工，从后续正常交付补证。'}
    if baseline and baseline['critical_misses']:
        result.update(state='REVIEW_CRITICAL_MISS', reason='已证关键漏检，复核依赖这条结论的实际工作。')
    if issues or not baseline or baseline['tasks'] < 2 or not baseline['audit_opportunities']:
        return result
    options = {pair: group for pair, group in groups.items() if pair != current and group['tasks'] >= 2
               and group['audit_opportunities'] and not group['critical_misses']
               and group['passed_first_acceptance'] and preferable(group, baseline)}
    winners = [pair for pair, group in options.items()
               if all(peer == pair or preferable(group, peer_group) for peer, peer_group in options.items())]
    if len(winners) == 1:
        result.update(state='SUGGEST_ASSIGNMENT', suggested=list(winners[0]),
                      reason='同口径的既有工作支持调整建议。保留所有权与用户实际配置。')
    return result


def self_test():
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        path = root / 'observations.json'
        scope = {'domain': 'demo', 'risk': 'medium', 'difficulty': 'normal', 'rubric': 'r1', 'timing_basis': 'same wall-time scope'}

        def item(task, producer, reviewer, **options):
            refs = {}
            for kind in ('acceptance_record', 'review_record'):
                file = root / f'{task}-{producer}-{kind}.txt'
                file.write_text(f'{task} {producer} {reviewer} {kind}', encoding='utf-8')
                refs[kind] = {'path': file.name, 'sha256': state.file_sha(file)}
            row = {'scope': scope, 'purpose': 'delivery', 'task_id': task, 'revision': '1',
                   'producer': producer, 'reviewer': reviewer, 'resolved_by': 'existing-check',
                   'first_acceptance': 'PASS', 'critical_found': 1, 'critical_missed': 0,
                   'false_findings': 0, 'seconds': 60, **refs}
            return {**row, **options}

        def assess(*rows):
            state.atomic_file(path, state.canonical({'scope': scope, 'current': ['a', 'b'], 'runs': list(rows)}))
            return evaluate(path)

        a1, a2 = item('t1', 'a', 'b', critical_missed=1, critical_found=0), item('t2', 'a', 'b')
        b1, b2 = item('t3', 'b', 'a', seconds=40), item('t4', 'b', 'a', seconds=45)
        clean = dict(a1, critical_missed=0)
        bad_proof = dict(b1, review_record={**b1['review_record'], 'sha256': '0' * 64})
        outcomes = {
            'empty': assess()['state'] == 'KEEP_CURRENT',
            'one-critical-miss': assess(a1, b1)['state'] == 'REVIEW_CRITICAL_MISS',
            'comparable-deliveries': assess(a1, a2, b1, b2)['suggested'] == ['b', 'a'],
            'duplicate-evidence': bool(assess(a1, a1, b1, b2)['issues']),
            'no-self-review': bool(assess(dict(a1, resolved_by='b'))['issues']),
            'no-extra-benchmarks': bool(assess(dict(a1, purpose='benchmark'))['issues']),
            'no-mixed-risk': bool(assess(dict(a1, scope={**scope, 'risk': 'high'}))['issues']),
            'reject-critical-miss': assess(a1, a2, dict(b1, critical_missed=1), b2)['suggested'] is None,
            'quality-first': assess(a1, a2, dict(b1, first_acceptance='REJECT'), b2)['suggested'] is None,
            'speed-at-equal-quality': assess(clean, a2, b1, b2)['suggested'] == ['b', 'a'],
            'require-timing-for-speed': assess(clean, a2, dict(b1, seconds=None), b2)['suggested'] is None,
            'absence-of-defects-is-not-audit-skill': assess(a1, a2, dict(b1, critical_found=0), dict(b2, critical_found=0))['suggested'] is None,
            'tamper': bool(assess(a1, a2, bad_proof, b2)['issues']),
        }
        failures = [name for name, passed in outcomes.items() if not passed]
        print(f'normal-work role review {len(outcomes)-len(failures)}/{len(outcomes)}, failed: {failures}')
        return int(bool(failures))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--self-test', action='store_true')
    parser.add_argument('--observations', type=Path)
    args = parser.parse_args()
    if args.self_test:
        return self_test()
    if not args.observations:
        parser.error('请给既有业务记录 --observations')
    try:
        print(json.dumps(evaluate(args.observations.resolve()), ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        print(json.dumps({'state': 'UNVERIFIABLE', 'reason': str(exc)}, ensure_ascii=False))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
