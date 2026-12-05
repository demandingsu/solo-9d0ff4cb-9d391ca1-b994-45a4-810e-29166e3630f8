"""FastAPI 应用：换谱（re-fingering）与对拍（beat alignment）API。

核心语义：
- 一首歌记录六根弦空弦音高、最高品、跨度上限，以及若干乐句（此处以歌为乐句容器）。
- 每个音有音高（半音编号）、起拍、止拍，可固定弦品，可更正起止拍。
- 重排：为每个音找可行的 (弦, 品)，音从起拍到止拍前占用该弦；同响分弦；
  按住的非零品跨度不超过 max_span；固定项原样保留。
- 排不出时返回冲突说明，不写库，现用谱与固定项保持不动。
- 对拍：把手工录入、未对齐节拍格的起止拍一次量化到每拍 2/4/8 格的网格上；
  同拍端点共格、异拍保序、锁拍原位，按总挪动量最小选解，只改拍位不动弦品。
"""
from __future__ import annotations

import json
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel, Field, model_validator

from . import db
from .alignment import align_beats, build_beat_points
from .solver import NoteSpec, solve_phrase, validate_layout


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    yield


app = FastAPI(
    lifespan=lifespan,
    title="Tab Re-fingering API",
    version="1.0.0",
    description=(
        "备用吉他换谱 API。录入空弦音高/最高品/乐句，按半音编号与拍位自动排版，"
        "支持固定指法、更正拍位、冲突诊断与 SQLite 存稿。"
    ),
)

MAX_NOTES = 12


class NoteIn(BaseModel):
    pitch: int = Field(ge=0, le=127, description="MIDI 式半音编号")
    start_beat: float = Field(ge=0, description="起拍（含）")
    end_beat: float = Field(gt=0, description="止拍（不含）")
    fixed_string: Optional[int] = Field(default=None, ge=1, le=6)
    fixed_fret: Optional[int] = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _check(self):
        if self.end_beat <= self.start_beat:
            raise ValueError("end_beat 必须大于 start_beat")
        if (self.fixed_string is None) != (self.fixed_fret is None):
            raise ValueError("fixed_string 与 fixed_fret 必须同时给出或同时省略")
        return self


class SongIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    strings: list[int] = Field(
        min_length=6, max_length=6, description="六根弦空弦音高，自 1 弦至 6 弦"
    )
    max_fret: int = Field(ge=0, le=24)
    max_span: int = Field(ge=0, le=24, description="按住的最高/最低非零品最大差")
    notes: list[NoteIn] = Field(min_length=1, max_length=MAX_NOTES)

    @model_validator(mode="after")
    def _check_strings(self):
        for pitch in self.strings:
            if not 0 <= pitch <= 127:
                raise ValueError("空弦音高须在 0..127")
        return self


class FixIn(BaseModel):
    note_id: int
    string: Optional[int] = Field(default=None, ge=1, le=6)
    fret: Optional[int] = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _check(self):
        if (self.string is None) != (self.fret is None):
            raise ValueError("string 与 fret 必须同时给出；两者都省略表示解除固定")
        return self


class TimingIn(BaseModel):
    note_id: int
    start_beat: float = Field(ge=0)
    end_beat: float = Field(gt=0)

    @model_validator(mode="after")
    def _check(self):
        if self.end_beat <= self.start_beat:
            raise ValueError("end_beat 必须大于 start_beat")
        return self


class RunIn(BaseModel):
    fixes: list[FixIn] = Field(default_factory=list, description="本次重排前应用/解除的固定项")
    timings: list[TimingIn] = Field(default_factory=list, description="本次重排前更正的起止拍")
    expected_version: Optional[int] = Field(
        default=None,
        description="乐观并发：若与当前 current_run_version 不符则拒绝",
    )


class AlignIn(BaseModel):
    subdivisions: int = Field(
        description="每拍分成的格数，只接受 2、4 或 8（格宽依次为 1/2、1/4、1/8 拍）"
    )
    max_move: float = Field(
        ge=0,
        le=4,
        description="每个拍点允许挪动的最大拍数（0..4）；0 表示只接受本来就在格点上的拍位",
    )
    locked_beats: list[float] = Field(
        default_factory=list,
        description="要锁住的拍位（必须正好落在某个拍点上，且本来就在格点上）；锁住的拍点原位保留",
    )
    expected_version: Optional[int] = Field(
        default=None,
        description="乐观并发：若与当前 current_run_version 不符则拒绝",
    )

    @model_validator(mode="after")
    def _check(self):
        if self.subdivisions not in (2, 4, 8):
            raise ValueError("subdivisions 只接受 2、4 或 8")
        return self


