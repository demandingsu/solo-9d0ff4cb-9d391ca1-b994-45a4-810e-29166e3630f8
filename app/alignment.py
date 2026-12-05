"""对拍求解器：把手工录入、未对齐节拍格的起止拍一次量化到网格上。

问题模型
--------
- 每拍分成 ``subdiv``（2/4/8）个等宽格，格点拍位为 ``g / subdiv``（g 为非负整数）。
- 先把所有音的起拍、止拍端点按拍位聚类成"拍点"：同一拍位上的若干端点是同一个拍点，
  必须一起挪到同一个格点（原来同拍的起止点对齐后仍同拍）。
- 拍点按拍位升序排列，对齐后的格点仍须严格升序（不同拍点保持原顺序，不会挤进同一格）。
- 每个拍点可挪到距原拍位不超过 ``max_move`` 拍（0..4）的格点；被锁住的拍点只能留在
  原位，因此锁拍要求它本来就在格点上。
- 目标：总挪动量最小。一个拍点被 k 个音的端点共用，它的挪动就计 k 次，即每个音的
  起拍、止拍挪动量分别计入总量。

拍位是浮点输入，内部全部转 ``Fraction`` 精确运算，避免 0.1+0.2 一类误差影响判格；
格点分母是 2 的幂，输出拍位本身都能被二进制浮点精确表示。

求解
----
拍点按序做动态规划：``dp_i(g) = w_i*|g/s - b_i| + min_{g'<g} dp_{i-1}(g')``，
候选格点按升序扫描即可线性维护前缀最小。同成本时保留更小的格点（结果确定、可复现）。
规模上限：12 个音 → 至多 24 个拍点、每点候选至多 ``8 * max_move + 1 <= 33`` 个。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Optional

# 拍位聚类容差：差值不超过它的端点视为同一个手工拍点。
EPS = 1e-9


@dataclass
class EndpointRef:
    """某个拍点上挂的一个音端点。"""
    note_id: int
    kind: str  # "start" | "end"

    def to_dict(self) -> dict:
        return {"note_id": self.note_id, "kind": self.kind}


@dataclass
class BeatPoint:
    index: int
    beat: float
    refs: list[EndpointRef]

    @property
    def weight(self) -> int:
        """共用该拍点的端点数：挪动一次按多少个音的起止拍计。"""
        return len(self.refs)

    @property
    def note_ids(self) -> list[int]:
        return sorted({r.note_id for r in self.refs})


@dataclass
class AlignmentConflict:
    code: str
    message: str
    note_ids: list[int]
    detail: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "code": self.code,
            "message": self.message,
            "note_ids": self.note_ids,
            "detail": self.detail,
        }


@dataclass
class AlignmentResult:
    feasible: bool
    # 拍点序号 -> 格点编号 g（新拍位 = g / subdiv）
    slot_by_point: dict[int, int]
    conflicts: list[AlignmentConflict]
    total_move: Optional[float] = None

    def to_dict(self) -> dict:
        return {
            "feasible": self.feasible,
            "slots": {str(i): g for i, g in self.slot_by_point.items()},
            "total_move": self.total_move,
            "conflicts": [c.to_dict() for c in self.conflicts],
        }


def build_beat_points(note_beats: list[tuple[int, float, float]]) -> list[BeatPoint]:
    """把 (note_id, start_beat, end_beat) 列表聚类成升序拍点。

    拍位差 <= EPS 的端点归入同一拍点（保留首次出现的浮点拍位值）。
    """
    endpoints: list[tuple[float, int, EndpointRef]] = []
    for note_id, start, end in note_beats:
        endpoints.append((start, note_id, EndpointRef(note_id, "start")))
        endpoints.append((end, note_id, EndpointRef(note_id, "end")))
    endpoints.sort(key=lambda x: (x[0], x[1], x[2].kind))

    points: list[BeatPoint] = []
    for beat, _note_id, ref in endpoints:
        if points and abs(beat - points[-1].beat) <= EPS:
            points[-1].refs.append(ref)
        else:
            points.append(BeatPoint(index=len(points), beat=beat, refs=[ref]))
    for i, p in enumerate(points):
        p.index = i
    return points


def _on_grid(beat_f: Fraction, subdiv: int) -> tuple[bool, Optional[int]]:
    scaled = beat_f * subdiv
    if scaled.denominator == 1:
        return True, int(scaled)
    return False, None


def _candidate_slots(beat_f: Fraction, subdiv: int, max_move: float) -> list[int]:
    """距拍位不超过 max_move 拍、编号非负的全部格点，升序。"""
    m = Fraction(str(max_move))
    lo = max(0, math.ceil((beat_f - m) * subdiv))
    hi = math.floor((beat_f + m) * subdiv)
    return list(range(lo, hi + 1))


def align_beats(
    points: list[BeatPoint],
    subdiv: int,
    max_move: float,
    locked_indices: Optional[set[int]] = None,
) -> AlignmentResult:
    """按模块文档中的模型求总挪动量最小的对拍方案。"""
    locked_indices = locked_indices or set()
    candidates: list[list[int]] = []
    conflicts: list[AlignmentConflict] = []

    # 第一遍：定每个拍点的候选格点，收集硬冲突。
    for point in points:
        beat_f = Fraction(str(point.beat))
        if point.index in locked_indices:
            on_grid, slot = _on_grid(beat_f, subdiv)
            if not on_grid:
                conflicts.append(
                    AlignmentConflict(
                        code="locked_off_grid",
                        message=(
                            f"拍点 {point.index}（第 {point.beat:g} 拍）被锁住，"
                            f"但它不在每拍 {subdiv} 格的格点上，无法原位保留"
                        ),
                        note_ids=point.note_ids,
                        detail={"beat": point.beat, "subdivisions": subdiv},
                    )
                )
                candidates.append([])
                continue
            candidates.append([slot])
            continue

        slots = _candidate_slots(beat_f, subdiv, max_move)
        if not slots:
            nearest = round(beat_f * subdiv) / subdiv
            conflicts.append(
                AlignmentConflict(
                    code="beat_unreachable",
                    message=(
                        f"拍点 {point.index}（第 {point.beat:g} 拍）在 ±{max_move:g} 拍内"
                        f"找不到每拍 {subdiv} 格的格点（最近格点约在第 {nearest:g} 拍）"
                    ),
                    note_ids=point.note_ids,
                    detail={
                        "beat": point.beat,
                        "max_move": max_move,
                        "nearest_grid_beat": nearest,
                    },
                )
            )
        candidates.append(slots)

    if conflicts:
        return AlignmentResult(feasible=False, slot_by_point={}, conflicts=conflicts)

    # 动态规划。每层 state[g] = (到本拍点选 g 的最小成本, 上一拍打点编号)；
    # 同成本保留更小的前驱格点，整体方案因此确定且偏向少挪动。
    # layers[i] 保留第 i 层完整状态，供结尾回溯。
    layers: list[dict[int, tuple[Fraction, Optional[int]]]] = []
    first = points[0]
    first_beat = Fraction(str(first.beat))
    layers.append({
        g: (first.weight * abs(Fraction(g, subdiv) - first_beat), None)
        for g in candidates[0]
    })

    for i in range(1, len(points)):
        point = points[i]
        beat_f = Fraction(str(point.beat))
        prev_sorted = [(g, layers[-1][g][0]) for g in sorted(layers[-1])]

        next_state: dict[int, tuple[Fraction, Optional[int]]] = {}
        ptr = 0
        best: Optional[tuple[Fraction, int]] = None  # (成本, 前驱格点)
        for g in candidates[i]:
            while ptr < len(prev_sorted) and prev_sorted[ptr][0] < g:
                cost, pg = prev_sorted[ptr][1], prev_sorted[ptr][0]
                if best is None or cost < best[0]:
                    best = (cost, pg)
                ptr += 1
            if best is None:
                continue  # 没有编号严格更小的前驱，该格点不可行
            move_cost = point.weight * abs(Fraction(g, subdiv) - beat_f)
            next_state[g] = (best[0] + move_cost, best[1])

        if not next_state:
            prev_point = points[i - 1]
            conflicts.append(
                AlignmentConflict(
                    code="order_conflict",
                    message=(
                        f"到拍点 {point.index}（第 {point.beat:g} 拍）为止，拍点在 "
                        f"±{max_move:g} 拍的可选格点内无法保持严格先后顺序：不同拍点不能"
                        "落到同一个格点，请放宽每拍挪动量或加密网格"
                    ),
                    note_ids=sorted(set(prev_point.note_ids + point.note_ids)),
                    detail={
                        "blocked_at_beat": point.beat,
                        "previous_beat": prev_point.beat,
                        "max_move": max_move,
                        "subdivisions": subdiv,
                    },
                )
            )
            return AlignmentResult(feasible=False, slot_by_point={}, conflicts=conflicts)
        layers.append(next_state)

    # 终点取成本最小、并列取最小编号（确定性）。
    final_slot = min(layers[-1], key=lambda g: (layers[-1][g][0], g))
    chosen: list[int] = [0] * len(points)
    chosen[-1] = final_slot
    for i in range(len(points) - 1, 0, -1):
        prev_g = layers[i][chosen[i]][1]
        assert prev_g is not None
        chosen[i - 1] = prev_g

    slot_by_point = {point.index: g for point, g in zip(points, chosen)}

    # 用端点独立复核总挪动量（浮点口径，与响应里每个音的挪动合计一致）。
    total = 0.0
    for point in points:
        new_beat = slot_by_point[point.index] / subdiv
        total += point.weight * abs(new_beat - point.beat)

    return AlignmentResult(
        feasible=True,
        slot_by_point=slot_by_point,
        conflicts=[],
        total_move=round(total, 9),
    )
