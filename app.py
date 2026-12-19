#!/usr/bin/env python3
"""整站下載器 — 手機網頁版（PWA）後端。部署方式見 README.md"""
import hmac
import ipaddress
import os
import secrets
import shutil
import socket
import struct
import tempfile
import threading
import time
import uuid
import zlib
from urllib.parse import urlparse

from flask import Flask, Response, jsonify, request, send_file

from cloner import Cloner

app = Flask(__name__)

PASSWORD = os.environ.get("ACCESS_PASSWORD") or secrets.token_urlsafe(8)
if not os.environ.get("ACCESS_PASSWORD"):
    print(f"[!] 未設定 ACCESS_PASSWORD，本次臨時密碼: {PASSWORD}", flush=True)
MAX_PAGES_CAP = int(os.environ.get("MAX_PAGES_CAP", "100"))
MAX_DEPTH_CAP = int(os.environ.get("MAX_DEPTH_CAP", "3"))
ALLOW_PRIVATE = os.environ.get("ALLOW_PRIVATE") == "1"  # 僅供本機測試
WORK = os.path.join(tempfile.gettempdir(), "sitedl")
os.makedirs(WORK, exist_ok=True)
JOBS = {}
LOCK = threading.Semaphore(1)  # Chromium 吃記憶體，一次只跑一個任務


def public_url(url):
    """擋掉內網/本機位址（SSRF 防護）"""
    if ALLOW_PRIVATE:
        return True
    p = urlparse(url)
    if p.scheme not in ("http", "https"):
        return p.scheme in ("data", "blob", "about")
    if not p.hostname:
        return False
    try:
        infos = socket.getaddrinfo(p.hostname, p.port or (443 if p.scheme == "https" else 80))
        return all(ipaddress.ip_address(i[4][0]).is_global for i in infos)
    except Exception:
        return False


def authed():
    pw = request.headers.get("X-Pass") or request.args.get("p", "")
    return hmac.compare_digest(pw.encode(), PASSWORD.encode())


def png(size, rgb=(37, 99, 235)):
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    raw = (b"\x00" + bytes(rgb) * size) * size
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def run_job(job, cfg):
    with LOCK:
        if job["stop"].is_set():
            job["status"] = "stopped"
            return
        job["status"] = "running"
        out = os.path.join(WORK, job["id"])
        try:
            c = Cloner(cfg["url"], out, cfg["depth"], cfg["max_pages"], 0.05 if cfg["game"] else 0.3, cfg["external"],
                       cfg["render"], cfg["strip"], lambda m: job["log"].append(m),
                       job["stop"], validator=public_url,
                       game=cfg["game"], game_wait=cfg["wait"], login=cfg["login"],
                       frame_cb=lambda b: job.__setitem__("frame", b))
            c.run()
            z = os.path.join(out, c.host.replace(":", "_") + ".zip")
            final = os.path.join(WORK, job["id"] + ".zip")
            shutil.move(z, final)
            job["zip"] = final
            job["name"] = c.host.replace(":", "_") + ".zip"
            job["status"] = "done"
        except Exception as e:
            job["log"].append(f"✗ {e}")
            job["status"] = "error"
        finally:
            shutil.rmtree(out, ignore_errors=True)


def janitor():
    while True:
        time.sleep(600)
        for jid, j in list(JOBS.items()):
            if time.time() - j["t"] > 3600:
                JOBS.pop(jid, None)
                try:
                    os.remove(os.path.join(WORK, jid + ".zip"))
                except OSError:
                    pass


threading.Thread(target=janitor, daemon=True).start()


@app.post("/api/start")
def api_start():
    if not authed():
        return jsonify(error="密碼錯誤"), 401
    d = request.get_json(silent=True) or {}
    url = (d.get("url") or "").strip()
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    if not public_url(url):
        return jsonify(error="網址無效或指向內網位址"), 400
    cfg = {
        "url": url,
        "depth": max(0, min(int(d.get("depth", 2)), MAX_DEPTH_CAP)),
        "max_pages": max(1, min(int(d.get("max_pages", 30)), MAX_PAGES_CAP)),
        "render": bool(d.get("render", True)),
        "external": bool(d.get("external", True)),
        "strip": bool(d.get("strip", True)),
        "game": bool(d.get("game", False)),
        "wait": max(5, min(int(d.get("wait", 30)), 120)),
    }
    if cfg["game"]:  # 遊戲模式：單頁、渲染、保留 script、抓外部素材
        cfg.update(depth=0, max_pages=1, render=True, strip=False, external=True)
    login = {"url": (d.get("login_url") or "").strip(), "user": (d.get("user") or "").strip(),
             "password": d.get("password") or "", "cookie": (d.get("cookie") or "").strip()}
    if login["url"] and not public_url(login["url"]):
        return jsonify(error="登入頁網址無效或指向內網位址"), 400
    cfg["login"] = login if any((login["user"], login["password"], login["cookie"])) else None
    jid = uuid.uuid4().hex
    job = {"id": jid, "status": "queued", "log": [], "frame": None, "stop": threading.Event(), "t": time.time()}
    JOBS[jid] = job
    threading.Thread(target=run_job, args=(job, cfg), daemon=True).start()
    return jsonify(id=jid)


