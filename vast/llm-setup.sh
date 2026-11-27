#!/bin/bash
# Installs Reverie's prompt-writer LLM on a Vast instance: a CUDA build of llama.cpp's server and one GGUF model.
# provision.sh starts this in the background on first boot; it is safe to run again (finished steps are skipped).
# Nothing is loaded on the GPU here: Reverie starts the server only while it needs the model, then stops it.
#
# Env vars (set them in the Vast template):
#   REVERIE_LLM_MODEL          Hugging Face GGUF repo and quant, "owner/repo:QUANT". Empty disables the LLM.
#                              Default: Gemma 4 31B Grand Horror X INTENSE (i1 imatrix GGUF), Q4_K_M (~19 GB).
#   REVERIE_LLAMA_CPP_VERSION  release tag of unslothai/llama.cpp (the build Vast's llama.cpp image uses)
#   HF_TOKEN                   for gated or private model repos
set -uo pipefail

MODEL_SPEC="${REVERIE_LLM_MODEL-mradermacher/gemma-4-31B-it-Grand-Horror-X-INTENSE-HERETIC-UNCENSORED-Thinking-i1-GGUF:Q4_K_M}"
LLAMA_VERSION="${REVERIE_LLAMA_CPP_VERSION:-b11876-mix-ec42614}"
LLAMA_DIR=/opt/llama.cpp
LLM_DIR="${WORKSPACE:-/workspace}/models/reverie-llm"
STATUS="${LLM_DIR}/status.json"
PY=/venv/main/bin/python
[[ -x "$PY" ]] || PY=python3

mkdir -p "$LLM_DIR"
status() {  # state, message: read by Reverie to show progress in its UI
    "$PY" - "$STATUS" "$1" "$2" <<'PY'
import json, sys, time
path, state, message = sys.argv[1:4]
try:
    data = json.load(open(path))
except Exception:
    data = {}
data.update(state=state, message=message, time=time.time())
json.dump(data, open(path, "w"))
PY
}

if [[ -z "$MODEL_SPEC" ]]; then
    echo "[reverie-llm] REVERIE_LLM_MODEL is empty: no prompt-writer LLM"
    rm -f "$STATUS"
    exit 0
fi

# ------------------------------------------------------------- llama.cpp server
if [[ ! -x "${LLAMA_DIR}/llama-server" ]]; then
    status installing "Installing llama.cpp"
    case "$(dpkg --print-architecture 2>/dev/null || uname -m)" in
        amd64|x86_64) arch=x64 ;;
        arm64|aarch64) arch=arm64 ;;
        *) status error "Unsupported CPU architecture"; exit 1 ;;
    esac
    pkg="app-${LLAMA_VERSION}-linux-${arch}-cuda12-portable.tar.gz"
    base="https://github.com/unslothai/llama.cpp/releases/download/${LLAMA_VERSION}"
    tmp=$(mktemp -d)
    echo "[reverie-llm] downloading ${pkg}"
    if ! curl -fsSL --retry 3 -o "${tmp}/${pkg}" "${base}/${pkg}" || ! curl -fsSL --retry 3 -o "${tmp}/sha.json" "${base}/llama-prebuilt-sha256.json"; then
        status error "Couldn't download llama.cpp ${LLAMA_VERSION}"; rm -rf "$tmp"; exit 1
    fi
    if ! "$PY" - "${tmp}/sha.json" "${tmp}/${pkg}" "$pkg" <<'PY'
import hashlib, json, sys
manifest, path, name = sys.argv[1:4]
want = json.load(open(manifest)).get("artifacts", {}).get(name, {}).get("sha256")
got = hashlib.sha256(open(path, "rb").read()).hexdigest()
sys.exit(0 if want and want == got else f"sha256 mismatch for {name}")
PY
    then
        status error "llama.cpp download failed its checksum"; rm -rf "$tmp"; exit 1
    fi
    mkdir -p "$LLAMA_DIR" && tar -xzf "${tmp}/${pkg}" -C "$LLAMA_DIR" && rm -rf "$tmp"
    echo "[reverie-llm] llama.cpp installed in ${LLAMA_DIR}"
fi

# ---------------------------------------------------------------- GGUF model
repo="${MODEL_SPEC%%:*}"
quant="${MODEL_SPEC#*:}"
[[ "$quant" == "$MODEL_SPEC" ]] && quant="Q4_K_M"
status downloading "Downloading ${repo##*/} (${quant})"
echo "[reverie-llm] downloading ${repo} ${quant} into ${LLM_DIR}"
if ! "$PY" - "$repo" "$quant" "$LLM_DIR" "$STATUS" <<'PY'
import json, os, sys, time
from huggingface_hub import HfApi, hf_hub_download
repo, quant, out, status_path = sys.argv[1:5]
token = os.environ.get("HF_TOKEN") or None
api = HfApi(token=token)
info = api.model_info(repo, files_metadata=True)
q = quant.lower()
files = [s for s in info.siblings if s.rfilename.lower().endswith(".gguf") and "mmproj" not in s.rfilename.lower()
         and (f"-{q}." in s.rfilename.lower() or f".{q}." in s.rfilename.lower() or f"{q}.gguf" in s.rfilename.lower())]
if not files:
    sys.exit(f"no {quant} GGUF file in {repo}")
files.sort(key=lambda s: s.rfilename)  # split files (-00001-of-0000N) load from the first part
total = sum(s.size or 0 for s in files)
status = json.load(open(status_path)) if os.path.exists(status_path) else {}
status.update(repo=repo, quant=quant, total_bytes=total, files=[s.rfilename for s in files], time=time.time())
json.dump(status, open(status_path, "w"))
paths = [hf_hub_download(repo, s.rfilename, local_dir=out, token=token) for s in files]
json.dump({"path": paths[0], "repo": repo, "quant": quant, "files": paths, "bytes": total},
          open(os.path.join(out, "model.json"), "w"), indent=2)
PY
then
    status error "Couldn't download ${repo} (${quant}); see /var/log/reverie-llm.log"
    exit 1
fi
status ready "Ready"
echo "[reverie-llm] ready"
