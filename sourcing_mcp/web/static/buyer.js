/* Same-origin presentation adapter. Procurement state and authority remain on the server. */
"use strict";
(() => {
  const $ = (id) => document.getElementById(id);
  const siteSlug = document.body.dataset.siteSlug;
  const apiBase = `/buyer/${encodeURIComponent(siteSlug)}/api`;
  const app = { state: { messages: [], drafts: {}, cases: {} }, csrf: "", model: {}, selectedCase: null,
    draftId: null, startNew: true, expired: false, merchants: new Map(), merchantNames: new Map(), mandates: new Map(),
    inquiries: new Map(), confirmKeys: new Map(), dialog: null, draftRenderKey: "" };
  const statusNames = { created: "项目已创建", under_review: "等待审核", sent: "询价已发送", quote_received: "已收到报价",
    no_match: "等待供给确认", declined: "已婉拒", closed: "已结束", unqualified: "待核实能力", prepared: "待你确认",
    sending: "发送状态待核对", match: "能力已确认", no_match_qualification: "能力不匹配", needs_details: "需要补充信息",
    delivery_unknown: "送达状态待核对", pending: "等待商家回复", quoted: "商家已报价", not_found: "商家未找到请求",
    stale: "历史版本", conflict: "报价版本待核对", failed: "处理未完成", superseded: "已被新版本替代", expired: "已过期" };
  const errors = {
    SESSION_EXPIRED: "当前会话已过期。请确认后开始新会话。", AGENT_INACTIVE: "这个买家会话已被停用，请联系运营人员。",
    SITE_PAUSED: "此工作区暂停接收采购需求，请稍后再试。", CSRF: "页面凭据已更新，请刷新页面后重试。",
    CSRF_INVALID: "页面凭据已更新，请刷新页面后重试。", BUYER_WORKSPACE_UNAVAILABLE: "采购工作区尚未完成配置，请联系运营人员。",
    REQUEST_TOO_LARGE: "提交内容过长，请缩短采购描述后再试。",
    ORIGIN_REJECTED: "请求来源无法验证，请从当前工作区重新操作。", DRAFT_CHANGED: "草稿已经更新，请刷新并检查最新内容。",
    DRAFT_SUPERSEDED: "这份草稿已被新草稿替代，请刷新查看。", DRAFT_EXPIRED: "草稿已过期，请重新描述采购需求。",
    DRAFT_NOT_EDITABLE: "这份草稿目前无法编辑，请刷新状态。", DRAFT_NOT_FOUND: "没有找到这份草稿，请刷新状态。",
    CASE_CHANGED: "采购项目已更新，请刷新后检查最新版本。", VERSION_CONFLICT: "采购项目已更新，请刷新后检查最新版本。",
    APPROVAL_REQUIRED: "商家能力已确认，正在等待运营审核。审核通过后即可预览询价。",
    QUALIFICATION_REQUIRED: "需要先完成当前需求版本的商家能力核实。", CASE_NOT_QUALIFIABLE: "当前项目不在能力核实阶段，请刷新采购状态。",
    PREVIEW_EXPIRED: "这次发送预览已过期，请重新预览并确认。", CONFIRMATION_CHANGED: "需求、商家或授权已变化，请重新预览发送内容。",
    DELIVERY_UNRESOLVED: "上次发送的送达状态尚未确认。请先核对原请求，再修改或继续。",
    MERCHANT_DISABLED: "商家直连尚未启用，运营人员完成配置后可继续。", MERCHANT_REGISTRY_INVALID: "商家登记暂不可用，请联系运营人员。",
    SUPPLIER_LIMIT: "这份委托的商家数量已达到上限，请联系运营人员。", RFQ_EXPIRED: "本次询价已过期，请修订需求后开始新一轮询价。",
    REQUEST_ALREADY_BOUND: "该商家已有绑定的询价记录，请刷新并查看原请求。", INVALID_FIELD: "请检查数量、单位和交付地点。",
    NETWORK_ERROR: "连接中断。请刷新状态确认结果；发送请求后不要直接重复操作。",
    HTTP_ERROR: "暂时无法完成操作，请稍后刷新状态。", INVALID_ARGUMENTS: "请检查输入内容后重试。"
  };
  const units = { m: "米", yd: "码", kg: "千克", pcs: "件", units: "个", sets: "套", rolls: "卷", sqm: "平方米" };

  function node(tag, className, text) {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (text !== undefined && text !== null) element.textContent = String(text);
    return element;
  }
  function append(parent, ...children) { for (const child of children) if (child) parent.append(child); return parent; }
  function shortId(value) { return String(value || "").slice(0, 8).toUpperCase(); }
  function date(value, withTime = false) {
    if (!value) return "未提供";
    const stamp = new Date(value);
    if (Number.isNaN(stamp.getTime())) return "未提供";
    return stamp.toLocaleString("zh-CN", { year: "numeric", month: "2-digit", day: "2-digit", ...(withTime ? { hour: "2-digit", minute: "2-digit" } : {}) });
  }
  function prettyStatus(value, qualification = false) {
    return qualification && value === "no_match" ? statusNames.no_match_qualification : (statusNames[value] || "状态待确认");
  }
  function badge(value, qualification = false) {
    const positive = ["match", "quote_received", "released"].includes(value);
    const caution = ["sending", "delivery_unknown", "needs_details", "prepared", "conflict", "not_found"].includes(value);
    return node("span", `badge${positive ? " green" : caution ? " coral" : ["declined", "failed"].includes(value) ? " red" : ""}`, prettyStatus(value, qualification));
  }
  function notify(message, kind = "info") {
    const box = $("notice");
    box.className = `notice ${kind}`;
    box.textContent = message;
    box.hidden = false;
    box.setAttribute("role", kind === "error" ? "alert" : "status");
  }
  function clearNotice() { $("notice").hidden = true; }
  function showError(error) {
    if (error.code === "SESSION_EXPIRED") endSession();
    notify(errors[error.code] || (error.status === 422 ? "请检查输入内容，数量最多支持六位小数，必填项不能为空。" : error.status === 403 ? "当前授权不允许执行此操作，请联系运营人员核对委托。" : error.message || errors.HTTP_ERROR), "error");
  }
  async function guard(button, action) {
    if (button?.dataset.busy === "true") return;
    const oldContents = button ? Array.from(button.childNodes) : [];
    if (button) { button.dataset.busy = "true"; button.disabled = true; button.textContent = "处理中…"; }
    try { await action(); } catch (error) { showError(error); }
    finally { if (button) { button.dataset.busy = "false"; button.replaceChildren(...oldContents); button.disabled = button.dataset.locked === "true" || (app.expired && button.id !== "restart-session"); } }
  }
  function button(text, action, className = "button button-secondary") {
    const result = node("button", className, text);
    result.type = "button";
    result.addEventListener("click", () => guard(result, action));
    return result;
  }
  function lock(buttonElement, disabled) { buttonElement.disabled = disabled; buttonElement.dataset.locked = String(disabled); }
  async function api(path, options = {}) {
    const method = options.method || "GET";
    const headers = { Accept: "application/json", ...(options.headers || {}) };
    if (method !== "GET") { headers["Content-Type"] = "application/json"; if (app.csrf) headers["X-CSRF-Token"] = app.csrf; }
    let response;
    try {
      response = await fetch(apiBase + path, { method, credentials: "same-origin", cache: "no-store", headers,
        ...(method !== "GET" ? { body: JSON.stringify(options.body ?? {}) } : {}) });
    } catch (_) { throw Object.assign(new Error(errors.NETWORK_ERROR), { code: "NETWORK_ERROR" }); }
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      const fault = data.error || {};
      throw Object.assign(new Error(fault.message || errors.HTTP_ERROR), { code: fault.code || "HTTP_ERROR", status: response.status });
    }
    return data;
  }
  function modelStatus(value) {
    app.model = { ...(value || {}) };
    const configured = app.model.configured === true;
    const provider = app.model.provider === "deepseek" || /deepseek/i.test(app.model.provider || "") ? "DeepSeek" : "模型";
    const fallback = configured && app.model.fallback_reason === "unavailable";
    const name = configured ? `${provider} ${fallback ? "暂时不可用" : "已配置"}` : "规则整理模式";
    const chip = $("model-chip");
    chip.className = `model-chip${fallback || !configured ? " fallback" : ""}`;
    chip.replaceChildren(node("span", "small-dot"), node("span", "", name));
    chip.title = app.model.model ? `已配置模型：${app.model.model}` : "当前未配置模型，仍可编辑和确认采购草稿。";
    $("model-note").textContent = fallback ? "模型本次未完成理解，已使用规则整理。请检查草稿中的数量、单位和交付地点。" : configured ? `${provider} 用于辅助理解采购需求；草稿由你检查，价格和交期以商家实际报价为准。` : "当前使用规则整理需求；请明确填写数量、单位和交付地点，也可直接编辑草稿。";
  }
  function endSession() {
    app.expired = true;
    app.csrf = "";
    closeReview();
    $("session-ended").hidden = false;
    $("request-view").hidden = true;
    $("case-view").hidden = true;
    $("boot-loading").hidden = true;
    $("new-request").disabled = true;
    $("refresh-state").disabled = true;
    $("session-caption").textContent = "会话已过期";
  }
  async function bootstrap() {
    try {
      const data = await api("/bootstrap");
      app.csrf = data.csrf_token;
      app.state = data.state;
      app.expired = false;
      modelStatus(data.model);
      const open = Object.values(app.state.drafts || {}).filter((draft) => draft.status === "open").at(-1);
      const pending = app.state.pending;
      const continuing = Boolean(pending && (Object.keys(pending.fields || {}).length || pending.product?.name || pending.product?.title));
      app.draftId = open?.id || null;
      app.startNew = !open && !continuing;
      if (open) $("product-input").value = open.product.name || open.product.title || "";
      else if (continuing) $("product-input").value = pending.product?.name || pending.product?.title || "";
      $("session-ended").hidden = true;
      $("new-request").disabled = false;
      $("refresh-state").disabled = false;
      render();
    } catch (error) { showError(error); }
    finally { $("boot-loading").hidden = true; }
  }
  async function refreshState() {
    app.state = await api("/state");
    // Enrollment and authority may have changed independently of the Case version.
    // A fresh discovery is required before presenting cached candidates as current.
    app.merchants.clear();
    const selected = app.state.cases?.[app.selectedCase];
    if (selected) {
      // Only re-read already opened details; these GETs never contact merchants.
      await Promise.all(selected.requests.filter((item) => item.merchant_status && app.inquiries.has(item.id)).map(async (item) => {
        try { app.inquiries.set(item.id, await api(`${casePath(selected)}/merchant-quotes/${encodeURIComponent(item.id)}`)); }
        catch (error) { app.inquiries.delete(item.id); if (error.code === "SESSION_EXPIRED") throw error; }
      }));
    }
    render();
  }
  function render() {
    renderNavigation();
    renderChat();
    renderDraft();
    if (app.selectedCase && !app.state.cases[app.selectedCase]) app.selectedCase = null;
    $("request-view").hidden = Boolean(app.selectedCase) || app.expired;
    $("case-view").hidden = !app.selectedCase || app.expired;
    $("breadcrumb-current").textContent = app.selectedCase ? "采购项目" : "采购需求";
    $("session-caption").textContent = `会话有效至 ${date(app.state.session_expires_at)}`;
    if (app.selectedCase) renderCase();
  }
  function renderNavigation() {
    const area = $("case-nav");
    const cases = Object.values(app.state.cases || {}).sort((a, b) => new Date(b.created_at) - new Date(a.created_at));
    $("case-count").textContent = String(cases.length);
    area.replaceChildren();
    if (!cases.length) { area.append(node("p", "sidebar-empty", "确认第一份需求草稿后，你的采购项目会出现在这里。")); return; }
    for (const entry of cases) {
      const item = node("button", `case-nav-item${entry.id === app.selectedCase ? " selected" : ""}`);
      item.type = "button";
      item.setAttribute("aria-current", entry.id === app.selectedCase ? "page" : "false");
      append(item, node("span", "nav-dot"), append(node("span"), node("span", "case-nav-title", entry.product.name || entry.product.title || "采购项目"), node("span", "case-nav-meta", `${prettyStatus(entry.status)} · ${shortId(entry.id)}`)));
      item.addEventListener("click", () => { clearNotice(); app.selectedCase = entry.id; render(); window.scrollTo({ top: 0, behavior: "smooth" }); });
      area.append(item);
    }
  }
  function localizedMessage(message) {
    const known = {
      "How much do you need, and in what unit? For example, 200 m.": "你需要多少数量？请一起告诉我单位，例如 200 米。",
      "Where should it be delivered? A city or country is enough.": "需要交付到哪里？告诉我城市或国家即可。",
      "Open a product article first so I can attach its specification, then tell me what you need.": "请先填写产品或规格名称，再告诉我你的采购需求。",
      "I've drafted the request. Price and lead time stay unconfirmed until a supplier quotes. Review it, then create the case or edit the details.": "采购需求草稿已经准备好了。请检查数量、单位和交付地点，确认后创建项目。价格和交期等待商家报价。",
      "I've drafted the request. Sample availability still needs confirmation. Review it, then create the case or edit the details.": "采购需求草稿已经准备好了，样品是否可提供还需要商家确认。请检查草稿，再创建采购项目。"
    };
    return known[message] || message;
  }
  function renderChat() {
    const area = $("chat-history");
    const wasNearBottom = area.scrollHeight - area.scrollTop - area.clientHeight < 70;
    area.replaceChildren();
    if (!(app.state.messages || []).length) {
      const empty = append(node("div", "chat-empty"), node("h3", "", "一句话就能开始，细节可以慢慢补充。"), node("p", "", "例如：「采购 200 米再生面料，送到上海，用于制作外套，需要先看样品。」"));
      const chips = node("div", "suggestion-chips");
      for (const [label, product, message] of [["面料与纺织", "再生涤纶面料", "采购 200 米再生涤纶面料，送到上海，用于制作外套，需要样品。"], ["包装与定制", "定制纸质包装盒", "采购 1000 件定制纸质包装盒，送到广州，需要先确认样品。"], ["工业配件", "不锈钢连接件", "采购 500 件不锈钢连接件，送到苏州。"]]) {
        const chip = node("button", "suggestion-chip", label); chip.type = "button";
        chip.addEventListener("click", () => { $("product-input").value = product; $("message-input").value = message; countCharacters(); $("message-input").focus(); });
        chips.append(chip);
      }
      append(empty, chips); area.append(empty); return;
    }
    for (const message of app.state.messages) {
      const own = message.role === "user";
      const entry = node("div", `chat-message ${own ? "user" : "assistant"}`);
      append(entry, node("span", "message-avatar", own ? "我" : "✳"), append(node("div", "message-bubble"), node("div", "message-label", own ? "你" : "采购助手"), node("div", "", own ? message.text : localizedMessage(message.text))));
      area.append(entry);
    }
    if (wasNearBottom) area.scrollTop = area.scrollHeight;
  }
  function addField(form, grid, label, name, value, options = {}) {
    const field = node("div", `form-field${options.full ? " full" : ""}`);
    const id = `${form.id}-${name}`;
    const title = node("label", "", label); title.htmlFor = id;
    const input = node(options.select ? "select" : options.multiline ? "textarea" : "input");
    input.id = id; input.name = name;
    if (options.select) for (const [key, caption] of Object.entries(units)) { const option = node("option", "", `${caption} (${key})`); option.value = key; input.append(option); }
    else if (!options.multiline) input.type = options.number ? "number" : "text";
    if (options.number) { input.min = "0.000001"; input.max = "1000000000"; input.step = "0.000001"; }
    if (options.maxlength) input.maxLength = options.maxlength;
    input.required = options.required === true;
    input.value = value ?? "";
    append(field, title, input); grid.append(field); return input;
  }
  function fieldForm(form, fields, product = null) {
    const grid = node("div", "form-grid");
    if (product !== null) addField(form, grid, "产品与规格", "product_description", product, { full: true, multiline: true, required: true, maxlength: 4000 });
    addField(form, grid, "数量", "quantity", fields.quantity, { number: true, required: true });
    addField(form, grid, "单位", "unit", fields.unit || "units", { select: true, required: true });
    addField(form, grid, "交付地点", "destination", fields.destination, { full: true, required: true, maxlength: 120 });
    addField(form, grid, "用途（选填）", "application", fields.application || "", { full: true, maxlength: 200 });
    form.append(grid);
    const sample = node("input"); sample.type = "checkbox"; sample.name = "sample_request"; sample.checked = fields.sample_request === true;
    append(form, append(node("label", "checkbox-field"), sample, node("span", "", "需要先确认样品")));
  }
  function readFields(form, includeProduct = false) {
    const data = new FormData(form);
    const result = { quantity: Number(data.get("quantity")), unit: String(data.get("unit")), destination: String(data.get("destination")).trim(), application: String(data.get("application") || "").trim(), sample_request: data.has("sample_request") };
    if (includeProduct) result.product_description = String(data.get("product_description") || "").trim();
    return result;
  }
  function changedFields(current, updated) {
    const differences = {};
    for (const [key, value] of Object.entries(updated)) if (value !== (current[key] ?? (typeof value === "boolean" ? false : ""))) differences[key] = value;
    return differences;
  }
  function renderDraft() {
    const draft = app.draftId ? app.state.drafts[app.draftId] : null;
    const key = draft ? `${draft.id}:${draft.revision}:${draft.status}` : "empty";
    if (app.draftRenderKey === key) return;
    app.draftRenderKey = key;
    const area = $("draft-content"); area.replaceChildren();
    if (!draft || draft.status !== "open") {
      const placeholder = node("div", "draft-placeholder");
      const illustration = node("div", "draft-illustration"); illustration.setAttribute("aria-hidden", "true");
      const paper = node("div", "paper-illustration"); append(paper, node("span"), node("span"), node("span"), node("span")); illustration.append(paper);
      append(placeholder, illustration, node("h3", "", draft?.status === "confirmed" ? "需求已创建为采购项目" : "把想法，变成清晰的需求"), node("p", "", draft?.status === "confirmed" ? "在左侧打开项目，继续查看授权、商家能力和询价进度。" : draft ? "这份草稿当前不可编辑。重新描述需求，可以生成新的草稿。" : "填写产品与采购需求后，这里会生成可编辑草稿。"));
      const list = node("ul", "draft-checklist"); for (const text of ["产品与关键规格", "采购数量与交付地点", "用途与样品需求"]) list.append(node("li", "", text)); placeholder.append(list); area.append(placeholder); return;
    }
    const form = node("form", "draft-form"); form.id = "draft-form";
    append(form, node("p", "draft-product", draft.product.name || draft.product.title), node("div", "draft-revision", `草稿版本 ${draft.revision} · 有效至 ${date(draft.expires_at, true)}`));
    fieldForm(form, draft.fields);
    if (draft.open_questions?.length) { const questions = node("div", "draft-questions", "还需要向商家确认"); const list = node("ul"); for (const item of draft.open_questions) list.append(node("li", "", item.id === "samples" ? "样品是否可提供及其费用" : item.label)); questions.append(list); form.append(questions); }
    const actions = node("div", "draft-actions");
    const save = node("button", "button button-secondary", "保存修改"); save.type = "submit";
    const confirm = button("确认草稿，创建项目", async () => {
      if (!form.reportValidity()) return;
      if (Object.keys(changedFields(draft.fields, readFields(form))).length) { notify("请先保存修改，再确认最新版本的草稿。", "info"); save.focus(); return; }
      if (!app.confirmKeys.has(draft.id)) app.confirmKeys.set(draft.id, crypto.randomUUID());
      const result = await api(`/drafts/${encodeURIComponent(draft.id)}/confirm`, { method: "POST", body: { revision: draft.revision }, headers: { "Idempotency-Key": app.confirmKeys.get(draft.id) } });
      app.selectedCase = result.case.id;
      await refreshState();
      notify("采购项目已创建。可以查看委托状态，再继续确认商家能力。", "success");
      window.scrollTo({ top: 0, behavior: "smooth" });
    }, "button button-primary");
    append(actions, save, confirm); append(form, actions, node("p", "draft-note", "创建项目会保存这份需求。商家核实与询价会在后续单独预览和确认。"));
    form.addEventListener("submit", (event) => { event.preventDefault(); guard(save, async () => {
      if (!form.reportValidity()) return;
      const fields = changedFields(draft.fields, readFields(form));
      if (!Object.keys(fields).length) { notify("草稿内容没有变化。", "info"); return; }
      await api(`/drafts/${encodeURIComponent(draft.id)}`, { method: "PATCH", body: { revision: draft.revision, fields } });
      await refreshState(); notify("修改已保存，请检查最新草稿后确认。", "success");
    }); });
    area.append(form);
  }
  function kv(items) { const result = node("dl", "kv"); for (const [label, value] of items) append(result, node("dt", "", label), node("dd", "", value ?? "未提供")); return result; }
  function panel(title, subtitle = "") { const result = node("section", "panel case-panel"); result.append(node("h2", "", title)); if (subtitle) result.append(node("p", "section-subtitle", subtitle)); return result; }
  function empty(title, description) { return append(node("div", "empty-card"), node("strong", "", title), node("span", "", description)); }
  function casePath(entry) { return `/cases/${encodeURIComponent(entry.id)}`; }
  function renderCase() {
    const entry = app.state.cases[app.selectedCase]; if (!entry) return;
    const area = $("case-content"); area.replaceChildren();
    const heading = node("div", "case-heading");
    append(heading, append(node("div"), node("div", "eyebrow", "SOURCING CASE"), node("h1", "", entry.product.name || entry.product.title || "采购项目"), append(node("div", "case-meta"), node("span", "", `项目 ${shortId(entry.id)}`), node("span", "", `需求版本 ${entry.version}`), node("span", "", date(entry.created_at)))), badge(entry.status));
    heading.querySelector("h1").id = "case-title"; area.append(heading);
    const progress = node("div", "case-progress");
    const sent = entry.requests.some((item) => item.rfq_version === entry.version && ["pending", "needs_details", "quoted", "declined"].includes(item.merchant_status));
    [ ["项目已创建", true], ["授权与能力确认", entry.qualification_results.some((item) => item.rfq_version === entry.version && item.recorded_status === "match")], ["商家报价", sent], ["报价可查看", entry.quotes.length > 0] ].forEach(([text, reached], index) => progress.append(append(node("div", `case-step${reached ? " reached" : ""}`), node("span", "", reached ? "✓" : index + 1), node("div", "", text))));
    area.append(progress);
    const grid = node("div", "case-grid"), left = node("div", "case-column"), right = node("div", "case-column"); append(grid, left, right); area.append(grid);
    const summary = panel("采购需求", "后续能力核实与询价将绑定当前需求版本。");
    summary.append(kv([["产品", entry.product.name || entry.product.title], ["数量", `${entry.fields.quantity} ${units[entry.fields.unit] || entry.fields.unit}`], ["交付地点", entry.fields.destination], ["用途", entry.fields.application || "未补充"], ["样品", entry.fields.sample_request ? "需要确认样品" : "暂未提出样品需求"]]));
    if (entry.reason) summary.append(node("p", "state-note", entry.reason));
    if (!["closed", "declined"].includes(entry.status)) summary.append(amendForm(entry));
    left.append(summary);
    left.append(merchantPanel(entry));
    const currentQualifications = entry.qualification_results.filter((item) => item.rfq_version === entry.version);
    if (currentQualifications.length) left.append(qualificationPanel(entry, currentQualifications));
    right.append(authorizationPanel(entry));
    right.append(inquiriesPanel(entry));
    right.append(quotesPanel(entry));
  }
  function amendForm(entry) {
    const details = node("details", "case-edit"); details.append(node("summary", "", "修订采购需求"));
    const form = node("form"); form.id = "amend-form";
    fieldForm(form, entry.fields, entry.product.name || entry.product.title || "");
    form.append(node("p", "amend-note", "保存后将生成新的需求版本，重新核实商家能力并审核。已有询价与报价作为历史记录保留；未确认送达的请求需先核对。"));
    const save = node("button", "button button-secondary", "保存为新需求版本"); save.type = "submit";
    form.append(append(node("div", "amend-actions"), save));
    form.addEventListener("submit", (event) => { event.preventDefault(); guard(save, async () => {
      if (!form.reportValidity()) return;
      const baseline = { ...entry.fields, product_description: entry.product.name || entry.product.title || "" };
      const fields = changedFields(baseline, readFields(form, true));
      if (!Object.keys(fields).length) { notify("采购需求没有变化。", "info"); return; }
      await api(casePath(entry), { method: "PATCH", body: { expected_version: entry.version, fields } });
      app.merchants.delete(entry.id); app.inquiries.clear(); closeReview(); await refreshState();
      notify("新需求版本已保存。请重新核实商家能力并等待审核。", "success");
    }); });
    details.append(form); return details;
  }
  function authorizationPanel(entry) {
    const result = panel("采购委托", "商家发现与发送范围由当前有效委托决定。");
    const active = (entry.mandates || []).filter((item) => item.active);
    if (!active.length) { result.append(empty("等待运营确认委托", "项目已经保存。运营人员完成买家身份核验及采购委托后，这里会显示可用授权。")); return result; }
    const label = node("label", "", "当前委托"); label.htmlFor = "mandate-select";
    const select = node("select", "mandate-select"); select.id = "mandate-select";
    for (const item of active) { const option = node("option", "", `${shortId(item.mandate_id)} · 最多 ${item.supplier_limit} 家商家`); option.value = item.mandate_id; select.append(option); }
    if (active.some((item) => item.mandate_id === app.mandates.get(entry.id))) select.value = app.mandates.get(entry.id);
    app.mandates.set(entry.id, select.value);
    const validity = node("p", "mandate-note");
    function change() { app.mandates.set(entry.id, select.value); const selected = active.find((item) => item.mandate_id === select.value); validity.textContent = `有效至 ${date(selected.valid_until, true)}。每次发送前会再次核对当前授权。`; }
    select.addEventListener("change", () => { change(); app.merchants.delete(entry.id); renderCase(); }); change();
    append(result, label, select, validity, button("查看授权商家", async () => {
      const found = await api(`${casePath(entry)}/merchant-agents?mandate_id=${encodeURIComponent(app.mandates.get(entry.id))}`);
      for (const merchant of found.agents || []) app.merchantNames.set(merchant.supplier_id, merchant.merchant_name);
      app.merchants.set(entry.id, found.agents || []); renderCase();
      notify(`已查询授权网络，找到 ${found.agents?.length || 0} 家可核实的商家。本次查询没有向商家发送需求。`, "info");
    }, "button button-primary wide-button"));
    return result;
  }
  function merchantPanel(entry) {
    const result = panel("授权商家", "先查看授权范围内的商家，再确认要发送的能力核实内容。");
    const merchants = app.merchants.get(entry.id);
    if (!merchants) { result.append(empty("从授权网络开始", (entry.mandates || []).some((item) => item.active) ? "点击「查看授权商家」，查看可进一步核实的商家。商家登记不代表能力已经匹配。" : "采购委托生效后，可以查看并核实授权商家的供给能力。")); return result; }
    if (!merchants.length) { result.append(empty("目前没有可用的授权商家", "请联系运营人员核对私域网络、商家协议和接口授权。系统不会把未经授权的商家加入名单。")); return result; }
    for (const merchant of merchants) {
      const card = node("article", "merchant-card");
      append(card, append(node("div", "card-title-row"), node("h3", "", merchant.merchant_name), badge(merchant.status, true)), node("p", "card-subtext", `商家 Agent：${merchant.agent_id}`));
      showEvidence(card, merchant.evidence);
      const actions = node("div", "card-actions");
      if (["unqualified", "prepared", "stale"].includes(merchant.status)) actions.append(button("预览能力核实", async () => {
        const preview = await api(`${casePath(entry)}/merchant-qualifications/preview`, { method: "POST", body: { supplier_id: merchant.supplier_id, mandate_id: app.mandates.get(entry.id) } });
        if (preview.status === "prepared") openReview("qualification", entry, preview, merchant.merchant_name);
        else { await refreshState(); notify(`该能力核实记录的当前状态：${prettyStatus(preview.status, true)}。`, "info"); }
      }));
      if (merchant.status === "match" && merchant.qualification_id) actions.append(button("预览询价内容", () => previewQuote(entry, merchant.qualification_id), "button button-primary"));
      if (merchant.qualification_id) actions.append(button("查看核实记录", async () => {
        const record = await api(`${casePath(entry)}/merchant-qualifications/${encodeURIComponent(merchant.qualification_id)}`);
        await refreshState(); notify(`能力核实状态：${prettyStatus(record.status, true)}。`, "info");
      }));
      if (["delivery_unknown", "sending"].includes(merchant.status)) card.append(node("p", "state-note warning", "上次核实的送达情况尚未确认，请运营人员核对商家接收记录。此处不会自动重发。"));
      card.append(actions); result.append(card);
    }
    return result;
  }
  function showEvidence(parent, list, questions = false) {
    if (!list?.length) return;
    const ul = node("ul", "evidence-list");
    for (const item of list) ul.append(node("li", "", typeof item === "string" ? item : JSON.stringify(item)));
    append(parent, ul, node("p", "evidence-note", questions ? "以上问题由商家返回，补充信息后可修订需求。" : "以上是商家返回的能力依据，保留原文供你核对。"));
  }
  function qualificationPanel(entry, qualifications) {
    const result = panel("能力核实记录", "当前需求版本的商家反馈。");
    for (const record of qualifications) {
      const merchant = (app.merchants.get(entry.id) || []).find((item) => item.supplier_id === record.supplier_id);
      const card = node("article", "qualification-card");
      append(card, append(node("div", "card-title-row"), node("h3", "", merchant?.merchant_name || app.merchantNames.get(record.supplier_id) || record.agent_id || `商家 ${shortId(record.supplier_id)}`), badge(record.recorded_status, true)), node("p", "card-subtext", `需求版本 ${record.rfq_version}${record.received_at ? ` · ${date(record.received_at, true)}` : ""}`));
      showEvidence(card, record.result?.evidence);
      showEvidence(card, record.result?.questions, true);
      if (record.recorded_status === "match") card.append(append(node("div", "card-actions"), button("预览询价内容", () => previewQuote(entry, record.qualification_id), "button button-primary")));
      if (["sending", "delivery_unknown"].includes(record.recorded_status)) card.append(node("p", "state-note warning", "送达状态尚未确认，需要运营人员核对。无法从此处重新发送能力核实。"));
      if (record.recorded_status === "prepared") card.append(append(node("div", "card-actions"), button("查看发送预览", async () => {
        const active = entry.mandates.filter((mandate) => mandate.active);
        const mandate = active.find((item) => item.mandate_id === app.mandates.get(entry.id)) || active[0];
        if (!mandate) { notify("当前没有有效的采购委托，请联系运营人员核对后再继续。", "info"); return; }
        const preview = await api(`${casePath(entry)}/merchant-qualifications/preview`, { method: "POST", body: { supplier_id: record.supplier_id, mandate_id: mandate.mandate_id } });
        if (preview.status === "prepared") openReview("qualification", entry, preview, preview.merchant_name || merchant?.merchant_name || app.merchantNames.get(record.supplier_id) || record.agent_id);
        else { await refreshState(); notify("记录已更新，请查看当前能力核实状态。", "info"); }
      })));
      result.append(card);
    }
    return result;
  }
  async function previewQuote(entry, qualificationId) {
    const preview = await api(`${casePath(entry)}/merchant-quotes/preview`, { method: "POST", body: { qualification_id: qualificationId } });
    app.inquiries.set(preview.dispatch_id, preview);
    if (["prepared", "not_found"].includes(preview.status)) openReview("quote", entry, preview, preview.merchant_name);
    else { await refreshState(); notify(`该询价已有记录，当前状态：${prettyStatus(preview.status)}。请查看询价跟进。`, "info"); }
  }
  function inquiriesPanel(entry) {
    const result = panel("询价跟进", "状态刷新读取已保存结果。点击「向商家查询进度」才会执行一次实际跟进。");
    const records = entry.requests.filter((item) => item.merchant_status);
    if (!records.length) { result.append(empty("尚未发送询价", "商家能力核实和运营审核完成后，你可以预览并确认发送询价。")); return result; }
    for (const record of records) {
      const detail = app.inquiries.get(record.id);
      const current = record.rfq_version === entry.version;
      const state = record.merchant_status;
      const card = node("article", "inquiry-card");
      append(card, append(node("div", "card-title-row"), node("h3", "", record.supplier_name), badge(current ? state : "stale")), node("p", "card-subtext", `请求 ${shortId(record.id)} · 需求版本 ${record.rfq_version}`));
      if (["sending", "delivery_unknown"].includes(state)) card.append(node("p", "state-note warning", "上次请求可能已送达。请向原商家查询进度；不会自动再次发送或改换商家。"));
      if (detail?.quote_review === "required") card.append(node("p", "state-note", "商家已返回报价，正在等待运营审核发布。"));
      if (detail?.quote_review === "partially_released") card.append(node("p", "state-note", "部分报价已发布，其余报价仍待审核。"));
      if (detail?.quote_review === "unavailable") card.append(node("p", "state-note warning", "这次报价当前不可用，请等待运营核对有效期与版本。"));
      showEvidence(card, detail?.questions, true);
      const actions = node("div", "card-actions");
      actions.append(button("查看已保存状态", async () => {
        app.inquiries.set(record.id, await api(`${casePath(entry)}/merchant-quotes/${encodeURIComponent(record.id)}`));
        await refreshState();
      }));
      if (current && ["pending", "needs_details", "sending", "delivery_unknown", "quoted", "conflict"].includes(state)) actions.append(button("向商家查询进度", async () => {
        const tracked = await api(`${casePath(entry)}/merchant-quotes/${encodeURIComponent(record.id)}/track`, { method: "POST" });
        app.inquiries.set(record.id, tracked); await refreshState();
        notify(`已查询原商家的同一请求：${prettyStatus(tracked.status)}。`, "info");
      }, "button button-primary"));
      if (current && ["prepared", "not_found"].includes(state)) actions.append(button(state === "not_found" ? "重新预览并确认" : "预览待发送询价", async () => {
        const saved = await api(`${casePath(entry)}/merchant-quotes/${encodeURIComponent(record.id)}`);
        await previewQuote(entry, saved.qualification_id);
      }));
      card.append(actions); result.append(card);
    }
    return result;
  }
  function quotesPanel(entry) {
    const result = panel("已发布报价", "仅展示经过运营审核发布的商家报价。");
    if (!entry.quotes.length) { result.append(empty("报价还在路上", "审核发布后，价格、起订量、交期与有效期会出现在这里。")); return result; }
    for (const quote of entry.quotes) {
      const card = node("article", "quote-card");
      const state = node("span", `badge ${quote.is_expired ? "coral" : "green"}`, quote.is_expired ? "已过期" : "已审核发布");
      append(card, append(node("div", "card-title-row"), node("h3", "", quote.supplier_name), state));
      const price = node("div", "quote-price"); append(price, node("span", "", quote.currency), document.createTextNode(quote.unit_price)); card.append(price);
      card.append(node("p", "quote-meta", `单位价格 · 报价版本 ${quote.merchant_revision ?? quote.version} · 有效至 ${date(quote.valid_until)}`));
      const terms = node("div", "quote-terms");
      for (const [name, value] of [["起订量", quote.moq === null ? "待确认" : `${quote.moq} ${units[entry.fields.unit] || entry.fields.unit}`], ["交期", quote.lead_time_days === null ? "待确认" : `${quote.lead_time_days} 天`], ["贸易条款", quote.trade_term === "OTHER" ? "待确认" : quote.trade_term]]) terms.append(append(node("div", "quote-term"), node("label", "", name), node("strong", "", value)));
      card.append(terms);
      const fine = [`税费：${quote.tax_included === true ? "含税" : quote.tax_included === false ? "未含税" : "商家未说明"}`];
      if (quote.payment_terms) fine.push(`付款条款：${quote.payment_terms}`);
      if (quote.notes) fine.push(`商家备注：${quote.notes}`);
      if (quote.is_expired) fine.push("这份报价已过有效期，需重新确认后使用。");
      card.append(node("p", "quote-fineprint", fine.join("\n"))); result.append(card);
    }
    return result;
  }
  function openReview(kind, entry, preview, merchantName) {
    app.dialog = { kind, caseId: entry.id, preview, merchantName };
    $("review-title").textContent = kind === "qualification" ? "确认商家能力核实" : "确认发送询价";
    $("review-intro").textContent = kind === "qualification" ? "将向这家商家核实是否具备所需的供给能力。请检查商家身份和实际披露内容。" : "将向这家商家提交当前版本的采购询价。请检查实际发送内容，确认后再执行。";
    const meta = node("dl", "review-meta");
    for (const [label, value] of [["接收商家", merchantName || preview.merchant_name || preview.agent_id], ["商家 Agent", preview.agent_id], ["需求版本", preview.rfq_version], ["预览有效至", date(preview.expires_at, true)]]) append(meta, node("dt", "", label), node("dd", "", value));
    $("review-meta").replaceChildren(meta);
    $("review-payload").textContent = JSON.stringify(preview.payload, null, 2);
    $("review-hash").textContent = preview.confirmation_hash;
    $("review-consent").checked = false;
    lock($("review-confirm"), true);
    $("review-confirm").textContent = kind === "qualification" ? "确认核实能力" : "确认发送询价";
    $("review-warning").textContent = preview.status === "not_found" ? "原商家已确认未找到这个请求。此次确认将使用同一个请求编号再次发送。" : "确认后将向该商家发送一次请求。商家返回的信息会保留来源和版本。";
    $("review-dialog").showModal();
  }
  function closeReview() { if ($("review-dialog").open) $("review-dialog").close(); app.dialog = null; }
  function countCharacters() { $("character-count").textContent = `${$("message-input").value.length} / 2000`; }

  $("chat-form").addEventListener("submit", (event) => {
    event.preventDefault(); guard($("send-message"), async () => {
      if (!$("chat-form").reportValidity()) return;
      const product = $("product-input").value.trim(), message = $("message-input").value.trim();
      if (!product || !message) { notify("请填写产品名称和采购需求。", "error"); return; }
      const result = await api("/chat", { method: "POST", body: { message, page_url: window.location.href.split("?")[0], start_new: app.startNew,
        product_context: { page_path: `/buyer/${siteSlug}`, title: product, product_name: product, evidence: [], unconfirmed: [] } } });
      app.startNew = false;
      app.draftId = result.draft?.id || null;
      if (result.capabilities?.model_status) modelStatus(result.capabilities.model_status);
      $("message-input").value = ""; countCharacters(); clearNotice(); await refreshState();
      $("chat-history").scrollTop = $("chat-history").scrollHeight;
      if (result.clarify) $("message-input").focus();
    });
  });
  $("message-input").addEventListener("input", countCharacters);
  $("message-input").addEventListener("keydown", (event) => { if ((event.ctrlKey || event.metaKey) && event.key === "Enter") { event.preventDefault(); $("chat-form").requestSubmit(); } });
  $("new-request").addEventListener("click", () => {
    app.selectedCase = null; app.draftId = null; app.startNew = true;
    $("product-input").value = ""; $("message-input").value = ""; countCharacters(); closeReview(); clearNotice(); render();
    $("product-input").focus(); window.scrollTo({ top: 0, behavior: "smooth" });
  });
  $("refresh-state").addEventListener("click", () => guard($("refresh-state"), async () => {
    if (!app.csrf) { await bootstrap(); return; }
    await refreshState(); notify("已更新工作区中保存的状态。", "success");
  }));
  $("restart-session").addEventListener("click", () => guard($("restart-session"), async () => {
    await api("/session/new", { method: "POST", headers: { "X-Buyer-Workspace": "1" }, body: {} });
    app.selectedCase = null; app.draftId = null; app.draftRenderKey = ""; app.startNew = true;
    app.merchants.clear(); app.merchantNames.clear(); app.inquiries.clear(); app.mandates.clear(); app.confirmKeys.clear();
    $("product-input").value = ""; $("message-input").value = ""; countCharacters(); clearNotice(); await bootstrap();
  }));
  $("review-close").addEventListener("click", closeReview);
  $("review-cancel").addEventListener("click", closeReview);
  $("review-dialog").addEventListener("cancel", () => { app.dialog = null; });
  $("review-consent").addEventListener("change", () => lock($("review-confirm"), !$("review-consent").checked));
  $("review-confirm").addEventListener("click", () => guard($("review-confirm"), async () => {
    const review = app.dialog;
    if (!review || !$("review-consent").checked) return;
    if (new Date(review.preview.expires_at).getTime() <= Date.now()) { closeReview(); throw Object.assign(new Error(errors.PREVIEW_EXPIRED), { code: "PREVIEW_EXPIRED" }); }
    const kind = review.kind === "qualification" ? "merchant-qualifications" : "merchant-quotes";
    const id = review.kind === "qualification" ? review.preview.qualification_id : review.preview.dispatch_id;
    // Close before dispatch: uncertain network outcomes must be read back, never auto-retried.
    closeReview();
    const result = await api(`/cases/${encodeURIComponent(review.caseId)}/${kind}/${encodeURIComponent(id)}/confirm`, { method: "POST", body: { confirmation_hash: review.preview.confirmation_hash } });
    if (review.kind === "quote") app.inquiries.set(id, result);
    app.merchants.delete(review.caseId);
    await refreshState();
    notify(`请求结果：${prettyStatus(result.status, review.kind === "qualification")}。${["sending", "delivery_unknown"].includes(result.status) ? "请先核对送达状态。" : "记录已保存在当前采购项目。"}`, ["sending", "delivery_unknown"].includes(result.status) ? "info" : "success");
  }));
  bootstrap();
})();
