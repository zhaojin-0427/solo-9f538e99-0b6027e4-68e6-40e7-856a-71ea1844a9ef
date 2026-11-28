"""拼册领域逻辑。

状态结构（SQLite 中以 JSON 保存）::

    {
      "leaves": [{"id": "lf_xxx", "label": "甲", "code": 3}, ...],
      "seams":  [{"prev": "lf_a", "next": "lf_b"}, ...]
    }

规则：
  * 接缝 A -> B 表示 A 是前叶、B 是后叶，B 的原叶码必须是 A 的原叶码 + 1。
  * 一条叶串只要有一个可辨认的原叶码作为依据，就可以沿接缝顺推/倒推整串。
  * 没有任何原叶码依据的叶串只显示先后，不显示叶码。
  * 全册必须无分叉、无环路、无原叶码矛盾、无撞号，且叶码均为正整数。
"""

from __future__ import annotations

from typing import Any

# 违规类型（同时用于接口 reason 字段）
INVALID_LABEL = "invalid_label"
DUPLICATE_LABEL = "duplicate_label"
INVALID_CODE = "invalid_code"
MISSING_LEAF = "missing_leaf"
DUPLICATE_SEAM = "duplicate_seam"
BRANCH = "branch"
CYCLE = "cycle"
CODE_CONFLICT = "code_conflict"
CODE_COLLISION = "code_collision"
NON_POSITIVE_CODE = "non_positive_code"


def is_positive_int(value: Any) -> bool:
    """bool 是 int 的子类，这里必须排除。"""
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _label(leaf: dict[str, Any]) -> str:
    label = leaf.get("label")
    return label if isinstance(label, str) and label else "（未命名散叶）"


def _violation(kind: str, message: str, **details: Any) -> dict[str, Any]:
    item: dict[str, Any] = {"type": kind, "message": message}
    item.update(details)
    return item


