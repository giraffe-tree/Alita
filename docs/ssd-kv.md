# 千亿级特征的 SSD 存储与集群路由

## 选型结论

**Hash 字段独立 TTL 与平滑在线扩容均为硬性要求。** 扩容期间需要持续读写，迁移必须保留字段值和绝对到期时间。见 [Garnet 本地扩容报告](garnet-scale.md)。

生产特征值主体必须常驻 SSD，允许内存作为索引和热点缓存。Redis 和 Valkey 的内存试验仅验证命令语义。仅有快照或追加日志无法解决全量数据受内存限制的问题。

截至本次核对，以下开源自建候选中，尚未验证有稳定发行版同时满足 SSD 主存储、原生 Redis Hash、单命令字段写入并续期、可靠的过期空间回收，以及目标规模下的可运维性。不能将“引擎成熟”直接推断为“该组合已经成熟”。

### 1. Apache Kvrocks 2.17.0 与开发分支

[双版本实测与四张图](kvrocks-scale.md)覆盖分批迁槽、重试、整键续期和重启校验。开发版纯字段 TTL 在本地通过迁移和重启校验。两版都在迁移途中延长整键寿命时复现了字段缺失。生产选型暂不通过。集群内迁槽无法替代跨物理集群的上层路由。

基于 RocksDB，提供 Redis 协议和[集群内槽迁移](https://kvrocks.apache.org/docs/cluster/)。[2.17.0 发布说明](https://github.com/apache/kvrocks/releases/tag/v2.17.0)明确禁用 Hash 字段过期命令与配置。[命令表](https://kvrocks.apache.org/docs/supported-commands/)中的 HSETEXPIRE 设置整个键的寿命，不能用来给手机号续期。

可用作磁盘成本对照组。若允许调整物理模型，可把每个字段独立编码为一个 String，用 SETEX 写入、MGET 批读。同一实体的键使用相同的集群哈希标签，例如 `{P:UID:demo}:F_1234` 和 `{P:UID:demo}:F_1235`。该方案改变了底层命令，尚未采纳。若要求原有客户端无改动，还需在上层实现相应命令的映射。逐条 SETEX 无法自动保证多个字段整体原子更新。

### 2. Microsoft Garnet 2.2.15

[存储分层](https://microsoft.github.io/garnet/docs/getting-started/compaction)允许超出内存的数据落盘。[检查点、AOF 与恢复](https://microsoft.github.io/garnet/docs/getting-started/configuration)需要单独配置，开启磁盘层本身不能代替持久化策略。[内存索引](https://microsoft.github.io/garnet/docs/getting-started/memory)仍随顶层键数增长。

核对 [v2.2.15 的命令实现](https://github.com/microsoft/garnet/blob/v2.2.15/libs/server/Resp/Objects/HashCommands.cs)及[字段序列化](https://github.com/microsoft/garnet/blob/v2.2.15/libs/server/Objects/Hash/HashObject.cs#L161-L198)，有 HEXPIRE，并将未过期字段的到期时间写入序列化数据。在该版本命令表和实现中未发现 HSETEX。原生 Hash 是硬要求时优先做此候选的功能实验。需验证 HSET 与 HEXPIRE 能否在同一原子边界内持久化、恢复，不能直接串发两条命令。还需验证冷 Hash 不再被访问时的清理、压缩、检查点及磁盘实际回收，不以字段读不到作为验收终点。

### 3. Apache Pegasus

[HashKey + SortKey](https://pegasus.apache.org/overview/data-model/) 对应实体和字段，同一 HashKey 的记录落在同一分区。[Go 客户端](https://pegasus.apache.org/clients/go-client)提供 SetTTL 和 MultiGet。[TTL 文档](https://pegasus.apache.org/api/ttl)明确写入时记录到期时间，读取过滤过期值，RocksDB 压缩时回收。

适合验证二级键模型。其[官方 Redis 代理](https://pegasus.apache.org/api/redis)把 String 键映射为 HashKey 且 SortKey 为空，未列出所需 Hash 字段命令。只有允许自建协议适配层或改用原生 Go 客户端时再选。不能把 Pegasus 的 HashKey 当作 Redis Hash API。

## 重新计算数据量

平均每实体 30 个同时有效字段，1,000 亿字段约对应 33.33 亿个实体实例。字段采用内部编号，例如 `F_1234` 是 6 字节文本。UID 用 32 B，值用 64 B 作为试算，实际还要统计不同字段的字节分布。

| 编码假设 | 单份键值净载荷 |
|---|---:|
| 每实体只保存一份 UID | 1,000 亿 × (64 + 6 + 32/30) B ≈ 7.11 TB |
| 每字段重复 UID | 1,000 亿 × (64 + 6 + 32) B = 10.20 TB |

约 3.09 TB 是 UID 去重的理论差值。[Kvrocks 底层格式](https://kvrocks.apache.org/community/data-structure-on-rocksdb/)将 Hash 子键拆成含父键、版本和字段名的记录，Pegasus 也拼接两级键。逻辑 Hash 不保证物理上只存一份 UID。压缩可能减少重复前缀，TTL、内部版本、索引、过滤器、日志、过期积压和压缩临时空间又会增加占用。用实际 SST 文件和整盘高水位校准，不能用内存实验或净载荷推算采购量。

## 建议路由方案

先在同一逻辑集群内做数据库原生扩容和分片迁移。只有当单集群容量或故障域确实受限，再启用下列跨集群路由。该方案待确认。

1. 由数据源和实体定义确定逻辑集群。UID 和有序组合 (UID, device ID) 使用不同的实体定义。
2. 把每个实体维度按配置顺序、类型、长度和值编码。对该编码使用固定版本的稳定哈希得到逻辑桶号，例如 4096 桶。特征 ID 和 TTL 不入哈希。一个 UID 的全部 30 个字段始终同桶。
3. 每个逻辑集群维护独立的版本化桶表。例中初始 0–4095 全指向 A。扩容时先迁 0–255 到 B，其他桶不动。只改变 6.25% 的桶，实际字节和流量按桶测量。物理集群内部继续按原生槽位或分区分布。
4. 读写共用路由。若需要多集群，建议用统一的 Redis 协议代理持有桶表，并在写入端校验路由版本。不能只靠管理配置每 10 秒轮询。旧路由在切换后必须拒绝写入并刷新重试，或由旧端转发，避免两个集群同时接受独立写入。

**迁移边界**。桶号只解决定位，还要能枚举桶内全部键。建议在物理键中保留桶前缀并验证各引擎是否支持分片扫描或导出。不要把桶号单独作为 Redis 哈希标签，否则整个桶会挤在一个槽。停写迁移不符合平滑扩容要求。必须能在持续读写时捕获全部增量，校验一致后切换。复制时保留原绝对到期时间，跳过已过期数据。新集群接收写入后不能直接切回旧副本。没有可靠的写入隔离和枚举机制时，保持单物理集群。

## 验收门槛

- 在小于数据集的内存限制下持续随机读取冷数据，测量每十亿有效字段的 SSD、常驻内存和索引成本。比较原生 Hash 与字段独立键，使用相同有效字段数和 TTL 分布。
- 同一实体中两个字段设置不同到期时间，反复更新一个字段并重启。另一个字段必须按原时间过期。模拟写入中断，禁止出现无期限字段。
- 让整批冷数据到期后不再读取，跨多个清理周期观测不可见时间、真实磁盘回收时间、积压量和压缩峰值。测量稳定写入下的每日净增长，按最满分片预留扩容时间。
- 演练迁移期间的旧路由、并发更新、到期、删除及失败恢复。确认同一实体不会拆散、已过期字段不会复活。

已完成 Garnet 单机双进程测试，尚未通过平滑扩容验收。其余候选按文档及源码筛选。未完成千亿规模验证。
