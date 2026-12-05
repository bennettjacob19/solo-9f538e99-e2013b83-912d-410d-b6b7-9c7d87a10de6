# 单网关改路由演练台（gateway-drill）

网管试换管理网段下一跳的演练平台：FastAPI 模拟单网关，内置 IPv4 路由表和两个
本地 UDP 回显端（`echo-a` / `echo-b`，各代表一个候选下一跳）。试改先生效到有效
路由表，再用真实 UDP 探测的回包在时限内确认；确认不了就自动撤回。

## 快速开始

```bash
docker compose up --build
# 打开 http://127.0.0.1:8000/docs （Swagger UI，可直接填参演练）
```

本地无 Docker 时：

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000   # 与容器 CMD 一致
```

内置路由表（正式表，可用 `POST /routes` 改）：

| 前缀 | 下一跳 |
|---|---|
| 0.0.0.0/0 | echo-a |
| 10.0.0.0/8 | echo-a |
| 10.1.0.0/16 | echo-a |
| 10.2.0.0/16 | echo-b |
| 192.168.0.0/16 | echo-b |

## 演练流程（/docs 或 curl）

```bash
# 1) 发起试改：每次只能一个、必须是已有前缀、必须设确认时限
curl -X POST :8000/trials -H 'Content-Type: application/json' \
  -d '{"prefix":"10.1.0.0/16","new_endpoint":"echo-b","confirm_seconds":30}'

# 2) 探测：按最长前缀匹配选端，实发 UDP，默认等回包 1s，
#    返回实发端/实收端(replied_from)和试改状态
curl -X POST :8000/probes -H 'Content-Type: application/json' -d '{"target":"10.1.0.9"}'

# 3a) 回包被暂扣模拟迟到：先 hold 再 release
curl -X POST :8000/endpoints/echo-b/hold
curl -X POST :8000/endpoints/echo-b/release

# 3b) 等待确认期间改其他前缀：不相交的照常生效，相交的 409 暂缓、可稍后重提
curl -X POST :8000/routes -H 'Content-Type: application/json' \
  -d '{"prefix":"192.168.0.0/16","endpoint":"echo-a"}'

