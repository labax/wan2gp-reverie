# Reverie for WanGP

A streamlined **image → video** app for [WanGP](https://github.com/deepbeepmeep/Wan2GP): prompt an image
with FLUX, press **▶ Animate** on a result, get a Wan 2.2 video. It's a WanGP app plugin, so it runs inside
WanGP, uses WanGP's queue, models and memory management, and is served behind WanGP's own login.

*Reverie uses WanGP by DeepBeepMeep for all generation (WanGP Community License).*

* **Create**: model, prompt, aspect, count, optional LLM prompt enhancement. FLUX.2 / FLUX 3 models also take a
  reference image for edits. ▶ Animate sends any result (or an uploaded picture) to a Wan 2.2 image-to-video model.
* **Chat**: a direct conversation with Reverie's prompt-writer LLM (Gemma 4 31B Grand Horror X by default, see
  below), or with WanGP's Deepy when that LLM isn't installed. Attach results with 💬, then send the last reply
  straight to the image or motion prompt.
* **Models**: **your list starts empty**: nothing is installed until you add it.
  * **Suggestions**: curated WanGP models (FLUX 3 Klein, FLUX.2, FLUX.1, Chroma, Wan 2.2, plus two experimental
    uncensored klein variants). Adding one only lists it; WanGP downloads it the first time you generate with it.
  * **Civitai suggestions**: Dark Beast 3.0, Dark Beast 5C K2T and BF95 Krea2 Dark Realism, all on Krea 2 Turbo
    (FP8 files, about 12.5 GB each). *Add & download* fetches the checkpoint like *Add a model* does, so it needs `CIVITAI_TOKEN`.
    *Dark Beast 3.0 (Hugging Face)* is the same checkpoint from a public Hugging Face repo, so it needs no token.
    Also Real Seduction Krea 2 (V1) and Realistic Photography Uncensored (a turbo-distilled Krea 2 RAW, 20 steps by
    default), both explicit and on Krea 2 Turbo. A suggestion can carry its own default settings (`"settings"`).
  * **Add a model from Hugging Face or Civitai**: paste a checkpoint link and pick the WanGP model it's built on.
    Reverie downloads it (resumable, with `HF_TOKEN` / `CIVITAI_TOKEN`) into `ckpts/reverie/<model>/` and writes a
    WanGP finetune definition, so it appears in WanGP too. Wan 2.2 14B bases take an optional second (low-noise)
    file, and any base can take a replacement text encoder.
  * **Add a LoRA**: downloads into the chosen model's WanGP LoRA folder.
* **Browse Civitai LoRAs** (Create → Advanced → *🔍 Browse Civitai*, in both the image and the animate step): searches
  Civitai for LoRAs published for the selected model's base (a Krea 2 Turbo fine-tune also gets Krea 2 LoRAs, a
  Klein 4B gets Klein 4B and 4B-base LoRAs, Wan 2.2 I2V gets Wan Video 2.2 I2V-A14B LoRAs, …). *Include mature* searches
  civitai.red (everything), otherwise civitai.com (safe only); mature previews are blurred until you click *Show*.
  Sort by downloads, rating or newest, pick a version, then *Download & use*: the LoRA goes into the model's LoRA
  folder and onto the form. *Insert trigger words* puts its trigger words in the prompt. Uses `CIVITAI_TOKEN`.
  * **Any other WanGP model by id**.
  * **Remove**: models added from a link can delete their files too; built-in WanGP models are freed in
    WanGP's **Models Manager** (Alt+M).
* **Gallery**: everything made with Reverie. Results also appear in a **Reverie** workspace in WanGP's gallery.

Open it from WanGP's app bar, or at `/reverie/` on your WanGP address (full screen).

## Prompt-writer LLM (Gemma via llama.cpp)

