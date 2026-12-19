#!/usr/bin/env python3
"""
cloner.py — 爬取核心（供 app.py 使用）

安裝:
    pip install requests beautifulsoup4 playwright
    playwright install chromium

執行:
    python site_downloader_gui.py

輸出（在你選的資料夾內）:
    raw/        原生代碼（伺服器回傳的原始 HTML/CSS/JS，未修改）
    rendered/   Playwright 渲染後的 HTML（未修改，僅渲染模式）
    site/       連結改為相對路徑，可離線開啟
    structure.txt  整站結構樹
    manifest.json  網址對照表
    <host>.zip     打包檔
"""
import hashlib
import json
import os
import re
import threading
import time
import zipfile
from urllib.parse import urljoin, urlparse, unquote, urldefrag

import requests
from bs4 import BeautifulSoup

CSS_URL = re.compile(r'url\(\s*([\'"]?)(.*?)\1\s*\)', re.I)
CSS_IMPORT = re.compile(r'@import\s+([\'"])(.*?)\1', re.I)
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
SKIP_REL = {"canonical", "alternate", "next", "prev", "author", "dns-prefetch", "preconnect"}
SCROLL_JS = """async () => {
  await new Promise(res => {
    let y = 0, n = 0;
    const t = setInterval(() => {
      window.scrollBy(0, 600); y += 600; n++;
      if (y >= document.body.scrollHeight || n > 40) { clearInterval(t); res(); }
    }, 150);
  });
}"""


SCAN_EXT = (".js", ".json", ".html", ".htm", ".xml", ".atlas", ".txt")
EXT_RE = re.compile(
    r"""["'`]([\w\-./%@+ ]{1,200}\.(?:png|jpe?g|gif|webp|svg|mp3|ogg|wav|m4a|mp4|webm|json|atlas|xml|wasm|bin|data|glb|gltf|fnt|ttf|woff2?|txt|csv|tmx|mem|pck|js|html?)(?:\?[^"'`\s]*)?)["'`]""",
    re.I)


