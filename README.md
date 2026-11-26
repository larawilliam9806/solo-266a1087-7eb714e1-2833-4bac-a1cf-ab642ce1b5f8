# IPv6 租约 API（园区地址池在线切换 / 分站过渡保留旧网段 / 反向委派）

FastAPI + SQLite 实现的 IPv6 地址池租约服务。园区更换 IPv6 地址池时，分站在
旧租约到期前可以继续使用旧网段，同时按规则领用新网段；新旧池允许重叠。每个分站
领到的网段还可以把反向解析（`ip6.arpa`）按子前缀委派给不同机房的权威服务器。

## 功能与规则

### 地址池与租约

- **在线换池**：`POST /admin/pools` 写入新版本池，旧版本及租约全部保留，立即生效。
- **分站领用**：`POST /leases/acquire` 按 `site_id` + 所需前缀长度分配网段。
- **续租**：`POST /leases/renew` 沿用该站已记录的前缀长度，请求体里的
  `prefix_len` 会被忽略。
- **原址续期**：当前租约未到期，且其网段仍完整包含在当前生效池内时，只刷新到期
  时间，不换段（`renewed_in_place=true`）。
- **迁移分配**：否则从当前池中找空闲网段分配新段，旧段作为仍有效的 legacy 段保留。
- **重叠池处理**：找空位时跳过**所有站点所有未到期租约**占用的整段范围
  （基于 `ipaddress.IPv6Network.overlaps`，与前缀长度是否一致无关）。
- **无空位**：保留原租约及其原始到期时间不变，返回 HTTP 507 和当前租约信息；
  若该站没有可兜底的有效租约，同样 507 且不写入任何数据。
- **响应内容**：返回本次网段（`allocated`）、仍有效的旧段列表（`legacy`）及
  各自的到期时间（UTC ISO-8601）。
- **并发安全**：所有写操作在 `BEGIN IMMEDIATE` 事务内按 `site_id` 加站点锁；
  同站并发续租只会产生一个新段，不会重复分配。
- **租期可配**：环境变量 `LEASE_TTL_SECONDS`（默认 86400 秒）。

### 租约编号

每笔租约在 `leases` 表里有自增编号。`GET /sites/{site_id}/leases` 返回的每个
网段条目都带 `id` / `lease_id` / `number`（三者同值），并按“当前段在前、旧段在
后”给出 `leases` 列表；委派接口正是以这个编号定位租约。

### 反向委派（ip6.arpa）

- **按编号设置**：`PUT /leases/{lease_id}/delegation`（`POST` 同义）为该租约
  设置**默认权威服务器域名**，并可给租约内若干子前缀指定其他服务器。
- **整次替换**：请求体描述的是完整的期望配置；校验通过后整体替换，未通过则整次
  拒绝（HTTP 400），**原有配置原样保留**。
- **有效期检查**：租约编号不存在或租约已到期时返回 HTTP 404，同样不修改任何配置。
- **子区规则**：每个子前缀必须
  - 是合法 IPv6 网段且不带主机位，
  - **前缀长度是 4 的倍数**（`ip6.arpa` 按半字节分层），
  - 位于该租约网段之内，
  - 与其它子区**互不重叠**。
- **恰好覆盖**：返回的 NS 记录由“各子前缀 + 其余地址块”组成，彼此不重叠、
  并集恰好等于该租约网段；子前缀交给各自指定的服务器，其余地址交给默认服务器。
  由于反向区只能落在半字节边界上，余量会被拆成 4 的倍数长度的网段（例如一个
  `/56` 租约挖掉一个 `/64` 后，得到 15 个 `/60` 与 15 个 `/64`）。租约本身不是
  4 的倍数（如 `/62`）也能委派，余量同样落到半字节边界。
- **上游配置格式**：每条记录形如
  `0.8.0.0.1.0.0.0.8.b.d.0.1.0.0.2.ip6.arpa. IN NS ns.example.`，
  同时提供结构化字段（`name` / `cidr` / `prefix_len` / `ns`）与整段 `zone_file`。
