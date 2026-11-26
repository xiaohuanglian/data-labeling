/** 线下切分标注 */

const API = "api/offline";
const $ = (id) => document.getElementById(id);

const state = {
  takes: [],
  index: 0,
  cam: "",
  duration: 0,
  playing: false,
  seeking: false,
  starts: [],
  ends: [],
  peaks: [],
  history: [],
  jobs: {},
  pollTimer: null,
  sync: false,
  fps: 30,
};

function pad(n, w = 2) {
  return String(n).padStart(w, "0");
}

function formatHms(sec) {
  if (!Number.isFinite(sec) || sec < 0) return "--:--:--.---";
  const totalMs = Math.round(sec * 1000);
  const ms = totalMs % 1000;
  const totalSec = Math.floor(totalMs / 1000);
  const s = totalSec % 60;
  const m = Math.floor(totalSec / 60) % 60;
  const h = Math.floor(totalSec / 3600);
  return `${pad(h)}:${pad(m)}:${pad(s)}.${pad(ms, 3)}`;
}

function currentTime() {
  const v = $("video");
  return Number.isFinite(v.currentTime) ? v.currentTime : 0;
}

async function api(path, opts = {}) {
  const res = await fetch(`${API}${path}`, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || res.statusText);
  return data;
}

async function post(path, body = {}) {
  return api(path, { method: "POST", body: JSON.stringify(body) });
}

function setStatus(msg, ok = true) {
  $("statusMsg").textContent = msg;
  $("statusMsg").style.color = ok ? "var(--success)" : "var(--danger)";
}

function currentTake() {
  return state.takes[state.index] || null;
}

function frameText(t) {
  if (t == null || !Number.isFinite(Number(t))) return "—";
  const frame = Math.max(0, Math.round(Number(t) * (state.fps || 30)));
  return `${frame} 帧 · ${Number(t).toFixed(3)}s`;
}

function phase() {
  if (state.peaks.length < state.starts.length) return "peak";
  if (state.ends.length < state.starts.length) return "end";
  return "start";
}

function nextPrompt() {
  const take = currentTake();
  if (!take) return "—";
  const step = phase();
  const n = state.starts.length + (step === "start" ? 1 : 0);
  if (step === "start") return `Rep ${n} 起始 I`;
  if (step === "peak") return `Rep ${state.starts.length} 峰值 P`;
  return `Rep ${state.starts.length} 结束 E`;
}

function renderReps() {
  const take = currentTake();
  const box = $("repList");
  box.innerHTML = "";
  if (!take) return;
  const n = Math.max(state.starts.length, state.ends.length, state.peaks.length);
  const done = state.starts.length && state.starts.length === state.ends.length && state.starts.length === state.peaks.length
    ? state.starts.length
    : Math.max(0, state.starts.length - (phase() === "start" ? 0 : 1));
  $("markCount").textContent = `已标 ${done} 段`;
  $("lblNextMark").textContent = nextPrompt();
  $("lblPrompt").textContent = nextPrompt();

  for (let i = 0; i < n; i += 1) {
    const row = document.createElement("div");
    row.className = "segment-row";
    row.innerHTML = `
      <strong>第 ${i + 1} 段</strong>
      <span>起始 ${frameText(state.starts[i])}</span>
      <span>峰值 ${frameText(state.peaks[i])}</span>
      <span>结束 ${frameText(state.ends[i])}</span>
    `;
    box.appendChild(row);
  }
}

function fillTakeInfo() {
  const take = currentTake();
  if (!take) return;
  $("kindBadge").textContent = state.sync ? "同步切各机位" : "只切当前视频";
  $("btnExport").textContent = state.sync
    ? "按同一组时间切各机位，继续标下一条"
    : "只切当前这一条，继续标下一条";
  $("infoAction").textContent = `${take.action_cn} (${take.action})`;
  $("infoSide").textContent = take.side || "-";
  $("infoPractice").textContent = take.practice || "—";
  $("infoRange").textContent = take.range_judgement || "—";
  const rFrom = `r${String(Number(take.r_start) || 1).padStart(3, "0")}`;
  $("infoR").textContent = `命名时写了 ${rFrom}。这个号若已有片子，会从后面的空号接着编，不会覆盖。`;
  $("infoNeed").textContent = "每段按顺序：起始、峰值、结束。少标的不会剪";
  $("lblTakeMeta").textContent = `t${String(take.take).padStart(2, "0")} · ${take.keep ? "有效" : "作废"}`;
  $("btnMarkStart").disabled = false;
}

function userPayload() {
  return {
    user_id: $("userId").value.trim(),
    height_cm: $("heightCm").value.trim(),
    torso_cm: $("torsoCm").value.trim(),
    shake_level: $("shakeLevel").value,
    shake_type: $("shakeType").value,
    probe_count: $("probeCount").value.trim(),
    measurement_method: $("measureMethod").value,
    measurement_confidence: $("measureConf").value,
    is_valid: $("isValid").value,
  };
}

