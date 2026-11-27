"""Downloads for models and LoRAs the user adds by link (Hugging Face or Civitai): resumable, with auth and progress.

WanGP downloads its own built-in models itself. Reverie downloads what the user adds, because Civitai links
need a token and don't carry a file name in the URL, which WanGP's downloader can't handle.
"""
from __future__ import annotations

import os
import re
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import httpx

CHUNK = 4 * 1024 * 1024
SAFE_NAME = re.compile(r"[^A-Za-z0-9._+()\-]+")
ALLOWED_EXT = (".safetensors", ".gguf", ".sft", ".ckpt", ".pt", ".pth", ".bin")


@dataclass
class Download:
    id: str
    url: str
    dest: str = ""
    name: str = ""
    status: str = "queued"  # queued | downloading | done | error | cancelled
    downloaded: int = 0
    total: int = 0
    speed: float = 0.0
    error: str = ""

    def public(self) -> dict:
        return asdict(self)


def safe_name(name: str) -> str:
    name = SAFE_NAME.sub("_", unquote(name)).strip("._") or "model.safetensors"
    return name[:180]


def resolve_url(url: str) -> str:
    """Turn the links people paste into direct download URLs."""
    url = url.strip()
    p = urlparse(url)
    host = (p.hostname or "").lower()
    if p.scheme not in ("http", "https"):
        raise ValueError("paste an http(s) link")
    if host.endswith("huggingface.co"):
        path = p.path.replace("/blob/", "/resolve/", 1)
        if "/resolve/" not in path:
            raise ValueError("link to a file on Hugging Face (open the file, then copy its link), not to the whole repository")
        return f"https://huggingface.co{path}"
    if host.endswith("civitai.com"):
        if p.path.startswith("/api/download/models/"):
            return url
        m = re.match(r"^/models/(\d+)", p.path)
        if m:
            version = parse_qs(p.query).get("modelVersionId", [None])[0]
            if not version:
                r = httpx.get(f"https://civitai.com/api/v1/models/{m.group(1)}", headers=_auth(url), timeout=30, follow_redirects=True)
                r.raise_for_status()
                versions = r.json().get("modelVersions") or []
                if not versions:
                    raise ValueError("that Civitai model has no downloadable version")
                version = versions[0]["id"]
            return f"https://civitai.com/api/download/models/{version}"
        raise ValueError("paste a Civitai model page link or a download link")
    return url


def _auth(url: str) -> dict:
    host = (urlparse(url).hostname or "").lower()
    if host.endswith("huggingface.co") and os.environ.get("HF_TOKEN"):
        return {"Authorization": f"Bearer {os.environ['HF_TOKEN']}"}
    if host.endswith("civitai.com") and os.environ.get("CIVITAI_TOKEN"):
        return {"Authorization": f"Bearer {os.environ['CIVITAI_TOKEN']}"}
    return {}


def _friendly(status: int, url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    if status in (401, 403) and "huggingface" in host:
        return ("Hugging Face refused the download: the repo is gated or private. Set HF_TOKEN and accept the model's terms on its page."
                if os.environ.get("HF_TOKEN") else "Gated on Hugging Face: set HF_TOKEN and accept the model's terms on its page.")
    if status in (401, 403) and "civitai" in host:
        return "Civitai needs a login for this file: set CIVITAI_TOKEN (Civitai → Account settings → API keys)."
    if status == 404:
        return "Nothing at that link (404)."
    return f"HTTP {status}"


def _filename_from(response: httpx.Response, url: str) -> str:
    cd = response.headers.get("content-disposition", "")
    m = re.search(r"filename\*=UTF-8''([^;]+)", cd) or re.search(r'filename="?([^";]+)"?', cd)
    if m:
        return safe_name(m.group(1))
    return safe_name(Path(urlparse(str(response.url)).path).name or Path(urlparse(url).path).name)


class Downloader:
    def __init__(self) -> None:
        self.items: dict[str, Download] = {}
        self._cancel: set[str] = set()
        self._sem = threading.Semaphore(2)

    def start(self, did: str, url: str, folder: Path, name: str | None = None, on_done=None) -> Download:
        d = Download(id=did, url=url, name=safe_name(name) if name else "")
        self.items[did] = d
        self._cancel.discard(did)
        threading.Thread(target=self._run, args=(d, folder, on_done), daemon=True, name=f"reverie-dl-{did}").start()
        return d

    def cancel(self, did: str) -> None:
        self._cancel.add(did)

    def _run(self, d: Download, folder: Path, on_done) -> None:
        try:
            with self._sem:
                self._download(d, folder)
            d.status = "done"
            if on_done:
                on_done(d)
        except _Cancelled:
            d.status = "cancelled"
        except Exception as e:  # noqa: BLE001
            d.status, d.error = "error", d.error or str(e)

    def _download(self, d: Download, folder: Path) -> None:
        folder.mkdir(parents=True, exist_ok=True)
        url = resolve_url(d.url)
        headers = {"User-Agent": "reverie-wangp/1.0", **_auth(url)}
        d.status = "downloading"
        # httpx drops Authorization on cross-origin redirects (HF/Civitai -> CDN).
        with httpx.Client(follow_redirects=True, timeout=httpx.Timeout(30.0, read=120.0)) as client:
            # A HEAD-like first request learns the file name, so a resumed download finds its .part file.
            name = d.name
            offset = 0
            if name:
                part = folder / (name + ".part")
                offset = part.stat().st_size if part.exists() else 0
            req_headers = dict(headers)
            if offset:
                req_headers["Range"] = f"bytes={offset}-"
            with client.stream("GET", url, headers=req_headers) as r:
                if r.status_code == 416 and name:
                    (folder / (name + ".part")).replace(folder / name)
                    d.dest = str(folder / name)
                    return
                if r.status_code >= 400:
                    d.error = _friendly(r.status_code, url)
                    raise RuntimeError(d.error)
                if not name:
                    name = d.name = _filename_from(r, url)
                    if not name.lower().endswith(ALLOWED_EXT):
                        raise RuntimeError(f"'{name}' doesn't look like a model file (.safetensors / .gguf expected)")
                    part = folder / (name + ".part")
                    if part.exists():
                        part.unlink()  # no Range was sent for it: start clean
                part = folder / (name + ".part")
                if r.status_code == 200 and offset:
                    offset = 0
                length = int(r.headers.get("content-length") or 0)
                d.total = offset + length
                d.downloaded = offset
                t0, b0 = time.monotonic(), d.downloaded
                with open(part, "ab" if offset else "wb") as fh:
                    for chunk in r.iter_bytes(CHUNK):
                        if d.id in self._cancel:
                            raise _Cancelled()
                        fh.write(chunk)
                        d.downloaded += len(chunk)
                        if time.monotonic() - t0 >= 1.0:
                            d.speed = (d.downloaded - b0) / (time.monotonic() - t0)
                            t0, b0 = time.monotonic(), d.downloaded
            if length and d.downloaded < d.total:
                raise RuntimeError("the connection dropped; press Retry to resume")
            part.replace(folder / name)
            d.dest = str(folder / name)


class _Cancelled(Exception):
    pass
