"""特征 KV 容量试算，使用十进制 TB。参数均为示例，非生产建议。"""
import argparse
import math


def estimate(live, daily_expired, lag_days, size, copies, factor, target, cluster_tb):
    if not all(math.isfinite(x) and x > 0 for x in
               (live, size, copies, factor, target, cluster_tb)) or target > 1:
        raise ValueError("容量参数须为正，目标利用率不得超过 1")
    if not all(math.isfinite(x) and x >= 0 for x in (daily_expired, lag_days)):
        raise ValueError("每日过期量和清理延迟须为非负数")
    logical = live * size / 1e12
    backlog = daily_expired * lag_days * size / 1e12
    occupied = (logical + backlog) * copies * factor
    provisioned = occupied / target
    return logical, backlog, occupied, provisioned, math.ceil(provisioned / cluster_tb)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--live", type=int, default=10**11, help="同时有效的 Hash 字段数")
    p.add_argument("--daily-expired", type=float, default=0, help="每日到期字段数")
    p.add_argument("--lag-days", type=float, default=0, help="到期后平均清理天数")
    p.add_argument("--sizes", type=float, nargs="+", default=[64 + 6 + 32/30, 64 + 6 + 32], help="每字段摊销字节")
    p.add_argument("--copies", type=int, default=2, help="含主副本的总份数")
    p.add_argument("--factor", type=float, default=1.0, help="额外空间系数")
    p.add_argument("--target", type=float, default=.6, help="目标利用率")
    p.add_argument("--cluster-tb", type=float, default=10, help="每集群原始容量 TB，示例值")
    a = p.parse_args()
    print("字节  单份TB  积压TB  实占TB  规划TB  集群下限")
    for size in a.sizes:
        try:
            result = estimate(a.live, a.daily_expired, a.lag_days, size, a.copies,
                              a.factor, a.target, a.cluster_tb)
        except ValueError as exc:
            p.error(str(exc))
        print(round(size, 2), *(f"{v:.2f}" for v in result[:-1]), result[-1])
