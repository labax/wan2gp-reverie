"""Reverie's backend inside WanGP: catalog, settings building and jobs run through WanGP's own queue."""
from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

PLUGIN_DIR = Path(__file__).resolve().parent
VIDEO_EXT = (".mp4", ".mkv", ".mov", ".webm", ".gif")

ASPECTS = {
    "1:1": (1024, 1024), "4:3": (1152, 864), "3:4": (864, 1152), "3:2": (1216, 832),
    "2:3": (832, 1216), "16:9": (1344, 768), "9:16": (768, 1344), "21:9": (1536, 640),
}
# Pixel budgets per tier; WanGP keeps the budget and follows the start image's aspect ratio.
VIDEO_TIERS = {"480p": "832x480", "720p": "1280x720"}
ROLE_DIRS = {"URLs": "main", "URLs2": "low_noise", "text_encoder_URLs": "text_encoder"}  # a model's own files never collide
VIDEO_TIERS_5B = {"480p": "960x544", "720p": "1280x704"}

# Instructions for the Enhance button when the model has none of its own. The motion prompt is rewritten from text
# alone (the button doesn't send the image), so it must not invent a new scene.
IMAGE_ENHANCE_INSTRUCTIONS = (
    "You are an expert visual artist and photographer. Rewrite the user's idea as one detailed image prompt: subject, "
    "setting, composition, lighting, colour, mood and style, in plain descriptive sentences. Keep everything the user "
    "asked for. Output only the prompt."
)
MOTION_ENHANCE_INSTRUCTIONS = (
    "You write prompts for an image-to-video model that animates an existing still image. Rewrite the user's motion "
    "idea as one detailed paragraph: camera movement, how the subjects move, and atmosphere (light, weather, "
    "particles), in chronological order over a few seconds. Do not introduce new subjects or change the scene; the "
    "image already defines them. Keep everything the user asked for. Output only the prompt."
)


@dataclass
class Job:
    id: str
    kind: str  # image | video
    model_id: str
    params: dict
    status: str = "queued"  # queued | running | done | error | cancelled
    stage: str = ""
    progress: float = 0.0  # 0..1 of the whole task, as WanGP estimates it
    step: str = ""
    outputs: list[dict] = field(default_factory=list)
    error: str = ""
    created: float = field(default_factory=time.time)
    started: float = 0.0
    finished: float = 0.0
    parent: str | None = None
    final_prompt: str = ""  # the prompt WanGP actually used, when the enhancer rewrote it

    def public(self) -> dict:
        return asdict(self)


class _Callbacks:
    """Receives WanGP progress for one job (called from WanGP's worker threads)."""

    def __init__(self, job: Job, service: "ReverieService") -> None:
        self.job, self.service = job, service

    def on_status(self, text):
        text = str(text or "").strip()
        if text:
            self.job.stage = text[:160]
            if self.job.status == "queued":
                self.job.status, self.job.started = "running", time.time()

    def on_progress(self, update):
        job = self.job
        if job.status == "queued":
            job.status, job.started = "running", time.time()
        job.progress = max(0.0, min(1.0, float(getattr(update, "progress", 0) or 0) / 100.0))
        status = str(getattr(update, "status", "") or getattr(update, "raw_phase", "") or "")
        if status:
            job.stage = status[:160]
        cur, tot = getattr(update, "current_step", None), getattr(update, "total_steps", None)
        job.step = f"{cur}/{tot}" if cur is not None and tot else ""


