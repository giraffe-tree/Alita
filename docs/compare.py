"""对比 cases.csv 中四种示例策略。仅读取合成数据，不执行任何业务动作。"""

import csv
from pathlib import Path


def decisions(text, count, intent, threshold=3):
    keyword = "私信" in text
    behavior = count == "missing" or int(count) >= threshold
    expanded = (keyword or "返现" in text) and not any(
        word in text for word in ("别信", "功能", "警惕")
    )
    semantic = {"promo": True, "unsure": True, "clear": False, "timeout": keyword}[intent]
    return {
        "K": (keyword, keyword),
        "K+B": (keyword, keyword or behavior),
        "R+B": (expanded, expanded or behavior),
        "S+B": (semantic, semantic or behavior),
    }


def main():
    results = {}
    changes = {}
    with Path(__file__).with_name("cases.csv").open(encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            inputs = row["text"], row["other_accounts_24h"], row["simulated_intent"]
            predictions = decisions(*inputs)
            alternative = decisions(*inputs, threshold=4)
            truth = (int(row["should_review"]), int(row["should_hold"]))
            for version, actions in predictions.items():
                changes.setdefault(version, [])
                if actions != alternative[version]:
                    changes[version].append(row["id"])
                groups = results.setdefault(version, [[] for _ in range(6)])
                for i, (actual, expected) in enumerate(zip(actions, truth)):
                    if actual:
                        groups[3 * i].append(row["id"])
                    if actual != expected:
                        groups[3 * i + (1 if actual else 2)].append(row["id"])

    labels = ["送审帖", "误送审", "漏审", "暂缓奖励", "误暂缓", "漏暂缓"]
    print("方案", *labels, sep=" | ")
    for version, groups in results.items():
        print(version, *map(len, groups), sep=" | ")
    for version, groups in results.items():
        print(f"\n{version}")
        for label, ids in zip(labels, groups):
            print(f"  {label}  {', '.join(ids) or '无'}")
    print("\n设备阈值从 3 调到 4 后，最终动作发生变化的样例")
    for version, ids in changes.items():
        print(f"  {version}  {', '.join(ids) or '无'}")


if __name__ == "__main__":
    main()