def _load_song(conn, song_id: int) -> dict:
    row = conn.execute("SELECT * FROM songs WHERE id=?", (song_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="歌曲不存在")
    return db.row_to_song(row)


def _load_notes(conn, song_id: int) -> list[dict]:
    return [
        db.row_to_note(r)
        for r in conn.execute(
            "SELECT * FROM notes WHERE song_id=? ORDER BY seq", (song_id,)
        ).fetchall()
    ]


def _specs(notes: list[dict], strings: list[int]) -> list[NoteSpec]:
    return [
        NoteSpec(
            id=n["id"],
            pitch=n["pitch"],
            start=n["start_beat"],
            end=n["end_beat"],
            fixed_string=n["fixed"]["string"] if n["fixed"] else None,
            fixed_fret=n["fixed"]["fret"] if n["fixed"] else None,
            current_string=n["current"]["string"] if n["current"] else None,
            current_fret=n["current"]["fret"] if n["current"] else None,
        )
        for n in notes
    ]


def _song_payload(conn, song: dict, include_runs: bool = False) -> dict:
    notes = _load_notes(conn, song["id"])
    ok, problems = validate_layout(
        _specs(notes, song["strings"]),
        song["strings"],
        song["max_fret"],
        song["max_span"],
    )
    payload = {
        "song": {
            "id": song["id"],
            "title": song["title"],
            "strings": song["strings"],
            "max_fret": song["max_fret"],
            "max_span": song["max_span"],
            "current_run_id": song["current_run_id"],
            "current_run_version": song["current_run_version"],
            "layout_valid": ok,
            "layout_problems": problems,
        },
        "notes": notes,
    }
    if include_runs:
        runs = conn.execute(
            "SELECT * FROM runs WHERE song_id=? ORDER BY id DESC LIMIT 20",
            (song["id"],),
        ).fetchall()
        payload["runs"] = [
            {
                "id": r["id"],
                "status": r["status"],
                "created_at": r["created_at"],
                "request": json.loads(r["request"]),
                "result": json.loads(r["result"]),
            }
            for r in runs
        ]
    return payload


@app.get("/health", tags=["meta"])
def health():
    return {"status": "ok"}


@app.post("/songs", status_code=201, tags=["songs"])
def create_song(payload: SongIn):
    with db.connection() as conn:
        cur = conn.execute(
            "INSERT INTO songs (title, tuning, max_fret, max_span) VALUES (?,?,?,?)",
            (payload.title, json.dumps(payload.strings), payload.max_fret, payload.max_span),
        )
        song_id = cur.lastrowid
        for seq, note in enumerate(payload.notes):
            conn.execute(
                """INSERT INTO notes
                   (song_id, seq, pitch, start_beat, end_beat, fixed_string, fixed_fret)
                   VALUES (?,?,?,?,?,?,?)""",
                (
                    song_id,
                    seq,
                    note.pitch,
                    note.start_beat,
                    note.end_beat,
                    note.fixed_string,
                    note.fixed_fret,
                ),
            )
        song = _load_song(conn, song_id)
        return _song_payload(conn, song)


@app.get("/songs", tags=["songs"])
def list_songs():
    with db.connection() as conn:
        rows = conn.execute("SELECT * FROM songs ORDER BY id").fetchall()
        return {"songs": [db.row_to_song(r) for r in rows]}


@app.get("/songs/{song_id}", tags=["songs"])
def get_song(song_id: int, include_runs: bool = False):
    with db.connection() as conn:
        song = _load_song(conn, song_id)
        return _song_payload(conn, song, include_runs=include_runs)


@app.delete("/songs/{song_id}", status_code=204, tags=["songs"])
def delete_song(song_id: int):
    with db.connection() as conn:
        _load_song(conn, song_id)
        conn.execute("DELETE FROM songs WHERE id=?", (song_id,))
    return Response(status_code=204)


@app.post(
    "/songs/{song_id}/runs",
    tags=["refingering"],
    summary="重排乐句（可附带固定/拍位更正）",
    responses={
        409: {
            "description": (
                "无法重排。响应含 conflict 列表（code/message/note_ids/detail），"
                "库内现用谱、固定项与拍位保持不变，版本号不变。"
            )
        }
    },
)
def run_refingering(song_id: int, payload: RunIn):
    """按当前录入 + 本次固定/拍位更正，重排整首乐句。

    成功时把新指法写入 notes.cur_*，并记录一次 run。
    失败时返回 409 与冲突诊断，库内现用谱、固定项、拍位一律不改。
    """
    with db.connection() as conn:
        # 读-改-写全程持写锁，避免两个并发重排互相覆盖（配合 expected_version）。
        conn.execute("BEGIN IMMEDIATE")
        song = _load_song(conn, song_id)
        if (
            payload.expected_version is not None
            and payload.expected_version != song["current_run_version"]
        ):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "stale_version",
                    "message": "乐谱已被其他操作更新，请重新读取后再试",
                    "current_version": song["current_run_version"],
                },
            )

        notes = _load_notes(conn, song_id)
        by_id = {n["id"]: n for n in notes}

        pending_fixes = {f.note_id: f for f in payload.fixes}
        pending_timings = {t.note_id: t for t in payload.timings}
        for note_id in list(pending_fixes) + list(pending_timings):
            if note_id not in by_id:
                raise HTTPException(
                    status_code=422, detail=f"音符 {note_id} 不属于歌曲 {song_id}"
                )

        # 仅在内存副本上应用，成功且无冲突后才持久化。
        trial_notes = [dict(n) for n in notes]
        trial_by_id = {n["id"]: n for n in trial_notes}
        for note_id, fix in pending_fixes.items():
            n = trial_by_id[note_id]
            n["fixed"] = (
                {"string": fix.string, "fret": fix.fret}
                if fix.string is not None and fix.fret is not None
                else None
            )
        for note_id, timing in pending_timings.items():
            n = trial_by_id[note_id]
            n["start_beat"] = timing.start_beat
            n["end_beat"] = timing.end_beat

        specs = _specs(trial_notes, song["strings"])
        result = solve_phrase(specs, song["strings"], song["max_fret"], song["max_span"])

        request_snapshot = {
            "fixes": [f.model_dump() for f in payload.fixes],
            "timings": [t.model_dump() for t in payload.timings],
        }

        if not result.feasible:
            conn.execute(
                "INSERT INTO runs (song_id, status, request, result) VALUES (?,?,?,?)",
                (
                    song_id,
                    "infeasible",
                    json.dumps(request_snapshot),
                    json.dumps(result.to_dict()),
                ),
            )
            # 失败不写 notes：现用谱与固定项保持原样，仅把请求和诊断记进 runs 供复查。
            return _conflict_response(conn, song, result)

        new_version = song["current_run_version"] + 1
        cur = conn.execute(
            "INSERT INTO runs (song_id, status, request, result) VALUES (?,?,?,?)",
            (song_id, "ok", json.dumps(request_snapshot), json.dumps(result.to_dict())),
        )
        run_id = cur.lastrowid

        for spec in specs:
            pair = result.assignments[spec.id]
            note = trial_by_id[spec.id]
            note["current"] = {"string": pair[0], "fret": pair[1]}
            note["fixed"] = (
                {"string": spec.fixed_string, "fret": spec.fixed_fret}
                if spec.fixed_string is not None and spec.fixed_fret is not None
                else None
            )
            conn.execute(
                """UPDATE notes SET start_beat=?, end_beat=?, fixed_string=?, fixed_fret=?,
                   cur_string=?, cur_fret=? WHERE id=? AND song_id=?""",
                (
                    note["start_beat"],
                    note["end_beat"],
                    note["fixed"]["string"] if note["fixed"] else None,
                    note["fixed"]["fret"] if note["fixed"] else None,
                    pair[0],
                    pair[1],
                    spec.id,
                    song_id,
                ),
            )
        conn.execute(
            "UPDATE songs SET current_run_id=?, current_run_version=?, updated_at="
            "strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=?",
            (run_id, new_version, song_id),
        )
        song = _load_song(conn, song_id)
        payload_out = _song_payload(conn, song)
        payload_out["run"] = {
            "id": run_id,
            "version": new_version,
            "changed_note_ids": result.changed_note_ids,
            "assignments": result.to_dict()["assignments"],
            "candidates": result.to_dict()["candidates"],
        }
        return payload_out


