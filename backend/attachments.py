"""Backend attachment storage, validation, security and multi-format parsing module."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

# Optional parsers / dependencies
try:
    from PIL import Image
    HAS_PIL = True
except ImportError:
    HAS_PIL = False

try:
    from pypdf import PdfReader
    HAS_PYPDF = True
except ImportError:
    HAS_PYPDF = False

try:
    import docx
    HAS_DOCX = True
except ImportError:
    HAS_DOCX = False

try:
    import pptx
    HAS_PPTX = True
except ImportError:
    HAS_PPTX = False

try:
    import openpyxl
    HAS_OPENPYXL = True
except ImportError:
    HAS_OPENPYXL = False


MAX_FILE_SIZE_BYTES = 20 * 1024 * 1024  # 20 MB
MAX_ATTACHMENTS_PER_MESSAGE = 10
MAX_INLINE_TEXT_CHARS = 4000
MAX_EXCEL_ROWS = 200
MAX_EXCEL_COLS = 30

SUPPORTED_EXTENSIONS: dict[str, tuple[str, str]] = {
    # image
    ".png": ("image", "image/png"),
    ".jpg": ("image", "image/jpeg"),
    ".jpeg": ("image", "image/jpeg"),
    ".webp": ("image", "image/webp"),
    ".gif": ("image", "image/gif"),
    # pdf
    ".pdf": ("pdf", "application/pdf"),
    # docx
    ".docx": ("docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    # pptx
    ".pptx": ("pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation"),
    # xlsx
    ".xlsx": ("xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    # text & code
    ".csv": ("text", "text/csv"),
    ".tsv": ("text", "text/tab-separated-values"),
    ".txt": ("text", "text/plain"),
    ".md": ("text", "text/markdown"),
    ".markdown": ("text", "text/markdown"),
    ".json": ("text", "application/json"),
    ".yaml": ("text", "text/yaml"),
    ".yml": ("text", "text/yaml"),
    ".xml": ("text", "text/xml"),
    ".log": ("text", "text/plain"),
    ".py": ("text", "text/x-python"),
    ".js": ("text", "application/javascript"),
    ".jsx": ("text", "text/jsx"),
    ".ts": ("text/typescript"),
    ".tsx": ("text/tsx"),
    ".mjs": ("text/javascript"),
    ".css": ("text/css"),
    ".html": ("text/html"),
    ".sql": ("text/sql"),
    ".sh": ("text/x-sh"),
    ".bat": ("text/x-msdos-batch"),
    ".ps1": ("text/plain"),
    ".toml": ("text/toml"),
    ".ini": ("text/ini"),
    ".cfg": ("text/plain"),
    ".rst": ("text/x-rst"),
}

LEGACY_OFFICE_EXTENSIONS = {".doc", ".ppt", ".xls"}


def sanitize_filename(name: str) -> str:
    """Strip directory separators, dangerous control chars and limit length."""
    if not name:
        return "unnamed_file"
    clean = name.replace('\\', '_').replace('/', '_')
    clean = re.sub(r'[\x00-\x1f\x7f-\x9f]', '_', clean)
    clean = clean.strip('. ')
    if not clean:
        clean = "unnamed_file"
    if len(clean) > 200:
        stem = Path(clean).stem[:180]
        suffix = Path(clean).suffix
        clean = f"{stem}{suffix}"
    return clean


def init_attachment_schema(conn: sqlite3.Connection) -> None:
    """Initialize attachment SQLite tables and indexes."""
    with conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS wb_main_agent_attachment (
            id TEXT PRIMARY KEY,
            agent_id TEXT NOT NULL,
            message_id TEXT,
            filename TEXT NOT NULL,
            safe_name TEXT NOT NULL,
            ext TEXT NOT NULL,
            mime_type TEXT NOT NULL,
            kind TEXT NOT NULL,
            size_bytes INTEGER NOT NULL,
            sha256 TEXT NOT NULL,
            storage_path TEXT NOT NULL,
            extracted_text_path TEXT,
            parse_status TEXT NOT NULL,
            summary_json TEXT NOT NULL DEFAULT '{}',
            error TEXT NOT NULL DEFAULT '',
            created TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_wb_ma_att_agent ON wb_main_agent_attachment(agent_id, created);
        CREATE INDEX IF NOT EXISTS idx_wb_ma_att_message ON wb_main_agent_attachment(message_id);
        """)


