#!/usr/bin/env python3
"""
remote.py — 遠端瀏覽器：手機遙控伺服器上的 Chromium（點擊／捲動／輸入），
同時把整個過程中瀏覽器收到的所有檔案錄下來。

輸出 ZIP：
    raw/<host>/<path>   每個 GET 200 回應的原始內容（圖片、JS、JSON、wasm、音效…）
    rendered/<host>/…   每次頁面載入完成時、以及結束時的 DOM 快照
    session.jsonl       操作紀錄（輸入的文字只記字數，不記內容）
    manifest.json       所有請求清單（含沒存檔的 POST 等）與對應檔案
    structure.txt       raw/ 檔案樹
"""
import base64
import hashlib
import json
import os
import queue
import re
import time
import zipfile
from urllib.parse import unquote, urlparse

from cloner import UA

KEYS = {"Enter", "Backspace", "Tab", "Escape", "Delete", "Home", "End", "PageUp", "PageDown",
        "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight"}
MAX_FILE = 100 * 1024 * 1024


def clamp(v, lo, hi):
    try:
        return max(lo, min(int(v), hi))
    except (TypeError, ValueError):
        return lo


class RemoteSession:
    def __init__(self, start, out, log, stop, inbox, validator=None, frame_cb=None, cur_cb=None,
                 activity=None, tabs_cb=None, click_cb=None, vw=800, vh=1000, idle=300, hard=1800, cap_mb=500):
        self.start, self.out, self.log, self.stop, self.inbox = start, out, log, stop, inbox
        self.validator, self.frame_cb, self.cur_cb = validator, frame_cb, cur_cb
        self.tabs_cb, self.pages, self.pid = tabs_cb, {}, 0
        self.click_cb, self.nclick = click_cb, 0
        self.activity = activity or (lambda: 0)
        self.vw, self.vh = clamp(vw, 320, 1920), clamp(vh, 320, 1920)
        self.idle, self.hard, self.cap = idle, hard, cap_mb * 1024 * 1024
        self.host = (urlparse(start).netloc or "remote").replace(":", "_")
        self.page = self.ctx = None
        self.index, self.events, self.bytes, self.full = [], [], 0, False
        self.t0 = self.last_in = time.time()
        self.last_frame, self.snap_err = 0, False

    # ---------- recording ----------
    def local(self, url, is_doc):
        p = urlparse(url)
        path = unquote(p.path) or "/"
        if path.endswith("/"):
            path += "index.html"
        elif is_doc and "." not in os.path.basename(path):
            path += ".html"
        if p.query and is_doc:  # 頁面用查詢字串區分；素材則去掉 ?v=3 方便離線讀取
            root, ext = os.path.splitext(path)
            path = f"{root}_{hashlib.md5(p.query.encode()).hexdigest()[:8]}{ext}"
        path = re.sub(r'[<>:"|?*\\]', "_", path)
        parts = [x for x in path.split("/") if x not in ("", ".", "..")]
        if parts and len(parts[-1]) > 120:
            parts[-1] = hashlib.md5(parts[-1].encode()).hexdigest() + os.path.splitext(parts[-1])[1][:10]
        return p.netloc.replace(":", "_") + "/" + "/".join(parts)

    def save(self, folder, rel, data):
        path = os.path.join(self.out, folder, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data if isinstance(data, bytes) else data.encode("utf-8"))

    def on_resp(self, r):
        try:
            req, url = r.request, r.url
            if not url.startswith(("http://", "https://")) or len(self.index) > 50000:
                return
            e = {"t": round(time.time() - self.t0, 2), "method": req.method, "url": url,
                 "status": r.status, "type": req.resource_type}
            if req.method == "GET" and r.status == 200:
                if self.bytes >= self.cap:
                    if not self.full:
                        self.full = True
                        self.log("⚠ 已達容量上限，之後的檔案不再存檔（仍可繼續瀏覽）")
                else:
                    b = r.body()
                    if len(b) <= MAX_FILE:
                        rel = self.local(url, req.resource_type == "document")
                        self.save("raw", rel, b)
                        self.bytes += len(b)
                        e["file"], e["size"] = "raw/" + rel, len(b)
                        self.log(f"  ↓ {url}")
            self.index.append(e)
        except Exception:
            pass

    def snapshot(self, page):
        try:
            if page.url.startswith(("http://", "https://")):
                self.save("rendered", self.local(page.url, True), page.content())
        except Exception:
            pass

    def ev(self, kind, **kw):
        self.events.append({"t": round(time.time() - self.t0, 2), "ev": kind, **kw})

    # ---------- browser ----------
    def attach(self, page):
        self.page = page  # 新分頁／彈出視窗會成為目前操作的分頁
        self.pid += 1
        self.pages[self.pid] = page
        page.on("load", lambda: self.snapshot(page))
        self.start_cast(page)

        def nav(frame):
            if frame == page.main_frame:
                self.ev("navigate", url=frame.url)
                if self.cur_cb:
                    self.cur_cb(frame.url)
        page.on("framenavigated", nav)
        page.on("close", lambda: self.on_close(page))

    def on_close(self, page):
        if self.page is page:
            alive = [p for p in self.ctx.pages if not p.is_closed() and p is not page]
            if alive:
                self.page = alive[-1]
        self.push_tabs()

    def push_tabs(self):
        if not self.tabs_cb:
            return
        try:
            self.tabs_cb([{"i": i, "url": p.url, "on": p is self.page}
                          for i, p in list(self.pages.items()) if not p.is_closed()])
        except Exception:
            pass

    def switch(self, pg):
        self.page = pg
        pg.bring_to_front()
        self.snap()  # screencast 只在畫面變動時推送，切換時先補一張
        if self.cur_cb:
            self.cur_cb(pg.url)

    def start_cast(self, page):
        """用 CDP screencast 讓瀏覽器主動推送畫面（比反覆截圖穩，重的遊戲頁面也行）"""
        try:
            cdp = self.ctx.new_cdp_session(page)

            def on_frame(p):
                try:
                    if page is self.page and self.frame_cb:
                        self.last_frame = time.time()
                        self.frame_cb(base64.b64decode(p["data"]))
                    cdp.send("Page.screencastFrameAck", {"sessionId": p["sessionId"]})
                except Exception:
                    pass
            cdp.on("Page.screencastFrame", on_frame)
            cdp.send("Page.startScreencast", {"format": "jpeg", "quality": 55, "maxWidth": self.vw,
                                              "maxHeight": self.vh, "everyNthFrame": 1})
        except Exception as e:
            self.log(f"⚠ 即時畫面串流啟動失敗，改用截圖 ({type(e).__name__})")

    @staticmethod
    def mem():
        try:
            cur = int(open("/sys/fs/cgroup/memory.current").read())
            mx = open("/sys/fs/cgroup/memory.max").read().strip()
            return f"{cur // 1048576} MB / " + (f"{int(mx) // 1048576} MB" if mx.isdigit() else "無上限")
        except Exception:
            return None

    def snap(self):
        """備援：長時間沒收到串流畫面時，主動截一張"""
        if not self.frame_cb:
            return
        try:
            self.frame_cb(self.page.screenshot(type="jpeg", quality=55, timeout=8000))
            self.last_frame = time.time()
        except Exception as e:
            if not self.snap_err:
                self.snap_err = True
                self.log(f"⚠ 截圖失敗：{str(e).splitlines()[0][:120]}")

    def goto(self, url):
        url = (url or "").strip()
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        if self.validator and not self.validator(url):
            self.log("✗ 網址無效或指向內網位址")
            return
        try:
            self.page.goto(url, wait_until="domcontentloaded", timeout=45000)
        except Exception as e:
            self.log(f"✗ 開啟失敗 {url} ({type(e).__name__})")

    def handle(self, ev):
        t, pg = ev.get("t"), self.page
        if t in ("tab", "closetab"):
            target = self.pages.get(clamp(ev.get("i"), 0, 10 ** 6))
            if target and not target.is_closed():
                self.ev(t, i=ev.get("i"))
                if t == "tab":
                    self.switch(target)
                elif sum(1 for p in self.pages.values() if not p.is_closed()) > 1:
                    target.close()
                    self.switch(self.page)
            self.push_tabs()
            return
        if t == "newtab":
            self.ev(t)
            self.ctx.new_page()  # attach() 會把它設為目前分頁
            self.push_tabs()
            return
        x, y = clamp(ev.get("x"), 0, self.vw), clamp(ev.get("y"), 0, self.vh)
        if t == "click":
            self.ev("click", x=x, y=y)
            pg.mouse.click(x, y)
            self.nclick += 1  # 點擊真的執行完才回報，給網頁顯示「已確認」
            if self.click_cb:
                self.click_cb(f"{self.nclick},{x},{y}")
        elif t == "scroll":
            dx, dy = clamp(ev.get("dx", 0) + 5000, 0, 10000) - 5000, clamp(ev.get("dy", 0) + 5000, 0, 10000) - 5000
            self.ev("scroll", x=x, y=y, dx=dx, dy=dy)
            pg.mouse.move(x, y)
            pg.mouse.wheel(dx, dy)
        elif t == "text":
            s = str(ev.get("text", ""))[:500]
            self.ev("text", chars=len(s))  # 內容可能是密碼，不記錄
            pg.keyboard.insert_text(s)
        elif t == "key":
            k = str(ev.get("key", ""))
            if k in KEYS or len(k) == 1:
                self.ev("key", key=k if k in KEYS else "char")
                pg.keyboard.press(k)
        elif t == "goto":
            self.ev("goto", url=str(ev.get("url", ""))[:500])
            self.goto(ev.get("url"))
        elif t in ("back", "forward", "reload"):
            self.ev(t)
            getattr(pg, {"back": "go_back", "forward": "go_forward", "reload": "reload"}[t])(
                wait_until="domcontentloaded", timeout=45000)

    def run(self):
        from playwright.sync_api import sync_playwright
        pw = sync_playwright().start()
        try:
            browser = pw.chromium.launch(args=["--disable-dev-shm-usage", "--disable-extensions", "--disable-background-networking",
                                                "--mute-audio"])
            self.ctx = browser.new_context(user_agent=UA, viewport={"width": self.vw, "height": self.vh})
            if self.validator:
                self.ctx.route("**/*", lambda route: route.continue_()
                               if self.validator(route.request.url) else route.abort())
            self.ctx.on("response", self.on_resp)
            self.ctx.on("page", self.attach)
            self.ctx.new_page()
            self.log(f"🖥 遠端瀏覽器已啟動（{self.vw}×{self.vh}），點畫面操作；按「停止」結束並打包")
            self.goto(self.start)
            last = tabs_at = mem_at = 0
            while not self.stop.is_set():
                now = time.time()
                if now - self.t0 > self.hard:
                    self.log("⏱ 已達時間上限，自動結束")
                    break
                if now - max(self.last_in, self.activity()) > self.idle:
                    self.log("⏱ 閒置過久，自動結束")
                    break
                try:
                    ev = self.inbox.get_nowait()
                except queue.Empty:
                    ev = None
                try:
                    if ev:
                        self.last_in = time.time()
                        self.handle(ev)
                    else:
                        self.page.wait_for_timeout(100)  # 同時讓 Playwright 處理回應事件
                except Exception as e:
                    self.log(f"⚠ 操作失敗 ({type(e).__name__})")
                if time.time() - mem_at > 30:  # 定期回報記憶體，方便判斷是否因記憶體不足被系統終止
                    mem_at = time.time()
                    if self.mem():
                        self.log(f"🧠 容器記憶體 {self.mem()}")
                if time.time() - tabs_at > 1:
                    self.push_tabs()
                    tabs_at = time.time()
                if time.time() - self.last_frame > 2 and time.time() - last > 2:
                    self.snap()
                    last = time.time()
            for p in list(self.ctx.pages):
                self.snapshot(p)
            self.ctx.close()
            browser.close()
        finally:
            pw.stop()
        self.finish()

    def finish(self):
        os.makedirs(self.out, exist_ok=True)
        with open(os.path.join(self.out, "manifest.json"), "w", encoding="utf-8") as f:
            json.dump({"start": self.start, "viewport": [self.vw, self.vh], "requests": self.index},
                      f, ensure_ascii=False, indent=1)
        with open(os.path.join(self.out, "session.jsonl"), "w", encoding="utf-8") as f:
            for e in self.events:
                f.write(json.dumps(e, ensure_ascii=False) + "\n")
        lines, root = [], os.path.join(self.out, "raw")
        for dp, dn, fn in os.walk(root):
            dn.sort()
            lvl = os.path.relpath(dp, root).count(os.sep) if dp != root else -1
            if dp != root:
                lines.append("    " * lvl + "📁 " + os.path.basename(dp) + "/")
            lines += ["    " * (lvl + 1) + "📄 " + f for f in sorted(fn)]
        with open(os.path.join(self.out, "structure.txt"), "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        with zipfile.ZipFile(os.path.join(self.out, self.host + ".zip"), "w", zipfile.ZIP_DEFLATED) as z:
            for folder in ("raw", "rendered"):
                for dp, _, fn in os.walk(os.path.join(self.out, folder)):
                    for f in fn:
                        full = os.path.join(dp, f)
                        z.write(full, os.path.relpath(full, self.out))
            for extra in ("session.jsonl", "manifest.json", "structure.txt"):
                z.write(os.path.join(self.out, extra), extra)
        n = sum(1 for e in self.index if e.get("file"))
        self.log(f"\n✔ 完成：錄到 {n} 個檔案（{self.bytes // 1024} KB）、{len(self.events)} 個操作")
