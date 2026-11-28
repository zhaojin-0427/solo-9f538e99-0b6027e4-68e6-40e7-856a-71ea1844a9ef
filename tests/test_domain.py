
import pytest

from assembly import domain, store


def leaf(leaf_id, label, code=None):
    return {"id": leaf_id, "label": label, "code": code}


def seam(prev, next_):
    return {"prev": prev, "next": next_}


def analyze(leaves, seams):
    return domain.analyze({"leaves": leaves, "seams": seams})


# ---------------------------------------------------------------------------
# 叶码顺推 / 倒推
# ---------------------------------------------------------------------------


def test_forward_and_backward_inference_from_single_anchor():
    leaves = [leaf("a", "甲"), leaf("b", "乙", 5), leaf("c", "丙"), leaf("d", "丁")]
    seams = [seam("a", "b"), seam("b", "c"), seam("c", "d")]
    report = analyze(leaves, seams)
    assert report["ok"], report["violations"]
    chain = report["chains"][0]
    assert [l["display_code"] for l in chain["leaves"]] == [4, 5, 6, 7]
    assert chain["anchored"] is True


def test_chain_without_any_code_shows_order_only():
    leaves = [leaf("a", "甲"), leaf("b", "乙")]
    report = analyze(leaves, [seam("a", "b")])
    assert report["ok"], report["violations"]
    chain = report["chains"][0]
    assert chain["order_only"] is True
    assert [l["display_code"] for l in chain["leaves"]] == [None, None]
    assert [l["label"] for l in chain["leaves"]] == ["甲", "乙"]


def test_inferred_code_must_be_positive():
    leaves = [leaf("a", "甲"), leaf("b", "乙", 1)]
    report = analyze(leaves, [seam("a", "b")])
    assert not report["ok"]
    assert any(v["type"] == domain.NON_POSITIVE_CODE for v in report["violations"])


def test_code_conflict_within_chain():
    leaves = [leaf("a", "甲", 3), leaf("b", "乙", 9)]
    report = analyze(leaves, [seam("a", "b")])
    assert not report["ok"]
    conflict = next(v for v in report["violations"] if v["type"] == domain.CODE_CONFLICT)
    assert conflict["expected"] == 4  # 3 顺推后叶应为 4，与录入的 9 矛盾


def test_collision_across_chains():
    leaves = [leaf("a", "甲", 2), leaf("b", "乙", 2)]
    report = analyze(leaves, [])
    assert not report["ok"]
    assert any(v["type"] == domain.CODE_COLLISION for v in report["violations"])


def test_collision_from_inferred_codes():
    leaves = [leaf("a", "甲", 2), leaf("b", "乙"), leaf("c", "丙", 3)]
    # a(2) -> b(3) 与独立的 c(3) 撞号
    report = analyze(leaves, [seam("a", "b")])
    assert not report["ok"]
    collision = next(v for v in report["violations"] if v["type"] == domain.CODE_COLLISION)
    assert collision["code"] == 3


def test_invalid_code_rejected():
    report = analyze([leaf("a", "甲", 0)], [])
    assert not report["ok"]
    assert any(v["type"] == domain.INVALID_CODE for v in report["violations"])

    report = analyze([leaf("a", "甲", True)], [])
    assert not report["ok"]


def test_collision_still_reported_when_chain_code_conflicts():
    """叶串内部矛盾时，撞号不能被掩盖。"""
    leaves = [leaf("a", "甲", 3), leaf("b", "乙", 9), leaf("c", "丙", 9)]
    report = analyze(leaves, [seam("a", "b")])
    types = {v["type"] for v in report["violations"]}
    assert domain.CODE_CONFLICT in types
    assert domain.CODE_COLLISION in types


def test_trailing_leaf_below_one_detected():
    """倒推把首叶推到 0 或负数时须报出，而不是悄悄省略。"""
    leaves = [leaf("a", "甲"), leaf("b", "乙", 1)]
    report = analyze(leaves, [seam("a", "b")])
    assert any(v["type"] == domain.NON_POSITIVE_CODE for v in report["violations"])


# ---------------------------------------------------------------------------
# 结构校验
# ---------------------------------------------------------------------------


def test_branch_detected():
    leaves = [leaf("a", "甲"), leaf("b", "乙"), leaf("c", "丙")]
    report = analyze(leaves, [seam("a", "b"), seam("a", "c")])
    assert not report["ok"]
    assert any(v["type"] == domain.BRANCH for v in report["violations"])


