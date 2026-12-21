"""Select real business fields from deliverables. Ambiguous selectors never choose the first hit."""
import csv
import json
import os
import posixpath
import re
import shlex
import subprocess
import sys
import zipfile
from collections import defaultdict
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from xml.etree import ElementTree as ET

from . import state

PASS, REJECT, UNKNOWN = "PASS", "REJECT", "UNVERIFIABLE"
AMOUNT = r"[+-]?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?"
PERIOD = re.compile(r"本月|当月|本期|上月|上期|去年|上一期|本年度|上年度|本年|\d{4}[-/年]\d{1,2}月?")
WORD = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
SHEET = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
RID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"


def decimal(value):
    if isinstance(value, bool):
        raise ValueError("不是数值")
    text = str(value).strip().replace("−","-")
    if not re.fullmatch(AMOUNT,text):
        raise ValueError(f"无法明确解析数值 {text!r}")
    return Decimal(text.replace(",",""))


def field(value, path):
    for part in (path.split(".") if isinstance(path,str) else path):
        value = value[int(part)] if isinstance(value,list) else value[part]
    return value


def doc_text(path):
    if path.suffix.lower() == ".docx":
        with zipfile.ZipFile(path) as z:
            root = ET.fromstring(z.read("word/document.xml"))
            lines = []
            for node in root.find(WORD+"body"):
                if node.tag == WORD+"p":
                    lines.append("".join(t.text or "" for t in node.iter(WORD+"t")))
                elif node.tag == WORD+"tbl":
                    for row in node.iter(WORD+"tr"):
                        lines.append(" | ".join("".join(t.text or "" for t in cell.iter(WORD+"t"))
                                                for cell in row.findall(WORD+"tc")))
            return "\n".join(lines)
    return path.read_text("utf-8-sig")


def sheet_value(path, sheet, addr):
    with zipfile.ZipFile(path) as book:
        wb = ET.fromstring(book.read("xl/workbook.xml"))
        items = [s for s in wb.iter(SHEET+"sheet") if s.get("name") == sheet]
        if len(items) != 1:
            raise ValueError("未唯一定位指定工作表")
        rel = ET.fromstring(book.read("xl/_rels/workbook.xml.rels"))
        targets = [r.get("Target") for r in rel if r.get("Id") == items[0].get(RID)]
        if len(targets)!=1:
            raise ValueError("工作表关系不唯一")
        target = targets[0]
        member = target.lstrip("/") if target.startswith("/") else posixpath.normpath(posixpath.join("xl",target))
        tab = ET.fromstring(book.read(member))
        cells = [c for c in tab.iter(SHEET+"c") if c.get("r")==addr.upper()]
        if len(cells)!=1:
            raise ValueError("单元格不存在或不唯一")
        cell = cells[0]
        if cell.find(SHEET+"f") is not None:
            raise ValueError("公式结果须在计算引擎重算并核验，静态缓存不能签收")
        val = cell.findtext(SHEET+"v")
        if cell.get("t")=="s":
            strings = ET.fromstring(book.read("xl/sharedStrings.xml")).findall(SHEET+"si")
            return "".join(t.text or "" for t in strings[int(val)].iter(SHEET+"t"))
        if cell.get("t")=="inlineStr":
            return "".join(t.text or "" for t in cell.iter(SHEET+"t"))
        if val is None:
            raise ValueError("目标单元格无值")
        return val


def matches_period(prefix, selected):
    tags = PERIOD.findall(prefix)
    if selected:
        if PERIOD.fullmatch(selected):
            return bool(tags) and tags[-1] == selected
        return selected in prefix
    return not tags or tags[-1] not in ("上月", "上期", "上一期", "去年", "上年度")


