# 机房网关断源对时告警演练

网关对时源中断后，告警仍要发出，值班员还要知道这条告警的时间**有多准**。
本项目用 FastAPI + 虚拟时钟做本地演练：录入告警的网关本地时刻，补报带本地时刻和
UTC 范围的对时样本，按漂移上限把样本窗口推到告警时刻取交集；等待上限一到必须
发布，没有可用交集则标 **待核** 且保留原本地时间标注。

## 运行

```bash
docker compose up --build
# 打开 http://localhost:8000/docs 演示
```

本地不用 Docker：

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000
```

自动化测试与演练脚本：

```bash
pip install -r requirements-dev.txt
python -m pytest -q
python scripts/demo.py            # 需要服务已启动
```

## 时间语义

| 概念 | 含义 |
| --- | --- |
| `local_ts` | 网关本地墙钟读数（告警和样本都用它做锚点）。可带偏移，或给 `local_offset_minutes`（默认 480，即 +08:00）。 |
| `utc_low` / `utc_high` | 对时样本那个本地读数对应的**真实 UTC 区间**，缺省按 UTC 解析。 |
| `drift_ppm` | 本地钟相对 UTC 的最大速率误差（百万分率），默认 75。 |
| `wait_cap_minutes` | **收件后**必须发布的最长等待，默认 15 分钟。 |
| `report_lag_minutes` | 告警记录本身在采集端积压了多久；只作说明，不推迟等待上限。 |

投影公式（`app/timeline.py: project_sample_to_alarm`）：

```
D      = L_alarm - L_sample                     （本地读数差）
r      = drift_ppm * 1e-6
slack  = |D| * r / (1 - r)                      （自洽的速率误差上界）
window = [utc_low + D - slack, utc_high + D + slack]
```

所有样本投影后取交集；交集为空即“没有可用范围”。`slack` 取 `r|D|/(1-r)` 而不是
`r|D|`：投影误差满足 `|E| <= r|D| + r|E|`，后者会略微低估上界。

## 发布规则

- 告警入队后状态 `待发布`；等待期内可继续收补报样本，窗口会缩小或失效。
- 收到满 `wait_cap_minutes`：
  - 交集非空 → `已发布`，附 UTC 窗口与 `utc_accuracy_seconds`（半宽）；
  - 交集为空 / 无可用样本 → `待核`，不给数值时间声明，原本地时间原样保留。
- 已发布告警的 `utc_window` **冻结**（`window_final: true`）。之后的样本只记录在
  `ignored_after_publish` 与 `review_utc_window`（仅供复核，不参与发布标注）。
- 可选 `target_accuracy_seconds`：窗口半宽达标即可提前发布（默认不启用，必须等满上限）。

## 改漂移上限（先核查，后生效）

值班员要把 `drift_ppm` 改到新值（范围仍为 **1～1000 ppm**），必须先用**本轮**对时样本
证明新值成立。流程在 `/docs` 里分两步，不能一步改：

| 步骤 | 方法/路径 | 作用 |
| --- | --- | --- |
| 1 | `POST /api/config/drift-cap/check` | 只核查、不改配；返回本轮 `round_id`/`revision` |
| 2 | `POST /api/config/drift-cap` | 带第 1 步的 `checked_round` + `checked_revision` 提交，重新核查后生效 |

核查规则（`app/timeline.py: check_drift_cap`）：

- **至少两个不同的本地读数**。样本不足（0/1 个读数，或多个样本共用同一读数却互不矛盾）→
  `needs_more_samples: true`，提示补样，不发配置。
- 每个样本必须能在自己的 UTC 范围内**取到一个真实时刻**（范围非空）。
- **整组取值须同时成立**：为每个样本选一个真实时刻，所有样本的范围约束和两两约束同时满足。
  这是一组差分约束，用 STP（Bellman-Ford 判负环）求解；可行时返回一组具体见证
  `witness[].conforming_true_utc`。
- **同一本地读数对应同一真实时刻**：本地差 `D = 0` 时强制真实差 `E = 0`，两样本的 UTC 范围
  必须相交。
- **两两误差规则**：设 `D = L_i - L_j`、`E = T_i - T_j`、`r = ppm*1e-6`，
  要求 `|E - D| <= r|E|`，等价于 `D > 0` 时 `E ∈ [D/(1+r), D/(1-r)]`（`D < 0` 对称）。
- 不成立 → `conflicting_sample_ids` 返回**互相矛盾的两个样本号**。先检查真实不可行的两两配对，
  取“错得最多”的一对（可能是**非相邻**样本）；所有配对单独都可行、但整体无解时，返回负环上
  的两个样本号。
- 核查期间仍可继续录入样本。改配时若本轮或样本集已变化 →
  `409 round_changed_retry`（附当前 `current_round`/`current_revision`），请值班员重新核查再提交；
  原上限保持不变。
- 新上限**即时生效**：尚未发布的告警按新上限重算（`republished_pending`）；**已发布**告警的
  UTC 时间标注**冻结**，只在 `review_utc_window` 里按新上限复算供复核。
- 生效依据留痕：`round.drift_ppm_basis` 记录核查用的样本与见证，审计里有
  `config.drift_cap.change`。

## 接口（`/docs` 可交互）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/demo/reset` | 重置演练（新开一轮），可改 `clock_utc`/`drift_ppm`/`wait_cap_minutes`/`target_accuracy_seconds` |
| POST | `/api/samples` | 录入对时样本（本地时刻 + UTC 区间），可迟报 |
| POST | `/api/alarms` | 录入告警本地时刻，开始计算等待上限 |
| POST | `/api/clock/advance` | 推进虚拟时钟，返回本次到点发布的告警 |
| POST | `/api/config/drift-cap/check` | 核查新上限（只读，1～1000 ppm），返回本轮版本与矛盾样本 |
| POST | `/api/config/drift-cap` | 按核查过的本轮提交新上限并生效 |
| GET | `/api/alarms/{id}` | 单条告警：本地时刻、UTC 窗口、准确度、原因、样本明细 |
| GET | `/api/state` | 时钟、配置、本轮信息、全部告警/样本（含每条样本对每条告警的投影）与审计尾 |
| GET | `/healthz` | 健康检查 |

