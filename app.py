import os
import re
import sqlite3
import hashlib
import logging
from html.parser import HTMLParser
from datetime import datetime, timezone

import feedparser
import requests
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, HttpUrl
from apscheduler.schedulers.background import BackgroundScheduler

# =========================
# CẤU HÌNH
# =========================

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


def now():
    return datetime.now(timezone.utc).isoformat()


# =========================
# XỬ LÝ HÌNH ẢNH RSS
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

    if url.startswith("http://") or url.startswith("https://"):
        return url

    return ""


def extract_image(entry):
    # 1. media:content
    for item in entry.get("media_content", []):
        url = valid_image_url(item.get("url"))
        if url:
            return url

    # 2. media:thumbnail
    for item in entry.get("media_thumbnail", []):
        url = valid_image_url(item.get("url"))
        if url:
            return url

    # 3. Enclosures
    for item in entry.get("enclosures", []):
        media_type = item.get("type", "")
        url = valid_image_url(item.get("href") or item.get("url"))

        if url and (
            media_type.startswith("image/")
            or re.search(r"\.(jpg|jpeg|png|webp|gif)(\?|$)", url, re.I)
        ):
            return url

    # 4. Link có dạng ảnh
    for item in entry.get("links", []):
        media_type = item.get("type", "")
        url = valid_image_url(item.get("href"))

        if url and media_type.startswith("image/"):
            return url

    # 5. Tìm ảnh trong nội dung HTML
    html_content = []

    if entry.get("summary"):
        html_content.append(entry.get("summary", ""))

    for item in entry.get("content", []):
        html_content.append(item.get("value", ""))

    for html in html_content:
        parser = ImageParser()

        try:
            parser.feed(html)
        except Exception:
            continue

        for candidate in parser.images:
            url = valid_image_url(candidate)
            if url:
                return url

    return ""


# =========================
# CƠ SỞ DỮ LIỆU
# =========================

