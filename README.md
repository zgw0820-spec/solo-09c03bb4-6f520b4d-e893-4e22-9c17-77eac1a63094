# IPTV 组播硬件转发表演练（FastAPI）

模拟一台只有 **两个组播硬件表槽（slot 0 / slot 1）** 的 IPTV 交换机。预置三个频道，
每个频道有各自的订阅口；网管可随时改选最多两个加速频道，延迟装表/撤表回执、模拟失败，
观察槽位占用、自动补装与报文转发路径。

## 预置数据

| 频道 | 订阅口 |
| --- | --- |
| `ch-sports` | `port-1`, `port-2`, `port-3` |
| `ch-news` | `port-4`, `port-5` |
| `ch-movies` | `port-6`, `port-7`, `port-8` |

## 实现的规则

1. **两个硬件槽，最多选两个频道**：`PUT /selection` 超过两个、含未知频道或重复频道直接 400。
2. **受理即占槽**：装表请求受理（进入 `installing`）的瞬间就分配并占用槽位，
   不等待回执；槽位在 `/state`、`/slots` 中立即显示为占用。
3. **释放条件只有两个**：装表回执失败（`install_failed`），或撤表回执成功。
   撤表处理期间（`withdrawing`）槽位仍被占用；撤表回执失败则表项与槽位都保留，频道继续走硬件。
4. **腾槽自动补装**：每次释放槽位后自动 `reconcile`，按当前选中名单的顺序，
   给仍是选中态、且没有在途/已装表项的频道补装；返回值里的 `backfilled_op_ids` 可看到补装的操作号。
5. **失败可重试**：装表失败的频道不会被自动补装，可 `POST /channels/{id}/retry-install`；
   重新选中该频道本身也会清除失败态并参与下一轮补装。撤表失败可用 `retry-withdraw` 再发一次。
6. **硬件/软件判定**：仅当频道状态为 `installed`（装表已确认且无在途撤表）时走硬件，
   其余状态（`absent` / `installing` / `withdrawing` / `install_failed`）全部走软件。
7. **网管不等回执**：改选、撤表、发报文都不需要等待任何在途操作的回执。
   在 `installing` 期间请求撤表会被记为“延迟撤表”（`withdraw_requested=true`）：
   装表成功后自动发起撤表；若装表失败则撤表意图自动取消，不会产生悬空操作。
8. **编号报文恰好一份**：每个 `(频道, seq)` 报文一次性派发到该频道**每个订阅口恰好一份**
   （端口去重、单次生成），并记录每个口的实际路径（hardware/software）与槽位号，
   可按编号 `GET /channels/{id}/packets/{seq}` 查询；重复 seq 返回 409（seq 按频道独立）。
9. 全部状态变更在 `RLock` 下进行，引擎内部带不变量自检（租约数 ≤ 槽数、一个频道最多一个槽、
   每个 pending 操作都指向有效租约），每次变更后断言。
10. **回执不串轮、操作号不复用**：回执 API 仍是 `POST /operations/{整数 op_id}/ack`。
   操作号由数据卷上的账本（`$DRILL_STATE_DIR/ledger.json`）分配，**跨 `/admin/reset`
    和进程重启都只增不减**：重置/重启后新操作号一定大于此前发过的所有号。因此上一轮的
    迟到回执在新一轮里查不到对应操作，返回 **404**，且在任何状态变更之前返回——槽位占用、
    自动补装、报文转发路径都不受影响；本轮产生的回执仍正常处理。
    账本写入采用临时文件 + `fsync` + 原子 `rename` + 目录 `fsync`，并用文件锁串行化；
    损坏或不可读时拒绝启动/分配（fail-closed），绝不悄悄从 1 重新计数。
11. **重置失败保留当前演练**：`/admin/reset` 先写账本（session +1），成功后才替换引擎。
    写盘失败返回 500，当前引擎原封不动：原有报文仍可按编号查询，在途操作仍可确认。
12. **重置/重启后演练仍为空**：只有操作号高水位和 session 计数持久化，频道、选表、槽位、
    报文、操作记录都在内存中，所以新一轮从空状态开始（`/state` 的 `session` 字段可区分轮次）。

## 目录结构

```
app/
  engine.py     # 核心状态机：槽位租约、装表/撤表/回执、补装、报文记录、不变量
  store.py      # 持久化操作号账本：跨重置/重启单调递增，原子写 + fsync
  runtime.py    # 当前演练引擎 + 账本；所有请求与 reset 在进程锁下串行
  models.py     # Pydantic 请求/响应模型
  main.py       # FastAPI 路由与预置数据
tests/
  test_engine.py        # 状态机单测（unittest）
  test_api.py           # HTTP 端到端测试（TestClient）
  test_stale_receipts.py# 重置/重启后迟到回执、重置失败、账本单测
  _support.py           # 测试用隔离状态目录（先于 app.main 导入）
scripts/
  try-api.sh            # 完整换表演练 curl 脚本
  demo-stale-ack.sh     # 重置/重启后迟到回执演示（含期望 404 自检）
Dockerfile
docker-compose.yml
requirements.txt
```