@app.get("/api/status/<jid>")
def api_status(jid):
    if not authed():
        return jsonify(error="密碼錯誤"), 401
    j = JOBS.get(jid)
    if not j:
        return jsonify(error="任務不存在或已過期"), 404
    since = int(request.args.get("since", 0))
    return jsonify(status=j["status"], log=j["log"][since:], next=len(j["log"]))


@app.get("/api/frame/<jid>")
def api_frame(jid):
    if not authed():
        return "", 401
    j = JOBS.get(jid)
    if not j or not j.get("frame"):
        return "", 204
    return Response(j["frame"], mimetype="image/jpeg", headers={"Cache-Control": "no-store"})


@app.post("/api/stop/<jid>")
def api_stop(jid):
    if not authed():
        return jsonify(error="密碼錯誤"), 401
    j = JOBS.get(jid)
    if j:
        j["stop"].set()
    return jsonify(ok=True)


@app.get("/api/download/<jid>")
def api_download(jid):
    if not authed():
        return "密碼錯誤", 401
    j = JOBS.get(jid)
    if not j or j.get("status") != "done":
        return "尚未完成或已過期", 404
    return send_file(j["zip"], as_attachment=True, download_name=j["name"])


@app.get("/manifest.webmanifest")
def manifest():
    return jsonify(name="整站下載器", short_name="整站下載", start_url="/", display="standalone",
                   background_color="#ffffff", theme_color="#2563eb",
                   icons=[{"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
                          {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"}])


@app.get("/sw.js")
def sw():
    return Response("self.addEventListener('install',()=>self.skipWaiting());"
                    "self.addEventListener('fetch',()=>{});", mimetype="application/javascript")


@app.get("/icon-<int:size>.png")
def icon(size):
    return Response(png(min(max(size, 16), 512)), mimetype="image/png")


@app.get("/")
def index():
    return Response(PAGE, mimetype="text/html")


PAGE = """<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#2563eb"><meta name="apple-mobile-web-app-capable" content="yes">
<link rel="manifest" href="/manifest.webmanifest"><link rel="apple-touch-icon" href="/icon-180.png">
<title>整站下載器</title>
<style>
:root{--bg:#fff;--fg:#111827;--mut:#6b7280;--bd:#d1d5db;--card:#f3f4f6;--pri:#2563eb}
@media(prefers-color-scheme:dark){:root{--bg:#0f172a;--fg:#f1f5f9;--mut:#94a3b8;--bd:#334155;--card:#1e293b}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.5 system-ui,sans-serif;
padding:calc(env(safe-area-inset-top) + 16px) 16px calc(env(safe-area-inset-bottom) + 16px)}
h1{font-size:20px;margin:0 0 12px}
input[type=text],input[type=password],input[type=number]{width:100%;padding:12px;font-size:16px;color:var(--fg);
background:var(--card);border:1px solid var(--bd);border-radius:10px;margin-bottom:10px}
label.c{display:flex;gap:10px;align-items:center;padding:6px 0}
.row{display:flex;gap:10px}.row>div{flex:1}.row small{color:var(--mut)}
button,a.btn{display:block;width:100%;padding:14px;font-size:16px;border:0;border-radius:10px;text-align:center;
background:var(--pri);color:#fff;text-decoration:none;margin-top:10px}
button.sec{background:var(--card);color:var(--fg);border:1px solid var(--bd)}
button:disabled{opacity:.5}
pre{background:var(--card);border:1px solid var(--bd);border-radius:10px;padding:10px;height:260px;overflow:auto;
font-size:12px;white-space:pre-wrap;word-break:break-all;margin-top:12px}
[hidden]{display:none!important}
details{margin:6px 0}summary{padding:8px 0;color:var(--mut)}
#live{width:100%;border-radius:10px;border:1px solid var(--bd);margin-top:12px;background:#000}
#state{color:var(--mut);margin-top:8px}
</style></head><body>
<h1>整站下載器</h1>
<input id="pass" type="password" placeholder="存取密碼" autocomplete="current-password">
<input id="url" type="text" inputmode="url" placeholder="https://你的網誌網址" autocapitalize="off">
<div class="row"><div><small>爬取層數</small><input id="depth" type="number" value="2" min="0" max="3"></div>
<div><small>最多頁數</small><input id="maxp" type="number" value="30" min="1" max="100"></div></div>
<label class="c"><input id="render" type="checkbox" checked>用 Playwright 渲染（支援 JS 動態網站）</label>
<label class="c"><input id="ext" type="checkbox" checked>下載外部網域素材（CDN／字型）</label>
<label class="c"><input id="strip" type="checkbox" checked>渲染時移除 script（離線版較穩定）</label>
<details><summary>需要登入？（選填）</summary>
<input id="luser" type="text" placeholder="帳號" autocapitalize="off" autocomplete="off">
<input id="lpass" type="password" placeholder="密碼（只用於這次任務，不會儲存）" autocomplete="off">
<input id="lurl" type="text" inputmode="url" placeholder="登入頁網址（留空則用上面的網址）">
<input id="lcookie" type="text" placeholder="或貼上 Cookie：name=value; name2=value2">
</details>
<label class="c"><input id="game" type="checkbox">HTML5 遊戲模式（等待載入、保留 script、掃描素材）</label>
<div class="row"><div><small>遊戲載入等待秒數</small><input id="wait" type="number" value="30" min="5" max="120"></div></div>
<button id="go" onclick="start()">開始下載</button>
<button id="stop" class="sec" onclick="stopJob()" disabled>停止</button>
<div id="state"></div>
<a id="dl" class="btn" hidden>下載 ZIP</a>
<img id="live" hidden alt="即時畫面">
<pre id="log"></pre>
<script>
const $=id=>document.getElementById(id);
$('pass').value=localStorage.getItem('pw')||'';
let job=null,next=0,fu=null;
async function frame(){
  if(!job)return;
  try{const r=await fetch('/api/frame/'+job,{headers:{'X-Pass':$('pass').value}});
    if(r.status===200){const u=URL.createObjectURL(await r.blob());$('live').src=u;$('live').hidden=false;
      if(fu)URL.revokeObjectURL(fu);fu=u}}catch(e){}
}
if('serviceWorker' in navigator)navigator.serviceWorker.register('/sw.js');
const hdr=()=>({'Content-Type':'application/json','X-Pass':$('pass').value});
function busy(b){$('go').disabled=b;$('stop').disabled=!b}
async function start(){
  localStorage.setItem('pw',$('pass').value);
  $('log').textContent='';next=0;$('dl').hidden=true;$('live').hidden=true;
  const body={url:$('url').value.trim(),depth:+$('depth').value,max_pages:+$('maxp').value,
    render:$('render').checked,external:$('ext').checked,strip:$('strip').checked,game:$('game').checked,wait:+$('wait').value,
    login_url:$('lurl').value,user:$('luser').value,password:$('lpass').value,cookie:$('lcookie').value};
  if(!body.url){alert('請輸入網址');return}
  const r=await fetch('/api/start',{method:'POST',headers:hdr(),body:JSON.stringify(body)});
  const j=await r.json();
  if(!r.ok){alert(j.error||'錯誤');return}
  job=j.id;$('lpass').value='';busy(true);poll();
}
async function stopJob(){await fetch('/api/stop/'+job,{method:'POST',headers:hdr()});$('state').textContent='停止中…'}
async function poll(){
  let j;
  try{const r=await fetch(`/api/status/${job}?since=${next}`,{headers:hdr()});j=await r.json();
    if(!r.ok){$('state').textContent=j.error;busy(false);return}}
  catch(e){setTimeout(poll,2000);return}
  if(j.log.length){$('log').textContent+=j.log.join('\\n')+'\\n';$('log').scrollTop=1e9}
  next=j.next;frame();
  $('state').textContent={queued:'排隊中…',running:'下載中…',done:'完成 ✔',error:'失敗',stopped:'已停止'}[j.status]||j.status;
  if(j.status==='done'){$('dl').href=`/api/download/${job}?p=${encodeURIComponent($('pass').value)}`;$('dl').hidden=false;busy(false);return}
  if(j.status==='error'||j.status==='stopped'){busy(false);return}
  setTimeout(poll,1000);
}
</script></body></html>"""

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
