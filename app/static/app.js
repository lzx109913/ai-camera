/* AI Camera dashboard – vanilla JS, no build step. */
console.info("[AI Camera] app.js v41 loaded");
const $ = (id) => document.getElementById(id);

const state = {
  running: false,
  camera_enabled: true,
  lastEventId: 0,
  eventsSig: "",
  recordsSig: "",
  day: "",
  busy: false,
  streamKey: 0,
  streamRetry: null,
  eventsExpanded: false,   // user toggled "show all events" (fold state)
  recordsExpanded: false,  // user toggled "show all recordings" (fold state)
  streaming: false,        // master on AND camera sub-switch on AND frames arriving
  switching: false,        // backend is rebuilding the pipeline after a switch
  switchKind: "",          // start | stop | camera_on | camera_off | audio
  switchSince: 0,           // when the current switch started (ms)
  switchStage: "",          // what the backend is doing right now
  switchWarned: false,
  timeoutWarned: false,
  optionBusy: false,
  cleanupBusy: false,
  limitBusy: false,
  confBusy: false,
  faceWarningBusy: false,
  detectBusy: false,
  talkPauseBusy: false,
  talking: false,           // walkie-talkie: button currently held, streaming mic
  talkReady: false,         // backend reports speaker output available
  previewEnabled: localStorage.getItem("aicam_preview") !== "0",  // 画面预览开关（关可省 CPU）
  activeRecording: "",      // filename currently being written to disk
  audioOnlyFile: "",        // audio-only recording in progress (camera off)
  degSig: "",               // degradation notices signature (avoid re-render)
  dismissedDeps: {},        // notices the user closed this session
  exiting: false,           // safe exit in progress: nothing else is touched
};

/* ------------------------------ helpers ------------------------------ */
function fmtBytes(n) {
  if (!n) return "0 B";
  const u = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return `${n >= 100 ? n.toFixed(0) : n.toFixed(1)} ${u[i]}`;
}

function fmtTime(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (isNaN(d)) return iso;
  const p = (x) => String(x).padStart(2, "0");
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

function fmtUptime(sec) {
  if (!sec) return "—";
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60);
  return h ? `${h}h ${m}m` : `${m}m ${sec % 60}s`;
}

function fmtLimit(gb) {
  const v = Number(gb) || 0.5;
  return v < 1 ? `${Math.round(v * 1000)} MB` : `${v} GB`;
}

function fmtSegment(mb) {
  const v = Number(mb) || 100;
  return v >= 1024 ? `${v / 1024}GB` : `${v}MB`;
}

/* 按数值匹配下拉选项（"1" 和 "1.0" 是同一个值） */
function syncSelect(sel, value) {
  const v = Number(value);
  if (!Number.isFinite(v)) return;
  const idx = [...sel.options].findIndex((o) => Number(o.value) === v);
  if (idx >= 0 && sel.selectedIndex !== idx) sel.selectedIndex = idx;
}

function toast(msg, ms = 2600) {
  const t = $("toast");
  t.textContent = msg;
  t.classList.add("show");
  clearTimeout(t._timer);
  t._timer = setTimeout(() => t.classList.remove("show"), ms);
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function api(path, opts = {}) {
  // 加超时：任何一次请求卡住都不能让页面停在“切换中/处理中”不动
  const { timeout = 12000, ...rest } = opts;
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeout);
  try {
    const res = await fetch(path, {
      headers: { "Content-Type": "application/json" },
      signal: ctrl.signal,
      ...rest,
    });
    if (!res.ok) {
      let detail = res.statusText;
      try { detail = (await res.json()).detail || detail; } catch (_) {}
      throw new Error(detail || `HTTP ${res.status}`);
    }
    return res.headers.get("content-type")?.includes("json") ? res.json() : res.text();
  } catch (e) {
    if (e && e.name === "AbortError") throw new Error("请求超时，请稍后重试");
    throw e;
  } finally {
    clearTimeout(timer);
  }
}

/* ------------------------------ live view ------------------------------ */
function startStream() {
  const img = $("live");
  clearTimeout(state.streamRetry);
  state.streamKey += 1;
  img.src = `/stream.mjpg?k=${state.streamKey}&t=${Date.now()}`;
  $("videoWrap").classList.add("on");
}

function stopStream() {
  clearTimeout(state.streamRetry);
  const img = $("live");
  img.removeAttribute("src");
  $("videoWrap").classList.remove("on");
}

$("live").addEventListener("error", () => {
  if (!state.running) return;
  state.streamRetry = setTimeout(startStream, 2500);
});