## 用 Docker Compose 启动

```bash
docker compose up --build -d
docker compose ps            # 健康检查通过后
curl http://127.0.0.1:8000/   # 服务信息
# 交互文档： http://127.0.0.1:8000/docs
```

停止：`docker compose down`（命名卷 `drill-state` 保留，操作号高水位继续有效）。
重置演练状态：`curl -X POST http://127.0.0.1:8000/admin/reset`（演练清空，操作号继续递增）。
彻底换一个数据卷（新操作号空间）：`docker compose down -v`。

数据卷与环境变量说明：

| 项 | 值 |
| --- | --- |
| 账本文件 | `/data/ledger.json`（容器内，命名卷 `drill-state`） |
| `DRILL_STATE_DIR` | 账本目录；Dockerfile/compose 固定为 `/data`，本地默认为 `./state` |
| 持久化内容 | 仅 `max_op_id`（已发最大操作号）和 `generation`（演练轮次） |
| 不持久化 | 频道/选表/槽位/操作/报文，重启后从空状态开始 |

## 可试跑的 API 请求

启动后执行脚本（脚本内置每步说明与末尾的恰好一次自检）：

```bash
bash scripts/try-api.sh
```

手工最小示例：

```bash
# 1) 选两个频道 -> 两个装表操作立即占槽，等待回执
curl -sS -X PUT http://127.0.0.1:8000/selection \
  -H 'Content-Type: application/json' \
  -d '{"channels": ["ch-sports", "ch-news"]}'

# 2) 查看在途操作并回执（success=false 即模拟失败）
curl -sS 'http://127.0.0.1:8000/operations?pending_only=true'
# op_id 以接口返回为准（跨重置/重启单调递增，不要假设从 1 开始）
curl -sS -X POST http://127.0.0.1:8000/operations/1/ack \
  -H 'Content-Type: application/json' -d '{"success": true}'

# 3) 不等回执也能发报文；确认装表前走软件，确认后走硬件
curl -sS -X POST http://127.0.0.1:8000/channels/ch-sports/packets \
  -H 'Content-Type: application/json' -d '{"seq": 1, "payload": "hello"}'

# 4) 换表：撤 ch-sports、排队 ch-movies；撤表成功后 movies 自动补装
curl -sS -X PUT http://127.0.0.1:8000/selection \
  -H 'Content-Type: application/json' \
  -d '{"channels": ["ch-news", "ch-movies"]}'

# 5) 按编号查询每个订阅口的实收情况与转发路径
curl -sS http://127.0.0.1:8000/channels/ch-sports/packets/1
```

## 延迟回执演示（重置与重启后）

```bash
# 完整演示：重置阶段的迟到回执 + docker compose restart 后的迟到回执
bash scripts/demo-stale-ack.sh

# 仅重置阶段（无需 Docker）
SKIP_RESTART=1 bash scripts/demo-stale-ack.sh
```

脚本会逐步打印并自检；核心 API 请求等价于：

```bash
BASE=http://127.0.0.1:8000
j() { curl -sS -H 'Content-Type: application/json' "$@"; echo; }

# --- 第一轮：ch-sports + ch-news 装表，记住 ch-sports 的操作号 1 ---
j -X POST $BASE/admin/reset
j -X PUT $BASE/selection -d '{"channels": ["ch-sports", "ch-news"]}'
# [{"op_id":1,"channel":"ch-sports","kind":"install","state":"pending",...},
#  {"op_id":2,"channel":"ch-news",  "kind":"install","state":"pending",...}]

# --- 重置，给新闻频道重新装表 ---
j -X POST $BASE/admin/reset          # {"reset":true,"session":2,"next_op_id":3}
j -X PUT $BASE/selection -d '{"channels": ["ch-news"]}'
j $BASE/channels/ch-news             # installing, op_id=3（不是 1，未复用）

# --- 上一轮体育频道的迟到回执：404，新闻频道不受影响 ---
curl -sS -o /tmp/b -w '%{http_code}\n' -X POST $BASE/operations/1/ack \
  -H 'Content-Type: application/json' -d '{"success": true}'   # 404
cat /tmp/b                            # {"detail":"unknown or expired operation: 1"}
j $BASE/channels/ch-news             # 仍是 installing / software / slot 0
j $BASE/slots                        # 槽位占用未变
j $BASE/channels/ch-news/packets/1   # 已发报文记录与路径未变

# --- 本轮自己的回执正常处理 ---
j -X POST $BASE/operations/3/ack -H 'Content-Type: application/json' \
  -d '{"success": true}'             # 200 -> news installed/hardware

# --- 重启（docker compose restart iptv，同一数据卷）后再次迟到回执 ---
# 重启前留一个 pending op=6；重启后新装表 op=7（> 6）
j -X POST $BASE/operations/6/ack -H 'Content-Type: application/json' \
  -d '{"success": true}'             # 404
```

