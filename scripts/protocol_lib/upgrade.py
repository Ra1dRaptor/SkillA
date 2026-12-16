"""Upgrade a skill without leaving discoverable backups. The installation record is external."""
import os
import re
import shutil
import time
import tempfile
import uuid
from pathlib import Path

from . import state

NAME = 'engineering-research-protocol'
MARKERS = {'skill.md', 'version', 'rules.lock.json'}


def store_root(dst):
    return dst.parent.parent if dst.parent.name.casefold() == 'skills' else dst.parent


def record_path(dst):
    return store_root(dst) / 'skill-installations' / (dst.name + '.json')


def legacy_dirs(dst):
    if dst.name != NAME:
        return []
    pattern = re.compile(r'\.(?:old|stage)-' + re.escape(NAME) + r'-\d{8}-\d{6}(?:-[0-9a-f]+)?')
    return [p for p in dst.parent.iterdir() if p.is_dir() and pattern.fullmatch(p.name)
            and (p / 'SKILL.md').is_file()]


def files(root):
    if root.is_symlink() or getattr(root, 'is_junction', lambda: False)():
        raise ValueError('请核对安装目录链接的实际归属')
    result = {}
    for p in sorted(root.rglob('*')):
        if p.is_symlink() or getattr(p, 'is_junction', lambda: False)() or not p.resolve().is_relative_to(root.resolve()):
            raise ValueError('备份目录含外部引用，需核实来源')
        if p.is_file():
            result[p.relative_to(root).as_posix()] = state.file_sha(p)
    return result


def managed(root):
    manifest = root / 'MANIFEST.json'
    if manifest.is_file():
        entries = state.read_json(manifest)['files']
        result = {e['path']: e['sha256'] for e in entries}
        if len(result) != len(entries) or not result:
            raise ValueError('发行清单有重复路径或内容为空')
        for name, digest in result.items():
            state.runtime_file(root,name)
            if not re.fullmatch('[a-f0-9]{64}',digest):
                raise ValueError('受管文件摘要无效 '+name)
        result['MANIFEST.json'] = state.file_sha(manifest)
        return result
    import rule_lock
    return {rel.as_posix(): state.file_sha(root / rel) for rel in rule_lock.iter_files(root)}


def record_baseline(src, dst):
    value = {'schema': 1, 'destination': str(dst.resolve()), 'version': (src/'VERSION').read_text('utf-8').splitlines()[0],
             'files': managed(src)}
    path = record_path(dst)
    data = state.canonical(value)
    if not path.exists() or path.read_bytes() != data:
        state.atomic_file(path, data)


def previous(dst):
    prior = record_path(dst)
    if prior.is_file():
        record = state.read_json(prior)
        if Path(record['destination']).resolve() != dst.resolve():
            raise ValueError('上次受管记录属于另一安装路径')
        return record['files'], 'install-record'
    if (dst/'MANIFEST.json').is_file():
        try:
            # A legacy manifest has no independent hash for itself.
            baseline = managed(dst)
            baseline.pop('MANIFEST.json')
            return baseline, 'previous-manifest'
        except (KeyError, TypeError, ValueError):
            pass
    return {}, 'unknown'


def snapshot(root, backup, current, previous_files, source, upstream):
    # A digest names each payload. Original paths are only data in the recovery index.
    backup.mkdir(parents=True, exist_ok=False)
    objects = backup / 'objects'
    objects.mkdir()
    for name, digest in current.items():
        target = objects / digest
        if not target.exists():
            shutil.copyfile(root / name, target)
        if state.file_sha(target) != digest:
            raise ValueError('备份期间原件变化 '+name)
    local = sorted(k for k, v in previous_files.items() if current.get(k) != v)
    updated = sorted(k for k in previous_files.keys() | upstream.keys()
                     if previous_files.get(k) != upstream.get(k)) if previous_files else []
    report = {'baseline': source, 'files': current, 'local_changes': local, 'upstream_changes': updated,
              'unknown_baseline': source == 'unknown', 'original': root.name}
    state.atomic_file(backup / 'index.json', state.canonical(report))
    return report


def restore(backup, dest):
    if dest.exists() or any(part.casefold() == 'skills' for part in dest.parts):
        raise ValueError('还原目录须全新且在扫描目录外')
    data = state.read_json(backup/'index.json')['files']
    for rel, digest in data.items():
        state.runtime_file(dest, rel)
        if not re.fullmatch('[a-f0-9]{64}',digest) or state.file_sha(backup/'objects'/digest) != digest:
            raise ValueError('恢复对象有误 '+rel)
    dest.mkdir(parents=True)
    for rel,digest in data.items():
        path = dest/rel
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(backup/'objects'/digest, path)
    if files(dest) != data:
        raise ValueError('还原目录校验失败')
    print('恢复文件及摘要已核对',len(data))
    return 0


def workspace(dst):
    return store_root(dst) / 'skill-installations' / (dst.name + '.transaction')


