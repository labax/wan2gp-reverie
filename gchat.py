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
MODES = ("writer", "plain")  # writer: the prompt-writer instructions; plain: an ordinary conversation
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
    def system_prompt(self) -> str:
        saved = self.dir / "system.txt"
        if saved.exists():
            return saved.read_text(encoding="utf-8")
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

    def set_system_prompt(self, text: str | None) -> None:
        saved = self.dir / "system.txt"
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
        plain = chat.get("mode", "writer") == "plain"
        system = (os.environ.get("REVERIE_CHAT_PLAIN_SYSTEM", "").strip() or PLAIN_SYSTEM) if plain else self.system_prompt()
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
