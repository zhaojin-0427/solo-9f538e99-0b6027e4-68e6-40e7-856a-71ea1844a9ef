"""拼册网页入口。

路由：
  GET  /                          卷列表
  POST /volumes                   新建一卷
  GET  /volumes/<id>              拼册工作台（每个浏览器窗口独立持有一份待提交改动）
  GET  /api/volumes/<id>          取最新册序
  POST /api/volumes/<id>/commit   提交一组改动（base_revision + ops）
  POST /volumes/<id>/delete       删除一卷
"""

from __future__ import annotations

import os

from flask import Flask, jsonify, redirect, render_template, request, url_for

from . import domain, store


def create_app(test_config: dict | None = None) -> Flask:
    app = Flask(__name__)
    if test_config:
        app.config.update(test_config)

    store.init_db()

    @app.get("/")
    def index():
        return render_template(
            "index.html",
            volumes=store.list_volumes(),
        )

    @app.post("/volumes")
    def create():
        name = request.form.get("name", "")
        volume = store.create_volume(name)
        return redirect(url_for("volume_page", volume_id=volume["id"]))

    @app.post("/api/volumes")
    def api_create():
        """以 JSON 建卷，可带初始散叶（便于导入散叶清单或脚本化核对）。"""
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "bad_request", "message": "必须是 JSON 对象"}), 400
        state = payload.get("state")
        if state is not None and not isinstance(state, dict):
            return jsonify({"error": "bad_request", "message": "state 格式无效"}), 400
        try:
            volume = store.create_volume(payload.get("name", ""), state)
        except store.ConflictError as exc:
            return (
                jsonify(
                    {
                        "error": "conflict",
                        "message": "初始散叶未通过校验：" + domain.describe_violations(exc.conflicts),
                        "conflicts": exc.conflicts,
                    }
                ),
                409,
            )
        return (
            jsonify(
                {
                    "id": volume["id"],
                    "name": volume["name"],
                    "revision": volume["revision"],
                    "state": volume["state"],
                    "analysis": domain.analyze(volume["state"]),
                }
            ),
            201,
        )

    @app.post("/volumes/<int:volume_id>/delete")
    def delete(volume_id: int):
        store.delete_volume(volume_id)
        return redirect(url_for("index"))

    @app.get("/volumes/<int:volume_id>")
    def volume_page(volume_id: int):
        volume = store.load_volume(volume_id)
        if volume is None:
            return render_template("missing.html"), 404
        return render_template(
            "volume.html",
            volume=volume,
            commits=store.list_commits(volume_id),
        )

    @app.get("/api/volumes/<int:volume_id>")
    def api_volume(volume_id: int):
        volume = store.load_volume(volume_id)
        if volume is None:
            return jsonify({"error": "not_found", "message": "这一卷不存在"}), 404
        return jsonify(
            {
                "volume": {"id": volume["id"], "name": volume["name"]},
                "revision": volume["revision"],
                "state": volume["state"],
                "analysis": domain.analyze(volume["state"]),
                "commits": store.list_commits(volume_id),
            }
        )

    @app.post("/api/volumes/<int:volume_id>/commit")
    def api_commit(volume_id: int):
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return (
                jsonify(
                    {
                        "error": "bad_request",
                        "message": "提交内容必须是 JSON 对象",
                    }
                ),
                400,
            )
        base_revision = payload.get("base_revision")
        ops = payload.get("ops")
        if (
            not isinstance(base_revision, int)
            or isinstance(base_revision, bool)
            or base_revision < 1
        ):
            return (
                jsonify({"error": "bad_request", "message": "缺少有效的 base_revision"}),
                400,
            )
        if not isinstance(ops, list):
            return (
                jsonify({"error": "bad_request", "message": "ops 必须是改动列表"}),
                400,
            )
        if not ops:
            return (
                jsonify({"error": "bad_request", "message": "没有待提交的改动"}),
                400,
            )

        try:
            result = store.commit(volume_id, base_revision, ops)
        except store.ConflictError as exc:
            latest = store.load_volume(volume_id)
            if latest is None:
                return jsonify({"error": "not_found", "message": "这一卷不存在"}), 404
            analysis = domain.analyze(latest["state"])
            return (
                jsonify(
                    {
                        "error": "conflict",
                        "message": "本笔改动整笔退回：" + domain.describe_violations(exc.conflicts),
                        "conflicts": exc.conflicts,
                        "revision": latest["revision"],
                        "state": latest["state"],
                        "analysis": analysis,
                        "commits": store.list_commits(volume_id),
                    }
                ),
                409,
            )

        return jsonify(
            {
                "ok": True,
                "merged": result["merged"],
                "revision": result["revision"],
                "state": result["state"],
                "analysis": result["analysis"],
                "summaries": result["summaries"],
                "commits": store.list_commits(volume_id),
            }
        )

    @app.post("/api/volumes/<int:volume_id>/preview")
    def api_preview(volume_id: int):
        """只计算、不落库：用于页面实时预览与试换接。"""
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "bad_request", "message": "提交内容必须是 JSON 对象"}), 400
        base_revision = payload.get("base_revision", 0)
        ops = payload.get("ops", [])
        if not isinstance(base_revision, int) or isinstance(base_revision, bool):
            return jsonify({"error": "bad_request", "message": "base_revision 无效"}), 400
        if not isinstance(ops, list):
            return jsonify({"error": "bad_request", "message": "ops 必须是改动列表"}), 400
        try:
            result = store.preview(volume_id, base_revision, ops)
        except store.ConflictError as exc:
            return jsonify({"error": "conflict", "conflicts": exc.conflicts}), 409
        return jsonify(
            {
                "ok": not result["conflicts"],
                "merged": result["merged"],
                "conflicts": result["conflicts"],
                "analysis": result["analysis"],
                "saved_analysis": result["saved_analysis"],
                "revision": result["revision"],
                "state": result["state"],
            }
        )

    @app.get("/healthz")
    def healthz():
        return jsonify({"ok": True})

    return app


app = create_app()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), debug=False)
