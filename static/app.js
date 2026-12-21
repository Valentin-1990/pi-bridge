"use strict";
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
let cfg = null, timer = null;

async function api(method, url, body) {
  const r = await fetch(url, {
    method, credentials: "same-origin",
    headers: { "Content-Type": "application/json", "X-Requested-With": "pibridge" },
    body: body ? JSON.stringify(body) : undefined,
  });
  if (r.status === 401 && url !== "/api/login") { showLogin(); throw new Error("Потрібен вхід"); }
  const data = await r.json().catch(() => ({}));
  if (!r.ok) {
    let d = data.detail;
    if (Array.isArray(d)) d = d.map((e) => `${e.loc.slice(1).join(".")}: ${e.msg}`).join("\n");
    const err = new Error(d || r.statusText); err.status = r.status; throw err;
  }
  return data;
}

// ---------- вхід ----------
function showLogin() { clearInterval(timer); $("appRoot").classList.add("hidden"); $("login").classList.remove("hidden"); }
$("loginForm").onsubmit = async (e) => {
  e.preventDefault(); $("loginErr").textContent = "";
  try { await api("POST", "/api/login", { password: $("loginPw").value }); $("loginPw").value = ""; start(); }
  catch (err) { $("loginErr").textContent = err.message; }
};
$("logout").onclick = async () => { await api("POST", "/api/logout").catch(() => {}); showLogin(); };

// ---------- вкладки ----------
document.querySelectorAll("#tabs button").forEach((b) => b.onclick = () => {
  document.querySelectorAll("#tabs button").forEach((x) => x.classList.toggle("active", x === b));
  document.querySelectorAll("main > section").forEach((s) => s.classList.toggle("hidden", s.id !== "tab-" + b.dataset.tab));
});

// ---------- стан ----------
const dl = (el, rows) => el.innerHTML = rows.map(([k, v, cls]) => `<dt>${esc(k)}</dt><dd class="${cls || ""}">${esc(v ?? "—")}</dd>`).join("");
const fix = ["нема", "нема", "2D", "3D", "DGPS", "RTK float", "RTK fixed", "static", "PPP"];
const dur = (s) => s == null ? "—" : s < 120 ? `${s} с` : s < 7200 ? `${Math.round(s / 60)} хв` : s < 172800 ? `${Math.round(s / 3600)} год` : `${Math.round(s / 86400)} дн`;
const bytes = (b) => b > 1e9 ? (b / 1e9).toFixed(2) + " ГБ" : b > 1e6 ? (b / 1e6).toFixed(1) + " МБ" : Math.round((b || 0) / 1e3) + " КБ";
const pathTxt = (p) => p.path === "direct" ? ["пряме", "ok"] : p.path === "derp" ? [`через DERP (${p.relay})`, "warn"] : p.path === "peer-relay" ? ["через peer relay", "warn"] : ["неактивне", ""];

function vehicleCard(title, v, fc) {
  const rows = [];
  if (fc) rows.push(["Порт", fc.present ? fc.device.replace("/dev/serial/by-id/", "") : "ПРИСТРІЙ ВІДСУТНІЙ", fc.present ? "" : "bad"]);
  if (!v) rows.push(["Зв'язок", fc && !fc.enabled ? "вимкнено" : "немає даних", "bad"]);
  else rows.push(
    ["Зв'язок", v.connected ? "є" : `втрачено ${v.heartbeat_age_s} с тому`, v.connected ? "ok" : "bad"],
    ["SYSID / тип", `${v.sysid} · ${v.vehicle_type} / ${v.autopilot}`],
    ["Режим", v.mode], ["Озброєно (armed)", v.armed ? "ТАК" : "ні", v.armed ? "warn" : ""],
    ["Батарея", v.battery_v != null ? `${v.battery_v} В${v.battery_pct != null ? ` · ${v.battery_pct}%` : ""}` : null],
    ["GPS", v.gps_fix != null ? `${fix[v.gps_fix] || v.gps_fix} · ${v.gps_sats} суп.` : null, v.gps_fix >= 3 ? "ok" : "warn"],
    ["Висота відн.", v.alt_rel_m != null ? `${v.alt_rel_m} м` : null],
    ["Шв. / курс", v.groundspeed != null ? `${v.groundspeed} м/с · ${v.heading}°` : null]);
  const msgs = (v?.messages || []).slice(-6).reverse().map((m) => `${new Date(m.t * 1000).toLocaleTimeString()}  ${m.text}`).join("\n");
  const d = document.createElement("div"); d.className = "card";
  d.innerHTML = `<h3>${esc(title)}</h3><dl></dl>${msgs ? `<pre class="log small">${esc(msgs)}</pre>` : ""}`;
  dl(d.querySelector("dl"), rows);
  return d;
}

async function refresh() {
  let st; try { st = await api("GET", "/api/status"); } catch { return; }
  $("dry").classList.toggle("hidden", !st.dry_run);
  $("pwWarn").classList.toggle("hidden", !st.default_password);
  // апарати: зіставляємо налаштовані політники з телеметрією за SYSID
  const box = $("stVehicles"); box.innerHTML = "";
  const used = new Set();
  st.flight_controllers.forEach((fc) => {
    const v = st.vehicles.find((x) => fc.sysid != null && x.sysid === fc.sysid) || (st.flight_controllers.length === 1 ? st.vehicles[0] : null);
    if (v) used.add(v.sysid);
    box.appendChild(vehicleCard(`Політник ${fc.name}${fc.label ? " · " + fc.label : ""}`, v, fc));
  });
  st.vehicles.filter((v) => !used.has(v.sysid)).forEach((v) => box.appendChild(vehicleCard(`Апарат SYSID ${v.sysid}`, v)));
  if (!box.children.length) box.appendChild(vehicleCard("Політний контролер", null));

  const nt = st.network;
  const nrows = nt.aliases.map((a) => [`${a.interface} ${a.address}`,
    (a.active ? "активна" : "не застосована") + (a.advertise ? (a.tailscale_route === "approved" ? " · НС бачить" : " · маршрут не схвалено") : ""),
    !a.active ? "bad" : a.advertise && a.tailscale_route !== "approved" ? "warn" : "ok"]);
  nrows.push(["Інтернет (uplink)", nt.uplinks.length ? nt.uplinks.map((u) => `${u.name} (${u.kind})`).join(", ") : "немає", nt.uplinks.length ? "ok" : "bad"]);
  dl($("stNet"), nt.aliases.length ? nrows : [["Додаткових адрес", "немає", "muted"], ...nrows]);
  const t = st.tailscale;
  const tsOk = t.state === "Running";
  const rows = [["Стан", { Running: "підключено", NeedsLogin: "потрібен вхід", Stopped: "зупинено", NotInstalled: "не встановлено" }[t.state] || t.state, tsOk ? "ok" : "bad"]];
  if (tsOk) rows.push(["IP Pi", (t.ips || []).find((x) => x.includes(".")), ""], ["Ім'я", t.dns || t.hostname], ["Пристроїв онлайн", t.peers_online]);
  (t.gcs_paths || []).forEach((p) => { const [txt, cls] = pathTxt(p); rows.push([`↔ ${p.hostname}`, txt, cls]); });
  dl($("stVpn"), rows);
  const s = st.system;
  dl($("stSys"), [
    ["Температура CPU", s.cpu_temp_c != null ? `${s.cpu_temp_c} °C` : null, s.cpu_temp_c > 75 ? "bad" : s.cpu_temp_c > 65 ? "warn" : ""],
    ["Навантаження", s.load?.toFixed(2)], ["Пам'ять", s.mem_used_pct != null ? `${s.mem_used_pct}%` : null],
    ["Аптайм", dur(s.uptime_s)],
    ["Живлення", s.undervoltage_now ? "НЕДОНАПРУГА" : s.undervoltage_seen ? "була недонапруга" : (s.undervoltage_now === false ? "норма" : null), s.undervoltage_now ? "bad" : s.undervoltage_seen ? "warn" : "ok"],
  ]);
  dl($("stSvc"), Object.entries(st.services).map(([k, x]) => [k, x, x === "active" ? "ok" : x === "dry-run" ? "warn" : "bad"]));
  $("stBmsCard").classList.toggle("hidden", !st.bms);
  if (st.bms) dl($("stBms"), [["BMS", st.bms.state_text + (st.bms.error ? ` · ${st.bms.error}` : ""), st.bms.state === "connected" && st.bms.fresh ? "ok" : "bad"],
    ...(st.bms.data ? bmsRows(st.bms) : [])]);
  if (!$("tab-vpn").classList.contains("hidden")) loadTailscale();
  bmsTick();
  alStatus(st.network.aliases);
}

