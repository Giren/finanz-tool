// Kleine SVG-Diagramme ohne externe Bibliothek (läuft offline).
const FARBEN = ["--c1","--c2","--c3","--c4","--c5","--c6","--c7","--c8","--c9","--c10"].map(v => `var(${v})`);
const NS = "http://www.w3.org/2000/svg";
const fmt = v => v.toLocaleString("de-DE", {maximumFractionDigits: 0}) + " €";
const fmt2 = v => v.toLocaleString("de-DE", {minimumFractionDigits: 2, maximumFractionDigits: 2}) + " €";
const esc = s => String(s).replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));

function el(tag, attrs, parent, text) {
  const e = document.createElementNS(NS, tag);
  for (const k in attrs) e.setAttribute(k, attrs[k]);
  if (text !== undefined) e.textContent = text;
  if (parent) parent.appendChild(e);
  return e;
}
function legende(host, items) {
  const d = document.createElement("div"); d.className = "legend";
  items.forEach(([farbe, text]) => { d.innerHTML += `<span><i style="background:${farbe}"></i>${esc(text)}</span>`; });
  host.appendChild(d);
}

// --- Tooltip (eigener, sofort sichtbar, mit exakten Beträgen) ---------------------------------
let TIP = null;
function tipShow(e, html) {
  if (!TIP) { TIP = document.createElement("div"); TIP.className = "tip"; document.body.appendChild(TIP); }
  TIP.innerHTML = html; TIP.style.display = "block";
  const pad = 14, r = TIP.getBoundingClientRect();
  let x = e.clientX + pad, y = e.clientY + pad;
  if (x + r.width > innerWidth - 8) x = e.clientX - r.width - pad;
  if (y + r.height > innerHeight - 8) y = e.clientY - r.height - pad;
  TIP.style.left = Math.max(4, x) + "px"; TIP.style.top = Math.max(4, y) + "px";
}
function tipHide() { if (TIP) TIP.style.display = "none"; }
const tipZeile = (farbe, name, wert) =>
  `<div class="tr"><span><i style="background:${farbe}"></i>${esc(name)}</span><b>${wert}</b></div>`;

// --- Neu zeichnen bei Größenänderung ----------------------------------------------------------
const REG = [];
function zeichne(host, fn) {
  host._fn = fn; if (!REG.includes(host)) REG.push(host);
  host.innerHTML = ""; host._w = host.clientWidth; fn(host);
}
let _rt;
addEventListener("resize", () => {
  clearTimeout(_rt);
  _rt = setTimeout(() => REG.forEach(h => { if (h.isConnected && h._w !== h.clientWidth) { tipHide(); h._w = h.clientWidth; h.innerHTML = ""; h._fn(h); } }), 150);
});

// Diagramme in einem gerade geöffneten Panel neu zeichnen (geschlossen haben sie keine Breite)
function neuZeichnen() {
  REG.forEach(h => { if (h.isConnected && h.clientWidth && h._w !== h.clientWidth) { h._w = h.clientWidth; h.innerHTML = ""; h._fn(h); } });
}

