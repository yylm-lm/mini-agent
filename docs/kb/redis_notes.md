# Redis 在后端中的常见用法

- 缓存：热点数据放 Redis，降低数据库压力，注意设置过期时间与缓存穿透/击穿/雪崩防护。
- 分布式锁：SET key value NX PX ttl，释放锁时用 Lua 校验 value，避免误删他人的锁。
- 滑动窗口限流：用 ZSET 记录请求时间戳，ZREMRANGEBYSCORE 清理窗口外数据，ZCARD 统计次数，配合过期时间清理不活跃用户。
- 会话存储：Session 数据写入 Redis，设置 TTL，多实例共享登录态。

在 Agent 场景里，Redis 还可以承担：会话上下文缓存、工具结果缓存、幂等键账本、流式输出的发布订阅通道。