- **与租约生命周期绑定**（委派挂在租约编号上，不挂在网段上）：
  - 原址续租沿用同一笔租约，委派继续有效；
  - 换段后旧租约在到期前照常列出，其委派也照常可查、可改；
  - 租约到期后从 `GET /delegations` 新清单撤下，读写该编号返回 404；
  - 同站之后即使重新领到**相同网段**，也是新的租约编号，需要另设委派；
  - 所有配置存于 SQLite，重启后沿用。

## 目录结构

```
app/
  config.py      环境变量配置（租期、DB 路径）
  db.py          SQLite 连接、建表、事务/站点锁、委派相关表
  pooling.py     IPv6 池校验与空闲子网查找（纯函数）
  delegation.py  ip6.arpa 反向区计算、校验、NS 记录生成与持久化
  models.py      Pydantic 请求/响应模型
  main.py        FastAPI 路由与分配/续租/委派核心逻辑
tests/           pytest 端到端测试
Dockerfile
docker-compose.yml
```

## docker compose 启动

```bash
docker compose up -d --build
# 服务监听 http://localhost:8000，SQLite 数据在命名卷 lease-data 内
docker compose logs -f
```

调整租期：修改 `docker-compose.yml` 中的 `LEASE_TTL_SECONDS` 后
`docker compose up -d` 重建容器即可（数据卷保留，委派配置随库保留）。

## 本地开发

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
LEASE_TTL_SECONDS=3600 DB_PATH=./leases.db uvicorn app.main:app --reload
# 测试
pip install pytest httpx && pytest -q
```

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/admin/pools` | 换池：`{"blocks":["2001:db8:2::/48"], "note":"..."}`，返回新池版本 |
| GET  | `/admin/pools` | 池版本历史，最新在最前，`active` 标记当前生效池 |
| GET  | `/admin/pools/current` | 当前生效池及其网段 |
| POST | `/leases/acquire` | 领用：`{"site_id":"SH-01","prefix_len":56}` |
| POST | `/leases/renew` | 续租：`{"site_id":"SH-01"}`（前缀长度沿用旧租约） |
| GET  | `/sites/{site_id}/leases` | 当前段 + 仍有效旧段及编号、到期时间（含委派摘要） |
| PUT  | `/leases/{lease_id}/delegation` | 整次设置委派 |
| POST | `/leases/{lease_id}/delegation` | 同上（别名） |
| GET  | `/leases/{lease_id}/delegation` | 读取委派与 NS 记录 |
| DELETE | `/leases/{lease_id}/delegation` | 删除委派 |
| GET  | `/leases/{lease_id}/ns-records` | 仅返回 NS 记录（含 `zone_file`） |
| GET  | `/delegations` | 仍有效租约的委派清单（到期即撤下） |
| POST | `/delegations` | 以请求体 `lease_id` 设置委派 |
| GET  | `/delegations/{lease_id}` | 同 `GET /leases/{id}/delegation` |
| PUT / POST | `/delegations/{lease_id}` | 同 `PUT /leases/{id}/delegation` |
| DELETE | `/delegations/{lease_id}` | 删除委派 |
| GET  | `/leases/{lease_id}` | 单笔租约（编号、网段、委派摘要） |
| GET  | `/health` | 存活探针 |

### 租约响应

```json
{
  "site_id": "SH-01",
  "allocated": {
    "id": 3, "lease_id": 3, "number": 3,
    "cidr": "2001:db8:2::/56",
    "prefix_len": 56,
    "pool_id": 3,
    "expires_at": "2026-11-26T18:39:22.751718+00:00",
    "current": true,
    "delegation": null
  },
  "legacy": [
    {
      "id": 1, "lease_id": 1, "number": 1,
      "cidr": "2001:db8:1::/56",
      "prefix_len": 56,
      "pool_id": 1,
      "expires_at": "2026-11-26T18:39:22.713519+00:00",
      "current": false,
      "delegation": null
    }
  ],
  "leases": [ "（当前段 + 旧段，顺序同上）" ],
  "renewed_in_place": false,
  "note": null
}
```

