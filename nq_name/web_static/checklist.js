const get = id => document.getElementById(id);
const status = get("status");
const form = get("batchForm");
let token = "";
let ready = 0;
let revision = 0;
let outputFolder = "";
let overrides = {};
let previewResult;
let editingRow;

const dateLabel = stamp => stamp ? new Date(stamp).toLocaleString() : "无拍摄时间";
const takeLabel = row => (row.takes && row.takes.length ? row.takes.join("、") : row.take ? String(row.take) : "—");

function chooseMatch(row) {
  editingRow = row;
  get("matchTitle").textContent = `Excel 第 ${row.excel_row} 行 · 实拍序 ${takeLabel(row)}`;
  const fields = get("matchFields");
  fields.replaceChildren();
  for (const cam of row.cameras) {
    const label = document.createElement("label");
    label.textContent = cam;
    const select = document.createElement("select");
    select.name = cam;
    select.add(new Option("使用清单备注或自动匹配", ""));
    select.add(new Option("本机位缺录，保留另一路", "missing"));
    previewResult.inventory.forEach((files, index) => {
      const phone = "AB"[index];
      for (const file of files) {
        select.add(new Option(`${phone} · ${file.name} · ${dateLabel(file.recorded_at)}`, `${phone}/${file.name}`));
      }
    });
    const current = row.files.find(file => file.camera === cam);
    select.value = overrides[row.excel_row]?.[cam] || (current ? `${current.source_phone}/${current.original}` : "");
    label.append(select);
    fields.append(label);
  }
  get("matchDialog").showModal();
}

get("matchCancel").onclick = () => get("matchDialog").close();
get("matchForm").addEventListener("submit", event => {
  event.preventDefault();
  overrides[editingRow.excel_row] = Object.fromEntries([...new FormData(event.currentTarget)].filter(([, source]) => source));
  get("matchDialog").close();
  form.requestSubmit();
});

function renderPreviewRows() {
  const body = get("previewRows");
  body.replaceChildren();
  for (const row of previewResult?.rows || []) {
    if (row.skipped && !get("showSkipped").checked) continue;
    const tr = document.createElement("tr");
    const values = [
      `${row.excel_row}／${row.plan}`, takeLabel(row),
      [`${row.label} · ${row.side || "未选侧"} · ${row.kind} · ${row.orientation}`,
        [row.severity, row.condition].filter(Boolean).join(" · ")],
      row.files.map(file => `${file.camera} · ${file.source_phone}/${file.original}
${dateLabel(file.recorded_at)}`),
      row.files.map(file => file.new), row.issue || row.skipped || row.warning || "可命名",
    ];
    for (const value of values) {
      const cell = tr.insertCell();
      cell.style.whiteSpace = "pre-line";
      cell.textContent = Array.isArray(value) ? value.join("\n") : value;
    }
    if (row.issue || row.warning) tr.lastChild.className = "issue";
    if (!row.skipped && row.takes?.length && row.cameras.length === 2) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "btn secondary";
      button.textContent = "指定原片";
      button.onclick = () => chooseMatch(row);
      tr.lastChild.append(document.createElement("br"), button);
    }
    body.append(tr);
  }
}

get("showSkipped").onchange = renderPreviewRows;

async function post(path, body, json = false) {
  const response = await fetch("../api/checklist/" + path, {
    method: "POST",
    headers: json ? {"Content-Type": "application/json"} : {},
    body: json ? JSON.stringify(body) : body,
  });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || response.statusText);
  return data;
}

