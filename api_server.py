#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import math
import os
import random
import re
import sqlite3
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib import error as urllib_error
from urllib import request as urllib_request
from urllib.parse import parse_qs, quote, unquote, urlparse


APP_ROOT = Path(__file__).resolve().parent
WORKSPACE_ROOT = APP_ROOT.parent
APP_DATA_ROOT = APP_ROOT / "data"
CURRENT_APPROVED_QI_HASHES = tuple(
    json.loads((APP_ROOT / "current_approved_qi_hashes.json").read_text())["excerptHashes"]
)
LEGACY_WEAVER_ROW_CAP = 60
LEGACY_WEAVER_PROCESS_MAX_MS = 5000
WEAVER_REWORK_FILTERS = {"rework", "rework_requested", "rejected", "poetry_please_repairs", "weaver_qc_rework"}
WEAVER_LEDGER_OWNED_FILTERS = {"all", "current_titles", "current_titles_held", "coverage_needs", *WEAVER_REWORK_FILTERS}
WEAVER_NO_LEGACY_FALLBACK_FILTERS = WEAVER_LEDGER_OWNED_FILTERS


class EmptyHandoffQueueError(RuntimeError):
    pass


def env_path(name: str, default: Path) -> Path:
    value = os.environ.get(name, "").strip()
    return Path(value).expanduser() if value else default


FORMAL_CATALOG_DB = env_path("PIG_FORMAL_CATALOG_DB", WORKSPACE_ROOT / "poetry_catalog" / "formal_catalog.db")
EXCERPT_RUNTIME_DB = env_path(
    "PIG_EXCERPT_RUNTIME_DB",
    APP_DATA_ROOT / "excerpt_library_runtime.db"
    if (APP_DATA_ROOT / "excerpt_library_runtime.db").exists()
    else WORKSPACE_ROOT.parent / "Excerpt Management" / "data" / "excerpt_library_runtime.db",
)
QI_STATUS_DB = env_path(
    "PIG_QI_STATUS_DB",
    APP_DATA_ROOT / "excerpt_library_qi_status.db"
    if (APP_DATA_ROOT / "excerpt_library_qi_status.db").exists()
    else WORKSPACE_ROOT.parent / "Excerpt Management" / "data" / "excerpt_library_qi_status.db",
)
NORMALIZED_EXCERPT_DB = env_path(
    "PIG_NORMALIZED_EXCERPT_DB",
    APP_DATA_ROOT / "excerpt_library_normalized.db"
    if (APP_DATA_ROOT / "excerpt_library_normalized.db").exists()
    else WORKSPACE_ROOT.parent / "Excerpt Management" / "data" / "excerpt_library_normalized.db",
)
SHORT_POEMS_JSON = env_path(
    "PIG_SHORT_POEMS_JSON",
    APP_DATA_ROOT / "full-poems-120-or-less-v74.json"
    if (APP_DATA_ROOT / "full-poems-120-or-less-v74.json").exists()
    else WORKSPACE_ROOT / "poetry_catalog" / "exports" / "full-poems-120-or-less-v74.json",
)
ALL_FULL_POEMS_JSON = env_path(
    "PIG_ALL_FULL_POEMS_JSON",
    APP_DATA_ROOT / "full-poems-all.json"
    if (APP_DATA_ROOT / "full-poems-all.json").exists()
    else WORKSPACE_ROOT / "poetry_catalog" / "exports" / "full-poems-all.json",
)
FP_REQUIRED_FIELDS = (
    "contentId",
    "imageId",
    "imageType",
    "bookShortener",
    "author",
    "book",
    "title",
    "excerpt",
    "releaseCatalog",
)
POETRY_PLEASE_SCORE_CACHE: dict[str, object] = {"expires": 0.0, "rows": []}
POETRY_PLEASE_RANKED_CACHE_TTL_SECONDS = 60
POETRY_PLEASE_RANKED_RECORD_CACHE_TTL_SECONDS = 600
POETRY_PLEASE_RANKED_PAYLOAD_CACHE: dict[str, tuple[float, dict]] = {}
POETRY_PLEASE_RANKED_RECORD_CACHE: dict[tuple[str, str], tuple[float, dict]] = {}
POETRY_PLEASE_RANKED_CACHE_LOCK = threading.Lock()
POETRY_PLEASE_FP_FLAG_CACHE: dict[str, object] = {"expires": 0.0, "rows": []}
FULL_POEM_SORTED_CACHE: dict[str, object] = {"expires": 0.0, "rows": []}
BOOK_AUTHOR_MAP_JSON = env_path(
    "PIG_BOOK_AUTHOR_MAP_JSON",
    APP_DATA_ROOT / "book_author_map.json",
)
ARTIST_HANDLE_SPREADSHEET_ID = os.environ.get(
    "PIG_ARTIST_HANDLE_SPREADSHEET_ID",
    "1vy5K8r9S-C4cV5qLqQquw35ZhMz8X5dlFaB4h4tZ4_o",
).strip()
ARTIST_HANDLE_SHEET_NAME = os.environ.get(
    "PIG_ARTIST_HANDLE_SHEET_NAME",
    "Handle Database (all entries)",
).strip()


def poetry_please_ranked_texts_url() -> str:
    return os.environ.get(
        "POETRY_PLEASE_RANKED_TEXTS_URL",
        "https://poetryplease.org/api/pig/ranked-texts",
    ).strip()


def poetry_please_content_scores_url() -> str:
    return os.environ.get(
        "POETRY_PLEASE_CONTENT_SCORES_URL",
        "https://poetryplease.org/api/internal/contentScores",
    ).strip()


def poetry_please_content_flag_audit_url() -> str:
    return os.environ.get(
        "POETRY_PLEASE_CONTENT_FLAG_AUDIT_URL",
        "https://poetryplease.org/api/internal/contentFlagAudit",
    ).strip()


def poetry_please_auth_token() -> str:
    return os.environ.get("POETRY_PLEASE_AUTH_TOKEN", "").strip()


def poetry_please_api_key() -> str:
    return os.environ.get("POETRY_PLEASE_API_KEY", "").strip()


def poetry_please_auth_headers() -> list[str]:
    headers: list[str] = []

    api_key = poetry_please_api_key()
    if api_key:
        headers.append(f"x-api-key: {api_key}")

    token = poetry_please_auth_token()
    if token:
        headers.append(f"Authorization: Bearer {token}")

    return headers


def poetry_please_token_error() -> str | None:
    if poetry_please_api_key():
        return None

    token = poetry_please_auth_token()
    if not token:
        return "Neither POETRY_PLEASE_API_KEY nor POETRY_PLEASE_AUTH_TOKEN is configured."

    parts = token.split(".")
    if len(parts) < 2:
        return None

    try:
        payload = parts[1]
        payload += "=" * (-len(payload) % 4)
        decoded = json.loads(base64.urlsafe_b64decode(payload.encode("utf-8")).decode("utf-8"))
    except Exception:
        return None

    exp = decoded.get("exp")
    if not isinstance(exp, int):
        return None
    if exp <= int(time.time()):
        return "POETRY_PLEASE_AUTH_TOKEN has expired. Add a durable POETRY_PLEASE_API_KEY or a fresh Poetry Please token to .env and restart P.I.G."
    return None


def weaver_graphics_requests_url() -> str:
    return os.environ.get(
        "WEAVER_PIG_GRAPHICS_REQUESTS_URL",
        "https://weaver.buttonpoetry.com/api/pig/graphics-requests",
    ).strip()


def weaver_graphics_request_books_url() -> str:
    return os.environ.get(
        "WEAVER_PIG_GRAPHICS_REQUEST_BOOKS_URL",
        "https://weaver.buttonpoetry.com/api/pig/graphics-request-books",
    ).strip()


def weaver_completed_graphics_url() -> str:
    return os.environ.get(
        "WEAVER_PIG_COMPLETED_GRAPHICS_URL",
        "https://weaver.buttonpoetry.com/api/pig/completed-graphics",
    ).strip()


def weaver_graphics_handoff_base_url() -> str:
    return os.environ.get(
        "WEAVER_GRAPHICS_HANDOFF_BASE_URL",
        "https://weaver-912447899335.us-central1.run.app/graphics-handoff",
    ).strip().rstrip("/")


def weaver_graphics_handoff_books_url() -> str:
    return f"{weaver_graphics_handoff_base_url()}/books"


def default_drive_folder_id() -> str:
    return os.environ.get("PIG_DEFAULT_DRIVE_FOLDER_ID", "").strip()


def default_drive_folder_name() -> str:
    return os.environ.get("PIG_DEFAULT_DRIVE_FOLDER_NAME", "").strip()


def server_drive_upload_enabled() -> bool:
    return bool(default_drive_folder_id())


def editable_projects_folder_id() -> str:
    return os.environ.get("PIG_EDITABLE_PROJECTS_FOLDER_ID", "").strip()


def editable_projects_folder_name() -> str:
    return os.environ.get("PIG_EDITABLE_PROJECTS_FOLDER_NAME", "").strip()


def book_specific_templates_folder_id() -> str:
    return os.environ.get("PIG_BOOK_SPECIFIC_TEMPLATES_FOLDER_ID", "").strip() or editable_projects_folder_id()


def dict_factory(cursor: sqlite3.Cursor, row: tuple) -> dict:
    return {col[0]: row[idx] for idx, col in enumerate(cursor.description)}


def open_connection(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path)
    connection.row_factory = dict_factory
    return connection


def load_dotenv() -> None:
    for candidate in (APP_ROOT / ".env", WORKSPACE_ROOT / ".env"):
        if not candidate.exists():
            continue

        for raw_line in candidate.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue

            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value


def fetch_service_account_access_token() -> str:
    metadata_request = urllib_request.Request(
        "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token",
        headers={"Metadata-Flavor": "Google"},
    )
    try:
        with urllib_request.urlopen(metadata_request, timeout=10) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except Exception as exc:
        raise RuntimeError("Could not fetch the Cloud Run service account access token.") from exc

    token = str(payload.get("access_token", "")).strip()
    if not token:
        raise RuntimeError("Cloud Run service account token response did not include an access token.")
    return token


def decode_data_url(data_url: str) -> tuple[str, bytes]:
    if not data_url.startswith("data:") or "," not in data_url:
        raise ValueError("Invalid image payload.")

    header, encoded = data_url.split(",", 1)
    mime_type = header[5:].split(";")[0] or "application/octet-stream"
    if ";base64" not in header:
        raise ValueError("Image payload must be base64 encoded.")
    return mime_type, base64.b64decode(encoded)


TRANSIENT_GOOGLE_STATUS_CODES = {429, 500, 502, 503, 504}


def drive_api_request(url: str, *, method: str = "GET", body: bytes | None = None, headers: dict | None = None) -> dict:
    access_token = fetch_service_account_access_token()
    request_headers = {
        "Authorization": f"Bearer {access_token}",
        **(headers or {}),
    }
    attempts = 3 if method == "GET" else 1
    for attempt in range(attempts):
        request = urllib_request.Request(url, data=body, headers=request_headers, method=method)
        try:
            with urllib_request.urlopen(request, timeout=60) as response:
                content = response.read().decode("utf-8")
            return json.loads(content) if content else {}
        except urllib_error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            try:
                payload = json.loads(detail)
                message = payload.get("error", {}).get("message") or detail
            except Exception:
                message = detail or str(exc)
            if exc.code in TRANSIENT_GOOGLE_STATUS_CODES and attempt < attempts - 1:
                time.sleep(0.75 * (attempt + 1))
                continue
            raise RuntimeError(f"Google API request failed ({exc.code}): {message}")
        except Exception as exc:
            if attempt < attempts - 1:
                time.sleep(0.75 * (attempt + 1))
                continue
            raise RuntimeError("Google API request failed.") from exc

    raise RuntimeError("Google API request failed.")


def drive_api_bytes_request(url: str) -> bytes:
    access_token = fetch_service_account_access_token()
    request = urllib_request.Request(url, headers={"Authorization": f"Bearer {access_token}"})
    try:
        with urllib_request.urlopen(request, timeout=60) as response:
            return response.read()
    except urllib_error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Google API request failed ({exc.code}): {detail or exc.reason}") from exc


def upload_image_to_drive(folder_id: str, file_name: str, image_data_url: str) -> dict:
    mime_type, image_bytes = decode_data_url(image_data_url)
    return upload_bytes_to_drive(folder_id, file_name, mime_type, image_bytes, make_public=True)


