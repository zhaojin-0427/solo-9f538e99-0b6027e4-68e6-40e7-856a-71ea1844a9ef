/* 拼册工作台前端：本地草稿只管"待提交改动"，一切校验与叶码推断都交给服务端，
   保证页面所见规则与提交时的判定完全一致。 */
(function () {
  "use strict";

  const volumeId = window.VOLUME_ID;
  const state = {
    baseRevision: null,     // 本窗口开始编辑时的版本
    savedRevision: null,    // 服务端最新版本
    serverState: null,      // 服务端最新册序（不含草稿）
    previewState: null,     // 服务端最新册序 + 本窗口草稿
    analysis: null,
    savedAnalysis: null,
    conflicts: [],
    draft: [],
    commits: [],
    editingLeaf: null,
    busy: false,            // 试算请求进行中
    refreshing: null,       // 当前试算的 Promise，提交前据此等它落地
    refreshQueued: false,
    committing: false,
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

  function leafName(leafId) {
    const pool = (state.previewState && state.previewState.leaves) ||
                 (state.serverState && state.serverState.leaves) || [];
    const leaf = pool.find((x) => x.id === leafId);
    return leaf ? leaf.label : leafId;
  }

  /** 最新册序叠加本窗口全部草稿后的接缝集合。
   *  试算尚未返回时，用它能避免拿旧册序做判断（例如刚拆的缝还显示"已相接"）。 */
  function effectiveSeams() {
    const base = (state.previewState && state.previewState.seams) ||
                 (state.serverState && state.serverState.seams) || [];
    const seams = base.map((s) => ({ prev: s.prev, next: s.next }));
    state.draft.forEach((op) => {
      if (op.op === "remove_seam") {
        const index = seams.findIndex((s) => s.prev === op.prev && s.next === op.next);
        if (index >= 0) seams.splice(index, 1);
      } else if (op.op === "add_seam") {
        if (!seams.some((s) => s.prev === op.prev && s.next === op.next)) {
          seams.push({ prev: op.prev, next: op.next });
        }
      }
    });
    return seams;
  }

  function describeOp(op) {
    switch (op.op) {
      case "add_leaf":
        return `录入「${op.label}」` + (op.code ? `（原叶码 ${op.code}）` : "（无原叶码）");
      case "update_leaf": {
        const bits = [];
        if ("label" in op) bits.push(`标识改为「${op.label}」`);
        if ("code" in op) bits.push(op.code === null ? "清空原叶码" : `原叶码改为 ${op.code}`);
        return `修改「${leafName(op.id)}」：${bits.join("，")}`;
      }
      case "remove_leaf":
        return `移除「${leafName(op.id)}」`;
      case "add_seam":
        return `补缝「${leafName(op.prev)} → ${leafName(op.next)}」`;
      case "remove_seam":
        return `拆缝「${leafName(op.prev)} → ${leafName(op.next)}」`;
      default:
        return "未知改动";
    }
  }

  function setStatus(message, kind) {
    const node = $("commit-status");
    node.textContent = message || "";
    node.className = "small" + (kind ? " " + kind : "");
  }

  // ---------------------------------------------------------------------
  // 渲染
  // ---------------------------------------------------------------------

  function render() {
    $("saved-revision").textContent = "r" + (state.savedRevision ?? "?");
    $("base-revision").textContent = "r" + (state.baseRevision ?? "?");
    $("draft-count").textContent = String(state.draft.length);
    // 提交按钮只在"没有草稿"或"正在提交"时禁用；试算进行中仍可点，
    // 点击会在 settle() 里等待试算落地，不会被静默丢弃。
    $("commit").disabled = state.committing || state.draft.length === 0;
    $("discard").disabled = state.committing || state.draft.length === 0;

    renderChains();
    renderSelects();
    renderDraft();
    renderConflicts();
    renderCommits();
  }

  function renderChains() {
    const host = $("chains");
    host.textContent = "";
    const analysis = state.analysis;
    if (!analysis) return;

    if (!analysis.chains.length) {
      host.appendChild(el("p", { class: "muted", text: "还没有散叶。先在左侧录入。" }));
      return;
    }

    analysis.chains.forEach((chain) => {
      const headBits = [];
      if (chain.has_code_basis && chain.code_consistent && chain.code_range) {
        headBits.push(`叶码 ${chain.code_range[0]}–${chain.code_range[1]}`);
        headBits.push(chain.leaves.some((l) => l.direct_code !== null) ? "原叶码顺推" : "推断");
      } else if (chain.has_code_basis) {
        headBits.push("原叶码矛盾");
      } else {
        headBits.push("仅先后（无原叶码依据）");
      }

      const card = el("article", { class: "chain" }, [
        el("header", { class: "chain-head" }, [
          el("span", { class: "chain-title", text: `叶串 ${chain.index}` }),
          el("span", {
            class: "chain-meta" + (chain.anchored ? "" : " warn"),
            text: headBits.join(" · "),
          }),
        ]),
      ]);

      const row = el("div", { class: "leaf-row" });
      chain.leaves.forEach((leaf, index) => {
        if (index > 0) {
          const seam = { prev: chain.leaves[index - 1].id, next: leaf.id };
          row.appendChild(el("div", { class: "seam" }, [
            el("span", { class: "seam-arrow", text: "→" }),
            el("button", {
              class: "seam-cut", type: "button", title: "拆开这道缝",
              onclick: () => cutSeam(seam.prev, seam.next),
              text: "拆",
            }),
          ]));
        }
        row.appendChild(renderLeaf(leaf));
      });
      card.appendChild(row);
      host.appendChild(card);
    });
  }

  function renderLeaf(leaf) {
    const isEditing = state.editingLeaf === leaf.id;
    const codeText = leaf.display_code === null || leaf.display_code === undefined
      ? (leaf.direct_code || "—")
      : String(leaf.display_code);
    const codeClass = "leaf-code" +
      (leaf.display_code === null ? " unknown" : "") +
      (leaf.direct_code !== null && leaf.direct_code !== leaf.display_code ? " inferred" : "");

    const actions = el("div", { class: "leaf-actions" }, [
      el("button", {
        type: "button", class: "mini", title: "改叶码/标识",
        onclick: () => { state.editingLeaf = isEditing ? null : leaf.id; render(); },
        text: isEditing ? "收起" : "改",
      }),
      el("button", {
        type: "button", class: "mini danger", title: "从册中移除（需先拆缝）",
        onclick: () => removeLeaf(leaf.id),
        text: "删",
      }),
    ]);

    const node = el("div", {
      class: "leaf" + (leaf.direct_code !== null ? " anchored" : ""),
      "data-leaf": leaf.id,
    }, [
      el("div", { class: codeClass, text: codeText, title: "原叶码" }),
      el("div", { class: "leaf-label", text: leaf.label }),
      actions,
    ]);

    if (isEditing) {
      const labelInput = el("input", { value: leaf.label, maxlength: "60" });
      const codeInput = el("input", {
        value: leaf.direct_code === null ? "" : String(leaf.direct_code),
        inputmode: "numeric",
        placeholder: "原叶码（可空）",
      });
      node.classList.add("editing");
      node.appendChild(el("div", { class: "leaf-editor" }, [
        el("label", { class: "small" }, ["标识", labelInput]),
        el("label", { class: "small" }, ["原叶码", codeInput]),
        el("button", {
          type: "button", class: "mini", text: "保存到草稿",
          onclick: () => editLeaf(leaf, labelInput.value, codeInput.value),
        }),
      ]));
    }
    return node;
  }

  function renderSelects() {
    const leaves = (state.previewState && state.previewState.leaves) ||
                   (state.serverState && state.serverState.leaves) || [];
    const order = state.analysis ? state.analysis.leaf_order : leaves.map((l) => l.id);
    const byId = new Map(leaves.map((l) => [l.id, l]));
    const options = [];
    order.forEach((id) => {
      const leaf = byId.get(id);
      if (!leaf) return;
      const code = leaf.code === null || leaf.code === undefined ? "无码" : `${leaf.code}`;
      options.push({ value: id, text: `[${code}] ${leaf.label}` });
    });

    ["seam-prev", "seam-next"].forEach((selectId) => {
      const select = $(selectId);
      const previous = select.value;
      select.textContent = "";
      options.forEach((option) => {
        select.appendChild(el("option", { value: option.value, text: option.text }));
      });
      if (previous && options.some((o) => o.value === previous)) select.value = previous;
    });
  }

  function renderDraft() {
    const list = $("draft-list");
    list.textContent = "";
    if (!state.draft.length) {
      list.appendChild(el("li", { class: "muted", text: "尚无改动。" }));
      return;
    }
    state.draft.forEach((op, index) => {
      list.appendChild(el("li", {}, [
        el("span", { class: "draft-text", text: `${index + 1}. ${describeOp(op)}` }),
        el("button", {
          type: "button", class: "mini ghost", text: "撤回",
          onclick: () => { state.draft.splice(index, 1); refresh(); },
        }),
      ]));
    });
  }

  function renderConflicts() {
    const host = $("conflict-list");
    host.textContent = "";
    if (state.conflicts.length) {
      // 有被退回的改动时，明确标出这一块只是草稿、尚未保存。
      host.appendChild(el("li", { class: "conflict-note small" }, [
        "以下问题导致上一笔整笔退回；下方叶串为已保存的册序。",
      ]));
    }
    (state.conflicts || []).forEach((conflict) => {
      host.appendChild(el("li", { class: "conflict" }, [
        el("span", { class: "conflict-type", text: conflict.type }),
        el("span", { text: conflict.message }),
      ]));
    });
  }

  function renderCommits() {
    const host = $("commits");
    host.textContent = "";
    (state.commits || []).forEach((commit) => {
      host.appendChild(el("li", {}, [
        el("span", { class: "mono", text: `r${commit.revision}` }),
        el("span", { class: "commit-summary", text: commit.summary }),
        el("span", { class: "muted small mono", text: commit.created_at }),
        commit.merged ? el("span", { class: "tag", text: "已并入" }) : null,
      ]));
    });
  }

  // ---------------------------------------------------------------------
  // 数据流
  // ---------------------------------------------------------------------

  async function loadInitial() {
    const { status, body } = await api(`/api/volumes/${volumeId}`);
    if (status !== 200 || !body) {
      setStatus("无法读取这一卷。", "error");
      return;
    }
    state.savedRevision = body.revision;
    state.baseRevision = body.revision;
    state.serverState = body.state;
    state.previewState = body.state;
    state.analysis = body.analysis;
    state.savedAnalysis = body.analysis;
    state.commits = body.commits;
    state.draft = [];
    state.conflicts = [];
    render();
  }

  /** 把草稿交给服务端做一次"不落库"的试算，页面显示的结果就是提交会得到的结果。
   *  试算进行中草稿又变了，不丢弃这次请求，而是在其返回后按最新草稿再跑一次。 */
  async function refresh() {
    if (state.busy) {
      state.refreshQueued = true;
      return state.refreshing;
    }
    state.busy = true;
    render();
    state.refreshing = (async () => {
      try {
        const { status, body } = await api(`/api/volumes/${volumeId}/preview`, {
          method: "POST",
          body: JSON.stringify({ base_revision: state.baseRevision, ops: state.draft }),
        });
        if (status === 200 && body) {
          state.savedRevision = body.revision;
          state.previewState = body.state;
          state.analysis = body.analysis;
          state.savedAnalysis = body.saved_analysis;
          state.conflicts = body.conflicts || [];
          if (body.merged) {
            setStatus("另一窗口已有新改动，本笔会在其基础上并入。", "notice");
          }
        } else if (body && body.error === "conflict") {
          state.conflicts = body.conflicts || [];
        } else {
          setStatus("试算失败。", "error");
        }
      } finally {
        state.busy = false;
        const again = state.refreshQueued;
        state.refreshQueued = false;
        render();
        if (again) await refresh();
      }
    })();
    return state.refreshing;
  }

  /** 等到所有排队中的试算都落地，拿到与当前草稿一致的服务端结果。 */
  async function settle() {
    let guard = 0;
    while ((state.busy || state.refreshQueued) && guard < 50) {
      guard += 1;
      if (state.refreshing) await state.refreshing.catch(() => {});
    }
  }

  async function reloadFromServer() {
    if (state.draft.length && !confirm("取最新册序会丢弃本窗口未提交的草稿，继续？")) return;
    await loadInitial();
    setStatus("已取回最新册序。", "notice");
  }

  // ---------------------------------------------------------------------
  // 编辑动作
  // ---------------------------------------------------------------------

  function removeLeaf(leafId) {
    const used = effectiveSeams().some(
      (s) => s.prev === leafId || s.next === leafId
    );
    if (used) {
      setStatus("该散叶仍在接缝中，请先拆缝再移除。", "error");
      return;
    }
    state.draft.push({ op: "remove_leaf", id: leafId });
    refresh();
  }

  function editLeaf(leaf, label, codeText) {
    const trimmed = label.trim();
    if (!trimmed) {
      setStatus("散叶标识不能为空。", "error");
      return;
    }
    const op = { op: "update_leaf", id: leaf.id };
    if (trimmed !== leaf.label) op.label = trimmed;
    const normalized = codeText.trim();
    let code = null;
    if (normalized !== "") {
      if (!/^\d+$/.test(normalized) || Number(normalized) < 1) {
        setStatus("原叶码须为正整数。", "error");
        return;
      }
      code = Number(normalized);
    }
    if (code !== leaf.direct_code) op.code = code;
    if (!("label" in op) && !("code" in op)) {
      state.editingLeaf = null;
      render();
      return;
    }
    state.editingLeaf = null;
    state.draft.push(op);
    refresh();
  }

  function makeLeafId() {
    // 稳定 id：多次试算/重试都指向同一叶，缝接草稿才不会在刷新后失效。
    const bytes = new Uint8Array(6);
    if (window.crypto && window.crypto.getRandomValues) {
      window.crypto.getRandomValues(bytes);
    } else {
      for (let i = 0; i < bytes.length; i += 1) bytes[i] = Math.floor(Math.random() * 256);
    }
    return "lf_" + Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  }

  async function addLeaf(event) {
    event.preventDefault();
    const labelInput = $("new-label");
    const codeInput = $("new-code");
    const errorNode = $("add-leaf-error");
    errorNode.hidden = true;
    const label = labelInput.value.trim();
    if (!label) { errorNode.textContent = "请填写散叶标识。"; errorNode.hidden = false; return; }
    const raw = codeInput.value.trim();
    let code = null;
    if (raw !== "") {
      if (!/^\d+$/.test(raw) || Number(raw) < 1) {
        errorNode.textContent = "原叶码须为正整数。"; errorNode.hidden = false; return;
      }
      code = Number(raw);
    }
    state.draft.push({ op: "add_leaf", id: makeLeafId(), label: label, code: code });
    labelInput.value = "";
    codeInput.value = "";
    labelInput.focus();
    await refresh();
  }

  function addSeam(event) {
    event.preventDefault();
    const prev = $("seam-prev").value;
    const next = $("seam-next").value;
    if (!prev || !next) { setStatus("请先录入散叶。", "error"); return; }
    if (prev === next) { setStatus("前后叶不能是同一叶。", "error"); return; }
    const existing = effectiveSeams().some(
      (s) => s.prev === prev && s.next === next
    );
    if (existing) { setStatus("这两叶已经相接，无需重复补缝。", "notice"); return; }
    if (state.draft.some((op) => op.op === "add_seam" && op.prev === prev && op.next === next)) {
      setStatus("这处补缝已在草稿里。", "notice");
      return;
    }
    state.draft.push({ op: "add_seam", prev: prev, next: next });
    refresh();
  }

  function cutSeam(prev, next) {
    const index = state.draft.findIndex(
      (op) => op.op === "add_seam" && op.prev === prev && op.next === next
    );
    if (index >= 0) {
      state.draft.splice(index, 1);
      refresh();
      return;
    }
    if (state.draft.some((op) => op.op === "remove_seam" && op.prev === prev && op.next === next)) {
      setStatus("这处拆缝已在草稿里。", "notice");
      return;
    }
    state.draft.push({ op: "remove_seam", prev: prev, next: next });
    refresh();
  }

  function swapSeamEnds() {
    const prev = $("seam-prev");
    const next = $("seam-next");
    const tmp = prev.value;
    prev.value = next.value;
    next.value = tmp;
  }

  function discardDraft() {
    if (!state.draft.length) return;
    if (!confirm("清空本窗口所有未提交改动？")) return;
    state.draft = [];
    state.conflicts = [];
    setStatus("草稿已清空。", "notice");
    refresh();
  }

  async function commitDraft() {
    if (!state.draft.length) return;
    if (state.committing) return;
    state.committing = true;
    // 试算可能还在路上：先等它落地，避免拿半途状态提交、也避免点击被静默丢掉。
    await settle();
    if (!state.draft.length) {
      state.committing = false;
      return;
    }
    setStatus("提交中…", "notice");
    render();
    try {
      const ops = state.draft.slice();
      const { status, body } = await api(`/api/volumes/${volumeId}/commit`, {
        method: "POST",
        body: JSON.stringify({ base_revision: state.baseRevision, ops }),
      });
      if (status === 200 && body && body.ok) {
        state.savedRevision = body.revision;
        state.baseRevision = body.revision;
        state.serverState = body.state;
        state.previewState = body.state;
        state.analysis = body.analysis;
        state.savedAnalysis = body.analysis;
        state.commits = body.commits;
        // 只清掉本笔已提交的那几条；等待期间若又加了新草稿，要保留。
        state.draft = state.draft.filter((op) => !ops.includes(op));
        state.conflicts = [];
        setStatus(
          `已保存为 r${body.revision}` + (body.merged ? "，并与另一窗口的改动并存。" : "。"),
          "success"
        );
      } else if (status === 409 && body) {
        // 整笔退回：页面展示"已保存的册序"，不展示被拒的草稿预览；
        // 草稿保留，改动它时再重新试算。
        state.savedRevision = body.revision;
        state.baseRevision = body.revision;
        state.serverState = body.state;
        state.previewState = body.state;
        state.analysis = body.analysis;
        state.savedAnalysis = body.analysis;
        state.commits = body.commits || [];
        state.conflicts = body.conflicts || [];
        setStatus(
          (body.message || "本笔改动整笔退回。") + " 下列为已保存的册序，草稿仍保留。",
          "error"
        );
      } else {
        setStatus((body && body.message) || "提交失败。", "error");
      }
    } catch (error) {
      setStatus("网络异常，提交未确认。请先点「取最新册序」核对后再重试。", "error");
    } finally {
      state.committing = false;
      render();
      if (state.refreshQueued) refresh();
    }
  }

  // ---------------------------------------------------------------------
  // 绑定
  // ---------------------------------------------------------------------

  $("add-leaf-form").addEventListener("submit", addLeaf);
  $("seam-form").addEventListener("submit", addSeam);
  $("seam-swap").addEventListener("click", swapSeamEnds);
  $("commit").addEventListener("click", commitDraft);
  $("discard").addEventListener("click", discardDraft);
  $("reload").addEventListener("click", reloadFromServer);

  loadInitial();
})();