def test_cycle_detected():
    leaves = [leaf("a", "甲"), leaf("b", "乙"), leaf("c", "丙")]
    report = analyze(leaves, [seam("a", "b"), seam("b", "c"), seam("c", "a")])
    assert not report["ok"]
    types = {v["type"] for v in report["violations"]}
    assert domain.CYCLE in types
    assert domain.BRANCH not in types  # 环是环，不是分叉
    assert set(report["cycle_nodes"]) == {"a", "b", "c"}


def test_self_loop_detected_once():
    report = analyze([leaf("a", "甲")], [seam("a", "a")])
    assert not report["ok"]
    cycles = [v for v in report["violations"] if v["type"] == domain.CYCLE]
    assert len(cycles) == 1


def test_duplicate_seam_and_missing_leaf():
    leaves = [leaf("a", "甲")]
    report = analyze(leaves, [seam("a", "zz"), seam("a", "a")])
    assert not report["ok"]


def test_duplicate_label():
    report = analyze([leaf("a", "甲"), leaf("b", "甲")], [])
    assert not report["ok"]
    assert any(v["type"] == domain.DUPLICATE_LABEL for v in report["violations"])


# ---------------------------------------------------------------------------
# 存储 / 并发
# ---------------------------------------------------------------------------


@pytest.fixture()
def tmp_db(tmp_path, monkeypatch):
    path = tmp_path / "test.db"
    monkeypatch.setenv("ASSEMBLY_DB", str(path))
    store.init_db()
    return path


def make_volume(leaves):
    state = {"leaves": leaves, "seams": []}
    return store.create_volume("测试卷", state)


def test_commit_and_persist(tmp_db):
    volume = make_volume([leaf("a", "甲", 3)])
    result = store.commit(
        volume["id"], volume["revision"], [{"op": "update_leaf", "id": "a", "code": 4}]
    )
    assert result["revision"] == volume["revision"] + 1
    assert result["state"]["leaves"][0]["code"] == 4
    assert store.load_volume(volume["id"])["state"]["leaves"][0]["code"] == 4


def test_stale_submit_that_can_coexist_is_merged(tmp_db):
    volume = make_volume([leaf("a", "甲"), leaf("b", "乙")])
    base = volume["revision"]
    # 窗口 1 提交
    store.commit(volume["id"], base, [{"op": "update_leaf", "id": "a", "code": 2}])
    # 窗口 2 仍以旧基线提交一叶的补缝：可以并存
    result = store.commit(
        volume["id"], base, [{"op": "add_seam", "prev": "a", "next": "b"}]
    )
    assert result["merged"] is True
    assert result["state"]["leaves"][0]["code"] == 2
    assert result["state"]["seams"] == [{"prev": "a", "next": "b"}]


def test_conflicting_same_code_is_rejected_and_saved_order_kept(tmp_db):
    volume = make_volume([leaf("a", "甲"), leaf("b", "乙")])
    base = volume["revision"]
    store.commit(volume["id"], base, [{"op": "update_leaf", "id": "a", "code": 4}])
    before = store.load_volume(volume["id"])
    with pytest.raises(store.ConflictError) as excinfo:
        store.commit(volume["id"], base, [{"op": "update_leaf", "id": "a", "code": 9}])
    assert any(v["type"] == "stale_edit" for v in excinfo.value.conflicts)
    after = store.load_volume(volume["id"])
    assert after["state"] == before["state"]
    assert after["revision"] == before["revision"]


def test_same_code_collision_from_two_windows_rejected(tmp_db):
    volume = make_volume([leaf("a", "甲"), leaf("b", "乙")])
    base = volume["revision"]
    # 两窗口各自给不同叶写同一个叶码：单独看都合法，合并后撞号
    store.commit(volume["id"], base, [{"op": "update_leaf", "id": "a", "code": 7}])
    with pytest.raises(store.ConflictError) as excinfo:
        store.commit(volume["id"], base, [{"op": "update_leaf", "id": "b", "code": 7}])
    assert any(v["type"] == domain.CODE_COLLISION for v in excinfo.value.conflicts)
    assert store.load_volume(volume["id"])["state"]["leaves"][1]["code"] is None


