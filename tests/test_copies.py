import pytest

from assembly import copies, domain, store


def quote(institution, start, end, price):
    return {"institution": institution, "start": start, "end": end, "price": price}


# ---------------------------------------------------------------------------
# 报价校验
# ---------------------------------------------------------------------------


def test_normalize_quotes_accepts_digits_and_strips_names():
    quotes, errors = copies.normalize_quotes(
        [quote(" 甲馆 ", " 3 ", "5", "12")]
    )
    assert not errors
    assert quotes == [{"institution": "甲馆", "start": 3, "end": 5, "price": 12}]


def test_normalize_quotes_rejects_more_than_18():
    quotes, errors = copies.normalize_quotes(
        [quote(f"馆{i}", i, i, 1) for i in range(1, 20)]
    )
    assert quotes == []
    assert errors[0]["type"] == copies.TOO_MANY_QUOTES


def test_normalize_quotes_accepts_exactly_18():
    raw = [quote(f"馆{i}", i, i, 1) for i in range(1, 19)]
    quotes, errors = copies.normalize_quotes(raw)
    assert not errors
    assert len(quotes) == 18


@pytest.mark.parametrize(
    "bad, kind",
    [
        ({"institution": "", "start": 2, "end": 3, "price": 5}, copies.INVALID_INSTITUTION),
        ({"institution": "甲", "start": 0, "end": 3, "price": 5}, copies.INVALID_START),
        ({"institution": "甲", "start": 2, "end": 0, "price": 5}, copies.INVALID_END),
        ({"institution": "甲", "start": 4, "end": 2, "price": 5}, copies.INVALID_RANGE),
        ({"institution": "甲", "start": 2, "end": 3, "price": -1}, copies.INVALID_PRICE),
        ({"institution": "甲", "start": 2, "end": 3, "price": "x"}, copies.INVALID_PRICE),
    ],
)
def test_normalize_quotes_rejects_bad_fields(bad, kind):
    quotes, errors = copies.normalize_quotes([bad])
    assert quotes == []
    assert errors[0]["type"] == kind


# ---------------------------------------------------------------------------
# 区间核算
# ---------------------------------------------------------------------------


def test_range_counter_counts_without_enumerating():
    counter = copies.RangeCounter([(2, 5), (10, 11)])
    assert counter.count(1, 3) == 2  # 2,3
    assert counter.count(4, 10) == 3  # 4,5,10
    assert counter.count(14, 20) == 0
    assert counter.count(1, 11) == 6


def test_complement_and_merge():
    merged = copies.merge_intervals([(3, 5), (4, 7), (10, 11)])
    assert merged == [(3, 7), (10, 11)]
    assert copies.complement(merged, 1, 12) == [(1, 2), (8, 9), (12, 12)]


# ---------------------------------------------------------------------------
# 挑选
# ---------------------------------------------------------------------------


def make_plan(occupied, apps, quotes, last_code=12, budget=100):
    return copies.build_plan(
        volume_id=1,
        last_code=last_code,
        budget=budget,
        occupied_codes=occupied,
        applications=apps,
        quotes=quotes,
    )


def test_excludes_arranged_and_applied_codes_from_scope():
    plan = make_plan([1, 2, 9, 12], [], [quote("甲", 2, 12, 10)])
    assert plan["missing_ranges"] == [[3, 8], [10, 11]]
    assert plan["missing_count"] == 8
    # 报价整段 2–12 共 11 叶，其中已排定的 2、9、12 不算
    assert plan["quotes"][0]["missing_count"] == 8


def test_applied_ranges_are_excluded_and_spend_from_budget():
    first = {"id": 1, "amount": 20, "selected": [quote("乙", 6, 8, 20)]}
    plan = make_plan([1, 12], [first], [quote("甲", 3, 11, 20)], budget=60)
    assert plan["balance"] == 40
    assert plan["applied_ranges"] == [[6, 8]]
    assert plan["missing_ranges"] == [[2, 5], [9, 11]]
    assert plan["quotes"][0]["missing_count"] == 6


def test_overlapping_quotes_count_once_and_cheapest_tiebreak():
    quotes = [quote("甲", 2, 5, 10), quote("乙", 4, 7, 10), quote("丙", 6, 9, 10)]
    plan = make_plan([], [], quotes, last_code=10, budget=30)
    selection = plan["selection"]
    # 首尾两份就能补满 2–9 共 8 叶，只花 20；三份全选要 30，补叶数不变。
    assert selection["filled_count"] == 8
    assert selection["amount"] == 20
    assert selection["indices"] == [0, 2]
    assert selection["covered_ranges"] == [[2, 9]]


