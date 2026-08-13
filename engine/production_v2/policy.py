"""集中管理 v2 生产策略，避免门禁散落在流水线各处。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class PolicyError(ValueError):
    """策略文件或任务风险声明不合法。"""


PRODUCTION_TASK_CAPACITY = 1000
PRODUCTION_CONTROLLER_COUNT = 4


@dataclass(frozen=True)
class RepeatDecision:
    count: int
    level: str
    reasons: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {"count": self.count, "level": self.level, "reasons": list(self.reasons)}


@dataclass(frozen=True)
class ProductionPolicy:
    schema_version: int
    profile: str
    platform: str
    repeat: int
    isolation_mode: str
    task_capacity: int
    controller_count: int

    def repeat_decision(
        self,
        *,
        bug_category: str = "",
        risk_signals: tuple[str, ...] = (),
    ) -> RepeatDecision:
        del bug_category, risk_signals
        return RepeatDecision(self.repeat, "uniform", ("customer_policy",))

    def validate_manifest_repeat(self, manifest: dict[str, Any]) -> RepeatDecision:
        reproduction = manifest.get("reproduction")
        if not isinstance(reproduction, dict):
            raise PolicyError("manifest.reproduction 必须是对象")
        decision = self.repeat_decision()
        actual = reproduction.get("repeat")
        if isinstance(actual, bool) or not isinstance(actual, int):
            raise PolicyError("reproduction.repeat 必须是真实执行次数整数")
        if actual != decision.count:
            raise PolicyError(
                f"reproduction.repeat={actual} 与策略要求 {decision.count} 不一致；"
                "禁止执行次数与交付记录不一致"
            )
        return decision

    def validate_inventory_freeze(self, summary: dict[str, Any]) -> None:
        """应用正式 1000 题与四实例拓扑契约。"""

        if summary.get("capacity") != self.task_capacity:
            raise PolicyError(
                f"正式题库必须包含 {self.task_capacity} 个题位"
            )
        controllers = summary.get("controllers")
        if not isinstance(controllers, list) or len(controllers) != self.controller_count:
            raise PolicyError(
                f"正式题库必须恰好分配给 {self.controller_count} 个独立实例"
            )
        if (
            any(not isinstance(item, str) or not item.strip() for item in controllers)
            or len(set(controllers)) != self.controller_count
        ):
            raise PolicyError(
                f"正式题库必须恰好分配给 {self.controller_count} 个互异的独立实例"
            )


def _nonnegative_int(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise PolicyError(f"{field} 必须是非负整数")
    return value


def _positive_int(value: Any, field: str) -> int:
    parsed = _nonnegative_int(value, field)
    if parsed < 1:
        raise PolicyError(f"{field} 必须是正整数")
    return parsed


def load_policy(path: Path | str) -> ProductionPolicy:
    source = Path(path)
    try:
        raw = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PolicyError(f"无法读取生产策略 {source}: {exc}") from exc
    if not isinstance(raw, dict):
        raise PolicyError("生产策略顶层必须是对象")
    allowed = {
        "schema_version", "profile", "platform", "testing", "isolation", "inventory",
    }
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise PolicyError(f"生产策略含未知字段: {', '.join(unknown)}")
    testing = raw.get("testing")
    isolation = raw.get("isolation")
    inventory = raw.get("inventory")
    if not all(isinstance(item, dict) for item in (testing, isolation, inventory)):
        raise PolicyError("testing、isolation、inventory 必须是对象")
    assert isinstance(testing, dict)
    assert isinstance(isolation, dict)
    assert isinstance(inventory, dict)
    repeat = _positive_int(testing.get("repeat"), "testing.repeat")
    if repeat != 2:
        raise PolicyError("客户口径要求 testing.repeat 固定为 2")
    mode = isolation.get("mode")
    if mode != "filesystem-copy":
        raise PolicyError("Windows v2 只支持 filesystem-copy 形式隔离")
    profile = str(raw.get("profile") or "").strip()
    platform = str(raw.get("platform") or "").strip().casefold()
    if profile != "native-windows" or platform != "windows":
        raise PolicyError("v2 生产配置必须是 native-windows")
    task_capacity = _positive_int(inventory.get("capacity"), "inventory.capacity")
    controller_count = _positive_int(
        inventory.get("controller_count"), "inventory.controller_count"
    )
    if task_capacity != PRODUCTION_TASK_CAPACITY:
        raise PolicyError(
            f"正式题库 inventory.capacity 必须固定为 {PRODUCTION_TASK_CAPACITY}"
        )
    if controller_count != PRODUCTION_CONTROLLER_COUNT:
        raise PolicyError(
            "正式生产 inventory.controller_count 必须固定为 "
            f"{PRODUCTION_CONTROLLER_COUNT}"
        )
    return ProductionPolicy(
        schema_version=_positive_int(raw.get("schema_version"), "schema_version"),
        profile=profile,
        platform=platform,
        repeat=repeat,
        isolation_mode=mode,
        task_capacity=task_capacity,
        controller_count=controller_count,
    )
