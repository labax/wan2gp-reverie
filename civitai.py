"""Search Civitai for LoRAs that fit a WanGP model.

civitai.red lists every model, mature ones included; civitai.com lists only the safe ones. Both share one API.
A WanGP model maps to the Civitai "base models" its LoRAs are published under (a Krea 2 Turbo checkpoint also
takes Krea 2 LoRAs, and so on).
"""
from __future__ import annotations

import re

import httpx

from .downloads import _auth, _token, safe_name

# WanGP architecture -> Civitai base models whose LoRAs load on it (first one is the closest match)
CIVITAI_BASES = {
    "flux3_klein": ["Flux.3 Klein", "Flux.3 Klein-base"],
    "flux3_klein_base": ["Flux.3 Klein-base", "Flux.3 Klein"],
    "flux2_klein_4b": ["Flux.2 Klein 4B", "Flux.2 Klein 4B-base"],
    "flux2_klein_9b": ["Flux.2 Klein 9B", "Flux.2 Klein 9B-base"],
    "flux2_dev": ["Flux.2 D"],
    "flux": ["Flux.1 D", "Flux.1 Krea"],
    "flux_schnell": ["Flux.1 S", "Flux.1 D"],
    "flux_chroma": ["Chroma"],
    "flux_dev_kontext": ["Flux.1 Kontext"],
    "krea2_turbo": ["Krea 2 Turbo", "Krea 2"],
    "krea2_turbo_edit": ["Krea 2 Turbo", "Krea 2"],
    "krea2_raw": ["Krea 2", "Krea 2 Turbo"],
    "krea2_raw_edit": ["Krea 2", "Krea 2 Turbo"],
    "qwen_image_20B": ["Qwen"],
    "qwen_image_edit_20B": ["Qwen"],
    "qwen_image_edit_plus_20B": ["Qwen"],
    "qwen_image_edit_plus2_20B": ["Qwen"],
    "z_image": ["ZImageTurbo", "ZImageBase"],
    "z_image_base": ["ZImageBase", "ZImageTurbo"],
    "hidream_o1": ["HiDream-O1"],
    "hidream_o1_dev": ["HiDream-O1"],
    "i2v_2_2": ["Wan Video 2.2 I2V-A14B"],
    "t2v_2_2": ["Wan Video 2.2 T2V-A14B"],
    "ti2v_2_2": ["Wan Video 2.2 TI2V-5B"],
    "i2v": ["Wan Video 14B i2v 480p", "Wan Video 14B i2v 720p"],
    "t2v": ["Wan Video 14B t2v"],
    "ltx2_22B": ["LTXV2"],
    "ltx2_25_22B": ["LTXV 2.5"],
}
SORTS = {"downloads": "Most Downloaded", "rating": "Highest Rated", "newest": "Newest"}
LORA_TYPES = ("LORA", "LoCon", "DoRA")


def bases_for(model_id: str, model_def: dict | None) -> list[str]:
    arch = (model_def or {}).get("architecture") or model_id
    if model_id in ("flux_krea",):
        return ["Flux.1 Krea", "Flux.1 D"]
    return list(CIVITAI_BASES.get(arch, []))


def _preview(images: list[dict]) -> dict | None:
    for img in images or []:
        url = img.get("url") or ""
        if not url:
            continue
        # Civitai's image CDN resizes on the fly: ask for a card-sized image instead of the original
        url = re.sub(r"/(original=true|width=\d+)/", "/width=450/", url)
        return {"url": url, "video": img.get("type") == "video", "nsfw_level": int(img.get("nsfwLevel") or 0)}
    return None


def search(model_id: str, model_def: dict | None, *, query: str = "", sort: str = "downloads", mature: bool = True,
           cursor: str | None = None, installed: list[str] | None = None, limit: int = 24) -> dict:
    bases = bases_for(model_id, model_def)
    if not bases:
        return {"bases": [], "items": [], "next": None,
                "note": "Civitai has no LoRA category for this model yet."}
    site = "civitai.red" if mature else "civitai.com"
    params: list[tuple[str, str]] = [("limit", str(limit)), ("sort", SORTS.get(sort, SORTS["downloads"])),
                                     ("nsfw", "true" if mature else "false")]
    params += [("types", t) for t in LORA_TYPES] + [("baseModels", b) for b in bases]
    if query.strip():
        params.append(("query", query.strip()))
    if cursor:
        params.append(("cursor", cursor))
    if _token("CIVITAI_TOKEN"):
        params.append(("token", _token("CIVITAI_TOKEN")))
    url = f"https://{site}/api/v1/models"
    r = httpx.get(url, params=params, headers={"User-Agent": "reverie-wangp/1.0", **_auth(url)}, timeout=30, follow_redirects=True)
    if r.status_code >= 400:
        raise RuntimeError(f"Civitai search failed (HTTP {r.status_code})")
    data = r.json()
    have = {n.lower() for n in installed or []}
    items = []
    for m in data.get("items", []):
        versions = []
        for v in m.get("modelVersions") or []:
            if v.get("baseModel") not in bases:
                continue
            files = [f for f in v.get("files") or [] if (f.get("name") or "").lower().endswith((".safetensors", ".gguf"))]
            main = next((f for f in files if f.get("primary")), files[0] if files else None)
            if not main:
                continue
            fname = main.get("name") or ""
            versions.append({
                "id": v.get("id"), "name": v.get("name") or "", "base": v.get("baseModel"),
                "trained_words": [w for w in (v.get("trainedWords") or []) if w][:12],
                "file": fname, "size_mb": round((main.get("sizeKB") or 0) / 1024),
                "download": f"https://{site}/api/download/models/{v.get('id')}",
                "installed": fname.lower() in have or safe_name(fname).lower() in have,
                "early_access": bool(v.get("earlyAccessDeadline")),
                "preview": _preview(v.get("images")),
            })
        if not versions:
            continue
        stats = m.get("stats") or {}
        items.append({
            "id": m.get("id"), "name": m.get("name") or "", "type": m.get("type"),
            "creator": (m.get("creator") or {}).get("username", ""),
            "downloads": stats.get("downloadCount", 0), "likes": stats.get("thumbsUpCount", 0),
            "nsfw": bool(m.get("nsfw")), "tags": (m.get("tags") or [])[:6],
            "page": f"https://{site}/models/{m.get('id')}",
            "preview": next((v["preview"] for v in versions if v["preview"]), None),
            "versions": versions,
        })
    return {"bases": bases, "site": site, "items": items, "next": (data.get("metadata") or {}).get("nextCursor")}
