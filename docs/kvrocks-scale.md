# Apache Kvrocks 在线扩容与 Hash 字段过期

核对日期为 2026-12-31。Alita 要求 SSD 持久化、Redis 协议、字段独立过期和在线扩容同时成立。**本页记录历史 Hash 方案。第一版现采用[普通 String KV](kvrocks-deployment.md)，另见[迁移续期验证](kvrocks-string-ttl.md)。** [最新正式版 2.17.0](https://github.com/apache/kvrocks/releases/tag/v2.17.0) 已支持在线迁槽，但明确禁用了字段过期命令和配置。

单机吞吐和延迟另见[官方历史命令对照与 2.17 第三方测试](kvrocks-performance.md)。

[普通 String 迁槽续期对照实验](kvrocks-string-ttl.md)中，两版均通过仅续期、改值并续期及自然过期校验。同批 Hash 整键续期仍出现字段缺失。

## 一个实体怎样路由

![从一个主节点扩为两个主节点，槽号不变，只有一半槽改变归属](kvrocks-routing.svg)

1. Alita 根据数据源和实体定义选择逻辑集群。集群客户端拿到槽表，按实体键算槽。图中使用不含花括号的 32 字节 UID。使用 Redis 哈希标签时，取有效标签内容计算 CRC16。
2. 查询同一 UID 的 30 个特征可以发一次 HMGET。特征编号不参与路由，同一 Hash 不会跨节点。热点 UID 也无法靠拆槽分摊。
3. 测试用脚本充当外部控制器，通过 `CLUSTERX SETNODES` 添加空节点 B，再从 A 迁出 8,192 个槽。均分槽数无法保证字节数和负载均分，生产应根据槽大小、热点和磁盘余量分批。
4. 这个办法适用于同一物理集群内横向扩容。若拆成多个独立集群，仍需[上层路由](ssd-kv.md)，各集群的槽表彼此独立。

## 迁移期间如何继续服务

![快照、日志追赶、短暂拒写、更新槽表四个阶段](kvrocks-migration.svg)

- **复制存量。** 控制器向 A 发出 `CLUSTERX MIGRATE 0-2047 <B节点ID> SYNC`。SYNC 表示控制连接等待结果。A 取得 RocksDB 快照及其序列号，按槽扫描元数据和子键，B 用 `APPLYBATCH` 接收。2.17.0 已移除按 Redis 命令迁移的回退路径，升级前需核实目标版本兼容。
- **追赶新增写入。** A 从预写日志（WAL）中提取快照之后、属于这些槽的变更并发往 B。限速可以降低对前台流量的影响，但也会延长迁移并增加日志保留压力。
- **切断旧写入。** 最后一次追赶前，A 对这批槽设置写保护，仍可读。写请求可能收到 TRYAGAIN。持续高写入可能放大这个窗口。
- **切换路由。** 导入成功后，旧地址会返回 MOVED。脚本向两个节点发送 `CLUSTERX SETSLOT 0-2047 NODE <B节点ID> 3`，后续批次递增拓扑版本。客户端更新路由，A 在槽归属更新后清理迁出数据。仅执行 MIGRATE 无法完成整个拓扑发布流程。

依据见[官方集群文档](https://kvrocks.apache.org/docs/cluster/)、[迁移实现](https://github.com/apache/kvrocks/blob/v2.17.0/src/cluster/slot_migrate.cc)、[请求路由](https://github.com/apache/kvrocks/blob/v2.17.0/src/cluster/cluster.cc)和[官方迁移测试](https://github.com/apache/kvrocks/blob/v2.17.0/tests/gocase/integration/slotmigrate/slotmigrate_test.go)。

## 近期社区进展

| 时间 | 已发生的变化 | 对 Alita 的影响 |
| --- | --- | --- |
| 9 月 19 日 | [2.17.0 发布](https://github.com/apache/kvrocks/releases/tag/v2.17.0)，槽迁移只使用原始键值批次 | 可调批大小和速率。HSETEXPIRE 管整个 Hash，不能给手机号单独续期 |
| 9 月 22 至 26 日 | 开发分支补齐[字段 TTL 复制与迁槽测试](https://github.com/apache/kvrocks/pull/3632)、[WAL 到 RESP 转换](https://github.com/apache/kvrocks/pull/3634)、[kvrocks2redis 全量导出和增量迁移](https://github.com/apache/kvrocks/pull/3644) | 已能做字段 TTL 端到端验证。导出工具的增量迁移与集群内部迁槽是两条不同路径 |
| 11 月 24 日 | [COPY 和 RENAME 给目标键分配新版本](https://github.com/apache/kvrocks/pull/3818) | 降低旧子键与目标键混用的风险 |
| 12 月 | 修复 [PSYNC 后继续执行流水线命令](https://github.com/apache/kvrocks/pull/3878)，[过期命令向调用方传递非 NotFound 错误](https://github.com/apache/kvrocks/pull/3910) | 复制和错误处理仍在改进。以上开发分支改动不能算入 2.17.0 |

[字段过期跟踪项 #3436](https://github.com/apache/kvrocks/issues/3436) 仍开放。开发版的 [hash-encoding-mode](https://github.com/apache/kvrocks/blob/4755e91ffbc90905834b73031a413e73211b444a/kvrocks.conf#L81-L97) 默认为 legacy。切换到 field-expiration 仅影响新建 Hash，历史数据需要另外转换。每个字段值多 8 字节时间戳，千亿字段仅这一项约 800 GB（十进制、压缩和副本前）。

到期不可读与 SSD 空间释放有时间差。[压缩过滤器](https://github.com/apache/kvrocks/blob/4755e91ffbc90905834b73031a413e73211b444a/src/storage/compact_filter.cc) 可以在 RocksDB 合并文件时丢弃过期字段。跟踪项划掉了可选的冷字段专用索引清理任务。容量评估仍需长时间写入和过期，测量冷数据回收延迟、磁盘峰值与写放大。

## 本地实验设计

同一台 Apple Silicon 机器，两个独立进程使用各自的 RocksDB 目录，仅监听回环地址。每次新建集群，A 先持有全部槽，载入 30,000 个 UID，每个 32 字节，30 个字段从 F_1000 到 F_1029，每值 64 字节。刷出 SST 后增加空主节点 B。迁移四批，每批 2,048 个槽，限速参数 `migrate-batch-rate-limit-mb 8`。

- 一条读线程持续读取当前批次的 F_1001 并核对值，一条写线程持续更新 F_1000。每次操作后休眠 0.5 ms。旧路由收到 MOVED 后按槽缓存 B，收到 TRYAGAIN 等待 1 ms 再试。切槽后继续采样 80 ms。重试次数属于响应计数，同一请求可能重试多次。
- 每批迁移后探测 A 的重定向。四批完成后核对 A、B 各 450,000 个字段，按最后确认写入的值验收。刷盘并正常重启 B，重新查询迁入的 450,000 个字段和拓扑版本。
- 开发版用 HSETEX PXAT 写入，并在更新时刷新该字段的到期时间。额外设置一个字段 800 ms 后过期。逐字段比对 HPEXPIRETIME，包括过期字段返回的 -2、同一 Hash 未更新字段的原期限和已更新字段的新期限。
- 两版分别跑常规组和整键续期组。单独调低正式版的 `migrate-sequence-gap` 做对照，观察提前追 WAL 能否减少最后的拒写。该参数是序列号差值，不是毫秒数。

本地使用功能验证构建（C++ -O0，关闭 jemalloc 和 LuaJIT），测试时存在其他编译负载，数据高度可压缩。延迟包括客户端重试，不含 Alita 其他步骤。试验允许重试超过 200 ms 以记录真实尾延迟，生产须服从事件剩余预算。未覆盖跨机网络、主从故障、非正常断电、磁盘接近满载、长期空间回收和千亿规模。

## 五组本地结果

2.17.0 对 HSETEX 和 HEXPIRE 均返回 unknown command。正式版常规组只测普通 Hash。开发版两组都启用了字段 TTL。表内秒数是四次同步 MIGRATE 的耗时之和，未计入建库、拓扑发布和结果校验。MOVED 为读写合计。

| 版本与场景 | 迁移秒数 | 成功读 / 写 | MOVED | TRYAGAIN | 写 P99 / 最大值（ms） |
| --- | ---: | ---: | ---: | ---: | ---: |
| 2.17.0 常规 | 18.468 | 10,576 / 9,864 | 183 | 96 | 5.12 / 74.47 |
| 2.17.0 阈值 100 | 19.424 | 11,290 / 10,509 | 173 | 33 | 4.08 / 72.85 |
| 2.17.0 整键续期 | 20.404 | 10,473 / 9,752 | 141 | 93 | 6.19 / 182.56 |
| 开发版字段续期 | 8.250 | 8,183 / 8,022 | 245 | 66 | 1.11 / 64.27 |
| 开发版字段与整键同时启用 | 8.673 | 8,568 / 8,336 | 243 | 94 | 0.99 / 66.68 |

五组连续读写在处理重定向和重试后均无最终错误，未观察到单次超过 200 ms。**连续读写流量不包含特意隔离的整键续期探针。** 两版运行期间的机器负载不同，不能据此排名。

- 正式版两组纯 Hash 的 90 万个字段匹配，重启 B 后 45 万个迁入字段仍匹配。
- 开发版纯字段 TTL 组的值与到期状态全部匹配，包含 8,022 个续期字段、一个已过期字段及其未过期的相邻字段。重启 B 后 45 万个字段的值和到期状态仍匹配。
- **另一个与迁槽无关的开发版问题**也在本机复现。将一个字段原来 120 秒的有效期缩短到 200 ms，整键寿命为 60 秒。等 400 ms 并确认旧字段已不可读，再用 HSET 写入新字段。新 Hash 仍有 59,592 ms 整键寿命，预期为 -1。详见 [#3635](https://github.com/apache/kvrocks/issues/3635) 和[待合并修复 #3665](https://github.com/apache/kvrocks/pull/3665)。脚本单独打印该观察值，不计入迁槽校验结果。

## 整键续期的独立回归

![快照记录旧期限，源端整键续期后，目标节点可能只有元数据](kvrocks-renewal.svg)

取第一批末尾的槽 2047 作为探针，排除普通写线程的干扰。给整个 UID 设 600 ms 到期，发起迁移后约 120 ms 通过 PEXPIREAT 续期。旧期限过后，在 A 验证字段仍可读，再于迁移完成后核对 B。

[正式版迭代器](https://github.com/apache/kvrocks/blob/v2.17.0/src/storage/iterator.cc#L44-L65)按扫描时的时间跳过已过期的快照元数据，子键也随之跳过。单独延长整键寿命只需要改元数据，最后的 WAL 可能没有任何字段值可以补回。这与社区[待合并修复 #3670](https://github.com/apache/kvrocks/pull/3670)描述吻合。该路径涉及整键过期，不能据此推断纯字段续期一定会失败。

2.17.0 的整键续期组中，A 在旧期限之后仍能读出探针值。B 返回 PTTL 558,936 ms、HLEN 30，但 HMGET 的 30 个字段全部与预期不符，重启后仍缺失。其余 899,970 个字段匹配。**以迁移返回 OK、键数或 HLEN 验收都会漏报。**

开发版同一探针在 B 上显示 PTTL 582,012 ms、HLEN 30。该 UID 的 30 个值与 30 个字段到期状态全部不符，重启 B 后仍不符。两轮的其他 UID 均通过。若使用 Hash，建议仅以字段 TTL 表达特征生命周期，避免给同一 UID 再挂整键 TTL。待正式版开放字段过期并修复相关边界后，用相同脚本回归，再进入跨机测试。

## 写保护窗口对照

![正式版降低追赶阈值后，TRYAGAIN 从 96 次变为 33 次](kvrocks-gap.svg)

默认阈值下，四批快照完成时的序列号差都小于 10,000，直接开始拒写并做最后追赶。阈值调到 100 后，每批都先在允许写入时多追一轮 WAL，差值缩至 21 至 32 再拒写。重试响应减少，最长写耗时仍超过 70 ms。这项调整不能解决整键续期遗漏字段的问题。

## 复现

使用 Python 3.9 及以上版本，从仓库根目录运行[测试脚本](kvrocks_scale.py)。脚本复用同目录 [RESP 客户端](garnet_scale.py)，无需 Python 第三方包。每轮启动自己的临时节点，完成后清理。不要使用 Python 的 -O 模式。正式版取 [v2.17.0](https://github.com/apache/kvrocks/tree/v2.17.0)，开发版固定为 [4755e91](https://github.com/apache/kvrocks/tree/4755e91ffbc90905834b73031a413e73211b444a)。按上游构建说明生成两个二进制，将下列环境变量指向对应可执行文件。

```sh
python3 docs/kvrocks_scale.py "$KVROCKS_RELEASE"
python3 docs/kvrocks_scale.py "$KVROCKS_RELEASE" --gap 100
python3 docs/kvrocks_scale.py "$KVROCKS_RELEASE" --renew-parent
python3 docs/kvrocks_scale.py "$KVROCKS_DEV" --hfe
python3 docs/kvrocks_scale.py "$KVROCKS_DEV" --hfe --renew-parent
```

当逐字段核验失败时脚本返回非零退出码。整键用例依赖时序，首批扫描必须覆盖原到期时间，且续期应发生在快照建立之后。在更快的机器上可通过 `--rate 2` 降速，并结合服务日志核实快照时间。
