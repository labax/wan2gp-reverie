"""Reverie's web app, served by WanGP at /reverie behind WanGP's own authentication."""
from __future__ import annotations

import os
import re
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field

from .service import ASPECTS, ReverieService

WEB = Path(__file__).resolve().parent / "web"
UPLOAD_RE = re.compile(r"^upload_[0-9a-f]{10}\.png$")


class Ref(BaseModel):
    """An image Reverie knows: an output of one of its jobs, or an upload."""
    job: str | None = None
    index: int = 0
    upload: str | None = None


class LoraIn(BaseModel):
    name: str = Field(min_length=1, max_length=2000)  # a LoRA file name or a URL WanGP downloads
    strength: float = 1.0


class ImageIn(BaseModel):
    model_id: str
    prompt: str = Field(min_length=1, max_length=8000)
    negative: str = ""
    aspect: str = "1:1"
    width: int | None = Field(default=None, ge=256, le=4096)
    height: int | None = Field(default=None, ge=256, le=4096)
    steps: int | None = Field(default=None, ge=1, le=150)
    cfg: float | None = Field(default=None, ge=0, le=30)
    seed: int | None = None
    count: int = Field(default=1, ge=1, le=8)
    reference: Ref | None = None
    loras: list[LoraIn] = []
    enhance: bool = False


class VideoIn(BaseModel):
    model_id: str
    source: Ref
    prompt: str = Field(min_length=1, max_length=8000)
    negative: str = ""
    seconds: float = Field(default=5.0, ge=1.0, le=15.0)
    tier: str = "480p"
    steps: int | None = Field(default=None, ge=1, le=80)
    cfg: float | None = Field(default=None, ge=0, le=20)
    seed: int | None = None
    loras: list[LoraIn] = []
    enhance: bool = False


class ModelId(BaseModel):
    id: str = Field(min_length=1, max_length=200)


class CustomModelIn(BaseModel):
    name: str = Field(min_length=2, max_length=80)
    base_id: str
    url: str = Field(min_length=8, max_length=2000)
    url2: str = ""
    te_url: str = ""


class LoraAddIn(BaseModel):
    url: str = Field(min_length=8, max_length=2000)
    model_id: str


class EnhanceIn(BaseModel):
    kind: str = Field("image", pattern="^(image|video)$")
    model_id: str = ""
    text: str = Field(..., max_length=8000)


class LLMChatIn(BaseModel):
    text: str = Field(min_length=1, max_length=20000)
    attach: list[Ref] = []


class SystemPromptIn(BaseModel):
    text: str = Field("", max_length=60000)  # empty: back to the template's (or built-in) instructions
    mode: str = Field("writer", pattern="^(writer|fashion|candid|plain)$")


class ChatModeIn(BaseModel):
    mode: str = Field(pattern="^(writer|fashion|candid|plain)$")


class ChatIn(BaseModel):
    text: str = Field(min_length=1, max_length=20000)
    attach: list[Ref] = []


