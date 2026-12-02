"""工费结算自测：价目表草稿/生效、领针锁价、缺价退回、按批结算与旧卷兼容。"""
import pytest
from fastapi.testclient import TestClient

from app.main import create_app

SEGMENTS = [
    {"color": "红", "stitch_count": 1000},
    {"color": "金", "stitch_count": 800},
    {"color": "蓝", "stitch_count": 500},
]  # 全局针号：红 1-1000，金 1001-1800，蓝 1801-2300


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "test.db"))
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def frame_id(client):
    r = client.post("/frames", json={"name": "牡丹图", "segments": SEGMENTS})
    assert r.status_code == 201
    return r.json()["frame_id"]


def claim(client, fid, req, max_stitches=600, machine="M-01"):
    return client.post(f"/frames/{fid}/batches",
                       json={"request_id": req, "max_stitches": max_stitches,
                             "machine_id": machine})


def make_price_list(client, entries, note=None):
    return client.post("/price-lists", json={"entries": entries, "note": note})


# ---------- 价目表生命周期 ----------

def test_draft_does_not_affect_claiming(client, frame_id):
    # 只有草稿、未生效：领针照常且不锁价
    r = make_price_list(client, [{"color": "红", "price_li": 5}])
    assert r.status_code == 201
    assert r.json()["status"] == "draft"
    b = claim(client, frame_id, "req-1", max_stitches=600).json()
    assert b["price_list_id"] is None
    assert b["locked_prices"] == []


def test_validate_replaces_whole_list_atomically(client, frame_id):
    make_price_list(client, [{"color": "红", "price_li": 5},
                             {"color": "金", "price_li": 6},
                             {"color": "蓝", "price_li": 7}], note="初版")
    v = client.post("/price-lists/1/validate")
    assert v.status_code == 200
    assert v.json()["status"] == "active"
    assert client.get("/frames/1").json()["active_price_list_id"] == 1

    make_price_list(client, [{"color": "红", "price_li": 9},
                             {"color": "金", "price_li": 11},
                             {"color": "蓝", "price_li": 13}], note="调价")
    v2 = client.post("/price-lists/2/validate").json()
    assert v2["status"] == "active"
    # 旧表整表转为 superseded，全局只有一张生效表
    lists = {p["price_list_id"]: p["status"]
             for p in client.get("/price-lists").json()}
    assert lists == {1: "superseded", 2: "active"}
    assert client.get("/price-lists/active").json()["price_list_id"] == 2


def test_validate_draft_only_and_404(client, tmp_path):
    make_price_list(client, [{"color": "红", "price_li": 5}])
    client.post("/price-lists/1/validate")
    assert client.post("/price-lists/1/validate").status_code == 409
    assert client.get("/price-lists/99").status_code == 404
    # 从未启用价目表时，生效表查询 404
    app2 = create_app(str(tmp_path / "fresh.db"))
    with TestClient(app2) as c2:
        assert c2.get("/price-lists/active").status_code == 404


def test_duplicate_color_in_submission_rejected(client):
    r = client.post("/price-lists", json={"entries": [
        {"color": "红", "price_li": 5}, {"color": "红", "price_li": 6}]})
    assert r.status_code == 422


def test_negative_price_rejected(client):
    r = make_price_list(client, [{"color": "红", "price_li": -1}])
    assert r.status_code == 422


# ---------- 领针锁价 ----------

def activate_prices(client, entries, note=None):
    pid = make_price_list(client, entries, note).json()["price_list_id"]
    client.post(f"/price-lists/{pid}/validate")
    return pid


def test_claim_locks_prices_for_colors_spanned(client, frame_id):
    activate_prices(client, [{"color": "红", "price_li": 5},
                             {"color": "金", "price_li": 6},
                             {"color": "蓝", "price_li": 7}])
    b = claim(client, frame_id, "req-1", max_stitches=1500).json()  # 跨红/金
    assert b["price_list_id"] == 1
    assert b["locked_prices"] == [
        {"color": "红", "price_li": 5}, {"color": "金", "price_li": 6}]


