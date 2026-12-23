// Thor Disk Bench Web 上位机前端逻辑（v1.8.4）
"use strict";

const THEME_STORAGE_KEY = "mscape_theme";

function getCurrentTheme() {
  return document.documentElement.dataset.theme === "dark" ? "dark" : "light";
}

function updateThemeToggleButton() {
  const isDark = getCurrentTheme() === "dark";
  const btn = document.getElementById("btnThemeToggle");
  if (btn) {
    btn.title = isDark ? "当前：暗色模式（点击切换浅色）" : "当前：浅色模式（点击切换暗色）";
    btn.setAttribute("aria-pressed", isDark ? "true" : "false");
  }
}

function applyTheme(theme, persist = true) {
  const next = theme === "dark" ? "dark" : "light";
  document.documentElement.dataset.theme = next;
  if (persist) {
    try { localStorage.setItem(THEME_STORAGE_KEY, next); } catch (_e) {}
  }
  updateThemeToggleButton();
}

function toggleTheme() {
  applyTheme(getCurrentTheme() === "dark" ? "light" : "dark", true);
}

let gMeta = null;
let gDevices = [];
let gSelectedDev = null;
let gStatus = null;
let gPollTimer = null;
let gActiveReport = null;
let gDevFingerprint = "";
let gHotplugTimer = null;
let gHotplugBusy = false;

function esc(v) {
  if (v === null || v === undefined) return "";
  return String(v).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}

function fmtBytes(b) {
  if (b === null || b === undefined || isNaN(b)) return "-";
  const v = Number(b);
  if (v >= 1024 ** 4) return `${(v / 1024 ** 4).toFixed(2)} TiB`;
  if (v >= 1024 ** 3) return `${(v / 1024 ** 3).toFixed(2)} GiB`;
  if (v >= 1024 ** 2) return `${(v / 1024 ** 2).toFixed(1)} MiB`;
  return `${(v / 1024).toFixed(0)} KiB`;
}

function fmtLatency(ms) {
  if (ms === null || ms === undefined || isNaN(ms)) return "—";
  const v = Number(ms);
  return v < 1.0 ? `${(v * 1000).toFixed(0)} μs` : `${v.toFixed(3)} ms`;
}

async function apiGet(url, timeoutMs = 12000) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const res = await fetch(url, { cache: "no-store", signal: ctrl.signal });
    const data = await res.json();
    if (!res.ok || data.ok === false) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
  } catch (err) {
    if (err && err.name === "AbortError") {
      throw new Error("请求超时（目标设备可能已离线或无响应）");
    }
    throw err;
  } finally {
    clearTimeout(timer);
  }
}

async function apiPost(url, body, timeoutMs = 15000) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
      signal: ctrl.signal,
    });
    const data = await res.json();
    if (!res.ok || data.ok === false) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
  } catch (err) {
    if (err && err.name === "AbortError") {
      throw new Error("请求超时（目标设备可能已离线或无响应）");
    }
    throw err;
  } finally {
    clearTimeout(timer);
  }
}

// ---------------- 初始化与健康状态 ----------------
async function loadHealth() {
  try {
    const h = await apiGet("/api/health");
    document.getElementById("verBadge").textContent = `v${h.version || "1.8.4"}`;
    const rb = document.getElementById("rootBadge");
    rb.textContent = h.is_root ? "root 全权限" : "普通用户";
    rb.className = `pill ${h.is_root ? "pill-ok" : "pill-warn"}`;

    const eb = document.getElementById("engineBadge");
    eb.textContent = h.has_fio ? `引擎: ${h.fio_version}` : "引擎: 内置 O_DIRECT";
    eb.className = "pill pill-info";

    const bb = document.getElementById("boardBadge");
    const bTxt = h.demo_mode ? `${h.board_model} (演示)` : `${h.board_model || h.hostname} · ${h.arch}`;
    bb.textContent = bTxt;
    bb.title = bTxt;
    bb.className = `pill ${h.demo_mode ? "pill-warn" : "pill-ok"}`;
    document.getElementById("healthDot").style.background = "#34d399";
  } catch (_e) {
    document.getElementById("healthDot").style.background = "#ef4444";
  }
}

async function loadMeta() {
  gMeta = await apiGet("/api/meta");

  const pSel = document.getElementById("profileSelect");
  pSel.innerHTML = (gMeta.profile_order || []).map((pid) => {
    const p = gMeta.profiles[pid];
    return `<option value="${esc(pid)}" ${pid === "five_stage" ? "selected" : ""}>${esc(p.name)}</option>`;
  }).join("");
  onProfileChange();

  const tSel = document.getElementById("tierSelect");
  tSel.innerHTML = (gMeta.tier_order || []).map((tid) => {
    const t = gMeta.tiers[tid];
    return `<option value="${esc(tid)}" ${tid === "auto" ? "selected" : ""}>${esc(t.name)}</option>`;
  }).join("");
  onTierChange();

  renderGuidePanel();
}

function onProfileChange() {
  if (!gMeta) return;
  const pid = document.getElementById("profileSelect").value;
  const p = gMeta.profiles[pid];
  document.getElementById("profileDesc").textContent = p ? `${p.authority} — ${p.description}` : "";
  document.getElementById("customOptsBox").style.display = pid === "custom" ? "block" : "none";
}