# 4) 查看与收尾
curl :8000/routes            # 正式表 / 有效表（含在途试改）/ 试改状态
curl :8000/probes            # 探测记录（含作废原因）
curl :8000/trials/history    # 已结束试改
curl -X DELETE :8000/trials/current   # 手动撤回在途试改
curl -X POST :8000/admin/reset        # 复位演练台
```

## 已实现的规则

- **试改**：每次仅一个在途试改（并发第二个返回 409）；只能试改正式表已有前缀
  （404）；新下一跳须与现网不同（400）；确认时限 1–600s。试改立即叠加到有效表。
- **计时抗校时跳变**：试改窗口、`remaining_seconds` 与回包截止判定全部以单调
  时钟（`time.monotonic`，实际经过时间）为准，主机 `settimeofday` 把时间拨快/
  拨慢都不改变真实窗口；`started_at`/`deadline`/`finished_at` 等 UTC 字段按原
  墙钟语义保留，仅作记录与展示。仅当回包在**单调截止点之前**到达且路由匹配时
  才允许确认。
- **确认**：时限内，凭“经本次试改路由发出的探测”（匹配前缀＝试改前缀且实发端＝
  新下一跳）的回包确认，确认后写入正式表。经其他路由的探测只确认探测本身。
- **迟到/作废**：回包到达先按单调时钟做到期裁决；探测发出后目标改走别的路由
  （匹配前缀或下一跳任一变化），旧回包作废（`void / route_changed`），挂起探测
  在读取时也按当前有效表惰性作废。校时回拨导致的“过期试改”不可能被迟到回包确认。
- **到期撤回**：后台监视器按**单调剩余时间**调度（校时跳变不扭曲其睡眠时长）
  ＋每次交互惰性裁决兜底，到期未确认自动撤回（`rolled_back / deadline_exceeded`），
  即使期间没有任何请求也会撤回；已生效的正式改动全部保留。
- **`GET /routes` 同一时点快照**：一次到期裁决后在同一同步临界区内派生正式表、
  有效表与试改视图（响应新增 `as_of`）；若处理恰好跨过截止点，返回撤回后的
  一致快照（`trial=null`、有效表＝正式表），三件套不会跨时点拼接。
- **等待期间的正式改动**：与在途试改前缀相交的 409 暂缓（可稍后重提），不相交
  的照常立即生效。
- **回显端**：`hold` 暂扣回包、`release` 放行；按回包源端口识别实收端
  （`replied_from`）；计数器（received/replied/held）可查。

## 实测结果

### 校时跳变修复验证（2026-12-05，修复后）

修复前先用偏移墙钟源的复现脚本确认了两个故障（`app.manager._now` 偏移 ±2h，
单调时钟与真实 UDP 照常）：拨快后 30s 试改在首次探测时即被判 `deadline_exceeded`、
探测改走旧端 echo-a；拨慢后 1s 试改在真实到期 1.6s 后仍 `pending`（监视器按墙钟
算出约 2h 睡眠），迟到回包反而 `confirmed` 并写入正式表。

修复后验证（本机 Python 3.11，依赖按 requirements 安装到 user site）：

- `python3 -m pytest tests/ -q`：**12 passed**（原 8 个端到端用例全部保持通过，
  新增 `tests/test_clock_skew.py` 4 个回归用例，约 9.6s）：
  - `test_forward_clock_jump_still_confirms_on_time_reply`：试改发起后墙钟拨快
    2h，`remaining_seconds` 仍 >20、UTC `deadline` 字段不变；探测仍发往新下一跳
    echo-b，准时回包 `confirmed`，试改 `confirmed/probe_reply_via_trial_route`
    且正式表落为 echo-b。
  - `test_backward_clock_jump_auto_rollback_without_query_and_late_reply_void`：
    墙钟拨慢 2h、echo-a 暂扣回包；真实 1s 窗口到期后**全程不调用任何 manager
    方法**，后台监视器自动 `rolled_back/deadline_exceeded`；放行迟到回包后探测
    `void/route_changed`，正式表保持 echo-b，历史无 confirmed。
  - `test_routes_snapshot_coherent_and_crosses_deadline`：在途时快照三件套一致
    （正式表 echo-a / 有效表 echo-b / trial pending 且剩余秒数正确），墙钟再
    拨快 5h 仍一致；1s 短试改跨过截止点后快照 `trial=null` 且 committed==effective。
  - `test_http_get_routes_crossing_deadline_is_consistent`：经 FastAPI/ASGI 真实
    路由走 `POST /trials`→`GET /routes`→等待跨截止→再 `GET /routes`，断言同一
    时点一致性与历史撤回记录、UTC 字段完整。
- **变异核对**：把 `app/manager.py`、`app/main.py` 临时换回 git HEAD 原始版本后
  运行新用例，3 个校时/快照用例如期失败（拨快用例 `remaining_seconds == 0.0`、
  拨慢用例试改仍 pending、快照方法不存在）；恢复修复版后 12 passed。
- **真实服务 HTTP 自测**：以 Dockerfile 同一 CMD
  （`uvicorn app.main:app --host 0.0.0.0 --port 8000`，默认 UDP 9001/9002）
  启动，`GET /docs` 200、`/openapi.json` 正常；18 项 HTTP 检查全部 PASS，覆盖：
  /docs 可用；30s 试改＋探测确认落正式表；1s 试改后**静默 1.4s 不发请求**再查
  `/routes`，得到撤回后一致快照（`trial=null`、committed==effective）且历史为
  `deadline_exceeded`；hold→到期撤回→release 迟到回包→`void/route_changed`、
  正式表不变；端点计数正确。
- `docker-compose.yml` 经 PyYAML 解析、Dockerfile 关键指令逐项核对通过。
  本沙箱**无 docker/podman 二进制、无 daemon、无 root**，故未能实际
  `docker compose up --build`；容器内 CMD 与上述实测命令逐字一致，端口/环境
  变量与 compose 相同。

### 基线演练（2026-12-04，修复前原有 8 用例）

本机无 Docker（`docker`/`docker-compose` 不存在），**镜像未实际构建**；
compose 文件经 PyYAML 结构校验通过，容器启动命令与下列本地实测命令完全一致
（`uvicorn app.main:app --host 0.0.0.0 --port 8000`）。

- `pytest tests/ -v`：**8 passed in 4.52s**（真实拉起 uvicorn 子进程、真实 UDP
  收发，覆盖：/docs 可用、最长前缀匹配、时限内确认、迟到回包作废＋撤回、到期
  撤回保留正式改动、等待期间相交/不相交改动、路由变更作废旧回包、参数校验）。
- 手工 curl 复测（默认端口 8000/9001/9002）：
  - 试改 `10.1.0.0/16 → echo-b`（20s），探测 `10.1.0.9` → `confirmed`，
    `replied_from=echo-b`，`confirmed_by` 等于探测 token，正式表落为 echo-b。
  - 暂扣 echo-b＋时限 2s：探测挂起 → 到期 `rolled_back/deadline_exceeded` →
    放行后迟到回包 `void/route_changed`，正式表保持 echo-a。
  - 时限 1s 不探测：到期撤回，`10.2.0.0/16` 回到 echo-b，期间对
    `192.168.0.0/16` 的正式改动保留为 echo-a。
  - 等待确认期间：改 `10.0.0.0/8`（相交）→ 409 暂缓；改 `192.168.0.0/16`
    （不相交）→ 200 生效。

## 待补项

- 两次验证环境均无 Docker（无 `docker`/`docker-compose`、无 daemon、非 root），
  镜像未实际构建、`docker compose up` 未在本机执行；compose/Dockerfile 已做
  YAML 与指令核对，且容器 CMD 已用本机 uvicorn 逐字实测。请在有 Docker 的环境
  执行 `docker compose up --build` 后打开 http://127.0.0.1:8000/docs 冒烟，
  并在 CI 补 `docker compose build` + 冒烟。
- 校时跳变目前通过进程内偏移墙钟源＋真实 UDP 回归覆盖（与 `settimeofday` 只改
  墙钟、不动单调时钟的机制一致）；尚未在容器内用 `faketime`/真实 `date -s`
  做操作系统级跳变演练，可补一条 Compose 下的校时冒烟。
- 回显端目前与网关同进程（127.0.0.1）；可拆为独立容器/命名空间以更真实模拟
  下一跳，需要为回显端加控制面。
- 状态仅存内存，重启即丢；如需审计可持久化试改/探测历史。
- 无认证鉴权，/docs 直接可改路由；仅限隔离演练环境使用。
- 仅 IPv4 单网关；未模拟 ICMP 不可达、丢包率、RTT 与多跳拓扑。
- 试改历史只保留最近 20 条；暂缓的改动不落库，需调用方自行重提。
