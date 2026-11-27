"""Reverie for WanGP: a streamlined image -> video studio (a tab, or full screen at /reverie/)."""
from __future__ import annotations

import threading
from pathlib import Path

import gradio as gr

from shared.utils.plugins import WAN2GPPlugin

PlugIn_Name = "Reverie"
PlugIn_Id = "reverie"
WEB_PATH = "/reverie"
PLUGIN_DIR = Path(__file__).resolve().parent


class ReveriePlugin(WAN2GPPlugin):
    def __init__(self):
        super().__init__()
        self.name = PlugIn_Name
        self.version = "1.0.0"
        self.description = "Prompt an image, then animate it: a streamlined FLUX -> Wan 2.2 workflow with a curated model list."
        self._service = None
        self._lock = threading.Lock()

    def setup_ui(self):
        self.request_global("args")
        self.request_global("get_model_def")
        self.request_global("refresh_model_defs")
        self.request_global("server_config")
        self.request_global("get_prompt_enhancer_choices")
        self.request_global("resolve_prompt_enhancer_settings")
        self.add_tab(tab_id=PlugIn_Id, label=PlugIn_Name, component_constructor=self.create_ui)
        self.register_web_app(WEB_PATH, self.create_web_app)

    def data_dir(self) -> Path:
        root = getattr(self.args, "settings", None) or "settings"
        return Path(root).resolve() / "reverie"

    @property
    def service(self):
        with self._lock:
            if self._service is None:
                from .service import ReverieService
                self._service = ReverieService(self, self.data_dir())
            return self._service

    def create_web_app(self):
        from .api import create_app
        return create_app(self.service)

    def create_ui(self):
        # data-src: WanGP's navigation loads the page when the tab is first shown.
        gr.HTML(f"""<div class="wangp-addon-web-view">
  <iframe data-src=".{WEB_PATH}/?embedded=1" title="Reverie" allow="fullscreen; clipboard-write"
          style="width:100%;height:calc(100vh - 150px);min-height:640px;border:0;background:#0e0f13"></iframe>
</div>
""", padding=False)
