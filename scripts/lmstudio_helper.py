import json
import os
import shutil
import subprocess
import time
import requests


def _normalize_v1_url(url: str) -> str:
    u = (url or "http://127.0.0.1:1234/v1").strip().rstrip("/")
    u = u.replace("localhost", "127.0.0.1")
    if not u.endswith("/v1"):
        u = u + "/v1"
    return u


def _find_lms_cli() -> str:
    """LM Studio の lms CLI 実行ファイルパスを探索する"""
    found = shutil.which("lms")
    if found:
        return found

    home = os.path.expanduser("~")
    candidates = [
        os.path.join(home, ".lmstudio", "bin", "lms.exe"),
        os.path.join(home, ".cache", "lm-studio", "bin", "lms.exe"),
        os.path.join(home, ".lmstudio", "bin", "lms"),
    ]
    for path in candidates:
        if os.path.isfile(path):
            return path
    return ""


def _get_loaded_chat_models(v1_url: str) -> list:
    """LM Studio の /v1/models からロード済みのチャット用モデルID一覧を取得する"""
    try:
        resp = requests.get(f"{v1_url}/models", timeout=3)
        if resp.status_code == 200:
            data = resp.json().get("data", [])
            models = []
            for item in data:
                mid = item.get("id", "")
                if mid and "embedding" not in mid.lower():
                    models.append(mid)
            return models
    except Exception:
        pass
    return []


def _run_lms_cmd(lms_path: str, args: list, timeout: int = 120):
    kwargs = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return subprocess.run([lms_path] + args, **kwargs)


def _pick_downloaded_llm(lms_path: str, preferred_model: str = "") -> str:
    """lms ls --json からダウンロード済みのLLMモデルキーを1つ選ぶ"""
    try:
        res = _run_lms_cmd(lms_path, ["ls", "--json"], timeout=15)
        if res.returncode != 0 or not res.stdout.strip():
            return ""
        items = json.loads(res.stdout)
        if not isinstance(items, list):
            return ""

        llms = []
        for item in items:
            mtype = str(item.get("type", "")).lower()
            mkey = item.get("modelKey") or item.get("path") or item.get("id") or ""
            if not mkey:
                continue
            if mtype == "embedding" or "embedding" in mkey.lower():
                continue
            llms.append(mkey)

        if not llms:
            return ""

        if preferred_model:
            pref_low = preferred_model.lower()
            for key in llms:
                if key.lower() == pref_low or pref_low in key.lower():
                    return key

        return llms[0]
    except Exception:
        return ""


def ensure_lmstudio_model_loaded(base_url: str, preferred_model: str = "", log_fn=None, timeout: int = 120) -> str:
    """
    LM Studio にチャット用モデルがロードされていることを確認し、
    未ロードであれば自動ロードを実行した上で利用可能なモデルIDを返す。
    """
    v1_url = _normalize_v1_url(base_url)

    # 1. すでにロード済みのモデルを確認
    loaded = _get_loaded_chat_models(v1_url)
    if loaded:
        if preferred_model and preferred_model in loaded:
            return preferred_model
        return loaded[0]

    # 2. 未ロードの場合は lms CLI で自動ロードを試行
    lms_path = _find_lms_cli()
    if not lms_path:
        if log_fn:
            log_fn("LM Studio にモデルがロードされていません（lms CLI が見つからないため自動ロードをスキップします）。", True)
        return preferred_model

    target_model = preferred_model
    if log_fn:
        log_fn(f"LM Studio にモデルが未ロードのため自動ロードを実行します...", False)

    loaded_ok = False
    if target_model:
        try:
            res = _run_lms_cmd(lms_path, ["load", target_model, "--yes"], timeout=timeout)
            if res.returncode == 0:
                loaded_ok = True
        except Exception:
            pass

    if not loaded_ok:
        # 指定モデル名でロードできなかった場合、ダウンロード済みLLM一覧から候補を探してロード
        fallback_key = _pick_downloaded_llm(lms_path, preferred_model)
        if fallback_key:
            try:
                if log_fn:
                    log_fn(f"LM Studio モデル '{fallback_key}' を自動ロード中...", False)
                res = _run_lms_cmd(lms_path, ["load", fallback_key, "--yes"], timeout=timeout)
                if res.returncode == 0:
                    loaded_ok = True
            except Exception:
                pass

    # 3. ロード完了を /v1/models で確認（最大15秒待機）
    for _ in range(15):
        loaded = _get_loaded_chat_models(v1_url)
        if loaded:
            if log_fn:
                log_fn(f"LM Studio モデルのロードが完了しました: {loaded[0]}", False)
            return loaded[0]
        time.sleep(1)

    if log_fn:
        log_fn("LM Studio モデルの自動ロードを確認できませんでした。LM Studio 側でモデルをロードしてください。", True)
    return preferred_model