def matches_unit(suffix, expected):
    # Match the unit attached to this value, not a later figure or a longer unit.
    rest = suffix.lstrip(" \t*_`")
    if not isinstance(expected, str) or not expected.strip() or not rest.startswith(expected):
        return False
    tail = rest[len(expected):]
    return not tail or not re.match(r"[A-Za-z0-9/／·³²%‰]", tail)


def tagged_amount(path, exp):
    selected = exp.get("period_label")
    unit = exp.get("display_unit")
    if exp.get("sheet") or exp.get("cell"):
        sheet = exp["sheet"]
        if selected and selected != sheet:
            if not exp.get("period_cell") or sheet_value(path, sheet, exp["period_cell"]) != selected:
                raise ValueError("工作表期间标记与合同不符或缺 period_cell")
        if unit and (not exp.get("unit_cell") or sheet_value(path, sheet, exp["unit_cell"]) != unit):
            raise ValueError("工作表单位标记与合同不符或缺 unit_cell")
        return decimal(sheet_value(path, sheet, exp["cell"]))
    if exp.get("deliverable_field"):
        data = state.read_json(path)
        for expected, key in ((selected, "period_field"), (unit, "unit_field")):
            if expected and (not exp.get(key) or field(data, exp[key]) != expected):
                raise ValueError("报表口径不符或缺字段 " + key)
        return decimal(field(data, exp["deliverable_field"]))
    text = doc_text(path)
    label = exp.get("label")
    labels = re.escape(label) if label else r"(?:应付(?:金额|合计|总额)?|合计应付)"
    pattern = re.compile(r"(?P<label>"+labels+r")\s*[*:：|=\s]*[￥¥]?\s*(?P<n>"+AMOUNT+r")(?![\d,.])")
    amounts = []
    for line in text.splitlines():
        for hit in pattern.finditer(line):
            if not matches_period(line[:hit.end("label")], selected):
                continue
            if unit and not matches_unit(line[hit.end():], unit):
                raise ValueError("应付字段与合同单位不一致，须以读者实际看到的单位复核")
            amounts.append(decimal(hit["n"]))
    if len(amounts) != 1:
        raise ValueError(f"本期应付字段命中 {len(amounts)} 处，请指定 label、period_label 或工作表/单元格")
    return amounts[0]


def ledger(spec, art):
    exp = spec["expect"]
    src = state.runtime_file(art,exp.get("file","流水.csv"))
    with src.open(encoding="utf-8-sig",newline="") as f:
        table = csv.DictReader(f)
        amount_col, status_col = exp.get("amount_col","金额"), exp.get("status_col","状态")
        filters = exp.get("where",{})
        columns = table.fieldnames or []
        if len(set(columns)) != len(columns) or any(not name.strip() for name in columns):
            raise ValueError("流水列名重复或为空，无法唯一定位金额及口径")
        if not isinstance(filters, dict) or amount_col == status_col or not {amount_col,status_col,*filters}.issubset(columns):
            raise ValueError("流水缺合同指定的金额、状态或口径列")
        values, excluded, rows = [], defaultdict(list), 0
        for row in table:
            if None in row or None in row.values():
                raise ValueError(f"流水第 {table.line_num} 行与表头列数不符")
            if any(row[k]!=v for k,v in filters.items()):
                continue
            rows+=1
            value=decimal(row[amount_col])
            tag=row[status_col].strip()
            if tag==exp.get("confirmed_tag","已确认"):
                values.append(value)
            else:
                excluded[tag].append(value)
    if not rows:
        raise ValueError("按期间/币种等口径筛选后没有流水")
    with localcontext() as ctx:
        integer_digits = max((v.adjusted() + 1 for v in values), default=1)
        fraction_digits = max((-v.as_tuple().exponent for v in values), default=0)
        ctx.prec = max(36, integer_digits + fraction_digits + len(str(rows)) + 8)
        total=sum(values,Decimal(0))
        expected=decimal(exp["total"])
        if "minor_units" in exp:
            places=exp["minor_units"]
            if type(places) is not int or not 0<=places<=12:
                raise ValueError("minor_units 须为 0 至 12")
            unit=Decimal(1).scaleb(-places)
            if any(v!=v.quantize(unit) for v in [total,expected,*values]):
                raise ValueError("金额精度与合同币种的小数位不一致")
    ev={"recomputed":str(total),"expected":str(expected),"counted":len(values),
        "excluded":{k:str(sum(v)) for k,v in excluded.items()},"where":filters}
    if total!=expected:
        return REJECT,f"流水重算 {total}，合同 {expected}，差 {total-expected:+}，排除状态 {dict(ev['excluded'])}",ev
    if exp.get("deliverable"):
        visible=tagged_amount(state.runtime_file(art,exp["deliverable"]),exp)
        ev["visible"]=str(visible)
        if visible!=expected:
            return REJECT,f"读者看到的是 {visible}，本期应付应为 {expected}，差 {visible-expected:+}",ev
    return PASS,f"本期已确认流水 {total} 与所验字段一致",ev


