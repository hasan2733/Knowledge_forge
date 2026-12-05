/* Learn tab: today's study block, short grounded lessons with questions, and a mastery map.
 * The server keeps the learner model (mastery, review dates, mistakes) under an id stored here. */
(() => {
  "use strict";
  const KF = window.KF;
  const { $, el, icon, fill, api, toast, setLoading, renderMarkdown } = KF;
  const KIND = { review: "Review", remediate: "Fill a gap", learn: "New" };
  const STATUS = { mastered: "Mastered", learning: "In progress", new: "Not started" };

  const learner = (() => {
    let id = localStorage.getItem("kf-learner");
    if (!id || !/^[A-Za-z0-9_-]{8,64}$/.test(id)) {
      id = (crypto.randomUUID ? crypto.randomUUID() : `${Date.now()}-${Math.random().toString(36).slice(2)}`).replace(/[^A-Za-z0-9_-]/g, "");
      localStorage.setItem("kf-learner", id);
    }
    return id;
  })();

  let plan = null;          // last /api/learn/plan response
  let lesson = null;        // current lesson
  let answers = [];         // per question: {correct}
  let loadedOnce = false;

  const body = (extra = {}) => ({ learner, ...KF.scopeBody($("#learn-group").value), ...extra });
  const out = () => $("#learn-main");
  const fail = (box, err) => {
    fill(box, el("div", { class: "state-box" }, icon("alert"), el("p", {}, err.message)));
    toast(err.message, "error");
  };

  function meter(p, label) {
    const pct = Math.round(p * 100);
    return el("span", { class: "meter", role: "meter", "aria-valuemin": "0", "aria-valuemax": "100", "aria-valuenow": String(pct),
      "aria-label": `${label}: ${pct}% mastery` }, el("span", { class: "meter-fill", style: `width:${pct}%` }));
  }

  /* ─── Plan ─── */
  async function loadPlan(btn) {
    setLoading(btn, true);
    fill(out(), el("div", { class: "skeleton", style: "height:220px" }));
    try {
      plan = await api("/api/learn/plan", { method: "POST", body: body({ minutes: +$("#learn-minutes").value }) });
      renderPlan();
      loadProgress();
    } catch (err) { fail(out(), err); }
    finally { setLoading(btn, false); }
  }

  function renderPlan() {
    const p = plan.progress;
    const stats = el("dl", { class: "learn-stats" },
      [["Mastered", p.mastered], ["In progress", p.learning], ["Not started", p.new], ["Due today", p.due], ["Day streak", p.streak]]
        .map(([k, v]) => el("div", {}, el("dt", {}, k), el("dd", {}, String(v)))));
    if (!plan.items.length) {
      fill(out(), stats, el("div", { class: "state-box" }, icon("check"),
        el("p", {}, "Nothing is due and everything you can start is mastered. Add sources to open new topics.")));
      return;
    }
    const list = el("ol", { class: "block-list" }, plan.items.map((it, i) => el("li", { class: "block-item" },
      el("div", { class: "block-main" },
        el("span", { class: `kind kind-${it.kind}` }, KIND[it.kind]),
        el("h3", {}, it.name),
        el("p", { class: "muted" }, it.reason),
        whyOrder(it)),
      el("div", { class: "block-side" },
        meter(it.mastery, it.name),
        el("span", { class: "muted" }, `${it.minutes} min`),
        el("button", { class: `btn small${i === 0 ? " primary" : ""}`, onclick: (e) => openLesson(it, e.currentTarget) },
          i === 0 ? "Start" : "Open")))));
    const note = plan.fallback ? el("p", { class: "notice" }, "The study order was worked out from the graph's links because the model was unavailable.") : null;
    fill(out(), stats, el("h2", { class: "learn-h" }, `Today's block · ${plan.minutes} min`),
      el("p", { class: "digest" }, plan.digest), note, list);
  }

  function whyOrder(it) {
    const pct = (p) => `${Math.round(p * 100)}%`;
    const lines = [el("li", {}, `Position ${it.position} in your study path.`)];
    if (it.requires.length) lines.push(el("li", {}, "Builds on ", it.requires.map((r) => `${r.name} (${pct(r.mastery)} mastered)`).join(", "), "."));
    else lines.push(el("li", {}, "Nothing in your sources has to come before it."));
    if (it.unlocks) lines.push(el("li", {}, `Unblocks ${it.unlocks} later concept${it.unlocks === 1 ? "" : "s"}.`));
    if (it.kind === "review" && it.interval_days) lines.push(el("li", {}, `Reviewed every ${it.interval_days} day(s) so far; a good review lengthens the gap.`));
    return el("details", { class: "why" }, el("summary", {}, "Why this order?"), el("ul", {}, lines));
  }

  /* ─── Lesson ─── */
  async function openLesson(item, btn, deeper = false) {
    setLoading(btn, true);
    try {
      lesson = await api("/api/learn/lesson", { method: "POST",
        body: body({ concept: item.concept, mode: $("#learn-mode").value, deeper }) });
      lesson.item = item;
      answers = [];
      renderLesson();
    } catch (err) { toast(err.message, "error"); }
    finally { setLoading(btn, false); }
  }

  function renderLesson() {
    const L = lesson;
    const sources = el("ol", { class: "lesson-sources" }, L.sources.map((s) =>
      el("li", { id: `ls-${s.n}` }, el("strong", {}, KF.displayName ? KF.displayName(s.source) : s.source), " ", el("span", { class: "muted" }, s.snippet))));
    const expl = el("div", { class: "md", html: renderMarkdown(L.explanation, { citations: true }) });
    expl.addEventListener("click", (e) => {
      const b = e.target.closest(".cite");
      if (b) { const t = $(`#ls-${b.dataset.cite}`); if (t) { t.scrollIntoView({ block: "nearest" }); t.classList.add("hl"); setTimeout(() => t.classList.remove("hl"), 1500); } }
    });
    const ctx = [];
    if (L.requires.length) ctx.push(el("p", { class: "muted" }, `Builds on: ${L.requires.join(", ")}`));
    if (L.unlocks.length) ctx.push(el("p", { class: "muted" }, `Opens up: ${L.unlocks.join(", ")}`));
    const deeperBtn = L.deeper ? null : el("button", { class: "btn small", onclick: (e) => openLesson(L.item, e.currentTarget, true) }, "Go deeper");
    const hood = neighborhoodPanel(L);
    fill(out(), 
      el("button", { class: "link-btn", onclick: renderPlan }, icon("left"), "Back to today's block"),
      el("article", { class: "lesson card" },
        el("p", { class: "lesson-kicker" }, `${KIND[L.item.kind]} · ${L.mode === "review" ? "quick review" : L.mode === "socratic" ? "Socratic" : "first principles"}`),
        el("h2", {}, L.name),
        L.goal ? el("p", { class: "lesson-goal" }, L.goal) : null,
        expl,
        L.example ? el("div", { class: "lesson-example md", html: renderMarkdown(`**Example.** ${L.example}`, { citations: true }) }) : null,
        el("div", { class: "lesson-actions" }, deeperBtn, ...ctx),
        L.fallback ? el("p", { class: "notice" }, "Built from your source text because the model was unavailable.") : null,
        el("details", { class: "lesson-src" }, el("summary", {}, `Sources (${L.sources.length})`), sources)),
      hood,
      el("section", { class: "questions", "aria-label": "Check your understanding" },
        el("h3", { class: "learn-h" }, "Check your understanding"),
        L.questions.map((q, i) => questionCard(q, i))),
      el("div", { class: "lesson-finish", id: "lesson-finish" }));
    out().scrollTop = 0;
  }

  function neighborhoodPanel(L) {
    const row = (r, removable) => el("li", { class: `hood-row hop-${r.hop}` },
      el("span", {}, r.hop > 1 ? `${r.name} (2 steps)` : r.name),
      el("span", { class: "hood-side" }, meter(r.mastery, r.name),
        removable ? el("button", { class: "icon-btn tiny", "aria-label": `Remove the link: ${L.name} needs ${r.name}`, title: "Remove this link",
          onclick: () => editEdge("remove", L.name, r.name) }, icon("x")) : el("span", { class: "x-spacer", "aria-hidden": "true" })));
    const before = L.neighborhood.before, after = L.neighborhood.after;
    const pick = el("select", { "aria-label": `Concept that ${L.name} needs first` },
      el("option", { value: "" }, "Pick a concept"), L.concepts.map((c) => el("option", { value: c.name }, c.name)));
    const add = el("form", { class: "hood-add", onsubmit: (e) => { e.preventDefault(); if (pick.value) editEdge("add", L.name, pick.value); } },
      el("label", { class: "mini grow" }, `${L.name} needs first`, pick), el("button", { class: "btn small", type: "submit" }, "Add link"));
    return el("section", { class: "hood card", "aria-label": "Where this sits in the graph" },
      el("div", { class: "hood-cols" },
        el("div", {}, el("h3", { class: "learn-h" }, "Before this"),
          before.length ? el("ul", {}, before.map((r) => row(r, r.hop === 1))) : el("p", { class: "muted" }, "Nothing comes before it.")),
        el("div", {}, el("h3", { class: "learn-h" }, "After this"),
          after.length ? el("ul", {}, after.map((r) => row(r, false))) : el("p", { class: "muted" }, "Nothing builds on it yet."))),
      el("details", { class: "hood-edit" }, el("summary", {}, "Fix the order"),
        el("p", { class: "muted" }, "Links you add or remove here change the study order for everyone using this knowledge base."), add));
  }

  async function editEdge(action, concept, requires) {
    try {
      await api("/api/learn/edges", { method: "POST", body: { action, concept, requires } });
      toast(action === "add" ? `${concept} now comes after ${requires}.` : `Removed: ${concept} needs ${requires}.`, "success");
      lesson.neighborhood = (await api("/api/learn/lesson", { method: "POST",
        body: body({ concept: lesson.concept, mode: lesson.mode }) })).neighborhood;
      $(".hood")?.replaceWith(neighborhoodPanel(lesson));
      loadProgress();
    } catch (err) { toast(err.message, "error"); }
  }

  function questionCard(q, i) {
    const name = `q-${i}`;
    const feedback = el("div", { class: "q-feedback", "aria-live": "polite" });
    let input;
    if (q.type === "mcq") {
      input = el("fieldset", { class: "q-options" }, el("legend", { class: "sr-only" }, q.question),
        q.options.map((o, j) => el("label", { class: "q-option" }, el("input", { type: "radio", name, value: String(j) }), el("span", {}, o))));
    } else {
      const explain = q.type === "explain";
      input = el("div", {}, el("label", { class: "sr-only", for: name }, "Your answer"),
        el("textarea", { id: name, rows: explain ? "6" : "2", maxlength: "2000",
          placeholder: explain ? "Explain it as you would to a friend. You'll get back the points you missed." : "Answer in your own words" }));
    }
    const check = el("button", { class: "btn small primary", type: "button" }, "Check");
    const card = el("div", { class: "q-card card" }, el("p", { class: "q-text" }, `${i + 1}. ${q.question}`), input, check, feedback);
    check.addEventListener("click", async () => {
      const given = q.type === "mcq" ? card.querySelector(`input[name="${name}"]:checked`)?.value : card.querySelector("textarea").value.trim();
      if (given == null || given === "") { toast(q.type === "mcq" ? "Pick an option first." : "Write an answer first.", "info"); return; }
      setLoading(check, true);
      try {
        const r = await api("/api/learn/answer", { method: "POST", body: { learner, concept: lesson.concept, question: q, given } });
        answers[i] = { correct: r.correct };
        card.classList.add(r.correct ? "right" : "wrong");
        card.querySelectorAll("input,textarea").forEach((x) => { x.disabled = true; });
        check.remove();
        const shown = r.expected && !r.correct && q.type !== "explain" ? ` Model answer: ${r.expected}` : "";
        const score = q.type === "mcq" ? null : el("span", { class: "q-score" }, `${Math.round(r.score * 100)}%`);
        const missing = r.missing && r.missing.length
          ? el("div", { class: "q-missing" }, el("span", {}, "Left out or wrong:"), el("ul", {}, r.missing.map((m) => el("li", {}, m)))) : null;
        fill(feedback, el("p", {}, el("strong", {}, r.correct ? "Correct." : "Not quite."), " ", score, " ", (r.feedback || "") + shown), missing);
        if (answers.filter(Boolean).length === lesson.questions.length) finish();
      } catch (err) { toast(err.message, "error"); }
      finally { setLoading(check, false); }
    });
    return card;
  }

  async function finish() {
    const correct = answers.filter((a) => a.correct).length;
    const total = answers.length;
    try {
      const r = await api("/api/learn/complete", { method: "POST", body: { learner, concept: lesson.concept, correct, total } });
      const days = r.interval_days === 1 ? "tomorrow" : `in ${Math.round(r.interval_days)} days`;
      const next = plan.items.findIndex((x) => x.concept === lesson.concept) + 1;
      const nextItem = plan.items[next];
      fill($("#lesson-finish"), el("div", { class: "card finish-card" },
        el("p", {}, el("strong", {}, `${correct} of ${total} right.`), ` Mastery is now ${Math.round(r.mastery * 100)}% (${r.label}). Next review ${days}.`),
        nextItem ? el("button", { class: "btn primary", onclick: (e) => openLesson(nextItem, e.currentTarget) }, `Next: ${nextItem.name}`, icon("right"))
          : el("button", { class: "btn primary", onclick: (e) => loadPlan(e.currentTarget) }, "Plan the next block")));
      loadProgress();
    } catch (err) { toast(err.message, "error"); }
  }

  /* ─── Progress ─── */
  async function loadProgress() {
    const box = $("#learn-progress");
    try {
      const d = await api("/api/learn/progress", { method: "POST", body: body() });
      const d0 = d;
      const rows = d.concepts.map((c) => el("li", { class: `path-row st-${c.status}` },
        el("div", {}, el("strong", {}, c.name), c.requires.length ? el("span", { class: "muted" }, ` · after ${c.requires.join(", ")}`) : null),
        el("div", { class: "path-side" }, meter(c.mastery, c.name), el("span", { class: "muted" }, STATUS[c.status]))));
      const mistakes = d.recent_mistakes.length ? el("div", {}, el("h3", { class: "learn-h" }, "Recent mistakes"),
        el("ul", { class: "mistakes" }, d.recent_mistakes.map((m) => el("li", {}, el("strong", {}, m.name), ": ", m.question)))) : null;
      const q = el("input", { type: "text", maxlength: "200", placeholder: "e.g. backpropagation", "aria-label": "Concept" });
      const ans = el("div", { class: "before-out", "aria-live": "polite" });
      const beforeForm = el("form", { class: "before-form", onsubmit: async (e) => {
        e.preventDefault();
        if (!q.value.trim()) return;
        try {
          const r = await api("/api/learn/before", { method: "POST", body: body({ query: q.value.trim() }) });
          fill(ans, r.before.length
            ? el("ol", {}, r.before.map((x) => el("li", {}, x.name, el("span", { class: "muted" }, x.ready ? " · ready" : ` · ${Math.round(x.mastery * 100)}%`))))
            : el("p", { class: "muted" }, `Nothing comes before ${r.name}.`));
        } catch (err) { fill(ans, el("p", { class: "muted" }, err.message)); }
      } }, el("label", { class: "mini grow" }, "What do I need before…", q), el("button", { class: "btn small", type: "submit" }, "Show"));
      const due = (c) => c.interval_days ? el("span", { class: "muted" }, ` · every ${c.interval_days} d`) : null;
      rows.forEach((li, i) => { const d = due(d0.concepts[i]); if (d) li.lastChild.append(d); });
      fill(box, beforeForm, ans, el("h3", { class: "learn-h" }, "Study path"), el("ol", { class: "path" }, rows), mistakes,
        el("div", { class: "aside-actions" },
          el("button", { class: "link-btn", onclick: exportProgress }, icon("download"), "Export my progress"),
          el("button", { class: "link-btn danger", onclick: resetProgress }, "Reset my progress")));
    } catch (err) { fill(box, el("p", { class: "muted" }, err.message)); }
  }

  async function exportProgress() {
    try {
      const d = await api("/api/learn/export", { method: "POST", body: body() });
      delete d.success;
      KF.download("knowledgeforge-progress.json", new Blob([JSON.stringify(d, null, 2)], { type: "application/json" }));
    } catch (err) { toast(err.message, "error"); }
  }

  /* ─── Domain packs ─── */
  async function loadPacks() {
    const box = $("#learn-packs");
    try {
      const { packs } = await api("/api/packs");
      if (!packs.length) { box.hidden = true; return; }
      box.hidden = false;
      fill(box, el("h3", { class: "learn-h" }, "Domain packs"),
        el("p", { class: "muted" }, "Ready-made sources and a starting study order. Installing fetches the pages, which can take a minute."),
        el("ul", { class: "packs" }, packs.map((p) => el("li", { class: "pack" },
          el("div", {}, el("strong", {}, p.name), el("p", { class: "muted" }, p.description),
            el("span", { class: "muted" }, `${p.sources} sources · ${p.prerequisites} seeded links`)),
          el("button", { class: "btn small", onclick: (e) => installPack(p, e.currentTarget) }, "Install")))));
    } catch { box.hidden = true; }
  }

  async function installPack(p, btn) {
    setLoading(btn, true);
    try {
      const r = await api("/api/packs/install", { method: "POST", body: { id: p.id } });
      toast(r.message, r.failed ? "info" : "success");
      $("#learn-mode").value = r.style;
      await KF.refreshSources();
      loadPlan($("#learn-go"));
    } catch (err) { toast(err.message, "error"); }
    finally { setLoading(btn, false); }
  }

  async function resetProgress() {
    if (!confirm("Reset all mastery and review dates? This cannot be undone.")) return;
    try { await api("/api/learn/reset", { method: "POST", body: { learner } }); toast("Progress reset.", "success"); loadPlan($("#learn-go")); }
    catch (err) { toast(err.message, "error"); }
  }

  $("#learn-go").addEventListener("click", (e) => loadPlan(e.currentTarget));
  loadPacks();
  KF.onSources((sources) => {
    const sel = $("#learn-group");
    const cur = sel.value;
    const src = $("#create-group");
    if (src) { fill(sel, ...Array.from(src.children).map((n) => n.cloneNode(true))); sel.value = cur; }
    if (!sources.length) loadedOnce = false;
  });
  document.addEventListener("kf:view", (e) => {
    if (e.detail === "learn" && !loadedOnce && KF.state.sources.length) { loadedOnce = true; loadPlan($("#learn-go")); }
  });
})();
