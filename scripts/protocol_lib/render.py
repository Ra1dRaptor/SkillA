"""Measure a user-visible element in a local static HTML page using an isolated headless browser."""
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from mimetypes import guess_type
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from . import state


class BrowserUnavailable(RuntimeError):
    """The environment could not produce a browser observation."""


def browser():
    configured=os.environ.get("ERP_CHROMIUM")
    if configured:
        return configured if Path(configured).is_file() else None
    found=[]
    found.extend(shutil.which(n) for n in ("chromium","chromium-browser","google-chrome","msedge","chrome"))
    if os.name=="nt":
        drive=Path(os.environ.get("SystemRoot","C:/Windows")).anchor
        for folder in (os.environ.get("ProgramFiles(x86)"),os.environ.get("ProgramFiles"),drive+"Program Files (x86)", drive+"Program Files"):
            if folder:
                found.extend(str(Path(folder)/exe) for exe in ("Microsoft/Edge/Application/msedge.exe","Google/Chrome/Application/chrome.exe"))
    found.extend(("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                  "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"))
    return next((str(p) for p in found if p and Path(p).is_file()),None)


def luminance(rgb):
    channels=[max(0,min(255,x))/255 for x in rgb]
    lin=[x/12.92 if x<=0.04045 else ((x+0.055)/1.055)**2.4 for x in channels]
    return sum(w*c for w,c in zip((0.2126,0.7152,0.0722),lin))


def ratio(fg,bg):
    a,b=sorted((luminance(fg),luminance(bg)))
    return (b+0.05)/(a+0.05)


def hex_rgb(raw):
    text=raw.lstrip("#")
    if len(text)==3:
        text="".join(k*2 for k in text)
    if not re.fullmatch(r"[0-9a-fA-F]{6}",text):
        raise ValueError("颜色格式不支持")
    return [int(text[i:i+2],16) for i in (0,2,4)]


PROBE = """
addEventListener('load', () => {
  const targets = __TARGETS__;
  const result = {samples:[], problems:[]};
  function color(s) {
    const a = s.match(/^rgba?\\(([^)]+)\\)$/);
    if (!a) throw Error('unsupported computed color');
    const v = a[1].split(',').map(Number);
    if (v.some(x => !Number.isFinite(x))) throw Error('unsupported channel');
    return v;
  }
  try {
    for (const spec of targets) {
      if (!['normal','focus'].includes(spec.state || 'normal')) throw Error('state requires live testing');
      let nodes = Array.from(document.querySelectorAll(spec.selector));
      if (spec.auto) nodes = nodes.filter(n => Array.from(n.childNodes).some(t => t.nodeType===3 && t.textContent.trim()));
      if (!nodes.length) throw Error('target missing: '+spec.selector);
      let measured=0;
      for (const node of nodes) {
        if (spec.state==='focus') {node.focus(); if(document.activeElement!==node) throw Error('focus unavailable');}
        const cs=getComputedStyle(node);
        if (!node.getClientRects().length || cs.visibility!=='visible') continue;
        if (!node.textContent.trim()) throw Error('target has no text');
        if (!spec.auto && Array.from(node.querySelectorAll('*')).some(n => n.textContent.trim()))
          throw Error('choose the actual text nodes instead of their container');
        const fg=color(cs.color);
        if (fg.length===4 && fg[3]!==1) throw Error('nonopaque foreground');
        let bg=null;
        for (let el=node;el;el=el.parentElement) {
          const st=getComputedStyle(el);
          if (st.opacity!=='1'||st.filter!=='none'||st.mixBlendMode!=='normal'||st.backgroundImage!=='none'||st.textShadow!=='none') throw Error('composited background or text');
          const here=color(st.backgroundColor);
          if (here.length===4 && here[3]>0 && here[3]<1) throw Error('translucent background');
          if (!bg && (here.length===3 || here[3]===1)) bg=here.slice(0,3);
        }
        if (!bg) throw Error('opaque background not determined');
        result.samples.push({selector:spec.selector,state:spec.state||'normal',tag:node.tagName,
          foreground:fg.slice(0,3),background:bg,size:parseFloat(cs.fontSize),weight:parseInt(cs.fontWeight)});
        measured++;
      }
      if (!measured) throw Error('no visible target: '+spec.selector);
    }
  } catch(e) {result.problems.push(String(e));}
  fetch('/__erp_probe__/__NONCE__', {method:'POST',body:JSON.stringify(result)}).catch(() => {});
});
"""


def measure(page,art,exp):
    exe=browser()
    if not exe:
        raise BrowserUnavailable("缺可用 Chromium/Edge 可执行文件")
    markup=page.read_text("utf-8-sig")
    if re.search(r"<(?:script|iframe|canvas|video)\b|\bon[a-z]+\s*=",markup,re.I):
        raise ValueError("动态页面须在运行应用中独立渲染，离线静态检查不能替代")
    if re.search(r"(?:href|src)\s*=\s*['\"]\s*(?:https?:)?//",markup,re.I):
        raise ValueError("页面依赖外部资源，静态离线渲染无法确认最终样式")
    targets=exp.get("targets") or [{"selector":exp.get("selector","body, body *"),"auto":not exp.get("selector")}]
    targets=[{"selector":x} if isinstance(x,str) else x for x in targets]
    if any(not x.get("selector") for x in targets):
        raise ValueError("目标缺 CSS selector")
    nonce=secrets.token_hex(12)
    encoded=json.dumps(targets,ensure_ascii=True).replace("<","\\u003c")
    script=PROBE.replace("__TARGETS__",encoded).replace("__NONCE__",nonce)
    injection=f'<script nonce="{nonce}">{script}</script>'
    source=re.sub(r"</body\s*>",lambda m:injection+m.group(),markup,count=1,flags=re.I) if re.search(r"</body\s*>",markup,re.I) else markup+injection
    issues=[]
    observed=threading.Event()
    samples=[]

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path != '/__erp_probe__/'+nonce:
                self.send_error(404)
                return
            try:
                size=int(self.headers.get('Content-Length','0'))
                if not 0<size<=1_000_000:
                    raise ValueError('样本大小超出范围')
                data=json.loads(self.rfile.read(size))
            except (OSError,ValueError):
                self.send_error(400)
                return
            samples.append(data)
            observed.set()
            self.send_response(204)
            self.end_headers()

        def do_GET(self):
            try:
                dest=state.runtime_file(art,unquote(urlsplit(self.path).path).lstrip("/"))
                if not dest.is_file():
                    if dest.name!="favicon.ico":
                        issues.append("缺少页面资源 "+dest.name)
                    self.send_error(404)
                    return
                body=source.encode() if dest==page else dest.read_bytes()
                if dest.suffix.lower()==".css" and re.search(rb'(?:url\(\s*["\']?|@import\s+["\'])(?:https?:)?//',body,re.I):
                    issues.append("存在外部样式资源")
                self.send_response(200)
                self.send_header("Content-Type",(guess_type(dest.name)[0] or "application/octet-stream")+"; charset=utf-8")
                self.send_header("Content-Security-Policy",f"default-src 'none'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self'; connect-src 'self'; script-src 'nonce-{nonce}'")
                self.end_headers()
                self.wfile.write(body)
            except (OSError,ValueError):
                self.send_error(404)
        def log_message(self,*_):
            pass
    width,height=exp.get("viewport",[1280,720])
    with ThreadingHTTPServer(("127.0.0.1",0),Handler) as server,tempfile.TemporaryDirectory(prefix="erp-browser-",ignore_cleanup_errors=True) as profile:
        worker=threading.Thread(target=server.serve_forever,daemon=True)
        worker.start()
        try:
            url=f"http://127.0.0.1:{server.server_port}/"+quote(page.relative_to(art.resolve()).as_posix())
            args=[exe,"--headless=new","--disable-gpu","--no-first-run","--disable-extensions","--disable-background-networking",
                  "--disable-component-update","--disable-sync","--disable-background-mode","--no-proxy-server","--user-data-dir="+profile,
                  f"--window-size={int(width)},{int(height)}","--dump-dom",url]
            try:
                # Windows launchers can return before the browser child supplies any stdout.
                flags=subprocess.CREATE_NO_WINDOW if os.name=="nt" else 0
                r=subprocess.run(args,capture_output=True,timeout=35,creationflags=flags)
            except subprocess.TimeoutExpired:
                if not observed.is_set():
                    raise BrowserUnavailable("浏览器等待目标渲染样本超时") from None
                r=None
            except OSError as exc:
                raise BrowserUnavailable(f"无法启动浏览器进程（{type(exc).__name__}）") from exc
            if not observed.wait(8):
                raise BrowserUnavailable(f"浏览器未返回目标渲染样本，退出码 {r.returncode if r else '未知'}")
        finally:
            server.shutdown()
            worker.join()
    if issues:
        raise ValueError("页面资源无法核对：" + "、".join(issues))
    result=samples[0]
    if not isinstance(result,dict) or not isinstance(result.get("samples"),list) or not result.get("samples") or result.get("problems"):
        raise ValueError("目标未完整测量，缺有效渲染样本 "+str(result.get("problems") if isinstance(result,dict) else "格式无效"))
    return result["samples"]


def contrast(spec,art):
    exp=spec["expect"]
    std=exp.get("standard","AA").upper()
    if std not in ("AA","AAA"):
        raise ValueError("未识别的 WCAG 等级")
    path=state.runtime_file(art,exp["file"]) if exp.get("file") else None
    page=state.runtime_file(art,exp["page"]) if exp.get("page") else None
    if path and path.suffix.lower() in (".htm",".html"):
        page=path
    if path and path.suffix.lower()==".css" and not page:
        pages=[p for p in art.rglob("*") if p.suffix.lower() in (".html",".htm")]
        if len(pages)==1:
            page=pages[0].resolve()
        elif len(pages)>1:
            raise ValueError("多个页面，请指定待验 page")
    if exp.get("theme") or exp.get("live_url"):
        raise ValueError("自定义主题或动态应用须提供相应运行环境的独立渲染核验")
    if page:
        samples=measure(page,art,exp)
        source="浏览器目标节点"
    elif path:
        css=re.sub(r"/\*.*?\*/","",path.read_text("utf-8-sig"),flags=re.S).strip()
        block=re.fullmatch(r"[^{}@]+\{([^{}]+)\}",css)
        if not block:
            raise ValueError("存在选择器层叠或继承，须给实际 HTML 页面")
        declarations=[v.strip().split(":",1) for v in block[1].split(";") if v.strip()]
        if any(len(v)!=2 or v[0].strip() not in ("color","background","background-color") for v in declarations):
            raise ValueError("静态颜色样本含未测样式，须实际页面")
        fg=[v.strip() for k,v in declarations if k.strip()=="color"]
        bg=[v.strip() for k,v in declarations if k.strip() in ("background","background-color")]
        if len(fg)!=1 or len(bg)!=1:
            raise ValueError("静态颜色字段不唯一")
        samples=[{"foreground":hex_rgb(fg[0]),"background":hex_rgb(bg[0]),"large":exp.get("large_text") is True}]
        source="静态单规则色样"
    elif exp.get("fg") and exp.get("bg"):
        samples=[{"foreground":hex_rgb(exp["fg"]),"background":hex_rgb(exp["bg"]),"large":exp.get("large_text") is True}]
        source="合同色样"
    else:
        raise ValueError("无法证明成品比值，缺页面或可测色样")
    if not samples or any(not isinstance(row,dict) or not all(key in row for key in ("foreground","background")) for row in samples):
        raise ValueError("无可用的目标前景及背景渲染样本")
    for item in samples:
        item["ratio"]=ratio(item["foreground"],item["background"])
        large=item.get("large",item.get("size",0)>=24 or item.get("size",0)>=18.6666 and item.get("weight",0)>=700)
        item["threshold"]=({"AA":(4.5,3),"AAA":(7,4.5)}[std])[int(bool(large))]
    bad=[i for i in samples if i["ratio"]<i["threshold"]]
    worst=min(samples,key=lambda i:i["ratio"]/i["threshold"])
    return ("REJECT" if bad else "PASS"),f"{source} {worst['ratio']:.3f}，"+("低于" if bad else "通过")+f"门槛 {worst['threshold']}",{"source":source,"samples":samples}