// --- Donut ------------------------------------------------------------------------------------
// daten: [{label, wert, href?}]  – mit href sind Segment und Legendeneintrag anklickbar
// opts.einnahmen: zusätzlich den Anteil jeder Kategorie an den Einnahmen zeigen
function donut(host, daten, titel = tx("Ausgaben"), opts = {}) {
  host.innerHTML = "";
  const summe = daten.reduce((a, d) => a + d.wert, 0);
  if (!summe) { host.innerHTML = `<p class="muted">${esc(tx("Keine Daten vorhanden."))}</p>`; return; }
  const ein = opts.einnahmen > 0 ? opts.einnahmen : null;
  const pz = (v, basis, stellen) => (v / basis * 100).toFixed(stellen).replace(".", ",") + " %";
  const svg = el("svg", {viewBox: "0 0 220 220", width: 220, height: 220, class: "chart"}, null);
  const R = 90, r = 56, cx = 110, cy = 110;
  let w0 = -Math.PI / 2;
  daten.forEach((d, i) => {
    const farbe = d.farbe || FARBEN[i % FARBEN.length], anteil = (d.wert / summe * 100).toFixed(1).replace(".", ",");
    const w = d.wert / summe * Math.PI * 2 - (daten.length > 1 ? 0.01 : 0);
    const w1 = w0 + w, gross = w > Math.PI ? 1 : 0;
    const p = (rad, a) => [cx + rad * Math.cos(a), cy + rad * Math.sin(a)];
    const [x0, y0] = p(R, w0), [x1, y1] = p(R, w1), [x2, y2] = p(r, w1), [x3, y3] = p(r, w0);
    const path = daten.length === 1
      ? `M ${cx} ${cy - R} A ${R} ${R} 0 1 1 ${cx - 0.01} ${cy - R} L ${cx - 0.01} ${cy - r} A ${r} ${r} 0 1 0 ${cx} ${cy - r} Z`
      : `M ${x0} ${y0} A ${R} ${R} 0 ${gross} 1 ${x1} ${y1} L ${x2} ${y2} A ${r} ${r} 0 ${gross} 0 ${x3} ${y3} Z`;
    const pa = el("path", {d: path, fill: farbe, style: d.href ? "cursor:pointer" : ""}, svg);
    const html = tipZeile(farbe, d.label, fmt2(d.wert)) + `<div class="muted">${ein
      ? esc(txf(tx("{a} der Ausgaben · {e} der Einnahmen"), {a: anteil + " %", e: pz(d.wert, ein, 1)}))
      : anteil + " %"}${d.href ? " · " + esc(tx("Klick: Buchungen anzeigen")) : ""}</div>`;
    pa.addEventListener("mousemove", e => { pa.setAttribute("opacity", ".8"); tipShow(e, html); });
    pa.addEventListener("mouseleave", () => { pa.removeAttribute("opacity"); tipHide(); });
    if (d.href) pa.addEventListener("click", () => { location.href = d.href; });
    w0 += d.wert / summe * Math.PI * 2;
  });
  el("text", {x: cx, y: cy - 2, "text-anchor": "middle", style: "font-size:18px;font-weight:700;fill:var(--text);pointer-events:none"}, svg, fmt(summe));
  el("text", {x: cx, y: cy + 16, "text-anchor": "middle", style: "pointer-events:none"}, svg, titel);
  const wrap = document.createElement("div"); wrap.style.cssText = "display:flex;gap:20px;align-items:center;flex-wrap:wrap";
  wrap.appendChild(svg);
  const l = document.createElement("div"); l.style.minWidth = ein ? "280px" : "200px"; l.style.flex = "1";   // mit zwei Prozent-Spalten breiter
  const prz = (text, titel) => `<span class="dl-p" title="${esc(titel)}">${text}</span>`;
  if (ein) {   // Kopfzeile über den beiden Prozent-Spalten
    const k = document.createElement("div"); k.className = "dl dl-kopf";
    k.innerHTML = `<span></span><span>${prz(esc(tx("% Ausg.")), tx("Anteil an allen Ausgaben"))}${prz(esc(tx("% Einn.")), tx("Anteil an den Einnahmen"))}</span>`;
    l.appendChild(k);
  }
  daten.forEach((d, i) => {
    const farbe = d.farbe || FARBEN[i % FARBEN.length];
    const zeile = document.createElement(d.href ? "a" : "div");
    zeile.className = "dl" + (d.href ? " link" : "");
    if (d.href) { zeile.href = d.href; zeile.title = tx("Buchungen dieser Kategorie anzeigen"); }
    zeile.innerHTML = `<span><i style="display:inline-block;width:10px;height:10px;border-radius:3px;margin-right:6px;background:${farbe}"></i>${esc(d.label)}</span>` +
      `<span style="font-variant-numeric:tabular-nums;white-space:nowrap">${fmt(d.wert)} ${ein
        ? prz(pz(d.wert, summe, 0), tx("Anteil an allen Ausgaben")) + prz(pz(d.wert, ein, 0), tx("Anteil an den Einnahmen"))
        : `<span class="muted">${(d.wert / summe * 100).toFixed(0)} %</span>`}</span>`;
    l.appendChild(zeile);
  });
  if (ein) {   // Summe: alle Ausgaben im Verhältnis zu den Einnahmen
    const z = document.createElement("div"); z.className = "dl dl-summe";
    z.innerHTML = `<span>${esc(tx("Summe"))}</span><span style="font-variant-numeric:tabular-nums;white-space:nowrap">${fmt(summe)} ` +
      prz("100 %", tx("Anteil an allen Ausgaben")) + prz(pz(summe, ein, 0), tx("Anteil an den Einnahmen")) + "</span>";
    l.appendChild(z);
  }
  wrap.appendChild(l); host.appendChild(wrap);
}

