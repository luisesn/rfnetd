"use strict";
// Cobertura, exportación, agenda, avisos y aplicación instalable. Se carga después de index.html y usa sus funciones.

// ---- exportar ----
function download(name, type, text) {
  const a = el("a"); a.href = URL.createObjectURL(new Blob([text], {type})); a.download = name; document.body.append(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 10000);
}
const xml = s => String(s).replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f\ufffe\uffff]/g, "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&apos;"}[c]));
// Los comentarios llegan por radio: un texto que empiece como una fórmula se neutraliza para la hoja de cálculo.
const cell = v => { let s = v === null || v === undefined ? "" : String(v); if (typeof v === "string" && /^[=+\-@\t\r]/.test(s)) s = "'" + s; return /[";\n\r]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s; };
const csv = rows => "\ufeff" + rows.map(r => r.map(v => typeof v === "number" ? String(v).replace(".", ",") : cell(v)).join(";")).join("\r\n") + "\r\n";
const gpx = body => `<?xml version="1.0" encoding="UTF-8"?>\n<gpx version="1.1" creator="rfnetd" xmlns="http://www.topografix.com/GPX/1/1">\n${body}\n</gpx>\n`;
const iso = ts => new Date(ts * 1000).toISOString(), day = () => { const d = new Date(); return [d.getFullYear(), d.getMonth() + 1, d.getDate()].map(n => String(n).padStart(2, "0")).join("-"); };
const local = ts => { const d = new Date(ts * 1000), p = n => String(n).padStart(2, "0"); return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`; };
function exportFar(kind) {
  if (!far || !far.rows || !far.rows.length) return;
  const name = `rfnetd-lejanas-${day()}.${kind}`;
  if (kind === "csv") return download(name, "text/csv", csv([["Estación", "Km", "Rumbo", "Latitud", "Longitud", "Fecha", "Directa", "Ruta", "Comentario"]]
    .concat(far.rows.map(s => [s.call, s.km, Math.round(bearing(s)), s.lat, s.lon, local(s.ts), s.direct ? "sí" : "no", s.digis.join(" > "), (s.comment || "").trim()]))));
  download(name, "application/gpx+xml", gpx(far.rows.map(s => `<wpt lat="${s.lat}" lon="${s.lon}"><time>${iso(s.ts)}</time><name>${xml(s.call)}</name><desc>${xml(`${Math.round(s.km)} km, ${s.direct ? "directa" : "vía " + s.digis.join(" > ")}. ${(s.comment || "").trim()}`)}</desc></wpt>`).join("\n")));
}
$("far-csv").onclick = () => exportFar("csv"); $("far-gpx").onclick = () => exportFar("gpx");
async function exportTrail(kind) {
  if (!ssidSel) return;
  const who = sdWho(), rows = [], info = $("sd-info");
  try {
    for (let before = 0; rows.length < 50000;) {
      const d = await getJSON("/api/positions?" + qs({call: who.call, base: who.base, before, limit: 1000}));
      rows.push(...d.rows); info.textContent = "exportando… " + rows.length;
      if (d.rows.length < 1000) break; before = d.rows[d.rows.length - 1].id;
    }
  } catch (e) { info.textContent = "✗ " + e.message; return; }
  info.textContent = rows.length + " posiciones exportadas"; if (!rows.length) return;
  rows.sort((a, b) => a.ts - b.ts);
  const name = `rfnetd-${(who.call || who.base).replace(/[^\w-]/g, "_")}-${day()}.${kind}`;
  if (kind === "csv") return download(name, "text/csv", csv([["Estación", "Fecha", "Latitud", "Longitud", "Km/h", "Rumbo", "Llegó por", "Comentario"]]
    .concat(rows.map(r => [r.key, local(r.ts), r.lat, r.lon, r.speed ? Math.round(r.speed * 1.852) : "", r.course, r.dir === "ig" ? "Internet" : r.gateway ? "IGate " + r.gateway : "radio", (r.comment || "").trim()]))));
  const by = {}; for (const r of rows) (by[r.key] = by[r.key] || []).push(r);
  download(name, "application/gpx+xml", gpx(Object.entries(by).map(([k, pts]) => `<trk><name>${xml(k)}</name><trkseg>\n${pts.map(p => `<trkpt lat="${p.lat}" lon="${p.lon}"><time>${iso(p.ts)}</time></trkpt>`).join("\n")}\n</trkseg></trk>`).join("\n")));
}
$("sd-csv").onclick = () => exportTrail("csv"); $("sd-gpx").onclick = () => exportTrail("gpx");

// ---- cobertura: dónde se oye en directo, si se pide dónde solo por un digipeater, y alcance por rumbo ----
const C_DIR = "#257de0", C_VIA = "#f47230", POINTS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSO", "SO", "OSO", "O", "ONO", "NO", "NNO"];
function ahead(km, brg) {      // punto a «km» de la estación en el rumbo dado
  const d = km / 6371, b = brg * RAD, la = own.lat * RAD, lo = own.lon * RAD;
  const y = Math.asin(Math.sin(la) * Math.cos(d) + Math.cos(la) * Math.sin(d) * Math.cos(b));
  return [y / RAD, (lo + Math.atan2(Math.sin(b) * Math.sin(d) * Math.cos(la), Math.cos(d) - Math.sin(la) * Math.sin(y))) / RAD];
}
async function loadCoverage(fit) {
  const gen = ++farGen, digi = $("covdigi").checked; farAt = Date.now(); if (fit) $("nst").textContent = "cargando…";
  let d; try { d = await getJSON("/api/coverage?" + qs({hours: +$("farhours").value || 720, digi: digi ? 1 : ""})); } catch (e) { if (gen === farGen) $("nst").textContent = "(error al cargar)"; return; }
  if (gen !== farGen || !own) return;
  farLayer.clearLayers(); $("nst").textContent = "";
  for (const c of d.cells) {
    const n = c.direct || c.all, r = L.rectangle([[c.lat, c.lon], [c.lat + d.size[0], c.lon + d.size[1]]],
      {color: c.direct ? C_DIR : C_VIA, weight: 1, opacity: .7, fillOpacity: Math.min(.65, .25 + .12 * Math.log10(n)), dashArray: c.direct ? null : "3 3"}).addTo(farLayer);
    r.bindTooltip(() => { const t = el("div"); t.append(el("b", "", c.direct ? "Se oye en directo" : "Solo a través de un digipeater"), el("div", "", `a unos ${c.km} km · ${num(n)} posiciones · última ${farWhen(c.ts)}`), el("div", "", c.calls.join(", "))); return t; }, {sticky: true});
  }
  const ring = (color, reach) => { const p = []; d.sectors.forEach((s, i) => { for (const b of [i * 10, i * 10 + 5, i * 10 + 10]) p.push(ahead(Math.min(reach(s), d.near), b)); }); L.polygon(p, {color, weight: 2, fill: false, interactive: false}).addTo(farLayer); };
  if (digi) ring(C_VIA, s => Math.max(s.km, s.via_km));
  ring(C_DIR, s => s.km);
  L.circle([own.lat, own.lon], {radius: d.near * 1000, color: "#555", weight: 1, dashArray: "4 6", fill: false, interactive: false}).addTo(farLayer);
  const box = $("stlist"), top = fit ? 0 : box.scrollTop; box.replaceChildren();
  const key = el("div", "covkey"); for (const [c, t] of [[C_DIR, "se oye en directo"]].concat(digi ? [[C_VIA, "solo por un digipeater"]] : [])) { const i = el("i"); i.style.background = c; key.append(i, t + "  "); }
  key.append(el("small", "", `Línea azul: alcance directo por rumbo${digi ? "; naranja: contando digipeaters" : ""}. Hasta ${d.near} km (círculo).`)); box.append(key);
  // de 10° a 16 rumbos con nombre
  const dirs = POINTS.map((name, i) => ({name, i, km: 0, call: null, via_km: 0, via_call: null, direct: 0, via: 0}));
  d.sectors.forEach((s, i) => { const o = dirs[Math.round((i * 10 + 5) / 22.5) % 16]; if (s.km > o.km) { o.km = s.km; o.call = s.call; } if (s.via_km > o.via_km) { o.via_km = s.via_km; o.via_call = s.via_call; } o.direct += s.direct; o.via += s.via; });
  for (const o of dirs) {
    const r = el("div", "st"), all = o.direct + o.via, deaf = o.via >= 3 && o.direct / all < .2;
    r.append(el("b", "", o.name), " " + (o.km ? kmText(o.km) + " · " + o.call : "nada en directo"), ...(digi ? [el("small", "", o.via_km ? "por digipeater: " + kmText(o.via_km) + " · " + o.via_call : "nada por digipeater")] : []),
      el("small", deaf ? "deaf" : "", !digi ? (o.direct ? o.direct + (o.direct === 1 ? " zona oída" : " zonas oídas") : "") : all ? `${o.direct} de ${all} zonas a menos de 100 km oídas en directo` + (deaf ? " · rumbo flojo" : "") : "sin estaciones conocidas a menos de 100 km"));
    r.onclick = () => map.fitBounds([[own.lat, own.lon], ahead(d.near, o.i * 22.5)], {padding: [40, 40]}); box.append(r);
  }
  box.scrollTop = top;
  if (fit) map.fitBounds(L.latLng(own.lat, own.lon).toBounds(d.near * 2000));
}

// ---- nivel de audio de las estaciones elegidas ----
const S_COLORS = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"];
let fl = null, flCalls = null, flGen = 0; const flColor = {};      // el color acompaña a la serie aunque cambie el periodo
async function loadFollow() {
  if (!flCalls || !GUEST) flCalls = sData.follow; const gen = ++flGen;
  try { const d = flCalls.length ? await getJSON("/api/stats?" + qs({hours: $("s-hours").value, src: flCalls.join(",")})) : null; if (gen !== flGen) return; fl = d; $("s-fm").textContent = ""; } catch (e) { $("s-fm").textContent = "✗ " + e.message; return; }
  drawFollow();
}
function drawFollow() {
  if (!flCalls || !sData || tab !== "stats") return; const can = control || GUEST;
  $("s-fl").replaceChildren(...flCalls.map(c => { const s = el("span", "chip"), x = el("button", "", c + (can ? " ×" : "")); x.title = "Dejar de mostrar " + c; x.disabled = !can; x.onclick = () => setFollow(flCalls.filter(k => k !== c)); s.append(x); return s; }));
  $("s-fa").disabled = !can; $("s-fd").replaceChildren(...[...new Set(sData.top.map(t => t.call).concat(sData.levels.map(l => l.call)))].map(c => new Option(c, c)));
  const rows = fl ? fl.series.map(q => Object.assign(q, {name: q.call + (q.via ? " vía " + q.via : " directa")})) : [], top = rows.slice(0, S_COLORS.length), names = top.map(q => q.name);
  for (const n of Object.keys(flColor)) if (!names.includes(n)) delete flColor[n];
  for (const q of top) q.color = flColor[q.name] = flColor[q.name] || S_COLORS.find(c => !Object.values(flColor).includes(c));
  if (!rows.length) { $("s-fg").replaceChildren(el("div", "unit", flCalls.length ? "No se ha oído a estas estaciones por radio en este periodo." : "Añade una estación para ver su nivel.")); $("s-fv").replaceChildren(); return; }
  levelLines($("s-fg"), fl, top);
  table($("s-fv"), ["Estación", "Llega", "Paquetes", "Nivel", "Rango", "Estado"], rows.map(q => ({cells: [q.call, q.via ? "vía " + q.via : "directa", num(q.n), num(q.avg), q.lo + "–" + q.hi, levelState(q.avg, fl)]})));
  if (rows.length > top.length) $("s-fv").append(el("div", "unit", `En la gráfica, las ${top.length} con más paquetes.`));
}
async function setFollow(calls) {
  try { flCalls = GUEST ? calls : (await post("/api/book", {levels: calls})).levels; sData.follow = flCalls; await loadFollow(); return true; } catch (e) { $("s-fm").textContent = "✗ " + e.message; return false; }
}
$("s-fa").onclick = async () => { const c = $("s-fc").value.trim().toUpperCase(); if (c && sData && await setFollow([...new Set(flCalls.concat(c))])) $("s-fc").value = ""; };
$("s-fc").onkeydown = e => { if (e.key === "Enter") $("s-fa").click(); };

// ---- agenda y plantillas ----
let book = {contacts: [], templates: [], recent: []}, bookOpen = false;
async function loadBook() { try { book = await getJSON("/api/book"); drawBook(); } catch (e) {} }
async function saveBook(part) { try { book = await post("/api/book", part); $("bk-msg").textContent = ""; drawBook(); return true; } catch (e) { $("bk-msg").textContent = "✗ " + e.message; return false; } }
function chip(text, title, pick, del) {
  const c = el("span", "chip"), b = el("button", "", text); b.title = title; b.onclick = pick; c.append(b);
  if (bookOpen && del) { const x = el("button", "", "×"); x.title = "Quitar"; x.onclick = del; c.append(x); }
  return c;
}
function drawBook() {
  $("book").style.display = txInfo && txInfo.enabled && txInfo.control ? "" : "none"; $("bk-edit").textContent = bookOpen ? "Listo" : "Editar"; $("bk-form").style.display = bookOpen ? "" : "none";
  const known = new Set(book.contacts.map(c => c.call)), to = c => () => { $("tx-to").value = c; $("tx-text").focus(); };
  $("bk-calls").replaceChildren(...book.contacts.map(c => chip(c.name ? c.name + " (" + c.call + ")" : c.call, "Escribir a " + c.call, to(c.call), () => saveBook({contacts: book.contacts.filter(x => x !== c)}))),
    ...book.recent.filter(c => !known.has(c)).slice(0, 6).map(c => chip(c + (bookOpen ? " +" : ""), bookOpen ? "Guardar en la agenda" : "Reciente", bookOpen ? () => saveBook({contacts: book.contacts.concat({call: c, name: ""})}) : to(c))));
  $("bk-texts").replaceChildren(...book.templates.map(t => chip(t, "Usar este texto", () => { $("tx-text").value = t; txCount(); $("tx-text").focus(); }, () => saveBook({templates: book.templates.filter(x => x !== t)}))));
}
$("bk-edit").onclick = () => { bookOpen = !bookOpen; drawBook(); };
$("bk-addc").onclick = async () => { if (await saveBook({contacts: book.contacts.filter(c => c.call !== $("bk-call").value.trim().toUpperCase()).concat({call: $("bk-call").value, name: $("bk-name").value})})) $("bk-call").value = $("bk-name").value = ""; };
$("bk-addt").onclick = async () => { if (await saveBook({templates: book.templates.concat($("bk-text").value)})) $("bk-text").value = ""; };

// ---- aplicación y notificaciones en segundo plano ----
let swReg = null, pushSub = null, installEvt = null, nt = null;
const canPush = () => "serviceWorker" in navigator && "PushManager" in window && window.isSecureContext;
const appMode = () => matchMedia("(display-mode: standalone)").matches || navigator.standalone === true;
const isIos = /iPhone|iPad|iPod/.test(navigator.userAgent) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
const deviceName = () => { const u = navigator.userAgent, o = /iPhone|iPad/.test(u) ? "iPhone/iPad" : /Android/.test(u) ? "Android" : /Windows/.test(u) ? "Windows" : /Mac/.test(u) ? "Mac" : "Linux"; return (/Firefox/.test(u) ? "Firefox" : /Edg\//.test(u) ? "Edge" : /Chrome/.test(u) ? "Chrome" : "Safari") + " en " + o; };
const subJSON = s => { const j = s.toJSON(); return {endpoint: j.endpoint, keys: j.keys}; };
const openTab = t => { const n = document.querySelector(`#tabs [data-t="${CSS.escape(t)}"]`); if (n) n.click(); };
async function startApp() {
  if (!("serviceWorker" in navigator) || !window.isSecureContext) return;
  navigator.serviceWorker.addEventListener("message", e => openTab(String((e.data || {}).tab)));
  try {
    swReg = await navigator.serviceWorker.register(rel("sw.js"), {scope: BASE});
    if (swReg.pushManager && !GUEST) { pushSub = await swReg.pushManager.getSubscription(); if (pushSub) await post("/api/notify", {action: "subscribe", sub: subJSON(pushSub), name: deviceName()}); }   // por si el navegador la renovó
  } catch (e) { console.warn("aplicación: " + e.message); }
}
addEventListener("beforeinstallprompt", e => { e.preventDefault(); installEvt = e; drawNotify(); });
const waitActive = reg => new Promise(ok => { if (reg.active) return ok(); const w = reg.installing || reg.waiting; w.addEventListener("statechange", () => { if (w.state === "activated") ok(); }); });
async function pushOn() {
  say("n-pmsg", "Activando…", true);
  try {
    if (await Notification.requestPermission() !== "granted") throw new Error("el navegador no ha dado permiso; actívalo en los ajustes del sitio");
    if (!swReg) swReg = await navigator.serviceWorker.register(rel("sw.js"), {scope: BASE});
    await waitActive(swReg);
    const raw = atob(nt.key.replace(/-/g, "+").replace(/_/g, "/")), key = Uint8Array.from(raw, c => c.charCodeAt(0));
    const old = await swReg.pushManager.getSubscription(); if (old) await old.unsubscribe();      // pudo crearse con otra clave
    pushSub = await swReg.pushManager.subscribe({userVisibleOnly: true, applicationServerKey: key});
    nt = {...nt, ...await post("/api/notify", {action: "subscribe", sub: subJSON(pushSub), name: deviceName()})};
    say("n-pmsg", "Activadas: debe llegarte una de prueba en unos segundos.", true);
  } catch (e) { say("n-pmsg", "✗ " + e.message); }
  drawNotify();
}
async function pushOff() {
  try { const ep = pushSub.endpoint; await pushSub.unsubscribe(); pushSub = null; nt = {...nt, ...await post("/api/notify", {action: "unsubscribe", endpoint: ep})}; say("n-pmsg", "Desactivadas en este dispositivo.", true); } catch (e) { say("n-pmsg", "✗ " + e.message); }
  drawNotify();
}
async function ntCmd(body, msgId, okText) {
  try { nt = {...nt, ...await post("/api/notify", body)}; if (msgId) say(msgId, okText || "", true); drawNotify(); return true; } catch (e) { say(msgId || "n-kmsg", "✗ " + e.message); return false; }
}
async function pollNotify(force) {
  if (!force && Date.now() - ntAt < (nt && nt.telegram.code ? 2000 : 10000)) return; ntAt = Date.now();
  nt = await getJSON("/api/notify"); drawNotify();
}
let ntAt = 0, tgSig = "";
function step(n, title, ...body) { const d = el("div", "wstep"), b = el("div"); b.append(el("b", "", title), ...body); d.append(el("span", "wnum", n), b); return d; }
const para = (...parts) => { const p = el("div"); p.append(...parts); return p; };
const link = (href, text) => { const a = el("a", "", text); a.href = href; a.target = "_blank"; a.rel = "noopener noreferrer"; return a; };
function copyBox(text) { const b = el("button", "copy", text); b.append(el("span", "unit", "  copiar")); b.title = "Copiar"; b.onclick = async () => { try { await navigator.clipboard.writeText(text); b.lastChild.textContent = "  ✓ copiado"; } catch (e) { const r = document.createRange(); r.selectNode(b.firstChild); getSelection().removeAllRanges(); getSelection().addRange(r); } }; return b; }
function drawTelegram() {
  const t = nt.telegram, sig = JSON.stringify([t.bot, t.linked, t.code, t.error, nt.control, nt.muted]); if (sig === tgSig) return; tgSig = sig;
  const box = $("n-tg"); box.replaceChildren();
  const forget = text => { const b = el("button", "", text); b.onclick = () => { if (!t.linked || confirm("¿Dejar de recibir avisos por Telegram? El bot seguirá existiendo en BotFather.")) ntCmd({action: "forget"}, "n-tmsg"); }; return b; };
  if (!nt.control) return box.append(para("Define [web] password para poder configurarlo."));
  if (t.linked) {
    box.append(para("✓ Conectado con ", el("b", "", "@" + t.bot), t.name ? " · los avisos van a " + t.name : ""), para(el("span", "unit", "Escríbele /ayuda: admite órdenes como /mensajes, /alerta EA1ABC o /estado.")));
    if (nt.muted) { const u = el("button", "", "Reactivar"); u.onclick = () => ntCmd({action: "unmute"}, "n-tmsg"); box.append(para("🔕 En pausa hasta " + farWhen(nt.muted) + " ", u)); }
    const b = el("button", "", "Enviar prueba"); b.onclick = () => ntCmd({action: "test"}, "n-tmsg", "Prueba enviada a todos los canales."); const r = el("div", "row"); r.append(b, forget("Desconectar")); box.append(r);
  } else if (t.bot) {
    const url = "https://t.me/" + encodeURIComponent(t.bot) + "?start=" + (t.code || "");
    box.append(step("✓", "Bot @" + t.bot + " comprobado"));
    if (t.code) box.append(step(3, "Preséntate a tu bot", para("Abre ", link(url, "t.me/" + t.bot), " en el móvil o el ordenador donde tengas Telegram y pulsa ", el("b", "", "Iniciar"), "."),
      para("Si no aparece ese botón, envíale este texto: ", copyBox("/start " + t.code)), para("⏳ Esperando… esta página se actualizará sola.")));
    else { const b = el("button", "", "Volver a intentarlo"); b.onclick = () => ntCmd({action: "pair"}, "n-tmsg"); box.append(step(3, "Se agotó el tiempo de espera", b)); }
    box.append(forget("Empezar de nuevo"));
  } else {
    const call = ($("call").textContent || "").replace(/[^A-Za-z0-9]/g, "").toLowerCase() || "miestacion", inp = el("input"), b = el("button", "", "Comprobar");
    inp.type = "password"; inp.autocomplete = "off"; inp.placeholder = "123456789:AAE…"; inp.className = "tok"; b.onclick = async () => { b.disabled = true; say("n-tmsg", "Comprobando…", true); await ntCmd({action: "token", token: inp.value}, "n-tmsg"); b.disabled = false; };
    inp.onkeydown = e => { if (e.key === "Enter") b.click(); };
    const r = el("div", "row"); r.append(inp, b);
    box.append(step(1, "Crea el bot", para("Abre ", link("https://t.me/BotFather", "@BotFather"), " (el que lleva la marca azul de verificado) y pulsa Iniciar. Envíale estos mensajes, uno a uno:"),
        para(copyBox("/newbot")), para(copyBox("Radio " + $("call").textContent), el("span", "unit", " el nombre que verás")), para(copyBox(call + "_radio_bot"), el("span", "unit", " el usuario; si está cogido prueba otro, siempre acabado en «bot»"))),
      step(2, "Pega aquí el token", para("BotFather responde con una línea parecida a 123456789:AAE… Es la clave del bot: no la compartas."), r));
  }
  if (t.error) box.append(para(el("span", "msg err", "✗ " + t.error)));
}
let gSig = "";
function drawGuests() {
  const g = nt.guests, on = !!g; $("n-gbox").style.display = on ? "" : "none"; if (!on) return;
  const sig = JSON.stringify([g, nt.control, nt.telegram.linked]); if (sig === gSig) return; gSig = sig;
  $("n-glim").textContent = ` (hasta ${g.limits.hour} por hora y ${g.limits.day} al día)`; $("n-gweb").disabled = !nt.control; $("n-gadd").disabled = !nt.control || !nt.telegram.linked; $("n-gadd").title = nt.telegram.linked ? "" : "Primero conecta el bot de Telegram";
  $("n-gl").replaceChildren(...g.rows.map(u => { const r = el("div", "row"), x = el("button", "", "Quitar"); x.disabled = !nt.control; x.onclick = () => { if (confirm("¿Quitar a " + u.call + " el acceso por " + (u.web ? "la web" : "Telegram (" + u.name + ")") + "?")) ntCmd({action: "guest_del", id: u.id}, "n-gmsg"); };
    r.append(el("b", "", u.call), el("span", "", (u.web ? "acceso web" : "Telegram: " + u.name) + " · " + u.today + " envíos en 24 h"), x); return r; }),
    ...g.invites.map(i => para(el("b", "", i.call), " · envíale este enlace, vale hasta " + farWhen(i.until) + " y para una sola persona: ", copyBox(i.url))));
}
function drawNotify() {
  if (!nt || tab !== "notify") return;
  for (const k of ["msg", "dx", "digi"]) { const c = $("n-" + k); if (document.activeElement !== c) c.checked = nt.kinds[k]; c.disabled = !nt.control; }
  $("n-al").replaceChildren(...nt.alerts.map(a => { const r = el("div", "row"), x = el("button", "", "Quitar"); x.disabled = !nt.control; x.onclick = () => ntCmd({action: "alert_del", call: a.call}, "n-almsg"); r.append(el("b", "", a.call), el("span", "", a.what.map(w => w === "rf" ? "se oye" : "envía mensajes").join(" y ")), x); return r; }));
  drawGuests(); $("n-aladd").disabled = !nt.control; $("n-dxkm").textContent = nt.watch.dx_km ? nt.watch.dx_km + " km" : "(desactivado)"; drawTelegram();
  const on = !!pushSub && nt.subs.some(s => pushSub.endpoint.endsWith(s.id)), b = $("n-push");
  b.textContent = on ? "Desactivar en este dispositivo" : "Activar en este dispositivo"; b.onclick = on ? pushOff : pushOn;
  const why = !nt.control ? "Define [web] password para poder activarlas." : !nt.push ? "Falta en la Pi el paquete python3-cryptography." : !window.isSecureContext ? "Has entrado por http: el navegador solo permite esto si entras por https."
    : !canPush() ? (isIos && !appMode() ? "En iPhone, antes hay que instalar la página: Compartir → Añadir a pantalla de inicio, y abrirla desde ese icono (iOS 16.4 o posterior)." : "Este navegador no admite avisos en segundo plano.") : "";
  b.disabled = !!why; $("n-pwhy").textContent = why || "Llegan aunque la página esté cerrada y sin VPN; para abrirla desde el aviso sí la necesitas.";
  $("n-install").style.display = installEvt ? "" : "none";
  $("n-subs").replaceChildren(...nt.subs.map(s => { const r = el("div", "row"), x = el("button", "", "Quitar"); x.onclick = () => ntCmd({action: "unsubscribe", id: s.id}, "n-pmsg"); r.append(el("span", "", s.name + " · desde " + new Date(s.added * 1000).toLocaleDateString() + (pushSub && pushSub.endpoint.endsWith(s.id) ? " · este" : "") + (s.error ? " · ✗ " + s.error : "")), x); return r; }));
  const w = nt.watch, now = nt.now;
  table($("n-digis"), ["Digipeater", "Oído", "Avisa tras"], w.digis.map(g => ({cells: [g.call, g.down ? "✗ sin oírse desde " + farWhen(g.last) : g.last ? "hace " + ago(Math.max(0, now - g.last)) : "—", g.limit < 120 ? g.limit + " min" : Math.round(g.limit / 60) + " h"]})));
  if (!w.digis.length) $("n-digis").replaceChildren(el("div", "unit", "Todavía sin datos suficientes: hacen falta un par de días de escucha."));
  $("n-best").textContent = "Récord directo: " + (w.best.direct ? num(Math.round(w.best.direct)) + " km" : "—") + " · con digipeaters: " + (w.best.any ? num(Math.round(w.best.any)) + " km" : "—");
  const k = nt.backup; $("n-bk").textContent = !k.enabled ? "Copia automática desactivada." : `Automática cada ${k.days} días; se guardan las ${k.keep} últimas en ${k.dir}` + (k.running ? " · haciendo una ahora…" : "");
  $("n-bkrun").disabled = k.running || !nt.control; say("n-bkmsg", k.error ? "✗ " + k.error : "");
  $("n-bkl").replaceChildren(...k.files.map(f => el("div", "", new Date(f.ts * 1000).toLocaleString() + " · " + (f.size / 1e6).toFixed(1).replace(".", ",") + " MB · " + f.name)));
}
for (const k of ["msg", "dx", "digi"]) $("n-" + k).onchange = e => ntCmd({action: "kinds", kinds: {[k]: e.target.checked}}, "n-kmsg", "Guardado");
$("n-aladd").onclick = async () => { if (await ntCmd({action: "alert_add", call: $("n-alcall").value, what: $("n-alwhat").value.split(",")}, "n-almsg", "Guardada")) $("n-alcall").value = ""; };
$("n-gweb").onclick = async () => {
  const c = $("n-gcall").value.trim().toUpperCase(); if (nt.guests.rows.some(u => u.web && u.call === c) && !confirm(c + " ya tiene acceso web. ¿Crear una contraseña nueva? La anterior dejará de valer.")) return;
  if (!await ntCmd({action: "guest_web", call: c}, "n-gmsg")) return;
  const n = nt.new; delete nt.new; $("n-gcall").value = "";
  const text = `Acceso a la estación ${$("call").textContent}\n${location.origin + BASE}\nUsuario: ${n.user}\nContraseña: ${n.password}`, ok = el("button", "", "Ya la he copiado"); ok.onclick = () => $("n-gnew").replaceChildren();
  const box = el("div", "newpw"); for (const l of text.split("\n")) box.append(el("div", "", l));
  const cp = el("button", "", "Copiar todo"); cp.onclick = async () => { try { await navigator.clipboard.writeText(text); cp.textContent = "Copiado"; } catch (e) { cp.textContent = "Cópialo a mano"; } };
  const r = el("div", "row"); r.append(cp, ok); $("n-gnew").replaceChildren(para("Envíaselo a " + n.user + ". La contraseña no se vuelve a mostrar:"), box, r);
};
$("n-gadd").onclick = async () => { if (await ntCmd({action: "guest_add", call: $("n-gcall").value}, "n-gmsg", "Invitación creada")) $("n-gcall").value = ""; };
$("n-install").onclick = async () => { if (!installEvt) return; installEvt.prompt(); await installEvt.userChoice; installEvt = null; drawNotify(); };
$("n-bkrun").onclick = async () => { try { await post("/api/backup", {action: "run"}); pollNotify(true); } catch (e) { say("n-bkmsg", "✗ " + e.message); } };

$("book").open = innerWidth > 760 && innerHeight > 480;
// ---- invitados: la interfaz normal en modo consulta ----
let gAt = 0;
async function pollGuest(force) {
  if (!force && Date.now() - gAt < 10000) return; gAt = Date.now();
  const d = await getJSON("/api/guest"), l = d.limits;
  if ($("tx-to").value === gTarget || !$("tx-to").value) $("tx-to").value = d.targets[0]; gTarget = d.targets[0];
  $("tx-list").replaceChildren(...d.targets.map(t => new Option(t, t)));
  if (d.heard.length) table($("g-heard"), ["Indicativo", "Oído hace", "Cómo llega", "Distancia", "Nivel de audio"], d.heard.map(h => ({cells: [h.call, ago(Math.max(0, d.now - h.last)), h.how, h.km === null ? "—" : h.km + " km", h.level === null ? "—" : h.level]})));
  else $("g-heard").textContent = "No se te ha oído en los últimos días.";
  $("g-lim").textContent = `Has entrado como ${d.call}. Puedes consultar el mapa, los mensajes, el histórico y el registro, y enviarte mensajes a ti mismo: hoy llevas ${l.today} de ${l.day}, con un máximo de ${l.hour} por hora. Salen al aire con el indicativo ${d.station}.` + (l.blocked ? " Ahora no puedes enviar: " + l.blocked + "." : "");
}
if (GUEST) {
  for (const id of ["evsrc", "logsrc"]) $(id).replaceChildren(new Option("direwolf", "direwolf"));
  $("g-trail").onclick = () => { ssidSel = GUEST.includes("-") ? {call: GUEST, base: GUEST.split("-")[0]} : {base: GUEST}; showTrail().catch(() => {}); };
  $("g-write").onclick = () => { openTab("msgs"); openDetail("p-msgs", true); $("tx-text").focus(); };
  pollGuest(true).catch(() => {});
} else loadBook();
startApp();
if (/^#[a-z]+$/.test(location.hash)) openTab(location.hash.slice(1));