class ReverieService:
    def __init__(self, plugin, data_dir: Path) -> None:
        self.plugin = plugin
        self.data_dir = data_dir
        self.uploads = data_dir / "uploads"
        self.gallery = data_dir / "gallery"
        self.jobs_file = data_dir / "jobs.json"
        self.uploads.mkdir(parents=True, exist_ok=True)
        self.gallery.mkdir(parents=True, exist_ok=True)
        self.suggested = json.loads((PLUGIN_DIR / "suggestions.json").read_text(encoding="utf-8"))
        self.models_file = data_dir / "models.json"  # the user's own list: starts empty
        self.user_models: list[dict] = self._load_models()
        from .downloads import Downloader
        self.downloads = Downloader()
        from .chat import ChatService
        self.chat = ChatService(plugin, data_dir, lambda: self._workspace_id())
        from .llm import LLMManager
        self.llm = LLMManager(plugin, data_dir)  # optional prompt-writer LLM (Gemma via llama.cpp), loaded on demand
        from .gchat import LLMChat
        self.llm_chat = LLMChat(self, data_dir)
        self.jobs: dict[str, Job] = {}
        self._handles: dict[str, Any] = {}
        self._job_cancel: dict[str, threading.Event] = {}
        self._lock = threading.Lock()
        self._save_lock = threading.Lock()
        self._models_lock = threading.Lock()
        self._workspace: str | None = None
        self._session = None
        self._enhance: dict | None = None
        self._enhance_lock = threading.Lock()
        self._enhance_cancel = threading.Event()
        self._load_jobs()

    # ------------------------------------------------------------ WanGP glue
    def _workspace_id(self) -> str:
        if self._workspace is None:
            self._workspace = self.plugin.deepy.ensure_workspace("Reverie", self.gallery)  # raises until the WanGP web UI has started
        return self._workspace

    def session(self):
        """A WanGP session whose tasks join the web UI queue; outputs go to a 'Reverie' gallery workspace."""
        with self._lock:
            if self._session is None:
                self._session = self.plugin.deepy.web_session(self._workspace_id())
            return self._session

    def refresh_wangp_models(self) -> None:
        """Make WanGP read model definitions added to its finetunes/ folder."""
        try:
            self.plugin.refresh_model_defs()
        except Exception as e:  # noqa: BLE001
            print(f"[Reverie] Could not refresh WanGP's model list ({e}); restart WanGP to see new models.")

    def model_def(self, model_type: str) -> dict | None:
        try:
            return self.plugin.get_model_def(model_type)
        except Exception:  # noqa: BLE001
            return None

    # -------------------------------------------------------------- catalog
    def _load_models(self) -> list[dict]:
        try:
            return json.loads(self.models_file.read_text(encoding="utf-8")) if self.models_file.exists() else []
        except Exception as e:  # noqa: BLE001
            print(f"[Reverie] could not read {self.models_file}: {e}")
            return []

    def _save_models(self) -> None:
        tmp = self.models_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.user_models, indent=1), encoding="utf-8")
        tmp.replace(self.models_file)

    def entries(self):
        for e in self.user_models:
            yield e["kind"], e

    def kind_of(self, model_id: str) -> str | None:
        return next((e["kind"] for e in self.user_models if e["id"] == model_id), None)

    def capabilities(self, kind: str, model_def: dict) -> dict:
        allowed = str(model_def.get("image_prompt_types_allowed", "") or "")
        return {
            "guidance_key": self.guidance_key(model_def),
            "negative": not model_def.get("no_negative_prompt", False),
            "reference": kind == "image" and bool(model_def.get("image_ref_choices")),
            "start_image": kind == "video" and ("S" in allowed or not allowed),
            "loras": not model_def.get("no_lora", False),
        }

    @staticmethod
    def guidance_key(model_def: dict) -> str | None:
        """Which setting carries the guidance a user would tune: embedded guidance (FLUX.1/FLUX.2), CFG, or none (CFG-distilled)."""
        if model_def.get("embedded_guidance"):
            return "embedded_guidance_scale"
        if model_def.get("guidance_max_phases", 1) == 0:
            return None
        return "guidance_scale"

    def _describe(self, kind: str, e: dict, session) -> dict:
        md = self.model_def(e["id"]) if not e.get("pending") else None
        item = {"id": e["id"], "kind": kind, "tags": e.get("tags", []), "note": e.get("note", ""), "custom": bool(e.get("custom")),
                "source": e.get("source_url", ""), "base": e.get("base", ""), "downloads": []}
        for did in e.get("downloads", []):
            d = self.downloads.items.get(did)
            if d is not None and d.status != "done":
                item["downloads"].append(d.public())
        if e.get("pending"):
            failed = any(d["status"] in ("error", "cancelled") for d in item["downloads"])
            return {**item, "name": e.get("name", e["id"]), "known": False, "status": "failed" if failed or not item["downloads"] else "downloading",
                    "description": "", "capabilities": {}, "defaults": {}}
        if md is None:
            return {**item, "name": e.get("name", e["id"]), "known": False, "status": "unknown", "description": "",
                    "capabilities": {}, "defaults": {}, "note": "WanGP doesn't know this model id (update WanGP, or restart it)."}
        status, defaults = "unknown", {}
        if session is not None:
            try:
                status = session.get_model_availability(e["id"])["status"]  # available | partial | missing
            except Exception:  # noqa: BLE001
                pass
            try:
                d = session.get_default_settings(e["id"])
                defaults = {k: d.get(k) for k in ("num_inference_steps", "guidance_scale", "embedded_guidance_scale", "resolution", "video_length") if k in d}
            except Exception:  # noqa: BLE001
                pass
        return {**item, "known": True, "name": md.get("name", e["id"]), "description": md.get("description", ""),
                "status": status, "capabilities": self.capabilities(kind, md), "defaults": defaults}

    def _session_or_none(self):
        try:
            return self.session()
        except Exception:  # noqa: BLE001
            return None

    def list_models(self) -> list[dict]:
        session = self._session_or_none()
        return [self._describe(kind, e, session) for kind, e in self.entries()]

    @staticmethod
    def custom_id(name: str) -> str:
        slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:60] or "model"
        return f"reverie_custom_{slug}"

    def _link_suggestion(self, kind: str, e: dict) -> dict:
        base = self.model_def(e["base"])
        civitai = "civitai.com" in e["link"] or "civitai.red" in e["link"]
        return {"id": self.custom_id(e["name"]), "kind": kind, "tags": e.get("tags", []), "note": e.get("note", ""),
                "name": e["name"], "available_in_wangp": base is not None, "link": e["link"], "base": e["base"],
                "base_name": (base or {}).get("name", e["base"]), "source": "Civitai" if civitai else "Hugging Face",
                "needs_token": civitai and not os.environ.get("CIVITAI_TOKEN")}

    def suggestions(self) -> list[dict]:
        have = {e["id"] for e in self.user_models}
        out = []
        for kind in ("image", "video"):
            for e in self.suggested.get(kind, []):
                if e.get("link"):
                    item = self._link_suggestion(kind, e)
                    if item["id"] not in have:
                        out.append(item)
                    continue
                if e["id"] in have:
                    continue
                md = self.model_def(e["id"])
                out.append({"id": e["id"], "kind": kind, "tags": e.get("tags", []), "note": e.get("note", ""),
                            "name": md.get("name", e["id"]) if md else e.get("name", e["id"]), "available_in_wangp": md is not None or bool(e.get("finetune"))})
        return out

    def add_suggestion(self, model_id: str) -> dict:
        for kind in ("image", "video"):
            for e in self.suggested.get(kind, []):
                if e.get("link") and self.custom_id(e["name"]) == model_id:
                    if any(u["id"] == model_id for u in self.user_models):
                        return e
                    entry = self.add_custom(e["name"], e["base"], e["link"], settings=e.get("settings"))
                    with self._models_lock:  # keep the suggestion's description and tags on the user's entry
                        entry.update(tags=["custom", *e.get("tags", [])], note=e.get("note", entry["note"]))
                        self._save_models()
                    return entry
                if e.get("id") != model_id:
                    continue
                if any(u["id"] == model_id for u in self.user_models):
                    return e
                if e.get("finetune"):
                    target = Path.cwd() / "finetunes" / e["finetune"]
                    target.parent.mkdir(exist_ok=True)
                    if not target.exists():
                        shutil.copyfile(PLUGIN_DIR / "finetunes" / e["finetune"], target)
                    self.refresh_wangp_models()
                elif self.model_def(model_id) is None:
                    raise ValueError(f"this WanGP version doesn't have {model_id}")
                self.user_models.append({"id": model_id, "kind": kind, "tags": e.get("tags", []), "note": e.get("note", "")})
                self._save_models()
                return e
        raise KeyError(model_id)

    def add_existing(self, model_id: str) -> dict:
        """Add any model WanGP already knows, by its id."""
        md = self.model_def(model_id)
        if md is None:
            raise KeyError(model_id)
        if not any(u["id"] == model_id for u in self.user_models):
            kind = "video" if self._outputs_video(model_id) else "image"
            self.user_models.append({"id": model_id, "kind": kind, "tags": [], "note": ""})
            self._save_models()
        return md

    def _outputs_video(self, model_id: str) -> bool:
        try:
            schema = self.session().get_model_schema(model_id) or {}
            return "video" in (schema.get("metadata", {}).get("outputs") or schema.get("metadata", {}).get("main_output") or [])
        except Exception:  # noqa: BLE001
            return False

    def bases(self) -> list[dict]:
        """WanGP models a downloaded checkpoint can be plugged into: image models, and video models that start from an image."""
        session = self.session()
        out, seen = [], set()
        for kind, filters in (("image", {"main_output": "image"}), ("video", {"main_output": "video", "inputs": "image"})):
            for r in session.list_model_defs(finetune=False, **filters):
                mt = r.get("model_type")
                if not mt or mt in seen:
                    continue
                seen.add(mt)
                meta = r.get("metadata", {})
                out.append({"id": mt, "kind": kind, "name": r.get("name", mt), "family": meta.get("family_label") or meta.get("family") or "",
                            "two_files": bool(r.get("URLs2"))})
        return sorted(out, key=lambda b: (b["kind"], b["family"], b["name"]))

    def add_custom(self, name: str, base_id: str, url: str, url2: str = "", te_url: str = "", settings: dict | None = None) -> dict:
        """A model from a Hugging Face / Civitai checkpoint: Reverie downloads it into WanGP's checkpoints folder,
        then writes a WanGP finetune definition that plugs it into the chosen base model."""
        base = self.model_def(base_id)
        if base is None:
            raise ValueError(f"WanGP doesn't know the base model {base_id!r}")
        model_id = self.custom_id(name)
        if any(u["id"] == model_id for u in self.user_models) or self.model_def(model_id) is not None:
            raise ValueError("a model with that name already exists")
        kind = "video" if self._outputs_video(base_id) else "image"
        folder = self._ckpt_dir() / "reverie" / model_id  # one folder per model: two "model.safetensors" never collide
        links = {role: link for role, link in (("URLs", url), ("URLs2", url2), ("text_encoder_URLs", te_url)) if link}
        entry = {"id": model_id, "kind": kind, "name": name, "custom": True, "pending": True, "base": base_id,
                 "source_url": url, "links": links, "tags": ["custom"], "note": f"Your model, on {base.get('name', base_id)}.",
                 "files": {}, "downloads": [f"{model_id}:{role}" for role in links], "settings": dict(settings or {})}
        with self._models_lock:
            self.user_models.append(entry)
            self._save_models()
        for role, link in links.items():
            self.downloads.start(f"{model_id}:{role}", link, folder / ROLE_DIRS[role],
                                 on_done=lambda d, role=role: self._custom_file_done(model_id, role, d))
        return entry

    def _ckpt_dir(self) -> Path:
        from shared.utils import files_locator as fl
        return Path(fl.get_download_location("x")).parent.resolve()

    def _custom_file_done(self, model_id: str, role: str, d) -> None:
        with self._models_lock:
            e = next((u for u in self.user_models if u["id"] == model_id), None)
            if e is None:
                return
            # Stored relative to WanGP's checkpoints folder, as WanGP's own model files are.
            dest = Path(d.dest)
            try:
                e["files"][role] = dest.relative_to(self._ckpt_dir()).as_posix()
            except ValueError:
                e["files"][role] = str(dest)
            if not all(self.downloads.items.get(x) and self.downloads.items[x].status == "done" for x in e["downloads"]):
                self._save_models()
                return
            base_id = e["base"]
            settings = {}
            try:
                settings = dict(self.session().get_default_settings(base_id))
            except Exception:  # noqa: BLE001
                pass
            for k in ("model_type", "settings_version", "prompt_enhancer"):
                settings.pop(k, None)
            settings.update(e.get("settings") or {})  # a suggestion's own defaults (steps, guidance...)
            base = self.model_def(base_id) or {}
            model = {"name": e["name"], "architecture": base.get("architecture") or base_id,
                     "description": f"Added in Reverie from {e['source_url']}",
                     "URLs": [e["files"]["URLs"]], "URLs2": [e["files"]["URLs2"]] if "URLs2" in e["files"] else base_id}
            if "URLs2" not in e["files"] and not base.get("URLs2"):
                model.pop("URLs2")
            if "text_encoder_URLs" in e["files"]:
                model["text_encoder_URLs"] = [e["files"]["text_encoder_URLs"]]
            for key in ("accelerated", "image_outputs"):
                if key in base:
                    model[key] = base[key]
            target = Path.cwd() / "finetunes" / f"{model_id}.json"
            target.parent.mkdir(exist_ok=True)
            target.write_text(json.dumps({"model": model, **settings}, indent=4), encoding="utf-8")
            e["pending"] = False
            self._save_models()
        self.refresh_wangp_models()

    def retry_custom(self, model_id: str) -> None:
        e = next((u for u in self.user_models if u["id"] == model_id and u.get("pending")), None)
        if e is None:
            raise KeyError(model_id)
        folder = self._ckpt_dir() / "reverie" / model_id
        links = e.get("links") or {"URLs": e["source_url"]}
        for did in e["downloads"]:
            d = self.downloads.items.get(did)
            role = did.split(":", 1)[1]
            if d is None or d.status in ("error", "cancelled"):
                url = d.url if d is not None else links.get(role)
                if url:
                    self.downloads.start(did, url, folder / ROLE_DIRS[role], name=d.name if d is not None else None,
                                         on_done=lambda dd, role=role: self._custom_file_done(model_id, role, dd))

    def remove_model(self, model_id: str, delete_files: bool) -> list[str]:
        e = next((u for u in self.user_models if u["id"] == model_id), None)
        if e is None:
            raise KeyError(model_id)
        removed = []
        if e.get("custom"):
            for did in e.get("downloads", []):
                self.downloads.cancel(did)
            if delete_files:
                folder = self._ckpt_dir() / "reverie" / model_id
                if folder.is_dir():
                    removed += [p.name for p in folder.iterdir()]
                    shutil.rmtree(folder)
            target = Path.cwd() / "finetunes" / f"{model_id}.json"
            if target.is_file():
                target.unlink()
                removed.append(target.name)
        self.user_models = [u for u in self.user_models if u["id"] != model_id]
        self._save_models()
        if e.get("custom"):
            self.refresh_wangp_models()
        return removed

    def add_lora(self, url: str, model_id: str) -> dict:
        folder = Path(self.session().get_lora_dir(model_id))
        did = f"lora:{len(self.downloads.items) + 1}:{int(time.time())}"
        d = self.downloads.start(did, url, folder)
        return {"download": d.public(), "folder": str(folder)}

    def civitai_loras(self, model_id: str, query: str = "", sort: str = "downloads", mature: bool = True,
                      cursor: str | None = None) -> dict:
        from . import civitai
        md = self.model_def(model_id)
        if md is None:
            raise ValueError(f"WanGP doesn't know the model {model_id!r}")
        return civitai.search(model_id, md, query=query, sort=sort, mature=mature, cursor=cursor,
                              installed=self.loras(model_id))

    def lora_downloads(self) -> list[dict]:
        return [d.public() for k, d in self.downloads.items.items() if k.startswith("lora:")]

    def loras(self, model_type: str) -> list[str]:
        try:
            return list(self.session().list_loras(model_type).get("loras", []))
        except Exception:  # noqa: BLE001
            return []

    # ------------------------------------------------------------- settings
    def _base_settings(self, model_type: str) -> dict:
        settings = dict(self.session().get_default_settings(model_type))
        settings.pop("settings_version", None)
        return settings

    def image_settings(self, body: dict, ref_path: str | None) -> tuple[dict, dict]:
        model_type = body["model_id"]
        md = self.model_def(model_type) or {}
        s = self._base_settings(model_type)
        if body.get("width") and body.get("height"):
            w, h = int(body["width"]), int(body["height"])
        else:
            w, h = ASPECTS.get(body.get("aspect") or "1:1", ASPECTS["1:1"])
        s.update(model_type=model_type, prompt=body["prompt"], resolution=f"{w}x{h}",
                 batch_size=int(body.get("count") or 1), seed=int(body["seed"]) if body.get("seed") is not None else -1)
        if body.get("negative") and not md.get("no_negative_prompt"):
            s["negative_prompt"] = body["negative"]
        if body.get("steps"):
            s["num_inference_steps"] = int(body["steps"])
        key = self.guidance_key(md)
        if body.get("cfg") is not None and key:
            s[key] = float(body["cfg"])
        if ref_path:
            choices = [c[1] for c in (md.get("image_ref_choices") or {}).get("choices", []) if c[1]]
            s["video_prompt_type"] = "KI" if "KI" in choices or not choices else choices[0]
            s["image_refs"] = [ref_path]
        self._apply_loras(s, body.get("loras") or [])
        self._apply_enhancer(s, md, bool(body.get("enhance")), bool(ref_path))
        return s, {"width": w, "height": h}

    def video_settings(self, body: dict, src_path: str) -> tuple[dict, dict]:
        model_type = body["model_id"]
        md = self.model_def(model_type) or {}
        s = self._base_settings(model_type)
        tiers = VIDEO_TIERS_5B if str(md.get("architecture", "")).startswith("ti2v") or model_type.startswith("ti2v") else VIDEO_TIERS
        seconds = float(body.get("seconds") or 5)
        s.update(model_type=model_type, prompt=body["prompt"], image_prompt_type="S", image_start=[src_path],
                 resolution=tiers.get(body.get("tier") or "480p", tiers["480p"]), video_length=f"{seconds:g}s",
                 seed=int(body["seed"]) if body.get("seed") is not None else -1)
        if body.get("negative") and not md.get("no_negative_prompt"):
            s["negative_prompt"] = body["negative"]
        if body.get("steps"):
            s["num_inference_steps"] = int(body["steps"])
        if body.get("cfg") is not None and self.guidance_key(md):
            s["guidance_scale"] = float(body["cfg"])
            if "guidance2_scale" in s:
                s["guidance2_scale"] = float(body["cfg"])
        self._apply_loras(s, body.get("loras") or [])
        self._apply_enhancer(s, md, bool(body.get("enhance")), True)
        return s, {"resolution": s["resolution"], "seconds": seconds}

    def _apply_enhancer(self, s: dict, md: dict, enhance: bool, with_image: bool) -> None:
        """Turn on WanGP's prompt enhancer for this task. It runs during generation when WanGP's enhancer is
        enabled in Automatic mode (Configuration > Deepy / Prompt Enhancer)."""
        if not enhance or self.llm.available():  # with Reverie's LLM, the job rewrites the prompt itself (_run)
            s["prompt_enhancer"] = ""
            return
        values = []
        try:
            choices, _, _ = self.plugin.get_prompt_enhancer_choices(md, md.get("audio_only", False), int(s.get("image_mode", 0) or 0),
                                                                   True, s.get("video_prompt_type", ""), s)
            values = [v for _, v in choices if v]
        except Exception:  # noqa: BLE001
            pass
        want = "TI" if with_image else "T"
        if values and want not in values:
            want = next((v for v in values if "T" in v and ("I" in v) == with_image), next((v for v in values if "T" in v), values[0]))
        s["prompt_enhancer"] = want

    def enhancer_state(self) -> dict:
        llm = self.llm.status()
        if llm.get("available"):  # Reverie enhances with its own LLM, whatever WanGP's enhancer settings are
            return {"enabled": True, "automatic": True, "engine": "llm", "llm": llm}
        config = getattr(self.plugin, "server_config", None) or {}
        enabled = int(config.get("enhancer_enabled", 0) or 0) > 0
        return {"enabled": enabled, "automatic": enabled and int(config.get("enhancer_mode", 1) or 0) == 0,
                "engine": "wangp", "llm": llm}

    # ------------------------------------------------------ enhance on demand
    # The Enhance button rewrites the prompt in the box, so it can be read and edited before generating. It runs
    # WanGP's configured prompt enhancer (local or external engine) through shared.prompt_enhancer.in_process.
    # A local engine needs the GPU, so Reverie takes WanGP's GPU lock first: it waits while a generation runs, and
    # queued generations wait for it in turn.
    def _enhance_instructions(self, kind: str, model_id: str) -> tuple[str | None, int]:
        is_image = kind == "image"
        instructions, max_tokens = None, 512
        md = self.model_def(model_id) if model_id else None
        resolve = getattr(self.plugin, "resolve_prompt_enhancer_settings", None)
        if md and callable(resolve):
            try:  # model-specific instructions, as WanGP's own enhancer would use for this model
                instructions, max_tokens = resolve(model_id, md, "T", is_image)
            except Exception:  # noqa: BLE001
                instructions, max_tokens = None, 512
        if instructions is None:
            if is_image:
                try:
                    from shared.prompt_enhancer.prompt_enhance_utils import T2I_VISUAL_PROMPT as instructions
                except Exception:  # noqa: BLE001
                    instructions = IMAGE_ENHANCE_INSTRUCTIONS
            else:
                instructions = MOTION_ENHANCE_INSTRUCTIONS
        return instructions, int(max_tokens or 512)

    @staticmethod
    def _enhancer_is_remote(config: dict) -> bool:
        try:
            from shared.remote_llm.config import is_remote_engine, resolve_role_engine
            return bool(is_remote_engine(resolve_role_engine(config, "prompt_enhancer")))
        except Exception:  # noqa: BLE001
            return False

    def enhance_status(self) -> dict:
        with self._enhance_lock:
            return dict(self._enhance) if self._enhance else {"state": "idle"}

    def start_enhance(self, kind: str, model_id: str, text: str) -> dict:
        text = (text or "").strip()
        if not text:
            raise ValueError("Write a prompt first, then press Enhance.")
        if not self.enhancer_state()["enabled"]:
            raise ValueError("WanGP's prompt enhancer is off: pick an engine in WanGP → Configuration → Prompt Enhancer / Deepy.")
        with self._enhance_lock:
            if self._enhance and self._enhance["state"] in ("waiting", "running"):
                raise RuntimeError("An enhancement is already running.")
            task = {"id": uuid.uuid4().hex[:8], "kind": kind, "state": "waiting", "stage": "Starting…",
                    "original": text, "text": "", "error": ""}
            self._enhance = task
            self._enhance_cancel = threading.Event()
        threading.Thread(target=self._run_enhance, args=(task, kind, model_id, text, self._enhance_cancel),
                         name="reverie-enhance", daemon=True).start()
        return dict(task)

    def cancel_enhance(self) -> None:
        with self._enhance_lock:
            if self._enhance and self._enhance["state"] in ("waiting", "running"):
                self._enhance_cancel.set()
                if self._enhance["state"] == "waiting":
                    self._enhance.update(state="cancelled", stage="")

    def _set_enhance(self, task: dict, **kw) -> None:
        with self._enhance_lock:
            if self._enhance is task and task["state"] != "cancelled":
                task.update(kw)

    def _llm_rewrite(self, kind: str, text: str, **kw) -> str:
        system = IMAGE_ENHANCE_INSTRUCTIONS if kind == "image" else MOTION_ENHANCE_INSTRUCTIONS
        return self.llm.complete(system, text, thinking=False, max_tokens=700, temperature=0.7, **kw)

    def _run_enhance_llm(self, task: dict, kind: str, text: str, cancel: threading.Event) -> None:
        from .llm import Cancelled

        def on_stage(stage: str) -> None:
            self._set_enhance(task, state="waiting" if stage.startswith("Waiting") else "running", stage=stage)
        try:
            result = self._llm_rewrite(kind, text, cancel=cancel, on_stage=on_stage)
            if not cancel.is_set():
                self._set_enhance(task, state="done", stage="", text=result)
        except Cancelled:
            pass
        except Exception as e:  # noqa: BLE001
            self._set_enhance(task, state="error", stage="", error=str(e) or e.__class__.__name__)
        finally:
            with self._enhance_lock:
                if task["state"] in ("waiting", "running") and cancel.is_set():
                    task.update(state="cancelled", stage="")

    def _run_enhance(self, task: dict, kind: str, model_id: str, text: str, cancel: threading.Event) -> None:
        pid, state, locked = "reverie_enhance", None, False
        if self.llm.available():
            self._run_enhance_llm(task, kind, text, cancel)
            return
        try:
            from shared.prompt_enhancer import in_process
            if not in_process.available():
                raise RuntimeError("WanGP's prompt enhancer is off: pick an engine in WanGP → Configuration → Prompt Enhancer / Deepy.")
            instructions, max_tokens = self._enhance_instructions(kind, model_id)
            config = getattr(self.plugin, "server_config", None) or {}
            if not self._enhancer_is_remote(config):
                from shared.utils.process_locks import release_GPU_ressources, try_acquire_GPU_ressources
                try:
                    state = self.plugin.deepy._service._state  # the web UI's state, which holds WanGP's GPU lock
                except Exception as e:  # noqa: BLE001
                    raise RuntimeError("WanGP's web UI isn't ready yet; try again in a moment.") from e
                self._set_enhance(task, stage="Waiting for the current generation to finish…")
                while not try_acquire_GPU_ressources(state, pid, "Reverie Prompt Enhancer"):
                    if cancel.wait(1.0):
                        return
                locked = True
                if cancel.is_set():
                    return
                self._set_enhance(task, state="running", stage="Loading the prompt enhancer (the first use downloads it)…")
            else:
                self._set_enhance(task, state="running", stage="Asking the external engine…")
            import secrets
            out = in_process.enhance([text], instructions, max_tokens, secrets.randbits(31))
            result = (out[0] if isinstance(out, (list, tuple)) and out else out) or ""
            result = str(result).strip()
            if not result:
                raise RuntimeError("The prompt enhancer returned nothing.")
            if cancel.is_set():
                return
            self._set_enhance(task, state="done", stage="", text=result)
        except Exception as e:  # noqa: BLE001
            self._set_enhance(task, state="error", stage="", error=str(e) or e.__class__.__name__)
        finally:
            if locked and state is not None:
                try:
                    release_GPU_ressources(state, pid)
                except Exception:  # noqa: BLE001
                    pass
            with self._enhance_lock:
                if task["state"] in ("waiting", "running") and cancel.is_set():
                    task.update(state="cancelled", stage="")

    @staticmethod
    def _apply_loras(s: dict, loras: list[dict]) -> None:
        if not loras:
            return
        s["activated_loras"] = list(s.get("activated_loras") or []) + [l["name"] for l in loras]
        mults = str(s.get("loras_multipliers") or "").split()
        s["loras_multipliers"] = " ".join(mults + [f"{float(l.get('strength', 1.0)):g}" for l in loras])

    # ----------------------------------------------------------------- jobs
    def submit(self, kind: str, model_id: str, params: dict, settings: dict, parent: str | None = None) -> Job:
        job = Job(id=uuid.uuid4().hex[:12], kind=kind, model_id=model_id, params=params, parent=parent)
        self.jobs[job.id] = job
        self.save()
        # Submitting can wait for WanGP's queue to admit the task, so it happens off the request thread.
        threading.Thread(target=self._run, args=(job, settings), daemon=True, name=f"reverie-{job.id}").start()
        return job

    def _run(self, job: Job, settings: dict) -> None:
        try:
            if job.params.get("enhance") and self.llm.available() and settings.get("prompt"):
                from .llm import Cancelled
                cancel = self._job_cancel.setdefault(job.id, threading.Event())
                job.stage = "Enhancing the prompt with Gemma…"

                def on_stage(stage: str) -> None:
                    job.stage = f"Enhancing the prompt: {stage[0].lower()}{stage[1:]}" if stage else job.stage
                try:
                    kind = "image" if job.kind == "image" else "video"
                    rewritten = self._llm_rewrite(kind, settings["prompt"], cancel=cancel, on_stage=on_stage, release_after=True)
                except Cancelled:
                    job.status = "cancelled"
                    raise
                settings = dict(settings, prompt=rewritten)
                job.final_prompt = rewritten
                job.stage = ""
                if job.status == "cancelled":
                    raise Cancelled()
            self.llm.yield_gpu()  # the generation needs the GPU: unload the LLM if it is idle
            handle = self.session().submit_task(settings, callbacks=_Callbacks(job, self))
            self._handles[job.id] = handle
            if job.status == "cancelled":
                handle.cancel()
            result = handle.result()
            files = [str(f) for f in (getattr(result, "generated_files", None) or [])]
            job.outputs = [{"path": f, "media": "video" if f.lower().endswith(VIDEO_EXT) else "image",
                            "name": Path(f).name} for f in files]
            if files and job.params.get("enhance") and not job.final_prompt:
                job.final_prompt = self._saved_prompt(files[0])
            errors = list(getattr(result, "errors", None) or [])
            if getattr(result, "success", False) and files:
                job.status = "done"
            elif job.status != "cancelled":
                cancelled = any(getattr(e, "stage", "") == "cancelled" for e in errors)
                job.status = "cancelled" if cancelled else ("done" if files else "error")
                job.error = "; ".join(getattr(e, "message", str(e)) for e in errors)[:2000] or ("" if files else "finished without outputs")
        except Exception as e:  # noqa: BLE001
            if job.status != "cancelled":
                job.status, job.error = "error", str(e) or e.__class__.__name__
        self._job_cancel.pop(job.id, None)
        job.progress = 1.0 if job.status == "done" else job.progress
        job.finished = time.time()
        self._handles.pop(job.id, None)
        self.save()

    @staticmethod
    def _saved_prompt(path: str) -> str:
        """The prompt recorded in an output's metadata (after prompt enhancement)."""
        try:
            if path.lower().endswith(VIDEO_EXT):
                from shared.utils.video_metadata import read_metadata_from_video
                meta = read_metadata_from_video(path)
            else:
                from shared.utils.audio_video import read_image_metadata
                meta = read_image_metadata(path)
            return str((meta or {}).get("prompt") or "")
        except Exception:  # noqa: BLE001
            return ""

    def cancel(self, job_id: str) -> None:
        job = self.jobs[job_id]
        if job.status in ("queued", "running"):
            job.status = "cancelled"
            if job_id in self._job_cancel:
                self._job_cancel[job_id].set()
            handle = self._handles.get(job_id)
            if handle is not None:
                handle.cancel()
        self.save()

    def remove(self, job_id: str) -> None:
        self.jobs.pop(job_id, None)
        self.save()

    def list_jobs(self) -> list[dict]:
        return [j.public() for j in sorted(self.jobs.values(), key=lambda j: j.created, reverse=True)]

    def output_path(self, job_id: str, index: int) -> Path | None:
        job = self.jobs.get(job_id)
        if job is None or not (0 <= index < len(job.outputs)):
            return None
        p = Path(job.outputs[index]["path"])
        return p if p.is_file() else None

    # ---------------------------------------------------------- persistence
    def _load_jobs(self) -> None:
        if not self.jobs_file.exists():
            return
        try:
            for d in json.loads(self.jobs_file.read_text(encoding="utf-8")):
                j = Job(**d)
                if j.status in ("queued", "running"):
                    j.status, j.error = "error", "WanGP restarted while this job was running"
                self.jobs[j.id] = j
        except Exception as e:  # noqa: BLE001
            print(f"[Reverie] could not read {self.jobs_file}: {e}")

    def save(self) -> None:
        with self._save_lock:
            keep = sorted(list(self.jobs.values()), key=lambda j: j.created)[-500:]
            tmp = self.jobs_file.with_suffix(".tmp")
            tmp.write_text(json.dumps([j.public() for j in keep]), encoding="utf-8")
            tmp.replace(self.jobs_file)

    def save_upload(self, data: bytes) -> Path:
        from PIL import Image
        import io
        with Image.open(io.BytesIO(data)) as im:
            im.load()
            path = self.uploads / f"upload_{uuid.uuid4().hex[:10]}.png"
            im.convert("RGB").save(path, "PNG")
        return path

    def disk(self) -> dict:
        du = shutil.disk_usage(self.data_dir)
        return {"disk_free_gb": round(du.free / 1e9, 1), "disk_total_gb": round(du.total / 1e9, 1)}
