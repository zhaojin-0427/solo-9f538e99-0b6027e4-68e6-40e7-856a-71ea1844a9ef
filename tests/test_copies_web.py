import json

import pytest

from assembly import copies, store
from assembly.app import create_app


@pytest.fixture()
def env(tmp_path, monkeypatch):
    db_path = tmp_path / "web-copies.db"
    monkeypatch.setenv("ASSEMBLY_DB", str(db_path))
    store.init_db()
    app = create_app({"TESTING": True})
    with app.test_client() as client:
        yield client, app, db_path


def make_volume(client):
    state = {
        "leaves": [
            {"id": "a", "label": "甲", "code": 1},
            {"id": "b", "label": "乙", "code": 3},
            {"id": "c", "label": "丙"},
        ],
        "seams": [],
    }
    response = client.post("/api/volumes", json={"name": "补配网页卷", "state": state})
    assert response.status_code == 201
    return response.get_json()


def quote(institution, start, end, price):
    return {"institution": institution, "start": start, "end": end, "price": price}


def test_copies_page_and_volume_link(env):
    client, _, _ = env
    volume = make_volume(client)
    page = client.get(f"/volumes/{volume['id']}/copies")
    assert page.status_code == 200
    assert "补配影印".encode() in page.data
    assert "每批最多".encode() in page.data
    volume_page = client.get(f"/volumes/{volume['id']}")
    assert f"/volumes/{volume['id']}/copies".encode() in volume_page.data
    assert client.get("/volumes/9999/copies").status_code == 404


def test_volume_page_shows_copy_summary_and_link(env):
    client, _, _ = env
    volume = make_volume(client)
    page = client.get(f"/volumes/{volume['id']}")
    assert "尚未设应有末叶码与总预算".encode() in page.data
    client.post(
        f"/api/volumes/{volume['id']}/copy-settings",
        json={"last_code": 12, "budget": 60},
    )
    page = client.get(f"/volumes/{volume['id']}")
    assert "应有末叶码".encode() in page.data
    assert 'class="mono">12<'.encode() in page.data
    assert 'class="mono">60<'.encode() in page.data


def test_settings_api_validation_and_save(env):
    client, _, _ = env
    volume = make_volume(client)
    bad = client.post(
        f"/api/volumes/{volume['id']}/copy-settings",
        json={"last_code": 0, "budget": 10},
    )
    assert bad.status_code == 400
    bad = client.post(
        f"/api/volumes/{volume['id']}/copy-settings",
        json={"last_code": 12, "budget": -1},
    )
    assert bad.status_code == 400
    ok = client.post(
        f"/api/volumes/{volume['id']}/copy-settings",
        json={"last_code": "12", "budget": "50"},
    )
    assert ok.status_code == 200
    body = ok.get_json()
    assert body["settings"]["last_code"] == 12
    assert body["settings"]["budget"] == 50
    state = client.get(f"/api/volumes/{volume['id']}/copies").get_json()
    assert state["settings"]["budget"] == 50
    assert state["plan"]["missing_ranges"] == [[2, 2], [4, 12]]


def test_plan_uses_inferred_codes_and_returns_ranges(env):
    client, _, _ = env
    volume = make_volume(client)
    # 先把 甲(1) → 丙 → 乙(3) 接成串，丙被推定为 2
    response = client.post(
        f"/api/volumes/{volume['id']}/commit",
        json={
            "base_revision": volume["revision"],
            "ops": [
                {"op": "add_seam", "prev": "a", "next": "c"},
                {"op": "add_seam", "prev": "c", "next": "b"},
            ],
        },
    )
    assert response.status_code == 200
    client.post(
        f"/api/volumes/{volume['id']}/copy-settings",
        json={"last_code": 12, "budget": 100},
    )
    plan = client.post(
        f"/api/volumes/{volume['id']}/copies/plan",
        json={"quotes": [quote("甲馆", 2, 6, 20), quote("乙馆", 3, 11, 30)]},
    ).get_json()["plan"]
    # 已排定推定叶码 2（丙）也被扣除，缺叶只剩 4–12
    assert plan["missing_ranges"] == [[4, 12]]
    assert plan["arranged_ranges"] == [[1, 3]]
    assert plan["quotes"][1]["missing_count"] == 8
    assert plan["selection"]["indices"] == [1]
    assert plan["selection"]["amount"] == 30
    assert plan["selection"]["covered_ranges"] == [[4, 11]]


def test_plan_rejects_more_than_18_quotes(env):
    client, _, _ = env
    volume = make_volume(client)
    response = client.post(
        f"/api/volumes/{volume['id']}/copies/plan",
        json={"quotes": [quote(f"馆{i}", i, i, 1) for i in range(1, 20)]},
    )
    assert response.status_code == 400
    body = response.get_json()
    assert body["error"] == "invalid_quotes"
    assert body["errors"][0]["type"] == "too_many_quotes"


def test_plan_requires_settings(env):
    client, _, _ = env
    volume = make_volume(client)
    response = client.post(
        f"/api/volumes/{volume['id']}/copies/plan",
        json={"quotes": [quote("甲", 2, 5, 10)]},
    )
    assert response.status_code == 400
    assert response.get_json()["error"] == "settings_missing"


