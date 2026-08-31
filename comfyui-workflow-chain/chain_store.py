"""チェーン定義（JSON）の保存先とその読み書き"""

from __future__ import annotations

import json
import os
import re
import time
from typing import Optional

INVALID_NAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def _comfy_root() -> str:
    # custom_nodes/comfyui-workflow-chain/chain_store.py -> ComfyUI ルート
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def chains_dir() -> str:
    """user/default/workflow_chains （ワークフロー保存先の隣）"""
    try:
        import folder_paths  # type: ignore
        base = folder_paths.get_user_directory()
    except Exception:
        base = os.path.join(_comfy_root(), "user")
    path = os.path.join(base, "default", "workflow_chains")
    os.makedirs(path, exist_ok=True)
    return path


def safe_name(name: str) -> str:
    name = INVALID_NAME_CHARS.sub("_", (name or "").strip())
    name = name.replace("..", "_").strip(". ")
    if not name:
        raise ValueError("チェーン名が空です")
    if len(name) > 120:
        name = name[:120]
    return name


def chain_path(name: str) -> str:
    return os.path.join(chains_dir(), f"{safe_name(name)}.json")


def list_chains() -> list[dict]:
    result = []
    directory = chains_dir()
    for filename in sorted(os.listdir(directory)):
        if not filename.lower().endswith(".json"):
            continue
        full = os.path.join(directory, filename)
        entry = {
            "name": filename[:-5],
            "updated": os.path.getmtime(full),
            "steps": 0,
            "step_titles": [],
        }
        try:
            with open(full, "r", encoding="utf-8") as f:
                data = json.load(f)
            steps = data.get("steps") or []
            entry["steps"] = len(steps)
            entry["step_titles"] = [s.get("title") or "" for s in steps]
        except Exception:
            entry["error"] = "読み込めませんでした"
        result.append(entry)
    return result


def load_chain(name: str) -> Optional[dict]:
    path = chain_path(name)
    if not os.path.isfile(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_chain(name: str, chain: dict) -> str:
    chain = dict(chain)
    chain["name"] = safe_name(name)
    chain["updated"] = time.time()
    chain.setdefault("version", 1)
    path = chain_path(name)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(chain, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    return path


def delete_chain(name: str) -> bool:
    path = chain_path(name)
    if os.path.isfile(path):
        os.remove(path)
        return True
    return False
