// SceneShelf: small progressive enhancements, no framework.

// The texts of this file in the language of the page; English when there is no translation (see i18n.py).
const TEXTS = JSON.parse(document.getElementById("texts")?.textContent || "{}");
const tr = (text, values = {}) => (TEXTS[text] || text).replace(/%\((\w+)\)s/g, (_, name) => values[name]);

(() => {
  const base = document.body.dataset.base || "";

  // Ask before actions that change things: a title, one sentence per line, a named button.
  const ask = document.getElementById("confirm-dialog");
  document.addEventListener("submit", (event) => {
    const form = event.target;
    const title = form.dataset.confirm;
    if (!title || form.dataset.confirmed === "1") return;
    event.preventDefault();
    if (!ask) {
      if (window.confirm(title)) { form.dataset.confirmed = "1"; form.requestSubmit(); }
      return;
    }
    const kind = form.dataset.confirmKind || "info";
    ask.dataset.kind = kind;
    document.getElementById("confirm-title").textContent = title;
    const text = document.getElementById("confirm-text");
    text.replaceChildren(...(form.dataset.confirmText || "").split(/(?<=[.!?])\s+/).filter(Boolean).map((line) => {
      const p = document.createElement("p");
      p.textContent = line;
      return p;
    }));
    const ok = document.getElementById("confirm-ok");
    ok.textContent = form.dataset.confirmOk || tr("OK");
    ok.className = `btn ${kind === "danger" ? "danger" : "primary"}`;
    ask.returnValue = "";
    ask.onclose = () => {
      if (ask.returnValue === "ok") { form.dataset.confirmed = "1"; form.requestSubmit(); }
    };
    ask.showModal();
    ok.focus();
  });
  if (ask) ask.addEventListener("click", (event) => { if (event.target === ask) ask.close(); });

  // Live job progress; reload the page once all jobs are done.
  const box = document.getElementById("jobs");
  let hadJobs = box && box.children.length > 0;
  async function poll() {
    try {
      const response = await fetch(`${base}/api/v1/status?stats=false`, { credentials: "same-origin" });
      if (!response.ok) return;
      const data = await response.json();
      render(data.jobs);
      if (hadJobs && data.jobs.length === 0 && !document.querySelector("form :focus")) {
        window.location.reload();
        return;
      }
      hadJobs = data.jobs.length > 0;
    } catch (_) { /* server restarting */ }
    setTimeout(poll, hadJobs ? 2000 : 8000);
  }
  function render(jobs) {
    if (!box) return;
    box.replaceChildren(...jobs.map((job) => {
      const el = document.createElement("div");
      el.className = "job";
      const title = document.createElement("div");
      title.className = "title";
      title.textContent = job.title;
      const pct = document.createElement("div");
      pct.className = "pct";
      pct.textContent = job.state === "queued" ? tr("queued") : `${Math.round(job.progress * 100)}%`;
      const msg = document.createElement("div");
      msg.className = "msg";
      msg.textContent = job.message || "";
      const bar = document.createElement("div");
      bar.className = "bar";
      const fill = document.createElement("span");
      fill.style.width = `${Math.round(job.progress * 100)}%`;
      bar.append(fill);
      el.append(title, pct, msg, bar);
      return el;
    }));
  }
  if (box) poll();

  // Sorting page: refresh the preview while typing a template.
  const tpl = document.querySelector("[data-live-template]");
  if (tpl) {
    let timer;
    tpl.addEventListener("input", () => {
      clearTimeout(timer);
      timer = setTimeout(() => {
        const url = new URL(window.location.href);
        url.searchParams.set("template", tpl.value);
        window.location.replace(url.toString());
      }, 900);
    });
    tpl.focus();
    tpl.setSelectionRange(tpl.value.length, tpl.value.length);
  }

  // Folded sections keep their state while the page reloads.
  document.querySelectorAll("details[data-remember]").forEach((el) => {
    const key = `open:${el.dataset.remember}`;
    if (sessionStorage.getItem(key) === "1") el.open = true;
    el.addEventListener("toggle", () => sessionStorage.setItem(key, el.open ? "1" : "0"));
  });

  // Insert a token into the template field.
  document.querySelectorAll("[data-token]").forEach((el) => el.addEventListener("click", () => {
    if (!tpl) return;
    tpl.setRangeText(`{${el.dataset.token}}`, tpl.selectionStart, tpl.selectionEnd, "end");
    tpl.dispatchEvent(new Event("input"));
  }));

  // Pre database: show an NFO in a dialog.
  const dialog = document.getElementById("nfo-dialog");
  if (dialog) {
    document.addEventListener("click", async (event) => {
      const opener = event.target.closest(".nfo-open");
      if (opener) {
        document.getElementById("nfo-title").textContent = opener.dataset.title || opener.textContent.trim();
        const body = document.getElementById("nfo-body");
        body.textContent = tr("Loading …");
        dialog.showModal();
        try {
          const response = await fetch(opener.dataset.nfo, { credentials: "same-origin" });
          body.innerHTML = await response.text();
        } catch (_) {
          body.textContent = tr("Could not load the NFO.");
        }
      }
      if (event.target.closest("[data-close]") || event.target === dialog) dialog.close();
    });
  }
})();


