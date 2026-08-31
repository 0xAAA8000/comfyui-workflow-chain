"""
ComfyUI Workflow Chain
複数のワークフローを逐次実行し、前のワークフローの出力を次のワークフローの
入力ノードへ受け渡す拡張。

- UI: 右上メニューの「Workflow Chain」ボタン（web/workflow_chain.js）
- API: /workflow_chain/... （下で登録）
- CLI: run_chain.py
"""

from __future__ import annotations

import asyncio
import logging
import time
import traceback

from aiohttp import web

from . import chain_store
from .chain_core import analyze_prompt, new_run_state, run_chain

log = logging.getLogger("workflow_chain")

NODE_CLASS_MAPPINGS: dict = {}
NODE_DISPLAY_NAME_MAPPINGS: dict = {}
WEB_DIRECTORY = "web"

MAX_KEPT_RUNS = 20
RUNS: dict[str, dict] = {}
TASKS: dict[str, asyncio.Task] = {}


# ---------------------------------------------------------------------------
# ローカル ComfyUI からの情報取得
# ---------------------------------------------------------------------------

def local_base_url() -> str:
    """自分自身の HTTP API のベース URL"""
    try:
        from comfy.cli_args import args  # type: ignore
        port = getattr(args, "port", 8188) or 8188
        tls = getattr(args, "tls_keyfile", None) and getattr(args, "tls_certfile", None)
        scheme = "https" if tls else "http"
    except Exception:
        port, scheme = 8188, "http"
    return f"{scheme}://127.0.0.1:{port}"


def local_object_info(class_types) -> dict:
    """必要なノードの入力仕様だけを NODE_CLASS_MAPPINGS から組み立てる。

    /object_info を丸ごと取ると重いので、解析対象の class_type だけ拾う。
    """
    import nodes  # type: ignore

    info = {}
    for class_type in class_types:
        node_class = nodes.NODE_CLASS_MAPPINGS.get(class_type)
        if node_class is None:
            continue
        try:
            input_types = node_class.INPUT_TYPES()
        except Exception:
            input_types = {}
        info[class_type] = {
            "input": {
                "required": dict(input_types.get("required") or {}),
                "optional": dict(input_types.get("optional") or {}),
            },
            "output_node": bool(getattr(node_class, "OUTPUT_NODE", False)),
        }
    return info


def _class_types(prompt: dict):
    return {node.get("class_type") for node in prompt.values()
            if isinstance(node, dict) and node.get("class_type")}


def _public_state(state: dict) -> dict:
    return {k: v for k, v in state.items() if not k.startswith("_")}


def _prune_runs() -> None:
    finished = [(s.get("finished_at") or 0, rid) for rid, s in RUNS.items()
                if s.get("status") not in ("running", "pending")]
    finished.sort()
    while len(RUNS) > MAX_KEPT_RUNS and finished:
        _, run_id = finished.pop(0)
        RUNS.pop(run_id, None)
        TASKS.pop(run_id, None)


# ---------------------------------------------------------------------------
# HTTP ルート
# ---------------------------------------------------------------------------

try:
    from server import PromptServer  # type: ignore
    routes = PromptServer.instance.routes
except Exception:  # pragma: no cover — ComfyUI 外から import されたとき
    PromptServer = None
    routes = None


if routes is not None:

    @routes.get("/workflow_chain/chains")
    async def wc_list_chains(request):
        try:
            return web.json_response({"chains": chain_store.list_chains()})
        except Exception as exc:
            log.exception("チェーン一覧の取得に失敗")
            return web.json_response({"error": str(exc)}, status=500)

    @routes.get("/workflow_chain/chains/{name}")
    async def wc_get_chain(request):
        name = request.match_info["name"]
        try:
            chain = chain_store.load_chain(name)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)
        if chain is None:
            return web.json_response({"error": f"チェーン '{name}' がありません"}, status=404)
        return web.json_response(chain)

    @routes.post("/workflow_chain/chains/{name}")
    async def wc_save_chain(request):
        name = request.match_info["name"]
        try:
            chain = await request.json()
            path = chain_store.save_chain(name, chain)
        except Exception as exc:
            log.exception("チェーンの保存に失敗")
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response({"ok": True, "path": path})

    @routes.delete("/workflow_chain/chains/{name}")
    async def wc_delete_chain(request):
        name = request.match_info["name"]
        try:
            deleted = chain_store.delete_chain(name)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response({"ok": deleted})

    @routes.post("/workflow_chain/analyze")
    async def wc_analyze(request):
        """API 形式ワークフローから、出力ノードとファイル入力の候補を返す"""
        try:
            body = await request.json()
            prompt = body.get("prompt") or {}
            object_info = local_object_info(_class_types(prompt))
            return web.json_response(analyze_prompt(prompt, object_info))
        except Exception as exc:
            log.exception("ワークフローの解析に失敗")
            return web.json_response({"error": str(exc)}, status=400)

    @routes.post("/workflow_chain/run")
    async def wc_run(request):
        """チェーンをバックグラウンドで逐次実行する"""
        try:
            body = await request.json()
            chain = body.get("chain")
            if chain is None:
                name = body.get("name")
                if not name:
                    return web.json_response({"error": "chain か name が必要です"}, status=400)
                chain = chain_store.load_chain(name)
                if chain is None:
                    return web.json_response({"error": f"チェーン '{name}' がありません"},
                                             status=404)

            running = [s for s in RUNS.values() if s.get("status") in ("running", "pending")]
            if running and not body.get("allow_parallel"):
                return web.json_response(
                    {"error": "すでに実行中のチェーンがあります", "run_id": running[0]["run_id"]},
                    status=409)

            state = new_run_state(chain)
            RUNS[state["run_id"]] = state
            _prune_runs()

            base_url = body.get("base_url") or local_base_url()
            client_id = body.get("client_id")

            async def runner():
                try:
                    await run_chain(chain, base_url, state, verify_ssl=False,
                                    client_id=client_id)
                except Exception as exc:  # noqa: BLE001
                    state["status"] = "error"
                    state["error"] = f"{exc}\n{traceback.format_exc(limit=3)}"
                    state["finished_at"] = time.time()
                    log.exception("チェーンの実行が異常終了しました")

            TASKS[state["run_id"]] = asyncio.create_task(runner())
            return web.json_response({"run_id": state["run_id"]})
        except Exception as exc:
            log.exception("チェーンの起動に失敗")
            return web.json_response({"error": str(exc)}, status=400)

    @routes.get("/workflow_chain/runs")
    async def wc_list_runs(request):
        runs = sorted(RUNS.values(), key=lambda s: s.get("started_at") or 0, reverse=True)
        return web.json_response({"runs": [
            {k: v for k, v in _public_state(s).items() if k != "log"} for s in runs]})

    @routes.get("/workflow_chain/runs/{run_id}")
    async def wc_get_run(request):
        state = RUNS.get(request.match_info["run_id"])
        if state is None:
            return web.json_response({"error": "その実行は見つかりません"}, status=404)
        return web.json_response(_public_state(state))

    @routes.post("/workflow_chain/runs/{run_id}/cancel")
    async def wc_cancel_run(request):
        state = RUNS.get(request.match_info["run_id"])
        if state is None:
            return web.json_response({"error": "その実行は見つかりません"}, status=404)
        state["cancel_requested"] = True
        return web.json_response({"ok": True})

    log.info("[workflow_chain] ルートを登録しました (/workflow_chain/...)")


__all__ = ["NODE_CLASS_MAPPINGS", "NODE_DISPLAY_NAME_MAPPINGS", "WEB_DIRECTORY"]
