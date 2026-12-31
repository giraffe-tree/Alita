# 千亿级特征存储与 Hash 字段生命周期

## 确认的约束

- 规模为同时有效的 1,000 亿个单独特征值，即 Hash 字段数量。优先开源自建，存储必须支持 Redis 通信协议及所需的 Hash 命令。重建和数据丢失处理交给 KV 引擎，本阶段不另做平台方案。
- 同一数据源、同一实体定义的数据放在同一集群。实体可以是 UID、设备 ID 或有序组合（UID、设备 ID）。配置人员把每个维度映射到上游特征或常量。
- 每个特征单独配置正有效期，最长三年，首版禁止永久。成功更新字段时从本次更新重新计时，读取不续期。名单默认 30 天、MongoDB 配置变更默认永久，均不套用到特征值。

## 放置、寻址与分块

建议将集群路由与集群内寻址分开。

```text
(数据源 ID, 实体定义 ID) → 集群
(命名空间, 按定义顺序编码的实体值) → 集群内的 Hash key
特征标识 → Hash field
```

例如数据源 PROFILE 的 UID 实体映射到集群 A，所有 UID 的 username 和 phone 都在 A 内，按具体 UID 分布到不同分片。组合实体可以把 UID 映射到 user.uid，把设备 ID 映射到常量。多维编码需保留类型和长度边界，避免不同组合拼接出同一个键。同一集群承载多个来源时需区分命名空间。

同一实体实例的字段可用 HMGET 批读。不同 TTL 不拆散同一实体。集群内按实体实例分块，不按特征名跨集群分桶。每个路由组单独预算字节数、字段密度、请求量和到期量。监控最满分片、最大 Hash、到期积压及净增长。预计剩余容量不足以覆盖扩容周期时，提前扩分片或将整组迁到独立集群。若单组超过单集群上限，需另行确认是否放宽放置规则。总容量除以集群容量只能给出理论下限。

## 过期语义和命令

Redis Hash 的成员称为 field。顶层 [EXPIRE](https://redis.io/docs/latest/commands/expire/) 控制整个实体，一旦到期，尚未到期的字段也不可读。特征 Hash 不设置顶层 TTL，仅让各字段过期。最后一个字段消失后空 Hash 被移除。已有父键若带短 TTL，更新单个字段不能解决提前失效问题。

[Redis 7.4 HEXPIRE](https://redis.io/docs/latest/commands/hexpire/) 可给已有字段设置 TTL。[Redis 8 HSETEX](https://redis.io/docs/latest/commands/hsetex/) 可在同一条命令写值并设置过期时间。不同寿命分开写，同寿命可合并。以下用虚构标识，期限仅供示范。

```text
HSETEX PROFILE:UID:demo EX 2592000 FIELDS 1 username demo-name
HSETEX PROFILE:UID:demo EX 604800 FIELDS 1 phone demo-phone
HMGET PROFILE:UID:demo username phone
HTTL PROFILE:UID:demo FIELDS 2 username phone
HSETEX PROFILE:UID:demo EX 2592000 FIELDS 1 username updated-name
```

第 5 天只更新 username，phone 仍在第 7 天过期，username 在第 35 天过期。普通 HSET 覆盖会清除该字段 TTL，KEEPTTL 又不会重新计时。建议写入封装强制提供期限，禁止无期限覆盖。只支持 HEXPIRE 时不能裸发两条命令，写值后断线可能留下永久字段。监控 HTTL 返回的 -1（无期限），与 -2（字段不存在）分开。对于三年上限，建议按日历年计算到期点后使用 EXAT，闰日规则待确认。

## 开源自建候选

| 引擎 | 字段过期能力 | 判断 |
|---|---|---|
| [Redis 8](https://redis.io/legal/licenses/) | HSETEX、HEXPIRE、HTTL，提供 AGPLv3 选项 | 首选验证基线，重点测量紧凑编码与内存成本 |
| [Valkey 9](https://valkey.io/commands/hsetex/) | HSETEX 和 [HEXPIRE](https://valkey.io/commands/hexpire/) 自 9.0 可用 | 同命令对照候选，单独核算字段索引开销 |
| [Apache Kvrocks](https://kvrocks.apache.org/docs/supported-commands/) | 命令表将字段过期列为 unstable，[2.17.0 发布说明](https://github.com/apache/kvrocks/releases/tag/v2.17.0)明确禁用。HSETEXPIRE 是整键过期 | 跟进磁盘方案，待稳定版本通过字段过期验收再纳入 |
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

十进制 TB。假设每个实体平均 10 个有效字段，100 亿实体，每个 UID 32 B，字段名 8 B，值按 64 B 示范。键值净载荷约为 100 亿 × 32 + 1,000 亿 × (8 + 64) = 7.52 TB。若每字段重复存一次 UID，净载荷为 10.4 TB。仅 UID 复用一项节约 2.88 TB，未计命名空间、索引、元数据或分配开销。

代入本次每字段实测均值，单份内存粗估 Redis 10.37 TB、Valkey 13.71 TB。按两份数据和 60% 目标利用率举例，分别为 34.57 TB 和 45.70 TB。副本数与利用率是假设，尚未计入实际分布、迁移峰值和回收积压，不能据此直接采购。

```sh
python3 docs/capacity.py --sizes 103.7 137.1 --copies 2 --target 0.6 --factor 1
```

脚本按每字段已摊销字节估算。积压近似每日到期字段数 × 平均清理延迟 × 每字段字节数。若清理延迟或字段大小明显不均，按路由组分别测量。清理滞后与稀疏 Hash 可能使剩余字段的平均成本上升。
