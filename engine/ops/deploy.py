#!/usr/bin/env python3
"""Go 数据工厂的离线部署入口。

仅提供 init、preflight、render-env 与 status；这里没有 start、worker、pipeline
或任何 Codex/模型执行入口。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from factory_settings import (  # noqa: E402
    SettingsError,
    deployment_status,
    initialize_directories,
    load_settings,
    preflight_report,
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="配置和检查 Go 数据工厂部署；不会启动 Task Agent 或调用模型"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="创建安全目录并写入零模型调用的部署标记")
    sub.add_parser("preflight", help="只读检查宿主、工具和路径")
    render = sub.add_parser("render-env", help="渲染不含秘密的 service 环境")
    render.add_argument("--format", choices=("sh", "json"), default="sh")
    render.add_argument("--slot", type=int, help="渲染指定独立控制槽位；共享中心状态与仓库租约")
    sub.add_parser("status", help="读取部署标记和目录状态")
    return parser


def _extract_config(argv: Sequence[str]) -> tuple[str | None, list[str]]:
    """允许 ``--config`` 位于子命令前或后。"""
    values = list(argv)
    config: str | None = None
    remaining: list[str] = []
    index = 0
    while index < len(values):
        item = values[index]
        if item == "--config":
            if config is not None or index + 1 >= len(values):
                raise SettingsError("--config 必须恰好提供一次并带有路径")
            config = values[index + 1]
            index += 2
            continue
        if item.startswith("--config="):
            if config is not None or not item.partition("=")[2]:
                raise SettingsError("--config 必须恰好提供一次并带有路径")
            config = item.partition("=")[2]
            index += 1
            continue
        remaining.append(item)
        index += 1
    return config, remaining


def _print_json(value: object) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


def main(argv: Sequence[str] | None = None) -> int:
    try:
        config, remaining = _extract_config(sys.argv[1:] if argv is None else argv)
        args = _parser().parse_args(remaining)
        settings = load_settings(config)
        if args.command == "init":
            _print_json(initialize_directories(settings))
            return 0
        if args.command == "preflight":
            result = preflight_report(settings)
            _print_json(result)
            return 0 if result["ok"] else 2
        if args.command == "render-env":
            environment = (
                settings.slot_environment(args.slot)
                if args.slot is not None
                else settings.environment()
            )
            if args.format == "json":
                _print_json({"ok": True, "environment": environment, "model_invocations": 0})
            else:
                if args.slot is not None:
                    sys.stdout.write(settings.slot_shell_environment(args.slot))
                else:
                    sys.stdout.write(settings.shell_environment())
            return 0
        if args.command == "status":
            result = deployment_status(settings)
            _print_json(result)
            return 0 if result["ok"] else 2
        raise SettingsError(f"未知部署命令: {args.command}")
    except SettingsError as exc:
        _print_json({"ok": False, "error": str(exc), "model_invocations": 0})
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