function onTierChange() {
  if (!gMeta) return;
  const tid = document.getElementById("tierSelect").value;
  const t = gMeta.tiers[tid];
  document.getElementById("tierDesc").textContent = t ? `推荐文件大小: ${t.rec_size} · ${t.summary}` : "";
}

function setSizeMib(val) {
  document.getElementById("sizeMibInput").value = String(val);
  updateSizeHint();
  document.querySelectorAll(".size-chips .chip").forEach((c) => {
    const txt = c.textContent || "";
    const m = txt.endsWith("G") ? parseInt(txt, 10) * 1024 : parseInt(txt, 10);
    c.classList.toggle("active", m === val);
  });
}

function updateSizeHint() {
  const mib = Number(document.getElementById("sizeMibInput").value || 0);
  document.getElementById("sizeGiBHint").textContent = `= ${(mib / 1024).toFixed(2)} GiB`;
}

// ---------------- 存储设备发现与热插拔自动刷新 ----------------
function applyDeviceList(devices, fp) {
  gDevices = devices || [];
  if (fp) gDevFingerprint = fp;
  document.getElementById("devCountBadge").textContent = `${gDevices.length} 个`;
  if (gSelectedDev) {
    gSelectedDev = gDevices.find((d) => d.name === gSelectedDev.name) || null;
  }
  if (!gSelectedDev && gDevices.length) {
    gSelectedDev = gDevices.find((d) => d.writable_mount && !d.ro) || gDevices[0];
  }
  renderDeviceList();
}

function pulseRefreshIcon(ms = 480) {
  const btn = document.getElementById("btnRefreshDevices");
  if (!btn) return;
  btn.classList.add("spinning");
  setTimeout(() => btn.classList.remove("spinning"), ms);
}

async function refreshDevices() {
  const btn = document.getElementById("btnRefreshDevices");
  if (btn) {
    btn.classList.add("spinning");
    btn.disabled = true;
  }
  try {
    const res = await apiGet("/api/devices");
    applyDeviceList(res.devices || [], res.fp || "");
  } catch (err) {
    document.getElementById("deviceList").innerHTML = `<div class="muted" style="padding:10px;color:var(--bad-fg);">刷新磁盘失败: ${esc(err.message)}</div>`;
  } finally {
    if (btn) {
      btn.classList.remove("spinning");
      btn.disabled = false;
    }
  }
}

function startHotplugWatcher() {
  if (gHotplugTimer) return;
  gHotplugTimer = setInterval(async () => {
    if (document.hidden || gHotplugBusy) return;
    gHotplugBusy = true;
    try {
      const q = gDevFingerprint ? `?fp=${encodeURIComponent(gDevFingerprint)}` : "";
      const res = await apiGet(`/api/devices/poll${q}`, 6000);
      if (res.changed) {
        applyDeviceList(res.devices || [], res.fp || "");
        pulseRefreshIcon();
      } else if (res.fp) {
        gDevFingerprint = res.fp;
      }
    } catch (_e) {
    } finally {
      gHotplugBusy = false;
    }
  }, 2000);
}

function renderDeviceList() {
  const wrap = document.getElementById("deviceList");
  const showHidden = Boolean(document.getElementById("showHiddenSysChk") && document.getElementById("showHiddenSysChk").checked);
  const visibleDevices = gDevices.filter((d) => {
    if (showHidden) return true;
    // 默认隐藏未挂载的系统盘保留分区与已有子分区的整盘节点，保持列表清爽
    if (d.protected && !d.writable_mount) return false;
    if (d.protected && d.writable_mount && d.writable_mount.startsWith("/boot")) return false;
    if (d.type === "disk" && d.has_children) return false;
    return true;
  });

  document.getElementById("devCountBadge").textContent = `${visibleDevices.length} / ${gDevices.length} 个`;
  if (visibleDevices.length && (!gSelectedDev || !visibleDevices.some((x) => x.name === gSelectedDev.name))) {
    gSelectedDev = visibleDevices.find((d) => d.writable_mount && !d.ro) || visibleDevices[0];
  }

  if (!visibleDevices.length) {
    wrap.innerHTML = `<div class="muted" style="padding:14px;text-align:center;">未检测到可测块设备（可勾选上方“含系统隐藏分区”查看全部）</div>`;
    renderSelectedDevDetail();
    return;
  }

  wrap.innerHTML = visibleDevices.map((d) => {
    const origIdx = gDevices.indexOf(d);
    const sel = gSelectedDev && gSelectedDev.name === d.name ? "selected" : "";
    const roleTag = d.protected
      ? `<span class="pill pill-warn">系统盘</span>`
      : d.ro
      ? `<span class="pill pill-err">只读</span>`
      : d.writable_mount
      ? `<span class="pill pill-ok">已挂载</span>`
      : `<span class="pill pill-muted">未挂载</span>`;
    const tierTag = d.inferred_tier ? `<span class="dev-tier-tag">${esc(d.inferred_tier.toUpperCase())}</span>` : "";
    const pct = d.fs_total_bytes > 0 ? Math.min(100, Math.round((d.used_bytes * 100) / d.fs_total_bytes)) : 0;
    const freeTxt = d.free_bytes != null ? `可用 ${fmtBytes(d.free_bytes)}` : `总计 ${fmtBytes(d.size)}`;
    const leftMeta = [d.model || d.interface_label || d.tran || "-", d.fstype || "未格式化"].join(" · ");
    return `
      <div class="dev-item ${sel}" onclick="selectDeviceByIdx(${origIdx})">
        <div class="dev-top">
          <div class="dev-name-wrap">
            <span class="dev-name">${esc(d.name)}</span>
            ${tierTag}
          </div>
          ${roleTag}
        </div>
        <div class="dev-meta">
          <span class="dev-meta-left" title="${esc(leftMeta)}">${esc(leftMeta)}</span>
          <span class="dev-meta-right mono">${esc(freeTxt)}</span>
        </div>
        ${d.fs_total_bytes > 0 ? `<div class="cap-bar"><span style="width:${pct}%;background:${pct > 90 ? "var(--err-c)" : "var(--accent)"};"></span></div>` : ""}
      </div>
    `;
  }).join("");

  renderSelectedDevDetail();
}