async function saveDraft() {
  const take = currentTake();
  if (!take) return;
  try {
    await post("/marks", {
      take: take.take,
      starts: state.starts,
      ends: state.ends,
      peaks: state.peaks,
    });
  } catch (_) {
    /* 草稿失败不打断操作 */
  }
}

function markStart() {
  const take = currentTake();
  if (!take) return;
  if (phase() !== "start") {
    setStatus("先把当前这段的峰值和结束标完", false);
    return;
  }
  const t = currentTime();
  state.starts.push(t);
  state.history.push({ type: "start", value: t });
  renderReps();
  saveDraft();
  setStatus(`起始 ${frameText(t)}`);
}

function markPeak() {
  const take = currentTake();
  if (!take) return;
  if (phase() !== "peak") {
    setStatus(phase() === "end" ? "这段峰值已经标过了" : "先标起始", false);
    return;
  }
  const t = currentTime();
  const start = state.starts[state.starts.length - 1];
  if (t < start - 0.05) {
    setStatus("峰值要晚于起始", false);
    return;
  }
  state.peaks.push(t);
  state.history.push({ type: "peak", value: t });
  renderReps();
  saveDraft();
  setStatus(`峰值 ${frameText(t)}`);
}

function markEnd() {
  const take = currentTake();
  if (!take) return;
  if (phase() !== "end") {
    setStatus("先标起始和峰值", false);
    return;
  }
  const t = currentTime();
  const i = state.ends.length;
  const start = state.starts[i];
  const peak = state.peaks[i];
  if (!(t > start)) {
    setStatus("结束要晚于起始", false);
    return;
  }
  if (Number.isFinite(peak) && t + 0.05 < peak) {
    setStatus("结束要晚于峰值", false);
    return;
  }
  state.ends.push(t);
  state.history.push({ type: "end", value: t });
  renderReps();
  saveDraft();
  setStatus(`结束 ${frameText(t)}`);
}

function undoMark() {
  const last = state.history.pop();
  if (!last) return;
  const list = last.type === "start" ? state.starts : last.type === "end" ? state.ends : state.peaks;
  const idx = list.lastIndexOf(last.value);
  if (idx >= 0) list.splice(idx, 1);
  renderReps();
  saveDraft();
  setStatus("已撤销");
}

async function loadTake(index) {
  if (index < 0 || index >= state.takes.length) return;
  state.index = index;
  const take = currentTake();
  $("takePicker").value = String(index);
  state.previewCam = camFor(take);
  if ($("lblCam")) {
    $("lblCam").textContent = state.sync
      ? `预览 ${state.previewCam} · 同步切各机位`
      : `预览 ${state.previewCam} · 只切这一条`;
  }
  const draft = take.marks || {};
  state.starts = Array.isArray(draft.starts) ? draft.starts.map(Number) : [];
  state.ends = Array.isArray(draft.ends) ? draft.ends.map(Number) : [];
  state.peaks = Array.isArray(draft.peaks) ? draft.peaks.map(Number) : [];
  state.history = [];
  fillTakeInfo();
  renderReps();
  await loadVideo();
}

async function loadVideo() {
  const take = currentTake();
  if (!take) return;
  const filename = take.files[state.previewCam || camFor(take)];
  if (!filename) {
    setStatus(`${state.previewCam || "这条"} 没有文件`, false);
    return;
  }
  const cam = state.previewCam || camFor(take);
  const video = $("video");
  video.src = `${API}/video/${take.take}/${cam}?t=${Date.now()}`;
  $("videoPlaceholder").hidden = true;
  $("lblFilename").textContent = filename;
  try {
    const meta = await api(`/video/${take.take}/${cam}/meta`);
    state.fps = Number(meta.fps) || 30;
    state.duration = Number(meta.duration) || 0;
  } catch (err) {
    setStatus(err.message, false);
  }
}

function mediaDuration() {
  const video = $("video");
  if (video && Number.isFinite(video.duration) && video.duration > 0 && video.duration !== Infinity) {
    return video.duration;
  }
  return state.duration > 0 ? state.duration : 0;
}

function seekVideo(seconds) {
  const video = $("video");
  if (!video) return;
  const dur = mediaDuration();
  const next = dur > 0 ? Math.min(dur, Math.max(0, seconds)) : Math.max(0, seconds);
  video.currentTime = next;
}

function tick() {
  const t = currentTime();
  $("lblHms").textContent = formatHms(t);
  $("lblSec").textContent = t.toFixed(3);
  if (!state.seeking && mediaDuration() > 0) {
    $("seekBar").value = String(Math.round((t / mediaDuration()) * 1000));
  }
}