// ---------- MAVLink: політники ----------
const BAUDS = [57600, 115200, 230400, 460800, 500000, 921600, 1500000, 2000000];
function fcRow(fc) {
  fc = Object.assign({ name: nextName("fc", ".fn"), enabled: true, device: "/dev/serial0", baud: 921600, flow_control: false, sysid: null, label: "" }, fc);
  const tr = document.createElement("tr");
  tr.innerHTML = `<td><input class="fn" value="${esc(fc.name)}" style="width:90px"></td>
    <td><input class="fd" value="${esc(fc.device)}"></td>
    <td><select class="fb">${BAUDS.map((b) => `<option>${b}</option>`).join("")}</select></td>
    <td><input type="checkbox" class="ff" ${fc.flow_control ? "checked" : ""}></td>
    <td><input type="checkbox" class="fe" ${fc.enabled ? "checked" : ""}></td>
    <td class="muted small">${esc(fc.label || "—")}${fc.sysid ? ` · SYSID ${fc.sysid}` : ""}</td>
    <td><button class="ghost del">✕</button></td>`;
  tr.querySelector(".fb").value = fc.baud;
  tr.dataset.sysid = fc.sysid ?? ""; tr.dataset.label = fc.label;
  tr.querySelector(".del").onclick = () => { tr.remove(); fcCheck(); };
  $("fcRows").appendChild(tr); fcCheck();
}
function nextName(prefix, sel) {
  const used = new Set([...document.querySelectorAll(sel)].map((i) => i.value));
  let i = 1; while (used.has(prefix + i)) i++; return prefix + i;
}
function fcCollect() {
  return [...$("fcRows").children].map((tr) => ({
    name: tr.querySelector(".fn").value, device: tr.querySelector(".fd").value, baud: +tr.querySelector(".fb").value,
    flow_control: tr.querySelector(".ff").checked, enabled: tr.querySelector(".fe").checked,
    sysid: tr.dataset.sysid ? +tr.dataset.sysid : null, label: tr.dataset.label || "" }));
}
function fcCheck() {
  const fcs = fcCollect();
  $("fcEmpty").classList.toggle("hidden", fcs.length > 0);
  const ids = fcs.filter((f) => f.enabled && f.sysid).map((f) => f.sysid);
  const dup = [...new Set(ids.filter((x, i) => ids.indexOf(x) !== i))];
  $("fcDup").classList.toggle("hidden", !dup.length);
  $("fcDup").textContent = dup.length ? `⚠ Кілька політників мають однаковий SYSID (${dup.join(", ")}). НС не зможе їх розрізнити. Змініть SYSID_THISMAV (ArduPilot) або MAV_SYS_ID (PX4) на одному з них.` : "";
}
$("fcAdd").onclick = () => fcRow({});

// ---------- автопошук ----------
const scanStatus = { found: ["знайдено", "ok"], silent: ["тиша", "muted"], noise: ["не MAVLink", "warn"], error: ["помилка", "bad"], busy: ["зайнятий", "warn"] };
function renderScan(r) {
  $("scanBtn").disabled = r.running;
  $("scanState").textContent = r.running ? `Пошук… перевірено ${r.results.length} з ${(r.ports || []).length} портів` :
    r.finished ? `Готово: знайдено ${r.results.filter((x) => x.status === "found").length} політник(ів)` : "";
  if (!r.results.length) { $("scanRes").innerHTML = ""; return; }
  const have = new Set(fcCollect().map((f) => f.device));
  const rows = r.results.slice().sort((a, b) => (a.status !== "found") - (b.status !== "found")).map((x, i) => {
    const [st, cls] = scanStatus[x.status] || [x.status, ""];
    const what = x.status === "found"
      ? `<b>${esc(x.autopilot)} ${esc(x.vehicle_type)}</b>${x.firmware ? " " + esc(x.firmware) : ""} · SYSID ${x.sysid} · ${x.kind === "usb" ? "USB" : x.baud + " бод"}${x.mavlink2 ? "" : " · MAVLink 1"}`
      : esc(x.detail || "");
    const btn = x.status === "found" ? (have.has(x.device) ? `<span class="muted">додано</span>` : `<button class="ghost" data-i="${i}">Додати</button>`) : "";
    return `<tr><td>${esc(x.title || x.device.replace("/dev/serial/by-id/", ""))}<div class="muted small">${esc(x.device)}${x.real !== x.device ? " → " + esc(x.real) : ""}</div></td>
      <td class="${cls}">${st}</td><td>${what}</td><td>${btn}</td></tr>`;
  });
  $("scanRes").innerHTML = `<table class="tbl" style="margin-top:12px"><thead><tr><th>Порт</th><th>Результат</th><th>Що знайдено</th><th></th></tr></thead><tbody>${rows.join("")}</tbody></table>
    ${r.duplicate_sysids?.length ? `<p class="warnTxt">⚠ Однаковий SYSID у кількох політників: ${r.duplicate_sysids.join(", ")}. Перед польотом змініть його на одному з них.</p>` : ""}`;
  const sorted = r.results.slice().sort((a, b) => (a.status !== "found") - (b.status !== "found"));
  $("scanRes").querySelectorAll("button[data-i]").forEach((b) => b.onclick = () => {
    const x = sorted[+b.dataset.i];
    fcRow({ device: x.device, baud: x.kind === "usb" ? 115200 : x.baud, sysid: x.sysid,
            label: `${x.autopilot} ${x.vehicle_type}${x.firmware ? " " + x.firmware : ""}${x.title ? " · " + x.title : ""}`.slice(0, 120) });
    renderScan(r);
    $("mvOut").classList.remove("hidden"); $("mvOut").className = "log small warn"; $("mvOut").textContent = "Політник додано. Натисніть «Зберегти», щоб застосувати.";
  });
}
$("scanBtn").onclick = async () => {
  try { await api("POST", "/api/mavlink/scan"); } catch (e) { $("scanState").textContent = e.message; return; }
  const poll = async () => { const r = await api("GET", "/api/mavlink/scan"); renderScan(r); if (r.running) setTimeout(poll, 700); };
  poll();
};

// ---------- MAVLink: наземні станції ----------
function epRow(ep = { name: nextName("gcs", "#mvEps .n"), mode: "server", address: "0.0.0.0", port: 14550 }) {
  const tr = document.createElement("tr");
  tr.innerHTML = `<td><input class="n" value="${esc(ep.name)}"></td>
    <td><select class="m"><option value="server">Server</option><option value="normal">Normal</option></select></td>
    <td><input class="a" list="tsPeers" value="${esc(ep.address)}"></td><td><input class="p" type="number" value="${ep.port}"></td>
    <td><button class="ghost del">✕</button></td>`;
  const m = tr.querySelector(".m"), a = tr.querySelector(".a");
  m.value = ep.mode;
  const sync = () => { a.disabled = m.value === "server"; if (m.value === "server") a.value = "0.0.0.0"; else if (a.value === "0.0.0.0") a.value = ""; };
  m.onchange = sync; sync();
  tr.querySelector(".del").onclick = () => tr.remove();
  $("mvEps").appendChild(tr);
}
$("mvAdd").onclick = () => epRow();
$("mvSave").onclick = () => save("mvOut", "/api/config/mavlink", {
  flight_controllers: fcCollect(), tcp_server_port: +$("mvTcp").value,
  gcs_endpoints: [...$("mvEps").children].map((tr) => ({
    name: tr.querySelector(".n").value, mode: tr.querySelector(".m").value,
    address: tr.querySelector(".a").value || "0.0.0.0", port: +tr.querySelector(".p").value })),
});