def test_missing_color_rejected_and_request_id_reusable(client, frame_id):
    # 价目表只有红、金，首批只跨红，正常；第二批跨金后会碰到蓝 → 缺蓝退回
    activate_prices(client, [{"color": "红", "price_li": 5},
                             {"color": "金", "price_li": 6}])
    claim(client, frame_id, "req-1", max_stitches=1000)
    client.post("/batches/1/complete")
    r = claim(client, frame_id, "req-2", max_stitches=1000)  # 1001-2000，含蓝
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["missing_colors"] == ["蓝"]
    assert "原请求号" in detail["message"]
    # 未落库：批次历史仍只有 1 条，请求号可复用
    assert len(client.get(f"/frames/{frame_id}/batches").json()) == 1

    # 补价：另起整表生效后，用同一请求号再领成功
    activate_prices(client, [{"color": "红", "price_li": 5},
                             {"color": "金", "price_li": 6},
                             {"color": "蓝", "price_li": 7}], note="补蓝")
    b = claim(client, frame_id, "req-2", max_stitches=1000).json()
    assert b["batch_id"] == 2
    assert (b["start_stitch"], b["end_stitch"]) == (1001, 2000)
    assert {p["color"] for p in b["locked_prices"]} == {"金", "蓝"}


# ---------- 按批工费 ----------

def test_wage_completed_batch_full_count(client, frame_id):
    activate_prices(client, [{"color": "红", "price_li": 5},
                             {"color": "金", "price_li": 6},
                             {"color": "蓝", "price_li": 7}])
    claim(client, frame_id, "req-1", max_stitches=1500)  # 红1000 + 金500
    client.post("/batches/1/complete")
    w = client.get("/batches/1/wage").json()
    assert w["settlement_status"] == "settled"
    assert w["lines"] == [
        {"color": "红", "price_li": 5, "confirmed_stitches": 1000,
         "wage_li": 5000, "wage_yuan": "5.000"},
        {"color": "金", "price_li": 6, "confirmed_stitches": 500,
         "wage_li": 3000, "wage_yuan": "3.000"},
    ]
    assert w["total_wage_li"] == 8000
    assert w["total_wage_yuan"] == "8.000"
    assert w["total_confirmed_stitches"] == 1500


def test_wage_pending_before_settlement(client, frame_id):
    activate_prices(client, [{"color": "红", "price_li": 5}])
    claim(client, frame_id, "req-1", max_stitches=600)
    w = client.get("/batches/1/wage").json()
    assert w["settlement_status"] == "pending"
    assert w["total_wage_li"] is None
    assert w["lines"][0] == {"color": "红", "price_li": 5,
                             "confirmed_stitches": None, "wage_li": None}
    # 断线待核期间仍是待结算
    client.post("/batches/1/break")
    assert client.get("/batches/1/wage").json()["settlement_status"] == "pending"


def test_wage_verified_partial_cross_color(client, frame_id):
    # 第一批 1-600 完工；第二批 601-1200 断线，核定到 1100（跨红 601-1000、金 1001-1100）
    activate_prices(client, [{"color": "红", "price_li": 5},
                             {"color": "金", "price_li": 6},
                             {"color": "蓝", "price_li": 7}])
    claim(client, frame_id, "req-1", max_stitches=600)
    client.post("/batches/1/complete")
    claim(client, frame_id, "req-2", max_stitches=600)
    client.post("/batches/2/break")
    r = client.post("/batches/2/verify", json={"confirmed_stitch": 1100})
    assert r.status_code == 200
    w = client.get("/batches/2/wage").json()
    assert w["settlement_status"] == "settled"
    assert (w["effective_from"], w["effective_to"]) == (601, 1100)
    assert w["lines"] == [
        {"color": "红", "price_li": 5, "confirmed_stitches": 400,
         "wage_li": 2000, "wage_yuan": "2.000"},
        {"color": "金", "price_li": 6, "confirmed_stitches": 100,
         "wage_li": 600, "wage_yuan": "0.600"},
    ]
    assert w["total_wage_li"] == 2600
    assert w["total_confirmed_stitches"] == 500