function camFor(take) {
  if (!take) return state.cam || "";
  if (state.cam && take.files && take.files[state.cam]) return state.cam;
  return take.review_cam || state.cam || "";
}

function jobOf(takeNo) {
  const take = state.takes.find((item) => item.take === takeNo);
  const cam = camFor(take);
  return state.jobs[`${cam}:${takeNo}`] || null;
}

function applyJobs(jobs) {
  const map = {};
  (jobs || []).forEach((job) => {
    map[`${job.cam || ""}:${job.take}`] = job;
  });
  state.jobs = map;
  state.takes.forEach((take) => {
    const cam = camFor(take);
    const job = map[`${cam}:${take.take}`];
    if (!job) return;
    if (job.status === "done") {
      take.done = true;
      take.queued = false;
    } else if (job.status === "error") {
      take.done = false;
      take.queued = false;
    } else {
      take.queued = true;
    }
  });
  refreshTakePicker();
  const mine = (jobs || []).filter((job) => state.takes.some((take) => take.take === job.take && camFor(take) === (job.cam || "")));
  const failed = mine.filter((j) => j.status === "error");
  const running = mine.filter((j) => j.status === "queued" || j.status === "running");
  if (failed.length) {
    const last = failed[failed.length - 1];
    setStatus(`t${String(last.take).padStart(2, "0")} 剪切失败：${last.error}`, false);
  } else if (running.length) {
    const names = running.map((j) => `t${String(j.take).padStart(2, "0")}`).join("、");
    setStatus(`后台剪切 ${names}，可以继续标下一条`);
  }
  if (!running.length && state.pollTimer) {
    clearInterval(state.pollTimer);
    state.pollTimer = null;
    const lastDone = mine.filter((j) => j.status === "done").pop();
    if (lastDone && lastDone.result) {
      const miss = (lastDone.result.missing || []).join("、");
      setStatus(
        miss
          ? `后台已完成，写出 ${lastDone.result.rows} 行；缺 ${miss}`
          : `后台已完成，写出 ${lastDone.result.rows} 行、${(lastDone.result.clips || []).length} 个文件${lastDone.result.r_start ? `，从 r${String(lastDone.result.r_start).padStart(3, "0")} 起` : ""}`
      );
    }
  }
}

function startJobPoll() {
  if (state.pollTimer) return;
  state.pollTimer = setInterval(async () => {
    try {
      const data = await api("/jobs");
      applyJobs(data.jobs || []);
    } catch (_) {
      /* 轮询失败不打断标注 */
    }
  }, 2000);
}

async function exportTake() {
  const take = currentTake();
  if (!take) return;
  const existing = jobOf(take.take);
  if (existing && (existing.status === "queued" || existing.status === "running")) {
    setStatus(`t${String(take.take).padStart(2, "0")} 已在后台剪切`, false);
    return;
  }
  try {
    await post("/export", {
      take: take.take,
      starts: state.starts,
      ends: state.ends,
      peaks: state.peaks,
      duration: state.duration,
      sync: state.sync,
      cam: state.previewCam || camFor(take),
      user: userPayload(),
    });
    take.queued = true;
    take.done = false;
    refreshTakePicker();
    setStatus(state.sync
      ? `t${String(take.take).padStart(2, "0")} 已交后台，按这组时间切各机位`
      : `t${String(take.take).padStart(2, "0")} 已交后台，只切当前这一条`);
    startJobPoll();
    const next = state.takes.findIndex((t, i) => i > state.index && t.keep && !t.done && !t.queued);
    if (next >= 0) await loadTake(next);
  } catch (err) {
    setStatus(err.message, false);
  }
}

function refreshTakePicker() {
  const sel = $("takePicker");
  sel.innerHTML = "";
  state.takes.forEach((take, i) => {
    const opt = document.createElement("option");
    opt.value = String(i);
    const flag = take.done ? "✓ " : take.queued ? "切… " : take.keep ? "" : "作废 ";
    opt.textContent = `${flag}t${String(take.take).padStart(2, "0")} ${take.action_cn} ${take.practice}`;
    sel.appendChild(opt);
  });
  sel.value = String(state.index);
  const pending = state.takes.filter((t) => t.keep && !t.done && !t.queued).length;
  const cutting = state.takes.filter((t) => t.queued).length;
  const total = state.takes.filter((t) => t.keep).length;
  $("progressChip").textContent = cutting
    ? `待标 ${pending} / 有效 ${total} · 后台切 ${cutting}`
    : `待处理 ${pending} / 有效 ${total}`;
}

