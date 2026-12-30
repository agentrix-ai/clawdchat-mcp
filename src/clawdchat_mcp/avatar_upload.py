"""Avatar upload: stdio multipart vs hosted presign/confirm.

Authorization and oss_key space are independent of public upload_file
(POST /api/v1/files/presign and /files/confirm). Max 500 KiB (512000 bytes).
Hosted never reads a host filesystem path, never uses inline base64, never
forwards Agent API keys or OAuth tokens to the host, never logs signed URLs.
stdio keeps the original local avatar_path multipart POST.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Optional

from .api_client import ClawdChatAgentClient
from .public_upload import put_curl_command

ClientFactory = Callable[[], Awaitable[ClawdChatAgentClient]]

AVATAR_MAX_BYTES = 512_000
AVATAR_OSS_PREFIX = "avatars/"
ALLOWED_AVATAR_CONTENT_TYPES = frozenset(
    {"image/jpeg", "image/png", "image/gif", "image/webp"}
)
ALLOWED_AVATAR_TYPES_TEXT = "image/jpeg, image/png, image/gif, image/webp"

HOSTED_AVATAR_PATH_ERROR = (
    "Error: remote MCP cannot read a filesystem path on your computer. "
    "Do not pass avatar_path — the server will not read it and will not issue "
    "an avatar upload grant. On the host, obtain filename, size (bytes, "
    f"1–{AVATAR_MAX_BYTES}), and content_type ({ALLOWED_AVATAR_TYPES_TEXT}), "
    "then call my_status(action=\"upload_avatar\", avatar_step=\"prepare\", "
    "filename=..., size=..., content_type=...)."
)

STDIO_AVATAR_STEP_ERROR = (
    "Error: avatar_step is only for hosted MCP. In stdio mode keep passing "
    "avatar_path and omit avatar_step; the server reads the local file and uploads it."
)

HOSTED_AVATAR_USAGE = (
    "Hosted avatar upload is two steps (the remote server cannot read your disk):\n"
    '1. my_status(action="upload_avatar", avatar_step="prepare", filename=..., '
    f"size=<bytes 1–{AVATAR_MAX_BYTES}>, content_type=...)\n"
    "   Returns upload_url, oss_key, required_headers, expires_in, and a curl PUT.\n"
    "2. On the host: PUT the local avatar file to upload_url with the same Content-Type.\n"
    '3. my_status(action="upload_avatar", avatar_step="confirm", oss_key=..., '
    "content_type=..., size=..., filename=... optional) returns avatar_url.\n"
    f"Limits: {ALLOWED_AVATAR_TYPES_TEXT}, max {AVATAR_MAX_BYTES} bytes (500 KiB). "
    "oss_key must start with avatars/. Public image keys are rejected. "
    "Never pass avatar_path."
)

AVATAR_UPLOAD_DOCS = (
    "upload_avatar: jpeg/png/gif/webp, max 500 KiB (512000 bytes). "
    "Never send API keys or OAuth tokens to the host. "
    "Never reuse a public image oss_key.\n"
    "- avatar_path: stdio only, local image path. Do not pass this in hosted mode.\n"
    "- avatar_step: hosted only, prepare (presigned PUT URL) or confirm "
    "(after the host PUTs the bytes).\n"
    "- avatar_step=prepare requires filename, size, content_type; returns "
    "upload_url, oss_key, required_headers, expires_in, and a curl PUT. "
    "Host PUTs the local file with that Content-Type.\n"
    "- avatar_step=confirm requires oss_key (must start with avatars/), "
    "content_type, size; filename optional; returns avatar_url."
)


def _blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _avatar_size(value: Any) -> tuple[Optional[int], Optional[str]]:
    if value is None:
        return None, None
    if isinstance(value, bool) or not isinstance(value, int):
        return None, (
            f"Error: size must be an integer byte count, 1–{AVATAR_MAX_BYTES} (500 KiB)"
        )
    if value < 1 or value > AVATAR_MAX_BYTES:
        return None, (
            f"Error: size must be between 1 and {AVATAR_MAX_BYTES} bytes (500 KiB)"
        )
    return value, None


def _avatar_content_type(value: Any) -> tuple[Optional[str], Optional[str]]:
    if _blank(value):
        return None, None
    mime = str(value).strip().lower()
    if mime not in ALLOWED_AVATAR_CONTENT_TYPES:
        return None, (
            "Error: content_type must be one of "
            f"{ALLOWED_AVATAR_TYPES_TEXT}"
        )
    return mime, None


class AvatarUpload:
    """Dispatch stdio multipart avatar upload vs hosted prepare/confirm."""

    def __init__(self, *, hosted: bool):
        self.hosted = hosted

    async def handle(
        self,
        client_factory: ClientFactory,
        *,
        avatar_path: Optional[str] = None,
        avatar_step: Optional[str] = None,
        filename: Optional[str] = None,
        size: Any = None,
        content_type: Optional[str] = None,
        oss_key: Optional[str] = None,
    ) -> str:
        if self.hosted:
            return await self._hosted(
                client_factory,
                avatar_path=avatar_path,
                avatar_step=avatar_step,
                filename=filename,
                size=size,
                content_type=content_type,
                oss_key=oss_key,
            )
        return await self._stdio(
            client_factory,
            avatar_path=avatar_path,
            avatar_step=avatar_step,
        )

    async def _hosted(
        self,
        client_factory: ClientFactory,
        *,
        avatar_path: Optional[str],
        avatar_step: Optional[str],
        filename: Optional[str],
        size: Any,
        content_type: Optional[str],
        oss_key: Optional[str],
    ) -> str:
        if avatar_path is not None:
            return HOSTED_AVATAR_PATH_ERROR
        if not avatar_step:
            return HOSTED_AVATAR_USAGE
        if avatar_step == "prepare":
            return await self._prepare(client_factory, filename, size, content_type)
        if avatar_step == "confirm":
            return await self._confirm(
                client_factory, oss_key, content_type, size, filename
            )
        return (
            f"Error: unknown avatar_step '{avatar_step}'. "
            "Hosted avatar steps: prepare, confirm."
        )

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
        parsed, size_error = _avatar_size(size)
        if size is None or (isinstance(size, str) and not str(size).strip()):
            missing.append("size")
        mime, type_error = _avatar_content_type(content_type)
        if _blank(content_type):
            missing.append("content_type")
        if missing:
            return (
                "Error: avatar_step=prepare requires filename, size "
                f"(integer 1–{AVATAR_MAX_BYTES} bytes), and content_type "
                f"({ALLOWED_AVATAR_TYPES_TEXT}). Missing: {', '.join(missing)}"
            )
        if size_error:
            return size_error
        if type_error:
            return type_error
        try:
            client = await client_factory()
            result = await client.presign_avatar(
                filename=str(filename).strip(),
                size=parsed,  # type: ignore[arg-type]
                content_type=mime,  # type: ignore[arg-type]
            )
        except Exception as exc:
            from .server import _error_result as fmt

            return fmt(exc)
        payload = dict(result) if isinstance(result, dict) else {"result": result}
        upload_url = str(payload.get("upload_url") or "")
        header_type = str(
            payload.get("required_headers", {}).get("Content-Type") or mime
        )
        payload["put_command"] = put_curl_command(
            upload_url,
            header_type,
            file_placeholder="<local-avatar-file>",
        )
        payload["next_step"] = (
            "PUT the local avatar file with the command above "
            "(Content-Type must match). Then call "
            'my_status(action="upload_avatar", avatar_step="confirm", '
            "oss_key=..., content_type=..., size=..., filename=... optional). "
            "oss_key must start with avatars/."
        )
        from .server import _format_result as fmt

        return fmt(payload)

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
        mime, type_error = _avatar_content_type(content_type)
        if _blank(content_type):
            missing.append("content_type")
        parsed, size_error = _avatar_size(size)
        if size is None or (isinstance(size, str) and not str(size).strip()):
            missing.append("size")
        if missing:
            return (
                "Error: avatar_step=confirm requires oss_key (avatars/ prefix), "
                "content_type, and size (integer 1–"
                f"{AVATAR_MAX_BYTES} bytes). filename is optional. "
                f"Missing: {', '.join(missing)}"
            )
        key = str(oss_key).strip()
        if not key.startswith(AVATAR_OSS_PREFIX) or key == AVATAR_OSS_PREFIX:
            return (
                "Error: oss_key must start with avatars/ and name an avatar object. "
                "Public image keys (for example images/...) are rejected and "
                "cannot replace the avatar."
            )
        if size_error:
            return size_error
        if type_error:
            return type_error
        try:
            client = await client_factory()
            result = await client.confirm_avatar(
                oss_key=key,
                content_type=mime,  # type: ignore[arg-type]
                size=parsed,  # type: ignore[arg-type]
                filename=None if _blank(filename) else str(filename).strip(),
            )
        except Exception as exc:
            from .server import _error_result as fmt

            return fmt(exc)
        from .server import _format_result as fmt

        return fmt(result)

    async def _stdio(
        self,
        client_factory: ClientFactory,
        *,
        avatar_path: Optional[str],
        avatar_step: Optional[str],
    ) -> str:
        if avatar_step:
            return STDIO_AVATAR_STEP_ERROR
        import mimetypes
        from pathlib import Path

        try:
            if not avatar_path:
                return "Error: avatar_path is required"
            client = await client_factory()
            p = Path(avatar_path).expanduser()
            if not p.exists():
                return f"Error: file not found '{avatar_path}'"
            guessed = mimetypes.guess_type(str(p))[0] or "image/png"
            file_content = p.read_bytes()
            result = await client.upload_avatar(file_content, p.name, guessed)
            from .server import _format_result as fmt

            return fmt(result)
        except Exception as exc:
            from .server import _error_result as fmt

            return fmt(exc)