// Pill pickers in the settings: an ordered list (drag or arrow keys, click to switch off) or a set.
document.querySelectorAll("[data-pills]").forEach((box) => {
  const ordered = box.dataset.pills === "order";
  const field = box.parentElement.querySelector("[data-pills-value]");
  const pills = () => [...box.querySelectorAll(".pill")];
  const sync = () => {
    pills().forEach((p) => p.setAttribute("aria-pressed", p.classList.contains("on")));
    if (ordered) {  // switched-off pills go to the end, the rest are numbered
      pills().filter((p) => !p.classList.contains("on")).forEach((p) => box.appendChild(p));
      pills().forEach((p, i) => { p.querySelector(".pill-n").textContent = p.classList.contains("on") ? i + 1 : ""; });
    }
    field.value = pills().filter((p) => p.classList.contains("on")).map((p) => p.dataset.value).join(",");
  };
  const add = (value) => {
    value = value.trim().toUpperCase();
    if (!value) return;
    let pill = pills().find((p) => p.dataset.value.toUpperCase() === value);
    if (!pill) {
      pill = document.createElement("button");
      pill.type = "button"; pill.className = "pill"; pill.dataset.value = value; pill.textContent = value;
      box.insertBefore(pill, box.querySelector(".pill-add"));
    }
    pill.classList.add("on");
    sync();
  };
  box.addEventListener("click", (e) => {
    const pill = e.target.closest(".pill");
    if (!pill) return;
    if (ordered && pill.classList.contains("on") && pills().filter((p) => p.classList.contains("on")).length === 1) return;  // keep one
    pill.classList.toggle("on");
    sync();
  });
  const input = box.querySelector(".pill-add");
  if (input) {
    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === ",") { e.preventDefault(); add(input.value); input.value = ""; }
    });
    input.addEventListener("blur", () => { add(input.value); input.value = ""; });
  }
  if (!ordered) return sync();
  // Pointer events instead of HTML5 drag and drop: works with mouse, touch and pen alike.
  let drag = null, moved = false;
  box.addEventListener("pointerdown", (e) => {
    const pill = e.target.closest(".pill.on");
    if (!pill || e.button !== 0) return;
    drag = { pill, x: e.clientX, y: e.clientY, active: false };
    moved = false;
  });
  box.addEventListener("pointermove", (e) => {
    if (!drag) return;
    if (!drag.active) {
      if (Math.hypot(e.clientX - drag.x, e.clientY - drag.y) < 5) return;
      drag.active = true;
      drag.pill.setPointerCapture(e.pointerId);
      drag.pill.classList.add("dragging");
    }
    e.preventDefault();
    const over = pills().find((p) => p !== drag.pill && p.classList.contains("on") && (() => {
      const r = p.getBoundingClientRect();
      return e.clientX >= r.left && e.clientX <= r.right && e.clientY >= r.top - 4 && e.clientY <= r.bottom + 4;
    })());
    if (over) {
      const r = over.getBoundingClientRect();
      box.insertBefore(drag.pill, e.clientX < r.left + r.width / 2 ? over : over.nextSibling);
      sync();
    }
  });
  const drop = () => {
    if (drag && drag.active) {  // swallow the click that ends a drag, and only that one
      drag.pill.classList.remove("dragging"); moved = true; sync();
      setTimeout(() => { moved = false; }, 0);
    }
    drag = null;
  };
  box.addEventListener("pointerup", drop);
  box.addEventListener("pointercancel", drop);
  box.addEventListener("click", (e) => { if (moved) { e.stopImmediatePropagation(); moved = false; } }, true);
  box.addEventListener("keydown", (e) => {
    const pill = e.target.closest(".pill.on");
    if (!pill || !["ArrowLeft", "ArrowRight"].includes(e.key)) return;
    e.preventDefault();
    const sib = e.key === "ArrowLeft" ? pill.previousElementSibling : pill.nextElementSibling;
    if (sib && sib.classList.contains("on")) box.insertBefore(pill, e.key === "ArrowLeft" ? sib : sib.nextSibling);
    sync();
    pill.focus();
  });
  sync();
});