// ---------- Камери ----------
function rtspTemplates(ip, port) {
  const t = [
    ["Hikvision (основний потік)", `rtsp://admin:ПАРОЛЬ@${ip}:${port}/Streaming/Channels/101`],
    ["Hikvision (другий потік, легший)", `rtsp://admin:ПАРОЛЬ@${ip}:${port}/Streaming/Channels/102`],
    ["Dahua / IMOU", `rtsp://admin:ПАРОЛЬ@${ip}:${port}/cam/realmonitor?channel=1&subtype=0`],
    ["Uniview", `rtsp://admin:ПАРОЛЬ@${ip}:${port}/unicast/c1/s0/live`],
    ["XMEye / дешеві китайські", `rtsp://${ip}:${port}/user=admin&password=&channel=1&stream=0.sdp`],
    ["SIYI (A8/ZR10/ZT30)", `rtsp://${ip}:8554/main.264`],
    ["Типовий", `rtsp://${ip}:${port}/stream1`],
    ["Типовий (live)", `rtsp://${ip}:${port}/live`],
  ];
  return t.map(([n, u]) => `<option value="${esc(u)}">${esc(n)}</option>`).join("");
}
function camCard(c = { name: "cam" + ($("camList").children.length + 1), enabled: true, type: "usb", csi_id: 0, device: "/dev/video0", url: "", width: 1280, height: 720, fps: 30, bitrate_kbps: 2000, encoder: "h264_v4l2m2m" }) {
  const d = document.createElement("div");
  d.className = "card";
  d.innerHTML = `<div class="cam"><div class="form">
    <label>Назва (шлях потоку)<input data-k="name" value="${esc(c.name)}"></label>
    <label class="chk"><input type="checkbox" data-k="enabled" ${c.enabled ? "checked" : ""}> Увімкнена</label>
    <label>Тип<select data-k="type"><option value="csi">CSI (камера Pi)</option><option value="usb">USB (V4L2)</option><option value="rtsp">IP-камера (RTSP)</option></select></label>
    <label data-show="csi">Номер CSI-камери<input data-k="csi_id" type="number" value="${c.csi_id}"></label>
    <label data-show="usb">Пристрій<input data-k="device" value="${esc(c.device)}"></label>
    <label data-show="usb">Кодер<select data-k="encoder"><option value="h264_v4l2m2m">апаратний (h264_v4l2m2m)</option><option value="libx264">програмний (libx264)</option></select></label>
    <label data-show="rtsp">Шаблон виробника<select class="tpl"><option value="">— обрати —</option>${rtspTemplates(c.hint_ip || (c.url.match(/\/\/(?:[^@\/]*@)?([^:\/]+)/) || [])[1] || "IP", c.hint_port || "554")}</select></label>
    <label data-show="rtsp">RTSP URL<input data-k="url" value="${esc(c.url)}" placeholder="rtsp://user:pass@192.168.144.101:554/stream"></label>
    <label data-show="csi usb">Ширина<input data-k="width" type="number" value="${c.width}"></label>
    <label data-show="csi usb">Висота<input data-k="height" type="number" value="${c.height}"></label>
    <label data-show="csi usb">FPS<input data-k="fps" type="number" value="${c.fps}"></label>
    <label data-show="csi usb">Бітрейт, кбіт/с<input data-k="bitrate_kbps" type="number" value="${c.bitrate_kbps}"></label>
    <label data-show="rtsp" class="chk"><input type="checkbox" data-k="control.enabled" ${c.control?.enabled ? "checked" : ""}> Керування камерою (день/ніч, підсвітка)</label>
    <label data-show="rtsp" class="ov">Протокол<select data-k="control.protocol"><option value="auto">Автовизначення</option><option value="hikvision">Hikvision (ISAPI)</option><option value="dahua">Dahua / IMOU / Amcrest (CGI)</option><option value="reolink">Reolink</option><option value="onvif">ONVIF (інші виробники)</option></select></label>
    <label data-show="rtsp" class="ov">Порт HTTP/ONVIF<input data-k="control.port" type="number" value="${c.control?.port ?? 80}"></label>
    <label data-show="rtsp" class="ov">Логін<input data-k="control.user" value="${esc(c.control?.user || "")}" placeholder="як у RTSP URL"></label>
    <label data-show="rtsp" class="ov">Пароль<input data-k="control.password" type="password" value="${esc(c.control?.password || "")}" placeholder="як у RTSP URL"></label>
    <div class="row"><button class="ghost del">Видалити</button></div>
  </div><div>
    <div class="preview"><img class="snap hidden" alt=""><span class="pmsg">…</span></div>
    <div class="vinfo small muted"></div>
    <div class="vwarn small warnTxt"></div>
    <div class="row" style="margin-top:6px"><button class="ghost m-snap seg on">Кадри</button><button class="ghost m-live seg">Живе відео (WebRTC)</button></div>
    <div class="ctl hidden" style="margin-top:8px">
      <div class="row">День/ніч: <button class="ghost seg" data-dn="day">☀ День</button><button class="ghost seg" data-dn="night">☾ Ніч</button><button class="ghost seg" data-dn="auto">Авто</button></div>
      <div class="row" style="margin-top:4px">Підсвітка: <button class="ghost seg" data-ir="On">Увімк.</button><button class="ghost seg" data-ir="Off">Вимк.</button><button class="ghost seg" data-ir="Auto">Авто</button></div>
      <div class="ctlMsg small muted"></div>
    </div>
  </div></div>`;
  const q = (k) => d.querySelector(`[data-k="${k}"]`);
  q("type").value = c.type; q("encoder").value = c.encoder; q("control.protocol").value = c.control?.protocol || "auto";
  d.querySelector(".tpl").onchange = (e) => { if (e.target.value) { q("url").value = e.target.value; q("url").focus(); } };
  if (c.hint_vendor) {  // підставити шаблон за назвою виробника з ONVIF
    const v = c.hint_vendor.toLowerCase();
    const opt = [...d.querySelectorAll(".tpl option")].find((o) => o.value && v.split(" ").some((w) => w.length > 3 && o.textContent.toLowerCase().includes(w)));
    if (opt) { d.querySelector(".tpl").value = opt.value; q("url").value = opt.value; }
  }
  const upd = () => {
    d.querySelectorAll("[data-show]").forEach((el) => el.classList.toggle("hidden", !el.dataset.show.split(" ").includes(q("type").value)));
    if (!q("control.enabled").checked) d.querySelectorAll(".ov").forEach((el) => el.classList.add("hidden"));
  };
  q("type").onchange = upd; q("control.enabled").onchange = upd; upd();
  d.querySelectorAll("[data-dn]").forEach((b) => b.onclick = () => camControl(d, { daynight: b.dataset.dn }));
  d.querySelectorAll("[data-ir]").forEach((b) => b.onclick = () => camControl(d, { ir: b.dataset.ir }));
  d.querySelector(".del").onclick = () => d.remove();
  d.mode = "snap";
  const setMode = (m) => {
    d.mode = m;
    d.querySelector(".m-snap").classList.toggle("on", m === "snap");
    d.querySelector(".m-live").classList.toggle("on", m === "live");
    const box = d.querySelector(".preview");
    box.querySelector("iframe")?.remove();
    if (m === "live") {
      box.querySelector(".snap").classList.add("hidden");
      box.querySelector(".pmsg").textContent = "";
      const f = document.createElement("iframe");
      const wport = location.protocol === "https:" ? 8443 : cfg?.cameras.ports.webrtc || 8889;
      f.src = `${location.protocol}//${location.hostname}:${wport}/${encodeURIComponent(q("name").value)}/`;
      f.allow = "autoplay"; box.appendChild(f);
    }
  };
  d.querySelector(".m-snap").onclick = () => setMode("snap");
  d.querySelector(".m-live").onclick = () => setMode("live");
  d.collect = () => {
    const o = {};
    d.querySelectorAll("[data-k]").forEach((el) => {
      const v = el.type === "checkbox" ? el.checked : el.type === "number" ? +el.value : el.value;
      const [a, b] = el.dataset.k.split(".");
      if (b) (o[a] ??= {})[b] = v; else o[a] = v;
    });
    return o;
  };
  $("camList").appendChild(d);
}
$("camAdd").onclick = () => camCard();
const portsBody = () => ({ rtsp: +$("ptRtsp").value, webrtc: +$("ptWebrtc").value, webrtc_udp: +$("ptWebrtcUdp").value,
  srt: +$("ptSrt").value, api: +$("ptApi").value });
function showPorts(p) {
  $("ptRtsp").value = p.rtsp; $("ptWebrtc").value = p.webrtc; $("ptWebrtcUdp").value = p.webrtc_udp; $("ptSrt").value = p.srt; $("ptApi").value = p.api;
  document.querySelectorAll(".p-rtsp").forEach((e) => e.textContent = p.rtsp);
  document.querySelectorAll(".p-webrtc").forEach((e) => e.textContent = p.webrtc);
  document.querySelectorAll(".p-srt").forEach((e) => e.textContent = p.srt);
  document.querySelectorAll(".p-srt-row").forEach((e) => e.classList.toggle("hidden", !p.srt));
}
$("camSave").onclick = () => save("camOut", "/api/config/cameras", { cameras: [...$("camList").children].map((d) => d.collect()), ports: portsBody() })
  .then(async () => {
    cfg = await api("GET", "/api/config"); showPorts(cfg.cameras.ports); camStatus();
    [...$("camList").children].forEach((d) => d.ctlLoaded = false); controlCards();
  });