function selectDeviceByIdx(idx) {
  gSelectedDev = gDevices[idx] || null;
  renderDeviceList();
}

function renderSelectedDevDetail() {
  const box = document.getElementById("selectedDevDetail");
  const btnM = document.getElementById("btnMount");
  const btnU = document.getElementById("btnUnmount");
  const btnF = document.getElementById("btnFormat");
  const d = gSelectedDev;
  if (!d) {
    box.innerHTML = "请选择上方一个块设备查看详细信息。";
    btnM.disabled = btnU.disabled = btnF.disabled = true;
    return;
  }
  const mountVal = d.writable_mount || "未挂载";
  const ifaceVal = d.interface_label || d.tran || "—";
  const modelVal = d.model || "—";
  const schedVal = `${d.io_scheduler || "—"}${d.temperature_c != null ? ` · ${d.temperature_c}°C` : ""}`;
  const sysNote = d.protected
    ? `<div class="dev-sys-note">系统盘保护：禁卸载与格式化，测速保留 ≥2 GiB</div>`
    : "";

  box.innerHTML = `
    <div class="dev-kv-grid">
      <div class="dev-kv">
        <span class="dev-k">挂载点</span>
        <span class="dev-v mono" title="${esc(mountVal)}">${esc(mountVal)}</span>
      </div>
      <div class="dev-kv">
        <span class="dev-k">接口</span>
        <span class="dev-v" title="${esc(d.interface_detail || ifaceVal)}">${esc(ifaceVal)}</span>
      </div>
      <div class="dev-kv">
        <span class="dev-k">型号</span>
        <span class="dev-v mono" title="${esc(modelVal)}${d.serial ? ` (${esc(d.serial)})` : ""}">${esc(modelVal)}</span>
      </div>
      <div class="dev-kv">
        <span class="dev-k">调度 / 温度</span>
        <span class="dev-v mono">${esc(schedVal)}</span>
      </div>
    </div>
    ${sysNote}
  `;

  const isRunning = Boolean(gStatus && gStatus.running);
  btnM.disabled = isRunning || Boolean(d.writable_mount) || d.protected;
  btnU.disabled = isRunning || !d.writable_mount || d.protected;
  btnF.disabled = isRunning || d.protected || d.ro || Boolean(d.writable_mount);
}

async function mountSelected() {
  if (!gSelectedDev) return;
  try {
    const res = await apiPost("/api/device/mount", { device: gSelectedDev.name });
    gDevFingerprint = res.fp || gDevFingerprint;
    gDevices = res.devices || gDevices;
    gSelectedDev = gDevices.find((d) => d.name === gSelectedDev.name) || gSelectedDev;
    renderDeviceList();
  } catch (err) {
    alert(`挂载失败: ${err.message}`);
  }
}

async function unmountSelected() {
  if (!gSelectedDev) return;
  try {
    const res = await apiPost("/api/device/unmount", { device: gSelectedDev.name });
    gDevFingerprint = res.fp || gDevFingerprint;
    gDevices = res.devices || gDevices;
    gSelectedDev = gDevices.find((d) => d.name === gSelectedDev.name) || gSelectedDev;
    renderDeviceList();
  } catch (err) {
    alert(`卸载失败: ${err.message}`);
  }
}

function openFormatModal() {
  if (!gSelectedDev || gSelectedDev.protected || gSelectedDev.writable_mount) return;
  document.getElementById("fmtTargetDev").value = gSelectedDev.name;
  document.getElementById("fmtConfirmInput").value = "";
  document.getElementById("formatModal").style.display = "flex";
}

function closeFormatModal() {
  document.getElementById("formatModal").style.display = "none";
}

