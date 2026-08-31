"""
ComfyUI Workflow Chain — 実行エンジン本体

ComfyUI 本体の HTTP API (/prompt, /history, /view, /upload/image, /object_info) だけを
使ってワークフローを順番に実行する。ComfyUI の内部 API に依存しないので、
拡張として ComfyUI プロセス内から呼んでも、CLI からリモートのサーバーに対して
呼んでも同じコードで動く。
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import re
import shutil
import time
import uuid
from typing import Any, Callable, Optional

import aiohttp

log = logging.getLogger("workflow_chain")

# ファイル入力ノードを推定するときに使う拡張子
MEDIA_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tiff", ".avif",
    ".mp4", ".webm", ".mkv", ".mov", ".avi", ".m4v",
    ".wav", ".mp3", ".flac", ".ogg", ".m4a",
}
# 「見るからにファイルパス」な STRING 入力を推定するための名前
PATH_INPUT_HINTS = ("path", "video", "image", "file", "filename", "directory", "folder", "audio")


class ChainError(Exception):
    """チェーン実行中の一般的なエラー"""


class PromptRejected(ChainError):
    """/prompt がバリデーションで弾いた（400）"""

    def __init__(self, message: str, node_errors: Optional[dict] = None):
        super().__init__(message)
        self.node_errors = node_errors or {}


class ExecutionFailed(ChainError):
    """キューには入ったが実行中に落ちた"""


class ChainCancelled(ChainError):
    """ユーザーによる中断"""


# ---------------------------------------------------------------------------
# ComfyUI ローカルモジュール（拡張として動いているときだけ使える）
# ---------------------------------------------------------------------------

def _folder_paths():
    try:
        import folder_paths  # type: ignore
        return folder_paths
    except Exception:
        return None


def local_path_for(ref: dict) -> Optional[str]:
    """出力参照({filename, subfolder, type})から実ファイルの絶対パスを返す。

    ComfyUI と同じマシン（＝拡張として動作中）でなければ None。
    """
    fp = _folder_paths()
    if fp is None:
        return None
    try:
        base = {
            "output": fp.get_output_directory,
            "input": fp.get_input_directory,
            "temp": fp.get_temp_directory,
        }[ref.get("type") or "output"]()
    except Exception:
        return None
    path = os.path.join(base, ref.get("subfolder") or "", ref.get("filename") or "")
    return path if os.path.isfile(path) else None


def local_input_directory() -> Optional[str]:
    fp = _folder_paths()
    if fp is None:
        return None
    try:
        return fp.get_input_directory()
    except Exception:
        return None


# ---------------------------------------------------------------------------
# HTTP クライアント
# ---------------------------------------------------------------------------

class ComfyClient:
    def __init__(self, base_url: str, verify_ssl: bool = True):
        self.base = base_url.rstrip("/")
        self.verify_ssl = verify_ssl
        self._session: Optional[aiohttp.ClientSession] = None
        self._object_info: Optional[dict] = None

    async def __aenter__(self) -> "ComfyClient":
        connector = aiohttp.TCPConnector(ssl=None if self.verify_ssl else False)
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=20, sock_read=600)
        self._session = aiohttp.ClientSession(connector=connector, timeout=timeout)
        return self

    async def __aexit__(self, *exc) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    @property
    def session(self) -> aiohttp.ClientSession:
        if self._session is None:
            raise ChainError("ComfyClient は async with で使ってください")
        return self._session

    async def object_info(self, refresh: bool = False) -> dict:
        if self._object_info is None or refresh:
            async with self.session.get(f"{self.base}/object_info") as resp:
                resp.raise_for_status()
                self._object_info = await resp.json()
        return self._object_info

    async def queue_prompt(self, prompt: dict, client_id: Optional[str] = None,
                           extra_data: Optional[dict] = None) -> str:
        payload: dict[str, Any] = {"prompt": prompt}
        if client_id:
            payload["client_id"] = client_id
        if extra_data:
            payload["extra_data"] = extra_data
        async with self.session.post(f"{self.base}/prompt", json=payload) as resp:
            body = await resp.text()
            if resp.status != 200:
                try:
                    data = json.loads(body)
                except ValueError:
                    raise PromptRejected(f"/prompt が {resp.status} を返しました: {body[:500]}")
                err = data.get("error") or {}
                message = err.get("message") or str(err) or body[:500]
                details = err.get("details")
                if details:
                    message = f"{message} ({details})"
                raise PromptRejected(message, data.get("node_errors"))
            return json.loads(body)["prompt_id"]

    async def get_history(self, prompt_id: str) -> Optional[dict]:
        async with self.session.get(f"{self.base}/history/{prompt_id}") as resp:
            if resp.status != 200:
                return None
            data = await resp.json()
        return data.get(prompt_id)

    async def interrupt(self) -> None:
        try:
            async with self.session.post(f"{self.base}/interrupt") as resp:
                await resp.read()
        except Exception:
            log.warning("interrupt の送信に失敗しました", exc_info=True)

    async def download_view(self, ref: dict, dest_path: str) -> None:
        params = {
            "filename": ref.get("filename", ""),
            "subfolder": ref.get("subfolder", "") or "",
            "type": ref.get("type", "output") or "output",
        }
        async with self.session.get(f"{self.base}/view", params=params) as resp:
            resp.raise_for_status()
            os.makedirs(os.path.dirname(dest_path), exist_ok=True)
            with open(dest_path, "wb") as f:
                async for block in resp.content.iter_chunked(1 << 20):
                    f.write(block)

    async def upload_input(self, src_path: str, filename: str, subfolder: str = "") -> dict:
        data = aiohttp.FormData()
        data.add_field("overwrite", "true")
        data.add_field("type", "input")
        if subfolder:
            data.add_field("subfolder", subfolder)
        with open(src_path, "rb") as f:
            data.add_field("image", f, filename=filename,
                           content_type="application/octet-stream")
            async with self.session.post(f"{self.base}/upload/image", data=data) as resp:
                resp.raise_for_status()
                return await resp.json()

    async def ping(self) -> bool:
        try:
            async with self.session.get(f"{self.base}/system_stats") as resp:
                return resp.status == 200
        except Exception:
            return False


# ---------------------------------------------------------------------------
# ワークフロー(API 形式)の解析
# ---------------------------------------------------------------------------

def node_title(node: dict, node_id: str) -> str:
    meta = node.get("_meta") or {}
    return meta.get("title") or node.get("class_type") or f"node {node_id}"


def is_link_value(value: Any) -> bool:
    """API 形式でノード間リンクを表す [node_id, output_index] か"""
    return (isinstance(value, list) and len(value) == 2
            and isinstance(value[0], (str, int)) and isinstance(value[1], int))


def input_spec(object_info: dict, class_type: str, input_name: str) -> Optional[list]:
    info = object_info.get(class_type)
    if not info:
        return None
    inputs = info.get("input") or {}
    for section in ("required", "optional"):
        spec = (inputs.get(section) or {}).get(input_name)
        if spec is not None:
            return spec
    return None


def classify_input(spec: Optional[list], input_name: str) -> str:
    """ファイル入力の種類を推定する: combo_file / path_string / other"""
    if not spec:
        return "other"
    type_def = spec[0]
    opts = spec[1] if len(spec) > 1 and isinstance(spec[1], dict) else {}
    if isinstance(type_def, list):
        # combo: 選択肢にメディアファイルらしきものがあれば「アップロード系」とみなす
        if opts.get("image_upload") or opts.get("video_upload") or opts.get("animated_image_upload"):
            return "combo_file"
        for choice in type_def[:200]:
            if isinstance(choice, str) and os.path.splitext(choice)[1].lower() in MEDIA_EXTENSIONS:
                return "combo_file"
        return "other"
    if type_def == "STRING":
        if opts.get("vhs_path_extensions") is not None:
            return "path_string"
        placeholder = str(opts.get("placeholder") or "")
        if "path" in placeholder.lower() or "://" in placeholder:
            return "path_string"
        lowered = input_name.lower()
        # filename_prefix のような「出力先の指定」は差し込み先ではないので除く
        if "prefix" in lowered or "suffix" in lowered:
            return "other"
        if any(hint in lowered for hint in PATH_INPUT_HINTS):
            return "path_string"
    return "other"


def analyze_prompt(prompt: dict, object_info: dict) -> dict:
    """チェーン UI 用に、出力ノードとファイル入力の候補を洗い出す"""
    output_nodes = []
    file_inputs = []
    all_inputs = []

    for node_id, node in sorted(prompt.items(), key=lambda kv: str(kv[0])):
        if not isinstance(node, dict):
            continue
        class_type = node.get("class_type")
        if not class_type:
            continue
        info = object_info.get(class_type) or {}
        title = node_title(node, node_id)

        if info.get("output_node"):
            output_nodes.append({"id": str(node_id), "class_type": class_type, "title": title})

        widgets = []
        for name, value in (node.get("inputs") or {}).items():
            if is_link_value(value):
                continue  # 他ノードから来ている入力は差し替え対象にしない
            spec = input_spec(object_info, class_type, name)
            kind = classify_input(spec, name)
            widgets.append({"name": name, "kind": kind, "value": value})
        if widgets:
            all_inputs.append({"id": str(node_id), "class_type": class_type,
                               "title": title, "inputs": widgets})
            hits = [w for w in widgets if w["kind"] in ("combo_file", "path_string")]
            if hits:
                file_inputs.append({"id": str(node_id), "class_type": class_type,
                                    "title": title, "inputs": hits})

    return {"output_nodes": output_nodes, "file_inputs": file_inputs, "all_inputs": all_inputs}


# ---------------------------------------------------------------------------
# 実行結果からのファイル収集とリンク解決
# ---------------------------------------------------------------------------

def collect_file_outputs(history_entry: dict) -> list[dict]:
    """history の outputs から {filename, subfolder, type} 形式の項目を全部集める。

    images / gifs / audio / video など、キー名に依存せずに拾う。
    """
    found = []
    outputs = (history_entry or {}).get("outputs") or {}
    for node_id, node_out in sorted(outputs.items(), key=lambda kv: str(kv[0])):
        if not isinstance(node_out, dict):
            continue
        for key, value in node_out.items():
            if not isinstance(value, list):
                continue
            for index, item in enumerate(value):
                if isinstance(item, dict) and item.get("filename"):
                    found.append({
                        "node_id": str(node_id),
                        "key": key,
                        "index": index,
                        "filename": item.get("filename"),
                        "subfolder": item.get("subfolder", "") or "",
                        "type": item.get("type", "output") or "output",
                    })
    return found


def pick_output(outputs: list[dict], link: dict) -> dict:
    """リンク定義に従って、前のステップの出力から 1 件選ぶ"""
    candidates = outputs
    from_node = str(link.get("from_node") or "").strip()
    if from_node:
        candidates = [o for o in candidates if o["node_id"] == from_node]
    from_key = str(link.get("from_key") or "").strip()
    if from_key:
        candidates = [o for o in candidates if o["key"] == from_key]
    if not candidates:
        raise ChainError(
            "リンク元の出力が見つかりません "
            f"(node={from_node or 'すべて'}, key={from_key or 'すべて'})")
    index = link.get("from_index", 0)
    try:
        index = int(index)
    except (TypeError, ValueError):
        index = 0
    if index < 0:  # -1 で末尾
        index = len(candidates) + index
    if index < 0 or index >= len(candidates):
        raise ChainError(
            f"リンク元の出力インデックス {link.get('from_index')} が範囲外です"
            f"（候補 {len(candidates)} 件）")
    return candidates[index]


def annotated_ref(ref: dict) -> str:
    """ComfyUI の annotated filepath 形式 (`subfolder/name.png [output]`)"""
    name = ref["filename"]
    subfolder = ref.get("subfolder") or ""
    if subfolder:
        name = f"{subfolder}/{name}"
    return f"{name} [{ref.get('type') or 'output'}]"


def _safe_component(text: str) -> str:
    return re.sub(r"[^0-9A-Za-z._-]+", "_", str(text))


async def stage_to_input(client: ComfyClient, ref: dict, step_index: int) -> str:
    """出力ファイルを input ディレクトリに置き、LoadImage 等が読める名前を返す。

    同じマシンならファイルコピー、リモートなら /view でダウンロードして
    /upload/image でアップロードする。名前は毎回同じにして input を汚さない。
    """
    staged_name = f"wfchain_{step_index + 1:02d}_{_safe_component(ref['filename'])}"
    source = local_path_for(ref)
    input_dir = local_input_directory()

    if source and input_dir:
        shutil.copyfile(source, os.path.join(input_dir, staged_name))
        return staged_name

    # リモート実行時: ダウンロードしてからアップロードし直す
    tmp_path = os.path.join(os.path.expanduser("~"), ".cache",
                            "comfyui_workflow_chain", staged_name)
    await client.download_view(ref, tmp_path)
    try:
        result = await client.upload_input(tmp_path, staged_name)
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
    name = result.get("name") or staged_name
    subfolder = result.get("subfolder") or ""
    return f"{subfolder}/{name}" if subfolder else name


async def resolve_link_value(client: ComfyClient, prompt: dict, link: dict, ref: dict,
                             object_info: dict, step_index: int) -> tuple[Any, str]:
    """リンク先ウィジェットに入れる値と、実際に採用したモードを返す"""
    mode = (link.get("mode") or "auto").lower()
    to_node = str(link.get("to_node"))
    to_input = link.get("to_input")
    node = prompt.get(to_node)
    if not isinstance(node, dict):
        raise ChainError(f"リンク先ノード {to_node} がワークフローにありません")
    class_type = node.get("class_type")

    if mode == "auto":
        spec = input_spec(object_info, class_type, to_input)
        kind = classify_input(spec, str(to_input))
        if kind == "path_string" or (spec and spec[0] == "STRING"):
            mode = "absolute"
        else:
            mode = "annotated"

    if mode == "annotated":
        return annotated_ref(ref), mode
    if mode == "copy_to_input":
        return await stage_to_input(client, ref, step_index), mode
    if mode == "absolute":
        path = local_path_for(ref)
        if path:
            return path, mode
        # リモート実行では絶対パスを知りようがないので input 相対パスで代用する
        staged = await stage_to_input(client, ref, step_index)
        return f"input/{staged}", "copy_to_input"
    raise ChainError(f"未知のリンクモード: {mode}")


def set_node_input(prompt: dict, node_id: str, input_name: str, value: Any) -> None:
    node = prompt.get(str(node_id))
    if not isinstance(node, dict):
        raise ChainError(f"ノード {node_id} がワークフローにありません")
    node.setdefault("inputs", {})[input_name] = value


# ---------------------------------------------------------------------------
# 1 プロンプトの完了待ち
# ---------------------------------------------------------------------------

async def wait_for_prompt(client: ComfyClient, prompt_id: str,
                          poll_interval: float = 1.0,
                          should_cancel: Optional[Callable[[], bool]] = None) -> dict:
    """/history をポーリングして 1 プロンプトの完了を待つ"""
    while True:
        if should_cancel is not None and should_cancel():
            await client.interrupt()
            raise ChainCancelled("ユーザーによって中断されました")

        entry = await client.get_history(prompt_id)
        if entry is not None:
            status = entry.get("status") or {}
            status_str = status.get("status_str")
            completed = status.get("completed")
            if status_str == "error":
                raise ExecutionFailed(_format_execution_error(status))
            if completed or status_str == "success" or (completed is None and entry.get("outputs")):
                return entry
        await asyncio.sleep(poll_interval)


def _format_execution_error(status: dict) -> str:
    for message in reversed(status.get("messages") or []):
        if isinstance(message, list) and len(message) == 2 and message[0] == "execution_error":
            detail = message[1] or {}
            node = detail.get("node_type") or detail.get("node_id")
            return (f"{detail.get('exception_type', 'Error')}: "
                    f"{detail.get('exception_message', '')} (node: {node})")
    return "ワークフローの実行に失敗しました"


# ---------------------------------------------------------------------------
# チェーン実行本体
# ---------------------------------------------------------------------------

def new_run_state(chain: dict) -> dict:
    steps = chain.get("steps") or []
    return {
        "run_id": str(uuid.uuid4()),
        "chain_name": chain.get("name") or "(無題)",
        "status": "pending",
        "started_at": time.time(),
        "finished_at": None,
        "current_step": -1,
        "error": None,
        "cancel_requested": False,
        "steps": [
            {
                "index": i,
                "id": step.get("id") or f"step_{i + 1}",
                "title": step.get("title") or f"ステップ {i + 1}",
                "status": "pending",
                "prompt_id": None,
                "error": None,
                "outputs": [],
                "applied_links": [],
                "started_at": None,
                "finished_at": None,
            }
            for i, step in enumerate(steps)
        ],
        "log": [],
    }


def _log(state: dict, message: str, level: str = "info") -> None:
    state["log"].append({"time": time.time(), "level": level, "message": message})
    if len(state["log"]) > 500:
        del state["log"][:-500]
    getattr(log, level if level in ("info", "warning", "error") else "info")(
        "[workflow_chain] %s", message)


async def run_chain(chain: dict, base_url: str, state: dict,
                    verify_ssl: bool = True, poll_interval: float = 1.0,
                    client_id: Optional[str] = None) -> dict:
    """チェーンを頭から順番に実行する。state は進捗が書き込まれる共有 dict。"""
    steps = chain.get("steps") or []
    if not steps:
        state["status"] = "error"
        state["error"] = "ステップがありません"
        state["finished_at"] = time.time()
        return state

    continue_on_error = bool(chain.get("continue_on_error"))
    state["status"] = "running"
    outputs_by_step: dict[str, list[dict]] = {}

    def should_cancel() -> bool:
        return bool(state.get("cancel_requested"))

    async with ComfyClient(base_url, verify_ssl=verify_ssl) as client:
        object_info = await client.object_info()

        for index, step in enumerate(steps):
            step_state = state["steps"][index]
            step_id = step.get("id") or f"step_{index + 1}"

            if not step.get("enabled", True):
                step_state["status"] = "skipped"
                _log(state, f"ステップ {index + 1}「{step_state['title']}」は無効なのでスキップ")
                continue
            if should_cancel():
                step_state["status"] = "cancelled"
                continue

            state["current_step"] = index
            step_state["status"] = "running"
            step_state["started_at"] = time.time()

            try:
                prompt = copy.deepcopy(step.get("prompt") or {})
                if not prompt:
                    raise ChainError("ワークフロー(API 形式)が保存されていません")

                # 前ステップの出力を差し込む
                for link in step.get("links") or []:
                    from_step = str(link.get("from_step") or "")
                    if from_step not in outputs_by_step:
                        raise ChainError(f"リンク元ステップ '{from_step}' の実行結果がありません")
                    ref = pick_output(outputs_by_step[from_step], link)
                    value, used_mode = await resolve_link_value(
                        client, prompt, link, ref, object_info, index)
                    set_node_input(prompt, link["to_node"], link["to_input"], value)
                    step_state["applied_links"].append({
                        "from": f"{from_step}:{ref['node_id']}.{ref['key']}[{ref['index']}]",
                        "to": f"{link['to_node']}.{link['to_input']}",
                        "mode": used_mode,
                        "value": value,
                    })
                    _log(state,
                         f"ステップ {index + 1}: {link['to_node']}.{link['to_input']} ← {value}")

                # 任意のウィジェット上書き
                for override in step.get("overrides") or []:
                    set_node_input(prompt, override["node"], override["input"], override["value"])
                    _log(state, f"ステップ {index + 1}: 上書き "
                                f"{override['node']}.{override['input']} = {override['value']}")

                prompt_id = await client.queue_prompt(prompt, client_id=client_id)
                step_state["prompt_id"] = prompt_id
                _log(state, f"ステップ {index + 1}「{step_state['title']}」を投入 "
                            f"(prompt_id={prompt_id})")

                history = await wait_for_prompt(
                    client, prompt_id, poll_interval=poll_interval, should_cancel=should_cancel)

                found = collect_file_outputs(history)
                outputs_by_step[step_id] = found
                step_state["outputs"] = found
                step_state["status"] = "completed"
                step_state["finished_at"] = time.time()
                _log(state, f"ステップ {index + 1} 完了（出力 {len(found)} 件）")

            except ChainCancelled:
                step_state["status"] = "cancelled"
                step_state["finished_at"] = time.time()
                state["status"] = "cancelled"
                state["finished_at"] = time.time()
                _log(state, "チェーンを中断しました", "warning")
                return state
            except Exception as exc:  # noqa: BLE001 — 進捗に残して続行可否を判断する
                message = str(exc)
                if isinstance(exc, PromptRejected) and exc.node_errors:
                    message = (f"{message} / node_errors="
                               f"{json.dumps(exc.node_errors, ensure_ascii=False)[:800]}")
                step_state["status"] = "error"
                step_state["error"] = message
                step_state["finished_at"] = time.time()
                _log(state, f"ステップ {index + 1} 失敗: {message}", "error")
                if not continue_on_error:
                    state["status"] = "error"
                    state["error"] = f"ステップ {index + 1}「{step_state['title']}」: {message}"
                    state["finished_at"] = time.time()
                    return state

    if state["status"] == "running":
        failed = [s for s in state["steps"] if s["status"] == "error"]
        state["status"] = "completed_with_errors" if failed else "completed"
    state["current_step"] = -1
    state["finished_at"] = time.time()
    _log(state, "チェーンの実行が終了しました")
    return state
