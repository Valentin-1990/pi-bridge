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
    throw new Error(d || r.statusText);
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
const dur = (s) => s == null ? "—" : s < 120 ? `${s} с` : s < 7200 ? `${Math.round(s / 60)} хв` : `${Math.round(s / 3600)} год`;
const bytes = (b) => b > 1e9 ? (b / 1e9).toFixed(2) + " ГБ" : b > 1e6 ? (b / 1e6).toFixed(1) + " МБ" : Math.round(b / 1e3) + " КБ";

async function refresh() {
  let st; try { st = await api("GET", "/api/status"); } catch { return; }
  $("dry").classList.toggle("hidden", !st.dry_run);
  $("pwWarn").classList.toggle("hidden", !st.default_password);
  const v = st.vehicle;
  dl($("stVehicle"), [
    ["Зв'язок", v.connected ? "є" : (v.heartbeat_age_s == null ? "немає даних" : `втрачено ${v.heartbeat_age_s} с тому`), v.connected ? "ok" : "bad"],
    ["Тип / автопілот", v.vehicle_type ? `${v.vehicle_type} / ${v.autopilot}` : null],
    ["Режим", v.mode], ["Озброєно (armed)", v.armed == null ? null : v.armed ? "ТАК" : "ні", v.armed ? "warn" : ""],
    ["Батарея", v.battery_v != null ? `${v.battery_v} В${v.battery_pct != null ? ` · ${v.battery_pct}%` : ""}` : null],
    ["GPS", v.gps_fix != null ? `${fix[v.gps_fix] || v.gps_fix} · ${v.gps_sats} суп.` : null, v.gps_fix >= 3 ? "ok" : "warn"],
    ["Висота відн.", v.alt_rel_m != null ? `${v.alt_rel_m} м` : null],
    ["Шв. / курс", v.groundspeed != null ? `${v.groundspeed} м/с · ${v.heading}°` : null],
  ]);
  const n = st.vpn;
  const hsOk = n.handshake_age_s != null && n.handshake_age_s < 180;
  dl($("stVpn"), [
    ["VPN", n.enabled ? (n.up ? "піднято" : "не піднято") : "вимкнено", n.up ? "ok" : n.enabled ? "bad" : ""],
    ["Останній handshake", n.handshake_age_s != null ? dur(n.handshake_age_s) + " тому" : "—", hsOk ? "ok" : n.enabled ? "warn" : ""],
    ["Отримано / надіслано", n.up ? `${bytes(n.rx)} / ${bytes(n.tx)}` : null],
    ["Сервер", n.endpoint],
  ]);
  const s = st.system;
  dl($("stSys"), [
    ["Температура CPU", s.cpu_temp_c != null ? `${s.cpu_temp_c} °C` : null, s.cpu_temp_c > 75 ? "bad" : s.cpu_temp_c > 65 ? "warn" : ""],
    ["Навантаження", s.load?.toFixed(2)], ["Пам'ять", s.mem_used_pct != null ? `${s.mem_used_pct}%` : null],
    ["Аптайм", dur(s.uptime_s)],
    ["Живлення", s.undervoltage_now ? "НЕДОНАПРУГА" : s.undervoltage_seen ? "була недонапруга" : (s.undervoltage_now === false ? "норма" : null), s.undervoltage_now ? "bad" : s.undervoltage_seen ? "warn" : "ok"],
  ]);
  dl($("stSvc"), Object.entries(st.services).map(([k, x]) => [k, x, x === "active" ? "ok" : x === "dry-run" ? "warn" : "bad"]));
  const msgs = (v.messages || []).slice().reverse();
  $("stMsgs").textContent = msgs.length ? msgs.map((m) => `${new Date(m.t * 1000).toLocaleTimeString()}  ${m.text}`).join("\n") : "—";
}

// ---------- MAVLink ----------
function epRow(ep = { name: "gcs" + ($("mvEps").children.length + 1), mode: "normal", address: "10.8.0.1", port: 14550 }) {
  const tr = document.createElement("tr");
  tr.innerHTML = `<td><input class="n" value="${esc(ep.name)}"></td>
    <td><select class="m"><option value="normal">Normal</option><option value="server">Server</option></select></td>
    <td><input class="a" value="${esc(ep.address)}"></td><td><input class="p" type="number" value="${ep.port}"></td>
    <td><button class="ghost del">✕</button></td>`;
  tr.querySelector(".m").value = ep.mode;
  tr.querySelector(".del").onclick = () => tr.remove();
  $("mvEps").appendChild(tr);
}
$("mvAdd").onclick = () => epRow();
$("mvSave").onclick = () => save("mvOut", "/api/config/mavlink", {
  serial_device: $("mvDev").value, baud: +$("mvBaud").value, flow_control: $("mvFlow").checked, tcp_server_port: +$("mvTcp").value,
  gcs_endpoints: [...$("mvEps").children].map((tr) => ({
    name: tr.querySelector(".n").value, mode: tr.querySelector(".m").value,
    address: tr.querySelector(".a").value, port: +tr.querySelector(".p").value })),
});

