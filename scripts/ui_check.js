/**
 * 界面实测：用 jsdom 加载真实页面、执行真实前端脚本、请求真实服务。
 * 两个独立 jsdom 窗口 = 两个浏览器窗口（各自独立的草稿与基线）。
 *
 * 依赖：npm i jsdom（可设 JSDOM_PATH 指向安装目录）
 * 用法：node scripts/ui_check.js [base_url]
 */

const path = require("path");

function loadJsdom() {
  const candidates = [
    process.env.JSDOM_PATH,
    "jsdom",
    "/tmp/pwtest/node_modules/jsdom",
  ].filter(Boolean);
  for (const candidate of candidates) {
    try {
      return require(candidate);
    } catch (e) {
      /* try next */
    }
  }
  console.error("未找到 jsdom。请先 `npm install jsdom` 或设置 JSDOM_PATH。");
  process.exit(2);
}

const { JSDOM, ResourceLoader, VirtualConsole } = loadJsdom();

const BASE = (process.argv[2] || "http://127.0.0.1:8000").replace(/\/$/, "");
const fails = [];

function check(name, ok, detail = "") {
  console.log(`[${ok ? "PASS" : "FAIL"}] ${name}${detail ? " — " + detail : ""}`);
  if (!ok) fails.push(name);
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function waitFor(win, predicate, label, timeout = 8000) {
  const start = Date.now();
  while (Date.now() - start < timeout) {
    try {
      if (predicate(win.document, win)) return true;
    } catch (e) {
      /* DOM may be mid-render */
    }
    await sleep(40);
  }
  throw new Error("等待超时：" + label);
}

async function openWindow(volumeId, errors) {
  const url = `${BASE}/volumes/${volumeId}`;
  const html = await (await fetch(url)).text();

  class LocalLoader extends ResourceLoader {
    fetch(resourceUrl, options) {
      // 只取同源脚本，样式与字体跳过
      if (resourceUrl.includes("/static/") && resourceUrl.endsWith(".js")) {
        return super.fetch(resourceUrl, options);
      }
      return Promise.resolve(Buffer.from(""));
    }
  }

  const virtualConsole = new VirtualConsole();
  virtualConsole.on("jsdomError", (err) => {
    if (!/Could not parse CSS|Not implemented/.test(err.message)) {
      errors.push(err.message);
    }
  });

  const dom = new JSDOM(html, {
    url,
    runScripts: "dangerously",
    resources: new LocalLoader(),
    pretendToBeVisual: true,
    virtualConsole,
    beforeParse(window) {
      window.fetch = (input, init) => {
        const target = typeof input === "string" ? new URL(input, BASE).toString() : input;
        return fetch(target, init);
      };
      window.confirm = () => true;
      window.scrollTo = () => {};
    },
  });
  await waitFor(dom.window, (doc) => doc.querySelectorAll(".leaf").length > 0, "页面加载");
  return dom.window;
}

const q = (win, sel) => win.document.querySelector(sel);
const qa = (win, sel) => Array.from(win.document.querySelectorAll(sel));

function submitForm(win, form) {
  form.dispatchEvent(new win.Event("submit", { bubbles: true, cancelable: true }));
}

async function addLeaf(win, label, code) {
  q(win, "#new-label").value = label;
  q(win, "#new-code").value = code === null ? "" : String(code);
  const before = qa(win, ".leaf").length;
  submitForm(win, q(win, "#add-leaf-form"));
  await waitFor(win, (doc) => doc.querySelectorAll(".leaf").length > before, `录入 ${label}`);
}

function leafByLabel(win, label) {
  return qa(win, ".leaf").find(
    (el) => el.querySelector(".leaf-label") && el.querySelector(".leaf-label").textContent === label
  );
}

async function setLeafCode(win, label, code) {
  const leaf = leafByLabel(win, label);
  leaf.querySelector(".leaf-actions button").click();
  await waitFor(win, (doc) => doc.querySelector(".leaf.editing"), `打开 ${label} 编辑`);
  const editor = q(win, ".leaf.editing .leaf-editor");
  editor.querySelectorAll("input")[1].value = String(code);
  const draftBefore = Number(q(win, "#draft-count").textContent);
  editor.querySelector("button").click();
  await waitFor(
    win,
    () => Number(q(win, "#draft-count").textContent) > draftBefore || !q(win, ".leaf.editing"),
    `保存 ${label} 叶码`
  );
}

async function addSeam(win, prevLabel, nextLabel) {
  const prevSelect = q(win, "#seam-prev");
  const nextSelect = q(win, "#seam-next");
  const pick = (select, label) => {
    const option = Array.from(select.options).find((o) => o.textContent.includes(label));
    if (!option) throw new Error(`找不到散叶 ${label}`);
    return option.value;
  };
  prevSelect.value = pick(prevSelect, prevLabel);
  nextSelect.value = pick(nextSelect, nextLabel);
  const draftBefore = Number(q(win, "#draft-count").textContent);
  submitForm(win, q(win, "#seam-form"));
  await waitFor(
    win,
    () => Number(q(win, "#draft-count").textContent) !== draftBefore,
    `补缝 ${prevLabel}→${nextLabel}`
  );
}

async function cutSeamAt(win, index) {
  const draftBefore = Number(q(win, "#draft-count").textContent);
  qa(win, ".seam-cut")[index].click();
  await waitFor(win, () => Number(q(win, "#draft-count").textContent) > draftBefore, "拆缝");
}

async function clickCommit(win) {
  q(win, "#commit").click();
  await waitFor(
    win,
    () => {
      const t = q(win, "#commit-status").textContent;
      return t.includes("已保存") || t.includes("退回") || t.includes("失败");
    },
    "提交返回"
  );
  return q(win, "#commit-status").textContent;
}

async function createVolume(request) {
  const resp = await request("POST", "/api/volumes", {
    name: "界面实测卷",
    state: {
      leaves: [
        { id: "a", label: "甲", code: 5 },
        { id: "b", label: "乙", code: null },
        { id: "c", label: "丙", code: null },
        { id: "d", label: "丁", code: 8 },
        { id: "e", label: "戊", code: null },
      ],
      seams: [],
    },
  });
  return resp;
}

async function main() {
  const errors = [];
  const request = async (method, urlPath, body) => {
    const resp = await fetch(BASE + urlPath, {
      method,
      headers: { "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    return resp.json();
  };

  const volume = await createVolume(request);
  const volId = volume.id;

  const winA = await openWindow(volId, errors);
  const winB = await openWindow(volId, errors);

  // 1. 初始显示
  check("工作台渲染 5 叶", qa(winA, ".leaf").length === 5, String(qa(winA, ".leaf").length));
  const initialCodes = qa(winA, ".leaf-code").map((n) => n.textContent);
  check("原叶码 5、8 可见", initialCodes.includes("5") && initialCodes.includes("8"), JSON.stringify(initialCodes));
  check("无码叶显示 —", initialCodes.includes("—"), JSON.stringify(initialCodes));

  // 2. 界面录入无码散叶
  await addLeaf(winA, "己", null);
  check("录入散叶后页面即时 +1", qa(winA, ".leaf").length === 6);
  check("草稿计数为 1", q(winA, "#draft-count").textContent.trim() === "1");

  // 3. 界面缝接 甲→乙→丙→丁
  await addSeam(winA, "甲", "乙");
  await addSeam(winA, "乙", "丙");
  await addSeam(winA, "丙", "丁");
  check("草稿累计 4 条", q(winA, "#draft-count").textContent.trim() === "4", q(winA, "#draft-count").textContent);

  // 预览由服务端异步返回，等到叶码推断真正渲染出来再断言
  await waitFor(
    winA,
    (doc) => [...doc.querySelectorAll(".chain-meta")].some((n) => n.textContent.includes("5–8")),
    "叶码顺推渲染"
  );
  const metas = qa(winA, ".chain-meta").map((n) => n.textContent);
  check("有依据叶串显示叶码 5–8", metas.some((t) => t.includes("5–8")), JSON.stringify(metas));
  const anchored = qa(winA, ".chain").find((c) => c.textContent.includes("5–8"));
  const codes = Array.from(anchored.querySelectorAll(".leaf-code")).map((n) => n.textContent);
  check("沿原叶码顺推得 5/6/7/8", JSON.stringify(codes) === JSON.stringify(["5", "6", "7", "8"]), JSON.stringify(codes));

  // 4. 提交整笔
  const statusA1 = await clickCommit(winA);
  check("A 提交成功并显示新版本", statusA1.includes("已保存为 r2"), statusA1);
  check("提交后草稿清空", q(winA, "#draft-count").textContent.trim() === "0");

  // 5. B 重新载入（独立窗口），看到已保存册序
  const winB2 = await openWindow(volId, errors);
  check("B 看到已保存的叶串数", qa(winB2, ".chain").length === 3, String(qa(winB2, ".chain").length));

  // 6. 拆错缝与补新缝同笔提交
  await cutSeamAt(winB2, 1);
  check("拆缝进入草稿", q(winB2, "#draft-count").textContent.trim() === "1");
  await addSeam(winB2, "乙", "丙");
  check("拆后再补同缝，草稿两条", q(winB2, "#draft-count").textContent.trim() === "2");
  const statusB1 = await clickCommit(winB2);
  check("拆补同笔提交成功", statusB1.includes("已保存为 r3"), statusB1);
  const saved2 = await request("GET", `/api/volumes/${volId}`);
  check(
    "册序仍是 甲→乙→丙→丁→（己）",
    JSON.stringify(saved2.state.seams.map((s) => s.prev + ">" + s.next).sort()) === JSON.stringify(["a>b", "b>c", "c>d"]),
    JSON.stringify(saved2.state.seams)
  );

  // 7. 两窗口同时提交会占同一叶码的改动
  const winA2 = await openWindow(volId, errors);
  const winB3 = await openWindow(volId, errors);
  const baseRevision = (await request("GET", `/api/volumes/${volId}`)).revision;
  await setLeafCode(winA2, "己", 12);
  await setLeafCode(winB3, "戊", 12);
  check("两窗口草稿各 1 条", q(winA2, "#draft-count").textContent.trim() === "1" && q(winB3, "#draft-count").textContent.trim() === "1");

  const [statusA2, statusB2] = await Promise.all([clickCommit(winA2), clickCommit(winB3)]);
  const successes = [statusA2, statusB2].filter((t) => /^已保存为 r\d+/.test(t)).length;
  const conflicts = [statusA2, statusB2].filter((t) => t.includes("整笔退回")).length;
  check("并发同叶码：恰好一笔成功、一笔退回", successes === 1 && conflicts === 1, JSON.stringify([statusA2, statusB2]));

  const loserWin = conflicts === 1 ? (statusA2.includes("整笔退回") ? winA2 : winB3) : winA2;
  const conflictTexts = qa(loserWin, ".conflict").map((n) => n.textContent);
  check("退回原因写明撞号", conflictTexts.some((t) => t.includes("撞号")), JSON.stringify(conflictTexts));
  check("退回窗口保留草稿", q(loserWin, "#draft-count").textContent.trim() === "1", q(loserWin, "#draft-count").textContent);

  const afterRace = await request("GET", `/api/volumes/${volId}`);
  const raceCodes = afterRace.state.leaves.map((l) => l.code);
  check("落库后叶码 12 只占一叶", raceCodes.filter((c) => c === 12).length === 1, JSON.stringify(raceCodes));
  check("落库版本只前进一格", afterRace.revision === baseRevision + 1, `r${afterRace.revision}`);
  check("已保存册序通过校验", afterRace.analysis.ok === true);

  const loserCodes = qa(loserWin, ".leaf-code").map((n) => n.textContent);
  check(
    "退回窗口展示的是已保存册序（12 只出现一次）",
    loserCodes.filter((c) => c === "12").length === 1,
    JSON.stringify(loserCodes)
  );

  // 8. 两窗口改动可并存：A 重题己，B 改戊叶码，B 用旧基线提交
  const winA3 = await openWindow(volId, errors);
  const winB4 = await openWindow(volId, errors);
  const revBeforeCoexist = (await request("GET", `/api/volumes/${volId}`)).revision;
  await setLeafCode(winA3, "戊", 20);
  const statusA3 = await clickCommit(winA3);
  check("A 改戊为 20 成功", statusA3.includes("已保存"), statusA3);

  // B 仍以旧基线提交改己（不同叶）→ 应并入
  const bDraftBefore = q(winB4, "#draft-count").textContent.trim();
  await addLeaf(winB4, "庚", null);
  check("B 草稿新增一叶", q(winB4, "#draft-count").textContent.trim() === "1", bDraftBefore);
  const statusB4 = await clickCommit(winB4);
  check("B 用旧基线提交被并入而非覆盖", statusB4.includes("已保存") && statusB4.includes("并存"), statusB4);

  const final = await request("GET", `/api/volumes/${volId}`);
  const finalCodes = final.state.leaves.map((l) => l.code);
  const labels = final.state.leaves.map((l) => l.label);
  check("A 的戊=20 保留", finalCodes.includes(20), JSON.stringify(finalCodes));
  check("B 的新叶庚保留", labels.includes("庚"), JSON.stringify(labels));
  check("最终版本 r" + (revBeforeCoexist + 2), final.revision === revBeforeCoexist + 2, `r${final.revision}`);
  check("最终册序通过校验", final.analysis.ok === true, JSON.stringify(final.analysis.violations));

  check("无前端脚本错误", errors.length === 0, JSON.stringify(errors.slice(0, 5)));

  winA.close();
  winB.close();
  winB2.close();
  winA2.close();
  winB3.close();
  winA3.close();
  winB4.close();

  console.log("");
  if (fails.length) {
    console.log(`失败 ${fails.length} 项：` + fails.join("、"));
    process.exit(1);
  }
  console.log("界面实测全部通过");
}

main().catch((err) => {
  console.error("界面实测异常：", err);
  process.exit(1);
});