// Indexer editor (settings): rows become one JSON field when the form is sent.
(() => {
  const list = document.getElementById("indexers");
  if (!list) return;
  const field = document.getElementById("f-newznab");
  const empty = document.getElementById("indexers-empty");
  const refresh = () => { empty.hidden = list.children.length > 0; };
  document.querySelectorAll("[data-add-indexer]").forEach((btn) => btn.addEventListener("click", () => {
    const row = document.getElementById("indexer-row").content.firstElementChild.cloneNode(true);
    row.querySelector('[data-k="name"]').value = btn.dataset.addIndexer;
    row.querySelector('[data-k="url"]').value = btn.dataset.url;
    list.appendChild(row);
    refresh();
    row.querySelector(btn.dataset.addIndexer ? '[data-k="api_key"]' : '[data-k="name"]').focus();
  }));
  list.addEventListener("click", (e) => {
    const remove = e.target.closest("[data-remove]");
    if (remove) { remove.closest(".indexer").remove(); refresh(); }
  });
  field.form.addEventListener("submit", () => {
    field.value = JSON.stringify([...list.querySelectorAll(".indexer")].map((row) => {
      const get = (k) => row.querySelector(`[data-k="${k}"]`).value.trim();
      return { name: get("name"), url: get("url"), api_key: get("api_key"), categories: get("categories"), was: row.dataset.was };
    }).filter((ix) => ix.url && ix.url !== "https://"));
  });
})();


// Tooltips: any element with data-tip, and icon buttons, which show their aria-label. Shown on hover and
// keyboard focus, read out by screen readers.
(() => {
  const TIPS = "[data-tip], .btn[aria-label], .icon-btn[aria-label], .info-btn[aria-label]";
  const tip = document.createElement("div");
  tip.className = "tooltip";
  tip.setAttribute("role", "tooltip");
  tip.hidden = true;
  document.body.appendChild(tip);
  let n = 0;
  document.querySelectorAll("[data-tip]").forEach((el) => {
    const desc = document.createElement("span");
    desc.className = "sr-only";
    desc.id = `tip-${++n}`;
    desc.textContent = el.dataset.tip;
    el.appendChild(desc);
    el.setAttribute("aria-describedby", desc.id);
    if (!el.matches("a, button, input, select, textarea, [tabindex]")) el.tabIndex = 0;
  });
  const show = (el) => {
    tip.textContent = el.dataset.tip || el.getAttribute("aria-label");
    tip.hidden = false;
    const r = el.getBoundingClientRect(), t = tip.getBoundingClientRect();
    let left = r.left + r.width / 2 - t.width / 2;
    left = Math.max(8, Math.min(left, window.innerWidth - t.width - 8));
    const above = r.top - t.height - 8;
    tip.style.left = `${left}px`;
    tip.style.top = `${above > 8 ? above : r.bottom + 8}px`;
  };
  const hide = () => { tip.hidden = true; };
  document.addEventListener("mouseover", (e) => { const el = e.target.closest(TIPS); if (el) show(el); });
  document.addEventListener("mouseout", (e) => { if (e.target.closest(TIPS)) hide(); });
  document.addEventListener("focusin", (e) => { const el = e.target.closest(TIPS); if (el) show(el); });
  document.addEventListener("focusout", hide);
  document.addEventListener("click", (e) => { if (e.target.closest("button")) hide(); });  // it may close what it is in
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") hide(); });
  window.addEventListener("scroll", hide, true);
})();

