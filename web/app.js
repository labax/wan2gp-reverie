"use strict";
// Reverie for WanGP: plain JS, no build step. All URLs are relative so the page works wherever WanGP mounts it.

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const S = {
  system: null, models: [], suggestions: [], bases: [], jobs: [], loras: {}, attach: [],
  aspect: "1:1", tier: "480p", reference: null, source: null,
  modelFilter: "all", galFilter: "all", view: "create", step: "image",
};

// ----------------------------------------------------------------- helpers
const store = {
  get(k, d) { try { const v = localStorage.getItem("reverie." + k); return v === null ? d : JSON.parse(v); } catch { return d; } },
  set(k, v) { try { localStorage.setItem("reverie." + k, JSON.stringify(v)); } catch { /* storage unavailable */ } },
};

async function api(path, opts = {}) {
  const o = { ...opts, headers: { ...(opts.headers || {}) } };
  if (o.body && !(o.body instanceof FormData)) { o.headers["Content-Type"] = "application/json"; o.body = JSON.stringify(o.body); }
  const r = await fetch("api/" + path, o);
  let data = null;
  try { data = await r.json(); } catch { /* empty */ }
  if (!r.ok) {
    let msg = data && data.detail ? data.detail : `HTTP ${r.status}`;
    if (Array.isArray(msg)) msg = msg.map(d => `${(d.loc || []).slice(-1)[0]}: ${d.msg}`).join("; ");
    throw new Error(msg);
  }
  return data;
}

let toastTimer;
function toast(msg, isErr = false) {
  const t = $("#toast");
  t.textContent = msg; t.className = "toast" + (isErr ? " error" : "");
  clearTimeout(toastTimer); toastTimer = setTimeout(() => t.classList.add("hidden"), isErr ? 8000 : 3000);
}

function el(tag, attrs = {}, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") e.className = v;
    else if (k === "text") e.textContent = v;
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else e.setAttribute(k, v === true ? "" : v);
  }
  for (const c of kids.flat()) if (c !== null && c !== undefined && c !== false) e.append(c instanceof Node ? c : document.createTextNode(c));
  return e;
}

// A ref is {job, index} (an output) or {upload} (an uploaded picture).
const refUrl = r => r.upload ? `api/upload/${encodeURIComponent(r.upload)}` : `api/file/${encodeURIComponent(r.job)}/${r.index}`;
const modelById = id => S.models.find(m => m.id === id);
const ago = t => { const s = Date.now() / 1000 - t; return s < 60 ? "just now" : s < 3600 ? `${Math.round(s / 60)} min ago` : s < 86400 ? `${Math.round(s / 3600)} h ago` : new Date(t * 1000).toLocaleDateString(); };
const STATUS = { available: "✓ Downloaded", partial: "Partly downloaded", missing: "Downloads on first use", unknown: "…" };

// -------------------------------------------------------------------- nav
function showView(v) {
  S.view = v;
  $$(".tabs button").forEach(b => b.classList.toggle("active", b.dataset.view === v));
  $$(".view").forEach(s => s.classList.toggle("active", s.id === "view-" + v));
  if (v === "models") { refreshModels(); loadSuggestions(); loadBases(); }
  if (v === "gallery") renderGallery();
  if (v === "chat") Chat.show();
}
function showStep(st) {
  S.step = st;
  $$(".step").forEach(b => b.classList.toggle("active", b.dataset.step === st));
  $$(".stepbody").forEach(f => f.classList.toggle("hidden", f.dataset.step !== st));
}
$$(".tabs button").forEach(b => b.onclick = () => showView(b.dataset.view));
$$(".step").forEach(b => b.onclick = () => showStep(b.dataset.step));
document.addEventListener("click", e => { const g = e.target.closest("[data-goto]"); if (g) { e.preventDefault(); showView(g.dataset.goto); } });

// Inside WanGP's tab, let WanGP put its Full Screen / back button in our header.
function attachWanGPHeader() {
  try { window.parent.WanGPAddonNavigation?.headerButton(window.frameElement, $("#topbar"), "btn"); } catch { /* standalone or cross-origin */ }
}

// ----------------------------------------------------------------- system
async function refreshSystem() {
  try {
    S.system = await api("system");
    const s = S.system;
    const st = $("#status"); st.replaceChildren();
    st.append(el("span", {}, el("i", { class: "dot" + (s.ready ? " ok" : "") }), s.ready ? "WanGP" : "WanGP starting…"));
    if (s.gpu) st.append(el("span", { text: `${s.gpu.name} · ${s.gpu.vram_total_gb} GB` }));
    st.append(el("span", { text: `${s.disk_free_gb} GB free` }));
    $("#disk").textContent = `Disk: ${s.disk_free_gb} GB free of ${s.disk_total_gb} GB`;
    $("#not-ready").classList.toggle("hidden", s.ready);
    const e = s.enhancer || {};
    const l = s.llm || {};
    const llmNote = (l.state === "downloading" || l.state === "installing")
      ? ` ${l.model || "The prompt-writer model"} is ${l.state === "installing" ? "installing" : `downloading${l.progress != null ? ` (${Math.round(l.progress * 100)}%)` : ""}`}; Reverie enhances with it once it's ready.` : "";
    const msg = e.engine === "llm" ? ""
      : (!e.enabled ? "WanGP's prompt enhancer is off: pick an engine in WanGP → Configuration → Prompt Enhancer / Deepy."
      : !e.automatic ? "✨ Enhance works now. To also enhance while generating, set Prompt Enhancer Usage to “Manual Button + Automatic on Generation” in WanGP → Configuration → Prompt Enhancer / Deepy." : "") + llmNote;
    $$(".enh-hint").forEach(h => { h.textContent = msg; h.classList.toggle("hidden", !msg); });
    S.enhDefaults = S.enhDefaults || {};
    ["img", "vid"].forEach(p => {
      const cb = $(`#${p}-enhance`);
      cb.disabled = !e.automatic;
      if (!e.automatic) { cb.checked = false; S.enhDefaults[p] = false; }
      else if (!S.enhDefaults[p]) { cb.checked = store.get(`enhance.${p}`, true); S.enhDefaults[p] = true; }  // on by default
    });
    Enhance.available(!!e.enabled);
    Chat.availability(s.chat);
    if (!$("#aspects").children.length) renderAspects(s.aspects);
  } catch { $("#status").textContent = "backend unreachable"; }
}

function renderAspects(list) {
  const box = $("#aspects");
  S.aspect = store.get("aspect", "1:1");
  for (const a of list) {
    box.append(el("button", { type: "button", class: "chip" + (a === S.aspect ? " active" : ""), "data-a": a, text: a,
      onclick: () => { S.aspect = a; store.set("aspect", a); $$("#aspects .chip").forEach(c => c.classList.toggle("active", c.dataset.a === a)); } }));
  }
}

// ----------------------------------------------------------------- models
async function refreshModels() {
  try { S.models = await api("models"); } catch (e) { toast(e.message, true); return; }
  const sig = S.models.map(m => `${m.id}:${m.status}:${m.known}`).join(",");
  if (sig !== refreshModels.sig) { refreshModels.sig = sig; renderModelSelects(); }
  if (S.view === "models") renderModelCards();
}