async function confirmFormat() {
  if (!gSelectedDev) return;
  const confirmDev = document.getElementById("fmtConfirmInput").value.trim();
  const fs = document.getElementById("fmtFsSelect").value;
  if (confirmDev !== gSelectedDev.name) {
    alert(`请输入与目标设备完全一致的路径：${gSelectedDev.name}`);
    return;
  }
  try {
    const res = await apiPost("/api/device/format", {
      device: gSelectedDev.name,
      fstype: fs,
      confirm_device: confirmDev,
      whole_disk: gSelectedDev.type === "disk",
    });
    closeFormatModal();
    gDevFingerprint = res.fp || gDevFingerprint;
    gDevices = res.devices || gDevices;
    renderDeviceList();
    alert(res.message || "格式化完成");
  } catch (err) {
    alert(`格式化失败: ${err.message}`);
  }
}

// ---------------- 压测启停与实时轮询 ----------------
async function startBench() {
  if (!gSelectedDev) {
    alert("请先在左侧选择一个可写的存储分区。");
    return;
  }
  const body = {
    device: gSelectedDev.name,
    profile_id: document.getElementById("profileSelect").value,
    media_tier: document.getElementById("tierSelect").value,
    size_mib: Number(document.getElementById("sizeMibInput").value || 512),
    rounds: Number(document.getElementById("roundsInput").value || 1),
    runtime: Number(document.getElementById("runtimeInput").value || 10),
    force_native: document.getElementById("forceNativeChk").checked,
    custom_opts: {
      bs: document.getElementById("custBs").value,
      iodepth: Number(document.getElementById("custQd").value || 1),
      numjobs: Number(document.getElementById("custJobs").value || 1),
      pattern: document.getElementById("custPattern").value,
      runtime: Number(document.getElementById("runtimeInput").value || 10),
      do_verify: document.getElementById("custVerify").checked,
    },
  };
  const btnStart = document.getElementById("btnStart");
  const btnStop = document.getElementById("btnStop");
  btnStart.disabled = true;
  btnStop.disabled = false;
  document.getElementById("runStatusPill").textContent = "启动中...";
  document.getElementById("runStatusPill").className = "pill pill-info";
  document.getElementById("stageLabelText").textContent = "正在校验设备并启动测试...";
  try {
    const st = await apiPost("/api/bench/start", body, 15000);
    applyStatus(st);
    ensurePolling();
  } catch (err) {
    btnStart.disabled = false;
    btnStop.disabled = true;
    if (!gStatus || !gStatus.running) {
      document.getElementById("runStatusPill").textContent = "就绪";
      document.getElementById("runStatusPill").className = "pill pill-muted";
      document.getElementById("stageLabelText").textContent = "等待开始测试";
    }
    alert(`无法启动测试：\n${err.message}`);
    refreshDevices();
  }
}

async function stopBench() {
  const btnStop = document.getElementById("btnStop");
  btnStop.disabled = true;
  try {
    const st = await apiPost("/api/bench/stop", {}, 8000);
    applyStatus(st);
    if (!st.running) {
      refreshDevices();
    }
  } catch (err) {
    btnStop.disabled = !(gStatus && gStatus.running);
    alert(`停止失败: ${err.message}`);
  }
}

function ensurePolling() {
  if (gPollTimer) return;
  gPollTimer = setInterval(async () => {
    try {
      const st = await apiGet("/api/bench/status");
      const wasRunning = Boolean(gStatus && gStatus.running);
      applyStatus(st);
      if (wasRunning && !st.running) {
        clearInterval(gPollTimer);
        gPollTimer = null;
        loadHistoryReports();
        refreshDevices();
      } else if (!st.running) {
        clearInterval(gPollTimer);
        gPollTimer = null;
      }
    } catch (_e) {}
  }, 550);
}

