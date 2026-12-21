"""Verify registered window lookup, activity freshness and metadata scope."""
import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

import workbench_runtime as runtime

ROOT_ID = '12345678-1234-1234-1234-1234567890ab'
WB_ID = 'abcdef00-abcd-abcd-abcd-1234567890ab'
UNREGISTERED = '99999999-9999-9999-9999-1234567890ab'
PRIVATE = 'first prompt, never use this column as a title'


def create_index(path, ddl, write, entries):
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.executescript(ddl)
        connection.executemany(write, entries)


def self_test():
    total = 0

    def check(condition, label):
        nonlocal total
        if not condition:
            raise AssertionError(label)
        total += 1

    now = datetime(2026, 12, 15, 6, tzinfo=timezone.utc)
    earlier = now-timedelta(seconds=10)
    stale = now-timedelta(hours=2)
    old = int(stale.timestamp())
    seen = int(earlier.timestamp()*1000)
    with TemporaryDirectory(prefix='erp-window-') as directory:
        home = Path(directory).resolve()
        codex, workbuddy, project, unrelated = (home/value for value in ('codex','workbuddy','project','unrelated'))
        continuation = project / '.erp-handoffs' / 'first'
        for path in (codex, workbuddy, continuation, unrelated):
            path.mkdir(parents=True)
        create_index(codex/'state_5.sqlite', '''
            CREATE TABLE threads(id PRIMARY KEY,name,title,cwd,archived,model,reasoning_effort,updated_at_ms,thread_source);
        ''', 'INSERT INTO threads VALUES(?,?,?,?,?,?,?,?,?)', [
            (ROOT_ID,'Engineering review',PRIVATE,str(project),0,'test-review','max',seen,'user'),
            (UNREGISTERED,'Unrelated window',PRIVATE,str(unrelated),0,'other','low',seen,'user'),
        ])
        create_index(codex/'thread_history_1.sqlite', '''
            CREATE TABLE thread_turns(thread_id,turn_id,status,started_at,completed_at,rollout_ordinal);
            CREATE TABLE thread_items(thread_id,turn_id,item_type,completed_at_ms,started_at_ms,created_at_ms,item_json);
        ''', 'INSERT INTO thread_turns VALUES(?,?,?,?,?,?)', [(ROOT_ID,'t1','inProgress',old,None,1)])
        create_index(workbuddy/'workbuddy.db', '''
            CREATE TABLE sessions(id PRIMARY KEY,custom_title,title,cwd,status,mode,model,source_mode,thought_level,
                                  last_activity_at,updated_at,deleted_at,transport);
        ''', 'INSERT INTO sessions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)', [
            (WB_ID,'Production window','Generated title',str(project),'active','craft','flash','craft',None,
             int(stale.timestamp()*1000),seen,None,'local'),
            (UNREGISTERED,'Cloud window','Generated title',str(project),'active','craft','flash','craft',None,seen,seen,-1,'cloud'),
        ])
        codex_task = {'agent':'codex','session':ROOT_ID,'workspace':str(continuation)}
        wb_task = {'agent':'workbuddy','session':WB_ID,'workspace':str(project)}

        def observe(*participants):
            return runtime.observe(participants,codex_home=codex,workbuddy_home=workbuddy,now=now)

        active = observe(codex_task,wb_task)
        primary = active[('codex',ROOT_ID)]
        check(set(active)=={('codex',ROOT_ID),('workbuddy',WB_ID)},'unregistered windows excluded')
        check(primary['title']=='Engineering review' and PRIVATE not in str(active),'explicit title protects the first prompt')
        check(primary['status']=='unknown','stale nonterminal turn cannot claim fresh activity')
        check(active[('workbuddy',WB_ID)]['status']=='unknown','generic WorkBuddy active state is not running evidence')
        check(active[('workbuddy',WB_ID)]['title']=='Production window','actual Craft window title')
        check(observe(dict(codex_task,workspace=str(unrelated)))[('codex',ROOT_ID)]['title'] is None,
              'unmatched workspace hides host metadata')
        conflict = observe(codex_task,dict(codex_task,workspace=str(unrelated)),codex_task)
        check(conflict[('codex',ROOT_ID)]['status']=='unknown' and conflict[('codex',ROOT_ID)]['title'] is None,
              'conflicting references cannot restore a suppressed title')
        check(observe(dict(wb_task,session=UNREGISTERED))[('workbuddy',UNREGISTERED)]['title'] is None,'cloud windows excluded')
        check(observe({'agent':'dsh','session':ROOT_ID})[('dsh',ROOT_ID)]['status']=='unknown','DSH pending')
        check(observe(dict(wb_task,session='model-generated-ID'))[('workbuddy','model-generated-ID')]['title'] is None,
              'unrecognized session ID does not query the host')
        with closing(sqlite3.connect(codex/'thread_history_1.sqlite')) as db, db:
            db.execute('INSERT INTO thread_items VALUES(?,?,?,?,?,?,?)', (ROOT_ID,'t0','commandExecution',seen-1,seen-2,seen-2,PRIVATE))
            db.execute('INSERT INTO thread_items VALUES(?,?,?,?,?,?,?)', (ROOT_ID,'t1','userMessage',seen-1,seen-2,seen-2,PRIVATE))
        check(observe(codex_task)[('codex',ROOT_ID)]['status']=='unknown','other turn and user text do not indicate current execution')
        with closing(sqlite3.connect(codex/'thread_history_1.sqlite')) as db, db:
            db.execute('INSERT INTO thread_items VALUES(?,?,?,?,?,?,?)', (ROOT_ID,'t1','commandExecution',seen,seen-2,seen-2,PRIVATE))
        fresh = observe(codex_task)[('codex',ROOT_ID)]
        check(fresh['status']=='running' and fresh['observed_at']==earlier.isoformat(timespec='milliseconds'),
              'Codex request and tool timestamps are correlated')
        check(PRIVATE not in str(fresh),'tool payload never read into response')
        with closing(sqlite3.connect(codex/'thread_history_1.sqlite')) as db, db:
            db.execute('UPDATE thread_turns SET completed_at=?,status=? WHERE turn_id=?',(int(earlier.timestamp()),'completed','t1'))
        check(observe(codex_task)[('codex',ROOT_ID)]['status']=='idle','a recorded terminal supersedes recent activity')
        hook = {'agent':'workbuddy','session':WB_ID,'host':'ide','event':'PreToolUse','event_id':'host-turn',
                'at':earlier.isoformat()}
        check(observe(dict(wb_task,signal=hook))[('workbuddy',WB_ID)]['status']=='recent_activity','scoped WorkBuddy hook indicates recent tool activity')
        check(observe(dict(wb_task,signal=dict(hook,at=stale.isoformat())))[('workbuddy',WB_ID)]['status']=='unknown',
              'stale WorkBuddy hook yields unknown')
        check(observe(dict(wb_task,signal=dict(hook,event='Stop')))[('workbuddy',WB_ID)]['status']=='unknown',
              'stop hook may request continuation')
        check(observe(dict(wb_task,signal=dict(hook,session=ROOT_ID)))[('workbuddy',WB_ID)]['status']=='unknown',
              'hook from another window yields unknown')
        check(observe(dict(wb_task,signal=dict(hook,event='TurnEnd')))[('workbuddy',WB_ID)]['status']=='unknown',
              'an unconfigured terminal event cannot establish idle')
        with closing(sqlite3.connect(workbuddy/'workbuddy.db')) as db, db:
            db.execute('UPDATE sessions SET status=? WHERE id=?',('archived',WB_ID))
        check(observe(dict(wb_task,signal=hook))[('workbuddy',WB_ID)]['status']=='archived',
              'archived WorkBuddy session ignores old activity')
        with closing(sqlite3.connect(codex/'state_5.sqlite')) as db, db:
            db.execute('UPDATE threads SET name=NULL WHERE id=?',(ROOT_ID,))
        check(observe(codex_task)[('codex',ROOT_ID)]['title'] is None,'avoid deriving title from first prompt')
        with closing(sqlite3.connect(codex/'state_5.sqlite')) as db, db:
            db.execute('DROP TABLE threads')
        check(observe(codex_task)[('codex',ROOT_ID)]['status']=='unknown','unsupported index schema degrades gracefully')
    print(f'[PASS] workbench window runtime {total}/{total}')
    return 0


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--self-test',action='store_true')
    parser.parse_args()
    raise SystemExit(self_test())
