"""SQLite 持久化与并发合并。

并发策略
--------
* 每卷是一个聚合，整册状态以 JSON 存在 volume.state 中，并带 revision。
* 提交时携带 base_revision（打开页面时看到的版本）与一组改动（ops）。
* 在 BEGIN IMMEDIATE 事务中重新读取最新状态：
    - 若 base_revision == 当前 revision：直接在该状态上应用改动。
    - 否则把改动重放到最新状态上（"两个窗口的改动能并存就都保存"）。
* 重放后若任一改动与最新状态冲突（缝已不存在、要缝的两叶已被别的窗口改动、
  新叶标识撞车等），整笔拒绝并回滚，已保存的册序不受影响。
* 无论成功或拒绝，最终都要求全册通过 domain.analyze，否则整笔退回。
"""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from typing import Any, Iterator

from . import domain

DB_PATH = os.environ.get("ASSEMBLY_DB", os.path.join(os.path.dirname(__file__), "..", "data", "assembly.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS volumes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    state TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS commits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    volume_id INTEGER NOT NULL REFERENCES volumes(id),
    revision INTEGER NOT NULL,
    base_revision INTEGER NOT NULL,
    merged INTEGER NOT NULL,
    ops TEXT NOT NULL,
    summary TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_commits_volume ON commits(volume_id, id);
"""

EMPTY_STATE: dict[str, Any] = {"leaves": [], "seams": []}


class ConflictError(Exception):
    """整笔退回；conflicts 里说明原因。"""

    def __init__(self, conflicts: list[dict[str, Any]]):
        super().__init__(domain.describe_violations(conflicts))
        self.conflicts = conflicts


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _db_path() -> str:
    return os.environ.get("ASSEMBLY_DB", DB_PATH)


def connect() -> sqlite3.Connection:
    path = _db_path()
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def db() -> Iterator[sqlite3.Connection]:
    """打开连接并在退出时关闭。注意 sqlite3 的 with 只提交事务，不关连接。"""
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


def init_db() -> None:
    with db() as conn:
        conn.executescript(SCHEMA)


@contextmanager
def immediate(conn: sqlite3.Connection) -> Iterator[None]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    else:
        if conn.in_transaction:
            conn.execute("COMMIT")


def new_leaf_id() -> str:
    return "lf_" + secrets.token_hex(6)


def normalize_state(raw: dict[str, Any]) -> dict[str, Any]:
    leaves = []
    for leaf in raw.get("leaves") or []:
        leaves.append(
            {
                "id": leaf["id"],
                "label": leaf.get("label", ""),
                "code": leaf.get("code"),
            }
        )
    seams = [
        {"prev": s["prev"], "next": s["next"]}
        for s in (raw.get("seams") or [])
    ]
    return {"leaves": leaves, "seams": seams}


def load_volume(volume_id: int) -> dict[str, Any] | None:
    with db() as conn:
        row = conn.execute(
            "SELECT id, name, state, revision, created_at, updated_at FROM volumes WHERE id = ?",
            (volume_id,),
        ).fetchone()
        if row is None:
            return None
        return {
            "id": row["id"],
            "name": row["name"],
            "state": json.loads(row["state"]),
            "revision": row["revision"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }


def list_volumes() -> list[dict[str, Any]]:
    with db() as conn:
        rows = conn.execute(
            "SELECT id, name, revision, updated_at FROM volumes ORDER BY id"
        ).fetchall()
        return [dict(r) for r in rows]


def create_volume(name: str, state: dict[str, Any] | None = None) -> dict[str, Any]:
    name = (name or "").strip() or "未命名卷"
    state = normalize_state(state or EMPTY_STATE)
    report = domain.analyze(state)
    if not report["ok"]:
        raise ConflictError(report["violations"])
    now = _now()
    with db() as conn:
        with immediate(conn):
            cur = conn.execute(
                "INSERT INTO volumes (name, state, revision, created_at, updated_at) VALUES (?, ?, 1, ?, ?)",
                (name, json.dumps(state, ensure_ascii=False), now, now),
            )
            volume_id = cur.lastrowid
            conn.execute(
                "INSERT INTO commits (volume_id, revision, base_revision, merged, ops, summary, created_at) "
                "VALUES (?, 1, 1, 0, '[]', '建卷', ?)",
                (volume_id, now),
            )
    return load_volume(volume_id)  # type: ignore[return-value]


def delete_volume(volume_id: int) -> bool:
    with db() as conn:
        with immediate(conn):
            cur = conn.execute("DELETE FROM volumes WHERE id = ?", (volume_id,))
            conn.execute("DELETE FROM commits WHERE volume_id = ?", (volume_id,))
            return cur.rowcount > 0


# ---------------------------------------------------------------------------
# 改动（ops）应用
# ---------------------------------------------------------------------------


def _find_leaf(state: dict[str, Any], leaf_id: str) -> dict[str, Any] | None:
    for leaf in state["leaves"]:
        if leaf["id"] == leaf_id:
            return leaf
    return None


def _seam_exists(state: dict[str, Any], prev_id: str, next_id: str) -> bool:
    return any(s["prev"] == prev_id and s["next"] == next_id for s in state["seams"])


def _seam_index(state: dict[str, Any], prev_id: str, next_id: str) -> int:
    for i, seam in enumerate(state["seams"]):
        if seam["prev"] == prev_id and seam["next"] == next_id:
            return i
    return -1


def _recent_ops(
    conn: sqlite3.Connection, volume_id: int, base_revision: int
) -> list[dict[str, Any]]:
    """取出 base_revision 之后其它窗口已落库的改动，用于发现互斥修改。"""
    rows = conn.execute(
        "SELECT ops FROM commits WHERE volume_id = ? AND revision > ? ORDER BY id",
        (volume_id, base_revision),
    ).fetchall()
    ops: list[dict[str, Any]] = []
    for row in rows:
        try:
            parsed = json.loads(row["ops"])
        except (TypeError, ValueError):
            continue
        if isinstance(parsed, list):
            ops.extend(op for op in parsed if isinstance(op, dict))
    return ops


def apply_ops(
    state: dict[str, Any],
    ops: list[dict[str, Any]],
    *,
    recent_ops: list[dict[str, Any]] | None = None,
    strict_base: bool = True,
) -> tuple[dict[str, Any], list[str], list[dict[str, Any]]]:
    """把 ops 应用到 state 副本上。

    返回 (new_state, summaries, conflicts)。任何一条改动不成立都记为冲突。
    strict_base=True 表示 base 就是最新状态；False 表示有其它窗口先提交过，
    此时对同一散叶/同一接缝的互斥修改要显式报冲突，避免静默覆盖。
    """
    state = normalize_state(state)
    summaries: list[str] = []
    conflicts: list[dict[str, Any]] = []
    recent = recent_ops or []

    # 先做 add_leaf 预检与 id 映射，使同一笔提交里可以先建叶、再引叶接线。
    id_map: dict[str, str] = {}
    for op in ops:
        if not isinstance(op, dict):
            conflicts.append({"type": "bad_op", "message": "改动格式无效"})
            continue
        if op.get("op") != "add_leaf":
            continue
        label = op.get("label")
        code = op.get("code")
        label = label.strip() if isinstance(label, str) else ""
        if not label:
            conflicts.append(
                {"type": domain.INVALID_LABEL, "message": "新散叶的标识不能为空"}
            )
            continue
        if any(leaf["label"] == label for leaf in state["leaves"]):
            conflicts.append(
                {
                    "type": domain.DUPLICATE_LABEL,
                    "message": f"散叶标识「{label}」已存在，不能重复录入",
                }
            )
            continue
        if code is not None:
            if isinstance(code, str) and code.strip():
                try:
                    code = int(code.strip())
                except ValueError:
                    code = code
            if not domain.is_positive_int(code):
                conflicts.append(
                    {
                        "type": domain.INVALID_CODE,
                        "message": f"散叶「{label}」的原叶码须为正整数",
                    }
                )
                continue
        ref = op.get("temp_id") or op.get("id")
        leaf_id = op.get("id") if isinstance(op.get("id"), str) else ""
        if not leaf_id or _find_leaf(state, leaf_id) is not None:
            leaf_id = new_leaf_id()
        state["leaves"].append({"id": leaf_id, "label": label, "code": code})
        if isinstance(ref, str) and ref:
            id_map[ref] = leaf_id
        summaries.append(f"录入散叶「{label}」")

    def resolve(value: Any) -> Any:
        if isinstance(value, str) and value in id_map:
            return id_map[value]
        return value

    for op in ops:
        if not isinstance(op, dict):
            continue
        kind = op.get("op")

        if kind == "add_leaf":
            # 已在上面的预检阶段处理
            continue

        if kind == "update_leaf":
            leaf_id = resolve(op.get("id"))
            leaf = _find_leaf(state, leaf_id)
            if leaf is None:
                conflicts.append(
                    {
                        "type": domain.MISSING_LEAF,
                        "message": f"要修改的散叶已不在册内（{leaf_id}）",
                    }
                )
                continue
            changes: dict[str, Any] = {}
            if "label" in op:
                label = op.get("label")
                label = label.strip() if isinstance(label, str) else ""
                if not label:
                    conflicts.append(
                        {"type": domain.INVALID_LABEL, "message": "散叶标识不能为空"}
                    )
                    continue
                changes["label"] = label
            if "code" in op:
                code = op.get("code")
                if isinstance(code, str) and code.strip():
                    try:
                        code = int(code.strip())
                    except ValueError:
                        pass
                if code is not None and not domain.is_positive_int(code):
                    conflicts.append(
                        {
                            "type": domain.INVALID_CODE,
                            "message": f"散叶「{leaf['label']}」的原叶码须为正整数",
                        }
                    )
                    continue
                changes["code"] = code
            if not changes:
                continue

            if not strict_base:
                touched = any(
                    other.get("op") in ("update_leaf", "remove_leaf")
                    and resolve(other.get("id")) == leaf_id
                    for other in recent
                )
                already_same = all(leaf.get(key) == value for key, value in changes.items())
                if touched and not already_same:
                    conflicts.append(
                        {
                            "type": "stale_edit",
                            "message": (
                                f"散叶「{leaf['label']}」已被另一窗口修改，"
                                "本次对同一叶的修改无法并存"
                            ),
                            "leaf_ids": [leaf_id],
                        }
                    )
                    continue

            if all(leaf.get(key) == value for key, value in changes.items()):
                continue  # 另一窗口已经写成同样的值，视为同一意图
            for key, value in changes.items():
                leaf[key] = value
            if "label" in changes and any(
                other["label"] == changes["label"] and other["id"] != leaf_id
                for other in state["leaves"]
            ):
                conflicts.append(
                    {
                        "type": domain.DUPLICATE_LABEL,
                        "message": f"散叶标识「{changes['label']}」已存在",
                    }
                )
                continue
            summaries.append(f"修改散叶「{leaf['label']}」")

        elif kind == "remove_leaf":
            leaf_id = resolve(op.get("id"))
            leaf = _find_leaf(state, leaf_id)
            if leaf is None:
                if not strict_base:
                    summaries.append("要移除的散叶已不在册内，跳过")
                    continue
                conflicts.append(
                    {
                        "type": domain.MISSING_LEAF,
                        "message": f"要删除的散叶已不在册内（{leaf_id}）",
                    }
                )
                continue
            if any(
                s["prev"] == leaf_id or s["next"] == leaf_id
                for s in state["seams"]
            ):
                conflicts.append(
                    {
                        "type": "leaf_in_use",
                        "message": f"散叶「{leaf['label']}」仍在接缝中，请先拆缝",
                    }
                )
                continue
            if not strict_base and any(
                other.get("op") in ("update_leaf", "add_seam")
                and (
                    resolve(other.get("id")) == leaf_id
                    or resolve(other.get("prev")) == leaf_id
                    or resolve(other.get("next")) == leaf_id
                )
                for other in recent
            ):
                conflicts.append(
                    {
                        "type": "stale_edit",
                        "message": f"散叶「{leaf['label']}」刚被另一窗口改动，无法同时移除",
                        "leaf_ids": [leaf_id],
                    }
                )
                continue
            state["leaves"] = [x for x in state["leaves"] if x["id"] != leaf_id]
            summaries.append(f"移除散叶「{leaf['label']}」")

        elif kind == "add_seam":
            prev_id = resolve(op.get("prev"))
            next_id = resolve(op.get("next"))
            if not isinstance(prev_id, str) or not isinstance(next_id, str):
                conflicts.append(
                    {
                        "type": "bad_op",
                        "message": "补缝必须指定有效的前叶与后叶",
                    }
                )
                continue
            prev = _find_leaf(state, prev_id)
            nxt = _find_leaf(state, next_id)
            if prev is None or nxt is None:
                conflicts.append(
                    {
                        "type": domain.MISSING_LEAF,
                        "message": "接缝引用的散叶不在册内",
                    }
                )
                continue
            if prev_id == next_id:
                conflicts.append(
                    {
                        "type": domain.CYCLE,
                        "message": f"「{prev['label']}」不能与自己相接",
                    }
                )
                continue
            if _seam_exists(state, prev_id, next_id):
                summaries.append(
                    f"接缝「{prev['label']} → {nxt['label']}」已存在，跳过"
                )
                continue
            state["seams"].append({"prev": prev_id, "next": next_id})
            summaries.append(f"缝合「{prev['label']} → {nxt['label']}」")

        elif kind == "remove_seam":
            prev_id = resolve(op.get("prev"))
            next_id = resolve(op.get("next"))
            if not isinstance(prev_id, str) or not isinstance(next_id, str):
                if not strict_base:
                    summaries.append("拆缝参数不完整，跳过")
                    continue
                conflicts.append(
                    {"type": "bad_op", "message": "拆缝必须指定有效的前叶与后叶"}
                )
                continue
            index = _seam_index(state, prev_id, next_id)
            prev = _find_leaf(state, prev_id)
            nxt = _find_leaf(state, next_id)
            if index < 0:
                if not strict_base:
                    summaries.append("要拆除的接缝已不存在，跳过")
                    continue
                conflicts.append(
                    {
                        "type": "seam_missing",
                        "message": "要拆除的接缝已不存在（可能已被另一窗口拆掉）",
                    }
                )
                continue
            state["seams"].pop(index)
            summaries.append(
                "拆缝「{} → {}」".format(
                    prev["label"] if prev else prev_id,
                    nxt["label"] if nxt else next_id,
                )
            )

        else:
            conflicts.append(
                {"type": "bad_op", "message": f"未知的改动类型：{kind!r}"}
            )

    return state, summaries, conflicts


def plan(
    conn: sqlite3.Connection, volume_id: int, base_revision: int, ops: list[dict[str, Any]]
) -> dict[str, Any]:
    """在事务内计算一笔提交的结果（不落库），commit 与 preview 共用。"""
    row = conn.execute(
        "SELECT state, revision FROM volumes WHERE id = ?", (volume_id,)
    ).fetchone()
    if row is None:
        raise ConflictError([{"type": "missing_volume", "message": "这一卷不存在"}])
    current = normalize_state(json.loads(row["state"]))
    current_revision = row["revision"]
    merged = base_revision != current_revision
    working, summaries, op_conflicts = apply_ops(
        current,
        ops,
        recent_ops=(
            _recent_ops(conn, volume_id, base_revision) if merged else []
        ),
        strict_base=not merged,
    )
    report = domain.analyze(working)
    return {
        "state": working,
        "saved_state": current,
        "revision": current_revision,
        "merged": merged,
        "summaries": summaries,
        "conflicts": op_conflicts + report["violations"],
        "analysis": report,
        "saved_analysis": domain.analyze(current),
    }


def preview(
    volume_id: int, base_revision: int, ops: list[dict[str, Any]]
) -> dict[str, Any]:
    with db() as conn:
        return plan(conn, volume_id, base_revision, ops)


def commit(
    volume_id: int,
    base_revision: int,
    ops: list[dict[str, Any]],
    client: str = "",
) -> dict[str, Any]:
    """提交一组改动。成功返回带新 revision 的卷；失败抛 ConflictError。"""
    with db() as conn:
        with immediate(conn):
            result = plan(conn, volume_id, base_revision, ops)
            if result["conflicts"]:
                # 整笔退回：不写任何东西，事务随异常回滚。
                raise ConflictError(result["conflicts"])

            new_revision = result["revision"] + 1
            now = _now()
            updated = conn.execute(
                "UPDATE volumes SET state = ?, revision = ?, updated_at = ? WHERE id = ? AND revision = ?",
                (
                    json.dumps(result["state"], ensure_ascii=False),
                    new_revision,
                    now,
                    volume_id,
                    result["revision"],
                ),
            )
            if updated.rowcount != 1:
                # BEGIN IMMEDIATE 下不应发生；真发生就宁可整笔退回也不能覆盖。
                raise ConflictError(
                    [
                        {
                            "type": "stale_edit",
                            "message": "这一卷在提交瞬间被另一笔改动抢先保存，请取最新册序后重试",
                        }
                    ]
                )
            conn.execute(
                "INSERT INTO commits (volume_id, revision, base_revision, merged, ops, summary, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    volume_id,
                    new_revision,
                    base_revision,
                    1 if result["merged"] else 0,
                    json.dumps(ops, ensure_ascii=False),
                    "；".join(result["summaries"]) or "无改动",
                    now,
                ),
            )
            # 在同一事务内读出最终结果，避免与其它写入交错。
            row = conn.execute(
                "SELECT state, revision FROM volumes WHERE id = ?", (volume_id,)
            ).fetchone()
            state = json.loads(row["state"])
            revision = row["revision"]

    return {
        "id": volume_id,
        "state": state,
        "revision": revision,
        "merged": result["merged"],
        "summaries": result["summaries"],
        "analysis": domain.analyze(state),
    }


def list_commits(volume_id: int, limit: int = 40) -> list[dict[str, Any]]:
    with db() as conn:
        rows = conn.execute(
            "SELECT revision, base_revision, merged, summary, created_at FROM commits "
            "WHERE volume_id = ? ORDER BY id DESC LIMIT ?",
            (volume_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]
