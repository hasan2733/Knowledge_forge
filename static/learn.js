/* Learn tab: today's study block, short grounded lessons with questions, and a mastery map.
 * The server keeps the learner model (mastery, review dates, mistakes) under an id stored here.
 * Everything it decides is shown: why each item is in the block, where each prerequisite link came
 * from, and every piece of data can be exported in an open format. */
(() => {
  "use strict";
  const KF = window.KF;
  const { $, el, icon, fill, api, toast, setLoading, renderMarkdown } = KF;
  const KIND = { review: "Review", remediate: "Fill a gap", learn: "New" };
  const MODE = { first_principles: "first principles", review: "quick review", socratic: "Socratic", teach_back: "teach it back" };
  const ORIGIN = { manual: "added by you", model: "from the model", heuristic: "from the graph's links" };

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

  // Concepts finished today, so the block reads as a checklist across reloads.
  const doneKey = `kf-done-${new Date().toISOString().slice(0, 10)}`;
  const done = new Set(JSON.parse(localStorage.getItem(doneKey) || "[]"));
  const markDone = (cid) => { done.add(cid); localStorage.setItem(doneKey, JSON.stringify([...done])); };

  const body = (extra = {}) => ({ learner, ...KF.scopeBody($("#learn-group").value), ...extra });
  const out = () => $("#learn-main");
  const pct = (p) => `${Math.round(p * 100)}%`;
  const plural = (n, one, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;
  const every = (d) => (!d ? null : d <= 1 ? "review daily" : `review every ${Math.round(d)} days`);
  const fail = (box, err) => {
    fill(box, el("div", { class: "state-box" }, icon("alert"), el("p", {}, err.message)));
    toast(err.message, "error");
  };

  function meter(p, label) {
    const v = Math.round(p * 100);
    return el("span", { class: "meter", role: "meter", "aria-valuemin": "0", "aria-valuemax": "100", "aria-valuenow": String(v),
      "aria-label": `${label}: ${v}% mastery` }, el("span", { class: "meter-fill", style: `width:${v}%` }));
  }

  function saveFile(r) {
    KF.download(r.filename, new Blob([r.content], { type: r.mime }));
  }

  /* ─── Plan ─── */
  async function loadPlan(btn) {
    setLoading(btn, true);
    fill(out(), el("div", { class: "skeleton", style: "height:84px" }), el("div", { class: "skeleton", style: "height:260px" }));
    try {
      plan = await api("/api/learn/plan", { method: "POST", body: body({ minutes: +$("#learn-minutes").value }) });
      renderPlan();
      loadProgress();
    } catch (err) { fail(out(), err); }
    finally { setLoading(btn, false); }
  }

  function ledger(p) {
    return el("dl", { class: "ledger" },
      [["Mastered", p.mastered], ["In progress", p.learning], ["Not started", p.new], ["Due today", p.due], ["Day streak", p.streak]]
        .map(([k, v]) => el("div", {}, el("dd", {}, String(v)), el("dt", {}, k))));
  }

  function renderPlan() {
    const items = plan.items;
    if (!items.length) {
      fill(out(), ledger(plan.progress), el("div", { class: "state-box" }, icon("check"),
        el("p", {}, "Nothing is due and everything you can start is mastered. Add sources to open new topics.")),
        plan.decisions ? decisionsPanel(plan.decisions) : null);
      return;
    }
    const next = items.find((it) => !done.has(it.concept)) || null;
    const list = el("ol", { class: "syllabus" }, items.map((it, i) => {
      const isDone = done.has(it.concept), isNext = it === next;
      return el("li", { class: `syl-item${isDone ? " done" : ""}${isNext ? " next" : ""}` },
        el("span", { class: "syl-num", "aria-hidden": "true" }, isDone ? icon("check") : String(i + 1).padStart(2, "0")),
        el("div", { class: "syl-body" },
          el("p", { class: `kind kind-${it.kind}` }, KIND[it.kind], el("span", { class: "muted" }, ` · ${it.minutes} min`), isDone ? el("span", { class: "muted" }, " · done") : null),
          el("h3", {}, it.name),
          el("p", { class: "syl-reason" }, it.reason),
          whyOrder(it)),
        el("div", { class: "syl-side" },
          el("span", { class: "syl-pct" }, pct(it.mastery)),
          meter(it.mastery, it.name),
          el("button", { class: `btn small${isNext ? " primary" : ""}`, onclick: (e) => openLesson(it, e.currentTarget) },
            isDone ? "Again" : isNext ? (done.size ? "Continue" : "Begin") : "Open")));
    }));
    const left = items.filter((it) => !done.has(it.concept)).length;
    const note = plan.fallback ? el("p", { class: "notice" }, "The study order was worked out from the graph's links because the model was unavailable.") : null;
    fill(out(), ledger(plan.progress),
      el("header", { class: "block-head" },
        el("h2", { class: "learn-h" }, "Today's block"),
        el("span", { class: "muted" }, left ? `${plan.minutes} min · ${plural(left, "item")} left` : "All done for today")),
      el("p", { class: "digest" }, plan.digest), note, list,
      plan.decisions ? decisionsPanel(plan.decisions) : null);
  }

  function whyOrder(it) {
    const lines = [el("li", {}, `Position ${it.position} in your study path.`)];
    if (it.requires.length) lines.push(el("li", {}, "Builds on ", it.requires.map((r) => `${r.name} (${pct(r.mastery)} mastered)`).join(", "), "."));
    else lines.push(el("li", {}, "Nothing in your sources has to come before it."));
    if (it.unlocks) lines.push(el("li", {}, `Unblocks ${plural(it.unlocks, "later concept")}.`));
    if (it.kind === "review" && it.interval_days) lines.push(el("li", {}, `Reviewed every ${it.interval_days} day(s) so far; a good review lengthens the gap.`));
    return el("details", { class: "why" }, el("summary", {}, "Why this order?"), el("ul", {}, lines));
  }

  function decisionsPanel(d) {
    const c = d.counts;
    const parts = [
      el("p", {}, `Looked at ${plural(c.total, "concept")}: ${c.mastered} mastered, ${c.ready} ready to start, ${c.blocked} waiting on prerequisites, ${plural(c.due, "review")} due.`),
      el("p", {}, `Study order from ${d.order_from}${d.manual_links ? ` (${plural(d.manual_links, "link")} you set)` : ""}. Used ${d.used_minutes} of ${d.budget_minutes} minutes.`),
      el("ol", { class: "rules" }, d.rules.map((r) => el("li", {}, r))),
    ];
    if (d.waiting.length) parts.push(el("p", { class: "dec-h" }, "Waiting on prerequisites"),
      el("ul", { class: "dec-list" }, d.waiting.map((w) => el("li", {}, el("strong", {}, w.name), ` needs ${w.needs.join(", ")}`))));
    if (d.left_out.length) parts.push(el("p", { class: "dec-h" }, "Ready, but didn't fit today"),
      el("p", { class: "muted" }, d.left_out.join(", ")));
    return el("details", { class: "decisions" }, el("summary", {}, "How this block was chosen"), el("div", { class: "dec-body" }, parts));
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

  function citeLinks(node) {
    node.addEventListener("click", (e) => {
      const b = e.target.closest(".cite");
      if (!b) return;
      const t = $(`#ls-${b.dataset.cite}`);
      if (!t) return;
      t.closest("details")?.setAttribute("open", "");
      t.scrollIntoView({ block: "nearest" });
      t.classList.add("hl");
      setTimeout(() => t.classList.remove("hl"), 1500);
    });
    return node;
  }

  function conflictsNote(L) {
    if (!L.conflicts || !L.conflicts.length) return null;
    const name = (s) => (KF.displayName ? KF.displayName(s) : s);
    return el("aside", { class: "conflicts", "aria-label": "Your sources disagree" },
      el("p", { class: "conflicts-h" }, icon("alert"), "Your sources disagree"),
      el("ul", {}, L.conflicts.map((c) => el("li", {}, c.claim, " ",
        el("span", { class: "muted" }, `(${c.passages.map((n) => `[${n}]`).join(" vs ")}${c.sources && c.sources.length ? `: ${c.sources.map(name).join(", ")}` : ""})`)))),
      el("p", { class: "muted" }, "Neither version was blended into the lesson. Check the passages below and decide for yourself."));
  }

  function renderLesson() {
    const L = lesson;
    const sources = el("ol", { class: "lesson-sources" }, L.sources.map((s) =>
      el("li", { id: `ls-${s.n}` }, el("strong", {}, KF.displayName ? KF.displayName(s.source) : s.source), " ", el("span", { class: "muted" }, s.snippet))));
    const deeperBtn = L.deeper ? null : el("button", { class: "btn small", onclick: (e) => openLesson(L.item, e.currentTarget, true) }, "Go deeper");
    const count = el("span", { class: "muted", id: "q-count" }, `0 of ${L.questions.length} answered`);
    fill(out(),
      el("button", { class: "link-btn", onclick: renderPlan }, icon("left"), "Back to today's block"),
      citeLinks(el("article", { class: "lesson card" },
        el("p", { class: "lesson-kicker" }, `${KIND[L.item.kind]} · ${MODE[L.mode] || L.mode} · ${pct(L.mastery)} mastered`),
        el("h2", {}, L.name),
        L.goal ? el("p", { class: "lesson-goal" }, L.goal) : null,
        el("div", { class: "md", html: renderMarkdown(L.explanation, { citations: true }) }),
        L.example ? el("div", { class: "lesson-example md", html: renderMarkdown(`**Example.** ${L.example}`, { citations: true }) }) : null,
        conflictsNote(L),
        L.fallback ? el("p", { class: "notice" }, "Built from your source text because the model was unavailable.") : null,
        el("div", { class: "lesson-actions" }, deeperBtn,
          el("details", { class: "lesson-src" }, el("summary", {}, `Sources (${L.sources.length})`), sources)))),
      neighborhoodPanel(L),
      el("section", { class: "questions", "aria-label": "Check your understanding" },
        el("header", { class: "block-head" }, el("h3", { class: "learn-h" }, "Check your understanding"), count),
        el("p", { class: "muted" }, "Answer every question to finish the lesson. Recalling it now is what makes it stick."),
        L.questions.map((q, i) => questionCard(q, i))),
      el("div", { class: "lesson-finish", id: "lesson-finish" }));
    out().scrollTop = 0;
    $("#view-learn").scrollTop = 0;
  }

  function neighborhoodPanel(L) {
    const meta = (r) => {
      const bits = [];
      if (r.via) bits.push(`“${r.via}”${r.weight > 1 ? ` ×${r.weight}` : ""}`);
      bits.push(r.hop === 1 ? (ORIGIN[r.origin] || r.origin) : "two steps away");
      return el("span", { class: `hood-meta${r.origin === "manual" && r.hop === 1 ? " by-you" : ""}` }, bits.join(" · "));
    };
    const row = (r, removable) => el("li", { class: `hood-row hop-${r.hop}` },
      el("div", { class: "hood-name" }, el("span", {}, r.name), meta(r)),
      el("span", { class: "hood-side" }, el("span", { class: "muted" }, pct(r.mastery)), meter(r.mastery, r.name),
        removable ? el("button", { class: "icon-btn tiny", "aria-label": `Remove the link: ${L.name} needs ${r.name}`, title: "Remove this link",
          onclick: () => editEdge("remove", L.name, r.name) }, icon("x")) : el("span", { class: "x-spacer", "aria-hidden": "true" })));
    const before = L.neighborhood.before, after = L.neighborhood.after;
    const pick = el("select", { "aria-label": `Concept that ${L.name} needs first` },
      el("option", { value: "" }, "Pick a concept"), L.concepts.map((c) => el("option", { value: c.name }, c.name)));
    const add = el("form", { class: "hood-add", onsubmit: (e) => { e.preventDefault(); if (pick.value) editEdge("add", L.name, pick.value); } },
      el("label", { class: "mini grow" }, `${L.name} needs first`, pick), el("button", { class: "btn small", type: "submit" }, "Add link"));
    return el("section", { class: "hood card", "aria-label": "Where this sits in the graph" },
      el("header", { class: "block-head" }, el("h3", { class: "learn-h" }, "Where this sits"),
        el("span", { class: "muted" }, "Each link, the relation behind it, and who made it")),
      el("div", { class: "hood-cols" },
        el("div", {}, el("p", { class: "hood-h" }, "Before this"),
          before.length ? el("ul", {}, before.map((r) => row(r, r.hop === 1))) : el("p", { class: "muted" }, "Nothing comes before it.")),
        el("div", {}, el("p", { class: "hood-h" }, "After this"),
          after.length ? el("ul", {}, after.map((r) => row(r, false))) : el("p", { class: "muted" }, "Nothing builds on it yet."))),
      el("details", { class: "hood-edit" }, el("summary", {}, "Fix the order"),
        el("p", { class: "muted" }, "Links you add or remove here change the study order for everyone using this knowledge base. They are saved with exports and packs."), add));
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
        q.options.map((o, j) => el("label", { class: "q-option" }, el("input", { type: "radio", name, value: String(j) }),
          el("span", { class: "q-letter", "aria-hidden": "true" }, "ABCD"[j] || ""), el("span", {}, o))));
    } else {
      const explain = q.type === "explain";
      input = el("div", {}, el("label", { class: "sr-only", for: name }, "Your answer"),
        el("textarea", { id: name, rows: explain ? "6" : "2", maxlength: "2000",
          placeholder: explain ? "Explain it as you would to a friend. You'll get back the points you missed." : "Answer in your own words" }));
    }
    const check = el("button", { class: "btn small primary", type: "button" }, "Check");
    const card = el("div", { class: "q-card card" }, el("p", { class: "q-text" }, el("span", { class: "q-n" }, `${i + 1}.`), " ", q.question), input, check, feedback);
    check.addEventListener("click", async () => {
      const given = q.type === "mcq" ? card.querySelector(`input[name="${name}"]:checked`)?.value : card.querySelector("textarea").value.trim();
      if (given == null || given === "") { toast(q.type === "mcq" ? "Pick an option first." : "Write an answer first.", "info"); return; }
      setLoading(check, true);
      try {
        const r = await api("/api/learn/answer", { method: "POST", body: { learner, concept: lesson.concept, question: q, given } });
        answers[i] = { correct: r.correct };
        card.classList.add(r.correct ? "right" : "wrong");
        card.querySelectorAll("input,textarea").forEach((x) => { x.disabled = true; });
        if (q.type === "mcq") card.querySelectorAll(".q-option")[q.answer]?.classList.add("is-answer");
        check.remove();
        const shown = r.expected && !r.correct && q.type !== "explain" ? ` Model answer: ${r.expected}` : "";
        const score = q.type === "mcq" ? null : el("span", { class: "q-score" }, pct(r.score));
        const missing = r.missing && r.missing.length
          ? el("div", { class: "q-missing" }, el("span", {}, "Left out or wrong:"), el("ul", {}, r.missing.map((m) => el("li", {}, m)))) : null;
        fill(feedback, el("p", {}, el("strong", {}, r.correct ? "Correct." : "Not quite."), " ", score, " ", (r.feedback || "") + shown), missing);
        const n = answers.filter(Boolean).length;
        $("#q-count").textContent = `${n} of ${lesson.questions.length} answered`;
        if (n === lesson.questions.length) finish();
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
      markDone(lesson.concept);
      const item = plan.items.find((x) => x.concept === lesson.concept);
      if (item) item.mastery = r.mastery;
      const days = r.interval_days === 1 ? "tomorrow" : `in ${Math.round(r.interval_days)} days`;
      const nextItem = plan.items.find((x) => !done.has(x.concept));
      fill($("#lesson-finish"), el("div", { class: "card finish-card" },
        el("p", { class: "finish-score" }, `${correct} of ${total}`),
        el("p", {}, `Mastery is now ${pct(r.mastery)} (${r.label}). Next review ${days}.`),
        el("div", { class: "finish-actions" },
          nextItem ? el("button", { class: "btn primary", onclick: (e) => openLesson(nextItem, e.currentTarget) }, `Next: ${nextItem.name}`, icon("right"))
            : el("button", { class: "btn primary", onclick: (e) => loadPlan(e.currentTarget) }, "Plan the next block"),
          el("button", { class: "link-btn", onclick: renderPlan }, "Back to today's block"))));
      $("#lesson-finish").scrollIntoView({ block: "nearest", behavior: "smooth" });
      loadProgress();
    } catch (err) { toast(err.message, "error"); }
  }

  /* ─── Progress: the study path as a ladder ─── */
  async function loadProgress() {
    const box = $("#learn-progress");
    try {
      const d = await api("/api/learn/progress", { method: "POST", body: body() });
      const rows = d.concepts.map((c, i) => el("li", { class: `rung st-${c.status}` },
        el("span", { class: "rung-dot", "aria-hidden": "true" }),
        el("div", { class: "rung-body" },
          el("div", { class: "rung-top" }, el("span", { class: "rung-name" }, `${i + 1}. ${c.name}`), el("span", { class: "rung-pct" }, c.status === "new" ? "" : pct(c.mastery))),
          el("span", { class: "muted" }, [c.requires.length ? `after ${c.requires.join(", ")}` : "start here", every(c.interval_days)].filter(Boolean).join(" · ")))));
      const mistakes = d.recent_mistakes.length ? el("div", { class: "side-sec" }, el("h3", { class: "side-h" }, "Recent mistakes"),
        el("ul", { class: "mistakes" }, d.recent_mistakes.map((m) => el("li", {}, el("strong", {}, m.name), " ", el("span", {}, m.question),
          m.missing && m.missing.length ? el("span", { class: "muted" }, ` · missed: ${m.missing.join("; ")}`) : null)))) : null;
      fill(box,
        el("header", { class: "side-head" }, el("h3", { class: "side-h" }, "Study path"), el("span", { class: "muted" }, `${d.mastered} of ${d.concepts.length} mastered`)),
        el("ol", { class: "ladder" }, rows), mistakes);
      renderTools();
    } catch (err) { fill(box, el("p", { class: "muted" }, err.message)); }
  }

  /* ─── Ask the graph, and your data ─── */
  function renderTools() {
    const box = $("#learn-tools");
    if (box.dataset.ready) return;
    box.dataset.ready = "1";
    box.hidden = false;
    const q = el("input", { type: "text", maxlength: "200", placeholder: "e.g. backpropagation", "aria-label": "Concept" });
    const ans = el("div", { class: "before-out", "aria-live": "polite" });
    const beforeForm = el("form", { class: "before-form", onsubmit: async (e) => {
      e.preventDefault();
      if (!q.value.trim()) return;
      try {
        const r = await api("/api/learn/before", { method: "POST", body: body({ query: q.value.trim() }) });
        fill(ans, r.before.length
          ? el("ol", {}, r.before.map((x) => el("li", {}, x.name, el("span", { class: "muted" }, x.ready ? " · ready" : ` · ${pct(x.mastery)}`))))
          : el("p", { class: "muted" }, `Nothing comes before ${r.name}.`));
      } catch (err) { fill(ans, el("p", { class: "muted" }, err.message)); }
    } }, el("label", { class: "mini grow" }, "What do I need before…", q), el("button", { class: "btn small", type: "submit" }, "Show"));

    const busy = (fn) => async (e) => {
      const b = e.currentTarget;
      setLoading(b, true);
      try { await fn(); } catch (err) { toast(err.message, "error"); } finally { setLoading(b, false); }
    };
    const get = (url, extra = {}) => busy(async () => saveFile(await api(url, { method: "POST", body: body(extra) })));
    const dataBtn = (label, hint, onclick) => el("li", {}, el("button", { class: "data-btn", onclick }, icon("download"), el("span", {}, label)), el("span", { class: "muted" }, hint));

    const pid = el("input", { type: "text", value: "my-pack", maxlength: "64", pattern: "[a-z0-9][a-z0-9\\-]{1,63}", "aria-label": "Pack id" });
    const pname = el("input", { type: "text", value: "My study pack", maxlength: "80", "aria-label": "Pack name" });
    const shareBtn = el("button", { class: "btn small", type: "submit" }, "Download pack");
    const share = el("details", { class: "share-pack" }, el("summary", {}, "Share as a pack"),
      el("form", { class: "pack-form", onsubmit: (e) => {
        e.preventDefault();
        busy(async () => {
          const r = await api("/api/packs/export", { method: "POST", body: body({ id: pid.value.trim(), name: pname.value.trim(), style: $("#learn-mode").value }) });
          saveFile(r);
          toast(`Pack saved: ${plural(r.sources, "source")}, ${plural(r.prerequisites, "prerequisite link")}.`, "success");
        })({ currentTarget: shareBtn });
      } },
        el("label", { class: "mini" }, "Id (lowercase, dashes)", pid), el("label", { class: "mini" }, "Name", pname),
        el("p", { class: "muted" }, "Holds every source's text, the links behind your study order and the concept graph. Your mastery is not included."),
        shareBtn));

    fill(box,
      el("div", { class: "side-sec" }, el("h3", { class: "side-h" }, "Ask the graph"), beforeForm, ans),
      el("div", { class: "side-sec" }, el("h3", { class: "side-h" }, "Your data"),
        el("p", { class: "muted" }, "Nothing is locked in. Take any of it elsewhere."),
        el("ul", { class: "data-list" },
          dataBtn("Progress", "JSON: mastery, reviews, mistakes, past plans", busy(async () => {
            const d = await api("/api/learn/export", { method: "POST", body: body() });
            delete d.success;
            KF.download("knowledgeforge-progress.json", new Blob([JSON.stringify(d, null, 2)], { type: "application/json" }));
          })),
          dataBtn("Concept graph", "JSON, with your mastery", get("/api/learn/graph-export", { format: "json" })),
          dataBtn("Concept graph", "GraphML for Gephi, yEd or networkx", get("/api/learn/graph-export", { format: "graphml" })),
          dataBtn("Anki cards", "Concepts and mistakes, for File › Import", get("/api/learn/anki"))),
        share,
        el("button", { class: "link-btn danger", onclick: resetProgress }, "Reset my progress")));
  }

  /* ─── Domain packs ─── */
  async function loadPacks() {
    const box = $("#learn-packs");
    let packs = [];
    try { ({ packs } = await api("/api/packs")); } catch { /* importing a file still works */ }
    const file = el("input", { type: "file", accept: ".json,application/json", class: "sr-only", id: "pack-file" });
    const keep = el("input", { type: "checkbox", checked: "" });
    file.addEventListener("change", () => importPack(file, keep.checked));
    box.hidden = false;
    fill(box, el("header", { class: "side-head" }, el("h3", { class: "side-h" }, "Domain packs")),
      el("p", { class: "muted" }, "Ready-made sources and a starting study order. Installing fetches the pages, which can take a minute."),
      packs.length ? el("ul", { class: "packs" }, packs.map((p) => el("li", { class: "pack" },
        el("div", {}, el("strong", {}, p.name), el("p", { class: "muted" }, p.description),
          el("span", { class: "muted" }, `${plural(p.sources, "source")} · ${plural(p.prerequisites, "seeded link")}`)),
        el("button", { class: "btn small", onclick: (e) => installPack(p, e.currentTarget) }, "Install")))) : null,
      el("div", { class: "pack-import" },
        el("label", { class: "btn small", for: "pack-file" }, icon("upload"), "Import a pack file"), file,
        el("label", { class: "check" }, keep, el("span", {}, "Keep it in my packs"))));
  }

  async function afterInstall(r) {
    toast(r.message, r.failed ? "info" : "success");
    $("#learn-mode").value = r.style;
    await KF.refreshSources();
    loadPacks();
    loadPlan($("#learn-go"));
  }

  async function installPack(p, btn) {
    setLoading(btn, true);
    try { await afterInstall(await api("/api/packs/install", { method: "POST", body: { id: p.id } })); }
    catch (err) { toast(err.message, "error"); }
    finally { setLoading(btn, false); }
  }

  async function importPack(input, save) {
    const f = input.files[0];
    input.value = "";
    if (!f) return;
    let pack;
    try { pack = JSON.parse(await f.text()); } catch { toast("That file is not a JSON pack.", "error"); return; }
    toast(`Importing ${pack.name || f.name}…`, "info");
    try { await afterInstall(await api("/api/packs/import", { method: "POST", body: { pack, save } })); }
    catch (err) { toast(err.message, "error"); }
  }

  async function resetProgress() {
    if (!confirm("Reset all mastery and review dates? This cannot be undone.")) return;
    try {
      await api("/api/learn/reset", { method: "POST", body: { learner } });
      done.clear(); localStorage.removeItem(doneKey);
      toast("Progress reset.", "success"); loadPlan($("#learn-go"));
    } catch (err) { toast(err.message, "error"); }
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
