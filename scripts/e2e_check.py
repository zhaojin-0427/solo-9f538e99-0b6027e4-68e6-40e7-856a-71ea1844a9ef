"""对真实运行中的服务做端到端核对。

用法：python3 scripts/e2e_check.py [base_url]
只用标准库；不依赖 Flask 测试客户端，验证的是 HTTP 行为。
"""

from __future__ import annotations

import json
import sys
import threading
import urllib.error
import urllib.request

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")
FAILS: list[str] = []


def call(method: str, path: str, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        BASE + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"null")


def check(name: str, condition: bool, detail: str = ""):
    mark = "PASS" if condition else "FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail else ""))
    if not condition:
        FAILS.append(name)


def types(body) -> set[str]:
    return {c["type"] for c in (body or {}).get("conflicts", [])}


def revision_of(volume_id: int) -> int:
    _, body = call("GET", f"/api/volumes/{volume_id}")
    return body["revision"]


def preview(volume_id: int, base: int, ops):
    return call(
        "POST",
        f"/api/volumes/{volume_id}/preview",
        {"base_revision": base, "ops": ops},
    )


def commit(volume_id: int, base: int, ops):
    return call(
        "POST",
        f"/api/volumes/{volume_id}/commit",
        {"base_revision": base, "ops": ops},
    )