def files_present(spec, art):
    files=spec["expect"].get("files")
    if not isinstance(files,list) or not files:
        raise ValueError("缺必需文件集合")
    missing=[n for n in files if not (p:=state.runtime_file(art,n)).is_file() or p.stat().st_size==0]
    if missing:
        return REJECT,"缺失、空或类型错误的工件 "+str(missing),{"missing":missing}
    return PASS,"规定的普通文件齐备，此项仅核存在性",{"files":files}


def observed_entry(argv, art):
    """Resolve a delivered script, executable, or Python module invoked by the actual command."""
    executable = Path(argv[0])
    if re.fullmatch(r"(?:python(?:\d+(?:\.\d+)?)?|pypy\d*)(?:\.exe)?", executable.name, re.I):
        # Only accept common interpreter switches that do not replace the script with inline code.
        args = iter(argv[1:])
        for arg in args:
            if arg in ("-B", "-u", "-O", "-OO", "-I", "-E", "-s", "-S", "-q"):
                continue
            if arg in ("-X", "-W"):
                next(args, None)
                continue
            if arg == "-m":
                module = next(args, "")
                if "-I" in argv or os.environ.get("PYTHONSAFEPATH") or not re.fullmatch(r"\w+(?:\.\w+)*", module):
                    return None
                path = art.joinpath(*module.split("."))
                candidates = [path.with_suffix(".py"), path/"__main__.py"]
                hits = [p for p in candidates if p.is_file()]
                if len(hits) != 1:
                    return None
                executable = hits[0]
            elif arg.startswith("-"):
                return None
            else:
                executable = Path(arg)
            break
        else:
            return None
    elif executable.stem.lower() in {"node", "ruby", "bash", "sh", "php", "perl", "dotnet"}:
        if len(argv) < 2 or argv[1].startswith("-"):
            return None
        executable = Path(argv[1])
    elif not executable.is_absolute() and not any(c in argv[0] for c in ("/", "\\")):
        # A bare command may resolve to a different executable on PATH.
        return None
    observed = (art / executable).resolve()
    if not observed.is_file() or not observed.is_relative_to(art.resolve()):
        return None
    return {"path":observed.relative_to(art.resolve()).as_posix(), "sha256":state.file_sha(observed)}


def invalid_json_constant(token):
    raise ValueError("JSON 含非有限数值 " + token)