// --- Gruppierte Balken ------------------------------------------------------------------------
// serien: [{name, werte, farbe}]; opts.summe: Summe im Tooltip zeigen
function balken(host, labels, serien, hoehe = 240, opts = {}) {
  zeichne(host, h => balkenZeichnen(h, labels, serien, hoehe, opts));
}
function balkenZeichnen(host, labels, serien, hoehe, opts) {
  const W = Math.max(300, host.clientWidth || 640), H = hoehe, L = 62, B = 26, T = 10, Rr = 8;
  const svg = el("svg", {viewBox: `0 0 ${W} ${H}`, width: W, height: H, class: "chart", style: "max-width:100%"}, null);
  const max = Math.max(1, ...serien.flatMap(s => s.werte)) * 1.1;
  const ph = H - B - T, pw = W - L - Rr;
  for (let i = 0; i <= 4; i++) {
    const y = T + ph - ph * i / 4;
    el("line", {x1: L, x2: W - Rr, y1: y, y2: y, stroke: "var(--line)"}, svg);
    el("text", {x: L - 6, y: y + 4, "text-anchor": "end"}, svg, fmt(max * i / 4));
  }
  const gw = pw / labels.length, bw = Math.max(3, Math.min(26, gw * 0.8 / serien.length));
  const schritt = Math.max(1, Math.ceil(62 / gw));
  const hover = labels.map((_, i) => el("rect", {x: L + gw * i, y: T, width: gw, height: ph, fill: "var(--line)", opacity: 0}, svg));
  labels.forEach((lab, i) => {
    const x0 = L + gw * i + (gw - bw * serien.length) / 2;
    serien.forEach((s, j) => {
      const hh = s.werte[i] / max * ph;
      el("rect", {x: x0 + j * bw, y: T + ph - hh, width: Math.max(1, bw - 2), height: Math.max(0, hh), rx: 2, fill: s.farbe, "pointer-events": "none"}, svg);
    });
    if (i % schritt === 0) {
      const cx = L + gw * i + gw / 2, rand = cx > W - 32 ? "end" : cx < L + 20 ? "start" : "middle";
      el("text", {x: rand === "end" ? W - 2 : rand === "start" ? L : cx, y: H - 8, "text-anchor": rand, style: "pointer-events:none"}, svg, lab);
    }
  });
  labels.forEach((lab, i) => {
    const hit = el("rect", {x: L + gw * i, y: T, width: gw, height: ph, fill: "transparent"}, svg);
    hit.addEventListener("mousemove", e => {
      hover[i].setAttribute("opacity", ".45");
      const zeilen = serien.map(s => ({s, v: s.werte[i]})).filter(z => z.v > 0).sort((a, b) => b.v - a.v);
      let html = `<div style="margin-bottom:4px"><b>${esc(lab)}</b></div>`;
      html += zeilen.length ? zeilen.map(z => tipZeile(z.s.farbe, z.s.name, fmt2(z.v))).join("") : `<div class="muted">${esc(tx("keine Werte"))}</div>`;
      if (opts.summe && zeilen.length > 1) html += `<div class="tr sum"><span>${esc(tx("Summe"))}</span><b>${fmt2(zeilen.reduce((a, z) => a + z.v, 0))}</b></div>`;
      tipShow(e, html);
    });
    hit.addEventListener("mouseleave", () => { hover[i].setAttribute("opacity", 0); tipHide(); });
  });
  host.appendChild(svg);
  legende(host, serien.map(s => [s.farbe, s.name]));
}

