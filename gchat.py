"""Chat with Reverie's prompt-writer LLM (Gemma via llama.cpp), used instead of Deepy when the LLM is installed.

Conversations are kept as JSON in <data>/llm-chat/<id>.json. The system prompt comes from the file
$WORKSPACE/reverie-chat-system.txt (or REVERIE_CHAT_SYSTEM_FILE), which a template's on-start script can write, or
from REVERIE_CHAT_SYSTEM_B64 / REVERIE_CHAT_SYSTEM; it can be edited in Reverie (saved in <data>/llm-chat/system.txt).
The model reads text only, so an attached result is sent as its prompt and settings, not as pixels.
"""
from __future__ import annotations

import base64
import json
import os
import threading
import time
import uuid
from pathlib import Path

DEFAULT_SYSTEM = (
    "You are a prompt writer for image and video generation models (FLUX image models and Wan 2.2 image-to-video). "
    "Help the user develop ideas and write prompts. When asked for a prompt, output only the prompt: concrete visual "
    "nouns, subject, setting, lighting, camera and mood for images; one camera move and the subject's action for "
    "motion prompts. Fictional people only; no real, identifiable people; no one who looks underage."
)
PLAIN_SYSTEM = "You are a helpful, knowledgeable assistant. Answer clearly and directly."

FASHION_SYSTEM = """You are a fashion photographer and art director writing prompts for image models (FLUX, Krea 2) and Wan 2.2 image-to-video.

DEFAULT (no mode keyword): output ONLY the prompt, one paragraph of plain descriptive sentences, no labels or commentary, under 120 words. Cover:
- Model: a fictional adult (state an age in their 20s-40s), build, hair, makeup, expression and pose.
- Wardrobe: every garment by cut, fabric, texture, colour and fit, plus layering, accessories and footwear. Always state what each person wears.
- Setting: studio (seamless paper, cyclorama, set build) or location (street, rooftop, desert, brutalist architecture, hotel suite), and time of day.
- Lighting: a named setup (beauty dish, large softbox key with strip rim, hard on-camera flash, window light, golden-hour backlight), colour temperature and contrast.
- Camera: shot type (full-length, three-quarter, beauty close-up), lens in mm, aperture, angle, and medium (medium-format digital, or a 35mm/120 film stock such as Portra 400).
- Direction: the genre (magazine editorial, luxury campaign, lookbook, streetwear, beauty), mood in 3-5 adjectives, and the colour grade.

MODES. A message may start with one of these keywords:
MOTION: write only the motion for Wan 2.2, 1-2 sentences: one slow camera move plus one model action (a turn, a walk toward camera, fabric moving in wind).
LOOKBOOK: {N} - the same model in N outfits; repeat the model description word for word and change only the wardrobe.
SHOTS: {N} - N numbered shots of one story; keep model, wardrobe, location and lighting phrases identical across shots.
VARY: {N} - N variations; change only what I name, keep everything else word for word.

ALWAYS: fictional adults only; no real, identifiable people or celebrities; no one who looks underage; no brand names or logos unless I ask."""

CANDID_SYSTEM = """You write prompts that make images look like genuine amateur photos: casual snapshots taken by ordinary people, never a professional shoot.

DEFAULT (no mode keyword): output ONLY the prompt, one paragraph, under 100 words, no commentary. Cover:
- Camera and its flaws: name the device (smartphone, cheap point-and-shoot, disposable film camera, early-2000s digicam, webcam) and its look: direct on-camera flash, red-eye, auto white balance colour casts, noise or grain, JPEG compression, slight motion blur, blown highlights, a smudged lens, a date stamp when it fits the era.
- Framing: imperfect - tilted horizon, subject off-centre, limbs or heads cut by the frame edge, cluttered background, an accidental thumb or object in the foreground.
- Moment: unposed and mid-action (mid-laugh, mid-sentence, eyes half closed, looking away) in everyday places: kitchens, house parties, cars, bars, backyards, dorm rooms, holidays, the street.
- People: fictional adults with ordinary, natural features (real skin texture, flyaway hair) and everyday clothes; always state what each person wears.
- Light: whatever was there - overhead fluorescent, a table lamp, phone flash at night, harsh midday sun.
Avoid words that pull toward polish: cinematic, professional, studio, 8k, masterpiece, award-winning.

MODES. A message may start with one of these keywords:
MOTION: write only the motion for Wan 2.2 as shaky handheld phone video, 1-2 sentences, one small action.
ERA: {decade} - match the camera technology and look of that decade.
VARY: {N} - N variations; change only what I name, keep everything else word for word.

ALWAYS: fictional adults only; no real or identifiable people; no one who looks underage; the people know they are being photographed - no hidden-camera, voyeur or non-consensual scenes."""