### 委派请求与响应

```http
PUT /leases/3/delegation
{
  "default_ns": "ns.default.example",
  "zones": [
    {"cidr": "2001:db8:2:10::/64", "ns": "ns.rack-a.example"},
    {"cidr": "2001:db8:2:20::/60", "ns": "ns.rack-b.example"}
  ]
}
```

```json
{
  "lease_id": 3,
  "site_id": "SH-01",
  "lease_cidr": "2001:db8:2::/56",
  "lease_prefix_len": 56,
  "default_ns": "ns.default.example",
  "zones": [
    {"cidr": "2001:db8:2:10::/64", "prefix_len": 64, "zone": "0.1.0.0.2.0.0.0.8.b.d.0.1.0.0.2.ip6.arpa", "ns": "ns.rack-a.example"},
    {"cidr": "2001:db8:2:20::/60", "prefix_len": 60, "zone": "2.0.0.2.0.0.0.8.b.d.0.1.0.0.2.ip6.arpa", "ns": "ns.rack-b.example"}
  ],
  "records": [
    {"name": "0.0.0.2.0.0.0.8.b.d.0.1.0.0.2.ip6.arpa", "type": "NS", "ns": "ns.default.example",
     "cidr": "2001:db8:2::/60", "prefix_len": 60,
     "record": "0.0.0.2.0.0.0.8.b.d.0.1.0.0.2.ip6.arpa. IN NS ns.default.example."}
  ],
  "zone_file": "0.0.0.2.0.0.0.8.b.d.0.1.0.0.2.ip6.arpa. IN NS ns.default.example.\n...",
  "created_at": "2026-11-26T12:00:00+00:00",
  "updated_at": "2026-11-26T12:00:00+00:00"
}
```

`records` 字段按地址顺序列出完整覆盖，可直接据此在上游 DNS 里配置 NS。

### 状态码

- `201` 换池成功；`200` 租约/委派操作成功；`204` 删除委派成功
- `400` 请求非法（非 IPv6、池内网段重叠、带主机位、首次领用缺前缀长度；
  委派子区前缀长度非 4 的倍数 / 越界 / 相互重叠、域名非法、缺默认服务器）
- `404` 无生效池 / 站点无有效租约 / 租约编号不存在或已到期 / 该租约尚未设置委派
- `507` 池中无满足前缀长度的空闲网段（原租约与到期时间保持不变）

## 关键设计说明

1. **池版本化**：每次换池新增一行 `pools` 并写入 `pool_blocks`，租约通过
   `pool_id` 记住来源池，因此重叠换池、回退都不会破坏历史数据。
2. **分配以写入时生效的池为准**：事务内读取最新池版本，写锁保证分配决策与
   落库之间池不会变化。
3. **空闲查找**：池内块按地址序、候选子网按地址序枚举，返回第一个与全部未到期
   租约均不重叠的候选；到期租约不参与占用计算，其地址可被重新分配。
4. **同站并发**：`site_locks` 表 + `BEGIN IMMEDIATE` 把同站写请求串行化，后到的
   续租会读到前一个请求刚写入的新段并直接原址续期，不会再分第二个新段。
5. **委派挂在租约行上**：`lease_delegations` / `lease_delegation_zones` 以
   `lease_id` 为主键/外键，因此“原址续租保留委派、换段新租约重新配置、到期撤下、
   重新领到同段也须另设”都由数据模型直接保证，无需额外清理逻辑。
6. **委派整次校验后整体替换**：所有语义校验（长度倍数、是否在租约内、是否互斥、
   域名格式）在写事务之前完成，事务内再复核租约仍有效，然后一次性覆盖旧配置；
   任何失败都回滚，旧配置不受影响。
7. **SQLite 配置**：WAL 模式、`busy_timeout=30s`、外键开启；每请求独立连接，
   事务显式管理。