def test_same_count_prefers_lowest_price():
    # 两个方案都能补 4 叶：报价 1+2（重叠算一次）花 20；报价 3 单独花 10。
    quotes = [
        quote("甲", 2, 3, 12),
        quote("乙", 3, 5, 8),
        quote("丙", 2, 5, 10),
    ]
    plan = make_plan([], [], quotes, last_code=6, budget=50)
    selection = plan["selection"]
    assert selection["filled_count"] == 4
    assert selection["amount"] == 10
    assert selection["indices"] == [2]


def test_budget_limit_skips_too_expensive_quote():
    quotes = [quote("甲", 2, 9, 100), quote("乙", 2, 5, 8), quote("丙", 6, 9, 8)]
    plan = make_plan([], [], quotes, last_code=10, budget=20)
    assert plan["selection"]["indices"] == [1, 2]
    assert plan["selection"]["filled_count"] == 8
    assert plan["selection"]["amount"] == 16


def test_no_affordable_quote_gives_no_selection():
    plan = make_plan([], [], [quote("甲", 2, 5, 50)], last_code=10, budget=10)
    assert plan["selection"] is None
    assert plan["balance"] == 10


def test_quote_outside_volume_has_no_missing_leaves():
    plan = make_plan([], [], [quote("甲", 15, 20, 5)], last_code=10, budget=10)
    assert plan["quotes"][0]["missing_count"] == 0
    assert plan["selection"] is None


def test_plan_token_changes_when_scope_changes():
    base = make_plan([1, 12], [], [quote("甲", 2, 8, 9)], budget=30)
    changed = make_plan([1, 2, 12], [], [quote("甲", 2, 8, 9)], budget=30)
    assert base["plan_token"] != changed["plan_token"]
    assert base["plan_token"] == make_plan(
        [1, 12], [], [quote("甲", 2, 8, 9)], budget=30
    )["plan_token"]


# ---------------------------------------------------------------------------
# 存储 / 复核 / 幂等
# ---------------------------------------------------------------------------


@pytest.fixture()
def tmp_db(tmp_path, monkeypatch):
    monkeypatch.setenv("ASSEMBLY_DB", str(tmp_path / "copies.db"))
    store.init_db()


def make_volume():
    return store.create_volume(
        "补配测试卷",
        {
            "leaves": [
                {"id": "a", "label": "甲", "code": 1},
                {"id": "b", "label": "乙", "code": 12},
            ],
            "seams": [],
        },
    )


def plan_quotes(volume_id, quotes):
    with store.db() as conn:
        return store.copy_plan(conn, volume_id, quotes)


def confirm(volume_id, quotes, indices, token):
    return store.confirm_copy_application(volume_id, quotes, indices, token)


def test_confirm_requires_settings(tmp_db):
    volume = make_volume()
    quotes, _ = copies.normalize_quotes([quote("甲", 2, 8, 9)])
    with pytest.raises(store.ConflictError) as excinfo:
        confirm(volume["id"], quotes, [0], "token")
    assert excinfo.value.conflicts[0]["type"] == "recompute_needed"


def test_confirm_and_duplicate_returns_original(tmp_db):
    volume = make_volume()
    store.save_copy_settings(volume["id"], 12, 60)
    quotes, _ = copies.normalize_quotes(
        [quote("甲", 2, 5, 10), quote("乙", 6, 11, 20)]
    )
    plan = plan_quotes(volume["id"], quotes)
    assert plan["selection"]["indices"] == [0, 1]
    token = plan["plan_token"]
    first = confirm(volume["id"], quotes, [0, 1], token)
    assert first is not None
    assert first["duplicate"] is False
    assert first["amount"] == 30
    # 同一套报价再确认一次：只回原单，不再扣预算
    again = confirm(volume["id"], quotes, [0, 1], token)
    assert again["duplicate"] is True
    assert again["id"] == first["id"]
    apps = store.load_copy_applications(volume["id"])
    assert len(apps) == 1


