# 备用吉他换谱 API

给"临时换了一把备用吉他"的乐手重新排指法：录入六根弦的空弦音高、最高品、跨度上限，
和最多 12 个音（半音编号 + 起止拍），由服务为每个音找出 (弦, 品)。

- 每个音从**起拍（含）到止拍（不含）**占用所选弦；同一根弦上时间重叠的音不能共存。
- 同响的音因此必然分在不同弦上。
- 所有**同一瞬间按住的非零品**（按住的品）的最高品与最低品之差不得超过 `max_span`；
  空弦（0 品）不计，换把后不再同时按住的音互不牵制。
- 固定弦品是硬约束，重排时原样保留。
- 排不出时返回 409 + 冲突说明（含最小冲突音集合），**库内现用谱、固定项、拍位都不改**，版本号也不变。
- **对拍**：手工填的起止拍没对齐节拍格时，可一次量化到每拍 2/4/8 格的网格，只改拍位、不动弦品。

## 启动

```bash
docker compose up --build
```

打开 <http://localhost:8000/docs> 直接演示。数据在命名卷 `tablet-data` 中的 SQLite 文件
（容器内 `/data/tablet.db`）。

本地不用容器：

```bash
pip install -r requirements.txt
uvicorn app.main:app --reload
```

## API 一览

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| GET | `/health` | 健康检查（compose healthcheck 用） |
| POST | `/songs` | 建谱：标题、6 根空弦音高（1→6 弦）、`max_fret`、`max_span`、1..12 个音 |
| GET | `/songs` | 列表 |
| GET | `/songs/{id}?include_runs=true` | 详情；`include_runs` 返回最近 20 次重排与冲突记录 |
| DELETE | `/songs/{id}` | 删除 |
| POST | `/songs/{id}/runs` | **重排**；请求体可带 `fixes`（固定/解除）与 `timings`（更正起止拍），先应用到内存副本再求解 |
| POST | `/songs/{id}/align` | **对拍**：把起止拍一次对齐到节拍格（每拍 2/4/8 格），只改拍位 |
| POST | `/songs/{id}/fix` | 单独固定/解除某音（`string`+`fret`，或两者省略=解除） |
| POST | `/songs/{id}/timing` | 单独更正某音起止拍 |

`/runs` 成功响应的 `run` 字段：

- `changed_note_ids`：相对现用谱**被改弹的音**（此前没有指法的音不算）
- `assignments` / `candidates`：本次结果与每个音的全部候选弦品

冲突码（`409` 响应 `conflict[].code`）：

| code | 含义 |
| --- | --- |
| `no_placement` | 该音在所有弦与 0..`max_fret` 品上都无法发出目标音高 |
| `invalid_fixed` | 固定的弦品发不出该音高，或超最高品 |
| `too_many_simultaneous` | 某一瞬间同响音超过 6 个 |
| `forced_string_clash` | 两个同响音都只有同一根弦可选 |
| `fixed_string_overlap` | 两个固定项在同一弦且时间重叠 |
| `fixed_span_exceeded` | 两个固定项时间重叠、同时按住，品差超过 `max_span` |
| `unsatisfiable` | 组合约束无解；`detail.notes` 给出**最小冲突音集合**及各候选 |
| `stale_version` | 传入的 `expected_version` 与当前版本不符（乐观并发） |

## 对拍（beat alignment）

手工录入的起止拍常常没落在节拍格上。`POST /songs/{id}/align` 把整首谱的拍位一次量化：

请求体：

| 字段 | 说明 |
| --- | --- |
| `subdivisions` | 每拍格数，只接受 `2`、`4`、`8`（格宽 1/2、1/4、1/8 拍） |
| `max_move` | 每个拍点最多挪动多少拍，`0..4`；`0` 表示只接受本来就在格点上的拍位 |
| `locked_beats` | 要锁住的拍位列表（必须是谱面上实际存在的拍点，且本来就在格点上），锁住后原位保留 |
| `expected_version` | 可选乐观并发版本号 |

规则：

- **同拍共格**：同一拍位上的若干起拍/止拍属于同一个拍点，对齐后仍在同一个格点。
- **异拍保序**：不同拍点按原顺序映射到**严格递增**的格点，不会挤进同一个格；挤不下时返回冲突。
- **挪动上限**：每个拍点的新格点距原拍位不超过 `max_move` 拍，格点编号不为负。
- **锁拍**：锁住的拍点只能留在原位；锁住不在格点上的拍位返回 409 `locked_off_grid`。
- **目标函数**：每个音的起拍、止拍挪动量**分别计入**总挪动（一个拍点被 k 个端点共用就计 k 次），
  选总量最小的一组；总成本相同时偏向更小（靠前）的格点，结果确定可复现。
- **只改拍位**：弦品与固定项一律不动；对齐后还会用独立校验器复核指法仍合法。

