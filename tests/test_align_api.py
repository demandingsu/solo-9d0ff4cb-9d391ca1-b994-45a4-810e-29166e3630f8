"""对拍 API 端到端测试：成功对拍、冲突不入库、锁拍、并发改拍与快照保护。"""
import os
import tempfile
import threading

import pytest
from fastapi.testclient import TestClient

STANDARD = [40, 45, 50, 55, 59, 64]


@pytest.fixture()
def client(monkeypatch):
    tmp = NamedDb(monkeypatch)
    from app import db as db_module, main as main_module

    import importlib

    importlib.reload(db_module)
    importlib.reload(main_module)
    with TestClient(main_module.app) as c:
        yield c, main_module
    os.unlink(tmp.name)


class NamedDb:
    def __init__(self, monkeypatch):
        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.close()
        self.name = tmp.name
        monkeypatch.setenv("TABLET_DB_PATH", tmp.name)


def _create(client, notes, max_fret=12, max_span=4):
    r = client.post(
        "/songs",
        json={
            "title": "demo",
            "strings": STANDARD,
            "max_fret": max_fret,
            "max_span": max_span,
            "notes": notes,
        },
    )
    assert r.status_code == 201, r.text
    return r.json()


def _aligned_song(client, notes):
    body = _create(client, notes)
    song_id = body["song"]["id"]
    r = client.post(f"/songs/{song_id}/runs", json={})
    assert r.status_code == 200, r.text
    return body, song_id


def test_align_quantizes_beats_and_reports_before_after(client):
    c, _ = client
    body, song_id = _aligned_song(
        c,
        [
            {"pitch": 64, "start_beat": 0.1, "end_beat": 0.7},
            {"pitch": 67, "start_beat": 0.6, "end_beat": 1.3},
        ],
    )
    ids = [n["id"] for n in body["notes"]]
    before_state = c.get(f"/songs/{song_id}").json()
    before_cur = {n["id"]: n["current"] for n in before_state["notes"]}
    r = c.post(
        f"/songs/{song_id}/align",
        json={"subdivisions": 4, "max_move": 1},
    )
    assert r.status_code == 200, r.text
    out = r.json()
    alignment = out["alignment"]
    assert alignment["subdivisions"] == 4
    assert alignment["layout_valid_after"] is True
    # 受影响的音带前后拍位与各自挪动量。
    affected = {a["note_id"]: a for a in alignment["affected_notes"]}
    assert set(affected) == set(ids)
    first = affected[ids[0]]
    assert first["before"] == {"start_beat": 0.1, "end_beat": 0.7}
    assert first["after"]["start_beat"] == 0.0
    assert first["start_shift"] == pytest.approx(-0.1)
    # 弦品未动。
    after_cur = {n["id"]: n["current"] for n in out["notes"]}
    assert before_cur == after_cur
    # 拍点输出：同拍端点共格、异拍严格升序。
    slots = [bp["grid_slot"] for bp in alignment["beat_points"]]
    assert slots == sorted(slots) and len(set(slots)) == len(slots)
    assert out["song"]["current_run_version"] == 2


def test_align_persists_and_is_visible_on_reload(client):
    c, _ = client
    body, song_id = _aligned_song(
        c, [{"pitch": 64, "start_beat": 0.2, "end_beat": 1.1}]
    )
    r = c.post(
        f"/songs/{song_id}/align",
        json={"subdivisions": 2, "max_move": 1},
    )
    assert r.status_code == 200
    saved = c.get(f"/songs/{song_id}").json()
    note = saved["notes"][0]
    assert note["start_beat"] == 0.0
    assert note["end_beat"] == 1.0
    detail = c.get(f"/songs/{song_id}?include_runs=true").json()
    assert detail["runs"][0]["status"] == "alignment_ok"


def test_align_requires_a_valid_layout_first(client):
    c, _ = client
    # 只建谱不重排：没有现用指法。
    body = _create(c, [{"pitch": 64, "start_beat": 0.1, "end_beat": 0.7}])
    song_id = body["song"]["id"]
    r = c.post(
        f"/songs/{song_id}/align",
        json={"subdivisions": 4, "max_move": 1},
    )
    assert r.status_code == 409
    payload = r.json()
    assert payload["conflict"][0]["code"] == "layout_not_ready"
    # 没有任何拍位落库，版本不变。
    after = c.get(f"/songs/{song_id}").json()
    assert after["song"]["current_run_version"] == 0
    assert after["notes"][0]["start_beat"] == 0.1


