
import os
import re
import sqlite3
import hashlib
import logging
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse
from datetime import datetime, timezone

import feedparser
import requests
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, HttpUrl
from apscheduler.schedulers.background import BackgroundScheduler

DB = os.getenv("SSA_DB", "smart_sales.db")
APP_NAME = "Smart Sales Assistant"
RSS_INTERVAL = int(os.getenv("RSS_INTERVAL", "1800"))

RSS_SOURCES = [
    {
        "name": "Google News - Công nghệ",
        "url": "https://news.google.com/rss/search?q=điện+tử+đồ+gia+dụng&hl=vi&gl=VN&ceid=VN:vi"
    },
    {
        "name": "Google News - Hàng tiêu dùng",
        "url": "https://news.google.com/rss/search?q=hàng+tiêu+dùng+giá+rẻ&hl=vi&gl=VN&ceid=VN:vi"
    }
]

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = FastAPI(title=APP_NAME)
scheduler = BackgroundScheduler(timezone="UTC")


# =========================
# CƠ SỞ DỮ LIỆU
# =========================

def get_db():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    return conn


def now():
    return datetime.now(timezone.utc).isoformat()


def init_db():
    conn = get_db()
    cur = conn.cursor()

    cur.execute("""
        CREATE TABLE IF NOT EXISTS drafts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT,
            content TEXT,
            image_url TEXT DEFAULT '',
            lao_content TEXT DEFAULT '',
            source_url TEXT DEFAULT '',
            source_name TEXT DEFAULT '',
            status TEXT DEFAULT 'pending',
            translation_status TEXT DEFAULT 'not_translated',
            created_at TEXT,
            updated_at TEXT
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS sources (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            url TEXT NOT NULL UNIQUE,
            active INTEGER DEFAULT 1,
            created_at TEXT
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            description TEXT DEFAULT '',
            price TEXT DEFAULT '',
            url TEXT DEFAULT '',
            created_at TEXT
        )
    """)

    columns = {
        row["name"]
        for row in cur.execute("PRAGMA table_info(drafts)").fetchall()
    }

    migrations = {
        "image_url": "ALTER TABLE drafts ADD COLUMN image_url TEXT DEFAULT ''",
        "lao_content": "ALTER TABLE drafts ADD COLUMN lao_content TEXT DEFAULT ''",
        "translation_status": "ALTER TABLE drafts ADD COLUMN translation_status TEXT DEFAULT 'not_translated'",
        "status": "ALTER TABLE drafts ADD COLUMN status TEXT DEFAULT 'pending'",
        "updated_at": "ALTER TABLE drafts ADD COLUMN updated_at TEXT",
        "source_url": "ALTER TABLE drafts ADD COLUMN source_url TEXT DEFAULT ''",
        "source_name": "ALTER TABLE drafts ADD COLUMN source_name TEXT DEFAULT ''",
        "created_at": "ALTER TABLE drafts ADD COLUMN created_at TEXT"
    }

    for column, sql in migrations.items():
        if column not in columns:
            cur.execute(sql)

    for source in RSS_SOURCES:
        cur.execute("""
            INSERT OR IGNORE INTO sources
            (name, url, active, created_at)
            VALUES (?, ?, 1, ?)
        """, (source["name"], source["url"], now()))

    conn.commit()
    conn.close()


# =========================
# TÌM ẢNH TRONG RSS
# =========================

class ImageParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.images = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() != "img":
            return

        attrs = dict(attrs)

        for key in ("src", "data-src", "data-original"):
            value = attrs.get(key)
            if value:
                self.images.append(value)

        srcset = attrs.get("srcset", "")
        if srcset:
            first = srcset.split(",")[0].strip().split(" ")[0]
            if first:
                self.images.append(first)


def valid_image_url(url):
    if not url:
        return ""

    url = str(url).strip()

    if url.startswith("//"):
        url = "https:" + url

    parsed = urlparse(url)

    if parsed.scheme not in ("http", "https"):
        return ""

    if not parsed.netloc:
        return ""

    return url