def _conflict_response(conn, song: dict, result):
    body = _song_payload(conn, song)
    body["conflict"] = result.to_dict()["conflicts"]
    body["candidates"] = result.to_dict()["candidates"]
    body["message"] = "无法重排，现用谱与固定项均保持不变"
    # 用 409 表示业务冲突（不是格式错误）。
    return Response(
        content=json.dumps(body, ensure_ascii=False),
        status_code=409,
        media_type="application/json",
    )


@app.post("/songs/{song_id}/fix", tags=["refingering"])
def set_fix(song_id: int, payload: FixIn):
    """单独固定/解除某个音的弦品（不触发重排）。"""
    with db.connection() as conn:
        song = _load_song(conn, song_id)
        row = conn.execute(
            "SELECT * FROM notes WHERE id=? AND song_id=?", (payload.note_id, song_id)
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="音符不存在")
        note = db.row_to_note(row)
        if payload.string is not None and payload.fret is not None:
            if payload.fret > song["max_fret"]:
                raise HTTPException(
                    status_code=422,
                    detail=f"品 {payload.fret} 超过最高品 {song['max_fret']}",
                )
            expected = song["strings"][payload.string - 1] + payload.fret
            if expected != note["pitch"]:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"第 {payload.string} 弦 {payload.fret} 品发 {expected}，"
                        f"与音高 {note['pitch']} 不符"
                    ),
                )
        conn.execute(
            "UPDATE notes SET fixed_string=?, fixed_fret=? WHERE id=? AND song_id=?",
            (payload.string, payload.fret, payload.note_id, song_id),
        )
        return {"note": db.row_to_note(conn.execute(
            "SELECT * FROM notes WHERE id=?", (payload.note_id,)
        ).fetchone())}


