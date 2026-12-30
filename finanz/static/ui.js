// Bedienhilfen für alle Seiten: Darstellung (hell/dunkel), Einblendungen (Toasts), Schnellsuche (⌘K).
(function () {
  const $ = (s, r = document) => r.querySelector(s);
  const esc = s => String(s).replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));

  // --- Darstellung: automatisch (System) → hell → dunkel ------------------------------------
  const THEMA = "farbmodus", FARBE = {light: "#0b4a50", dark: "#0a363b"};
  const LABEL = {"": "Darstellung: Auto", light: "Darstellung: Hell", dark: "Darstellung: Dunkel"};
  function themaSetzen(t) {
    const root = document.documentElement;
    if (t) root.setAttribute("data-theme", t); else root.removeAttribute("data-theme");
    try { t ? localStorage.setItem(THEMA, t) : localStorage.removeItem(THEMA); } catch (e) {}
    document.querySelectorAll('meta[name="theme-color"]').forEach(m => {
      if (!m.dataset.orig) m.dataset.orig = m.content;
      m.content = t ? FARBE[t] : m.dataset.orig;
    });
    const k = $("#themaBtn");
    if (k) { k.querySelector(".txt").textContent = tx(LABEL[t || ""]); k.dataset.thema = t || "auto"; }
  }
  const themaJetzt = () => document.documentElement.getAttribute("data-theme") || "";
  themaSetzen(themaJetzt());
  const tk = $("#themaBtn");
  if (tk) tk.addEventListener("click", () => themaSetzen({"": "light", light: "dark", dark: ""}[themaJetzt()]));

  // --- Einblendungen: kurze Meldungen verschwinden nach 6 s, lange bleiben bis zum Schließen ---
  document.querySelectorAll(".toast").forEach(t => {
    const weg = () => { t.classList.add("geht"); setTimeout(() => t.remove(), 250); };
    t.querySelector(".toast-zu").addEventListener("click", weg);
    if (t.textContent.trim().length > 110) return;
    let timer = setTimeout(weg, 6000);
    t.addEventListener("mouseenter", () => clearTimeout(timer));
    t.addEventListener("mouseleave", () => { timer = setTimeout(weg, 3000); });
    t.addEventListener("focusin", () => clearTimeout(timer));
  });

  // --- Schnellsuche -----------------------------------------------------------------------------
  const dlg = $("dialog#suche");   // die Steuer-Seite hat ein eigenes Element mit id="suche"
  if (!dlg) return;
  const feld = $("#sucheFeld", dlg), liste = $("#sucheListe", dlg);
  const seiten = [...document.querySelectorAll(".kopf-nav a[href], .leiste .leiste-gruppe a[href]:not(.nur-handy)")].map(a => ({name: a.textContent.trim(), href: a.getAttribute("href")}));
  let treffer = [], aktiv = 0, anfrage = 0, timer;

  function oeffnen() {
    if (dlg.open) return;
    document.getElementById("leiste")?.classList.remove("offen");
    const s = document.getElementById("leisteSchleier"); if (s) s.hidden = true;
    dlg.showModal(); feld.value = ""; zeigen([], null); feld.focus();
  }
  function zeigen(seitenTreffer, daten) {
    const gruppen = [];
    const q = feld.value.trim();
    const sT = q ? seitenTreffer : seiten.slice(0, 6);
    if (sT.length) gruppen.push([tx("Seiten"), sT.map(p => ({href: p.href, html: `<span class="st-name">${esc(p.name)}</span>`}))]);
    if (daten && daten.kategorien.length) gruppen.push([tx("Kategorien"), daten.kategorien.map(k =>
      ({href: k.href, html: `<i class="katpunkt" style="background:${esc(k.farbe)}"></i><span class="st-name">${esc(k.name)}</span>`}))]);
    if (daten && daten.buchungen.length) gruppen.push([tx("Buchungen"), daten.buchungen.map(b =>
      ({href: b.href, html: `<i class="katpunkt" style="background:${esc(b.farbe)}"></i><span class="st-name">${esc(b.name)}<small>${esc(b.datum)} · ${esc(b.kat)}${b.zweck ? " · " + esc(b.zweck) : ""}</small></span><span class="st-betrag${b.neg ? "" : " pos"}">${esc(b.betrag)}</span>`}))]);
    if (daten && q.length >= 2) gruppen.push(["", [{href: daten.alle, html: `<span class="st-name">${esc(txf(tx("Alle Buchungen mit „{q}“ anzeigen"), {q}))}</span><span class="muted">↵</span>`}]]);
    treffer = []; let html = "";
    gruppen.forEach(([titel, eintraege]) => {
      if (titel) html += `<li class="st-titel" role="presentation">${esc(titel)}</li>`;
      eintraege.forEach(e => { html += `<li role="option" id="st${treffer.length}"><a href="${esc(e.href)}" tabindex="-1">${e.html}</a></li>`; treffer.push(e); });
    });
    if (!treffer.length && q.length >= 2 && daten) html = `<li class="st-leer">${esc(tx("Nichts gefunden."))}</li>`;
    liste.innerHTML = html; aktiv = 0; markieren();
  }
  function markieren() {
    liste.querySelectorAll("[role=option]").forEach((li, i) => li.classList.toggle("an", i === aktiv));
    const li = $(`#st${aktiv}`, liste);
    if (li) { li.scrollIntoView({block: "nearest"}); feld.setAttribute("aria-activedescendant", li.id); }
  }
  function suchen() {
    const q = feld.value.trim(), ql = q.toLowerCase();
    const sT = seiten.filter(p => p.name.toLowerCase().includes(ql));
    if (q.length < 2) { zeigen(sT, null); return; }
    zeigen(sT, null);
    const nr = ++anfrage;
    fetch(dlg.dataset.url + "?q=" + encodeURIComponent(q), {headers: {"X-Requested-With": "fetch"}})
      .then(r => r.ok ? r.json() : null).then(d => { if (d && nr === anfrage) zeigen(sT, d); }).catch(() => {});
  }
  feld.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(suchen, 140); });
  feld.addEventListener("keydown", e => {
    if (e.key === "ArrowDown") { e.preventDefault(); aktiv = Math.min(treffer.length - 1, aktiv + 1); markieren(); }
    else if (e.key === "ArrowUp") { e.preventDefault(); aktiv = Math.max(0, aktiv - 1); markieren(); }
    else if (e.key === "Enter" && treffer[aktiv]) { e.preventDefault(); location.href = treffer[aktiv].href; }
    else if (e.key === "Escape") { e.preventDefault(); dlg.close(); }
  });
  liste.addEventListener("mousemove", e => {
    const li = e.target.closest("[role=option]"); if (!li) return;
    const i = +li.id.slice(2); if (i !== aktiv) { aktiv = i; markieren(); }
  });
  dlg.addEventListener("click", e => { if (e.target === dlg) dlg.close(); });
  document.querySelectorAll("[data-suche]").forEach(k => k.addEventListener("click", oeffnen));
  document.addEventListener("keydown", e => {
    const imFeld = /^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName) || e.target.isContentEditable;
    if ((e.key === "k" || e.key === "K") && (e.metaKey || e.ctrlKey)) { e.preventDefault(); dlg.open ? dlg.close() : oeffnen(); }
    else if (e.key === "/" && !imFeld && !dlg.open) { e.preventDefault(); oeffnen(); }
  });
  const mac = /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent);
  document.querySelectorAll(".kbd-mod").forEach(k => { k.textContent = mac ? "⌘K" : tx("Strg K"); });
})();