/* ------------------------------ status ------------------------------ */
async function refreshStatus() {
  if (state.exiting) return;     // the exit overlay owns the page now
  try {
    const s = await api("/api/status");
    if (state.exiting) return;
    const wasRunning = state.running;
    const wasStreaming = state.streaming;
    state.running = s.running;
    state.camera_enabled = s.camera_enabled !== false;
    // 切换计时：后端如果异常卡住，前端最多显示一段时间，之后一律按"已结束"处理，
    // 界面绝不会永远停在"正在切换摄像头"上。开/关总开关要开关摄像头和收尾录像，
    // 给的时间比单纯切录音长一些。
    const rawKind = s.switch_kind || "";
    const limitSec = (rawKind === "start" || rawKind === "stop") ? 60 : 30;
    if (s.switching && !state.switchSince) state.switchSince = Date.now();
    if (!s.switching) state.switchSince = 0;
    const waited = s.switching && state.switchSince
      ? (Date.now() - state.switchSince) / 1000 : 0;
    state.switching = !!s.switching && waited < limitSec;
    state.switchKind = state.switching ? rawKind : "";
    state.switchStage = state.switching ? (s.switch_stage || "") : "";
    if (s.switching && waited >= limitSec && !state.switchWarned) {
      state.switchWarned = true;
      toast("切换耗时异常，可关闭总开关后重新开启", 6000);
    }
    if (s.switch_timeout && !state.timeoutWarned) {
      state.timeoutWarned = true;
      toast("上次切换超时，已自动复位；若画面没回来请重新开启监控", 6000);
    }
    // 摄像头真正出图后才拉流：以前一开启就是黑屏干等，看起来像"打不开"。
    // 只切录音时摄像头不停，画面不中断。
    const cam = s.camera || {};
    const camReady = cam.status === "running" && (cam.frames || 0) > 3;
    const switchingCam = state.switching && state.switchKind !== "audio";
    // 预览开关关掉时不拉流：后端 PreviewStreamer 因无消费者自动停编码（省 CPU），
    // 但录像和检测完全不受影响。
    state.streaming = !!(s.running && s.camera_enabled && state.previewEnabled
      && (camReady || wasStreaming) && !switchingCam);

    $("toggle").checked = s.running;
    if (!state.optionBusy) {
      $("cameraToggle").checked = s.camera_enabled !== false;
      $("audioToggle").checked = !!s.audio_enabled;
    }
    if (!state.detectBusy) {
      const detectOn = s.person_detect_enabled !== false;
      $("personDetectToggle").checked = detectOn;
      $("detectHint").textContent = detectOn
        ? "检测人像/人脸、记录事件（关闭可省 CPU）"
        : "已关闭：不检测、不记事件，仅连续录像";
    }
    if (!state.talkPauseBusy) {
      const pauseOn = s.pause_detect_on_talk !== false;
      $("talkPauseToggle").checked = pauseOn;
      $("talkPauseHint").textContent = s.detect_paused_by_talk
        ? "对讲中已暂停检测 · 结束对讲自动恢复"
        : (pauseOn ? "对讲期间暂停检测，防止卡顿（默认开启）" : "已关闭：对讲时检测继续运行");
    }
    if (!state.faceWarningBusy) {
      $("faceWarningToggle").checked = !!s.face_warning_enabled;
      $("faceWarningHint").textContent = s.face_warning_enabled
        ? "检测到新的人脸时自动播报警示语"
        : "检测到人脸时播报警示语（默认关闭）";
    }
    // 切换期间麦克风状态还在变化，显示"正在处理"，不把切换中的瞬间当成不可用
    const audioHint = s.audio_pending
      ? "正在启动录音…"
      : (s.audio_active
        ? "麦克风已连接"
        : (s.audio_enabled ? "麦克风不可用 · 无声录像" : "已关闭 · 无声录像"));
    $("audioDeviceHint").textContent = audioHint;

    const cleanupMode = s.cleanup_mode || "low_space";
    const limit = fmtLimit(s.min_free_gb);
    const confPct = Math.round((s.person_conf || 0.65) * 100);
    if (!state.cleanupBusy) $("cleanupMode").value = cleanupMode;
    if (!state.limitBusy) syncSelect($("minFreeGb"), s.min_free_gb);
    if (!state.confBusy) syncSelect($("personConf"), s.person_conf);
    if (!state.segmentBusy) syncSelect($("segmentMb"), s.record_max_file_mb);
    $("cleanupHint").textContent = cleanupMode === "overwrite"
      ? "空间不足时自动覆盖最旧录像"
      : "空间不足时删除最旧一天";
    $("limitHint").textContent = cleanupMode === "overwrite"
      ? `剩余低于 ${limit} 时自动覆盖最旧录像（不提示）`
      : `剩余低于 ${limit} 时提示并删除最旧一天`;
    $("confHint").textContent = `人像把握 ≥ ${confPct}% 才记录事件`;
    const segmentMb = Number(s.record_max_file_mb) || 100;
    $("segmentHint").textContent = `每满 ${fmtSegment(segmentMb)} 一段 · 段越小断电丢失越少`;

    $("statePill").classList.toggle("on", s.running);
    const audioOnly = !!(s.running && s.camera_enabled === false && s.audio_enabled);
    // 后端告诉页面此刻在做哪一种切换，开/关/切录音各有各的文案
    const kind = state.switching ? state.switchKind : "";
    const stageText = state.switchStage ? ` · ${state.switchStage}` : "";
    $("stateText").textContent = kind === "start" ? `正在开启监控${stageText}`
      : kind === "stop" ? `正在关闭监控${stageText}`
      : !s.running ? "已停止"
      : (state.switching
        ? (kind === "audio" ? `正在切换录音${stageText}`
          : `${kind === "camera_on" ? "正在打开" : "正在关闭"}摄像头${stageText}`)
        : (audioOnly ? "仅录音中 · 摄像头已关"
          : (s.camera_enabled === false ? "监控中 · 摄像头已关" : "监控中")));
    $("startBtn").textContent = s.running ? "监控运行中" : "开启监控";
    $("startBtn").style.display = s.running ? "none" : "";
    // 对讲按钮完全独立于录像/总开关/预览：对讲走独立的 WebSocket + 后端扬声器，
    // 与是否录像无关。关闭总开关或录像后仍要能对讲，所以按钮始终显示。
    $("talkBtn").classList.add("show");
    // 预览被手动关闭（但监控在跑）：offline 覆盖层显示"开启预览"，不显示"开启监控"
    const previewPaused = !!(s.running && s.camera_enabled !== false
      && !state.previewEnabled && !state.switching && !audioOnly);
    $("previewOnBtn").hidden = !previewPaused;
    const stageIn = state.switchStage ? `（${state.switchStage}）` : "";
    const audioOn = !!s.audio_enabled;
    if (state.switching) {
      const tail = waited >= 3
        ? `（已用时 ${Math.floor(waited)} 秒；超过 ${limitSec} 秒仍未完成，可关闭总开关再重新开启）` : "";
      if (kind === "start") {
        $("offlineTitle").textContent = `正在开启监控${stageIn}`;
        $("offlineDesc").textContent = "正在打开摄像头并开始录像，画面马上回来。" + tail;
      } else if (kind === "stop") {
        $("offlineTitle").textContent = `正在关闭监控${stageIn}`;
        $("offlineDesc").textContent = "正在保存录像并停止监控，稍候。" + tail;
      } else if (kind === "camera_on") {
        $("offlineTitle").textContent = `正在打开摄像头${stageIn}`;
        $("offlineDesc").textContent = "正在重新打开摄像头，实时画面马上回来。" + tail;
      } else if (kind === "audio") {
        $("offlineTitle").textContent = `正在切换录音${stageIn}`;
        $("offlineDesc").textContent = "摄像头画面不中断，正在用新的录音设置重新开始录像文件。" + tail;
      } else if (audioOn && kind === "camera_off") {
        $("offlineTitle").textContent = `正在关闭摄像头${stageIn}`;
        $("offlineDesc").textContent = "画面采集和录像正在停止，录像文件会保存好；之后只保留录音，不会再有画面。" + tail;
      } else {
        $("offlineTitle").textContent = `正在关闭监控${stageIn}`;
        $("offlineDesc").textContent = "摄像头和录音都已关闭，正在保存录像并停止监控。" + tail;
      }
    } else if (!s.running) {
      $("offlineTitle").textContent = "监控已关闭";
      $("offlineDesc").textContent = "开启后摄像头将持续录像，并在检测到人像时自动截图留证。";
    } else if (audioOnly) {
      $("offlineTitle").textContent = "摄像头已单独关闭";
      $("offlineDesc").textContent = "当前只使用麦克风录音，不采集画面；打开上方下拉菜单中的“摄像头 / 录像”开关即可恢复画面。";
    } else if (previewPaused) {
      $("offlineTitle").textContent = "画面预览已关闭";
      $("offlineDesc").textContent = "为节省 CPU 已停止画面预览；录像和事件检测仍在正常运行。点下方按钮恢复实时画面。";
    } else {
      $("offlineTitle").textContent = "正在连接实时画面…";
      $("offlineDesc").textContent = cam.error
        ? `摄像头未就绪：${cam.error}。可关闭“摄像头 / 录像”开关再打开重试。`
        : "摄像头启动后画面会自动出现，不用刷新；若长时间没有画面，请关闭总开关再重新开启。";
    }

    if (state.streaming && !wasStreaming) startStream();
    if (!state.streaming && wasStreaming) stopStream();
    if (s.running !== wasRunning || state.streaming !== wasStreaming) {
      state.recordsSig = "";  // refresh live badge / play button on state change
      loadRecordings();
    }

    const det = s.detector || {};
    const rec = s.recording || {};
    const st = s.storage || {};

    const camActive = s.running && s.camera_enabled !== false && cam.status === "running";
    $("mCamState").textContent = camActive
      ? "正常"
      : (state.switching ? "切换中…"
        : (!s.running ? "关闭" : (s.camera_enabled === false ? "已单独关闭" : cam.status)));
    $("mRes").textContent = camActive && cam.width ? `${cam.width}×${cam.height}` : "—";
    $("mFps").textContent = camActive ? `${cam.fps || 0} fps` : "—";
    $("mLat").textContent = det.latency_ms ? `${det.latency_ms} ms` : "—";
    $("mUptime").textContent = s.running ? fmtUptime(s.uptime_seconds) : "—";
    $("mModel").textContent = det.model || "—";

    $("tPersons").textContent = s.running ? (det.persons || 0) : 0;
    $("tFaces").textContent = `人脸 ${s.running ? (det.faces || 0) : 0}`;
    $("tEvents").textContent = s.events_today || 0;
    $("tActive").textContent = rec.event_active ? `事件 #${rec.active_event_id} 进行中` : "无进行中事件";
    $("tRecSize").textContent = fmtBytes(rec.segment_bytes || 0);
    $("tRecFile").textContent = rec.file || "未录制";
    state.activeRecording = rec.file || "";
    const ar = s.audio_recording || {};
    state.audioOnlyFile = ar.active ? (ar.file || "") : "";
    renderRecordHint();
    $("tDisk").textContent = fmtBytes(st.disk_free_bytes || 0);
    $("tRetention").textContent = (cleanupMode === "overwrite"
      ? "空间不足时覆盖最旧录像" : "空间不足时删最旧一天")
      + ` · 已用 ${fmtBytes(st.used_bytes || 0)}`;

    if (!s.running) $("mUptime").textContent = "—";

    renderDegradations(s.degradations || []);

    // refresh lists when a new event lands
    if ((s.events_today || 0) !== state.lastEventCount) {
      state.lastEventCount = s.events_today || 0;
      loadEvents();
      loadRecordings();
    }
  } catch (e) {
    $("statePill").classList.remove("on");
    $("stateText").textContent = "连接断开";
  }
}

/* ------------------------------ degradations ------------------------------ */
/* 后端检测到自动降级/异常时给出提示；仅在新出现时弹一次 toast，用户可关闭。 */
function renderDegradations(list) {
  const box = $("degradations");
  if (!box) return;
  const visible = list.filter((d) => !state.dismissedDeps[d.title]);
  const sig = JSON.stringify(visible.map((d) => [d.level, d.title, d.detail]));

  // 新出现的提示弹一次（关闭过的不再弹）
  const known = state.degKnown || new Set();
  const fresh = visible.find((d) => !known.has(d.title));
  list.forEach((d) => known.add(d.title));
  state.degKnown = known;
  if (fresh && state.degSig) {
    const icon = fresh.level === "error" ? "⚠" : (fresh.level === "warn" ? "!" : "i");
    toast(`${icon} ${fresh.title} · ${fresh.detail}`, 5200);
  }
  state.degSig = sig;

  if (!visible.length) {
    box.hidden = true;
    box.innerHTML = "";
    return;
  }
  box.hidden = false;
  const iconFor = (level) => (level === "error" ? "!" : (level === "warn" ? "!" : "i"));
  box.innerHTML = visible.map((d, i) => `
    <div class="deg ${d.level}" role="status">
      <span class="deg-icon">${iconFor(d.level)}</span>
      <div class="deg-body">
        <span class="deg-title">${d.title}</span>
        <span class="deg-detail"> · ${d.detail}</span>
      </div>
      <button class="deg-close" type="button" data-deg="${i}" title="关闭提示">×</button>
    </div>`).join("");
  box.querySelectorAll(".deg-close").forEach((btn) => {
    btn.addEventListener("click", () => {
      const d = visible[Number(btn.dataset.deg)];
      if (!d) return;
      state.dismissedDeps[d.title] = true;
      renderDegradations(list);
    });
  });
}