def test_remove_and_add_seam_in_one_commit(tmp_db):
    volume = make_volume([leaf("a", "甲", 1), leaf("b", "乙", 2), leaf("c", "丙", 3)])
    first = store.commit(
        volume["id"], volume["revision"], [{"op": "add_seam", "prev": "a", "next": "b"}]
    )
    second = store.commit(
        first["id"],
        first["revision"],
        [
            {"op": "remove_seam", "prev": "a", "next": "b"},
            {"op": "add_seam", "prev": "b", "next": "c"},
        ],
    )
    assert second["state"]["seams"] == [{"prev": "b", "next": "c"}]


def test_whole_commit_rolled_back_when_one_op_invalid(tmp_db):
    volume = make_volume([leaf("a", "甲"), leaf("b", "乙"), leaf("c", "丙")])
    before = store.load_volume(volume["id"])
    with pytest.raises(store.ConflictError):
        store.commit(
            volume["id"],
            volume["revision"],
            [
                {"op": "add_seam", "prev": "a", "next": "b"},
                {"op": "add_seam", "prev": "a", "next": "c"},  # 分叉
            ],
        )
    after = store.load_volume(volume["id"])
    assert after["state"] == before["state"]
    assert after["revision"] == before["revision"]


def test_new_leaf_and_seam_in_one_commit(tmp_db):
    volume = make_volume([leaf("a", "甲", 4)])
    result = store.commit(
        volume["id"],
        volume["revision"],
        [
            {"op": "add_leaf", "temp_id": "tmp1", "label": "乙", "code": 5},
            {"op": "add_seam", "prev": "a", "next": "tmp1"},
        ],
    )
    labels = {l["label"]: l["id"] for l in result["state"]["leaves"]}
    assert result["state"]["seams"] == [{"prev": "a", "next": labels["乙"]}]
    assert result["analysis"]["ok"]


def test_duplicate_label_from_concurrent_adds_rejected(tmp_db):
    volume = make_volume([leaf("a", "甲")])
    base = volume["revision"]
    store.commit(volume["id"], base, [{"op": "add_leaf", "label": "乙"}])
    with pytest.raises(store.ConflictError):
        store.commit(volume["id"], base, [{"op": "add_leaf", "label": "乙"}])
    assert len(store.load_volume(volume["id"])["state"]["leaves"]) == 2


def test_identical_replay_is_idempotent(tmp_db):
    volume = make_volume([leaf("a", "甲"), leaf("b", "乙")])
    base = volume["revision"]
    store.commit(volume["id"], base, [{"op": "add_seam", "prev": "a", "next": "b"}])
    # 窗口 2 的草稿恰好也是同一道缝：视为同一意图
    result = store.commit(volume["id"], base, [{"op": "add_seam", "prev": "a", "next": "b"}])
    assert result["state"]["seams"] == [{"prev": "a", "next": "b"}]


def test_stable_leaf_id_from_client_is_preserved(tmp_db):
    """前端"先录新叶再缝接"整笔提交时，新叶 id 必须按草稿里的稳定值落库。"""
    volume = make_volume([leaf("a", "甲", 4)])
    result = store.commit(
        volume["id"],
        volume["revision"],
        [
            {"op": "add_leaf", "id": "lf_fixed01", "label": "乙", "code": 5},
            {"op": "add_seam", "prev": "a", "next": "lf_fixed01"},
        ],
    )
    ids = {l["label"]: l["id"] for l in result["state"]["leaves"]}
    assert ids["乙"] == "lf_fixed01"
    assert result["state"]["seams"] == [{"prev": "a", "next": "lf_fixed01"}]


def test_connections_are_closed(tmp_db):
    """反复读写不应累积打开的文件描述符。"""
    import os

    volume = make_volume([leaf("a", "甲")])
    fd_dir = "/proc/self/fd"
    if not os.path.isdir(fd_dir):
        pytest.skip("no /proc")
    before = len(os.listdir(fd_dir))
    for _ in range(30):
        store.load_volume(volume["id"])
        store.list_commits(volume["id"])
    after = len(os.listdir(fd_dir))
    assert after <= before + 2, (before, after)


def test_bad_seam_arguments_rejected_clearly(tmp_db):
    volume = make_volume([leaf("a", "甲")])
    for op in (
        {"op": "add_seam", "prev": None, "next": "a"},
        {"op": "add_seam", "prev": "a"},
        {"op": "remove_seam", "prev": "a", "next": None},
    ):
        with pytest.raises(store.ConflictError) as excinfo:
            store.commit(volume["id"], volume["revision"], [op])
        types = {c["type"] for c in excinfo.value.conflicts}
        assert "bad_op" in types, (op, types)
        assert "cycle" not in types, op