撤表回执同理：上一轮已撤表/在撤表的 op 号在新一轮中也会返回 404，
不会释放或占用新一轮的槽位，也不会触发补装。

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 服务信息、预置频道、当前 session |
| POST | `/admin/reset` | 开始新一轮空演练（操作号继续递增；失败时保留当前演练） |
| GET | `/admin/status` | 当前 session、下一个操作号、账本目录 |
| GET | `/state` | 全局快照（session、槽位、频道、pending 操作、报文数） |
| GET | `/slots` | 两个槽位的占用情况 |
| GET | `/channels`、`/channels/{id}` | 频道视图（状态、路径、槽位、订阅口） |
| PUT | `/selection` | 改选加速频道（≤2，无需等回执） |
| GET | `/selection` | 当前选中名单 |
| POST | `/channels/{id}/withdraw` | 手动撤表（installing 时自动转延迟撤表） |
| POST | `/channels/{id}/retry-install` | 重试失败的装表 |
| POST | `/channels/{id}/retry-withdraw` | 重试失败的撤表 |
| GET | `/operations?pending_only=true` | 操作列表 |
| POST | `/operations/{op_id}/ack` | 延迟回执，`success=false` 模拟失败；上一轮/未知 op_id 返回 404 |
| POST | `/channels/{id}/packets` | 发编号报文（seq 频道内唯一） |
| GET | `/channels/{id}/packets/{seq}` | 按编号查实收口与路径 |
| GET | `/packets?channel=...` | 报文清单 |
| GET | `/events` | 事件日志（受理/回执/补装/发报文） |

频道状态机：`absent → installing → installed → withdrawing → absent`，
装表失败分支：`installing → install_failed →（重试/重选）→ installing`。

## 本地自测（无 Docker 时）

```bash
DRILL_STATE_DIR=$(mktemp -d) python3 -m unittest discover -s tests -v
# 测试自身会用临时目录，不写入仓库；本地直接跑服务可指定独立目录：
DRILL_STATE_DIR=/tmp/drill-state uvicorn app.main:app --port 8000
```

## 实测结果（本轮修复后）

- 单元/接口测试：**37/37 通过**（`unittest discover`，36 个原有+新增用例，
  覆盖换表、延迟撤表、装表/撤表失败重试、占槽/释放/补装、恰好一次投递，
  以及：重置后旧装表/撤表回执 404 且状态零变化、重启后操作号继续递增、
  重置失败保留当前演练、账本损坏 fail-closed、原子写无残留临时文件）。
- 真实 uvicorn 进程（非 Docker）实测：
  - `scripts/try-api.sh` 跑通 14 步换表演练，`EXACT-ONCE: PASS`。
  - `scripts/demo-stale-ack.sh`（配 `RESTART_CMD` 模拟进程重启）输出 `DEMO: PASS`：
    第一轮 ch-sports 装表 op=1 → 重置 → 第二轮 ch-news 装表 op=3 →
    对 op=1 回执得到 **404**，news 仍 `installing/software`、槽位与报文记录逐字节不变 →
    本轮 op=3 回执 200 转 `installed/hardware`；重置后再对上一轮撤表 op=4 回执仍 404。
  - 重启实测：同一 `DRILL_STATE_DIR` 杀掉并重启 uvicorn，重启前 pending op=6，
    重启后 `/state` 为空（`packet_count=0`，频道全 `absent`），新装表 op=7 > 6；
    对 op=6 回执 404，对 op=7 回执 200。
- 并发压力：8 线程 × 300 次随机操作（改选/回执/撤表/重试/发报文/重置，全部经过
  `Runtime.lock`），无异常，槽位始终 ≤ 2。
- 账本文件示例：`{"generation":3,"max_op_id":8,"version":1}`，目录内无临时文件残留。

## 未完成项 / 简化说明

- 只有操作号高水位与轮次计数持久化；频道/选表/槽位/操作/报文仍在内存中，
  重启或重置后从空状态开始（这正是演练要求）。
- 报文是同步生成的投递记录，没有真实 UDP 组播 socket、订阅口没有真实网络栈。
- 无鉴权/多租户，网管接口默认本机开放；生产部署需自行加认证与网络隔离。
- 运行环境没有 Docker 守护进程（`docker` 命令不存在），因此 **Docker Compose 的
  `build/up/restart` 未在本机实际执行**；已验证 Dockerfile/compose 配置结构
  （数据卷 `drill-state`、`DRILL_STATE_DIR=/data`、健康检查）与本地真实 uvicorn
  进程重启行为，容器内行为应一致，但容器实测仍需在有 Docker 的机器上跑。
- Uvicorn 按单进程部署；账本有跨进程 `flock`，但两个进程各自的内存演练状态互不共享，
  不适合多 worker。
- 未引入 pytest，测试基于标准库 `unittest`，减少依赖。
