"""Entry point for StressTerm."""

from __future__ import annotations

import argparse


def main() -> None:
    parser = argparse.ArgumentParser(description="StressTerm - 自动化脚本与串口压测终端")
    parser.add_argument("--cmd", default="", help="启动时预填的命令")
    parser.add_argument("--cwd", default="", help="启动时预填的工作目录")
    parser.add_argument("--autorun", action="store_true", help="启动后自动开始运行命令")
    parser.add_argument("--mode", choices=["script", "serial", "dual"], default="", help="启动默认模式 (script / serial / dual)")
    parser.add_argument("--port", default="", help="串口模式下预填串口号 (如 COM11)")
    parser.add_argument(
        "--theme",
        choices=["apple", "claude", "obsidian"],
        default="",
        help="界面视觉主题 (apple / claude / obsidian)",
    )
    parser.add_argument("--legacy-tk", action="store_true", help="使用旧版 Tkinter 界面")
    args = parser.parse_args()

    if args.legacy_tk:
        from stressterm.ui import run_app

        run_app(
            initial_cmd=args.cmd,
            initial_cwd=args.cwd,
            autorun=args.autorun,
            initial_mode=args.mode,
            initial_port=args.port,
            initial_theme=args.theme,
        )
    else:
        from stressterm.web_app import run_web_app

        run_web_app(
            initial_cmd=args.cmd,
            initial_cwd=args.cwd,
            autorun=args.autorun,
            initial_mode=args.mode,
            initial_port=args.port,
            initial_theme=args.theme,
        )


if __name__ == "__main__":
    main()
