"""
チェーンをコマンドラインから実行する CLI。

  ComfyUI が起動している状態で:
    python_embeded\\python.exe ComfyUI\\custom_nodes\\comfyui-workflow-chain\\run_chain.py --chain マイチェーン

  リモートの ComfyUI に対して:
    python run_chain.py --file chain.json --server http://192.168.1.10:8188
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import chain_core  # noqa: E402
import chain_store  # noqa: E402

STATUS_LABEL = {
    "pending": "待機",
    "running": "実行中",
    "completed": "完了",
    "completed_with_errors": "完了（エラーあり）",
    "error": "エラー",
    "cancelled": "中断",
    "skipped": "スキップ",
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="ComfyUI のワークフローを逐次実行する")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--chain", help="保存済みチェーン名 (user/default/workflow_chains)")
    source.add_argument("--file", help="チェーン定義 JSON のパス")
    source.add_argument("--list", action="store_true", help="保存済みチェーンを一覧表示")
    parser.add_argument("--server", default="http://127.0.0.1:8188",
                        help="ComfyUI の URL (既定: http://127.0.0.1:8188)")
    parser.add_argument("--insecure", action="store_true", help="TLS 証明書を検証しない")
    parser.add_argument("--poll", type=float, default=1.0, help="完了確認の間隔（秒）")
    parser.add_argument("--continue-on-error", action="store_true",
                        help="ステップが失敗しても次へ進む")
    return parser.parse_args()


async def _print_progress(state: dict) -> None:
    shown = 0
    last_step = -2
    while True:
        entries = state.get("log") or []
        while shown < len(entries):
            entry = entries[shown]
            shown += 1
            stamp = time.strftime("%H:%M:%S", time.localtime(entry["time"]))
            print(f"[{stamp}] {entry['message']}", flush=True)
        current = state.get("current_step", -1)
        if current != last_step:
            last_step = current
        await asyncio.sleep(0.4)


async def main() -> int:
    args = parse_args()

    if args.list:
        chains = chain_store.list_chains()
        if not chains:
            print(f"チェーンがありません: {chain_store.chains_dir()}")
        for item in chains:
            print(f"{item['name']}\t{item['steps']} ステップ\t"
                  f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(item['updated']))}")
        return 0

    if args.file:
        with open(args.file, "r", encoding="utf-8") as f:
            chain = json.load(f)
    else:
        chain = chain_store.load_chain(args.chain)
        if chain is None:
            print(f"チェーン '{args.chain}' が見つかりません "
                  f"({chain_store.chains_dir()})", file=sys.stderr)
            return 2

    if args.continue_on_error:
        chain["continue_on_error"] = True

    state = chain_core.new_run_state(chain)
    print(f"チェーン: {state['chain_name']} / {len(state['steps'])} ステップ")
    print(f"サーバー: {args.server}")

    printer = asyncio.create_task(_print_progress(state))
    try:
        await chain_core.run_chain(chain, args.server, state,
                                   verify_ssl=not args.insecure,
                                   poll_interval=args.poll)
    except KeyboardInterrupt:
        state["cancel_requested"] = True
        print("中断を要求しました…", file=sys.stderr)
    finally:
        await asyncio.sleep(0.5)
        printer.cancel()

    print("-" * 60)
    for step in state["steps"]:
        label = STATUS_LABEL.get(step["status"], step["status"])
        print(f"{step['index'] + 1}. {step['title']}: {label}")
        for out in step["outputs"]:
            path = os.path.join(out["subfolder"], out["filename"]) if out["subfolder"] \
                else out["filename"]
            print(f"     └ [{out['type']}] {path} ({out['key']})")
        if step["error"]:
            print(f"     ! {step['error']}")

    status = state["status"]
    print(f"結果: {STATUS_LABEL.get(status, status)}")
    if state.get("error"):
        print(f"エラー: {state['error']}", file=sys.stderr)
    return 0 if status == "completed" else 1


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        sys.exit(130)