function applyStatus(st) {
  gStatus = st;
  const running = Boolean(st.running);
  document.getElementById("btnStart").disabled = running;
  document.getElementById("btnStop").disabled = !running;
  renderSelectedDevDetail();

  // 顶部状态与进度条
  const pill = document.getElementById("runStatusPill");
  const stMap = {
    IDLE: ["就绪", "pill-muted"],
    RUNNING: ["压测运行中", "pill-info"],
    PASS: ["PASS · 全部通过", "pill-ok"],
    FAIL: ["FAIL · 异常失败", "pill-err"],
    CANCELLED: ["已手动停止", "pill-warn"],
  };
  const [stTxt, stCls] = stMap[st.status] || [st.status || "就绪", "pill-muted"];
  pill.textContent = stTxt;
  pill.className = `pill ${stCls}`;

  document.getElementById("stageLabelText").textContent = st.stage_label || "等待开始测试";
  document.getElementById("elapsedBadge").textContent = `已耗时 ${Number(st.elapsed_s || 0).toFixed(1)}s`;
  document.getElementById("pctBadge").textContent = `${Number(st.progress_pct || 0).toFixed(1)}%`;
  document.getElementById("progressFill").style.width = `${Math.min(100, Math.max(0, Number(st.progress_pct || 0)))}%`;

  const errStrip = document.getElementById("errorStrip");
  if (st.error_info) {
    errStrip.style.display = "block";
    errStrip.innerHTML = `<strong>[${esc(st.error_info.code)}] ${esc(st.error_info.title)}：</strong>${esc(st.error_info.detail)}<br>建议：${esc(st.error_info.advice)}`;
  } else {
    errStrip.style.display = "none";
  }

  // Hero KPI 卡片（默认显示 --，测试中实时更新当前对应卡片）
  const k = st.kpis || {};
  const mode = st.stage_mode || "";
  const isRand = Boolean(st.stage_is_random);
  const liveMib = Number(st.live_mib_s || 0);
  const liveMb = Number(st.live_mb_s || 0);
  const hasLive = running && liveMib > 0;

  ["kpiCardWrite", "kpiCardRead", "kpiCardRand", "kpiCardVerify"].forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.classList.remove("kpi-active");
  });

  // 1. 顺序写
  if (hasLive && mode === "write" && !isRand && k.seq_write_mib == null) {
    document.getElementById("kpiSeqWrite").textContent = `${liveMib.toFixed(2)} MiB/s`;
    document.getElementById("kpiSeqWriteSub").textContent = `实时 ${liveMb.toFixed(1)} MB/s · 写入中...`;
    document.getElementById("kpiCardWrite").classList.add("kpi-active");
  } else {
    document.getElementById("kpiSeqWrite").textContent = k.seq_write_mib != null ? `${k.seq_write_mib.toFixed(2)} MiB/s` : "--";
    document.getElementById("kpiSeqWriteSub").textContent =
      k.seq_write_mb != null
        ? `折算 ${k.seq_write_mb.toFixed(1)} MB/s${k.disk_util_pct != null ? ` · 磁盘 util ${k.disk_util_pct}%` : ""}`
        : "折算 MB/s · 磁盘 util%";
  }

  // 2. 顺序读
  if (hasLive && mode === "read" && !isRand && k.seq_read_mib == null) {
    document.getElementById("kpiSeqRead").textContent = `${liveMib.toFixed(2)} MiB/s`;
    document.getElementById("kpiSeqReadSub").textContent = `实时 ${liveMb.toFixed(1)} MB/s · 读取中...`;
    document.getElementById("kpiCardRead").classList.add("kpi-active");
  } else {
    document.getElementById("kpiSeqRead").textContent = k.seq_read_mib != null ? `${k.seq_read_mib.toFixed(2)} MiB/s` : "--";
    document.getElementById("kpiSeqReadSub").textContent = k.seq_read_mb != null ? `折算 ${k.seq_read_mb.toFixed(1)} MB/s` : "折算 MB/s";
  }

  // 3. 随机 4K IOPS
  if (hasLive && (mode === "randwrite" || mode === "randread")) {
    const liveIops = st.live_iops > 0 ? Math.round(st.live_iops) : Math.round(liveMib * 256);
    const wi = mode === "randwrite" ? `${liveIops.toLocaleString()}` : (k.rnd4k_write_iops != null ? `${Math.round(k.rnd4k_write_iops).toLocaleString()}` : "—");
    const ri = mode === "randread" ? `${liveIops.toLocaleString()}` : (k.rnd4k_read_iops != null ? `${Math.round(k.rnd4k_read_iops).toLocaleString()}` : "—");
    document.getElementById("kpiRndIops").textContent = `${wi} / ${ri}`;
    document.getElementById("kpiRndSub").textContent = `实时 ${liveMib.toFixed(2)} MiB/s (${liveMb.toFixed(1)} MB/s) · 采样中...`;
    document.getElementById("kpiCardRand").classList.add("kpi-active");
  } else {
    const wi = k.rnd4k_write_iops != null ? `${Math.round(k.rnd4k_write_iops).toLocaleString()}` : "—";
    const ri = k.rnd4k_read_iops != null ? `${Math.round(k.rnd4k_read_iops).toLocaleString()}` : "—";
    document.getElementById("kpiRndIops").textContent = k.rnd4k_write_iops != null || k.rnd4k_read_iops != null ? `${wi} / ${ri}` : "--";
    document.getElementById("kpiRndSub").textContent = `读 P50: ${fmtLatency(k.rnd4k_read_p50_ms)} · 写 P99: ${fmtLatency(k.rnd4k_write_p99_ms)}`;
  }

  // 4. 校验与结论
  const intEl = document.getElementById("kpiIntegrity");
  intEl.textContent = k.integrity || "未运行";
  intEl.style.color = k.integrity === "PASS" ? "var(--good-fg)" : k.integrity === "FAIL" ? "var(--bad-fg)" : "var(--warn-fg)";
  if (hasLive && mode === "verify") {
    document.getElementById("kpiIntegritySub").textContent = `实时校验读速: ${liveMib.toFixed(2)} MiB/s (${liveMb.toFixed(1)} MB/s)`;
    document.getElementById("kpiCardVerify").classList.add("kpi-active");
  } else if (hasLive && mode === "randrw") {
    document.getElementById("kpiIntegritySub").textContent = `混合 7:3 采样中: ${liveMib.toFixed(2)} MiB/s`;
    document.getElementById("kpiCardVerify").classList.add("kpi-active");
  } else {
    document.getElementById("kpiIntegritySub").textContent =
      k.mix_read_iops != null ? `混合 7:3 IOPS: 读 ${Math.round(k.mix_read_iops)} / 写 ${Math.round(k.mix_write_iops || 0)}` : "CRC32C 逐块校验 · 混合 7:3";
  }

  // 实时日志
  if (st.logs && st.logs.length) {
    const pre = document.getElementById("liveLogPre");
    pre.textContent = st.logs.join("\n");
    pre.scrollTop = pre.scrollHeight;
  }

  // 更新报告表格
  if (st.report) {
    gActiveReport = st.report;
    updateExportLinks(st.report_id || "");
    renderReportTables(st.report);
  }
}

