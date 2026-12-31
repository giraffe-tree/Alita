# Kvrocks 单机性能参考

2026-12-31 核对。以下数字来自公开报告。上次的[本地双节点迁移测试](kvrocks-scale.md)使用未优化的功能验证构建，不能据此推算单机吞吐。

## 官方历史结果

[Apache Kvrocks v2.5.0 README](https://github.com/apache/kvrocks/blob/v2.5.0/README.md#performance) 保留了历史图。该标签说明图的出处，未注明实际被测提交。项目于 2024 年 5 月[移除该节](https://github.com/apache/kvrocks/pull/2299)，[原讨论](https://github.com/apache/kvrocks/issues/2294)提到脚本复现问题。未查到覆盖 2.17.0 各结构或开发版字段 TTL 的同等官方报告。

按文档标注，Xeon E5-2650 v4、48 核、32 GiB 内存、2 TB Intel P4600 NVMe。16 个服务线程，redis-benchmark 用 8 线程和 512 连接，负载参数 128 B。以下为[命令图](https://github.com/apache/kvrocks/blob/v2.5.0/assets/chart-commands.png)估读。图组标注 P99.9 低于 10 ms，未列各命令延迟分布、工作集、缓存命中率或稳态写入时间。

| 结构 | 命令 | 约万次/秒 | [RocksDB 中的组织方式](https://kvrocks.apache.org/community/data-structure-on-rocksdb/) |
| --- | --- | ---: | --- |
| String | GET / SET / INCR | 40 / 31 / 27 | 值与元数据一起存，单键访问 |
| Hash | HSET | 23.5 | 父键元数据与字段记录分开，允许单独更新字段 |
| List | LPUSH | 25 | 元数据保存边界，元素按位置索引 |
| Set | SADD | 27 | 成员编码到子键中 |
| ZSet | ZADD | 19 | 维护成员到分值和按分值排序的两种索引 |

[大小对照图](https://github.com/apache/kvrocks/blob/v2.5.0/assets/chart-values.png)中 128 B、512 B、1 KiB、4 KiB 的 GET 约为 40、33、31、22 万次/秒，SET 约为 28.5、25、21、8.5 万次/秒。同为 128 B，两图的 SET 有差异，保留各自读数。另见[线程数对照图](https://github.com/apache/kvrocks/blob/v2.5.0/assets/chart-threads.png)，增加线程不保证提高吞吐。官方图未给 HGET、HMGET、HSETEX 的读数。

## 第三方单机报告

[Percona Lab v2 版本报告](https://github.com/Percona-Lab/kv-compress-bench/blob/df17867ec2250816c25a445cc568b198f680a2b4/RESULTS.md#fixed-1-kib-values)列出 Kvrocks 2.17。取固定 1 KiB String、90% GET 和 10% SET、64 GB 档，客户端同机 72 连接，每连接一个在途请求。两台机器均为 32 GB 内存，服务端分配 6 个逻辑 CPU（3 个物理核）和 6 个 worker。新机为 EPYC 4245P 配 PM9A3 NVMe，旧机为 Xeon E-2286G 配 S4610 SATA。默认压缩组仅指沿用原有压缩配置。

| 主机与压缩 | 均匀随机满载（万次/秒） | Zipf 热点满载（万次/秒） | 均匀 5 万次/秒下 P99.9，两轮（ms） |
| --- | ---: | ---: | ---: |
| 新机，默认 | 17.9 | 33.0 | 0.144 / 0.167 |
| 新机，LZ4 | 26.3 | 41.1 | 0.195 / 0.140 |
| 旧机，默认 | 8.8 | 13.8 | 27.6 / 6.1 |
| 旧机，LZ4 | 10.9 | 15.5 | 2.0 / 1.3 |

64 GB 按 Valkey 内存占用折算。值仅含 10% 随机字符，压缩后可能大量命中缓存。不可直接当作 64 GB SSD 随机冷读。两机的 CPU、磁盘等同时变化，无法单独归因于 NVMe。报告披露使用 AI 辅助分析与人工抽查，提供原始记录。满载吞吐与定速延迟来自不同轮次。

## Alita 如何使用这些数字

后续已完成[本地 Hash 与独立 KV 数据局部性实验](kvrocks-locality.md)，覆盖不同批量大小和块缓存容量。

开发版 [Hash::MGet](https://github.com/apache/kvrocks/blob/4755e91ffbc90905834b73031a413e73211b444a/src/types/redis_hash.cc#L634-L685) 先读元数据，再批量 MultiGet 字段。一次 HMGET 读 30 个字段是一条网络请求，底层仍需查询多个子键，物理读盘数取决于缓存和块布局。既不能直接套用 GET 吞吐，也不能简单除以 30。

若每秒 1 万个事件，每事件查一个 UID 的 30 个 64 B 字段，则需 1 万条 HMGET/s、30 万个字段/s，仅值就有 19.2 MB/s。若分别查 UID 和设备各 30 个字段，则三项翻倍。这是需求换算示例，未设定平台性能目标。

建议用优化构建、32 B UID 和真实值分布分别测 HGET、HMGET 5/10/30、HSETEX 单字段续期，区分全热、工作集超过内存、持续过期及压缩合并期间。按可接受的 P99/P99.9、错误率和 SSD 实际读写量确定单机容量。字段 TTL 和在线扩容仍须单独验收。