function fillSelect(sel, kind, key) {
  const prev = sel.value || store.get(key, "");
  const ms = S.models.filter(m => m.kind === kind && m.known);
  sel.replaceChildren();
  if (!ms.length) { sel.append(el("option", { value: "", text: `No ${kind} models yet: add one in Models` })); return; }
  const have = ms.filter(m => m.status === "available"), rest = ms.filter(m => m.status !== "available");
  if (have.length) sel.append(el("optgroup", { label: "Downloaded" }, have.map(m => el("option", { value: m.id, text: m.name }))));
  if (rest.length) sel.append(el("optgroup", { label: "Downloads on first use" }, rest.map(m => el("option", { value: m.id, text: m.name }))));
  if (ms.some(m => m.id === prev)) sel.value = prev;
}

function renderModelSelects() {
  fillSelect($("#img-model"), "image", "imgModel");
  fillSelect($("#vid-model"), "video", "vidModel");
  onImageModel(); onVideoModel();
  const lr = $("#lr-model"), prev = lr.value;
  lr.replaceChildren(...S.models.filter(m => m.known).map(m => el("option", { value: m.id, text: m.name })));
  if (prev) lr.value = prev;
}

function modelHint(box, m) {
  box.replaceChildren();
  if (!m) return;
  box.append(m.note || m.description);
  if (m.status !== "available") box.append(el("div", { class: "hint", text: "Not downloaded yet: the first generation downloads it (this can take a while)." }));
  if (m.tags.includes("gated") && !(S.system && S.system.hf_token)) box.append(el("div", { class: "err", text: "Part of this model is gated on Hugging Face: set HF_TOKEN and accept its terms." }));
}

function onImageModel() {
  const m = modelById($("#img-model").value);
  $("#img-go").disabled = !m;
  if (!m) { $("#img-model-hint").replaceChildren(el("a", { href: "#", "data-goto": "models", text: "Add an image model to get started →" })); return; }
  store.set("imgModel", m.id);
  modelHint($("#img-model-hint"), m);
  const c = m.capabilities || {};
  $("#img-neg-wrap").classList.toggle("hidden", !c.negative);
  $("#ref-wrap").classList.toggle("hidden", !c.reference);
  $("#lora-wrap").classList.toggle("hidden", !c.loras);
  const d = m.defaults || {};
  $("#img-steps").placeholder = `auto (${d.num_inference_steps ?? "?"})`;
  const gk = c.guidance_key;
  $("#img-cfg").disabled = !gk;
  $("#img-cfg").placeholder = gk ? `auto (${d[gk] ?? "?"})` : "n/a (distilled)";
  if (!gk) $("#img-cfg").value = "";
  $("#ref-hint").textContent = "Describe the change, e.g. “make the jacket red”. WanGP keeps the reference's aspect ratio.";
  loadLoras(m.id);
}
function onVideoModel() {
  const m = modelById($("#vid-model").value);
  $("#vid-go").disabled = !m;
  if (!m) { $("#vid-model-hint").replaceChildren(el("a", { href: "#", "data-goto": "models", text: "Add a video model to animate →" })); return; }
  store.set("vidModel", m.id);
  modelHint($("#vid-model-hint"), m);
  const gk = (m.capabilities || {}).guidance_key, d = m.defaults || {};
  $("#vid-cfg").disabled = !gk;
  $("#vid-cfg").placeholder = gk ? `auto (${d[gk] ?? "?"})` : "n/a (distilled)";
  $("#vid-steps").placeholder = `auto (${d.num_inference_steps ?? "?"})`;
  $("#vid-lora-wrap").classList.toggle("hidden", (m.capabilities || {}).loras === false);
  loadLoras(m.id);
}
$("#img-model").onchange = onImageModel;
$("#vid-model").onchange = onVideoModel;

function dlLine(d) {
  const pct = d.total ? Math.round(100 * d.downloaded / d.total) : 0;
  return el("div", { class: "dl-row" },
    el("span", { text: `${d.name || "file"}: ${d.status === "downloading" ? `${pct}% · ${(d.speed / 1e6).toFixed(0)} MB/s` : d.status}` }),
    d.status === "downloading" ? el("div", { class: "bar" }, el("i", { style: `width:${pct}%` })) : null,
    d.error ? el("div", { class: "err", text: d.error }) : null);
}

function renderModelCards() {
  const box = $("#model-cards");
  $("#models-empty").classList.toggle("hidden", S.models.length > 0);
  box.replaceChildren(...S.models.map(m => {
    const state = m.status === "downloading" ? "Downloading…" : m.status === "failed" ? "Download failed" : m.known ? STATUS[m.status] || m.status : "Unknown to WanGP";
    return el("div", { class: "mcard" + (m.status === "available" ? " installed" : ""), "data-id": m.id },
      el("h4", {}, m.name, el("span", { class: "badge" + (m.kind === "video" ? " video" : ""), text: m.kind })),
      el("div", { class: "desc", text: m.note || "" }),
      m.source ? el("div", { class: "desc", style: "font-size:11px;word-break:break-all", text: m.source }) : null,
      m.downloads.map(dlLine),
      el("div", { class: "facts" }, el("span", { text: m.id }), m.tags.map(t => el("span", { class: "t-" + t, text: t }))),
      el("div", { class: "acts" },
        m.known ? el("button", { class: "btn go", text: m.kind === "image" ? "Use" : "Use", onclick: () => useModel(m) }) : null,
        m.status === "failed" ? el("button", { class: "btn", text: "Retry", onclick: () => api(`models/${m.id}/retry`, { method: "POST" }).then(refreshModels).catch(e => toast(e.message, true)) }) : null,
        el("button", { class: "btn danger", text: "Remove", onclick: () => removeModel(m) }),
        el("span", { class: "state" + (m.status === "available" ? " ok" : ""), text: state })));
  }));
}

async function removeModel(m) {
  let del = false;
  if (m.custom) {
    if (!confirm(`Remove "${m.name}" from your list?`)) return;
    del = confirm(`Also delete its downloaded file(s) to free disk space? This can't be undone.\n\nOK = delete files, Cancel = keep them`);
  } else if (!confirm(`Remove "${m.name}" from your list? Its WanGP files (if downloaded) stay; free them in WanGP's Models Manager (Alt+M).`)) return;
  try {
    const r = await api(`models/${encodeURIComponent(m.id)}?delete_files=${del}`, { method: "DELETE" });
    toast(r.removed.length ? `Removed; deleted ${r.removed.join(", ")}` : "Removed from your list");
    refreshModels.sig = null; await refreshModels(); loadSuggestions();
  } catch (e) { toast(e.message, true); }
}

function useModel(m) {
  showView("create");
  if (m.kind === "image") { showStep("image"); $("#img-model").value = m.id; onImageModel(); }
  else { showStep("video"); $("#vid-model").value = m.id; onVideoModel(); }
}