On Vast, the setup script installs a CUDA build of llama.cpp's server and downloads one GGUF model in the background
(`vast/llm-setup.sh`): by default **Gemma 4 31B Grand Horror X INTENSE (Q4_K_M, about 19 GB)**. Once it's there,
Reverie's ✨ Enhance button, the *Enhance prompt* checkboxes and the Chat tab all use it.

It shares the GPU with WanGP without needing a bigger card. When the model is needed, Reverie takes WanGP's GPU lock
(waiting for a running generation), moves WanGP's models out of VRAM (they stay in RAM) and starts the server. It stops
the server and gives the GPU back after 90 s idle, or within a second when a generation is queued. The first message
after a pause waits for the model to load.

| Variable | Default | Meaning |
|---|---|---|
| `REVERIE_LLM_MODEL` | Gemma 4 31B Grand Horror X, `Q4_K_M` | Hugging Face GGUF `owner/repo:QUANT`; empty turns it off (back to WanGP's enhancer and Deepy) |
| `REVERIE_CHAT_SYSTEM_FILE` | `/workspace/reverie-chat-system.txt` | the Chat tab's instructions; long ones are best written to this file by the template's on-start script, because Vast limits a template's variables to about 4 KB in total. Short ones can go in `REVERIE_CHAT_SYSTEM` (or base64 in `REVERIE_CHAT_SYSTEM_B64`). Editable in Chat → *Instructions for the model*; without any, a generic prompt-writer prompt is used |
| `REVERIE_LLM_IDLE` | `90` | seconds before an idle model is unloaded |
| `REVERIE_LLM_CTX` | `16384` | context length |
| `REVERIE_LLM_ARGS` |  | extra `llama-server` arguments |
| `REVERIE_LLAMA_CPP_VERSION` | `b11876-mix-ec42614` | build of [unslothai/llama.cpp](https://github.com/unslothai/llama.cpp) (the one Vast's llama.cpp image uses) |

The Chat tab has four modes, per conversation; new chats start in the last mode used:

* **Prompt writer**: the instructions above (the template's).
* **Fashion**: editorial, campaign and lookbook prompts (wardrobe, lighting setups, lenses, film stocks; `LOOKBOOK: N`,
  `SHOTS: N`, `VARY: N`, `MOTION:`).
* **Amateur / candid**: prompts that look like real snapshots (phone, disposable or old digicam, flash, imperfect
  framing; `ERA: 2000s`, `VARY: N`, `MOTION:`).
* **Plain chat**: an ordinary assistant.

Each mode's instructions can be edited in the Chat tab, or set with `REVERIE_CHAT_FASHION_SYSTEM`,
`REVERIE_CHAT_CANDID_SYSTEM` and `REVERIE_CHAT_PLAIN_SYSTEM`.

Enhancing uses neutral rewrite instructions and no thinking, so it's quick; chat lets the model think and shows its
thinking folded above each answer. The model reads text only: an attached result is sent as its prompt and settings.
Setup progress is in `/var/log/reverie-llm.log`; the server's own log is `<WanGP settings>/reverie/llm-server.log`.

## WanGP's enhancer and Deepy (without the LLM)

Both use the engine chosen in WanGP's **Configuration → Prompt Enhancer / Deepy** (called *Deepy / Prompt Enhancer* in newer WanGP):

* a built-in local model (Qwen3.5 VL Abliterated 4B/9B, Qwen3.8 VL Uncensored 27B, Inkling 2 Mini, …),
* or **OpenCode**, which reaches any provider, including your own OpenAI-compatible server (llama.cpp, vLLM, Ollama…),
* or Codex / Claude Code. External engines need **Deepy Prime**.

**✨ Enhance** under each prompt box rewrites the prompt with WanGP's prompt enhancer, so you can read and edit
it before generating (**Undo** brings yours back). It works in either enhancer mode. With a local engine it waits for
WanGP's GPU (a running generation finishes first) and the first use downloads the model.

**Enhance prompt with the LLM** (the checkbox) enhances while generating instead. It needs **Prompt Enhancer Usage**
set to **Manual Button + Automatic on Generation**. The Vast setup script sets that once on a new instance
(`REVERIE_AUTO_ENHANCE=0` keeps WanGP's default), and the checkbox is then ticked by default; Reverie remembers your
choice. The rewritten prompt is shown on the job card. In any prompt, `@ extra instructions` steers the enhancer and
`@@ instructions` replaces its instructions.

Chat messages run as Deepy jobs: Deepy handles one conversation at a time, so a message waits while a generation is
running. Each chat is kept in `<WanGP settings>/reverie/chat/<id>/` and can be reopened from the dropdown.

## Uncensored and custom models

The two `reverie_*` suggestions are WanGP finetune definitions (`finetunes/*.json`) that reuse WanGP's klein weights
with a community abliterated text encoder (GGUF Q8). They are copied into WanGP's `finetunes/` folder only when you
add them. They are untested on GPU so far. Abliterated encoders only stop the encoder from weakening prompts; they
can't add concepts the image model never learned.

Checkpoints added from a link must be in a format WanGP's loader reads for that base. Most single-file
`.safetensors` fine-tunes do. If one doesn't, the first job's card shows WanGP's error; remove the model and its
files from the Models tab. You're responsible for lawful use of any model and output.

## Install

**In an existing WanGP:** open **Apps & PlugIn Manager**, paste this repo's URL under
**Install from URL**, install, then restart WanGP.

**Manually:** clone into `Wan2GP/plugins/wan2gp-reverie`, enable it in Apps & PlugIn Manager, and restart.

## Vast.ai template

1. Push this folder to a GitHub repo.
2. In Vast, find the official **Wan2GP** template and click **Edit** to save your own copy.
3. Add the environment variables:

   | Variable | Value |
   |---|---|
   | `PROVISIONING_SCRIPT` | `https://raw.githubusercontent.com/labax/wan2gp-reverie/main/vast/provision.sh` |
   | `REVERIE_REPO` | `https://github.com/labax/wan2gp-reverie` |
   | `REVERIE_REF` | `main` (optional) |

   No extra ports are needed: Reverie is served by WanGP itself.
4. Put `HF_TOKEN` (gated Hugging Face repos) and `CIVITAI_TOKEN` (Civitai downloads) in your Vast account's
   environment variables. WanGP's own model mirrors are public.
5. Rent with **≥24 GB VRAM** (32–48 GB is more comfortable for Wan 2.2 14B at 720p) and **≥150 GB disk**.

Nothing is downloaded at boot. On first boot the script clones Reverie into `Wan2GP/plugins/` and enables
the plugin once WanGP has written its config. That restarts WanGP once, about a minute after it first comes
up. Click **Open**, then **Wan2GP**, then **Reverie** in the app bar.

```bash
supervisorctl status wan2gp
cat /var/log/reverie-enable.log            # the one-time enable step
cd /workspace/Wan2GP/plugins/wan2gp-reverie && git pull && supervisorctl restart wan2gp   # update
```

## How it works

* `plugin.py` adds the **Reverie** tab (an iframe) and registers the web app at `/reverie`
  (`register_web_app`); `plugin_info.json` declares `app_url` + `fullscreen`.
* `api.py` is the FastAPI app WanGP mounts. `downloads.py` fetches links (HF / Civitai). `chat.py` runs chat messages
  as Deepy jobs (`plugin.deepy.run(...)`) and feeds Deepy's own chat window (`/deepy/window`). `service.py` builds WanGP settings from each model's own defaults
  (`get_default_settings`) and submits them with `deepy.web_session(...).submit_task(...)`. Jobs join WanGP's
  normal queue, and progress comes from WanGP's callbacks.
* Data (your model list, job history, uploads, chats, the Reverie gallery workspace) lives in `<WanGP settings>/reverie/`.
* `web/` is a plain HTML/CSS/JS page with no build step. All URLs are relative.
