# 园区 IPv6 双上联切换演练（单网段）

园区更换 IPv6 上联的演练服务：旧线、新线各持有一个 `/64` 前缀，新连接走新线、
仍用旧地址的连接留在旧线。基于 FastAPI 实现，时间为**可推进的虚拟时钟**，
状态保存在进程内存，适合在 `/docs` 页面手工演练。

另支持**静态 IPv6 地址申请与撞址探测（DAD）**：网管给同一网段主机配置静态
地址前，先在演练里检查会不会撞址。

## 模型与规则

| 概念 | 说明 |
| --- | --- |
| 上联 | 固定两条：`old`（旧线）、`new`（新线），各一个 `/64` 前缀 |
| 租约 | 录入时给出有效时长（虚拟秒），内部以绝对截止时刻 `valid_until` 保存 |
| 有效寿命 valid lifetime | `valid_until - now`，归零即前缀过期、**撤下通告** |
| 首选寿命 preferred lifetime | RA 实际通告值，按下方规则动态计算 |
| 链路状态 | `online` 可随时切换；离线后其前缀**取消首选**（首选寿命通告 0），但未过期仍通告有效寿命 |
| 选路 | 源地址属于哪个前缀就只走对应上联；上联离线或前缀过期即报不可达 |

### 通告与首选寿命规则

1. **初始状态**：旧线在线、正常通告且为首选（首选=有效寿命）；新线已录入租约但不参与首选（首选寿命 0）。
2. **切换（`POST /switch`）以生效瞬间的状态为准**：新线离线或新前缀租约已过期则失败退回，原通告和选路完全不变（HTTP 409，带 `error` 原因码）。
3. **切换成功**：新前缀成为首选（首选寿命取剩余有效寿命）；旧前缀首选寿命归零（deprecated），有效寿命内继续通告。
4. **续租**：只能在到期前进行；延长有效寿命。首选中的前缀同步延长首选寿命；已弃用（首选寿命为 0）的前缀续租**只延长有效期，不恢复首选**。已过期前缀拒绝续租。
5. **上联离线**：其前缀取消首选（通告首选寿命 0），有效寿命照常通告；恢复在线后，只要首选截止记录仍有效即恢复首选（切换后的旧前缀除外，永久弃用）。
6. **前缀到期**：撤下通告，不再出现在 `advertised_prefixes` 中；属于该前缀的源地址选路返回 `prefix_expired` 不可达。
7. **源地址选路与通告偏好解耦**：切换不改变源地址归属，旧地址永远走旧线、新地址永远走新线；仅在对应上联离线或前缀过期时不可达。

## 静态地址申请与撞址探测（DAD）

| 概念 | 说明 |
| --- | --- |
| 申请 | 提交主机标识 `host` 与待启用地址 `address`，返回单调递增的申请编号 `application_id` |
| 探测窗口 | 固定 2 个虚拟秒，半开区间 `[submitted_at, submitted_at+2)` |
| 状态 | `probing` 探测中 / `conflict` 撞址冲突 / `enabled` 已启用 / `expired` 启用后随前缀失效 / `failed` 探测期前缀到期而失败 |

规则：

1. **前缀资格**：地址必须属于当前**仍在通告**（未到期）的 `/64` 前缀；不属于任何前缀报 `address_not_in_any_prefix`，前缀已撤下报 `prefix_not_advertised`。链路离线只取消首选，有效寿命仍通告，不影响申请。
2. **启用条件**：探测满 2 个虚拟秒，且无冲突、探测截止瞬间前缀仍有效，才转为 `enabled`，记录 `enabled_at`。
3. **撞址判定**：两台（或多台）主机对同一地址的探测窗口只要重叠，相关各笔**都判 `conflict`**（HTTP 200，`conflict_with` 给出对端编号）；冲突为终态，需重新提交申请才能再探测。窗口首尾相接（如 `[0,2)` 与 `[2,4)`）不构成重叠。
4. **占用与幂等**：地址已启用时，只拒绝**其他主机**的新申请（HTTP 409 `address_in_use`）；同一主机重提仍在探测或已启用的同址，直接返回原申请（编号不变）。
5. **前缀到期**：前缀在探测结束前或**同刻**到期，探测判 `failed`（`reason=prefix_expired_during_probe`），地址不能启用；已启用地址随前缀到期转为 `expired`，记录 `expired_at`。
6. **续租顺延**：到期前续租把前缀有效截止推后，地址失效时刻按新截止处理。
7. **快进可还原**：状态迁移只依赖提交时刻、探测截止与前缀截止等固定时刻，惰性对账；即使一次快进同时跨过启用与失效，按编号仍查得到各自的 `enabled_at` / `expired_at`。
8. **清空**：重新 `POST /setup` 或 `POST /reset` 会清空全部申请，编号从 1 重新计数。