def command_test(spec, art):
    exp=spec["expect"]
    cmd=exp.get("command")
    if not cmd:
        data=state.read_json(state.runtime_file(art,exp.get("file","test_result.json")))
        numbers=[data.get("passed"),data.get("failed"),data.get("errors",0)]
        if not all(type(n) is int and n>=0 for n in numbers):
            raise ValueError("测试摘要缺有效计数")
        ok=numbers[0]>=exp.get("min_passed",1) and numbers[1]<=exp.get("allow_failed",0) and numbers[2]==0
        return (PASS if ok else REJECT),"测试摘要计数 "+str(numbers),{"observation":"summary","counts":numbers}
    argv=shlex.split(cmd) if isinstance(cmd,str) else list(cmd)
    if argv[0] in ("python","python3","{python}"):
        argv[0]=sys.executable
    entry = observed_entry(argv, art)
    if exp.get("entrypoint"):
        wanted = state.runtime_file(art, exp["entrypoint"]).relative_to(art.resolve()).as_posix()
        if not entry or entry["path"] != wanted:
            return REJECT, "实际入口与指定的交付入口不符", {"entry":entry, "wanted":wanted}
    result=subprocess.run(argv,cwd=art,timeout=float(exp.get("timeout",120)),capture_output=True)
    out=result.stdout.decode(exp.get("encoding","utf-8"),errors="strict").replace("\r\n","\n")
    err=result.stderr.decode(exp.get("encoding","utf-8"),errors="replace")
    ev={"exit":result.returncode,"stdout":out[-3000:],"stderr":err[-1000:],"observation":"entry", "entry":entry}
    if result.returncode!=exp.get("expect_exit",0):
        return REJECT,"入口退出码不符",ev
    if "stdout_json" in exp:
        sel=exp["stdout_json"]
        try:
            value=json.loads(out,object_pairs_hook=state.unique_pairs,parse_constant=invalid_json_constant)
            actual=field(value,sel["path"]) if sel.get("path") else value
        except (ValueError,KeyError,IndexError,TypeError):
            return REJECT,"stdout 不符合指定 JSON 字段",ev
        if state.canonical(actual)!=state.canonical(sel["equals"]):
            return REJECT,"stdout 的字段类型或值不符",ev
    if "stdout_exact" in exp and out.removesuffix("\n")!=str(exp["stdout_exact"]):
        return REJECT,"stdout 完整结果不符",ev
    if "expect_stdout_contains" in exp:
        needle=str(exp["expect_stdout_contains"])
        if not needle:
            raise ValueError("空字符串不能作为业务预期")
        if re.fullmatch(AMOUNT,needle):
            ok=out.removesuffix("\n").strip()==needle
        else:
            pattern=re.escape(needle)
            if needle[-1:].isdigit():
                pattern+=r"(?![\d.])"
            ok=re.search(pattern,out) is not None
        if not ok:
            return REJECT,"stdout 不含合同所要求的完整结果",ev
    return PASS,"实际入口与指定的输出/退出码检查通过",ev


def selected_values(path, pair, side):
    selected = pair.get("period")
    unit = pair.get("unit")
    if pair.get(side+"_field") is not None:
        data = state.read_json(path)
        for expected, name in ((selected, "period"), (unit, "unit")):
            key = side + "_" + name + "_field"
            if expected and (not pair.get(key) or field(data, pair[key]) != expected):
                raise ValueError("JSON 期间或单位不符，核对 " + key)
        return [(selected or "", str(field(data, pair[side+"_field"])))]
    expr = re.compile(pair[side+"_regex"])
    if expr.groups != 1:
        raise ValueError("数值表达式须有一个捕获组")
    text = doc_text(path)
    matched = []
    for hit in expr.finditer(text):
        if hit[1] is None or not hit[1].strip():
            raise ValueError("捕获的指标为空")
        prefix = text[text.rfind("\n", 0, hit.start(1))+1:hit.start(1)]
        tags = PERIOD.findall(prefix)
        if selected and not matches_period(prefix,selected):
            continue
        suffix = text[hit.end(1):].split("\n", 1)[0]
        if unit and not matches_unit(suffix, unit):
            continue
        if re.fullmatch(AMOUNT, hit[1].strip()):
            if re.match(r"(?:\d|[.,]\d|[eE][+-]?\d)", suffix) or re.search(r"(?:\d|[+−-]|\d[.,])$",prefix):
                raise ValueError("正则只匹配了部分数值，请包含符号、小数和千分位")
        matched.append((tags[-1] if tags else selected or "", hit[1].strip()))
    return matched