def analyze(state: dict[str, Any]) -> dict[str, Any]:
    """校验整册状态，并计算叶串、推断叶码。

    返回的 chains 用于展示；ok 为 True 时结构一定合法。
    """
    leaves: list[dict[str, Any]] = list(state.get("leaves") or [])
    seams: list[dict[str, Any]] = list(state.get("seams") or [])

    violations: list[dict[str, Any]] = []
    leaf_map: dict[str, dict[str, Any]] = {}
    order: dict[str, int] = {}
    label_owner: dict[str, str] = {}

    for index, leaf in enumerate(leaves):
        leaf_id = leaf.get("id")
        if not isinstance(leaf_id, str) or not leaf_id:
            violations.append(
                _violation(INVALID_LABEL, "散叶缺少有效标识（id）", leaf_index=index)
            )
            continue
        if leaf_id in leaf_map:
            violations.append(
                _violation(DUPLICATE_LABEL, "同一散叶在册内重复出现", leaf_id=leaf_id)
            )
            continue
        leaf_map[leaf_id] = leaf
        order[leaf_id] = index

        label = leaf.get("label")
        if not isinstance(label, str) or not label.strip():
            violations.append(
                _violation(INVALID_LABEL, "散叶标识不能为空", leaf_id=leaf_id)
            )
        else:
            normalized = label.strip()
            if normalized in label_owner:
                violations.append(
                    _violation(
                        DUPLICATE_LABEL,
                        f"散叶标识「{normalized}」重复",
                        leaf_ids=[label_owner[normalized], leaf_id],
                    )
                )
            else:
                label_owner[normalized] = leaf_id

        code = leaf.get("code")
        if code is not None and not is_positive_int(code):
            violations.append(
                _violation(
                    INVALID_CODE,
                    f"散叶「{_label(leaf)}」的原叶码须为正整数（当前：{code!r}）",
                    leaf_id=leaf_id,
                    code=code,
                )
            )

    out_edges: dict[str, list[str]] = {leaf_id: [] for leaf_id in leaf_map}
    in_edges: dict[str, list[str]] = {leaf_id: [] for leaf_id in leaf_map}
    seam_pairs: set[tuple[str, str]] = set()
    clean_seams: list[tuple[str, str]] = []

    for seam in seams:
        prev_id = seam.get("prev")
        next_id = seam.get("next")
        if prev_id not in leaf_map or next_id not in leaf_map:
            violations.append(
                _violation(
                    MISSING_LEAF,
                    "接缝引用了册内不存在的散叶",
                    prev=prev_id,
                    next=next_id,
                )
            )
            continue
        pair = (prev_id, next_id)
        if pair in seam_pairs:
            violations.append(
                _violation(
                    DUPLICATE_SEAM,
                    f"接缝「{_label(leaf_map[prev_id])} → {_label(leaf_map[next_id])}」重复",
                    prev=prev_id,
                    next=next_id,
                )
            )
            continue
        seam_pairs.add(pair)
        clean_seams.append(pair)
        out_edges[prev_id].append(next_id)
        in_edges[next_id].append(prev_id)

    def sort_key(leaf_id: str) -> int:
        return order.get(leaf_id, 10**9)

    for leaf_id in sorted(leaf_map, key=sort_key):
        if len(out_edges[leaf_id]) > 1:
            violations.append(
                _violation(
                    BRANCH,
                    f"分叉：散叶「{_label(leaf_map[leaf_id])}」后接了 {len(out_edges[leaf_id])} 叶",
                    leaf_id=leaf_id,
                    side="next",
                    leaf_ids=[leaf_id, *out_edges[leaf_id]],
                )
            )
        if len(in_edges[leaf_id]) > 1:
            violations.append(
                _violation(
                    BRANCH,
                    f"分叉：散叶「{_label(leaf_map[leaf_id])}」前接了 {len(in_edges[leaf_id])} 叶",
                    leaf_id=leaf_id,
                    side="prev",
                    leaf_ids=[leaf_id, *in_edges[leaf_id]],
                )
            )
    # 用迭代 DFS（保留递归栈路径）找环，分支时遍历所有出边。
    color = {leaf_id: 0 for leaf_id in leaf_map}
    seen_cycles: set[tuple[str, ...]] = set()
    cycle_nodes: set[str] = set()

    for start in sorted(leaf_map, key=sort_key):
        if color[start] != 0:
            continue
        path: list[str] = [start]
        position = {start: 0}
        color[start] = 1
        stack: list[tuple[str, Any]] = [
            (start, iter(sorted(out_edges[start], key=sort_key)))
        ]
        while stack:
            node, iterator = stack[-1]
            advanced = False
            for nxt in iterator:
                if color[nxt] == 0:
                    color[nxt] = 1
                    position[nxt] = len(path)
                    path.append(nxt)
                    stack.append(
                        (nxt, iter(sorted(out_edges[nxt], key=sort_key)))
                    )
                    advanced = True
                    break
                if color[nxt] == 1:
                    cycle = path[position[nxt] :]
                    canonical = tuple(sorted(cycle))
                    if canonical not in seen_cycles:
                        seen_cycles.add(canonical)
                        cycle_nodes.update(cycle)
                        names = " → ".join(_label(leaf_map[n]) for n in cycle)
                        violations.append(
                            _violation(
                                CYCLE,
                                f"环路：叶串成环（{names} → {_label(leaf_map[cycle[0]])}）",
                                leaf_ids=list(cycle),
                            )
                        )
            if not advanced:
                color[node] = 2
                path.pop()
                position.pop(node, None)
                stack.pop()

    # 拆成叶串：先走所有无前叶的起点，再处理环等剩余部分（后者只用于报错展示）。
    visited: set[str] = set()
    raw_chains: list[list[str]] = []
    roots = [leaf_id for leaf_id in sorted(leaf_map, key=sort_key) if not in_edges[leaf_id]]
    starts = roots + [leaf_id for leaf_id in sorted(leaf_map, key=sort_key) if leaf_id not in roots]

    for start in starts:
        if start in visited:
            continue
        chain: list[str] = []
        node: str | None = start
        while node is not None and node not in visited:
            visited.add(node)
            chain.append(node)
            outs = out_edges[node]
            node = outs[0] if outs else None
        if chain:
            raw_chains.append(chain)

    chains: list[dict[str, Any]] = []
    code_owner: dict[int, list[str]] = {}
    code_sources: dict[int, list[str]] = {}

    for chain_index, chain_leaf_ids in enumerate(raw_chains):
        anchors: list[tuple[int, int, str]] = []
        for pos, leaf_id in enumerate(chain_leaf_ids):
            code = leaf_map[leaf_id].get("code")
            if is_positive_int(code):
                anchors.append((pos, code, leaf_id))

        anchored = bool(anchors)
        consistent = True
        offset: int | None = None
        if anchors:
            base_pos, base_code, _ = anchors[0]
            offset = base_code - base_pos
            for pos, code, leaf_id in anchors[1:]:
                expected = offset + pos
                if expected != code:
                    consistent = False
                    first_label = _label(leaf_map[anchors[0][2]])
                    violations.append(
                        _violation(
                            CODE_CONFLICT,
                            (
                                f"原叶码矛盾：叶串内「{_label(leaf_map[leaf_id])}」"
                                f"记为 {code}，但按「{first_label}」的 {base_code} "
                                f"顺推应为 {expected}"
                            ),
                            leaf_ids=[anchors[0][2], leaf_id],
                            entered=code,
                            expected=expected,
                        )
                    )

        display_codes: dict[str, int | None] = {}
        if anchored and consistent and offset is not None:
            for pos, leaf_id in enumerate(chain_leaf_ids):
                inferred = offset + pos
                if inferred < 1:
                    display_codes[leaf_id] = None
                    violations.append(
                        _violation(
                            NON_POSITIVE_CODE,
                            (
                                f"叶码须为正整数：按叶串推得"
                                f"「{_label(leaf_map[leaf_id])}」原叶码为 {inferred}"
                            ),
                            leaf_id=leaf_id,
                            code=inferred,
                        )
                    )
                else:
                    display_codes[leaf_id] = inferred
        else:
            display_codes = {leaf_id: None for leaf_id in chain_leaf_ids}

        chain_leaves: list[dict[str, Any]] = []
        for pos, leaf_id in enumerate(chain_leaf_ids):
            leaf = leaf_map[leaf_id]
            direct = leaf.get("code") if is_positive_int(leaf.get("code")) else None
            display = display_codes.get(leaf_id)
            chain_leaves.append(
                {
                    "id": leaf_id,
                    "label": _label(leaf),
                    "direct_code": direct,
                    "display_code": display,
                    "position": pos + 1,
                }
            )
            # 参与撞号检查：能推断就用推断值；叶串有矛盾时退回直接录入的叶码，
            # 避免"矛盾"把撞号也一起掩盖掉。
            effective = display if display is not None else direct
            if effective is not None:
                code_owner.setdefault(effective, []).append(leaf_id)
                source = "原叶码" if direct == effective else "推断"
                code_sources.setdefault(effective, []).append(source)

        chain_seams = [
            {"prev": chain_leaf_ids[i], "next": chain_leaf_ids[i + 1]}
            for i in range(len(chain_leaf_ids) - 1)
        ]
        display_values = [
            c
            for lid in chain_leaf_ids
            for c in [display_codes.get(lid)]
            if c is not None
        ]
        chains.append(
            {
                "index": chain_index + 1,
                "leaf_ids": chain_leaf_ids,
                "leaves": chain_leaves,
                "seams": chain_seams,
                "anchored": anchored and consistent,
                "has_code_basis": anchored,
                "code_consistent": consistent,
                "order_only": not (anchored and consistent),
                "offset": offset if consistent else None,
                "code_range": (
                    [min(display_values), max(display_values)]
                    if display_values
                    else None
                ),
            }
        )

    for code, owners in sorted(code_owner.items()):
        if len(owners) > 1:
            names = "、".join(f"「{_label(leaf_map[o])}」" for o in owners)
            violations.append(
                _violation(
                    CODE_COLLISION,
                    f"撞号：原叶码 {code} 同时被 {names} 占用",
                    code=code,
                    leaf_ids=list(owners),
                )
            )

    # 保证同一种错误在列表中的顺序稳定
    violations.sort(key=lambda v: (v["type"], v["message"]))

    return {
        "ok": not violations,
        "violations": violations,
        "chains": chains,
        "cycle_nodes": sorted(cycle_nodes, key=sort_key),
        "leaf_order": [lid for lid in sorted(leaf_map, key=sort_key)],
    }


def describe_violations(violations: list[dict[str, Any]]) -> str:
    if not violations:
        return "全册校验通过"
    return "；".join(v["message"] for v in violations)
