(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const fragment = window.location.hash.slice(1);
  if (/^[a-f0-9]{64}$/.test(fragment)) {
    sessionStorage.setItem("hx-console-token", fragment);
    history.replaceState(null, "", location.pathname);
  }
  const token = sessionStorage.getItem("hx-console-token");
  const names = {Check:"检查环境", Prepare:"准备环境", Start:"启动企点", Stop:"停止企点", Status:"刷新状态", Screen:"打开企点画面"};
  const advice = {
    REBOOT_REQUIRED:"保存其他工作后手动重启 Windows，重新打开企点工作台，再点「准备环境」继续。",
    WSL_KERNEL_RESTART_REQUIRED:"专用内核已配置。请保存工作，联系运维在合适时间重启 WSL，或手动重启 Windows；随后重新点击「准备环境」。",
    PREPARE_REQUIRED:"请点击「准备环境」，完成后再启动企点。",
    VIRTUALIZATION_UNAVAILABLE:"硬件虚拟化不可用，请联系运维检查固件和 Windows 虚拟化配置。",
    STANDARD_USER_REQUIRED:"请关闭管理权限窗口，以交易员自己的普通 Windows 用户身份重新打开工作台。",
    WINDOWS_INSTALLER_BUSY:"另一项 Windows 安装正在进行。请等它结束后重新准备环境。",
    WSL_SERVICE_UNAVAILABLE:"WSL 服务目前不可用。请由运维检查服务状态后重试。",
    WSL_KEEPER_NOT_READY:"未能维持专用 Linux 环境。请先检查环境，确认 WSL 可用后重新启动企点。",
    WSL_KEEPER_LOST:"专用 Linux 环境的连接意外结束。请检查环境后重新启动企点。",
    WSL_UNAVAILABLE:"系统未提供可用的 WSL 入口。请点击「准备环境」安装所需组件。",
    OPERATION_BUSY:"另一项环境操作正在进行，请稍后刷新。",
    PAYLOAD_MISSING:"安装文件不完整。请使用完整离线安装包修复安装。",
    DISTRO_NAME_CONFLICT:"同名 Linux 环境已存在。请保留现有数据，联系运维核对发行版归属。",
    ELEVATION_DECLINED:"系统授权已取消。需要继续安装时，以当前用户重新点击「准备环境」并确认系统提示。",
    BINDER_KERNEL_CONFLICT:"检测到与当前 WSL 配置冲突的内核。请联系运维核对现有内核配置后，再检查环境。",
    SCREEN_ENDPOINT_UNAVAILABLE:"企点画面尚未就绪。请先启动企点，待安卓环境就绪后重新打开画面。",
    SCREEN_ADB_SERVER_FAILED:"本次画面专用的 ADB 服务未能在本机端口就绪。请重新打开企点画面；若仍失败，请向运维提供状态码 SCREEN_ADB_SERVER_FAILED。",
    SCREEN_COMPONENT_MISSING:"缺少画面组件。请使用完整安装包修复安装，再打开企点画面。",
    SCREEN_START_FAILED:"企点画面未能打开。请刷新运行状态并重试，若仍失败请联系运维。",
    BOOTSTRAP_MISSING:"缺少环境管理程序。请使用完整安装包修复安装。",
    BOOTSTRAP_NO_RESULT:"环境管理程序未返回有效状态。请检查安装是否完整，以及 PowerShell 执行策略。",
    LOCAL_COMMAND_FAILED:"本地操作未完成。请刷新状态并重试，若仍失败请联系运维。",
    SCREEN_OPEN:"企点画面已打开，可在独立窗口中登录。",
    SCREEN_ALREADY_OPEN:"企点画面已经打开，请切换到 Huaxia Qidian 窗口。",
    DISK_SPACE_LOW:"磁盘空间不足。请按部署说明释放安装目录和 WSL 数据目录所在磁盘的空间。",
    VIRTUALIZATION_DISABLED:"硬件虚拟化尚未启用。请联系运维检查固件和 Windows 虚拟化配置。"
  };
  const buttons = [...document.querySelectorAll("[data-action]")];
  let last = null;
  let pending = false;
  let syncing = false;

  function notice(text, kind="warn") {
    const box = $("notice");
    box.hidden = !text;
    box.textContent = text || "";
    box.dataset.kind = kind;
  }
  function setFact(id, val, yes, no) {
    const node = $(id);
    node.textContent = val === true ? yes : val === false ? no : "待检查";
    node.dataset.state = val === true ? "good" : val === false ? "warn" : "unknown";
  }
  function flag(value, good, bad) {
    return value === good ? true : value === bad ? false : undefined;
  }
  function firstBool(...values) {
    return values.find(v => typeof v === "boolean");
  }
  function message(entry) {
    if (advice[entry.status]) return advice[entry.status];
    if (!entry.ok) return "请刷新状态后重试；若仍失败，请向运维提供状态码 " + entry.status + "。";
    return entry.action === "Check" || entry.action === "Status" ? "已读取本机状态" : "操作已完成";
  }
  function describe(s) {
    const c = s.current || {}, g = c.guest || {};
    const android = firstBool(flag(g.HX_ANDROID, "ready", "stopped"), flag(g.HX_SERVICE, "active", "inactive"), c.status === "STOPPED" ? false : undefined);
    const installed = flag(g.HX_APP, "installed", "missing");
    const ready = flag(g.HX_ADB, "ready", "unavailable");
    return {c, g, running: undefined, android, installed, ready};
  }
  function render(s) {
    last = s;
    const {c, g, running, android, installed, ready} = describe(s);
    const busy = s.busy;
    const registered = c.registered;
    setFact("features", c.features_ready, "已启用", "待启用");
    setFact("wsl", c.wsl_installed, "已安装", "待安装");
    setFact("linux", registered, "已注册", "待准备");
    const runtime = $("android");
    const stopped = c.registered === false || android === false || running === false;
    let caption = "待检查", color = "unknown";
    if (running === true) { caption = "正在运行"; color = "good"; }
    else if (s.screen) { caption = "画面已打开"; color = "good"; }
    else if (g.HX_ANDROID === "starting") { caption = "安卓正在启动"; color = "warn"; }
    else if (android === true && installed === true && ready === true) { caption = "客户端可打开"; color = "good"; }
    else if (android === true) { caption = "安卓环境已启动"; color = "good"; }
    else if (stopped) { caption = "未运行"; color = "warn"; }
    runtime.textContent = caption;
    runtime.dataset.state = color;
    $("client-description").textContent = s.screen ? "企点画面已在独立窗口打开。"
      : running === true || ready === true ? "可打开企点画面，在客户端内登录或继续操作。"
      : c.prepared === false || registered === false || c.wsl_installed === false ? "首次使用请先准备运行环境。"
      : installed === false ? "企点客户端尚待安装，请先准备运行环境。"
      : last.current ? "可启动企点，然后打开客户端画面。" : "正在读取本机状态…";
    buttons.forEach(button => {
      const act = button.dataset.action;
      let disabled = !!busy || pending;
      if (act === "Screen" && (!s.current || c.prepared === false || registered === false || android === false || ready === false || s.reboot)) disabled = true;
      if (act === "Start" && (!s.current || c.prepared === false || s.reboot || registered === false || running === true)) disabled = true;
      if (act === "Stop" && (s.reboot || registered === false || (android === false && !s.screen))) disabled = true;
      button.disabled = disabled;
    });
    const busyBox=$("busy");
    busyBox.hidden=!busy;
    busyBox.textContent=busy ? names[busy.action] + "进行中…" + (busy.action === "Prepare" ? " 如果 Windows 请求授权，请在系统窗口中确认。" : "") : "";
    const recent=s.history || [];
    if (s.reboot) notice(advice[s.reboot] || advice.REBOOT_REQUIRED);
    else if (recent.length && !recent[0].ok) notice(message(recent[0]), "error");
    else notice("");
    const items = recent.map(row => {
      const item=document.createElement("li"), label=document.createElement("span");
      label.textContent=names[row.action] || "本地操作";
      const detail=document.createElement("small");
      detail.textContent=message(row);
      label.append(detail);
      const when=document.createElement("time");
      const date=new Date(row.finished*1000);
      when.dateTime=date.toISOString();
      when.textContent=date.toLocaleTimeString("zh-CN",{hour:"2-digit",minute:"2-digit",second:"2-digit",hour12:false});
      item.append(label,when);
      return item;
    });
    $("history").replaceChildren(...items);
    $("empty").hidden=!!items.length || !!busy;
  }

  async function call(path, action) {
    if (!token) throw Error("auth");
    const opts={method:action ? "POST" : "GET",cache:"no-store",credentials:"omit",headers:{Authorization:"Bearer "+token}};
    if (action) {
      opts.headers["Content-Type"]="application/json";
      opts.body=JSON.stringify({action});
    }
    const r=await fetch(path,opts);
    if (!r.ok) throw Error(r.status === 403 ? "auth" : r.status === 409 ? "busy" : "network");
    return r.json();
  }
  function failure(err) {
    buttons.forEach(button => button.disabled=true);
    notice(err.message === "auth" ? "此页面的本机会话已失效。请从桌面重新打开企点工作台。"
      : "暂时无法连接本机工作台。请稍候，或从桌面重新打开。", "error");
  }
  async function refresh() {
    if (syncing) return;
    syncing=true;
    try {render(await call("/api/state"));}
    catch(err){failure(err);}
    finally {syncing=false;}
  }
  for (const button of buttons) button.addEventListener("click",async () => {
    if (pending || !token) return;
    pending=true;
    if (last) render(last);
    try {await call("/api/action",button.dataset.action);}
    catch(err){ if(err.message!=="busy") failure(err); }
    finally {pending=false;await refresh();}
  });
  refresh();
  setInterval(() => {if (!document.hidden) refresh();},1800);
  document.addEventListener("visibilitychange",() => {if (!document.hidden) refresh();});
})();
