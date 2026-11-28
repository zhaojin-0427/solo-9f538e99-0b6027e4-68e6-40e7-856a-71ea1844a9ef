"""并发压测：多个"窗口"同时提交不同散叶的叶码，检查最终一致性。

每个窗口改自己独占的一叶，理论上全部应能并存；用于验证 BEGIN IMMEDIATE +
WAL 下不会丢改动、不会互相覆盖、不会写坏库。
"""

from __future__ import annotations

import concurrent.futures
import json
import sys
import urllib.error
import urllib.request

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")
WORKERS = 24


def call(method: str, path: str, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"null")


def main() -> int:
    leaves = [{"id": f"L{i}", "label": f"叶{i:02d}", "code": None} for i in range(WORKERS)]
    status, volume = call("POST", "/api/volumes", {
        "name": "并发压测卷", "state": {"leaves": leaves, "seams": []},
    })
    if status not in (200, 201):
        print("建卷失败", status, volume)
        return 1
    vid = volume["id"]
    base = volume["revision"]

    def submit(index: int):
        # 同时以旧基线提交；不同叶、不同叶码，全部应能并入。
        return call("POST", f"/api/volumes/{vid}/commit", {
            "base_revision": base,
            "ops": [{"op": "update_leaf", "id": f"L{index}", "code": index + 1}],
        })

    with concurrent.futures.ThreadPoolExecutor(max_workers=WORKERS) as pool:
        results = list(pool.map(submit, range(WORKERS)))

    good = [body for status, body in results if status == 200]
    bad = [(status, body) for status, body in results if status != 200]
    print(f"成功 {len(good)} / {WORKERS}，失败 {len(bad)}")
    for status, body in bad[:5]:
        print("  失败样例：", status, body.get("message") if isinstance(body, dict) else body)

    _, final = call("GET", f"/api/volumes/{vid}")
    codes = {leaf["id"]: leaf["code"] for leaf in final["state"]["leaves"]}
    expected = {f"L{i}": i + 1 for i in range(WORKERS)}
    ok = codes == expected
    print("最终叶码与预期一致：", ok)
    if not ok:
        missing = {k: v for k, v in expected.items() if codes.get(k) != v}
        print("  不一致：", dict(list(missing.items())[:8]))
    print("版本号：", final["revision"], "（起始", base, "，每笔成功提交 +1）")
    print("已保存册序通过校验：", final["analysis"]["ok"])
    print("提交记录笔数：", len(final["commits"]))

    return 0 if ok and len(good) == WORKERS and final["analysis"]["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