/* ------------------------------ toggle ------------------------------ */
/* 开/关总开关的请求都是立即返回的（摄像头、录像的启停在后台做），
   所以这里只等很短时间：开关不会被禁用太久，连点也不会被吞掉。 */
async function setMonitoring(on) {
  if (state.busy) return;
  state.busy = true;
  const t = $("toggle");
  t.disabled = true;
  try {
    await api(`/api/monitor/${on ? "start" : "stop"}`, { method: "POST", timeout: 15000 });
    toast(on ? "正在开启监控，画面马上回来…" : "正在关闭监控，保存录像…");
    if (!on) stopStream();
    state.switchSince = 0;
    state.switchWarned = false;
  } catch (e) {
    t.checked = !on;
    toast(`操作失败：${e.message}`, 4000);
  } finally {
    state.busy = false;
    t.disabled = state.exiting;
    refreshStatus();
  }
}

$("toggle").addEventListener("change", (e) => setMonitoring(e.target.checked));
$("startBtn").addEventListener("click", () => setMonitoring(true));

/* 画面预览开关：只停/起 MJPEG 拉流，不动录像和检测。
   关闭后前端不再取流，后端 PreviewStreamer 无消费者会自动停编码（省 CPU）。 */
function setPreview(on) {
  state.previewEnabled = !!on;
  try { localStorage.setItem("aicam_preview", on ? "1" : "0"); } catch (_) {}
  toast(state.previewEnabled ? "已开启画面预览" : "已关闭画面预览 · 录像和检测继续运行");
  // startStream/stopStream 由 refreshStatus 里的 streaming 状态转换统一驱动，
  // 避免这里直接调用导致流被启动/停止两次。
  refreshStatus();
}
$("previewBtn").addEventListener("click", () => setPreview(false));
$("previewOnBtn").addEventListener("click", () => setPreview(true));

/* ------------------------------ independent switches ------------------------------ */
// 串行队列：连续快速切换两个子开关时，不能再因为 optionBusy 直接丢弃第二次
// 点击——那会导致"两个都关了但总开关没关"。后续点击排队，逐个执行。
let independentChain = Promise.resolve();
function setIndependent(kind, on) {
  independentChain = independentChain.then(() => setIndependentNow(kind, on));
  return independentChain;
}
async function setIndependentNow(kind, on) {
  state.optionBusy = true;
  const input = $(kind === "camera" ? "cameraToggle" : "audioToggle");
  input.disabled = true;
  // 保护：无论请求结果如何，25 秒后一定恢复控件，避免"点了没反应"假死
  const guard = setTimeout(() => {
    state.optionBusy = false;
    input.disabled = state.exiting;
    toast("设置请求超时，已恢复开关；请重试", 5000);
  }, 25000);
  try {
    const key = kind === "camera" ? "camera_enabled" : "audio_enabled";
    const s = await api(`/api/monitor/options?${key}=${on}`, { method: "POST", timeout: 20000 });
    await refreshStatus();
    const bothOff = s.camera_enabled === false && !s.audio_enabled;
    if (!s.running) {
      toast(bothOff && !on
        ? "摄像头和录音都已关闭，监控保持关闭"
        : `${kind === "camera" ? "摄像头" : "录音"}设置已保存，开启总开关后生效`);
    } else if (bothOff && !on) {
      toast("摄像头和录音都已关闭，监控已自动停止");
    } else if (kind === "camera") {
      toast(on ? "摄像头已开启，画面正在恢复…" : "摄像头和录像已单独关闭");
    } else if (on && s.running) {
      // 录音是在后台重新启动的，请求刚返回时麦克风还没开始采集。等后台切换
      // 结束、麦克风真的写入声音之后再给结果，否则每次打开录音都会先误报一次
      // "麦克风不可用"。
      toast("录音已开启，正在重新开始录音…", 2500);
      audioOutcomeToast();
    } else {
      toast(on ? "录音已开启" : "录音已关闭，录像仍继续");
    }
  } catch (e) {
    input.checked = !on;
    toast(`设置失败：${e.message}`, 4000);
  } finally {
    clearTimeout(guard);
    state.optionBusy = false;
    input.disabled = state.exiting;
  }
}

async function setFaceWarning(on) {
  if (state.optionBusy || state.faceWarningBusy || state.exiting) return;
  state.faceWarningBusy = true;
  const input = $("faceWarningToggle");
  input.disabled = true;
  try {
    const s = await api(`/api/monitor/options?face_warning_enabled=${on}`,
                        { method: "POST", timeout: 15000 });
    $("faceWarningToggle").checked = !!s.face_warning_enabled;
    $("faceWarningHint").textContent = on
      ? "检测到新的人脸时自动播报警示语"
      : "检测到人脸时播报警示语（默认关闭）";
    toast(on ? "人脸提示音已开启（播放本地语音文件）" : "人脸提示音已关闭", 3500);
  } catch (e) {
    input.checked = !on;
    toast(`设置失败：${e.message}`, 4000);
    await refreshStatus();
  } finally {
    state.faceWarningBusy = false;
    input.disabled = state.exiting;
  }
}

async function setPersonDetect(on) {
  if (state.optionBusy || state.detectBusy || state.exiting) return;
  state.detectBusy = true;
  const input = $("personDetectToggle");
  input.disabled = true;
  try {
    const s = await api(`/api/monitor/options?person_detect_enabled=${on}`,
                        { method: "POST", timeout: 15000 });
    const applied = s.person_detect_enabled !== false;
    input.checked = applied;
    $("detectHint").textContent = applied
      ? "检测人像/人脸、记录事件（关闭可省 CPU）"
      : "已关闭：不检测、不记事件，仅连续录像";
    toast(applied ? "人像检测已开启" : "人像检测已关闭（仍持续录像）", 3500);
  } catch (e) {
    input.checked = !on;
    toast(`设置失败：${e.message}`, 4000);
    await refreshStatus();
  } finally {
    state.detectBusy = false;
    input.disabled = state.exiting;
  }
}

async function setTalkPause(on) {
  if (state.optionBusy || state.talkPauseBusy || state.exiting) return;
  state.talkPauseBusy = true;
  const input = $("talkPauseToggle");
  input.disabled = true;
  try {
    const s = await api(`/api/monitor/options?pause_detect_on_talk=${on}`,
                        { method: "POST", timeout: 15000 });
    const applied = s.pause_detect_on_talk !== false;
    input.checked = applied;
    $("talkPauseHint").textContent = applied
      ? "对讲期间暂停检测，防止卡顿（默认开启）"
      : "已关闭：对讲时检测继续运行";
    toast(applied ? "对讲时将暂停人像检测（结束自动恢复）" : "对讲时人像检测将保持开启", 3500);
  } catch (e) {
    input.checked = !on;
    toast(`设置失败：${e.message}`, 4000);
    await refreshStatus();
  } finally {
    state.talkPauseBusy = false;
    input.disabled = state.exiting;
  }
}

let audioOutcomeToken = 0;
async function audioOutcomeToast() {
  // 等后台切换结束、麦克风真的在采集之后再给最终提示（最多等 25 秒）
  const token = ++audioOutcomeToken;
  const deadline = Date.now() + 25000;
  let waiting = false;
  while (Date.now() < deadline) {
    await new Promise((r) => setTimeout(r, 500));
    if (state.exiting) return;                 // 退出接管了页面，不再提示
    if (token !== audioOutcomeToken) return;   // 期间又操作了，由后一次负责提示
    let s;
    try {
      s = await api("/api/status");
    } catch (e) {
      continue;
    }
    if (!s.audio_enabled) return;              // 已经又被关掉，不再提示
    if (s.switching || s.audio_pending) {     // 还在切换，或麦克风还没出声
      waiting = true;
      continue;
    }
    toast(s.audio_active
      ? "录音已恢复，麦克风正在采集声音"
      : (s.audio_error
        ? `录音不可用：${s.audio_error}`
        : "录音已开启，但没有在采集声音，仍为无声录像"), 5000);
    return;
  }
  if (waiting) toast("录音已开启，麦克风响应较慢（机器忙时会慢一些），正在自动重试", 5000);
}