def test_wage_verified_zero_stitches(client, frame_id):
    # 核定一针未绣好（= 领批前针位 600）→ 总工费记零，各色确认针数均为 0
    activate_prices(client, [{"color": "红", "price_li": 5},
                             {"color": "金", "price_li": 6}])
    claim(client, frame_id, "req-1", max_stitches=600)
    client.post("/batches/1/complete")
    claim(client, frame_id, "req-2", max_stitches=600)  # 601-1200 跨红/金
    client.post("/batches/2/break")
    client.post("/batches/2/verify", json={"confirmed_stitch": 600})
    w = client.get("/batches/2/wage").json()
    assert w["settlement_status"] == "settled"
    assert w["effective_from"] is None and w["effective_to"] is None
    assert w["total_wage_li"] == 0
    assert w["total_wage_yuan"] == "0.000"
    assert {l["color"]: l["confirmed_stitches"] for l in w["lines"]} == {
        "红": 0, "金": 0}


def test_price_change_keeps_old_batch_locks_and_new_batch_uses_new_price(client, frame_id):
    activate_prices(client, [{"color": "红", "price_li": 5},
                             {"color": "金", "price_li": 6},
                             {"color": "蓝", "price_li": 7}], note="初版")
    claim(client, frame_id, "req-1", max_stitches=600)   # 红，锁 5 厘
    client.post("/batches/1/complete")
    # 调价：红 5 → 8（草稿期间不影响任何在绣批）
    activate_prices(client, [{"color": "红", "price_li": 8},
                             {"color": "金", "price_li": 6},
                             {"color": "蓝", "price_li": 7}], note="红调价")
    claim(client, frame_id, "req-2", max_stitches=600)   # 601-1200，锁新价
    client.post("/batches/2/complete")
    w1 = client.get("/batches/1/wage").json()
    w2 = client.get("/batches/2/wage").json()
    assert w1["lines"][0]["price_li"] == 5 and w1["total_wage_li"] == 3000
    # 第二批：红 601-1000 共 400 针 × 8 厘，金 1001-1200 共 200 针 × 6 厘
    assert {(l["color"], l["price_li"]) for l in w2["lines"]} == {("红", 8), ("金", 6)}
    assert w2["total_wage_li"] == 400 * 8 + 200 * 6
    # 绣框工费一览
    wages = client.get(f"/frames/{frame_id}/wages").json()
    assert [w["batch_id"] for w in wages] == [1, 2]
    assert all(w["settlement_status"] == "settled" for w in wages)


def test_reclaimed_part_uses_reclaim_time_price(client, frame_id):
    # 断线核针后续绣：重领的新批按重领时的价目表锁价
    activate_prices(client, [{"color": "红", "price_li": 5},
                             {"color": "金", "price_li": 6},
                             {"color": "蓝", "price_li": 7}], note="初版")
    claim(client, frame_id, "req-1", max_stitches=600)
    client.post("/batches/1/complete")
    claim(client, frame_id, "req-2", max_stitches=600)   # 601-1200，红 5/金 6
    client.post("/batches/2/break")
    client.post("/batches/2/verify", json={"confirmed_stitch": 900})  # 核定到 900
    # 调价后再续领 901 起
    activate_prices(client, [{"color": "红", "price_li": 9},
                             {"color": "金", "price_li": 11},
                             {"color": "蓝", "price_li": 13}], note="调价后续绣")
    b = claim(client, frame_id, "req-3", max_stitches=300).json()  # 901-1200
    assert b["price_list_id"] == 2
    client.post(f"/batches/{b['batch_id']}/complete")
    w_old = client.get("/batches/2/wage").json()   # 故障批：601-900 红 ×5
    w_new = client.get(f"/batches/{b['batch_id']}/wage").json()
    assert w_old["total_wage_li"] == 300 * 5
    # 重领部分：红 901-1000 共 100 针 ×9 厘，金 1001-1200 共 200 针 ×11 厘
    assert w_new["total_wage_li"] == 100 * 9 + 200 * 11
    assert w_new["lines"][0]["price_li"] == 9