// Discover: the arrows beside a shelf scroll it by a screenful of covers.
document.addEventListener("click", (event) => {
  const button = event.target.closest("[data-scroll]");
  if (!button) return;
  const row = button.closest(".shelf").querySelector(".shelf-row");
  row.scrollBy({ left: Number(button.dataset.scroll) * row.clientWidth * 0.9, behavior: "smooth" });
});

// Parts loaded after the page: the band card (it may ask MusicBrainz first) and the PreDB statistics.
document.querySelectorAll("[data-load]").forEach(async (box) => {
  // The statistics stay and say so; a missing band card is no loss.
  const failed = () => { const line = box.querySelector(".empty"); if (line) line.textContent = tr("Could not load this. Reload the page to try again."); else box.remove(); };
  try {
    let r;
    do r = await fetch(box.dataset.load, { credentials: "same-origin" }); while (r.status === 202); // still counting: ask again
    if (r.ok) box.innerHTML = await r.text(); else failed();
  } catch { failed(); }
});

// PreDB → Sources and Settings → Backup: upload a large file with a progress bar, then reload to show what happened.
document.querySelectorAll("form[data-upload]").forEach((form) => {
  const input = form.querySelector("input[type=file]");
  const state = form.querySelector(".upload-state");
  const bar = form.querySelector("progress");
  input.addEventListener("change", () => {
    const file = input.files[0];
    if (!file) return;
    if (file.size > Number(form.dataset.uploadMax)) {
      state.textContent = `${file.name} ${form.dataset.uploadTooLarge || tr("is too large.")}`;
      input.value = "";
      return;
    }
    const xhr = new XMLHttpRequest();
    xhr.open("POST", form.action);
    xhr.setRequestHeader("X-Upload", "1");
    xhr.upload.addEventListener("progress", (event) => {
      if (!event.lengthComputable) return;
      bar.value = Math.round((event.loaded / event.total) * 100);
      state.textContent = tr("Uploading %(name)s: %(percent)s %", { name: file.name, percent: bar.value });
    });
    xhr.addEventListener("load", () => window.location.reload());
    xhr.addEventListener("error", () => { state.textContent = tr("The upload failed. Is SceneShelf still running?"); });
    bar.hidden = false;
    form.querySelector("label").classList.add("disabled");
    xhr.send(new FormData(form));
  });
});

// Settings: the i beside a setting shows its longer explanation in the side panel (a drawer on small screens).
(() => {
  const panel = document.getElementById("info-panel");
  if (!panel) return;
  const body = document.getElementById("info-body");
  const intro = [...body.childNodes];
  let current = null;
  const close = () => {
    body.replaceChildren(...intro);
    panel.classList.remove("open", "showing");
    if (current) {
      current.classList.remove("info-on");
      current.querySelector(".info-btn")?.classList.remove("on");
    }
    current = null;
  };
  document.addEventListener("click", (event) => {
    const button = event.target.closest(".info-btn");
    if (button) {
      const group = document.getElementById(button.dataset.info);
      const more = group?.querySelector("template.more");
      if (!more || group === current) { close(); return; }
      close();
      body.replaceChildren(more.content.cloneNode(true));
      group.classList.add("info-on");
      button.classList.add("on");
      current = group;
      panel.classList.add("open", "showing");
      panel.querySelector(".info-card").scrollTop = 0;
      return;
    }
    if (event.target.closest("[data-info-close]")) close();
  });
  document.addEventListener("keydown", (event) => { if (event.key === "Escape" && current) close(); });
})();

// Settings: the fields of a download client show only while that client is chosen.
document.querySelectorAll("[data-when]").forEach((box) => {
  const select = document.getElementById(box.dataset.when);
  if (!select) return;
  const show = () => { box.hidden = !box.dataset.is.split(" ").includes(select.value); };
  select.addEventListener("change", show);
  show();
});

