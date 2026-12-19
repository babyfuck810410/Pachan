#!/usr/bin/env python3
"""整站下載器 — 手機網頁版（PWA）後端。部署方式見 README.md"""
import hmac
import ipaddress
import os
import queue
import secrets
import shutil
import socket
import struct
import tempfile
import threading
import time
import uuid
import zlib
from contextlib import contextmanager
from urllib.parse import urlparse

from flask import Flask, Response, jsonify, request, send_file

from cloner import Cloner
from remote import RemoteSession

app = Flask(__name__)

PASSWORD = os.environ.get("ACCESS_PASSWORD") or secrets.token_urlsafe(8)
if not os.environ.get("ACCESS_PASSWORD"):
    print(f"[!] 未設定 ACCESS_PASSWORD，本次臨時密碼: {PASSWORD}", flush=True)
MAX_PAGES_CAP = int(os.environ.get("MAX_PAGES_CAP", "100"))
MAX_DEPTH_CAP = int(os.environ.get("MAX_DEPTH_CAP", "3"))
REMOTE_MAX_MB = int(os.environ.get("REMOTE_MAX_MB", "500"))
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


@contextmanager
def slot(job):
    """排隊取得執行權；排隊中按停止可立即取消"""
    while not LOCK.acquire(timeout=1):
        if job["stop"].is_set():
            yield False
            return
    try:
        yield True
    finally:
        LOCK.release()


def run_job(job, cfg):
    with slot(job) as ok:
        if not ok or job["stop"].is_set():
            job["status"] = "stopped"
            return
        job["status"] = "running"
        out = os.path.join(WORK, job["id"])
        try:
            if cfg["remote"]:
                c = RemoteSession(cfg["url"], out, lambda m: job["log"].append(m), job["stop"], job["inbox"],
                                  validator=public_url, frame_cb=lambda b: job.__setitem__("frame", b),
                                  cur_cb=lambda u: job.__setitem__("cur", u),
                                  activity=lambda: job["seen"], tabs_cb=lambda t: job.__setitem__("tabs", t),
                                  click_cb=lambda c: job.__setitem__("click", c), vw=cfg["vw"], vh=cfg["vh"],
                                  cap_mb=REMOTE_MAX_MB)
            else:
                c = Cloner(cfg["url"], out, cfg["depth"], cfg["max_pages"], 0.05 if cfg["game"] else 0.3,
                           cfg["external"], cfg["render"], cfg["strip"], lambda m: job["log"].append(m),
                           job["stop"], validator=public_url,
                           game=cfg["game"], game_wait=cfg["wait"], login=cfg["login"],
                           frame_cb=lambda b: job.__setitem__("frame", b))
            c.run()
            z = os.path.join(out, c.host.replace(":", "_") + ".zip")
            final = os.path.join(WORK, job["id"] + ".zip")
            shutil.move(z, final)
            job["zip"] = final
            job["name"] = c.host.replace(":", "_") + ".zip"
            with open(final + ".name", "w", encoding="utf-8") as f:
                f.write(job["name"])
            job["t"] = time.time()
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
            if j["status"] in ("queued", "running"):
                continue  # 執行中的任務不清理（t 是最後一次被網頁查詢的時間）
            if time.time() - j["t"] > 3600:
                JOBS.pop(jid, None)
                for ext in (".zip", ".zip.name"):
                    try:
                        os.remove(os.path.join(WORK, jid + ext))
                    except OSError:
                        pass


def restore():
    """伺服器重啟後，把磁碟上已完成的 ZIP 還原成可下載的任務"""
    now = time.time()
    for fn in os.listdir(WORK):
        p = os.path.join(WORK, fn)
        if not (fn.endswith(".zip") and os.path.exists(p + ".name")) or now - os.path.getmtime(p) > 86400:
            continue
        jid = fn[:-4]
        JOBS[jid] = {"id": jid, "status": "done", "log": ["（伺服器重啟後已還原此任務）"], "frame": None,
                     "stop": threading.Event(), "t": now, "remote": False, "inbox": queue.Queue(),
                     "seen": now, "cur": "", "tabs": [], "click": "", "zip": p,
                     "name": open(p + ".name", encoding="utf-8").read().strip() or "site.zip"}