// ---------- керування камерою через ONVIF ----------
function showControl(d, r) {
  const msg = d.querySelector(".ctlMsg");
  if (!r.ok) { msg.className = "ctlMsg small bad"; msg.textContent = r.error; }
  else {
    msg.className = "ctlMsg small muted";
    const proto = { onvif: "ONVIF", hikvision: "Hikvision ISAPI", dahua: "Dahua CGI", reolink: "Reolink API" }[r.protocol] || r.protocol;
    msg.textContent = [r.vendor, r.model].filter(Boolean).join(" ") + ` · ${proto}`
      + (r.daynight_modes.length ? "" : " · день/ніч недоступно")
      + (r.ir_states.length ? (r.ir ? "" : " · стан підсвітки камера не повідомляє") : " · підсвітка недоступна")
      + (r.aux_commands.length ? ` · команди камери: ${r.aux_commands.join(", ")}` : "");
  }
  d.querySelectorAll("[data-dn]").forEach((b) => { b.disabled = !r.ok || !r.daynight_modes.includes(b.dataset.dn); b.classList.toggle("on", r.daynight === b.dataset.dn); });
  d.querySelectorAll("[data-ir]").forEach((b) => { b.disabled = !r.ok || !r.ir_states.includes(b.dataset.ir); b.classList.toggle("on", r.ir === b.dataset.ir); });
}
async function camControl(d, body) {
  const name = encodeURIComponent(d.collect().name), msg = d.querySelector(".ctlMsg");
  msg.className = "ctlMsg small muted"; msg.textContent = body ? "Надсилаю…" : "Зв'язуюся з камерою…";
  try { showControl(d, await api(body ? "POST" : "GET", `/api/cameras/${name}/control`, body)); }
  catch (e) { showControl(d, { ok: false, error: e.message }); }
}
function controlCards() {
  [...$("camList").children].forEach((d) => {
    const c = savedCam(d), box = d.querySelector(".ctl");
    const on = !!(c && c.type === "rtsp" && c.control?.enabled);
    box.classList.toggle("hidden", !on);
    if (on && !d.ctlLoaded) { d.ctlLoaded = true; camControl(d); }
  });
}
$("ckShow").onclick = () => { $("ckKey").type = $("ckKey").type === "password" ? "text" : "password"; };
$("ckNew").onclick = async () => {
  if (cfg.control_key && !confirm("Створити новий ключ? Старий у QGroundControl перестане діяти.")) return;
  const r = await api("POST", "/api/control-key"); cfg.control_key = r.control_key; $("ckKey").value = r.control_key; $("ckKey").type = "text";
};

// ---------- перегляд камер: кадри через порт веб-інтерфейсу + стан потоку ----------
const camsVisible = () => !$("tab-cameras").classList.contains("hidden") && !document.hidden;
const savedCam = (d) => {
  const o = d.collect();
  const c = (cfg?.cameras.cameras || []).find((x) => x.name === o.name);
  return c && c.enabled && c.type === o.type && (o.type !== "rtsp" || c.url === o.url) ? c : null;
};
let snapLoop = false;
async function runSnapshots() {
  if (snapLoop) return; snapLoop = true;
  try {
    while (camsVisible()) {
      for (const d of [...$("camList").children]) {
        if (!camsVisible()) break;
        if (d.mode !== "snap") continue;
        const img = d.querySelector(".snap"), msg = d.querySelector(".pmsg");
        if (!savedCam(d)) { img.classList.add("hidden"); msg.textContent = "Збережіть камеру, щоб побачити картинку"; continue; }
        try {
          const r = await fetch(`/api/cameras/${encodeURIComponent(d.collect().name)}/snapshot`, { credentials: "same-origin" });
          if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
          const url = URL.createObjectURL(await r.blob());
          if (img.src.startsWith("blob:")) URL.revokeObjectURL(img.src);
          img.src = url; img.classList.remove("hidden"); msg.textContent = "";
        } catch (e) { img.classList.add("hidden"); msg.textContent = e.message; }
      }
      await new Promise((r) => setTimeout(r, 700));
    }
  } finally { snapLoop = false; }
}
async function camStatus() {
  if (!camsVisible()) return;
  let res; try { res = await api("GET", "/api/cameras/status"); } catch { return; }
  const st = res.cameras;
  $("ptConflicts").textContent = res.conflicts.length ? "⚠ " + res.conflicts.join("\n⚠ ") + "\nMediaMTX не може працювати на зайнятому порту — змініть його тут і збережіть." : "";
  [...$("camList").children].forEach((d) => {
    const x = savedCam(d) ? st[d.collect().name] : null;
    const inf = d.querySelector(".vinfo"), w = d.querySelector(".vwarn");
    if (!x) { inf.textContent = ""; w.textContent = ""; return; }
    if (!x.available) { inf.innerHTML = `<span class="bad">✗ потоку немає</span>`; w.textContent = x.error || "Камера не віддає відео: перевірте живлення, мережу, RTSP URL і пароль."; return; }
    inf.innerHTML = `<span class="ok">✓ потік є</span> · ${esc(x.codec || "?")}${x.width ? ` ${x.width}×${x.height}` : ""} · ${x.audio ? "звук " + esc(x.audio) : "без звуку"} · глядачів: ${x.readers ?? 0}`;
    w.textContent = x.codec === "H265"
      ? "Камера віддає H.265. «Кадри» і QGroundControl/VLC його показують, а «Живе відео» в браузері зазвичай ні. Для живого відео в браузері перемкніть камеру на H.264 (її веб-інтерфейс → Відео → Кодування) або візьміть другий потік."
      : "";
  });
}
setInterval(camStatus, 3000);
document.querySelector('#tabs [data-tab="cameras"]').addEventListener("click", () => { camStatus(); runSnapshots(); controlCards(); });
document.addEventListener("visibilitychange", () => { if (camsVisible()) runSnapshots(); });

// ---------- Звук ----------
async function loadAudio() {
  let st; try { st = await api("GET", "/api/audio"); } catch { return; }
  const a = cfg.audio, sel = $("auCard");
  const opts = st.cards.map((c) => `<option value="${esc(c.id)}">${esc(c.id)} — ${esc(c.name)}${c.usb ? " (USB)" : ""}</option>`);
  if (a.card && !st.cards.some((c) => c.id === a.card)) opts.unshift(`<option value="${esc(a.card)}">${esc(a.card)} — не підключена!</option>`);
  sel.innerHTML = opts.join("") || `<option value="">звукових карт не знайдено</option>`;
  sel.value = a.card || (st.cards.find((c) => c.usb) || st.cards[0] || {}).id || "";
  const mics = st.cards.filter((c) => c.capture).map((c) => `<option value="${esc(c.id)}">${esc(c.id)} — ${esc(c.name)}${c.usb ? " (USB)" : ""}</option>`);
  if (a.mic_card && !st.cards.some((c) => c.id === a.mic_card && c.capture)) mics.unshift(`<option value="${esc(a.mic_card)}">${esc(a.mic_card)} — не підключена!</option>`);
  $("auMic").innerHTML = `<option value="">— не використовувати —</option>` + mics.join("");
  $("auMic").value = a.mic_card || "";
  $("auGain").value = a.mic_gain ?? 100; $("auGainTxt").textContent = $("auGain").value;
  $("auOn").checked = a.enabled; $("auTs").checked = a.talk_from_tailnet; $("auLan").checked = a.talk_from_lan;
  $("auVol").value = st.volume_now ?? a.volume; $("auVolTxt").textContent = $("auVol").value;
  $("auProblem").textContent = a.enabled ? (st.problem || "") : "";
  const host = (location.hostname.match(/^[\d.]+$/) ? location.hostname : "<Tailscale-IP Pi>"), port = cfg.cameras.ports.rtsp;
  $("auCmd").textContent =
    `ffmpeg -f dshow -i audio="Мікрофон (Realtek Audio)" -ac 1 -c:a libopus -b:a 32k -application voip ^\n  -f rtsp -rtsp_transport tcp rtsp://${host}:${port}/${st.talk_path}\n\n` +
    `Linux:  ffmpeg -f pulse -i default -ac 1 -c:a libopus -b:a 32k -f rtsp -rtsp_transport tcp rtsp://${host}:${port}/${st.talk_path}\n` +
    `OBS: Налаштування → Трансляція → Сервіс «WHIP», сервер http://${host}:${cfg.cameras.ports.webrtc}/${st.talk_path}/whip` +
    (cfg.cameras.ports.srt ? `\nSRT (краще для поганого LTE): ... -f mpegts "srt://${host}:${cfg.cameras.ports.srt}?streamid=publish:${st.talk_path}&latency=200000"` : "");
  $("ptHttps").classList.toggle("hidden", window.isSecureContext);
  $("ptt").disabled = !window.isSecureContext || !navigator.mediaDevices;
  renderListen();
}
$("auVol").oninput = () => $("auVolTxt").textContent = $("auVol").value;
$("auGain").oninput = () => $("auGainTxt").textContent = $("auGain").value;
$("auSave").onclick = () => save("auOut", "/api/config/audio", { enabled: $("auOn").checked, card: $("auCard").value,
  volume: +$("auVol").value, mic_card: $("auMic").value, mic_gain: +$("auGain").value,
  talk_from_tailnet: $("auTs").checked, talk_from_lan: $("auLan").checked })
  .then(async () => { cfg = await api("GET", "/api/config"); loadAudio(); });
