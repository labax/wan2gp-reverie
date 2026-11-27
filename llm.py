"""Reverie's prompt-writer LLM: a llama.cpp server started on demand on the same GPU as WanGP.

vast/llm-setup.sh installs llama-server and downloads one GGUF model. While Reverie needs the model it:
  1. takes WanGP's GPU lock (waits while a generation runs; WanGP's own GPU residents are released by the lock),
  2. moves WanGP's models out of VRAM (they stay in RAM; MMGP brings them back at their next forward),
  3. starts llama-server with the model fully on the GPU, and answers from it.
The server is stopped, and the lock given back, once it has been idle for a while or as soon as a generation is
waiting in WanGP's queue, so image and video models always get the whole GPU.
"""
from __future__ import annotations

import gc
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable

GPU_PROCESS_ID = "reverie_llm"
GPU_PROCESS_NAME = "Reverie prompt writer (Gemma)"
_THINK_RE = re.compile(r"<think>.*?</think>\s*", re.S)


class LLMError(RuntimeError):
    pass


class Cancelled(Exception):
    pass


class LLMManager:
    def __init__(self, plugin, data_dir: Path) -> None:
        self.plugin = plugin
        self.log_path = data_dir / "llm-server.log"
        workspace = Path(os.environ.get("WORKSPACE", "/workspace"))
        self.root = Path(os.environ.get("REVERIE_LLM_DIR", str(workspace / "models" / "reverie-llm")))
        self.server_bin = Path(os.environ.get("REVERIE_LLAMA_SERVER", "/opt/llama.cpp/llama-server"))
        self.port = int(os.environ.get("REVERIE_LLM_PORT", "18310"))
        self.ctx = int(os.environ.get("REVERIE_LLM_CTX", "16384"))
        self.idle_seconds = float(os.environ.get("REVERIE_LLM_IDLE", "90"))
        self.extra_args = os.environ.get("REVERIE_LLM_ARGS", "").split()
        self.enabled = os.environ.get("REVERIE_LLM_MODEL", None) != ""  # an empty value turns the LLM off
        self._proc: subprocess.Popen | None = None
        self._lock = threading.RLock()  # start / stop of the server and the GPU lock
        self._busy = 0
        self._last_used = 0.0
        self._gpu_state = None
        self._yield = threading.Event()  # a generation wants the GPU: unload as soon as no request runs
        self.stage = ""
        threading.Thread(target=self._watch, name="reverie-llm-watch", daemon=True).start()

    # ------------------------------------------------------------- status
    def _read_json(self, name: str) -> dict:
        try:
            return json.loads((self.root / name).read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return {}

    def model_path(self) -> Path | None:
        info = self._read_json("model.json")
        path = Path(info["path"]) if info.get("path") else None
        return path if path and path.is_file() else None

    def model_name(self) -> str:
        info = self._read_json("model.json") or self._read_json("status.json")
        repo = info.get("repo", "")
        name = repo.split("/")[-1].removesuffix("-GGUF").removesuffix("-i1")
        return f"{name} ({info.get('quant', '')})".strip() if name else ""

    def available(self) -> bool:
        return self.enabled and self.server_bin.is_file() and self.model_path() is not None

    def status(self) -> dict:
        if not self.enabled:
            return {"state": "off", "available": False}
        st = self._read_json("status.json")
        avail = self.available()
        out = {"available": avail, "state": "ready" if avail else st.get("state", "absent"),
               "message": "" if avail else st.get("message", ""), "model": self.model_name(),
               "loaded": self.loaded(), "stage": self.stage}
        if not avail and st.get("state") == "downloading" and st.get("total_bytes"):
            done = sum(f.stat().st_size for f in self.root.rglob("*") if f.is_file() and (f.suffix in (".gguf", ".incomplete")))
            out["progress"] = min(1.0, done / max(1, st["total_bytes"]))
        if avail and not self.server_bin.is_file():
            out.update(available=False, state="error", message="llama-server is missing")
        return out

    def loaded(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    # ---------------------------------------------------- GPU coordination
    def _webui_state(self):
        try:
            return self.plugin.deepy._service._state  # WanGP web UI state: holds the GPU lock and the queue
        except Exception as e:  # noqa: BLE001
            raise LLMError("WanGP's web UI isn't ready yet; try again in a moment.") from e

    def _generation_waiting(self) -> bool:
        if self._yield.is_set():
            return True
        try:
            gen = (self._gpu_state or {}).get("gen") or {}
            return bool(gen.get("queue"))
        except Exception:  # noqa: BLE001
            return False

    def _acquire_gpu(self, cancel: threading.Event | None, on_stage: Callable[[str], None]) -> None:
        from shared.utils.process_locks import try_acquire_GPU_ressources
        state = self._webui_state()
        waiting = False
        while not try_acquire_GPU_ressources(state, GPU_PROCESS_ID, GPU_PROCESS_NAME):
            if not waiting:
                on_stage("Waiting for the current generation to finish…")
                waiting = True
            if cancel is not None and cancel.wait(1.0):
                raise Cancelled()
            if cancel is None:
                time.sleep(1.0)
        self._gpu_state = state

    def _release_gpu(self) -> None:
        state, self._gpu_state = self._gpu_state, None
        if state is None:
            return
        try:
            from shared.utils.process_locks import release_GPU_ressources
            release_GPU_ressources(state, GPU_PROCESS_ID)
        except Exception:  # noqa: BLE001
            pass

    def _free_wangp_vram(self) -> None:
        """Move WanGP's loaded models out of VRAM so the LLM fits. They stay in RAM and reload on their next use."""
        wgp = getattr(getattr(self.plugin, "get_model_def", None), "__globals__", {}) or {}
        for name in ("offloadobj", "enhancer_offloadobj"):
            obj = wgp.get(name)
            if obj is not None:
                try:
                    obj.unload_all()
                except Exception:  # noqa: BLE001
                    pass
        registry = wgp.get("offload_registry")
        if registry is not None:
            try:
                registry.unload_vram()
            except Exception:  # noqa: BLE001
                pass
        gc.collect()
        try:
            import torch
            if torch.cuda.is_available():
                torch.cuda.synchronize()
                torch.cuda.empty_cache()  # hand the cached blocks back to the driver, for the llama.cpp process
        except Exception:  # noqa: BLE001
            pass

    # ----------------------------------------------------------- server
    def _env(self) -> dict:
        env = dict(os.environ)
        libs = [str(self.server_bin.parent)]
        for base in sys.path:  # the CUDA runtime and cuBLAS wheels that WanGP's torch already uses
            nv = Path(base) / "nvidia"
            if nv.is_dir():
                libs += [str(p) for p in sorted(nv.glob("*/lib")) if p.is_dir()]
        env["LD_LIBRARY_PATH"] = ":".join(libs + [env.get("LD_LIBRARY_PATH", "")]).rstrip(":")
        return env

    def _url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def _healthy(self) -> bool:
        try:
            with urllib.request.urlopen(self._url("/health"), timeout=2) as r:
                return r.status == 200
        except Exception:  # noqa: BLE001
            return False

    def _start_server(self, cancel: threading.Event | None, on_stage: Callable[[str], None]) -> None:
        model = self.model_path()
        if model is None:
            raise LLMError("The prompt-writer model isn't downloaded yet.")
        on_stage("Loading Gemma on the GPU…")
        cmd = [str(self.server_bin), "-m", str(model), "--host", "127.0.0.1", "--port", str(self.port),
               "-c", str(self.ctx), "-ngl", "999", "--jinja", *self.extra_args]
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        log = open(self.log_path, "ab")
        log.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} {' '.join(cmd)}\n".encode())
        self._proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, env=self._env(), start_new_session=True)
        log.close()
        deadline = time.time() + 900
        while time.time() < deadline:
            if self._proc.poll() is not None:
                raise LLMError("Gemma's server stopped while loading: " + self._log_tail())
            if self._healthy():
                return
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            time.sleep(0.5)
        raise LLMError("Gemma took too long to load.")

    def _log_tail(self, n: int = 6) -> str:
        try:
            lines = self.log_path.read_text(encoding="utf-8", errors="replace").strip().splitlines()
            return " | ".join(l.strip() for l in lines[-n:] if l.strip())[-600:]
        except Exception:  # noqa: BLE001
            return "see llm-server.log"

    def _stop_server(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(10)

    def unload(self) -> None:
        with self._lock:
            self._stop_server()
            self._release_gpu()
            self._yield.clear()
            self.stage = ""

    def yield_gpu(self) -> None:
        """A generation is about to be queued: unload as soon as no request is running."""
        if self.loaded() or self._gpu_state is not None:
            self._yield.set()

    def _watch(self) -> None:
        while True:
            time.sleep(1.0)
            try:
                if self._busy or (not self.loaded() and self._gpu_state is None):
                    continue
                idle = time.time() - self._last_used > self.idle_seconds
                if idle or self._generation_waiting() or not self.loaded():
                    with self._lock:
                        if not self._busy:
                            self._stop_server()
                            self._release_gpu()
                            self._yield.clear()
                            self.stage = ""
            except Exception:  # noqa: BLE001
                pass

    def _ensure_loaded(self, cancel: threading.Event | None, on_stage: Callable[[str], None]) -> None:
        with self._lock:
            if self.loaded() and self._gpu_state is not None:
                return
            if self._gpu_state is None:
                self._acquire_gpu(cancel, on_stage)
            try:
                self._free_wangp_vram()
                self._start_server(cancel, on_stage)
            except BaseException:
                self._stop_server()
                self._release_gpu()
                raise

    # ---------------------------------------------------------- requests
    def chat(self, messages: list[dict], *, thinking: bool = True, max_tokens: int = 2048, temperature: float = 0.8,
             cancel: threading.Event | None = None, on_stage: Callable[[str], None] | None = None,
             on_delta: Callable[[str, str], None] | None = None, release_after: bool = False) -> tuple[str, str]:
        """Stream a chat completion. on_delta(content_so_far, reasoning_so_far). Returns (content, reasoning)."""
        if not self.available():
            raise LLMError("The prompt-writer model isn't installed on this instance.")
        stage = on_stage or (lambda _s: None)

        def set_stage(s: str) -> None:
            self.stage = s
            stage(s)

        with self._lock:
            self._busy += 1
        try:
            self._ensure_loaded(cancel, set_stage)
            set_stage("Thinking…" if thinking else "Writing…")
            body = {"messages": messages, "stream": True, "max_tokens": max_tokens, "temperature": temperature,
                    "top_k": 64, "top_p": 0.95, "min_p": 0.05, "repeat_penalty": 1.05, "repeat_last_n": 64,
                    "chat_template_kwargs": {"enable_thinking": bool(thinking)}}
            req = urllib.request.Request(self._url("/v1/chat/completions"), data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"})
            content, reasoning = "", ""
            try:
                with urllib.request.urlopen(req, timeout=600) as resp:
                    for raw in resp:
                        if cancel is not None and cancel.is_set():
                            raise Cancelled()
                        line = raw.decode("utf-8", "replace").strip()
                        if not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            break
                        try:
                            delta = json.loads(data)["choices"][0].get("delta") or {}
                        except Exception:  # noqa: BLE001
                            continue
                        r, c = delta.get("reasoning_content") or "", delta.get("content") or ""
                        if r:
                            reasoning += r
                        if c:
                            if not content:
                                set_stage("Writing…")
                            content += c
                        if (r or c) and on_delta:
                            on_delta(content, reasoning)
            except urllib.error.HTTPError as e:
                raise LLMError(f"Gemma's server answered {e.code}: {e.read().decode('utf-8', 'replace')[:300]}") from e
            except (urllib.error.URLError, ConnectionError) as e:
                raise LLMError(f"Lost the connection to Gemma's server: {e}") from e
            content = _THINK_RE.sub("", content).strip()
            return content, reasoning.strip()
        finally:
            with self._lock:
                self._busy -= 1
                self._last_used = time.time()
                if release_after and not self._busy:
                    self._stop_server()
                    self._release_gpu()
                    self._yield.clear()
                self.stage = ""

    def complete(self, system: str, user: str, **kw) -> str:
        content, _ = self.chat([{"role": "system", "content": system}, {"role": "user", "content": user}], **kw)
        if not content:
            raise LLMError("Gemma returned nothing.")
        return content
