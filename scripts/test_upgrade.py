"""Exercise data-preserving, discoverable, retryable upgrades against temporary targets."""
import argparse
import json
import shutil
import tempfile
from pathlib import Path
from unittest.mock import patch

import install
from protocol_lib import state, upgrade


def check():
    outcomes = []
    def expect(label, actual):
        outcomes.append({'name':label,'pass':bool(actual)})
        if not actual:
            raise AssertionError(label)
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        src = root/'source'
        dst = root/'host/skills'/install.SKILL_NAME
        (src/'templates').mkdir(parents=True)
        (src/'references').mkdir()
        (src/'VERSION').write_text('3.7.0\n',encoding='utf-8')
        (src/'SKILL.md').write_text('v3.7.0',encoding='utf-8')
        (src/'templates/AGENTS.block.md').write_text('old',encoding='utf-8')
        (src/'references/old.md').write_text('retired',encoding='utf-8')
        expect('install-previous-record',install.install_dir(src,dst,False)[0] and upgrade.record_path(dst).is_file())
        (dst/'personal').mkdir()
        (dst/'personal/PROFILE-LOCAL.md').write_bytes(b'private\r\n\x00')
        (dst/'.local-changes').mkdir()
        (dst/'.local-changes/SKILL.md').write_text('older',encoding='utf-8')
        sibling=dst.parent/('.old-'+dst.name+'-20261210-175558-89b9fc9fc1')
        sibling.mkdir()
        (sibling/'SKILL.md').write_bytes(b'legacy')
        original=upgrade.files(dst)
        (src/'VERSION').write_text('3.8.0\n',encoding='utf-8')
        (src/'SKILL.md').write_text('v3.8.0',encoding='utf-8')
        (src/'templates/AGENTS.block.md').write_text('new',encoding='utf-8')
        (src/'references/old.md').rename(src/'references/new.md')
        ok,why=install.install_dir(src,dst,False)
        expect('P1-one-entry',ok and list(dst.parent.rglob('SKILL.md'))==[dst/'SKILL.md'] and install.version_of(dst)=='3.8.0')
        backups=upgrade.store_root(dst)/'skill-backups'
        expect('P1-no-markers',not any(p.name.casefold() in upgrade.MARKERS for p in backups.rglob('*')))
        expect('P1-sibling-migrated',len(list(backups.glob('*/index.json')))==2 and not sibling.exists())
        index=next(backups.glob('engineering-*/index.json'))
        report=state.read_json(index)
        expect('P3-upstream-zero-local',report['local_changes']==[] and len(report['upstream_changes'])>=3)
        expect('P3-preserve-local', (dst/'personal/PROFILE-LOCAL.md').read_bytes()==b'private\r\n\x00' and not (dst/'references/old.md').exists())
        upgrade.restore(index.parent,root/'restored')
        expect('P1-byte-restore',upgrade.files(root/'restored')==original)
        (dst/'SKILL.md').write_text('user changed',encoding='utf-8')
        (dst/'references/new.md').unlink()
        ok,why=install.install_dir(src,dst,False)
        changed=[state.read_json(p)['local_changes'] for p in backups.glob('engineering-*/index.json')]
        expect('P3-changed-and-deleted',ok and sorted(['SKILL.md','references/new.md']) in changed)
        before=upgrade.files(dst)
        real=install.check_dir
        def fail_after_switch(source,dest):
            if dest==dst:
                return False,'injected readback fault',1
            return real(source,dest)
        with patch.object(install,'check_dir',side_effect=fail_after_switch):
            ok,_=install.install_dir(src,dst,False)
        expect('P1-readback-rollback',not ok and upgrade.files(dst)==before and not upgrade.workspace(dst).exists())
        prior=upgrade.record_path(dst)
        prior.rename(root/'saved-record')
        (dst/'SKILL.md').write_text('legacy',encoding='utf-8')
        ok,why=install.install_dir(src,dst,False)
        expect('P3-no-baseline',ok and '未知' in why)
        expect('P3-retry-ok',install.check_dir(src,dst)[0] and prior.is_file())
    return outcomes


if __name__=='__main__':
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--self-test',action='store_true')
    cli.parse_args()
    results=check()
    print('[PASS]',len(results),'installation assertions',json.dumps(results,ensure_ascii=False))