function updateExportLinks(repId) {
  const q = repId ? `?id=${encodeURIComponent(repId)}` : "";
  document.getElementById("btnExportHtml").href = `/api/export/html${q}`;
  document.getElementById("btnExportJson").href = `/api/export/json${q}`;
}

// ---------------- 结果明细、五项诊断、历史报告与参数说明 ----------------
function renderReportTables(rep) {
  const tbody = document.getElementById("resultsTableBody");
  const diagBody = document.getElementById("diagTableBody");
  const rounds = (rep && rep.rounds) || [];
  const rowsHtml = [];
  let latestDiags = [];

  for (const entry of rounds) {
    if (entry.diagnostics && entry.diagnostics.length) latestDiags = entry.diagnostics;
    for (const st of entry.stage_order || []) {
      const d = entry[st.key];
      if (!d) continue;
      const stab = entry[`${st.key}_stability`];
      const spec = `${st.bs || "1M"} Q${st.iodepth || 1}T${st.numjobs || 1} · ${st.ioengine || "-"}`;
      const iopsTxt = d.read_IOPS != null && d.write_IOPS != null
        ? `读 ${Math.round(d.read_IOPS)} / 写 ${Math.round(d.write_IOPS)}`
        : `${Number(d.IOPS || 0).toFixed(1)}`;
      const cvTxt = stab && stab.cv_pct != null && stab.count >= 2 ? `${stab.cv_pct.toFixed(1)}% (${stab.verdict})` : "—";
      const intg = entry.integrity || "运行中";
      const intCls = intg === "PASS" ? "pill-ok" : intg === "FAIL" ? "pill-err" : "pill-muted";
      rowsHtml.push(`
        <tr>
          <td class="mono">${esc(entry.round)}</td>
          <td><strong>${esc(st.label)}</strong></td>
          <td class="mono muted">${esc(spec)}</td>
          <td class="mono accent-text"><strong>${Number(d["MiB/s"] || 0).toFixed(2)}</strong></td>
          <td class="mono">${Number(d["MB/s"] || 0).toFixed(1)}</td>
          <td class="mono">${esc(iopsTxt)}</td>
          <td class="mono">${d.disk_util_pct != null ? `${d.disk_util_pct.toFixed(1)}%` : "—"}</td>
          <td class="mono">${Number(d.seconds || 0).toFixed(2)}</td>
          <td class="mono">${fmtLatency(d.p50_latency_ms != null ? d.p50_latency_ms : d.mean_latency_ms)}</td>
          <td class="mono">${fmtLatency(d.p99_latency_ms)}</td>
          <td class="mono">${fmtLatency(d.max_latency_ms)}</td>
          <td class="mono">${esc(cvTxt)}</td>
          <td><span class="pill ${intCls}">${esc(intg)}</span></td>
        </tr>
      `);
    }
  }

  tbody.innerHTML = rowsHtml.length
    ? rowsHtml.join("")
    : `<tr><td colspan="13" class="muted" style="text-align:center;padding:18px;">暂无已完成的阶段测速明细</td></tr>`;

  diagBody.innerHTML = latestDiags.length
    ? latestDiags.map((dg) => `
        <tr>
          <td><strong>${esc(dg.item)}</strong></td>
          <td class="mono">${esc(dg.metric)}</td>
          <td>${esc(dg.standard)}</td>
          <td><span class="pill ${dg.status === "正常" ? "pill-ok" : "pill-warn"}">${esc(dg.status)}</span></td>
        </tr>
      `).join("")
    : `<tr><td colspan="4" class="muted" style="text-align:center;padding:18px;">运行「NVMe / eMMC 五项综合评估」后自动生成工程体检结论。</td></tr>`;
}

async function loadHistoryReports() {
  try {
    const res = await apiGet("/api/reports");
    const list = res.reports || [];
    const tbody = document.getElementById("historyTableBody");
    tbody.innerHTML = list.length
      ? list.map((r) => `
          <tr>
            <td class="mono">${esc((r.started || "").replace("T", " ").slice(0, 19))}</td>
            <td><span class="pill ${r.status === "PASS" ? "pill-ok" : r.status === "FAIL" ? "pill-err" : "pill-warn"}">${esc(r.status || "-")}</span></td>
            <td class="mono">${esc(r.device_name)} <span class="muted">${esc(r.device_model)}</span></td>
            <td>${esc(r.profile_name)}</td>
            <td class="mono">${esc(r.file_mib)} MiB × ${esc(r.rounds)} 轮</td>
            <td>
              <button type="button" class="btn btn-sm" onclick="viewHistoryReport('${esc(r.id)}')">载入查看</button>
              <a class="btn btn-sm" href="/api/export/html?id=${encodeURIComponent(r.id)}" download>HTML</a>
              <a class="btn btn-sm" href="/api/export/json?id=${encodeURIComponent(r.id)}" download>JSON</a>
            </td>
          </tr>
        `).join("")
      : `<tr><td colspan="6" class="muted" style="text-align:center;padding:16px;">暂无历史测试报告</td></tr>`;
  } catch (_e) {}
}