// --- Linien über Zeit -------------------------------------------------------------------------
// serien: [{name, punkte:[{datum, saldo}], farbe}]
// opts.markierung = {datum, text}: senkrechte Linie, z. B. für „heute“
// opts.schlicht: nur Linien und Anfang/Ende auf der Zeitachse, ohne Raster, Werteachse und Legende
function linien(host, serien, hoehe = 260, opts = {}) {
  const alle = serien.flatMap(s => s.punkte);
  if (alle.length === 0) { host.innerHTML = `<p class="muted">${esc(tx("Noch keine Stände vorhanden."))}</p>`; return; }
  zeichne(host, h => linienZeichnen(h, serien, hoehe, opts));
}
function linienZeichnen(host, serien, hoehe, opts = {}) {
  const alle = serien.flatMap(s => s.punkte);
  const W = Math.max(300, host.clientWidth || 640), H = hoehe, L = opts.schlicht ? 0 : 66, B = 26, T = 10, Rr = opts.schlicht ? 0 : 14;
  const t = d => new Date(d).getTime();
  let t0 = Math.min(...alle.map(p => t(p.datum))), t1 = Math.max(...alle.map(p => t(p.datum)));
  if (t0 === t1) { t0 -= 864e5 * 15; t1 += 864e5 * 15; }
  let max = Math.max(...alle.map(p => p.saldo)), min = Math.min(...alle.map(p => p.saldo));
  if (opts.ohneNull) {   // Ausschnitt: Achse an die Werte anpassen, sonst wären kleine Änderungen nicht zu sehen
    const pad = Math.max((max - min) * 0.12, Math.abs(max) * 0.002, 1);
    max += pad; min -= pad;
  } else { max = Math.max(1, max) * 1.1; min = Math.min(0, min); }
  const fmtAchse = (max - min) < 40 ? fmt2 : fmt;
  const svg = el("svg", {viewBox: `0 0 ${W} ${H}`, width: W, height: H, class: "chart", style: "max-width:100%"}, null);
  const X = d => L + (t(d) - t0) / (t1 - t0) * (W - L - Rr);
  const Y = v => T + (H - B - T) * (1 - (v - min) / (max - min));
  for (let i = 0; i <= 4 && !opts.schlicht; i++) {
    const v = min + (max - min) * i / 4;
    el("line", {x1: L, x2: W - Rr, y1: Y(v), y2: Y(v), stroke: "var(--line)"}, svg);
    el("text", {x: L - 6, y: Y(v) + 4, "text-anchor": "end"}, svg, fmtAchse(v));
  }
  if (min < 0) el("line", {x1: L, x2: W - Rr, y1: Y(0), y2: Y(0), stroke: "var(--neg)", "stroke-width": 1.5}, svg);
  if (opts.markierung && t(opts.markierung.datum) >= t0 && t(opts.markierung.datum) <= t1) {
    const mx = X(opts.markierung.datum);
    el("line", {x1: mx, x2: mx, y1: T, y2: H - B, stroke: "var(--muted)", "stroke-width": 1}, svg);
    if (opts.schlicht && mx > 90 && mx < W - 90) el("text", {x: mx, y: H - 8, "text-anchor": "middle", class: "stark"}, svg, opts.markierung.text);
    else if (mx > W - 90) el("text", {x: mx - 4, y: T + 12, "text-anchor": "end"}, svg, opts.markierung.text);
    else el("text", {x: mx + 4, y: T + 12, "text-anchor": "start"}, svg, opts.markierung.text);
  }
  const kurz = t1 - t0 < 864e5 * 62, sprache = document.documentElement.lang === "de" ? "de-DE" : "en-GB";
  const achse = tt => new Date(tt).toLocaleDateString(sprache, kurz ? {day: "numeric", month: "short"} : {month: "short", year: "numeric"});
  const ticks = !opts.schlicht && W > 520 && t1 - t0 > 864e5 * 3 ? [0, 0.5, 1] : [0, 1];
  ticks.forEach(f => el("text", {x: L + f * (W - L - Rr), y: H - 8, "text-anchor": f === 0 ? "start" : f === 1 ? "end" : "middle"}, svg,
    achse(t0 + f * (t1 - t0))));
  serien.forEach(s => {
    if (!s.punkte.length) return;
    const linienArt = {points: s.punkte.map(p => `${X(p.datum)},${Y(p.saldo)}`).join(" "), fill: "none", stroke: s.farbe, "stroke-width": 2.5, "pointer-events": "none"};
    if (s.gestrichelt) linienArt["stroke-dasharray"] = "6 4";
    el("polyline", linienArt, svg);
    if (!s.ohnePunkte && s.punkte.length <= 60) s.punkte.forEach(p => el("circle", {cx: X(p.datum), cy: Y(p.saldo), r: 3.5, fill: s.farbe, "pointer-events": "none"}, svg));
  });
  const linie = el("line", {y1: T, y2: H - B, stroke: "var(--muted)", "stroke-dasharray": "3 3", opacity: 0, "pointer-events": "none"}, svg);
  const marker = serien.map(s => el("circle", {r: 6, fill: s.farbe, stroke: "var(--card)", "stroke-width": 2, opacity: 0, "pointer-events": "none"}, svg));
  const datumListe = [...new Set(alle.map(p => p.datum))].sort();
  const hit = el("rect", {x: L, y: T, width: W - L - Rr, height: H - B - T, fill: "transparent"}, svg);
  hit.addEventListener("mousemove", e => {
    const bb = svg.getBoundingClientRect(), mx = (e.clientX - bb.left) * (W / bb.width);
    const d = datumListe.reduce((best, x) => Math.abs(X(x) - mx) < Math.abs(X(best) - mx) ? x : best, datumListe[0]);
    linie.setAttribute("x1", X(d)); linie.setAttribute("x2", X(d)); linie.setAttribute("opacity", 1);
    let html = `<div style="margin-bottom:4px"><b>${new Date(d).toLocaleDateString("de-DE")}</b></div>`;
    serien.forEach((s, k) => {
      const vor = s.punkte.filter(p => p.datum <= d), p = vor[vor.length - 1];
      if (p && !(s.ohnePunkte && p.datum !== d)) {   // tägliche Linien: nur zeigen, wo sie an diesem Tag einen Wert haben
        marker[k].setAttribute("cx", X(p.datum)); marker[k].setAttribute("cy", Y(p.saldo)); marker[k].setAttribute("opacity", 1);
        html += tipZeile(s.farbe, s.name, fmt2(p.saldo));
        if (p.info && p.info.length && p.datum === d) html += p.info.map(x => `<div class="muted" style="font-size:12px;padding-left:18px">${esc(x)}</div>`).join("");
      } else marker[k].setAttribute("opacity", 0);
    });
    tipShow(e, html);
  });
  hit.addEventListener("mouseleave", () => { linie.setAttribute("opacity", 0); marker.forEach(m => m.setAttribute("opacity", 0)); tipHide(); });
  host.appendChild(svg);
  if (!opts.schlicht) legende(host, serien.map(s => [s.farbe, s.name]));
}