restore()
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
        "remote": bool(d.get("remote", False)),
        "vw": max(320, min(int(d.get("vw", 800)), 1920)),
        "vh": max(320, min(int(d.get("vh", 1000)), 1920)),
    }
    if cfg["game"]:  # 遊戲模式：單頁、渲染、保留 script、抓外部素材
        cfg.update(depth=0, max_pages=1, render=True, strip=False, external=True)
    login = {"url": (d.get("login_url") or "").strip(), "user": (d.get("user") or "").strip(),
             "password": d.get("password") or "", "cookie": (d.get("cookie") or "").strip()}
    if login["url"] and not public_url(login["url"]):
        return jsonify(error="登入頁網址無效或指向內網位址"), 400
    cfg["login"] = login if any((login["user"], login["password"], login["cookie"])) else None
    if cfg["remote"]:  # 單人工具：新的遠端瀏覽器會結束舊的遠端任務，避免卡在排隊
        for old in JOBS.values():
            if old["remote"] and old["status"] in ("queued", "running"):
                old["stop"].set()
    jid = uuid.uuid4().hex
    job = {"id": jid, "status": "queued", "log": [], "frame": None, "stop": threading.Event(), "t": time.time(),
           "remote": cfg["remote"], "inbox": queue.Queue(maxsize=200), "seen": time.time(), "cur": "", "tabs": [], "click": ""}
    JOBS[jid] = job
    threading.Thread(target=run_job, args=(job, cfg), daemon=True).start()
    return jsonify(id=jid)


@app.get("/api/status/<jid>")
def api_status(jid):
    if not authed():
        return jsonify(error="密碼錯誤"), 401
    j = JOBS.get(jid)
    if not j:
        return jsonify(error="任務不存在：伺服器可能已重啟（常見原因是記憶體不足被系統終止），或任務已過期"), 404
    j["t"] = time.time()
    since = int(request.args.get("since", 0))
    return jsonify(status=j["status"], log=j["log"][since:], next=len(j["log"]), cur=j["cur"], tabs=j["tabs"])


@app.get("/api/frame/<jid>")
def api_frame(jid):
    if not authed():
        return "", 401
    j = JOBS.get(jid)
    if j:
        j["seen"] = time.time()
    if not j or not j.get("frame"):
        return "", 204
    return Response(j["frame"], mimetype="image/jpeg", headers={"Cache-Control": "no-store", "X-Click": j.get("click", "")})


