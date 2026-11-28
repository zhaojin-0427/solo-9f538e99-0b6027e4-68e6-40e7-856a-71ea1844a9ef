"""补配影印的端到端核对（对真实运行中的服务）。

覆盖：
  1. 卷上设末叶码与总预算，按区间展示缺叶（含推定叶码扣除）；
  2. 每批最多 18 份报价，逐份写明馆名、起止叶码、整段价；
  3. 重叠报价只算一次、补叶数相同取总价最低；
  4. 确认整套记单；重复确认只返回原单；
  5. 册序先改、申请后确认：可补区间变了就整笔退回并要求重算；
  6. 余额不足时退回，已发申请照旧；重启后仍可查。

用法：python3 scripts/copies_check.py [base_url] [db_path]
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")
DB_PATH = sys.argv[2] if len(sys.argv) > 2 else ""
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
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"null")


def check(name: str, condition: bool, detail: str = ""):
    print(f"[{'PASS' if condition else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not condition:
        FAILS.append(name)


def q(institution, start, end, price):
    return {"institution": institution, "start": start, "end": end, "price": price}


def ranges(pairs):
    return "、".join(f"{a}–{b}" for a, b in pairs)


def main() -> int:
    # 甲(1) 与 乙(12) 有码；丙→丁(5) 接成串，丙被推定为 4。
    state = {
        "leaves": [
            {"id": "a", "label": "甲", "code": 1},
            {"id": "b", "label": "乙", "code": 12},
            {"id": "c", "label": "丙"},
            {"id": "d", "label": "丁", "code": 5},
        ],
        "seams": [],
    }
    status, volume = call("POST", "/api/volumes", {"name": "补配核对卷", "state": state})
    if status not in (200, 201):
        print("建卷失败：", status, volume)
        return 1
    vid = volume["id"]
    base = volume["revision"]
    status, body = call(
        "POST",
        f"/api/volumes/{vid}/commit",
        {
            "base_revision": base,
            "ops": [{"op": "add_seam", "prev": "c", "next": "d"}],
        },
    )
    check("先把丙→丁接成串（丙推定叶码 4）", status == 200, f"HTTP {status}")

    status, body = call(
        "POST", f"/api/volumes/{vid}/copy-settings", {"last_code": 12, "budget": 60}
    )
    check("设好应有末叶码 12 与总预算 60", status == 200 and body["settings"]["budget"] == 60)

    _, state_body = call("GET", f"/api/volumes/{vid}/copies")
    plan = state_body["plan"]
    check(
        "缺叶按区间扣除已排定与推定叶码",
        plan["missing_ranges"] == [[2, 3], [6, 11]],
        f"缺叶 {ranges(plan['missing_ranges'])}；已排定 {ranges(plan['arranged_ranges'])}",
    )
    check("已排定叶码含推定 4 与 5", plan["arranged_ranges"] == [[1, 1], [4, 5], [12, 12]])

    # 19 份报价须被拒
    too_many = [q(f"馆{i}", i, i, 1) for i in range(1, 20)]
    status, body = call("POST", f"/api/volumes/{vid}/copies/plan", {"quotes": too_many})
    check(
        "每批最多 18 份报价",
        status == 400 and body["errors"][0]["type"] == "too_many_quotes",
        f"HTTP {status}",
    )

    # 重叠报价：甲馆 2–6 10 元、乙馆 4–11 10 元；重叠 4–6 只算一次
    quotes = [q("甲馆", 2, 6, 10), q("乙馆", 4, 11, 10)]
    status, body = call("POST", f"/api/volumes/{vid}/copies/plan", {"quotes": quotes})
    check("重叠报价试算成功", status == 200, f"HTTP {status}")
    sel = body["plan"]["selection"]
    check(
        "重叠只算一次：两份合补 2–3、6–11 共 8 叶",
        sel is not None and sel["filled_count"] == 8 and sel["covered_ranges"] == [[2, 3], [6, 11]],
        json.dumps(sel and sel["covered_ranges"]),
    )
    check("整段价相加为应付金额 20 元", sel is not None and sel["amount"] == 20)

    # 补叶数相同取总价最低：一份 2–11 覆盖同样 8 叶，价 15 元
    status, body = call(
        "POST", f"/api/volumes/{vid}/copies/plan", {"quotes": [*quotes, q("丙馆", 2, 11, 15)]}
    )
    sel2 = body["plan"]["selection"]
    check(
        "补叶数相同则选总价最低的一组",
        sel2 is not None and sel2["amount"] == 15 and sel2["indices"] == [2],
        json.dumps(sel2 and {"amount": sel2["amount"], "indices": sel2["indices"]}),
    )

    # 实际只申请 2–3 这一段（整段价 5 元），给后面留出可补区间
    partial = [q("丁馆", 2, 3, 5)]
    status, plan_body = call(
        "POST", f"/api/volumes/{vid}/copies/plan", {"quotes": partial}
    )
    partial_plan = plan_body["plan"]
    status, body = call(
        "POST",
        f"/api/volumes/{vid}/copies/confirm",
        {
            "quotes": partial,
            "selected": partial_plan["selection"]["indices"],
            "plan_token": partial_plan["plan_token"],
        },
    )
    check("确认整套并记单", status == 200 and body["application"]["amount"] == 5, f"HTTP {status}")
    app_id = body["application"]["id"] if status == 200 else None
    check(
        "记单写明能补区间 2–3",
        status == 200 and body["application"]["covered_ranges"] == [[2, 3]],
    )

    # 同一套再确认：只回原单
    status, body = call(
        "POST",
        f"/api/volumes/{vid}/copies/confirm",
        {"quotes": partial, "selected": [0], "plan_token": "whatever"},
    )
    check(
        "重复确认同一套只返回原单",
        status == 200 and body["duplicate"] is True and body["application"]["id"] == app_id,
        f"HTTP {status}",
    )

    # 册序先改、申请后确认：先试算，再改册序（把乙从 12 改为 6，可补区间变化）
    _, before = call("GET", f"/api/volumes/{vid}/copies")
    plan = before["plan"]
    check("已发申请后余额随之减少", plan["balance"] == 55, str(plan["balance"]))
    check(
        "已发申请覆盖的区间从补配范围扣除",
        plan["missing_ranges"] == [[6, 11]],
        ranges(plan["missing_ranges"]),
    )
    new_quotes = [q("戊馆", 6, 11, 40)]
    status, plan_body = call(
        "POST", f"/api/volumes/{vid}/copies/plan", {"quotes": new_quotes}
    )
    check("余额内这组报价可试算", status == 200, f"HTTP {status}")
    stale_token = plan_body["plan"]["plan_token"]
    check(
        "试算时余额 55 元足够 40 元报价",
        plan_body["plan"]["selection"] is not None
        and plan_body["plan"]["selection"]["amount"] == 40,
    )
    _, latest = call("GET", f"/api/volumes/{vid}")
    revision = latest["revision"]
    # 另一窗口先把乙（12）改为 6：可补区间和最优组都变了
    status, body = call(
        "POST",
        f"/api/volumes/{vid}/commit",
        {"base_revision": revision, "ops": [{"op": "update_leaf", "id": "b", "code": 6}]},
    )
    check("试算之后、确认之前另一窗口先改册序", status == 200, f"HTTP {status}")
    status, body = call(
        "POST",
        f"/api/volumes/{vid}/copies/confirm",
        {"quotes": new_quotes, "selected": [0], "plan_token": stale_token},
    )
    check(
        "可补区间变了就整笔退回请重算",
        status == 409 and body["conflicts"][0]["type"] == "recompute_needed",
        f"HTTP {status}",
    )
    check(
        "退回后已发申请照旧",
        len(body.get("applications") or []) == 1,
        str(len(body.get("applications") or [])),
    )

    # 按最新册序重算再确认
    status, plan_body = call("POST", f"/api/volumes/{vid}/copies/plan", {"quotes": new_quotes})
    fresh = plan_body["plan"]
    check(
        "重算后区间已避开新排定的 6",
        fresh["missing_ranges"] == [[7, 12]],
        ranges(fresh["missing_ranges"]),
    )
    status, body = call(
        "POST",
        f"/api/volumes/{vid}/copies/confirm",
        {"quotes": new_quotes, "selected": fresh["selection"]["indices"], "plan_token": fresh["plan_token"]},
    )
    check("重算后的整套申请可以入账", status == 200, f"HTTP {status}")

    # 余额不足：已花 5 + 40 = 45，余 15 元；12 这一叶的报价 20 元放不进预算
    status, plan_body = call(
        "POST", f"/api/volumes/{vid}/copies/plan", {"quotes": [q("己馆", 12, 12, 20)]}
    )
    check("余额 15 元，20 元报价无方案", plan_body["plan"]["selection"] is None, str(plan_body["plan"]["balance"]))
    status, body = call(
        "POST",
        f"/api/volumes/{vid}/copies/confirm",
        {"quotes": [q("己馆", 12, 12, 20)], "selected": [0], "plan_token": plan_body["plan"]["plan_token"]},
    )
    check(
        "余额不足请重算",
        status == 409 and body["conflicts"][0]["type"] == "insufficient_balance",
        f"HTTP {status}",
    )
    check("余额不足退回后已发申请仍为两笔", len(body["applications"]) == 2)

    # 重启后仍可查：若给了 DB 路径，另起一个服务进程读取同一库
    if DB_PATH and os.path.exists(DB_PATH):
        port = "8101"
        env = dict(os.environ, ASSEMBLY_DB=DB_PATH)
        proc = subprocess.Popen(
            [
                sys.executable, "-m", "gunicorn", "--bind", f"127.0.0.1:{port}",
                "--workers", "1", "assembly.app:app",
            ],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            for _ in range(50):
                time.sleep(0.1)
                try:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=1)
                    break
                except Exception:
                    continue
            status, body = call_other(port, f"/api/volumes/{vid}/copies")
            check(
                "重启后已发申请仍可查",
                status == 200 and len(body["applications"]) == 2,
                f"HTTP {status}",
            )
        finally:
            proc.terminate()
            proc.wait(timeout=10)

    print()
    if FAILS:
        print(f"失败 {len(FAILS)} 项：" + "、".join(FAILS))
        return 1
    print("补配端到端核对全部通过")
    return 0


def call_other(port: str, path: str):
    req = urllib.request.Request(f"http://127.0.0.1:{port}" + path)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"null")


if __name__ == "__main__":
    raise SystemExit(main())
