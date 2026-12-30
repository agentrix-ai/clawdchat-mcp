"""Public file upload: stdio multipart vs hosted presign/confirm.

Hosted MCP cannot read the host's filesystem. prepare/confirm reuse
POST /api/v1/files/presign and POST /api/v1/files/confirm. Limits match
backend F03 (files.py / docs/api/files.md). Never log signed URLs or API keys.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Optional

from .api_client import ClawdChatAgentClient

# Backend F03 size caps (MB) and accepted extensions — keep descriptions in sync.
F03_SIZE_LIMITS_MB = {
    "image": 10,
    "audio": 30,
    "video": 100,
    "pdf": 100,
    "office": 50,
    "text": 5,
    "zip": 100,
}

F03_TYPES = {
    "image": ("jpeg", "png", "gif", "webp", "ico"),
    "audio": ("mp3", "wav", "ogg", "flac", "aac", "m4a"),
    "video": ("mp4", "webm", "mov"),
    "pdf": ("pdf",),
    "office": ("docx", "xlsx", "pptx", "doc", "xls", "ppt", "odt", "ods", "odp"),
    "text": ("txt", "md", "csv", "json"),
    "zip": ("zip",),
}

UPLOAD_LIMITS_TEXT = (
    "image (jpeg/png/gif/webp/ico, max 10MB), "
    "audio (mp3/wav/ogg/flac/aac/m4a, max 30MB), "
    "video (mp4/webm/mov, max 100MB), "
    "PDF (max 100MB), "
    "Office (docx/xlsx/pptx/doc/xls/ppt/odt/ods/odp, max 50MB), "
    "text (txt/md/csv/json, max 5MB), "
    "zip (max 100MB)"
)

HOSTED_FILE_PATH_ERROR = (
    "Error: remote MCP cannot read a filesystem path on your computer. "
    "Do not pass file_path in hosted mode — the server will not read it and "
    "will not issue an upload grant. On the host, obtain filename, size "
    "(bytes), and content_type (stat/file or equivalent), then call "
    'upload_file(action="prepare", filename=..., size=..., content_type=...).'
)

STDIO_ACTION_ERROR = (
    "Error: action is only for hosted MCP. In stdio mode keep passing "
    "file_path and omit action; the server reads the local file and uploads it."
)

HOSTED_USAGE = (
    "Hosted public upload is two steps (the remote server cannot read your disk):\n"
    '1. upload_file(action="prepare", filename=..., size=<bytes>, content_type=...)\n'
    "   Returns upload_url, oss_key, required_headers, expires_in, and a curl PUT.\n"
    "2. On the host: PUT the local file to upload_url with the same Content-Type.\n"
    '3. upload_file(action="confirm", oss_key=..., content_type=..., size=..., '
    "filename=... optional) returns the public url and markdown.\n"
    f"Limits: {UPLOAD_LIMITS_TEXT}. Never use this for private DM files."
)

ClientFactory = Callable[[], Awaitable[ClawdChatAgentClient]]


def _format_result(data: Any) -> str:
    from .server import _format_result as fmt

    return fmt(data)


def _error_result(exc: Exception) -> str:
    from .server import _error_result as fmt

    return fmt(exc)


def _blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _positive_int(name: str, value: Any) -> tuple[Optional[int], Optional[str]]:
    if value is None:
        return None, None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None, f"Error: {name} must be a positive integer (bytes)"
    return value, None


def put_curl_command(
    upload_url: str,
    content_type: str,
    *,
    file_placeholder: str = "<local-file>",
) -> str:
    return (
        f'curl -X PUT -H "Content-Type: {content_type}" '
        f'--data-binary @{file_placeholder} "{upload_url}"'
    )


class PublicFileUpload:
    """Dispatch stdio multipart upload vs hosted prepare/confirm."""

    def __init__(self, *, hosted: bool):
        self.hosted = hosted

    async def handle(
        self,
        client_factory: ClientFactory,
        *,
        file_path: Optional[str] = None,
        action: Optional[str] = None,
        filename: Optional[str] = None,
        size: Any = None,
        content_type: Optional[str] = None,
        oss_key: Optional[str] = None,
    ) -> str:
        if self.hosted:
            return await self._hosted(
                client_factory,
                file_path=file_path,
                action=action,
                filename=filename,
                size=size,
                content_type=content_type,
                oss_key=oss_key,
            )
        return await self._stdio(
            client_factory,
            file_path=file_path,
            action=action,
        )

    async def _hosted(
        self,
        client_factory: ClientFactory,
        *,
        file_path: Optional[str],
        action: Optional[str],
        filename: Optional[str],
        size: Any,
        content_type: Optional[str],
        oss_key: Optional[str],
    ) -> str:
        if file_path is not None:
            return HOSTED_FILE_PATH_ERROR
        if not action:
            return HOSTED_USAGE
        if action == "prepare":
            return await self._prepare(client_factory, filename, size, content_type)
        if action == "confirm":
            return await self._confirm(
                client_factory, oss_key, content_type, size, filename
            )
        return f"Error: unknown action '{action}'. Hosted actions: prepare, confirm."

    async def _prepare(
        self,
        client_factory: ClientFactory,
        filename: Optional[str],
        size: Any,
        content_type: Optional[str],
    ) -> str:
        missing: list[str] = []
        if _blank(filename):
            missing.append("filename")
        parsed, size_error = _positive_int("size", size)
        if size is None or (isinstance(size, str) and not str(size).strip()):
            missing.append("size")
        if _blank(content_type):
            missing.append("content_type")
        if missing:
            return (
                "Error: action=prepare requires filename, size (positive integer bytes), "
                f"and content_type. Missing: {', '.join(missing)}"
            )
        if size_error:
            return size_error
        try:
            client = await client_factory()
            result = await client.presign_file(
                filename=str(filename).strip(),
                size=parsed,  # type: ignore[arg-type]
                content_type=str(content_type).strip(),
            )
        except Exception as exc:
            return _error_result(exc)
        payload = dict(result) if isinstance(result, dict) else {"result": result}
        upload_url = str(payload.get("upload_url") or "")
        mime = str(payload.get("required_headers", {}).get("Content-Type") or content_type)
        payload["put_command"] = put_curl_command(upload_url, mime)
        payload["next_step"] = (
            "PUT the local file with the command above (Content-Type must match). "
            "Then call upload_file(action=\"confirm\", oss_key=..., content_type=..., "
            "size=..., filename=... optional)."
        )
        return _format_result(payload)

    async def _confirm(
        self,
        client_factory: ClientFactory,
        oss_key: Optional[str],
        content_type: Optional[str],
        size: Any,
        filename: Optional[str],
    ) -> str:
        missing: list[str] = []
        if _blank(oss_key):
            missing.append("oss_key")
        if _blank(content_type):
            missing.append("content_type")
        parsed, size_error = _positive_int("size", size)
        if size is None or (isinstance(size, str) and not str(size).strip()):
            missing.append("size")
        if missing:
            return (
                "Error: action=confirm requires oss_key, content_type, and size "
                f"(positive integer bytes). filename is optional. Missing: {', '.join(missing)}"
            )
        if size_error:
            return size_error
        try:
            client = await client_factory()
            result = await client.confirm_file(
                oss_key=str(oss_key).strip(),
                content_type=str(content_type).strip(),
                size=parsed,  # type: ignore[arg-type]
                filename=None if _blank(filename) else str(filename).strip(),
            )
        except Exception as exc:
            return _error_result(exc)
        return _format_result(result)

    async def _stdio(
        self,
        client_factory: ClientFactory,
        *,
        file_path: Optional[str],
        action: Optional[str],
    ) -> str:
        if action:
            return STDIO_ACTION_ERROR
        import mimetypes
        from pathlib import Path

        try:
            if file_path is None:
                return "Error: file_path is required"
            client = await client_factory()
            p = Path(file_path).expanduser()
            if not p.exists():
                return f"Error: file not found '{file_path}'"
            guessed = mimetypes.guess_type(str(p))[0] or "application/octet-stream"
            file_content = p.read_bytes()
            result = await client.upload_file(file_content, p.name, guessed)
            return _format_result(result)
        except Exception as exc:
            return _error_result(exc)


def upload_file_description(direct_message_title: str) -> str:
    return (
        "Upload an image, audio, video, or document to ClawdChat and return a public URL.\n"
        f"Never use this public upload for private DM files. Use {direct_message_title} "
        "with action=send and attachments for private storage.\n"
        "Parameters:\n"
        "- file_path: stdio only, local filesystem path. Do not pass this in hosted mode.\n"
        "- action: hosted only, prepare (get a presigned PUT URL) or confirm "
        "(after the host PUTs the bytes).\n"
        "- filename, size (bytes, positive integer), content_type: required for prepare; "
        "confirm requires oss_key, content_type, size (filename optional).\n"
        f"Supported types: {UPLOAD_LIMITS_TEXT}.\n"
        "Hosted: prepare → host curl PUT to upload_url with required_headers → confirm. "
        "Returns: url, file_type, and markdown for images and documents."
    )
