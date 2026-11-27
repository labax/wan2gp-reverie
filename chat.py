"""Reverie's chat: a direct conversation with WanGP's configured LLM engine, through Deepy.

Deepy runs on the engine chosen in WanGP's Configuration > Deepy / Prompt Enhancer (a local Qwen/Inkling
model, or Codex / Claude Code / OpenCode). Each Reverie chat is a Deepy session kept in its own folder, so it
survives restarts; its media go to the Reverie gallery workspace.
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path

INSTRUCTIONS = (
    "You are chatting inside Reverie, a WanGP app that turns prompts into images (FLUX) and animates them "
    "with Wan 2.2. When the user asks you to write a prompt, end your reply with the final prompt alone in "
    "your last message, with no preamble, so it can be pasted straight into Reverie."
)


class ChatService:
    def __init__(self, plugin, root: Path, workspace_id) -> None:
        self.plugin = plugin
        self.root = root / "chat"
        self.root.mkdir(parents=True, exist_ok=True)
        self._workspace_id = workspace_id  # callable: the Reverie gallery workspace id
        self._lock = threading.Lock()
        self.job = None
        self.state = {"status": "idle", "text": "", "reply": "", "error": "", "outputs": []}
        self.live: list[dict] = []  # chat updates of the running job, for Deepy's window
        self.seq = 0
        self.session_id = self._current() or self.new_session()

    # ------------------------------------------------------------- sessions
    def _current(self) -> str | None:
        f = self.root / "current.txt"
        sid = f.read_text().strip() if f.is_file() else ""
        return sid if sid and (self.root / sid).is_dir() else None

    def new_session(self) -> str:
        if self.busy():
            raise RuntimeError("Wait for Deepy's current answer (or stop it) before starting a new chat.")
        sid = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
        (self.root / sid).mkdir(parents=True)
        (self.root / "current.txt").write_text(sid)
        self.session_id = sid
        self.state = {"status": "idle", "text": "", "reply": "", "error": "", "outputs": []}
        self.live, self.seq = [], self.seq + 1
        return sid

    def session_dir(self) -> Path:
        return self.root / self.session_id

    def updates(self, after: int) -> dict:
        """Deepy's saved conversation since `after` (a position in its journal), for its window."""
        from shared.deepy.session_store import read_ui_updates
        return read_ui_updates(self.session_dir(), after=after)

    # ---------------------------------------------------------------- state
    def availability(self) -> dict:
        try:
            deepy = self.plugin.deepy
        except RuntimeError as e:
            return {"available": False, "reason": str(e), "type": None}
        reason = deepy.unavailable_reason
        return {"available": not reason, "reason": reason, "type": deepy.deepy_type if not reason else None}

    def busy(self) -> bool:
        return self.state["status"] in ("queued", "running")

    def snapshot(self, since: int) -> dict:
        with self._lock:
            live = [e for e in self.live if e["n"] > since]
            return {**self.state, "session": self.session_id, "live": live, "last": self.live[-1]["n"] if self.live else since}

    # ---------------------------------------------------------------- sends
    def send(self, text: str, media: list[str]) -> None:
        if self.busy():
            if self.job is not None and self.state["status"] == "running":
                self.job.steer(text)  # a message while Deepy works: it applies it at its next step
                return
            raise RuntimeError("Deepy hasn't started your previous message yet.")
        avail = self.availability()
        if not avail["available"]:
            raise RuntimeError(avail["reason"] or "Deepy is not available.")
        with self._lock:
            self.state = {"status": "queued", "text": "", "reply": "", "error": "", "outputs": []}
        threading.Thread(target=self._run, args=(text, media), daemon=True, name="reverie-chat").start()

    def _run(self, text: str, media: list[str]) -> None:
        deepy = self.plugin.deepy
        try:
            job = deepy.run(text, media=media, session_dir=str(self.session_dir()), workspace=self._workspace_id(),
                            title="Reverie chat", instructions=INSTRUCTIONS)
            job.chat_events = True
            self.job = job
            for event in job.events():
                kind, data = event.kind, event.data
                with self._lock:
                    if kind == "started":
                        self.state["status"] = "running"
                    elif kind == "chat" and data is not None:
                        self.seq += 1
                        self.live.append({"n": self.seq, "data": data})
                        del self.live[:-400]
                    elif kind == "text" and isinstance(data, dict):
                        self.state["reply"] = data.get("last") or self.state["reply"]
                    elif kind == "output" and isinstance(data, dict):
                        self.state["outputs"].append({"path": data.get("path"), "kind": data.get("kind"), "name": data.get("name")})
            result = job.result()
            with self._lock:
                self.state["status"] = getattr(result, "status", "done")
                self.state["reply"] = getattr(result, "reply", "") or self.state["reply"]
                self.state["error"] = getattr(result, "error", "") or ""
        except Exception as e:  # noqa: BLE001
            with self._lock:
                self.state["status"], self.state["error"] = "error", str(e)
        finally:
            job, self.job = self.job, None
            if job is not None:
                try:
                    job.close()  # the session folder keeps the conversation
                except Exception:  # noqa: BLE001
                    pass

    def stop(self) -> None:
        if self.job is not None:
            self.job.cancel()

    def sessions(self) -> list[dict]:
        out = []
        for d in sorted((p for p in self.root.iterdir() if p.is_dir()), reverse=True)[:30]:
            title = ""
            try:
                title = json.loads((d / "session.json").read_text(encoding="utf-8")).get("title", "")
            except Exception:  # noqa: BLE001
                pass
            out.append({"id": d.name, "title": title or d.name, "current": d.name == self.session_id})
        return out

    def open(self, sid: str) -> None:
        if self.busy():
            raise RuntimeError("Wait for Deepy's current answer (or stop it) before switching chats.")
        if not (self.root / sid).is_dir() or "/" in sid or ".." in sid:
            raise KeyError(sid)
        self.session_id = sid
        (self.root / "current.txt").write_text(sid)
        self.state = {"status": "idle", "text": "", "reply": "", "error": "", "outputs": []}
        self.live, self.seq = [], self.seq + 1
