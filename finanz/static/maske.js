// Datenschutz-Modus: Beträge und Kennzahlen werden unscharf gezeichnet (nur im Browser, nichts wird gespeichert außer dem Schalter).
(function () {
  const KEY = "werteMaske";
  const RE = /[-+−–]?\d{1,3}(?:\.\d{3})*(?:,\d+)?\s?(?:k€|T€|€|EUR|%)|[-+−–]?\d{1,3}(?:\.\d{3})*,\d+|[-+−–]?\d+\s?(?:k€|T€|€|EUR|%)/g;
  const TEST = new RegExp(RE.source);
  const NUMIN = /^\s*[-+−–]?\d[\d.]*(?:,\d+)?\s*(?:€|%)?\s*$/;
  const SKIP = new Set(["SCRIPT", "STYLE", "TEXTAREA", "OPTION", "SELECT", "TITLE", "NOSCRIPT"]);
  let an = false, obs = null;
  const stored = () => { try { return localStorage.getItem(KEY) === "1"; } catch (e) { return false; } };
  const store = v => { try { localStorage.setItem(KEY, v ? "1" : "0"); } catch (e) {} };

  function defs() {
    if (document.getElementById("maskDefs")) return;
    const s = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    s.id = "maskDefs"; s.setAttribute("width", "0"); s.setAttribute("height", "0"); s.style.cssText = "position:absolute;width:0;height:0";
    s.innerHTML = '<filter id="maskBlur" x="-30%" y="-80%" width="160%" height="260%"><feGaussianBlur stdDeviation="4"/></filter>';
    document.body.appendChild(s);
  }
  function wrapText(node) {
    const t = node.nodeValue;
    RE.lastIndex = 0;
    if (!TEST.test(t)) return;
    RE.lastIndex = 0;
    const frag = document.createDocumentFragment(); let last = 0, m;
    while ((m = RE.exec(t))) {
      if (m.index > last) frag.appendChild(document.createTextNode(t.slice(last, m.index)));
      const sp = document.createElement("span"); sp.className = "maskiert"; sp.textContent = m[0]; frag.appendChild(sp);
      last = m.index + m[0].length;
    }
    if (last < t.length) frag.appendChild(document.createTextNode(t.slice(last)));
    node.parentNode.replaceChild(frag, node);
  }
  function scan(root) {
    if (!root) return;
    if (root.nodeType === 3) { root = root.parentNode; if (!root) return; }
    if (root.nodeType !== 1) return;
    if (root.closest && root.closest(".maskiert, .leiste, .tabs")) return;
    const w = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
      acceptNode(n) {
        const p = n.parentElement;
        if (!p || SKIP.has(p.tagName) || p.closest(".maskiert, .leiste, .tabs")) return NodeFilter.FILTER_REJECT;
        return n.nodeValue.trim() ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_REJECT;
      }
    });
    const list = []; while (w.nextNode()) list.push(w.currentNode);
    list.forEach(n => {
      const svgOwner = n.parentElement.ownerSVGElement;
      if (svgOwner) {
        RE.lastIndex = 0;
        if (TEST.test(n.nodeValue)) {
          let t = n.parentElement; while (t && t.tagName !== "text" && t.parentElement && t.parentElement !== svgOwner) t = t.parentElement;
          if (t) { t.classList.add("maskiert-svg"); t.setAttribute("filter", "url(#maskBlur)"); }
        }
      } else wrapText(n);
    });
    (root.querySelectorAll ? root.querySelectorAll("input:not([type=hidden]):not([type=checkbox]):not([type=file]):not([type=date])") : []).forEach(i => {
      if (NUMIN.test(i.value || "") && /[,€%]|\d{3}/.test(i.value)) i.classList.add("maskiert");
    });
    (root.querySelectorAll ? root.querySelectorAll("[title]") : []).forEach(e => {
      if (TEST.test(e.getAttribute("title"))) { e.setAttribute("data-title-orig", e.getAttribute("title")); e.removeAttribute("title"); }
    });
    (root.querySelectorAll ? root.querySelectorAll("svg title") : []).forEach(e => {
      if (TEST.test(e.textContent)) { e._orig = e.textContent; e.textContent = ""; }
    });
  }
  function verarbeite(recs) {
    obs.disconnect();
    recs.forEach(r => {
      if (r.type === "characterData") scan(r.target);
      else r.addedNodes.forEach(n => { if (!(n.nodeType === 1 && n.id === "maskDefs")) scan(n); });
    });
    obs.observe(document.body, {childList: true, subtree: true, characterData: true});
  }
  function an_() {
    if (an) return; an = true;
    document.documentElement.classList.add("werte-aus");
    defs(); scan(document.body);
    obs = new MutationObserver(verarbeite);
    obs.observe(document.body, {childList: true, subtree: true, characterData: true});
  }
  function aus_() {
    if (!an) { document.documentElement.classList.remove("werte-aus"); return; }
    an = false; if (obs) obs.disconnect();
    document.querySelectorAll("span.maskiert").forEach(s => s.replaceWith(document.createTextNode(s.textContent)));
    document.body.normalize();
    document.querySelectorAll("input.maskiert").forEach(i => i.classList.remove("maskiert"));
    document.querySelectorAll(".maskiert-svg").forEach(e => { e.classList.remove("maskiert-svg"); e.removeAttribute("filter"); });
    document.querySelectorAll("[data-title-orig]").forEach(e => { e.setAttribute("title", e.getAttribute("data-title-orig")); e.removeAttribute("data-title-orig"); });
    document.querySelectorAll("svg title").forEach(e => { if (e._orig) { e.textContent = e._orig; e._orig = null; } });
    document.documentElement.classList.remove("werte-aus");
  }
  function knopf() {
    const b = document.getElementById("maskBtn"); if (!b) return;
    b.setAttribute("aria-pressed", an ? "true" : "false");
    (b.querySelector(".txt") || b).textContent = tx(an ? "Werte zeigen" : "Werte verbergen");
  }
  document.addEventListener("DOMContentLoaded", () => {
    if (stored()) an_();
    document.documentElement.classList.add("werte-bereit");
    knopf();
    const b = document.getElementById("maskBtn");
    if (b) b.addEventListener("click", () => { an ? aus_() : an_(); store(an); knopf(); });
  });
})();