def get_db():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db()
    cur = conn.cursor()

    cur.execute("""
        CREATE TABLE IF NOT EXISTS drafts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT,
            content TEXT,
            lao_content TEXT DEFAULT '',
            image_url TEXT DEFAULT '',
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

    columns = [
        row["name"]
        for row in cur.execute("PRAGMA table_info(drafts)").fetchall()
    ]

    migrations = {
        "lao_content": "ALTER TABLE drafts ADD COLUMN lao_content TEXT DEFAULT ''",
        "image_url": "ALTER TABLE drafts ADD COLUMN image_url TEXT DEFAULT ''",
        "translation_status": "ALTER TABLE drafts ADD COLUMN translation_status TEXT DEFAULT 'not_translated'",
        "status": "ALTER TABLE drafts ADD COLUMN status TEXT DEFAULT 'pending'",
        "updated_at": "ALTER TABLE drafts ADD COLUMN updated_at TEXT"
    }

    for column, sql in migrations.items():
        if column not in columns:
            cur.execute(sql)

    for source in RSS_SOURCES:
        cur.execute("""
            INSERT OR IGNORE INTO sources
            (name, url, active, created_at)
            VALUES (?, ?, 1, ?)
        """, (
            source["name"],
            source["url"],
            now()
        ))

    conn.commit()
    conn.close()


# =========================
# DỊCH TIẾNG VIỆT SANG LÀO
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
# TÌM KIẾM RSS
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
        (
            title, content, image_url, source_url,
            source_name, status, translation_status,
            created_at, updated_at
        )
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

            for entry in feed.entries[:20]:
                title = entry.get("title", "").strip()
                link = entry.get("link", "").strip()

                if not title or not link:
                    continue

                image_url = extract_image(entry)

                summary = entry.get("summary", "").strip()

                summary = re.sub(
                    r"<[^>]+>", " ", summary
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
    lao_content: str | None = None
    image_url: str | None = None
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
# TRANG CHỦ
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


# =========================
# TRẠNG THÁI
# =========================

@app.get("/api/status")
def status():
    conn = get_db()

    total = conn.execute(
        "SELECT COUNT(*) FROM drafts"
    ).fetchone()[0]

    pending = conn.execute(
        "SELECT COUNT(*) FROM drafts WHERE status = 'pending'"
    ).fetchone()[0]

    approved = conn.execute(
        "SELECT COUNT(*) FROM drafts WHERE status = 'approved'"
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

    rows = conn.execute("""
        SELECT * FROM drafts
        ORDER BY id DESC
    """).fetchall()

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

    image_url = valid_image_url(data.image_url)

    conn = get_db()
    cur = conn.cursor()

    cur.execute("""
        INSERT INTO drafts
        (
            title, content, lao_content, image_url,
            source_url, source_name, status,
            translation_status, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
    """, (
        data.title,
        data.content,
        lao_content,
        image_url,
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
        raise HTTPException(
            status_code=404,
            detail="Không tìm thấy bài viết"
        )

    title = (
        data.title if data.title is not None
        else existing["title"]
    )

    content = (
        data.content if data.content is not None
        else existing["content"]
    )

    lao_content = (
        data.lao_content if data.lao_content is not None
        else existing["lao_content"]
    )

    image_url = (
        valid_image_url(data.image_url)
        if data.image_url is not None
        else existing["image_url"]
    )

    status_value = (
        data.status if data.status is not None
        else existing["status"]
    )

    if status_value not in ["pending", "approved", "rejected"]:
        conn.close()
        raise HTTPException(
            status_code=400,
            detail="Trạng thái không hợp lệ"
        )

    translation_status = existing["translation_status"]

    if data.lao_content is not None:
        translation_status = "translated"

    conn.execute("""
        UPDATE drafts
        SET title = ?, content = ?, lao_content = ?,
            image_url = ?, status = ?,
            translation_status = ?, updated_at = ?
        WHERE id = ?
    """, (
        title,
        content,
        lao_content,
        image_url,
        status_value,
        translation_status,
        now(),
        draft_id
    ))

    conn.commit()
    conn.close()

    return {"success": True, "id": draft_id}


@app.delete("/api/drafts/{draft_id}")
def delete_draft(draft_id: int):
    conn = get_db()

    cur = conn.execute(
        "DELETE FROM drafts WHERE id = ?",
        (draft_id,)
    )

    conn.commit()
    conn.close()

    if cur.rowcount == 0:
        raise HTTPException(
            status_code=404,
            detail="Không tìm thấy bài viết"
        )

    return {"success": True}


# =========================
# DỊCH BÀI VIẾT
# =========================

@app.post("/api/translate")
def translate_api(data: dict):
    content = str(data.get("content", "")).strip()

    if not content:
        raise HTTPException(
            status_code=400,
            detail="Nội dung cần dịch đang trống"
        )

    try:
        translated = translate_vi_to_lao(content)

        return {
            "success": True,
            "translated_text": translated
        }

    except Exception:
        logger.exception("Lỗi dịch")

        raise HTTPException(
            status_code=502,
            detail="Không thể dịch lúc này. Vui lòng thử lại."
        )


# =========================
# QUẢN LÝ NGUỒN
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
            INSERT INTO sources
            (name, url, active, created_at)
            VALUES (?, ?, 1, ?)
        """, (
            data.name,
            str(data.url),
            now()
        ))

        conn.commit()

    except sqlite3.IntegrityError:
        conn.close()

        raise HTTPException(
            status_code=400,
            detail="Nguồn này đã tồn tại"
        )

    conn.close()

    return {"success": True}


@app.post("/api/sources/{source_id}/toggle")
def toggle_source(source_id: int):
    conn = get_db()

    source = conn.execute(
        "SELECT * FROM sources WHERE id = ?",
        (source_id,)
    ).fetchone()

    if not source:
        conn.close()

        raise HTTPException(
            status_code=404,
            detail="Không tìm thấy nguồn"
        )

    new_value = 0 if source["active"] else 1

    conn.execute(
        "UPDATE sources SET active = ? WHERE id = ?",
        (new_value, source_id)
    )

    conn.commit()
    conn.close()

    return {
        "success": True,
        "active": bool(new_value)
    }


@app.post("/api/search")
def search_now():
    total = fetch_rss()

    return {
        "success": True,
        "new_drafts": total,
        "message": "Đã hoàn thành tìm kiếm nguồn tin"
    }


# =========================
# QUẢN LÝ SẢN PHẨM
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
        data.name,
        data.description,
        data.price,
        data.url,
        now()
    ))

    product_id = cur.lastrowid

    conn.commit()
    conn.close()

    return {
        "success": True,
        "id": product_id
    }


@app.delete("/api/products/{product_id}")
def delete_product(product_id: int):
    conn = get_db()

    cur = conn.execute(
        "DELETE FROM products WHERE id = ?",
        (product_id,)
    )

    conn.commit()
    conn.close()

    if cur.rowcount == 0:
        raise HTTPException(
            status_code=404,
            detail="Không tìm thấy sản phẩm"
        )

    return {"success": True}


# =========================
# TỰ ĐỘNG CHẠY NỀN
# =========================

def scheduled_search():
    try:
        total = fetch_rss()

        logger.info(
            "Tìm kiếm tự động hoàn tất. Bài mới: %s",
            total
        )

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