def test_align_conflict_does_not_persist(client):
    c, _ = client
    body, song_id = _aligned_song(
        c, [{"pitch": 64, "start_beat": 0.3, "end_beat": 0.8}]
    )
    note_id = body["notes"][0]["id"]
    # max_move=0 且拍位不在 4 格网格上 → 无解。
    r = c.post(
        f"/songs/{song_id}/align",
        json={"subdivisions": 4, "max_move": 0},
    )
    assert r.status_code == 409
    assert r.json()["conflict"][0]["code"] == "beat_unreachable"
    after = c.get(f"/songs/{song_id}").json()
    note = next(n for n in after["notes"] if n["id"] == note_id)
    assert note["start_beat"] == 0.3 and note["end_beat"] == 0.8
    assert after["song"]["current_run_version"] == 1
    detail = c.get(f"/songs/{song_id}?include_runs=true").json()
    assert detail["runs"][0]["status"] == "alignment_infeasible"


def test_locked_beat_is_kept_and_bad_lock_is_rejected(client):
    c, _ = client
    body, song_id = _aligned_song(
        c, [
            {"pitch": 64, "start_beat": 0.0, "end_beat": 0.5},
            {"pitch": 67, "start_beat": 0.5, "end_beat": 1.25},
        ]
    )
    # 0.5 在 4 格网格上，锁住后必须留在 0.5。
    r = c.post(
        f"/songs/{song_id}/align",
        json={"subdivisions": 4, "max_move": 1, "locked_beats": [0.5]},
    )
    assert r.status_code == 200, r.text
    locked_point = next(
        bp for bp in r.json()["alignment"]["beat_points"] if bp["beat"] == 0.5
    )
    assert locked_point["aligned_beat"] == 0.5
    # 锁了一个谱面上不存在的拍位 → 422。
    r = c.post(
        f"/songs/{song_id}/align",
        json={"subdivisions": 4, "max_move": 1, "locked_beats": [0.333]},
    )
    assert r.status_code == 422
    # 锁住不在格点上的拍位 → 409 业务冲突。
    body2, song2 = _aligned_song(
        c, [{"pitch": 64, "start_beat": 0.3, "end_beat": 0.8}]
    )
    r = c.post(
        f"/songs/{song2}/align",
        json={"subdivisions": 4, "max_move": 1, "locked_beats": [0.3]},
    )
    assert r.status_code == 409
    assert r.json()["conflict"][0]["code"] == "locked_off_grid"


def test_invalid_subdivisions_rejected(client):
    c, _ = client
    _, song_id = _aligned_song(c, [{"pitch": 64, "start_beat": 0.1, "end_beat": 0.7}])
    r = c.post(
        f"/songs/{song_id}/align",
        json={"subdivisions": 3, "max_move": 1},
    )
    assert r.status_code == 422
    r = c.post(
        f"/songs/{song_id}/align",
        json={"subdivisions": 4, "max_move": 5},
    )
    assert r.status_code == 422


def test_stale_expected_version_rejected(client):
    c, _ = client
    _, song_id = _aligned_song(c, [{"pitch": 64, "start_beat": 0.1, "end_beat": 0.7}])
    r = c.post(
        f"/songs/{song_id}/align",
        json={"subdivisions": 4, "max_move": 1, "expected_version": 0},
    )
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "stale_version"


def test_concurrent_edit_during_computation_rejects_save(client, monkeypatch):
    """计算期间本谱被改拍：保存时快照不符，409 且本次结果不入库。"""
    c, main_module = client
    body, song_id = _aligned_song(
        c, [{"pitch": 64, "start_beat": 0.1, "end_beat": 0.7}]
    )
    note_id = body["notes"][0]["id"]
    version_before = c.get(f"/songs/{song_id}").json()["song"]["current_run_version"]

    release = threading.Event()

    def slow_hook(_song_id):
        # 模拟长计算：另起线程通过正常 API 改本谱的拍位。
        def edit():
            rr = c.post(
                f"/songs/{song_id}/timing",
                json={"note_id": note_id, "start_beat": 0.2, "end_beat": 0.9},
            )
            assert rr.status_code == 200
            release.set()

        threading.Thread(target=edit).start()
        release.wait(timeout=5)

    monkeypatch.setitem(main_module.ALIGN_HOOKS, "before_compute", slow_hook)
    r = c.post(
        f"/songs/{song_id}/align",
        json={"subdivisions": 4, "max_move": 1},
    )
    assert r.status_code == 409
    payload = r.json()
    assert payload["conflict"][0]["code"] == "snapshot_changed"
    # 改动方的拍位保留，对拍结果没有覆盖它；版本只随改拍方之外的操作不变。
    after = c.get(f"/songs/{song_id}").json()
    note = next(n for n in after["notes"] if n["id"] == note_id)
    assert note["start_beat"] == 0.2 and note["end_beat"] == 0.9
    detail = c.get(f"/songs/{song_id}?include_runs=true").json()
    assert detail["runs"][0]["status"] == "alignment_stale"
    assert after["song"]["current_run_version"] == version_before