def upload_editable_project_sidecar(folder_id: str, file_name: str, project: dict) -> dict:
    if not folder_id:
        raise ValueError("A Drive folder is required.")
    if not isinstance(project, dict):
        raise ValueError("An editable project payload is required.")

    base_name = re.sub(r"\.(png|jpe?g)$", "", str(file_name or "").strip(), flags=re.IGNORECASE)
    project_file_name = f"{sanitize_project_file_name(base_name or project.get('pigProjectId') or project.get('id'))}.editable.json"
    initial_body = json.dumps(project, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
    upload = upload_bytes_to_drive(folder_id, project_file_name, "application/json", initial_body)

    project_file_id = upload["id"]
    project_url = upload["assetUrl"]
    project["exportState"] = {
        **(project.get("exportState") if isinstance(project.get("exportState"), dict) else {}),
        "editableProjectFileId": project_file_id,
        "editableProjectUrl": project_url,
        "editableProjectSavedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    project["assetRefs"] = [
        ref
        for ref in (project.get("assetRefs") or [])
        if not isinstance(ref, dict) or ref.get("kind") != "pig.editableProjectJson"
    ] + [
        {
            "kind": "pig.editableProjectJson",
            "assetFileId": project_file_id,
            "assetUrl": project_url,
            "createdTime": upload.get("createdTime") or "",
        }
    ]
    final_body = json.dumps(project, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
    update_drive_file_bytes(project_file_id, project_file_name, "application/json", final_body)

    return {
        "projectFileId": project_file_id,
        "projectFileName": project_file_name,
        "projectUrl": project_url,
        "createdTime": upload.get("createdTime") or "",
        "updatedExisting": False,
    }


def upload_bytes_to_drive(folder_id: str, file_name: str, mime_type: str, content: bytes, *, make_public: bool = False) -> dict:
    boundary = f"pig-{int(time.time() * 1000)}"
    metadata = {
        "name": file_name,
        "mimeType": mime_type,
        "parents": [folder_id],
    }

    body = b"".join(
        [
            f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{json.dumps(metadata)}\r\n".encode("utf-8"),
            f"--{boundary}\r\nContent-Type: {mime_type}\r\n\r\n".encode("utf-8"),
            content,
            f"\r\n--{boundary}--".encode("utf-8"),
        ]
    )

    payload = drive_api_request(
        "https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart&supportsAllDrives=true&fields=id,name,webViewLink,webContentLink,thumbnailLink,createdTime",
        method="POST",
        body=body,
        headers={"Content-Type": f"multipart/related; boundary={boundary}"},
    )

    file_id = str(payload.get("id", "")).strip()
    if not file_id:
        raise RuntimeError("Drive upload failed.")

    if make_public:
        try:
            drive_api_request(
                f"https://www.googleapis.com/drive/v3/files/{file_id}/permissions?supportsAllDrives=true",
                method="POST",
                body=json.dumps({"role": "reader", "type": "anyone"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
        except Exception:
            pass

    return {
        "id": file_id,
        "fileId": file_id,
        "assetFileId": file_id,
        "name": payload.get("name") or file_name,
        "createdTime": payload.get("createdTime") or "",
        "assetCreatedTime": payload.get("createdTime") or "",
        "assetUrl": payload.get("webViewLink") or f"https://drive.google.com/file/d/{file_id}/view",
        "assetPreviewUrl": payload.get("thumbnailLink") or f"https://drive.google.com/thumbnail?id={file_id}&sz=w1600",
    }


def update_drive_file_bytes(file_id: str, file_name: str, mime_type: str, content: bytes) -> dict:
    boundary = f"pig-{int(time.time() * 1000)}"
    metadata = {"name": file_name, "mimeType": mime_type}
    body = b"".join(
        [
            f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{json.dumps(metadata)}\r\n".encode("utf-8"),
            f"--{boundary}\r\nContent-Type: {mime_type}\r\n\r\n".encode("utf-8"),
            content,
            f"\r\n--{boundary}--".encode("utf-8"),
        ]
    )
    return drive_api_request(
        f"https://www.googleapis.com/upload/drive/v3/files/{quote(file_id)}?uploadType=multipart&supportsAllDrives=true&fields=id,name,webViewLink,createdTime,modifiedTime",
        method="PATCH",
        body=body,
        headers={"Content-Type": f"multipart/related; boundary={boundary}"},
    )


def is_drive_not_found_error(error: Exception) -> bool:
    message = str(error or "").lower()
    return "google api request failed (404)" in message or "file not found" in message


def sanitize_project_file_name(value: object) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", str(value or "").strip()).strip("-._")
    return cleaned[:120] or f"project-{int(time.time())}"


EDITABLE_PROJECT_INDEX_NAME = "pig-editable-project-index.json"
BOOK_SPECIFIC_TEMPLATE_INDEX_NAME = "pig-book-specific-template-index.json"
STUDIO_LAYOUT_INDEX_NAME = "pig-studio-layout-index.json"
STUDIO_VARIANT_INDEX_NAME = "pig-studio-variant-index.json"
CONTEST_TEMPLATE_INDEX_NAME = "pig-contest-template-index.json"
FALL_SHORT_FORM_PROGRAM_ID = "button-poetry-s-fall-2026-short-form-contest-da82891d"
FALL_SHORT_FORM_CONTEST_LABEL = "Button Poetry's Fall 2026 Short Form Contest"
SHORT_FORM_STARTER_TEMPLATES = {
    "short-form-left", "short-form-center", "short-form-right",
    "short-form-left-square", "short-form-center-square", "short-form-right-square",
}
BOOK_SPECIFIC_TEMPLATE_MAX_IMAGE_BYTES = 12 * 1024 * 1024
BOOK_SPECIFIC_TEMPLATE_MAX_STATE_BYTES = 256 * 1024
STUDIO_LAYOUT_KEYS = {
    "editorial", "artsy", "badge", "black-name-bar", "circle-bar", "box",
    "typewriter-1", "typewriter-2", "text-emphasis", "text-emphasis-logo",
    "white-on-black", "white-on-black-45", "short-form-left", "short-form-center",
    "short-form-right", "short-form-left-square", "short-form-center-square",
    "short-form-right-square", "crested-underline", "simple",
    "printed-book-page", "printed-book-full-page-wood", "printed-book-transparent-page",
    "printed-book-left-page-wood", "printed-book-left-close-page", "printed-book-left-transparent-page",
    "printed-book-owned-paper-0012", "printed-book-owned-paper-0013", "printed-book-owned-paper-0014", "printed-book-owned-paper-0015", "printed-book-owned-paper-0020", "printed-book-owned-paper-0027", "printed-book-owned-paper-0021",
}
STUDIO_VARIANT_STARTERS = {
    "editorial": {
        "editorial", "artsy", "simple", "crested-underline", "text-emphasis",
        "white-on-black", "badge", "typewriter-2", "black-name-bar", "box",
    },
    "printedBook": {
        "printed-book-page", "printed-book-full-page-wood", "printed-book-transparent-page",
        "printed-book-left-page-wood", "printed-book-left-close-page", "printed-book-left-transparent-page",
        "printed-book-owned-paper-0012", "printed-book-owned-paper-0013", "printed-book-owned-paper-0014", "printed-book-owned-paper-0015", "printed-book-owned-paper-0020", "printed-book-owned-paper-0027", "printed-book-owned-paper-0021",
    },
}
STUDIO_VARIANT_CANVAS_PRESETS = {"2160x2700", "1080x1080", "2160x3840"}
STUDIO_LAYOUT_NUMERIC_LIMITS = {
    "fontSize": (24, 180), "textBoxX": (0, 100), "textBoxY": (0, 100),
    "textBoxWidth": (10, 100), "textBoxHeight": (10, 100),
    "titleFontSize": (8, 120), "titleX": (0, 100), "titleY": (0, 100),
    "attributionFontSize": (8, 120), "attributionX": (0, 100), "attributionY": (0, 100),
    "secondaryAttributionFontSize": (8, 120), "secondaryAttributionX": (0, 100),
    "secondaryAttributionY": (0, 100),
    "buttonLogoX": (0, 100), "buttonLogoY": (0, 100), "buttonLogoSize": (2, 18),
    "studioWebsiteX": (0, 100), "studioWebsiteY": (0, 100), "studioWebsiteSize": (1, 5),
    "quoteMarkX": (0, 100), "quoteMarkY": (0, 100),
    "chapbookBadgeX": (0, 100), "chapbookBadgeY": (0, 100), "chapbookBadgeSize": (8, 35),
}


def drive_query_literal(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def find_file_in_drive_folder(folder_id: str, file_name: str) -> str:
    if not folder_id:
        return ""
    query = (
        f"'{drive_query_literal(folder_id)}' in parents "
        f"and name = '{drive_query_literal(file_name)}' "
        "and trashed = false"
    )
    data = drive_api_request(
        "https://www.googleapis.com/drive/v3/files"
        f"?supportsAllDrives=true&includeItemsFromAllDrives=true"
        f"&fields=files(id,name,webViewLink,createdTime)"
        f"&q={quote(query)}",
    )
    files = data.get("files") or []
    return str(files[0].get("id") or "").strip() if files else ""


def find_file_in_editable_projects_folder(file_name: str) -> str:
    folder_id = editable_projects_folder_id()
    if not folder_id:
        return ""

    query = (
        f"'{drive_query_literal(folder_id)}' in parents "
        f"and name = '{drive_query_literal(file_name)}' "
        "and trashed = false"
    )
    try:
        data = drive_api_request(
            "https://www.googleapis.com/drive/v3/files"
            f"?supportsAllDrives=true&includeItemsFromAllDrives=true"
            f"&fields=files(id,name,webViewLink,createdTime)"
            f"&q={quote(query)}",
        )
    except Exception:
        return ""

    files = data.get("files") or []
    return str(files[0].get("id") or "").strip() if files else ""


def load_book_specific_template_index() -> tuple[str, dict]:
    folder_id = book_specific_templates_folder_id()
    if not folder_id:
        raise RuntimeError("Shared book-specific template storage is not configured.")
    file_id = find_file_in_drive_folder(folder_id, BOOK_SPECIFIC_TEMPLATE_INDEX_NAME)
    if not file_id:
        return "", {"kind": "pig.bookSpecificTemplateIndex", "schemaVersion": 2, "templates": []}
    index = drive_api_request(
        f"https://www.googleapis.com/drive/v3/files/{quote(file_id)}?alt=media&supportsAllDrives=true"
    )
    if not isinstance(index, dict):
        index = {}
    if not isinstance(index.get("templates"), list):
        index["templates"] = []
    index.setdefault("kind", "pig.bookSpecificTemplateIndex")
    index.setdefault("schemaVersion", 2)
    return file_id, index


def save_book_specific_template_index(file_id: str, index: dict) -> None:
    folder_id = book_specific_templates_folder_id()
    index["updatedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    body = json.dumps(index, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
    if file_id:
        update_drive_file_bytes(file_id, BOOK_SPECIFIC_TEMPLATE_INDEX_NAME, "application/json", body)
    else:
        upload_bytes_to_drive(folder_id, BOOK_SPECIFIC_TEMPLATE_INDEX_NAME, "application/json", body)


def load_studio_layout_index() -> tuple[str, dict]:
    folder_id = book_specific_templates_folder_id()
    if not folder_id:
        raise RuntimeError("Shared template storage is not configured.")
    file_id = find_file_in_drive_folder(folder_id, STUDIO_LAYOUT_INDEX_NAME)
    if not file_id:
        return "", {"kind": "pig.studioLayoutIndex", "schemaVersion": 1, "layouts": {}}
    index = drive_api_request(
        f"https://www.googleapis.com/drive/v3/files/{quote(file_id)}?alt=media&supportsAllDrives=true"
    )
    if not isinstance(index, dict) or not isinstance(index.get("layouts"), dict):
        raise ValueError("Shared Studio layout index is invalid.")
    return file_id, index


def validate_studio_layout_values(values: object) -> dict:
    if not isinstance(values, dict):
        raise ValueError("Layout settings must be an object.")
    cleaned = {}
    for key, value in values.items():
        if key in STUDIO_LAYOUT_NUMERIC_LIMITS:
            number = float(value)
            minimum, maximum = STUDIO_LAYOUT_NUMERIC_LIMITS[key]
            if not math.isfinite(number) or not minimum <= number <= maximum:
                raise ValueError(f"{key} is outside its allowed range.")
            cleaned[key] = str(number).removesuffix(".0")
        elif key == "fontFamily" and value in {"Georgia", "Palatino", "Helvetica", "Courier Prime"}:
            cleaned[key] = value
        elif key == "textAlign" and value in {"left", "center", "right"}:
            cleaned[key] = value
        elif key in {"textBoxAnchor", "titleAnchor", "attributionAnchor", "secondaryAttributionAnchor"} and value in {"left", "center", "right"}:
            cleaned[key] = value
        elif key in {"titleEnabled", "authorEnabled", "secondaryAttributionEnabled"} and value in {"on", "off"}:
            cleaned[key] = value
        elif key == "buttonLogoMode" and value in {"none", "auto", "semicolon-black", "semicolon-white", "text-black", "text-white"}:
            cleaned[key] = value
        elif key == "buttonWebsiteEnabled" and value in {"on", "off"}:
            cleaned[key] = value
        elif key == "chapbookBadgeEnabled" and value in {"auto", "on", "off"}:
            cleaned[key] = value
        elif key == "buttonWebsiteText" and isinstance(value, str) and 0 < len(value.strip()) <= 120 and "\n" not in value and "\r" not in value:
            cleaned[key] = value.strip()
        else:
            raise ValueError(f"Unsupported layout setting: {key}.")
    return cleaned


def save_studio_layout(key: str, payload: dict, editor_email: str) -> dict:
    if key not in STUDIO_LAYOUT_KEYS:
        raise ValueError("This built-in layout cannot be edited in Studio.")
    file_id, index = load_studio_layout_index()
    layouts = index["layouts"]
    current = layouts.get(key) or {"revision": 0, "values": {}, "history": []}
    revision = int(current.get("revision") or 0)
    if payload.get("expectedRevision") != revision:
        raise ValueError("This layout changed since you loaded it. Reload it before saving.")
    history = list(current.get("history") or [])
    history.append({
        "revision": revision,
        "values": current.get("values") or {},
        "updatedAt": current.get("updatedAt"),
        "updatedBy": current.get("updatedBy"),
    })
    if "revertToRevision" in payload:
        target = next((item for item in history if item.get("revision") == payload["revertToRevision"]), None)
        if target is None:
            raise ValueError("That layout revision is unavailable.")
        values = validate_studio_layout_values(target.get("values") or {})
    else:
        values = validate_studio_layout_values(payload.get("values"))
    layout = {
        "revision": revision + 1,
        "values": values,
        "history": history,
        "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "updatedBy": editor_email,
    }
    layouts[key] = layout
    index["updatedAt"] = layout["updatedAt"]
    body = json.dumps(index, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
    if file_id:
        update_drive_file_bytes(file_id, STUDIO_LAYOUT_INDEX_NAME, "application/json", body)
    else:
        upload_bytes_to_drive(book_specific_templates_folder_id(), STUDIO_LAYOUT_INDEX_NAME, "application/json", body)
    return layout


def load_studio_variant_index() -> tuple[str, dict]:
    folder_id = book_specific_templates_folder_id()
    if not folder_id:
        raise RuntimeError("Shared template storage is not configured.")
    file_id = find_file_in_drive_folder(folder_id, STUDIO_VARIANT_INDEX_NAME)
    if not file_id:
        return "", {"kind": "pig.studioVariantIndex", "schemaVersion": 1, "variants": []}
    index = drive_api_request(
        f"https://www.googleapis.com/drive/v3/files/{quote(file_id)}?alt=media&supportsAllDrives=true"
    )
    if not isinstance(index, dict) or not isinstance(index.get("variants"), list):
        raise ValueError("Shared Studio variant index is invalid.")
    return file_id, index


def save_studio_variant_index(file_id: str, index: dict) -> None:
    body = json.dumps(index, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
    if file_id:
        update_drive_file_bytes(file_id, STUDIO_VARIANT_INDEX_NAME, "application/json", body)
    else:
        upload_bytes_to_drive(book_specific_templates_folder_id(), STUDIO_VARIANT_INDEX_NAME, "application/json", body)


def list_studio_variants() -> list[dict]:
    _file_id, index = load_studio_variant_index()
    return [item for item in index["variants"] if isinstance(item, dict) and not item.get("archivedAt")]


def validate_studio_variant_identity(payload: dict) -> tuple[str, str, str, str]:
    name = str(payload.get("name") or "").strip()
    family = str(payload.get("family") or "").strip()
    starter = str(payload.get("starterTemplate") or "").strip()
    canvas = str(payload.get("canvasPreset") or "").strip()
    if not name or len(name) > 120 or "\n" in name or "\r" in name:
        raise ValueError("Enter a variant name of up to 120 characters.")
    if starter not in STUDIO_VARIANT_STARTERS.get(family, set()):
        raise ValueError("Choose an approved Editorial or Printed Book starter.")
    if canvas not in STUDIO_VARIANT_CANVAS_PRESETS:
        raise ValueError("Choose a supported canvas size.")
    return name, family, starter, canvas


def studio_variant_background(payload: dict) -> tuple[str, bytes]:
    data_url = str(payload.get("backgroundImageDataUrl") or "").strip()
    if not data_url:
        return "", b""
    mime_type, image_bytes = decode_data_url(data_url)
    if mime_type not in {"image/png", "image/jpeg"} or len(image_bytes) > BOOK_SPECIFIC_TEMPLATE_MAX_IMAGE_BYTES:
        raise ValueError("Variant background must be a PNG or JPEG no larger than 12 MB.")
    return mime_type, image_bytes


def save_studio_variant(payload: dict, editor_email: str, variant_id: str = "") -> dict:
    file_id, index = load_studio_variant_index()
    variants = index["variants"]
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    if variant_id:
        variant = next((item for item in variants if isinstance(item, dict) and item.get("id") == variant_id), None)
        if not variant or variant.get("archivedAt"):
            raise ValueError("This named variant is unavailable.")
        if payload.get("expectedRevision") != variant.get("revision"):
            raise ValueError("This variant changed since you loaded it. Reload before saving.")
        if payload.get("archived") is True:
            variant["archivedAt"] = now
            variant["archivedBy"] = editor_email
        else:
            name, family, starter, canvas = validate_studio_variant_identity({
                "name": payload.get("name", variant.get("name")),
                "family": variant.get("family"),
                "starterTemplate": variant.get("starterTemplate"),
                "canvasPreset": payload.get("canvasPreset", variant.get("canvasPreset")),
            })
            if any(item is not variant and isinstance(item, dict) and not item.get("archivedAt")
                   and item.get("family") == family and str(item.get("name") or "").casefold() == name.casefold()
                   for item in variants):
                raise ValueError("That family already has a variant with this name.")
            history = list(variant.get("history") or [])
            if "revertToRevision" in payload:
                prior = next((item for item in history if item.get("revision") == payload["revertToRevision"]), None)
                if prior is None:
                    raise ValueError("That variant version is unavailable.")
                values = validate_studio_layout_values(prior.get("values") or {})
                canvas = prior.get("canvasPreset", canvas)
                background_file_id = prior.get("backgroundAssetFileId") or ""
                background_mime_type = prior.get("backgroundMimeType") or ""
            else:
                values = validate_studio_layout_values(payload.get("values"))
                background_file_id = variant.get("backgroundAssetFileId") or ""
                background_mime_type = variant.get("backgroundMimeType") or ""
                mime_type, image_bytes = studio_variant_background(payload)
                if image_bytes:
                    if family != "editorial":
                        raise ValueError("Uploaded backgrounds are currently available for Editorial variants.")
                    extension = ".png" if mime_type == "image/png" else ".jpg"
                    asset = upload_bytes_to_drive(book_specific_templates_folder_id(), f"{variant_id}-v{variant['revision'] + 1}{extension}", mime_type, image_bytes)
                    background_file_id, background_mime_type = asset["id"], mime_type
                elif payload.get("clearBackground") is True:
                    background_file_id, background_mime_type = "", ""
            history.append({
                "revision": variant["revision"], "values": variant["values"],
                "canvasPreset": variant["canvasPreset"], "updatedAt": variant.get("updatedAt"),
                "backgroundAssetFileId": variant.get("backgroundAssetFileId") or "",
                "backgroundMimeType": variant.get("backgroundMimeType") or "",
            })
            variant.update({
                "name": name, "canvasPreset": canvas, "values": values,
                "backgroundAssetFileId": background_file_id, "backgroundMimeType": background_mime_type,
                "revision": variant["revision"] + 1, "history": history,
                "updatedAt": now, "updatedBy": editor_email,
            })
    else:
        name, family, starter, canvas = validate_studio_variant_identity(payload)
        if any(isinstance(item, dict) and not item.get("archivedAt") and item.get("family") == family
               and str(item.get("name") or "").casefold() == name.casefold() for item in variants):
            raise ValueError("That family already has a variant with this name.")
        values = validate_studio_layout_values(payload.get("values"))
        background_file_id = ""
        background_mime_type = ""
        source_id = str(payload.get("sourceVariantId") or "").strip()
        if source_id:
            source = next((item for item in variants if isinstance(item, dict) and item.get("id") == source_id and not item.get("archivedAt")), None)
            if not source or source.get("family") != family:
                raise ValueError("Source variant is unavailable.")
            background_file_id = source.get("backgroundAssetFileId") or ""
            background_mime_type = source.get("backgroundMimeType") or ""
        mime_type, image_bytes = studio_variant_background(payload)
        variant_id = f"studio-variant-{int(time.time() * 1000)}-{uuid.uuid4().hex[:6]}"
        if image_bytes:
            if family != "editorial":
                raise ValueError("Uploaded backgrounds are currently available for Editorial variants.")
            extension = ".png" if mime_type == "image/png" else ".jpg"
            asset = upload_bytes_to_drive(book_specific_templates_folder_id(), f"{variant_id}-v1{extension}", mime_type, image_bytes)
            background_file_id, background_mime_type = asset["id"], mime_type
        elif payload.get("clearBackground") is True:
            background_file_id, background_mime_type = "", ""
        variant = {
            "id": variant_id,
            "name": name, "family": family, "starterTemplate": starter,
            "canvasPreset": canvas, "values": values,
            "backgroundAssetFileId": background_file_id, "backgroundMimeType": background_mime_type,
            "revision": 1, "history": [], "createdAt": now, "createdBy": editor_email,
            "updatedAt": now, "updatedBy": editor_email,
        }
        variants.insert(0, variant)
    index["updatedAt"] = now
    save_studio_variant_index(file_id, index)
    return variant


def load_studio_variant_background(variant_id: str) -> tuple[str, bytes]:
    variant = next((item for item in list_studio_variants() if item.get("id") == variant_id), None)
    if not variant or not variant.get("backgroundAssetFileId"):
        raise ValueError("Named variant has no background asset.")
    content = drive_api_bytes_request(
        f"https://www.googleapis.com/drive/v3/files/{quote(variant['backgroundAssetFileId'])}?alt=media&supportsAllDrives=true"
    )
    return str(variant.get("backgroundMimeType") or "image/png"), content


def list_book_specific_templates() -> list[dict]:
    _file_id, index = load_book_specific_template_index()
    return [
        item for item in index.get("templates", [])
        if isinstance(item, dict) and not item.get("archivedAt")
    ]


def require_book_specific_template_editor(headers) -> str:
    authorization = str(headers.get("Authorization") or "").strip()
    if not authorization.lower().startswith("bearer "):
        raise PermissionError("Sign in with an authorized Button Poetry Google account to manage shared templates.")
    token = authorization.split(None, 1)[1].strip()
    request = urllib_request.Request(
        "https://www.googleapis.com/drive/v3/about?fields=user(emailAddress)",
        headers={"Authorization": f"Bearer {token}"},
    )
    try:
        with urllib_request.urlopen(request, timeout=20) as response:
            account = json.loads(response.read().decode("utf-8"))
    except Exception as exc:
        raise PermissionError("Google could not verify the template editor account.") from exc
    email = str((account.get("user") or {}).get("emailAddress") or "").strip().lower()
    allowed_domain = os.environ.get("PIG_TEMPLATE_EDITOR_DOMAIN", "buttonpoetry.com").strip().lower()
    allowed_emails = {
        value.strip().lower()
        for value in os.environ.get("PIG_TEMPLATE_EDITOR_EMAILS", "").split(",")
        if value.strip()
    }
    if not email or (email not in allowed_emails and not email.endswith(f"@{allowed_domain}")):
        raise PermissionError("This Google account is not authorized to manage shared templates.")
    return email


def validate_book_specific_template_payload(payload: dict, *, require_background: bool) -> tuple[str, bytes]:
    template_state = payload.get("templateState")
    if template_state is not None:
        if not isinstance(template_state, dict):
            raise ValueError("Template state must be a JSON object.")
        if len(json.dumps(template_state, ensure_ascii=False).encode("utf-8")) > BOOK_SPECIFIC_TEMPLATE_MAX_STATE_BYTES:
            raise ValueError("Template state is too large.")
    image_data_url = str(payload.get("backgroundImageDataUrl") or "").strip()
    if not image_data_url and not require_background:
        return "", b""
    mime_type, image_bytes = decode_data_url(image_data_url)
    if not mime_type.startswith("image/"):
        raise ValueError("Book-specific template background must be an image.")
    if len(image_bytes) > BOOK_SPECIFIC_TEMPLATE_MAX_IMAGE_BYTES:
        raise ValueError("Book-specific template backgrounds must be 12 MB or smaller.")
    return mime_type, image_bytes


def validate_book_cover_payload(payload: dict) -> tuple[dict | None, str, bytes]:
    placement = payload.get("coverPlacement")
    if placement is not None:
        if not isinstance(placement, dict):
            raise ValueError("Book cover placement must be an object.")
        placement = {key: float(placement.get(key)) for key in ("x", "y", "width")}
        if not all(math.isfinite(value) for value in placement.values()):
            raise ValueError("Book cover placement must contain finite numbers.")
        if not (0 <= placement["x"] <= 100 and 0 <= placement["y"] <= 100 and 1 <= placement["width"] <= 100):
            raise ValueError("Book cover placement is outside the canvas range.")
    data_url = str(payload.get("coverImageDataUrl") or "").strip()
    if not data_url:
        return placement, "", b""
    mime_type, image_bytes = decode_data_url(data_url)
    if mime_type not in {"image/png", "image/jpeg"} or len(image_bytes) > BOOK_SPECIFIC_TEMPLATE_MAX_IMAGE_BYTES:
        raise ValueError("Book cover must be a PNG or JPEG no larger than 12 MB.")
    if placement is None:
        raise ValueError("Book cover placement is required with an uploaded cover.")
    return placement, mime_type, image_bytes


def save_book_specific_template(payload: dict, editor_email: str) -> dict:
    name = str(payload.get("name") or "").strip()
    book_title = str(payload.get("bookTitle") or "").strip()
    release_catalog = str(payload.get("releaseCatalog") or "").strip()
    book_shortener = str(payload.get("bookShortener") or "").strip().upper()
    release_year = str(payload.get("releaseYear") or "").strip()
    book_key = str(payload.get("bookKey") or "").strip().upper()
    expected_book_key = f"{book_shortener}-{release_year}" if book_shortener and re.fullmatch(r"\d{4}", release_year) else ""
    if not name or not book_title or not expected_book_key or book_key != expected_book_key:
        raise ValueError("Template name, book, shortener, canonical release year, and matching book key are required.")
    mime_type, image_bytes = validate_book_specific_template_payload(payload, require_background=True)
    cover_placement, cover_mime_type, cover_bytes = validate_book_cover_payload(payload)

    template_id = f"book-template-{int(time.time() * 1000)}-{uuid.uuid4().hex[:6]}"
    extension = ".png" if mime_type == "image/png" else ".jpg"
    asset = upload_bytes_to_drive(
        book_specific_templates_folder_id(),
        f"{template_id}{extension}",
        mime_type,
        image_bytes,
    )
    cover_asset = None
    if cover_bytes:
        cover_extension = ".png" if cover_mime_type == "image/png" else ".jpg"
        cover_asset = upload_bytes_to_drive(
            book_specific_templates_folder_id(), f"{template_id}-cover{cover_extension}", cover_mime_type, cover_bytes,
        )
    template = {
        "id": template_id,
        "name": name,
        "bookTitle": book_title,
        "bookShortener": book_shortener,
        "releaseYear": release_year,
        "bookKey": book_key,
        "releaseCatalog": release_catalog,
        "templateState": payload.get("templateState") or {},
        "backgroundAssetFileId": asset["id"],
        "backgroundMimeType": mime_type,
        "coverAssetFileId": cover_asset["id"] if cover_asset else "",
        "coverMimeType": cover_mime_type,
        "coverPlacement": cover_placement,
        "createdBy": editor_email,
        "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    index_file_id, index = load_book_specific_template_index()
    index["templates"] = [template, *[
        item for item in index.get("templates", [])
        if isinstance(item, dict) and item.get("id") != template_id
    ]]
    save_book_specific_template_index(index_file_id, index)
    return template


def update_book_specific_template(template_id: str, payload: dict, editor_email: str) -> dict:
    index_file_id, index = load_book_specific_template_index()
    template = next((item for item in index.get("templates", []) if item.get("id") == template_id), None)
    if not template:
        raise ValueError("Book-specific template was not found.")
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    if payload.get("archived") is True:
        template["archivedAt"] = now
        template["archivedBy"] = editor_email
    else:
        name = str(payload.get("name") or "").strip()
        book_title = str(payload.get("bookTitle") or "").strip()
        book_shortener = str(payload.get("bookShortener") or "").strip().upper()
        release_year = str(payload.get("releaseYear") or "").strip()
        book_key = str(payload.get("bookKey") or "").strip().upper()
        expected_book_key = f"{book_shortener}-{release_year}" if book_shortener and re.fullmatch(r"\d{4}", release_year) else ""
        if not name or not book_title or book_key != expected_book_key:
            raise ValueError("Template identity is incomplete or its canonical book key does not match.")
        mime_type, image_bytes = validate_book_specific_template_payload(payload, require_background=False)
        cover_placement, cover_mime_type, cover_bytes = validate_book_cover_payload(payload)
        if image_bytes:
            extension = ".png" if mime_type == "image/png" else ".jpg"
            update_drive_file_bytes(template["backgroundAssetFileId"], f"{template_id}{extension}", mime_type, image_bytes)
            template["backgroundMimeType"] = mime_type
        if cover_bytes:
            cover_extension = ".png" if cover_mime_type == "image/png" else ".jpg"
            cover_name = f"{template_id}-cover{cover_extension}"
            if template.get("coverAssetFileId"):
                update_drive_file_bytes(template["coverAssetFileId"], cover_name, cover_mime_type, cover_bytes)
            else:
                cover_asset = upload_bytes_to_drive(book_specific_templates_folder_id(), cover_name, cover_mime_type, cover_bytes)
                template["coverAssetFileId"] = cover_asset["id"]
            template["coverMimeType"] = cover_mime_type
        if "coverPlacement" in payload:
            template["coverPlacement"] = cover_placement
        template.update({
            "name": name,
            "bookTitle": book_title,
            "bookShortener": book_shortener,
            "releaseYear": release_year,
            "bookKey": book_key,
            "releaseCatalog": str(payload.get("releaseCatalog") or "").strip(),
            "templateState": payload.get("templateState") or {},
            "updatedAt": now,
            "updatedBy": editor_email,
        })
    index["schemaVersion"] = 2
    save_book_specific_template_index(index_file_id, index)
    return template


def load_book_specific_template_background(template_id: str) -> tuple[str, bytes]:
    template = next((item for item in list_book_specific_templates() if item.get("id") == template_id), None)
    if not template:
        raise ValueError("Book-specific template was not found.")
    file_id = str(template.get("backgroundAssetFileId") or "").strip()
    if not file_id:
        raise ValueError("Book-specific template has no background asset.")
    content = drive_api_bytes_request(
        f"https://www.googleapis.com/drive/v3/files/{quote(file_id)}?alt=media&supportsAllDrives=true"
    )
    return str(template.get("backgroundMimeType") or "image/png"), content


def load_book_specific_template_cover(template_id: str) -> tuple[str, bytes]:
    template = next((item for item in list_book_specific_templates() if item.get("id") == template_id), None)
    if not template or not template.get("coverAssetFileId") or not template.get("coverPlacement"):
        raise ValueError("Book-specific template has no active book cover.")
    content = drive_api_bytes_request(
        f"https://www.googleapis.com/drive/v3/files/{quote(template['coverAssetFileId'])}?alt=media&supportsAllDrives=true"
    )
    return str(template.get("coverMimeType") or "image/png"), content


def load_contest_template_index() -> tuple[str, dict]:
    folder_id = book_specific_templates_folder_id()
    if not folder_id:
        raise RuntimeError("Shared template storage is not configured.")
    file_id = find_file_in_drive_folder(folder_id, CONTEST_TEMPLATE_INDEX_NAME)
    if not file_id:
        return "", {"kind": "pig.contestTemplateIndex", "schemaVersion": 1, "templates": []}
    index = drive_api_request(
        f"https://www.googleapis.com/drive/v3/files/{quote(file_id)}?alt=media&supportsAllDrives=true"
    )
    if not isinstance(index, dict) or not isinstance(index.get("templates"), list):
        raise ValueError("Shared contest template index is invalid.")
    return file_id, index


def list_contest_templates() -> list[dict]:
    _file_id, index = load_contest_template_index()
    return [item for item in index["templates"] if isinstance(item, dict) and not item.get("archivedAt")]


def save_contest_template(payload: dict, editor_email: str) -> dict:
    program_id = str(payload.get("programId") or "").strip()
    starter = str(payload.get("starterTemplate") or "").strip()
    name = str(payload.get("name") or "").strip()
    if program_id != FALL_SHORT_FORM_PROGRAM_ID or starter not in SHORT_FORM_STARTER_TEMPLATES or not name:
        raise ValueError("Choose the Fall 2026 Short Form Contest, a Short Form layout, and a template name.")
    mime_type, image_bytes = validate_book_specific_template_payload(payload, require_background=True)
    if mime_type not in {"image/png", "image/jpeg"}:
        raise ValueError("Contest base graphics must be PNG or JPEG images.")
    template_id = f"contest-template-{int(time.time() * 1000)}-{uuid.uuid4().hex[:6]}"
    extension = ".png" if mime_type == "image/png" else ".jpg"
    asset = upload_bytes_to_drive(
        book_specific_templates_folder_id(), f"{template_id}{extension}", mime_type, image_bytes
    )
    template = {
        "id": template_id,
        "programId": program_id,
        "name": name,
        "starterTemplate": starter,
        "templateState": payload.get("templateState") or {},
        "backgroundAssetFileId": asset["id"],
        "backgroundMimeType": mime_type,
        "createdBy": editor_email,
        "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    index_file_id, index = load_contest_template_index()
    index["templates"].insert(0, template)
    index["updatedAt"] = template["updatedAt"]
    body = json.dumps(index, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
    if index_file_id:
        update_drive_file_bytes(index_file_id, CONTEST_TEMPLATE_INDEX_NAME, "application/json", body)
    else:
        upload_bytes_to_drive(book_specific_templates_folder_id(), CONTEST_TEMPLATE_INDEX_NAME, "application/json", body)
    return template


def load_contest_template_background(template_id: str) -> tuple[str, bytes]:
    template = next((item for item in list_contest_templates() if item.get("id") == template_id), None)
    if not template:
        raise ValueError("Contest template was not found.")
    file_id = str(template.get("backgroundAssetFileId") or "").strip()
    content = drive_api_bytes_request(
        f"https://www.googleapis.com/drive/v3/files/{quote(file_id)}?alt=media&supportsAllDrives=true"
    )
    return str(template.get("backgroundMimeType") or "image/png"), content


def load_editable_project_index() -> tuple[str, dict]:
    file_id = find_file_in_editable_projects_folder(EDITABLE_PROJECT_INDEX_NAME)
    if not file_id:
        return "", {"kind": "pig.editableProjectIndex", "schemaVersion": 1, "projects": {}}

    try:
        index = drive_api_request(f"https://www.googleapis.com/drive/v3/files/{quote(file_id)}?alt=media&supportsAllDrives=true")
    except Exception:
        return file_id, {"kind": "pig.editableProjectIndex", "schemaVersion": 1, "projects": {}}
    if not isinstance(index, dict):
        index = {}
    if not isinstance(index.get("projects"), dict):
        index["projects"] = {}
    index.setdefault("kind", "pig.editableProjectIndex")
    index.setdefault("schemaVersion", 1)
    return file_id, index


def save_editable_project_index(file_id: str, index: dict) -> dict:
    folder_id = editable_projects_folder_id()
    if not folder_id:
        raise RuntimeError("Editable project storage is not configured.")

    index["updatedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    body = json.dumps(index, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
    if file_id:
        try:
            upload = update_drive_file_bytes(file_id, EDITABLE_PROJECT_INDEX_NAME, "application/json", body)
            return {
                "indexFileId": upload.get("id") or file_id,
                "indexUrl": upload.get("webViewLink") or f"https://drive.google.com/file/d/{file_id}/view",
            }
        except Exception as exc:
            if not is_drive_not_found_error(exc):
                raise

    upload = upload_bytes_to_drive(folder_id, EDITABLE_PROJECT_INDEX_NAME, "application/json", body)
    return {
        "indexFileId": upload["id"],
        "indexUrl": upload["assetUrl"],
    }


def update_editable_project_index(pig_project_id: str, upload: dict, project: dict) -> dict:
    file_id, index = load_editable_project_index()
    projects = index.setdefault("projects", {})
    previous = projects.get(pig_project_id) if isinstance(projects.get(pig_project_id), dict) else {}
    selected_record = project.get("selectedRecord") if isinstance(project.get("selectedRecord"), dict) else {}
    excerpt_entry_id = str(
        project.get("excerptEntryId") or selected_record.get("excerptEntryId")
        or selected_record.get("excerpt_entry_id")
        or (selected_record.get("id") if selected_record.get("sourceType") == "excerpt_library" else "")
        or previous.get("excerptEntryId")
        or ""
    ).strip()
    poem_key = str(
        project.get("poemKey") or selected_record.get("poemKey")
        or selected_record.get("poem_key") or ""
    ).strip().upper()
    if not re.fullmatch(r"BPP-\d{5}", poem_key):
        poem_key = str(previous.get("poemKey") or "").strip()
    entry = {
        "pigProjectId": pig_project_id,
        "projectFileId": upload["projectFileId"],
        "projectFileName": upload.get("projectFileName") or f"{pig_project_id}.json",
        "projectUrl": upload.get("projectUrl") or "",
        "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    if excerpt_entry_id.isdigit():
        entry["excerptEntryId"] = excerpt_entry_id
    if re.fullmatch(r"BPP-\d{5}", poem_key):
        entry["poemKey"] = poem_key
    projects[pig_project_id] = entry
    return save_editable_project_index(file_id, index)


def lookup_editable_project_file_id_from_index(pig_project_id: str) -> str:
    _index_file_id, index = load_editable_project_index()
    entry = (index.get("projects") or {}).get(pig_project_id) or {}
    return str(entry.get("projectFileId") or "").strip()


def upload_editable_project_to_drive(project: dict, force_create: bool = False) -> dict:
    folder_id = editable_projects_folder_id()
    if not folder_id:
        raise RuntimeError("Editable project storage is not configured.")

    pig_project_id = sanitize_project_file_name(project.get("pigProjectId") or project.get("id"))
    if not pig_project_id:
        raise ValueError("Editable project payload needs a pigProjectId.")

    payload = {
        **project,
        "kind": project.get("kind") or "pig.editableProject",
        "schemaVersion": project.get("schemaVersion") or 1,
        "pigProjectId": project.get("pigProjectId") or project.get("id"),
        "durableSavedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    body = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
    file_name = f"{pig_project_id}.json"
    # Only the durable-project index can select a file to update. Export sidecars
    # may carry the same project ID but live beside an already published PNG.
    existing_file_id = "" if force_create else lookup_editable_project_file_id_from_index(pig_project_id)
    if existing_file_id:
        try:
            upload = update_drive_file_bytes(existing_file_id, file_name, "application/json", body)
            project_file_id = upload.get("id") or existing_file_id
            result = {
                "projectFileId": project_file_id,
                "projectFileName": upload.get("name") or file_name,
                "projectUrl": upload.get("webViewLink") or f"https://drive.google.com/file/d/{project_file_id}/view",
                "createdTime": upload.get("createdTime") or "",
                "modifiedTime": upload.get("modifiedTime") or "",
                "updatedExisting": True,
            }
        except Exception as exc:
            if not is_drive_not_found_error(exc):
                raise
            upload = upload_bytes_to_drive(folder_id, file_name, "application/json", body)
            result = {
                "projectFileId": upload["id"],
                "projectFileName": upload["name"],
                "projectUrl": upload["assetUrl"],
                "createdTime": upload.get("createdTime") or "",
                "updatedExisting": False,
                "replacedMissingFileId": existing_file_id,
            }
    else:
        upload = upload_bytes_to_drive(folder_id, file_name, "application/json", body)
        result = {
            "projectFileId": upload["id"],
            "projectFileName": upload["name"],
            "projectUrl": upload["assetUrl"],
            "createdTime": upload.get("createdTime") or "",
            "updatedExisting": False,
        }
    result.update(update_editable_project_index(pig_project_id, result, payload))
    return result


def find_editable_project_file_id(project_or_file_id: str) -> str:
    cleaned = str(project_or_file_id or "").strip()
    if not cleaned:
        raise ValueError("Editable project id is required.")

    folder_id = editable_projects_folder_id()
    if folder_id and not cleaned.endswith(".json"):
        indexed_file_id = lookup_editable_project_file_id_from_index(cleaned)
        if indexed_file_id:
            return indexed_file_id

        project_name = f"{sanitize_project_file_name(cleaned)}.json"
        queries = [
            (
                f"'{drive_query_literal(folder_id)}' in parents "
                f"and name = '{drive_query_literal(project_name)}' "
                "and trashed = false"
            ),
            f"name = '{drive_query_literal(project_name)}' and trashed = false",
        ]
        search_urls = [
            (
                "https://www.googleapis.com/drive/v3/files"
                f"?supportsAllDrives=true&includeItemsFromAllDrives=true&corpora=drive&driveId={quote(folder_id)}"
                f"&fields=files(id,name,webViewLink,createdTime)&q={quote(queries[1])}"
            ),
            *[
                (
                    "https://www.googleapis.com/drive/v3/files"
                    f"?supportsAllDrives=true&includeItemsFromAllDrives=true&corpora=allDrives"
                    f"&fields=files(id,name,webViewLink,createdTime)&q={quote(query)}"
                )
                for query in queries
            ],
        ]
        for url in search_urls:
            try:
                data = drive_api_request(url)
            except Exception:
                continue
            files = data.get("files") or []
            if files:
                return str(files[0].get("id") or "").strip()

    return cleaned


def load_editable_project_from_drive(project_or_file_id: str) -> dict:
    file_id = find_editable_project_file_id(project_or_file_id)
    if not file_id:
        raise RuntimeError("Editable project file was not found.")

    project = drive_api_request(f"https://www.googleapis.com/drive/v3/files/{quote(file_id)}?alt=media&supportsAllDrives=true")
    if not isinstance(project, dict):
        raise RuntimeError("Editable project file did not contain a JSON object.")

    return {
        "fileId": file_id,
        "project": project,
    }


def source_label(source_type: str) -> str:
    labels = {
      "excerpt_library": "Excerpts with no known QI · local",
      "approved_excerpt_library": "Existing QI excerpts · reference",
      "poetry_please_ranked_texts": "Poetry Please ranked texts",
      "poetry_please_chapbook_winners": "Chapbook winners needing graphics",
      "weaver_graphics_requests": "Weaver work queue",
      "catalog_short_poems": "Catalog short poems",
      "catalog_full_poems": "FP: All",
      "catalog_ranked_full_poems": "FP: Highly Ranked",
    }
    return labels.get(source_type, source_type)


def source_availability() -> dict[str, dict]:
    poetry_please_error = poetry_please_token_error()
    return {
        "weaver_graphics_requests": {
            "available": bool(weaver_graphics_requests_url()),
            "label": source_label("weaver_graphics_requests"),
            "kind": "remote",
        },
        "poetry_please_ranked_texts": {
            "available": bool(poetry_please_ranked_texts_url()) and poetry_please_error is None,
            "label": source_label("poetry_please_ranked_texts"),
            "kind": "remote",
            "message": poetry_please_error or "",
        },
        "poetry_please_chapbook_winners": {
            "available": bool(poetry_please_ranked_texts_url()) and poetry_please_error is None,
            "label": source_label("poetry_please_chapbook_winners"),
            "kind": "remote",
            "message": poetry_please_error or "",
        },
        "excerpt_library": {
            "available": EXCERPT_RUNTIME_DB.exists(),
            "label": source_label("excerpt_library"),
            "kind": "local",
        },
        "approved_excerpt_library": {
            "available": EXCERPT_RUNTIME_DB.exists() and QI_STATUS_DB.exists(),
            "label": source_label("approved_excerpt_library"),
            "kind": "local",
        },
        "catalog_short_poems": {
            "available": SHORT_POEMS_JSON.exists(),
            "label": source_label("catalog_short_poems"),
            "kind": "local",
        },
        "catalog_full_poems": {
            "available": ALL_FULL_POEMS_JSON.exists(),
            "label": source_label("catalog_full_poems"),
            "kind": "local",
        },
        "catalog_ranked_full_poems": {
            "available": ALL_FULL_POEMS_JSON.exists() and poetry_please_error is None and bool(poetry_please_auth_headers()),
            "label": source_label("catalog_ranked_full_poems"),
            "kind": "remote_overlay",
            "message": poetry_please_error or "",
        },
    }


def preview_text(text: str, limit: int = 160) -> str:
    collapsed = " ".join((text or "").split())
    if len(collapsed) <= limit:
        return collapsed
    return f"{collapsed[:limit - 1].rstrip()}…"


def normalize_text(value: str) -> str:
    return str(value or "").strip()


def normalize_key(value: str) -> str:
    return normalize_text(value).lower()


def normalize_catalog_lookup_key(value: str) -> str:
    return (
        normalize_text(value)
        .replace("’", "'")
        .replace("‘", "'")
        .replace("“", '"')
        .replace("”", '"')
        .replace("–", "-")
        .replace("—", "-")
        .lower()
    )


def normalize_text_body(value: str) -> str:
    return (
        normalize_text(value)
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\t", " ")
        .replace("  ", " ")
        .strip()
    )


def normalize_excerpt_lookup_key(value: str) -> str:
    normalized = normalize_catalog_lookup_key(normalize_text_body(value)).replace("\n", " ")
    normalized = re.sub(r"\s+", " ", normalized).strip()
    normalized = re.sub(r'^[\'"“”‘’«»‹›]+', "", normalized)
    normalized = re.sub(r'[\'"“”‘’«»‹›]+$', "", normalized)
    normalized = re.sub(r"[.!?,;:]+$", "", normalized)
    return normalized.strip()


def is_photo_instruction_text(value: str) -> bool:
    normalized = normalize_text_body(value).strip().upper()
    normalized = re.sub(r'^[\s*\'"“”‘’«»‹›-]+', "", normalized)
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return bool(re.match(r"^(PHOTO OF|WHOLE POEM PHOTO\b|PICTURE OF ENDING|IMAGE OF ENDING)", normalized))


def record_text_identity(author: str, title: str, book_title: str, text: str) -> str:
    parts = [
        normalize_catalog_lookup_key(author),
        normalize_catalog_lookup_key(title),
        normalize_catalog_lookup_key(book_title),
        normalize_excerpt_lookup_key(text),
    ]
    return "|".join(parts)


_excerpt_enrichment_cache: dict[str, dict] = {}
_book_author_map_cache: dict[str, str] | None = None


def lookup_excerpt_enrichment(text: str) -> dict | None:
    lookup_key = normalize_excerpt_lookup_key(text)
    if not lookup_key:
        return None

    if lookup_key in _excerpt_enrichment_cache:
        return _excerpt_enrichment_cache[lookup_key]

    enrichment = None

    candidate_sources: list[tuple[Path, str, tuple[str, str, str], str]] = []
    if NORMALIZED_EXCERPT_DB.exists():
        candidate_sources.append(
            (
                NORMALIZED_EXCERPT_DB,
                """
                SELECT primary_author, primary_poem_title, primary_book_title
                FROM excerpts
                WHERE normalized_excerpt = ?
                ORDER BY pull_count DESC, source_row_count DESC, id DESC
                LIMIT 1
                """,
                ("primary_author", "primary_poem_title", "primary_book_title"),
                "normalized",
            )
        )
    if EXCERPT_RUNTIME_DB.exists():
        candidate_sources.append(
            (
                EXCERPT_RUNTIME_DB,
                """
                SELECT author, poem_title, book_title
                FROM excerpt_entries
                WHERE normalized_excerpt = ?
                ORDER BY character_count ASC, id ASC
                LIMIT 1
                """,
                ("author", "poem_title", "book_title"),
                "runtime",
            )
        )

    for path, sql, fields, _label in candidate_sources:
        try:
            connection = open_connection(path)
        except Exception:
            continue

        try:
            row = connection.execute(sql, (lookup_key,)).fetchone()
        finally:
            connection.close()

        if not row:
            continue

        author_field, title_field, book_field = fields
        enrichment = {
            "author": normalize_text(row.get(author_field) or ""),
            "poemTitle": normalize_text(row.get(title_field) or ""),
            "bookTitle": normalize_text(row.get(book_field) or ""),
        }
        break

    _excerpt_enrichment_cache[lookup_key] = enrichment
    return enrichment


def apply_excerpt_enrichment(author: str, title: str, book_title: str, enrichment: dict | None) -> tuple[str, str, str]:
    if not enrichment:
        return author, title, book_title

    enriched_author = enrichment.get("author") or ""
    enriched_title = enrichment.get("poemTitle") or ""
    enriched_book = enrichment.get("bookTitle") or ""

    # If an exact-text catalog match disagrees with the upstream author/book pair,
    # keep the matched pair together instead of producing mixed filenames.
    has_conflict = (
        enriched_author
        and enriched_book
        and ((author and normalize_key(author) != normalize_key(enriched_author)) or (book_title and normalize_key(book_title) != normalize_key(enriched_book)))
    )
    if has_conflict:
        return enriched_author, enriched_title or title, enriched_book

    return author or enriched_author, title or enriched_title, book_title or enriched_book


def load_book_author_map() -> dict[str, str]:
    global _book_author_map_cache
    if _book_author_map_cache is not None:
        return _book_author_map_cache

    mapping: dict[str, str] = {}
    if BOOK_AUTHOR_MAP_JSON.exists():
        try:
            rows = json.loads(BOOK_AUTHOR_MAP_JSON.read_text(encoding="utf-8"))
            for row in rows if isinstance(rows, list) else []:
                title = normalize_text(row.get("title") if isinstance(row, dict) else "")
                author = normalize_text(row.get("author") if isinstance(row, dict) else "")
                if title and author:
                    mapping[normalize_key(title)] = author
        except Exception:
            mapping = {}

    _book_author_map_cache = mapping
    return mapping


def lookup_author_by_book_title(book_title: str) -> str:
    title = normalize_text(book_title)
    if not title:
        return ""
    return load_book_author_map().get(normalize_key(title), "")


def build_stable_text_hash(type_value: str, author: str, title: str, book: str, text: str) -> str:
    payload = "||".join(
        [
            normalize_key(type_value),
            normalize_catalog_lookup_key(author),
            normalize_catalog_lookup_key(title),
            normalize_catalog_lookup_key(book),
            normalize_text_body(text),
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def search_excerpt_library(query: str, limit: int, approved_only: bool) -> list[dict]:
    if not EXCERPT_RUNTIME_DB.exists():
        raise FileNotFoundError(f"Excerpt runtime DB not found at {EXCERPT_RUNTIME_DB}")

    with open_connection(EXCERPT_RUNTIME_DB) as connection:
        if not QI_STATUS_DB.exists():
            raise FileNotFoundError(f"QI status DB not found at {QI_STATUS_DB}")
        connection.execute("ATTACH DATABASE ? AS qi", (str(QI_STATUS_DB),))
        sql = """
            SELECT
                ee.id,
                ee.author,
                ee.book_title AS bookTitle,
                ee.poem_title AS title,
                ee.excerpt_text AS text,
                ee.excerpt_hash
            FROM excerpt_entries ee
        """
        params: list[object] = []

        if approved_only:
            sql += """
                JOIN qi.excerpt_qi_status qs
                  ON qs.excerpt_hash = ee.excerpt_hash
                WHERE (qs.has_qi_asset = 1 OR qs.qi_approved_count > 0 OR qs.qi_graphic_made_count > 0)
            """
        else:
            sql += """
                WHERE NOT EXISTS (
                    SELECT 1 FROM qi.excerpt_qi_status qs
                    WHERE qs.excerpt_hash = ee.excerpt_hash
                      AND (qs.has_qi_asset = 1 OR qs.qi_approved_count > 0 OR qs.qi_graphic_made_count > 0)
                )
            """
            sql += " AND ee.excerpt_hash NOT IN (" + ",".join("?" for _ in CURRENT_APPROVED_QI_HASHES) + ")"
            params.extend(CURRENT_APPROVED_QI_HASHES)

        sql += """
            AND upper(ltrim(ee.excerpt_text, ' *''"“”‘’«»‹›-')) NOT LIKE 'PHOTO OF%'
            AND upper(ltrim(ee.excerpt_text, ' *''"“”‘’«»‹›-')) NOT LIKE 'WHOLE POEM PHOTO%'
        """

        if query:
            sql += """
                AND (
                    lower(ee.author) LIKE lower(?)
                    OR lower(ee.book_title) LIKE lower(?)
                    OR lower(ee.poem_title) LIKE lower(?)
                    OR lower(ee.excerpt_text) LIKE lower(?)
                )
            """
            like_query = f"%{query}%"
            params.extend([like_query, like_query, like_query, like_query])

        sql += " ORDER BY ee.character_count ASC, ee.id ASC LIMIT ?"
        params.append(limit)
        rows = connection.execute(sql, params).fetchall()

    return [
        {
            "id": row["id"],
            "sourceType": "approved_excerpt_library" if approved_only else "excerpt_library",
            "sourceLabel": source_label("approved_excerpt_library" if approved_only else "excerpt_library"),
            "author": row["author"] or "",
            "bookTitle": row["bookTitle"] or "",
            "title": row["title"] or "Untitled excerpt",
            "text": row["text"] or "",
            "preview": preview_text(row["text"] or ""),
        }
        for row in rows
        if not is_photo_instruction_text(row["text"] or "")
    ]


def load_catalog_poems_export(source_type: str, path: Path) -> list[dict]:
    if not path.exists():
        raise FileNotFoundError(f"{source_label(source_type)} export not found at {path}")
    rows = json.loads(path.read_text(encoding="utf-8"))
    if source_type in {"catalog_full_poems", "catalog_ranked_full_poems"}:
        validate_full_poem_rows(rows, path)
    return rows


def validate_full_poem_rows(rows: object, path: Path) -> None:
    if not isinstance(rows, list):
        raise ValueError(f"Full poems export must be a JSON array: {path}")
    problems: list[str] = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            problems.append(f"row {index + 1}: not an object")
            continue
        missing = [field for field in FP_REQUIRED_FIELDS if row.get(field) in (None, "")]
        if missing:
            problems.append(f"row {index + 1}: missing {', '.join(missing)}")
        if row.get("imageType") != "FP":
            problems.append(f"row {index + 1}: imageType is not FP")
        if len(problems) >= 5:
            break
    if problems:
        raise ValueError(f"Full poems export failed validation: {'; '.join(problems)}")


def search_catalog_poems_export(
    query: str,
    limit: int,
    source_type: str,
    path: Path,
    book_title: str = "",
    release_catalog: str = "",
    page_filter: str = "",
) -> list[dict]:
    rows = (
        cached_sorted_full_poems()
        if source_type == "catalog_full_poems"
        else load_catalog_poems_export(source_type, path)
    )
    normalized_query = query.lower()
    normalized_book = normalize_key(book_title)
    normalized_catalog = normalize_key(release_catalog)

    filtered = []
    for row in rows:
        if is_photo_instruction_text(row.get("excerpt", "")):
            continue
        if normalized_book and normalize_key(row.get("book") or "") != normalized_book:
            continue
        if normalized_catalog and normalize_key(row.get("releaseCatalog") or "") != normalized_catalog:
            continue
        if not full_poem_matches_page_filter(row, page_filter):
            continue
        haystack = " ".join(
            [
                row.get("author", ""),
                row.get("book", ""),
                row.get("title", ""),
                row.get("excerpt", ""),
            ]
        ).lower()
        if normalized_query and normalized_query not in haystack:
            continue
        filtered.append(
            {
                "id": row.get("contentId") or row.get("imageId"),
                "contentId": row.get("contentId") or "",
                "imageId": row.get("imageId") or "",
                "imageType": row.get("imageType") or "",
                "sourceType": source_type,
                "sourceLabel": source_label(source_type),
                "author": row.get("author") or "",
                "bookTitle": row.get("book") or "",
                "title": row.get("title") or "Untitled poem",
                "text": row.get("excerpt") or "",
                "releaseCatalog": row.get("releaseCatalog") or "",
                "bookShortener": row.get("bookShortener") or "",
                "sourceEvent": row.get("sourceEvent") or "",
                "sourceEventLabel": row.get("sourceEventLabel") or "",
                "preview": preview_text(row.get("excerpt") or ""),
                "score": row.get("score"),
                "movedMe": row.get("movedMe"),
                "totalVotes": row.get("totalVotes"),
                "poetryPleaseScore": row.get("poetryPleaseScore"),
            }
        )
        if len(filtered) >= limit:
            break

    return filtered


def search_catalog_short_poems(query: str, limit: int) -> list[dict]:
    return search_catalog_poems_export(query, limit, "catalog_short_poems", SHORT_POEMS_JSON)


FP_SINGLE_PAGE_MAX_LINES = 23


def full_poem_line_count(row: dict) -> int:
    text = str(row.get("excerpt") or row.get("text") or "")
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return len(lines)


def full_poem_matches_page_filter(row: dict, page_filter: str = "") -> bool:
    if page_filter not in {"single_page", "multi_page"}:
        return True
    line_count = full_poem_line_count(row)
    return (
        line_count <= FP_SINGLE_PAGE_MAX_LINES
        if page_filter == "single_page"
        else line_count > FP_SINGLE_PAGE_MAX_LINES
    )


def search_catalog_full_poems(
    query: str,
    limit: int,
    book_title: str = "",
    release_catalog: str = "",
    page_filter: str = "",
) -> list[dict]:
    return search_catalog_poems_export(
        query,
        limit,
        "catalog_full_poems",
        ALL_FULL_POEMS_JSON,
        book_title=book_title,
        release_catalog=release_catalog,
        page_filter=page_filter,
    )


def search_catalog_full_poem_filters(page_filter: str = "", release_catalog: str = "") -> dict:
    rows = cached_sorted_full_poems()
    normalized_catalog = normalize_key(release_catalog)
    catalog_counts: dict[str, int] = {}
    book_counts: dict[str, int] = {}
    single_page_count = 0
    multi_page_count = 0
    for row in rows:
        if is_photo_instruction_text(row.get("excerpt", "")):
            continue
        if full_poem_line_count(row) <= FP_SINGLE_PAGE_MAX_LINES:
            single_page_count += 1
        else:
            multi_page_count += 1
        if not full_poem_matches_page_filter(row, page_filter):
            continue
        catalog = row.get("releaseCatalog") or "Uncataloged"
        book = row.get("book") or "Unknown book"
        catalog_counts[catalog] = catalog_counts.get(catalog, 0) + 1
        if normalized_catalog and normalize_key(catalog) != normalized_catalog:
            continue
        book_counts[book] = book_counts.get(book, 0) + 1
    return {
        "catalogs": [{"title": title, "count": count} for title, count in sorted(catalog_counts.items())],
        "books": [{"title": title, "count": count} for title, count in sorted(book_counts.items())],
        "singlePageCount": single_page_count,
        "multiPageCount": multi_page_count,
    }


def normalized_fp_title(row: dict) -> str:
    return normalize_key(row.get("title") or "")


def fp_identity_keys(row: dict) -> list[str]:
    keys: list[str] = []
    for field in ("imageId", "contentId"):
        value = normalize_text(row.get(field) or "")
        if value:
            keys.append(f"id:{value.lower()}")

    book_shortener = normalize_key(row.get("bookShortener") or "")
    title = normalized_fp_title(row)
    if book_shortener and title:
        keys.append(f"bookshort:{book_shortener}:{title}")

    author = normalize_key(row.get("author") or "")
    book = normalize_key(row.get("book") or row.get("bookTitle") or "")
    if author and book and title:
        keys.append(f"triple:{author}:{book}:{title}")
    return keys


def extract_poetry_please_score_rows(payload: object) -> list[dict]:
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    if not isinstance(payload, dict):
        return []
    for key in ("rows", "scores", "items", "records", "data"):
        rows = payload.get(key)
        if isinstance(rows, list):
            return [row for row in rows if isinstance(row, dict)]
    return []


def poetry_please_fp_score_rows() -> list[dict]:
    now = time.time()
    cached_rows = POETRY_PLEASE_SCORE_CACHE.get("rows")
    if isinstance(cached_rows, list) and float(POETRY_PLEASE_SCORE_CACHE.get("expires") or 0) > now:
        return cached_rows

    token_error = poetry_please_token_error()
    if token_error:
        raise RuntimeError(token_error)
    auth_headers = poetry_please_auth_headers()
    if not auth_headers:
        raise RuntimeError("Neither POETRY_PLEASE_API_KEY nor POETRY_PLEASE_AUTH_TOKEN is configured.")

    base_url = poetry_please_ranked_texts_url()
    if not base_url:
        raise RuntimeError("POETRY_PLEASE_RANKED_TEXTS_URL is not configured.")
    separator = "&" if "?" in base_url else "?"
    payload = fetch_json_via_curl(
        f"{base_url}{separator}limit=500&minScore=0&minVotes=0&types=FP",
        headers=auth_headers,
    )
    rows = extract_poetry_please_score_rows(payload)
    POETRY_PLEASE_SCORE_CACHE["rows"] = rows
    POETRY_PLEASE_SCORE_CACHE["expires"] = now + 300
    return rows


def poetry_please_pending_fp_flag_rows() -> list[dict]:
    now = time.time()
    cached_rows = POETRY_PLEASE_FP_FLAG_CACHE.get("rows")
    if isinstance(cached_rows, list) and float(POETRY_PLEASE_FP_FLAG_CACHE.get("expires") or 0) > now:
        return cached_rows

    token_error = poetry_please_token_error()
    if token_error:
        raise RuntimeError(token_error)
    auth_headers = poetry_please_auth_headers()
    if not auth_headers:
        raise RuntimeError("Neither POETRY_PLEASE_API_KEY nor POETRY_PLEASE_AUTH_TOKEN is configured.")

    base_url = poetry_please_content_flag_audit_url()
    if not base_url:
        raise RuntimeError("POETRY_PLEASE_CONTENT_FLAG_AUDIT_URL is not configured.")
    separator = "&" if "?" in base_url else "?"
    payload = fetch_json_via_curl(
        f"{base_url}{separator}type=FP&status=pending",
        headers=auth_headers,
    )
    rows = extract_poetry_please_score_rows(payload.get("flags") if isinstance(payload, dict) else payload)
    POETRY_PLEASE_FP_FLAG_CACHE["rows"] = rows
    POETRY_PLEASE_FP_FLAG_CACHE["expires"] = now + 300
    return rows


def numeric_score(row: dict, key: str) -> float:
    value = row.get(key)
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def build_fp_score_index() -> dict[str, dict]:
    index: dict[str, dict] = {}
    for score_row in poetry_please_fp_score_rows():
        keys = fp_identity_keys(
            {
                "imageId": score_row.get("imageId") or score_row.get("imageID"),
                "contentId": score_row.get("contentId") or score_row.get("contentID"),
                "bookShortener": score_row.get("bookShortener") or score_row.get("book_shortener"),
                "author": score_row.get("author"),
                "book": score_row.get("book") or score_row.get("bookTitle"),
                "title": score_row.get("title") or score_row.get("poemTitle"),
            }
        )
        for key in keys:
            current = index.get(key)
            if current is None or numeric_score(score_row, "score") > numeric_score(current, "score"):
                index[key] = score_row
    return index


def build_pending_fp_flag_keys() -> set[str]:
    keys: set[str] = set()
    for flag_row in poetry_please_pending_fp_flag_rows():
        keys.update(fp_identity_keys(flag_row))
    return keys


def sort_full_poems_by_poetry_please_score(rows: list[dict]) -> list[dict]:
    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            score_future = executor.submit(build_fp_score_index)
            flags_future = executor.submit(build_pending_fp_flag_keys)
            score_index = score_future.result()
            pending_flag_keys = flags_future.result()
    except (RuntimeError, urllib.error.URLError, subprocess.CalledProcessError):
        raise RuntimeError("Poetry Please FP ranking or flag status is temporarily unavailable.")

    ranked: list[tuple[int, dict]] = []
    for position, row in enumerate(rows):
        if any(key in pending_flag_keys for key in fp_identity_keys(row)):
            continue
        enriched = dict(row)
        score_row = next((score_index[key] for key in fp_identity_keys(row) if key in score_index), None)
        if score_row:
            enriched["score"] = numeric_score(score_row, "score")
            enriched["movedMe"] = int(numeric_score(score_row, "movedMe"))
            enriched["totalVotes"] = int(numeric_score(score_row, "totalVotes"))
            enriched["poetryPleaseScore"] = enriched["score"]
        ranked.append((position, enriched))

    ranked.sort(
        key=lambda item: (
            0 if item[1].get("poetryPleaseScore") is not None else 1,
            -float(item[1].get("score") or 0),
            -int(item[1].get("movedMe") or 0),
            -int(item[1].get("totalVotes") or 0),
            item[0],
        )
    )
    return [row for _position, row in ranked]


def cached_sorted_full_poems() -> list[dict]:
    now = time.time()
    cached_rows = FULL_POEM_SORTED_CACHE.get("rows")
    if isinstance(cached_rows, list) and cached_rows and float(FULL_POEM_SORTED_CACHE.get("expires") or 0) > now:
        return cached_rows

    rows = sort_full_poems_by_poetry_please_score(
        load_catalog_poems_export("catalog_full_poems", ALL_FULL_POEMS_JSON)
    )
    FULL_POEM_SORTED_CACHE["rows"] = rows
    FULL_POEM_SORTED_CACHE["expires"] = now + 300
    return rows


def overlay_fp_scores(rows: list[dict]) -> list[dict]:
    score_index = build_fp_score_index()
    scored: list[dict] = []
    for row in rows:
        score_row = next((score_index[key] for key in fp_identity_keys(row) if key in score_index), None)
        if not score_row:
            continue
        total_votes = numeric_score(score_row, "totalVotes")
        if total_votes < 1:
            continue
        enriched = dict(row)
        enriched["score"] = numeric_score(score_row, "score")
        enriched["movedMe"] = int(numeric_score(score_row, "movedMe"))
        enriched["totalVotes"] = int(total_votes)
        enriched["poetryPleaseScore"] = enriched["score"]
        scored.append(enriched)

    scored.sort(key=lambda row: (-float(row.get("score") or 0), -int(row.get("movedMe") or 0), -int(row.get("totalVotes") or 0)))
    target_count = min(250, max(25, int(len(scored) * 0.1))) if scored else 0
    return scored[:target_count]


def search_catalog_ranked_full_poems(query: str, limit: int, book_title: str = "", release_catalog: str = "") -> list[dict]:
    rows = overlay_fp_scores(load_catalog_poems_export("catalog_ranked_full_poems", ALL_FULL_POEMS_JSON))
    normalized_query = query.lower()
    normalized_book = normalize_key(book_title)
    normalized_catalog = normalize_key(release_catalog)
    filtered: list[dict] = []
    for row in rows:
        book = row.get("book") or row.get("bookTitle") or ""
        excerpt = row.get("excerpt") or row.get("text") or ""
        if normalized_book and normalize_key(book) != normalized_book:
            continue
        if normalized_catalog and normalize_key(row.get("releaseCatalog") or "") != normalized_catalog:
            continue
        haystack = " ".join(
            [
                row.get("author", ""),
                book,
                row.get("title", ""),
                excerpt,
            ]
        ).lower()
        if normalized_query and normalized_query not in haystack:
            continue
        filtered.append(
            {
                "id": row.get("contentId") or row.get("imageId"),
                "contentId": row.get("contentId") or "",
                "imageId": row.get("imageId") or "",
                "imageType": row.get("imageType") or "",
                "sourceType": "catalog_ranked_full_poems",
                "sourceLabel": source_label("catalog_ranked_full_poems"),
                "author": row.get("author") or "",
                "bookTitle": book,
                "title": row.get("title") or "Untitled poem",
                "text": excerpt,
                "releaseCatalog": row.get("releaseCatalog") or "",
                "bookShortener": row.get("bookShortener") or "",
                "preview": preview_text(excerpt),
                "score": row.get("score"),
                "movedMe": row.get("movedMe"),
                "totalVotes": row.get("totalVotes"),
                "poetryPleaseScore": row.get("poetryPleaseScore"),
            }
        )
        if len(filtered) >= limit:
            break
    return filtered


def search_catalog_ranked_full_poem_filters(release_catalog: str = "") -> dict:
    rows = overlay_fp_scores(load_catalog_poems_export("catalog_ranked_full_poems", ALL_FULL_POEMS_JSON))
    normalized_catalog = normalize_key(release_catalog)
    catalog_counts: dict[str, int] = {}
    book_counts: dict[str, int] = {}
    for row in rows:
        catalog = row.get("releaseCatalog") or "Uncataloged"
        book = row.get("book") or "Unknown book"
        catalog_counts[catalog] = catalog_counts.get(catalog, 0) + 1
        if normalized_catalog and normalize_key(catalog) != normalized_catalog:
            continue
        book_counts[book] = book_counts.get(book, 0) + 1
    return {
        "catalogs": [{"title": title, "count": count} for title, count in sorted(catalog_counts.items())],
        "books": [{"title": title, "count": count} for title, count in sorted(book_counts.items())],
    }


def is_transient_remote_error(message: str) -> bool:
    lowered = message.lower()
    return any(
        token in lowered
        for token in (
            "503",
            "502",
            "504",
            "429",
            "unavailable",
            "temporarily unavailable",
            "service is currently unavailable",
            "timeout",
            "timed out",
        )
    )


def clean_remote_error_message(message: str) -> str:
    if "sheets metadata read failed" in message.lower() or is_transient_remote_error(message):
        return "Source metadata is temporarily unavailable. Try Search source again in a moment."
    return message


def fetch_json_via_curl(url: str, headers: list[str] | None = None) -> dict:
    last_error = ""
    for attempt in range(3):
        command = ["curl", "-sS", url]
        for header in headers or []:
            command.extend(["-H", header])
        result = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if result.returncode != 0:
            last_error = result.stderr.strip() or f"curl failed while requesting {url}"
        else:
            try:
                data = json.loads(result.stdout)
            except json.JSONDecodeError:
                last_error = result.stdout.strip() or f"Invalid JSON returned for {url}"
            else:
                if isinstance(data, dict) and data.get("ok") is False:
                    error_value = data.get("error") or f"Request failed for {url}"
                    last_error = error_value if isinstance(error_value, str) else json.dumps(error_value)
                else:
                    return data

        if is_transient_remote_error(last_error) and attempt < 2:
            time.sleep(0.75 * (attempt + 1))
            continue
        raise RuntimeError(clean_remote_error_message(last_error))

    raise RuntimeError(clean_remote_error_message(last_error or f"Request failed for {url}"))


def fetch_json_via_curl_with_metrics(url: str, headers: list[str] | None = None) -> tuple[dict, dict]:
    marker = "__PIG_CURL_METRICS__"
    header_path = Path("/tmp") / f"pig-curl-headers-{uuid.uuid4().hex}.txt"
    command = [
        "curl",
        "-sS",
        "-D",
        str(header_path),
        "-w",
        f"\n{marker}\t%{{http_code}}\t%{{time_namelookup}}\t%{{time_connect}}\t%{{time_appconnect}}\t%{{time_starttransfer}}\t%{{time_total}}\n",
    ]
    for header in headers or []:
        command.extend(["-H", header])
    command.append(url)

    started = time.monotonic()
    try:
        result = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=120,
        )
        elapsed_ms = round((time.monotonic() - started) * 1000)
        stdout, _, metric_line = result.stdout.rpartition(f"\n{marker}\t")
        metric_parts = metric_line.strip().split("\t") if metric_line else []
        response_headers = header_path.read_text() if header_path.exists() else ""
        server_timing = ""
        for line in response_headers.splitlines():
            if line.lower().startswith("server-timing:"):
                server_timing = line.split(":", 1)[1].strip()
                break
        metrics = {
            "status": metric_parts[0] if len(metric_parts) > 0 else "",
            "dnsMs": round(float(metric_parts[1]) * 1000) if len(metric_parts) > 1 and metric_parts[1] else None,
            "connectMs": round(float(metric_parts[2]) * 1000) if len(metric_parts) > 2 and metric_parts[2] else None,
            "tlsMs": round(float(metric_parts[3]) * 1000) if len(metric_parts) > 3 and metric_parts[3] else None,
            "firstByteMs": round(float(metric_parts[4]) * 1000) if len(metric_parts) > 4 and metric_parts[4] else None,
            "curlTotalMs": round(float(metric_parts[5]) * 1000) if len(metric_parts) > 5 and metric_parts[5] else None,
            "elapsedMs": elapsed_ms,
            "serverTiming": server_timing,
        }
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip() or f"curl failed while requesting {url}")
        body = stdout if metric_line else result.stdout
        data = json.loads(body)
        if isinstance(data, dict) and data.get("ok") is False:
            error_value = data.get("error") or f"Request failed for {url}"
            raise RuntimeError(error_value if isinstance(error_value, str) else json.dumps(error_value))
        return data, metrics
    finally:
        try:
            header_path.unlink(missing_ok=True)
        except Exception:
            pass


_artist_handle_records_cache: tuple[float, list[dict]] | None = None


def load_artist_handle_records() -> list[dict]:
    global _artist_handle_records_cache
    now = time.time()
    if _artist_handle_records_cache and now - _artist_handle_records_cache[0] < 300:
        return _artist_handle_records_cache[1]

    sheet_range = quote(f"{ARTIST_HANDLE_SHEET_NAME}!A:Q", safe="")
    spreadsheet_id = quote(ARTIST_HANDLE_SPREADSHEET_ID, safe="")
    try:
        data = drive_api_request(
            f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values/{sheet_range}"
        )
    except RuntimeError:
        if _artist_handle_records_cache:
            return _artist_handle_records_cache[1]
        raise
    rows = data.get("values") or []
    records: list[dict] = []
    for row in rows[1:]:
        values = list(row) + [""] * 17
        name = str(values[0]).strip()
        if not name:
            continue
        records.append(
            {
                "author": name,
                "twitter": str(values[1]).strip(),
                "instagram": str(values[2]).strip(),
                "facebook": str(values[3]).strip(),
                "tiktok": str(values[4]).strip(),
                "website": str(values[5] or values[14]).strip(),
                "notes": str(values[6]).strip(),
                "type": str(values[7]).strip(),
                "active": str(values[8]).strip(),
                "bsky": str(values[10]).strip(),
                "catalog": str(values[11]).strip(),
                "alternateName": str(values[12]).strip(),
                "pronouns": str(values[13]).strip(),
                "email": str(values[15]).strip(),
                "location": str(values[16]).strip(),
            }
        )
    _artist_handle_records_cache = (now, records)
    return records


def lookup_artist_handle_record(author: str) -> dict | None:
    author_key = normalize_key(author)
    if not author_key:
        return None
    for record in load_artist_handle_records():
        candidate_names = [record.get("author", ""), record.get("alternateName", "")]
        if any(normalize_key(name) == author_key for name in candidate_names if name):
            return record
    return None


def send_json_via_curl(url: str, method: str, payload: dict | None = None, headers: list[str] | None = None) -> dict:
    command = ["curl", "-sS", "-X", method, url, "-H", "Content-Type: application/json"]
    for header in headers or []:
        command.extend(["-H", header])
    if payload is not None:
        command.extend(["--data-binary", json.dumps(payload)])
    result = subprocess.run(
        command,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or f"curl failed while requesting {url}")
    data = json.loads(result.stdout or "{}")
    if isinstance(data, dict) and data.get("ok") is False:
        raise RuntimeError(data.get("error") or f"Request failed for {url}")
    return data


def map_poetry_please_ranked_text_row(row: dict, source_type: str = "poetry_please_ranked_texts") -> dict:
    text = normalize_text_body(row.get("text") or "")
    author = normalize_text(row.get("author") or "")
    title = normalize_text(row.get("title") or "")
    book = normalize_text(row.get("book") or "")
    poetry_please_source_type = normalize_text(row.get("sourceType") or "").upper() or "EXC"
    text_hash = normalize_text(row.get("textHash") or "") or build_stable_text_hash(poetry_please_source_type, author, title, book, text)
    text_id = normalize_text(row.get("textId") or "") or f"PP:{poetry_please_source_type}:{text_hash[:16].upper()}"
    matching_graphics = row.get("matchingGraphics") or []
    return {
        "id": text_id,
        "textId": text_id,
        "textHash": text_hash,
        "sourceType": source_type,
        "sourceLabel": source_label(source_type),
        "sourceSystem": "poetry_please",
        "poetryPleaseSourceType": poetry_please_source_type,
        "sourceRecordId": normalize_text(row.get("sourceRecordId") or ""),
        "sourceRecordIds": row.get("sourceRecordIds") or [],
        "author": author,
        "bookTitle": book,
        "title": title or "Untitled text",
        "text": text,
        "preview": preview_text(text),
        "rank": int(row.get("rank") or 0),
        "score": int(row.get("score") or 0),
        "likes": int(row.get("likes") or 0),
        "dislikes": int(row.get("dislikes") or 0),
        "meh": int(row.get("meh") or 0),
        "movedMe": int(row.get("movedMe") or 0),
        "totalVotes": int(row.get("totalVotes") or 0),
        "releaseCatalog": normalize_text(row.get("releaseCatalog") or ""),
        "sourceEvent": normalize_text(row.get("sourceEvent") or ""),
        "sourceEventLabel": normalize_text(row.get("sourceEventLabel") or ""),
        "bookLink": normalize_text(row.get("bookLink") or ""),
        "siblingRecordCount": int(row.get("siblingRecordCount") or 0),
        "matchingStrategy": normalize_text(row.get("matchingStrategy") or ""),
        "matchingGraphicCount": int(row.get("matchingGraphicCount") or len(matching_graphics)),
        "matchingGraphics": matching_graphics,
        "chapbookContestWinner": row.get("chapbookContestWinner") is True,
        "chapbookContestYear": row.get("chapbookContestYear"),
        "chapbookContestResult": normalize_text(row.get("chapbookContestResult") or ""),
    }


def search_poetry_please_ranked_texts(
    query: str,
    limit: int,
    min_score: int = 1,
    min_votes: int = 1,
    types: str = "EXC,FP",
    book_title: str = "",
    winner_only: bool = False,
    without_graphics: bool = False,
    unrated_only: bool = False,
) -> list[dict]:
    ranked_texts_url = poetry_please_ranked_texts_url()
    auth_headers = poetry_please_auth_headers()
    token_error = poetry_please_token_error()

    if not ranked_texts_url:
        raise RuntimeError("POETRY_PLEASE_RANKED_TEXTS_URL is not configured.")
    if token_error:
        raise RuntimeError(token_error)
    if not auth_headers:
        raise RuntimeError("Neither POETRY_PLEASE_API_KEY nor POETRY_PLEASE_AUTH_TOKEN is configured.")

    from urllib.parse import quote_plus

    upstream_limit = 500 if winner_only and unrated_only else max(limit, 200)
    url = (
        f"{ranked_texts_url}?limit={upstream_limit}"
        f"&minScore={max(0, min_score)}&minVotes={max(0, min_votes)}&types={quote_plus(types)}"
    )
    if winner_only:
        url += "&chapbookWinners=1"
    if without_graphics:
        url += "&withoutGraphics=1"
    if winner_only and unrated_only:
        url += "&unrated=1"
    now = time.monotonic()
    cached = POETRY_PLEASE_RANKED_PAYLOAD_CACHE.get(url)
    if cached and cached[0] > now:
        payload = cached[1]
    else:
        with POETRY_PLEASE_RANKED_CACHE_LOCK:
            cached = POETRY_PLEASE_RANKED_PAYLOAD_CACHE.get(url)
            if cached and cached[0] > time.monotonic():
                payload = cached[1]
            else:
                payload = fetch_json_via_curl(url, headers=auth_headers)
                POETRY_PLEASE_RANKED_PAYLOAD_CACHE[url] = (
                    time.monotonic() + POETRY_PLEASE_RANKED_CACHE_TTL_SECONDS, payload,
                )
    rows = payload.get("rows") or []
    normalized_query = normalize_text(query).lower()
    normalized_book_title = normalize_text(book_title).lower()
    results: list[dict] = []

    for row in rows:
        mapped = map_poetry_please_ranked_text_row(
            row,
            "poetry_please_chapbook_winners" if winner_only else "poetry_please_ranked_texts",
        )
        if (
            not winner_only
            and mapped["poetryPleaseSourceType"] == "EXC"
            and any(
                str(graphic.get("imageType") or "").upper() == "QI"
                for graphic in mapped["matchingGraphics"]
                if isinstance(graphic, dict)
            )
        ):
            continue
        POETRY_PLEASE_RANKED_RECORD_CACHE[(mapped["sourceType"], mapped["id"])] = (
            time.monotonic() + POETRY_PLEASE_RANKED_RECORD_CACHE_TTL_SECONDS, mapped,
        )
        if normalized_book_title and normalize_text(mapped.get("bookTitle", "")).lower() != normalized_book_title:
            continue
        haystack = " ".join(
            [
                mapped.get("textId", ""),
                mapped.get("author", ""),
                mapped.get("bookTitle", ""),
                mapped.get("title", ""),
                mapped.get("text", ""),
                mapped.get("releaseCatalog", ""),
            ]
        ).lower()
        if normalized_query and normalized_query not in haystack:
            continue
        results.append(mapped)
        if not winner_only and len(results) >= limit:
            break

    if winner_only and unrated_only and not normalized_query and not normalized_book_title:
        return sample_unrated_chapbook_excerpts(results, limit)

    if winner_only:
        excerpts = [row for row in results if row.get("poetryPleaseSourceType") == "EXC"]
        full_poems = [row for row in results if row.get("poetryPleaseSourceType") == "FP"]
        balanced: list[dict] = []
        for index in range(max(len(excerpts), len(full_poems))):
            if index < len(excerpts):
                balanced.append(excerpts[index])
            if index < len(full_poems):
                balanced.append(full_poems[index])
            if len(balanced) >= limit:
                break
        return balanced[:limit]

    return results


def sample_unrated_chapbook_excerpts(records: list[dict], limit: int) -> list[dict]:
    by_book: dict[str, list[dict]] = {}
    for record in records:
        book_key = normalize_key(record.get("bookTitle") or record.get("author") or record.get("id") or "")
        by_book.setdefault(book_key, []).append(record)
    book_keys = list(by_book)
    random.shuffle(book_keys)
    for group in by_book.values():
        random.shuffle(group)
    selected: list[dict] = []
    while book_keys and len(selected) < limit:
        remaining_keys = []
        for book_key in book_keys:
            group = by_book[book_key]
            selected.append(group.pop())
            if group:
                remaining_keys.append(book_key)
            if len(selected) >= limit:
                break
        book_keys = remaining_keys
    return selected


def search_poetry_please_ranked_text_books(min_score: int = 1, min_votes: int = 1, types: str = "EXC,FP") -> list[dict]:
    matches = search_poetry_please_ranked_texts("", 5000, min_score=min_score, min_votes=min_votes, types=types)
    counts: dict[str, dict[str, int | str]] = {}
    for item in matches:
        title = normalize_text(item.get("bookTitle") or "")
        if not title:
            continue
        key = normalize_key(title)
        entry = counts.get(key)
        if not entry:
            counts[key] = {"title": title, "count": 1}
            continue
        entry["count"] = int(entry["count"]) + 1
        if title == title.title() and str(entry["title"]) != str(entry["title"]).title():
            entry["title"] = title
    return [
        {"title": str(entry["title"]), "count": int(entry["count"])}
        for entry in sorted(counts.values(), key=lambda entry: (-int(entry["count"]), str(entry["title"]).lower()))
    ]


def load_poetry_please_ranked_text_record(record_id: str, winner_only: bool = False) -> dict:
    source_type = "poetry_please_chapbook_winners" if winner_only else "poetry_please_ranked_texts"
    cached = POETRY_PLEASE_RANKED_RECORD_CACHE.get((source_type, str(record_id)))
    if cached and cached[0] > time.monotonic():
        return dict(cached[1])
    matches = search_poetry_please_ranked_texts(
        "", 500, min_score=1 if winner_only else 0, min_votes=1 if winner_only else 0,
        winner_only=winner_only, without_graphics=winner_only,
    )
    if winner_only and not any(str(item.get("id")) == str(record_id) for item in matches):
        matches.extend(search_poetry_please_ranked_texts(
            "", 500, min_score=0, min_votes=0, types="EXC", winner_only=True,
            without_graphics=True, unrated_only=True,
        ))
    row = next(
        (
            item
            for item in matches
            if str(item.get("id")) == str(record_id)
            or str(item.get("textId") or "") == str(record_id)
            or str(item.get("sourceRecordId") or "") == str(record_id)
            or str(item.get("textHash") or "") == str(record_id)
        ),
        None,
    )
    if not row:
        raise KeyError(f"Record {record_id} not found in Poetry Please ranked texts.")
    return row


def optional_contract_bool(value):
    if isinstance(value, bool):
        return value
    text = str(value or "").strip().lower()
    if text in {"1", "true", "yes", "y"}:
        return True
    if text in {"0", "false", "no", "n"}:
        return False
    return None


def expected_queue_view_for_filter(filter_value: str) -> str:
    normalized = (filter_value or "current_titles").strip().lower()
    if normalized in WEAVER_REWORK_FILTERS:
        return "rework"
    if normalized == "coverage_needs":
        return "coverage_needs"
    if normalized in {"current_titles", "current_titles_held"}:
        return "current_titles"
    return ""


def handoff_row_matches_filter(row: dict, filter_value: str) -> bool:
    expected_view = expected_queue_view_for_filter(filter_value)
    queue_view = str(row.get("queueView") or "").strip().lower()
    next_action = str(row.get("nextAction") or "").strip().lower()
    is_actionable = optional_contract_bool(row.get("isActionable"))
    if is_actionable is not True:
        return False
    if expected_view and queue_view != expected_view:
        return False
    if expected_view == "rework" and next_action and "rework" not in next_action:
        return False
    return True


def map_graphics_handoff_ledger_row(row: dict) -> dict:
    graphics_request_id = str(row.get("graphicsRequestId") or row.get("requestId") or "").strip()
    source_sheet_row = row.get("sourceSheetRow") or row.get("queueSheetRow") or ""
    if not source_sheet_row and graphics_request_id.startswith("weaver:row-"):
        source_sheet_row = graphics_request_id.replace("weaver:row-", "", 1)
    source_payload = row.get("sourcePayload") if isinstance(row.get("sourcePayload"), dict) else {}
    pig_payload = row.get("pigPayload") if isinstance(row.get("pigPayload"), dict) else {}
    qc_payload = row.get("qcPayload") if isinstance(row.get("qcPayload"), dict) else {}
    text = row.get("quoteText") or row.get("sourceText") or row.get("text") or row.get("excerpt") or ""
    title = row.get("poemTitle") or row.get("title") or (
        "" if row.get("sourceSystem") == "poetry_please_contest" else "Untitled excerpt"
    )
    book_title = row.get("bookTitle") or row.get("book") or ""
    author = row.get("author") or row.get("sourceAuthor") or lookup_author_by_book_title(book_title)
    author, title, book_title = apply_excerpt_enrichment(author, title, book_title, lookup_excerpt_enrichment(text))
    program_id = row.get("programId") or source_payload.get("programId") or pig_payload.get("programId") or ""
    source_event = row.get("sourceEvent") or source_payload.get("sourceEvent") or pig_payload.get("sourceEvent") or ""
    source_event_label = row.get("sourceEventLabel") or source_payload.get("sourceEventLabel") or pig_payload.get("sourceEventLabel") or ""
    contest_outcome = row.get("contestOutcome") or row.get("outcome") or source_payload.get("contestOutcome") or source_payload.get("outcome") or ""
    chapbook_winner = source_event == "chapbook-contest-winner" or any(
        payload.get("chapbookContestWinner") is True for payload in (row, source_payload, pig_payload)
    )
    chapbook_year = row.get("chapbookContestYear") or source_payload.get("chapbookContestYear") or pig_payload.get("chapbookContestYear") or ""
    if chapbook_winner and not chapbook_year:
        year_match = re.search(r"\b(?:19|20)\d{2}\b", str(source_event_label))
        chapbook_year = year_match.group(0) if year_match else ""
    if (
        not program_id
        and row.get("sourceSystem") == "poetry_please_contest"
        and row.get("bookTitle") == FALL_SHORT_FORM_CONTEST_LABEL
        and row.get("releaseCatalog") == "Contest"
    ):
        # Weaver's current public queue omits programId but retains this verified
        # Fall contest identity. Keep the fallback scoped to this one program.
        program_id = FALL_SHORT_FORM_PROGRAM_ID
    return {
        "id": graphics_request_id or str(source_sheet_row),
        "sourceType": "weaver_graphics_requests",
        "sourceLabel": source_label("weaver_graphics_requests"),
        "graphicsRequestId": graphics_request_id,
        "recordId": row.get("sourceRecordId") or row.get("recordId") or source_payload.get("recordId") or "",
        "excerptEntryId": row.get("excerptEntryId") or row.get("excerpt_entry_id") or source_payload.get("excerptEntryId") or source_payload.get("excerpt_entry_id") or "",
        "poemKey": row.get("poemKey") or row.get("poem_key") or source_payload.get("poemKey") or source_payload.get("poem_key") or "",
        "programId": program_id,
        "contestOutcome": contest_outcome,
        "contentType": row.get("contentType") or row.get("imageType") or "",
        "imageType": row.get("imageType") or row.get("contentType") or "",
        "queueSheetRow": source_sheet_row,
        "bookTitle": book_title,
        "author": author,
        "title": title,
        "text": text,
        "preview": preview_text(text),
        "requestStatus": row.get("handoffStatus") or row.get("pigStatus") or row.get("status") or "",
        "workflowStatus": row.get("sourceStatus") or row.get("weaverStatus") or "",
        "queueView": row.get("queueView") or "",
        "isActionable": optional_contract_bool(row.get("isActionable")),
        "statusLabel": row.get("statusLabel") or "",
        "nextAction": row.get("nextAction") or "",
        "revisionOf": row.get("revisionOf") or pig_payload.get("revisionOf") or "",
        "originalGraphicsRequestId": row.get("originalGraphicsRequestId") or pig_payload.get("originalGraphicsRequestId") or "",
        "version": row.get("version") or pig_payload.get("version") or "",
        "reworkReason": row.get("reworkReason") or qc_payload.get("reworkReason") or "",
        "rejectReason": row.get("rejectReason") or row.get("rejectedReason") or qc_payload.get("rejectReason") or qc_payload.get("rejectedReason") or "",
        "rejectedReason": row.get("rejectedReason") or qc_payload.get("rejectedReason") or "",
        "metadataIssue": row.get("metadataIssue") or qc_payload.get("metadataIssue") or "",
        "aestheticIssue": row.get("aestheticIssue") or qc_payload.get("aestheticIssue") or "",
        "qcNote": row.get("qcNote") or qc_payload.get("qcNote") or qc_payload.get("note") or "",
        "qcStatus": row.get("qcStatus") or qc_payload.get("qcStatus") or "",
        "requestedChanges": row.get("requestedChanges") or qc_payload.get("requestedChanges") or "",
        "reworkNotes": row.get("reworkNotes") or qc_payload.get("reworkNotes") or "",
        "revisionNotes": row.get("revisionNotes") or qc_payload.get("revisionNotes") or "",
        "productionNotes": row.get("productionNotes") or row.get("notes") or qc_payload.get("productionNotes") or source_payload.get("notes") or "",
        "notes": row.get("notes") or qc_payload.get("notes") or source_payload.get("notes") or "",
        "sourceEvent": source_event,
        "sourceEventLabel": source_event_label,
        "chapbookContestWinner": chapbook_winner,
        "chapbookContestYear": chapbook_year,
        "repairRequestId": row.get("repairRequestId") or source_payload.get("repairRequestId") or pig_payload.get("repairRequestId") or "",
        "sourceFlagId": row.get("sourceFlagId") or source_payload.get("sourceFlagId") or pig_payload.get("sourceFlagId") or "",
        "originalContentId": row.get("originalContentId") or source_payload.get("originalContentId") or pig_payload.get("originalContentId") or "",
        "originalDocId": row.get("originalDocId") or source_payload.get("originalDocId") or pig_payload.get("originalDocId") or "",
        "originalCollection": row.get("originalCollection") or source_payload.get("originalCollection") or pig_payload.get("originalCollection") or "",
        "originalAssetLink": row.get("originalAssetLink") or source_payload.get("originalAssetLink") or row.get("previousAssetUrl") or "",
        "issueReason": row.get("issueReason") or source_payload.get("issueReason") or row.get("reworkReason") or qc_payload.get("reworkReason") or "",
        "repairInstructions": row.get("repairInstructions") or source_payload.get("repairInstructions") or row.get("requestedChanges") or qc_payload.get("requestedChanges") or "",
        "assetUrl": row.get("assetUrl") or row.get("driveLink") or "",
        "assetPreviewUrl": row.get("assetPreviewUrl") or row.get("previewUrl") or "",
        "previousAssetUrl": row.get("previousAssetUrl") or row.get("previousGraphicUrl") or "",
        "previousAssetPreviewUrl": row.get("previousAssetPreviewUrl") or row.get("previousPreviewUrl") or "",
        "assetSet": row.get("assetSet") if isinstance(row.get("assetSet"), list) else source_payload.get("assetSet") if isinstance(source_payload.get("assetSet"), list) else [],
        "previousAssetSet": row.get("previousAssetSet") if isinstance(row.get("previousAssetSet"), list) else source_payload.get("previousAssetSet") if isinstance(source_payload.get("previousAssetSet"), list) else [],
        "affectedCardIndex": row.get("affectedCardIndex") or source_payload.get("affectedCardIndex") or qc_payload.get("affectedCardIndex") or "",
        "pigProjectId": row.get("pigProjectId") or pig_payload.get("pigProjectId") or qc_payload.get("pigProjectId") or "",
        "editableProjectFileId": row.get("editableProjectFileId")
        or row.get("projectFileId")
        or pig_payload.get("editableProjectFileId")
        or pig_payload.get("projectFileId")
        or qc_payload.get("editableProjectFileId")
        or qc_payload.get("projectFileId")
        or "",
        "editableProjectUrl": row.get("editableProjectUrl") or pig_payload.get("editableProjectUrl") or qc_payload.get("editableProjectUrl") or "",
        "assetFileId": row.get("assetFileId") or row.get("driveFileId") or pig_payload.get("assetFileId") or pig_payload.get("driveFileId") or "",
        "targetCount": row.get("targetCount"),
        "approvedCount": row.get("approvedCount"),
        "pendingQcCount": row.get("pendingQcCount"),
        "inProgressCount": row.get("inProgressCount"),
        "reworkCount": row.get("reworkCount"),
        "remainingApprovedNeeded": row.get("remainingApprovedNeeded"),
        "remainingActionableNeeded": row.get("remainingActionableNeeded"),
        "priorityTier": row.get("priorityTier"),
        "priorityScore": row.get("priorityScore"),
        "excerptRating": row.get("excerptRating"),
        "poemRating": row.get("poemRating"),
        "coverageStatus": row.get("coverageStatus") or "",
        "completedAt": row.get("sentToQcAt") or row.get("uploadedAt") or row.get("generatedAt") or "",
        "updatedAt": row.get("updatedAt") or row.get("createdAt") or "",
        "created": row.get("created") or row.get("createdAt") or row.get("requestedAt") or "",
        "completionCount": row.get("completionCount") or 0,
        "handoffLedger": True,
        "handoffStatus": row.get("handoffStatus") or "",
        "pigStatus": row.get("pigStatus") or "",
    }


def fetch_handoff_queue_pages(url: str, row_limit: int, headers: list[str] | None = None) -> tuple[dict, dict]:
    """Weaver accepts numeric cursors but currently omits nextCursor on full pages."""
    from urllib.parse import urlencode
    row_limit = min(5000, max(1, row_limit))
    parsed = urlparse(url)
    params = parse_qs(parsed.query)
    page_size = min(500, row_limit)
    rows, metrics, offset, qi_coverage = [], {}, 0, None
    while len(rows) < row_limit:
        params["limit"] = [str(min(page_size, row_limit - len(rows)))]
        params["cursor"] = [str(offset)]
        page_url = parsed._replace(query=urlencode(params, doseq=True)).geturl()
        payload, page_metrics = fetch_json_via_curl_with_metrics(page_url, headers or [])
        if payload.get("ok") is False:
            raise RuntimeError("Weaver handoff queue page failed")
        page = payload.get("queue") or payload.get("requests") or payload.get("items") or payload.get("records") or []
        rows.extend(page)
        metrics = metrics or page_metrics
        if payload.get("qiCoverage") is not None:
            qi_coverage = payload["qiCoverage"]
        supplied_cursor = str(payload.get("nextCursor") or "").strip()
        if not supplied_cursor and len(page) < int(params["limit"][0]):
            break
        next_offset = int(supplied_cursor) if supplied_cursor else offset + len(page)
        if next_offset <= offset:
            raise RuntimeError("Weaver handoff queue cursor did not advance")
        offset = next_offset
    return {"ok": True, "records": rows[:row_limit], "qiCoverage": qi_coverage}, metrics


def search_weaver_graphics_handoff_queue(
    query: str,
    limit: int,
    filter_value: str,
    book_title: str = "",
    diagnostics: list[dict] | None = None,
) -> list[dict]:
    from urllib.parse import quote_plus

    base_url = weaver_graphics_handoff_base_url()
    normalized_query = query.lower().strip()
    if filter_value == "current_titles_held":
        # The held lane is deliberately small; avoid a full 5,000-row scan for its search box.
        queue_limit = max(limit * 10, 500)
    elif book_title:
        # Weaver may ignore bookTitle, so scan the durable bound before filtering locally.
        queue_limit = max(limit * 10, 5000)
    elif filter_value in WEAVER_REWORK_FILTERS:
        queue_limit = max(limit * 4, 200)
    elif limit >= 5000:
        queue_limit = limit
    elif normalized_query and not book_title:
        # Search locally across the durable queue, not just its first page.
        # This is the same supported bound used by exact-record loading below.
        queue_limit = max(limit * 10, 5000)
    else:
        queue_limit = max(limit * 4, 50)
    weaver_filter = "rework" if filter_value in WEAVER_REWORK_FILTERS else filter_value or "current_titles"
    url = f"{base_url}/queue?limit={queue_limit}&filter={quote_plus(weaver_filter)}"
    if book_title:
        url += f"&bookTitle={quote_plus(book_title)}"
    should_retry_empty = (filter_value or "current_titles") == "current_titles" and not normalized_query and not book_title
    rows = []
    last_event: dict | None = None

    for attempt in range(2 if should_retry_empty else 1):
        request_id = f"pig-handoff-{uuid.uuid4().hex}"
        started = time.monotonic()
        try:
            payload, fetch_metrics = fetch_handoff_queue_pages(url, queue_limit, [f"X-Request-Id: {request_id}"])
        except Exception as exc:
            elapsed_ms = round((time.monotonic() - started) * 1000)
            event = {
                "event": "pig.weaver_handoff_queue",
                "requestId": request_id,
                "url": url,
                "attempt": attempt + 1,
                "status": "error",
                "elapsedMs": elapsed_ms,
                "error": str(exc),
            }
            print(json.dumps(event), flush=True)
            if diagnostics is not None:
                diagnostics.append({key: value for key, value in event.items() if key != "event"})
            raise
        rows = payload.get("queue") or payload.get("requests") or payload.get("items") or payload.get("records") or []
        elapsed_ms = round((time.monotonic() - started) * 1000)
        event = {
            "event": "pig.weaver_handoff_queue",
            "requestId": request_id,
            "url": url,
            "attempt": attempt + 1,
            "status": "ok",
            "elapsedMs": elapsed_ms,
            "responseStatus": fetch_metrics.get("status"),
            "dnsMs": fetch_metrics.get("dnsMs"),
            "connectMs": fetch_metrics.get("connectMs"),
            "tlsMs": fetch_metrics.get("tlsMs"),
            "firstByteMs": fetch_metrics.get("firstByteMs"),
            "curlTotalMs": fetch_metrics.get("curlTotalMs"),
            "serverTiming": fetch_metrics.get("serverTiming"),
            "recordCount": len(rows),
        }
        print(json.dumps(event), flush=True)
        if diagnostics is not None:
            diagnostics.append({key: value for key, value in event.items() if key != "event"})
        last_event = event
        if rows or not should_retry_empty or (payload.get("qiCoverage") or {}).get("ok"):
            break
        time.sleep(0.35)

    if should_retry_empty and not rows and not (payload.get("qiCoverage") or {}).get("ok"):
        raise EmptyHandoffQueueError(
            f"Weaver handoff queue returned 0 current-title records after retry. "
            f"Last requestId={last_event.get('requestId') if last_event else ''}."
        )

    results: list[dict] = []
    contract_skipped = 0

    for row in rows:
        if not handoff_row_matches_filter(row, filter_value or "current_titles"):
            contract_skipped += 1
            continue
        source_payload = row.get("sourcePayload") if isinstance(row.get("sourcePayload"), dict) else {}
        pig_payload = row.get("pigPayload") if isinstance(row.get("pigPayload"), dict) else {}
        is_poetry_please_repair = bool(
            row.get("repairRequestId") or source_payload.get("repairRequestId") or pig_payload.get("repairRequestId")
        )
        if filter_value == "poetry_please_repairs" and not is_poetry_please_repair:
            continue
        if filter_value == "weaver_qc_rework" and is_poetry_please_repair:
            continue
        raw_book = row.get("bookTitle") or row.get("book") or ""
        if book_title and raw_book and normalize_key(raw_book) != normalize_key(book_title):
            continue
        raw_author = row.get("author") or row.get("sourceAuthor") or ""
        raw_title = row.get("poemTitle") or row.get("title") or ""
        raw_text = row.get("quoteText") or row.get("sourceText") or row.get("text") or row.get("excerpt") or ""
        if normalized_query and all((raw_author, raw_title, raw_book, raw_text)):
            raw_haystack = " ".join((str(row.get("graphicsRequestId") or ""), raw_author, raw_book, raw_title, raw_text)).lower()
            if normalized_query not in raw_haystack:
                continue
        mapped = map_graphics_handoff_ledger_row(row)
        if not (mapped.get("text") or "").strip():
            continue
        if is_photo_instruction_text(mapped.get("text", "")):
            continue
        if book_title and normalize_key(mapped.get("bookTitle", "")) != normalize_key(book_title):
            continue
        haystack = " ".join(
            [
                mapped.get("graphicsRequestId", ""),
                mapped.get("author", ""),
                mapped.get("bookTitle", ""),
                mapped.get("title", ""),
                mapped.get("text", ""),
            ]
        ).lower()
        if normalized_query and normalized_query not in haystack:
            continue
        results.append(mapped)
    if contract_skipped and diagnostics is not None:
        diagnostics.append(
            {
                "step": "handoff_contract_guard",
                "status": "skipped",
                "skippedCount": contract_skipped,
                "filter": filter_value or "current_titles",
            }
        )
    # Put Poetry Please repair requests within the small P.I.G. rework menu.
    # Python's stable sort preserves Weaver's order within each group.
    if filter_value in WEAVER_REWORK_FILTERS:
        results.sort(key=lambda row: row.get("updatedAt") or "", reverse=True)
        results.sort(key=lambda row: not bool(row.get("repairRequestId") or row.get("sourceFlagId")))
        try:
            winner_rows = search_poetry_please_ranked_texts(
                "", 500, min_score=0, min_votes=0, winner_only=True,
                without_graphics=False,
            )
            years_by_book: dict[str, set[str]] = {}
            for winner in winner_rows:
                year = str(winner.get("chapbookContestYear") or "").strip()
                if re.fullmatch(r"(?:19|20)\d{2}", year):
                    years_by_book.setdefault(normalize_key(winner.get("bookTitle") or ""), set()).add(year)
            for record in results:
                years = years_by_book.get(normalize_key(record.get("bookTitle") or ""), set())
                if len(years) == 1:
                    record["chapbookContestWinner"] = True
                    record["chapbookContestYear"] = next(iter(years))
        except Exception as exc:
            if diagnostics is not None:
                diagnostics.append({"step": "chapbook_rework_years", "status": "unavailable", "error": str(exc)})
    return results[:limit]


def claim_graphics_handoff_request(graphics_request_id: str) -> dict:
    from urllib.parse import quote

    if not graphics_request_id:
        raise ValueError("graphicsRequestId is required.")
    return send_json_via_curl(
        f"{weaver_graphics_handoff_base_url()}/{quote(graphics_request_id, safe='')}/claim",
        "POST",
        {"claimedBy": "P.I.G."},
    )


def patch_graphics_handoff_request(graphics_request_id: str, updates: dict) -> dict:
    from urllib.parse import quote

    if not graphics_request_id:
        raise ValueError("graphicsRequestId is required.")
    return send_json_via_curl(
        f"{weaver_graphics_handoff_base_url()}/{quote(graphics_request_id, safe='')}",
        "PATCH",
        updates,
    )


def build_weaver_graphics_request_records(row: dict) -> list[dict]:
    graphics_request_id = row.get("graphicsRequestId") or ""
    base = {
        "sourceType": "weaver_graphics_requests",
        "sourceLabel": source_label("weaver_graphics_requests"),
        "graphicsRequestId": graphics_request_id,
        "recordId": row.get("recordId") or "",
        "bookTitle": row.get("bookTitle") or "",
        "approved": row.get("approved") or "",
        "created": row.get("created") or "",
        "workflowStatus": row.get("workflowStatus") or row.get("requestStatus") or "",
        "requestStatus": row.get("requestStatus") or "",
        "completionCount": row.get("completionCount") or row.get("completedGraphicCount") or row.get("completedGraphicsCount") or 0,
        "assetUrl": row.get("assetUrl") or "",
        "completedAt": row.get("completedAt") or "",
        "source": row.get("source") or "",
        "excerptCount": row.get("excerptCount") or 0,
        "queueRowCount": row.get("queueRowCount") or 0,
    }

    excerpts = row.get("excerpts") or []
    if excerpts:
        records = []
        for index, excerpt in enumerate(excerpts):
            quote_text = excerpt.get("quoteText") or ""
            if is_photo_instruction_text(quote_text):
                continue
            queue_sheet_row = excerpt.get("queueSheetRow")
            record_id = excerpt.get("recordId") or row.get("recordId") or ""
            record_key = str(queue_sheet_row or f"{graphics_request_id}::{index}")
            enrichment = lookup_excerpt_enrichment(quote_text)
            author = excerpt.get("author") or row.get("author") or ""
            title = excerpt.get("poemTitle") or row.get("poemTitle") or "Untitled excerpt"
            book_title = row.get("bookTitle") or ""
            author, title, book_title = apply_excerpt_enrichment(author, title, book_title, enrichment)
            author = author or lookup_author_by_book_title(book_title)
            records.append(
                {
                    **base,
                    "id": record_key,
                    "queueSheetRow": queue_sheet_row,
                    "recordId": record_id,
                    "bookTitle": book_title,
                    "author": author,
                    "title": title,
                    "text": quote_text,
                    "preview": preview_text(quote_text),
                    "notes": excerpt.get("notes") or row.get("notes") or "",
                    "completionCount": excerpt.get("completionCount") or excerpt.get("completedGraphicCount") or base["completionCount"],
                    "assetUrl": excerpt.get("assetUrl") or base["assetUrl"],
                    "completedAt": excerpt.get("completedAt") or base["completedAt"],
                    "requestStatus": excerpt.get("requestStatus") or base["requestStatus"],
                }
            )
        return [record for record in records if not weaver_record_has_existing_graphic(record)]

    quote_text = row.get("quoteText") or ""
    if is_photo_instruction_text(quote_text):
        return []
    record_key = row.get("queueSheetRow") or graphics_request_id or row.get("recordId")
    enrichment = lookup_excerpt_enrichment(quote_text)
    author = row.get("author") or ""
    title = row.get("poemTitle") or "Untitled excerpt"
    book_title = row.get("bookTitle") or ""
    author, title, book_title = apply_excerpt_enrichment(author, title, book_title, enrichment)
    author = author or lookup_author_by_book_title(book_title)
    return [
        {
            **base,
            "id": str(record_key),
            "queueSheetRow": row.get("queueSheetRow"),
            "bookTitle": book_title,
            "author": author,
            "title": title,
            "text": quote_text,
            "preview": preview_text(quote_text),
            "notes": row.get("notes") or "",
        }
    ]


def build_weaver_rework_records(row: dict) -> list[dict]:
    base = {
        "sourceType": "weaver_graphics_requests",
        "sourceLabel": source_label("weaver_graphics_requests"),
        "graphicsRequestId": row.get("graphicsRequestId") or "",
        "recordId": row.get("recordId") or "",
        "bookTitle": row.get("bookTitle") or "",
        "approved": row.get("approved") or "",
        "created": row.get("created") or "",
        "workflowStatus": row.get("workflowStatus") or row.get("requestStatus") or "",
        "requestStatus": row.get("requestStatus") or "",
        "completionCount": row.get("completionCount") or row.get("completedGraphicCount") or row.get("completedGraphicsCount") or 0,
        "assetUrl": row.get("assetUrl") or "",
        "assetPreviewUrl": row.get("assetPreviewUrl") or "",
        "previousAssetUrl": row.get("previousAssetUrl") or row.get("previousGraphicUrl") or "",
        "previousAssetPreviewUrl": row.get("previousAssetPreviewUrl") or row.get("previousPreviewUrl") or "",
        "completedAt": row.get("completedAt") or row.get("latestCompletedAt") or "",
        "source": row.get("source") or "",
        "excerptCount": row.get("excerptCount") or 0,
        "queueRowCount": row.get("queueRowCount") or 0,
        "rejectReason": row.get("rejectReason") or "",
        "metadataIssue": row.get("metadataIssue") or "",
        "aestheticIssue": row.get("aestheticIssue") or "",
        "qcNote": row.get("qcNote") or "",
    }
    records = []
    excerpts = row.get("excerpts") or []
    for index, excerpt in enumerate(excerpts or [{}]):
        quote_text = excerpt.get("quoteText") or row.get("quoteText") or ""
        if is_photo_instruction_text(quote_text):
            continue
        queue_sheet_row = excerpt.get("queueSheetRow") or row.get("queueSheetRow")
        record_key = str(queue_sheet_row or f"{base['graphicsRequestId']}::{index}")
        records.append(
            {
                **base,
                "id": record_key,
                "queueSheetRow": queue_sheet_row,
                "recordId": excerpt.get("recordId") or row.get("recordId") or "",
                "author": excerpt.get("author") or row.get("author") or "",
                "title": excerpt.get("poemTitle") or row.get("poemTitle") or "Untitled excerpt",
                "text": quote_text,
                "preview": preview_text(quote_text),
                "notes": excerpt.get("notes") or row.get("notes") or "",
                "previousAssetUrl": excerpt.get("previousAssetUrl") or excerpt.get("previousGraphicUrl") or base["previousAssetUrl"],
                "previousAssetPreviewUrl": (
                    excerpt.get("previousAssetPreviewUrl")
                    or excerpt.get("previousPreviewUrl")
                    or base["previousAssetPreviewUrl"]
                ),
                "rejectReason": excerpt.get("rejectReason") or base["rejectReason"],
                "metadataIssue": excerpt.get("metadataIssue") or base["metadataIssue"],
                "aestheticIssue": excerpt.get("aestheticIssue") or base["aestheticIssue"],
                "qcNote": excerpt.get("qcNote") or base["qcNote"],
            }
        )
    return records


def positive_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def weaver_row_is_open(row: dict) -> bool:
    status = str(row.get("requestStatus") or row.get("workflowStatus") or "").strip().lower()
    if status and status not in {"open", "rework_requested"}:
        return False
    return not weaver_record_has_existing_graphic(row)


def weaver_record_is_rework(record: dict) -> bool:
    status = " ".join(
        str(record.get(key) or "").strip().lower()
        for key in (
            "requestStatus",
            "workflowStatus",
            "handoffStatus",
            "pigStatus",
            "qcStatus",
            "status",
            "rejectReason",
            "metadataIssue",
            "aestheticIssue",
            "qcNote",
        )
    )
    return "rework" in status or "reject" in status


def weaver_record_has_existing_graphic(record: dict) -> bool:
    count_keys = (
        "completionCount",
        "completedGraphicCount",
        "completedGraphicsCount",
        "graphicMadeCount",
        "qiGraphicMadeCount",
    )
    if any(positive_int(record.get(key)) > 0 for key in count_keys):
        return True

    truthy_keys = (
        "hasCompletedGraphic",
        "hasGraphic",
        "graphicMade",
        "hasQiAsset",
    )
    if any(str(record.get(key) or "").strip().lower() in {"1", "true", "yes", "y"} for key in truthy_keys):
        return True

    text_keys = (
        "assetUrl",
        "assetPreviewUrl",
        "driveLink",
        "fileLink",
        "completedAt",
        "existingGraphicFileName",
        "completedGraphicUrl",
    )
    return any(str(record.get(key) or "").strip() for key in text_keys)


def dedupe_records_by_text_identity(records: list[dict]) -> list[dict]:
    seen: set[str] = set()
    unique_records: list[dict] = []
    for record in records:
        identity = record_text_identity(
            record.get("author", ""),
            record.get("title") or record.get("poemTitle") or "",
            record.get("bookTitle") or record.get("book") or "",
            record.get("text") or record.get("quoteText") or "",
        )
        if identity and identity in seen:
            continue
        if identity:
            seen.add(identity)
        unique_records.append(record)
    return unique_records


def weaver_fifo_sort_key(record: dict) -> tuple:
    row_number = positive_int(record.get("queueSheetRow") or record.get("sourceSheetRow"))
    row_sort = row_number if row_number else 10**12
    created = str(
        record.get("created")
        or record.get("createdAt")
        or record.get("requestedAt")
        or record.get("submittedAt")
        or ""
    ).strip()
    identity = str(
        record.get("graphicsRequestId")
        or record.get("id")
        or record.get("recordId")
        or ""
    ).strip()
    return (row_sort, created or "9999", identity)


def sort_weaver_records_fifo(records: list[dict]) -> list[dict]:
    return sorted(records, key=weaver_fifo_sort_key)


WEAVER_BOOK_CODE_SEARCH_ALIASES = {
    "CLAM": "Coin Laundry at Midnight",
    "GLIT": "good luck in the real world",
}


def search_weaver_graphics_requests(
    query: str,
    limit: int,
    filter_value: str,
    book_title: str = "",
    diagnostics: list[dict] | None = None,
    force_legacy: bool = False,
) -> list[dict]:
    query = WEAVER_BOOK_CODE_SEARCH_ALIASES.get(query.strip().upper(), query)
    rework_only = filter_value in WEAVER_REWORK_FILTERS
    if not force_legacy:
        try:
            ledger_results = search_weaver_graphics_handoff_queue(query, limit, filter_value, book_title, diagnostics)
            if ledger_results:
                if diagnostics is not None:
                    diagnostics.append(
                        {
                            "step": "handoff_queue_process",
                            "status": "ok",
                            "resultCount": len(ledger_results),
                            "returnedCount": min(len(ledger_results), limit),
                        }
                    )
                return ledger_results[:limit]
            if rework_only:
                return []
            if filter_value in WEAVER_NO_LEGACY_FALLBACK_FILTERS:
                return []
        except EmptyHandoffQueueError:
            if not force_legacy:
                raise RuntimeError(
                    "Weaver handoff queue returned no current-title records after retry, so P.I.G. skipped the slow legacy fallback. "
                    "Try Search source again, or add legacy=1 to force the old queue path for debugging."
                )
        except Exception as exc:
            if filter_value in WEAVER_NO_LEGACY_FALLBACK_FILTERS:
                return []
            if not force_legacy:
                raise RuntimeError(
                    "Weaver handoff queue failed, so P.I.G. skipped the legacy fallback during normal queue loading. "
                    "Add legacy=1 to force the old queue path for debugging."
                ) from exc

    filter_value = filter_value or "current_titles"
    legacy_filter = "all" if rework_only else filter_value
    url = f"{weaver_graphics_requests_url()}?filter={legacy_filter}&limit={LEGACY_WEAVER_ROW_CAP}"
    if book_title:
        from urllib.parse import quote_plus
        url += f"&bookTitle={quote_plus(book_title)}"

    legacy_fetch_started = time.monotonic()
    data = fetch_json_via_curl(url)
    all_rows = data.get("requests") or []
    rows = all_rows if rework_only else all_rows[:LEGACY_WEAVER_ROW_CAP]
    if diagnostics is not None:
        diagnostics.append(
            {
                "step": "legacy_queue_fetch",
                "status": "ok",
                "elapsedMs": round((time.monotonic() - legacy_fetch_started) * 1000),
                "rowCount": len(all_rows),
                "processedRowCap": len(rows),
            }
        )
    normalized_query = query.lower().strip()

    legacy_process_started = time.monotonic()
    results = []
    for row in rows:
        if (time.monotonic() - legacy_process_started) * 1000 > LEGACY_WEAVER_PROCESS_MAX_MS:
            if diagnostics is not None:
                diagnostics.append(
                    {
                        "step": "legacy_queue_process_cap",
                        "status": "stopped",
                        "maxMs": LEGACY_WEAVER_PROCESS_MAX_MS,
                        "candidateCount": len(results),
                    }
                )
            break
        if book_title and normalize_key(row.get("bookTitle", "")) != normalize_key(book_title):
            continue
        if rework_only and not weaver_record_is_rework(row):
            continue
        if not weaver_row_is_open(row):
            continue
        haystack = " ".join(
            [
                row.get("author", ""),
                row.get("bookTitle", ""),
                row.get("poemTitle", ""),
                row.get("quoteText", ""),
                row.get("notes", ""),
                row.get("graphicsRequestId", ""),
                " ".join((excerpt.get("quoteText") or "") for excerpt in (row.get("excerpts") or [])),
            ]
        ).lower()
        if normalized_query and normalized_query not in haystack:
            continue
        record_builder = build_weaver_rework_records if rework_only else build_weaver_graphics_request_records
        for record in record_builder(row):
            if rework_only and not weaver_record_is_rework(record):
                continue
            if book_title and normalize_key(record.get("bookTitle", "")) != normalize_key(book_title):
                continue
            results.append(record)
    deduped_results = dedupe_records_by_text_identity(results)
    sorted_results = sort_weaver_records_fifo(deduped_results)[:limit]
    if diagnostics is not None:
        diagnostics.append(
            {
                "step": "legacy_queue_process",
                "status": "ok",
                "elapsedMs": round((time.monotonic() - legacy_process_started) * 1000),
                "candidateCount": len(results),
                "dedupedCount": len(deduped_results),
                "returnedCount": len(sorted_results),
            }
        )
    return sorted_results


def search_weaver_graphics_request_books(filter_value: str) -> list[dict]:
    filter_value = filter_value or "current_titles"
    if filter_value in WEAVER_LEDGER_OWNED_FILTERS:
        from urllib.parse import quote_plus

        try:
            weaver_filter = "rework" if filter_value in WEAVER_REWORK_FILTERS else filter_value
            data = fetch_json_via_curl(f"{weaver_graphics_handoff_books_url()}?filter={quote_plus(weaver_filter)}")
            books = data.get("books") or data.get("records") or data.get("items") or []
            if filter_value == "current_titles":
                # Weaver's book summary can stop at its first raw handoff page,
                # even when later pages contain actionable current titles.
                try:
                    queue_url = f"{weaver_graphics_handoff_base_url()}/queue?filter=current_titles"
                    queue_data, _ = fetch_handoff_queue_pages(queue_url, 5000)
                    known = {normalize_key(book.get("title") or book.get("bookTitle") or "") for book in books}
                    missing: dict[str, dict] = {}
                    for row in queue_data.get("records") or []:
                        if not handoff_row_matches_filter(row, "current_titles"):
                            continue
                        title = str(row.get("bookTitle") or "").strip()
                        key = normalize_key(title)
                        if not key or key in known:
                            continue
                        entry = missing.setdefault(key, {"key": key, "title": title, "count": 0})
                        entry["count"] += 1
                    books = [*books, *missing.values()]
                except Exception:
                    pass  # Keep the book summary available if queue paging fails.
            if books:
                return books
        except Exception:
            pass
        if filter_value in WEAVER_NO_LEGACY_FALLBACK_FILTERS:
            return []
    if filter_value in WEAVER_REWORK_FILTERS:
        data = fetch_json_via_curl(f"{weaver_graphics_requests_url()}?filter=all&limit={LEGACY_WEAVER_ROW_CAP}")
        counts: dict[str, int] = {}
        for row in data.get("requests") or []:
            if not weaver_record_is_rework(row):
                continue
            title = str(row.get("bookTitle") or "").strip()
            if title:
                counts[title] = counts.get(title, 0) + max(1, positive_int(row.get("queueRowCount") or row.get("excerptCount")))
        return [
            {"key": normalize_key(title), "title": title, "count": count}
            for title, count in sorted(counts.items(), key=lambda item: item[0].lower())
        ]
    data = fetch_json_via_curl(f"{weaver_graphics_request_books_url()}?filter={filter_value}")
    return data.get("books") or []


def load_weaver_graphics_request_record(record_id: str, filter_value: str = "all") -> dict:
    if str(record_id).startswith("weaver:"):
        from urllib.parse import quote

        try:
            detail = fetch_json_via_curl(
                f"{weaver_graphics_handoff_base_url()}/{quote(str(record_id), safe='')}"
            )
            full_row = detail.get("record") or {}
            if full_row.get("graphicsRequestId") == record_id:
                return map_graphics_handoff_ledger_row(full_row)
        except Exception:
            pass  # Legacy records still use the queue search below.
    matches = search_weaver_graphics_requests("", 5000, filter_value)
    row = next(
        (
            item
            for item in matches
            if str(item["id"]) == str(record_id)
            or str(item.get("graphicsRequestId") or "") == str(record_id)
            or str(item.get("queueSheetRow") or "") == str(record_id)
        ),
        None,
    )
    if not row:
        raise KeyError(f"Record {record_id} not found in Weaver graphics requests.")
    return row


def load_record(source_type: str, record_id: str) -> dict:
    if source_type in {"excerpt_library", "approved_excerpt_library"}:
        results = search_excerpt_library("", 100000, approved_only=source_type == "approved_excerpt_library")
        for row in results:
            if str(row["id"]) == str(record_id):
                return row
        raise KeyError(f"Record {record_id} not found in {source_type}.")

    if source_type in {"catalog_short_poems", "catalog_full_poems", "catalog_ranked_full_poems"}:
        if source_type == "catalog_full_poems":
            matches = search_catalog_full_poems("", 100000)
        elif source_type == "catalog_ranked_full_poems":
            matches = search_catalog_ranked_full_poems("", 250)
        else:
            matches = search_catalog_short_poems("", 100000)
        row = next((item for item in matches if str(item["id"]) == str(record_id)), None)
        if not row:
            raise KeyError(f"Record {record_id} not found in catalog.")
        return row

    if source_type == "weaver_graphics_requests":
        return load_weaver_graphics_request_record(record_id, "all")

    if source_type in {"poetry_please_ranked_texts", "poetry_please_chapbook_winners"}:
        return load_poetry_please_ranked_text_record(
            record_id, winner_only=source_type == "poetry_please_chapbook_winners",
        )

    raise KeyError(f"Unsupported source type: {source_type}")


def random_excerpt_library_record(approved_only: bool) -> dict:
    if not EXCERPT_RUNTIME_DB.exists():
        raise FileNotFoundError(f"Excerpt runtime DB not found at {EXCERPT_RUNTIME_DB}")

    with open_connection(EXCERPT_RUNTIME_DB) as connection:
        if not QI_STATUS_DB.exists():
            raise FileNotFoundError(f"QI status DB not found at {QI_STATUS_DB}")
        connection.execute("ATTACH DATABASE ? AS qi", (str(QI_STATUS_DB),))
        sql = """
            SELECT
                ee.id,
                ee.author,
                ee.book_title AS bookTitle,
                ee.poem_title AS title,
                ee.excerpt_text AS text,
                ee.excerpt_hash
            FROM excerpt_entries ee
        """
        params: list[object] = []
        if approved_only:
            sql += """
                JOIN qi.excerpt_qi_status qs
                  ON qs.excerpt_hash = ee.excerpt_hash
                WHERE (qs.has_qi_asset = 1 OR qs.qi_approved_count > 0 OR qs.qi_graphic_made_count > 0)
            """
        else:
            sql += """
                WHERE NOT EXISTS (
                    SELECT 1 FROM qi.excerpt_qi_status qs
                    WHERE qs.excerpt_hash = ee.excerpt_hash
                      AND (qs.has_qi_asset = 1 OR qs.qi_approved_count > 0 OR qs.qi_graphic_made_count > 0)
                )
            """
            sql += " AND ee.excerpt_hash NOT IN (" + ",".join("?" for _ in CURRENT_APPROVED_QI_HASHES) + ")"
            params.extend(CURRENT_APPROVED_QI_HASHES)

        sql += """
            AND upper(ltrim(ee.excerpt_text, ' *''"“”‘’«»‹›-')) NOT LIKE 'PHOTO OF%'
            AND upper(ltrim(ee.excerpt_text, ' *''"“”‘’«»‹›-')) NOT LIKE 'WHOLE POEM PHOTO%'
        """

        sql += " ORDER BY RANDOM() LIMIT 1"
        row = connection.execute(sql, params).fetchone()

    if not row:
        raise KeyError("No random excerpt record found.")

    source_type = "approved_excerpt_library" if approved_only else "excerpt_library"
    return {
        "id": row["id"],
        "sourceType": source_type,
        "sourceLabel": source_label(source_type),
        "author": row["author"] or "",
        "bookTitle": row["bookTitle"] or "",
        "title": row["title"] or "Untitled excerpt",
        "text": row["text"] or "",
        "preview": preview_text(row["text"] or ""),
    }


def random_catalog_short_poem() -> dict:
    matches = search_catalog_short_poems("", 100000)
    if not matches:
        raise KeyError("No catalog short poems available.")
    return random.choice(matches)


def random_catalog_full_poem(book_title: str = "", release_catalog: str = "", page_filter: str = "") -> dict:
    matches = search_catalog_full_poems(
        "",
        100000,
        book_title=book_title,
        release_catalog=release_catalog,
        page_filter=page_filter,
    )
    if not matches:
        raise KeyError("No catalog full poems available.")
    return random.choice(matches)


def random_catalog_ranked_full_poem(book_title: str = "", release_catalog: str = "") -> dict:
    matches = search_catalog_ranked_full_poems("", 250, book_title=book_title, release_catalog=release_catalog)
    if not matches:
        raise KeyError("No highly ranked full poems available.")
    return random.choice(matches)


def random_record(source_type: str, filter_value: str = "current_titles", book_title: str = "") -> dict:
    if source_type == "excerpt_library":
        return random_excerpt_library_record(approved_only=False)
    if source_type == "approved_excerpt_library":
        return random_excerpt_library_record(approved_only=True)
    if source_type == "catalog_short_poems":
        return random_catalog_short_poem()
    if source_type == "catalog_full_poems":
        return random_catalog_full_poem(book_title=book_title, page_filter=filter_value)
    if source_type == "catalog_ranked_full_poems":
        return random_catalog_ranked_full_poem(book_title=book_title, release_catalog=filter_value)
    if source_type == "weaver_graphics_requests":
        matches = search_weaver_graphics_requests("", 5000, filter_value, book_title)
        if not matches:
            raise KeyError("No Weaver graphics requests available.")
        return random.choice(matches)
    if source_type == "poetry_please_ranked_texts":
        matches = search_poetry_please_ranked_texts("", 200, book_title=book_title)
        if not matches:
            raise KeyError("No Poetry Please ranked texts available.")
        return random.choice(matches)
    if source_type == "poetry_please_chapbook_winners":
        unrated_only = filter_value == "unrated"
        matches = search_poetry_please_ranked_texts(
            "", 200, min_score=0 if unrated_only else 1,
            min_votes=0 if unrated_only else 1, types="EXC" if unrated_only else "EXC,FP",
            winner_only=True, without_graphics=True, unrated_only=unrated_only,
        )
        if not matches:
            view_label = "unrated excerpts" if unrated_only else "ranked poems or excerpts"
            raise KeyError(f"No chapbook winner {view_label} without graphics are available.")
        return random.choice(matches)
    if source_type == "any":
        candidates = []
        for candidate_source in (
            "weaver_graphics_requests",
            "poetry_please_ranked_texts",
            "approved_excerpt_library",
            "catalog_short_poems",
            "catalog_ranked_full_poems",
            "catalog_full_poems",
            "excerpt_library",
        ):
            try:
                candidates.append(random_record(candidate_source))
            except Exception:
                continue
        if not candidates:
            raise KeyError("No random records available from any configured source.")
        return random.choice(candidates)
    raise KeyError(f"Unsupported source type: {source_type}")


def image_size_label(width: int, height: int) -> str:
    if width == height:
        return "1024x1024"
    if height > width:
        return "1024x1536"
    return "1536x1024"


def generate_background(prompt: str, model: str, width: int, height: int) -> str:
    final_prompt = (
        "Create a background-only image for a typography poster. "
        "Do not include any letters, words, logos, signatures, captions, or typographic marks. "
        "Leave enough visual calm for overlaid poem text to remain legible. "
        f"Prompt: {prompt}"
    )

    if model == "bria-fibo-lite":
        return generate_bria_background(final_prompt, width, height)

    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY is not set. Export it before starting the server.")

    payload = {
        "model": model,
        "prompt": final_prompt,
        "size": image_size_label(width, height),
    }

    result = subprocess.run(
        [
            "curl",
            "-sS",
            "https://api.openai.com/v1/images/generations",
            "-H",
            f"Authorization: Bearer {api_key}",
            "-H",
            "Content-Type: application/json",
            "-d",
            json.dumps(payload),
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )

    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "curl failed while generating the background.")

    data = json.loads(result.stdout)

    if "error" in data:
        message = data["error"].get("message") if isinstance(data["error"], dict) else str(data["error"])
        raise RuntimeError(message or "The image generation API returned an error.")

    image_items = data.get("data") or []
    if not image_items:
        raise RuntimeError("No image was returned by the image generation API.")

    b64_json = image_items[0].get("b64_json")
    if not b64_json:
        raise RuntimeError("The image response did not include base64 image data.")

    return f"data:image/png;base64,{b64_json}"


def generate_bria_background(prompt: str, width: int, height: int) -> str:
    api_token = os.environ.get("BRIA_API_TOKEN", "").strip()
    if not api_token:
        raise RuntimeError("Bria is not configured. Set BRIA_API_TOKEN on the server.")
    if width <= 0 or height <= 0:
        raise ValueError("Image dimensions must be positive.")

    ratios = ((1, 1), (2, 3), (3, 2), (3, 4), (4, 3), (4, 5), (5, 4), (9, 16), (16, 9))
    numerator, denominator = min(ratios, key=lambda ratio: abs(width / height - ratio[0] / ratio[1]))
    payload = {
        "prompt": prompt,
        "aspect_ratio": f"{numerator}:{denominator}",
        "sync": True,
        "output_type": "png",
    }
    request = urllib_request.Request(
        "https://engine.prod.bria-api.com/v2/image/generate/lite",
        data=json.dumps(payload).encode("utf-8"),
        headers={"api_token": api_token, "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib_request.urlopen(request, timeout=120) as response:
            result = json.load(response)
    except urllib_error.HTTPError as exc:
        try:
            detail = json.load(exc).get("error")
        except (ValueError, AttributeError):
            detail = None
        raise RuntimeError(f"Bria generation failed ({exc.code}): {detail or exc.reason}") from exc

    image_url = (result.get("result") or {}).get("image_url", "")
    if urlparse(image_url).scheme != "https":
        raise RuntimeError("Bria did not return a secure image URL.")
    with urllib_request.urlopen(image_url, timeout=30) as response:
        image_bytes = response.read(15_000_001)
    if not image_bytes or len(image_bytes) > 15_000_000:
        raise RuntimeError("Bria returned an empty or oversized image.")
    return f"data:image/png;base64,{base64.b64encode(image_bytes).decode('ascii')}"


def default_openai_image_model() -> str:
    return os.environ.get("OPENAI_IMAGE_MODEL", "gpt-image-2-2026-04-21").strip() or "gpt-image-2-2026-04-21"


def is_drive_folder_url(value: object) -> bool:
    text = str(value or "")
    return bool(re.search(r"drive\.google\.com/drive/folders/", text, re.IGNORECASE) or re.search(r"/folders/", text, re.IGNORECASE))


def extract_drive_file_id_from_url(value: object) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    match = re.search(r"/file/d/([^/?#]+)", text, re.IGNORECASE)
    if match:
        return unquote(match.group(1))
    try:
        parsed = urlparse(text)
        return parse_qs(parsed.query).get("id", [""])[0].strip()
    except Exception:
        match = re.search(r"[?&]id=([^&#]+)", text, re.IGNORECASE)
        return unquote(match.group(1)) if match else ""


def normalize_completion_asset_links(completion: dict) -> dict:
    if not isinstance(completion, dict):
        raise ValueError("Each completion must be an object.")

    clean = dict(completion)
    asset_url = str(clean.get("assetUrl", "")).strip()
    asset_preview_url = str(clean.get("assetPreviewUrl", "")).strip()

    if not asset_url:
        raise ValueError("Completion assetUrl is required.")
    if is_drive_folder_url(asset_url) or is_drive_folder_url(asset_preview_url):
        raise ValueError("Completion assetUrl/assetPreviewUrl must point to the specific Drive image file, not a Drive folder.")

    asset_file_id = str(
        clean.get("assetFileId")
        or clean.get("driveFileId")
        or clean.get("fileId")
        or extract_drive_file_id_from_url(asset_url)
        or extract_drive_file_id_from_url(asset_preview_url)
        or ""
    ).strip()
    if not asset_preview_url and asset_file_id:
        asset_preview_url = f"https://drive.google.com/thumbnail?id={quote(asset_file_id)}&sz=w1600"
    if not asset_preview_url:
        raise ValueError("Completion assetPreviewUrl is required so Weaver can preview the returned image.")

    clean["assetUrl"] = asset_url
    clean["assetPreviewUrl"] = asset_preview_url
    if asset_file_id:
        clean["assetFileId"] = asset_file_id
        clean["driveFileId"] = asset_file_id
    asset_created_time = str(clean.get("assetCreatedTime") or clean.get("createdTime") or "").strip()
    if asset_created_time:
        clean["assetCreatedTime"] = asset_created_time
    return clean


def post_completed_graphics_to_weaver(completions: list[dict]) -> dict:
    if not completions:
        raise ValueError("At least one completion is required.")

    payload = {"completions": [normalize_completion_asset_links(completion) for completion in completions]}
    result = subprocess.run(
        [
            "curl",
            "-sS",
            weaver_completed_graphics_url(),
            "-H",
            "Content-Type: application/json",
            "-d",
            json.dumps(payload),
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )

    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "curl failed while posting completed graphics to Weaver.")

    if not result.stdout.strip():
        return {"ok": True}

    data = json.loads(result.stdout)
    if isinstance(data, dict) and "error" in data:
        message = data["error"].get("message") if isinstance(data["error"], dict) else str(data["error"])
        raise RuntimeError(message or "Weaver returned an error while accepting the completion payload.")
    return data if isinstance(data, dict) else {"ok": True, "response": data}


class ApiHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(APP_ROOT), **kwargs)

    def end_headers(self) -> None:
        path = urlparse(self.path).path
        if path == "/" or Path(path).suffix.lower() in {".html", ".js", ".css"}:
            self.send_header("Cache-Control", "no-store, max-age=0")
        super().end_headers()

    def send_json(self, payload: dict, status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)

        if parsed.path == "/api/health":
            self.send_json(
                {
                    "ok": True,
                    "service": "pig",
                    "weaverLedgerUrl": weaver_graphics_handoff_base_url(),
                    "weaverQcSubmissionUrl": weaver_completed_graphics_url(),
                    "legacyWeaverQueueUrl": weaver_graphics_requests_url(),
                    "sourceAvailability": source_availability(),
                }
            )
            return

        if parsed.path == "/api/app-config":
            self.send_json(
                {
                    "ok": True,
                    "defaultSource": "weaver_graphics_requests",
                    "weaverLedgerUrl": weaver_graphics_handoff_base_url(),
                    "sourceAvailability": source_availability(),
                }
            )
            return

        if parsed.path == "/api/social-media/lookup":
            params = parse_qs(parsed.query)
            author = params.get("author", [""])[0].strip()
            try:
                record = lookup_artist_handle_record(author)
            except Exception as exc:
                self.send_json(
                    {
                        "record": None,
                        "source": "Artist Handle Primary",
                        "warning": f"Social media sheet lookup is temporarily unavailable: {exc}",
                    }
                )
                return
            self.send_json({"record": record, "source": "Artist Handle Primary"})
            return

        if parsed.path == "/api/drive-config":
            client_id = os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "").strip()
            api_key = os.environ.get("GOOGLE_API_KEY", "").strip()
            app_id = os.environ.get("GOOGLE_APP_ID", "").strip()
            default_folder_id = default_drive_folder_id()
            default_folder_name = default_drive_folder_name()
            editable_folder_id = editable_projects_folder_id()
            editable_folder_name = editable_projects_folder_name()
            self.send_json(
                {
                    "enabled": bool(client_id and api_key),
                    "serverUploadEnabled": server_drive_upload_enabled(),
                    "editableProjectStorageEnabled": bool(editable_folder_id),
                    "clientId": client_id,
                    "apiKey": api_key,
                    "appId": app_id,
                    "defaultFolder": {
                        "id": default_folder_id,
                        "name": default_folder_name or "Default dev folder",
                    }
                    if default_folder_id
                    else None,
                    "editableProjectsFolder": {
                        "id": editable_folder_id,
                        "name": editable_folder_name or "P.I.G. editable projects",
                    }
                    if editable_folder_id
                    else None,
                }
            )
            return

        if parsed.path.startswith("/api/editable-projects/"):
            project_or_file_id = unquote(parsed.path.removeprefix("/api/editable-projects/")).strip()
            try:
                result = load_editable_project_from_drive(project_or_file_id)
            except Exception as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return

            self.send_json({"ok": True, **result})
            return

        if parsed.path == "/api/book-specific-templates":
            try:
                templates = list_book_specific_templates()
            except Exception as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.BAD_GATEWAY)
                return
            self.send_json({"ok": True, "templates": templates})
            return

        if parsed.path == "/api/studio-layouts":
            try:
                _file_id, index = load_studio_layout_index()
            except Exception as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.BAD_GATEWAY)
                return
            self.send_json({"ok": True, "layouts": index["layouts"]})
            return

        if parsed.path == "/api/studio-variants":
            try:
                variants = list_studio_variants()
            except Exception as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.BAD_GATEWAY)
                return
            self.send_json({"ok": True, "variants": variants})
            return

        if parsed.path.startswith("/api/studio-variants/") and parsed.path.endswith("/background"):
            variant_id = unquote(parsed.path.removeprefix("/api/studio-variants/").removesuffix("/background")).strip("/")
            try:
                mime_type, content = load_studio_variant_background(variant_id)
            except Exception as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self.send_json({"ok": True, "imageDataUrl": f"data:{mime_type};base64,{base64.b64encode(content).decode('ascii')}"})
            return

        if parsed.path == "/api/contest-templates":
            try:
                templates = list_contest_templates()
            except Exception as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.BAD_GATEWAY)
                return
            self.send_json({"ok": True, "templates": templates})
            return

        if parsed.path.startswith("/api/contest-templates/") and parsed.path.endswith("/background"):
            template_id = unquote(parsed.path.removeprefix("/api/contest-templates/").removesuffix("/background")).strip("/")
            try:
                mime_type, content = load_contest_template_background(template_id)
            except Exception as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self.send_json({"ok": True, "imageDataUrl": f"data:{mime_type};base64,{base64.b64encode(content).decode('ascii')}"})
            return

        if parsed.path.startswith("/api/book-specific-templates/") and parsed.path.endswith("/background"):
            template_id = unquote(parsed.path.removeprefix("/api/book-specific-templates/").removesuffix("/background")).strip("/")
            try:
                mime_type, content = load_book_specific_template_background(template_id)
            except Exception as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self.send_json({
                "ok": True,
                "imageDataUrl": f"data:{mime_type};base64,{base64.b64encode(content).decode('ascii')}",
            })
            return

        if parsed.path.startswith("/api/book-specific-templates/") and parsed.path.endswith("/cover"):
            template_id = unquote(parsed.path.removeprefix("/api/book-specific-templates/").removesuffix("/cover")).strip("/")
            try:
                mime_type, content = load_book_specific_template_cover(template_id)
            except Exception as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self.send_json({"ok": True, "imageDataUrl": f"data:{mime_type};base64,{base64.b64encode(content).decode('ascii')}"})
            return

        if parsed.path == "/api/search":
            params = parse_qs(parsed.query)
            source_type = params.get("source", ["excerpt_library"])[0]
            query = params.get("q", [""])[0].strip()
            limit = max(1, min(int(params.get("limit", ["12"])[0]), 50))
            filter_value = params.get("filter", ["current_titles"])[0]
            book_title = params.get("bookTitle", [""])[0].strip()
            debug_enabled = params.get("debug", [""])[0].strip().lower() in {"1", "true", "yes"}
            force_legacy = (
                params.get("legacy", [""])[0].strip().lower() in {"1", "true", "yes"}
                or params.get("forceLegacy", [""])[0].strip().lower() in {"1", "true", "yes"}
            )
            diagnostics: list[dict] | None = [] if debug_enabled else None

            try:
                if source_type == "excerpt_library":
                    results = search_excerpt_library(query, limit, approved_only=False)
                elif source_type == "approved_excerpt_library":
                    results = search_excerpt_library(query, limit, approved_only=True)
                elif source_type == "weaver_graphics_requests":
                    results = search_weaver_graphics_requests(
                        query,
                        limit,
                        filter_value,
                        book_title,
                        diagnostics,
                        force_legacy,
                    )
                elif source_type == "poetry_please_ranked_texts":
                    results = search_poetry_please_ranked_texts(query, limit, book_title=book_title)
                elif source_type == "poetry_please_chapbook_winners":
                    unrated_only = filter_value == "unrated"
                    results = search_poetry_please_ranked_texts(
                        query, limit, min_score=0 if unrated_only else 1,
                        min_votes=0 if unrated_only else 1, types="EXC" if unrated_only else "EXC,FP",
                        winner_only=True, without_graphics=True, unrated_only=unrated_only,
                    )
                elif source_type == "catalog_short_poems":
                    results = search_catalog_short_poems(query, limit)
                elif source_type == "catalog_full_poems":
                    page_filter = params.get("pageFilter", [""])[0].strip()
                    release_catalog = params.get("catalog", [""])[0].strip()
                    results = search_catalog_full_poems(
                        query,
                        limit,
                        book_title=book_title,
                        release_catalog=release_catalog,
                        page_filter=page_filter,
                    )
                elif source_type == "catalog_ranked_full_poems":
                    results = search_catalog_ranked_full_poems(query, limit, book_title=book_title, release_catalog=filter_value)
                else:
                    raise KeyError(f"Unsupported source type: {source_type}")
            except Exception as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return

            payload = {"results": results}
            if diagnostics is not None:
                payload["debug"] = diagnostics
            self.send_json(payload)
            return

        if parsed.path == "/api/weaver/graphics-request-books":
            params = parse_qs(parsed.query)
            filter_value = params.get("filter", ["current_titles"])[0]

            try:
                books = search_weaver_graphics_request_books(filter_value)
            except Exception as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return

            self.send_json({"books": books})
            return

        if parsed.path == "/api/catalog/full-poem-filters":
            params = parse_qs(parsed.query)
            page_filter = params.get("pageFilter", [""])[0].strip()
            release_catalog = params.get("catalog", [""])[0].strip()
            source_type = params.get("source", ["catalog_full_poems"])[0].strip()
            try:
                filters = (
                    search_catalog_ranked_full_poem_filters("")
                    if source_type == "catalog_ranked_full_poems"
                    else search_catalog_full_poem_filters(page_filter, release_catalog)
                )
            except Exception as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return

            self.send_json(filters)
            return

        if parsed.path == "/api/poetry-please/ranked-text-books":
            try:
                books = search_poetry_please_ranked_text_books()
            except Exception as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return

            self.send_json({"books": books})
            return

        if parsed.path == "/api/record":
            params = parse_qs(parsed.query)
            source_type = params.get("source", [""])[0]
            record_id = params.get("id", [""])[0]

            try:
                record = load_record(source_type, record_id)
            except Exception as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return

            self.send_json({"record": record})
            return

        if parsed.path == "/api/random":
            params = parse_qs(parsed.query)
            source_type = params.get("source", ["any"])[0]
            filter_value = params.get("filter", ["current_titles"])[0]
            if source_type == "catalog_full_poems":
                filter_value = params.get("pageFilter", [""])[0].strip()
                release_catalog = params.get("catalog", [""])[0].strip()
            else:
                release_catalog = ""
            book_title = params.get("bookTitle", [""])[0].strip()

            try:
                if source_type == "catalog_full_poems":
                    record = random_catalog_full_poem(
                        book_title=book_title,
                        release_catalog=release_catalog,
                        page_filter=filter_value,
                    )
                else:
                    record = random_record(source_type, filter_value, book_title)
            except Exception as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return

            self.send_json({"record": record})
            return

        super().do_GET()

    def do_POST(self) -> None:
        parsed = urlparse(self.path)

        if parsed.path == "/api/studio-variants":
            content_length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(content_length)
            try:
                editor_email = require_book_specific_template_editor(self.headers)
                variant = save_studio_variant(json.loads(raw_body.decode("utf-8") or "{}"), editor_email)
            except PermissionError as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.UNAUTHORIZED)
                return
            except Exception as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self.send_json({"ok": True, "variant": variant})
            return

        if parsed.path.startswith("/api/studio-layouts/"):
            key = unquote(parsed.path.removeprefix("/api/studio-layouts/")).strip("/")
            content_length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(content_length)
            try:
                editor_email = require_book_specific_template_editor(self.headers)
                payload = json.loads(raw_body.decode("utf-8") or "{}")
                layout = save_studio_layout(key, payload, editor_email)
            except PermissionError as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.UNAUTHORIZED)
                return
            except Exception as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self.send_json({"ok": True, "layout": layout})
            return

        if parsed.path.startswith("/api/weaver/graphics-handoff/"):
            content_length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(content_length)

            try:
                payload = json.loads(raw_body.decode("utf-8") or "{}")
                path_parts = parsed.path.removeprefix("/api/weaver/graphics-handoff/").split("/")
                graphics_request_id = unquote(path_parts[0]) if path_parts else ""
                if len(path_parts) == 2 and path_parts[1] == "claim":
                    result = claim_graphics_handoff_request(graphics_request_id)
                else:
                    result = patch_graphics_handoff_request(graphics_request_id, payload)
            except Exception as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return

            self.send_json({"ok": True, "result": result})
            return

        if parsed.path == "/api/weaver/completed-graphics":
            content_length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(content_length)

            try:
                payload = json.loads(raw_body.decode("utf-8"))
                completions = payload.get("completions")
                if not isinstance(completions, list):
                    raise ValueError("Payload must include a completions array.")
                result = post_completed_graphics_to_weaver(completions)
            except Exception as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return

            self.send_json({"ok": True, "result": result})
            return

        if parsed.path == "/api/drive/upload-generated-image":
            content_length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(content_length)

            try:
                payload = json.loads(raw_body.decode("utf-8"))
                folder_id = str(payload.get("folderId", "")).strip() or default_drive_folder_id()
                file_name = str(payload.get("fileName", "")).strip()
                image_data_url = str(payload.get("imageDataUrl", "")).strip()

                if not folder_id:
                    raise ValueError("A Drive folder is required.")
                if not file_name:
                    raise ValueError("A file name is required.")
                if not image_data_url:
                    raise ValueError("An image payload is required.")

                result = upload_image_to_drive(folder_id, file_name, image_data_url)
            except ValueError as exc:
                self.send_json({"error": str(exc), "phase": "validate_drive_upload"}, HTTPStatus.BAD_REQUEST)
                return
            except Exception as exc:
                self.send_json(
                    {"error": str(exc), "phase": "upload_png_to_drive"},
                    HTTPStatus.BAD_GATEWAY,
                )
                return

            self.send_json({"ok": True, "upload": result})
            return

        if parsed.path == "/api/book-specific-templates":
            content_length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(content_length)
            try:
                editor_email = require_book_specific_template_editor(self.headers)
                payload = json.loads(raw_body.decode("utf-8") or "{}")
                template = save_book_specific_template(payload, editor_email)
            except PermissionError as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.UNAUTHORIZED)
                return
            except Exception as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self.send_json({"ok": True, "template": template})
            return

        if parsed.path == "/api/contest-templates":
            content_length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(content_length)
            try:
                editor_email = require_book_specific_template_editor(self.headers)
                payload = json.loads(raw_body.decode("utf-8") or "{}")
                template = save_contest_template(payload, editor_email)
            except PermissionError as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.UNAUTHORIZED)
                return
            except Exception as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self.send_json({"ok": True, "template": template})
            return

        if parsed.path == "/api/drive/upload-editable-project-sidecar":
            content_length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(content_length)

            try:
                payload = json.loads(raw_body.decode("utf-8"))
                folder_id = str(payload.get("folderId", "")).strip() or default_drive_folder_id()
                file_name = str(payload.get("fileName", "")).strip()
                project = payload.get("project")
                result = upload_editable_project_sidecar(folder_id, file_name, project)
            except ValueError as exc:
                self.send_json({"error": str(exc), "phase": "validate_editable_sidecar"}, HTTPStatus.BAD_REQUEST)
                return
            except Exception as exc:
                self.send_json(
                    {"error": str(exc), "phase": "upload_editable_sidecar_to_drive"},
                    HTTPStatus.BAD_GATEWAY,
                )
                return

            self.send_json({"ok": True, "project": result})
            return

        if parsed.path == "/api/editable-projects":
            content_length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(content_length)

            try:
                payload = json.loads(raw_body.decode("utf-8"))
                project = payload.get("project")
                if not isinstance(project, dict):
                    raise ValueError("Payload must include a project object.")
                result = upload_editable_project_to_drive(project, force_create=bool(payload.get("forceCreate")))
            except Exception as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return

            self.send_json({"ok": True, "project": result})
            return

        if parsed.path != "/api/generate-background":
            self.send_error(HTTPStatus.NOT_FOUND)
            return

        content_length = int(self.headers.get("Content-Length", "0"))
        raw_body = self.rfile.read(content_length)

        try:
            payload = json.loads(raw_body.decode("utf-8"))
            prompt = str(payload.get("prompt", "")).strip()
            model = str(payload.get("model", default_openai_image_model())).strip() or default_openai_image_model()
            width = int(payload.get("width", 1080))
            height = int(payload.get("height", 1350))

            if not prompt:
                raise ValueError("Prompt is required.")

            image_data_url = generate_background(prompt, model, width, height)
        except Exception as exc:
            self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return

        self.send_json({"imageDataUrl": image_data_url})

    def do_PATCH(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/studio-variants/"):
            content_length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(content_length)
            variant_id = unquote(parsed.path.removeprefix("/api/studio-variants/")).strip("/")
            try:
                editor_email = require_book_specific_template_editor(self.headers)
                variant = save_studio_variant(json.loads(raw_body.decode("utf-8") or "{}"), editor_email, variant_id)
            except PermissionError as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.UNAUTHORIZED)
                return
            except Exception as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self.send_json({"ok": True, "variant": variant})
            return
        if parsed.path.startswith("/api/book-specific-templates/"):
            content_length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(content_length)
            template_id = unquote(parsed.path.removeprefix("/api/book-specific-templates/")).strip("/")
            try:
                editor_email = require_book_specific_template_editor(self.headers)
                payload = json.loads(raw_body.decode("utf-8") or "{}")
                template = update_book_specific_template(template_id, payload, editor_email)
            except PermissionError as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.UNAUTHORIZED)
                return
            except Exception as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self.send_json({"ok": True, "template": template})
            return
        self.send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Serve the poem image generator app and local data APIs.")
    port_default = int(os.environ.get("PORT", "8123"))
    host_default = os.environ.get("HOST", "0.0.0.0" if "PORT" in os.environ else "127.0.0.1")
    parser.add_argument("--host", default=host_default)
    parser.add_argument("--port", type=int, default=port_default)
    return parser.parse_args()


def main() -> int:
    load_dotenv()
    args = parse_args()
    server = ThreadingHTTPServer((args.host, args.port), ApiHandler)
    print(f"Serving poem image generator at http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