def values_match(spec, art):
    pairs=spec["expect"].get("pairs")
    if not isinstance(pairs,list) or not pairs:
        raise ValueError("缺关键数值 pairs")
    evidence=[]
    for pair in pairs:
        original = state.runtime_file(art, pair["source"])
        report = state.runtime_file(art, pair["claim"])
        if (original == report and pair.get("source_field") == pair.get("claim_field")
                and pair.get("source_regex") == pair.get("claim_regex")):
            raise ValueError("原件和主张指向同一个字段，缺独立对照")
        source=selected_values(original,pair,"source")
        claims=selected_values(report,pair,"claim")
        if len(source)!=1:
            raise ValueError(f"原件命中 {len(source)} 处，须唯一定位期间及指标")
        if source[0][0] and any(period for period,_ in claims):
            claims=[c for c in claims if c[0]==source[0][0]]
        if len(claims)!=1:
            raise ValueError(f"交付主张命中 {len(claims)} 处，须明确指标、期间、单位")
        a,b=claims[0][1],source[0][1]
        try:
            same=decimal(a)==decimal(b)
        except (ValueError,InvalidOperation):
            same=a==b
        evidence.append({"source":pair["source"],"target":pair["claim"],"period":source[0][0],"expected":b,"actual":a})
        if not same:
            return REJECT,f"本期主张 {a} 与原件 {b} 不一致",{"pairs":evidence}
    return PASS,"逐项主张与唯一定位的原件一致",{"pairs":evidence}


def source_identity(desc, art, report):
    url = re.search(r"https?://[^\s）)]+", desc, re.I)
    if url:
        uri = urlsplit(url.group())
        if not uri.hostname:
            raise ValueError("缺合法来源主机")
        # Preserve meaningful parameters such as a reporting period. Drop referral tags only.
        query = [(k,v) for k,v in parse_qsl(uri.query,keep_blank_values=True)
                 if not k.lower().startswith("utm_") and k.lower() not in ("gclid","fbclid")]
        return urlunsplit((uri.scheme.lower(),uri.netloc.lower(),uri.path.rstrip("/"),urlencode(sorted(query)),""))
    name = re.search(r"[\w./\\-]+\.(?:md|json|csv|txt|docx|xlsx|pdf|py)\b",desc,re.I)
    if not name:
        raise ValueError("缺少可定位来源")
    source = state.runtime_file(art,name[0])
    if source == report or not source.is_file() or not source.stat().st_size:
        raise ValueError("原件缺失、为空或为报告自身")
    return "sha256:" + state.file_sha(source)