// Settings: "Save changes" shows only once something differs from what is saved.
(() => {
  const form = document.getElementById("settings-form");
  const save = document.querySelector(".save-float");
  if (!form || !save) return;
  // Every field counts, also the indexer rows and the pill pickers' hidden values.
  const state = () => [...form.elements].filter((el) => el.name)
    .map((el) => `${el.name}=${el.type === "checkbox" || el.type === "radio" ? el.checked : el.value}`).join("\u0001");
  const saved = state();
  let queued = false;
  const check = () => {
    queued = false;
    save.hidden = state() === saved;
  };
  const later = () => { if (!queued) { queued = true; setTimeout(check, 0); } };
  ["input", "change", "click", "pointerup", "keyup"].forEach((type) => form.addEventListener(type, later));
  check();
})();

// Every password and key field gets the eye, to check what was typed or pasted. Stored ones are never sent.
(() => {
  const eye = document.getElementById("eye-button");
  const rows = document.getElementById("indexer-row"); // new indexer rows are cloned from this template
  [document, rows?.content].filter(Boolean).forEach((root) => {
    root.querySelectorAll("input[type=password]:not([readonly])").forEach((input) => {
      const field = Object.assign(document.createElement("span"), { className: "copy-field" });
      field.dataset.secret = "";
      input.replaceWith(field);
      field.append(input, eye.content.cloneNode(true));
    });
  });
})();

// Copy buttons, a hidden key that the eye shows, and addresses completed with the page's own origin.
(() => {
  document.querySelectorAll("input[data-origin]").forEach((input) => {
    input.value = location.origin + input.value;
    if (input.dataset.copyValue) input.dataset.copyValue = location.origin + input.dataset.copyValue;
  });
  // The autobrr URL follows the choice for releases whose genre is not known yet.
  document.querySelectorAll("select[data-hook-unknown]").forEach((select) => {
    select.addEventListener("change", () => {
      const hook = document.getElementById("f-hook");
      const set = (url) => url.replace(/&unknown=\w+/, `&unknown=${select.value}`);
      hook.value = set(hook.value);
      hook.dataset.copyValue = set(hook.dataset.copyValue);
    });
  });
  document.addEventListener("click", async (event) => {
    const reveal = event.target.closest("[data-reveal]");
    if (reveal) {
      const input = reveal.closest("[data-secret]").querySelector("input");
      const shown = input.type === "text";
      input.type = shown ? "password" : "text";
      reveal.classList.toggle("on", !shown);
      reveal.setAttribute("aria-pressed", String(!shown));
      return;
    }
    const copy = event.target.closest("[data-copy]");
    if (!copy) return;
    const input = document.querySelector(copy.dataset.copy);
    const value = input.dataset.copyValue || input.value;
    try {
      await navigator.clipboard.writeText(value);
    } catch {
      // Plain http on a LAN address has no clipboard API: fall back to a selected copy.
      const area = Object.assign(document.createElement("textarea"), { value });
      document.body.append(area); area.select(); document.execCommand("copy"); area.remove();
    }
    copy.classList.add("copied");
    setTimeout(() => copy.classList.remove("copied"), 1400);
  });
})();

// Settings: "Show advanced" shows the settings most people never change, on every settings page
// at once, like Radarr. The browser remembers it.
(() => {
  const toggle = document.querySelector("[data-adv-toggle]");
  const main = document.querySelector(".settings-main");
  if (!toggle || !main) return;
  // The state is set on <html> by a script in the page head, before the first paint (no flicker).
  const root = document.documentElement;
  const apply = (on) => {
    if (on) root.dataset.adv = "1"; else delete root.dataset.adv;
    toggle.setAttribute("aria-pressed", String(on));
  };
  let on = root.dataset.adv === "1";
  // A link straight to an advanced setting shows it, without changing what the browser remembers.
  const target = location.hash && document.getElementById(location.hash.slice(1));
  apply(on || Boolean(target && target.closest(".form-group.adv")));
  toggle.addEventListener("click", () => {
    on = root.dataset.adv !== "1";
    try { localStorage.setItem("sceneshelf.advanced", on ? "1" : "0"); } catch { /* private mode */ }
    apply(on);
  });
})();