function bindChoice(id, key, busyKey, okMsg) {
  $(id).addEventListener("change", async (e) => {
    if (state[busyKey]) return;
    state[busyKey] = true;
    const sel = e.target;
    sel.disabled = true;
    const value = sel.value;
    try {
      await api(`/api/monitor/options?${key}=${encodeURIComponent(value)}`, { method: "POST", timeout: 20000 });
      await refreshStatus();
      toast(okMsg(value));
    } catch (err) {
      toast(`设置失败：${err.message}`, 4000);
      await refreshStatus();
    } finally {
      state[busyKey] = false;
      sel.disabled = false;
    }
  });
}

bindChoice("minFreeGb", "min_free_gb", "limitBusy",
  (v) => `清理阈值已改为 ${fmtLimit(v)}`);
bindChoice("personConf", "person_conf", "confBusy",
  (v) => `事件置信度已改为 ${Math.round(Number(v) * 100)}%`);
bindChoice("segmentMb", "record_max_file_mb", "segmentBusy",
  (v) => `录像分段已改为每 ${fmtSegment(v)} 一段（从下一段起生效）`);

$("cameraToggle").addEventListener("change", (e) => setIndependent("camera", e.target.checked));
$("audioToggle").addEventListener("change", (e) => setIndependent("audio", e.target.checked));
$("faceWarningToggle").addEventListener("change", (e) => setFaceWarning(e.target.checked));
$("personDetectToggle").addEventListener("change", (e) => setPersonDetect(e.target.checked));
$("talkPauseToggle").addEventListener("change", (e) => setTalkPause(e.target.checked));

$("cleanupMode").addEventListener("change", async (e) => {
  if (state.cleanupBusy) return;
  state.cleanupBusy = true;
  const sel = e.target;
  sel.disabled = true;
  const mode = sel.value;
  try {
    await api(`/api/monitor/options?cleanup_mode=${encodeURIComponent(mode)}`, { method: "POST", timeout: 20000 });
    await refreshStatus();
    toast(mode === "overwrite"
      ? "已切换：空间不足时自动覆盖最旧录像，不再提示空间不足"
      : "已切换：空间不足时删除最旧一天");
  } catch (err) {
    toast(`切换失败：${err.message}`, 4000);
    await refreshStatus();
  } finally {
    state.cleanupBusy = false;
    sel.disabled = false;
  }
});

const switchMenuBtn = $("switchMenuBtn");
const switchMenu = $("switchMenu");
const switchMenuWrap = document.querySelector(".switch-menu-wrap");
switchMenuBtn.addEventListener("click", (e) => {
  e.stopPropagation();
  const open = switchMenu.hidden;
  switchMenu.hidden = !open;
  switchMenuBtn.setAttribute("aria-expanded", String(open));
});
document.addEventListener("click", (e) => {
  if (switchMenuWrap && !switchMenuWrap.contains(e.target)) {
    switchMenu.hidden = true;
    switchMenuBtn.setAttribute("aria-expanded", "false");
  }
});

/* ------------------------------ events ------------------------------ */
async function loadEvents() {
  if (state.exiting) return;
  try {
    const q = state.day ? `?day=${encodeURIComponent(state.day)}&limit=120` : "?limit=120";
    const data = await api(`/api/events${q}`);
    const sig = JSON.stringify(data.events.map((e) => [e.id, e.clip, e.duration]));
    if (sig === state.eventsSig) return;
    state.eventsSig = sig;
    renderEvents(data.events);
    renderDays(data.days || []);
  } catch (e) { /* keep old list */ }
}

function renderEvents(events) {
  const box = $("events");
  if (!events.length) {
    box.innerHTML = `<div class="empty">暂无事件 · 开启监控后检测到人像会自动记录</div>`;
    $("foldEventsBtn").hidden = true;
    $("foldMoreBtn").hidden = true;
    return;
  }
  box.innerHTML = events.map((e) => {
    const img = e.has_snapshot ? `/api/events/${e.id}/snapshot` : "";
    const dur = e.duration ? `${e.duration}s` : (e.ended_at ? "—" : "进行中");
    return `<div class="event" data-id="${e.id}">
      ${img ? `<img loading="lazy" src="${img}" alt="事件 ${e.id}">`
            : `<div style="aspect-ratio:16/9;display:grid;place-items:center;color:#475569;font-size:12px">无截图</div>`}
      <div class="info">
        <span class="time">${fmtTime(e.started_at)}</span>
        <span class="tags">
          <span class="tag">人 ${e.persons || 1}</span>
          ${e.faces ? `<span class="tag face">脸 ${e.faces}</span>` : ""}
          ${e.has_clip ? `<span class="tag clip">${e.clip ? dur : "片段"}</span>` : ""}
        </span>
      </div>
    </div>`;
  }).join("");

  box.querySelectorAll(".event").forEach((el) => {
    el.addEventListener("click", () => openEvent(Number(el.dataset.id)));
  });
  applyEventFold();
}

/* Keep at most two rows visible unless the user expands. Column count is
   responsive (auto-fill), so derive it from the rendered grid instead of a
   hard-coded number. */
function applyEventFold() {
  const box = $("events");
  const cards = [...box.querySelectorAll(".event")];
  const foldBtn = $("foldEventsBtn");
  const moreBtn = $("foldMoreBtn");
  cards.forEach((c) => c.classList.remove("fold-hidden"));

  if (cards.length < 2) {
    foldBtn.hidden = true; moreBtn.hidden = true;
    return;
  }
  const cols = getComputedStyle(box).gridTemplateColumns.split(" ").filter(Boolean).length || 1;
  const twoRows = cols * 2;
  const hidden = cards.length - twoRows;

  foldBtn.hidden = hidden <= 0;
  foldBtn.textContent = state.eventsExpanded ? "收起" : "展开";
  if (hidden > 0 && !state.eventsExpanded) {
    cards.slice(twoRows).forEach((c) => c.classList.add("fold-hidden"));
    moreBtn.hidden = false;
    $("foldMoreCount").textContent = `(${hidden})`;
  } else {
    moreBtn.hidden = true;
  }
}

function toggleEventFold() {
  state.eventsExpanded = !state.eventsExpanded;
  applyEventFold();
}

$("foldEventsBtn").addEventListener("click", toggleEventFold);
$("foldMoreBtn").addEventListener("click", toggleEventFold);

function renderDays(days) {
  const sel = $("dayFilter");
  const current = state.day;
  if (sel.dataset.sig === JSON.stringify(days.map((d) => [d.day, d.events]))) return;
  sel.dataset.sig = JSON.stringify(days.map((d) => [d.day, d.events]));
  sel.innerHTML = `<option value="">全部日期</option>` +
    days.map((d) => `<option value="${d.day}">${d.day} (${d.events})</option>`).join("");
  sel.value = current;
}

$("dayFilter").addEventListener("change", (e) => {
  state.day = e.target.value;
  loadEvents();
});

async function openEvent(id) {
  try {
    const ev = await api(`/api/events/${id}`);
    const html = `
      <h4>事件 #${ev.id} · ${fmtTime(ev.started_at)}</h4>
      <div class="row">
        <span>人数 ${ev.persons || 1}</span>
        <span>人脸 ${ev.faces || 0}</span>
        <span>持续 ${ev.duration ? ev.duration + " 秒" : "进行中"}</span>
        <span>置信度 ${ev.score ? ev.score.toFixed(2) : "—"}</span>
        <span>结束 ${fmtTime(ev.ended_at)}</span>
      </div>
      ${ev.clip ? `<video controls autoplay muted loop src="/api/events/${id}/clip"></video>` : ""}
      ${ev.snapshot ? `<img src="/api/events/${id}/snapshot" alt="snapshot" style="margin-top:${ev.clip ? "12px" : "0"}">` : ""}`;
    $("modalContent").innerHTML = html;
    $("modal").classList.add("open");
  } catch (e) {
    toast(`打开事件失败：${e.message}`);
  }
}

/* ------------------------------ recordings ------------------------------ */
async function loadRecordings() {
  if (state.exiting) return;
  try {
    const data = await api("/api/recordings");
    const sig = JSON.stringify(data.files.map((f) => [f.name, f.size]));
    if (sig === state.recordsSig) return;
    state.recordsSig = sig;
    renderRecords(data.files);
    renderStorage(data.storage);
  } catch (e) { /* ignore */ }
}

/* 录音模式下正在写入的是临时文件 *.video.mp4，展示时按正式名字显示 */
function prettyName(name) {
  return String(name || "").replace(/\.video\.mp4$/i, ".mp4");
}

function renderRecordHint() {
  const hint = $("recHint");
  if (!hint) return;
  if (state.switching) {
    hint.textContent = state.switchStage ? `正在切换 · ${state.switchStage}` : "正在切换…";
  } else if (state.activeRecording && state.streaming) {
    const name = prettyName(state.activeRecording.split(/[\\/]/).pop());
    hint.innerHTML = `<span class="rec-live" title="标准 MP4 需写完索引才能播放">● <b>${name}</b> 录制中·暂不可回放</span>`;
  } else if (state.audioOnlyFile) {
    hint.textContent = `仅录音中 · ${prettyName(state.audioOnlyFile.split(/[\\/]/).pop())}`;
  } else {
    hint.textContent = state.streaming ? "录制中"
      : (state.running ? (state.camera_enabled === false ? "摄像头已关闭" : "等待画面…") : "");
  }
}