def extract_image(entry):
    candidates = []

    for field in ("media_content", "media_thumbnail"):
        values = entry.get(field, []) or []
        if isinstance(values, dict):
            values = [values]

        for item in values:
            if isinstance(item, dict):
                candidates.append(item.get("url", ""))

    for item in entry.get("enclosures", []) or []:
        if isinstance(item, dict):
            item_type = item.get("type", "")
            if item_type.startswith("image/"):
                candidates.append(item.get("href") or item.get("url", ""))

    for item in entry.get("links", []) or []:
        if isinstance(item, dict):
            if item.get("type", "").startswith("image/"):
                candidates.append(item.get("href", ""))

    html_parts = []

    summary = entry.get("summary", "")
    if summary:
        html_parts.append(summary)

    for item in entry.get("content", []) or []:
        if isinstance(item, dict):
            html_parts.append(item.get("value", ""))

    for html in html_parts:
        parser = ImageParser()
        try:
            parser.feed(html)
            candidates.extend(parser.images)
        except Exception:
            pass

    for candidate in candidates:
        image = valid_image_url(candidate)
        if image:
            return image

    return ""


# =========================
# DỊCH TIẾNG LÀO
# =========================

def translate_vi_to_lao(text):
    if not text or not text.strip():
        raise ValueError("Nội dung cần dịch đang trống.")

    response = requests.get(
        "https://api.mymemory.translated.net/get",
        params={
            "q": text[:4500],
            "langpair": "vi|lo"
        },
        timeout=20
    )

    response.raise_for_status()
    data = response.json()

    translated = data.get("responseData", {}).get(
        "translatedText", ""
    )

    if not translated:
        raise ValueError("Không nhận được kết quả dịch.")

    return translated


# =========================
# LƯU BÀI VIẾT
# =========================

def create_draft(title, content, source_url, source_name, image_url=""):
    conn = get_db()
    cur = conn.cursor()

    digest = hashlib.sha256(
        (source_url or title).encode("utf-8")
    ).hexdigest()

    exists = cur.execute(
        "SELECT id FROM drafts WHERE source_url = ?",
        (digest,)
    ).fetchone()

    if exists:
        conn.close()
        return False

    cur.execute("""
        INSERT INTO drafts
        (title, content, image_url, source_url, source_name,
         status, translation_status, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, 'pending', 'not_translated', ?, ?)
    """, (
        title,
        content,
        image_url,
        digest,
        source_name,
        now(),
        now()
    ))

    conn.commit()
    conn.close()
    return True


# =========================
# TÌM KIẾM RSS
# =========================

def fetch_rss():
    conn = get_db()
    sources = conn.execute(
        "SELECT * FROM sources WHERE active = 1"
    ).fetchall()
    conn.close()

    total = 0

    for source in sources:
        try:
            feed = feedparser.parse(source["url"])

            if getattr(feed, "bozo", False):
                logger.warning("Nguồn RSS có cảnh báo: %s", source["name"])

            for entry in feed.entries[:20]:
                title = entry.get("title", "").strip()
                link = entry.get("link", "").strip()
                summary_html = entry.get("summary", "")

                if not title or not link:
                    continue

                image_url = extract_image(entry)

                summary = re.sub(
                    r"<[^>]+>", " ", summary_html
                )
                summary = re.sub(
                    r"\s+", " ", summary
                ).strip()

                content = (
                    title + "\n\n" + summary +
                    "\n\nNguồn tham khảo: " + link
                )

                if create_draft(
                    title,
                    content,
                    link,
                    source["name"],
                    image_url
                ):
                    total += 1

        except Exception as exc:
            logger.exception(
                "Lỗi đọc nguồn %s: %s",
                source["name"],
                exc
            )

    return total


# =========================
# DỮ LIỆU ĐẦU VÀO
# =========================

class DraftIn(BaseModel):
    title: str
    content: str
    source_url: str = ""
    source_name: str = "Người dùng"
    image_url: str = ""
    translate_to_lao: bool = False