async function viewHistoryReport(repId) {
  try {
    const res = await apiGet(`/api/reports/${encodeURIComponent(repId)}`);
    gActiveReport = res.report;
    updateExportLinks(repId);
    renderReportTables(res.report);
    renderKpisFromReport(res.report);
    switchTab("tab-results");
  } catch (err) {
    alert(`加载历史报告失败: ${err.message}`);
  }
}

function renderKpisFromReport(rep) {
  const rounds = (rep && rep.rounds) || [];
  let sw = [], sr = [], rw = [], rr = [], rp50 = [], wp99 = [], mr = [], mw = [], utils = [];
  let lastInt = (rep && rep.status) || "未运行";
  for (const entry of rounds) {
    if (entry.integrity) lastInt = entry.integrity;
    for (const st of entry.stage_order || []) {
      const d = entry[st.key];
      if (!d) continue;
      if (d.disk_util_pct != null) utils.push(Number(d.disk_util_pct));
      const isRand = Boolean(st.is_random);
      const sk = st.key || "";
      const dir = st.direction || "";
      const bkt = st.kpi_bucket || "";
      if (dir === "mixed" || sk.includes("mix")) {
        if (d.read_IOPS != null) mr.push(Number(d.read_IOPS));
        if (d.write_IOPS != null) mw.push(Number(d.write_IOPS));
      } else if (isRand && (bkt === "write" || dir === "write" || sk.includes("write"))) {
        rw.push(Number(d.IOPS || 0));
        if (d.p99_latency_ms != null) wp99.push(Number(d.p99_latency_ms));
      } else if (isRand && (bkt === "read" || dir === "read" || sk.includes("read"))) {
        rr.push(Number(d.IOPS || 0));
        if (d.p50_latency_ms != null) rp50.push(Number(d.p50_latency_ms));
      } else if (!isRand && (bkt === "write" || sk === "write")) {
        sw.push(Number(d["MiB/s"] || 0));
      } else if (!isRand && (bkt === "read" || sk === "read")) {
        sr.push(Number(d["MiB/s"] || 0));
      }
    }
  }
  const avg = (a) => (a.length ? a.reduce((x, y) => x + y, 0) / a.length : null);
  const swAvg = avg(sw);
  const srAvg = avg(sr);
  const maxUtil = utils.length ? Math.max(...utils) : null;
  document.getElementById("kpiSeqWrite").textContent = swAvg != null ? `${swAvg.toFixed(2)} MiB/s` : "--";
  document.getElementById("kpiSeqWriteSub").textContent = swAvg != null ? `折算 ${(swAvg * 1.048576).toFixed(1)} MB/s${maxUtil != null ? ` · 磁盘 util ${maxUtil.toFixed(1)}%` : ""}` : "折算 MB/s · 磁盘 util%";
  document.getElementById("kpiSeqRead").textContent = srAvg != null ? `${srAvg.toFixed(2)} MiB/s` : "--";
  document.getElementById("kpiSeqReadSub").textContent = srAvg != null ? `折算 ${(srAvg * 1.048576).toFixed(1)} MB/s` : "折算 MB/s";
  const wi = rw.length ? Math.round(Math.max(...rw)).toLocaleString() : "—";
  const ri = rr.length ? Math.round(Math.max(...rr)).toLocaleString() : "—";
  document.getElementById("kpiRndIops").textContent = rw.length || rr.length ? `${wi} / ${ri}` : "--";
  document.getElementById("kpiRndSub").textContent = `读 P50: ${fmtLatency(avg(rp50))} · 写 P99: ${fmtLatency(wp99.length ? Math.max(...wp99) : null)}`;
  const intEl = document.getElementById("kpiIntegrity");
  intEl.textContent = lastInt;
  intEl.style.color = lastInt === "PASS" ? "var(--good-fg)" : lastInt === "FAIL" ? "var(--bad-fg)" : "var(--warn-fg)";
  document.getElementById("kpiIntegritySub").textContent = mr.length ? `混合 7:3 IOPS: 读 ${Math.round(avg(mr))} / 写 ${Math.round(avg(mw) || 0)}` : "CRC32C 逐块校验 · 混合 7:3";
}