def create_app(service: ReverieService) -> FastAPI:
    app = FastAPI(title="Reverie", docs_url=None, redoc_url=None, openapi_url=None)

    def resolve(ref: Ref) -> str:
        if ref.upload:
            if not UPLOAD_RE.match(ref.upload) or not (service.uploads / ref.upload).is_file():
                raise HTTPException(404, "upload not found")
            return str(service.uploads / ref.upload)
        if ref.job:
            p = service.output_path(ref.job, ref.index)
            if p is None:
                raise HTTPException(404, "that result's file no longer exists")
            return str(p)
        raise HTTPException(400, "no image given")

    def require(model_id: str, kind: str) -> dict:
        md = service.model_def(model_id)
        if md is None:
            raise HTTPException(404, f"WanGP doesn't know the model {model_id!r}")
        if service.kind_of(model_id) not in (None, kind):
            raise HTTPException(400, f"{md.get('name', model_id)} is not a {kind} model")
        return md

    # -------------------------------------------------------------- pages
    @app.get("/", response_class=HTMLResponse)
    def index():
        page = (WEB / "index.html").read_text(encoding="utf-8")
        for name in ("style.css", "app.js"):  # cache-busting per file version
            page = page.replace(f'"{name}"', f'"{name}?v={(WEB / name).stat().st_mtime_ns}"')
        return HTMLResponse(page, headers={"Cache-Control": "no-cache"})

    @app.get("/{name}")
    def asset(name: str):
        if name not in ("style.css", "app.js"):
            raise HTTPException(404)
        return FileResponse(WEB / name)

    # ------------------------------------------------------------- system
    @app.get("/api/system")
    def system():
        gpu = None
        try:
            import torch
            if torch.cuda.is_available():
                free, total = torch.cuda.mem_get_info()
                gpu = {"name": torch.cuda.get_device_name(0), "vram_total_gb": round(total / 1e9, 1), "vram_free_gb": round(free / 1e9, 1)}
        except Exception:  # noqa: BLE001
            pass
        ready = True
        try:
            service.session()
        except Exception:  # noqa: BLE001
            ready = False
        return {"ready": ready, "gpu": gpu, **service.disk(), "hf_token": bool(os.environ.get("HF_TOKEN")),
                "civitai_token": bool(os.environ.get("CIVITAI_TOKEN")), "aspects": list(ASPECTS),
                "enhancer": service.enhancer_state(), "chat": service.chat.availability(), "llm": service.llm.status()}

    # ------------------------------------------------------ enhance on demand
    @app.post("/api/enhance")
    def enhance(body: EnhanceIn):
        try:
            return service.start_enhance(body.kind, body.model_id, body.text)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except RuntimeError as e:
            raise HTTPException(409, str(e)) from e

    @app.get("/api/enhance")
    def enhance_status():
        return service.enhance_status()

    @app.delete("/api/enhance")
    def enhance_cancel():
        service.cancel_enhance()
        return service.enhance_status()

    # -------------------------------------------------- chat with the LLM
    def _llm_call(fn, *args):
        try:
            return fn(*args)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except RuntimeError as e:
            raise HTTPException(409, str(e)) from e
        except FileNotFoundError as e:
            raise HTTPException(404, "No such chat") from e

    @app.get("/api/llmchat")
    def llmchat_state():
        return _llm_call(service.llm_chat.state)

    @app.post("/api/llmchat/send")
    def llmchat_send(body: LLMChatIn):
        if not service.llm.available():
            raise HTTPException(409, "The prompt-writer model isn't ready yet.")
        _llm_call(service.llm_chat.send, body.text, [r.model_dump() for r in body.attach])
        return service.llm_chat.state()

    @app.post("/api/llmchat/stop")
    def llmchat_stop():
        service.llm_chat.stop()
        return {"ok": True}

    @app.post("/api/llmchat/new")
    def llmchat_new():
        if service.llm_chat.busy():
            raise HTTPException(409, "Wait for the reply, or press Stop, before starting a new chat.")
        service.llm_chat.new()
        return service.llm_chat.state()

    @app.post("/api/llmchat/open")
    def llmchat_open(body: ModelId):
        _llm_call(service.llm_chat.open, body.id)
        return service.llm_chat.state()

    @app.delete("/api/llmchat/{sid}")
    def llmchat_delete(sid: str):
        _llm_call(service.llm_chat.delete, sid)
        return service.llm_chat.state()

    @app.post("/api/llmchat/mode")
    def llmchat_mode(body: ChatModeIn):
        _llm_call(service.llm_chat.set_mode, body.mode)
        return service.llm_chat.state()

    @app.get("/api/llmchat/system")
    def llmchat_system(mode: str = "writer"):
        return {"mode": mode, "text": _llm_call(service.llm_chat.system_prompt, mode)}

    @app.put("/api/llmchat/system")
    def llmchat_set_system(body: SystemPromptIn):
        service.llm_chat.set_system_prompt(body.text, body.mode)
        return {"mode": body.mode, "text": service.llm_chat.system_prompt(body.mode)}

    @app.get("/api/models")
    def models():
        return service.list_models()

    @app.get("/api/suggestions")
    def suggestions():
        return service.suggestions()

    @app.post("/api/models/suggested")
    def add_suggested(body: ModelId):
        try:
            service.add_suggestion(body.id)
        except KeyError:
            raise HTTPException(404, "not a suggestion") from None
        return {"ok": True}

    @app.post("/api/models/existing")
    def add_existing(body: ModelId):
        try:
            service.add_existing(body.id)
        except KeyError:
            raise HTTPException(404, f"WanGP has no model with the id {body.id!r}") from None
        return {"ok": True}

    @app.get("/api/bases")
    def bases():
        return service.bases()

    @app.post("/api/models/custom")
    def add_custom(body: CustomModelIn):
        from .downloads import resolve_url
        try:
            for link in (body.url, body.url2, body.te_url):
                if link and "civitai.com/models/" not in link:  # Civitai page links are looked up when downloading
                    resolve_url(link)  # rejects links that can't be a file
            entry = service.add_custom(body.name, body.base_id, body.url, body.url2, body.te_url)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return {"id": entry["id"]}

    @app.post("/api/models/{model_id}/retry")
    def retry(model_id: str):
        try:
            service.retry_custom(model_id)
        except KeyError:
            raise HTTPException(404, "nothing to retry") from None
        return {"ok": True}

    @app.delete("/api/models/{model_id}")
    def remove_model(model_id: str, delete_files: bool = False):
        try:
            return {"removed": service.remove_model(model_id, delete_files)}
        except KeyError:
            raise HTTPException(404, "not in your list") from None

    @app.get("/api/loras")
    def loras(model_id: str):
        return service.loras(model_id)

    @app.post("/api/loras")
    def add_lora(body: LoraAddIn):
        if service.model_def(body.model_id) is None:
            raise HTTPException(404, "unknown model")
        try:
            return service.add_lora(body.url, body.model_id)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None

    @app.get("/api/civitai/loras")
    def civitai_loras(model_id: str, q: str = "", sort: str = "downloads", mature: bool = True, cursor: str | None = None):
        try:
            return service.civitai_loras(model_id, q[:200], sort, mature, cursor)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, str(e) or "Civitai search failed") from e

    @app.get("/api/loras/downloads")
    def lora_downloads():
        return service.lora_downloads()

    # --------------------------------------------------------------- chat
    @app.get("/api/chat")
    def chat_state(since: int = 0):
        return {**service.chat.snapshot(since), "availability": service.chat.availability(), "sessions": service.chat.sessions()}

    @app.get("/api/chat/updates")
    def chat_updates(after: int = 0):
        return service.chat.updates(after)

    @app.post("/api/chat/send")
    def chat_send(body: ChatIn):
        try:
            service.chat.send(body.text, [resolve(r) for r in body.attach])
        except RuntimeError as e:
            raise HTTPException(409, str(e)) from None
        return {"ok": True}

    @app.post("/api/chat/stop")
    def chat_stop():
        service.chat.stop()
        return {"ok": True}

    @app.post("/api/chat/new")
    def chat_new():
        try:
            return {"session": service.chat.new_session()}
        except RuntimeError as e:
            raise HTTPException(409, str(e)) from None

    @app.post("/api/chat/open")
    def chat_open(body: ModelId):
        try:
            service.chat.open(body.id)
        except KeyError:
            raise HTTPException(404, "no such chat") from None
        except RuntimeError as e:
            raise HTTPException(409, str(e)) from None
        return {"ok": True}

    # ------------------------------------------------------------ uploads
    @app.post("/api/upload")
    async def upload(file: UploadFile = File(...)):
        data = await file.read()
        if len(data) > 50 * 1024 * 1024:
            raise HTTPException(413, "image too large (50 MB max)")
        try:
            path = service.save_upload(data)
        except Exception:  # noqa: BLE001
            raise HTTPException(400, "not a readable image") from None
        return {"upload": path.name}

    @app.get("/api/upload/{name}")
    def get_upload(name: str):
        if not UPLOAD_RE.match(name) or not (service.uploads / name).is_file():
            raise HTTPException(404)
        return FileResponse(service.uploads / name)

    @app.get("/api/file/{job_id}/{index}")
    def get_file(job_id: str, index: int):
        p = service.output_path(job_id, index)
        if p is None:
            raise HTTPException(404, "file not found")
        return FileResponse(p, headers={"Cache-Control": "public, max-age=86400"})

    # ----------------------------------------------------------- generate
    @app.post("/api/generate/image")
    def generate_image(body: ImageIn):
        md = require(body.model_id, "image")
        ref_path = None
        if body.reference:
            if not md.get("image_ref_choices"):
                raise HTTPException(400, f"{md.get('name')} doesn't take reference images")
            ref_path = resolve(body.reference)
        settings, extra = service.image_settings(body.model_dump(), ref_path)
        job = service.submit("image", body.model_id, body.model_dump() | extra, settings)
        return job.public()

    @app.post("/api/generate/video")
    def generate_video(body: VideoIn):
        require(body.model_id, "video")
        src = resolve(body.source)
        settings, extra = service.video_settings(body.model_dump(), src)
        job = service.submit("video", body.model_id, body.model_dump() | extra, settings, parent=body.source.job)
        return job.public()

    # --------------------------------------------------------------- jobs
    @app.get("/api/jobs")
    def jobs():
        return service.list_jobs()

    @app.post("/api/jobs/{job_id}/cancel")
    def cancel(job_id: str):
        if job_id not in service.jobs:
            raise HTTPException(404, "no such job")
        service.cancel(job_id)
        return {"ok": True}

    @app.delete("/api/jobs/{job_id}")
    def delete(job_id: str):
        service.remove(job_id)
        return {"ok": True}

    return app
