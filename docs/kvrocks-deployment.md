# Alita 特征库部署指南

第一版已确定每个特征使用独立 String 键，按键设置 TTL。下文以验证过的 Kvrocks 2.17.0 为部署基线。3 主 3 副本为联调建议，实际生产规模待压测。正式版无需开启 Hash 字段过期。

当前只需单机，见[运行示例](quickstart.md)。下文的集群章节作为后续扩容参考，集群及控制器不属于当前启动依赖。

## 本地开发

按[官方启动说明](https://kvrocks.apache.org/docs/getting-started/)使用[固定版本镜像](https://hub.docker.com/r/apache/kvrocks/tags?name=2.17.0)。需要 Docker 和 redis-cli。仅向本机发布 6666，挂载数据卷，容器重建时复用同一个卷。该例用于本地，未设置认证。

```sh
docker volume create alita-kv-data
docker run -d --name alita-kv \
  -p 127.0.0.1:6666:6666 \
  -v alita-kv-data:/var/lib/kvrocks \
  apache/kvrocks:2.17.0 --bind 0.0.0.0 --dir /var/lib/kvrocks
redis-cli -p 6666 PING
redis-cli -p 6666 SET '{1:UID:10001}:F_1234' demo EX 86400
redis-cli -p 6666 SET '{1:UID:10001}:F_1235' 85 EX 3600
redis-cli -p 6666 MGET '{1:UID:10001}:F_1234' '{1:UID:10001}:F_1235'
redis-cli -p 6666 TTL '{1:UID:10001}:F_1235'
```

预期为 PONG、两次 OK、demo 和 85、剩余秒数接近 3600。开发时可用 docker stop alita-kv 和 docker start alita-kv 检查重启。线上从集群模式起步，单机数据转集群需要单独迁移和校验。

## 集群分工

```mermaid
flowchart TB
  E[Alita 在线引擎 · Go 集群客户端] -->|按槽直接读写| A[主 A]
  E --> B[主 B]
  E --> C[主 C]
  A -->|复制| AR[副本 A]
  B -->|复制| BR[副本 B]
  C -->|复制| CR[副本 C]
  K[外部控制器] --- T[etcd · 拓扑元数据]
  K -.探活与拓扑管理.-> A
  K -.-> B
  K -.-> C
  K -.-> AR
  K -.-> BR
  K -.-> CR
```

- 数据源和实体类型确定逻辑集群。Go 客户端可使用 go-redis ClusterClient，配置多个可达种子地址，通过 CLUSTER SLOTS 获取映射，默认读主节点。相同实体通过相同的哈希标签落在同一槽。按标签分组 MGET，不要把不同槽混为一条命令。集群对外公布的节点地址必须能从客户端及相关节点直连。
- 控制器管理拓扑、迁槽、探活和主从切换。业务查询不经过控制器。Kvrocks 本身不靠节点间 Gossip 协调拓扑。可评估 [Apache Kvrocks Controller](https://github.com/apache/kvrocks-controller) 搭配已有高可用 etcd 或独立三成员 etcd。etcd 存控制器元数据。该组合须先验证控制器版本与 2.17.0 的兼容性、控制器自身容灾和失效主节点隔离，不采用实验性的嵌入式 Raft。手工部署不依赖 etcd，也没有自动故障切换保障。
- 同一机房内可用三个独立故障域交错放置。下表给出示例，每个实例使用独立持久目录和端口。一个主节点和自己的副本必须分开。若同机跑两个实例，要按合计缓存、磁盘负载及接管流量做预算。

| 分片 | 槽范围 | 主节点位置 | 副本位置 |
| --- | --- | --- | --- |
| A | 0–5460 | 主机 1 | 主机 2 |
| B | 5461–10922 | 主机 2 | 主机 3 |
| C | 10923–16383 | 主机 3 | 主机 1 |

## 从空节点启动

1. 在 Linux 主机准备持久化 NVMe 目录，为运行账户赋予读写权限。使用内网地址，限制应用和管理网访问，配置认证及复制凭据，保持时钟同步。每个实例按下例修改地址、端口、路径。生产环境按内存限制设置块缓存，并给 MemTable、索引、操作系统和文件合并留余量。

```conf
bind 10.0.0.11
port 6666
dir /data/kvrocks/a
cluster-enabled yes
persist-cluster-nodes-enabled yes
```

2. 由服务管理器启动各实例，启动命令如 `kvrocks -c /etc/kvrocks/a.conf`。按[集群文档](https://kvrocks.apache.org/docs/cluster/)选择唯一的拓扑管理方。控制器接管时按其流程建集群。手工演示对每个空节点用 CLUSTERX SETNODEID 设置独立 40 字符 ID，再向**全部六个节点**发送 CLUSTERX SETNODES，内容为同一份换行分隔的拓扑和版本 1。主节点行形如 `<id> <ip> <port> master - 0-5460`，副本行为 `<id> <ip> <port> slave <主节点id>`。接收拓扑后自动建立复制。不要在已有数据的生产集群重复初始化。
3. 核对 CLUSTER NODES、CLUSTER SLOTS、CLUSTERX VERSION 和 INFO replication。槽应完整且无重叠，拓扑版本一致，副本 master_link_status 为 up。用同槽 MGET 和 PEXPIRETIME 校验值与截止时间。检查错投请求能重定向。
4. 扩容时先加入空主节点和异机副本，确认复制健康，按实际字节和热点选槽。由控制器或脚本分批执行 CLUSTERX MIGRATE，成功后向所有节点发布递增版本的 CLUSTERX SETSLOT。对 MOVED 更新路由，对 TRYAGAIN 限时退避，重试计入事件剩余时间。逐批核对值与绝对期限，观察复制延迟、磁盘余量、Compaction 积压和 P99。参见[续期实测](kvrocks-string-ttl.md)。
5. 上线前演练主节点失联、网络分区和恢复。先隔离旧主写入，确认副本进度后提升副本、发布拓扑并重建冗余。异步复制有丢失最近写入的风险，需验证恢复时间和可接受的数据损失，另做备份恢复演练。

## 本地验证范围

执行 `python3 -B docs/kvrocks_cluster_demo.py /path/to/kvrocks`。该[演示脚本](kvrocks_cluster_demo.py)只创建回环地址上的六个临时进程，退出时清理。实测 2.17.0 三组主副本都建立复制，槽 3823、7886、16012 均通过同槽双键 MGET、副本值及两个不同绝对期限、错投 MOVED 检查。此次使用本地二进制和手工拓扑，未运行 Docker、控制器或跨机故障演练。
