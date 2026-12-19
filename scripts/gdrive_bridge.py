#!/usr/bin/env python3
"""Minimal pure-stdlib Google Drive REST v3 helper for QBLab daily blog bridge."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any

DRIVE_API = "https://www.googleapis.com/drive/v3"
DRIVE_UPLOAD_API = "https://www.googleapis.com/upload/drive/v3"


def resolve_access_token(explicit_token: str | None = None) -> str:
    if explicit_token and explicit_token.strip():
        return explicit_token.strip()
    for env_name in (
        "GDRIVE_ACCESS_TOKEN",
        "CLOUDSDK_AUTH_ACCESS_TOKEN",
        "GOOGLE_OAUTH_ACCESS_TOKEN",
    ):
        val = (os.environ.get(env_name) or "").strip()
        if val:
            return val
    raise RuntimeError(
        "Missing Google Drive OAuth access token "
        "(expected GDRIVE_ACCESS_TOKEN / GOOGLE_OAUTH_ACCESS_TOKEN)"
    )


class DriveClient:
    """Scoped Google Drive REST v3 client using a short-lived OAuth access token."""

    def __init__(self, access_token: str, timeout: int = 20) -> None:
        self._token = access_token
        self._timeout = timeout

    def _request(
        self,
        url: str,
        *,
        method: str = "GET",
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> bytes:
        req_headers = {"Authorization": f"Bearer {self._token}"}
        if headers:
            req_headers.update(headers)
        req = urllib.request.Request(url, data=data, method=method, headers=req_headers)
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Drive API {method} {url} HTTP {exc.code}: {body[:400]}") from exc

    def list_files(
        self,
        folder_id: str,
        *,
        exact_name: str | None = None,
        name_prefix: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses = [f"'{folder_id}' in parents", "trashed = false"]
        if exact_name is not None:
            escaped = exact_name.replace("'", "\\'")
            clauses.append(f"name = '{escaped}'")
        query = urllib.parse.quote(" and ".join(clauses))
        fields = urllib.parse.quote("files(id,name,mimeType,modifiedTime)")
        url = (
            f"{DRIVE_API}/files?q={query}&fields={fields}"
            "&orderBy=modifiedTime%20desc&pageSize=50"
            "&supportsAllDrives=true&includeItemsFromAllDrives=true"
        )
        payload = json.loads(self._request(url).decode("utf-8"))
        files = payload.get("files") or []
        if name_prefix is not None:
            files = [f for f in files if str(f.get("name") or "").startswith(name_prefix)]
        return files

    def download_text(self, file_id: str, mime_type: str = "") -> str:
        if mime_type == "application/vnd.google-apps.document":
            url = f"{DRIVE_API}/files/{urllib.parse.quote(file_id)}/export?mimeType=text/markdown"
            raw = self._request(url).decode("utf-8", errors="replace")
            return raw.lstrip("\ufeff")
        url = f"{DRIVE_API}/files/{urllib.parse.quote(file_id)}?alt=media&supportsAllDrives=true"
        raw = self._request(url).decode("utf-8", errors="replace")
        return raw.lstrip("\ufeff")

    def upsert_text_file(
        self,
        folder_id: str,
        name: str,
        content: str,
        *,
        content_type: str = "application/json",
    ) -> dict[str, Any]:
        existing = self.list_files(folder_id, exact_name=name)
        body = content.encode("utf-8")
        if existing:
            file_id = str(existing[0]["id"])
            url = f"{DRIVE_UPLOAD_API}/files/{urllib.parse.quote(file_id)}?uploadType=media&supportsAllDrives=true"
            resp = self._request(
                url,
                method="PATCH",
                data=body,
                headers={"Content-Type": f"{content_type}; charset=utf-8"},
            )
            return json.loads(resp.decode("utf-8"))

        boundary = f"qblab-{uuid.uuid4().hex}"
        meta = json.dumps({"name": name, "parents": [folder_id]}, ensure_ascii=False).encode("utf-8")
        parts = [
            f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode(),
            meta,
            f"\r\n--{boundary}\r\nContent-Type: {content_type}; charset=UTF-8\r\n\r\n".encode(),
            body,
            f"\r\n--{boundary}--\r\n".encode(),
        ]
        url = f"{DRIVE_UPLOAD_API}/files?uploadType=multipart&supportsAllDrives=true"
        resp = self._request(
            url,
            method="POST",
            data=b"".join(parts),
            headers={"Content-Type": f"multipart/related; boundary={boundary}"},
        )
        return json.loads(resp.decode("utf-8"))