def claims_sourced(spec, art):
    exp = spec["expect"]
    report = state.runtime_file(art,exp.get("file","结论.md"))
    text = doc_text(report)
    entries = re.findall(r"^[ \t]*\[S(\d+)\][ \t]+([^\n]+)$",text,re.M)
    if len(entries) != len(dict(entries)):
        return REJECT,"来源编号重复",{}
    upstream = exp.get("upstream",{})
    if not isinstance(upstream,dict) or any(not isinstance(v,str) or not v.strip() for v in upstream.values()):
        raise ValueError("上游标识须为非空文字")
    if set(upstream) - {"S" + sid for sid,_ in entries}:
        raise ValueError("上游映射中的来源编号未出现")
    identities = {}
    canonical = {}
    for sid,desc in entries:
        identity = source_identity(desc,art,report)
        identities[sid] = identity
        if "S" + sid in upstream:
            label = upstream["S" + sid].strip()
            if canonical.setdefault(identity, label) != label:
                return REJECT,"同一实物被标记为不同上游，无法增加独立证据根",{}
    roots = {sid:canonical.get(identity,identity) for sid,identity in identities.items()}
    claims = re.findall(r"^[ \t]*(?:[-*+]|\d+[.)、])[ \t]+(.+)$",text,re.M)
    if not claims:
        raise ValueError("没有可逐条定位的主张，使用带来源标签的条目")
    for key in ("min_roots", "min_roots_per_claim", "min_claims"):
        if type(exp.get(key,1)) is not int or exp.get(key,1) < 1:
            raise ValueError(key + " 须为正整数")
    used = set()
    links = []
    seen = set()
    for claim in claims:
        tags = re.findall(r"\[S(\d+)\]",claim)
        body = " ".join(re.sub(r"\[S\d+\]", "", claim).split()).strip("。；，. ")
        if not body or body in seen:
            return REJECT,"主张为空或重复，请把同一主张的来源合到同一条",{"claim":claim}
        seen.add(body)
        if not tags or any(t not in roots for t in tags):
            return REJECT,"主张无来源或来源编号未定义",{"claim":claim}
        distinct = {roots[t] for t in tags}
        if len(distinct) < exp.get("min_roots_per_claim",1):
            return REJECT,"本条主张的独立证据根不足",{"claim":claim}
        used.update(distinct)
        links.append({"claim":claim,"sources":["S"+t for t in tags],"roots":sorted(distinct)})
    if len(seen) < exp.get("min_claims",1):
        return REJECT,"独立主张数量不足",{"claims":links}
    if len(used) < exp.get("min_roots",1):
        return REJECT,"内容完全相同或同源的材料不能增加独立证据根",{"claims":links}
    return PASS,"逐条核对结构化主张，独立证据根 "+str(len(used)),{"claims":links,"semantic_support":"由专业接收方复核"}


def milestones(spec, art, contract):
    exp = spec["expect"]
    path = state.runtime_file(art,exp.get("file","里程碑.json"))
    data = state.read_json(path)
    rows = data.get("milestones") if isinstance(data,dict) else data
    if not isinstance(rows,list) or not all(isinstance(row,dict) for row in rows):
        raise ValueError("里程碑清单结构错误")
    ids = [row.get("id") for row in rows]
    if any(not isinstance(i,str) or not i.strip() or i!=i.strip() for i in ids) or len(ids)!=len(set(ids)):
        return REJECT,"里程碑 ID 缺失或重复",{}
    wanted = exp.get("ids",ids)
    count = exp.get("count")
    if (type(count) is not int or count < 1 or not isinstance(wanted,list)
            or not all(isinstance(i,str) and i.strip() for i in wanted)
            or len(wanted)!=len(set(wanted)) or ("ids" in exp and len(wanted)!=count)):
        raise ValueError("里程碑的数量与指定 ID 合同不一致")
    verified = []
    unknown = []
    approvals = []
    principal = os.environ.get("ERP_APPROVER")
    for row in rows:
        mid = row["id"]
        if mid not in wanted or not row.get("evidence") or not row.get("verified_by"):
            continue
        ev = state.runtime_file(art,row["evidence"])
        if not ev.is_file() or not contract.get("revision"):
            unknown.append(mid)
            continue
        if ev == path or not ev.stat().st_size:
            return REJECT,"里程碑实物为空或引用清单本身",{"milestone_id":mid}
        if principal and row["verified_by"]!=principal:
            return REJECT,"里程碑记录的签收人和本次签发身份不符",{"milestone_id":mid}
        if "status" in row and str(row["status"]).strip().lower() in ("待复核","待签收","未通过","已撤销","pending","rejected","revoked"):
            return REJECT,"里程碑状态与签收冲突",{"milestone_id":mid}
        approval = state.subject("milestone",task_id=contract["task_id"],revision=contract["revision"],
                                 milestone_id=mid,evidence_path=ev.relative_to(art.resolve()).as_posix(),
                                 evidence_sha256=state.file_sha(ev),contract_sha256=state.sha(state.canonical(contract)))
        ok,_ = state.approve(approval,art.parent)
        if ok:
            verified.append(mid)
            approvals.append(approval)
        else:
            unknown.append(mid)
    ev = {"verified":verified,"unverified":unknown,"required":wanted,"approvals":approvals}
    ok = all(i in verified for i in wanted) if "ids" in exp else len(verified)>=count
    if ok:
        return PASS,"指定里程碑唯一签收，满足数量与修订绑定",ev
    return (UNKNOWN if unknown else REJECT),"未签收或缺本次独立签名",ev