$("auTest").onclick = async () => {
  const out = $("auOut"); out.classList.remove("hidden"); out.className = "log small"; out.textContent = "Грає тестовий сигнал…";
  try { const r = await api("POST", "/api/audio/test"); out.textContent = (r.ok ? "✓ " : "✗ ") + (r.output || "Чути два тони?"); out.classList.add(r.ok ? "ok" : "bad"); }
  catch (e) { out.textContent = "✗ " + e.message; out.classList.add("bad"); }
};
let camAudio = {};
async function renderListen() {
  try { camAudio = (await api("GET", "/api/cameras/status")).cameras; } catch {}
  const cams = cfg.cameras.cameras.filter((c) => c.enabled);
  const box = $("auCams");
  if (box.querySelector("audio")) return;  // не перемальовувати, поки щось грає
  const micRow = cfg.audio.enabled && cfg.audio.mic_card
    ? `<div class="aurow"><b>Мікрофон Pi</b> <span class="small ok">USB-карта ${esc(cfg.audio.mic_card)}</span>
      <button class="ghost" data-listen="mic">▶ Слухати</button></div>` : "";
  box.innerHTML = micRow + cams.map((c) => {
    const x = camAudio[c.name] || {};
    const info = !x.available ? `<span class="bad">потоку немає</span>` : x.audio ? `<span class="ok">звук: ${esc(x.audio)}</span>`
      : `<span class="warnTxt">у потоці немає звуку — увімкніть аудіо в налаштуваннях камери</span>`;
    return `<div class="aurow"><b>${esc(c.name)}</b> <span class="small">${info}</span>
      <button class="ghost" data-listen="${esc(c.name)}" ${x.audio ? "" : "disabled"}>▶ Слухати</button></div>`;
  }).join("") || (micRow ? "" : `<p class="muted">Камер не додано.</p>`);
  box.querySelectorAll("[data-listen]").forEach((b) => b.onclick = () => {
    const name = b.dataset.listen, row = b.parentElement, old = row.querySelector("audio");
    if (old) { old.stopListen(); b.textContent = "▶ Слухати"; return; }
    const au = document.createElement("audio");
    au.dataset.cam = name; au.controls = true;
    row.appendChild(au); b.textContent = "⏹ Стоп";
    listen(au, `/api/audio/listen/${encodeURIComponent(name)}?t=${Date.now()}`, () => { b.textContent = "▶ Слухати"; });
  });
}
// MP3-потік через MediaSource: звук із затримкою < 1 с (звичайний <audio src> чекає ~5 с буфера і відстає)
function listen(au, url, onEnd) {
  const ac = new AbortController();
  let stopped = false;
  au.stopListen = () => { if (stopped) return; stopped = true; ac.abort(); au.pause(); au.removeAttribute("src"); au.load(); au.remove(); onEnd(); };
  au.onerror = () => au.stopListen();
  if (!(window.MediaSource && MediaSource.isTypeSupported("audio/mpeg"))) { au.src = url; au.play().catch(() => {}); return; }
  const ms = new MediaSource();
  au.src = URL.createObjectURL(ms);
  ms.addEventListener("sourceopen", async () => {
    URL.revokeObjectURL(au.src);
    const sb = ms.addSourceBuffer("audio/mpeg"); sb.mode = "sequence";
    const queue = [];
    const pump = () => {
      if (sb.updating || stopped) return;
      const end = sb.buffered.length ? sb.buffered.end(sb.buffered.length - 1) : 0;
      if (end - au.currentTime > 1.2) au.currentTime = end - 0.3;       // наздогнати живий звук
      else if (end > 40 && sb.buffered.start(0) < end - 30) { sb.remove(0, end - 20); return; }  // не копити пам'ять
      if (queue.length) sb.appendBuffer(queue.length > 1 ? concat(queue.splice(0)) : queue.shift());
    };
    sb.addEventListener("updateend", () => { pump(); if (au.paused && sb.buffered.length) au.play().catch(() => {}); });
    try {
      const r = await fetch(url, { signal: ac.signal, credentials: "same-origin" });
      if (!r.ok) throw new Error();
      const rd = r.body.getReader();
      for (;;) { const { value, done } = await rd.read(); if (done) break; queue.push(value); pump(); }
    } catch {}
    au.stopListen();
  }, { once: true });
}
const concat = (arr) => { const out = new Uint8Array(arr.reduce((n, a) => n + a.length, 0)); let o = 0; for (const a of arr) { out.set(a, o); o += a.length; } return out; };
document.querySelector('#tabs [data-tab="audio"]').addEventListener("click", loadAudio);