@app.post("/songs/{song_id}/timing", tags=["refingering"])
def correct_timing(song_id: int, payload: TimingIn):
    """更正某个音的起止拍（不触发重排）。"""
    with db.connection() as conn:
        _load_song(conn, song_id)
        row = conn.execute(
            "SELECT * FROM notes WHERE id=? AND song_id=?", (payload.note_id, song_id)
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="音符不存在")
        conn.execute(
            "UPDATE notes SET start_beat=?, end_beat=? WHERE id=? AND song_id=?",
            (payload.start_beat, payload.end_beat, payload.note_id, song_id),
        )
        return {"note": db.row_to_note(conn.execute(
            "SELECT * FROM notes WHERE id=?", (payload.note_id,)
        ).fetchone())}


# ---------------------------------------------------------------------------
# 对拍（beat alignment）
# ---------------------------------------------------------------------------

# 测试钩子：DP 计算前后调用，便于实测"计算期间其他谱照常编辑"。
ALIGN_HOOKS: dict[str, object] = {}


def _snapshot(notes: list[dict]) -> list[dict]:
    """对拍计算所依据的拍位/弦品/固定项快照，保存前用于乐观并发复核。"""
    return [
        {
            "id": n["id"],
            "start_beat": n["start_beat"],
            "end_beat": n["end_beat"],
            "fixed": n["fixed"],
            "current": n["current"],
        }
        for n in notes
    ]


def _snapshot_mismatch(saved: list[dict], snapshot: list[dict]) -> Optional[dict]:
    """返回第一个不一致项；完全一致返回 None。"""
    if [n["id"] for n in saved] != [n["id"] for n in snapshot]:
        return {"reason": "note_set_changed"}
    for now, before in zip(saved, snapshot):
        for key in ("start_beat", "end_beat", "fixed", "current"):
            if now[key] != before[key]:
                return {"reason": key, "note_id": now["id"], "before": before[key], "now": now[key]}
    return None


def _beat_points_payload(points, slot_by_point: Optional[dict] = None, subdivisions: int = 0) -> list[dict]:
    payload = []
    for point in points:
        item = {
            "point_index": point.index,
            "beat": point.beat,
            "note_ids": point.note_ids,
            "endpoints": [r.to_dict() for r in point.refs],
        }
        if slot_by_point is not None:
            g = slot_by_point[point.index]
            item["grid_slot"] = g
            item["aligned_beat"] = g / subdivisions
        payload.append(item)
    return payload


