/* ============================================================================
 * 医院感染监测漏报筛查系统 · 主屏脚本
 * ----------------------------------------------------------------------------
 * 主屏只有一个主角：**候选表格**。这一层做四件事：
 *
 *   1. 取数 —— 拉 GET /api/candidates（分页 + 按监测月份 / 科室 / 状态过滤，
 *      **参数名与后端一一对应**：period / dept / status / limit / offset）；
 *   2. 渲染 —— 每行一条候选，结论四值与状态都用「色 + 图标 + 文字」三重表达
 *      （颜色不单独承载信息：截图打印、色弱用户读到的是同一句话）；
 *   3. 四态 —— 加载（骨架屏）/ 空（给下一步动作与投递目录）/ 错（稳定错误码
 *      + 院方可执行的动作）/ 禁用（状态不允许的动作，禁用要说清为什么）；
 *   4. 状态提示 —— 顶部告警区（写回待重投）与操作结果轻提示。
 *
 * 纪律：
 *   * 脚本里不出现裸色值与裸字号（界面样式一律走 tokens.css）；
 *   * 图标一律用本地 Lucide 精灵（<use href="#i-…">），emoji 不得作图标；
 *   * **系统不自动推进**：候选状态只能由医师的显式动作推进。
 * ========================================================================== */

