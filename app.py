import os, sqlite3, hashlib, re
from datetime import datetime, timezone
from urllib.parse import urlparse
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, HttpUrl
import feedparser
import requests
from apscheduler.schedulers.background import BackgroundScheduler

DB = os.getenv("SSA_DB", "smart_sales.db")
POLL_MINUTES = int(os.getenv("POLL_MINUTES", "30"))
app = FastAPI(title="Smart Sales Assistant")
app.mount("/static", StaticFiles(directory="static"), name="static")

def db():
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    return con

def init_db():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS sources(
          id INTEGER PRIMARY KEY, name TEXT NOT NULL, url TEXT NOT NULL UNIQUE,
          kind TEXT NOT NULL DEFAULT 'rss', active INTEGER NOT NULL DEFAULT 1,
          last_checked TEXT
        );
        CREATE TABLE IF NOT EXISTS products(
          id INTEGER PRIMARY KEY, source_id INTEGER, title TEXT NOT NULL,
          url TEXT, summary TEXT, published TEXT, fingerprint TEXT UNIQUE,
          created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS drafts(
          id INTEGER PRIMARY KEY, product_id INTEGER, content TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'draft', created_at TEXT NOT NULL
        );
        """)

class SourceIn(BaseModel):
    name: str
    url: HttpUrl
    kind: str = "rss"

class SearchIn(BaseModel):
    keyword: str = ""

class DraftIn(BaseModel):
    product_id: int
    tone: str = "Tự nhiên, gần gũi"

def safe_text(s):
    return re.sub(r"<[^>]+>", " ", str(s or "")).replace("&nbsp;", " ").strip()

def poll_source(source):
    parsed = feedparser.parse(source["url"])
    if parsed.bozo and not parsed.entries:
        return 0, f"Không đọc được nguồn RSS/Atom: {parsed.bozo_exception}"
    count = 0
    with db() as c:
        for e in parsed.entries[:100]:
            title = safe_text(e.get("title"))
            link = e.get("link", "")
            summary = safe_text(e.get("summary") or e.get("description") or "")
            published = e.get("published") or e.get("updated") or ""
            if not title:
                continue
            fp = hashlib.sha256((title.lower().strip() + "|" + link).encode()).hexdigest()
            try:
                c.execute("""INSERT INTO products(source_id,title,url,summary,published,fingerprint,created_at)
                  VALUES(?,?,?,?,?,?,?)""",
                  (source["id"], title, link, summary[:5000], published, fp, datetime.now(timezone.utc).isoformat()))
                count += 1
            except sqlite3.IntegrityError:
                pass
        c.execute("UPDATE sources SET last_checked=? WHERE id=?",
                  (datetime.now(timezone.utc).isoformat(), source["id"]))
    return count, None

def poll_all():
    with db() as c:
        sources = c.execute("SELECT * FROM sources WHERE active=1").fetchall()
    for s in sources:
        try:
            poll_source(dict(s))
        except Exception:
            pass

@app.on_event("startup")
def startup():
    init_db()
    scheduler = BackgroundScheduler(daemon=True)
    scheduler.add_job(poll_all, "interval", minutes=POLL_MINUTES, id="rss_poll", replace_existing=True)
    scheduler.start()
    app.state.scheduler = scheduler

@app.get("/")
def home():
    return FileResponse("static/index.html")

@app.get("/api/status")
def status():
    with db() as c:
        return {
          "sources": c.execute("SELECT COUNT(*) n FROM sources").fetchone()["n"],
          "products": c.execute("SELECT COUNT(*) n FROM products").fetchone()["n"],
          "drafts": c.execute("SELECT COUNT(*) n FROM drafts").fetchone()["n"],
          "poll_minutes": POLL_MINUTES,
          "facebook": "Chưa kết nối API Meta",
          "marketplaces": "Chỉ nhận RSS/feed hoặc API hợp lệ; chưa tự đăng nhập/crawl"
        }

@app.get("/api/sources")
def sources():
    with db() as c:
        return [dict(x) for x in c.execute("SELECT * FROM sources ORDER BY id DESC")]

@app.post("/api/sources")
def add_source(data: SourceIn):
    url = str(data.url)
    if urlparse(url).scheme not in ("http", "https"):
        raise HTTPException(400, "Chỉ chấp nhận URL HTTP/HTTPS")
    with db() as c:
        try:
            cur = c.execute("INSERT INTO sources(name,url,kind) VALUES(?,?,?)",
                            (data.name.strip(), url, data.kind))
        except sqlite3.IntegrityError:
            raise HTTPException(409, "Nguồn này đã được thêm")
        sid = cur.lastrowid
        s = dict(c.execute("SELECT * FROM sources WHERE id=?", (sid,)).fetchone())
    count, error = poll_source(s)
    return {"source": s, "new_items": count, "warning": error}

@app.post("/api/search")
def search(data: SearchIn):
    poll_all()
    q = data.keyword.strip().lower()
    with db() as c:
        rows = c.execute("SELECT p.*, s.name source_name FROM products p LEFT JOIN sources s ON p.source_id=s.id ORDER BY p.id DESC LIMIT 300").fetchall()
    out = [dict(r) for r in rows if not q or q in (r["title"]+" "+(r["summary"] or "")).lower()]
    return {"count": len(out), "items": out[:150]}

@app.get("/api/products")
def products():
    with db() as c:
        return [dict(r) for r in c.execute("SELECT p.*,s.name source_name FROM products p LEFT JOIN sources s ON p.source_id=s.id ORDER BY p.id DESC LIMIT 300")]

@app.post("/api/drafts")
def create_draft(data: DraftIn):
    with db() as c:
        p = c.execute("SELECT * FROM products WHERE id=?", (data.product_id,)).fetchone()
        if not p: raise HTTPException(404, "Không tìm thấy sản phẩm")
        title, summary = p["title"], p["summary"] or ""
        content = f"{title}\n\n{summary[:900]}\n\nBạn quan tâm sản phẩm này? Nhắn tin để hỏi thêm thông tin, giá bán và tình trạng hàng.\n\n#dientu #phukien #hangthanhly"
        cur = c.execute("INSERT INTO drafts(product_id,content,created_at) VALUES(?,?,?)",
                        (data.product_id, content, datetime.now(timezone.utc).isoformat()))
        return {"id": cur.lastrowid, "content": content, "status": "draft"}

@app.get("/api/drafts")
def drafts():
    with db() as c:
        return [dict(r) for r in c.execute("SELECT * FROM drafts ORDER BY id DESC LIMIT 100")]

@app.get("/health")
def health():
    return {"ok": True}
