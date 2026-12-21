"""Canonical identities, detached approvals and crash-safe current acceptance state."""
import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path


def native_path(path):
    """Use the Windows extended filesystem namespace for validated absolute paths."""
    path = Path(path)
    value = str(path)
    if os.name != 'nt' or not path.is_absolute() or value.startswith('\\\\?\\'):
        return path
    value = os.path.normpath(value)
    if value.startswith('\\\\'):
        return Path('\\\\?\\UNC\\' + value[2:])
    return Path('\\\\?\\' + value)


def logical_path(path):
    path = Path(path)
    if os.name == 'nt':
        value = str(path)
        if value.startswith('\\\\?\\UNC\\'):
            return Path('\\\\' + value[8:])
        if value.startswith('\\\\?\\'):
            return Path(value[4:])
    return path


def unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"JSON 重复字段 {key}")
        result[key] = value
    return result


def read_json(path):
    return json.loads(native_path(path).read_text("utf-8-sig"), object_pairs_hook=unique_pairs)


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def file_sha(path):
    with native_path(path).open("rb") as f:
        h = hashlib.sha256()
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def runtime_file(base, name):
    if not isinstance(name, str) or not name.strip():
        raise ValueError("文件路径为空")
    path = Path(name)
    dest = (base / path).resolve()
    if path.is_absolute() or not dest.is_relative_to(base.resolve()):
        raise ValueError(f"输入不在预期目录内 {name}")
    return dest


def inventory(art):
    if not art.is_dir():
        raise ValueError("工件目录不存在")
    files = []
    for p in sorted(art.rglob("*")):
        if p.is_symlink() or not p.resolve().is_relative_to(art.resolve()):
            raise ValueError("工件含外部链接或不稳定的引用")
        if p.is_file():
            files.append([p.relative_to(art).as_posix(), p.stat().st_size, file_sha(p)])
    return sha(canonical(files))


def atomic_file(path, data):
    path = native_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".write-", delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        # Windows: a concurrent reader holding CURRENT.json open without FILE_SHARE_DELETE
        # can make os.replace fail transiently with PermissionError; retry briefly.
        delay = 0.01
        for attempt in range(120):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt == 119:
                    raise
                time.sleep(delay)
                if delay < 0.2:
                    delay = min(0.2, delay * 1.5)
    finally:
        tmp.unlink(missing_ok=True)


@contextlib.contextmanager
def short_lock(directory):
    """OS releases the lock on process exit. Held only while reading/updating current pointers."""
    directory = native_path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".current.lock").open("a+b") as handle:
        if os.name == "nt":
            import msvcrt
            if handle.seek(0, 2) == 0:
                handle.write(b"0")
                handle.flush()
            until = time.monotonic() + 12
            while True:
                handle.seek(0)
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= until:
                        raise TimeoutError("无法获取验收状态锁")
                    time.sleep(0.04)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)


def subject(kind, **fields):
    return {"schema": 1, "kind": kind, "decision": "approve", **fields}


def approve(subject_data, task_root=None, explicit=None):
    """The receiver controls the external signer list and principal; requests never choose either."""
    signers = os.environ.get("ERP_ALLOWED_SIGNERS")
    principal = os.environ.get("ERP_APPROVER")
    approval_root = os.environ.get("ERP_APPROVAL_DIR")
    if not signers or not principal or (not explicit and not approval_root):
        return False, "未配置独立接收方的公钥信任库、签发主体或批准记录目录"
    trust = Path(signers).expanduser().resolve()
    rule_root = Path(__file__).resolve().parents[2]
    independent_roots = [rule_root] + ([Path(task_root).resolve()] if task_root else [])
    if not trust.is_file() or any(trust.is_relative_to(p) for p in independent_roots):
        return False, "接收方公钥信任库须由接收方管理，且位于任务和技能目录之外"
    filename = subject_data["kind"] + "-" + sha(canonical(subject_data)) + ".json"
    record = Path(explicit).expanduser().resolve() if explicit else Path(approval_root).expanduser().resolve() / filename
    sig = Path(str(record) + ".sig")
    executable = shutil.which("ssh-keygen")
    if not executable or not record.is_file() or not sig.is_file():
        return False, f"缺独立签名或验证工具，对应批准对象 {filename}"
    try:
        data = record.read_bytes()
        actual = json.loads(data.decode("utf-8-sig"), object_pairs_hook=unique_pairs)
        if canonical(actual) != canonical(subject_data):
            return False, "批准对象与当前任务、范围、修订或摘要不符"
        result = subprocess.run([executable, "-Y", "verify", "-f", str(trust), "-I", principal,
                                 "-n", "engineering-research-protocol-v1", "-s", str(sig)],
                                input=data, capture_output=True, timeout=10)
        return (True, "独立签名已核对") if result.returncode == 0 else (False, "独立签名不匹配")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return False, f"无法复核独立批准 {exc}"


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def markdown(record):
    lines = ["# 本次验收", "", f"- 结论：**{record['status']}**", f"- 运行号：{record['run_id']}",
             f"- 范围：{record.get('level', 'candidate')}", f"- 原因：{record.get('reason', '')}",
             f"- 合同摘要：{record.get('contract_sha256', '')}", f"- 工件指纹：{record.get('artifacts_sha256', '')}"]
    for item in record.get("results", []):
        lines.append(f"- {item['id']} {item['status']}　{item['reason']}")
    return ("\n".join(lines) + "\n").encode("utf-8")


def save_current(directory, record):
    # The machine consumer checks both generation and status under the same lock.
    atomic_file(directory / "CURRENT.md", markdown(record))
    atomic_file(directory / "CURRENT.json", canonical(record) + b"\n")


def start(directory):
    record = {"schema": 2, "run_id": uuid.uuid4().hex, "started_at": stamp(), "status": "RUNNING",
              "level": "candidate", "results": [], "reason": "本次结果尚未产生"}
    with short_lock(directory):
        save_current(directory, record)
    return record


def finish(directory, record):
    record["finished_at"] = stamp()
    with short_lock(directory):
        atomic_file(directory / "history" / (record["run_id"] + ".json"), canonical(record) + b"\n")
        current = read_json(directory / "CURRENT.json")
        if current["run_id"] != record["run_id"]:
            return False
        save_current(directory, record)
        return True


def latest(directory):
    with short_lock(directory):
        p = directory / "CURRENT.json"
        if not p.is_file():
            raise ValueError("没有 v3.7 当前运行，请重新验收")
        record = read_json(p)
        if (directory / "CURRENT.md").read_bytes() != markdown(record):
            raise ValueError("当前展示与机器记录不同步，请重新验收")
        if record.get("status") == "RUNNING":
            raise ValueError("本次验收进行中或中断，请等待或重新验收")
        hist = directory / "history" / (record["run_id"] + ".json")
        if not re.fullmatch("[0-9a-f]{32}", record["run_id"]) or read_json(hist) != record:
            raise ValueError("本次历史记录与当前运行不一致")
        return record