for (const button of document.querySelectorAll("[data-browse]")) {
  button.addEventListener("click", async () => {
    const input = get(button.dataset.browse);
    status.textContent = "正在打开选择窗口……它有时会出现在浏览器后面，请看看任务栏。";
    button.disabled = true;
    try {
      const result = await post("browse", {});
      if (result.path) {
        input.value = result.path;
        input.dispatchEvent(new Event("input", {bubbles: true}));
        status.textContent = `已选择：${result.path}`;
      } else {
        status.textContent = "没有选择（窗口被取消了）。也可以直接把路径粘进输入框。";
      }
    } catch (error) {
      status.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  });
}

function updateApply() {
  const button = get("apply");
  const issues = previewResult ? previewResult.rows.filter(row => row.issue).length : 0;
  const hasDestination = Boolean(get("destination").value.trim());
  button.disabled = !(token && ready && hasDestination && !issues && get("confirmed").checked);
  const rehearsalButton = get("rehearsal");
  if (rehearsalButton) rehearsalButton.disabled = !(token && ready && hasDestination);
  const hint = get("applyHint");
  if (hint) {
    hint.textContent = !button.disabled
      ? "好了，可以点「整理成数据集」：采用的视频改名成 mp4 放进「<被试编号>/已处理/<动作>/」，其余原片原样搬进「<被试编号>/未采用/」。原片会搬走，不再留副本。第一次在这台机器上跑真数据，建议先点「试运行」真转 2 个视频，看行不行。"
      : !token ? "先点上面的「预览匹配」；预览完再把下面这个框勾上，按钮才会亮。"
        : !ready ? "这一批没有可命名的行，先照预览里的红字提示核对清单和原片。"
          : !hasDestination ? "先在「更改数据集文件夹」里填上数据集文件夹（默认那个就行），按钮才会亮。"
            : issues ? `还有 ${issues} 条没配上原片：先在预览里按红字处理，或把这些实拍序写进「不采用的实拍序」，再重新预览。`
              : "勾上下面这个框（已核对预览中的动作、侧别和机位），按钮才会亮。";
  }
}

form.addEventListener("input", event => {
  if (["checklist", "folder_a", "folder_b"].includes(event.target.id)) overrides = {};
  revision += 1;
  token = "";
  get("previewPanel").hidden = true;
  get("outputActions").hidden = true;
  updateApply();
});
get("confirmed").addEventListener("change", updateApply);
get("destination").addEventListener("input", updateApply);

form.addEventListener("submit", async event => {
  event.preventDefault();
  get("preview").disabled = true;
  get("previewPanel").hidden = true;
  status.textContent = "正在读取清单和视频拍摄时间…";
  const submitted = revision;
  try {
    const data = new FormData(form);
    data.set("overrides", JSON.stringify(overrides));
    const result = await post("preview", data);
    if (submitted !== revision) {
      status.textContent = "输入已更新，请重新预览。";
      return;
    }
    token = result.token;
    previewResult = result;
    ready = result.rows.filter(row => row.files.length).length;
    const issues = result.rows.filter(row => row.issue).length;
    const skipped = result.rows.filter(row => row.skipped).length;
    get("confirmed").checked = false;
    const empty = [];
    if (!result.file_counts[0]) empty.push("主机位");
    if (!result.file_counts[1]) empty.push("相对机位");
    if (empty.length) {
      // 原片已经被上次整理搬走、转成 mp4 了：这时再预览必然一条都对不上，别让满屏红字把人吓住。
      get("previewRows").innerHTML = "";
      status.textContent = `${empty.join("、")}那个文件夹里一个视频都没有（0 条），所以下面没有可核对的行。`
        + `如果你上次已经整理过这批片子：原片被搬走、转成了 mp4，再拿原片目录来预览一定对不上，不是你哪里点错了。`
        + `想把上次整理的结果搬成新结构，填好下面「数据集文件夹」那一格、直接点「改成新结构」，不用预览；`
        + `要重新整理这批，请重新从手机把原片导出来，再选这两个原片目录。`;
      get("previewPanel").hidden = false;
      updateApply();
      return;
    }
    renderPreviewRows();
    status.textContent = `被试 ${result.subject}。主机位：${result.file_counts[0]} 条，相对机位：${result.file_counts[1]} 条。可命名 ${ready} 条，需核对 ${issues} 条，未采用 ${skipped} 条。` +
      (result.order_match ? "" : ` ${result.pair_reason || ""} 按已填实拍序应有 主机位 ${result.expected_counts[0]} 条、相对机位 ${result.expected_counts[1]} 条。`) +
      (result.auto_discarded && result.auto_discarded.length
        ? ` 已按清单自动跳过 ${result.auto_discarded.length} 个没被任何一行采用的实拍序，不用手填。` : "");
    get("previewPanel").hidden = false;
    updateApply();
  } catch (error) {
    status.textContent = error.message;
  } finally {
    get("preview").disabled = false;
  }
});

const humanSize = (bytes) => bytes >= 1e9 ? (bytes / 1e9).toFixed(1) + " GB"
  : bytes >= 1e6 ? (bytes / 1e6).toFixed(0) + " MB" : Math.max(1, Math.round(bytes / 1e3)) + " KB";

function adoptedBytes(rows) {
  const seen = new Set();
  let bytes = 0;
  for (const row of rows) {
    for (const file of row.files) {
      if (seen.has(file.src)) continue;
      seen.add(file.src);
      bytes += file.size || 0;
    }
  }
  return bytes;
}

function reportOrganizeSpend(result) {
  status.textContent = `已整理好：采用 ${result.named_count} 个（在「已处理」里按动作分好了文件夹），未采用 ${result.unused_count} 个（在「未采用」）。`
    + `过程中最多额外占用 ${humanSize(result.peak_extra_bytes)}（一次只多占一个视频），`
    + `净${result.net_bytes <= 0 ? "腾出" : "增加"} ${humanSize(Math.abs(result.net_bytes))}。`
    + (result.cleaned_bytes ? `顺手清掉了上次中断留下的临时文件 ${humanSize(result.cleaned_bytes)}。` : "")
    + `数据集文件夹：${result.output}`;
  outputFolder = result.named;
  get("outputActions").hidden = false;
}

let progressTimer = null;
let progressStarted = 0;

function startProgressWatch(destination, what) {
  const box = get("applyProgressBox");
  const bar = get("applyProgress");
  const label = get("applyProgressText");
  box.hidden = false;
  bar.value = 0;
  label.textContent = `${what}：正在准备……`;
  progressStarted = Date.now();
  const paint = async () => {
    const seconds = Math.round((Date.now() - progressStarted) / 1000);
    let line = `${what}：已等 ${seconds} 秒`;
    try {
      const response = await fetch("../api/checklist/organize-progress?destination="
        + encodeURIComponent(destination));
      const data = await response.json();
      if (data.started && data.total) {
        bar.value = data.percent;
        line = `${what}：已完成 ${data.done} / ${data.total}（${data.percent}%）· 已等 ${seconds} 秒`
          + (data.finished ? " · 正在收尾" : data.current ? ` · 正在处理 ${data.current}` : "");
      }
    } catch (error) {
      // 轮询失败不影响服务器那边的整理，只是这一秒的进度没更新
    }
    label.textContent = line;
  };
  paint();
  progressTimer = setInterval(paint, 1000);
}

function stopProgressWatch(finished) {
  if (progressTimer) clearInterval(progressTimer);
  progressTimer = null;
  get("applyProgress").value = finished ? 100 : 0;
  get("applyProgressText").textContent = finished ? "整理完成：100%" : "整理中断了，修好后点「继续上次没做完的整理」。";
}

get("rehearsal").addEventListener("click", async () => {
  const destination = get("destination").value;
  if (!destination) {
    status.textContent = "先在「更改数据集文件夹」里填上数据集文件夹，再点试运行。";
    get("destination").scrollIntoView({block: "center"});
    return;
  }
  if (!confirm(`试运行：真转 2 个视频到 ${destination} 里，验完就把临时文件删掉。原片一个都不动。继续？`)) return;
  get("rehearsal").disabled = true;
  status.textContent = "正在试运行（真转码，可能要几秒到几十秒）……";
  const box = get("rehearsalBox");
  const line = get("rehearsalText");
  box.hidden = false;
  line.textContent = "正在跑，别关这一页……";
  try {
    const result = await post("rehearsal", {token, destination}, true);
    const detail = result.samples.map(sample =>
      `${sample.name}（原片 ${humanSize(sample.source_bytes)}${sample.duration ? `、时长 ${sample.duration} 秒` : ""} → 成品 ${humanSize(sample.output_bytes)}，处理用时 ${sample.seconds} 秒）`).join("；");
    const text = `通过：真转了 ${result.samples.length} 个视频、每个都整段读回来验过，全部能播。`
      + `这次用的是${result.encode || "CPU 编码"}。`
      + `明细：${detail}。`
      + `原片一个没动、临时文件已删除、数据集文件夹还剩 ${humanSize(result.free_bytes)}。`
      + `结论：这台机器能读片子、能转码、能写盘、能读回 —— 可以点「整理成数据集」了。`
      + (result.record ? `这份结果也写进了：${result.record}` : "");
    line.textContent = text;
    status.textContent = text;
  } catch (error) {
    line.textContent = `失败：${error.message} 原片一个没动、临时文件已清掉，先别点整理，把这段提示发给开发。`;
    status.textContent = line.textContent;
  } finally {
    get("rehearsal").disabled = false;
  }
});

get("resume").addEventListener("click", async () => {
  const destination = get("destination").value;
  if (!destination) {
    status.textContent = "先在「更改数据集文件夹」里填上上次那个文件夹，再点这里继续。";
    get("destination").scrollIntoView({block: "center"});
    return;
  }
  if (!confirm(`接着整理 ${destination} 里上次没做完的那批？已经做好的不会重做、原片也不会再动。`)) return;
  get("resume").disabled = true;
  let done = false;
  startProgressWatch(destination, "正在继续整理");
  try {
    reportOrganizeSpend(await post("resume", {token, destination}, true));
    done = true;
  } catch (error) {
    status.textContent = error.message;
  } finally {
    stopProgressWatch(done);
    get("resume").disabled = false;
  }
});

get("migrate").addEventListener("click", async () => {
  const destination = get("destination").value.trim();
  if (!destination) {
    status.textContent = "先在「更改数据集文件夹」里填上那个数据集文件夹（就是你以前整理时选的那个），再点这里。";
    get("destination").scrollIntoView({block: "center"});
    return;
  }
  const button = get("migrate");
  button.disabled = true;
  status.textContent = "正在看这个文件夹里有什么要搬……";
  try {
    let response = await fetch("/nq-name/api/checklist/migrate", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({destination, apply: false}),
    });
    let result = await response.json();
    if (!response.ok) throw new Error(result.error || "打不开这个文件夹");
    const lines = [`要把 ${result.count} 个东西搬进「${result.subject}」（共 ${humanSize(result.bytes)}）：`,
      ...(result.plan || [])];
    if (result.count > (result.plan || []).length) lines.push("……");
    if (!confirm(`${lines.join("\n")}\n\n只挪位置、改文件夹名，视频一个字节都不动。现在搬吗？`)) {
      status.textContent = "没有搬（你点了取消）。";
      return;
    }
    status.textContent = "正在搬……";
    response = await fetch("/nq-name/api/checklist/migrate", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({destination, apply: true}),
    });
    result = await response.json();
    if (!response.ok) throw new Error(result.error || "搬的时候出错");
    status.textContent = `搬好了：${result.moved} 个东西进了「${result.subject}」。`
      + `现在里面是「已处理」（每个动作一个文件夹）和「未采用」，视频一个字节都没动。`
      + `数据集文件夹：${result.project_root}`;
    outputFolder = result.named;
    get("outputActions").hidden = false;
  } catch (error) {
    status.textContent = error.message;
  } finally {
    button.disabled = false;
  }
});

