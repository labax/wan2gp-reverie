"""Downloads for models and LoRAs the user adds by link (Hugging Face or Civitai): resumable, with auth and progress.

WanGP downloads its own built-in models itself. Reverie downloads what the user adds, because Civitai links
need a token and don't carry a file name in the URL, which WanGP's downloader can't handle.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse, quote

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
        return f"https://huggingface.co{quote(unquote(path), safe='/')}"  # file names may contain spaces, commas, '+'...
    if _is_civitai(host):
        site = "civitai.red" if host.endswith("civitai.red") else "civitai.com"  # .red hosts the mature models
        if p.path.startswith("/api/download/models/"):
            return url
        m = re.match(r"^/models/(\d+)", p.path)
        if m:
            version = parse_qs(p.query).get("modelVersionId", [None])[0]
            if not version:
                r = httpx.get(_with_token(f"https://{site}/api/v1/models/{m.group(1)}"), headers=_auth(url), timeout=30, follow_redirects=True)
                if r.status_code >= 400:
                    raise ValueError(_friendly(r.status_code, url) + (f" Civitai says: {_reason(r)}" if _reason(r) else ""))
                versions = r.json().get("modelVersions") or []
                if not versions:
                    raise ValueError("that Civitai model has no downloadable version")
                version = versions[0]["id"]
            return f"https://{site}/api/download/models/{version}"
        raise ValueError("paste a Civitai model page link or a download link")
    return url


def _is_civitai(host: str) -> bool:
    return host.endswith("civitai.com") or host.endswith("civitai.red")


def _civitai_mirror(url: str) -> str | None:
    """civitai.com refuses mature models; civitai.red serves them with the same API and account."""
    p = urlparse(url)
    host = (p.hostname or "").lower()
    if host.endswith("civitai.com"):
        return p._replace(netloc="civitai.red").geturl()
    return None


def _token(name: str) -> str:
    """A token from the environment, without the quotes or spaces a pasted value can carry."""
    return (os.environ.get(name) or "").strip().strip("'\"").strip()


def _auth(url: str) -> dict:
    host = (urlparse(url).hostname or "").lower()
    if host.endswith("huggingface.co") and _token("HF_TOKEN"):
        return {"Authorization": f"Bearer {_token('HF_TOKEN')}"}
    if _is_civitai(host) and _token("CIVITAI_TOKEN"):
        return {"Authorization": f"Bearer {_token('CIVITAI_TOKEN')}"}
    return {}


def _with_token(url: str) -> str:
    """Civitai also takes the API key as ?token=, the form its own download docs use; send both."""
    p = urlparse(url)
    if not _is_civitai((p.hostname or "").lower()) or not _token("CIVITAI_TOKEN") or "token=" in p.query:
        return url
    return url + ("&" if p.query else "?") + "token=" + _token("CIVITAI_TOKEN")


def _reason(response) -> str:
    """The site's own explanation of a refusal, shortened (Civitai answers JSON, Cloudflare an HTML page)."""
    try:
        text = response.read().decode("utf-8", "replace") if hasattr(response, "read") else response.text
    except Exception:  # noqa: BLE001
        return ""
    try:
        data = json.loads(text)
        msg = data.get("error") or data.get("message") or ""
        if isinstance(msg, dict):
            msg = msg.get("message", "")
        return str(msg)[:240]
    except Exception:  # noqa: BLE001
        if "<html" in text.lower():
            return "blocked by Civitai's web protection (Cloudflare)" if "cloudflare" in text.lower() else ""
        return text.strip()[:240]


def _friendly(status: int, url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    if status in (401, 403) and "huggingface" in host:
        return ("Hugging Face refused the download: the repo is gated or private. Set HF_TOKEN and accept the model's terms on its page."
                if os.environ.get("HF_TOKEN") else "Gated on Hugging Face: set HF_TOKEN and accept the model's terms on its page.")
    if status in (401, 403) and "civitai" in host:
        if not _token("CIVITAI_TOKEN"):
            return "Civitai needs a login for this file: set CIVITAI_TOKEN (Civitai → Account settings → API keys)."
        return (f"Civitai refused the download (HTTP {status}) even with CIVITAI_TOKEN set. Check that the key is valid, "
                "and that this version isn't early access or otherwise locked for your account (open its page while logged in).")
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
            candidates = [url] + ([_civitai_mirror(url)] if _civitai_mirror(url) else [])
            for i, candidate in enumerate(candidates):
                r = client.send(client.build_request("GET", _with_token(candidate), headers=req_headers), stream=True)
                if r.status_code in (401, 403) and i + 1 < len(candidates):
                    r.close()  # try civitai.red, where the mature models are
                    continue
                url = candidate
                break
            try:
                if r.status_code == 416 and name:
                    (folder / (name + ".part")).replace(folder / name)
                    d.dest = str(folder / name)
                    return
                if r.status_code >= 400:
                    d.error = _friendly(r.status_code, url)
                    why = _reason(r)
                    if why:
                        d.error += f" Civitai says: {why}" if "civitai" in url else f" ({why})"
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
            finally:
                r.close()
            if length and d.downloaded < d.total:
                raise RuntimeError("the connection dropped; press Retry to resume")
            part.replace(folder / name)
            d.dest = str(folder / name)


class _Cancelled(Exception):
    pass