function renderGuidePanel() {
  if (!gMeta) return;
  const stdHtml = (gMeta.standards || []).map((s) => `
    <div class="guide-card">
      <h4>${esc(s.title)}</h4>
      <p><strong>实际意义：</strong>${esc(s.meaning)}</p>
      <p><strong>判定标准：</strong>${esc(s.criteria)}</p>
    </div>
  `).join("");

  const cmpRows = (gMeta.comparison || []).map(([dim, emmc, nvme]) => `
    <tr><td><strong>${esc(dim)}</strong></td><td>${esc(emmc)}</td><td>${esc(nvme)}</td></tr>
  `).join("");

  const glosRows = (gMeta.glossary || []).map((g) => `
    <tr><td><strong>${esc(g.param)}</strong></td><td>${esc(g.role)}<div class="muted" style="margin-top:3px;">${esc(g.detail)}</div></td></tr>
  `).join("");

  document.getElementById("guideContainer").innerHTML = `
    <div>
      <h3 style="margin-bottom:8px;color:var(--accent);">一、五项测试说明与判标</h3>
      <div style="display:flex;flex-direction:column;gap:8px;">${stdHtml}</div>
    </div>
    <div>
      <h3 style="margin-bottom:8px;color:var(--accent);">二、eMMC 5.1 与 PCIe NVMe 差异对照</h3>
      <div class="table-wrap"><table class="data-table"><thead><tr><th>对比维度</th><th>板载 eMMC 5.1</th><th>PCIe NVMe SSD</th></tr></thead><tbody>${cmpRows}</tbody></table></div>
    </div>
    <div>
      <h3 style="margin-bottom:8px;color:var(--accent);">三、核心参数与指标说明</h3>
      <div class="table-wrap"><table class="data-table"><thead><tr><th>参数 / 指标</th><th>作用与解读</th></tr></thead><tbody>${glosRows}</tbody></table></div>
    </div>
  `;
  initResizableTables();
}

function switchTab(tabId) {
  document.querySelectorAll(".subtab").forEach((b) => b.classList.toggle("active", b.dataset.tab === tabId));
  document.querySelectorAll(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === tabId));
}

// ---------------- 表格列宽鼠标拖拽 + 左侧面板宽度拖拽 ----------------
function initResizableTables() {
  const guide = document.getElementById("colResizeGuide");
  document.querySelectorAll("table.data-table").forEach((table) => {
    const ths = Array.from(table.querySelectorAll("thead th"));
    ths.forEach((th, idx) => {
      if (th.querySelector(".col-resizer")) return;
      const handle = document.createElement("span");
      handle.className = "col-resizer";
      handle.title = "拖动调节列宽";
      th.appendChild(handle);

      handle.addEventListener("mousedown", (ev) => {
        if (ev.button !== 0) return;
        ev.preventDefault();
        const curThs = Array.from(table.querySelectorAll("thead th"));
        if (!table.classList.contains("col-resized")) {
          const ws = curThs.map((el) => Math.max(54, Math.round(el.getBoundingClientRect().width)));
          curThs.forEach((el, i) => { el.style.width = `${ws[i]}px`; });
          table.style.width = `${ws.reduce((a, b) => a + b, 0)}px`;
          table.classList.add("col-resized");
        }
        const startX = ev.clientX;
        const startW = Math.round(curThs[idx].getBoundingClientRect().width);
        const startTableW = Math.round(table.getBoundingClientRect().width);
        const wrapRect = (table.parentElement || table).getBoundingClientRect();

        handle.classList.add("dragging");
        document.body.classList.add("col-resizing");
        if (guide) {
          guide.style.display = "block";
          guide.style.left = `${ev.clientX}px`;
          guide.style.top = `${wrapRect.top}px`;
          guide.style.height = `${wrapRect.height}px`;
        }

        const onMove = (mEv) => {
          const nextW = Math.max(52, Math.min(900, Math.round(startW + (mEv.clientX - startX))));
          curThs[idx].style.width = `${nextW}px`;
          const wrapW = table.parentElement ? table.parentElement.clientWidth : 0;
          table.style.width = `${Math.max(wrapW, startTableW + (nextW - startW))}px`;
          if (guide) guide.style.left = `${mEv.clientX}px`;
        };
        const onUp = () => {
          document.removeEventListener("mousemove", onMove);
          document.removeEventListener("mouseup", onUp);
          handle.classList.remove("dragging");
          document.body.classList.remove("col-resizing");
          if (guide) guide.style.display = "none";
        };
        document.addEventListener("mousemove", onMove);
        document.addEventListener("mouseup", onUp);
      });
    });
  });
}

function initPaneResizer() {
  const pane = document.getElementById("controlPane");
  const bar = document.getElementById("paneResizer");
  if (!pane || !bar) return;
  bar.addEventListener("mousedown", (ev) => {
    if (ev.button !== 0) return;
    ev.preventDefault();
    const startX = ev.clientX;
    const startW = pane.getBoundingClientRect().width;
    bar.classList.add("dragging");
    document.body.classList.add("col-resizing");
    const onMove = (mEv) => {
      pane.style.width = `${Math.max(295, Math.min(540, Math.round(startW + (mEv.clientX - startX))))}px`;
    };
    const onUp = () => {
      document.removeEventListener("mousemove", onMove);
      document.removeEventListener("mouseup", onUp);
      bar.classList.remove("dragging");
      document.body.classList.remove("col-resizing");
    };
    document.addEventListener("mousemove", onMove);
    document.addEventListener("mouseup", onUp);
  });
}

// ---------------- 启动 ----------------
document.addEventListener("DOMContentLoaded", async () => {
  updateThemeToggleButton();
  document.getElementById("sizeMibInput").addEventListener("input", updateSizeHint);
  initResizableTables();
  initPaneResizer();
  await Promise.all([loadHealth(), loadMeta(), refreshDevices(), loadHistoryReports()]);
  startHotplugWatcher();
  try {
    const st = await apiGet("/api/bench/status");
    applyStatus(st);
    if (st.running) ensurePolling();
  } catch (_e) {}
});