@app.post("/api/input/<jid>")
def api_input(jid):
    if not authed():
        return jsonify(error="密碼錯誤"), 401
    j = JOBS.get(jid)
    if not j or not j["remote"] or j["status"] != "running":
        return jsonify(error="遠端瀏覽器未在執行"), 409
    try:
        j["inbox"].put_nowait(request.get_json(silent=True) or {})
    except queue.Full:
        return jsonify(error="操作太快"), 429
    j["seen"] = time.time()
    return jsonify(ok=True)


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
    j["t"] = time.time()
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
.rip{position:absolute;width:36px;height:36px;margin:-18px 0 0 -18px;border-radius:50%;border:3px solid;pointer-events:none;animation:rp .7s ease-out forwards}
.rip.wait{border-color:#f59e0b}.rip.ok{border-color:#22c55e}
@keyframes rp{from{transform:scale(.4);opacity:1}to{transform:scale(1.4);opacity:0}}
@media(prefers-reduced-motion:reduce){.rip{animation-duration:.01s}}
#tabs{display:flex;gap:8px;overflow-x:auto;margin-bottom:10px}
#tabs button{width:auto;margin:0;padding:10px 14px;white-space:nowrap;flex:none}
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
<label class="c"><input id="remote" type="checkbox">遠端瀏覽器（手動操作畫面，同時錄下所有檔案）</label>
<select id="vp" style="width:100%;padding:12px;font-size:16px;color:var(--fg);background:var(--card);border:1px solid var(--bd);border-radius:10px;margin-bottom:10px">
<option value="480x860">遠端畫面：手機 480×860</option><option value="800x1000" selected>遠端畫面：平板 800×1000</option><option value="1280x720">遠端畫面：桌機 1280×720</option></select>
<button id="go" onclick="start()">開始下載</button>
<button id="stop" class="sec" onclick="stopJob()" disabled>停止</button>
<div id="state"></div>
<a id="dl" class="btn" hidden>下載 ZIP</a>
<div id="rc" hidden>
<div id="tabs"></div>
<div class="row"><button class="sec" onclick="send({t:'back'})">上一頁</button><button class="sec" onclick="send({t:'forward'})">下一頁</button><button class="sec" onclick="send({t:'reload'})">重新整理</button></div>
<input id="addr" type="text" inputmode="url" autocapitalize="off" placeholder="網址" style="margin-top:10px">
<button class="sec" style="margin-top:0" onclick="goAddr()">前往</button>
</div>
<div id="stage" style="position:relative;line-height:0">
<img id="live" hidden alt="即時畫面" tabindex="0" style="touch-action:none;user-select:none;-webkit-user-select:none;outline:none">
<svg id="cur" width="22" height="22" viewBox="0 0 22 22" style="position:absolute;display:none;pointer-events:none"><path d="M2 2 L2 17 L6 13 L9 20 L12 19 L9 12 L15 12 Z" fill="#fff" stroke="#000" stroke-width="1.5" stroke-linejoin="round"/></svg>
</div>
<div id="ck" style="color:var(--mut);font-size:13px;min-height:20px"></div>
<div id="rk" hidden>
<input id="kt" type="text" placeholder="要輸入到畫面的文字" autocomplete="off" style="margin-top:10px">
<div class="row"><button onclick="sendText()">送出文字</button><button class="sec" onclick="key('Enter')">Enter</button><button class="sec" onclick="key('Backspace')">刪除</button><button class="sec" onclick="key('Tab')">Tab</button></div>
</div>
<pre id="log"></pre>
<script>
const $=id=>document.getElementById(id);
$('pass').value=localStorage.getItem('pw')||'';
let job=null,next=0,fu=null;
async function frame(){
  if(!job)return;
  try{const r=await fetch('/api/frame/'+job,{headers:{'X-Pass':$('pass').value}});
    if(r.status===200){ack(r.headers.get('X-Click'));const u=URL.createObjectURL(await r.blob());$('live').src=u;$('live').hidden=false;
      if(fu)URL.revokeObjectURL(fu);fu=u}}catch(e){}
}
let rem=false,VW=800,VH=1000,chain=Promise.resolve(),acc=null,pd=null;
const L=$('live');
function send(ev){chain=chain.then(()=>fetch('/api/input/'+job,{method:'POST',headers:hdr(),body:JSON.stringify(ev)})).catch(()=>{})}
function flush(){if(acc){send(Object.assign({t:'scroll'},acc));acc=null}}
setInterval(flush,80);
let lastTabs='';
function renderTabs(ts){const sig=JSON.stringify(ts);if(sig===lastTabs)return;lastTabs=sig;
  const box=$('tabs');box.textContent='';
  ts.forEach(t=>{let h='';try{h=new URL(t.url).host}catch(e){}
    const b=document.createElement('button');b.className=t.on?'':'sec';b.textContent=h||'新分頁';
    b.onclick=()=>{send({t:'tab',i:t.i});renderTabs(ts.map(x=>Object.assign({},x,{on:x.i===t.i})))};box.appendChild(b);
    if(t.on&&ts.length>1){const x=document.createElement('button');x.className='sec';x.textContent='✕';
      x.onclick=()=>send({t:'closetab',i:t.i});box.appendChild(x)}});
  const n=document.createElement('button');n.className='sec';n.textContent='＋';n.onclick=()=>send({t:'newtab'});box.appendChild(n)}
let ackN=0;
function place(el,p){el.style.left=(L.offsetLeft+p.x/VW*L.clientWidth)+'px';el.style.top=(L.offsetTop+p.y/VH*L.clientHeight)+'px'}
function showCur(p){const c=$('cur');c.style.display='block';place(c,p)}
function ripple(p,ok){const r=document.createElement('div');r.className='rip '+(ok?'ok':'wait');place(r,p);$('stage').appendChild(r);setTimeout(()=>r.remove(),700)}
function ack(h){if(!h)return;const a=h.split(',').map(Number);if(a[0]===ackN)return;ackN=a[0];
  const p={x:a[1],y:a[2]};showCur(p);ripple(p,true);$('ck').textContent='✔ 伺服器已點擊 ('+a[1]+', '+a[2]+')'}
function key(k){send({t:'key',key:k})}
function sendText(){const v=$('kt').value;if(v){send({t:'text',text:v});$('kt').value=''}}
function goAddr(){send({t:'goto',url:$('addr').value.trim()})}
function pt(e){const r=L.getBoundingClientRect();return{x:Math.round((e.clientX-r.left)/r.width*VW),y:Math.round((e.clientY-r.top)/r.height*VH)}}
function addScroll(p,dx,dy){if(acc){acc.dx+=dx;acc.dy+=dy;acc.x=p.x;acc.y=p.y}else acc={x:p.x,y:p.y,dx:dx,dy:dy}}
async function frameLoop(){while(rem&&job){await frame();await new Promise(r=>setTimeout(r,250))}}
function remoteUI(on){rem=on;if(!on){$('cur').style.display='none';$('ck').textContent=''}$('rc').hidden=$('rk').hidden=!on}
L.addEventListener('pointerdown',e=>{if(!rem)return;L.focus();L.setPointerCapture(e.pointerId);
  pd={sx:e.clientX,sy:e.clientY,lx:e.clientX,ly:e.clientY,moved:false};e.preventDefault()});
L.addEventListener('pointermove',e=>{if(!pd)return;
  if(Math.hypot(e.clientX-pd.sx,e.clientY-pd.sy)>8)pd.moved=true;
  showCur(pt(e));
  if(pd.moved){const k=VW/L.getBoundingClientRect().width;
    addScroll(pt(e),Math.round((pd.lx-e.clientX)*k),Math.round((pd.ly-e.clientY)*k));pd.lx=e.clientX;pd.ly=e.clientY}});
L.addEventListener('pointerup',e=>{if(!pd)return;if(!pd.moved){flush();const p=pt(e);showCur(p);ripple(p,false);$('ck').textContent='… 已送出點擊 ('+p.x+', '+p.y+')，等待伺服器確認';send(Object.assign({t:'click'},p))}pd=null});
L.addEventListener('pointercancel',()=>{pd=null});
L.addEventListener('wheel',e=>{if(!rem)return;e.preventDefault();addScroll(pt(e),Math.round(e.deltaX),Math.round(e.deltaY))},{passive:false});
L.addEventListener('keydown',e=>{if(!rem||e.ctrlKey||e.metaKey||e.altKey)return;
  const sp=['Enter','Backspace','Tab','Escape','Delete','Home','End','PageUp','PageDown','ArrowUp','ArrowDown','ArrowLeft','ArrowRight'];
  if(e.key.length===1||sp.includes(e.key)){send({t:'key',key:e.key});e.preventDefault()}});
if('serviceWorker' in navigator)navigator.serviceWorker.register('/sw.js');
const hdr=()=>({'Content-Type':'application/json','X-Pass':$('pass').value});
function busy(b){$('go').disabled=b;$('stop').disabled=!b}
async function start(){
  localStorage.setItem('pw',$('pass').value);
  $('log').textContent='';next=0;$('dl').hidden=true;$('live').hidden=true;
  const vp=$('vp').value.split('x');VW=+vp[0];VH=+vp[1];
  const body={remote:$('remote').checked,vw:VW,vh:VH,url:$('url').value.trim(),depth:+$('depth').value,max_pages:+$('maxp').value,
    render:$('render').checked,external:$('ext').checked,strip:$('strip').checked,game:$('game').checked,wait:+$('wait').value,
    login_url:$('lurl').value,user:$('luser').value,password:$('lpass').value,cookie:$('lcookie').value};
  if(!body.url){alert('請輸入網址');return}
  const r=await fetch('/api/start',{method:'POST',headers:hdr(),body:JSON.stringify(body)});
  const j=await r.json();
  if(!r.ok){alert(j.error||'錯誤');return}
  job=j.id;$('lpass').value='';busy(true);rem=$('remote').checked;poll();if(rem)frameLoop();
}
async function stopJob(){await fetch('/api/stop/'+job,{method:'POST',headers:hdr()});$('state').textContent='停止中…'}
async function poll(){
  let j;
  try{const r=await fetch(`/api/status/${job}?since=${next}`,{headers:hdr()});j=await r.json();
    if(!r.ok){remoteUI(false);$('state').textContent=j.error;busy(false);return}}
  catch(e){setTimeout(poll,2000);return}
  if(j.log.length){$('log').textContent+=j.log.join('\\n')+'\\n';$('log').scrollTop=1e9}
  next=j.next;if(rem&&j.status==='running'){$('rc').hidden=$('rk').hidden=false;renderTabs(j.tabs||[])}if(!rem)frame();
  if(j.cur&&document.activeElement!==$('addr'))$('addr').value=j.cur;
  $('state').textContent={queued:'排隊中…（前一個任務結束後才會開始，可按停止取消）',running:'下載中…',done:'完成 ✔',error:'失敗',stopped:'已停止'}[j.status]||j.status;
  if(j.status==='done'){remoteUI(false);$('dl').href=`/api/download/${job}?p=${encodeURIComponent($('pass').value)}`;$('dl').hidden=false;busy(false);return}
  if(j.status==='error'||j.status==='stopped'){remoteUI(false);busy(false);return}
  setTimeout(poll,1000);
}
</script></body></html>"""

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