// --- Verlauf mit Zeitraum-Umschalter (1T / 1W / 1M / 1J / Gesamt) ------------------------------
// opts.seg: Element mit <a data-z="1T|1W|1M|1J|gesamt">, opts.delta: Element für die Veränderung im Zeitraum,
// opts.key: Name für die gemerkte Auswahl, opts.hoehe
const ZR_TAGE = {"1T": 1, "1W": 7, "1M": 30, "1J": 365};
function zrFenster(serien, z) {
  const daten = serien.flatMap(s => s.punkte.map(p => p.datum));
  if (!daten.length) return null;
  const ende = daten.reduce((a, b) => a > b ? a : b);
  if (!ZR_TAGE[z]) return {serien, start: null, ende, echte: daten.filter(d => d < ende).length};
  const start = new Date(Date.parse(ende) - ZR_TAGE[z] * 864e5).toISOString().slice(0, 10);
  const neu = serien.map(s => {
    const drin = s.punkte.filter(p => p.datum >= start);
    const vor = s.punkte.filter(p => p.datum < start).pop();
    if (vor && (!drin.length || drin[0].datum > start)) drin.unshift({datum: start, saldo: vor.saldo});   // Stand zu Beginn fortschreiben
    return Object.assign({}, s, {punkte: drin});
  });
  return {serien: neu, start, ende, echte: daten.filter(d => d >= start && d < ende).length};
}
function zeitraumChart(host, serien, opts = {}) {
  const seg = opts.seg, knoepfe = seg ? [...seg.querySelectorAll("[data-z]")] : [];
  const frei = z => { const f = zrFenster(serien, z); return !!f && (z === "gesamt" || f.echte > 0); };
  knoepfe.forEach(a => {
    const ok = frei(a.dataset.z);
    a.classList.toggle("aus", !ok);
    a.setAttribute("aria-disabled", ok ? "false" : "true");
    a.addEventListener("click", e => { e.preventDefault(); if (ok) zeige(a.dataset.z, true); });
  });
  const key = opts.key ? "zr_" + opts.key : null;
  let gemerkt = null;
  try { gemerkt = key && localStorage.getItem(key); } catch (e) { /* privater Modus */ }
  const wahl = [gemerkt, "1M", "1J", "gesamt"].find(z => z && (!knoepfe.length || knoepfe.some(a => a.dataset.z === z)) && frei(z)) || "gesamt";
  function zeige(z, merken) {
    const f = zrFenster(serien, z);
    knoepfe.forEach(a => a.classList.toggle("on", a.dataset.z === z));
    if (merken && key) try { localStorage.setItem(key, z); } catch (e) { /* egal */ }
    if (!f) { linien(host, serien, opts.hoehe || 260); return; }
    linien(host, f.serien, opts.hoehe || 260, {ohneNull: z !== "gesamt", schlicht: opts.schlicht});
    if (opts.delta) {
      const p = f.serien[0].punkte;
      if (p.length < 2) { opts.delta.innerHTML = ""; return; }
      const a = p[0].saldo, b = p[p.length - 1].saldo, d = b - a;
      const pct = Math.abs(a) > 0.005 ? ` (${d >= 0 ? "+" : "−"}${Math.abs(d / Math.abs(a) * 100).toLocaleString("de-DE", {maximumFractionDigits: 1})} %)` : "";
      opts.delta.className = "zr-delta " + (d >= 0 ? "pos" : "neg");
      opts.delta.textContent = `${d >= 0 ? "+" : "−"}${fmt2(Math.abs(d))}${pct}`;
    }
  }
  zeige(wahl, false);
}