def recover(dst):
    tx = workspace(dst)
    flag = tx / 'journal.json'
    if not tx.exists():
        return
    expected_parent=store_root(dst).resolve()/'skill-installations'
    if tx.is_symlink() or tx.resolve() != expected_parent/tx.name:
        raise ValueError('需核实事务恢复位置')
    if not flag.exists():
        raise ValueError('未识别的暂存目录，需核实归属 '+str(tx))
    info = state.read_json(flag)
    if info['destination'] != str(dst.resolve()):
        raise ValueError('恢复记录与当前目标不一致')
    if not info['committed']:
        for position,name in enumerate(info['originals']):
            if Path(name).name != name or name in ('.','..'):
                raise ValueError('还原路径错误')
            original = tx / 'originals' / str(position)
            target = dst.parent / name
            if original.exists():
                if target.exists():
                    if name != dst.name:
                        raise ValueError('并发产生新目录，需核对 '+name)
                    target.rename(tx/'uncommitted')
                original.rename(target)
        if dst.name not in info['originals'] and info.get('publishing') and dst.exists() and not (tx/'stage').exists():
            dst.rename(tx/'uncommitted')
        if info.get('prior_record'):
            state.atomic_file(record_path(dst),(tx/'prior-record').read_bytes())
        elif info.get('publishing'):
            record_path(dst).unlink(missing_ok=True)
    shutil.rmtree(tx)


def replace(src, dst, copy_skill, check_dir):
    dst.parent.mkdir(parents=True, exist_ok=True)
    recover(dst)
    upstream = managed(src)
    baseline, origin = previous(dst)
    old = files(dst) if dst.exists() else {}
    originals = ([dst] if dst.exists() else []) + legacy_dirs(dst)
    operation = time.strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:12]
    backups = store_root(dst)/'skill-backups'
    tx = workspace(dst)
    scan=dst.parent.resolve() if dst.parent.name.casefold()=='skills' else dst.resolve()
    if any(x.is_symlink() or x.resolve().is_relative_to(scan) for x in (tx,backups)):
        raise ValueError('备份与目标位置重叠')
    tx.parent.mkdir(parents=True,exist_ok=True)
    prior = record_path(dst)
    info = {'destination': str(dst.resolve()), 'committed': False, 'originals': [p.name for p in originals],
            'prior_record': prior.is_file()}
    with tempfile.TemporaryDirectory(prefix='.prepare-',dir=tx.parent) as temp:
        stage_record=Path(temp)/'journal'
        stage_record.mkdir()
        if prior.is_file():
            shutil.copyfile(prior,stage_record/'prior-record')
        state.atomic_file(stage_record/'journal.json',state.canonical(info))
        stage_record.rename(tx)
    try:
        stage = tx/'stage'
        copy_skill(src,stage)
        preserved = []
        import rule_lock
        rule_surface={p.as_posix() for p in rule_lock.iter_files(dst)} if old else set()
        external_only=[]
        for name in old:
            rel = Path(name)
            if name in upstream or name in baseline or name == 'PRESERVED.json':
                continue
            if rel.parts[0] in {'.local-changes','__pycache__','.git'} or rel.name.casefold() in MARKERS:
                continue
            if name == 'MANIFEST.json' or (stage/rel).exists():
                continue
            if name in rule_surface:
                external_only.append(name)
                continue
            target = stage/rel
            target.parent.mkdir(parents=True,exist_ok=True)
            shutil.copy2(dst/rel,target)
            preserved.append(name)
        if preserved or external_only:
            state.atomic_file(stage/'PRESERVED.json',state.canonical({'preserved':preserved,'count':len(preserved),
                'external_only':external_only,'backup':str(backups/(dst.name+'-'+operation))}))
        staged,reason,_ = check_dir(src,stage)
        if not staged:
            raise ValueError('暂存核对失败 '+reason)
        (tx/'originals').mkdir()
        summary = {'local_changes':[], 'upstream_changes':[]}
        for position,root in enumerate(originals):
            current = old if root == dst else files(root)
            leaf = dst.name if root == dst else f'legacy-{position}'
            target = backups / (leaf + '-' + operation)
            report = snapshot(root,target,current,baseline if root == dst else {},origin if root == dst else 'legacy-backup',upstream)
            if root == dst:
                summary = report
            if files(root) != current:
                raise ValueError('升级期间文件已变化，请复核后重试')
            root.rename(tx/'originals'/str(position))
        info['publishing'] = True
        state.atomic_file(tx/'journal.json',state.canonical(info))
        stage.rename(dst)
        passed,reason,_ = check_dir(src,dst)
        if not passed:
            raise ValueError('目标回读失败 '+reason)
        record_baseline(src,dst)
        info['committed'] = True
        state.atomic_file(tx/'journal.json',state.canonical(info))
        local = str(len(summary['local_changes'])) if origin != 'unknown' else '未知（缺上版基线）'
        label = '首次安装' if not originals else f'本地改动 {local}，上游变更 {len(summary["upstream_changes"])}，备份 {backups}'
        return True, '已安装并回读 '+(src/'VERSION').read_text('utf-8').splitlines()[0]+'，'+label
    finally:
        recover(dst)