成功响应的 `alignment` 字段含 `total_move`、每个受影响音的 `before/after` 拍位与
`start_shift/end_shift`、全部拍点的前后位置（`beat_points[].beat → grid_slot/aligned_beat`），
以及 `layout_valid_after` 防御性复核结果。失败（409）时拍位、弦品、固定项均不入库。

对拍前置条件与冲突码：

| code | 含义 |
| --- | --- |
| `layout_not_ready` | 现用指法未排好或已失效（如改拍后同弦重叠），需先成功重排 |
| `locked_off_grid` | 锁住的拍位不在所选网格的格点上，无法原位保留 |
| `beat_unreachable` | 某拍点在 `max_move` 内没有任何格点（含 `max_move=0` 但拍位不在格上） |
| `order_conflict` | 若干拍点在允许范围内找不到保持先后顺序的互异格点（拍点挤一格） |
| `snapshot_changed` | 计算期间本谱的拍位/弦品/固定项被其他操作修改，本次结果不入库 |
| `stale_version` | `expected_version` 与当前版本不符 |

并发模型：DP 计算在数据库事务之外进行，**不持写锁**，计算期间其他谱（以及本谱）都能照常编辑；
保存时开启短写事务并复核计算前快照，发现本谱已变就拒绝落库（记一条 `alignment_stale` run）。
对拍记录与重排共用 `runs` 表，状态为 `alignment_ok` / `alignment_infeasible` / `alignment_stale`。

## 语义细节

- 半开区间：前音在止拍处让出弦，所以 `[0,1)` 与 `[1,2)` 可以共用同一根弦。
- 跨度为**同时按住**的约束（两个时间重叠且都按品的音），不是逐音对整首。全部为空弦时跨度为 0，任何 `max_span` 都可解。
- 候选顺序优先保留现用弦品、其次低品、再次低弦号，因此重复重排结果稳定（同一输入同一输出）。
- 联合求解受约束的子集；分离的音组不会拖累彼此。
- 可解但需换位时输出被改弹的 `changed_note_ids`；固定项始终出现在 `assignments` 中。

## 实现

- `app/main.py`：FastAPI 路由、Pydantic 校验、内存副本上应用 `fixes`/`timings`，
  仅当求解成功才在同一 SQLite 事务里写 `notes` 与 `runs`。对拍端点分两阶段：
  短读事务取快照 → 事务外计算 → 短写事务（`BEGIN IMMEDIATE`）复核快照后落库。
- `app/solver.py`：候选枚举 → 预检（无解/固定冲突/同响超 6）→ 回溯搜索（前向剪枝：弦上区间重叠 + 同时按住时的品差）
  → 若失败，用删除法求最小不可满足子集（MUS）。
- `app/alignment.py`：端点聚类成拍点 → 每点枚举 `max_move` 内的非负格点（锁拍限定原位）
  → 有序动态规划求总挪动量最小的严格递增格点序列，前缀最小值线性转移，同成本取小格点；
  拍位用 `Fraction` 精确运算，避免浮点误差影响判格。
- `app/db.py`：标准库 `sqlite3`，WAL，`songs` / `notes` / `runs` 三表，run 记录保存请求与结果快照。

## 测试

```bash
pip install -r requirements-dev.txt
pytest -q
```

共 61 个测试：求解器单测 20 个、对拍求解器单测 14 个、API 端到端 23 个（重排 12 + 对拍 11）、
随机性质测试 4 个（重排可行解过独立校验器、MUS 最小性；对拍 500 组随机拍位验证网格/保序/
挪动上限/同拍共格，锁拍解验证锁点原位）。

另外用真实 uvicorn 实例手工验证了：

- `/docs` 与 OpenAPI 中新端点的请求模型与 409 响应说明；
- 几个拍点挤一格：`order_conflict` 返回 409 且库内不动，加密网格或放宽 `max_move` 后成功；
- 计算中改拍：慢钩子制造 1.5s 计算窗口，窗口内改本谱拍位 → 保存时 `snapshot_changed` 409、
  改拍方数据保留、记 `alignment_stale`；窗口内改**其他谱** → 本谱对拍照常成功；
- 冲突后重新读取再对拍可成功，`runs` 表状态与版本号正确。

## 未做/限制

- 只支持单乐句（每首最多 12 音），没有多乐句分段、推弦/泛音/变调夹等吉他特例。
- 对拍只量化拍位，不重排指法；拍点太密、`max_move` 又太小时会以 `order_conflict` 拒绝，
  需要加密网格（2→4→8）或放宽每拍挪动量。
- 冲突服务端已能诊断；演示里没有可视化指板前端，用 `/docs` 的 JSON 查看。
- 没有鉴权；SQLite 单文件适合作业演示，高并发需换 Postgres。