def _get_base_dir(custom_base: str | Path | None = None) -> Path:
    if custom_base:
        p = Path(custom_base)
    else:
        p = Path(__file__).parent / "data" / "attachments"
    p.mkdir(parents=True, exist_ok=True)
    return p.resolve()


def _safe_resolve_path(base_dir: Path, *segments: str) -> Path:
    target = base_dir.joinpath(*segments).resolve()
    base_resolved = base_dir.resolve()
    if not target.is_relative_to(base_resolved):
        raise ValueError("Path traversal detected or invalid path.")
    return target


def parse_attachment_file(file_path: Path, ext: str, kind: str) -> tuple[str, dict, str]:
    """Parse file contents based on kind/ext."""
    extracted_text = ""
    summary: dict = {}
    error = ""

    try:
        if kind == "image":
            if not HAS_PIL:
                return "", {}, "Pillow library not installed."
            with Image.open(file_path) as img:
                width, height = img.size
                fmt = img.format or ext.lstrip('.').upper()
                mode = img.mode
                summary = {"width": width, "height": height, "format": fmt, "mode": mode}
                extracted_text = f"[Image: {width}x{height}, format={fmt}, mode={mode}]"

        elif kind == "pdf":
            if not HAS_PYPDF:
                return "", {}, "pypdf library not installed."
            reader = PdfReader(str(file_path))
            pages_text = []
            page_count = len(reader.pages)
            for idx, page in enumerate(reader.pages, start=1):
                txt = page.extract_text() or ""
                pages_text.append(f"--- Page {idx} ---\n{txt}")
            extracted_text = "\n\n".join(pages_text)
            char_count = len(extracted_text)
            is_scanned_likely = char_count < 50 and page_count > 0
            summary = {
                "page_count": page_count,
                "char_count": char_count,
                "is_scanned_likely": is_scanned_likely,
            }

        elif kind == "docx":
            if not HAS_DOCX:
                return "", {}, "python-docx library not installed."
            doc = docx.Document(str(file_path))
            parts = []
            paragraph_count = len(doc.paragraphs)
            table_count = len(doc.tables)

            for p in doc.paragraphs:
                if p.text.strip():
                    parts.append(p.text)

            for t_idx, table in enumerate(doc.tables, start=1):
                parts.append(f"\n[Table {t_idx}]")
                for row in table.rows:
                    row_cells = [cell.text.strip().replace('\n', ' ') for cell in row.cells]
                    parts.append(" | ".join(row_cells))

            extracted_text = "\n".join(parts)
            summary = {
                "paragraph_count": paragraph_count,
                "table_count": table_count,
                "char_count": len(extracted_text),
            }

        elif kind == "pptx":
            if not HAS_PPTX:
                return "", {}, "python-pptx library not installed."
            prs = pptx.Presentation(str(file_path))
            parts = []
            slide_count = len(prs.slides)
            for s_idx, slide in enumerate(prs.slides, start=1):
                parts.append(f"--- Slide {s_idx} ---")
                if slide.notes_slide and slide.notes_slide.notes_text_frame:
                    notes_txt = slide.notes_slide.notes_text_frame.text.strip()
                    if notes_txt:
                        parts.append(f"[Notes]: {notes_txt}")

                for shape in slide.shapes:
                    if shape.has_text_frame:
                        for paragraph in shape.text_frame.paragraphs:
                            txt = paragraph.text.strip()
                            if txt:
                                parts.append(txt)
                    elif shape.has_table:
                        for row in shape.table.rows:
                            row_cells = [cell.text.strip().replace('\n', ' ') for cell in row.cells]
                            parts.append(" | ".join(row_cells))

            extracted_text = "\n".join(parts)
            summary = {
                "slide_count": slide_count,
                "char_count": len(extracted_text),
            }

        elif kind == "xlsx":
            if not HAS_OPENPYXL:
                return "", {}, "openpyxl library not installed."
            wb = openpyxl.load_workbook(str(file_path), read_only=True, data_only=True)
            sheet_names = wb.sheetnames
            parts = []
            truncated = False

            for s_name in sheet_names:
                parts.append(f"=== Sheet: {s_name} ===")
                sheet = wb[s_name]
                row_count = 0
                for row in sheet.iter_rows(values_only=True):
                    if row_count >= MAX_EXCEL_ROWS:
                        truncated = True
                        parts.append(f"... (truncated at {MAX_EXCEL_ROWS} rows)")
                        break
                    limited_row = list(row[:MAX_EXCEL_COLS])
                    if len(row) > MAX_EXCEL_COLS:
                        truncated = True
                    row_strs = [str(c) if c is not None else "" for c in limited_row]
                    if any(row_strs):
                        parts.append("\t".join(row_strs))
                    row_count += 1
            extracted_text = "\n".join(parts)
            summary = {
                "sheet_names": sheet_names,
                "truncated": truncated,
                "char_count": len(extracted_text),
            }

        elif kind == "text":
            raw_bytes = file_path.read_bytes()
            decoded = None
            for enc in ("utf-8-sig", "utf-8", "gb18030", "latin-1"):
                try:
                    decoded = raw_bytes.decode(enc)
                    break
                except UnicodeDecodeError:
                    continue
            if decoded is None:
                decoded = raw_bytes.decode("utf-8", errors="ignore")

            if ext in (".csv", ".tsv"):
                delimiter = '\t' if ext == '.tsv' else ','
                try:
                    f_io = io.StringIO(decoded)
                    reader = csv.reader(f_io, delimiter=delimiter)
                    rows = []
                    r_count = 0
                    truncated = False
                    for r in reader:
                        if r_count >= MAX_EXCEL_ROWS:
                            truncated = True
                            break
                        rows.append(" | ".join(r[:MAX_EXCEL_COLS]))
                        r_count += 1
                    extracted_text = "\n".join(rows)
                    summary = {"row_count": r_count, "truncated": truncated, "char_count": len(extracted_text)}
                except Exception:
                    extracted_text = decoded
                    summary = {"char_count": len(extracted_text), "fallback": "raw_text"}
            else:
                extracted_text = decoded
                summary = {"char_count": len(extracted_text)}
        else:
            extracted_text = f"[Unsupported kind: {kind}]"
            summary = {}

    except Exception as e:
        error = str(e)
        extracted_text = ""
        summary = {}

    return extracted_text, summary, error