## 接口

| 方法/路径 | 作用 |
| --- | --- |
| `POST /setup` | 录入两条上联的 `/64` 前缀与租约时长（同时重置演练，从旧线正常通告开始；清空地址申请） |
| `POST /time/advance` | 推进虚拟时钟（秒），推进后自动对账地址申请 |
| `POST /links/{old\|new}/renew` | 到期前续租（已启用地址的失效时刻随新截止顺延） |
| `PUT /links/{old\|new}/state` | 更改链路在线/离线状态 |
| `POST /switch` | 执行切换；失败返回 409 且状态不变 |
| `GET /status?source=<IPv6>` | 一次返回当前通告前缀及寿命；带 `source` 时同时返回该源地址出口选路 |
| `POST /addresses` | 提交静态地址申请（body：`host`、`address`） |
| `GET /addresses?host=<主机>` | 查询申请列表，可按主机过滤；查询即对账 |
| `GET /addresses/{application_id}` | 按申请编号查询结果；编号不存在返回 404 |
| `POST /reset` | 清空演练状态（含全部地址申请） |
| `GET /docs` | Swagger UI 交互演示（根路径 `/` 自动跳转） |

## Docker Compose 启动

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000/docs
```

## 本地无 Docker 时的运行方式

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000
```

## 自测

```bash
pip install -r requirements.txt pytest httpx
pytest -v
```

覆盖：初始通告、切换失败（新线离线 / 新租约过期）、切换成功后的首选与弃用、
旧线续租后掉线、到期撤通告、源地址选路、输入校验、虚拟时钟寿命倒计时，共 9 个用例；
另在 `tests/test_addresses.py` 覆盖静态地址申请 18 个用例：探测启用、同址重叠双判冲突、
窗口首尾相接不冲突、同主机幂等、占用拒绝、探测期/同刻前缀到期失败、启用后随前缀失效、
一次快进跨启用与失效、续租顺延、setup/reset 清空、离线链路仍可申请、输入校验与列表过滤。

## 推荐演示脚本（/docs 或 curl）

1. `POST /setup`：旧前缀 `2001:db8:1::/64` 租约 3600s，新前缀 `2001:db8:2::/64` 租约 7200s。
2. `GET /status?source=2001:db8:1::1234`：旧前缀首选，旧源地址经 old 上联可达。
3. `PUT /links/new/state` `{"online": false}` 后 `POST /switch`：409 `new_link_offline`，通告不变。
4. 恢复新线在线，`POST /switch`：新前缀首选、旧前缀首选寿命 0。
5. `POST /time/advance` 600s 后 `POST /links/old/renew` 1000s：旧前缀有效寿命延长、首选仍为 0。
6. `PUT /links/old/state` `{"online": false}`：旧前缀取消首选，旧源地址选路 `uplink_offline` 不可达。
7. 再 `POST /time/advance` 越过旧前缀有效期：旧前缀撤下通告，选路变为 `prefix_expired`。

## 地址申请演示脚本（/docs 或 curl）

1. `POST /setup`：旧前缀 `2001:db8:1::/64` 租约 3600s，新前缀 `2001:db8:2::/64` 租约 7200s。
2. `POST /addresses` `{"host":"host-a","address":"2001:db8:1::1234"}`：返回申请 1，状态 `probing`，`probe_ends_at=2`。
3. `POST /time/advance` `{"seconds":1}` 后由 `host-b` 对同址再申请：两笔都变 `conflict`，`conflict_with` 互指编号。
4. 重新 `POST /setup` 清空冲突；`host-a` 提交 `2001:db8:1::abcd`，`POST /time/advance` 2 秒：`GET /addresses/1` 状态 `enabled`，`enabled_at=2`。
5. 此时 `host-b` 申请同址返回 409 `address_in_use`；`host-a` 重提同址返回原编号（幂等）。
6. 把旧租约设短（如 20s）再提交一笔，直接 `POST /time/advance` 100 秒：一次快进跨过启用与失效，查询同时得到 `enabled_at=2`、`expired_at=20`。