时钟推进只前进不后退（`advance` 要求 `minutes > 0`）；演练时钟与真实时间无关。

## 演练脚本覆盖的场景

`scripts/demo.py`（仅标准库，直接打 HTTP）：

1. 断源：10:12 告警只带本地时间 → `待发布`，无 UTC 声明。
2. 迟报：09:50 的样本在 10:00 才到（`late_by_seconds = 600`），锚点仍是 09:50。
3. 等待上限 15 分钟到点 → `已发布`，窗口 `02:12:08.9Z ~ 02:12:11.1Z`，半宽
   1.099 s（源区间 ±1 s 加 12 分钟 ×75 ppm 的漂移余量）。
4. 发布后再来更准样本 → 窗口不变，该样本进 `ignored_after_publish`。
5. 重置后无任何样本的告警 → 10:30 本地时刻保留，状态 `待核`，`utc_window = null`。
6. 改上限：核查通过但提交前有迟报样本到达 → `409 round_changed_retry`，原上限不变；
   重新核查后再提交成功；待发布告警按新上限重算。
7. **非相邻**冲突：a/b、b/c 各自只差约 1.1 s，a/c 差约 2.2 s → 返回矛盾样本
   `["a", "c"]`，上限不变。

## 实测结果（2026-12-06，本机 Python 3.11.2）

- `python -m pytest -q` → **55 passed**（原 30 项 + 改配/核查 25 项，含 404/409/422）。
- `scripts/demo.py` 对真实 uvicorn 进程 → 26 项断言全 PASS（含改配迟到重试、非相邻冲突），
  `/docs` 返回 200。
- 核查引擎性质测试（4000 组随机样本，ppm 1～1000，n=2..5）：
  2519 组判可行，逐组核对见证**同时满足**每个范围与每一对 `|E-D| <= r|E|`；
  1480 组判矛盾，逐组核对返回的两样本配对**单独确实不可行**——0 次反例。
- 漂移上界的随机性质检查（`r` 取 ±800 ppm 边界，本地差最长 10 h，各 4 万次）：
  **0 次越界**，说明投影窗口在声明漂移内不会漏掉真实时刻。
- 空 `local_offset_minutes` + 显式偏移、UTC 本地读数、错序 `utc_low/high`、
  >60 分钟“对时样本”、重复 id、负向时钟、ppm 越界（0/1001）均已实测得到预期响应。
- 按镜像内文件布局（仅 `app/` + `requirements.txt`）在干净 venv 安装锁定版本并
  起服务 → 健康检查 200，demo 全 PASS。

## 余项

- **未在 Docker 中实跑**：当前环境没有 docker/podman，也没有 `/var/run/docker.sock`。
  `compose.yaml`/`Dockerfile` 已写好并用 YAML 解析 + 等价文件布局验证，但
  `docker compose up --build` 本身未执行，需在有 Docker 的机器上补跑一次
  （起服务后从 `/docs` 依次调用 check → apply 即本文上述流程）。

## 余项

- **未在 Docker 中实跑**：当前环境没有 docker/podman，也没有 `/var/run/docker.sock`。
  `compose.yaml`/`Dockerfile` 已写好并用 YAML 解析 + 等价文件布局验证，但
  `docker compose up --build` 本身未执行，需在有 Docker 的机器上补跑一次。
- 时间样本的 UTC 范围被当作硬上界；真实 NTP 的误差是统计量，这里不做置信区间。
- 只模拟单向单调本地钟 + 固定速率上限，不建模跳变、回拨、闰秒或温度曲线。
- 状态存在进程内存：多 worker 会各持一份状态，重启即清空；演练用途，未接持久化。
- 并发靠单进程内的 `RLock`，未做多实例/分布式一致性。
- 虚拟时钟按 UTC 推进，网关时区固定 `+08:00`（`gateway_offset_minutes`），未做夏令时。