async function loadSuggestions() {
  try { S.suggestions = await api("suggestions"); } catch { return; }
  renderSuggestions();
}
function renderSuggestions() {
  const f = S.modelFilter;
  const list = S.suggestions.filter(m => f === "all" || m.kind === f || m.tags.includes(f));
  $("#suggestion-cards").replaceChildren(...list.map(m => el("div", { class: "mcard" },
    el("h4", {}, m.name, el("span", { class: "badge" + (m.kind === "video" ? " video" : ""), text: m.kind })),
    el("div", { class: "desc", text: m.note }),
    el("div", { class: "facts" }, el("span", { text: m.link ? `${m.source} · on ${m.base_name}` : m.id }), m.tags.map(t => el("span", { class: "t-" + t, text: t }))),
    m.needs_token ? el("div", { class: "hint warn-text", text: "Civitai usually needs CIVITAI_TOKEN in your Vast account's environment variables to download." }) : null,
    el("div", { class: "acts" }, m.available_in_wangp
      ? el("button", { class: "btn go", text: m.link ? "Add & download" : "Add to my models", onclick: async () => {
          try { await api("models/suggested", { method: "POST", body: { id: m.id } }); toast(`${m.name} added`); refreshModels.sig = null; await refreshModels(); loadSuggestions(); }
          catch (e) { toast(e.message, true); } } })
      : el("span", { class: "state", text: m.link ? `Needs ${m.base_name}, which this WanGP version doesn't have` : "Not in this WanGP version" })))));
  if (!list.length) $("#suggestion-cards").append(el("p", { class: "hint", text: "All suggestions are in your list." }));
}
$$("#model-filters .chip").forEach(c => c.onclick = () => { S.modelFilter = c.dataset.filter; $$("#model-filters .chip").forEach(x => x.classList.toggle("active", x === c)); renderSuggestions(); });

async function loadBases() {
  if (S.bases.length) return;
  try { S.bases = await api("bases"); } catch { return; }
  const sel = $("#cm-base");
  const groups = {};
  for (const b of S.bases) (groups[`${b.kind === "image" ? "Image" : "Video (image → video)"} · ${b.family || "other"}`] ??= []).push(b);
  sel.replaceChildren(el("option", { value: "", text: "Choose the base model…" }),
    ...Object.entries(groups).map(([g, bs]) => el("optgroup", { label: g }, bs.map(b => el("option", { value: b.id, text: b.name })))));
  $("#wangp-ids").replaceChildren(...S.bases.map(b => el("option", { value: b.id, text: b.name })));
}
$("#cm-base").onchange = () => { const b = S.bases.find(x => x.id === $("#cm-base").value); $("#cm-url2-wrap").classList.toggle("hidden", !(b && b.two_files)); };

$("#custom-form").onsubmit = async e => {
  e.preventDefault();
  try {
    await api("models/custom", { method: "POST", body: { name: $("#cm-name").value.trim(), base_id: $("#cm-base").value, url: $("#cm-url").value.trim(), url2: $("#cm-url2").value.trim(), te_url: $("#cm-te").value.trim() } });
    toast("Added; downloading now"); e.target.reset(); $("#cm-url2-wrap").classList.add("hidden");
    refreshModels.sig = null; refreshModels();
  } catch (err) { toast(err.message, true); }
};
$("#existing-form").onsubmit = async e => {
  e.preventDefault();
  try { await api("models/existing", { method: "POST", body: { id: $("#ex-id").value.trim() } }); toast("Added"); e.target.reset(); refreshModels.sig = null; refreshModels(); }
  catch (err) { toast(err.message, true); }
};
$("#lora-form").onsubmit = async e => {
  e.preventDefault();
  try {
    await api("loras", { method: "POST", body: { url: $("#lr-url").value.trim(), model_id: $("#lr-model").value } });
    toast("Downloading LoRA…"); $("#lr-url").value = ""; refreshLoraDownloads();
  } catch (err) { toast(err.message, true); }
};
async function refreshLoraDownloads() {
  try {
    const ds = await api("loras/downloads");
    $("#lora-dls").replaceChildren(...ds.slice(-6).map(dlLine));
    if (ds.some(d => d.status === "done")) S.loras = {};  // re-read folders next time
  } catch { /* ignore */ }
}

// ------------------------------------------------------------------ LoRAs
async function loadLoras(modelId) {
  if (S.loras[modelId]) return;
  try { S.loras[modelId] = await api(`loras?model_id=${encodeURIComponent(modelId)}`); } catch { S.loras[modelId] = []; }
}
// p = "img" (image step) or "vid" (animate step)
const LORA_LIST = { img: "#lora-list", vid: "#vid-lora-list" };
const MODEL_SEL = { img: "#img-model", vid: "#vid-model" };
function addLoraRow(p, name = "", strength = 1) {
  const names = S.loras[$(MODEL_SEL[p]).value] || [];
  if (name && $$(`${LORA_LIST[p]} .lora-row`).some(r => $$("input", r)[0].value.trim() === name)) return;
  const row = el("div", { class: "lora-row" },
    el("input", { list: `lora-names-${p}`, placeholder: "LoRA file name or https:// URL", value: name }),
    el("input", { type: "number", step: "0.05", value: String(strength), min: "-2", max: "3", title: "strength" }),
    el("button", { type: "button", class: "btn", text: "×", onclick: () => row.remove() }));
  let dl = $(`#lora-names-${p}`);
  if (!dl) { dl = el("datalist", { id: `lora-names-${p}` }); document.body.append(dl); }
  dl.replaceChildren(...names.map(n => el("option", { value: n })));
  $(LORA_LIST[p]).append(row);
}
$("#lora-add").onclick = () => addLoraRow("img");
$("#vid-lora-add").onclick = async () => { await loadLoras($("#vid-model").value); addLoraRow("vid"); };
const loraRows = (p = "img") => $$(`${LORA_LIST[p]} .lora-row`).map(r => ({ name: $$("input", r)[0].value.trim(), strength: Number($$("input", r)[1].value) })).filter(l => l.name);