def test_already_aligned_song_has_zero_move_and_no_affected_notes(client):
    c, _ = client
    body, song_id = _aligned_song(
        c, [
            {"pitch": 64, "start_beat": 0.0, "end_beat": 1.0},
            {"pitch": 67, "start_beat": 1.0, "end_beat": 2.0},
        ]
    )
    r = c.post(
        f"/songs/{song_id}/align",
        json={"subdivisions": 4, "max_move": 1},
    )
    assert r.status_code == 200, r.text
    alignment = r.json()["alignment"]
    assert alignment["total_move"] == 0.0
    assert alignment["affected_notes"] == []
    # 空对拍仍记一次 run 并推进版本（与重排接口一致）。
    assert r.json()["song"]["current_run_version"] == 2
    # 同拍共格：音 1 止拍与音 2 起拍是同一个拍点。
    one_beat = next(bp for bp in alignment["beat_points"] if bp["beat"] == 1.0)
    assert len(one_beat["endpoints"]) == 2


def test_stale_layout_after_timing_edit_blocks_alignment(client):
    c, _ = client
    # 两个同音高、半开区间首尾相接的音会排在同一根弦上（如都在 6 弦空弦）。
    body, song_id = _aligned_song(
        c, [
            {"pitch": 64, "start_beat": 0.0, "end_beat": 1.0},
            {"pitch": 64, "start_beat": 1.0, "end_beat": 2.0},
        ]
    )
    ids = [n["id"] for n in body["notes"]]
    laid = c.get(f"/songs/{song_id}").json()
    assert laid["notes"][0]["current"] == laid["notes"][1]["current"]
    # 不重排直接改拍，让两个同弦音在时间上重叠，现用指法失效。
    r = c.post(
        f"/songs/{song_id}/timing",
        json={"note_id": ids[1], "start_beat": 0.5, "end_beat": 1.5},
    )
    assert r.status_code == 200
    r = c.post(
        f"/songs/{song_id}/align",
        json={"subdivisions": 4, "max_move": 1},
    )
    assert r.status_code == 409
    assert r.json()["conflict"][0]["code"] == "layout_not_ready"
    assert any("重叠" in p for p in r.json()["conflict"][0]["detail"]["problems"])


def test_other_songs_remain_editable_during_computation(client, monkeypatch):
    """计算期间其他谱照常编辑（不同 song_id 互不阻塞），本谱对拍仍成功。"""
    c, main_module = client
    _, song_id = _aligned_song(
        c, [{"pitch": 64, "start_beat": 0.1, "end_beat": 0.7}]
    )
    other = _create(c, [{"pitch": 64, "start_beat": 0.0, "end_beat": 1.0}])
    other_id = other["song"]["id"]
    done = threading.Event()

    def slow_hook(_song_id):
        def edit():
            rr = c.post(
                f"/songs/{other_id}/timing",
                json={"note_id": other["notes"][0]["id"], "start_beat": 0.5, "end_beat": 1.5},
            )
            assert rr.status_code == 200
            done.set()

        threading.Thread(target=edit).start()
        done.wait(timeout=5)

    monkeypatch.setitem(main_module.ALIGN_HOOKS, "before_compute", slow_hook)
    r = c.post(
        f"/songs/{song_id}/align",
        json={"subdivisions": 4, "max_move": 1},
    )
    assert r.status_code == 200, r.text
    other_after = c.get(f"/songs/{other_id}").json()
    assert other_after["notes"][0]["start_beat"] == 0.5