def diff_scope(spec,art):
    exp=spec["expect"]
    root=art.parent
    evidence={}
    allowed=exp.get("allowed")
    if not isinstance(allowed,list) or not allowed or not all(isinstance(v,str) and v for v in allowed):
        raise ValueError("缺允许改动范围")
    def generated(name):
        # Only the receiver's known metadata can be ignored. Other files in the same directory count.
        return bool(re.fullmatch(r"验收/(?:CURRENT\.(?:json|md)|\.current\.lock|history/[0-9a-f]{32}\.json)",name))
    if exp.get("mode")=="git":
        base=exp.get("base")
        if not isinstance(base,str) or not re.fullmatch(r"[a-fA-F0-9]{40}|[a-fA-F0-9]{64}",base):
            raise ValueError("Git 模式须给冻结提交完整摘要")
        def git(args):
            p=subprocess.run(["git","-C",str(root),*args],capture_output=True,timeout=30,check=True)
            return [os.fsdecode(k) for k in p.stdout.split(b"\0") if k]
        subprocess.run(["git","-C",str(root),"merge-base","--is-ancestor",base,"HEAD"],capture_output=True,timeout=30,check=True)
        revisions=subprocess.run(["git","-C",str(root),"rev-list",base+"..HEAD"],capture_output=True,encoding="ascii",timeout=30,check=True).stdout.splitlines()
        files=[]
        for revision in revisions:
            files.extend(git(["diff-tree","--no-commit-id","--name-only","--no-renames","-m","-r","-z",revision,"--"]))
        files.extend(git(["diff","--cached","--name-only","--no-renames","-z","HEAD","--"]))
        files.extend(git(["diff","--name-only","--no-renames","-z","--"]))
        files.extend(git(["ls-files","--others","--exclude-standard","-z"]))
    elif exp.get("mode")=="snapshot":
        baseline=(root / exp["snapshot"]).resolve()
        evidence["snapshot_sha256"] = state.file_sha(baseline)
        if exp.get("snapshot_sha256") and evidence["snapshot_sha256"] != exp["snapshot_sha256"]:
            raise ValueError("快照与冻结合同的摘要不符")
        mapping=state.read_json(baseline)
        if state.file_sha(baseline) != evidence["snapshot_sha256"]:
            raise ValueError("复核期间快照已变化")
        if not isinstance(mapping,dict) or not all(isinstance(v,str) and re.fullmatch(r"[0-9a-f]{16}|[0-9a-f]{64}",v) for v in mapping.values()):
            raise ValueError("快照指纹格式无效")
        current={p.relative_to(root).as_posix():state.file_sha(p) for p in root.rglob("*") if p.is_file() and p.resolve()!=baseline
                 and ".git" not in p.relative_to(root).parts and "__pycache__" not in p.relative_to(root).parts}
        files=[n for n in current.keys()|mapping.keys() if n not in current or n not in mapping or not current[n].startswith(mapping[n])]
    else:
        raise ValueError("没有 Git 或快照基线，自述清单不能作为范围证据")
    files=sorted({n for n in files if not generated(n)})
    bad=[n for n in files if not any(n==a or a.endswith("/") and n.startswith(a) for a in allowed)]
    return (REJECT if bad else PASS),"改动范围核对 "+str(bad or files),{**evidence,"changed":files,"out_of_scope":bad}