def main() -> int:
    leaves = [
        {"id": "a", "label": "甲", "code": 5},
        {"id": "b", "label": "乙", "code": None},
        {"id": "c", "label": "丙", "code": None},
        {"id": "d", "label": "丁", "code": 8},
        {"id": "e", "label": "戊", "code": None},
        {"id": "f", "label": "己", "code": None},
        {"id": "g", "label": "庚", "code": None},
    ]
    status, volume = call(
        "POST",
        "/api/volumes",
        {"name": "e2e·文选卷三", "state": {"leaves": leaves, "seams": []}},
    )
    if status != 201 and status != 200:
        print("建卷失败：", status, volume)
        return 1
    vid = volume["id"]
    base = volume["revision"]
    print(f"卷 id={vid} 基线 r{base}，{len(leaves)} 叶")

    # 1. 基础缝合：甲→乙→丙→丁，叶码 5/6/7/8
    status, body = commit(
        vid,
        base,
        [
            {"op": "add_seam", "prev": "a", "next": "b"},
            {"op": "add_seam", "prev": "b", "next": "c"},
            {"op": "add_seam", "prev": "c", "next": "d"},
        ],
    )
    check("基础缝合提交成功", status == 200, f"HTTP {status}")
    chain = body["analysis"]["chains"][0] if status == 200 else None
    if chain:
        codes = [leaf["display_code"] for leaf in chain["leaves"]]
        check("沿单一原叶码顺推倒推得 5/6/7/8", codes == [5, 6, 7, 8], str(codes))
        check("叶串标记为有叶码依据", chain["has_code_basis"] is True)
    rev1 = revision_of(vid)

    # 2. 无原叶码依据的叶串只显示先后
    _, body = call("GET", f"/api/volumes/{vid}")
    solo = [c for c in body["analysis"]["chains"] if c["leaf_ids"] == ["e"]]
    check(
        "无码单叶串只显示先后、不显示叶码",
        bool(solo) and solo[0]["order_only"] and solo[0]["leaves"][0]["display_code"] is None,
    )

    # 3. 试换接：拆乙→丙，看两段是否各自成串
    status, body = preview(
        vid, rev1, [{"op": "remove_seam", "prev": "b", "next": "c"}]
    )
    check("拆缝试算成功", status == 200 and body["ok"] is True)
    segs = {tuple(c["leaf_ids"]) for c in body["analysis"]["chains"]}
    check("拆缝后分为甲/乙 与 丙/丁 两串", ("a", "b") in segs and ("c", "d") in segs, str(segs))
    check("试算未落库", revision_of(vid) == rev1)

    # 4. 非法换接：甲→丙 造成分叉，整笔应退回
    status, body = preview(
        vid, rev1, [{"op": "add_seam", "prev": "a", "next": "c"}]
    )
    check("分叉换接被判分叉", "branch" in types(body), str(types(body)))
    status, body = commit(vid, rev1, [{"op": "add_seam", "prev": "a", "next": "c"}])
    check("分叉提交整笔退回 (409)", status == 409)
    check("退回后册序与版本不变", revision_of(vid) == rev1)

    # 5. 非法换接：把丁改为 11，与甲→乙→丙→丁顺推出的 8 矛盾（不制造分叉）
    status, body = commit(
        vid, rev1, [{"op": "update_leaf", "id": "d", "code": 11}]
    )
    check(
        "原叶码矛盾被判出",
        status == 409 and "code_conflict" in types(body),
        str(types(body)),
    )
    _, latest = call("GET", f"/api/volumes/{vid}")
    check(
        "原叶码矛盾退回后丁仍记 8、接缝仍在",
        {l["id"]: l["code"] for l in latest["state"]["leaves"]}.get("d") == 8
        and {"prev": "c", "next": "d"} in latest["state"]["seams"],
    )

    # 6. 环路：丁→甲
    status, body = commit(vid, rev1, [{"op": "add_seam", "prev": "d", "next": "a"}])
    check("成环换接被判环路", status == 409 and "cycle" in types(body), str(types(body)))

    # 7. 合法的试换接：拆乙→丙后再按原样缝回，同一笔提交
    status, body = preview(
        vid,
        rev1,
        [
            {"op": "remove_seam", "prev": "b", "next": "c"},
            {"op": "add_seam", "prev": "b", "next": "c"},
        ],
    )
    check("拆后缝回在同一笔中试算通过", status == 200 and body["ok"] is True)

    # 8. 两个窗口同时提交会占同一叶码的改动
    base = revision_of(vid)
    results: dict[str, tuple[int, dict]] = {}
    barrier = threading.Barrier(2)

    def window(name: str, leaf_id: str):
        barrier.wait()
        results[name] = commit(vid, base, [{"op": "update_leaf", "id": leaf_id, "code": 9}])

    threads = [
        threading.Thread(target=window, args=("窗口1", "e")),
        threading.Thread(target=window, args=("窗口2", "f")),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    statuses = sorted(status for status, _ in results.values())
    check("并发同叶码：恰好一笔成功、一笔 409", statuses == [200, 409], str(statuses))
    loser = next(
        (body for status, body in results.values() if status == 409), None
    )
    check(
        "冲突说明为撞号 (code_collision)",
        loser is not None and "code_collision" in types(loser),
        str(types(loser)),
    )
    check(
        "冲突响应带已保存的册序（含胜方那一笔）",
        loser is not None
        and loser["revision"] == base + 1
        and loser["analysis"]["ok"] is True
        and sum(1 for l in loser["state"]["leaves"] if l["code"] == 9) == 1,
    )
    _, saved = call("GET", f"/api/volumes/{vid}")
    codes = {leaf["id"]: leaf["code"] for leaf in saved["state"]["leaves"]}
    check("落库后叶码 9 只被一叶占用", list(codes.values()).count(9) == 1, str(codes))
    check("落库版本只前进一格", saved["revision"] == base + 1, f"r{saved['revision']}")
    check("已保存的册序仍通过全册校验", saved["analysis"]["ok"] is True)

    # 9. 两窗口可并存的改动：一处拆缝 + 一处改叶码（不同叶），后者应并入
    base = saved["revision"]
    st1, b1 = commit(vid, base, [{"op": "update_leaf", "id": "e", "code": 10}])
    check("窗口1 改戊叶码成功", st1 == 200)
    extra_leaf = next(l["id"] for l in b1["state"]["leaves"] if l["label"] == "庚")
    st2, b2 = commit(
        vid,
        base,
        [{"op": "update_leaf", "id": extra_leaf, "label": "庚（重题）"}],
    )
    check("窗口2 用旧基线提交，应并入而非覆盖", st2 == 200 and b2["merged"] is True, f"HTTP {st2}")
    merged_codes = {l["id"]: l["code"] for l in b2["state"]["leaves"]}
    labels = {l["label"] for l in b2["state"]["leaves"]}
    check("并入后窗口1 的叶码保留", merged_codes.get("e") == 10, str(merged_codes))
    check("并入后窗口2 的重题生效", "庚（重题）" in labels)

    # 10. 提交记录与页面
    _, final = call("GET", f"/api/volumes/{vid}")
    check("提交记录包含 '已并入' 的提交", any(c["merged"] for c in final["commits"]))
    check("每笔提交都有摘要", all(c["summary"] for c in final["commits"]))
    page = urllib.request.urlopen(f"{BASE}/volumes/{vid}", timeout=10)
    html = page.read().decode()
    check("工作台页面可访问且含关键区域", all(k in html for k in ["录入散叶", "叶串", "待提交改动"]))

    print()
    if FAILS:
        print(f"失败 {len(FAILS)} 项：" + "、".join(FAILS))
        return 1
    print("全部端到端核对通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
