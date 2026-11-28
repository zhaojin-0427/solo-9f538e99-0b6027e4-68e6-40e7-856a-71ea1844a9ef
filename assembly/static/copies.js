/* 补配影印工作台前端：报价先在本地校验，核算全部走服务端；
   确认时带上试算凭据 plan_token，服务端按入账时的册序、已发申请和余额复核。 */
(function () {
  "use strict";

  const volumeId = window.VOLUME_ID;
  const maxQuotes = window.MAX_QUOTES || 18;
  const state = {
    settings: window.INITIAL_SETTINGS || null,
    quotes: [],
    plan: null,
    applications: [],
    boundSet: null,      // 试算结果对应的报价 JSON，防止改价后拿旧结果确认
    confirming: false,
  };

  const $ = (id) => document.getElementById(id);

  function el(tag, attrs, children) {
    const node = document.createElement(tag);
    if (attrs) {
      for (const [key, value] of Object.entries(attrs)) {
        if (value === null || value === undefined || value === false) continue;
        if (key === "class") node.className = value;
        else if (key === "text") node.textContent = value;
        else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
        else node.setAttribute(key, value);
      }
    }
    if (children) {
      for (const child of [].concat(children)) {
        if (child === null || child === undefined) continue;
        node.appendChild(typeof child === "string" ? document.createTextNode(child) : child);
      }
    }
    return node;
  }

  async function api(path, options) {
    const response = await fetch(path, Object.assign({
      headers: { "Content-Type": "application/json" },
    }, options));
    let body = null;
    try { body = await response.json(); } catch (e) { body = null; }
    return { status: response.status, body };
  }

  function setStatus(id, message, kind) {
    const node = $(id);
    node.textContent = message || "";
    node.className = "small" + (kind ? " " + kind : "");
  }

  /** 把连续叶码收成区间文本，如 4–8、10–11，不逐号列出。 */
  function rangesText(ranges) {
    if (!ranges || !ranges.length) return "无";
    return ranges.map(([a, b]) => (a === b ? `${a}` : `${a}–${b}`)).join("、");
  }

  // ---------------------------------------------------------------------
  // 报价行
  // ---------------------------------------------------------------------

  function addQuoteRow(value) {
    if (state.quotes.length >= maxQuotes) {
      setStatus("plan-status", `单次最多填写 ${maxQuotes} 份报价。`, "error");
      return;
    }
    state.quotes.push(value || { institution: "", start: "", end: "", price: "" });
    renderQuotes();
  }

  function renderQuotes() {
    const host = $("quote-rows");
    host.textContent = "";
    state.quotes.forEach((quote, index) => {
      const inputs = ["institution", "start", "end", "price"].map((field) => {
        const attrs = { value: quote[field] === undefined ? "" : String(quote[field]) };
        if (field === "start" || field === "end" || field === "price") {
          attrs.inputmode = "numeric";
          attrs.className = "mono";
        }
        attrs["data-field"] = field;
        const input = el("input", attrs);
        input.addEventListener("input", () => {
          state.quotes[index][field] = input.value;
          invalidatePlan();
        });
        return input;
      });
      host.appendChild(el("div", { class: "quote-row" }, [
        el("span", { class: "quote-index mono", text: String(index + 1) }),
        el("label", { class: "small" }, ["馆名", inputs[0]]),
        el("label", { class: "small" }, ["起叶", inputs[1]]),
        el("label", { class: "small" }, ["止叶", inputs[2]]),
        el("label", { class: "small" }, ["整段价（元）", inputs[3]]),
        el("button", {
          type: "button", class: "mini ghost", text: "移除",
          onclick: () => {
            state.quotes.splice(index, 1);
            invalidatePlan();
            renderQuotes();
          },
        }),
      ]));
    });
    $("quote-count").textContent = String(state.quotes.length);
    $("add-quote").disabled = state.quotes.length >= maxQuotes;
    if (state.quotes.length < maxQuotes) {
      // 始终留一行空位，便于直接填写
      $("add-quote").textContent = state.quotes.length === 0 ? "加一份报价" : "再加一份报价";
    }
  }

  function readQuotes() {
    const rows = state.quotes.map((quote) => ({
      institution: String(quote.institution || "").trim(),
      start: String(quote.start || "").trim(),
      end: String(quote.end || "").trim(),
      price: String(quote.price || "").trim(),
    }));
    const errors = [];
    rows.forEach((row, index) => {
      const where = `第 ${index + 1} 份报价`;
      if (!row.institution) errors.push(`${where}缺少馆名`);
      if (!/^\d+$/.test(row.start) || Number(row.start) < 1) errors.push(`${where}起叶须为正整数`);
      if (!/^\d+$/.test(row.end) || Number(row.end) < 1) errors.push(`${where}止叶须为正整数`);
      if (/^\d+$/.test(row.start) && /^\d+$/.test(row.end) && Number(row.end) < Number(row.start)) {
        errors.push(`${where}止叶不能小于起叶`);
      }
      if (!/^\d+$/.test(row.price)) errors.push(`${where}整段价须为非负整数（按元计）`);
    });
    if (!rows.length) errors.push("请至少填写一份报价");
    if (rows.length > maxQuotes) errors.push(`单次最多 ${maxQuotes} 份报价`);
    if (errors.length) return { errors, quotes: null };
    return {
      errors: [],
      quotes: rows.map((row) => ({
        institution: row.institution,
        start: Number(row.start),
        end: Number(row.end),
        price: Number(row.price),
      })),
    };
  }

  // ---------------------------------------------------------------------
  // 渲染：范围与已发申请
  // ---------------------------------------------------------------------

  function renderSettings() {
    if (state.settings) {
      $("copy-last-code").value = String(state.settings.last_code);
      $("copy-budget").value = String(state.settings.budget);
    }
  }

  function renderFacts(plan) {
    if (!state.settings && !plan) {
      $("missing-count").textContent = "—";
      $("missing-ranges").textContent = "尚未设好应有范围";
      $("arranged-ranges").textContent = "—";
      $("applied-ranges").textContent = "—";
      $("copy-balance").textContent = "—";
      $("copy-range-note").textContent = "";
      return;
    }
    const view = plan || lastKnown;
    if (!view) return;
    $("missing-count").textContent = String(view.missing_count);
    $("missing-ranges").textContent = rangesText(view.missing_ranges);
    $("arranged-ranges").textContent = rangesText(view.arranged_ranges) +
      `（共 ${view.arranged_count} 叶）`;
    $("applied-ranges").textContent = rangesText(view.applied_ranges) +
      `（共 ${view.applied_count} 叶）`;
    $("copy-balance").textContent = `${view.spent} / ${view.budget} 元` +
      `（余额 ${view.balance} 元）`;
    const note = $("copy-range-note");
    const warnings = [];
    if (view.state_ok === false) {
      warnings.push("当前册序未通过校验，已排定叶码不可靠；请先改好拼册再申请。");
    }
    if (view.arranged_out_of_range && view.arranged_out_of_range.length) {
      warnings.push("有已排定叶码超出应有末叶码，不参与补配：" +
        view.arranged_out_of_range.join("、"));
    }
    note.textContent = warnings.length
      ? "注：" + warnings.join("；")
      : (view.last_code
        ? `按第 1 叶到第 ${view.last_code} 叶核算；缺叶只算未被占用的区间。`
        : "");
  }

  let lastKnown = null;
  function rememberPlan(plan) {
    if (!plan) return;
    lastKnown = plan;
    renderFacts(plan);
  }

  function renderApplications(items) {
    state.applications = items || [];
    $("app-count").textContent = String(state.applications.length);
    const host = $("applications");
    host.textContent = "";
    if (!state.applications.length) {
      host.appendChild(el("li", { class: "muted", text: "还没有已发申请。" }));
      return;
    }
    state.applications.forEach((application) => {
      const quotes = (application.selected || []).map((q) =>
        `${q.institution} ${q.start}–${q.end} 叶 ${q.price} 元`
      );
      host.appendChild(el("li", {}, [
        el("div", { class: "app-head" }, [
          el("span", { class: "mono", text: `#${application.id}` }),
          el("span", { class: "app-amount mono", text: `${application.amount} 元` }),
          el("span", { class: "small muted", text: `补 ${application.filled_count} 叶` }),
          el("span", { class: "small muted mono", text: application.created_at }),
        ]),
        el("div", { class: "small", text: `能补：${rangesText(application.covered_ranges)}` }),
        el("div", { class: "small muted", text: quotes.join("；") }),
        application.duplicate ? el("span", { class: "tag", text: "原单" }) : null,
      ]));
    });
  }

  // ---------------------------------------------------------------------
  // 试算
  // ---------------------------------------------------------------------

  function invalidatePlan() {
    if (!state.plan && !state.boundSet) return;
    state.plan = null;
    state.boundSet = null;
    $("confirm-wrap").hidden = true;
    $("plan-summary").textContent = "报价已改动，请重新试算。";
    $("plan-summary").className = "plan-summary notice";
    $("plan-quotes").textContent = "";
    renderFacts(lastKnown);
  }

  function quotesSignature(quotes) {
    return JSON.stringify(quotes);
  }

  function renderPlanErrors(errors) {
    const host = $("plan-errors");
    host.textContent = "";
    (errors || []).forEach((error) => {
      host.appendChild(el("li", { class: "conflict" }, [
        el("span", { class: "conflict-type", text: error.type || "error" }),
        el("span", { text: error.message || String(error) }),
      ]));
    });
  }

  async function runPlan(event) {
    if (event) event.preventDefault();
    const parsed = readQuotes();
    renderPlanErrors(parsed.errors.length ? parsed.errors.map((message) => ({ type: "invalid_quote", message })) : []);
    if (parsed.errors.length) {
      setStatus("plan-status", "报价未通过校验，请按提示修改。", "error");
      return;
    }
    if (!state.settings) {
      setStatus("plan-status", "请先设好应有末叶码和总预算。", "error");
      return;
    }
    setStatus("plan-status", "试算中…", "notice");
    const { status, body } = await api(`/api/volumes/${volumeId}/copies/plan`, {
      method: "POST",
      body: JSON.stringify({ quotes: parsed.quotes }),
    });
    if (status !== 200 || !body || !body.plan) {
      const errors = (body && (body.errors || [])) || [];
      renderPlanErrors(errors);
      setStatus(
        "plan-status",
        (body && body.message) || "试算失败。",
        "error"
      );
      return;
    }
    renderPlanErrors([]);
    state.plan = body.plan;
    state.boundSet = quotesSignature(parsed.quotes);
    rememberPlan(body.plan);
    renderPlan();
    setStatus("plan-status", "试算完成。确认时服务端会按入账时最新依据再复核一次。", "success");
  }

  function renderPlan() {
    const plan = state.plan;
    const host = $("plan-quotes");
    host.textContent = "";
    const summary = $("plan-summary");
    if (!plan) {
      summary.textContent = "尚未试算。";
      summary.className = "plan-summary muted";
      $("confirm-wrap").hidden = true;
      return;
    }

    const selection = plan.selection;
    if (!selection) {
      summary.textContent =
        `余额 ${plan.balance} 元内没有能整段申请且可补到缺叶的报价，请调整预算或报价后重算。`;
      summary.className = "plan-summary error";
    } else {
      summary.textContent =
        `选 ${selection.quote_count} 份、应付 ${selection.amount} 元，` +
        `可补 ${selection.filled_count} 叶：${rangesText(selection.covered_ranges)}；` +
        `余额将余 ${selection.balance_after} 元。`;
      summary.className = "plan-summary success";
    }
    $("confirm-wrap").hidden = !selection;

    const details = plan.quotes || [];
    host.appendChild(el("li", { class: "quote-table-head" }, [
      el("span", { text: "#" }),
      el("span", { text: "馆名" }),
      el("span", { text: "叶码" }),
      el("span", { text: "整段价" }),
      el("span", { text: "可补" }),
      el("span", { text: "选" }),
    ]));
    details.forEach((quote) => {
      const missingRanges = quote.covered_ranges || [];
      host.appendChild(el("li", {
        class: "quote-table-row" + (quote.selected ? " selected" : "") +
          (quote.missing_count === 0 ? " useless" : ""),
      }, [
        el("span", { class: "mono", text: String(quote.index + 1) }),
        el("span", { text: quote.institution }),
        el("span", { class: "mono", text: `${quote.start}–${quote.end}` }),
        el("span", { class: "mono", text: `${quote.price} 元` }),
        el("span", { text: quote.missing_count ? `${quote.missing_count} 叶（${rangesText(missingRanges)}）` : "无可补" }),
        el("span", { class: "mono", text: quote.selected ? "✓" : "" }),
      ]));
    });
  }

  // ---------------------------------------------------------------------
  // 确认
  // ---------------------------------------------------------------------

  function renderConfirmErrors(conflicts) {
    const host = $("confirm-errors");
    host.textContent = "";
    (conflicts || []).forEach((conflict) => {
      host.appendChild(el("li", { class: "conflict" }, [
        el("span", { class: "conflict-type", text: conflict.type }),
        el("span", { text: conflict.message }),
      ]));
    });
  }

  async function confirmApplication() {
    if (state.confirming) return;
    const plan = state.plan;
    if (!plan || !plan.selection) { setStatus("confirm-status", "请先试算。", "error"); return; }
    const parsed = readQuotes();
    if (parsed.errors.length) {
      setStatus("confirm-status", "报价已改动且未通过校验，请重新试算。", "error");
      invalidatePlan();
      return;
    }
    if (state.boundSet !== quotesSignature(parsed.quotes)) {
      setStatus("confirm-status", "报价已改动，请先重新试算再确认。", "error");
      invalidatePlan();
      return;
    }
    state.confirming = true;
    setStatus("confirm-status", "确认中…", "notice");
    renderConfirmErrors([]);
    try {
      const { status, body } = await api(`/api/volumes/${volumeId}/copies/confirm`, {
        method: "POST",
        body: JSON.stringify({
          quotes: parsed.quotes,
          selected: plan.selection.indices,
          plan_token: plan.plan_token,
        }),
      });
      if (status === 200 && body && body.ok) {
        renderApplications(body.applications);
        if (body.duplicate) {
          setStatus("confirm-status", "同一套报价已发过，返回原单，未重复记账。", "notice");
        } else {
          const app = body.application;
          setStatus(
            "confirm-status",
            `已记单 #${app.id}：应付 ${app.amount} 元，补 ${app.filled_count} 叶（${rangesText(app.covered_ranges)}）。`,
            "success"
          );
        }
        state.plan = null;
        state.boundSet = null;
        $("confirm-wrap").hidden = true;
        $("plan-summary").textContent = "已入账。若要再申请，请重新试算（所补区间会从范围中扣除）。";
        $("plan-summary").className = "plan-summary notice";
        $("plan-quotes").textContent = "";
        await reloadFacts();
      } else if (status === 409 && body) {
        renderConfirmErrors(body.conflicts || []);
        setStatus(
          "confirm-status",
          (body.message || "本次申请整笔退回，请重算。") + " 已发申请照旧。",
          "error"
        );
        if (body.applications) renderApplications(body.applications);
        state.plan = null;
        state.boundSet = null;
        $("confirm-wrap").hidden = true;
        $("plan-summary").textContent = "依据已变或余额不足，请按最新结果重算。";
        $("plan-summary").className = "plan-summary error";
        $("plan-quotes").textContent = "";
        await reloadFacts();
      } else {
        setStatus("confirm-status", (body && body.message) || "确认失败。", "error");
      }
    } catch (error) {
      setStatus("confirm-status", "网络异常，本次申请未确认。请重查后再试。", "error");
    } finally {
      state.confirming = false;
    }
  }

  // ---------------------------------------------------------------------
  // 数据流
  // ---------------------------------------------------------------------

  async function reloadFacts() {
    const { status, body } = await api(`/api/volumes/${volumeId}/copies`);
    if (status !== 200 || !body) return;
    state.settings = body.settings;
    renderSettings();
    renderApplications(body.applications);
    $("saved-revision").textContent = "r" + body.revision;
    if (body.plan) {
      // 服务端按当前册序与已发申请算出的范围（不含报价），先展示出来。
      lastKnown = body.plan;
      renderFacts(lastKnown);
    }
  }

  async function saveSettings(event) {
    event.preventDefault();
    const lastText = $("copy-last-code").value.trim();
    const budgetText = $("copy-budget").value.trim();
    if (!/^\d+$/.test(lastText) || Number(lastText) < 1) {
      setStatus("settings-status", "应有末叶码须为正整数。", "error");
      return;
    }
    if (!/^\d+$/.test(budgetText)) {
      setStatus("settings-status", "总预算须为非负整数（按元计）。", "error");
      return;
    }
    const { status, body } = await api(`/api/volumes/${volumeId}/copy-settings`, {
      method: "POST",
      body: JSON.stringify({ last_code: Number(lastText), budget: Number(budgetText) }),
    });
    if (status !== 200 || !body || !body.ok) {
      setStatus("settings-status", (body && body.message) || "保存失败。", "error");
      return;
    }
    state.settings = body.settings;
    state.plan = null;
    state.boundSet = null;
    $("confirm-wrap").hidden = true;
    $("plan-summary").textContent = "应有范围已改，请重新试算。";
    $("plan-summary").className = "plan-summary notice";
    $("plan-quotes").textContent = "";
    setStatus("settings-status", "已保存应有末叶码与总预算。", "success");
    await reloadFacts();
  }

  async function reloadAll() {
    await reloadFacts();
    invalidatePlan();
    setStatus("plan-status", "已按最新册序与已发申请重查。若要调整申请，请重新试算。", "notice");
  }

  function clearPlan() {
    state.plan = null;
    state.boundSet = null;
    $("confirm-wrap").hidden = true;
    $("plan-summary").textContent = "尚未试算。";
    $("plan-summary").className = "plan-summary muted";
    $("plan-quotes").textContent = "";
    renderConfirmErrors([]);
    setStatus("confirm-status", "", "");
  }

  $("settings-form").addEventListener("submit", saveSettings);
  $("add-quote").addEventListener("click", () => addQuoteRow());
  $("plan-copies").addEventListener("click", runPlan);
  $("confirm-copies").addEventListener("click", confirmApplication);
  $("clear-plan").addEventListener("click", clearPlan);
  $("reload-copies").addEventListener("click", reloadAll);

  renderSettings();
  renderQuotes();
  addQuoteRow();
  reloadFacts();
})();