// ---------- Камери ----------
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
    <label data-show="rtsp">RTSP URL<input data-k="url" value="${esc(c.url)}" placeholder="rtsp://user:pass@192.168.1.10:554/stream"></label>
    <label data-show="csi usb">Ширина<input data-k="width" type="number" value="${c.width}"></label>
    <label data-show="csi usb">Висота<input data-k="height" type="number" value="${c.height}"></label>
    <label data-show="csi usb">FPS<input data-k="fps" type="number" value="${c.fps}"></label>
    <label data-show="csi usb">Бітрейт, кбіт/с<input data-k="bitrate_kbps" type="number" value="${c.bitrate_kbps}"></label>
    <div class="row"><button class="ghost prev">Перегляд</button><button class="ghost del">Видалити</button></div>
  </div><div class="preview">немає перегляду</div></div>`;
  const q = (k) => d.querySelector(`[data-k="${k}"]`);
  q("type").value = c.type; q("encoder").value = c.encoder;
  const upd = () => d.querySelectorAll("[data-show]").forEach((el) => el.classList.toggle("hidden", !el.dataset.show.split(" ").includes(q("type").value)));
  q("type").onchange = upd; upd();
  d.querySelector(".del").onclick = () => d.remove();
  d.querySelector(".prev").onclick = () => {
    const box = d.querySelector(".preview");
    box.innerHTML = `<iframe src="${location.protocol}//${location.hostname}:8889/${encodeURIComponent(q("name").value)}/" allow="autoplay"></iframe>`;
  };
  d.collect = () => {
    const o = {};
    d.querySelectorAll("[data-k]").forEach((el) => o[el.dataset.k] = el.type === "checkbox" ? el.checked : el.type === "number" ? +el.value : el.value);
    return o;
  };
  $("camList").appendChild(d);
}
$("camAdd").onclick = () => camCard();
$("camSave").onclick = () => save("camOut", "/api/config/cameras", { cameras: [...$("camList").children].map((d) => d.collect()) });

// ---------- VPN ----------
$("vpGen").onclick = async () => {
  if ($("vpPub").value && !confirm("Новий ключ потрібно буде заново прописати на сервері. Продовжити?")) return;
  const r = await api("POST", "/api/vpn/genkey"); $("vpPub").value = r.public_key;
};
$("vpSave").onclick = () => {
  if (!confirm("Застосувати налаштування VPN? Якщо ви підключені через VPN, зв'язок може обірватися.")) return;
  save("vpOut", "/api/config/vpn", {
    enabled: $("vpEn").checked, address: $("vpAddr").value, peer_public_key: $("vpPeerPub").value.trim(),
    peer_endpoint: $("vpEndpoint").value.trim(), allowed_ips: $("vpAllowed").value, keepalive: +$("vpKa").value,
    mtu: +$("vpMtu").value, listen_port: +$("vpPort").value });
};

// ---------- Система ----------
$("lgLoad").onclick = async () => { $("lgOut").textContent = (await api("GET", `/api/services/${$("lgSvc").value}/logs`)).logs; };
$("lgRestart").onclick = async () => { const r = await api("POST", `/api/services/${$("lgSvc").value}/restart`); $("lgOut").textContent = r.output || (r.ok ? "Перезапущено" : "Помилка"); };
$("pwSave").onclick = async () => {
  try { await api("POST", "/api/password", { old_password: $("pwOld").value, new_password: $("pwNew").value }); alert("Пароль змінено. Увійдіть знову."); showLogin(); }
  catch (e) { $("pwOut").textContent = e.message; $("pwOut").className = "err"; }
};
$("reboot").onclick = async () => { if (confirm("Перезавантажити Raspberry Pi? Зв'язок зникне приблизно на хвилину.")) await api("POST", "/api/system/reboot"); };

// ---------- спільне ----------
async function save(outId, url, body) {
  const out = $(outId); out.classList.remove("hidden"); out.className = "log small"; out.textContent = "Збереження…";
  try { const r = await api("PUT", url, body); out.textContent = (r.ok ? "✓ Застосовано\n" : "✗ Збережено, але служба повідомила про помилку:\n") + (r.output || ""); out.classList.add(r.ok ? "ok" : "bad"); }
  catch (e) { out.textContent = "✗ " + e.message; out.classList.add("bad"); }
}

async function loadConfig() {
  cfg = await api("GET", "/api/config");
  const m = cfg.mavlink;
  $("mvDev").value = m.serial_device; $("mvBaud").value = m.baud; $("mvFlow").checked = m.flow_control; $("mvTcp").value = m.tcp_server_port;
  $("mvEps").innerHTML = ""; m.gcs_endpoints.forEach(epRow);
  $("camList").innerHTML = ""; cfg.cameras.cameras.forEach(camCard);
  const v = cfg.vpn;
  $("vpEn").checked = v.enabled; $("vpAddr").value = v.address; $("vpPub").value = v.public_key; $("vpPeerPub").value = v.peer_public_key;
  $("vpEndpoint").value = v.peer_endpoint; $("vpAllowed").value = v.allowed_ips; $("vpKa").value = v.keepalive; $("vpMtu").value = v.mtu; $("vpPort").value = v.listen_port;
}

async function start() {
  $("login").classList.add("hidden"); $("appRoot").classList.remove("hidden");
  try { await loadConfig(); } catch { return; }
  refresh(); clearInterval(timer); timer = setInterval(refresh, 1000);
}
start();