// натисни-і-говори: мікрофон браузера → WebSocket → Pi → потік talk → USB-карта
let talk = null;
const pttMsg = (t, cls = "muted") => { $("pttMsg").textContent = t; $("pttMsg").className = "small " + cls; };
async function talkStart() {
  if (talk) return;
  talk = { stopping: false };
  const me = talk;
  $("ptt").classList.add("on"); pttMsg("Підключення…");
  try {
    me.stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 } });
    if (me.stopping) throw new Error("");
    const webm = window.MediaRecorder && MediaRecorder.isTypeSupported("audio/webm;codecs=opus");
    me.ctx = new AudioContext();
    const src = me.ctx.createMediaStreamSource(me.stream);
    const an = me.ctx.createAnalyser(); an.fftSize = 512; src.connect(an);
    const buf = new Uint8Array(an.fftSize);
    me.meter = setInterval(() => { an.getByteTimeDomainData(buf); let m = 0; for (const v of buf) m = Math.max(m, Math.abs(v - 128));
      $("pttLevel").style.width = Math.min(100, m / 1.28 * 1.5) + "%"; }, 80);
    me.ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/api/audio/talk`);
    me.ws.binaryType = "arraybuffer";
    await new Promise((ok, bad) => { me.ws.onopen = ok; me.ws.onerror = () => bad(new Error("Немає з'єднання з Pi")); me.ws.onclose = (e) => bad(new Error(e.code === 4401 ? "Сеанс завершено — увійдіть знову" : "З'єднання закрито")); });
    const rate = 16000;
    me.ws.send(JSON.stringify({ format: webm ? "webm" : "pcm", rate: webm ? 48000 : rate }));
    await new Promise((ok, bad) => { me.ws.onmessage = (e) => { const m = JSON.parse(e.data); m.ok ? ok() : bad(new Error(m.error || "Pi відмовив")); }; me.ws.onclose = () => bad(new Error("З'єднання закрито")); });
    me.ws.onmessage = (e) => { const m = JSON.parse(e.data); if (m.done) pttMsg(m.error ? "✗ " + m.error : `Передано ${bytes(m.bytes)}`, m.error ? "bad" : "muted"); };
    me.ws.onclose = () => { if (!me.stopping) { pttMsg("З'єднання з Pi втрачено", "bad"); talkStop(); } };
    if (me.stopping) throw new Error("");
    if (webm) {
      me.rec = new MediaRecorder(me.stream, { mimeType: "audio/webm;codecs=opus", audioBitsPerSecond: 32000 });
      me.rec.ondataavailable = (e) => { if (e.data.size && me.ws.readyState === 1) e.data.arrayBuffer().then((b) => me.ws.send(b)); };
      me.rec.onstop = () => setTimeout(() => me.ws.readyState === 1 && me.ws.send("stop"), 150);
      me.rec.start(100);
    } else {  // Safari: сирий PCM 16 біт
      const proc = me.ctx.createScriptProcessor(4096, 1, 1), ratio = me.ctx.sampleRate / rate;
      src.connect(proc); proc.connect(me.ctx.destination);
      proc.onaudioprocess = (e) => {
        const inp = e.inputBuffer.getChannelData(0), n = Math.floor(inp.length / ratio), out = new Int16Array(n);
        for (let i = 0; i < n; i++) out[i] = Math.max(-1, Math.min(1, inp[Math.floor(i * ratio)])) * 0x7fff;
        if (me.ws.readyState === 1) me.ws.send(out.buffer);
      };
      me.proc = proc;
    }
    pttMsg("🔴 Говоріть — вас чути з динаміків Pi", "ok");
  } catch (e) {
    if (e.message) pttMsg(e.name === "NotAllowedError" ? "Браузер не дав доступу до мікрофона" : e.message, "bad");
    talkStop(true);
  }
}
function talkStop(failed) {
  const me = talk; if (!me) return;
  me.stopping = true; talk = null;
  $("ptt").classList.remove("on"); $("pttLevel").style.width = "0";
  clearInterval(me.meter);
  if (me.rec && me.rec.state !== "inactive") me.rec.stop();
  else if (me.ws && me.ws.readyState === 1) me.ws.send("stop");
  me.proc?.disconnect();
  me.stream?.getTracks().forEach((t) => t.stop());
  me.ctx?.close();
  if (!failed) pttMsg("Зупинено");
}
{
  const b = $("ptt");
  const down = (e) => { e.preventDefault(); if ($("pttLatch").checked) { talk ? talkStop() : talkStart(); } else talkStart(); };
  const up = () => { if (!$("pttLatch").checked) talkStop(); };
  b.addEventListener("pointerdown", down);
  b.addEventListener("pointerup", up); b.addEventListener("pointerleave", up); b.addEventListener("pointercancel", up);
  window.addEventListener("blur", up);
}

// ---------- Мережа: LAN-аліаси ----------
const kindTxt = { ethernet: "Ethernet", wifi: "Wi-Fi", lte: "LTE-модем", "usb-net": "USB-мережа (модем/телефон)", tailscale: "Tailscale" };
let ifCache = [];
async function loadInterfaces() {
  ifCache = await api("GET", "/api/network/interfaces");
  const aliasIps = new Set((cfg?.network.aliases || []).map((a) => `${a.interface}|${a.address}`));
  $("ifRows").innerHTML = ifCache.map((i) => `<tr><td><b>${esc(i.name)}</b></td><td>${esc(kindTxt[i.kind] || i.kind)}</td>
    <td class="${i.state === "UP" || i.state === "UNKNOWN" ? "ok" : "muted"}">${esc(i.state)}</td>
    <td>${i.ipv4.map((a) => aliasIps.has(`${i.name}|${a}`) ? `${esc(a)} <span class="muted small">alias</span>` : esc(a)).join("<br>") || "—"}</td>
    <td>${i.uplink ? '<span class="ok">інтернет</span>' : ""}</td></tr>`).join("");
  document.querySelectorAll("#alRows .ai").forEach(fillIfSelect);
}
function fillIfSelect(sel) {
  const cur = sel.value || sel.dataset.v || "eth0";
  const opts = ifCache.filter((i) => !["tailscale", "lte"].includes(i.kind));
  if (!opts.some((i) => i.name === cur)) opts.push({ name: cur, kind: "?" });
  sel.innerHTML = opts.map((i) => `<option value="${esc(i.name)}">${esc(i.name)}</option>`).join("");
  sel.value = cur;
}
function alRow(a = { interface: "eth0", address: "", label: "", advertise: true }) {
  const tr = document.createElement("tr");
  tr.innerHTML = `<td><select class="ai" data-v="${esc(a.interface)}" style="width:90px"></select></td>
    <td><input class="aa" value="${esc(a.address)}" placeholder="192.168.144.200/24"></td>
    <td><input class="al" value="${esc(a.label)}" placeholder="напр. SIYI камери"></td>
    <td><input type="checkbox" class="at" ${a.advertise ? "checked" : ""}></td>
    <td class="as small muted">новий</td><td><button class="ghost del">✕</button></td>`;
  fillIfSelect(tr.querySelector(".ai"));
  tr.querySelector(".del").onclick = () => { tr.remove(); alEmpty(); };
  $("alRows").appendChild(tr); alEmpty();
  return tr;
}
const alEmpty = () => $("alEmpty").classList.toggle("hidden", $("alRows").children.length > 0);
$("alAdd").onclick = () => alRow().querySelector(".aa").focus();
$("alPreset").onchange = (e) => {
  if (!e.target.value) return;
  const [address, label] = e.target.value.split("|");
  alRow({ interface: "eth0", address, label, advertise: true });
  e.target.value = "";
};
function alStatus(list) {  // стан із /api/status → у таблицю
  [...$("alRows").children].forEach((tr) => {
    const x = list.find((a) => a.interface === tr.querySelector(".ai").value && a.address === tr.querySelector(".aa").value.trim());
    const td = tr.querySelector(".as");
    if (!x) { td.textContent = "не збережено"; td.className = "as small warn"; return; }
    td.textContent = (x.active ? "активна" : x.link !== "UP" ? "порт не підключено" : "не застосована") +
      (x.advertise ? (x.tailscale_route === "approved" ? ", НС бачить" : ", чекає схвалення") : "");
    td.className = "as small " + (!x.active ? "bad" : x.advertise && x.tailscale_route !== "approved" ? "warn" : "ok");
  });
}
$("alSave").onclick = () => save("alOut", "/api/config/network", {
  aliases: [...$("alRows").children].map((tr) => ({ interface: tr.querySelector(".ai").value, address: tr.querySelector(".aa").value.trim(),
    label: tr.querySelector(".al").value.trim(), advertise: tr.querySelector(".at").checked })),
}).then(async () => { cfg = await api("GET", "/api/config"); loadInterfaces(); refresh(); });
$("devScan").onclick = async () => {
  $("devScan").disabled = true; $("devState").textContent = "Пошук…";
  try {
    const devs = await api("GET", "/api/network/devices?deep=true");
    $("devState").textContent = devs.length ? `Знайдено пристроїв: ${devs.length}` : (cfg.network.aliases.length ? "Пристроїв не знайдено" : "Спершу додайте й збережіть адреси для підмереж камер");
    renderDevices(devs);
  } catch (e) { $("devState").textContent = e.message; } finally { $("devScan").disabled = false; }
};
function renderDevices(devs) {
  $("devRows").innerHTML = devs.map((d, i) => {
    const title = [d.name, d.model].filter(Boolean).join(" ") || "невідомий пристрій";
    const rtsp = (d.ports || []).find((p) => p.startsWith("RTSP"));
    return `<tr><td><b>${esc(d.ip)}</b><div class="small ${d.online === false ? "muted" : "ok"}">${d.online === false ? "не відповідає" : "онлайн"}</div></td>
      <td>${esc(title)}${d.onvif ? ' <span class="tag ok">ONVIF</span>' : ""}</td>
      <td class="small">${esc(d.mac || "—")}</td><td class="small">${esc((d.ports || []).join(", ") || "—")}</td>
      <td class="small">${esc(d.subnet)}${d.subnet_label ? `<div class="muted">${esc(d.subnet_label)}</div>` : ""}</td>
      <td class="row">${rtsp || d.onvif ? `<button class="ghost" data-cam="${i}">Додати камеру</button>` : ""}
        ${(d.ports || []).some((p) => p.startsWith("HTTP")) ? `<a class="ghost btnlink" href="http://${esc(d.ip)}/" target="_blank" rel="noopener">Веб</a>` : ""}</td></tr>`;
  }).join("") || `<tr><td colspan="6" class="muted">—</td></tr>`;
  $("devRows").querySelectorAll("[data-cam]").forEach((b) => b.onclick = () => {
    const d = devs[+b.dataset.cam];
    const port = (d.ports || []).find((p) => p.startsWith("RTSP"))?.split(":")[1] || "554";
    document.querySelector('#tabs [data-tab="cameras"]').click();
    camCard({ name: nextName("cam", '#camList [data-k="name"]'), enabled: true, type: "rtsp", url: `rtsp://${d.ip}:${port}/`,
      width: 1280, height: 720, fps: 30, bitrate_kbps: 2000, csi_id: 0, device: "/dev/video0", encoder: "h264_v4l2m2m",
      hint_ip: d.ip, hint_port: port, hint_vendor: `${d.name || ""} ${d.model || ""}`,
      control: { enabled: !!d.onvif, protocol: "auto", port: +((d.onvif_url || "").match(/^https?:\/\/[^/:]+:(\d+)/) || [0, 80])[1], user: "", password: "" } });
    $("camOut").classList.remove("hidden"); $("camOut").className = "log small warn";
    $("camOut").textContent = "Камеру додано. Перевірте RTSP URL (є шаблони для популярних виробників), впишіть пароль і натисніть «Зберегти».";
  });
}
document.querySelector('#tabs [data-tab="net"]').addEventListener("click", () => loadInterfaces().catch(() => {}));