// --- Vermögens-Ausblick: Monat für Monat mit Zinseszins -------------------------------------------
// a: {start:{depot,spar,rest}, sparrate, anteil (% ins Depot), rendite (% p. a. Depot), zins (% p. a. Tagesgeld), heute}
// monate: Länge der Prognose in Monaten. kaufkraft: alle Beträge in heutigem Geld (abgezinst mit a.inflation % p. a.)
function prognose(a, monate, kaufkraft) {
  const rd = Math.pow(1 + a.rendite / 100, 1 / 12) - 1, rz = Math.pow(1 + a.zins / 100, 1 / 12) - 1;
  const anteil = Math.min(1, Math.max(0, a.anteil / 100)), r2 = v => Math.round(v * 100) / 100;
  const ri = Math.pow(1 + (kaufkraft ? a.inflation || 0 : 0) / 100, 1 / 12) - 1;
  let depot = a.start.depot, spar = a.start.spar, ein = 0, einDepot = 0, f = 1;
  const start = depot + spar + a.start.rest, h = new Date(a.heute + "T00:00:00Z");
  const datum = m => {
    const y = h.getUTCFullYear() + Math.floor((h.getUTCMonth() + m) / 12), mo = (h.getUTCMonth() + m) % 12;
    const tage = new Date(Date.UTC(y, mo + 1, 0)).getUTCDate();
    return new Date(Date.UTC(y, mo, Math.min(h.getUTCDate(), tage))).toISOString().slice(0, 10);
  };
  const gesamt = [{datum: a.heute, saldo: r2(start)}], ohne = [{datum: a.heute, saldo: r2(start)}];
  const depotReihe = [{datum: a.heute, saldo: r2(depot)}];
  for (let m = 1; m <= monate; m++) {
    depot = depot * (1 + rd) + a.sparrate * anteil;
    spar = spar * (1 + rz) + a.sparrate * (1 - anteil);
    f /= 1 + ri;                                   // Kaufkraft-Faktor dieses Monats (1 = nominal)
    ein += a.sparrate * f; einDepot += a.sparrate * anteil * f;
    gesamt.push({datum: datum(m), saldo: r2((depot + spar + a.start.rest) * f)});
    ohne.push({datum: datum(m), saldo: r2(start + ein)});
    depotReihe.push({datum: datum(m), saldo: r2(depot * f)});
  }
  depot *= f; spar *= f;
  const ende = gesamt[gesamt.length - 1].saldo;
  return {gesamt, ohne, ende, start, eingezahlt: ein, ertrag: ende - start - ein, depot, spar, depotReihe,
          depotEingezahlt: einDepot, depotErtrag: depot - a.start.depot - einDepot};
}
// Monate von heute (JJJJ-MM-TT) bis zum Rentenbeginn (JJJJ-MM); null, wenn er nicht in der Zukunft liegt
function monateBis(heute, ziel) {
  if (!/^\d{4}-\d{2}$/.test(ziel || "")) return null;
  const m = (+ziel.slice(0, 4) - +heute.slice(0, 4)) * 12 + (+ziel.slice(5, 7) - +heute.slice(5, 7));
  return m > 0 ? m : null;
}