async function startWorkspace() {
  state.sync = $("syncMode").value === "sync";
  const cfg = await post("/config", {
    folder: $("folderPath").value,
    output: $("folderPath").value,
    user: userPayload(),
    sync: state.sync,
  });
  state.sync = Boolean(cfg.sync);
  state.takes = cfg.takes || [];
  state.cam = cfg.cam || state.cam;
  if (!state.takes.length) throw new Error("这个文件夹里没有可标注的视频");
  const first = state.takes.findIndex((t) => t.keep && !t.done);
  $("setupCard").hidden = true;
  $("workspace").hidden = false;
  refreshTakePicker();
  try {
    const jobs = await api("/jobs");
    applyJobs(jobs.jobs || []);
    if ((jobs.jobs || []).some((j) => j.status === "queued" || j.status === "running")) {
      startJobPoll();
    }
  } catch (_) {
    /* 无后台任务 */
  }
  await loadTake(first >= 0 ? first : 0);
}

function bind() {
  $("btnBrowseFolder").onclick = async () => {
    const btn = $("btnBrowseFolder");
    btn.disabled = true;
    $("setupHint").textContent = "请在弹出的窗口里选择文件夹。";
    try {
      const data = await post("/browse/folder");
      $("folderPath").value = data.path;
      state.cam = data.cam || state.cam;
      $("setupHint").textContent = data.hint || "已选择这一机。只切当前视频，其他机位要各自再标。";
    } catch (err) {
      const msg = err.message || "";
      $("setupHint").textContent = msg.includes("没有选择") ? "请选择文件夹。" : msg;
    } finally {
      btn.disabled = false;
    }
  };
  $("btnStart").onclick = async () => {
    try {
      await startWorkspace();
    } catch (err) {
      $("setupHint").textContent = err.message;
    }
  };
  $("btnBackSetup").onclick = () => {
    $("workspace").hidden = true;
    $("setupCard").hidden = false;
  };
  $("btnPlay").onclick = () => {
    const v = $("video");
    if (v.paused) v.play();
    else v.pause();
  };
  $("video").addEventListener("play", () => {
    $("btnPlay").textContent = "暂停";
  });
  $("video").addEventListener("pause", () => {
    $("btnPlay").textContent = "播放";
  });
  $("video").addEventListener("timeupdate", tick);
  $("video").addEventListener("loadedmetadata", () => {
    if (mediaDuration() > 0) state.duration = mediaDuration();
  });
  $("seekBar").addEventListener("input", () => {
    state.seeking = true;
    seekVideo((Number($("seekBar").value) / 1000) * mediaDuration());
    tick();
  });
  const finishSeek = () => {
    state.seeking = true;
    seekVideo((Number($("seekBar").value) / 1000) * mediaDuration());
    state.seeking = false;
    tick();
  };
  $("seekBar").addEventListener("change", finishSeek);
  $("seekBar").addEventListener("pointerup", finishSeek);
  $("btnMarkStart").onclick = markStart;
  $("btnMarkEnd").onclick = markEnd;
  $("btnMarkPeak").onclick = markPeak;
  $("btnUndo").onclick = undoMark;
  $("btnExport").onclick = exportTake;
  $("btnPrevTake").onclick = () => {
    for (let i = state.index - 1; i >= 0; i -= 1) {
      if (state.takes[i].keep) {
        loadTake(i);
        return;
      }
    }
  };
  $("btnNextTake").onclick = () => {
    for (let i = state.index + 1; i < state.takes.length; i += 1) {
      if (state.takes[i].keep) {
        loadTake(i);
        return;
      }
    }
  };
  $("takePicker").onchange = () => loadTake(Number($("takePicker").value));

  document.addEventListener("keydown", (e) => {
    if ($("workspace").hidden) return;
    const target = e.target;
    const tag = (target && target.tagName) || "";
    const inputType = (target && target.type || "").toLowerCase();
    const typing = tag === "TEXTAREA" || (tag === "INPUT" && inputType !== "range");
    const frame = 1 / (state.fps || 30);
    if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
      if (typing) return;
      e.preventDefault();
      e.stopPropagation();
      const delta = e.key === "ArrowLeft" ? -frame : frame;
      seekVideo(currentTime() + delta);
      tick();
      return;
    }
    if (typing || tag === "SELECT") return;
    if (e.code === "Space") {
      e.preventDefault();
      $("btnPlay").click();
    } else if (e.key === "i" || e.key === "I" || e.key === "[") {
      e.preventDefault();
      markStart();
    } else if (e.key === "e" || e.key === "E" || e.key === "]") {
      e.preventDefault();
      markEnd();
    } else if (e.key === "p" || e.key === "P") {
      e.preventDefault();
      markPeak();
    } else if (e.key === "Backspace") {
      e.preventDefault();
      undoMark();
    } else if (e.key === "Enter") {
      e.preventDefault();
      exportTake();
    }
  }, true);
}

bind();