// ------------------------------------------------------ Civitai LoRA browser
// Search Civitai (civitai.red includes mature models) for LoRAs published for the selected model's base, download
// one into that model's LoRA folder, and add it to the form.
const Civ = (() => {
  let p = "img", modelId = "", cursor = null, busy = false;
  const dlg = $("#civ-dialog");
  const fmt = n => n >= 1e6 ? `${(n / 1e6).toFixed(1)}M` : n >= 1e3 ? `${(n / 1e3).toFixed(1)}k` : String(n || 0);
  ["civ-mature", "civ-blur"].forEach(id => { const v = store.get(id, true); $(`#${id}`).checked = v; $(`#${id}`).onchange = e => { store.set(id, e.target.checked); if (id === "civ-mature") search(); else $$(".civ-thumb").forEach(t => t.classList.toggle("blur", e.target.checked && Number(t.dataset.level) >= 4)); }; });

  function thumb(pv, page) {
    const box = el("a", { class: "civ-thumb", "data-level": pv ? pv.nsfw_level : 0, href: page || "#", target: "_blank", rel: "noopener", title: "Open on Civitai" });
    if (pv) {
      box.append(pv.video ? el("video", { src: pv.url, muted: true, loop: true, autoplay: true, playsinline: true }) : el("img", { src: pv.url, loading: "lazy", alt: "" }));
      if ($("#civ-blur").checked && pv.nsfw_level >= 4) {
        box.classList.add("blur");
        box.append(el("button", { type: "button", class: "btn reveal", text: "Show", onclick: e => { e.preventDefault(); e.stopPropagation(); box.classList.remove("blur"); e.target.remove(); } }));
      }
    }
    return box;
  }

  function card(m) {
    let v = m.versions[0];
    let t = thumb(m.preview, m.page), shown = m.preview && m.preview.url;
    const words = el("div", { class: "words" });
    const size = el("span");
    const act = el("button", { type: "button", class: "btn go" });
    const triggers = el("button", { type: "button", class: "btn", text: "Insert trigger words" });
    function showVersion() {
      words.textContent = v.trained_words.length ? `Trigger words: ${v.trained_words.join(", ")}` : "No trigger words";
      triggers.classList.toggle("hidden", !v.trained_words.length);
      size.textContent = `${v.base} · ${v.size_mb} MB${v.early_access ? " · early access" : ""}`;
      act.textContent = v.installed ? "Use" : "Download & use";
      act.disabled = false;
      if (v.preview && v.preview.url !== shown) { const nt = thumb(v.preview, m.page); t.replaceWith(nt); t = nt; shown = v.preview.url; }
    }
    act.onclick = () => use(m, v, act);
    triggers.onclick = () => insertTriggers(v.trained_words);
    const sel = m.versions.length > 1 ? el("select", { onchange: e => { v = m.versions[e.target.selectedIndex]; showVersion(); } },
      ...m.versions.map(x => el("option", { text: `${x.name} (${x.base})` }))) : null;
    const node = el("div", { class: "civ-card" }, t,
      el("div", { class: "civ-body" },
        el("h4", {}, el("a", { href: m.page, target: "_blank", rel: "noopener", text: m.name, title: "Open on Civitai" })),
        el("div", { class: "meta", text: `by ${m.creator || "?"} · ↓ ${fmt(m.downloads)} · ♥ ${fmt(m.likes)}${m.nsfw ? " · mature" : ""}` }),
        sel, el("div", { class: "meta" }, size), words,
        el("div", { class: "acts" }, act, triggers, el("a", { class: "btn", href: m.page, target: "_blank", rel: "noopener", text: "View on Civitai ↗" }))));
    showVersion();
    return node;
  }

  function insertTriggers(list) {
    const box = $(p === "img" ? "#img-prompt" : "#vid-prompt");
    const missing = list.filter(w => !box.value.toLowerCase().includes(w.toLowerCase()));
    if (!missing.length) return toast("Trigger words are already in the prompt");
    box.value = (missing.join(", ") + (box.value.trim() ? ", " + box.value.trim() : "")).trim();
    toast("Trigger words added to the prompt");
  }

  async function use(m, v, btn) {
    if (v.installed) { addLoraRow(p, v.file); toast(`${m.name} added to the LoRAs`); return; }
    btn.disabled = true; btn.textContent = "Starting…";
    try {
      const r = await api("loras", { method: "POST", body: { url: v.download, model_id: modelId } });
      const id = r.download.id;
      for (;;) {
        await new Promise(res => setTimeout(res, 1500));
        const d = (await api("loras/downloads")).find(x => x.id === id);
        if (!d) continue;
        if (d.status === "done") {
          v.installed = true; S.loras = {}; await loadLoras(modelId);
          addLoraRow(p, d.name || v.file); btn.textContent = "Use"; btn.disabled = false;
          toast(`${m.name} downloaded and added to the LoRAs${v.trained_words.length ? " (see its trigger words)" : ""}`);
          return;
        }
        if (d.status === "error" || d.status === "cancelled") throw new Error(d.error || "Download failed");
        btn.textContent = d.total ? `${Math.round(100 * d.downloaded / d.total)}%` : "Downloading…";
      }
    } catch (e) { btn.disabled = false; btn.textContent = "Download & use"; toast(shortErr(e.message), true); }
  }

  async function search(more = false) {
    if (busy || !modelId) return;
    busy = true;
    if (!more) { cursor = null; $("#civ-results").replaceChildren(); }
    $("#civ-status").textContent = "Searching Civitai…"; $("#civ-more").classList.add("hidden");
    try {
      const q = new URLSearchParams({ model_id: modelId, q: $("#civ-q").value, sort: $("#civ-sort").value, mature: $("#civ-mature").checked });
      if (more && cursor) q.set("cursor", cursor);
      const r = await api(`civitai/loras?${q}`);
      $("#civ-sub").textContent = r.bases.length ? `${r.site} · LoRAs published for ${r.bases.join(" or ")}` : (r.note || "");
      $("#civ-results").append(...r.items.map(card));
      if (!$("#civ-results").children.length) $("#civ-results").append(el("div", { class: "civ-empty", text: r.note || "No LoRAs found. Try other words." }));
      cursor = r.next;
      $("#civ-more").classList.toggle("hidden", !cursor);
      $("#civ-status").textContent = `${$$("#civ-results .civ-card").length} shown`;
    } catch (e) { $("#civ-status").textContent = ""; toast(shortErr(e.message), true); }
    finally { busy = false; }
  }

  $("#civ-form").onsubmit = e => { e.preventDefault(); search(); };
  $("#civ-sort").onchange = () => search();
  $("#civ-more").onclick = () => search(true);
  $("#civ-close").onclick = () => dlg.close();
  dlg.addEventListener("click", e => { if (e.target === dlg) dlg.close(); });

  return {
    async open(which) {
      p = which;
      const m = modelById($(MODEL_SEL[p]).value);
      if (!m) return toast("Pick a model first", true);
      if (m.capabilities && m.capabilities.loras === false) return toast(`${m.name} doesn't take LoRAs`, true);
      const reset = modelId !== m.id;
      modelId = m.id;
      $("#civ-title").textContent = `LoRAs for ${m.name}`;
      await loadLoras(modelId);
      dlg.showModal();
      if (reset || !$("#civ-results").children.length) search();
      $("#civ-q").focus();
    },
  };
})();
$$(".civ-browse").forEach(b => b.onclick = () => Civ.open(b.dataset.p));

// ---------------------------------------------------------- image inputs
function wireDrop(zone, input, onFile) {
  zone.onclick = e => { if (!e.target.closest(".x")) input.click(); };
  input.onchange = () => input.files[0] && onFile(input.files[0]);
  zone.ondragover = e => { e.preventDefault(); zone.classList.add("over"); };
  zone.ondragleave = () => zone.classList.remove("over");
  zone.ondrop = e => { e.preventDefault(); zone.classList.remove("over"); const f = e.dataTransfer.files[0]; if (f) onFile(f); };
}
async function uploadFile(f) {
  const fd = new FormData(); fd.append("file", f);
  return await api("upload", { method: "POST", body: fd }); // {upload}
}
function setReference(ref) {
  S.reference = ref;
  $("#ref-img").classList.toggle("hidden", !ref); $("#ref-empty").classList.toggle("hidden", !!ref); $("#ref-clear").classList.toggle("hidden", !ref);
  if (ref) $("#ref-img").src = refUrl(ref);
}
function setSource(ref, prompt) {
  S.source = ref;
  $("#src-img").classList.toggle("hidden", !ref); $("#src-empty").classList.toggle("hidden", !!ref);
  if (ref) $("#src-img").src = refUrl(ref);
  if (prompt && !$("#vid-prompt").value.trim()) $("#vid-prompt").value = prompt;
}
wireDrop($("#ref-drop"), $("#ref-file"), async f => { try { setReference(await uploadFile(f)); } catch (e) { toast(e.message, true); } });
wireDrop($("#src-drop"), $("#src-file"), async f => { try { setSource(await uploadFile(f)); } catch (e) { toast(e.message, true); } });
$("#ref-clear").onclick = () => setReference(null);