// --- Sankey (Geldfluss) -------------------------------------------------------------------------
// data: {nodes:[{id,name,col,farbe,href}], links:[{s,t,wert,farbe}]}; Reihenfolge der Knoten = von oben nach unten
function sankey(host, data, hoehe = 460) {
  if (!data || !data.links.length) { host.innerHTML = `<p class="muted">${esc(tx("Keine Daten vorhanden."))}</p>`; return; }
  zeichne(host, h => sankeyZeichnen(h, data, hoehe));
}
// Schmale Bildschirme: Geldfluss als Liste (Quellen, dann Ziele mit Balken), statt eines gequetschten Diagramms
function sankeyListe(host, data) {
  const byId = Object.fromEntries(data.nodes.map(n => [n.id, n]));
  const wert = {};
  data.links.forEach(l => { wert[l.t] = (wert[l.t] || 0) + l.wert; });
  data.nodes.filter(n => n.col === 0).forEach(n => { wert[n.id] = data.links.filter(l => l.s === n.id).reduce((a, l) => a + l.wert, 0); });
  const hub = data.nodes.find(n => n.col === 1);
  const total = hub ? wert[hub.id] : 1;
  const pct = v => (v / total * 100).toFixed(0) + " %";
  const zeile = (n, v, einzug, balken) => {
    const tag = n.href ? "a" : "div";
    const f = `<${tag} class="fl" ${n.href ? `href="${n.href}"` : ""} style="margin-left:${einzug}px">
      <div class="fl-k"><span><i style="background:${n.farbe}"></i>${esc(n.name)}</span><span>${fmt2(v)}${balken ? ` <small>${pct(v)}</small>` : ""}</span></div>
      ${balken ? `<div class="fl-b"><div style="width:${Math.max(1.5, v / total * 100)}%;background:${n.farbe}"></div></div>` : ""}</${tag}>`;
    return f;
  };
  let h = `<div class="fluss"><h3>${esc(tx("Woher"))}</h3>`;
  data.nodes.filter(n => n.col === 0).forEach(n => { h += zeile(n, wert[n.id], 0, false); });
  h += `<div class="fl-sum"><span>${esc(tx("Verfügbar"))}</span><b>${fmt2(total)}</b></div><h3>${esc(tx("Wohin"))}</h3>`;
  data.nodes.filter(n => n.col >= 2).forEach(n => { h += zeile(n, wert[n.id], n.col === 3 ? 18 : 0, true); });
  host.innerHTML = h + "</div>";
}
// Handy: Umschalter Diagramm (seitlich wischbar, volle Lesbarkeit) / Liste
function sankeyHandy(host, data, H) {
  let modus = "diagramm";
  try { modus = localStorage.getItem("fluss") || "diagramm"; } catch (e) {}
  const kopf = document.createElement("div"); kopf.className = "seg"; kopf.style.marginBottom = "8px";
  const inhalt = document.createElement("div");
  const zeige = m => {
    try { localStorage.setItem("fluss", m); } catch (e) {}
    [...kopf.children].forEach(a => a.classList.toggle("on", a.dataset.m === m));
    inhalt.innerHTML = ""; tipHide();
    if (m === "liste") sankeyListe(inhalt, data);
    else {
      inhalt.className = "fluss-scroll";
      const hinweis = document.createElement("div"); hinweis.className = "muted"; hinweis.style.cssText = "font-size:12px;margin-bottom:4px";
      hinweis.textContent = tx("← seitlich wischen →");
      const sc = document.createElement("div"); sc.className = "fluss-scroll-in"; inhalt.append(hinweis, sc);
      sankeyZeichnen(sc, data, H, 760);
    }
  };
  [["diagramm", tx("Diagramm")], ["liste", tx("Liste")]].forEach(([m, t]) => {
    const a = document.createElement("a"); a.textContent = t; a.dataset.m = m; a.href = "#"; a.addEventListener("click", e => { e.preventDefault(); zeige(m); }); kopf.appendChild(a);
  });
  host.append(kopf, inhalt); zeige(modus);
}
function sankeyZeichnen(host, data, H, feste) {
  if (!feste && (host.clientWidth || 900) < 600) { sankeyHandy(host, data, H); return; }
  const W = feste || Math.max(520, host.clientWidth || 900), schmal = W < 760;
  const ML = schmal ? 125 : 190, MR = schmal ? 215 : 215, padT = 26, padB = 8, nw = 14, gap = 12;
  const nodes = data.nodes.map(n => ({...n, ein: 0, aus: 0, ein_l: [], aus_l: []}));
  const byId = Object.fromEntries(nodes.map(n => [n.id, n]));
  const links = data.links.map(l => ({...l, s: byId[l.s], t: byId[l.t]}));
  links.forEach(l => { l.s.aus += l.wert; l.t.ein += l.wert; l.s.aus_l.push(l); l.t.ein_l.push(l); });
  nodes.forEach(n => { n.wert = Math.max(n.ein, n.aus); });
  const cols = Math.max(...nodes.map(n => n.col)) + 1;
  const spalten = Array.from({length: cols}, (_, c) => nodes.filter(n => n.col === c));
  const inner = H - padT - padB;
  const scale = Math.max(0.0001, Math.min(...spalten.filter(c => c.length)
    .map(c => (inner - gap * (c.length - 1)) / c.reduce((a, n) => a + n.wert, 0))));
  const hub = nodes.find(n => n.col === 1), total = hub ? hub.wert : Math.max(...nodes.map(n => n.wert));
  const colX = c => ML + c * (W - ML - MR - nw) / Math.max(1, cols - 1);
  spalten.forEach((c, ci) => {
    const hSum = c.reduce((a, n) => a + Math.max(2, n.wert * scale), 0) + gap * Math.max(0, c.length - 1);
    let y = padT + Math.max(0, (inner - hSum) / 2);
    c.forEach(n => { n.x = colX(ci); n.h = Math.max(2, n.wert * scale); n.y = y; y += n.h + gap; });
  });
  links.forEach(l => { l.w = Math.max(1, l.wert * scale); });
  nodes.forEach(n => { let o = 0; n.aus_l.sort((a, b) => a.t.y - b.t.y).forEach(l => { l.sy = n.y + o + l.w / 2; o += l.w; }); });
  nodes.forEach(n => { let o = 0; n.ein_l.sort((a, b) => a.s.y - b.s.y).forEach(l => { l.ty = n.y + o + l.w / 2; o += l.w; }); });
  const prozent = v => (v / total * 100).toFixed(1).replace(".", ",") + " %";

  const svg = el("svg", {viewBox: `0 0 ${W} ${H}`, width: W, height: H, class: "chart", style: feste ? "max-width:none" : "max-width:100%"}, null);
  links.forEach(l => {
    const x0 = l.s.x + nw, x1 = l.t.x, xm = (x0 + x1) / 2;
    const pa = el("path", {d: `M ${x0} ${l.sy} C ${xm} ${l.sy}, ${xm} ${l.ty}, ${x1} ${l.ty}`, fill: "none",
      stroke: l.farbe, "stroke-width": l.w, opacity: 0.38}, svg);
    pa.addEventListener("mousemove", e => {
      pa.setAttribute("opacity", 0.7);
      tipShow(e, tipZeile(l.farbe, `${l.s.name} → ${l.t.name}`, fmt2(l.wert)) + `<div class="muted">${esc(txf(tx("{p} von „{n}“"), {p: prozent(l.wert), n: hub ? hub.name : tx("Gesamt")}))}</div>`);
    });
    pa.addEventListener("mouseleave", () => { pa.setAttribute("opacity", 0.38); tipHide(); });
  });
  nodes.forEach(n => {
    const r = el("rect", {x: n.x, y: n.y, width: nw, height: n.h, rx: 2, fill: n.farbe, style: n.href ? "cursor:pointer" : ""}, svg);
    r.addEventListener("mousemove", e => tipShow(e, tipZeile(n.farbe, n.name, fmt2(n.wert)) +
      `<div class="muted">${prozent(n.wert)}${n.href ? " · " + esc(tx("Klick: Buchungen anzeigen")) : ""}</div>`));
    r.addEventListener("mouseleave", tipHide);
    if (n.href) r.addEventListener("click", () => { location.href = n.href; });
  });
  // Beschriftungen: pro Spalte so verschieben, dass sie sich nicht überlappen
  spalten.forEach((c, ci) => {
    const items = c.map(n => ({n, y: n.y + n.h / 2})).sort((a, b) => a.y - b.y);
    for (let i = 1; i < items.length; i++) items[i].y = Math.max(items[i].y, items[i - 1].y + 15);
    const over = items.length ? items[items.length - 1].y - (H - padB - 4) : 0;
    if (over > 0) items.forEach(it => { it.y -= over; });
    for (let i = items.length - 2; i >= 0; i--) items[i].y = Math.min(items[i].y, items[i + 1].y - 15);
    items.forEach(({n, y}) => {
      const hubLabel = n.col === 1;
      const t = el("text", {class: "sk", x: hubLabel ? n.x + nw / 2 : ci === 0 ? n.x - 7 : n.x + nw + 7,
        y: hubLabel ? n.y - 9 : y + 4, "text-anchor": hubLabel ? "middle" : ci === 0 ? "end" : "start",
        style: n.href ? "cursor:pointer" : ""}, svg);
      el("tspan", {}, t, n.name + " ");
      el("tspan", {class: "sv"}, t, fmt(n.wert));
      if (n.href) t.addEventListener("click", () => { location.href = n.href; });
    });
  });
  host.appendChild(svg);
}

