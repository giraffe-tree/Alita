# 普通 KV 在线迁槽时续期

**本地两版均未复现 String 续期丢值。** 同批末槽的 Hash 对照复现了整键续期后字段丢失，说明测试确实覆盖了此前的风险窗口。详情见 [Hash 迁移实验](kvrocks-scale.md) 和 [Key 排列实验](kvrocks-locality.md)。

## 如何复现时间窗口

Kvrocks 2.17.0 和开发版 [4755e91](https://github.com/apache/kvrocks/tree/4755e91ffbc90905834b73031a413e73211b444a) 各启动一主节点 A，载入普通 String，再加入空主节点 B。每轮 1,985 个 UID，59,550 个独立键，UID 为 32 字节，值为 64 字节，采用 `{UID}:F_1000` 这样的同槽键。迁出 0–8191，分四批，每批 2,048 槽，迁移限速参数设为 1 MiB/s。

1. 每批在首槽和末槽各选一个 UID，每人 30 个键，设为 600 ms 后过期。末槽再放一个只有字段 f 的 Hash，同样设置整键有效期。
2. 从 A 的服务日志确认已开始复制快照，再等 120 ms。每个 UID 的 10 个键仅用 PEXPIREAT 延长有效期，10 个用 SET PXAT 同时改值并续期，10 个不续期。Hash 仅用 PEXPIREAT 延长整键寿命。脚本检查所有续期在原期限前完成。
3. 旧期限过去至少 50 ms 时，确认 A 上续期键的值和绝对到期时间正确，未续期键的 GET 返回空且 PEXPIRETIME 为 -2。确认 Hash 字段可读且快照扫描尚未结束。其余 UID 持续写入，遇到 TRYAGAIN 退避，遇到 MOVED 改投 B。
4. 更新两个节点的槽表，检查旧地址重定向，再向 B 读取本批探针。四批完成后对 A 的 11,790 个留存键及 B 的 47,760 个迁入键逐一比对 GET、PEXPIRETIME，已过期的键按缺失验收。B 刷盘、正常重启后复查全部迁入键。

每轮的 240 个边界探针包含 80 个仅续期、80 个改值并续期和 80 个自然过期。Hash 对照单独报告，不计入 String 错误数。

## 四轮实测

| 版本 | 额外操作 | 持续写成功 | TRYAGAIN / MOVED 响应 | String 值或期限不符，重启前 / 后 | Hash 丢字段 |
| --- | --- | ---: | ---: | ---: | ---: |
| 2.17.0 | 无 | 3,097 | 268 / 4 | 0 / 0 | 4 / 4 |
| 4755e91 | 无 | 3,072 | 277 / 4 | 0 / 0 | 4 / 4 |
| 2.17.0 | 两端刷盘并请求合并 | 2,665 | 50 / 4 | 0 / 0 | 4 / 4 |
| 4755e91 | 两端刷盘并请求合并 | 2,696 | 32 / 4 | 0 / 0 | 4 / 4 |

合计 960 个 String 边界探针全部符合预期。16 个 Hash 的整键期限均正确，但字段 f 在 B 上均已读不到，正常重启后仍缺失。额外操作组在旧期限过后、快照扫描期间向两端发出 FLUSHMEMTABLE 和异步 COMPACT，未要求合并在切槽前结束。响应次数可能包含同一请求的多次重试，各轮写入量不同，不能据此推断合并减少拒写。

## 为什么结果不同

[Database::Expire](https://github.com/apache/kvrocks/blob/v2.17.0/src/storage/redis_db.cc#L106-L142) 取出原记录，修改到期时间，再把完整记录写回元数据列族。[String 的值就在这条记录内](https://kvrocks.apache.org/community/data-structure-on-rocksdb/)。即使扫描旧快照时跳过该键，续期的增量日志仍带着值。Hash 的字段另存为子键，整键续期只重写父记录，无法补回被跳过的子键。

第一版已确认使用独立 KV。更新一个特征时优先使用 `SET {UID}:F_1000 新值 PXAT 绝对毫秒时间戳`。同一逻辑写入重试时沿用原截止时间。仅延长寿命时使用 PEXPIREAT 并检查返回值。见[部署指南](kvrocks-deployment.md)。

这是同机两进程、正常切槽与正常重启的正确性实验。未覆盖跨机时钟偏差、故障中断、磁盘高水位或持续高并发。重试无最终失败，未测生产延迟上限。

[测试脚本](kvrocks_string_ttl.py)复用同目录的 kvrocks_scale.py 和 garnet_scale.py。使用 Python 3.9+，在仓库根目录分别传入两版二进制，各跑两次。复现依赖本次版本的快照日志格式。

```sh
python3 docs/kvrocks_string_ttl.py "$KVROCKS_BINARY"
python3 docs/kvrocks_string_ttl.py "$KVROCKS_BINARY" --compact
```