class DraftUpdate(BaseModel):
    title: str | None = None
    content: str | None = None
    image_url: str | None = None
    lao_content: str | None = None
    status: str | None = None


class SourceIn(BaseModel):
    name: str
    url: HttpUrl


class ProductIn(BaseModel):
    name: str
    description: str = ""
    price: str = ""
    url: str = ""


# =========================
# TRANG CHỦ VÀ TRẠNG THÁI
# =========================

@app.get("/")
def home():
    return FileResponse("static/index.html")


@app.get("/health")
def health():
    return {
        "status": "ok",
        "app": APP_NAME,
        "time": now()
    }


@app.get("/api/status")
def status():
    conn = get_db()

    total = conn.execute(
        "SELECT COUNT(*) FROM drafts"
    ).fetchone()[0]

    pending = conn.execute(
        "SELECT COUNT(*) FROM drafts WHERE status='pending'"
    ).fetchone()[0]

    approved = conn.execute(
        "SELECT COUNT(*) FROM drafts WHERE status='approved'"
    ).fetchone()[0]

    conn.close()

    return {
        "app": APP_NAME,
        "status": "running",
        "total_drafts": total,
        "pending_drafts": pending,
        "approved_drafts": approved,
        "scheduler_running": scheduler.running
    }


# =========================
# QUẢN LÝ BÀI VIẾT
# =========================

@app.get("/api/drafts")
def get_drafts():
    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM drafts ORDER BY id DESC"
    ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


@app.post("/api/drafts")
def add_draft(data: DraftIn):
    lao_content = ""
    translation_status = "not_translated"

    if data.translate_to_lao:
        try:
            lao_content = translate_vi_to_lao(data.content)
            translation_status = "translated"
        except Exception as exc:
            translation_status = "translation_failed"
            logger.warning("Lỗi dịch: %s", exc)

    conn = get_db()
    cur = conn.cursor()

    cur.execute("""
        INSERT INTO drafts
        (title, content, image_url, lao_content, source_url,
         source_name, status, translation_status, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
    """, (
        data.title,
        data.content,
        valid_image_url(data.image_url),
        lao_content,
        data.source_url,
        data.source_name,
        translation_status,
        now(),
        now()
    ))

    draft_id = cur.lastrowid
    conn.commit()
    conn.close()

    return {
        "success": True,
        "id": draft_id,
        "translation_status": translation_status
    }


@app.put("/api/drafts/{draft_id}")
def update_draft(draft_id: int, data: DraftUpdate):
    conn = get_db()

    existing = conn.execute(
        "SELECT * FROM drafts WHERE id = ?",
        (draft_id,)
    ).fetchone()

    if not existing:
        conn.close()
        raise HTTPException(404, "Không tìm thấy bài viết")

    title = data.title if data.title is not None else existing["title"]
    content = data.content if data.content is not None else existing["content"]
    lao_content = data.lao_content if data.lao_content is not None else existing["lao_content"]
    image_url = data.image_url if data.image_url is not None else existing["image_url"]
    status_value = data.status if data.status is not None else existing["status"]

    if status_value not in ("pending", "approved", "rejected"):
        conn.close()
        raise HTTPException(400, "Trạng thái không hợp lệ")

    if data.image_url is not None:
        image_url = valid_image_url(data.image_url)

    translation_status = existing["translation_status"]

    if data.lao_content is not None:
        translation_status = "translated"

    conn.execute("""
        UPDATE drafts
        SET title=?, content=?, image_url=?, lao_content=?,
            status=?, translation_status=?, updated_at=?
        WHERE id=?
    """, (
        title, content, image_url, lao_content,
        status_value, translation_status, now(), draft_id
    ))

    conn.commit()
    conn.close()

    return {"success": True, "id": draft_id}


