/* Learn tab: today's study block, short grounded lessons with questions, and a mastery map.
 * The server keeps the learner model (mastery, review dates, mistakes) under an id stored here. */
(() => {
  "use strict";
  const KF = window.KF;
  const { $, el, icon, api, toast, setLoading, renderMarkdown } = KF;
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
    box.replaceChildren(el("div", { class: "state-box" }, icon("alert"), el("p", {}, err.message)));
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
    out().replaceChildren(el("div", { class: "skeleton", style: "height:220px" }));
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
      out().replaceChildren(stats, el("div", { class: "state-box" }, icon("check"),
        el("p", {}, "Nothing is due and everything you can start is mastered. Add sources to open new topics.")));
      return;
    }
    const list = el("ol", { class: "block-list" }, plan.items.map((it, i) => el("li", { class: "block-item" },
      el("div", { class: "block-main" },
        el("span", { class: `kind kind-${it.kind}` }, KIND[it.kind]),
        el("h3", {}, it.name),
        el("p", { class: "muted" }, it.reason)),
      el("div", { class: "block-side" },
        meter(it.mastery, it.name),
        el("span", { class: "muted" }, `${it.minutes} min`),
        el("button", { class: `btn small${i === 0 ? " primary" : ""}`, onclick: (e) => openLesson(it, e.currentTarget) },
          i === 0 ? "Start" : "Open")))));
    const note = plan.fallback ? el("p", { class: "notice" }, "The study order was worked out from the graph's links because the model was unavailable.") : null;
    out().replaceChildren(stats, el("h2", { class: "learn-h" }, `Today's block · ${plan.minutes} min`), note, list);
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
    out().replaceChildren(
      el("button", { class: "link-btn", onclick: renderPlan }, icon("left"), "Back to today's block"),
      el("article", { class: "lesson card" },
        el("p", { class: "lesson-kicker" }, `${KIND[L.item.kind]} · ${L.mode === "review" ? "quick review" : L.mode === "socratic" ? "Socratic" : "first principles"}`),
        el("h2", {}, L.name),
        L.goal ? el("p", { class: "lesson-goal" }, L.goal) : null,
        expl,
        L.example ? el("div", { class: "lesson-example" }, el("strong", {}, "Example. "), L.example) : null,
        el("div", { class: "lesson-actions" }, deeperBtn, ...ctx),
        L.fallback ? el("p", { class: "notice" }, "Built from your source text because the model was unavailable.") : null,
        el("details", { class: "lesson-src" }, el("summary", {}, `Sources (${L.sources.length})`), sources)),
      el("section", { class: "questions", "aria-label": "Check your understanding" },
        el("h3", { class: "learn-h" }, "Check your understanding"),
        L.questions.map((q, i) => questionCard(q, i))),
      el("div", { class: "lesson-finish", id: "lesson-finish" }));
    out().scrollTop = 0;
  }

  function questionCard(q, i) {
    const name = `q-${i}`;
    const feedback = el("div", { class: "q-feedback", "aria-live": "polite" });
    let input;
    if (q.type === "mcq") {
      input = el("fieldset", { class: "q-options" }, el("legend", { class: "sr-only" }, q.question),
        q.options.map((o, j) => el("label", { class: "q-option" }, el("input", { type: "radio", name, value: String(j) }), el("span", {}, o))));
    } else {
      input = el("div", {}, el("label", { class: "sr-only", for: name }, "Your answer"),
        el("textarea", { id: name, rows: "2", maxlength: "1000", placeholder: "Answer in your own words" }));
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
        const shown = r.expected && !r.correct ? ` Model answer: ${r.expected}` : "";
        feedback.replaceChildren(el("strong", {}, r.correct ? "Correct." : "Not quite."), " ", (r.feedback || "") + shown);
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
      $("#lesson-finish").replaceChildren(el("div", { class: "card finish-card" },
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
      const rows = d.concepts.map((c) => el("li", { class: `path-row st-${c.status}` },
        el("div", {}, el("strong", {}, c.name), c.requires.length ? el("span", { class: "muted" }, ` · after ${c.requires.join(", ")}`) : null),
        el("div", { class: "path-side" }, meter(c.mastery, c.name), el("span", { class: "muted" }, STATUS[c.status]))));
      const mistakes = d.recent_mistakes.length ? el("div", {}, el("h3", { class: "learn-h" }, "Recent mistakes"),
        el("ul", { class: "mistakes" }, d.recent_mistakes.map((m) => el("li", {}, el("strong", {}, m.name), ": ", m.question)))) : null;
      box.replaceChildren(el("h3", { class: "learn-h" }, "Study path"), el("ol", { class: "path" }, rows), mistakes,
        el("button", { class: "link-btn danger", onclick: resetProgress }, "Reset my progress"));
    } catch (err) { box.replaceChildren(el("p", { class: "muted" }, err.message)); }
  }

  async function resetProgress() {
    if (!confirm("Reset all mastery and review dates? This cannot be undone.")) return;
    try { await api("/api/learn/reset", { method: "POST", body: { learner } }); toast("Progress reset.", "success"); loadPlan($("#learn-go")); }
    catch (err) { toast(err.message, "error"); }
  }

  $("#learn-go").addEventListener("click", (e) => loadPlan(e.currentTarget));
  KF.onSources((sources) => {
    const sel = $("#learn-group");
    const cur = sel.value;
    const src = $("#create-group");
    if (src) { sel.replaceChildren(...Array.from(src.children).map((n) => n.cloneNode(true))); sel.value = cur; }
    if (!sources.length) loadedOnce = false;
  });
  document.addEventListener("kf:view", (e) => {
    if (e.detail === "learn" && !loadedOnce && KF.state.sources.length) { loadedOnce = true; loadPlan($("#learn-go")); }
  });
})();
