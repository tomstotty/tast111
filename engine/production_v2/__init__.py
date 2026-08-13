"""Go 数据工厂 v2 的轻量、可移植控制面。"""

from .policy import ProductionPolicy, PolicyError, load_policy

__all__ = ["ProductionPolicy", "PolicyError", "load_policy"]