// --- Mini-Verlauf (Sparkline) für Kennzahlen: <span class="spark" data-werte="[..]" data-farbe="var(--pos)"> ----------
function sparks(root = document) {
  root.querySelectorAll(".spark[data-werte]").forEach(host => {
    let w; try { w = JSON.parse(host.dataset.werte); } catch (e) { return; }
    if (!Array.isArray(w) || w.length < 2) return;
    const W = 64, H = 22, P = 3, mx = Math.max(...w), mn = Math.min(...w), sp = (mx - mn) || 1;
    const X = i => P + (W - 2 * P) * i / (w.length - 1), Y = v => H - P - (H - 2 * P) * (v - mn) / sp;
    const farbe = host.dataset.farbe || "var(--accent)";
    const svg = el("svg", {viewBox: `0 0 ${W} ${H}`, width: W, height: H, "aria-hidden": "true"}, null);
    const pts = w.map((v, i) => `${X(i).toFixed(1)},${Y(v).toFixed(1)}`);
    el("polygon", {points: `${X(0)},${H - P} ${pts.join(" ")} ${X(w.length - 1)},${H - P}`, fill: farbe, opacity: .12}, svg);
    el("polyline", {points: pts.join(" "), fill: "none", stroke: farbe, "stroke-width": 1.7, "stroke-linejoin": "round", "stroke-linecap": "round"}, svg);
    el("circle", {cx: X(w.length - 1), cy: Y(w[w.length - 1]), r: 2.4, fill: farbe}, svg);
    host.innerHTML = ""; host.appendChild(svg);
  });
}