get("apply").addEventListener("click", async () => {
  if (!token || !get("confirmed").checked) return;
  const destination = get("destination").value.trim();
  if (!destination) {
    status.textContent = "先在「更改数据集文件夹」里填上数据集文件夹，再点这里。";
    get("destination").scrollIntoView({block: "center"});
    return;
  }
  const total = previewResult.rows.reduce((count, row) => count + row.files.length, 0);
  const message = `会就地整理 ${total} 个视频（采用的原片共 ${humanSize(adoptedBytes(previewResult.rows))}）：`
    + `采用的改名成 mp4 放进「已重命名」，其余原片原样搬进「未采用」。原片会被搬走、不再保留副本；`
    + `过程中最多只多占一个视频的空间，不会先复制一整份。`;
  if (!confirm(message + " 继续？")) return;
  get("apply").disabled = true;
  status.textContent = `正在整理成数据集：${total} 个视频。要转码，可能要几分钟，这一步结束前别关页面。`;
  startProgressWatch(destination, "正在整理成数据集");
  let done = false;
  try {
    reportOrganizeSpend(await post("apply", {token, destination}, true));
    done = true;
  } catch (error) {
    status.textContent = error.message;
  } finally {
    stopProgressWatch(done);
    token = "";
    updateApply();
    if (done && get("applyHint")) get("applyHint").textContent = "已整理完成。";
  }
});