@app.delete("/api/drafts/{draft_id}")
def delete_draft(draft_id: int):
    conn = get_db()
    cur = conn.execute(
        "DELETE FROM drafts WHERE id=?",
        (draft_id,)
    )
    conn.commit()
    conn.close()

    if cur.rowcount == 0:
        raise HTTPException(404, "Không tìm thấy bài viết")

    return {"success": True}


# =========================
# DỊCH
# =========================

@app.post("/api/translate")
def translate_api(data: dict):
    content = str(data.get("content", "")).strip()

    if not content:
        raise HTTPException(400, "Nội dung cần dịch đang trống")

    try:
        return {
            "success": True,
            "translated_text": translate_vi_to_lao(content)
        }
    except Exception:
        logger.exception("Lỗi dịch")
        raise HTTPException(502, "Không thể dịch lúc này. Vui lòng thử lại.")


# =========================
# NGUỒN TÌM KIẾM
# =========================

@app.get("/api/sources")
def get_sources():
    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM sources ORDER BY id DESC"
    ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


@app.post("/api/sources")
def add_source(data: SourceIn):
    conn = get_db()

    try:
        conn.execute("""
            INSERT INTO sources (name, url, active, created_at)
            VALUES (?, ?, 1, ?)
        """, (data.name, str(data.url), now()))
        conn.commit()
    except sqlite3.IntegrityError:
        conn.close()
        raise HTTPException(400, "Nguồn này đã tồn tại")

    conn.close()
    return {"success": True}


@app.post("/api/sources/{source_id}/toggle")
def toggle_source(source_id: int):
    conn = get_db()

    source = conn.execute(
        "SELECT * FROM sources WHERE id=?",
        (source_id,)
    ).fetchone()

    if not source:
        conn.close()
        raise HTTPException(404, "Không tìm thấy nguồn")

    new_value = 0 if source["active"] else 1

    conn.execute(
        "UPDATE sources SET active=? WHERE id=?",
        (new_value, source_id)
    )

    conn.commit()
    conn.close()

    return {"success": True, "active": bool(new_value)}


@app.post("/api/search")
def search_now():
    total = fetch_rss()
    return {
        "success": True,
        "new_drafts": total,
        "message": "Đã hoàn thành tìm kiếm nguồn tin"
    }


# =========================
# SẢN PHẨM
# =========================

@app.get("/api/products")
def get_products():
    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM products ORDER BY id DESC"
    ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


@app.post("/api/products")
def add_product(data: ProductIn):
    conn = get_db()
    cur = conn.execute("""
        INSERT INTO products
        (name, description, price, url, created_at)
        VALUES (?, ?, ?, ?, ?)
    """, (
        data.name, data.description, data.price, data.url, now()
    ))
    product_id = cur.lastrowid
    conn.commit()
    conn.close()
    return {"success": True, "id": product_id}


@app.delete("/api/products/{product_id}")
def delete_product(product_id: int):
    conn = get_db()
    cur = conn.execute(
        "DELETE FROM products WHERE id=?",
        (product_id,)
    )
    conn.commit()
    conn.close()

    if cur.rowcount == 0:
        raise HTTPException(404, "Không tìm thấy sản phẩm")

    return {"success": True}


# =========================
# TỰ ĐỘNG CHẠY NỀN
# =========================

def scheduled_search():
    try:
        total = fetch_rss()
        logger.info("Tìm kiếm tự động hoàn tất. Bài mới: %s", total)
    except Exception:
        logger.exception("Lỗi tìm kiếm tự động")


@app.on_event("startup")
def startup():
    init_db()

    if not scheduler.running:
        scheduler.add_job(
            scheduled_search,
            "interval",
            seconds=RSS_INTERVAL,
            id="rss_search",
            replace_existing=True
        )
        scheduler.start()

    logger.info("%s đã khởi động", APP_NAME)


@app.on_event("shutdown")
def shutdown():
    if scheduler.running:
        scheduler.shutdown(wait=False)


# =========================
# GIAO DIỆN TĨNH
# =========================

app.mount(
    "/static",
    StaticFiles(directory="static"),
    name="static"
)