function renderRecords(files) {
  const box = $("records");
  if (!files.length) {
    box.innerHTML = `<div class="empty">暂无录像文件</div>`;
    return;
  }
  // status path may be "recordings\\2026-12-04.mp4" while list uses bare name
  const active = (state.activeRecording || "").split(/[\\/]/).pop();
  box.innerHTML = files.map((f) => {
    const isLive = state.streaming && f.name === active;
    return `
    <div class="record${isLive ? " live" : ""}">
      <span class="name">${f.kind === "audio" ? `<span class="tag audio">录音</span> ` : ""}${prettyName(f.name)}${isLive ? ` <span class="badge-live">录制中</span>` : ""}</span>
      <span class="size">${fmtBytes(f.size)}</span>
      ${isLive
        ? `<button class="play live-play" data-live="1">看实时画面</button>`
        : `<button class="play" data-name="${f.name}" data-kind="${f.kind || "video"}">${f.kind === "audio" ? "播放录音" : "播放"}</button>`}
    </div>`;
  }).join("");
  box.querySelectorAll(".play").forEach((b) => {
    if (b.dataset.live) {
      b.addEventListener("click", () => {
        startStream();
        $("videoWrap").scrollIntoView({ behavior: "smooth", block: "center" });
        toast("正在显示实时画面；此文件录制完成后即可回放");
      });
    } else {
      b.addEventListener("click", () => openRecording(b.dataset.name, b.dataset.kind));
    }
  });
  renderRecordHint();
  applyRecordFold();
}

/* Keep the newest five recordings visible; older ones are folded. */
function applyRecordFold() {
  const box = $("records");
  const rows = [...box.querySelectorAll(".record")];
  const foldBtn = $("foldRecordsBtn");
  const moreBtn = $("foldMoreRecordsBtn");
  rows.forEach((r) => r.classList.remove("fold-hidden"));

  const keep = 5;
  const hidden = Math.max(0, rows.length - keep);
  foldBtn.hidden = hidden <= 0;
  foldBtn.textContent = state.recordsExpanded ? "收起" : "展开";
  if (hidden > 0 && !state.recordsExpanded) {
    rows.slice(keep).forEach((r) => r.classList.add("fold-hidden"));
    moreBtn.hidden = false;
    $("foldMoreRecordsCount").textContent = `(${hidden})`;
  } else {
    moreBtn.hidden = true;
  }
}

function toggleRecordFold() {
  state.recordsExpanded = !state.recordsExpanded;
  applyRecordFold();
}

$("foldRecordsBtn").addEventListener("click", toggleRecordFold);
$("foldMoreRecordsBtn").addEventListener("click", toggleRecordFold);

function renderStorage(st) {
  if (!st) return;
  const days = (st.days || []).filter((d) => d.bytes > 0);
  const total = days.reduce((a, d) => a + d.bytes, 0) || 1;
  const colors = ["#22d3ee", "#38bdf8", "#818cf8", "#a78bfa", "#f472b6", "#fb923c", "#facc15"];
  const bar = days.map((d, i) => {
    const pct = (d.bytes / total) * 100;
    return `<span style="width:${pct}%;background:${colors[i % colors.length]}" title="${d.date}"></span>`;
  }).join("");
  const legend = days.map((d, i) =>
    `<span><i style="background:${colors[i % colors.length]}"></i>${d.date} · ${fmtBytes(d.bytes)} · ${d.events || 0} 事件</span>`
  ).join("");
  $("storage").innerHTML = `
    <div class="storage-bar">${bar}</div>
    <div class="storage-legend">${legend || `<span>还没有录像数据</span>`}</div>`;
}

async function openRecording(name, kind) {
  const url = `/api/recordings/${encodeURIComponent(name)}`;
  const player = kind === "audio"
    ? `<audio controls autoplay src="${url}"></audio>`
    : `<video controls autoplay src="${url}"></video>`;
  $("modalContent").innerHTML = `
    <h4>${name}</h4>
    ${player}
    <div class="row"><a href="${url}" download
      style="color:#67e8f9">下载文件</a></div>`;
  $("modal").classList.add("open");
}

/* ------------------------------ misc ------------------------------ */
/* 统一入口：打开录像文件实际存储目录，不改变任何文件的存储位置。 */
$("openStorageBtn").addEventListener("click", async () => {
  try {
    await api("/api/storage/open", { method: "POST" });
    toast("已打开录像文件存储位置");
  } catch (e) {
    toast(`打开失败：${e.message}`, 4000);
  }
});

$("modalClose").addEventListener("click", () => {
  $("modal").classList.remove("open");
  $("modalContent").innerHTML = "";
});
$("modal").addEventListener("click", (e) => {
  if (e.target === $("modal")) $("modalClose").click();
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") $("modalClose").click();
});

$("refreshBtn").addEventListener("click", () => {
  state.eventsSig = "";
  state.recordsSig = "";
  loadEvents();
  loadRecordings();
  refreshStatus();
  toast("已刷新");
});

