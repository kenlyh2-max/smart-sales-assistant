Python

import os
import sqlite3
import hashlib
import re
import html
import requests
import feedparser

from datetime import datetime, timezone
from urllib.parse import urlparse, quote
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, HttpUrl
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
          id INTEGER PRIMARY KEY,
          name TEXT NOT NULL,
          url TEXT NOT NULL UNIQUE,
          kind TEXT NOT NULL DEFAULT 'rss',
          active INTEGER NOT NULL DEFAULT 1,
          last_checked TEXT
        );

        CREATE TABLE IF NOT EXISTS products(
          id INTEGER PRIMARY KEY,
          source_id INTEGER,
          title TEXT NOT NULL,
          url TEXT,
          summary TEXT,
          published TEXT,
          fingerprint TEXT UNIQUE,
          created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS drafts(
          id INTEGER PRIMARY KEY,
          product_id INTEGER,
          content TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'draft',
          created_at TEXT NOT NULL
        );
        """)

        columns = {
            row["name"]
            for row in c.execute("PRAGMA table_info(drafts)")
        }

        if "lao_content" not in columns:
            c.execute("ALTER TABLE drafts ADD COLUMN lao_content TEXT DEFAULT ''")

        if "translation_status" not in columns:
            c.execute("ALTER TABLE drafts ADD COLUMN translation_status TEXT DEFAULT 'not_requested'")


class SourceIn(BaseModel):
    name: str
    url: HttpUrl
    kind: str = "rss"


class SearchIn(BaseModel):
    keyword: str = ""


class DraftIn(BaseModel):
    product_id: int
    tone: str = "Tự nhiên, gần gũi"
    translate_to_lao: bool = False


class DraftUpdate(BaseModel):
    content: str
    lao_content: str = ""


class TranslateIn(BaseModel):
    text: str


def safe_text(s):
    return html.unescape(
        re.sub(r"<[^>]+>", " ", str(s or ""))
    ).strip()


def translate_vi_to_lao(text):
    if not text.strip():
        return ""

    url = "https://api.mymemory.translated.net/get"

    chunks = []
    current = ""

    for paragraph in text.splitlines():
        if len((current + "\n" + paragraph).encode("utf-8")) > 400:
            if current:
                chunks.append(current)
            current = paragraph
        else:
            current = (current + "\n" + paragraph).strip()

    if current:
        chunks.append(current)

    translated = []

    for chunk in chunks:
        response = requests.get(
            url,
            params={
                "q": chunk,
                "langpair": "vi|lo"
            },
            timeout=20
        )
        response.raise_for_status()

        data = response.json()
        result = data.get("responseData", {}).get("translatedText", "")

        if not result:
            raise ValueError("Không nhận được kết quả dịch")

        translated.append(html.unescape(result))

    return "\n".join(translated)


def poll_source(source):
    parsed = feedparser.parse(source["url"])

    if parsed.bozo and not parsed.entries:
        return 0, "Không đọc được nguồn RSS/Atom"

    count = 0

    with db() as c:
        for e in parsed.entries[:100]:
            title = safe_text(e.get("title"))
            link = e.get("link", "")
            summary = safe_text(
                e.get("summary") or e.get("description") or ""
            )
            published = e.get("published") or e.get("updated") or ""

            if not title:
                continue

            fp = hashlib.sha256(
                (title.lower().strip() + "|" + link).encode()
            ).hexdigest()

            try:
                c.execute("""
                    INSERT INTO products(
                        source_id, title, url, summary,
                        published, fingerprint, created_at
                    )
                    VALUES(?,?,?,?,?,?,?)
                """, (
                    source["id"],
                    title,
                    link,
                    summary[:5000],
                    published,
                    fp,
                    datetime.now(timezone.utc).isoformat()
                ))
                count += 1

            except sqlite3.IntegrityError:
                pass

        c.execute(
            "UPDATE sources SET last_checked=? WHERE id=?",
            (datetime.now(timezone.utc).isoformat(), source["id"])
        )

    return count, None


def poll_all():
    with db() as c:
        sources = c.execute(
            "SELECT * FROM sources WHERE active=1"
        ).fetchall()

    for source in sources:
        try:
            poll_source(dict(source))
        except Exception:
            pass


@app.on_event("startup")
def startup():
    init_db()

    scheduler = BackgroundScheduler(daemon=True)
    scheduler.add_job(
        poll_all,
        "interval",
        minutes=POLL_MINUTES,
        id="rss_poll",
        replace_existing=True
    )
    scheduler.start()
    app.state.scheduler = scheduler


@app.get("/")
def home():
    return FileResponse("static/index.html")


@app.get("/api/status")
def status():
    with db() as c:
        return {
            "sources": c.execute(
                "SELECT COUNT(*) n FROM sources"
            ).fetchone()["n"],
            "products": c.execute(
                "SELECT COUNT(*) n FROM products"
            ).fetchone()["n"],
            "drafts": c.execute(
                "SELECT COUNT(*) n FROM drafts"
            ).fetchone()["n"],
            "poll_minutes": POLL_MINUTES,
            "facebook": "Chưa kết nối API Meta",
            "translation": "Hỗ trợ dịch tiếng Việt sang tiếng Lào",
            "marketplaces": "Chỉ nhận RSS/feed hoặc API hợp lệ"
        }


@app.get("/api/sources")
def sources():
    with db() as c:
        return [
            dict(x) for x in c.execute(
                "SELECT * FROM sources ORDER BY id DESC"
            )
        ]


@app.post("/api/sources")
def add_source(data: SourceIn):
    url = str(data.url)

    if urlparse(url).scheme not in ("http", "https"):
        raise HTTPException(400, "Chỉ chấp nhận URL HTTP/HTTPS")

    with db() as c:
        try:
            cur = c.execute(
                "INSERT INTO sources(name,url,kind) VALUES(?,?,?)",
                (data.name.strip(), url, data.kind)
            )
        except sqlite3.IntegrityError:
            raise HTTPException(409, "Nguồn này đã được thêm")

        sid = cur.lastrowid
        source = dict(
            c.execute(
                "SELECT * FROM sources WHERE id=?",
                (sid,)
            ).fetchone()
        )

    count, error = poll_source(source)

    return {
        "source": source,
        "new_items": count,
        "warning": error
    }


@app.post("/api/search")
def search(data: SearchIn):
    poll_all()
    keyword = data.keyword.strip().lower()

    with db() as c:
        rows = c.execute("""
            SELECT p.*, s.name source_name
            FROM products p
            LEFT JOIN sources s ON p.source_id=s.id
            ORDER BY p.id DESC LIMIT 300
        """).fetchall()

    results = [
        dict(row) for row in rows
        if not keyword or keyword in (
            row["title"] + " " + (row["summary"] or "")
        ).lower()
    ]

    return {
        "count": len(results),
        "items": results[:150]
    }


@app.get("/api/products")
def products():
    with db() as c:
        return [
            dict(row) for row in c.execute("""
                SELECT p.*, s.name source_name
                FROM products p
                LEFT JOIN sources s ON p.source_id=s.id
                ORDER BY p.id DESC LIMIT 300
            """)
        ]


@app.post("/api/translate")
def translate(data: TranslateIn):
    try:
        result = translate_vi_to_lao(data.text)
        return {
            "success": True,
            "translated_text": result
        }
    except Exception as e:
        raise HTTPException(
            502,
            "Dịch thất bại. Vui lòng thử lại: " + str(e)
        )


@app.post("/api/drafts")
def create_draft(data: DraftIn):
    with db() as c:
        product = c.execute(
            "SELECT * FROM products WHERE id=?",
            (data.product_id,)
        ).fetchone()

        if not product:
            raise HTTPException(404, "Không tìm thấy sản phẩm")

        title = product["title"]
        summary = product["summary"] or ""

        content = (
            f"{title}\n\n"
            f"{summary[:900]}\n\n"
            "Bạn quan tâm sản phẩm này? Nhắn tin để hỏi thêm "
            "thông tin, giá bán và tình trạng hàng.\n\n"
            "#dientu #phukien #hangthanhly"
        )

        lao_content = ""
        translation_status = "not_requested"

        if data.translate_to_lao:
            try:
                lao_content = translate_vi_to_lao(content)
                translation_status = "success"
            except Exception:
                translation_status = "failed"

        cur = c.execute("""
            INSERT INTO drafts(
                product_id, content, created_at,
                lao_content, translation_status
            )
            VALUES(?,?,?,?,?)
        """, (
            data.product_id,
            content,
            datetime.now(timezone.utc).isoformat(),
            lao_content,
            translation_status
        ))

        return {
            "id": cur.lastrowid,
            "content": content,
            "lao_content": lao_content,
            "translation_status": translation_status,
            "status": "draft"
        }


@app.get("/api/drafts")
def drafts():
    with db() as c:
        return [
            dict(row) for row in c.execute(
                "SELECT * FROM drafts ORDER BY id DESC LIMIT 100"
            )
        ]


@app.put("/api/drafts/{draft_id}")
def update_draft(draft_id: int, data: DraftUpdate):
    with db() as c:
        cur = c.execute("""
            UPDATE drafts
            SET content=?, lao_content=?
            WHERE id=?
        """, (
            data.content,
            data.lao_content,
            draft_id
        ))

        if cur.rowcount == 0:
            raise HTTPException(404, "Không tìm thấy bài viết")

    return {"success": True, "message": "Đã lưu bài viết"}


@app.get("/health")
def health():
    return {"ok": True}