const openOutput = get("openOutput");
if (openOutput) {
  openOutput.addEventListener("click", async () => {
    try {
      const response = await fetch("/nq-name/api/checklist/open-output", {method: "POST"});
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || "打不开文件夹");
      status.textContent = `数据集在：${result.output}`;
    } catch (error) {
      status.textContent = error.message;
    }
  });
}

get("startLabel").addEventListener("click", async () => {
  if (!outputFolder) return;
  try {
    const response = await fetch("/nq-label/api/config", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({folder: outputFolder}),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || "无法打开标注目录");
    window.location.href = "/nq-label/?start=1";
  } catch (error) {
    status.textContent = error.message;
  }
});

const usbDialog = get("usbDialog");
if (usbDialog) {
  let phone = "";
  let videos = [];
  let slot = "";
  const checked = new Set();
  const usbStatus = get("usbStatus");
  const usbCopy = get("usbCopy");
  const usbDate = get("usbDate");
  const usbList = get("usbFiles");
  const visible = () => videos.filter(video => !usbDate.value || video.date.startsWith(usbDate.value));
  const updateSelection = () => {
    usbCopy.disabled = checked.size === 0;
    usbCopy.textContent = `导入已勾选的 ${checked.size} 条视频`;
  };
  const showFiles = () => {
    usbList.replaceChildren();
    for (const video of visible()) {
      const caption = document.createElement("label");
      const control = document.createElement("input");
      control.type = "checkbox";
      control.checked = checked.has(video.id);
      control.addEventListener("change", () => {
        if (control.checked) checked.add(video.id);
        else checked.delete(video.id);
        updateSelection();
      });
      const clock = video.seconds
        ? `${Math.floor(video.seconds / 60)}:${String(video.seconds % 60).padStart(2, "0")}` : "";
      const detail = [
        video.date || "日期未读取",
        video.size ? `${(video.size / 1048576).toFixed(1)} MB` : "",
        clock,
      ].filter(Boolean).join(" · ");
      caption.append(control, ` ${video.name}  ${detail}`);
      usbList.append(caption);
    }
    updateSelection();
  };
  for (const button of document.querySelectorAll("[data-usb]")) {
    button.addEventListener("click", () => {
      slot = button.dataset.usb;
      checked.clear();
      get("usbTitle").textContent = "从 USB 导入" + (slot === "A" ? "主机位" : "相对机位");
      usbStatus.textContent = "";
      get("usbSelection").hidden = true;
      updateSelection();
      usbDialog.showModal();
    });
  }
  usbDate.addEventListener("change", showFiles);
  get("usbSelectAll").addEventListener("click", () => {
    visible().forEach(video => checked.add(video.id));
    showFiles();
  });
  get("usbClose").addEventListener("click", () => usbDialog.close());
  usbDialog.addEventListener("cancel", event => {
    if (get("usbClose").disabled) event.preventDefault();
  });
  get("usbScan").addEventListener("click", async () => {
    get("usbScan").disabled = true;
    get("usbClose").disabled = true;
    get("usbSelection").hidden = true;
    checked.clear();
    updateSelection();
    usbStatus.textContent = "正在读取手机…";
    try {
      const response = await fetch("../api/checklist/usb");
      const result = await response.json();
      if (!response.ok) throw new Error(result.error);
      phone = result.device;
      videos = result.videos;
      const dates = [...new Set(videos.map(video => video.date.slice(0, 10)).filter(Boolean))].sort().reverse();
      usbDate.replaceChildren(new Option("全部日期", ""), ...dates.map(date => new Option(date, date)));
      usbStatus.textContent = videos.length ? `${phone}，共 ${videos.length} 条。请勾选本次拍摄的原片。`
        : "没有找到视频。先在资源管理器里点开「Apple iPhone → Internal Storage → DCIM」：看不到视频就是电脑还没拿到手机内容（解锁后重新插线、弹「信任」时点信任，或装 Apple Devices）；看得到视频则是视频还只存在拍摄 App 里，请先导出到相册。";
      if (videos.length && dates.length === 0) {
        usbStatus.textContent += " 这台手机读不出拍摄日期：可以按文件名和大小挑，或直接点「勾选当前显示的全部视频」。";
      }
      get("usbSelection").hidden = videos.length === 0;
      showFiles();
    } catch (error) {
      usbStatus.textContent = error.message;
    } finally {
      get("usbScan").disabled = false;
      get("usbClose").disabled = false;
    }
  });
  usbCopy.addEventListener("click", async () => {
    get("usbScan").disabled = true;
    get("usbClose").disabled = true;
    get("usbSelection").hidden = true;
    usbCopy.disabled = true;
    usbStatus.textContent = "正在复制原片。请保持连接和解锁，完成前请勿拔线。";
    try {
      const imported = await post("usb", {device: phone, ids: [...checked], slot}, true);
      const target = get("folder_" + slot.toLowerCase());
      target.value = imported.folder;
      target.dispatchEvent(new Event("input", {bubbles: true}));
      status.textContent = `${slot === "A" ? "主机位" : "相对机位"}已导入 ${imported.count} 条。` +
        (slot === "A" ? "可以拔下这台，接相对机位那台。" : "请选择机位并预览匹配。");
      usbDialog.close();
    } catch (error) {
      usbStatus.textContent = error.message;
      get("usbSelection").hidden = false;
    } finally {
      get("usbScan").disabled = false;
      get("usbClose").disabled = false;
      updateSelection();
    }
  });
}