// ---------- Tailscale ----------
let tsBusy = false;
async function loadTailscale() {
  if (tsBusy) return; tsBusy = true;
  try {
    const t = await api("GET", "/api/tailscale");
    const ok = t.state === "Running";
    dl($("tsInfo"), t.installed === false ? [["Стан", "tailscale не встановлено (запустіть install.sh)", "bad"]] : [
      ["Стан", ok ? "підключено" : t.state === "NeedsLogin" ? "потрібен вхід" : t.state, ok ? "ok" : "bad"],
      ["IP Pi", (t.ips || []).join(", ")], ["Ім'я", t.dns || t.hostname], ["Версія", t.version]]);
    $("tsHttps").checked = !!t.https;
    const dns = (t.dns || "").replace(/\.$/, "");
    $("tsHttpsLink").innerHTML = t.https && dns ? `Захищена адреса: <a href="https://${esc(dns)}/" target="_blank" rel="noopener">https://${esc(dns)}/</a>`
      : "Вимагає HTTPS Certificates у admin console Tailscale (DNS → HTTPS Certificates).";
    $("tsHealth").textContent = (t.health || []).join("\n");
    $("tsLoginBox").classList.toggle("hidden", ok || t.installed === false);
    if (t.auth_url) $("tsAuthUrl").innerHTML = `Відкрийте посилання і підтвердіть вхід: <a href="${esc(t.auth_url)}" target="_blank" rel="noopener">${esc(t.auth_url)}</a>`;
    $("tsPeersTbl").innerHTML = (t.peers || []).map((p) => {
      const [txt, cls] = pathTxt(p);
      return `<tr><td>${esc(p.hostname)} <span class="muted small">${esc(p.os)}</span></td><td>${esc(p.ip)}</td>
        <td class="${p.online ? "ok" : "muted"}">${p.online ? "онлайн" : "офлайн" + (p.last_seen_s != null ? ", " + dur(p.last_seen_s) + " тому" : "")}</td>
        <td class="${cls}">${p.online ? txt : "—"}${p.path === "direct" ? `<div class="muted small">${esc(p.cur_addr)}</div>` : ""}</td>
        <td>${p.rx || p.tx ? bytes(p.rx) + " / " + bytes(p.tx) : "—"}</td>
        <td>${p.online && p.ip ? `<button class="ghost" data-ping="${esc(p.ip)}">Ping</button>` : ""}</td></tr>`;
    }).join("") || `<tr><td colspan="6" class="muted">немає пристроїв</td></tr>`;
    $("tsPeersTbl").querySelectorAll("[data-ping]").forEach((b) => b.onclick = async () => {
      $("tsPingOut").classList.remove("hidden"); $("tsPingOut").textContent = "ping " + b.dataset.ping + "…";
      const r = await api("POST", `/api/tailscale/ping/${b.dataset.ping}`); $("tsPingOut").textContent = r.output;
    });
    $("tsPeers").innerHTML = (t.peers || []).filter((p) => p.ip).map((p) => `<option value="${esc(p.ip)}">${esc(p.hostname)}</option>`).join("");
  } catch {} finally { tsBusy = false; }
}
document.querySelector('#tabs [data-tab="vpn"]').addEventListener("click", loadTailscale);
$("tsLogin").onclick = async () => {
  $("tsAuthUrl").textContent = "Зачекайте…";
  try {
    const r = await api("POST", "/api/tailscale/login", { auth_key: $("tsKey").value.trim() });
    $("tsKey").value = "";
    if (r.output.startsWith("https://")) $("tsAuthUrl").innerHTML = `Відкрийте посилання і підтвердіть вхід: <a href="${esc(r.output)}" target="_blank" rel="noopener">${esc(r.output)}</a>`;
    else $("tsAuthUrl").textContent = r.output;
    loadTailscale();
  } catch (e) { $("tsAuthUrl").textContent = e.message; }
};
$("tsSave").onclick = () => save("tsOut", "/api/config/tailscale", { hostname: $("tsHost").value.trim(), ssh: $("tsSsh").checked,
  accept_dns: $("tsDns").checked, https: $("tsHttps").checked }).then(loadTailscale);
$("tsLogout").onclick = async () => {
  if (!confirm("Вийти з Tailscale? Якщо ви зайшли через Tailscale, зв'язок із Pi зникне, і повернути його можна буде лише з локальної мережі.")) return;
  const r = await api("POST", "/api/tailscale/logout"); $("tsOut").classList.remove("hidden"); $("tsOut").textContent = r.output || "Готово"; loadTailscale();
};

// ---------- Система ----------
$("lgLoad").onclick = async () => { $("lgOut").textContent = (await api("GET", `/api/services/${$("lgSvc").value}/logs`)).logs; };
$("lgRestart").onclick = async () => { const r = await api("POST", `/api/services/${$("lgSvc").value}/restart`); $("lgOut").textContent = r.output || (r.ok ? "Перезапущено" : "Помилка"); };
$("pwSave").onclick = async () => {
  try { await api("POST", "/api/password", { old_password: $("pwOld").value, new_password: $("pwNew").value }); alert("Пароль змінено. Увійдіть знову."); showLogin(); }
  catch (e) { $("pwOut").textContent = e.message; $("pwOut").className = "err"; }
};
$("reboot").onclick = async () => { if (confirm("Перезавантажити Raspberry Pi? Зв'язок зникне приблизно на хвилину.")) await api("POST", "/api/system/reboot"); };

// ---------- Wi-Fi ----------
const bars = (s) => s == null ? "—" : `${s}% ${s >= 70 ? "▂▄▆█" : s >= 50 ? "▂▄▆_" : s >= 30 ? "▂▄__" : "▂___"}`;
let wfWatch = false;
async function loadWifi() {
  let w; try { w = await api("GET", "/api/wifi"); } catch { return; }
  const a = w.active;
  dl($("wfNow"), w.iface ? [
    ["Адаптер", w.iface],
    ["Wi-Fi", w.radio === false ? "вимкнено" : a ? `«${a.ssid}»` : "не підключено", a ? "ok" : "warn"],
    ...(a ? [["Сигнал", bars(a.signal), a.signal != null && a.signal < 35 ? "warn" : ""], ["IP", a.ip]] : []),
  ] : [["Адаптер", "Wi-Fi не знайдено", "bad"]]);
  $("wfWarn").innerHTML = w.radio === false ? `Wi-Fi вимкнено. <button class="ghost" id="wfOn">Увімкнути Wi-Fi</button>` : "";
  if (w.radio === false) $("wfOn").onclick = () => api("POST", "/api/wifi-radio", { on: true }).then(loadWifi);
  const rows = [...w.saved].sort((x, y) => y.priority - x.priority);
  $("wfSaved").innerHTML = rows.length ? rows.map((s) => `<tr data-u="${esc(s.uuid)}"><td>${esc(s.ssid)}${s.name !== s.ssid ? ` <span class="muted small">(${esc(s.name)})</span>` : ""}</td>
    <td><input type="number" class="prio" value="${s.priority}" min="-999" max="999" style="width:80px"></td>
    <td class="${s.active ? "ok" : "muted"}">${s.active ? "підключено" : s.autoconnect ? "" : "без автопідключення"}</td>
    <td class="row"><button class="ghost con" ${s.active || w.job.busy ? "disabled" : ""}>Підключити</button><button class="ghost del">Видалити</button></td></tr>`).join("")
    : `<tr><td colspan="4" class="muted">Немає збережених мереж</td></tr>`;
  $("wfSaved").querySelectorAll("tr[data-u]").forEach((tr) => {
    const u = tr.dataset.u, s = w.saved.find((x) => x.uuid === u);
    tr.querySelector(".prio").onchange = (e) => api("PUT", `/api/wifi/${u}`, { priority: +e.target.value }).then(loadWifi).catch((er) => alert(er.message));
    tr.querySelector(".con").onclick = () => api("POST", `/api/wifi/${u}/connect`).then(() => wifiPoll()).catch((er) => alert(er.message));
    tr.querySelector(".del").onclick = () => {
      if (!confirm(s.active ? `«${s.ssid}» зараз підключена. Видалити? Якщо інших мереж немає, Pi залишиться без Wi-Fi.` : `Видалити мережу «${s.ssid}»?`)) return;
      api("DELETE", `/api/wifi/${u}`).then(loadWifi).catch((er) => alert(er.message));
    };
  });
  const j = w.job;
  if (j.busy || wfWatch && j.text) {
    const out = $("wfOut"); out.classList.remove("hidden");
    out.className = "log small " + (j.busy ? "" : j.ok ? "ok" : "bad"); out.textContent = (j.busy ? "⏳ " : j.ok ? "✓ " : "✗ ") + j.text;
  }
  return w;
}
async function wifiPoll() {
  wfWatch = true;
  await new Promise((r) => setTimeout(r, 500));
  for (let i = 0; i < 80; i++) {   // зв'язок може зникнути на час перемикання — просто чекаємо
    const w = await loadWifi().catch(() => null);
    if (w && !w.job.busy) break;
    await new Promise((r) => setTimeout(r, 1500));
  }
  wfWatch = false;
}
$("wfScan").onclick = async () => {
  const b = $("wfScan"), box = $("wfScanBox"); b.disabled = true; b.textContent = "Шукаю…";
  try {
    const r = await api("POST", "/api/wifi/scan"); box.classList.remove("hidden");
    box.innerHTML = r.networks.length ? `<table class="tbl"><tr><th>Мережа</th><th>Сигнал</th><th>Захист</th><th>Канал</th><th></th></tr>` +
      r.networks.map((n) => `<tr><td>${esc(n.ssid)}</td><td>${bars(n.signal)}</td><td>${esc(n.security || "відкрита")}</td><td>${n.chan}</td>
        <td><button class="ghost" data-s="${esc(n.ssid)}">Вибрати</button></td></tr>`).join("") + "</table>"
      : `<p class="muted">Мереж не знайдено</p>`;
    box.querySelectorAll("button[data-s]").forEach((x) => x.onclick = () => { $("wfSsid").value = x.dataset.s; $("wfPw").focus(); });
  } catch (e) { box.classList.remove("hidden"); box.innerHTML = `<p class="err">${esc(e.message)}</p>`; }
  b.disabled = false; b.textContent = "Шукати";
};
$("wfAdd").onclick = async () => {
  const out = $("wfOut"); out.classList.remove("hidden"); out.className = "log small"; out.textContent = "Збереження…";
  try {
    const r = await api("POST", "/api/wifi", { ssid: $("wfSsid").value.trim(), password: $("wfPw").value, priority: +$("wfPrio").value,
      hidden: $("wfHidden").checked, connect: $("wfNowChk").checked });
    out.textContent = (r.ok ? "✓ " : "✗ ") + r.output; out.classList.add(r.ok ? "ok" : "bad");
    if (r.ok) { $("wfPw").value = ""; if ($("wfNowChk").checked) wifiPoll(); else loadWifi(); }
  } catch (e) { out.textContent = "✗ " + e.message; out.classList.add("bad"); }
};
document.querySelector('#tabs [data-tab="net"]').addEventListener("click", () => loadWifi());