$("#img-count").oninput = e => $("#count-out").textContent = e.target.value;
$("#vid-seconds").oninput = e => $("#sec-out").textContent = e.target.value;
$$("#tiers .chip").forEach(c => c.onclick = () => { S.tier = c.dataset.tier; $$("#tiers .chip").forEach(x => x.classList.toggle("active", x === c)); });
const num = id => { const v = $(id).value; return v === "" ? null : Number(v); };

// --------------------------------------------------------------- generate
$("#image-form").onsubmit = async e => {
  e.preventDefault();
  const m = modelById($("#img-model").value);
  if (!m) return;
  const c = m.capabilities || {};
  const body = {
    model_id: m.id, prompt: $("#img-prompt").value.trim(), negative: c.negative ? $("#img-neg").value : "",
    aspect: S.aspect, count: Number($("#img-count").value), steps: num("#img-steps"), cfg: num("#img-cfg"), seed: num("#img-seed"),
    reference: c.reference && S.reference ? S.reference : null, loras: c.loras ? loraRows("img") : [],
    enhance: $("#img-enhance").checked,
  };
  $("#img-go").disabled = true;
  try { await api("generate/image", { method: "POST", body }); await refreshJobs(); }
  catch (err) { toast(err.message, true); }
  finally { $("#img-go").disabled = false; }
};

$("#video-form").onsubmit = async e => {
  e.preventDefault();
  const m = modelById($("#vid-model").value);
  if (!m) return;
  if (!S.source) { toast("Pick a source image first (▶ on an image, or upload one).", true); return; }
  const body = {
    model_id: m.id, source: S.source, prompt: $("#vid-prompt").value.trim(), negative: $("#vid-neg").value,
    seconds: Number($("#vid-seconds").value), tier: S.tier, steps: num("#vid-steps"), cfg: num("#vid-cfg"), seed: num("#vid-seed"),
    enhance: $("#vid-enhance").checked, loras: (m.capabilities || {}).loras === false ? [] : loraRows("vid"),
  };
  $("#vid-go").disabled = true;
  try { await api("generate/video", { method: "POST", body }); await refreshJobs(); }
  catch (err) { toast(err.message, true); }
  finally { $("#vid-go").disabled = false; }
};

// ------------------------------------------------------- enhance on demand
// ✨ Enhance rewrites the prompt in its box with WanGP's prompt enhancer, so it can be read and edited before generating.
const Enhance = {
  busy: null, enabled: false, undo: { img: null, vid: null },
  init() {
    for (const p of ["img", "vid"]) {
      $(`#${p}-enh-btn`).onclick = () => this.start(p);
      $(`#${p}-enh-stop`).onclick = () => api("enhance", { method: "DELETE" }).catch(() => {});
      $(`#${p}-enh-undo`).onclick = () => {
        if (this.undo[p] === null) return;
        $(`#${p}-prompt`).value = this.undo[p]; this.undo[p] = null;
        $(`#${p}-enh-undo`).classList.add("hidden"); this.status(p, "");
      };
      $(`#${p}-enhance`).addEventListener("change", e => store.set(`enhance.${p}`, e.target.checked));
    }
    api("enhance").then(t => { if (t.state === "waiting" || t.state === "running") this.follow(t.kind === "video" ? "vid" : "img"); }).catch(() => {});
  },
  status(p, text) { $(`#${p}-enh-status`).textContent = text || ""; },
  available(enabled) { this.enabled = enabled; this.paint(); },
  paint() {
    for (const p of ["img", "vid"]) {
      const b = $(`#${p}-enh-btn`);
      b.disabled = !this.enabled || this.busy !== null;
      b.textContent = this.busy === p ? "Enhancing…" : "✨ Enhance";
      b.title = this.enabled ? "Rewrite this prompt with WanGP's prompt enhancer so you can read and edit it before generating"
        : "Pick a prompt enhancer engine in WanGP → Configuration → Prompt Enhancer / Deepy first";
      $(`#${p}-enh-stop`).classList.toggle("hidden", this.busy !== p);
      $(`#${p}-prompt`).classList.toggle("enhancing", this.busy === p);
    }
  },
  async start(p) {
    const box = $(`#${p}-prompt`), text = box.value.trim();
    if (!text) { toast("Write a prompt first, then press Enhance.", true); box.focus(); return; }
    const model = $(p === "img" ? "#img-model" : "#vid-model").value || "";
    this.busy = p; this.paint(); this.status(p, "Starting…");
    try { await api("enhance", { method: "POST", body: { kind: p === "img" ? "image" : "video", model_id: model, text } }); }
    catch (err) { this.busy = null; this.paint(); this.status(p, ""); toast(err.message, true); return; }
    this.follow(p);
  },
  async follow(p) {
    this.busy = p; this.paint();
    for (;;) {
      await new Promise(r => setTimeout(r, 1000));
      let t;
      try { t = await api("enhance"); } catch { continue; }
      if (t.state === "waiting" || t.state === "running") { this.status(p, t.stage); continue; }
      if (t.state === "done") {
        const box = $(`#${p}-prompt`);
        this.undo[p] = box.value; box.value = t.text;
        $(`#${p}-enh-undo`).classList.remove("hidden");
        const cb = $(`#${p}-enhance`);
        const note = cb.checked ? " Enhancing while generating is now off for this prompt, so it isn't rewritten twice." : "";
        cb.checked = false;
        this.status(p, "Enhanced. Edit it if you like." + note);
      } else if (t.state === "error") { this.status(p, ""); toast(shortErr(t.error || "The prompt enhancer failed."), true); }
      else this.status(p, t.state === "cancelled" ? "Stopped." : "");
      break;
    }
    this.busy = null; this.paint();
  },
};