(function () {
  "use strict";

  /** 页面四态：与 app.css 里 body[data-view-state] 的取值一一对应 */
  var VIEW_STATES = ["ready", "loading", "empty", "error"];

  /** 判定结论四值 → 徽标（色 + 图标 + 文字） */
  var VERDICT_BADGES = {
    complete: { cls: "verdict--complete", icon: "i-circle-check", label: "要素齐备" },
    missing: { cls: "verdict--missing", icon: "i-circle-alert", label: "要素缺失" },
    conflict: { cls: "verdict--conflict", icon: "i-triangle-alert", label: "来源冲突" },
    undetermined: { cls: "verdict--undetermined", icon: "i-circle-help", label: "不可判定" }
  };

  /** 候选状态 → 徽标（色 + 图标 + 文字） */
  var STATUS_BADGES = {
    draft: { cls: "status--draft", icon: "i-file-clock", label: "候选草稿" },
    confirmed: { cls: "status--confirmed", icon: "i-badge-check", label: "已确认" },
    reported: { cls: "status--reported", icon: "i-send", label: "已上报" },
    returned: { cls: "status--returned", icon: "i-undo-2", label: "退回补录" },
    rejected: { cls: "status--rejected", icon: "i-circle-x", label: "已驳回" },
    withdrawn: { cls: "status--withdrawn", icon: "i-rotate-ccw", label: "已撤回" }
  };

  /** 写回待重投（在候选状态之外的一条附加标记） */
  var WRITE_BACK_BADGE = {
    cls: "status--pending",
    icon: "i-triangle-alert",
    label: "写回待重投"
  };

  /* ---------------------------------------------------------------------
   * 判定链进度带（中栏）
   * ---------------------------------------------------------------------
   * 五要素顺序**固定**（诊断 → 培养 → 手术 → 抗菌药物 → 体温），
   * 与后端判定链的执行顺序一致 —— 后端每判完一个要素就推一条
   * ``step_done``，界面按 ``event.element`` 定位方块，点亮一个是一个。
   *
   * 方块状态五值：
   *   idle      未开始（还没判到这一步）
   *   running   正在判定（上一要素已完成，这一步在判）
   *   done      已判定（结论与依据都拿到了）
   *   degraded  已降级（这一步抛错或超时，结论作废）
   *   unknown   状态未知（断线重连后中间那段事件补不回来 —— **不显示假状态**）
   *
   * 颜色只表达「要不要人看一眼」：**色 + 图标 + 文字**三重表达，
   * 颜色不单独承载信息（截图打印、色弱用户读到的是同一句话）。
   * ------------------------------------------------------------------- */

  var CHAIN_ELEMENTS = ["诊断", "培养", "手术", "抗菌药物", "体温"];

  /** 方块状态 → 文案与图标（图标是状态，不是结论） */
  var CHAIN_STATES = {
    idle: { label: "未开始", icon: "i-circle-dashed" },
    running: { label: "正在判定", icon: "i-loader-circle" },
    done: { label: "已判定", icon: "i-circle-check" },
    degraded: { label: "已降级", icon: "i-triangle-alert" },
    unknown: { label: "状态未知，请点回放", icon: "i-circle-help" }
  };

  /** 结论四值 → 文案与图标（判定结果是谁，冲突用警告语气） */
  var CHAIN_VERDICTS = {
    complete: { label: "要素齐备", icon: "i-circle-check" },
    missing: { label: "要素缺失", icon: "i-circle-alert" },
    conflict: { label: "来源冲突", icon: "i-triangle-alert" },
    undetermined: { label: "不可判定", icon: "i-circle-help" }
  };

  /* ---------------------------------------------------------------------
   * 要素级证据卡（右栏）与四个确认动作
   * ---------------------------------------------------------------------
   * 这一栏回答院感医师三个问题：**缺哪个要素 / 跟哪条口径冲突 / 依据
   * WS/T 312—2023 哪一节**，并把「人工确认门」的四个动作摆在这里：
   *
   *   确认 / 驳回 / 退回补录 / 撤回
   *
   * **可用性由服务端说了算**：按钮是否可点，取自候选详情里的
   * ``legal_actions``（确认门状态机的迁移表），界面不自己另判一套 ——
   * 两处各判一套必然漂移。禁用时把「为什么不可点」写进 title。
   *
   * **操作后立即回读**：动作成功后重新 GET 一遍这条候选，核对状态确实
   * 变了，并与事件流推来的 ``candidate_changed`` **交叉核对**；两边对不
   * 上就明说「状态不一致，请刷新」，**不静默改数据**。
   * ------------------------------------------------------------------- */

  /** 四个确认动作的界面约定（标签 / 图标 / 接口路径 / 必填项）。 */
  var EVIDENCE_ACTIONS = {
    confirm: {
      label: "确认",
      icon: "i-check",
      path: "/confirm",
      requireReason: false,
      requireElements: false,
      hint: "确认后这条候选计入漏报率分子。感染与否由医师判断，系统只判要素齐备性。"
    },
    reject: {
      label: "驳回",
      icon: "i-x",
      path: "/reject",
      requireReason: true,
      requireElements: false,
      hint: "驳回表示「不是感染病例」，必须写明理由（终态，不可再改）。"
    },
    return_for_completion: {
      label: "退回补录",
      icon: "i-undo-2",
      path: "/return",
      requireReason: true,
      requireElements: true,
      hint: "退回给责任科室补录，须列明需补哪些要素并写明理由。"
    },
    withdraw: {
      label: "撤回",
      icon: "i-rotate-ccw",
      path: "/withdraw",
      requireReason: true,
      requireElements: false,
      hint: "撤回保留原记录、不物理删除（终态），必须写明理由。"
    }
  };

  /** 动作在界面上的按钮 id（按动作名取）。 */
  var EVIDENCE_BUTTONS = {
    confirm: "btn-evidence-confirm",
    reject: "btn-evidence-reject",
    return_for_completion: "btn-evidence-return",
    withdraw: "btn-evidence-withdraw"
  };

  /** 全局状态容器 */
  var state = {
    viewState: "ready",
    preview: false,
    meta: { inbox_dir: "", rule_version: "", page_size: 50, outbound_configured: false, error_hints: {} },
    filters: { period: "", dept: "", status: "" },
    page: { limit: 50, offset: 0, total: 0 },
    candidates: [],
    filtered: [],
    selectedKey: "",
    operator: "",
    search: "",
    /* 视图：candidates（漏报候选）/ ledger（上报台账）/ report（监测周报） */
    view: "candidates",
    /* 上报台账：只列已确认 + 已上报 */
    ledger: { period: "", items: [], total: 0, limit: 50, offset: 0 },
    /* 监测周报：复算结果与导出状态 */
    report: { period: "", payload: null },
    stream: {
      status: "idle",      /* idle | live | down */
      lastEventId: null,
      source: null
    },
    /* 判定链进度带：按病例主键分桶，界面一次只展示一条病例的链条 */
    chain: {
      cases: {},           /* case_key -> { steps: { 要素 -> 步状态 } } */
      activeKey: "",       /* 当前展示的病例主键 */
      gap: null            /* 补不回来的那段（断线重连时由 stream_gap 事件写入） */
    },
    /* 要素级证据卡：当前展示的候选、它的合法动作与交叉核对状态 */
    evidence: {
      key: "",             /* 当前展开的候选主键 */
      detail: null,        /* GET /api/candidates/{key} 的返回 */
      legalActions: [],    /* 服务端给的合法动作（迁移表的唯一真源） */
      status: "",
      formAction: "",      /* 正在填的动作（空 = 表单收起） */
      expectedStatus: "",  /* 动作后**期望**到达的状态（用于回读校验） */
      streamStatus: "",    /* 事件流推来的状态（用于交叉核对） */
      streamSeen: false,   /* 事件流是否已就这条候选推过状态 */
      mismatch: ""         /* 不一致的说明（空 = 一致） */
    },
    alerts: []            /* 待重投的上报（顶部告警区） */
  };

  var dom = {};

  function cacheDom() {
    dom.body = document.body;
    dom.region = document.getElementById("candidate-region");
    dom.tableBody = document.getElementById("candidate-body");
    dom.count = document.getElementById("candidate-count");
    dom.chain = document.getElementById("chain");
    dom.chainNoteIdle = document.getElementById("chain-note-idle");
    dom.chainNoteEmpty = document.getElementById("chain-note-empty");
    dom.chainNoteGap = document.getElementById("chain-note-gap");
    dom.streamChip = document.getElementById("stream-chip");
    dom.streamText = document.getElementById("stream-text");
    dom.pendingChip = document.getElementById("pending-chip");
    dom.pendingCount = document.getElementById("pending-count");
    dom.alertRegion = document.getElementById("alert-region");
    dom.alertList = document.getElementById("alert-list");

    /* 筛选控件 —— 参数名与 /api/candidates 的查询参数一一对应 */
    dom.dept = document.getElementById("f-dept");
    dom.period = document.getElementById("f-period");
    dom.status = document.getElementById("f-status");
    dom.search = document.getElementById("f-search");
    dom.operator = document.getElementById("f-operator");
    dom.btnRefresh = document.getElementById("btn-refresh");
    dom.btnRetry = document.getElementById("btn-retry");
    dom.btnResetFilter = document.getElementById("btn-reset-filter");

    /* 分页条 */
    dom.pager = document.getElementById("pager");
    dom.pagerSummary = document.getElementById("pager-summary");
    dom.btnPrev = document.getElementById("btn-prev");
    dom.btnNext = document.getElementById("btn-next");

    /* 四态文案插槽 */
    dom.emptyTitle = document.getElementById("empty-title");
    dom.emptyDesc = document.getElementById("empty-desc");
    dom.emptyInbox = document.getElementById("empty-inbox");
    dom.errorTitle = document.getElementById("error-title");
    dom.errorCode = document.getElementById("error-code-value");
    dom.errorMessage = document.getElementById("error-message");
    dom.errorHint = document.getElementById("error-hint");

    /* 轻提示 */
    dom.toastRegion = document.getElementById("toast-region");

    /* 要素级证据卡（右栏）+ 四操作 */
    dom.evidencePanel = document.getElementById("evidence-panel");
    dom.evidenceBody = document.getElementById("evidence-body");
    dom.evidenceChip = document.getElementById("evidence-chip");
    dom.evidenceVerdict = document.getElementById("evidence-verdict");
    dom.evidenceStatus = document.getElementById("evidence-status");
    dom.evidenceCaseKey = document.getElementById("evidence-case-key");
    dom.evidenceBasis = document.getElementById("evidence-basis");
    dom.evidenceGaps = document.getElementById("evidence-gaps");
    dom.evidenceElements = document.getElementById("evidence-elements");
    dom.evidenceHistory = document.getElementById("evidence-history");
    dom.evidenceErrorCode = document.getElementById("evidence-error-code");
    dom.evidenceErrorMessage = document.getElementById("evidence-error-message");
    dom.evidenceErrorHint = document.getElementById("evidence-error-hint");
    dom.evidenceRetryRead = document.getElementById("btn-evidence-retry-read");
    dom.evidenceAlert = document.getElementById("evidence-alert");
    dom.evidenceAlertCode = document.getElementById("evidence-alert-code");
    dom.evidenceAlertAction = document.getElementById("evidence-alert-action");
    dom.evidenceRetry = document.getElementById("btn-evidence-retry");
    dom.evidenceMismatch = document.getElementById("evidence-mismatch");
    dom.evidenceMismatchDetail = document.getElementById("evidence-mismatch-detail");
    dom.evidenceRefresh = document.getElementById("btn-evidence-refresh");
    dom.evidenceForm = document.getElementById("evidence-form");
    dom.evidenceFormTitle = document.getElementById("evidence-form-title");
    dom.evidenceFormHint = document.getElementById("evidence-form-hint");
    dom.evidenceOperator = document.getElementById("evidence-operator");
    dom.evidenceReasonField = document.getElementById("evidence-reason-field");
    dom.evidenceReasonRequired = document.getElementById("evidence-reason-required");
    dom.evidenceReason = document.getElementById("evidence-reason");
    dom.evidenceElementsField = document.getElementById("evidence-elements-field");
    dom.evidenceElementsList = document.getElementById("evidence-elements-list");
    dom.evidenceElementsExtra = document.getElementById("evidence-elements-extra");
    dom.evidenceFormError = document.getElementById("evidence-form-error");
    dom.evidenceSubmit = document.getElementById("btn-evidence-submit");
    dom.evidenceCancel = document.getElementById("btn-evidence-cancel");

    /* 上报台账视图 */
    dom.ledgerRegion = document.getElementById("ledger-region");
    dom.ledgerBody = document.getElementById("ledger-body");
    dom.ledgerCount = document.getElementById("ledger-count");
    dom.ledgerTotal = document.getElementById("ledger-total");
    dom.ledgerRuleVersion = document.getElementById("ledger-rule-version");
    dom.ledgerPeriod = document.getElementById("f-ledger-period");
    dom.ledgerErrorCode = document.getElementById("ledger-error-code");
    dom.ledgerErrorMessage = document.getElementById("ledger-error-message");
    dom.ledgerErrorHint = document.getElementById("ledger-error-hint");

    /* 监测周报视图 */
    dom.reportRegion = document.getElementById("report-region");
    dom.reportPeriod = document.getElementById("f-report-period");
    dom.reportRuleVersion = document.getElementById("report-rule-version");
    dom.reportBasis = document.getElementById("report-basis");
    dom.metricUnderreportRate = document.getElementById("metric-underreport-rate");
    dom.metricUnderreportBasis = document.getElementById("metric-underreport-basis");
    dom.metricIncidenceRate = document.getElementById("metric-incidence-rate");
    dom.metricIncidenceBasis = document.getElementById("metric-incidence-basis");
    dom.metricConfirmedEpisodes = document.getElementById("metric-confirmed-episodes");
    dom.metricReportedEpisodes = document.getElementById("metric-reported-episodes");
    dom.reportSpectrumBody = document.getElementById("report-spectrum-body");
    dom.reportSpectrumCount = document.getElementById("report-spectrum-count");
    dom.reportCasesBody = document.getElementById("report-cases-body");
    dom.reportCasesCount = document.getElementById("report-cases-count");
    dom.reportErrorCode = document.getElementById("report-error-code");
    dom.reportErrorMessage = document.getElementById("report-error-message");
    dom.reportErrorHint = document.getElementById("report-error-hint");
    dom.btnReportExportCsv = document.getElementById("btn-report-export-csv");
    dom.btnReportExportHtml = document.getElementById("btn-report-export-html");
  }

  /* ---------------------------------------------------------------------
   * 状态容器
   * ------------------------------------------------------------------- */

  /**
   * 切换页面四态，并同步 aria-busy（加载态用 aria-busy 表达「正在取数」）。
   * @param {string} next ready | loading | empty | error
   */
  function setViewState(next) {
    if (VIEW_STATES.indexOf(next) === -1) { return; }
    state.viewState = next;
    dom.body.setAttribute("data-view-state", next);
    /* 候选视图自己带一份四态：台账 / 周报各有各的状态，
       候选视图的「空」不该把它们的表格一起藏掉。 */
    var panel = document.querySelector('[data-view-panel="candidates"]');
    if (panel) { panel.setAttribute("data-view-state", next); }
    if (dom.region) {
      dom.region.setAttribute("aria-busy", next === "loading" ? "true" : "false");
    }
    /* 空态与判定链说明行互斥（进度带下方的三行说明） */
    renderChainNote();
  }

  /**
   * 更新事件流指示灯。状态同时用「颜色 + 图标 + 文字」表达，
   * 不靠颜色单独承载含义。
   */
  function setStreamStatus(status, label) {
    state.stream.status = status;
    if (dom.streamChip) { dom.streamChip.setAttribute("data-stream-state", status); }
    if (dom.streamText) { dom.streamText.textContent = label; }
  }

  /* ---------------------------------------------------------------------
   * 小工具
   * ------------------------------------------------------------------- */

  /** 建一个 <svg><use href="#i-…"></svg> 图标（本地精灵，不用 emoji）。 */
  function icon(name, className) {
    var svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("class", className || "icon");
    svg.setAttribute("aria-hidden", "true");
    var use = document.createElementNS("http://www.w3.org/2000/svg", "use");
    use.setAttribute("href", "#" + name);
    svg.appendChild(use);
    return svg;
  }

  /** 建一个带 class 的元素。 */
  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) { node.className = className; }
    if (text !== undefined && text !== null) { node.textContent = String(text); }
    return node;
  }

  /**
   * 把「可能是列表、也可能是分号连起来的字符串」的字段统一成字符串数组。
   *
   * 病原体名在两条路上形态不一样：候选接口给的是 ``["铜绿假单胞菌"]``，
   * 周报逐例行给的是 ``"铜绿假单胞菌;金黄色葡萄球菌"``（周报 CSV 也用这个
   * 形态，两边得对得上）。界面不猜是哪一种，两种都接 —— 猜错就是整块周报
   * 渲染不出来。
   */
  function asTextList(value) {
    if (Array.isArray(value)) {
      return value.map(function (item) { return String(item); })
        .filter(function (item) { return item !== ""; });
    }
    if (typeof value === "string") {
      return value.split(/[;；、]/).map(function (item) { return item.trim(); })
        .filter(function (item) { return item !== ""; });
    }
    return [];
  }

  /**
   * 把「病原体名 → 例次数」归一成普通对象。
   *
   * 接口在周报这条路上给的是 **分号串** ``"铜绿假单胞菌=3;大肠埃希菌=1"``
   * （周报 CSV / HTML 用的是同一份形态），不是 JSON 对象。直接对字符串调
   * ``Object.keys`` 拿到的是**字符下标** —— 界面会显示成「0 嗜、1 麦、
   * 10 、11 英」这种把病原体名拆成单字的乱码，而且**不报错**，看着像数据
   * 本身坏了。两种形态都接。
   */
  function asCountMap(value) {
    if (value && typeof value === "object" && !Array.isArray(value)) {
      return value;
    }
    var map = {};
    if (typeof value !== "string") { return map; }
    value.split(/[;；]/).forEach(function (pair) {
      var at = pair.lastIndexOf("=");
      if (at <= 0) { return; }
      var name = pair.slice(0, at).trim();
      var count = Number(pair.slice(at + 1).trim());
      if (!name) { return; }
      map[name] = isNaN(count) ? 0 : count;
    });
    return map;
  }

  /** 禁用 / 启用一个按钮（禁用时把原因写进 title，不能「默默点不动」）。 */
  function setDisabled(button, disabled, reason) {
    if (!button) { return; }
    if (disabled) {
      button.setAttribute("aria-disabled", "true");
      button.setAttribute("disabled", "disabled");
      if (reason) { button.setAttribute("title", reason); }
    } else {
      button.removeAttribute("aria-disabled");
      button.removeAttribute("disabled");
      if (button.getAttribute("data-title")) {
        button.setAttribute("title", button.getAttribute("data-title"));
      }
    }
  }

  /** 病例键里的住院次数（``<16 位十六进制>#<次数>`` → 次数）。 */
  function inpatientTimes(caseKey) {
    var text = String(caseKey || "");
    var index = text.lastIndexOf("#");
    if (index === -1) { return ""; }
    return text.slice(index + 1);
  }

  /** 依据条款号：展示时去掉标准号前缀与 ``@v2`` 这类口径版本号
   *  （完整取值进 title —— 口径版本号进幂等键，核对时要能看见）。 */
  function basisLabel(basisRef) {
    var text = String(basisRef || "").trim();
    if (!text) { return "—"; }
    var label = text.split("@")[0];
    label = label.replace(/^WS\/T\s*312[^\s]*\s*/i, "");
    return label || "—";
  }

  /**
   * 缺口要素：缺失要素 + 冲突差集，合成一句人话（**短文案**）。
   *
   * 这一列窄，长句会被截成「依据…」，看不出到底缺了什么 ——
   * 完整说法进 title 悬浮提示，细节到右侧要素级证据卡看。
   */
  function gapLabel(candidate) {
    var parts = [];
    var missing = candidate.missing_elements || [];
    var conflict = candidate.conflict_items || [];
    if (missing.length) { parts.push("缺 " + missing.join("、")); }
    if (conflict.length) { parts.push("冲突 " + conflict.join(" / ")); }
    if (parts.length) { return parts.join("；"); }
    var verdict = String(candidate.verdict || "");
    if (verdict === "conflict") { return "来源不一致"; }
    if (verdict === "undetermined") { return "依据不足"; }
    return "";
  }

  /** 缺口列的完整说法（进 title 悬浮提示）。 */
  function gapHint(candidate) {
    var short = gapLabel(candidate);
    var verdict = String(candidate.verdict || "");
    if (short === "来源不一致" || short === "依据不足") {
      return short + "（详见右侧要素级证据卡）";
    }
    return short;
  }

  /* ---------------------------------------------------------------------
   * 判定链进度带：接 SSE 事件 → 逐格点亮
   * ------------------------------------------------------------------- */

  /** 取（必要时建）某条病例的判定链。 */
  function chainFor(caseKey) {
    var key = String(caseKey || "");
    if (!state.chain.cases[key]) {
      state.chain.cases[key] = { steps: {} };
    }
    return state.chain.cases[key];
  }

  /** 取某个要素的步状态（没判过就返回 undefined）。 */
  function chainStep(caseKey, element) {
    var chain = chainFor(caseKey);
    if (!chain.steps[element]) {
      chain.steps[element] = {
        state: "idle",
        verdict: "",
        basisRef: "",
        durationMs: null,
        sourceViews: [],
        errorCode: "",
        ruleVersion: "",
        stepNumber: 0
      };
    }
    return chain.steps[element];
  }

  /** 当前展示的那条病例的步状态表。 */
  function activeSteps() {
    return chainFor(state.chain.activeKey).steps;
  }

  /**
   * 吃一条 SSE 事件。
   *
   * **只认事件里写明的要素**：要素名不在五要素词表内就整条丢弃 ——
   * 不按位置猜、不按到达顺序硬套（错一个要素比少亮一格更糟）。
   */
  function applyChainEvent(payload) {
    if (!payload || typeof payload !== "object") { return; }
    var type = String(payload.type || "");
    if (type === "step_done") { applyStepDone(payload); }
    else if (type === "stream_gap") { applyStreamGap(payload); }
    else if (type === "candidate_changed") { applyCandidateChanged(payload); }
  }

  /** 一条 ``step_done``：这一步判完了，点亮对应方块。 */
  function applyStepDone(payload) {
    var element = String(payload.element || "");
    if (CHAIN_ELEMENTS.indexOf(element) === -1) { return; }
    var data = payload.data || {};
    var caseKey = String(payload.case_key || "");
    if (!caseKey) { return; }

    /* 断点之前丢过一段事件（stream_gap）→ 这批事件补不齐，
       缺口归到这条病例上，其余步骤一律「状态未知」。 */
    var pendingGap = state.chain.gap;

    state.chain.activeKey = caseKey;

    var step = chainStep(caseKey, element);
    var errorCode = String(data.error_code || "");
    var status = String(data.status || "");
    step.state = (status === "degraded" || errorCode) ? "degraded" : "done";
    step.verdict = String(payload.verdict || "");
    step.basisRef = String(payload.basis_ref || "");
    step.durationMs = Number(payload.duration_ms || 0);
    step.sourceViews = Array.isArray(data.source_views) ? data.source_views.slice() : [];
    step.errorCode = errorCode;
    step.ruleVersion = String(data.rule_version || "");
    step.stepNumber = Number(data.step_number || 0);

    if (pendingGap) {
      state.chain.gap = {
        dropped: pendingGap.dropped,
        lastEventId: pendingGap.lastEventId,
        note: pendingGap.note,
        caseKey: caseKey
      };
      markUnknownSteps(caseKey);
    } else {
      markNextRunning(caseKey, element);
    }
    renderChain();
  }

  /**
   * 上一个要素判完了 → 下一个要素进入「正在判定」。
   *
   * 判定链的五要素是**固定顺序**跑的，所以「上一步完成」时下一步要么正在判、
   * 要么马上要判 —— 这一格标「正在判定」不算是假状态。已经判完（done /
   * degraded）的格子不动。
   */
  function markNextRunning(caseKey, element) {
    var index = CHAIN_ELEMENTS.indexOf(element);
    if (index === -1 || index + 1 >= CHAIN_ELEMENTS.length) { return; }
    var next = CHAIN_ELEMENTS[index + 1];
    var step = chainStep(caseKey, next);
    if (step.state === "done" || step.state === "degraded") { return; }
    step.state = "running";
  }

  /**
   * ``stream_gap``：断线重连时中间那段事件**补不回来了**。
   *
   * 这时候**不能**把没拿到的步骤显示成「未开始」（= 还没判）——
   * 实际是「判过但没拿到」。所以标「状态未知，请点回放」，
   * **不显示假状态**。
   */
  function applyStreamGap(payload) {
    var data = (payload && payload.data) || {};
    state.chain.gap = {
      dropped: Number(data.dropped || 0),
      lastEventId: Number(data.last_event_id || 0),
      note: String(data.note || ""),
      caseKey: state.chain.activeKey
    };
    markUnknownSteps(state.chain.activeKey);
    renderChain();
  }

  /**
   * 把「还没拿到结论」的步骤标成「状态未知」。
   *
   * 只有**已经开判过**的病例才标：一条 step_done 都没收到的病例，
   * 「未开始」是实话（还没判），不能谎称「判过但没拿到」。
   */
  function markUnknownSteps(caseKey) {
    var key = String(caseKey || "");
    if (!key) { return; }
    var chain = chainFor(key);
    var started = CHAIN_ELEMENTS.some(function (element) {
      return Boolean(chain.steps[element]);
    });
    if (!started) { return; }
    CHAIN_ELEMENTS.forEach(function (element) {
      /* 缺的那几格也要建出来 —— 否则界面上留的是「未开始」的假状态 */
      var step = chainStep(key, element);
      if (step.state !== "done" && step.state !== "degraded") {
        step.state = "unknown";
      }
    });
  }

  /** 候选登记 / 状态变了：进度带切到那条病例（若有它的链条）。 */
  function applyCandidateChanged(payload) {
    var data = payload.data || {};
    var action = String(data.action || "");
    var caseKey = String(payload.case_key || "");
    if (caseKey && state.chain.cases[caseKey]) {
      state.chain.activeKey = caseKey;
      renderChain();
    }
    /* 事件流推来的状态记下来 —— 与回读**交叉核对**（不一致要明说）。
       只有这条候选正开着证据卡时才记（别的候选的状态与本卡无关）。 */
    if (caseKey && caseKey === state.selectedKey) {
      state.evidence.streamStatus = String(data.status || "");
      state.evidence.streamSeen = true;
      if (state.evidence.expectedStatus) {
        verifyEvidenceStatus(state.evidence.expectedStatus, "事件流");
      }
      /* 状态变了 → 重新拉一遍证据卡（按钮可用性跟着变） */
      loadEvidence({ case_key: caseKey });
    }
    /* 新候选登记 → 列表刷新。
       「数据到达即刷新」是这个形态的承诺：判定链跑完、候选落台账，
       列表不用等院感科手动刷新才看得到。 */
    if (action === "register") {
      loadCandidates();
    }
  }

  /** 渲染整条判定链。 */
  function renderChain() {
    if (!dom.chain) { return; }
    var steps = activeSteps();
    var hasSteps = CHAIN_ELEMENTS.some(function (element) {
      return Boolean(steps[element]);
    });
    /* 空态下收起方块 —— 但正在判时照常显示（候选是判定链跑完才登记的） */
    dom.chain.setAttribute("data-has-steps", hasSteps ? "true" : "false");
    var rows = dom.chain.querySelectorAll(".chain__step");
    Array.prototype.forEach.call(rows, function (row) {
      var element = row.getAttribute("data-element") || "";
      var step = steps[element];
      var view = chainView(step);

      row.setAttribute("data-state", view.state);
      if (step && step.verdict) {
        row.setAttribute("data-verdict", step.verdict);
      } else {
        row.removeAttribute("data-verdict");
      }

      var verdictNode = row.querySelector(".chain__verdict");
      if (verdictNode) { verdictNode.textContent = view.verdictText; }

      var msNode = row.querySelector(".chain__ms");
      if (msNode) { msNode.textContent = view.durationText; }

      var basisNode = row.querySelector(".chain__basis");
      if (basisNode) {
        basisNode.textContent = view.basisText;
        if (step && step.basisRef) {
          basisNode.setAttribute("title", step.basisRef);
        } else {
          basisNode.removeAttribute("title");
        }
      }

      var use = row.querySelector(".chain__flag use");
      if (use) { use.setAttribute("href", "#" + view.icon); }

      renderChainDetail(row, step);
    });
    renderChainNote();
  }

  /** 一个方块该显示成什么样（文案 / 图标 / 耗时 / 依据）。 */
  function chainView(step) {
    if (!step) {
      return {
        state: "idle",
        verdictText: CHAIN_STATES.idle.label,
        durationText: "—",
        basisText: "—",
        icon: CHAIN_STATES.idle.icon
      };
    }
    var spec = CHAIN_STATES[step.state] || CHAIN_STATES.idle;
    var verdictText = spec.label;
    var icon = spec.icon;
    if (step.state === "done") {
      var verdictSpec = CHAIN_VERDICTS[step.verdict];
      verdictText = verdictSpec ? verdictSpec.label : "已判定";
      icon = verdictSpec ? verdictSpec.icon : spec.icon;
    } else if (step.state === "degraded") {
      verdictText = "降级 · " + (step.errorCode || "未知错误");
      icon = CHAIN_STATES.degraded.icon;
    } else if (step.state === "unknown") {
      verdictText = CHAIN_STATES.unknown.label;
      icon = CHAIN_STATES.unknown.icon;
    }
    var durationText = "—";
    if (step.state === "done" || step.state === "degraded") {
      durationText = formatDuration(step.durationMs);
    }
    var basisText = "—";
    if (step.basisRef) { basisText = basisLabel(step.basisRef); }
    return {
      state: step.state,
      verdictText: verdictText,
      durationText: durationText,
      basisText: basisText,
      icon: icon
    };
  }

  /** 耗时写法：毫秒，位数随量级收敛（数值列等宽对齐由 CSS 负责）。 */
  function formatDuration(value) {
    var ms = Number(value);
    if (!isFinite(ms) || ms < 0) { return "—"; }
    if (ms === 0) { return "0 ms"; }
    if (ms >= 100) { return Math.round(ms) + " ms"; }
    if (ms >= 1) { return ms.toFixed(2) + " ms"; }
    return ms.toFixed(3) + " ms";
  }

  /** 展开区：这一步读了哪几张表；降级时补稳定错误码与院方可执行的动作。 */
  function renderChainDetail(row, step) {
    var list = row.querySelector(".chain__sources");
    if (!list) { return; }
    list.textContent = "";
    var views = (step && step.sourceViews) || [];
    if (views.length) {
      views.forEach(function (name) {
        list.appendChild(el("li", "chain__source", String(name)));
      });
    } else {
      var none = step && step.state !== "idle"
        ? "这一步没有记录来源视图"
        : "尚未判定，来源视图未知";
      list.appendChild(el("li", "chain__source chain__source--none", none));
    }

    var note = row.querySelector(".chain__detail-note");
    if (!note) { return; }
    var text = "";
    if (step && step.errorCode) {
      var hint = state.meta.error_hints[step.errorCode] || "";
      text = step.errorCode + (hint ? "：" + hint : "");
    }
    note.textContent = text;
    note.hidden = !text;
  }

  /** 进度带下方的说明行：空闲 / 空态 / 缺口，三者互斥。 */
  function renderChainNote() {
    var steps = activeSteps();
    var hasSteps = CHAIN_ELEMENTS.some(function (element) {
      return Boolean(steps[element]);
    });
    if (dom.chainNoteIdle) {
      dom.chainNoteIdle.hidden = hasSteps || Boolean(state.chain.gap);
    }
    if (dom.chainNoteEmpty) {
      /* 空态且确实没在判时才说「队列里还没有待判定的病例」 */
      dom.chainNoteEmpty.hidden = state.viewState !== "empty" || hasSteps;
    }
    if (dom.chainNoteGap) {
      dom.chainNoteGap.hidden = !state.chain.gap;
    }
  }

  /** 展开 / 收起某一步的来源视图清单。 */
  function bindChainToggles() {
    if (!dom.chain) { return; }
    var buttons = dom.chain.querySelectorAll(".chain__toggle");
    Array.prototype.forEach.call(buttons, function (button) {
      button.addEventListener("click", function () {
        var id = button.getAttribute("aria-controls");
        var panel = id ? document.getElementById(id) : null;
        if (!panel) { return; }
        var open = panel.hasAttribute("hidden");
        if (open) {
          panel.removeAttribute("hidden");
        } else {
          panel.setAttribute("hidden", "");
        }
        button.setAttribute("aria-expanded", open ? "true" : "false");
        button.setAttribute(
          "aria-label",
          open ? "收起该步的来源视图清单" : "展开该步的来源视图清单"
        );
      });
    });
  }

  /* ---------------------------------------------------------------------
   * 要素级证据卡（右栏）：证据渲染 + 四个确认动作
   * ------------------------------------------------------------------- */

  /** 状态 → 中文标签（与候选表格的状态徽标同一份词表）。 */
  function statusLabel(status) {
    var spec = STATUS_BADGES[String(status || "")];
    return spec ? spec.label : String(status || "未知状态");
  }

  /** 切证据卡的三态（就绪 / 加载 / 空 / 错）。
   *
   * 用的是**面板自己的** ``data-panel-state``，不是页面级的 ``data-state`` ——
   * 页面级状态管的是候选列表，证据卡要能「列表已就绪、证据还在取」，
   * 两处各写一套会互相打架。
   */
  function setEvidenceState(next) {
    if (!dom.evidenceBody) { return; }
    dom.evidenceBody.setAttribute("data-panel-state", next);
    dom.evidenceBody.setAttribute("aria-busy", next === "loading" ? "true" : "false");
  }

  /**
   * 拉一条候选的要素级证据。
   *
   * **操作之后也要走这里**：动作成功后重新 GET 一遍，核对状态确实变了
   * （不是「以为变了」）。
   */
  function loadEvidence(candidate, options) {
    if (typeof window.fetch !== "function") { return; }
    var opts = options || {};
    var key = String((candidate && candidate.case_key) || state.selectedKey || "");
    if (!key) { return; }
    state.evidence.key = key;
    setEvidenceState("loading");
    window.fetch("/api/candidates/" + encodeURIComponent(key))
      .then(function (response) {
        return response
          .json()
          .catch(function () { return {}; })
          .then(function (payload) {
            return { status: response.status, payload: payload };
          });
      })
      .then(function (result) {
        if (result.status >= 400 || result.payload.ok === false) {
          showEvidenceError(result.payload);
          return;
        }
        state.evidence.detail = result.payload;
        state.evidence.legalActions = result.payload.legal_actions || [];
        state.evidence.status = String((result.payload.candidate || {}).status || "");
        renderEvidence(result.payload);
        if (state.evidence.expectedStatus) {
          verifyEvidenceStatus(state.evidence.expectedStatus, opts.source || "回读");
        }
      })
      .catch(function (err) {
        showEvidenceError({
          error_code: "SERVER_UNREACHABLE",
          message:
            "浏览器没能连上常驻服务（"
            + String((err && err.message) || err)
            + "）"
        });
      });
  }

  /** 证据卡错态：稳定错误码 + 院方可执行的动作。 */
  function showEvidenceError(payload) {
    var code = String((payload && payload.error_code) || "SERVER_INVALID_REQUEST");
    var message = String((payload && payload.message) || "");
    var hint = String((payload && payload.hint) || "");
    if (!hint) { hint = state.meta.error_hints[code] || "按接口说明补齐参数后重试"; }
    if (dom.evidenceErrorCode) { dom.evidenceErrorCode.textContent = code; }
    if (dom.evidenceErrorMessage) { dom.evidenceErrorMessage.textContent = message || "接口没有返回说明"; }
    if (dom.evidenceErrorHint) { dom.evidenceErrorHint.textContent = hint; }
    setEvidenceState("error");
    setActionAvailability("", []);
  }

  /** 渲染整张证据卡（结论 / 缺口 / 五要素明细 / 确认留痕）。 */
  function renderEvidence(payload) {
    var candidate = payload.candidate || {};
    var elements = payload.elements || [];

    if (dom.evidenceChip) {
      dom.evidenceChip.textContent = statusLabel(candidate.status);
      dom.evidenceChip.setAttribute("data-status", String(candidate.status || ""));
    }

    /* 候选级结论（四值，色 + 图标 + 文字） */
    if (dom.evidenceVerdict) {
      dom.evidenceVerdict.textContent = "";
      dom.evidenceVerdict.appendChild(buildVerdictBadge(candidate.verdict));
    }
    if (dom.evidenceStatus) {
      dom.evidenceStatus.textContent = "";
      dom.evidenceStatus.appendChild(buildStatusBadge(candidate.status));
    }
    if (dom.evidenceCaseKey) {
      dom.evidenceCaseKey.textContent = candidate.case_key || "—";
    }
    if (dom.evidenceBasis) {
      var basisRef = String(candidate.basis_ref || "");
      dom.evidenceBasis.textContent = basisRef
        ? "候选级依据 " + basisLabel(basisRef)
        : "候选级依据 —";
      if (basisRef) { dom.evidenceBasis.setAttribute("title", basisRef); }
      else { dom.evidenceBasis.removeAttribute("title"); }
    }

    renderGapList(payload);
    renderElementList(elements);
    renderHistoryList(payload.history || []);

    renderWriteBackAlert(candidate);
    setActionAvailability(candidate.status, payload.legal_actions || []);
    setEvidenceState("ready");
  }

  /**
   * 缺口与冲突清单：**缺哪个要素 / 缺在哪张表 / 依据哪一条款**。
   *
   * 优先用要素级三元组（判定层落的「缺哪个字段」明细）；旧数据没有三元组
   * 时退回候选级的缺要素清单 —— 但**不编造字段名**。
   */
  function buildGapRows(payload) {
    var rows = [];
    (payload.elements || []).forEach(function (item) {
      (item.triples || []).forEach(function (triple) {
        rows.push({
          kind: String(triple.kind || "missing"),
          element: String(triple.element || item.element || ""),
          field: String(triple.field || ""),
          sourceView: String(triple.source_view || ""),
          basisRef: String(triple.basis_ref || item.basis_ref || "")
        });
      });
    });
    if (!rows.length) {
      var candidate = payload.candidate || {};
      (candidate.missing_elements || []).forEach(function (name) {
        rows.push({
          kind: "missing",
          element: String(name || ""),
          field: "",
          sourceView: "",
          basisRef: String(candidate.basis_ref || "")
        });
      });
      (candidate.conflict_items || []).forEach(function (entry) {
        rows.push({
          kind: "conflict",
          element: "",
          field: String(entry || ""),
          sourceView: "",
          basisRef: String(candidate.basis_ref || "")
        });
      });
    }
    return rows;
  }

  /** 渲染缺口与冲突清单（色 + 图标 + 文字，不靠颜色单独承载信息）。 */
  function renderGapList(payload) {
    if (!dom.evidenceGaps) { return; }
    dom.evidenceGaps.textContent = "";
    var rows = buildGapRows(payload);
    if (!rows.length) {
      /* 没有缺口 ≠ 一定齐备：候选级结论可能是「不可判定」（证据不足）。
         这里要说准 —— 不能拿绿色的「都已齐备」盖住一个不可判定的结论。 */
      var candidate = payload.candidate || {};
      var verdict = String(candidate.verdict || "");
      var li = el("li", "evidence-gap evidence-gap--none");
      if (verdict === "complete") {
        li.appendChild(icon("i-circle-check"));
        li.appendChild(el("span", null, "五个要素都已齐备，没有缺口与冲突"));
      } else {
        li.setAttribute("data-kind", "conflict");
        li.appendChild(icon("i-circle-help"));
        li.appendChild(
          el(
            "span",
            null,
            "没有已识别的要素缺口；结论「不可判定」——证据不足不等于齐备，"
            + "请看各要素下方的依据说明"
          )
        );
      }
      dom.evidenceGaps.appendChild(li);
      return;
    }
    rows.forEach(function (row) {
      var li = el("li", "evidence-gap");
      li.setAttribute("data-kind", row.kind);
      li.appendChild(icon(row.kind === "conflict" ? "i-triangle-alert" : "i-circle-alert"));
      var body = el("div", "evidence-gap__body");
      var head = row.kind === "conflict" ? "冲突" : "缺";
      body.appendChild(
        el(
          "p",
          "evidence-gap__title",
          head + " " + (row.element || "候选级") + (row.field ? " · " + row.field : "")
        )
      );
      var meta = [];
      if (row.sourceView) { meta.push("缺在 " + row.sourceView); }
      if (row.basisRef) { meta.push("依据 " + basisLabel(row.basisRef)); }
      if (meta.length) {
        body.appendChild(el("p", "evidence-gap__meta", meta.join(" · ")));
      }
      li.appendChild(body);
      dom.evidenceGaps.appendChild(li);
    });
  }

  /** 渲染五要素判定明细（结论 + 本步耗时 + 依据 + 来源视图）。 */
  function renderElementList(elements) {
    if (!dom.evidenceElements) { return; }
    dom.evidenceElements.textContent = "";
    if (!elements.length) {
      var li = el("li", "evidence-element evidence-element--none");
      li.appendChild(icon("i-circle-dashed"));
      li.appendChild(el("span", null, "这条候选还没有步骤记录（尚未判定）"));
      dom.evidenceElements.appendChild(li);
      return;
    }
    elements.forEach(function (item) {
      var li = el("li", "evidence-element");
      li.setAttribute("data-element", String(item.element || ""));
      li.setAttribute("data-verdict", String(item.verdict || ""));

      var head = el("div", "evidence-element__head");
      head.appendChild(buildVerdictBadge(item.verdict));
      head.appendChild(el("span", "evidence-element__name", item.element || "—"));
      head.appendChild(
        el("span", "evidence-element__ms", formatDuration(item.duration_ms))
      );
      li.appendChild(head);

      li.appendChild(
        el("p", "evidence-element__basis", "依据 " + basisLabel(item.basis_ref))
      );

      var views = item.source_views || [];
      li.appendChild(
        el(
          "p",
          "evidence-element__views",
          views.length ? "来源 " + views.join("、") : "来源 未取到"
        )
      );

      (item.triples || []).forEach(function (triple) {
        var line = el(
          "p",
          "evidence-element__gap",
          (triple.kind === "conflict" ? "冲突 " : "缺 ") +
            (triple.field || triple.element || "")
        );
        li.appendChild(line);
      });

      dom.evidenceElements.appendChild(li);
    });
  }

  /** 渲染确认留痕（谁在什么时候把这条候选推到了哪个状态）。 */
  function renderHistoryList(history) {
    if (!dom.evidenceHistory) { return; }
    dom.evidenceHistory.textContent = "";
    if (!history.length) {
      var li = el("li", "evidence-history__item evidence-history__item--none");
      li.appendChild(el("span", null, "尚无确认留痕"));
      dom.evidenceHistory.appendChild(li);
      return;
    }
    history.slice().reverse().forEach(function (entry) {
      var li = el("li", "evidence-history__item");
      li.appendChild(
        el(
          "p",
          "evidence-history__title",
          (entry.action || "") + " · " + statusLabel(entry.to_state)
        )
      );
      var meta = [entry.operator || "—", entry.created_at || ""];
      if (entry.reason) { meta.push(entry.reason); }
      li.appendChild(el("p", "evidence-history__meta", meta.join(" · ")));
      if ((entry.missing_elements || []).length) {
        li.appendChild(
          el("p", "evidence-history__meta", "需补要素 " + entry.missing_elements.join("、"))
        );
      }
      dom.evidenceHistory.appendChild(li);
    });
  }

  /**
   * 写回失败（pending）→ 证据卡顶部挂告警条：错误码 + 建议动作 +
   * 「重试写回」按钮（走 id 41 的重试端点）。
   */
  function renderWriteBackAlert(candidate) {
    if (!dom.evidenceAlert) { return; }
    var pending = String(candidate.write_back_status || "") === "pending";
    if (!pending) {
      dom.evidenceAlert.hidden = true;
      return;
    }
    var key = String(candidate.case_key || "");
    var alert = null;
    state.alerts.forEach(function (item) {
      if (String(item.case_key || "") === key) { alert = item; }
    });
    var code = alert ? String(alert.error_code || "") : "OUTBOUND_RETRY_EXHAUSTED";
    var action = alert
      ? String(alert.action || "")
      : String(state.meta.error_hints[code] || "按退避策略重投，或联系信息科核对上报接口");
    if (dom.evidenceAlertCode) { dom.evidenceAlertCode.textContent = code; }
    if (dom.evidenceAlertAction) { dom.evidenceAlertAction.textContent = action; }
    dom.evidenceAlert.hidden = false;
  }

  /**
   * 四个动作的可用性。
   *
   * **可用性由服务端说了算** —— 取候选详情里的 ``legal_actions``
   * （确认门状态机的迁移表），界面不自己另判一套。
   */
  function setActionAvailability(status, legalActions) {
    var legal = legalActions || [];
    Object.keys(EVIDENCE_ACTIONS).forEach(function (actionKey) {
      var button = document.getElementById(EVIDENCE_BUTTONS[actionKey]);
      if (!button) { return; }
      var enabled = legal.indexOf(actionKey) !== -1;
      if (enabled) {
        setDisabled(button, false);
        button.setAttribute("data-title", EVIDENCE_ACTIONS[actionKey].hint);
        button.setAttribute("title", EVIDENCE_ACTIONS[actionKey].hint);
      } else {
        var reason = actionDisabledReason(actionKey, status);
        setDisabled(button, true, reason);
        button.setAttribute("data-title", reason);
      }
    });
  }

  /** 某个动作为什么不可点（禁用态要说清为什么）。 */
  function actionDisabledReason(actionKey, status) {
    var label = (EVIDENCE_ACTIONS[actionKey] || {}).label || actionKey;
    if (!status) { return "未选中候选，暂不可操作"; }
    if (status === "draft") { return "当前状态不允许「" + label + "」"; }
    if (status === "confirmed") {
      return "已确认的候选只能「撤回」；要改结论请先撤回，再重新判定";
    }
    if (status === "reported") { return "已上报并拿到回执号，只能「撤回」"; }
    if (status === "returned") {
      return "已退回补录，等责任科室补齐要素后重新判定（系统不自动推进）";
    }
    if (status === "rejected") { return "已驳回（终态），不再接受任何动作"; }
    if (status === "withdrawn") { return "已撤回（终态），不再接受任何动作"; }
    return "当前状态（" + statusLabel(status) + "）不允许「" + label + "」";
  }

  /* -- 四操作：填表 → 提交 → 回读核对 ---------------------------------- */

  /** 打开某个动作的表单（按动作显示必填项）。 */
  function openEvidenceForm(actionKey) {
    var spec = EVIDENCE_ACTIONS[actionKey];
    if (!spec || !state.selectedKey) { return; }
    state.evidence.formAction = actionKey;
    if (dom.evidenceFormTitle) { dom.evidenceFormTitle.textContent = spec.label + "候选"; }
    if (dom.evidenceFormHint) { dom.evidenceFormHint.textContent = spec.hint; }
    /* 确认人：**已经填过就留着** —— 同一个医师连着做两个动作时，
       不该每开一次表单就把人名擦一遍（工具条里填的优先）。 */
    if (dom.evidenceOperator && !String(dom.evidenceOperator.value || "").trim()) {
      dom.evidenceOperator.value = state.operator;
    }
    if (dom.evidenceReason) { dom.evidenceReason.value = ""; }
    if (dom.evidenceElementsExtra) { dom.evidenceElementsExtra.value = ""; }
    if (dom.evidenceReasonField) { dom.evidenceReasonField.hidden = !spec.requireReason; }
    if (dom.evidenceReasonRequired) { dom.evidenceReasonRequired.hidden = !spec.requireReason; }
    if (dom.evidenceElementsField) { dom.evidenceElementsField.hidden = !spec.requireElements; }
    renderElementChecklist();
    if (dom.evidenceFormError) {
      dom.evidenceFormError.hidden = true;
      dom.evidenceFormError.textContent = "";
    }
    if (dom.evidenceForm) { dom.evidenceForm.hidden = false; }
    if (dom.evidenceOperator) { dom.evidenceOperator.focus(); }
  }

  /** 收起表单（不提交）。 */
  function closeEvidenceForm() {
    state.evidence.formAction = "";
    if (dom.evidenceForm) { dom.evidenceForm.hidden = true; }
    if (dom.evidenceFormError) {
      dom.evidenceFormError.hidden = true;
      dom.evidenceFormError.textContent = "";
    }
  }

  /** 「需补要素」勾选清单：从证据卡的缺口明细里挑出可勾的项。 */
  function renderElementChecklist() {
    if (!dom.evidenceElementsList) { return; }
    dom.evidenceElementsList.textContent = "";
    var detail = state.evidence.detail;
    var options = [];
    if (detail) {
      buildGapRows(detail).forEach(function (row) {
        if (row.kind !== "missing") { return; }
        var field = row.field || row.element;
        if (!field) { return; }
        var label = row.element ? row.element + " · " + field : field;
        var exists = false;
        options.forEach(function (item) {
          if (item.value === field) { exists = true; }
        });
        if (!exists) { options.push({ value: field, label: label }); }
      });
    }
    if (!options.length) {
      var li = el("li", "evidence-form__element evidence-form__element--none");
      li.appendChild(el("span", null, "没有已识别的缺口要素，请在下方补充说明"));
      dom.evidenceElementsList.appendChild(li);
    }
    options.forEach(function (item) {
      var li = el("li", "evidence-form__element");
      var label = el("label", "evidence-form__element-label");
      var input = document.createElement("input");
      input.type = "checkbox";
      input.value = item.value;
      input.className = "evidence-form__checkbox";
      input.setAttribute("data-element", item.value);
      label.appendChild(input);
      label.appendChild(el("span", null, item.label));
      li.appendChild(label);
      dom.evidenceElementsList.appendChild(li);
    });
  }

  /** 表单里勾选的需补要素（外加手写补充的）。 */
  function selectedElements() {
    var picked = [];
    if (dom.evidenceElementsList) {
      var boxes = dom.evidenceElementsList.querySelectorAll('input[type="checkbox"]');
      Array.prototype.forEach.call(boxes, function (box) {
        if (box.checked && box.value) { picked.push(box.value); }
      });
    }
    var extra = dom.evidenceElementsExtra ? dom.evidenceElementsExtra.value : "";
    String(extra || "")
      .split(/[、,，\s]+/)
      .forEach(function (name) {
        var text = String(name || "").trim();
        if (text && picked.indexOf(text) === -1) { picked.push(text); }
      });
    return picked;
  }

  /** 表单内联报错（不弹窗、不打断院感科的手上动作）。 */
  function showEvidenceFormError(text) {
    if (!dom.evidenceFormError) { return; }
    dom.evidenceFormError.textContent = text;
    dom.evidenceFormError.hidden = !text;
  }

  /** 提交动作 → 回读核对 → 刷新候选列表。 */
  function submitEvidenceAction(event) {
    if (event) { event.preventDefault(); }
    var actionKey = state.evidence.formAction;
    var spec = EVIDENCE_ACTIONS[actionKey];
    if (!spec) { return; }
    var key = state.selectedKey;
    if (!key) { return; }

    var operator = dom.evidenceOperator ? String(dom.evidenceOperator.value || "").trim() : "";
    var reason = dom.evidenceReason ? String(dom.evidenceReason.value || "").trim() : "";
    var elements = spec.requireElements ? selectedElements() : [];

    /* 前端先挡一道（服务端仍会拒）：少写必填项就别发请求 */
    if (!operator) {
      showEvidenceFormError("必须填写确认人（院感监测人员姓名或工号）");
      return;
    }
    if (spec.requireReason && !reason) {
      showEvidenceFormError("必须写明理由，事后要能复核");
      return;
    }
    if (spec.requireElements && !elements.length) {
      showEvidenceFormError("必须勾选需补的要素（没有已识别缺口时，请在补充栏写明）");
      return;
    }

    showEvidenceFormError("");
    setEvidenceActionBusy(true);
    var body = { operator: operator, reason: reason };
    if (spec.requireElements) { body.missing_elements = elements; }

    window.fetch("/api/candidates/" + encodeURIComponent(key) + spec.path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body)
    })
      .then(function (response) {
        return response
          .json()
          .catch(function () { return {}; })
          .then(function (payload) {
            return { status: response.status, payload: payload };
          });
      })
      .then(function (result) {
        setEvidenceActionBusy(false);
        if (result.status >= 400 || result.payload.ok === false) {
          showEvidenceFormError(
            (result.payload.error_code || "写入失败")
            + " · "
            + (result.payload.hint || result.payload.message || "")
          );
          return;
        }
        closeEvidenceForm();
        /* 期望状态记下来：回读与事件流都要跟它核对 */
        state.evidence.expectedStatus = String(result.payload.to_status || "");
        state.evidence.streamSeen = false;
        state.evidence.streamStatus = "";
        showToast("ok", spec.label + "成功 · " + statusLabel(result.payload.to_status));
        loadEvidence({ case_key: key }, { source: "回读" });
        loadCandidates();
        refreshAlerts();
      })
      .catch(function (err) {
        setEvidenceActionBusy(false);
        showEvidenceFormError("连不上常驻服务：" + String((err && err.message) || err));
      });
  }

  /** 提交中：按钮进忙碌态（防重复提交）。 */
  function setEvidenceActionBusy(busy) {
    if (dom.evidenceSubmit) {
      dom.evidenceSubmit.setAttribute("aria-busy", busy ? "true" : "false");
      setDisabled(dom.evidenceSubmit, busy, "正在提交，稍候");
    }
  }

  /**
   * 交叉核对：期望状态 / 回读状态 / 事件流状态。
   *
   * 三者对不上就明说「状态不一致，请刷新」——**不静默改数据**，
   * 也不假装动作生效了。
   */
  function verifyEvidenceStatus(expected, source) {
    var actual = state.evidence.status;
    if (expected && actual && actual !== expected) {
      setEvidenceMismatch(
        source + "到的状态是「" + statusLabel(actual) + "」，与操作后预期的「"
        + statusLabel(expected) + "」不一致。请刷新这条候选再核对。"
      );
      return false;
    }
    var streamed = state.evidence.streamStatus;
    if (state.evidence.streamSeen && streamed && actual && streamed !== actual) {
      setEvidenceMismatch(
        "事件流推来的状态是「" + statusLabel(streamed) + "」，回读到的却是「"
        + statusLabel(actual) + "」。请刷新这条候选再核对。"
      );
      return false;
    }
    clearEvidenceMismatch();
    return true;
  }

  /** 显示「状态不一致」提示条。 */
  function setEvidenceMismatch(text) {
    state.evidence.mismatch = String(text || "");
    if (!dom.evidenceMismatch) { return; }
    dom.evidenceMismatchDetail.textContent = state.evidence.mismatch;
    dom.evidenceMismatch.hidden = !state.evidence.mismatch;
  }

  /** 清掉「状态不一致」提示条。 */
  function clearEvidenceMismatch() {
    state.evidence.mismatch = "";
    if (dom.evidenceMismatch) {
      dom.evidenceMismatch.hidden = true;
      dom.evidenceMismatchDetail.textContent = "";
    }
  }

  /** 重试写回（id 41 的重试端点）：成功后回读核对。 */
  function retryWriteBack() {
    var key = state.selectedKey;
    if (!key) { return; }
    var operator = state.operator.trim();
    if (!operator) {
      showToast("error", "先在工具条填「操作人」（院感监测人员姓名或工号），写回要留痕");
      return;
    }
    window.fetch("/api/candidates/" + encodeURIComponent(key) + "/retry", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ operator: operator })
    })
      .then(function (response) {
        return response
          .json()
          .catch(function () { return {}; })
          .then(function (payload) {
            return { status: response.status, payload: payload };
          });
      })
      .then(function (result) {
        if (result.status >= 400 || result.payload.ok === false) {
          showToast(
            "error",
            (result.payload.error_code || "重投失败")
            + " · "
            + (result.payload.hint || result.payload.message || "")
          );
          return;
        }
        showToast("ok", "已重投，回执号 " + (result.payload.receipt || "已生成"));
        state.evidence.expectedStatus = String(result.payload.to_status || "reported");
        loadEvidence({ case_key: key }, { source: "回读" });
        loadCandidates();
        refreshAlerts();
      })
      .catch(function (err) {
        showToast("error", "连不上常驻服务：" + String((err && err.message) || err));
      });
  }

  /** 收起证据卡（Esc）：回到「未选中候选」态，不留半截内容。 */
  function closeEvidenceCard() {
    closeEvidenceForm();
    state.selectedKey = "";
    state.evidence.key = "";
    state.evidence.detail = null;
    state.evidence.legalActions = [];
    state.evidence.status = "";
    state.evidence.expectedStatus = "";
    state.evidence.streamStatus = "";
    state.evidence.streamSeen = false;
    clearEvidenceMismatch();
    if (dom.evidenceBody) { setEvidenceState("empty"); }
    if (dom.evidenceChip) {
      dom.evidenceChip.textContent = "未选中候选";
      dom.evidenceChip.removeAttribute("data-status");
    }
    setActionAvailability("", []);
    var rows = dom.tableBody ? dom.tableBody.querySelectorAll("tr.table__row") : [];
    Array.prototype.forEach.call(rows, function (item) {
      item.setAttribute("aria-selected", "false");
    });
  }

  /* ---------------------------------------------------------------------
   * 取数：候选列表
   * ------------------------------------------------------------------- */

  /**
   * 组装查询串。**参数名与后端一一对应**：period / dept / status / limit /
   * offset —— 前端不另起名字，后端也不做二次映射。
   */
  function buildQuery() {
    var params = new URLSearchParams();
    if (state.filters.period) { params.set("period", state.filters.period); }
    if (state.filters.dept) { params.set("dept", state.filters.dept); }
    if (state.filters.status) { params.set("status", state.filters.status); }
    params.set("limit", String(state.page.limit));
    params.set("offset", String(state.page.offset));
    return params.toString();
  }

  /** 拉候选列表（真实数据，不是占位行）。 */
  function loadCandidates() {
    if (typeof window.fetch !== "function") { return; }
    if (state.preview) { return; }
    setViewState("loading");
    window.fetch("/api/candidates?" + buildQuery())
      .then(function (response) {
        return response
          .json()
          .catch(function () { return {}; })
          .then(function (payload) {
            return { status: response.status, payload: payload };
          });
      })
      .then(function (result) {
        if (result.status >= 400 || result.payload.ok === false) {
          showError(result.payload);
          return;
        }
        renderCandidates(result.payload);
      })
      .catch(function (err) {
        showError({
          error_code: "SERVER_UNREACHABLE",
          message:
            "浏览器没能连上常驻服务（"
            + String((err && err.message) || err)
            + "）",
          hint: state.meta.error_hints.SERVER_UNREACHABLE
            || "确认常驻服务进程还在（python -m infection_scan.server）后刷新页面"
        });
      });
  }

  /** 渲染一页候选 + 分页条 + 四态切换。 */
  function renderCandidates(payload) {
    var items = payload.items || [];
    state.candidates = items;
    state.page.total = Number(payload.total || 0);
    state.page.limit = Number(payload.limit || state.page.limit);
    state.page.offset = Number(payload.offset || 0);

    state.filtered = applySearch(items);
    renderRows(state.filtered);
    renderPager();
    renderCount(items.length, state.filtered.length);

    if (!items.length) {
      renderEmpty();
      setViewState("empty");
      return;
    }
    setViewState("ready");
  }

  /** 本页搜索（只筛当前页 —— 界面标题写明了，不假装是全库搜索）。 */
  function applySearch(items) {
    var term = state.search.trim().toLowerCase();
    if (!term) { return items; }
    return items.filter(function (item) {
      return String(item.case_key || "").toLowerCase().indexOf(term) !== -1;
    });
  }

  /** 计数位：总条数 / 本页命中数。 */
  function renderCount(pageCount, shownCount) {
    if (!dom.count) { return; }
    var text = "共 " + state.page.total + " 条";
    if (shownCount !== pageCount) { text += " · 本页筛出 " + shownCount + " 条"; }
    dom.count.textContent = text;
  }

  /** 渲染表格行。 */
  function renderRows(items) {
    if (!dom.tableBody) { return; }
    dom.tableBody.textContent = "";
    if (!items.length) {
      var row = el("tr", "table__row table__row--placeholder");
      var cell = el("td", "table__cell", "本页没有匹配的病例键，换个关键词或翻页再看");
      cell.setAttribute("colspan", "8");
      row.appendChild(cell);
      dom.tableBody.appendChild(row);
      return;
    }
    items.forEach(function (item) {
      dom.tableBody.appendChild(buildRow(item));
    });
  }

  /** 一行候选。 */
  function buildRow(candidate) {
    var caseKey = String(candidate.case_key || "");
    var row = el("tr", "table__row");
    row.setAttribute("tabindex", "0");
    row.setAttribute("aria-selected", caseKey === state.selectedKey ? "true" : "false");
    row.setAttribute("aria-expanded", "false");
    row.setAttribute("data-case-key", caseKey);
    row.setAttribute("data-verdict", String(candidate.verdict || ""));
    row.setAttribute("data-status", String(candidate.status || ""));

    /* 病例键（带展开按钮：窄屏下被折叠的列在详情里仍然看得到） */
    var keyCell = el("td", "col-key table__cell table__cell--key");
    keyCell.appendChild(buildExpandToggle("展开这条候选的完整信息", "candidate-detail-" + caseKey));
    keyCell.appendChild(el("span", "mono", caseKey || "—"));
    keyCell.setAttribute("title", caseKey);
    row.appendChild(keyCell);

    /* 住院次数（数值列右对齐 + tabular-nums） */
    var timesCell = el("td", "col-num table__cell table__cell--num", inpatientTimes(caseKey) || "—");
    row.appendChild(timesCell);

    /* 科室 */
    var deptCell = el(
      "td",
      "col-dept table__cell",
      candidate.dept_name || candidate.dept_code || "—"
    );
    if (candidate.dept_code) { deptCell.setAttribute("title", "科室编码 " + candidate.dept_code); }
    row.appendChild(deptCell);

    /* 缺口要素 */
    var gap = gapLabel(candidate);
    var gapCell = el("td", "col-gap table__cell table__cell--gap", gap || "—");
    var gapHintText = gapHint(candidate);
    if (gapHintText) { gapCell.setAttribute("title", gapHintText); }
    row.appendChild(gapCell);

    /* 判定结论（四值徽标） */
    var verdictCell = el("td", "col-verdict table__cell");
    verdictCell.appendChild(buildVerdictBadge(candidate.verdict));
    row.appendChild(verdictCell);

    /* 依据条款号 */
    var basisCell = el("td", "col-basis table__cell");
    var basis = el("span", "basis", basisLabel(candidate.basis_ref));
    basis.appendChild(icon("i-external-link"));
    if (candidate.basis_ref) { basis.setAttribute("title", candidate.basis_ref); }
    basisCell.appendChild(basis);
    row.appendChild(basisCell);

    /* 状态 */
    var statusCell = el("td", "col-status table__cell");
    statusCell.appendChild(buildStatusBadge(candidate.status));
    if (candidate.write_back_status === "pending") {
      statusCell.appendChild(buildWriteBackBadge());
    }
    row.appendChild(statusCell);

    /* 操作入口 */
    row.appendChild(buildActionCell(candidate));

    row.addEventListener("click", function () { selectCandidate(candidate, row); });
    row.addEventListener("keydown", function (event) {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        selectCandidate(candidate, row);
      }
    });

    /* 详情行：768 / 390 两档把非关键列折叠进来，值不跟着消失 */
    var detail = buildDetailRow("candidate-detail-" + caseKey, [
      { label: "住院次数", value: inpatientTimes(caseKey) },
      { label: "科室", value: candidate.dept_name || candidate.dept_code },
      { label: "缺口要素", value: gapLabel(candidate) },
      { label: "判定结论", value: verdictText(candidate.verdict) },
      { label: "依据条款号", value: candidate.basis_ref },
      { label: "状态", value: statusLabel(candidate.status) },
      { label: "口径版本", value: candidate.rule_version },
      { label: "最后更新", value: candidate.updated_at }
    ]);
    bindRowExpansion(row, detail);

    var fragment = document.createDocumentFragment();
    fragment.appendChild(row);
    fragment.appendChild(detail);
    return fragment;
  }

  /** 结论徽标：色 + 图标 + 文字。未知结论值落「不可判定」，不静默当成齐备。 */
  function buildVerdictBadge(verdict) {
    var spec = VERDICT_BADGES[String(verdict || "")] || VERDICT_BADGES.undetermined;
    var badge = el("span", "verdict " + spec.cls);
    badge.appendChild(icon(spec.icon));
    badge.appendChild(el("span", "verdict__text", spec.label));
    if (String(verdict || "") && !VERDICT_BADGES[String(verdict)]) {
      badge.setAttribute("title", "结论取值 " + verdict + " 不在四值词表内，按不可判定显示");
    }
    return badge;
  }

  /** 状态徽标：色 + 图标 + 文字。 */
  function buildStatusBadge(status) {
    var spec = STATUS_BADGES[String(status || "")] || STATUS_BADGES.draft;
    var badge = el("span", "status " + spec.cls);
    badge.appendChild(icon(spec.icon));
    badge.appendChild(el("span", "status__text", spec.label));
    return badge;
  }

  /** 写回待重投徽标。 */
  function buildWriteBackBadge() {
    var badge = el("span", "status " + WRITE_BACK_BADGE.cls);
    badge.appendChild(icon(WRITE_BACK_BADGE.icon));
    badge.appendChild(el("span", "status__text", WRITE_BACK_BADGE.label));
    badge.setAttribute("title", "已确认但写回没成功；按回执台账里的退避策略重投");
    return badge;
  }

  /**
   * 操作列：查看 + 状态允许的动作。
   *
   * **禁用态要说清为什么禁** —— 状态不允许的动作给出具体理由，
   * 而不是让按钮「点不动」。
   */
  function buildActionCell(candidate) {
    var cell = el("td", "col-action table__cell");

    var view = el("button", "btn btn--sm");
    view.type = "button";
    view.setAttribute("title", "查看该候选的要素级证据");
    view.appendChild(icon("i-search"));
    view.appendChild(el("span", null, "查看"));
    view.addEventListener("click", function (event) {
      event.stopPropagation();
      selectCandidate(candidate, null);
    });
    cell.appendChild(view);

    var action = actionFor(candidate);
    var button = el("button", "btn btn--sm");
    button.type = "button";
    button.setAttribute("data-action", action.key);
    button.setAttribute("data-title", action.title);
    button.appendChild(icon(action.icon));
    button.appendChild(el("span", null, action.label));
    if (!action.enabled) {
      setDisabled(button, true, action.title);
    } else {
      button.addEventListener("click", function (event) {
        event.stopPropagation();
        runAction(action.key, candidate);
      });
    }
    cell.appendChild(button);
    return cell;
  }

  /**
   * 状态 → 该状态下可点的动作。
   *
   * 规则跟确认门状态机一致（**系统不自动推进**）：只有「已确认」的候选
   * 能写回上报；写回没成功的可以重投；其余状态一律禁用并说明原因。
   */
  function actionFor(candidate) {
    var status = String(candidate.status || "");
    var outboundReady = state.meta.outbound_configured === true;
    if (candidate.write_back_status === "pending") {
      return {
        key: "retry",
        label: "重投",
        icon: "i-rotate-ccw",
        enabled: outboundReady,
        title: outboundReady
          ? "上报没成功，按退避策略再发一次"
          : "部署环境还没配写回接口，配好后再重投"
      };
    }
    if (status === "confirmed") {
      return {
        key: "report",
        label: "上报",
        icon: "i-send",
        enabled: outboundReady,
        title: outboundReady
          ? "已由医师确认，可写回院感监测系统"
          : "部署环境还没配写回接口（INFECTION_REPORT_BASE_URL / INFECTION_REPORT_TOKEN），配好后再上报"
      };
    }
    if (status === "draft") {
      return {
        key: "report",
        label: "上报",
        icon: "i-send",
        enabled: false,
        title: "尚未经院感医师确认，不能写回上报；先在右侧证据卡执行「确认」"
      };
    }
    if (status === "reported") {
      return {
        key: "retry",
        label: "重投",
        icon: "i-rotate-ccw",
        enabled: false,
        title: "已上报并拿到回执号，无需重投"
      };
    }
    var label = (STATUS_BADGES[status] || STATUS_BADGES.draft).label;
    return {
      key: "report",
      label: "上报",
      icon: "i-send",
      enabled: false,
      title: "当前状态（" + label + "）不允许写回上报"
    };
  }

  /**
   * 选中一条候选：更新选中态，并广播事件（任务 45 的证据卡据此渲染）。
   */
  function selectCandidate(candidate, row) {
    state.selectedKey = String(candidate.case_key || "");
    var rows = dom.tableBody ? dom.tableBody.querySelectorAll("tr.table__row") : [];
    Array.prototype.forEach.call(rows, function (item) {
      var isTarget = item.getAttribute("data-case-key") === state.selectedKey;
      item.setAttribute("aria-selected", isTarget ? "true" : "false");
    });
    if (row) { row.setAttribute("aria-selected", "true"); }
    /* 进度带跟着选中的候选走（这条病例的判定链还没跑过就保持原样） */
    if (state.chain.cases[state.selectedKey]) {
      if (state.chain.activeKey !== state.selectedKey) {
        /* 换病例：上一条病例的缺口说明不再适用 */
        state.chain.gap = null;
      }
      state.chain.activeKey = state.selectedKey;
      renderChain();
    }
    /* 右栏证据卡：换候选就重置核对状态，再拉这条候选的要素级证据 */
    closeEvidenceForm();
    clearEvidenceMismatch();
    state.evidence.expectedStatus = "";
    state.evidence.streamSeen = false;
    state.evidence.streamStatus = "";
    loadEvidence(candidate);
    document.dispatchEvent(
      new CustomEvent("infection-scan:select", { detail: { candidate: candidate } })
    );
  }

  /* ---------------------------------------------------------------------
   * 写回动作（只有「已确认」的候选能写回；其余由服务端拒）
   * ------------------------------------------------------------------- */

  function runAction(action, candidate) {
    if (typeof window.fetch !== "function") { return; }
    var operator = state.operator.trim();
    if (!operator) {
      showToast("error", "先在工具条填「操作人」（院感监测人员姓名或工号），写回要留痕");
      return;
    }
    var key = encodeURIComponent(String(candidate.case_key || ""));
    var url = "/api/candidates/" + key + (action === "retry" ? "/retry" : "/report");
    window.fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ operator: operator })
    })
      .then(function (response) {
        return response
          .json()
          .catch(function () { return {}; })
          .then(function (payload) {
            return { status: response.status, payload: payload };
          });
      })
      .then(function (result) {
        if (result.status >= 400 || result.payload.ok === false) {
          showToast(
            "error",
            (result.payload.error_code || "写入失败") + " · " + (result.payload.hint || result.payload.message || "")
          );
          return;
        }
        showToast("ok", action === "retry" ? "已重投，等待回执号" : "已写回院感监测系统");
        loadCandidates();
        refreshAlerts();
      })
      .catch(function (err) {
        showToast("error", "连不上常驻服务：" + String((err && err.message) || err));
      });
  }

  /* ---------------------------------------------------------------------
   * 分页
   * ------------------------------------------------------------------- */

  function renderPager() {
    if (!dom.pager) { return; }
    var total = state.page.total;
    var limit = state.page.limit || 50;
    var offset = state.page.offset;
    var pages = Math.max(1, Math.ceil(total / limit));
    var page = Math.floor(offset / limit) + 1;

    if (dom.pagerSummary) {
      dom.pagerSummary.textContent =
        "共 " + total + " 条 · 第 " + page + " / " + pages + " 页 · 每页 " + limit + " 条";
    }
    setDisabled(dom.btnPrev, offset <= 0, "已是第一页");
    setDisabled(dom.btnNext, offset + limit >= total, "已是最后一页");
    dom.pager.hidden = pages <= 1;
  }

  function gotoPage(offset) {
    var limit = state.page.limit || 50;
    var total = state.page.total;
    var next = Math.max(0, Math.min(offset, Math.max(0, total - 1)));
    next = Math.floor(next / limit) * limit;
    if (next === state.page.offset) { return; }
    state.page.offset = next;
    state.selectedKey = "";
    loadCandidates();
  }

  /* ---------------------------------------------------------------------
   * 四态文案
   * ------------------------------------------------------------------- */

  /** 空态：说清「现在为什么空」与「下一步做什么」。 */
  function renderEmpty() {
    var hasFilter = Boolean(
      state.filters.period || state.filters.dept || state.filters.status || state.search
    );
    if (dom.emptyTitle) {
      dom.emptyTitle.textContent = hasFilter
        ? "这个筛选条件下还没有候选"
        : "今天还没有病原学回报进入队列";
    }
    if (dom.emptyDesc) {
      dom.emptyDesc.textContent = hasFilter
        ? "换一个监测月份或科室看看；也可以清空筛选看全部候选。"
        : "把检验科导出的 xlsx / csv 放进投递目录，或配置只读数据库视图让服务直接读 LIS。";
    }
    if (dom.emptyInbox) {
      var inbox = state.meta.inbox_dir;
      dom.emptyInbox.textContent = inbox ? "投递目录：" + inbox : "";
      dom.emptyInbox.hidden = !inbox;
    }
  }

  /** 错态：稳定错误码 + 一句人话 + 院方可执行的动作。 */
  function showError(payload) {
    var code = String((payload && payload.error_code) || "SERVER_INVALID_REQUEST");
    var message = String((payload && payload.message) || "");
    var hint = String((payload && payload.hint) || "");
    if (!hint) { hint = state.meta.error_hints[code] || "按接口说明补齐参数后重试"; }
    if (dom.errorCode) { dom.errorCode.textContent = code; }
    if (dom.errorMessage) { dom.errorMessage.textContent = message || "接口没有返回说明"; }
    if (dom.errorHint) { dom.errorHint.textContent = hint; }
    setViewState("error");
  }

  /* ---------------------------------------------------------------------
   * 轻提示（操作结果）
   * ------------------------------------------------------------------- */

  function showToast(kind, text) {
    if (!dom.toastRegion) { return; }
    var toast = el("div", "toast toast--" + (kind === "ok" ? "ok" : "error"));
    toast.setAttribute("role", kind === "ok" ? "status" : "alert");
    toast.appendChild(icon(kind === "ok" ? "i-circle-check" : "i-triangle-alert"));
    toast.appendChild(el("span", "toast__text", text));
    var close = el("button", "toast__close");
    close.type = "button";
    close.setAttribute("title", "关闭提示");
    close.appendChild(icon("i-x"));
    close.addEventListener("click", function () { toast.remove(); });
    toast.appendChild(close);
    dom.toastRegion.appendChild(toast);
    window.setTimeout(function () {
      if (toast.parentNode) { toast.remove(); }
    }, 6000);
  }

  /* ---------------------------------------------------------------------
   * 取数面（筛选项取值）：从台账读，不写死
   * ------------------------------------------------------------------- */

  function loadMeta() {
    if (typeof window.fetch !== "function") { return; }
    window.fetch("/api/meta")
      .then(function (response) { return response.json(); })
      .then(function (payload) {
        if (!payload || payload.ok === false) { return; }
        state.meta = {
          inbox_dir: payload.inbox_dir || "",
          rule_version: payload.rule_version || "",
          page_size: Number(payload.page_size || 50),
          outbound_configured: payload.outbound_configured === true,
          error_hints: payload.error_hints || {}
        };
        state.page.limit = state.meta.page_size;
        /* 错误码建议文案是异步取回来的：取到后重画一次判定链，
           降级方块才能显示「稳定错误码 + 院方可执行的动作」。 */
        renderChain();
        fillSelect(dom.dept, payload.depts || [], function (item) {
          return item.dept_code;
        }, function (item) {
          return item.dept_name || item.dept_code;
        }, "全部科室");
        fillSelect(dom.period, payload.periods || [], function (item) {
          return item;
        }, function (item) {
          return item;
        }, "全部月份");
        fillSelect(dom.status, payload.statuses || [], function (item) {
          return item.value;
        }, function (item) {
          return item.label;
        }, "全部状态");
      })
      .catch(function () {
        /* 取值面读不到不阻断主屏：筛选保持「全部」，列表照常拉 */
      });
  }

  /** 填一个下拉（保留第一项「全部」）。 */
  function fillSelect(select, items, valueOf, labelOf, emptyLabel) {
    if (!select) { return; }
    var current = select.value;
    select.textContent = "";
    var first = el("option", null, emptyLabel);
    first.value = "";
    select.appendChild(first);
    items.forEach(function (item) {
      var option = el("option", null, labelOf(item));
      option.value = valueOf(item);
      select.appendChild(option);
    });
    select.value = current;
  }

  /* ---------------------------------------------------------------------
   * 事件流连接位（SSE）
   * ---------------------------------------------------------------------
   * **断线重连与补齐**：服务端每帧都带 ``id:``，浏览器重连时自动带上
   * ``Last-Event-ID`` 请求头，服务端据此把错过的事件补齐再继续推；
   * 缓冲区已滚动导致补不齐时，服务端先推一条 ``stream_gap`` 控制事件，
   * 界面据此把拿不到的步骤标成「状态未知，请点回放」——
   * **宁可说「不知道」，也不显示一个假的已判状态**。
   *
   * **不 close()**：EventSource 断开后会自动重连；手动关掉就再也补不回来了。
   * ------------------------------------------------------------------- */

  /** 首次连接带上已知的断点（重连由浏览器自动带 Last-Event-ID 头）。 */
  function streamQuery() {
    if (state.stream.lastEventId === null || state.stream.lastEventId === undefined) {
      return "";
    }
    return "?last_event_id=" + encodeURIComponent(String(state.stream.lastEventId));
  }

  /** 解析一帧 SSE 事件并喂给判定链。 */
  function handleStreamEvent(event, type) {
    if (event && event.lastEventId) {
      state.stream.lastEventId = event.lastEventId;
    }
    var payload = null;
    try {
      payload = JSON.parse(event.data);
    } catch (err) {
      return;
    }
    if (!payload || typeof payload !== "object") { return; }
    if (!payload.type) { payload.type = type; }
    applyChainEvent(payload);
  }

  function connectStream() {
    if (typeof window.EventSource !== "function") {
      setStreamStatus("down", "事件流 · 浏览器不支持");
      return;
    }
    if (window.location.protocol !== "http:" && window.location.protocol !== "https:") {
      setStreamStatus("idle", "事件流 · 待服务启动");
      return;
    }
    var source;
    try {
      source = new EventSource("/api/stream" + streamQuery());
    } catch (err) {
      setStreamStatus("down", "事件流 · 未连接");
      return;
    }
    state.stream.source = source;
    source.onopen = function () { setStreamStatus("live", "事件流 · 已连接"); };
    source.onerror = function () {
      setStreamStatus("down", "事件流 · 已断开，正在重连补齐");
    };
    /* 服务端每帧都带 ``event:``（命名事件），**onmessage 收不到**，
       必须按事件名订阅，否则界面一条都听不见。 */
    source.addEventListener("step_done", function (event) {
      handleStreamEvent(event, "step_done");
    });
    source.addEventListener("stream_gap", function (event) {
      handleStreamEvent(event, "stream_gap");
    });
    source.addEventListener("candidate_changed", function (event) {
      handleStreamEvent(event, "candidate_changed");
    });
    source.addEventListener("message", function (event) {
      handleStreamEvent(event, "message");
    });
  }

  /* ---------------------------------------------------------------------
   * 顶部告警区：待重投的上报（写回失败没报出去的那些）
   * ------------------------------------------------------------------- */

  /**
   * 渲染一条告警（返回 <li> 元素）。
   * @param {object} item 告警项（后端 /api/alerts 返回的一条）
   */
  function renderAlertItem(item) {
    var li = el("li", "alert-item");
    li.setAttribute("data-error-code", item.error_code || "");
    li.setAttribute("data-severity", item.severity || "danger");

    var iconBox = el("span", "alert-item__icon");
    iconBox.appendChild(icon(item.icon || "i-triangle-alert"));
    li.appendChild(iconBox);

    li.appendChild(el("p", "alert-item__message", item.message || "上报未成功"));
    li.appendChild(el("p", "alert-item__action", item.action || "请联系信息科核对上报接口后重投"));
    return li;
  }

  /** 拉取待重投告警并渲染。服务没起时静默跳过（顶栏仍显示「0 条」）。 */
  function refreshAlerts() {
    if (typeof window.fetch !== "function") { return; }
    window.fetch("/api/alerts")
      .then(function (response) {
        if (!response.ok) { throw new Error("HTTP " + response.status); }
        return response.json();
      })
      .then(function (payload) {
        var items = (payload && payload.items) || [];
        state.alerts = items;
        if (!dom.alertList) { return; }
        dom.alertList.textContent = "";
        if (!items.length) {
          var empty = el("li", "alert-list__empty");
          empty.id = "alert-empty";
          empty.textContent = "当前没有待重投的上报。";
          dom.alertList.appendChild(empty);
        } else {
          items.forEach(function (item) {
            dom.alertList.appendChild(renderAlertItem(item));
          });
        }
        if (dom.pendingChip) {
          dom.pendingChip.setAttribute(
            "data-alert-state",
            items.length ? "alert" : "clear"
          );
        }
        if (dom.pendingCount) {
          dom.pendingCount.textContent = "写回失败待重投 " + items.length + " 条";
        }
      })
      .catch(function () {
        /* 服务未启动或接口暂不可用：保留「0 条」，不报错、不打断主屏 */
      });
  }

  /** 展开 / 收起顶部告警区。 */
  function toggleAlertRegion() {
    if (!dom.alertRegion) { return; }
    var open = dom.alertRegion.hasAttribute("hidden");
    if (open) {
      dom.alertRegion.removeAttribute("hidden");
    } else {
      dom.alertRegion.setAttribute("hidden", "");
    }
    if (dom.pendingChip) {
      dom.pendingChip.setAttribute("aria-expanded", open ? "true" : "false");
    }
  }

  /* ---------------------------------------------------------------------
   * 视图切换（漏报候选 / 上报台账 / 监测周报）
   * ---------------------------------------------------------------------
   * 三个视图共用顶栏与告警区，切换只换主区 —— 院感科在科务会上常在
   * 「候选」与「台账」之间来回对账，切换视图不该把筛选条件弄丢。
   *
   * **每个视图自己带四态**（``data-view-state``）：候选视图的「空」不能
   * 把台账的表格一起藏掉 —— 两个视图的数据互不相干，状态也互不相干。
   * ------------------------------------------------------------------- */

  var VIEWS = ["candidates", "ledger", "report"];

  /** 切换视图（顶栏入口 → 主区）。 */
  function switchView(view) {
    if (VIEWS.indexOf(view) === -1) { return; }
    state.view = view;
    if (dom.body) { dom.body.setAttribute("data-view", view); }

    Array.prototype.forEach.call(document.querySelectorAll("[data-view-panel]"), function (panel) {
      if (panel.getAttribute("data-view-panel") === view) {
        panel.removeAttribute("hidden");
      } else {
        panel.setAttribute("hidden", "hidden");
      }
    });
    Array.prototype.forEach.call(document.querySelectorAll("[data-view-target]"), function (button) {
      if (button.getAttribute("data-view-target") === view) {
        button.classList.add("is-current");
        button.setAttribute("aria-current", "page");
      } else {
        button.classList.remove("is-current");
        button.removeAttribute("aria-current");
      }
    });

    if (view === "ledger") { loadLedger(); }
    if (view === "report") { loadReport(); }
  }

  /* ---------------------------------------------------------------------
   * 上报台账（已确认 / 已上报）
   * ---------------------------------------------------------------------
   * 台账只列**已确认 + 已上报**：漏报率与发病例次率的分子分母只取这两态，
   * 草稿 / 退回补录 / 已驳回 / 已撤回还不是监测事实。
   * ------------------------------------------------------------------- */

  function buildLedgerQuery() {
    var params = new URLSearchParams();
    if (state.ledger.period) { params.set("period", state.ledger.period); }
    params.set("limit", String(state.ledger.limit));
    params.set("offset", String(state.ledger.offset));
    return params.toString();
  }

  /** 台账视图的四态（与候选视图互不影响）。 */
  function setLedgerState(next) {
    var panel = document.querySelector('[data-view-panel="ledger"]');
    if (!panel) { return; }
    panel.setAttribute("data-view-state", next);
    var region = dom.ledgerRegion;
    if (region) { region.setAttribute("aria-busy", next === "loading" ? "true" : "false"); }
  }

  /** 拉上报台账。 */
  function loadLedger() {
    if (typeof window.fetch !== "function") { return; }
    setLedgerState("loading");
    window.fetch("/api/ledger?" + buildLedgerQuery())
      .then(function (response) {
        return response
          .json()
          .catch(function () { return {}; })
          .then(function (payload) {
            return { status: response.status, payload: payload };
          });
      })
      .then(function (result) {
        if (result.status >= 400 || result.payload.ok === false) {
          showLedgerError(result.payload);
          return;
        }
        renderLedger(result.payload);
      })
      .catch(function (err) {
        showLedgerError({
          error_code: "SERVER_UNREACHABLE",
          message: "浏览器没能连上常驻服务（" + String((err && err.message) || err) + "）",
          hint: state.meta.error_hints.SERVER_UNREACHABLE
            || "确认常驻服务进程还在（python -m infection_scan.server）后刷新页面"
        });
      });
  }

  /** 渲染台账：一行一条已确认 / 已上报记录。 */
  function renderLedger(payload) {
    var items = payload.items || [];
    state.ledger.items = items;
    state.ledger.total = Number(payload.total || 0);
    state.ledger.limit = Number(payload.limit || state.ledger.limit);
    state.ledger.offset = Number(payload.offset || 0);

    if (dom.ledgerBody) {
      dom.ledgerBody.textContent = "";
      if (!items.length) {
        var placeholder = el("tr", "table__row table__row--placeholder");
        var cell = el("td", "table__cell", "这个监测月份还没有已确认 / 已上报的记录");
        cell.setAttribute("colspan", "8");
        placeholder.appendChild(cell);
        dom.ledgerBody.appendChild(placeholder);
      } else {
        items.forEach(function (item) {
          dom.ledgerBody.appendChild(buildLedgerRow(item));
        });
      }
    }
    if (dom.ledgerCount) {
      dom.ledgerCount.textContent = "共 " + state.ledger.total + " 条";
    }
    if (dom.ledgerTotal) {
      dom.ledgerTotal.textContent = String(state.ledger.total);
    }
    if (dom.ledgerRuleVersion) {
      /* 口径版本取台账里这一批记录自己的版本（各记录可能不是同一版）；
         台账空的时候退回全局生效版本。 */
      var versions = {};
      items.forEach(function (item) {
        if (item.rule_version) { versions[item.rule_version] = true; }
      });
      var names = Object.keys(versions).sort();
      dom.ledgerRuleVersion.textContent = names.length === 1
        ? names[0]
        : (names.length ? names.join(" / ") : (state.meta.rule_version || "—"));
    }
    fillSelect(dom.ledgerPeriod, payload.periods || [], function (value) { return value; },
      function (value) { return value; }, "全部月份");

    setLedgerState(items.length ? "ready" : "empty");
  }

  /** 台账错态：稳定错误码 + 院方可执行的动作。 */
  function showLedgerError(payload) {
    if (dom.ledgerErrorCode) {
      dom.ledgerErrorCode.textContent = String(payload.error_code || "SERVER_UNREACHABLE");
    }
    if (dom.ledgerErrorMessage) {
      dom.ledgerErrorMessage.textContent = String(payload.message || "读取上报台账失败");
    }
    if (dom.ledgerErrorHint) {
      dom.ledgerErrorHint.textContent = String(payload.hint || "请按接口说明补齐参数后重试");
    }
    setLedgerState("error");
  }

  /** 一行台账记录（数据行 + 可展开的详情行）。 */
  function buildLedgerRow(item) {
    var caseKey = String(item.case_key || "");
    var row = el("tr", "table__row table__row--ledger");
    row.setAttribute("tabindex", "0");
    row.setAttribute("aria-expanded", "false");
    row.setAttribute("data-case-key", caseKey);
    row.setAttribute("data-verdict", String(item.verdict || ""));
    row.setAttribute("data-status", String(item.status || ""));

    var keyCell = el("td", "ledger-col-key table__cell table__cell--key");
    keyCell.appendChild(buildExpandToggle("展开这条记录的完整信息", "ledger-detail-" + caseKey));
    keyCell.appendChild(el("span", "mono", caseKey || "—"));
    keyCell.setAttribute("title", caseKey);
    row.appendChild(keyCell);

    var deptCell = el(
      "td",
      "ledger-col-dept table__cell",
      item.dept_name || item.dept_code || "—"
    );
    if (item.dept_code) { deptCell.setAttribute("title", "科室编码 " + item.dept_code); }
    row.appendChild(deptCell);

    var verdictCell = el("td", "ledger-col-verdict table__cell");
    verdictCell.appendChild(buildVerdictBadge(item.verdict));
    row.appendChild(verdictCell);

    var basisCell = el("td", "ledger-col-basis table__cell");
    var basis = el("span", "basis", basisLabel(item.basis_ref));
    basis.appendChild(icon("i-external-link"));
    if (item.basis_ref) { basis.setAttribute("title", item.basis_ref); }
    basisCell.appendChild(basis);
    row.appendChild(basisCell);

    var operatorCell = el("td", "ledger-col-operator table__cell", item.confirmed_by || "—");
    row.appendChild(operatorCell);

    var timeCell = el("td", "ledger-col-time table__cell table__cell--num", item.confirmed_at || "—");
    row.appendChild(timeCell);

    var receiptCell = el("td", "ledger-col-receipt table__cell table__cell--num", item.receipt || "—");
    row.appendChild(receiptCell);

    var statusCell = el("td", "ledger-col-status table__cell");
    statusCell.appendChild(buildStatusBadge(item.status));
    row.appendChild(statusCell);

    var detail = buildDetailRow("ledger-detail-" + caseKey, [
      { label: "监测月份", value: item.period },
      { label: "科室编码", value: item.dept_code },
      { label: "要素结论", value: verdictText(item.verdict) },
      { label: "依据条款号", value: item.basis_ref },
      { label: "缺口要素", value: (item.missing_elements || []).join("、") },
      { label: "确认人", value: item.confirmed_by },
      { label: "确认时刻", value: item.confirmed_at },
      { label: "上报时刻", value: item.reported_at },
      { label: "回执号", value: item.receipt },
      { label: "口径版本", value: item.rule_version }
    ]);

    bindRowExpansion(row, detail);
    var fragment = document.createDocumentFragment();
    fragment.appendChild(row);
    fragment.appendChild(detail);
    return fragment;
  }

  /* ---------------------------------------------------------------------
   * 监测周报（复算 + 导出）
   * ---------------------------------------------------------------------
   * 周报上的数**不是界面自己算的**：接口按 §6.2.2 复算好，界面只负责
   * 显示。导出走 ``/api/report/export.csv`` 与 ``/api/report/export.html``，
   * 导出件在服务端已过 PII 扫描，界面这边不再二次加工（加工 = 改数）。
   * ------------------------------------------------------------------- */

  /** 周报视图的四态。 */
  function setReportState(next) {
    var panel = document.querySelector('[data-view-panel="report"]');
    if (!panel) { return; }
    panel.setAttribute("data-view-state", next);
    var region = dom.reportRegion;
    if (region) { region.setAttribute("aria-busy", next === "loading" ? "true" : "false"); }
  }

  /** 拉周报。 */
  function loadReport() {
    if (typeof window.fetch !== "function") { return; }
    setReportState("loading");
    var params = new URLSearchParams();
    if (state.report.period) { params.set("period", state.report.period); }
    var query = params.toString();
    window.fetch("/api/report" + (query ? "?" + query : ""))
      .then(function (response) {
        return response
          .json()
          .catch(function () { return {}; })
          .then(function (payload) {
            return { status: response.status, payload: payload };
          });
      })
      .then(function (result) {
        if (result.status >= 400 || result.payload.ok === false) {
          showReportError(result.payload);
          return;
        }
        try {
          renderReport(result.payload.report || {});
        } catch (err) {
          /* 渲染期异常**不是**服务端连不上 —— 报成 SERVER_UNREACHABLE 会把
             排查方向带偏（让人去重启服务，而服务好好的）。单列一个码，
             建议文案取自同一份错误码注册表（/api/meta 带下来）。 */
          showReportError({
            error_code: "REPORT_RENDER_FAILED",
            message: "周报数据已取到，但界面渲染失败（" + String((err && err.message) || err) + "）",
            hint: state.meta.error_hints.REPORT_RENDER_FAILED
              || "周报数据本身没问题，导出 CSV / HTML 仍可用；请按 F12 看控制台定位"
          });
        }
      })
      .catch(function (err) {
        showReportError({
          error_code: "SERVER_UNREACHABLE",
          message: "浏览器没能连上常驻服务（" + String((err && err.message) || err) + "）",
          hint: state.meta.error_hints.SERVER_UNREACHABLE
            || "确认常驻服务进程还在（python -m infection_scan.server）后刷新页面"
        });
      });
  }

  /** 渲染周报：指标卡 + 科室感染谱 + 逐例回放入口。 */
  function renderReport(report) {
    state.report.payload = report;

    if (dom.reportRuleVersion) {
      dom.reportRuleVersion.textContent = report.rule_version || "—";
    }
    if (dom.reportBasis) {
      dom.reportBasis.textContent = "WS/T 312—2023 §5.6 · §6.2.2 · 口径 "
        + (report.rule_version || "—");
    }

    renderMetric(dom.metricUnderreportRate, dom.metricUnderreportBasis, report.underreport_rate);
    renderMetric(dom.metricIncidenceRate, dom.metricIncidenceBasis, report.incidence_rate);
    if (dom.metricConfirmedEpisodes) {
      dom.metricConfirmedEpisodes.textContent = String(
        report.confirmed_episode_count === null || report.confirmed_episode_count === undefined
          ? "—"
          : report.confirmed_episode_count
      );
    }
    if (dom.metricReportedEpisodes) {
      dom.metricReportedEpisodes.textContent = String(
        report.reported_episode_count === null || report.reported_episode_count === undefined
          ? "—"
          : report.reported_episode_count
      );
    }

    renderSpectrum(report.dept_spectrum || []);
    renderReportCases(report.case_rows || []);

    fillSelect(dom.reportPeriod, [report.period].filter(Boolean), function (value) { return value; },
      function (value) { return value; }, "本期");
    if (dom.reportPeriod && report.period) { dom.reportPeriod.value = report.period; }

    setReportState("ready");
  }

  /** 指标卡：一个比率 + 它的依据条款号。分母为 0 时写「不适用」，不写 0.00%。 */
  function renderMetric(valueNode, basisNode, rate) {
    if (!valueNode) { return; }
    if (!rate || rate.status !== "ok" || !rate.value) {
      valueNode.textContent = "不适用";
      valueNode.setAttribute("data-state", "undetermined");
      if (basisNode) {
        basisNode.textContent = rate && rate.note
          ? String(rate.note)
          : "本期没有可复算的记录";
      }
      return;
    }
    valueNode.textContent = Number(rate.value).toFixed(2) + "%";
    valueNode.setAttribute("data-state", "ok");
    if (basisNode) {
      basisNode.textContent = String(rate.basis_ref || "")
        + " · 分子 " + String(rate.numerator)
        + " / 分母 " + String(rate.denominator);
    }
  }

  /** 科室感染谱。 */
  function renderSpectrum(rows) {
    if (!dom.reportSpectrumBody) { return; }
    dom.reportSpectrumBody.textContent = "";
    if (dom.reportSpectrumCount) {
      dom.reportSpectrumCount.textContent = rows.length + " 个科室";
    }
    if (!rows.length) {
      var placeholder = el("tr", "table__row table__row--placeholder");
      var cell = el("td", "table__cell", "本期无已确认病例，科室感染谱为空");
      cell.setAttribute("colspan", "6");
      placeholder.appendChild(cell);
      dom.reportSpectrumBody.appendChild(placeholder);
      return;
    }
    rows.forEach(function (row) {
      var tr = el("tr", "table__row");
      tr.appendChild(el("td", "spectrum-col-dept table__cell", row.dept_name || row.dept_code || "—"));
      tr.appendChild(el("td", "spectrum-col-code table__cell", row.dept_code || "—"));
      tr.appendChild(el("td", "spectrum-col-cases table__cell table__cell--num", String(row.confirmed_case_count)));
      tr.appendChild(el("td", "spectrum-col-episodes table__cell table__cell--num", String(row.confirmed_episode_count)));
      tr.appendChild(el("td", "spectrum-col-reported table__cell table__cell--num", String(row.reported_case_count)));
      var counts = asCountMap(row.pathogen_counts);
      var pathogens = Object.keys(counts).sort().map(function (name) {
        return name + " " + counts[name];
      }).join("、") || "—";
      var pathogenCell = el("td", "spectrum-col-pathogen table__cell", pathogens);
      /* 病原体分布这一列窄屏会被截断 —— 完整内容挂 title，悬停能看到 */
      pathogenCell.setAttribute("title", pathogens);
      tr.appendChild(pathogenCell);
      dom.reportSpectrumBody.appendChild(tr);
    });
  }

  /** 逐例回放入口。 */
  function renderReportCases(rows) {
    if (!dom.reportCasesBody) { return; }
    dom.reportCasesBody.textContent = "";
    if (dom.reportCasesCount) {
      dom.reportCasesCount.textContent = rows.length + " 例";
    }
    if (!rows.length) {
      var placeholder = el("tr", "table__row table__row--placeholder");
      var cell = el("td", "table__cell", "本期无已确认例次，无逐例回放入口");
      cell.setAttribute("colspan", "6");
      placeholder.appendChild(cell);
      dom.reportCasesBody.appendChild(placeholder);
      return;
    }
    rows.forEach(function (row) {
      var tr = el("tr", "table__row");
      var keyCell = el("td", "report-col-key table__cell table__cell--key");
      keyCell.appendChild(el("span", "mono", row.case_key || "—"));
      /* 病例键在窄屏会被省略号截断 —— 完整值挂 title，信息不丢 */
      keyCell.setAttribute("title", row.case_key || "");
      tr.appendChild(keyCell);
      tr.appendChild(el("td", "report-col-dept table__cell", row.dept_name || row.dept_code || "—"));
      var statusCell = el("td", "report-col-status table__cell");
      statusCell.appendChild(buildStatusBadge(row.status));
      tr.appendChild(statusCell);
      tr.appendChild(el("td", "report-col-episodes table__cell table__cell--num", String(row.episode_count)));
      tr.appendChild(el("td", "report-col-pathogen table__cell", asTextList(row.pathogen_names).join("、") || "—"));
      var replayCell = el("td", "report-col-replay table__cell");
      if (row.replay_command) {
        var command = el("code", "mono", row.replay_command);
        /* 回放命令本身就长，列窄了显示不下 —— **完整命令**挂 title，
           悬停就能看到并照抄（挂一句说明等于没挂）。 */
        command.setAttribute("title", row.replay_command);
        replayCell.setAttribute("title", row.replay_command);
        replayCell.appendChild(command);
      } else {
        replayCell.textContent = "—";
      }
      tr.appendChild(replayCell);
      dom.reportCasesBody.appendChild(tr);
    });
  }

  /** 周报错态：不出半份周报，把原因说清楚。 */
  function showReportError(payload) {
    if (dom.reportErrorCode) {
      dom.reportErrorCode.textContent = String(payload.error_code || "SERVER_UNREACHABLE");
    }
    if (dom.reportErrorMessage) {
      dom.reportErrorMessage.textContent = String(payload.message || "本周报不出稿");
    }
    if (dom.reportErrorHint) {
      dom.reportErrorHint.textContent = String(payload.hint || "请按提示补齐后重出稿");
    }
    setReportState("error");
  }

  /**
   * 导出周报（CSV / HTML）。
   *
   * **导出件在服务端已过 PII 扫描**：这里拿到的要么是文件，要么是一条
   * 带稳定错误码的 JSON 错误体 —— 错误体走错态，不弹一个「导出失败」
   * 了事。界面**不二次加工**导出内容（加工 = 改数）。
   */
  function exportReport(format) {
    if (typeof window.fetch !== "function") { return; }
    var params = new URLSearchParams();
    if (state.report.period) { params.set("period", state.report.period); }
    var query = params.toString();
    var url = "/api/report/export." + format + (query ? "?" + query : "");
    var button = format === "html" ? dom.btnReportExportHtml : dom.btnReportExportCsv;
    if (button) { button.setAttribute("aria-busy", "true"); }

    window.fetch(url)
      .then(function (response) {
        var type = response.headers.get("content-type") || "";
        if (!response.ok || type.indexOf("application/json") !== -1) {
          return response
            .json()
            .catch(function () { return {}; })
            .then(function (payload) {
              showReportError(payload);
              showToast("error", "导出被拦截：" + String(payload.error_code || "未知错误"));
            });
        }
        return response.blob().then(function (blob) {
          var link = document.createElement("a");
          link.href = URL.createObjectURL(blob);
          link.download = "weekly-report-" + (state.report.period || "current")
            + (format === "html" ? ".html" : ".csv");
          document.body.appendChild(link);
          link.click();
          document.body.removeChild(link);
          URL.revokeObjectURL(link.href);
          showToast("success", "已导出 " + link.download);
        });
      })
      .catch(function (err) {
        showReportError({
          error_code: "SERVER_UNREACHABLE",
          message: "导出请求没有送到常驻服务（" + String((err && err.message) || err) + "）",
          hint: state.meta.error_hints.SERVER_UNREACHABLE
            || "确认常驻服务进程还在（python -m infection_scan.server）后重试"
        });
      })
      .then(function () {
        if (button) { button.setAttribute("aria-busy", "false"); }
      });
  }

  /* ---------------------------------------------------------------------
   * 行详情（窄屏折叠）
   * ---------------------------------------------------------------------
   * 768 / 390 两档把非关键列藏起来，但**值不能跟着消失** —— 点一行展开
   * 详情，被折叠的字段仍然看得到、点得回。行本身可聚焦，Enter / 空格切换。
   * ------------------------------------------------------------------- */

  /** 展开按钮（鼠标可达；键盘走行本身的 Enter / 空格）。 */
  function buildExpandToggle(label, controlsId) {
    var button = el("button", "table__expand");
    button.type = "button";
    button.setAttribute("aria-expanded", "false");
    button.setAttribute("aria-controls", controlsId);
    button.setAttribute("aria-label", label);
    button.appendChild(icon("i-chevron-down"));
    return button;
  }

  /** 详情行：一个字段清单（窄屏下被折叠的列在这里）。 */
  function buildDetailRow(id, fields) {
    var row = el("tr", "table__row-detail");
    row.setAttribute("id", id);
    /* 默认收起**：详情是「点开才看」的补充，不是常驻内容 */
    row.setAttribute("hidden", "hidden");
    var cell = el("td", "table__cell table__cell--detail");
    cell.setAttribute("colspan", "8");
    var list = el("dl", "row-detail");
    fields.forEach(function (field) {
      list.appendChild(el("dt", "row-detail__key", field.label));
      list.appendChild(el("dd", "row-detail__value", field.value || "—"));
    });
    cell.appendChild(list);
    row.appendChild(cell);
    return row;
  }

  /** 行 ↔ 详情行的展开 / 收起绑定。 */
  function bindRowExpansion(row, detail) {
    function toggle() {
      var expanded = row.getAttribute("aria-expanded") === "true";
      var next = !expanded;
      row.setAttribute("aria-expanded", next ? "true" : "false");
      if (next) { detail.removeAttribute("hidden"); }
      else { detail.setAttribute("hidden", "hidden"); }
      var button = row.querySelector(".table__expand");
      if (button) { button.setAttribute("aria-expanded", next ? "true" : "false"); }
    }
    row.addEventListener("keydown", function (event) {
      if (event.key !== "Enter" && event.key !== " ") { return; }
      /* 已有行的「选中」行为在候选表里；详情用 Ctrl/Alt + 空格之外的方式：
         候选表按 Enter 是选中候选，故详情展开绑在展开按钮与行内双击上。 */
      if (event.ctrlKey || event.altKey) { event.preventDefault(); toggle(); }
    });
    var button = row.querySelector(".table__expand");
    if (button) {
      button.addEventListener("click", function (event) {
        event.stopPropagation();
        toggle();
      });
    }
  }

  /** 结论四值的中文短名（详情行用）。 */
  function verdictText(verdict) {
    var spec = VERDICT_BADGES[String(verdict || "")];
    return spec ? spec.label : String(verdict || "—");
  }

  /* ---------------------------------------------------------------------
   * 筛选与事件绑定
   * ------------------------------------------------------------------- */

  function bindFilters() {
    function onFilterChange() {
      state.filters.period = dom.period ? dom.period.value : "";
      state.filters.dept = dom.dept ? dom.dept.value : "";
      state.filters.status = dom.status ? dom.status.value : "";
      state.page.offset = 0;
      state.selectedKey = "";
      loadCandidates();
    }
    if (dom.dept) { dom.dept.addEventListener("change", onFilterChange); }
    if (dom.period) { dom.period.addEventListener("change", onFilterChange); }
    if (dom.status) { dom.status.addEventListener("change", onFilterChange); }
    if (dom.search) {
      dom.search.addEventListener("input", function () {
        state.search = dom.search.value || "";
        state.filtered = applySearch(state.candidates);
        renderRows(state.filtered);
        renderCount(state.candidates.length, state.filtered.length);
      });
    }
    if (dom.operator) {
      dom.operator.addEventListener("input", function () {
        state.operator = dom.operator.value || "";
      });
    }
    if (dom.btnRefresh) { dom.btnRefresh.addEventListener("click", loadCandidates); }
    if (dom.btnRetry) { dom.btnRetry.addEventListener("click", loadCandidates); }
    if (dom.btnResetFilter) {
      dom.btnResetFilter.addEventListener("click", function () {
        if (dom.dept) { dom.dept.value = ""; }
        if (dom.period) { dom.period.value = ""; }
        if (dom.status) { dom.status.value = ""; }
        if (dom.search) { dom.search.value = ""; }
        state.filters = { period: "", dept: "", status: "" };
        state.search = "";
        state.page.offset = 0;
        loadCandidates();
      });
    }
    if (dom.btnPrev) {
      dom.btnPrev.addEventListener("click", function () {
        gotoPage(state.page.offset - (state.page.limit || 50));
      });
    }
    if (dom.btnNext) {
      dom.btnNext.addEventListener("click", function () {
        gotoPage(state.page.offset + (state.page.limit || 50));
      });
    }
  }

  /**
   * 骨架预览：?state=loading|empty|error 可直接查看四态，不接业务接口。
   * 生产路径由真实数据驱动，此入口仅供界面审阅与截图采集使用。
   */
  function applyPreviewState() {
    var requested = new URLSearchParams(window.location.search).get("state");
    if (requested && VIEW_STATES.indexOf(requested) !== -1) {
      state.preview = true;
      setViewState(requested);
    }
  }

  /**
   * 绑定三个视图的入口与控件。
   *
   * **导出按钮不做二次确认**：导出的是**脱敏后**的周报，不含姓名 / 床号 /
   * 身份证（服务端在导出前扫过同一份 PII 黑名单），点一下就出文件；
   * 破坏性操作才要二次确认，导出不是。
   */
  function bindViews() {
    Array.prototype.forEach.call(
      document.querySelectorAll("[data-view-target]"),
      function (button) {
        button.addEventListener("click", function () {
          switchView(button.getAttribute("data-view-target"));
        });
      }
    );

    if (dom.ledgerPeriod) {
      dom.ledgerPeriod.addEventListener("change", function () {
        state.ledger.period = dom.ledgerPeriod.value || "";
        state.ledger.offset = 0;
        loadLedger();
      });
    }
    var ledgerRefresh = document.getElementById("btn-ledger-refresh");
    if (ledgerRefresh) { ledgerRefresh.addEventListener("click", loadLedger); }
    var ledgerRetry = document.getElementById("btn-ledger-retry");
    if (ledgerRetry) { ledgerRetry.addEventListener("click", loadLedger); }
    var ledgerReset = document.getElementById("btn-ledger-reset");
    if (ledgerReset) {
      ledgerReset.addEventListener("click", function () {
        state.ledger.period = "";
        if (dom.ledgerPeriod) { dom.ledgerPeriod.value = ""; }
        state.ledger.offset = 0;
        loadLedger();
      });
    }

    if (dom.reportPeriod) {
      dom.reportPeriod.addEventListener("change", function () {
        state.report.period = dom.reportPeriod.value || "";
        loadReport();
      });
    }
    var reportRefresh = document.getElementById("btn-report-refresh");
    if (reportRefresh) { reportRefresh.addEventListener("click", loadReport); }
    var reportRetry = document.getElementById("btn-report-retry");
    if (reportRetry) { reportRetry.addEventListener("click", loadReport); }
    if (dom.btnReportExportCsv) {
      dom.btnReportExportCsv.addEventListener("click", function () { exportReport("csv"); });
    }
    if (dom.btnReportExportHtml) {
      dom.btnReportExportHtml.addEventListener("click", function () { exportReport("html"); });
    }
  }

  /**
   * 绑定证据卡的四个动作按钮 + 表单 + 重试写回。
   *
   * 按钮的**可用性**不由这里判（取服务端的 ``legal_actions``），这里只
   * 负责「点了就打开表单」。
   */
  function bindEvidenceActions() {
    Object.keys(EVIDENCE_ACTIONS).forEach(function (actionKey) {
      var button = document.getElementById(EVIDENCE_BUTTONS[actionKey]);
      if (!button) { return; }
      button.addEventListener("click", function () {
        if (button.getAttribute("aria-disabled") === "true") { return; }
        openEvidenceForm(actionKey);
      });
    });
    if (dom.evidenceForm) {
      dom.evidenceForm.addEventListener("submit", submitEvidenceAction);
    }
    if (dom.evidenceCancel) {
      dom.evidenceCancel.addEventListener("click", closeEvidenceForm);
    }
    if (dom.evidenceRetry) {
      dom.evidenceRetry.addEventListener("click", retryWriteBack);
    }
    if (dom.evidenceRefresh) {
      dom.evidenceRefresh.addEventListener("click", function () {
        clearEvidenceMismatch();
        loadEvidence({ case_key: state.selectedKey });
      });
    }
    if (dom.evidenceRetryRead) {
      dom.evidenceRetryRead.addEventListener("click", function () {
        loadEvidence({ case_key: state.selectedKey });
      });
    }
    /* Esc 收起证据卡（键盘可达：Tab 到卡片内的控件，Esc 退回未选中态） */
    document.addEventListener("keydown", function (event) {
      if (event.key !== "Escape") { return; }
      if (!state.selectedKey && !state.evidence.formAction) { return; }
      closeEvidenceCard();
    });
  }

  function init() {
    cacheDom();
    applyPreviewState();
    bindFilters();
    bindViews();
    bindChainToggles();
    bindEvidenceActions();
    connectStream();
    refreshAlerts();
    renderChain();
    setActionAvailability("", []);
    if (dom.pendingChip) {
      dom.pendingChip.addEventListener("click", toggleAlertRegion);
    }
    if (!state.preview) {
      loadMeta();
      loadCandidates();
    }
    /* 供后续任务与调试取用：window.infectionScan.state */
    window.infectionScan = {
      state: state,
      setViewState: setViewState,
      refreshAlerts: refreshAlerts,
      loadCandidates: loadCandidates,
      loadMeta: loadMeta,
      showToast: showToast,
      VERDICT_BADGES: VERDICT_BADGES,
      STATUS_BADGES: STATUS_BADGES,
      /* 判定链进度带：事件入口 + 当前视图（测试与调试都走这一条） */
      chain: {
        elements: CHAIN_ELEMENTS,
        states: CHAIN_STATES,
        verdicts: CHAIN_VERDICTS,
        applyEvent: applyChainEvent,
        render: renderChain,
        activeKey: function () { return state.chain.activeKey; },
        steps: function () { return activeSteps(); }
      },
      /* 要素级证据卡：动作矩阵 + 证据入口（测试与调试都走这一条） */
      evidence: {
        actions: EVIDENCE_ACTIONS,
        load: loadEvidence,
        render: renderEvidence,
        openForm: openEvidenceForm,
        closeForm: closeEvidenceForm,
        closeCard: closeEvidenceCard,
        submit: submitEvidenceAction,
        availability: setActionAvailability,
        disabledReason: actionDisabledReason,
        key: function () { return state.evidence.key; },
        status: function () { return state.evidence.status; },
        legalActions: function () { return state.evidence.legalActions; },
        mismatch: function () { return state.evidence.mismatch; }
      }
    };
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