def test_zero_price_allowed(client, frame_id):
    activate_prices(client, [{"color": "红", "price_li": 0},
                             {"color": "金", "price_li": 6},
                             {"color": "蓝", "price_li": 7}])
    claim(client, frame_id, "req-1", max_stitches=600)
    client.post("/batches/1/complete")
    w = client.get("/batches/1/wage").json()
    assert w["lines"][0]["price_li"] == 0
    assert w["total_wage_li"] == 0


def test_repeated_color_segments_aggregated(client, tmp_path):
    # 同一线色分段出现（红→金→红，红共 1200 针）：工费按色聚合，不漏段
    app = create_app(str(tmp_path / "repeat.db"))
    with TestClient(app) as c:
        c.post("/frames", json={"name": "双色段", "segments": [
            {"color": "红", "stitch_count": 400},
            {"color": "金", "stitch_count": 400},
            {"color": "红", "stitch_count": 800}]})
        activate_prices(c, [{"color": "红", "price_li": 5},
                            {"color": "金", "price_li": 6}])
        # 整批 1-1600：红 400 + 金 400 + 红 800
        c.post("/frames/1/batches",
               json={"request_id": "r-1", "max_stitches": 9999})
        c.post("/batches/1/complete")
        w = c.get("/batches/1/wage").json()
        red = next(l for l in w["lines"] if l["color"] == "红")
        gold = next(l for l in w["lines"] if l["color"] == "金")
        assert red["confirmed_stitches"] == 1200       # 400 + 800 聚合
        assert red["wage_li"] == 6000
        assert gold["confirmed_stitches"] == 400
        assert w["total_wage_li"] == 1200 * 5 + 400 * 6
        # 锁价快照每色只存一条
        assert c.get("/frames/1/batches").json()[0]["locked_prices"] == [
            {"color": "红", "price_li": 5}, {"color": "金", "price_li": 6}]


# ---------- 旧 SQLite 卷兼容 ----------

def test_legacy_batch_without_prices_shows_unpriced(client, frame_id, tmp_path):
    # 未启用价目表时领的批：没有任何锁价记录
    claim(client, frame_id, "legacy-1", max_stitches=600)
    client.post("/batches/1/complete")
    db_file = str(tmp_path / "test.db")
    app2 = create_app(db_file)  # 模拟沿用原卷重启
    with TestClient(app2) as c2:
        w = c2.get("/batches/1/wage").json()
        assert w["settlement_status"] == "unpriced"
        assert w["total_wage_li"] is None
        assert "未计价" in w["message"]
        # 旧卷上新建价目表并领新批，新批正常计价
        c2.post("/price-lists", json={"entries": [
            {"color": "红", "price_li": 5}, {"color": "金", "price_li": 6},
            {"color": "蓝", "price_li": 7}]})
        c2.post("/price-lists/1/validate")
        b = claim(c2, frame_id, "new-1", max_stitches=100).json()
        assert b["locked_prices"] == [{"color": "红", "price_li": 5}]
        c2.post(f"/batches/{b['batch_id']}/complete")
        assert c2.get(f"/batches/{b['batch_id']}/wage").json()[
            "settlement_status"] == "settled"
        # 同卷一览：旧批未计价、新批已结算
        wages = c2.get(f"/frames/{frame_id}/wages").json()
        assert [w["settlement_status"] for w in wages] == ["unpriced", "settled"]