// ---------- BMS ----------
const bmsRows = (b) => {
  const d = b.data, r = [];
  if (!d) return [["Дані", "немає", "muted"]];
  r.push(["Напруга", `${d.voltage.toFixed(2)} В`, b.fresh ? "" : "warn"],
    ["Струм", `${d.current.toFixed(1)} А ${d.current > 0.05 ? "(розряд)" : d.current < -0.05 ? "(заряд)" : ""}`],
    ["Потужність", `${Math.round(d.power)} Вт`], ["Заряд (SOC)", `${d.soc}%`, d.soc < 20 ? "bad" : d.soc < 35 ? "warn" : "ok"],
    ["Ємність", `${d.remain_ah.toFixed(1)} / ${d.nominal_ah.toFixed(1)} А·год`]);
  if (d.cells.length) r.push(["Банки", `${d.cells.length}S · ${d.cell_min}–${d.cell_max} мВ (Δ ${d.cell_max - d.cell_min})`, d.cell_max - d.cell_min > 100 ? "warn" : ""]);
  return r;
};
async function loadBms() {
  const b = cfg.bms;
  $("bmOn").checked = b.enabled; $("bmProto").value = b.proto; $("bmMac").value = b.mac; $("bmInv").checked = b.invert_current;
  $("bmStale").value = b.stale_s; $("bmMav").checked = b.mav_enabled; $("bmSys").value = b.sysid; $("bmComp").value = b.compid;
  $("bmId").value = b.battery_id; $("bmRate").value = b.rate_hz; $("bmCells").checked = b.send_cells;
  bmsTick();
}
async function bmsTick() {
  if ($("tab-bms").classList.contains("hidden")) return;
  let b; try { b = await api("GET", "/api/bms"); } catch { return; }
  const okState = b.state === "connected" && b.fresh;
  dl($("bmState"), [
    ["Підключення", b.state_text, okState ? "ok" : b.state === "off" ? "muted" : b.state === "connected" ? "warn" : "bad"],
    ["Протокол", b.proto || null], ["Модель", b.data ? [b.data.name, b.data.model].filter(Boolean).join(" · ") || null : null],
    ["Оновлено", b.age_s != null ? `${b.age_s} с тому` : null, b.fresh ? "" : "warn"],
    ["Кадри (добрі / биті)", `${b.frames_ok} / ${b.frames_bad}`, b.frames_bad > b.frames_ok ? "warn" : ""],
    ["MAVLink", b.telemetry_port == null ? "вихід телеметрії вимкнено" : b.mav_sysid ? `SYSID ${b.mav_sysid} · надіслано ${b.mav_sent}` : "чекаю heartbeat політника",
      b.telemetry_port == null || !b.mav_sysid ? "warn" : "ok"],
    ["Помилка", b.error || null, b.error ? "bad" : ""]]);
  const d = b.data;
  dl($("bmData"), d ? [...bmsRows(b),
    ["Температури", [...d.temps.map((t) => `${t.toFixed(1)}`), d.mos_temp != null ? `MOS ${d.mos_temp.toFixed(1)}` : ""].filter(Boolean).join(" · ") + " °C"],
    ["Цикли", d.cycles], ["Заряд / розряд", `${d.chg ? "увімк." : "ВИМК."} / ${d.dis ? "увімк." : "ВИМК."}`, d.chg && d.dis ? "ok" : "bad"],
    ["Балансування", d.bal ? "йде" : "ні"]] : [["Дані", "немає", "muted"]]);
  $("bmCellsBox").innerHTML = d && d.cells.length ? d.cells.map((mv, i) =>
    `<div class="${mv === d.cell_min && d.cell_max - d.cell_min > 5 ? "lo" : mv === d.cell_max && d.cell_max - d.cell_min > 5 ? "hi" : ""}"><b>${i + 1}</b>${(mv / 1000).toFixed(3)}</div>`).join("") : "немає даних";
  $("bmWarn").textContent = b.telemetry_port == null ? "Вихід телеметрії для веб-інтерфейсу вимкнено — у MAVLink дані не потраплять." : "";
  $("bmScan").disabled = b.scan_busy; $("bmScan").textContent = b.scan_busy ? "Шукаю…" : "Шукати";
  if (bmsScanWait && !b.scan_busy) { bmsScanWait = false; renderBmsScan(b.scan); }
}
let bmsScanWait = false, bmsShowAll = false;
function renderBmsScan(list) {
  const box = $("bmScanBox"); box.classList.remove("hidden");
  const all = [...list].sort((a, b) => (b.kind ? 1 : 0) - (a.kind ? 1 : 0) || b.rssi - a.rssi);
  const rows = bmsShowAll ? all : all.filter((x) => x.kind || x.name), hidden = all.length - rows.length;
  const more = hidden ? `<p class="muted small">Ще ${hidden} пристр. без імені (не BMS). <a href="#" id="bmAll">Показати</a></p>` : "";
  box.innerHTML = (rows.length ? `<table class="tbl"><tr><th>Пристрій</th><th>MAC</th><th>Сигнал</th><th>Тип</th><th></th></tr>` +
    rows.map((x) => `<tr><td>${esc(x.name || "—")}</td><td><code>${esc(x.mac)}</code></td><td>${esc(x.rssi)} дБм</td>
      <td class="${x.kind ? "ok" : "muted"}">${esc(x.kind || "?")}</td><td><button class="ghost" data-mac="${esc(x.mac)}" data-kind="${esc(x.kind)}">Вибрати</button></td></tr>`).join("") + "</table>"
    : `<p class="muted">${all.length ? "BMS не знайдено." : "Нічого не знайдено."} Увімкніть BMS (у JK — коротко натиснути кнопку) і відключіть її від телефона.</p>`) + more;
  if (hidden) $("bmAll").onclick = (e) => { e.preventDefault(); bmsShowAll = true; renderBmsScan(list); };
  box.querySelectorAll("button[data-mac]").forEach((bt) => bt.onclick = () => {
    $("bmMac").value = bt.dataset.mac;
    if (bt.dataset.kind) $("bmProto").value = bt.dataset.kind.toLowerCase();
    $("bmOn").checked = true;
  });
}
$("bmScan").onclick = async () => {
  try { await api("POST", "/api/bms/scan"); bmsScanWait = true; $("bmScan").disabled = true; $("bmScan").textContent = "Шукаю…"; }
  catch (e) { alert(e.message); }
};
$("bmSave").onclick = () => save("bmOut", "/api/config/bms", { enabled: $("bmOn").checked, proto: $("bmProto").value,
  mac: $("bmMac").value.trim(), invert_current: $("bmInv").checked, stale_s: +$("bmStale").value, mav_enabled: $("bmMav").checked,
  sysid: +$("bmSys").value, compid: +$("bmComp").value, battery_id: +$("bmId").value, rate_hz: +$("bmRate").value, send_cells: $("bmCells").checked })
  .then(async () => { cfg = await api("GET", "/api/config"); loadBms(); });
$("bmRe").onclick = () => api("POST", "/api/bms/reconnect").catch((e) => alert(e.message));
document.querySelector('#tabs [data-tab="bms"]').addEventListener("click", loadBms);

// ---------- спільне ----------
async function save(outId, url, body) {
  const out = $(outId); out.classList.remove("hidden"); out.className = "log small"; out.textContent = "Збереження…";
  try { const r = await api("PUT", url, body); out.textContent = (r.ok ? "✓ Застосовано\n" : "✗ Збережено, але служба повідомила про помилку:\n") + (r.output || ""); out.classList.add(r.ok ? "ok" : "bad"); }
  catch (e) { out.textContent = "✗ " + e.message; out.classList.add("bad"); }
}

async function loadConfig() {
  cfg = await api("GET", "/api/config");
  const m = cfg.mavlink;
  $("mvTcp").value = m.tcp_server_port;
  $("fcRows").innerHTML = ""; m.flight_controllers.forEach(fcRow); fcCheck();
  $("mvEps").innerHTML = ""; m.gcs_endpoints.forEach(epRow);
  $("camList").innerHTML = ""; cfg.cameras.cameras.forEach(camCard);
  showPorts(cfg.cameras.ports);
  $("ckKey").value = cfg.control_key || "";
  $("alRows").innerHTML = ""; cfg.network.aliases.forEach(alRow); alEmpty();
  loadInterfaces().catch(() => {});
  const t = cfg.tailscale;
  $("tsHost").value = t.hostname; $("tsSsh").checked = t.ssh; $("tsDns").checked = t.accept_dns;
  loadTailscale();
}

async function start() {
  $("login").classList.add("hidden"); $("appRoot").classList.remove("hidden");
  try { await loadConfig(); } catch { return; }
  refresh(); clearInterval(timer); timer = setInterval(refresh, 1000);
}
start();