// Settings -> General -> Appearance: show a mode or accent colour at once, before it is saved.
(() => {
  const mode = document.getElementById("f-theme_mode"), accent = document.getElementById("f-theme_accent");
  if (!mode || !accent) return;
  const root = document.documentElement, light = matchMedia("(prefers-color-scheme: light)");
  const apply = () => {
    root.dataset.mode = mode.value;
    root.dataset.accent = accent.value;
    const on = mode.value === "light" || (mode.value === "system" && light.matches);
    if (on) root.dataset.light = ""; else delete root.dataset.light;
  };
  mode.addEventListener("change", apply);
  accent.addEventListener("change", apply);
})();

// Genre dialog: tick one or several genres for the field next to the button.
(() => {
  const dialog = document.getElementById("genre-dialog");
  if (!dialog) return;
  const base = document.body.dataset.base || "";
  const search = document.getElementById("genre-search"), list = document.getElementById("genre-options");
  const picked = document.getElementById("genre-picked"), apply = document.getElementById("genre-ok");
  const key = (genre) => genre.toLowerCase().replace(/[\s.\-_]/g, "");  // as genres.spelling_key()
  const split = (text) => text.split(",").map((part) => part.trim()).filter(Boolean);
  // As genres.matches(): "Rock" also finds "Hard Rock", so ticking it ticks that one as well.
  const words = (genre) => new Set(genre.toLowerCase().replace("dance hall", "dancehall").split(/[^a-z0-9&]+/).filter(Boolean));
  const finds = (a, b) => key(a) === key(b)
    || (!exact && (words(b).has(key(a)) || [...words(a)].every((word) => words(b).has(word))));
  let field, opener, exact = false, loaded = null;
  let chosen = new Map();  // key -> genre, in the order they were ticked

  const boxes = (inside = list) => [...inside.querySelectorAll(".genre-option input")];
  const isOn = (genre) => [...chosen.values()].some((one) => finds(one, genre));

  function add(genres) {
    genres.forEach((genre) => { if (!isOn(genre)) chosen.set(key(genre), genre); });
    // What a broader choice finds anyway needs no entry of its own.
    const all = [...chosen];
    all.forEach(([id, genre]) => {
      if (all.some(([other, one]) => other !== id && chosen.has(other) && finds(one, genre))) chosen.delete(id);
    });
  }

  function remove(genres) {
    // Without "Hard Rock", "Rock" has to go too: the other genres it found stay, each on its own.
    const gone = (genre) => genres.some((one) => key(one) === key(genre));
    const before = boxes().map((box) => box.value).filter((genre) => isOn(genre) && !gone(genre));
    [...chosen].forEach(([id, one]) => { if (genres.some((genre) => finds(one, genre))) chosen.delete(id); });
    add(before.filter((genre) => !genres.some((one) => finds(genre, one))));
  }

  function show() {
    boxes().forEach((box) => { box.checked = isOn(box.value); });
    list.querySelectorAll(".genre-family").forEach((family) => {
      const all = boxes(family), on = all.filter((box) => box.checked).length;
      const head = family.querySelector(".family-box");
      if (head) { head.checked = on === all.length; head.indeterminate = on > 0 && on < all.length; }
      family.querySelector(".family-state").textContent = !on ? "" : on === all.length ? tr("all chosen") : tr("%(n)s chosen", { n: on });
    });
    picked.replaceChildren(...[...chosen].map(([id, genre]) => {
      const chip = document.createElement("button");
      chip.type = "button";
      chip.className = "chip genre";
      chip.textContent = `${genre} ×`;
      chip.setAttribute("aria-label", tr("Remove %(name)s", { name: genre }));
      chip.addEventListener("click", () => { chosen.delete(id); show(); });
      return chip;
    }));
    document.getElementById("genre-clear").disabled = !chosen.size;
  }

  function filter() {
    const wanted = key(search.value);
    let known = false;
    list.querySelectorAll(".genre-family").forEach((family) => {
      const named = wanted && key(family.querySelector("b").textContent).includes(wanted);
      let any = false;
      family.querySelectorAll(".genre-option").forEach((option) => {
        option.hidden = !named && !option.dataset.key.includes(wanted);
        any ||= !option.hidden;
        known ||= option.dataset.key === wanted;
      });
      family.hidden = !any;
      family.open = Boolean(wanted) && any;  // a search shows its finds, else only the families show
    });
    // Not in the list: it can still be used, the same as typing it into the field.
    list.querySelector(".genre-add")?.remove();
    if (!wanted || known || search.value.includes(",")) return;
    const button = document.createElement("button");
    button.type = "button";
    button.className = "btn genre-add";
    button.textContent = tr("Add “%(name)s”", { name: search.value.trim() });
    button.addEventListener("click", addTyped);
    list.append(button);
  }

  function addTyped() {
    add(split(search.value).map((genre) => boxes().find((box) => key(box.value) === key(genre))?.value || genre));
    search.value = "";
    filter();
    show();
    search.focus();
  }

  document.addEventListener("click", async (event) => {
    const button = event.target.closest("[data-genre-pick]");
    if (!button) return;
    opener = button;
    field = opener.parentElement.querySelector("input");
    exact = field.form.elements.match_mode?.value === "exact";
    chosen = new Map(split(field.value).map((genre) => [key(genre), genre]));
    document.getElementById("genre-hint").hidden = exact;
    search.value = "";
    const of = button.dataset.genrePick;
    if (loaded === of) filter(); else list.textContent = tr("Loading …");
    show();
    dialog.showModal();
    list.scrollTop = 0;
    search.focus();
    if (loaded === of) return;
    try {
      const response = await fetch(`${base}/genres?of=${of}`, { credentials: "same-origin" });
      if (!response.ok || response.redirected) throw new Error(response.status);
      list.innerHTML = await response.text();
      loaded = of;
      filter();
      show();
    } catch (_) {
      list.textContent = tr("Could not load the genres. You can still type them into the field.");
    }
  });
  list.addEventListener("change", (event) => {
    const family = event.target.matches(".family-box") && event.target.closest(".genre-family");
    const genres = family ? boxes(family).map((box) => box.value) : [event.target.value];
    if (event.target.checked) add(genres); else remove(genres);
    show();
  });
  search.addEventListener("input", filter);
  search.addEventListener("keydown", (event) => {
    if (event.key !== "Enter") return;
    event.preventDefault();
    if (search.value.trim()) addTyped(); else apply.click();
  });
  document.getElementById("genre-clear").addEventListener("click", () => { chosen.clear(); show(); });
  apply.addEventListener("click", () => {
    field.value = [...chosen.values()].join(", ");
    dialog.close();
    if (opener.hasAttribute("data-submit")) field.form.requestSubmit();
  });
  dialog.addEventListener("click", (event) => {
    if (event.target === dialog || event.target.closest("[data-genre-cancel]")) dialog.close();
  });
})();