def test_confirm_rejects_stale_token_after_scope_change(tmp_db):
    volume = make_volume()
    store.save_copy_settings(volume["id"], 12, 60)
    quotes, _ = copies.normalize_quotes([quote("甲", 2, 5, 10)])
    plan = plan_quotes(volume["id"], quotes)
    token = plan["plan_token"]
    # 另一窗口先排定叶码 3，可补区间已变
    store.commit(
        volume["id"],
        volume["revision"],
        [{"op": "update_leaf", "id": "b", "code": 3}],
    )
    with pytest.raises(store.ConflictError) as excinfo:
        confirm(volume["id"], quotes, [0], token)
    assert excinfo.value.conflicts[0]["type"] == "recompute_needed"
    assert store.load_copy_applications(volume["id"]) == []

    # 按最新依据重算后可以入账，覆盖范围已经避开叶码 3
    fresh = plan_quotes(volume["id"], quotes)
    assert fresh["missing_ranges"] == [[2, 2], [4, 12]]
    assert fresh["selection"]["covered_ranges"] == [[2, 2], [4, 5]]
    result = confirm(volume["id"], quotes, [0], fresh["plan_token"])
    assert result["duplicate"] is False
    assert result["covered_ranges"] == [[2, 2], [4, 5]]


def test_confirm_rejects_when_balance_insufficient(tmp_db):
    volume = make_volume()
    store.save_copy_settings(volume["id"], 12, 50)
    quotes, _ = copies.normalize_quotes([quote("甲", 2, 11, 30)])
    plan = plan_quotes(volume["id"], quotes)
    # 另一笔申请先花掉预算
    first_quotes, _ = copies.normalize_quotes([quote("乙", 2, 4, 30)])
    first_plan = plan_quotes(volume["id"], first_quotes)
    confirm(volume["id"], first_quotes, first_plan["selection"]["indices"], first_plan["plan_token"])

    with pytest.raises(store.ConflictError) as excinfo:
        confirm(volume["id"], quotes, [0], plan["plan_token"])
    assert excinfo.value.conflicts[0]["type"] == "recompute_needed"
    # 已发申请照旧
    apps = store.load_copy_applications(volume["id"])
    assert len(apps) == 1
    fresh = plan_quotes(volume["id"], quotes)
    assert fresh["balance"] == 20
    assert fresh["selection"] is None


def test_applications_survive_reload_and_are_scoped_to_volume(tmp_db):
    volume = make_volume()
    store.save_copy_settings(volume["id"], 12, 60)
    quotes, _ = copies.normalize_quotes([quote("甲", 2, 5, 10)])
    plan = plan_quotes(volume["id"], quotes)
    confirm(volume["id"], quotes, [0], plan["plan_token"])
    other = make_volume()
    assert len(store.load_copy_applications(volume["id"])) == 1
    assert store.load_copy_applications(other["id"]) == []


def test_huge_volume_computed_by_ranges_not_per_code():
    """末叶码很大时仍按区间核算，不逐号铺表。"""
    plan = make_plan(
        [], [], [quote("甲", 5_000_000, 5_000_009, 3)],
        last_code=1_000_000_000, budget=10,
    )
    assert plan["missing_count"] == 1_000_000_000
    assert plan["quotes"][0]["missing_count"] == 10
    assert plan["selection"]["filled_count"] == 10
    assert plan["selection"]["covered_ranges"] == [[5_000_000, 5_000_009]]


def test_adjacent_applied_ranges_merge_into_one_gap():
    first = {"id": 1, "amount": 10, "selected": [quote("甲", 2, 4, 10)]}
    second = {"id": 2, "amount": 10, "selected": [quote("乙", 5, 7, 10)]}
    plan = make_plan([1, 12], [first, second], [quote("丙", 2, 10, 20)], budget=100)
    assert plan["applied_ranges"] == [[2, 7]]
    assert plan["missing_ranges"] == [[8, 11]]


def test_concurrent_duplicate_confirm_records_once(tmp_db):
    import threading

    volume = make_volume()
    store.save_copy_settings(volume["id"], 12, 60)
    quotes, _ = copies.normalize_quotes([quote("甲", 2, 11, 20)])
    plan = plan_quotes(volume["id"], quotes)
    token = plan["plan_token"]
    results: list[dict] = []
    barrier = threading.Barrier(6)

    def worker():
        barrier.wait()
        try:
            results.append(
                confirm(volume["id"], quotes, [0], token)
            )
        except store.ConflictError as exc:
            results.append({"error": str(exc)})

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    ids = {result["id"] for result in results if "id" in result}
    assert len(ids) == 1, results
    assert sum(1 for result in results if result.get("duplicate") is False) == 1
    assert len(store.load_copy_applications(volume["id"])) == 1