// ------------------------------------------------------------------- feed
const cardSig = new Map();
// WanGP errors can carry whole tracebacks; show the gist, keep the rest in the tooltip.
function shortErr(msg) {
  let m = String(msg).split("\n")[0];
  const cut = m.search(/ \((MaxRetryError|HTTPSConnectionPool|Caused by)/);
  if (cut > 0) m = m.slice(0, cut) + " (network error; see WanGP's console)";
  return m.length > 260 ? m.slice(0, 257) + "…" : m;
}
function jobCard(j) {
  const m = modelById(j.model_id);
  const mname = m ? m.name : j.model_id;
  const active = j.status === "queued" || j.status === "running";
  let media;
  if (active) {
    const label = j.status === "queued" ? (j.stage || "Waiting in WanGP's queue…") : (j.stage || "Working…");
    media = el("div", { class: "pending" + (j.kind === "video" ? " vid" : "") },
      el("div", {}, el("div", { text: label }), j.step ? el("div", { class: "hint", text: `step ${j.step}` }) : null,
        el("div", { class: "bar", style: "margin-top:10px;width:220px" }, el("i", { style: `width:${Math.round(j.progress * 100)}%` }))));
  } else if (j.status === "done" && j.outputs.length) {
    media = el("div", { class: "media n" + Math.min(j.outputs.length, 4) }, j.outputs.map((o, i) => thumb(o, j, i)));
  } else {
    const full = j.status === "cancelled" ? "Cancelled" : j.error || "Failed";
    media = el("div", { class: "errbox" }, el("div", { class: "err", text: shortErr(full), title: full }));
  }
  const p = j.params || {};
  const info = j.kind === "video" ? `${p.resolution || ""} · ${p.seconds || ""}s` : `${p.width}×${p.height}`;
  const dur = j.finished && j.started ? ` · ${Math.round(j.finished - j.started)}s` : "";
  return el("div", { class: "card" + (j.kind === "video" && j.status === "done" ? " wide" : ""), "data-id": j.id },
    media,
    el("div", { class: "meta" },
      el("div", { class: "prompt", text: p.prompt || "", title: p.prompt || "" }),
      j.final_prompt && j.final_prompt.trim() !== (p.prompt || "").trim()
        ? el("details", { class: "enhanced" }, el("summary", { text: "Enhanced prompt" }), el("div", { text: j.final_prompt })) : null,
      el("div", { class: "row" },
        el("span", {}, el("span", { class: "badge" + (j.kind === "video" ? " video" : ""), text: j.kind }), ` ${mname} · ${info}${dur} · ${ago(j.created)}`),
        el("span", { class: "btns" },
          active ? el("button", { class: "btn", text: "Cancel", onclick: () => api(`jobs/${j.id}/cancel`, { method: "POST" }).then(refreshJobs) }) : null,
          !active ? el("button", { class: "btn", text: "Reuse", title: "Load these settings", onclick: () => reuse(j) }) : null,
          !active ? el("button", { class: "btn danger", text: "×", title: "Remove from this list (the file stays in WanGP's gallery)", onclick: () => api(`jobs/${j.id}`, { method: "DELETE" }).then(refreshJobs) }) : null))));
}

function thumb(o, j, i) {
  const ref = { job: j.id, index: i };
  const url = refUrl(ref);
  const isVid = o.media === "video";
  const m = isVid ? el("video", { src: url, controls: true, loop: true, muted: true, autoplay: true, playsinline: true, preload: "metadata" })
    : el("img", { src: url, loading: "lazy", alt: "", onclick: () => lightbox(url, isVid, j) });
  const acts = el("div", { class: "acts" });
  if (!isVid) {
    acts.append(el("button", { title: "Animate this image", text: "▶ Animate", onclick: () => { setSource(ref, j.params && j.params.prompt); showView("create"); showStep("video"); } }));
    acts.append(el("button", { title: "Use as reference image", text: "⧉", onclick: () => { setReference(ref); showView("create"); showStep("image"); toast("Set as reference image"); } }));
  }
  acts.append(el("button", { title: "Attach to the chat", text: "💬", onclick: () => { Chat.attach({ ...ref, media: o.media }); showView("chat"); } }));
  acts.append(el("a", { href: url, download: o.name, title: "Download", text: "⬇" }));
  return el("div", { class: "thumb" }, m, acts);
}

function reuse(j) {
  const p = j.params || {};
  if (j.kind === "image") {
    showStep("image");
    $("#img-model").value = j.model_id; onImageModel();
    $("#img-prompt").value = p.prompt || ""; $("#img-neg").value = p.negative || "";
    $("#img-steps").value = p.steps ?? ""; $("#img-cfg").value = p.cfg ?? ""; $("#img-seed").value = p.seed ?? "";
    if (!$("#img-enhance").disabled) $("#img-enhance").checked = !!p.enhance;
    if (p.aspect) { S.aspect = p.aspect; $$("#aspects .chip").forEach(c => c.classList.toggle("active", c.dataset.a === p.aspect)); }
    setReference(p.reference || null);
  } else {
    showStep("video");
    $("#vid-model").value = j.model_id; onVideoModel();
    $("#vid-prompt").value = p.prompt || ""; $("#vid-neg").value = p.negative || "";
    $("#vid-seconds").value = p.seconds || 5; $("#sec-out").textContent = p.seconds || 5;
    if (p.source) setSource(p.source);
  }
}

function renderFeed() {
  const feed = $("#feed");
  const recent = S.jobs.slice(0, 60);
  $("#feed-empty").classList.toggle("hidden", recent.length > 0);
  const want = new Set(recent.map(j => j.id));
  $$(".card", feed).forEach(c => { if (!want.has(c.dataset.id)) { c.remove(); cardSig.delete(c.dataset.id); } });
  let prev = $("#feed-empty");
  for (const j of recent) {
    const sig = `${j.status}|${j.stage}|${j.progress.toFixed(2)}|${j.step}|${j.outputs.length}|${S.models.length}`;
    let card = $(`.card[data-id="${j.id}"]`, feed);
    if (!card || cardSig.get(j.id) !== sig) {
      const fresh = jobCard(j);
      if (card) card.replaceWith(fresh); else prev.after(fresh);
      card = fresh; cardSig.set(j.id, sig);
    }
    if (card.previousElementSibling !== prev) prev.after(card);
    prev = card;
  }
}

// ---------------------------------------------------------------- gallery
function renderGallery() {
  const f = S.galFilter;
  const items = S.jobs.filter(j => j.status === "done").flatMap(j => j.outputs.map((o, i) => ({ o, j, i }))).filter(x => f === "all" || x.o.media === f);
  $("#gallery").replaceChildren(...items.map(({ o, j, i }) => thumb(o, j, i)));
  if (!items.length) $("#gallery").append(el("p", { class: "hint", text: "Nothing here yet." }));
}
$$("#gal-filters .chip").forEach(c => c.onclick = () => { S.galFilter = c.dataset.filter; $$("#gal-filters .chip").forEach(x => x.classList.toggle("active", x === c)); renderGallery(); });

function lightbox(url, isVid, j) {
  $("#lb-inner").replaceChildren(isVid ? el("video", { src: url, controls: true, autoplay: true, loop: true }) : el("img", { src: url, alt: "" }),
    el("div", { class: "cap", text: (j.params && j.params.prompt) || "" }));
  $("#lightbox").classList.remove("hidden");
}
$("#lightbox").onclick = e => { if (e.target.id === "lightbox") $("#lightbox").classList.add("hidden"); };
document.addEventListener("keydown", e => { if (e.key === "Escape") $("#lightbox").classList.add("hidden"); });

// ------------------------------------------------------------------- chat
// Deepy's own chat window (served by WanGP) shows the conversation; Reverie runs each message as a Deepy job.
// ------------------------------------------------ chat with the prompt-writer LLM
// Used instead of Deepy when Reverie's own LLM (Gemma via llama.cpp) is installed on the instance.
const LLMChat = (() => {
  let timer = null, lastSig = "", sysMode = null;
  const MODE_NAMES = { writer: "Prompt writer", fashion: "Fashion", candid: "Amateur / candid", plain: "Plain chat" };
  const busyStates = ["waiting", "loading", "thinking", "writing"];
  const nearBottom = box => box.scrollHeight - box.scrollTop - box.clientHeight < 80;

  function bubble(m) {
    const kids = [];
    if (m.role === "user" && m.attached) kids.push(el("div", { class: "meta", text: `${m.attached} attachment${m.attached > 1 ? "s" : ""} sent as text` }));
    if (m.reasoning) kids.push(el("details", {}, el("summary", { text: "Thinking" }), document.createTextNode(m.reasoning)));
    kids.push(document.createTextNode(m.role === "user" ? (m.shown ?? m.content) : m.content));
    if (m.stopped) kids.push(el("div", { class: "meta", text: "Stopped" }));
    return el("div", { class: `msg ${m.role}` }, ...kids);
  }

  function render(st) {
    const live = st.live || {}, busy = busyStates.includes(live.state) && live.sid === st.id;
    const sig = JSON.stringify([st.id, st.messages.length, live.state, live.content, live.reasoning, live.stage]);
    const box = $("#llm-msgs");
    if (sig !== lastSig) {
      lastSig = sig;
      const stick = nearBottom(box);
      const nodes = st.messages.map(bubble);
      if (busy) {
        const kids = [];
        if (live.reasoning) kids.push(el("details", { open: !live.content }, el("summary", { text: "Thinking…" }), document.createTextNode(live.reasoning)));
        kids.push(live.content ? document.createTextNode(live.content) : el("span", { class: "live", text: live.stage || "…" }));
        nodes.push(el("div", { class: "msg assistant" }, ...kids));
      }
      if (!nodes.length) nodes.push(el("div", { class: "llm-empty", text: "Ask for ideas or prompts. Attach a result with 💬 to talk about it: its prompt and settings are sent along (the model reads text, not pixels)." }));
      box.replaceChildren(...nodes);
      if (stick || busy) box.scrollTop = box.scrollHeight;
    }
    const status = live.sid !== st.id ? "" : busy ? live.stage || "" : live.state === "error" ? `Error: ${shortErr(live.error || "")}` : live.state === "cancelled" ? "Stopped." : "";
    $("#chat-status").textContent = status;
    $("#chat-stop").classList.toggle("hidden", !busy);
    $("#llm-send").disabled = busy;
    const last = [...st.messages].reverse().find(m => m.role === "assistant");
    const reply = (last?.content || "").trim();
    $("#chat-reply").replaceChildren(reply ? document.createTextNode(reply) : el("span", { class: "hint", text: "Nothing yet." }));
    $("#use-img").disabled = $("#use-vid").disabled = !reply || busy;
    const sel = $("#chat-sessions");
    if (document.activeElement !== sel) sel.replaceChildren(...st.sessions.map(x => el("option", { value: x.id, text: x.title, selected: x.current })));
    const mode = st.mode || "writer";
    $$("#llm-modes .chip").forEach(c => { c.classList.toggle("active", c.dataset.mode === mode); c.disabled = busy; });
    $("#llm-sys-wrap").classList.toggle("hidden", mode === "plain");
    $("#llm-sys-title").textContent = `Instructions: ${MODE_NAMES[mode] || mode}`;
    if (mode !== sysMode && mode !== "plain") loadSystem(mode);
    $("#llm-input").placeholder = mode === "plain" ? "Message Gemma… (Enter sends, Shift+Enter adds a line)"
      : mode === "fashion" ? "Describe a look, a shoot or a campaign… (Enter sends)"
      : mode === "candid" ? "Describe a moment someone snapped… (Enter sends)"
      : "Ask for an idea or a prompt… (Enter sends, Shift+Enter adds a line)";
    return busy;
  }

  async function poll() {
    clearTimeout(timer);
    let busy = false;
    try { busy = render(await api("llmchat")); } catch { /* WanGP busy */ }
    if (S.view === "chat" || busy) timer = setTimeout(poll, busy ? 500 : 5000);
  }

  async function send(text) {
    text = (text || "").trim();
    if (!text) return;
    try {
      render(await api("llmchat/send", { method: "POST", body: { text, attach: S.attach.map(({ job, index, upload }) => ({ job, index, upload })) } }));
      $("#llm-input").value = ""; S.attach = []; Chat.renderAttach(); poll();
    } catch (e) { toast(e.message, true); }
  }

  async function loadSystem(mode) {
    sysMode = mode;
    try { const r = await api(`llmchat/system?mode=${mode}`); if (sysMode === mode) $("#llm-sys").value = r.text; } catch { sysMode = null; }
  }

  $("#llm-form").onsubmit = e => { e.preventDefault(); send($("#llm-input").value); };
  $$("#llm-modes .chip").forEach(c => c.onclick = async () => {
    try { render(await api("llmchat/mode", { method: "POST", body: { mode: c.dataset.mode } })); toast(`${MODE_NAMES[c.dataset.mode]} mode`); }
    catch (e) { toast(e.message, true); }
  });
  $("#llm-input").addEventListener("keydown", e => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); send($("#llm-input").value); } });
  $("#llm-del").onclick = async () => {
    if (!confirm("Delete this chat? This can't be undone.")) return;
    const sid = $("#chat-sessions").value;
    try { render(await api(`llmchat/${encodeURIComponent(sid)}`, { method: "DELETE" })); } catch (e) { toast(e.message, true); }
  };
  $("#llm-sys-save").onclick = async () => {
    try { $("#llm-sys").value = (await api("llmchat/system", { method: "PUT", body: { text: $("#llm-sys").value, mode: sysMode || "writer" } })).text; toast(`${MODE_NAMES[sysMode] || ""} instructions saved`); }
    catch (e) { toast(e.message, true); }
  };
  $("#llm-sys-reset").onclick = async () => {
    try { $("#llm-sys").value = (await api("llmchat/system", { method: "PUT", body: { text: "", mode: sysMode || "writer" } })).text; toast("Back to the default instructions"); }
    catch (e) { toast(e.message, true); }
  };

  return {
    show() { poll(); setTimeout(() => $("#llm-input").focus(), 50); },
    poll, send,
    async newChat() { try { lastSig = ""; render(await api("llmchat/new", { method: "POST" })); } catch (e) { toast(e.message, true); } },
    async open(id) { try { lastSig = ""; render(await api("llmchat/open", { method: "POST", body: { id } })); } catch (e) { toast(e.message, true); poll(); } },
    stop() { api("llmchat/stop", { method: "POST" }).then(poll).catch(() => {}); },
    quick(q) { const i = $("#llm-input"); i.value = q; i.focus(); i.setSelectionRange(q.length, q.length); },
  };
})();