// A page that takes a moment: a thin bar runs along the top, and a form sent twice in a row is only sent once.
(() => {
  const bar = document.createElement("div");
  bar.className = "page-loading";
  bar.hidden = true;
  document.body.append(bar);
  let timer = 0, sent = null;
  const stop = () => { clearTimeout(timer); bar.hidden = true; sent?.classList.remove("sending"); sent = null; };
  const start = () => {
    clearTimeout(timer);
    timer = setTimeout(() => {
      bar.hidden = false;
      timer = setTimeout(stop, 60000); // no new page came: a download, or the server is gone
    }, 300);
  };
  // On window: after the page's own handlers, which may ask first or send the form themselves.
  window.addEventListener("submit", (event) => {
    if (event.defaultPrevented || event.target.target === "_blank" || event.target.method === "dialog") return;
    if (sent === event.target) { event.preventDefault(); return; }
    sent?.classList.remove("sending");
    sent = event.target;
    sent.classList.add("sending");
    start();
  });
  window.addEventListener("click", (event) => {
    const link = event.target.closest?.("a[href]");
    if (!link || event.defaultPrevented || event.button || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    if (link.target === "_blank" || link.hasAttribute("download") || link.origin !== window.location.origin) return;
    if (link.hash && link.pathname === window.location.pathname && link.search === window.location.search) return;
    start();
  });
  window.addEventListener("pageshow", stop); // also when the browser's Back brings this page back as it was
})();
