import threading

import pytest

from assembly import store
from assembly.app import create_app


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("ASSEMBLY_DB", str(tmp_path / "web.db"))
    store.init_db()
    app = create_app({"TESTING": True})
    with app.test_client() as c:
        yield c


def create(client, leaves):
    state = {"leaves": leaves, "seams": []}
    volume = store.create_volume("网页测试卷", state)
    return volume


def commit(client, volume_id, revision, ops):
    return client.post(
        f"/api/volumes/{volume_id}/commit",
        json={"base_revision": revision, "ops": ops},
    )


def test_pages_render(client):
    home = client.get("/")
    assert home.status_code == 200
    assert "散叶拼册".encode() in home.data

    volume = create(client, [{"id": "a", "label": "甲", "code": 2}])
    page = client.get(f"/volumes/{volume['id']}")
    assert page.status_code == 200
    assert "叶串".encode() in page.data
    assert client.get("/volumes/9999").status_code == 404


def test_api_volume_shape(client):
    volume = create(
        client,
        [
            {"id": "a", "label": "甲", "code": 2},
            {"id": "b", "label": "乙", "code": 3},
        ],
    )
    store.commit(volume["id"], volume["revision"], [{"op": "add_seam", "prev": "a", "next": "b"}])
    body = client.get(f"/api/volumes/{volume['id']}").get_json()
    assert body["revision"] == 2
    assert body["analysis"]["ok"] is True
    assert body["analysis"]["chains"][0]["leaves"][1]["display_code"] == 3
    assert body["commits"][0]["revision"] == 2


def test_commit_endpoint_success_and_validation(client):
    volume = create(client, [{"id": "a", "label": "甲", "code": 2}])
    response = commit(client, volume["id"], volume["revision"], [
        {"op": "update_leaf", "id": "a", "code": 5}
    ])
    assert response.status_code == 200
    body = response.get_json()
    assert body["revision"] == 2
    assert body["state"]["leaves"][0]["code"] == 5

    bad = client.post(f"/api/volumes/{volume['id']}/commit", json={"ops": []})
    assert bad.status_code == 400

    empty = commit(client, volume["id"], 2, [])
    assert empty.status_code == 400


def test_conflict_endpoint_returns_saved_state(client):
    volume = create(
        client,
        [{"id": "a", "label": "甲"}, {"id": "b", "label": "乙"}],
    )
    base = volume["revision"]
    assert commit(client, volume["id"], base, [
        {"op": "update_leaf", "id": "a", "code": 4}
    ]).status_code == 200

    response = commit(client, volume["id"], base, [
        {"op": "update_leaf", "id": "b", "code": 4}
    ])
    assert response.status_code == 409
    body = response.get_json()
    assert body["error"] == "conflict"
    assert any(c["type"] == "code_collision" for c in body["conflicts"])
    assert body["revision"] == 2
    # 已保存的册序：a 仍是 4，b 仍无码
    codes = {l["id"]: l["code"] for l in body["state"]["leaves"]}
    assert codes == {"a": 4, "b": None}
    assert body["analysis"]["ok"] is True


def test_preview_does_not_persist(client):
    volume = create(client, [{"id": "a", "label": "甲"}])
    response = client.post(
        f"/api/volumes/{volume['id']}/preview",
        json={"base_revision": volume["revision"], "ops": [
            {"op": "add_leaf", "label": "乙", "code": 3}
        ]},
    )
    assert response.status_code == 200
    body = response.get_json()
    assert body["ok"] is True
    assert len(body["state"]["leaves"]) == 2
    stored = store.load_volume(volume["id"])
    assert len(stored["state"]["leaves"]) == 1
    assert stored["revision"] == 1


def test_two_windows_same_code_race_real_threads(client):
    """两个窗口真正并发提交会占同一叶码的改动：只允许一笔落库。"""
    volume = create(
        client,
        [
            {"id": "a", "label": "甲", "code": 10},
            {"id": "b", "label": "乙"},
            {"id": "c", "label": "丙"},
        ],
    )
    base = volume["revision"]
    results = {}
    barrier = threading.Barrier(2)

    def window(name, leaf_id):
        local = app_client()
        barrier.wait()
        response = local.post(
            f"/api/volumes/{volume['id']}/commit",
            json={
                "base_revision": base,
                "ops": [{"op": "update_leaf", "id": leaf_id, "code": 21}],
            },
        )
        results[name] = (response.status_code, response.get_json())

    app = create_app({"TESTING": True})
    # 每线程独立 client，模拟两个浏览器窗口
    def app_client():
        return app.test_client()

    threads = [
        threading.Thread(target=window, args=("w1", "b")),
        threading.Thread(target=window, args=("w2", "c")),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    statuses = sorted(code for code, _ in results.values())
    assert statuses == [200, 409], results
    stored = store.load_volume(volume["id"])
    codes = {l["id"]: l["code"] for l in stored["state"]["leaves"]}
    assert list(codes.values()).count(21) == 1
    assert stored["revision"] == 2