const Chat = (() => {
  let frame = null, view = null, after = 0, since = 0, timer = null, avail = null, lastStatus = "", loading = false;
  const llmMode = () => !!(S.system && S.system.llm && S.system.llm.available);
  let wasLlm = false;
  const WINDOW = "../deepy/window?contour=0&wide=1&avatars=0&theme=dark";

  async function load(full = false) {
    if (!view || loading) return;
    loading = true;
    try {
      if (full) { after = 0; view.reset(); }
      const d = await api(`chat/updates?after=${after}`);
      if (d.restart) view.reset();
      const first = !after;
      after = d.next;
      if (first || d.restart) view.replay(d.events); else if (d.events.length) view.update({ batch: d.events });
    } catch { /* next poll */ } finally { loading = false; }
  }

  function mount() {
    if (frame) return;
    frame = el("iframe", { src: WINDOW, title: "Deepy chat" });
    frame.addEventListener("load", () => {
      view = frame.contentWindow.DeepyWindow;
      if (!view) return;
      view.onSubmit = text => send(text);
      view.onGap = () => load();
      load(true);
    });
    $("#chat-frame-wrap").append(frame);
  }

  async function send(text) {
    try {
      await api("chat/send", { method: "POST", body: { text, attach: S.attach.map(({ job, index, upload }) => ({ job, index, upload })) } });
      S.attach = []; renderAttach(); poll();
    } catch (e) { toast(e.message, true); }
  }

  async function poll() {
    clearTimeout(timer);
    if (llmMode()) return;
    let busy = false;
    try {
      const st = await api(`chat?since=${since}`);
      for (const u of st.live) view?.update(u.data);
      since = st.last;
      busy = st.status === "queued" || st.status === "running";
      $("#chat-status").textContent = st.status === "queued" ? "Waiting for Deepy (it starts when the generation queue is idle)…"
        : st.status === "running" ? "Deepy is answering…" : st.status === "error" ? `Error: ${st.error}` : st.status === "cancelled" ? "Stopped." : "";
      $("#chat-stop").classList.toggle("hidden", !busy);
      if (lastStatus && busy !== (lastStatus === "queued" || lastStatus === "running") && !busy) { view?.update({ type: "status", status: null }); load(); }
      lastStatus = st.status;
      const reply = (st.reply || "").trim();
      $("#chat-reply").replaceChildren(reply ? document.createTextNode(reply) : el("span", { class: "hint", text: "Nothing yet." }));
      $("#use-img").disabled = $("#use-vid").disabled = !reply || st.status !== "done";
      const sel = $("#chat-sessions");
      sel.replaceChildren(...st.sessions.map(x => el("option", { value: x.id, text: x.title, selected: x.current })));
    } catch { /* WanGP busy */ }
    if (S.view === "chat" || busy) timer = setTimeout(poll, busy ? 700 : 4000);
  }

  function renderAttach() {
    const box = $("#chat-attach");
    if (!S.attach.length) { box.replaceChildren(el("span", { class: "hint", text: "Use 💬 on any image or video to attach it." })); return; }
    box.replaceChildren(...S.attach.map((r, i) => el("div", { class: "att" },
      r.media === "video" ? el("video", { src: refUrl(r), muted: true }) : el("img", { src: refUrl(r), alt: "" }),
      el("button", { type: "button", text: "×", onclick: () => { S.attach.splice(i, 1); renderAttach(); } }))));
  }

  $("#chat-new").onclick = async () => { if (llmMode()) return LLMChat.newChat(); try { await api("chat/new", { method: "POST" }); after = 0; since = 0; load(true); poll(); } catch (e) { toast(e.message, true); } };
  $("#chat-sessions").onchange = async e => { if (llmMode()) return LLMChat.open(e.target.value); try { await api("chat/open", { method: "POST", body: { id: e.target.value } }); since = 0; load(true); poll(); } catch (err) { toast(err.message, true); } };
  $("#chat-stop").onclick = () => llmMode() ? LLMChat.stop() : api("chat/stop", { method: "POST" }).then(poll);
  $$(".quick .btn").forEach(b => b.onclick = () => {
    if (llmMode()) return LLMChat.quick(b.dataset.qLlm || b.dataset.q);
    try {
      const input = frame?.contentDocument?.querySelector("textarea");
      if (input) { input.value = b.dataset.q; input.focus(); input.dispatchEvent(new Event("input", { bubbles: true })); return; }
    } catch { /* cross-origin */ }
    send(b.dataset.q);
  });
  $("#use-img").onclick = () => { $("#img-prompt").value = $("#chat-reply").textContent.trim(); showView("create"); showStep("image"); toast("Pasted into the image prompt"); };
  $("#use-vid").onclick = () => { $("#vid-prompt").value = $("#chat-reply").textContent.trim(); showView("create"); showStep("video"); toast("Pasted into the motion prompt"); };

  function applyMode() {
    const llm = llmMode(), st = (S.system && S.system.llm) || {};
    $("#llm-chat").classList.toggle("hidden", !llm);
    $("#chat-frame-wrap").classList.toggle("hidden", llm);
    if (!llm) $("#llm-sys-wrap").classList.add("hidden");  // in LLM mode, render() shows it for the prompt-writer mode
    $("#llm-modes").classList.toggle("hidden", !llm);
    $("#llm-del").classList.toggle("hidden", !llm);
    $$(".quick .btn").forEach(b => { b.dataset.label ??= b.textContent; b.textContent = llm && b.dataset.labelLlm ? b.dataset.labelLlm : b.dataset.label; });
    return { llm, st };
  }

  return {
    show() { if (applyMode().llm) return LLMChat.show(); mount(); view?.shown?.(); poll(); },
    renderAttach,
    attach(ref) { if (!S.attach.some(r => r.job === ref.job && r.index === ref.index && r.upload === ref.upload)) S.attach.push(ref); renderAttach(); },
    availability(a) {
      const { llm, st } = applyMode();
      const switched = llm !== wasLlm; wasLlm = llm;
      if (switched && S.view === "chat") setTimeout(() => Chat.show(), 0);
      if (llm) {
        $("#chat-unavail").classList.add("hidden");
        $("#chat-engine").textContent = `Chatting with ${st.model || "Reverie's prompt-writer model"}. It loads on the GPU when you send a message and unloads when idle or when a generation needs the GPU.`;
        return;
      }
      if (!a) return;
      avail = a;
      if (st.state === "downloading" || st.state === "installing") {
        a = { ...a };
        $("#chat-engine").dataset.llm = `${st.model || "The prompt-writer model"} is ${st.state === "installing" ? "installing" : `downloading${st.progress != null ? ` (${Math.round(st.progress * 100)}%)` : ""}`}; chat uses Deepy until it's ready.`;
      } else delete $("#chat-engine").dataset.llm;
      $("#chat-unavail").textContent = a.available ? "" : `Chat needs Deepy: ${a.reason || "it is not available"}. Choose an engine in WanGP → Configuration → Prompt Enhancer / Deepy.`;
      $("#chat-unavail").classList.toggle("hidden", !!a.available);
      $("#chat-engine").textContent = (a.available ? `Chatting with Deepy ${a.type === "prime" ? "Prime" : "Zero"}, on the LLM engine set in WanGP's Configuration → Prompt Enhancer / Deepy.` : "")
        + ($("#chat-engine").dataset.llm ? " " + $("#chat-engine").dataset.llm : "");
    },
  };
})();

