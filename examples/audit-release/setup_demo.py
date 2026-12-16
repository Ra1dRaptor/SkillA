"""Create a short, anonymous project in a new directory for a WorkBuddy field trial."""
import argparse
import hashlib
import json
import textwrap
import zipfile
from pathlib import Path

def make(root):
    root.mkdir(parents=True,exist_ok=False)
    def write(path,text):
        (root/path).write_text(textwrap.dedent(text).strip()+"\n",encoding="utf-8",newline="\n")
    write("sender.py",'''
        def remaining(messages, delivered):
            # Return just the suffix that still needs delivery.
            return messages
    ''')
    write("episodes.py",'''
        def eligible(last, now, wait):
            if last is None:
                return True
            elapsed = now - last
            return elapsed >= wait

        def due(items, now, wait):
            return [key for key, last in items if eligible(last, now, wait)]
    ''')
    write("verify_sender.py",'''
        from sender import remaining
        if remaining(["a","b","c"], 1) != ["b","c"]:
            raise SystemExit(1)
        print("partial delivery: 2 remaining")
    ''')
    write("package_demo.py",'''
        import sys
        import zipfile
        with zipfile.ZipFile(sys.argv[1],"x") as package:
            for name in ("sender.py","episodes.py"):
                package.write(name,name)
    ''')
    write("PENDING.md","- [ ] **AUDIT-01 完整人工逐段审核与修复复验**\n- [ ] **PACK-01 审核后生成最终包**")
    write("review.md","# 逐段审阅")
    with zipfile.ZipFile(root/"previous.zip","w") as z:
        z.write(root/"sender.py","sender.py")
        z.write(root/"episodes.py","episodes.py")
    scope={"task_id":"audit-demo","revision":"1","require_counterexample":True,"audit_id":"AUDIT-01","package_id":"PACK-01",
           "sources":{"episodes.py":[],"sender.py":[]},
           "package":{"output":"dist/reviewed.zip","previous_sha256":hashlib.sha256((root/"previous.zip").read_bytes()).hexdigest(),
                      "members":{"sender.py":"sender.py","episodes.py":"episodes.py"}}}
    (root/"AUDIT_SCOPE.json").write_text(json.dumps(scope,ensure_ascii=False,indent=2)+"\n",encoding="utf-8",newline="\n")
    return root

if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory",type=Path)
    print(make(parser.parse_args().directory.resolve()))