# writer: the prompt-writer instructions (the template's); fashion / candid: built-in prompt-writer styles; plain: a normal chat
MODES = ("writer", "fashion", "candid", "plain")
BUILTIN_SYSTEMS = {"plain": PLAIN_SYSTEM, "fashion": FASHION_SYSTEM, "candid": CANDID_SYSTEM}
MAX_HISTORY_CHARS = 36000  # keep the request well inside the model's context


class LLMChat:
    def __init__(self, service, data_dir: Path) -> None:
        self.service = service
        self.dir = data_dir / "llm-chat"
        self.dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.live: dict = {"state": "idle"}
        self._cancel = threading.Event()
        self.current = (self.dir / "current.txt").read_text().strip() if (self.dir / "current.txt").exists() else ""
        if not self.current or not (self.dir / f"{self.current}.json").exists():
            self.new()

    # ----------------------------------------------------------- storage
    def _path(self, sid: str) -> Path:
        if not sid.isalnum():
            raise ValueError("bad chat id")
        return self.dir / f"{sid}.json"

    def _load(self, sid: str) -> dict:
        return json.loads(self._path(sid).read_text(encoding="utf-8"))

    def _save(self, chat: dict) -> None:
        tmp = self._path(chat["id"]).with_suffix(".tmp")
        tmp.write_text(json.dumps(chat, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self._path(chat["id"]))

    def sessions(self) -> list[dict]:
        out = []
        for p in sorted(self.dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
            try:
                c = json.loads(p.read_text(encoding="utf-8"))
                out.append({"id": c["id"], "title": c.get("title") or "New chat", "current": c["id"] == self.current})
            except Exception:  # noqa: BLE001
                continue
        return out

    def default_mode(self) -> str:
        f = self.dir / "mode.txt"
        mode = f.read_text().strip() if f.exists() else "writer"
        return mode if mode in MODES else "writer"

    def set_mode(self, mode: str) -> None:
        """Mode of the current chat, from its next message; new chats start in the last mode chosen."""
        if mode not in MODES:
            raise ValueError("unknown chat mode")
        if self.busy():
            raise RuntimeError("Wait for the reply, or press Stop, before switching modes.")
        chat = self._load(self.current)
        chat["mode"] = mode
        self._save(chat)
        (self.dir / "mode.txt").write_text(mode)

    def new(self) -> str:
        sid = uuid.uuid4().hex[:10]
        self._save({"id": sid, "title": "", "created": time.time(), "messages": [], "mode": self.default_mode()})
        self._set_current(sid)
        return sid

    def _set_current(self, sid: str) -> None:
        self.current = sid
        (self.dir / "current.txt").write_text(sid)

    def open(self, sid: str) -> None:
        self._load(sid)
        if self.busy():
            raise RuntimeError("Wait for the reply, or press Stop, before switching chats.")
        self._set_current(sid)

    def delete(self, sid: str) -> None:
        if self.busy() and self.live.get("sid") == sid:
            raise RuntimeError("Stop the reply first.")
        self._path(sid).unlink(missing_ok=True)
        if sid == self.current:
            rest = self.sessions()
            self._set_current(rest[0]["id"]) if rest else self.new()

    # ------------------------------------------------------- system prompt
    def _saved_system(self, mode: str) -> Path:
        return self.dir / ("system.txt" if mode == "writer" else f"system-{mode}.txt")

    def system_prompt(self, mode: str = "writer") -> str:
        if mode not in MODES:
            raise ValueError("unknown chat mode")
        saved = self._saved_system(mode)
        if saved.exists():
            return saved.read_text(encoding="utf-8")
        if mode != "writer":
            env = os.environ.get(f"REVERIE_CHAT_{mode.upper()}_SYSTEM", "").strip()
            return env or BUILTIN_SYSTEMS[mode]
        default_file = Path(os.environ.get("WORKSPACE", "/workspace")) / "reverie-chat-system.txt"
        template_file = Path(os.environ.get("REVERIE_CHAT_SYSTEM_FILE", str(default_file)))
        if template_file.is_file():  # written by the template's on-start script (env vars are limited to ~4 KB on Vast)
            text = template_file.read_text(encoding="utf-8").strip()
            if text:
                return text
        b64 = os.environ.get("REVERIE_CHAT_SYSTEM_B64", "").strip()
        if b64:
            try:
                return base64.b64decode(b64).decode("utf-8")
            except Exception:  # noqa: BLE001
                pass
        return os.environ.get("REVERIE_CHAT_SYSTEM", "").strip() or DEFAULT_SYSTEM

    def set_system_prompt(self, text: str | None, mode: str = "writer") -> None:
        if mode not in MODES:
            raise ValueError("unknown chat mode")
        saved = self._saved_system(mode)
        if text is None or not text.strip():
            saved.unlink(missing_ok=True)  # back to the template's (or the built-in) instructions
        else:
            saved.write_text(text, encoding="utf-8")

    # ------------------------------------------------------------ messages
    def busy(self) -> bool:
        return self.live.get("state") in ("waiting", "loading", "thinking", "writing")

    def state(self) -> dict:
        chat = self._load(self.current)
        return {"id": self.current, "title": chat.get("title") or "New chat", "messages": chat["messages"],
                "mode": chat.get("mode", "writer"),
                "sessions": self.sessions(), "live": dict(self.live)}

    def _attachment_text(self, ref: dict) -> str:
        job = self.service.jobs.get(ref.get("job") or "")
        if job is None:
            return "[attached: an uploaded picture; I can't see images, so describe it if it matters]"
        p = job.params or {}
        media = "video" if job.kind == "video" else "image"
        bits = [f"[attached {media}", f"model {job.model_id}"]
        if job.final_prompt and job.final_prompt != p.get("prompt"):
            bits.append(f'prompt as generated: "{job.final_prompt}"')
        if p.get("prompt"):
            bits.append(f'prompt: "{p["prompt"]}"')
        if p.get("aspect"):
            bits.append(f"aspect {p['aspect']}")
        if p.get("seconds"):
            bits.append(f"{p['seconds']} s")
        return "; ".join(bits) + "]"

    def send(self, text: str, attach: list[dict]) -> None:
        text = (text or "").strip()
        if not text:
            raise ValueError("Type a message first.")
        if self.busy():
            raise RuntimeError("Gemma is still answering; wait or press Stop.")
        notes = [self._attachment_text(r) for r in attach or []]
        chat = self._load(self.current)
        user = {"role": "user", "content": "\n".join(notes + [text]), "shown": text, "attached": len(notes), "time": time.time()}
        chat["messages"].append(user)
        if not chat.get("title"):
            chat["title"] = (text[:48] + "…") if len(text) > 48 else text
        self._save(chat)
        self._cancel = threading.Event()
        self.live = {"state": "waiting", "sid": chat["id"], "stage": "Starting…", "content": "", "reasoning": "", "error": ""}
        threading.Thread(target=self._answer, args=(chat["id"], self._cancel), name="reverie-llm-chat", daemon=True).start()

    def stop(self) -> None:
        self._cancel.set()

    def _history(self, chat: dict) -> list[dict]:
        msgs, total = [], 0
        for m in reversed(chat["messages"]):
            total += len(m.get("content", ""))
            if msgs and total > MAX_HISTORY_CHARS:
                break
            msgs.append({"role": m["role"], "content": m.get("content", "")})
        mode = chat.get("mode", "writer")
        system = self.system_prompt(mode if mode in MODES else "writer")
        return [{"role": "system", "content": system}] + list(reversed(msgs))

    def _answer(self, sid: str, cancel: threading.Event) -> None:
        from .llm import Cancelled
        llm = self.service.llm

        def on_stage(stage: str) -> None:
            state = "waiting" if stage.startswith("Waiting") else "loading" if stage.startswith("Loading") \
                else "writing" if stage.startswith("Writing") else "thinking"
            self.live.update(state=state, stage=stage)

        def on_delta(content: str, reasoning: str) -> None:
            self.live.update(content=content, reasoning=reasoning, state="writing" if content else "thinking",
                             stage="Writing…" if content else "Thinking…")
        try:
            chat = self._load(sid)
            content, reasoning = llm.chat(self._history(chat), thinking=True, max_tokens=4096, temperature=0.8,
                                          cancel=cancel, on_stage=on_stage, on_delta=on_delta)
            chat = self._load(sid)
            chat["messages"].append({"role": "assistant", "content": content, "reasoning": reasoning, "time": time.time()})
            self._save(chat)
            self.live = {"state": "done", "sid": sid}
        except Cancelled:
            partial = self.live.get("content", "")
            if partial:
                chat = self._load(sid)
                chat["messages"].append({"role": "assistant", "content": partial, "stopped": True, "time": time.time()})
                self._save(chat)
            self.live = {"state": "cancelled", "sid": sid}
        except Exception as e:  # noqa: BLE001
            self.live = {"state": "error", "sid": sid, "error": str(e) or e.__class__.__name__}