def _align_conflict_response(conn, song: dict, conflicts: dict) -> Response:
    body = _song_payload(conn, song)
    body.update(conflicts)
    body["message"] = "对拍失败，本谱拍位与弦品均保持不变"
    return Response(
        content=json.dumps(body, ensure_ascii=False),
        status_code=409,
        media_type="application/json",
    )


@app.post(
    "/songs/{song_id}/align",
    tags=["refingering"],
    summary="对拍：把起止拍一次对齐到节拍格",
    responses={
        409: {
            "description": (
                "无法对拍（现用指法未排好/已失效、锁拍不在格点、挪动量内无可行格点、"
                "顺序无法保持，或保存时谱面已被改动）。库内拍位、弦品、固定项均不变。"
            )
        }
    },
)
def align_song_beats(song_id: int, payload: AlignIn):
    """把整首谱的起止拍量化到每拍 2/4/8 格的节拍格上。

    语义：
    - 同一拍位上的起拍/止拍是同一个拍点，必须一起对齐到同一个格点；
      不同拍点对齐后仍严格保持先后顺序，不会挤进同一个格点。
    - 每个拍点最多挪动 ``max_move`` 拍（0..4）；``locked_beats`` 中的拍点锁住、原位保留。
    - 每个音的起拍、止拍挪动量分别计入总量，选总量最小的一组（同成本偏向少挪、靠前格点）。
    - 只改拍位，弦品与固定项不动；现用指法未排好或已失效、找不到排法时返回 409，不写库。
    - 计算在短事务之外进行，期间其他谱可照常编辑；保存前复核拍位/弦品/固定项快照，
      若本谱在计算期间被改动则拒绝落库。
    """
    # 第一阶段：短事务只读取计算所需数据，随即提交，不持锁做计算。
    with db.connection() as conn:
        song = _load_song(conn, song_id)
        if (
            payload.expected_version is not None
            and payload.expected_version != song["current_run_version"]
        ):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "stale_version",
                    "message": "乐谱已被其他操作更新，请重新读取后再试",
                    "current_version": song["current_run_version"],
                },
            )
        notes = _load_notes(conn, song_id)

    layout_ok, layout_problems = validate_layout(
        _specs(notes, song["strings"]),
        song["strings"],
        song["max_fret"],
        song["max_span"],
    )
    if not layout_ok:
        # 不写 runs：谱面本身还没排好或已失效，先重排再对拍。
        with db.connection() as conn:
            return _align_conflict_response(
                conn,
                song,
                {
                    "conflict": [
                        {
                            "code": "layout_not_ready",
                            "message": "现用指法未排好或已失效，请先成功重排再对拍",
                            "note_ids": [],
                            "detail": {"problems": layout_problems},
                        }
                    ]
                },
            )

    points = build_beat_points(
        [(n["id"], n["start_beat"], n["end_beat"]) for n in notes]
    )

    # 锁拍解析：必须精确命中某个拍点（容差与聚类一致），且不得重复。
    locked_indices: set[int] = set()
    for locked_beat in payload.locked_beats:
        matches = [p.index for p in points if abs(p.beat - locked_beat) <= 1e-9]
        if not matches:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"locked_beats 中的拍位 {locked_beat:g} 不属于任何音的起拍或止拍，"
                    "只能锁住谱面上实际存在的拍点"
                ),
            )
        if matches[0] in locked_indices:
            raise HTTPException(
                status_code=422,
                detail=f"locked_beats 中拍位 {locked_beat:g} 重复给出",
            )
        locked_indices.add(matches[0])

    snapshot = _snapshot(notes)
    request_snapshot = {
        "subdivisions": payload.subdivisions,
        "max_move": payload.max_move,
        "locked_beats": payload.locked_beats,
        "expected_version": payload.expected_version,
    }

    before_hook = ALIGN_HOOKS.get("before_compute")
    if callable(before_hook):
        before_hook(song_id)

    result = align_beats(points, payload.subdivisions, payload.max_move, locked_indices)

    after_hook = ALIGN_HOOKS.get("after_compute")
    if callable(after_hook):
        after_hook(song_id)

    # 第二阶段：短写事务，保存前复核快照；计算期间没有任何锁阻止其他谱/本谱被编辑。
    with db.connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        song_now = _load_song(conn, song_id)
        notes_now = _load_notes(conn, song_id)
        mismatch = _snapshot_mismatch(notes_now, snapshot)
        if mismatch is not None:
            conn.execute(
                "INSERT INTO runs (song_id, status, request, result) VALUES (?,?,?,?)",
                (
                    song_id,
                    "alignment_stale",
                    json.dumps(request_snapshot),
                    json.dumps({"reason": mismatch}),
                ),
            )
            body = _song_payload(conn, song_now)
            body["conflict"] = [
                {
                    "code": "snapshot_changed",
                    "message": (
                        "计算期间本谱的拍位、弦品或固定项已被其他操作修改，"
                        "本次对拍结果不入库，请重新读取后再试"
                    ),
                    "note_ids": [mismatch["note_id"]] if "note_id" in mismatch else [],
                    "detail": mismatch,
                }
            ]
            body["beat_points"] = _beat_points_payload(points)
            body["message"] = "对拍失败，本谱拍位与弦品均保持不变"
            return Response(
                content=json.dumps(body, ensure_ascii=False),
                status_code=409,
                media_type="application/json",
            )

        if not result.feasible:
            conn.execute(
                "INSERT INTO runs (song_id, status, request, result) VALUES (?,?,?,?)",
                (
                    song_id,
                    "alignment_infeasible",
                    json.dumps(request_snapshot),
                    json.dumps(result.to_dict()),
                ),
            )
            return _align_conflict_response(
                conn,
                song_now,
                {
                    "conflict": [c.to_dict() for c in result.conflicts],
                    "beat_points": _beat_points_payload(points),
                },
            )

        # 只改拍位：按拍点把新拍位写回每个端点，弦品/固定项原样不动。
        note_by_id = {n["id"]: n for n in notes_now}
        new_beats: dict[int, tuple[float, float]] = {}
        for point in points:
            g = result.slot_by_point[point.index]
            new_beat = g / payload.subdivisions
            for ref in point.refs:
                note = note_by_id[ref.note_id]
                start, end = new_beats.get(ref.note_id, (note["start_beat"], note["end_beat"]))
                if ref.kind == "start":
                    start = new_beat
                else:
                    end = new_beat
                new_beats[ref.note_id] = (start, end)

        affected: list[dict] = []
        for note_id, (new_start, new_end) in sorted(new_beats.items()):
            note = note_by_id[note_id]
            start_shift = round(new_start - note["start_beat"], 9)
            end_shift = round(new_end - note["end_beat"], 9)
            conn.execute(
                "UPDATE notes SET start_beat=?, end_beat=? WHERE id=? AND song_id=?",
                (new_start, new_end, note_id, song_id),
            )
            if start_shift != 0 or end_shift != 0:
                affected.append(
                    {
                        "note_id": note_id,
                        "before": {
                            "start_beat": note["start_beat"],
                            "end_beat": note["end_beat"],
                        },
                        "after": {"start_beat": new_start, "end_beat": new_end},
                        "start_shift": start_shift,
                        "end_shift": end_shift,
                    }
                )

        new_version = song_now["current_run_version"] + 1
        cur = conn.execute(
            "INSERT INTO runs (song_id, status, request, result) VALUES (?,?,?,?)",
            (
                song_id,
                "alignment_ok",
                json.dumps(request_snapshot),
                json.dumps(
                    {
                        **result.to_dict(),
                        "beat_points": _beat_points_payload(
                            points, result.slot_by_point, payload.subdivisions
                        ),
                    }
                ),
            ),
        )
        run_id = cur.lastrowid
        conn.execute(
            "UPDATE songs SET current_run_id=?, current_run_version=?, updated_at="
            "strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=?",
            (run_id, new_version, song_id),
        )
        song_after = _load_song(conn, song_id)
        payload_out = _song_payload(conn, song_after)

        # 防御性复核：顺序约束保证只改拍位不会破坏指法，仍独立校验一遍。
        recheck_ok, recheck_problems = validate_layout(
            _specs(_load_notes(conn, song_id), song_after["strings"]),
            song_after["strings"],
            song_after["max_fret"],
            song_after["max_span"],
        )
        payload_out["alignment"] = {
            "id": run_id,
            "version": new_version,
            "subdivisions": payload.subdivisions,
            "max_move": payload.max_move,
            "locked_beats": payload.locked_beats,
            "total_move": result.total_move,
            "layout_valid_after": recheck_ok,
            "layout_problems_after": recheck_problems,
            "affected_notes": affected,
            "beat_points": _beat_points_payload(
                points, result.slot_by_point, payload.subdivisions
            ),
        }
        return payload_out