def test_confirm_flow_and_duplicate_and_persistence(env):
    client, app, db_path = env
    volume = make_volume(client)
    client.post(
        f"/api/volumes/{volume['id']}/copy-settings",
        json={"last_code": 12, "budget": 60},
    )
    quotes = [quote("甲馆", 2, 5, 10), quote("乙馆", 6, 11, 20)]
    plan = client.post(
        f"/api/volumes/{volume['id']}/copies/plan", json={"quotes": quotes}
    ).get_json()["plan"]
    first = client.post(
        f"/api/volumes/{volume['id']}/copies/confirm",
        json={
            "quotes": quotes,
            "selected": plan["selection"]["indices"],
            "plan_token": plan["plan_token"],
        },
    )
    assert first.status_code == 200
    body = first.get_json()
    assert body["ok"] is True
    assert body["duplicate"] is False
    assert body["application"]["amount"] == 30
    assert body["application"]["covered_ranges"] == [[2, 2], [4, 11]]

    # 同一套再确认：返回原单，不再记一笔
    again = client.post(
        f"/api/volumes/{volume['id']}/copies/confirm",
        json={
            "quotes": quotes,
            "selected": plan["selection"]["indices"],
            "plan_token": plan["plan_token"],
        },
    )
    assert again.status_code == 200
    assert again.get_json()["duplicate"] is True
    assert again.get_json()["application"]["id"] == body["application"]["id"]

    # 模拟重启：同一 DB 上新建 app，已发申请仍可查
    fresh_app = create_app({"TESTING": True})
    with fresh_app.test_client() as fresh:
        state = fresh.get(f"/api/volumes/{volume['id']}/copies").get_json()
        assert len(state["applications"]) == 1
        assert state["applications"][0]["amount"] == 30
        page = fresh.get(f"/volumes/{volume['id']}/copies")
        assert page.status_code == 200
        application_id = body["application"]["id"]
        assert ('"id": %d' % application_id).encode() not in page.data  # 由前端渲染
        # 已发申请已扣除，可补范围随之收缩（只剩末叶 12 未覆盖）
        assert state["plan"]["missing_ranges"] == [[12, 12]]
        assert state["plan"]["balance"] == 30


def test_confirm_requires_recompute_after_scope_change(env):
    client, _, _ = env
    volume = make_volume(client)
    client.post(
        f"/api/volumes/{volume['id']}/copy-settings",
        json={"last_code": 12, "budget": 60},
    )
    quotes = [quote("甲馆", 2, 5, 10)]
    plan = client.post(
        f"/api/volumes/{volume['id']}/copies/plan", json={"quotes": quotes}
    ).get_json()["plan"]
    # 试算之后，另一窗口改了册序：可补区间变了
    commit = client.post(
        f"/api/volumes/{volume['id']}/commit",
        json={
            "base_revision": volume["revision"],
            "ops": [{"op": "update_leaf", "id": "b", "code": 4}],
        },
    )
    assert commit.status_code == 200
    response = client.post(
        f"/api/volumes/{volume['id']}/copies/confirm",
        json={
            "quotes": quotes,
            "selected": plan["selection"]["indices"],
            "plan_token": plan["plan_token"],
        },
    )
    assert response.status_code == 409
    body = response.get_json()
    assert body["conflicts"][0]["type"] == "recompute_needed"
    assert "重算" in body["message"]
    assert body["applications"] == []

    # 按最新册序重算，范围已变化，照新结果可以入账
    fresh = client.post(
        f"/api/volumes/{volume['id']}/copies/plan", json={"quotes": quotes}
    ).get_json()["plan"]
    assert fresh["missing_ranges"] == [[2, 3], [5, 12]]
    assert fresh["plan_token"] != plan["plan_token"]
    confirmed = client.post(
        f"/api/volumes/{volume['id']}/copies/confirm",
        json={
            "quotes": quotes,
            "selected": fresh["selection"]["indices"],
            "plan_token": fresh["plan_token"],
        },
    )
    assert confirmed.status_code == 200
    assert confirmed.get_json()["application"]["covered_ranges"] == [[2, 3], [5, 5]]


