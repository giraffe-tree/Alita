# 本地运行一次风控决策

现有代码是 Go 在线引擎的最小示例，只运行 REWARD_APPLY。它使用一个本地单机 Redis 协议端点。当前用 Kvrocks 2.17.0 验证，暂时无需 MongoDB、管理后台、集群控制器或 etcd。管理后台、动态配置和完整的策略执行仍在设计阶段。

## 启动

准备 Go 1.26+、redis-cli 以及[单机 Kvrocks](kvrocks-deployment.md#本地开发)。在独立的开发库中测试。进入仓库根目录，启动引擎。

```sh
go run ./cmd/engine -kv 127.0.0.1:6666 -listen 127.0.0.1:8080
```

另开一个终端，写入一个有效期一天的演示特征。写入只是准备测试数据，应用不提供写入 API。

```sh
redis-cli -p 6666 SET '{1:UID:42}:F_1234' ACTIVITY_RESTRICTED EX 86400
curl -i http://127.0.0.1:8080/risk/decide \
  -H 'Content-Type: application/json' -H 'X-Request-ID: demo-42' \
  -d '{"eventCode":"REWARD_APPLY","params":{"user":{"uid":42}}}'
```

示例中 F_1234 表示风险类别。限制命中后返回下列 JSON，响应头沿用上游请求 ID，未提供时生成新 ID。

```json
{"code":100001,"extra":{"risk_type":"ACTIVITY_RESTRICTED"}}
```

换成没有该特征的 UID，或等键到期，返回 `{"code":100000,"extra":{}}`。示例采用固定规则，查询超时按事件 200 ms 默认期限返回通过。其他存储错误暂用 HTTP 503，避免把故障识别为特征缺失。未知事件返回 404。这些是演示行为，未定义平台通用故障策略。

## 替换存储

```text
HTTP 事件 → 决策逻辑 → feature.Store.Lookup(实体, 特征编号列表)
                            ↓
                     RedisStore → MGET → 单机 Kvrocks
```

- [查询契约](../internal/feature/store.go)只接收数据源、实体类型、有序维度和特征 ID。返回按 ID 索引的字符串，缺失或已过期的特征省略，空字符串保留，查询失败单独返回错误。
- [Redis 适配器](../internal/feature/redis.go)负责物理键编码和批读。各分量使用 Go url.QueryEscape 转义，按配置顺序用冒号拼接，特征 ID 在标签外。写入方需采用一致编码。
- 另一个兼容端点若已具备相同数据，且连接握手、批读、空值、过期和错误语义通过验证，可改 -kv 地址。更换协议或集群客户端时，替换启动时注入的适配器，策略逻辑保持不变。数据搬迁和一致性校验另行处理。
- 当前单机没有自动切主。等需要平滑扩容时再接入集群客户端并迁移数据，不能直接把任意一个分片配置成单机地址。

执行 `go test ./...` 验证接口替身与键编码，执行 `go vet ./...` 静态检查。真实单机联调按上面的步骤进行。