class Cloner:
    def __init__(self, start, out, depth, max_pages, delay, external,
                 render, strip_scripts, log, stop, validator=None, game=False, game_wait=30, login=None, frame_cb=None):
        self.start = urldefrag(start)[0]
        self.host = urlparse(self.start).netloc
        self.out, self.depth, self.max_pages = out, depth, max_pages
        self.delay, self.external = delay, external
        self.render, self.strip_scripts = render, strip_scripts
        self.log, self.stop = log, stop
        self.validator = validator
        self.s = requests.Session()
        self.s.headers["User-Agent"] = UA
        self.pages, self.assets, self.parsed = {}, {}, []
        self.game, self.game_wait = game, game_wait
        self.bodies, self.scan_queue, self.scan_budget, self.quiet = {}, [], 1500, False
        self.s.headers["Referer"] = self.start
        self.login = login or {}
        self.frame_cb = frame_cb

    # ---------- helpers ----------
    def local_path(self, url, is_page=False):
        p = urlparse(url)
        path = unquote(p.path) or "/"
        if path.endswith("/"):
            path += "index.html"
        elif is_page and "." not in os.path.basename(path):
            path += ".html"
        if p.query and not self.game:
            root, ext = os.path.splitext(path)
            path = f"{root}_{hashlib.md5(p.query.encode()).hexdigest()[:8]}{ext}"
        path = re.sub(r'[<>:"|?*\\]', "_", path).lstrip("/")
        if p.netloc == self.host:
            return path
        return f"_external/{p.netloc.replace(':', '_')}/{path}"

    @staticmethod
    def rel(from_local, to_local):
        base = os.path.dirname(from_local) or "."
        return os.path.relpath(to_local, base).replace(os.sep, "/")

    def get(self, url):
        try:
            time.sleep(self.delay)
            for _ in range(6):
                if self.validator and not self.validator(url):
                    raise ValueError("blocked address")
                r = self.s.get(url, timeout=20, allow_redirects=False)
                if r.is_redirect and r.headers.get("location"):
                    url = urljoin(url, r.headers["location"])
                    continue
                break
            r.raise_for_status()
            return r
        except Exception as e:
            if not self.quiet:
                self.log(f"  ✗ {url} ({e})")
            return None

    def save(self, folder, local, data):
        path = os.path.join(self.out, folder, local)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if isinstance(data, bytes):
            with open(path, "wb") as f:
                f.write(data)
        else:
            with open(path, "w", encoding="utf-8") as f:
                f.write(data)

    # ---------- assets ----------
    def asset(self, url, from_local):
        url = urldefrag(url)[0]
        if self.stop.is_set() or not url.startswith(("http://", "https://")):
            return None
        if url not in self.assets:
            self.assets[url] = None
            if urlparse(url).netloc != self.host and not self.external:
                return None
            if url in self.bodies:
                data, ctype = self.bodies[url]
            else:
                r = self.get(url)
                data, ctype = ((r.content, r.headers.get("content-type", ""))
                               if r is not None else (None, ""))
            if data is not None:
                local = self.local_path(url)
                self.assets[url] = local
                self.log(f"  ↓ {url}")
                self.save("raw", local, data)
                if "css" in ctype or local.endswith(".css"):
                    self.save("site", local, self.rewrite_css(data.decode("utf-8", "ignore"), url, local))
                else:
                    self.save("site", local, data)
                if self.game and local.lower().endswith(SCAN_EXT):
                    self.scan_queue.append((url, data))
        local = self.assets[url]
        return self.rel(from_local, local) if local else None

    def rewrite_css(self, css, base_url, from_local):
        def u(m):
            ref = m.group(2).strip()
            if not ref or ref.startswith(("data:", "#")):
                return m.group(0)
            absu = urljoin(base_url, ref)
            return f'url("{self.asset(absu, from_local) or absu}")'

        def imp(m):
            absu = urljoin(base_url, m.group(2))
            return f'@import "{self.asset(absu, from_local) or absu}"'

        return CSS_IMPORT.sub(imp, CSS_URL.sub(u, css))

    # ---------- Playwright ----------
    def render_page(self, url):
        page = self.ctx.new_page()
        caps, resps = [], []
        basic = ("stylesheet", "script", "image", "font", "media")

        def on_resp(r):
            try:
                rt = r.request.resource_type
            except Exception:
                return
            if rt in basic or (self.game and rt != "document"):
                resps.append(r)

        page.on("response", on_resp)
        try:
            if self.game:
                resp = page.goto(url, wait_until="load", timeout=60000)
            else:
                try:
                    resp = page.goto(url, wait_until="networkidle", timeout=45000)
                except Exception:
                    resp = page.goto(url, wait_until="domcontentloaded", timeout=45000)
            ctype = resp.headers.get("content-type", "") if resp else ""
            self.snap(page)
            if "html" not in ctype:
                return ctype, None, caps
            if self.game:
                self.play(page)
            else:
                page.evaluate(SCROLL_JS)
                page.wait_for_timeout(800)
                self.snap(page)
            html = page.content()
            for r in resps:
                caps.append(r.url)
                if self.game and r.status == 200:
                    try:
                        b = r.body()
                        if len(b) <= 150 * 1024 * 1024:
                            self.bodies[r.url] = (b, r.headers.get("content-type", ""))
                    except Exception:
                        pass
            return ctype, html, caps
        except Exception as e:
            self.log(f"  ✗ 渲染失敗 {url} ({e})")
            return "", None, caps
        finally:
            page.close()

    def snap(self, page):
        """把目前畫面截圖送給網頁做即時預覽（失敗就略過）"""
        if not self.frame_cb:
            return
        try:
            self.frame_cb(page.screenshot(type="jpeg", quality=45, timeout=5000))
        except Exception:
            pass

    def play(self, page):
        ms = max(5, self.game_wait) * 1000
        vp = page.viewport_size or {"width": 1280, "height": 720}
        self.log(f"  ▶ 等待遊戲載入 {ms // 1000} 秒（會自動點擊畫面中央觸發開始）…")

        def wait(total):
            left = total
            while left > 0 and not self.stop.is_set():
                step = min(1000, left)
                page.wait_for_timeout(step)
                left -= step
                self.snap(page)

        wait(ms // 4)
        for _ in range(3):
            try:
                page.mouse.click(vp["width"] / 2, vp["height"] / 2)
            except Exception:
                pass
            wait(ms // 4)

    def apply_login(self):
        """套用 Cookie，或用 Playwright 自動填寫帳密登入（密碼只存在記憶體，不寫入日誌）"""
        lg = self.login
        pairs = [p.strip().split("=", 1) for p in (lg.get("cookie") or "").split(";") if "=" in p]
        for n, v in pairs:  # 只綁定在目標網域，不會送到第三方 CDN
            self.s.cookies.set(n.strip(), v.strip(), domain=self.host.split(":")[0])
        if self.render and pairs:
            self.ctx.add_cookies([{"name": n.strip(), "value": v.strip(), "url": self.start}
                                  for n, v in pairs])
            self.log("🍪 已套用 Cookie")
        if not (lg.get("user") and lg.get("password")):
            return
        if not self.render:
            self.log("⚠ 帳密自動登入需要 Playwright，已略過（可改貼 Cookie）")
            return
        page = self.ctx.new_page()
        try:
            self.log("🔐 嘗試登入…")
            page.goto(lg.get("url") or self.start, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(1500)
            self.snap(page)
            pw = page.locator("input[type=password]:visible").first
            if pw.count() == 0:
                self.log("⚠ 找不到密碼欄位，請填入登入頁網址")
                return
            bad = "@type='password' or @type='hidden' or @type='checkbox' or @type='radio' or @type='submit' or @type='button'"
            user = pw.locator(f"xpath=preceding::input[not({bad})][1]")
            if user.count() == 0:
                user = page.locator("input:visible").first
            user.fill(lg["user"])
            pw.fill(lg["password"])
            pw.press("Enter")
            try:
                page.wait_for_load_state("networkidle", timeout=20000)
            except Exception:
                pass
            page.wait_for_timeout(1500)
            self.snap(page)
            if page.locator("input[type=password]:visible").count() > 0:
                self.log("⚠ 登入後仍看到密碼欄：可能帳密錯誤、需要驗證碼或雙重驗證")
            else:
                self.log("✔ 登入完成")
            for ck in self.ctx.cookies():
                self.s.cookies.set(ck["name"], ck["value"], domain=ck["domain"].lstrip("."),
                                   path=ck.get("path", "/"))
        except Exception as e:
            self.log(f"⚠ 登入過程出錯：{type(e).__name__}")
        finally:
            page.close()

    def drain_scan(self):
        """從 JS/JSON/HTML 文字中找出引用的素材路徑並嘗試下載（不需要瀏覽器）"""
        self.log("— 掃描腳本中引用的遊戲素材 —")
        self.quiet = True
        root = f"{urlparse(self.start).scheme}://{self.host}/"
        while self.scan_queue and self.scan_budget > 0 and not self.stop.is_set():
            url, data = self.scan_queue.pop(0)
            text = data.decode("utf-8", "ignore")
            for c in {m.group(1) for m in EXT_RE.finditer(text)}:
                if c.startswith("./"):
                    c = c[2:]
                for cand in (urljoin(url, c), urljoin(self.start, c), urljoin(root, c)):
                    cand = urldefrag(cand)[0]
                    if cand in self.assets:
                        if self.assets[cand]:
                            break
                        continue
                    if self.scan_budget <= 0 or self.stop.is_set():
                        break
                    self.scan_budget -= 1
                    self.asset(cand, "index.html")
                    if self.assets.get(cand):
                        break
        self.quiet = False

    # ---------- crawl ----------
    def crawl(self):
        queue_, seen = [(self.start, 0)], {self.start}
        while queue_ and len(self.pages) < self.max_pages and not self.stop.is_set():
            url, d = queue_.pop(0)
            local = self.local_path(url, True)
            caps = []
            if self.render:
                ctype, html, caps = self.render_page(url)
                if not html:
                    continue
                orig = self.get(url)  # 原始碼
                self.save("raw", local, orig.content if orig is not None else html.encode("utf-8"))
                self.save("rendered", local, html)
                soup = BeautifulSoup(html, "html.parser")
            else:
                r = self.get(url)
                if r is None or "html" not in r.headers.get("content-type", ""):
                    continue
                self.save("raw", local, r.content)
                soup = BeautifulSoup(r.content, "html.parser")
            self.pages[url] = local
            self.log(f"[{len(self.pages)}/{self.max_pages}] {url}")
            self.parsed.append((url, soup, caps))
            if d < self.depth:
                for a in soup.find_all("a", href=True):
                    nxt = urldefrag(urljoin(url, a["href"]))[0]
                    p = urlparse(nxt)
                    if p.scheme in ("http", "https") and p.netloc == self.host and nxt not in seen:
                        seen.add(nxt)
                        queue_.append((nxt, d + 1))

    def rewrite_pages(self):
        for url, soup, caps in self.parsed:
            if self.stop.is_set():
                return
            local = self.pages[url]
            for b in soup.find_all("base"):
                b.decompose()
            if self.render and self.strip_scripts:
                for sc in soup.find_all("script"):
                    sc.decompose()
            for tag in soup.find_all(True):
                if tag.name == "a" and tag.get("href"):
                    full = urljoin(url, tag["href"])
                    base, frag = urldefrag(full)
                    if base in self.pages:
                        tag["href"] = self.rel(local, self.pages[base]) + (f"#{frag}" if frag else "")
                    elif not tag["href"].startswith(("#", "mailto:", "tel:", "javascript:")):
                        tag["href"] = full
                    continue
                if tag.name == "link" and tag.get("href"):
                    if set(tag.get("rel", [])) & SKIP_REL:
                        tag["href"] = urljoin(url, tag["href"])
                    else:
                        r = self.asset(urljoin(url, tag["href"]), local)
                        if r:
                            tag["href"] = r
                for attr in ("integrity", "crossorigin"):
                    tag.attrs.pop(attr, None)
                for attr in ("src", "data-src", "poster"):
                    if tag.get(attr) and not tag[attr].startswith("data:"):
                        r = self.asset(urljoin(url, tag[attr]), local)
                        if r:
                            tag[attr] = r
                for attr in ("srcset", "data-srcset"):
                    if tag.get(attr):
                        parts = []
                        for item in tag[attr].split(","):
                            bits = item.strip().split()
                            if bits:
                                r = self.asset(urljoin(url, bits[0]), local)
                                parts.append(" ".join([r or urljoin(url, bits[0])] + bits[1:]))
                        tag[attr] = ", ".join(parts)
                if tag.get("style"):
                    tag["style"] = self.rewrite_css(tag["style"], url, local)
                if tag.name == "style" and tag.string:
                    tag.string = self.rewrite_css(tag.string, url, local)
            for c in caps:  # 渲染時動態載入、DOM 中看不到的素材
                self.asset(c, local)
            self.save("site", local, str(soup))

    # ---------- reports ----------
    def write_reports(self):
        start_local = self.pages.get(self.start)
        if start_local and start_local != "index.html":
            self.save("site", "index.html",
                      f'<meta http-equiv="refresh" content="0;url={start_local}">')
        lines, root = [], os.path.join(self.out, "site")
        for dp, dn, fn in os.walk(root):
            dn.sort()
            level = os.path.relpath(dp, root).count(os.sep) if dp != root else -1
            if dp != root:
                lines.append("    " * level + "📁 " + os.path.basename(dp) + "/")
            for f in sorted(fn):
                lines.append("    " * (level + 1) + "📄 " + f)
        with open(os.path.join(self.out, "structure.txt"), "w", encoding="utf-8") as f:
            f.write(self.host + "/\n" + "\n".join(lines))
        with open(os.path.join(self.out, "manifest.json"), "w", encoding="utf-8") as f:
            json.dump({"start": self.start, "pages": self.pages,
                       "assets": {k: v for k, v in self.assets.items() if v}},
                      f, ensure_ascii=False, indent=2)
        zpath = os.path.join(self.out, f"{self.host.replace(':', '_')}.zip")
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
            for folder in ("raw", "rendered", "site"):
                for dp, _, fn in os.walk(os.path.join(self.out, folder)):
                    for f in fn:
                        full = os.path.join(dp, f)
                        z.write(full, os.path.relpath(full, self.out))
            for extra in ("structure.txt", "manifest.json"):
                z.write(os.path.join(self.out, extra), extra)

    def run(self):
        pw = None
        try:
            if self.render:
                try:
                    from playwright.sync_api import sync_playwright
                except ImportError:
                    self.log("⚠ 未安裝 Playwright，改用一般模式（不渲染 JS）")
                    self.render = False
            if self.render:
                pw = sync_playwright().start()
                browser = pw.chromium.launch(args=["--disable-dev-shm-usage"])
                self.ctx = browser.new_context(user_agent=UA)
                if self.validator:
                    self.ctx.route("**/*", lambda route: route.continue_()
                                   if self.validator(route.request.url) else route.abort())
            if self.login:
                self.apply_login()
            self.crawl()
            self.log("— 下載素材並改寫連結 —")
            self.rewrite_pages()
            if self.game:
                for u, s, _ in self.parsed:
                    self.scan_queue.insert(0, (u, str(s).encode("utf-8")))
                self.drain_scan()
        finally:
            if pw:
                pw.stop()
        self.write_reports()
        n_assets = sum(1 for v in self.assets.values() if v)
        state = "已停止（部分結果已儲存）" if self.stop.is_set() else "完成"
        self.log(f"\n✔ {state}：{len(self.pages)} 頁、{n_assets} 個素材")


