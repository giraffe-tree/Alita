# 千亿级特征存储与独立键生命周期

生产存储限定为 SSD 持久化 KV。参见[引擎核对、容量模型与跨集群路由建议](ssd-kv.md)。本页的内存实验仅验证命令语义。

当前使用单机 Kvrocks。业务层通过 [feature.Store](../internal/feature/store.go) 按实体和特征 ID 查询，物理键及通信协议封装在适配器内。见[启动和替换说明](quickstart.md)。

## 确认的约束

- 规模为同时有效的 1,000 亿个单独特征值，对应 1,000 亿个有效 String 键。优先开源自建，存储必须支持 Redis 通信协议及 SET、MGET 和键过期命令。重建和数据丢失处理交给 KV 引擎，本阶段不另做平台方案。
- 同一数据源、同一实体定义的数据放在同一逻辑集群。每实体平均 30 个字段，使用内部编号如 `F_1234`。实体可以是 UID、设备 ID 或有序组合（UID、设备 ID）。配置人员把每个维度映射到上游特征或常量。
- 每个特征单独配置正有效期，最长三年，首版禁止永久。成功更新字段时从本次更新重新计时，读取不续期。名单默认 30 天、MongoDB 配置变更默认永久，均不套用到特征值。

## 放置、寻址与分块

数据源和实体定义选择逻辑集群，实体值定位同槽标签，特征 ID 放在标签外面。同一实体的各字段使用相同路由。正常情况下一个逻辑集群对应一个物理集群。超过单集群上限时的分桶方案尚待验证。

## 第一版采用普通 String KV

一个特征一个键，例如 `{1:UID:10001}:F_1234`。标签内依次为数据源、实体类型与实体标识。生产编码需对组合实体按固定维度顺序编码并转义分隔符和花括号，防止碰撞。字段编号不参与槽计算。相同实体按需 MGET。

```text
SET {1:UID:10001}:F_1234 demo EX 86400
SET {1:UID:10001}:F_1235 85 EX 3600
MGET {1:UID:10001}:F_1234 {1:UID:10001}:F_1235
```

写入接口暂不设计。未来单次写值和设置截止时间可用 SET PXAT，同一逻辑写入重试沿用同一绝对时间。多个键不保证一起更新。详见[局部性对照](kvrocks-locality.md)、[迁移续期实验](kvrocks-string-ttl.md)和[部署指南](kvrocks-deployment.md)。

## 旧方案对照 · Redis Hash 过期语义和命令

以下 Hash 调研记录保留作为对照，原生字段 TTL 已从选型要求中移除。