/* ------------------------------ bulk delete ------------------------------ */
/* Confirmation dialog reuses the existing modal so it matches the UI. */
function confirmDanger(title, message, confirmLabel, onConfirm) {
  const q = (s) => String(s).replace(/[&<>"]/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  $("modalContent").innerHTML = `
    <h4>${q(title)}</h4>
    <p style="color:var(--muted);font-size:13px;line-height:1.7;margin:0 4px 18px">${q(message)}</p>
    <div class="confirm-actions">
      <button class="btn ghost" id="confirmCancel">取消</button>
      <button class="btn danger-solid" id="confirmOk">${q(confirmLabel)}</button>
    </div>`;
  $("modal").classList.add("open");
  $("confirmCancel").addEventListener("click", () => $("modalClose").click());
  $("confirmOk").addEventListener("click", async () => {
    const btn = $("confirmOk");
    btn.disabled = true;
    btn.textContent = "处理中…";
    try {
      await onConfirm();
      $("modalClose").click();
    } catch (e) {
      btn.disabled = false;
      btn.textContent = confirmLabel;
      toast(`删除失败：${e.message}`, 4000);
    }
  });
}

async function deleteAllEvents() {
  confirmDanger(
    "删除全部人像事件？",
    "将删除所有事件记录及其对应的抓拍图片、事件片段，且无法恢复。连续录像文件不受影响。",
    "确认删除事件",
    async () => {
      const r = await api("/api/events/all", { method: "DELETE" });
      state.eventsSig = "";
      state.lastEventCount = 0;
      await loadEvents();
      refreshStatus();
      toast(`已删除 ${r.events} 条事件、${r.files} 个文件`);
    }
  );
}

async function deleteAllRecordings() {
  confirmDanger(
    "删除全部录像文件？",
    "将删除所有连续录像（MP4），且无法恢复。若监控正在运行，会自动开始一个新录像文件。事件片段不受影响。",
    "确认删除录像",
    async () => {
      const r = await api("/api/recordings/all", { method: "DELETE" });
      state.recordsSig = "";
      await loadRecordings();
      refreshStatus();
      toast(`已删除 ${r.files} 个录像文件`);
    }
  );
}

$("deleteEventsBtn").addEventListener("click", deleteAllEvents);
$("deleteRecordsBtn").addEventListener("click", deleteAllRecordings);

async function loadConfig() {
  try {
    const c = await api("/api/config");
    $("cDetect").textContent = c.detect_fps;
    $("cClip").textContent = c.event_clip_seconds || "关闭";
    if (c.record_max_file_mb) $("cSegment").textContent = fmtSegment(c.record_max_file_mb);
  } catch (_) {}
}

/* ------------------------------ walkie-talkie ------------------------------ */
/* 点击对讲：采集本机麦克风 -> 16kHz mono int16 PCM -> WebSocket -> 监控电脑扬声器。
   浏览器里跑在被控电脑上时，需在 UU 远程里开启"麦克风直连"才能采到远端用户的声音。 */
const TALK_MIC_KEY = "aicam_talk_mic";
const talk = {
  ws: null, ctx: null, source: null, proc: null, sink: null,
  stream: null, starting: false,
  micMap: {},                                   // label -> deviceId
  micLabel: localStorage.getItem(TALK_MIC_KEY), // null = never chosen, "" = system default
  heard: false, heardCheck: false,              // silent-mic warning, checked once per session
  sentBytes: 0,                                 // PCM bytes sent this session (diagnostics)
  // 抖动缓冲：ScriptProcessor 回调节奏随 CPU 负载剧烈抖动，不能收到一块就立刻
  // 发出去（会让后端队列忽满忽空 -> 放不全/卡顿）。先攒进缓冲，再由定时器按
  // 恒定速率吐出，后端收到的是平稳数据流。
  pcmQueue: [], qOffset: 0, qBytes: 0, qDropped: 0, sendTimer: null,
  // 真实时间驱动发送：不再假设 setInterval 严格 50ms。CPU 忙时 setInterval
  // 会被拖慢甚至合并 tick，若每 tick 只发固定 1600 字节，实际码率就低于 16kHz，
  // 缓冲越积越多 -> 丢块 -> 听起来"倍速/放不全"。改为按距上次发送的真实经过
  // 时间计算应发字节数，保证长期平均码率恒为 16kHz。
  lastPumpAt: 0,
};

const TALK_RATE = 16000;
// 每 50ms 发一块：800 样本 @16kHz = 1600 字节。恒定速率匹配后端 16kHz 播放。
const TALK_TICK_MS = 50;
const TALK_TICK_BYTES = (TALK_RATE * TALK_TICK_MS / 1000) * 2;  // = 1600
// 前端缓冲上限 2 秒；超过说明采集明显快于发送（极少见），丢最旧的防止无限增长。
const TALK_QUEUE_MAX = TALK_RATE * 2 * 2;
// 采集端不做任何增益/失真处理：之前用 tanh(v*3) 放大，把 UU 虚拟麦克风的
// 底噪一起放大约 3 倍并产生谐波失真，听感就是"强烈电流噪音"。音量改由
// 播放端做温和的线性放大（见后端 PLAY_GAIN），音质更干净。

/* 用下拉里选中的麦克风；选"系统默认"时不指定 deviceId。 */
function talkAudioConstraints() {
  const sel = $("talkMic");
  const label = sel ? sel.value : (talk.micLabel || "");
  // UU 虚拟麦克风传进来的是"远端已经处理干净的语音"。浏览器再叠一层
  // 回声消除/降噪会把说话声当成回声或噪声削掉，表现就是"声音只有一点"。
  // 对讲是半双工（说完才播放），不需要本地 AEC，这里全部关闭做原样透传。
  // 强制 16kHz 采集：回到能正常出声的稳定方案。设备原生率(44.1/48k)采集再靠
  // JS 线性插值降采样，在 UU 虚拟设备上会速率错配、丢块卡顿，且插值会放大噪音。
  // 让浏览器/设备自己按 16k 出数，talkResample 因 fromRate≈toRate 直接透传。
  const c = { echoCancellation: false, noiseSuppression: false, autoGainControl: false,
              sampleRate: TALK_RATE, channelCount: 1 };
  if (label && talk.micMap[label]) c.deviceId = { exact: talk.micMap[label] };
  return c;
}

function talkSetUI(on, label) {
  const btn = $("talkBtn");
  if (!btn) return;
  btn.classList.toggle("talking", !!on);
  $("talkLabel").textContent = label || (on ? "停止对讲" : "点击对讲");
}

/* 线性插值重采样：浏览器 AudioContext 的实际采样率由音频设备决定，即使请求了
   16000 也常被忽略（Realtek/UU 虚拟设备多为 44100/48000）。若按原样发送，采集
   速率会远高于播放的 16kHz，后端队列持续积压、不断丢弃最旧的块 —— 表现就是
   "说得长了中间缺一段"。这里统一重采样到 16kHz，让收发速率严格匹配。 */
function talkResample(input, fromRate, toRate) {
  if (!isFinite(fromRate) || fromRate <= 0 || Math.abs(fromRate - toRate) < 1) return input;
  const ratio = fromRate / toRate;
  const n = Math.max(1, Math.round(input.length / ratio));
  const out = new Float32Array(n);
  for (let i = 0; i < n; i++) {
    const src = i * ratio;
    const i0 = Math.floor(src);
    const i1 = Math.min(i0 + 1, input.length - 1);
    const f = src - i0;
    out[i] = input[i0] * (1 - f) + input[i1] * f;
  }
  return out;
}

function talkSendPCM(input, bufferRate) {
  // input: Float32Array [-1,1] at the input buffer's ACTUAL rate -> resample to 16k -> int16
  // 优先用调用方给的 inputBuffer.sampleRate（这块数据真正的采样率）；
  // 没有时再退回 AudioContext 采样率，最后退回 16k。
  const ctxRate = (bufferRate && bufferRate > 0)
    ? bufferRate
    : ((talk.ctx && talk.ctx.sampleRate) || TALK_RATE);
  const data = talkResample(input, ctxRate, TALK_RATE);
  const out = new Int16Array(data.length);
  let peak = 0;
  for (let i = 0; i < data.length; i++) {
    let v = data[i];
    if (v > 1) v = 1; else if (v < -1) v = -1;
    if (v < 0 ? -v > peak : v > peak) peak = v < 0 ? -v : v;
    // 纯线性转换，不做非线性增益：tanh 放大会把底噪也放大并产生谐波失真。
    // 音量在后端播放端统一做温和线性放大（PLAY_GAIN）。
    out[i] = v < 0 ? v * 0x8000 : v * 0x7fff;
  }
  if (peak > 0.01) talk.heard = true;
  // 攒进抖动缓冲，不在此处直接 send（回调节奏不可靠）。
  talk.pcmQueue.push(out.buffer);
  talk.qBytes += out.byteLength;
  while (talk.qBytes > TALK_QUEUE_MAX && talk.pcmQueue.length > 1) {
    talk.qBytes -= talk.pcmQueue[0].byteLength;
    talk.pcmQueue.shift();
    talk.qDropped++;
  }
}

/* 定时器：按"真实经过时间"从抖动缓冲取数据发送，长期平均码率恒为 16kHz。
   旧逻辑每个 tick 固定发 TALK_TICK_BYTES(1600B)。CPU 忙时 setInterval 会被
   拖慢/合并 tick（50ms 变成 100~200ms），发送码率就掉到 8k/4k，采集端却仍以
   16k 入队 -> 缓冲越积越多 -> 触发 TALK_QUEUE_MAX 丢块 -> 语音中间被跳过，
   听感就是"倍速/放不全"。改为 elapsed 驱动后，发多快完全跟着真实时间走，
   不再受定时器抖动影响。 */
function talkPump() {
  const ws = talk.ws;
  if (!ws || ws.readyState !== WebSocket.OPEN) return;
  const now = performance.now();
  if (!talk.lastPumpAt) talk.lastPumpAt = now;
  let elapsed = now - talk.lastPumpAt;
  talk.lastPumpAt = now;
  // 队列空时不发任何包！后端 _callback 在队列耗尽时会自己补静音，
  // 前端若硬塞静音包，会在后端队列(60块)里积压，真实语音被排在静音后面
  // 甚至被丢弃 —— 表现就是"只听见开头一两个字"。
  if (!talk.pcmQueue.length) return;
  // 单次最多补 200ms，避免长时间卡顿后一次性灌入大块造成后端延迟暴涨。
  // 超过部分丢弃最旧的，防止延迟越滚越大。
  if (elapsed > 200) {
    const staleBytes = Math.round(TALK_RATE * (elapsed - 200) / 1000) * 2;
    dropTalkOldest(staleBytes);
    elapsed = 200;
  }
  if (elapsed <= 0) return;
  const want = Math.max(2, Math.round(TALK_RATE * elapsed / 1000) * 2);
  const avail = Math.min(want, talk.qBytes);
  if (avail <= 0) return;
  const out = new Uint8Array(avail);
  let off = 0;
  while (off < avail && talk.pcmQueue.length) {
    const head = talk.pcmQueue[0];
    const view = new Uint8Array(head, talk.qOffset);
    const take = Math.min(avail - off, view.length);
    out.set(view.subarray(0, take), off);
    off += take;
    talk.qOffset += take;
    talk.qBytes -= take;
    if (talk.qOffset >= head.byteLength) {
      talk.pcmQueue.shift();
      talk.qOffset = 0;
    }
  }
  // 只发送实际取到的样本（尾部不足一整块也照发，不补静音）。
  if (off > 0) {
    ws.send(out.buffer.slice(0, off));
    talk.sentBytes += off;
  }
}

/* 丢弃缓冲里最旧的 n 字节（用于卡顿时甩掉过期语音，避免延迟累积）。 */
function dropTalkOldest(bytes) {
  let left = bytes;
  while (left > 0 && talk.pcmQueue.length) {
    const head = talk.pcmQueue[0];
    const remain = head.byteLength - talk.qOffset;
    if (remain <= left) {
      left -= remain;
      talk.qBytes -= remain;
      talk.pcmQueue.shift();
      talk.qOffset = 0;
    } else {
      talk.qOffset += left;
      talk.qBytes -= left;
      left = 0;
    }
  }
  talk.qDropped += bytes - left;
}

/* 停止对讲时把缓冲里剩下的真实语音一次性发完，再交给后端自然播完。
   短对话说完立刻点停时，大部分语音还在前端缓冲里；旧逻辑直接清空队列 ->
   后端什么都没收到 -> "短对话完全听不见"。这里在关闭 WebSocket 之前把
   尾部冲刷出去（保留 ~60ms 让 send 落地），从根上保住短对话的尾巴。 */
function flushTalkOnStop() {
  const ws = talk.ws;
  if (!ws || ws.readyState !== WebSocket.OPEN) return;
  if (talk.qBytes <= 0) return;
  const out = new Uint8Array(talk.qBytes);
  let off = 0;
  while (off < out.length && talk.pcmQueue.length) {
    const head = talk.pcmQueue[0];
    const view = new Uint8Array(head, talk.qOffset);
    const take = Math.min(out.length - off, view.length);
    out.set(view.subarray(0, take), off);
    off += take;
    talk.qOffset += take;
    talk.qBytes -= take;
    if (talk.qOffset >= head.byteLength) {
      talk.pcmQueue.shift();
      talk.qOffset = 0;
    }
  }
  if (off > 0) {
    try { ws.send(out.buffer.slice(0, off)); talk.sentBytes += off; } catch (_) {}
  }
  talk.pcmQueue = []; talk.qOffset = 0; talk.qBytes = 0;
}

/* 开始后 3 秒仍未采到任何声音 -> 明确告诉用户去检查麦克风选择/UU 直连。
   对讲"没反应"十有八九是采错了设备或 UU 没把声音注入进来。 */
function talkWarnIfSilent() {
  if (talk.heardCheck) return;
  talk.heardCheck = true;
  setTimeout(() => {
    if (!state.talking) return;
    if (!talk.heard) {
      toast("没采到声音：确认 UU 已开麦克风直连、下拉选了 UU 虚拟麦克风，并允许浏览器用麦克风", 6500);
    }
  }, 3000);
}

async function talkStart() {
  if (state.talking || talk.starting) return;
  if (!state.talkReady) {
    toast("对讲不可用：监控电脑的扬声器未就绪", 4000);
    return;
  }
  if (state.exiting) return;
  // 浏览器只在安全上下文允许麦克风：localhost 或 HTTPS。
  // 局域网 IP 用 http 打开时 mediaDevices 不存在——必须给出明确指引而不是静默失败。
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
    toast("此地址无法使用麦克风。请用 http://localhost:8080 或给页面启用 HTTPS 再打开", 7000);
    return;
  }
  talk.starting = true;
  // 立刻给出视觉反馈：getUserMedia 授权 + AudioContext 启动 + WebSocket 连接
  // 可能要几百毫秒到一两秒（UU 虚拟麦克风尤其慢）。旧逻辑这期间按钮完全不变，
  // 用户以为没反应就反复点，又被 talk.starting 静默吞掉 —— "要点好几次才有反应"。
  talkSetUI(true, "连接中…");
  try {
    let stream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: talkAudioConstraints() });
    } catch (e) {
      // 精确指定的设备失效（UU 虚拟设备断开等）时回退到系统默认，不让对讲整体失败
      const nm = e && e.name;
      if (nm === "OverconstrainedError" || nm === "NotFoundError" || nm === "DevicesNotFoundError") {
        toast("选中的麦克风不可用，已临时改用系统默认", 3500);
        stream = await navigator.mediaDevices.getUserMedia({
          audio: { echoCancellation: false, noiseSuppression: false, autoGainControl: false,
                   sampleRate: TALK_RATE, channelCount: 1 },
        });
      } else {
        throw e;
      }
    }
    talk.stream = stream;
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) throw new Error("浏览器不支持 AudioContext");
    // 强制 16kHz：和后端播放严格同速率，避免"偏快/卡顿/放不全"。
    // 浏览器若忽略请求，talkResample 会按 ctx.sampleRate 兜底降到 16kHz。
    const ctx = new AC({ sampleRate: TALK_RATE });
    talk.ctx = ctx;
    if (ctx.state === "suspended") await ctx.resume();
    talk.source = ctx.createMediaStreamSource(stream);
    // bufferSize 必须是"攒满才回调"的块大小：4096 @16kHz = 256ms。用户说一句
    // 很短的话（"喂？"）立刻点停止时，内部缓冲还没攒满一整块，回调根本没触发 ->
    // 语音一个字节都没采到 -> "短对话直接听不见"。降到 1024（64ms @16kHz），
    // 几乎任何长度的语音都能及时采到，且延迟更低。
    talk.proc = ctx.createScriptProcessor(1024, 1, 1);
    // 用 inputBuffer.sampleRate 而不是 ctx.sampleRate 做重采样基准：
    // UU 虚拟麦克风下两者可能不一致，用错 fromRate 会让发出去的样本数不对，
    // 后端按 16kHz 播放时就是"倍速/放不全"。inputBuffer.sampleRate 是这块
    // 数据真正的采样率，最可靠。
    talk.proc.onaudioprocess = (e) =>
      talkSendPCM(e.inputBuffer.getChannelData(0), e.inputBuffer.sampleRate);
    talk.source.connect(talk.proc);
    // A zero-gain sink keeps the processor running without local echo.
    const gain = ctx.createGain();
    gain.gain.value = 0;
    talk.sink = gain;
    talk.proc.connect(gain);
    gain.connect(ctx.destination);

    const proto = location.protocol === "https:" ? "wss" : "ws";
    const ws = new WebSocket(`${proto}://${location.host}/api/intercom`);
    talk.ws = ws;
    ws.binaryType = "arraybuffer";
    ws.onmessage = (ev) => {
      let msg;
      try { msg = JSON.parse(ev.data); } catch (_) { return; }
      if (msg.type === "error") toast(msg.message || "对讲启动失败", 4000);
    };
    ws.onerror = () => toast("对讲连接失败，请稍后重试", 3500);
    ws.onclose = () => { if (state.talking) talkStop(); };
    talk.heard = false;
    talk.heardCheck = false;
    talk.sentBytes = 0;
    talk.pcmQueue = []; talk.qOffset = 0; talk.qBytes = 0; talk.qDropped = 0;
    // 以连接建立时刻为发送基准，避免第一帧 elapsed 从 0 突然变大而误丢数据。
    talk.lastPumpAt = performance.now();
    state.talking = true;
    // 恒定速率发送定时器：只有 WS 真正 OPEN 后才开始吐数据。
    talk.sendTimer = setInterval(talkPump, TALK_TICK_MS);
    talkSetUI(true, "停止对讲");
    talkWarnIfSilent();
  } catch (err) {
    const name = err && err.name;
    if (name === "NotAllowedError" || name === "PermissionDeniedError") {
      toast("麦克风权限被拒绝，请在浏览器地址栏允许麦克风", 5000);
    } else if (name === "NotFoundError" || name === "DevicesNotFoundError") {
      toast("没找到麦克风设备（UU 远程需开启麦克风直连）", 5000);
    } else {
      toast(`无法开始对讲：${err && err.message ? err.message : err}`, 4500);
    }
    talkStop();
  } finally {
    talk.starting = false;
  }
}

function talkStop() {
  if (talk.sendTimer) { clearInterval(talk.sendTimer); talk.sendTimer = null; }
  // 先停定时器、再把缓冲里剩下的真实语音冲刷出去。顺序很关键：必须在关闭
  // WebSocket 之前 flush，否则短对话说完立刻点停时尾部还压在前端队列里，
  // 一清空后端就什么也收不到（"短对话完全听不见"）。
  flushTalkOnStop();
  if (talk.ws) {
    // 任何非 CLOSED 状态都要 close：CONNECTING 阶段点停止时，如果只判断
    // OPEN 就会跳过关闭，WS 随后在后台连上并让后端进入暂停且无人收尾。
    try { if (talk.ws.readyState !== WebSocket.CLOSED) talk.ws.close(); } catch (_) {}
    talk.ws = null;
  }
  if (talk.proc) { try { talk.proc.disconnect(); } catch (_) {} talk.proc.onaudioprocess = null; talk.proc = null; }
  if (talk.source) { try { talk.source.disconnect(); } catch (_) {} talk.source = null; }
  if (talk.sink) { try { talk.sink.disconnect(); } catch (_) {} talk.sink = null; }
  if (talk.stream) { talk.stream.getTracks().forEach((t) => t.stop()); talk.stream = null; }
  if (talk.ctx) { const c = talk.ctx; talk.ctx = null; c.close().catch(() => {}); }
  state.talking = false;
  talkSetUI(false, "点击对讲");
  // 播放线程被 CPU 抢占会导致声音卡/断续。结束后查一次欠载计数，
  // 有就给出可操作的建议（关人像检测能明显释放 CPU）。
  const sentKB = Math.round(talk.sentBytes / 1024);
  api("/api/intercom/status").then((s) => {
    // 采到了声音但后端几乎没收到 -> 网络/WS 问题；都收到了仍没声 -> 播放端问题。
    if (talk.heard && sentKB > 5 && s && s.bytes_received < talk.sentBytes * 0.5) {
      toast(`声音已采集但只送达一部分（发 ${sentKB}KB / 收 ${Math.round(s.bytes_received / 1024)}KB），检查远程网络的音频通道`, 6500);
    } else if (s && s.underflows > 0) {
      toast(`对讲卡顿 ${s.underflows} 次：CPU 太忙导致声音断续，建议关闭“人像检测”`, 6000);
    }
  }).catch(() => {});
}

const UU_MIC_RE = /UU|虚拟|virtual/i;

/* 枚举麦克风输入，自动优先选名字含 UU/虚拟 的设备。
   浏览器只有在拿到麦克风权限后才会给出设备 label：
   这里做一次短暂授权 -> 枚举 -> 立即释放，不会持续占用麦克风。 */
async function refreshTalkMics() {
  const sel = $("talkMic");
  if (!sel || !navigator.mediaDevices || !navigator.mediaDevices.enumerateDevices) return;
  let devices = [];
  try {
    devices = await navigator.mediaDevices.enumerateDevices();
    if (!devices.some((d) => d.kind === "audioinput" && d.label)) {
      // 还没有 label：请求一次权限以便枚举，随后马上释放
      const probe = await navigator.mediaDevices.getUserMedia({ audio: true });
      probe.getTracks().forEach((t) => t.stop());
      devices = await navigator.mediaDevices.enumerateDevices();
    }
  } catch (_) {
    // 权限被拒：仍可能拿到"系统默认"等无 label 项，继续尝试填充
    try { devices = await navigator.mediaDevices.enumerateDevices(); } catch (_) {}
  }
  const inputs = devices.filter((d) => d.kind === "audioinput" && d.deviceId);
  const prev = sel.value;
  const map = {};
  for (const d of inputs) {
    let label = (d.label || "").trim();
    if (!label) continue;
    // 去掉重复的同一物理设备名（不同 hostapi 会出现多条），保留第一条
    if (Object.prototype.hasOwnProperty.call(map, label)) continue;
    map[label] = d.deviceId;
  }
  talk.micMap = map;

  sel.replaceChildren();
  const def = document.createElement("option");
  def.value = "";
  def.textContent = "系统默认";
  sel.appendChild(def);
  const labels = Object.keys(map);
  for (const label of labels) {
    const o = document.createElement("option");
    o.value = label;
    o.textContent = label;
    sel.appendChild(o);
  }

  // 选中优先级：用户显式保存过的 > 上次会话的 > 自动选 UU 虚拟 > 系统默认
  let chosen = "";
  if (talk.micLabel !== null && (talk.micLabel === "" || map[talk.micLabel])) {
    chosen = talk.micLabel;
  } else if (prev && map[prev]) {
    chosen = prev;
  } else {
    const uu = labels.find((l) => UU_MIC_RE.test(l));
    if (uu) chosen = uu;
  }
  sel.value = chosen;
  talk.micLabel = chosen;
  const hint = $("talkMicHint");
  if (hint) {
    hint.textContent = chosen === ""
      ? "用系统默认麦克风"
      : (UU_MIC_RE.test(chosen) ? "已自动选 UU 虚拟麦克风" : "已选麦克风");
  }
}

async function refreshTalkReady() {
  try {
    const s = await api("/api/intercom/status");
    state.talkReady = !!s.available;
    const btn = $("talkBtn");
    if (btn) {
      btn.classList.toggle("unavailable", !state.talkReady);
      btn.title = state.talkReady
        ? "点一下开始对讲，再点一下停止（需在 UU 远程里开启麦克风直连并选对麦克风）"
        : `对讲不可用：${s.error || "扬声器未就绪"}`;
    }
  } catch (_) {
    state.talkReady = false;
  }
}

function initTalk() {
  const btn = $("talkBtn");
  if (!btn) return;
  // 点击切换：点一下开始，再点一下停止。
  // 不再用按住/松开——UU 远程下松开事件常丢失，会导致说不出声或停不下来。
  btn.addEventListener("click", (e) => {
    e.preventDefault();
    // 正在连接/正在停止时重复点击：给一次明确提示，不再静默忽略。
    // 用户能看懂"按钮正在响应"，就不会连点好几下来"唤醒"它。
    if (talk.starting) { toast("对讲正在连接，请稍候…", 1800); return; }
    if (state.talking) talkStop();
    else talkStart();
  });
  // 麦克风下拉：用户手动切换后保存偏好
  const micSel = $("talkMic");
  if (micSel) {
    micSel.addEventListener("change", () => {
      talk.micLabel = micSel.value;
      try { localStorage.setItem(TALK_MIC_KEY, talk.micLabel); } catch (_) {}
      const hint = $("talkMicHint");
      if (hint) hint.textContent = talk.micLabel === ""
        ? "用系统默认麦克风"
        : (UU_MIC_RE.test(talk.micLabel) ? "使用 UU 虚拟麦克风" : "使用选中的麦克风");
    });
  }
  // UU 虚拟麦克风是连接时才出现的：设备热插拔/权限变化时重新枚举
  if (navigator.mediaDevices && navigator.mediaDevices.addEventListener) {
    navigator.mediaDevices.addEventListener("devicechange", refreshTalkMics);
  }
  refreshTalkMics();
  refreshTalkReady();
}

/* ------------------------------ safe exit ------------------------------ */
/* 退出：后端先把录像收尾（停止采集、音轨合成、分段合并）做完，页面再关闭，
   程序随后结束。以前只能强关窗口，合成到一半被杀，文件就不完整。 */
const pageTimers = [];

function startPageTimers() {
  pageTimers.push(setInterval(refreshStatus, 2000));
  pageTimers.push(setInterval(loadEvents, 6000));
  pageTimers.push(setInterval(loadRecordings, 8000));
}

function stopPageTimers() {
  pageTimers.forEach(clearInterval);
  pageTimers.length = 0;
}

function showExit(title, desc) {
  $("exitOverlay").hidden = false;
  $("exitTitle").textContent = title;
  $("exitDesc").textContent = desc;
}

async function programAlive() {
  try {
    await fetch("/api/health", { signal: AbortSignal.timeout(2500) });
    return true;
  } catch (_) {
    return false;
  }
}

function setControlsDisabled(disabled) {
  ["toggle", "cameraToggle", "audioToggle", "faceWarningToggle", "personDetectToggle", "talkPauseToggle", "talkBtn", "previewBtn", "previewOnBtn", "exitBtn"].forEach((id) => {
    $(id).disabled = disabled;
  });
}

function finishExit() {
  showExit("录像已保存，程序已退出", "正在关闭页面…");
  setTimeout(() => {
    window.close();
    // 浏览器只允许页面关闭"自己打开"的标签页：关不掉就明确告诉用户可以关了
    showExit("录像已保存，程序已退出", "可以关闭此页面。");
  }, 500);
}

function cancelExit(message) {
  state.exiting = false;
  $("exitOverlay").hidden = true;
  setControlsDisabled(false);
  startPageTimers();
  refreshStatus();
  toast(message, 6000);
}

async function pollExit() {
  const started = Date.now();
  try {
    await api("/api/exit", { method: "POST", timeout: 15000 });
  } catch (e) {
    // 请求本身失败：要么程序已经不在了，要么根本没收到退出请求，先分清
    if (await programAlive()) { cancelExit(`退出失败：${e.message}`); return; }
    finishExit();
    return;
  }
  let misses = 0;
  while (true) {
    await sleep(600);
    let s;
    try {
      s = await api("/api/status", { timeout: 4000 });
    } catch (_) {
      // 连不上多半是程序已经结束；连续几次且健康检查也不通才下结论
      if (++misses >= 3 && !(await programAlive())) { finishExit(); return; }
      continue;
    }
    misses = 0;
    if (s.exit_done) { finishExit(); return; }
    const detail = [s.exit_stage, s.switching ? s.switch_stage : ""]
      .filter(Boolean).join(" · ");
    showExit("正在保存录像…", Date.now() - started > 15000
      ? "录像较长时合成需要一些时间，请继续等待，不要关闭窗口或断电。"
      : `正在退出：${detail || "收尾录像中"}。请稍候，不要关闭窗口或断电。`);
  }
}

function exitProgram() {
  if (state.exiting) return;
  confirmDanger(
    "退出程序？",
    "会先停止监控、保存录像并合成音轨，全部完成后自动关闭页面和程序。合成期间请不要关闭窗口或断电。",
    "安全退出",
    async () => {
      state.exiting = true;
      stopPageTimers();
      clearTimeout(state.streamRetry);
      if (state.talking) talkStop();
      stopStream();
      setControlsDisabled(true);
      showExit("正在保存录像…", "正在停止监控并保存录像，请稍候，不要关闭窗口或断电。");
      pollExit();
    }
  );
}

$("exitBtn").addEventListener("click", exitProgram);

/* boot */
loadConfig();
refreshStatus();
loadEvents();
loadRecordings();
startPageTimers();
initTalk();