// ---------------------------------------------------------------- polling
let lastJobsJson = "";
async function refreshJobs() {
  try {
    const js = await api("jobs");
    const txt = JSON.stringify(js);
    let finished = false;
    S.jobs.filter(o => o.status === "running" || o.status === "queued").forEach(o => {
      const n = js.find(x => x.id === o.id);
      if (n && n.status === "error") toast(n.error || "Job failed", true);
      if (n && n.status !== "running" && n.status !== "queued") finished = true;
    });
    S.jobs = js;
    if (txt !== lastJobsJson) { lastJobsJson = txt; renderFeed(); if (S.view === "gallery") renderGallery(); }
    if (finished) refreshModels();  // a first use may have downloaded a model
  } catch { /* WanGP busy or restarting */ }
}

async function loop(fn, fast, slow, busy) {
  for (;;) {
    await fn();
    await new Promise(r => setTimeout(r, busy() ? fast : slow));
  }
}

(async function init() {
  attachWanGPHeader();
  Enhance.init();
  await refreshSystem();
  await refreshModels();
  await refreshJobs();
  loop(refreshJobs, 1200, 5000, () => S.jobs.some(j => j.status === "queued" || j.status === "running"));
  loop(async () => { if (!S.system || !S.system.ready || S.view === "models" || S.models.some(m => m.status === "downloading")) await refreshModels(); if (S.view === "models") refreshLoraDownloads(); },
    2000, 15000, () => !S.system || !S.system.ready || S.view === "models" || S.models.some(m => m.status === "downloading"));
  loop(refreshSystem, 4000, 15000, () => !S.system || !S.system.ready);
})();