def test_confirm_insufficient_balance_keeps_existing_applications(env):
    client, _, _ = env
    volume = make_volume(client)
    client.post(
        f"/api/volumes/{volume['id']}/copy-settings",
        json={"last_code": 12, "budget": 40},
    )
    quotes = [quote("甲馆", 2, 11, 30)]
    plan = client.post(
        f"/api/volumes/{volume['id']}/copies/plan", json={"quotes": quotes}
    ).get_json()["plan"]
    # 另一笔先花掉 30，余额只剩 10
    other = [quote("乙馆", 2, 3, 30)]
    other_plan = client.post(
        f"/api/volumes/{volume['id']}/copies/plan", json={"quotes": other}
    ).get_json()["plan"]
    assert client.post(
        f"/api/volumes/{volume['id']}/copies/confirm",
        json={
            "quotes": other,
            "selected": other_plan["selection"]["indices"],
            "plan_token": other_plan["plan_token"],
        },
    ).status_code == 200

    response = client.post(
        f"/api/volumes/{volume['id']}/copies/confirm",
        json={
            "quotes": quotes,
            "selected": plan["selection"]["indices"],
            "plan_token": plan["plan_token"],
        },
    )
    assert response.status_code == 409
    body = response.get_json()
    assert body["conflicts"][0]["type"] == "recompute_needed"
    assert len(body["applications"]) == 1  # 已发申请照旧

    fresh = client.post(
        f"/api/volumes/{volume['id']}/copies/plan", json={"quotes": quotes}
    ).get_json()["plan"]
    assert fresh["balance"] == 10
    assert fresh["selection"] is None
    # 没有可确认的最优组时，确认直接被拒
    rejected = client.post(
        f"/api/volumes/{volume['id']}/copies/confirm",
        json={"quotes": quotes, "selected": [0], "plan_token": fresh["plan_token"]},
    )
    assert rejected.status_code == 409
    assert rejected.get_json()["conflicts"][0]["type"] == "insufficient_balance"


def test_confirm_validates_selection_and_token(env):
    client, _, _ = env
    volume = make_volume(client)
    client.post(
        f"/api/volumes/{volume['id']}/copy-settings",
        json={"last_code": 12, "budget": 50},
    )
    quotes = [quote("甲", 2, 5, 10)]
    bad_index = client.post(
        f"/api/volumes/{volume['id']}/copies/confirm",
        json={"quotes": quotes, "selected": [5], "plan_token": "x"},
    )
    assert bad_index.status_code == 400
    no_token = client.post(
        f"/api/volumes/{volume['id']}/copies/confirm",
        json={"quotes": quotes, "selected": [0]},
    )
    assert no_token.status_code == 400
    stale = client.post(
        f"/api/volumes/{volume['id']}/copies/confirm",
        json={"quotes": quotes, "selected": [0], "plan_token": "not-a-real-token"},
    )
    assert stale.status_code == 409
    assert stale.get_json()["conflicts"][0]["type"] == "recompute_needed"


def test_confirm_rejects_when_state_invalid(env):
    client, _, _ = env
    volume = make_volume(client)
    client.post(
        f"/api/volumes/{volume['id']}/copy-settings",
        json={"last_code": 12, "budget": 60},
    )
    quotes = [quote("甲馆", 2, 5, 10)]
    plan = client.post(
        f"/api/volumes/{volume['id']}/copies/plan", json={"quotes": quotes}
    ).get_json()["plan"]
    assert plan["state_ok"] is True
    bad_state = {
        "leaves": [
            {"id": "x", "label": "子", "code": 2},
            {"id": "y", "label": "丑", "code": 2},
        ],
        "seams": [],
    }
    # 建卷会整笔拒绝非法初始散叶；改为建合法卷再直接改库制造非法快照
    bad_volume = client.post(
        "/api/volumes",
        json={
            "name": "坏册序卷",
            "state": {
                "leaves": [
                    {"id": "x", "label": "子", "code": 2},
                    {"id": "y", "label": "丑"},
                ],
                "seams": [],
            },
        },
    ).get_json()
    client.post(
        f"/api/volumes/{bad_volume['id']}/copy-settings",
        json={"last_code": 12, "budget": 60},
    )
    # 直接改库制造撞号（模拟旧数据或外部写入），确认时应被拒
    with store.db() as conn:
        with store.immediate(conn):
            conn.execute(
                "UPDATE volumes SET state = ? WHERE id = ?",
                (json.dumps(bad_state, ensure_ascii=False), bad_volume["id"]),
            )
    bad_quotes = [quote("甲馆", 3, 5, 10)]
    bad_plan = client.post(
        f"/api/volumes/{bad_volume['id']}/copies/plan", json={"quotes": bad_quotes}
    ).get_json()["plan"]
    assert bad_plan["state_ok"] is False
    response = client.post(
        f"/api/volumes/{bad_volume['id']}/copies/confirm",
        json={
            "quotes": bad_quotes,
            "selected": bad_plan["selection"]["indices"],
            "plan_token": bad_plan["plan_token"],
        },
    )
    assert response.status_code == 409
    assert response.get_json()["conflicts"][0]["reason"] == "state_invalid"
    assert response.get_json()["applications"] == []


def test_applications_scoped_per_volume(env):
    client, _, _ = env
    volume = make_volume(client)
    other = make_volume(client)
    client.post(
        f"/api/volumes/{volume['id']}/copy-settings",
        json={"last_code": 12, "budget": 50},
    )
    quotes = [quote("甲", 2, 5, 10)]
    plan = client.post(
        f"/api/volumes/{volume['id']}/copies/plan", json={"quotes": quotes}
    ).get_json()["plan"]
    client.post(
        f"/api/volumes/{volume['id']}/copies/confirm",
        json={
            "quotes": quotes,
            "selected": plan["selection"]["indices"],
            "plan_token": plan["plan_token"],
        },
    )
    assert client.get(f"/api/volumes/{other['id']}/copies").get_json()["applications"] == []