Redis Hash 的成员称为 field。顶层 [EXPIRE](https://redis.io/docs/latest/commands/expire/) 控制整个实体，一旦到期，尚未到期的字段也不可读。特征 Hash 不设置顶层 TTL，仅让各字段过期。最后一个字段消失后空 Hash 被移除。已有父键若带短 TTL，更新单个字段不能解决提前失效问题。

[Redis 7.4 HEXPIRE](https://redis.io/docs/latest/commands/hexpire/) 可给已有字段设置 TTL。[Redis 8 HSETEX](https://redis.io/docs/latest/commands/hsetex/) 可在同一条命令写值并设置过期时间。不同寿命分开写，同寿命可合并。以下用虚构标识，期限仅供示范。

```text
HSETEX PROFILE:UID:demo EX 2592000 FIELDS 1 F_1234 demo-name
HSETEX PROFILE:UID:demo EX 604800 FIELDS 1 F_1235 demo-phone
HMGET PROFILE:UID:demo F_1234 F_1235
HTTL PROFILE:UID:demo FIELDS 2 F_1234 F_1235
HSETEX PROFILE:UID:demo EX 2592000 FIELDS 1 F_1234 updated-name
```

F_1234 对应 username，F_1235 对应 phone。第 5 天只更新 username，phone 仍在第 7 天过期，username 在第 35 天过期。普通 HSET 覆盖会清除该字段 TTL，KEEPTTL 又不会重新计时。建议写入封装强制提供期限，禁止无期限覆盖。只支持 HEXPIRE 时不能裸发两条命令，写值后断线可能留下永久字段。监控 HTTL 返回的 -1（无期限），与 -2（字段不存在）分开。对于三年上限，建议按日历年计算到期点后使用 EXAT，闰日规则待确认。

## 命令兼容性参考（不代表 SSD 选型）

| 引擎 | 字段过期能力 | 判断 |
|---|---|---|
| [Redis 8](https://redis.io/legal/licenses/) | HSETEX、HEXPIRE、HTTL，提供 AGPLv3 选项 | 内存命令基线，重点测量紧凑编码与内存成本 |
| [Valkey 9](https://valkey.io/commands/hsetex/) | HSETEX 和 [HEXPIRE](https://valkey.io/commands/hexpire/) 自 9.0 可用 | 同命令对照候选，单独核算字段索引开销 |
| [Apache Kvrocks](https://kvrocks.apache.org/docs/supported-commands/) | 命令表将字段过期列为 unstable，[2.17.0 发布说明](https://github.com/apache/kvrocks/releases/tag/v2.17.0)明确禁用。HSETEXPIRE 是整键过期 | [开发版字段过期与迁槽实测](kvrocks-scale.md)，待正式版通过两项验收再纳入 |
| [KeyDB](https://docs.keydb.dev/blog/2021/06/08/blog-post/) | EXPIREMEMBER 属于扩展命令 | 需额外适配和验证原子续期 |
| [TairHash](https://github.com/tair-opensource/TairHash) | Redis 模块提供 EXHSET ... EX 和专用读命令 | 可作扩展方案，不与原生 Hash 命令直接混用 |

先前的 TiKV RawKV、ScyllaDB、Cassandra、Aerospike、Couchbase、DynamoDB、Bigtable 比较未验证原生 Redis Hash 字段 TTL，暂不作为直接接入候选。兼容 RESP 只解决通信格式，须按具体版本验证命令及实际行为。

## 可复现实验

使用各版本配套 CLI。脚本只启动临时 Unix socket 实例，禁用 TCP 和持久化，测试数据为合成值。仅在该临时实例内清空测试集。运行环境为 ARM64、macOS，源码默认编译。没有进行生产集群或故障测试。

```sh
python3 docs/hash_ttl_check.py redis-server
python3 docs/hash_ttl_check.py valkey-server
```

Redis 8.0.4 与 Valkey 9.0.1 均通过字段独立到期、更新续期、普通 HSET 清除 TTL、父键提前到期、最后字段消失及 1095 天 TTL 写入检查。长期过期仅检查写入后的剩余期限。每组 1,000 个 Hash，键 32 B，字段名 8 B，字段逐个带 TTL 写入。以进程 used_memory 增量除以字段数，单位 B/字段。小样本会受分配器和后台任务影响。

| 字段数/实体 | 每值字节 | Redis 8.0.4 | Valkey 9.0.1 |
|---:|---:|---:|---:|
| 1 | 64 | 262.4 | 371.9 |
| 5 | 64 | 117.8 | 155.8 |
| 10 | 64 | 103.7 | 137.1 |
| 20 | 64 | 96.7 | 127.3 |
| 10 | 65 | 177.3 | 137.1 |

本次 Redis 64 B 组为 listpackex，65 B 组为 hashtable，参见[紧凑编码阈值](https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/memory-optimization/)。Valkey 两组均为 hashtable。上线前还要测一个超长字段混入、字段逐渐过期变稀疏、集中到期后的回收速度和分片倾斜。[Valkey 字段过期说明](https://valkey.io/topics/hashes/)与 [Redis 过期实现](https://redis.io/blog/hash-field-expiration-architecture-and-benchmarks/)均提示应区分不可读与实际空间回收。

## 容量口径

[容量脚本](capacity.py)默认按 30 字段、32 B 实体、6 B 字段名、64 B 值比较两种布局。单份净载荷分别约 7.11 和 10.20 TB。其余参数均为试算假设，SSD 空间系数需要实测。详见[容量分析](ssd-kv.md#重新计算数据量)。