def save_and_parse_attachment(
    conn: sqlite3.Connection,
    agent_id: str,
    filename: str,
    content_bytes: bytes,
    content_type: str | None = None,
    base_dir: str | Path | None = None,
) -> dict:
    """Save, validate, parse and store an attachment in SQLite."""
    if not agent_id:
        raise ValueError("agent_id is required.")
    if not filename:
        raise ValueError("filename is required.")

    size_bytes = len(content_bytes)
    if size_bytes > MAX_FILE_SIZE_BYTES:
        raise ValueError(f"文件大小超出限制 ({size_bytes / 1024 / 1024:.1f}MB > 20MB)")

    ext = Path(filename).suffix.lower()
    if ext in LEGACY_OFFICE_EXTENSIONS:
        raise ValueError("初版暂仅支持新版 Office 格式（.docx/.pptx/.xlsx），旧版格式（.doc/.ppt/.xls）后续版本补充。")
    if ext not in SUPPORTED_EXTENSIONS:
        raise ValueError(f"不支持的文件扩展名: {ext}")

    kind, default_mime = SUPPORTED_EXTENSIONS[ext]
    mime_type = content_type or default_mime

    safe_name = sanitize_filename(filename)
    attachment_id = f"att_{uuid4().hex[:16]}"
    b_dir = _get_base_dir(base_dir)

    att_dir = _safe_resolve_path(b_dir, agent_id, attachment_id)
    att_dir.mkdir(parents=True, exist_ok=True)

    file_path = _safe_resolve_path(att_dir, safe_name)
    file_path.write_bytes(content_bytes)

    sha256_hash = hashlib.sha256(content_bytes).hexdigest()

    extracted_text, summary, parse_error = parse_attachment_file(file_path, ext, kind)
    parse_status = "failed" if parse_error else "parsed"

    extracted_text_path_str = ""
    if extracted_text:
        txt_path = _safe_resolve_path(att_dir, "extracted.txt")
        txt_path.write_text(extracted_text, encoding="utf-8")
        extracted_text_path_str = str(txt_path)

    now_iso = datetime.now(timezone.utc).isoformat()

    row_dict = {
        "id": attachment_id,
        "agent_id": agent_id,
        "message_id": None,
        "filename": filename,
        "safe_name": safe_name,
        "ext": ext,
        "mime_type": mime_type,
        "kind": kind,
        "size_bytes": size_bytes,
        "sha256": sha256_hash,
        "storage_path": str(file_path),
        "extracted_text_path": extracted_text_path_str if extracted_text_path_str else None,
        "parse_status": parse_status,
        "summary_json": json.dumps(summary, ensure_ascii=False),
        "error": parse_error,
        "created": now_iso,
    }

    with conn:
        conn.execute(
            """
            INSERT INTO wb_main_agent_attachment (
                id, agent_id, message_id, filename, safe_name, ext, mime_type,
                kind, size_bytes, sha256, storage_path, extracted_text_path,
                parse_status, summary_json, error, created
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                row_dict["id"],
                row_dict["agent_id"],
                row_dict["message_id"],
                row_dict["filename"],
                row_dict["safe_name"],
                row_dict["ext"],
                row_dict["mime_type"],
                row_dict["kind"],
                row_dict["size_bytes"],
                row_dict["sha256"],
                row_dict["storage_path"],
                row_dict["extracted_text_path"],
                row_dict["parse_status"],
                row_dict["summary_json"],
                row_dict["error"],
                row_dict["created"],
            ),
        )

    return serialize_attachment(row_dict, include_preview=True)


def get_attachment(conn: sqlite3.Connection, agent_id: str, attachment_id: str) -> dict | None:
    """Retrieve a single attachment record as dict."""
    cursor = conn.cursor()
    cursor.execute(
        "SELECT * FROM wb_main_agent_attachment WHERE id = ? AND agent_id = ?",
        (attachment_id, agent_id),
    )
    row = cursor.fetchone()
    if not row:
        return None
    cols = [col[0] for col in cursor.description]
    d = dict(zip(cols, row))
    return serialize_attachment(d, include_preview=True)


def list_attachments_for_message(conn: sqlite3.Connection, agent_id: str, message_id: str) -> list[dict]:
    """List attachments bound to a specific message."""
    cursor = conn.cursor()
    cursor.execute(
        "SELECT * FROM wb_main_agent_attachment WHERE agent_id = ? AND message_id = ? ORDER BY created ASC",
        (agent_id, message_id),
    )
    rows = cursor.fetchall()
    cols = [col[0] for col in cursor.description]
    return [serialize_attachment(dict(zip(cols, r)), include_preview=False) for r in rows]


def list_attachments_for_agent(
    conn: sqlite3.Connection,
    agent_id: str,
    *,
    kind: str = "",
) -> list[dict]:
    """List attachments belonging to an agent, optionally filtered by kind."""
    query = "SELECT * FROM wb_main_agent_attachment WHERE agent_id = ?"
    params: list[str] = [agent_id]
    if kind:
        query += " AND kind = ?"
        params.append(kind)
    query += " ORDER BY created ASC"
    cursor = conn.cursor()
    cursor.execute(query, params)
    rows = cursor.fetchall()
    cols = [col[0] for col in cursor.description]
    return [serialize_attachment(dict(zip(cols, r)), include_preview=False) for r in rows]


def list_draft_attachments(conn: sqlite3.Connection, agent_id: str) -> list[dict]:
    """List unsubmitted draft attachments (message_id IS NULL) for an agent."""
    cursor = conn.cursor()
    cursor.execute(
        "SELECT * FROM wb_main_agent_attachment WHERE agent_id = ? AND (message_id IS NULL OR message_id = '') ORDER BY created ASC",
        (agent_id,),
    )
    rows = cursor.fetchall()
    cols = [col[0] for col in cursor.description]
    return [serialize_attachment(dict(zip(cols, r)), include_preview=True) for r in rows]


def bind_attachments_to_message(
    conn: sqlite3.Connection,
    agent_id: str,
    attachment_ids: list[str],
    message_id: str,
) -> list[dict]:
    """Bind draft attachments to a sent message."""
    if not attachment_ids:
        return []
    if len(attachment_ids) > MAX_ATTACHMENTS_PER_MESSAGE:
        raise ValueError(f"单条消息最多绑定 {MAX_ATTACHMENTS_PER_MESSAGE} 个附件 (当前 {len(attachment_ids)})")

    placeholders = ",".join("?" for _ in attachment_ids)
    cursor = conn.cursor()
    cursor.execute(
        f"SELECT id, agent_id, message_id FROM wb_main_agent_attachment WHERE id IN ({placeholders})",
        attachment_ids,
    )
    rows = cursor.fetchall()
    found_map = {r[0]: (r[1], r[2]) for r in rows}

    for att_id in attachment_ids:
        if att_id not in found_map:
            raise ValueError(f"附件不存在: {att_id}")
        owner_agent, cur_msg = found_map[att_id]
        if owner_agent != agent_id:
            raise ValueError(f"附件 {att_id} 不属于当前 Agent")

    with conn:
        for att_id in attachment_ids:
            conn.execute(
                "UPDATE wb_main_agent_attachment SET message_id = ? WHERE id = ?",
                (message_id, att_id),
            )

    return list_attachments_for_message(conn, agent_id, message_id)


def delete_attachment(
    conn: sqlite3.Connection,
    agent_id: str,
    attachment_id: str,
    only_draft: bool = True,
    base_dir: str | Path | None = None,
) -> bool:
    """Delete attachment record and associated files on disk."""
    cursor = conn.cursor()
    cursor.execute(
        "SELECT id, agent_id, message_id, storage_path FROM wb_main_agent_attachment WHERE id = ? AND agent_id = ?",
        (attachment_id, agent_id),
    )
    row = cursor.fetchone()
    if not row:
        return False

    _, _, message_id, storage_path = row
    if only_draft and message_id:
        raise ValueError("已绑定消息的附件不可删除")

    if storage_path:
        p = Path(storage_path)
        att_dir = p.parent
        b_dir = _get_base_dir(base_dir)
        try:
            if att_dir.resolve().is_relative_to(b_dir.resolve()) and att_dir.exists():
                shutil.rmtree(att_dir, ignore_errors=True)
        except Exception:
            pass

    with conn:
        conn.execute("DELETE FROM wb_main_agent_attachment WHERE id = ?", (attachment_id,))

    return True


def delete_agent_attachments(
    conn: sqlite3.Connection,
    agent_id: str,
    base_dir: str | Path | None = None,
) -> int:
    """Delete every attachment record and stored file for one agent."""
    rows = conn.execute(
        "SELECT id, storage_path FROM wb_main_agent_attachment WHERE agent_id=?",
        (agent_id,),
    ).fetchall()
    base = _get_base_dir(base_dir).resolve()
    for row in rows:
        storage_path = str(row[1] or "")
        if storage_path:
            attachment_dir = Path(storage_path).parent
            try:
                if attachment_dir.resolve().is_relative_to(base) and attachment_dir.exists():
                    shutil.rmtree(attachment_dir, ignore_errors=True)
            except Exception:
                pass
        conn.execute(
            "DELETE FROM wb_main_agent_attachment WHERE id=? AND agent_id=?",
            (row[0], agent_id),
        )
    return len(rows)


def read_attachment_text(
    record: dict,
    offset: int = 0,
    limit: int = 8000,
    base_dir: str | Path | None = None,
) -> dict:
    """Paginate extracted text from attachment."""
    txt_path_str = record.get("extracted_text_path") or record.get("internal_extracted_path")
    full_text = ""
    if txt_path_str and Path(txt_path_str).exists():
        try:
            full_text = Path(txt_path_str).read_text(encoding="utf-8")
        except Exception:
            full_text = ""

    total_chars = len(full_text)
    safe_offset = max(0, offset)
    safe_limit = max(1, limit)
    slice_text = full_text[safe_offset : safe_offset + safe_limit]
    has_more = (safe_offset + safe_limit) < total_chars

    return {
        "text": slice_text,
        "offset": safe_offset,
        "limit": safe_limit,
        "total_chars": total_chars,
        "has_more": has_more,
    }


def serialize_attachment(row_or_dict: sqlite3.Row | dict, include_preview: bool = False) -> dict:
    """Serialize attachment record safely for API/UI response."""
    if isinstance(row_or_dict, sqlite3.Row):
        d = dict(row_or_dict)
    else:
        d = dict(row_or_dict)

    internal_storage = d.pop("storage_path", "")
    internal_extracted = d.pop("extracted_text_path", "")

    d["internal_path"] = internal_storage
    d["internal_extracted_path"] = internal_extracted

    summary_raw = d.get("summary_json", "{}")
    try:
        d["summary"] = json.loads(summary_raw) if isinstance(summary_raw, str) else summary_raw
    except Exception:
        d["summary"] = {}
    d.pop("summary_json", None)

    if include_preview:
        preview = ""
        if internal_extracted and Path(internal_extracted).exists():
            try:
                full = Path(internal_extracted).read_text(encoding="utf-8")
                preview = full[:MAX_INLINE_TEXT_CHARS]
            except Exception:
                preview = ""
        d["preview_text"] = preview

    return d


def format_attachments_for_prompt(
    attachments: list[dict],
    max_per_file: int = 2000,
    total_budget: int = 6000,
) -> str:
    """Format attachments into a structured text block for Main Agent context injection."""
    if not attachments:
        return ""

    blocks = ["\n[Attached Files & Context]"]
    current_chars = 0

    for att in attachments:
        filename = att.get("filename", "file")
        kind = att.get("kind", "file")
        summary = att.get("summary", {})
        err = att.get("error", "")

        header = f"--- Attachment: {filename} (Kind: {kind}) ---"
        if err:
            content_snippet = f"[Parse Error]: {err}"
        else:
            extracted = ""
            ext_path = att.get("internal_extracted_path")
            if ext_path and Path(ext_path).exists():
                try:
                    extracted = Path(ext_path).read_text(encoding="utf-8")
                except Exception:
                    extracted = ""
            elif "preview_text" in att:
                extracted = att["preview_text"]

            if not extracted:
                extracted = f"[Summary]: {json.dumps(summary, ensure_ascii=False)}"

            content_snippet = extracted[:max_per_file]
            if len(extracted) > max_per_file:
                content_snippet += f"\n... (content truncated, total chars: {len(extracted)})"

        file_block = f"{header}\n{content_snippet}\n"
        if current_chars + len(file_block) > total_budget:
            remaining = total_budget - current_chars
            if remaining > 200:
                blocks.append(file_block[:remaining] + "\n... (total prompt budget reached)")
            else:
                blocks.append("... [Additional attachments omitted due to prompt size budget]")
            break

        blocks.append(file_block)
        current_chars += len(file_block)

    return "\n".join(blocks)
