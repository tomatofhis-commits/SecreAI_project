import subprocess, sys, os, json, threading, chromadb, ctypes, re, time, queue, requests, pygame, psutil

# ポータブルPython (embeddable python) 用のパス解決
base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
scripts_path = os.path.join(base_dir, "scripts")
if scripts_path not in sys.path:
    sys.path.insert(0, scripts_path)
if base_dir not in sys.path:
    sys.path.insert(0, base_dir)

import pygetwindow as gw
from PIL import ImageGrab, ImageTk, Image
import speech_recognition as sr
# import tkinter as tk  # REMOVED: No direct GUI access in this script
import edge_tts
import asyncio
import websockets
import base64
from io import BytesIO
from datetime import datetime
import io
import contextlib
import atexit
import concurrent.futures
from functools import wraps
import hashlib


# ChromaDB接続プールのインポート（検索速度3-5倍高速化）
try:
    from .chromadb_pool import get_chroma_collection
except ImportError:
    try:
        from chromadb_pool import get_chroma_collection
    except ImportError:
        get_chroma_collection = None
        print("警告: chromadb_pool.pyが見つかりません。ChromaDB接続プールが無効化されています。")

# APIキャッシュシステムのインポート（APIコスト-40%、応答速度+50%）
try:
    from .api_cache_system import APICache
    from . import config_manager
except ImportError:
    try:
        from api_cache_system import APICache
        import config_manager
    except ImportError:
        APICache = None
        config_manager = None
        print("警告: api_cache_system.py または config_manager.py が見つかりません。")

# ワーキングメモリ管理システムのインポート (Ver 1.3.2)
try:
    from .working_memory_manager import WorkingMemoryManager
except ImportError:
    try:
        from working_memory_manager import WorkingMemoryManager
    except ImportError:
        WorkingMemoryManager = None
        print("警告: working_memory_manager.py が見つかりません。")

# 多言語対応 固有名詞学習バリデータ (10言語対応)
try:
    from .alias_validator import get_learn_alias_prompt, validate_alias
except ImportError:
    try:
        from alias_validator import get_learn_alias_prompt, validate_alias
    except ImportError:
        get_learn_alias_prompt = lambda lang="ja": ""
        validate_alias = lambda c, a, lang="ja": (True, "Validator unavailable")

global_working_memory = WorkingMemoryManager(max_context_chars=3000) if WorkingMemoryManager else None

# 辞書エンジンのインポート (STT誤変換補正・知識注入)
try:
    from src.dictionary_engine import DictionaryEngine
except ImportError:
    try:
        from dictionary_engine import DictionaryEngine
    except ImportError:
        DictionaryEngine = None
        print("警告: dictionary_engine.py が見つかりません。辞書機能が無効化されています。")

global_dict_engine = None
current_enabled_dictionaries = None

def get_dictionary_engine(root_dir, config=None):
    global global_dict_engine, current_enabled_dictionaries
    if not DictionaryEngine:
        return None

    # configが渡されていない場合は手動ロードを試みる
    if config is None:
        try:
            config, _, _ = load_config_manual(root_dir)
        except Exception:
            config = {}

    enabled_files = config.get("ENABLED_DICTIONARIES") if isinstance(config, dict) else None

    # 初回初期化
    if global_dict_engine is None:
        dict_path = os.path.join(root_dir, "dictionary")
        global_dict_engine = DictionaryEngine(dictionary_dir=dict_path)
        global_dict_engine.initialize(enabled_files=enabled_files)
        current_enabled_dictionaries = list(enabled_files) if isinstance(enabled_files, list) else enabled_files
    else:
        # 有効辞書リストの設定が変更されている場合は動的に再初期化（ホットリロード）
        if current_enabled_dictionaries != enabled_files:
            global_dict_engine.initialize(enabled_files=enabled_files)
            current_enabled_dictionaries = list(enabled_files) if isinstance(enabled_files, list) else enabled_files

    return global_dict_engine


# --- 1. ロックの準備 ---
file_lock = threading.Lock()
active_session_id = None
active_session_lock = threading.Lock()
is_server_mode = False

def get_active_session_id():
    global active_session_id
    with active_session_lock:
        return active_session_id

def set_active_session_id(session_id):
    global active_session_id
    with active_session_lock:
        active_session_id = session_id

# バックグラウンドタスク用の並列実行関数
def submit_background_task(func, *args, timeout=None):
    """バックグラウンドタスクを並列実行キューに追加
    
    Args:
        func: 実行する関数
        *args: 関数の引数
        timeout: タイムアウト時間（秒）。Noneの場合はタイムアウトなし
    """
    executor = get_thread_pool_executor()
    
    def wrapped_task():
        try:
            if timeout is not None:
                # タイムアウト付きでタスク実行
                run_with_timeout(func, timeout, *args)
            else:
                # タイムアウトなしで実行
                func(*args)
        except Exception as e:
            send_log_to_hub(f"Background Task Error: {e}", is_error=True)
    
    executor.submit(wrapped_task)

# ThreadPoolExecutor for serial background processing (直列処理用キュー)
_thread_pool_executor = None
recent_logged_dict_terms = set()  # 直近出力済み用語の履歴キャッシュ

def get_thread_pool_executor(max_workers=1):
    """ThreadPoolExecutorのグローバルインスタンスを取得 (直列FIFO実行でGPU/API競合を防止)"""
    global _thread_pool_executor
    if _thread_pool_executor is None:
        _thread_pool_executor = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers)
    return _thread_pool_executor

def async_evaluate_and_log_dictionary(user_query, ai_response, config, root):
    """
    バックグラウンド非同期タスク:
    「ユーザーの質問意図」「メインAIの返答」「双方から引いた辞書候補」をDB用AIに提示し、
    真に必要な辞書詳細情報（オラクル・地名解説等）をHubログに必要最小限だけ補完出力する。
    """
    global recent_logged_dict_terms
    if not config.get("DICTIONARY_LOG_ENABLED", False):
        return

    d_engine = get_dictionary_engine(root, config)
    if not d_engine:
        return

    # 1. ユーザー質問とAI返答の両方から辞書単語を走査
    combined_text = f"{user_query or ''} {ai_response or ''}".strip()
    if not combined_text:
        return

    _, matched_entries = d_engine.correct_text(combined_text)
    if not matched_entries:
        return

    # 直近出力済みの単語をフィルタリング（重複ガード）
    fresh_entries = []
    seen_names = set()
    for e in matched_entries:
        if e.name not in recent_logged_dict_terms and e.name not in seen_names and e.info:
            fresh_entries.append(e)
            seen_names.add(e.name)

    if not fresh_entries:
        return

    target_entries = fresh_entries[:5]  # 最大5件をAIに提示

    # 2. 判定用プロンプトの構築
    candidates_text = "\n".join([f"{i+1}. 【{e.name}】 {e.info}" for i, e in enumerate(target_entries)])
    prompt = (
        "あなたはAIアシスタントの補助エンジンです。\n"
        "ユーザーとメインAIの対話において、辞書データから詳細な補完情報をログに出力すべきかを判断してください。\n\n"
        f"【ユーザーの質問】\n{user_query}\n\n"
        f"【メインAIの返答】\n{ai_response}\n\n"
        f"【参照辞書候補（質問および返答から抽出された用語情報）】\n{candidates_text}\n\n"
        "【指示】\n"
        "ユーザーの質問の意図とメインAIの返答内容を精査し、辞書候補の中から「ユーザーにとって真に補完情報として残すべき用語」の番号のみをカンマ区切りで出力してください（例: 1 または 1,2）。\n"
        "メインAIの返答で十分に説明されている場合や、補完が不要・不適切な場合は「不要」と出力してください。\n"
        "余計な挨拶や解説は省き、番号または「不要」のみを出力してください。"
    )

    # 3. DB用モデル（ローカルLLM / Gemini Flash-Lite等）を呼び出して判定
    try:
        decision_raw = None
        db_provider = config.get("DB_PROVIDER", "local").lower()
        if db_provider == "gemini" and gemini_client:
            db_model = config.get("DB_MODEL_ID", "gemini-2.5-flash-lite")
            res_obj = gemini_client.models.generate_content(model=db_model, contents=prompt)
            decision_raw = res_obj.text.strip() if res_obj else None
        else:
            decision_raw = call_local_llm_chat(config, [{'role': 'user', 'content': prompt}])

        if not decision_raw or "不要" in decision_raw:
            return

        # 4. 出力番号を抽出してログ出力
        import re
        nums = re.findall(r'\d+', decision_raw)
        selected_indices = [int(n) - 1 for n in nums if 0 <= int(n) - 1 < len(target_entries)]

        lang_data = load_lang_file(config.get("LANGUAGE", "ja"))
        log_m = lang_data.get("log_messages", {})
        detail_fmt = log_m.get("dict_detail_header", "【辞書詳細: {term}】 {info}")

        for idx in selected_indices:
            selected_entry = target_entries[idx]
            send_log_to_hub(detail_fmt.format(term=selected_entry.name, info=selected_entry.info))
            recent_logged_dict_terms.add(selected_entry.name)

            # ワーキングメモリのスロットに直前の知識として保持 (次期プロンプトへの自動注入)
            try:
                if global_working_memory:
                    global_working_memory.set_dictionary_slot(selected_entry.name, selected_entry.info)
            except Exception:
                pass

        if len(recent_logged_dict_terms) > 30:
            recent_logged_dict_terms = set(list(recent_logged_dict_terms)[-15:])

    except Exception as e:
        pass

def run_with_timeout(func, timeout, *args, **kwargs):
    """
    タイムアウト付きでタスクを実行
    
    Args:
        func: 実行する関数
        timeout: タイムアウト時間（秒）
        *args, **kwargs: 関数の引数
        
    Returns:
        関数の実行結果。タイムアウト時はNone
    """
    # lang_dataをここで読み込むか、グローバルまたは引数で渡す必要があるが
    # game_ai.pyの構造上、各所で読み込んでいるため、ここでは安全なフォールバック付きで出力する
    try:
        # main()で読み込まれたものが渡されるのが理想だが、ここは低レイヤーのヘルパー
        # 簡易的に英語/日本語のフォールバックを持つ
        pass
    except: pass
    
    # 実際には呼び出し側でメッセージを組み立てて渡すように変更する
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    future = executor.submit(func, *args, **kwargs)
    try:
        return future.result(timeout=timeout)
    except concurrent.futures.TimeoutError:
        func_name = getattr(func, '__name__', str(func))
        # ここではメッセージ組み立て済みのログは出せないので、呼び出し側に任せるか
        # 汎用的なメッセージを出す
        send_log_to_hub(f"Timeout: {func_name} ({timeout}s)", is_error=True)
        future.cancel()
        return None
    except Exception as e:
        func_name = getattr(func, '__name__', str(func))
        send_log_to_hub(f"Error: {func_name} - {e}", is_error=True)
        return None
    finally:
        executor.shutdown(wait=False)

# ===== pygame.mixerメモリリーク修正 =====
_mixer_initialized = False

def ensure_mixer_cleanup():
    """プログラム終了時にmixerを確実にクリーンアップ"""
    global _mixer_initialized
    if _mixer_initialized and pygame.mixer.get_init():
        try:
            pygame.mixer.music.stop()
            pygame.mixer.quit()
            _mixer_initialized = False
        except:
            pass

atexit.register(ensure_mixer_cleanup)

@contextlib.contextmanager
def managed_mixer(config):
    """pygame.mixerのコンテキストマネージャー - 使用後に確実にリソースを解放"""
    global _mixer_initialized
    target_device = config.get("DEVICE_NAME")
    
    try:
        if not pygame.mixer.get_init():
            try:
                if target_device and target_device != "デフォルト":
                    pygame.mixer.init(frequency=44100, size=-16, channels=1, devicename=target_device)
                else:
                    pygame.mixer.init(frequency=44100, size=-16, channels=1)
                _mixer_initialized = True
            except:
                pygame.mixer.init(frequency=44100, size=-16, channels=1)
                _mixer_initialized = True
        yield
    finally:
        try:
            while pygame.mixer.music.get_busy():
                time.sleep(0.05)
            pygame.mixer.music.unload()
        except:
            pass

# --- 1. パス解決・ログ・言語管理 ---
def get_app_root():
    if getattr(sys, 'frozen', False):
        return os.path.dirname(sys.executable)
    current_script_dir = os.path.dirname(os.path.abspath(__file__))
    if os.path.basename(current_script_dir) == "scripts":
        return os.path.dirname(current_script_dir)
    return current_script_dir

def is_voicevox_up():
    """VOICEVOXエンジンが起動しており、応答するか確認する"""
    try:
        response = requests.get("http://127.0.0.1:50021/version", timeout=1)
        return response.status_code == 200
    except:
        return False

APP_ROOT = get_app_root()

def send_log_to_hub(message, is_error=False, error_code=None):
    print(message)
    def _send():
        try:
            url = "http://127.0.0.1:5000/api/log"
            payload = {"message": message, "is_error": is_error}
            if error_code:
                payload["error_code"] = error_code
            requests.post(url, json=payload, timeout=1)
        except:
            pass
    threading.Thread(target=_send, daemon=True).start()

def trigger_overlay_state(text, image_path, alpha_val, display_time, status, overlay_queue=None):
    if overlay_queue:
        overlay_queue.put((text, image_path, alpha_val, display_time, status))
    else:
        def _send():
            try:
                url = "http://127.0.0.1:5000/api/overlay"
                payload = {
                    "text": text or "",
                    "image_path": image_path or "",
                    "alpha_val": alpha_val,
                    "display_time": display_time,
                    "status": status
                }
                requests.post(url, json=payload, timeout=1)
            except:
                pass
        threading.Thread(target=_send, daemon=True).start()

def load_lang_file(lang_code):
    path = os.path.join(APP_ROOT, "data", "lang", f"{lang_code}.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except:
        return {
            "log_messages": {
                "listening": "システム: 聞き取り中...", 
                "module_loaded": "システム: 記憶更新モジュールをロードしました。",
                "engine_starting": "システム: 音声エンジンを起動中...",
                "engine_fail": "エラー: エンジン起動失敗 {e}",
                "engine_path_error": "エラー: エンジンパスが見つかりません。"
            },
            "ai_prompt": {
                "role": "あなたは配信をサポートする頼もしい相棒です。", 
                "instruction": "要点をまとめ、丁寧な日本語で【{max_chars}】で回答してください。", 
                "stt_notice": "", 
                "memory_priority": ""
            },
            "system": {"you_prefix": "You: "}
        }

update_memory = None
try:
    import update_memory
except:
    try:
        from scripts import update_memory
    except:
        update_memory = None

# --- 2. 設定・履歴・コンテキスト管理 ---
def load_config_manual(root):
    # SecreAI 本体が書き出す場所 (data/config.json) を優先し、
    # 見つからなければ旧パス (config/config.json) にフォールバック
    path = os.path.join(root, "data", "config.json")
    if not os.path.exists(path):
        path = os.path.join(root, "config", "config.json")
    if config_manager:
        conf = config_manager.load_config(path)
    else:
        # フォールバック
        if not os.path.exists(path): return {}, {}, root
        with open(path, "r", encoding="utf-8") as f:
            conf = json.load(f)
            
    paths = {k: os.path.join(root, v) for k, v in conf.get("FILES", {}).items()}
    return conf, paths, root

def load_history_manual(root):
    path = os.path.join(root, "data", "chat_history.json")
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f: return json.load(f)
        except: return []
    return []

def save_history_manual(history, root):
    path = os.path.join(root, "data", "chat_history.json")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(history, f, ensure_ascii=False, indent=2)
    except: pass

def get_mid_term_context(root):
    path = os.path.join(root, "data", "current_tags.json")
    if not os.path.exists(path): return ""
    try:
        with open(path, "r", encoding="utf-8") as f:
            tags = json.load(f).get("tags", [])
        return f"\n【参考：過去の話題キーワード】\n{', '.join(tags)}\n" if tags else ""
    except: return ""

def get_feedback_context(root):
    path = os.path.join(root, "data", "feedback_memory.json")
    if not os.path.exists(path): return ""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        pos, neg = data.get("top_positive", []), data.get("top_negative", [])
        ctx = "\n### ユーザーからの評価に基づく追加指示 (重要)\n"
        if pos: ctx += f"【比較的に好評価スタイル】: {', '.join(pos)}\n"
        if neg: ctx += f"【絶対に避けるべき低評価スタイル】: {', '.join(neg)}\n"
        return ctx
    except: return ""

def search_long_term_memory(query, history=None, root=None, n_results=50, is_all_mode=False, max_limit=50):
    """Ver 1.3.2 改善版: 日時・時間帯フィルタ＆条件付き上位50件時系列多段階長期記憶検索"""
    try:
        db_path = os.path.join(root, "memory_db")
        if not os.path.exists(db_path): 
            return ""
        
        # 接続プールから取得（高速化）
        if get_chroma_collection:
            collection = get_chroma_collection(db_path)
        else:
            client_db = chromadb.PersistentClient(path=db_path)
            collection = client_db.get_collection("long_term_memory")
        
        search_query = query
        if history and len(history) >= 1:
            context_snippet = ""
            for msg in history[-2:]:
                clean_msg = re.sub(r"^(あなた|AI):\s*", "", msg)
                context_snippet += clean_msg + " "
            search_query = f"{context_snippet.strip()} {query}"
        
        # 1. 日時・時間帯フィルターの解析
        dt_filter = {"date_str": None, "short_date": None, "start_hour": None, "end_hour": None}
        if global_working_memory:
            dt_filter = global_working_memory.parse_datetime_filter(query)

        date_str = dt_filter.get("date_str")
        short_date = dt_filter.get("short_date")
        start_h = dt_filter.get("start_hour")
        end_h = dt_filter.get("end_hour")

        # ChromaDBからの取得
        fetch_limit = 500 if is_all_mode else n_results
        results = collection.query(query_texts=[search_query], n_results=fetch_limit)
        
        combined_dict = {}
        if results['documents'] and len(results['documents'][0]) > 0:
            docs = results['documents'][0]
            metas = results['metadatas'][0] if results['metadatas'] else []
            for i in range(len(docs)):
                doc_text = docs[i]
                meta = metas[i] if metas else {}
                combined_dict[doc_text] = meta

        # 名詞・キーワード検索補強
        if global_working_memory:
            keywords = global_working_memory.extract_search_keywords(query)
            for kw in keywords:
                try:
                    kw_results = collection.get(where_document={"$contains": kw}, limit=30)
                    if kw_results and kw_results.get("documents"):
                        kw_docs = kw_results["documents"]
                        kw_metas = kw_results["metadatas"] if kw_results.get("metadatas") else []
                        for j in range(len(kw_docs)):
                            d_text = kw_docs[j]
                            m_data = kw_metas[j] if j < len(kw_metas) else {}
                            if d_text not in combined_dict:
                                combined_dict[d_text] = m_data
                except Exception:
                    pass

        # 全エントリーのリスト化
        candidate_list = [{"doc": doc, "meta": meta} for doc, meta in combined_dict.items()]

        # 2. 日時・時間帯・範囲期間による硬性フィルタリング (Hard Filter)
        start_date = dt_filter.get("start_date")
        end_date = dt_filter.get("end_date")
        is_range = dt_filter.get("is_range", False)

        if is_range and start_date and end_date:
            filtered_candidates = []
            for item in candidate_list:
                m = item["meta"]
                m_date = m.get("date", "")
                m_ts = m.get("timestamp", "")
                d_text = item["doc"]
                
                match_range = False
                if m_date and start_date <= m_date <= end_date:
                    match_range = True
                elif m_ts and start_date <= m_ts[:10] <= end_date:
                    match_range = True
                elif start_date in d_text or end_date in d_text:
                    match_range = True
                    
                if match_range:
                    filtered_candidates.append(item)
            if filtered_candidates:
                candidate_list = filtered_candidates

        elif date_str or short_date:
            filtered_candidates = []
            for item in candidate_list:
                m = item["meta"]
                m_date = m.get("date", "")
                m_ts = m.get("timestamp", "")
                d_text = item["doc"]

                # 日付一致チェック
                match_date = False
                if date_str and (m_date == date_str or date_str in m_ts or date_str in d_text):
                    match_date = True
                elif short_date and (short_date in m_ts or short_date in d_text):
                    match_date = True

                if match_date:
                    # 時間帯一致チェック
                    if start_h is not None and end_h is not None and m_ts:
                        try:
                            time_part = m_ts.split(" ")[1] if " " in m_ts else ""
                            hour_val = int(time_part.split(":")[0]) if time_part else -1
                            if start_h <= hour_val <= end_h:
                                filtered_candidates.append(item)
                        except:
                            filtered_candidates.append(item)
                    else:
                        filtered_candidates.append(item)

            if filtered_candidates:
                candidate_list = filtered_candidates

        # 動的まとめモードの場合の絞り込みと時系列ソート
        if is_all_mode:
            # 50件以下の場合は絞り込まず全件そのまま採用
            if len(candidate_list) <= max_limit:
                target_list = candidate_list
            else:
                # 50件を超える場合のみハイブリッド・スコアリング
                keywords = global_working_memory.extract_search_keywords(query) if global_working_memory else []
                scored_list = []
                for idx, item in enumerate(candidate_list):
                    doc_text = item["doc"]
                    
                    # 単語一致スコア
                    kw_score = sum(10 for kw in keywords if kw in doc_text)
                    # 類似度順位スコア
                    order_score = max(0, 50 - idx)
                    
                    total_score = kw_score + order_score
                    scored_list.append((total_score, item))
                
                scored_list.sort(key=lambda x: x[0], reverse=True)
                target_list = [x[1] for x in scored_list[:max_limit]]

            # 時系列昇順（古い順 -> 新しい順）に並べて物語・経緯を美しく保持
            target_list.sort(key=lambda x: x["meta"].get("unix") or 0)

            context = "\n【抽出された過去の記憶・会話ログ】:\n"
            for item in target_list:
                date_val = item["meta"].get("timestamp") or "日時不明"
                context += f"・[{date_val}] {item['doc']}\n"
            return context

        if global_working_memory:
            return global_working_memory.filter_and_format_memory(candidate_list, query)
        else:
            context = "\n【過去の記憶からの関連情報】:\n"
            for item in candidate_list[:5]:
                date_val = item["meta"].get("timestamp") or "日時不明"
                context += f"・[{date_val}] {item['doc']}\n"
            return context

    except Exception as e:
        send_log_to_hub(f"Memory Search Error: {e}", is_error=True)
    return ""

# --- 3. 検索・深掘り実行関数 ---
def increment_tavily_count(root):
    """Tavilyの検索回数をインクリメントする。月が変わっていたらリセットする。"""
    conf_path = os.path.join(root, "data", "config.json")
    if not os.path.exists(conf_path):
        conf_path = os.path.join(root, "config", "config.json")
    with file_lock:
        try:
            if config_manager:
                current_conf = config_manager.load_config(conf_path)
            else:
                with open(conf_path, "r", encoding="utf-8") as f:
                    current_conf = json.load(f)
            
            now = datetime.now() 
            now_month = now.strftime("%Y-%m")
            saved_month = current_conf.get("TAVILY_MONTH", "")
            count = current_conf.get("TAVILY_COUNT", 0)

            if saved_month != now_month:
                count = 1
                current_conf["TAVILY_MONTH"] = now_month
            else:
                count += 1
            
            current_conf["TAVILY_COUNT"] = count
            
            if config_manager:
                config_manager.save_config(conf_path, current_conf)
            else:
                with open(conf_path, "w", encoding="utf-8") as f:
                    json.dump(current_conf, f, indent=4, ensure_ascii=False)
            return count
        except Exception as e:
            send_log_to_hub(f"Count Increment Error: {e}", is_error=True)
            return 0

def increment_grounding_count(root):
    """Groundingの検索回数をインクリメントする。月が変わっていたらリセットする。"""
    conf_path = os.path.join(root, "data", "config.json")
    if not os.path.exists(conf_path):
        conf_path = os.path.join(root, "config", "config.json")
    with file_lock:
        try:
            if config_manager:
                current_conf = config_manager.load_config(conf_path)
            else:
                with open(conf_path, "r", encoding="utf-8") as f:
                    current_conf = json.load(f)
            
            now = datetime.now() 
            now_month = now.strftime("%Y-%m")
            saved_month = current_conf.get("GROUNDING_MONTH", "")
            count = current_conf.get("GROUNDING_COUNT", 0)

            if saved_month != now_month:
                count = 1
                current_conf["GROUNDING_MONTH"] = now_month
            else:
                count += 1
            
            current_conf["GROUNDING_COUNT"] = count
            
            if config_manager:
                config_manager.save_config(conf_path, current_conf)
            else:
                with open(conf_path, "w", encoding="utf-8") as f:
                    json.dump(current_conf, f, indent=4, ensure_ascii=False)
            return count
        except Exception as e:
            send_log_to_hub(f"Grounding Count Increment Error: {e}", is_error=True)
            return 0

def call_summary_llm(config, prompt):
    """
    設定されたプロバイダー (Gemini, OpenAI, Local) に応じて動的記憶要約を生成する統合ヘルパー
    """
    provider = (config.get("DB_PROVIDER") or config.get("AI_PROVIDER") or "local").lower()
    
    # 1. Gemini プロバイダー
    if provider == "gemini" and gemini_client:
        try:
            raw_model = config.get("DB_MODEL_ID") or config.get("MODEL_ID") or "gemini-2.5-flash"
            model_name = raw_model.split("（")[0].strip()
            response = gemini_client.models.generate_content(
                model=model_name,
                contents=prompt
            )
            if response and response.text:
                return response.text.strip()
        except Exception as ge:
            send_log_to_hub(f"Gemini Dynamic Summary Error: {ge}", is_error=True)
            
    # 2. OpenAI プロバイダー
    if provider == "openai" and openai_client:
        try:
            model_name = config.get("DB_MODEL_ID") or config.get("MODEL_ID_GPT") or "gpt-4o-mini"
            res = openai_client.chat.completions.create(
                model=model_name,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.3
            )
            if res and res.choices:
                return res.choices[0].message.content.strip()
        except Exception as oe:
            send_log_to_hub(f"OpenAI Dynamic Summary Error: {oe}", is_error=True)
            
    # 3. Local (Ollama / LM Studio) またはフォールバック
    return call_local_llm_chat(config, [{'role': 'user', 'content': prompt}])


def should_execute_search(user_query, search_query, config, log_m, ai_p=None):
    """検索が本当に必要かAI（軽量モデル）で事前判定する"""
    try:
        if not ai_p:
            lang_data = load_lang_file(config.get("LANGUAGE", "ja"))
            ai_p = lang_data.get("ai_prompt", {}) if isinstance(lang_data, dict) else {}

        default_gatekeeper_prompt = (
            "あなたは検索のゲートキーパーです。ユーザーの質問に答えるために、インターネットでのリアルタイム検索が【絶対に】必要かどうかを判定し、最適な検索クエリを生成してください。\n\n"
            "以下の場合は 'False' と判定してください：\n"
            "- 既にAIが知っている一般的な事実（例：歴史、数学、プログラムの書き方）\n"
            "- 日常会話や挨拶、単なるおしゃべり\n"
            "- 直前の会話の流れから、検索しなくても推論できる場合\n"
            "- AIが提案した検索クエリが明らかに【ユーザーの質問】と無関係な場合\n\n"
            "以下の場合は 'True' と判定してください：\n"
            "- 最新のニュース、天気、株価、発売日、イベント日程などのリアルタイム情報\n"
            "- AIの知識カットオフ以降の出来事や最新アップデート\n"
            "- 具体的な事実確認が必要な専門的・最新の内容\n\n"
            "【検索クエリ最適化のルール】\n"
            "1. 検索エンジンで最もヒットしやすいよう、余計な助詞・会話文を省き、核心となる簡潔な検索キーワード（2〜4単語程度）にすること。\n"
            "2. 大幅な言い換えや抽象化は禁止。\n\n"
            "回答は必ず以下のJSON形式のみで返してください：\n"
            "{{\"necessary\": boolean, \"optimized_query\": \"検索キーワード\", \"reason\": \"理由\"}}\n\n"
            "【ユーザーの質問】: {user_query}\n"
            "【AI提案クエリ】: {search_query}"
        )

        prompt_template = ai_p.get("gatekeeper_prompt", default_gatekeeper_prompt)
        prompt = prompt_template.format(user_query=user_query, search_query=search_query)

        content = call_local_llm_chat(config, [{'role': 'user', 'content': prompt}], json_mode=True)
        content_str = content.strip()
        try:
            res_data = json.loads(content_str)
        except json.JSONDecodeError:
            cleaned = content_str
            if "```json" in cleaned:
                cleaned = cleaned.split("```json")[1].split("```")[0].strip()
            elif "```" in cleaned:
                cleaned = cleaned.split("```")[1].split("```")[0].strip()
            
            start_idx = cleaned.find('{')
            end_idx = cleaned.rfind('}')
            if start_idx != -1 and end_idx != -1:
                cleaned = cleaned[start_idx:end_idx + 1]
            res_data = json.loads(cleaned)
        return res_data
    except Exception as e:
        provider = config.get("LOCAL_LLM_PROVIDER", "ollama")
        provider_name = "Ollama" if provider == "ollama" else "LM Studio"
        err_str = str(e).lower()
        if "connection" in err_str or "refused" in err_str:
            send_log_to_hub(f"Gatekeeper Warning: ローカルLLM接続失敗。検索にフォールバックします。", is_error=True)
            return {"necessary": True, "optimized_query": search_query, "reason": "Local LLM not running"}

        send_log_to_hub(f"Gatekeeper Error: {e}", is_error=True)
        print(f"[DEBUG should_execute_search Exception Details]: {repr(e)}")
        return {"necessary": True, "optimized_query": search_query, "reason": f"Gatekeeper failed: {e}"}

def execute_background_search(user_query, search_query, config, root, session_data, ai_response=""):
    global gemini_client
    summary = None
    try:
        lang_data = load_lang_file(config.get("LANGUAGE", "ja"))
        log_m = lang_data.get("log_messages", {})
        ai_p = lang_data.get("ai_prompt", {})
        raw_max_chars = config.get("MAX_CHARS", 700)
        m_chars = re.search(r'\d+', str(raw_max_chars))
        max_chars = int(m_chars.group()) if m_chars else 700

        # --- ゲートキーパー判定 ---
        send_log_to_hub(log_m.get("gatekeeper_analyzing", "システム: ゲートキーパーが検索の必要性を判定中..."))
        gatekeeper_res = should_execute_search(user_query, search_query, config, log_m, ai_p=ai_p)
        if not gatekeeper_res.get("necessary", True):
            msg = log_m.get("gatekeeper_skip", "System: Search skipped by Gatekeeper (Reason: {reason})").format(reason=gatekeeper_res.get('reason', 'N/A'))
            send_log_to_hub(msg)
            return
        
        optimized_query = gatekeeper_res.get("optimized_query", search_query)
        if optimized_query != search_query:
            msg = log_m.get("query_optimized", "System: Optimized search query: {original} -> {optimized}").format(original=search_query, optimized=optimized_query)
            send_log_to_hub(msg)
            search_query = optimized_query
        else:
            msg = log_m.get("gatekeeper_approve", "システム: ゲートキーパーが検索を承認しました。")
            send_log_to_hub(msg)
        
        # 検索プロバイダーの判定
        search_provider = config.get("SEARCH_PROVIDER", "tavily").lower()

        api_key_tavily = config.get("TAVILY_API_KEY")
        summary_model = config.get("MODEL_ID_SUMMARY", "gemma2:9b")
        timeout = config.get("TIMEOUT_WEB_SEARCH", 30)
        now = datetime.now()

        # === キャッシュチェック === (統合モードもクエリベースでキャッシュ可能とする)
        cache_dir = os.path.join(root, "data", "search_cache")
        os.makedirs(cache_dir, exist_ok=True)
        cache_key = hashlib.md5(f"{search_provider}:{search_query}".encode()).hexdigest()
        cache_file = os.path.join(cache_dir, f"{cache_key}.json")
        cache_ttl_hours = config.get("TAVILY_CACHE_TTL_HOURS", 6)
        
        if os.path.exists(cache_file):
            cache_age = time.time() - os.path.getmtime(cache_file)
            if cache_age < cache_ttl_hours * 3600:
                try:
                    with open(cache_file, 'r', encoding='utf-8') as f:
                        cached_data = json.load(f)
                        summary = cached_data['summary']
                        send_log_to_hub(log_m.get("search_cache_hit", "[Search Cache Hit] Reusing previous results."))
                        
                        session_id, session_getter, overlay_queue = session_data[0], session_data[1], session_data[2]
                        if session_id and session_getter and session_getter() != session_id: return

                        # 通常返答の音声再生およびスレッド処理(speaker_lock)が完全に完了するまで待機
                        while (pygame.mixer.get_init() and pygame.mixer.music.get_busy()) or speaker_lock.locked():
                            if session_id and session_getter and session_getter() != session_id: return
                            time.sleep(0.1)
                        
                        # 0.5秒の安全マージン（ウェイトタイム）を確保
                        time.sleep(0.5)
                        if session_id and session_getter and session_getter() != session_id: return
                        
                        prefix = ai_p.get("search_appendix_prefix", "Here is some additional information.")
                        speak_and_show(f"{prefix} {summary}", None, config, root, session_data, show_window=True, skip_idle=False)
                        return
                except Exception as cache_err:
                    send_log_to_hub(f"Cache Load Error: {cache_err}", is_error=True)

        # 検索実行用ヘルパー
        def _call_grounding():
            increment_grounding_count(root)
            g_model = "gemini-2.5-flash-lite"
            config_g = {'tools': [{'google_search': {}}]}
            prompt_g = f"「{search_query}」について最新情報を調査してください。網羅的で正確な事実関係を報告してください。"
            response = gemini_client.models.generate_content(model=g_model, contents=prompt_g, config=config_g)
            return response.text

        def _call_tavily():
            from tavily import TavilyClient
            increment_tavily_count(root)
            tavily = TavilyClient(api_key=api_key_tavily)
            res = tavily.search(query=f"{search_query} info as of {now.strftime('%Y-%m-%d')}", search_depth="advanced", max_results=3)
            return "\n---\n".join([f"Source: {r['url']}\nContent: {r['content']}" for r in res['results']])

        # --- 検索実行 ---
        send_log_to_hub(log_m.get("search_searching", "Web search in progress...").format(timeout=timeout))
        
        res_grounding = None
        res_tavily = None

        if search_provider == "integrated":
            send_log_to_hub("システム: 統合検索モード (Google Grounding + Tavily) を実行中...")
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
                # pass search_query or use closure
                future_g = executor.submit(run_with_timeout, _call_grounding, timeout)
                future_t = executor.submit(run_with_timeout, _call_tavily, timeout)
                res_grounding = future_g.result()
                res_tavily = future_t.result()
        elif search_provider == "grounding":
            res_grounding = run_with_timeout(_call_grounding, timeout)
        elif search_provider == "grounding_3_1":
            # gemini-3.1-flash-lite-preview のgrounding（思考レベル最小）
            def _call_grounding_3_1():
                increment_grounding_count(root)
                g_model = "gemini-3.1-flash-lite-preview"
                config_g = {
                    'tools': [{'google_search': {}}],
                    'thinking_config': {'thinking_level': "MINIMAL"}  # 最小
                }
                prompt_g = f"「{search_query}」について最新情報を調査してください。網羅的で正確な事実関係を報告してください。"
                response = gemini_client.models.generate_content(model=g_model, contents=prompt_g, config=config_g)
                return response.text
            res_grounding = run_with_timeout(_call_grounding_3_1, timeout)
        else:  # tavily
            res_tavily = run_with_timeout(_call_tavily, timeout)

        # セッション中断チェック
        session_id, session_getter = session_data[0], session_data[1]
        if session_id and session_getter and session_getter() != session_id: return

        # --- 要約・統合 ---
        if search_provider == "integrated":
            if not res_grounding and not res_tavily:
                send_log_to_hub("エラー: 統合検索のすべてがタイムアウトまたは失敗しました。", is_error=True)
                return
            
            ctx = f"《Gemini Grounding (Main Fact Source)》:\n{res_grounding or 'N/A'}\n\n》Tavily Search (Supplementary Source)》:\n{res_tavily or 'N/A'}"
            role = ai_p.get("search_integrated_summary", "統合要約プロンプト").format(max_chars=max_chars)
        elif search_provider in ("grounding", "grounding_3_1"):
            if not res_grounding:
                label = "gemini-3.1-flash-lite-preview Grounding" if search_provider == "grounding_3_1" else "Gemini Grounding"
                send_log_to_hub(f"エラー: {label} がタイムアウトしました。", is_error=True)
                return
            ctx = res_grounding
            role_tmpl = ai_p.get("search_single_summary", ai_p.get("search_grounding_summary", "要約プロンプト"))
            role = role_tmpl.format(max_chars=max_chars)
        else:  # tavily
            if not res_tavily:
                send_log_to_hub("エラー: Tavily検索がタイムアウトしました。", is_error=True)
                return
            ctx = res_tavily
            role_tmpl = ai_p.get("search_single_summary", ai_p.get("search_tavily_summary", "要約プロンプト"))
            role = role_tmpl.format(max_chars=max_chars)

        user_content_str = (
            f"{role}\n\n"
            f"【ユーザーへの初期回答】: {ai_response or 'なし'}\n"
            f"【検索キーワード】: {search_query}\n"
            f"【検索結果ソース】:\n{ctx}"
        )

        summary = call_local_llm_chat(
            config,
            [{'role': 'user', 'content': user_content_str}]
        )

        if summary:
            # キャッシュ保存
            try:
                with open(cache_file, 'w', encoding='utf-8') as f:
                    json.dump({'query': search_query, 'summary': summary, 'timestamp': time.time()}, f, ensure_ascii=False, indent=2)
            except: pass
            
            submit_background_task(save_search_to_db, summary, search_query, config, root)
            
            # 通常返答の音声再生およびスレッド処理(speaker_lock)が完全に完了するまで待機
            while (pygame.mixer.get_init() and pygame.mixer.music.get_busy()) or speaker_lock.locked():
                if session_id and session_getter and session_getter() != session_id: return
                time.sleep(0.1)
            
            # 0.5秒の安全マージン（ウェイトタイム）を確保
            time.sleep(0.5)
            if session_id and session_getter and session_getter() != session_id: return
            
            prefix = ai_p.get("search_appendix_prefix", "Here is some additional information.")
            speak_and_show(f"{prefix} {summary}", None, config, root, session_data, show_window=True, skip_idle=False)

            
    except Exception as e:
        lang_data = load_lang_file(config.get("LANGUAGE", "ja"))
        log_m = lang_data.get("log_messages", {})
        msg = log_m.get("background_search_error", "Background search error: {e}").format(e=e)
        send_log_to_hub(msg, is_error=True)

def save_search_to_db(full_summary, query, config, root):
    """検索結果をさらに短く要約して直接ChromaDBへ保存する（改善版: 接続プール使用）"""
    try:
        import chromadb
        
        lang_data = load_lang_file(config.get("LANGUAGE", "ja"))
        log_m = lang_data.get("log_messages", {})
        ai_p = lang_data.get("ai_prompt", {})
        
        role = ai_p.get("search_save_db_role", "以下の検索結果を、将来参照する知識として【200文字以内】で極限まで簡潔にまとめてください。").format(max_chars=200)
        save_prompt = f"{role}\n内容: {full_summary}"
        
        short_summary = call_local_llm_chat(
            config,
            [{'role': 'user', 'content': save_prompt}]
        )[:200].strip()

        # ChromaDBへ接続（改善: プール使用）
        db_path = os.path.join(root, "memory_db")
        if get_chroma_collection:
            collection = get_chroma_collection(db_path)
        else:
            # フォールバック: 従来の方法
            client_db = chromadb.PersistentClient(path=db_path)
            collection = client_db.get_or_create_collection(name="long_term_memory")
        
        now = datetime.now()
        timestamp_str = now.strftime("%Y-%m-%d %H:%M")
        unix_time = time.time()
        
        # 指定のタグと日時を付与
        db_content = f"【ネット情報】({timestamp_str}) 検索: {query} / 内容: {short_summary}"
        
        collection.add(
            documents=[db_content],
            metadatas=[{
                "timestamp": timestamp_str, 
                "unix": unix_time,
                "source": "web_search",
                "tag": "ネット情報"
            }],
            ids=[f"web_{int(unix_time)}"]
        )
        
        # ワーキングメモリの「ネット検索スロット」を更新（直後会話の優先コンテキスト化）
        if global_working_memory:
            global_working_memory.update_web_search_slot(query, short_summary)

        send_log_to_hub(log_m.get("search_recorded", "システム: 検索情報を「ネット情報」としてDBに記録しました。"))

    except Exception as e:
        if 'log_m' not in locals():
            try:
                lang_data = load_lang_file(config.get("LANGUAGE", "ja"))
                log_m = lang_data.get("log_messages", {})
            except:
                log_m = {}
        msg = log_m.get("internal_db_save_error", "内部DB保存エラー: {e}").format(e=e)
        send_log_to_hub(msg, is_error=True)

# --- 4. AIコア機能 ---
gemini_client = None
openai_client = None

def init_ai(config):
    global gemini_client, openai_client
    lang_data = load_lang_file(config.get("LANGUAGE", "ja"))
    log_m = lang_data.get("log_messages", {})
    
    if config.get("GEMINI_API_KEY"):
        try:
            import google.genai as genai
            gemini_client = genai.Client(api_key=config["GEMINI_API_KEY"])
        except Exception as e:
            msg = log_m.get("ai_init_error", "{provider} initialization error: {e}").format(provider="Gemini", e=e)
            send_log_to_hub(msg, is_error=True, error_code="api_key_invalid")
    if config.get("OPENAI_API_KEY"):
        try:
            from openai import OpenAI
            openai_client = OpenAI(api_key=config["OPENAI_API_KEY"])
        except Exception as e:
            msg = log_m.get("ai_init_error", "{provider} initialization error: {e}").format(provider="OpenAI", e=e)
            send_log_to_hub(msg, is_error=True)

# APIキャッシュのグローバル変数とインスタンス取得
_api_cache_instance = None

def get_api_cache(config):
    """APIキャッシュインスタンスを取得（シングルトン）"""
    global _api_cache_instance
    if _api_cache_instance is None and APICache is not None:
        cache_dir = os.path.join(APP_ROOT, "data", "api_cache")
        ttl_hours = config.get("API_CACHE_TTL_HOURS", 24)
        _api_cache_instance = APICache(cache_dir, ttl_hours=ttl_hours)
    return _api_cache_instance

def call_local_llm_chat(config, messages, json_mode=False, timeout=60):
    """プロバイダー設定に応じてOllamaまたはLM StudioのAPIを呼び分けてチャット応答を返すヘルパー (タイムアウト: 60秒)"""
    prov = config.get("LOCAL_LLM_PROVIDER", "ollama").lower()
    model = config.get("MODEL_ID_SUMMARY", "gemma2:9b")

    if prov == "lmstudio":
        url = config.get("LMSTUDIO_URL", "http://localhost:1234/v1").rstrip("/")
        url = url.replace("localhost", "127.0.0.1")
        if not url.endswith("/v1"):
            url = url + "/v1"
        api_url = url + "/chat/completions"

        # LM Studio でロード中の最新モデル ID を自動取得（未ロードなら自動ロード）
        try:
            from lmstudio_helper import ensure_lmstudio_model_loaded
        except ImportError:
            from scripts.lmstudio_helper import ensure_lmstudio_model_loaded
        active_model = ensure_lmstudio_model_loaded(url, model, log_fn=send_log_to_hub)

        payload = {
            "model": active_model,
            "messages": messages,
            "temperature": 0.3,
        }

        try:
            resp = requests.post(api_url, json=payload, timeout=timeout)
            resp.raise_for_status()
            return resp.json()["choices"][0]["message"]["content"]
        except Exception as e:
            send_log_to_hub(f"LM Studio Error: {e}", is_error=True)
            raise e
    else:
        # Ollama REST API (/api/chat)
        url = config.get("OLLAMA_URL", "http://localhost:11434").rstrip("/")
        url = url.replace("localhost", "127.0.0.1")
        url = url.split("/v1")[0].rstrip("/")
        payload = {
            "model": model,
            "messages": messages,
            "stream": False,
        }
        if json_mode:
            payload["format"] = "json"
        try:
            resp = requests.post(f"{url}/api/chat", json=payload, timeout=timeout)
            resp.raise_for_status()
            return resp.json()["message"]["content"]
        except Exception as e:
            if json_mode:
                try:
                    payload.pop("format", None)
                    resp = requests.post(f"{url}/api/chat", json=payload, timeout=timeout)
                    resp.raise_for_status()
                    return resp.json()["message"]["content"]
                except Exception as retry_err:
                    raise retry_err
            raise e

def chat_with_ai(prompt, image=None, config=None, root=None, lang_data=None, dict_context=None):
    global gemini_client, openai_client
    history = load_history_manual(root)
    raw_max_chars = config.get("MAX_CHARS", 700)
    m_chars = re.search(r'\d+', str(raw_max_chars))
    max_chars = int(m_chars.group()) if m_chars else 700
    # まとめ・要約要求の動的判定 (Ver 1.3.2 全10言語対応 ＋ メインAI直通モード)
    lang_pattern = lang_data.get("summary_intent_pattern") if isinstance(lang_data, dict) else None
    log_m = lang_data.get("log_messages", {}) if isinstance(lang_data, dict) else {}
    is_summary_enabled = config.get("DYNAMIC_SUMMARY_ENABLED", True)
    
    if is_summary_enabled and global_working_memory and global_working_memory.is_summary_request(prompt, custom_pattern=lang_pattern):
        msg_detect = log_m.get("dynamic_summary_detect", "システム: 「まとめ・要約」要求を検知。記憶ログを直接抽出してメインAIへ伝達中...")
        send_log_to_hub(msg_detect)
        # 時系列昇順ソート済みの最大50件のログを抽出して直接メインAIへ引き渡し
        long_term_ctx = search_long_term_memory(prompt, history, root, is_all_mode=True, max_limit=50)
    else:
        long_term_ctx = search_long_term_memory(prompt, history, root)

    # 会話ターン経過によるネット検索スロットTTLの減少
    if global_working_memory:
        global_working_memory.decrement_ttl()

    # 辞書コンテキスト（会話中に出現した用語・カードの知識注入）
    dict_ctx_str = f"\n{dict_context}\n" if dict_context else ""

    today_ctx_str = f"\n【現在の状況】: {config.get('TODAY_CONTEXT', '')}\n" if config.get('TODAY_CONTEXT') else ""
    feedback_ctx = get_feedback_context(root)
    mid_term_ctx = get_mid_term_context(root)
    p = lang_data["ai_prompt"]
    current_time_str = datetime.now().strftime("%Y年%m月%d日")
    
    system_instr = (
        f"{p['role']}\n"
        f"{p['instruction'].format(max_chars=max_chars)}\n"
        f"{p['stt_notice']}\n"
        f"{p['memory_priority']}\n"
        f"{today_ctx_str}{dict_ctx_str}{long_term_ctx}{feedback_ctx}{mid_term_ctx}"
        f"\n【前提条件に日時情報がなければ：】今日は {current_time_str} です。"
    )

# 検索スイッチがオンの時、辞書の search_logic を使用
    provider = config.get("AI_PROVIDER", "gemini").lower()
    if config.get("search_switch") is True and provider == "gemini":
        logic = p.get("search_logic", "")
        if logic:
            system_instr += logic
            # ログを追加
            send_log_to_hub("システム: 検索ロジックをシステム命令に統合しました。")
        else:
            send_log_to_hub("警告: search_switchはONですが、ja.json内にsearch_logicが見つかりません。", is_error=True)

    # 画面・画像（Vision）解析時の固有名詞自己学習プロンプト (10言語対応・短縮厳格版)
    if image:
        cur_lang = config.get("LANGUAGE", "ja") if config else "ja"
        system_instr += get_learn_alias_prompt(cur_lang)

    answer_text = ""
    image_bytes = None
    image_path_for_cache = None
    
    # APIキャッシュのチェック（コスト削減・高速化）
    cache_enabled = config.get("API_CACHE_ENABLED", True)
    api_cache = get_api_cache(config) if cache_enabled and APICache else None
    model_id = config.get("MODEL_ID", "gemini-2.5-flash")
    
    # 画像処理
    if image:
        if image.mode != "RGB":
            image = image.convert("RGB")
        buffered = BytesIO()
        image.save(buffered, format="JPEG", quality=95, optimize=True)
        image_bytes = buffered.getvalue()
        
        # キャッシュ用に画像を一時保存
        if api_cache:
            image_path_for_cache = os.path.join(root, "data", "temp_query_image.png")
            os.makedirs(os.path.dirname(image_path_for_cache), exist_ok=True)
            image.save(image_path_for_cache)
    
    lang_data = lang_data if lang_data else load_lang_file(config.get("LANGUAGE", "ja"))
    log_m = lang_data.get("log_messages", {})
    
    # キャッシュからの取得を試行
    if api_cache:
        cached_response = api_cache.get(prompt, image_path_for_cache, provider, model_id)
        if cached_response:
            send_log_to_hub(log_m.get("api_cache_hit", "[Cache Hit] Reusing previous response to save costs."))
            # 履歴に追加
            user_pref = lang_data["system"].get("you_prefix", "You: ")
            history.append(f"{user_pref}{prompt}")
            history.append(f"AI: {cached_response}")
            save_history_manual(history, root)
            return cached_response

    try:
        if provider == "local":
            provider_local = config.get("LOCAL_LLM_PROVIDER", "ollama").lower()
            if provider_local == "lmstudio":
                url = config.get("LMSTUDIO_URL", "http://localhost:1234/v1")
                payload = {
                    "model": "",
                    "messages": [],
                    "temperature": 0.7,
                    "max_tokens": 400,
                    "stop": ["\n\n", "###"]
                }
            else:
                url = config.get("OLLAMA_URL", "http://localhost:11434/v1")
                payload = {
                    "model": "",
                    "messages": [],
                    "options": {
                        "num_ctx": 4096, "temperature": 0.7, "repeat_penalty": 1.2, 
                        "num_predict": 400, "stop": ["\n\n", "###"]
                    }
                }
            model_id = config.get("MODEL_ID_LOCAL", "llama3.2-vision:11b")
            messages = [{"role": "system", "content": system_instr}]
            for h in history[-10:]:
                h_role = "assistant" if h.startswith("AI:") else "user"
                content = h.replace("AI:", "").replace("You: ", "").replace("あなた: ", "").strip()
                messages.append({"role": h_role, "content": content})
            user_content = [{"type": "text", "text": prompt}]
            if image_bytes:
                base64_image = base64.b64encode(image_bytes).decode('utf-8')
                user_content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{base64_image}"}})
            messages.append({"role": "user", "content": user_content})  # 常に "user" で追加
            
            # ペイロード内のモデルIDとメッセージを最新に上書きして送信
            if provider_local == "lmstudio":
                try:
                    from lmstudio_helper import ensure_lmstudio_model_loaded
                except ImportError:
                    from scripts.lmstudio_helper import ensure_lmstudio_model_loaded
                model_id = ensure_lmstudio_model_loaded(url, model_id, log_fn=send_log_to_hub)
            payload["model"] = model_id
            payload["messages"] = messages
            
            res = requests.post(
                f"{url.rstrip('/')}/chat/completions",
                json=payload,
                timeout=(10, 600)
            )
            res.raise_for_status()
            answer_text = res.json()['choices'][0]['message']['content']

        elif provider == "openai":
            if not openai_client:
                msg = log_m.get("ai_init_error", "{provider} initialization error: {e}").format(provider="OpenAI", e="APIキーが未設定またはクライアント初期化失敗")
                send_log_to_hub(msg, is_error=True, error_code="api_key_invalid")
                return "エラー: OpenAIクライアントが初期化されていません。APIキーを確認してください。"
            model_id = config.get("MODEL_ID_GPT", "gpt-5")
            messages = [{"role": "system", "content": system_instr}]
            for h in history[-10:]:
                h_role = "assistant" if h.startswith("AI:") else "user"
                content = h.replace("AI:", "").replace("You: ", "").replace("あなた: ", "").strip()
                messages.append({"role": h_role, "content": content})
            user_content = [{"type": "text", "text": prompt}]
            if image_bytes:
                base64_image = base64.b64encode(image_bytes).decode('utf-8')
                user_content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{base64_image}"}})
            messages.append({"role": "user", "content": user_content})
            from config_manager import parse_model_name
            actual_model_id, level = parse_model_name(model_id)
            
            openai_kwargs = {
                "model": actual_model_id,
                "messages": messages
            }
            if actual_model_id in ("o1", "o3-mini") and level:
                openai_kwargs["reasoning_effort"] = level
                send_log_to_hub(f"システム: OpenAI 思考モデルを reasoning_effort={level} で呼び出し...")
                
            res = openai_client.chat.completions.create(**openai_kwargs)
            answer_text = res.choices[0].message.content

        elif provider == "gemini":
            if not gemini_client:
                msg = log_m.get("ai_init_error", "{provider} initialization error: {e}").format(provider="Gemini", e="APIキーが未設定またはクライアント初期化失敗")
                send_log_to_hub(msg, is_error=True, error_code="api_key_invalid")
                return "エラー: GeminiクライアントがNullです。APIキーを設定画面で確認してください。"
            model_id = config.get("MODEL_ID", "gemini-3.5-flash")
            from config_manager import parse_model_name
            actual_model_id, level = parse_model_name(model_id)

            gemini_history = []
            for h in history[-10:]:
                role = "model" if h.startswith("AI:") else "user"
                content = h.replace("AI:", "").replace("You: ", "").replace("あなた: ", "").strip()
                gemini_history.append({"role": role, "parts": [{"text": content}]})

            # --- 思考レベル設定 (gemini-3.1-flash-lite / gemini-3.5-flash など) ---
            if level is None:
                thinking_budget = config.get("THINKING_BUDGET", "medium").lower()
                level = thinking_budget
            
            is_thinking_supported = (
                actual_model_id in ("gemini-3.1-flash-lite", "gemini-3.5-flash", "gemini-3.1-flash-lite-preview")
            )
            
            if is_thinking_supported and level:
                if actual_model_id == "gemini-3.5-flash":
                    if level not in ("medium", "high"):
                        level = "medium"
                
                gemini_config_obj = {
                    "system_instruction": system_instr,
                    "thinking_config": {"thinking_level": level.upper()}
                }
                send_log_to_hub(f"システム: 思考レベル {level.upper()} で呼び出し...")
            else:
                gemini_config_obj = {"system_instruction": system_instr}

            chat = gemini_client.chats.create(model=actual_model_id, config=gemini_config_obj, history=gemini_history)
            
            # --- Type Guard: Ensure prompt is string ---
            safe_prompt = str(prompt) if not isinstance(prompt, str) else prompt
            parts = [safe_prompt]
            if image_bytes:
                parts.append(Image.open(BytesIO(image_bytes)))
            
            # タイムアウト設定を取得
            timeout = config.get("TIMEOUT_AI_RESPONSE", 60)
            
            # タイムアウト付きでAPI呼び出し
            def _call_gemini_api():
                return chat.send_message(parts)
            
            thinking_msg = log_m.get("ai_thinking", "Getting AI response... (Timeout: {timeout}s)").format(timeout=timeout)
            send_log_to_hub(thinking_msg)
            res = run_with_timeout(_call_gemini_api, timeout)
            
            if res is None:
                # タイムアウト発生
                error_msg = log_m.get("timeout_ai_response", "AI response timeout ({timeout} seconds)").format(timeout=timeout)
                send_log_to_hub(error_msg, is_error=True)
                return "申し訳ありません。AI応答の取得に時間がかかりすぎたため、処理を中断しました。もう一度お試しください。"
            
            answer_text = res.text

        if answer_text:
            # AIの返答からハッシュ記号（#、＃）を除去（読み上げや表示のバグ防止）
            answer_text = answer_text.replace('#', '').replace('＃', '')

            # キャッシュに保存（次回の高速化・コスト削減）
            if api_cache:
                try:
                    api_cache.set(prompt, answer_text, image_path_for_cache, provider, model_id)
                except Exception as cache_err:
                    pass
            
            # 履歴の保存を一元化（重複を防ぐ）
            user_pref = lang_data.get("system", {}).get("you_prefix", "You: ")
            ai_pref = lang_data.get("system", {}).get("ai_prefix", "AI: ")
            
            history.append(f"{user_pref}{prompt}")
            history.append(f"{ai_pref}{answer_text}")
            save_history_manual(history, root)
            return answer_text

    except Exception as e:
        msg = log_m.get("chat_error", "Chat error ({provider}): {e}").format(provider=provider, e=e)
        send_log_to_hub(msg, is_error=True)
        return f"AI Error: The conversation stops."

# --- 字幕システムへの送信処理 (ローカル連携用) ---
def _run_subtitle_task(text: str, config: dict, session_data: tuple = None):
    try:
        speed = float(config.get("VOICE_SPEED", 1.2))
    except:
        speed = 1.2
        
    session_id, session_getter, _ = session_data[:3] if session_data else (None, None, None)
    asyncio.run(send_to_subtitle_display(text, speed=speed, session_id=session_id, session_getter=session_getter))

async def send_to_subtitle_display(text: str, speed: float, ws_url: str = "ws://localhost:8765", session_id=None, session_getter=None):
    if not text or not text.strip():
        return
    try:
        # Pingによる一方的な切断を防ぐために ping_interval を None に設定
        async with websockets.connect(ws_url, ping_interval=None) as ws:
            # 「。」「！」「？」や改行の後で分割し、それぞれを一文とする
            # ただし、分割後の要素が空でなければリストに加える
            sentences = [s.strip() for s in re.split(r'(?<=[。\n！？])', text) if s.strip()]
            
            for s in sentences:
                # 送信前にもセッションチェック
                if session_id and session_getter and session_getter() != session_id:
                    return # おしゃべり停止時、残りの処理は中断し即座に終了する
                    
                payload = {"type": "translate_request", "text": s}
                await ws.send(json.dumps(payload))
                
                # 音声読み上げ待ち時間の計算（文字数と設定速度ベース）
                # 1文字あたり約0.15秒をベースとし、速度倍率で割る
                base_time_per_char = 0.15
                wait_time = (len(s) * base_time_per_char) / speed
                
                # 適度なウェイト幅を設定（最小0.5秒、最大8秒）
                wait_time = max(0.5, min(wait_time, 8.0))
                
                # 長いウェイト中でも即座に「おしゃべり停止」を検知できるよう細切れに待機を行う
                check_interval = 0.1
                slept = 0.0
                while slept < wait_time:
                    if session_id and session_getter and session_getter() != session_id:
                        return # 待機中におしゃべり停止が押されたら即切断
                    await asyncio.sleep(check_interval)
                    slept += check_interval
                
    except ConnectionRefusedError:
        pass # 起動していない場合は無視する
    except websockets.exceptions.ConnectionClosed:
        pass # 相手側からの無通信による切断、または終了時のクローズフレーム欠如エラーは無視する
    except Exception as e:
        # ここで発生するエラーを補語しておく
        send_log_to_hub(f"Subtitle System Error: {e}", is_error=True)

# --- 5. オーバーレイ表示・音声合成 ---
current_overlay_root = None
speaker_lock = threading.Lock()

# Removed show_window_thread as it is unsafe.
# Logic moved to main_hub.py via overlay_queue.

# グローバルなクリーンアップハンドラー（メモリリーク対策）
_mixer_initialized = False

def ensure_mixer_cleanup():
    """プログラム終了時にmixerを確実にクリーンアップ"""
    global _mixer_initialized
    if _mixer_initialized and pygame.mixer.get_init():
        try:
            pygame.mixer.music.stop()
            pygame.mixer.quit()
            _mixer_initialized = False
        except:
            pass

# プログラム終了時の自動クリーンアップを登録
atexit.register(ensure_mixer_cleanup)

@contextlib.contextmanager
def managed_mixer(config):
    """
    pygame.mixerのコンテキストマネージャー
    使用後に確実にリソースを解放する
    """
    global _mixer_initialized
    target_device = config.get("DEVICE_NAME")
    
    try:
        if not pygame.mixer.get_init():
            try:
                if target_device and target_device != "デフォルト":
                    pygame.mixer.init(frequency=44100, size=-16, channels=1, devicename=target_device)
                else:
                    pygame.mixer.init(frequency=44100, size=-16, channels=1)
                _mixer_initialized = True
            except:
                pygame.mixer.init(frequency=44100, size=-16, channels=1)
                _mixer_initialized = True
        
        yield
        
    finally:
        # 再生が完了するまで待機
        try:
            while pygame.mixer.music.get_busy():
                time.sleep(0.01)
            pygame.mixer.music.unload()
        except:
            pass

def speak_and_show(text, image_path=None, config=None, root=None, session_data=None, show_window=True, skip_idle=False):
    if root is None: root = APP_ROOT
    if text:
        text = text.replace('#', '').replace('＃', '')
        
    # session_data: (session_id, session_getter, overlay_queue, lang_data)
    s_data = session_data if session_data else (None, None, None, None)
    session_id, session_getter, overlay_queue = s_data[0], s_data[1], s_data[2]
    lang_data = s_data[3] if len(s_data) > 3 else None
    
    if lang_data is None:
        lang_data = load_lang_file(config.get("LANGUAGE", "ja"))
    log_m = lang_data.get("log_messages", {})

    # CHECK SESSION
    if session_id and session_getter:
        if session_getter() != session_id:
            return # Stop processing

    send_log_to_hub(f"AI: {text}")
    lang_code = config.get("LANGUAGE", "ja")
    alpha = config.get("WINDOW_ALPHA", 0.6)
    
    if show_window and str(alpha) != "OFF":
        dt = config.get("DISPLAY_TIME", 60)
        trigger_overlay_state(text, image_path, float(alpha), dt, 'speaking', overlay_queue)

    # 新規追加：字幕システムがONならバックグラウンドでWebSocketへテキスト送信する
    if config.get("ENABLE_SUBTITLE", False):
        try:
            threading.Thread(target=_run_subtitle_task, args=(text, config, session_data), daemon=True).start()
        except Exception as e:
            send_log_to_hub(f"Subtitle Async/Thread Error: {e}", is_error=True)

    try:
        if lang_code == "ja":
            # VOICEVOXが利用可能かチェック
            if is_voicevox_up():
                run_voicevox_speak(text, config, root, session_data)
            else:
                send_log_to_hub("警告: VOICEVOXに接続できません。edge-ttsで代用します。")
                run_edge_tts_speak(text, "ja", config, root, session_data)
        else:
            run_edge_tts_speak(text, lang_code, config, root, session_data)
    finally:
        # Reset indicator to idle after speech finishes unless explicitly skipped
        if not skip_idle:
            trigger_overlay_state(None, None, "OFF", 0, 'idle', overlay_queue)
        # 少し待機してからリセット（音声再生完了を確実にする）
        time.sleep(0.1)

def run_voicevox_speak(text, config, root, session_data):
    """改善版: リソース管理を強化したVOICEVOX音声再生"""
    s_data = session_data if session_data else (None, None, None, None)
    session_id, session_getter = s_data[0], s_data[1]
    lang_data = s_data[3] if len(s_data) > 3 else None
    
    if lang_data is None:
        lang_data = load_lang_file(config.get("LANGUAGE", "ja"))
    log_m = lang_data.get("log_messages", {})

    # 音声データを貯めるキュー（最大2つ分先行生成しておく）
    audio_queue = queue.Queue(maxsize=2)
    sentences = [s.strip() for s in re.split(r'[。\n！？]', text) if s.strip()]
    speaker_id = config.get("SPEAKER_ID", 3)
    speed = config.get("VOICE_SPEED", 1.2)
    
    # --- [内部関数] 音声を生成してキューに入れる ---
    def generator():
        for s in sentences:
            if session_id and session_getter and session_getter() != session_id: 
                break
            try:
                # 1. クエリ作成
                r1 = requests.post(
                    f"http://127.0.0.1:50021/audio_query?text={s}&speaker={speaker_id}", 
                    timeout=10
                ).json()
                r1["speedScale"] = speed
                r1["volumeScale"] = config.get("VOICE_VOLUME", 1.0)
                r1["postPhonemeLength"] = 0.1
                
                # 2. 音声合成
                r2 = requests.post(
                    f"http://127.0.0.1:50021/synthesis?speaker={speaker_id}", 
                    data=json.dumps(r1), 
                    timeout=30
                )
                if r2.status_code == 200:
                    audio_queue.put(r2.content)
                
                # VOICEVOX連続リクエストによるCPUスパイク防止用ウェイト（0.2秒）
                time.sleep(0.2)
            except Exception as e:
                msg = log_m.get("audio_gen_error", "Audio generation error: {e}").format(e=e)
                send_log_to_hub(msg, is_error=True)
        audio_queue.put(None) # 終了の合図

    # 生成スレッドを開始
    gen_thread = threading.Thread(target=generator, daemon=True)
    gen_thread.start()

    # --- [再生メイン処理] - コンテキストマネージャーでリソース管理 ---
    with speaker_lock, managed_mixer(config):
        wav_dir = os.path.join(root, "data", "wav")
        os.makedirs(wav_dir, exist_ok=True)

        vol = 1.0  # エンジン側でコントロールするため固定
        
        sentence_idx = 0
        while True:
            audio_data = audio_queue.get()  # 生成が終わるまで待機
            if audio_data is None: 
                break  # 全文終了
            
            if session_id and session_getter and session_getter() != session_id:
                pygame.mixer.music.stop()
                break

            # 各文ごとにユニークなファイル名を使用してPermission deniedを回避
            temp_wav_path = os.path.join(wav_dir, f"current_speech_{sentence_idx}.wav")
            sentence_idx += 1
            
            with open(temp_wav_path, "wb") as f:
                f.write(audio_data)
            
            pygame.mixer.music.load(temp_wav_path)
            pygame.mixer.music.set_volume(vol)
            pygame.mixer.music.play()
            
            while pygame.mixer.music.get_busy():
                if session_id and session_getter and session_getter() != session_id:
                    pygame.mixer.music.stop()
                    break
                time.sleep(0.05)
            
            # 再生完了後にファイルを削除
            try:
                pygame.mixer.music.unload()
                os.remove(temp_wav_path)
            except:
                pass

# Edge-TTS 言語コードから音声名へのマッピング
EDGE_TTS_VOICES = {
    "ja": "ja-JP-NanamiNeural",     # 日本語
    "en": "en-US-AriaNeural",      # 英語（米国）
    "zh": "zh-CN-XiaoxiaoNeural",  # 中国語（簡体字）
    "ko": "ko-KR-SunHiNeural",     # 韓国語
    "es": "es-ES-ElviraNeural",    # スペイン語
    "fr": "fr-FR-DeniseNeural",    # フランス語
    "de": "de-DE-KatjaNeural",     # ドイツ語
    "it": "it-IT-ElsaNeural",      # イタリア語
    "pt": "pt-BR-FranciscaNeural", # ポルトガル語（ブラジル）
    "ru": "ru-RU-SvetlanaNeural",  # ロシア語
    "vi": "vi-VN-HoaiMyNeural",    # ベトナム語
}

def run_edge_tts_speak(text, lang_code, config, root, session_data):
    """改善版: リソース管理を強化したEdge-TTS音声再生"""
    session_id, session_getter, _ = session_data[:3] if session_data else (None, None, None)
    
    voice = EDGE_TTS_VOICES.get(lang_code, "en-US-AriaNeural")
    
    wav_dir = os.path.join(root, "data", "wav")
    os.makedirs(wav_dir, exist_ok=True)
    temp_mp3_path = os.path.join(wav_dir, "edge_tts_speech.mp3")
    
    async def generate_speech():
        """Edge-TTSで音声を生成"""
        vol = config.get("VOICE_VOLUME", 1.0)
        perc = int((vol - 1.0) * 100)
        vol_str = f"{perc:+}%"
        communicate = edge_tts.Communicate(text, voice, volume=vol_str)
        await communicate.save(temp_mp3_path)
    
    try:
        # 非同期で音声ファイルを生成
        asyncio.run(generate_speech())
        
        if session_id and session_getter and session_getter() != session_id:
            return
        
        # コンテキストマネージャーでリソース管理
        with managed_mixer(config):
            vol = 1.0  # エンジン側でコントロールするため固定
            pygame.mixer.music.load(temp_mp3_path)
            pygame.mixer.music.set_volume(vol)
            pygame.mixer.music.play()
            
            while pygame.mixer.music.get_busy():
                if session_id and session_getter and session_getter() != session_id:
                    pygame.mixer.music.stop()
                    break
                time.sleep(0.05)

    except Exception as e:
        send_log_to_hub(f"Edge-TTS Playback Error: {e}", is_error=True)
    finally:
        # 一時ファイルのクリーンアップ
        try:
            if os.path.exists(temp_mp3_path):
                time.sleep(0.1)  # ファイルロック解除を待つ
                os.remove(temp_mp3_path)
        except:
            pass

# --- 6. キャプチャ・音声入力・メイン ---
def capture_target_screenshot(config, root):
    target = config.get("TARGET_GAME_TITLE", "All Capture")
    path = os.path.join(root, "data", "temp_ss.png")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        if target == "All Capture": raise ValueError()
        wins = gw.getWindowsWithTitle(target)
        win = next((w for w in wins if w.title == target), None)
        if win:
            bbox = (win.left, win.top, win.right, win.bottom)
            ImageGrab.grab(bbox=bbox, all_screens=True).save(path)
        else: ImageGrab.grab(all_screens=True).save(path)
    except: ImageGrab.grab(all_screens=True).save(path)
    return path

def ensure_voicevox_is_running(config, lang_data):
    vv_path = config.get("VV_PATH", "")
    target_name = os.path.basename(vv_path)
    if not target_name: return False
    for proc in psutil.process_iter(['name']):
        try:
            if target_name.lower() in proc.info['name'].lower(): return True
        except: continue
    if vv_path and os.path.exists(vv_path):
        send_log_to_hub(lang_data["log_messages"]["engine_starting"])
        try:
            vv_env = os.environ.copy()
            vv_env["OMP_NUM_THREADS"] = "2"
            vv_env["ONNXRUNTIME_NUM_THREADS"] = "2"
            subprocess.Popen([vv_path], env=vv_env, creationflags=subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS)
            time.sleep(3); return True
        except Exception as e:
            send_log_to_hub(lang_data["log_messages"]["engine_fail"].format(e=e), is_error=True, error_code="voicevox_not_running")
    else: 
        send_log_to_hub(lang_data["log_messages"]["engine_path_error"], is_error=True, error_code="voicevox_not_running")
    return False

# Google Speech Recognition (STT) 言語コードマッピング
STT_LANG_MAP = {
    "ja": "ja-JP",
    "en": "en-US",
    "zh": "zh-CN",
    "zh-CN": "zh-CN",
    "ko": "ko-KR",
    "es": "es-ES",
    "fr": "fr-FR",
    "de": "de-DE",
    "it": "it-IT",
    "pt": "pt-BR",
    "ru": "ru-RU",
    "vi": "vi-VN",
}

def get_voice_input(guide, config, root, lang_data, session_data, image_path=None):
    lang_code = config.get("LANGUAGE", "ja")
    stt_lang = STT_LANG_MAP.get(lang_code, "ja-JP")
    session_id, session_getter, _ = session_data[:3] if session_data else (None, None, None)

    # ガイダンス音声を別スレッドで再生（同時に入力を開始できるようにする）
    threading.Thread(
        target=speak_and_show, 
        args=(guide, image_path, config, root, session_data, False, True), 
        daemon=True
    ).start()
    
    # 入力デバイス（マイク）の設定を解決
    input_device_name = config.get("INPUT_DEVICE_NAME", "デフォルト")
    device_index = None
    if input_device_name and input_device_name != "デフォルト":
        try:
            mic_list = sr.Microphone.list_microphone_names()
            if input_device_name in mic_list:
                device_index = mic_list.index(input_device_name)
        except: pass

    r = sr.Recognizer()
    # 終了を判断するタイミング（沈黙を許容する時間）を少し長くする（デフォルト0.8秒）
    r.pause_threshold = 1.2
    
    try:
        with sr.Microphone(device_index=device_index) as source:
            r.adjust_for_ambient_noise(source, duration=0.8)
            send_log_to_hub(lang_data["log_messages"]["listening"])
            
            # Send status:listening to overlay
            trigger_overlay_state("", None, "OFF", 0, 'listening', session_data[2] if session_data else None)
            
            # セッションチェック
            if session_id and session_getter and session_getter() != session_id: return None
            
            # 待機時間を10秒、発話制限を20秒に延長
            audio = r.listen(source, timeout=10, phrase_time_limit=20)
            
            if session_id and session_getter and session_getter() != session_id: return None
            return r.recognize_google(audio, language=stt_lang)
    except: return None

def main(mode="voice", chat_text=None, session_id=None, session_getter=None, overlay_queue=None):
    root = get_app_root()
    config, _, _ = load_config_manual(root)
    lang_code = config.get("LANGUAGE", "ja")
    lang_data = load_lang_file(lang_code)
    log_m = lang_data.get("log_messages", {})
    
    # 拡張されたsession_data (lang_dataを含む)
    session_data = (session_id, session_getter, overlay_queue, lang_data)

    if lang_code == "ja": ensure_voicevox_is_running(config, lang_data)
    init_ai(config)
    init_ai(config)
    # Stop flag removal logic is no longer needed
    # stop_flag = os.path.join(root, "stop.flag")
    # if os.path.exists(stop_flag):
    #     try: os.remove(stop_flag)
    #     except: pass

    try:
        query, abs_path = None, None
        if mode == "vision":
            abs_path = os.path.abspath(capture_target_screenshot(config, root))
            query = get_voice_input(log_m.get("vision_guide", "Analyze"), config, root, lang_data, session_data, abs_path)
        elif mode == "chat" and chat_text:
            query = chat_text
        else:
            query = get_voice_input(log_m.get("voice_guide", "How can I help you?"), config, root, lang_data, session_data)

        # --- 辞書エンジンによるSTT誤認識補正 & 知識抽出 ---
        dict_context_str = ""
        if query:
            d_engine = get_dictionary_engine(root, config)
            if d_engine:
                corrected_query, matched_entries = d_engine.correct_text(query)
                if corrected_query != query:
                    msg_corr = f"システム: 【辞書補正】STT誤認識を補正 '{query}' -> '{corrected_query}'"
                    send_log_to_hub(msg_corr)
                    query = corrected_query
                if matched_entries:
                    knowledge_lines = [f"- 【{e.name}】: {e.info}" for e in matched_entries if e.info]
                    if knowledge_lines:
                        dict_context_str = "【参照辞書データ (会話中に出現した用語の知識)】\n" + "\n".join(knowledge_lines)
                        msg_know = f"システム: 【辞書知識】関連単語 {len(knowledge_lines)} 件をAIプロンプトに動的注入しました。"
                        send_log_to_hub(msg_know)

        # --- モード分岐：複合AIモードか通常モードか ---
        res = None

        # 返答待ちインジケーター（返答待ちカラー）を開始
        if query:
            trigger_overlay_state("", None, "OFF", 0, 'thinking', overlay_queue)

        if config.get("USE_INTERSECTING_AI", False):
            try:
                from scripts.intersecting_ai import run_intersecting_ai
                send_log_to_hub(log_m.get("intersecting_ai_start", "System: Running in Intersecting AI mode."))
                
                # 修正前: res = run_intersecting_ai(query, abs_path, root)
                # 修正後: 定義に合わせて 5つの引数 すべてを渡します
                res = run_intersecting_ai(query, abs_path, config, root, lang_data)
                
            except Exception as e:
                msg = log_m.get("intersecting_ai_error", "Intersecting AI error: {e}. Falling back to normal mode.").format(e=e)
                send_log_to_hub(msg, is_error=True)
        
        # 複合AIがオフ、またはエラーで res が空の場合に通常モードを実行
        if not res:
            res = chat_with_ai(query, Image.open(abs_path) if abs_path else None, config, root, lang_data, dict_context=dict_context_str)

        if res:
            # 自己学習タグの抽出と多言語高速精査 (Vision/OCR照合時)
            learn_match = re.search(r'\[LEARN_ALIAS:\s*(.*?)\s*=\s*(.*?)\]', res)
            if learn_match:
                try:
                    canonical_name = learn_match.group(1).strip()
                    misrecognized_alias = learn_match.group(2).strip()
                    cur_lang = config.get("LANGUAGE", "ja") if config else "ja"
                    
                    # 多言語高速足切りフィルタによる精査
                    is_valid, v_reason = validate_alias(canonical_name, misrecognized_alias, lang_code=cur_lang)
                    if is_valid:
                        d_engine = get_dictionary_engine(root, config)
                        if d_engine and canonical_name and misrecognized_alias:
                            success = d_engine.add_learned_alias(canonical_name, misrecognized_alias, category="画面認識学習")
                            if success:
                                send_log_to_hub(f"システム: 【自己学習】画面上の『{canonical_name}』に基づき誤認識『{misrecognized_alias}』を辞書に学習しました。({v_reason})")
                    else:
                        send_log_to_hub(f"システム: 【自己学習スキップ】『{canonical_name} = {misrecognized_alias}』を除外しました ({v_reason})")
                except Exception as learn_err:
                    print(f"自己学習処理スキップ: {learn_err}")
                
                # 出力テキストから学習タグを除去
                res = re.sub(r'\[LEARN_ALIAS:.*?\]', '', res).strip()

            search_match = re.search(r'\[SEARCH:\s*(.*?)\]', res)
            clean_res = re.sub(r'\[SEARCH:.*\]', '', res).strip()

            if search_match and config.get("search_switch") is True and config.get("AI_PROVIDER", "gemini").lower() == "gemini":
                s_query = search_match.group(1)
                # 辞書から予約ログを取得
                res_msg = log_m.get("search_reserved", "System: Search task reserved.")
                send_log_to_hub(res_msg)
                # Use session_data instead of stop_flag in background tasks if possible, 
                # but for now we pass session_data as the last arg to execute_background_search 
                # replacing stop_flag. Logic inside execute_background_search needs update for this.
                # 検索タスクは音声読み上げを含むため、タイムアウトなしで実行
                submit_background_task(execute_background_search, query, s_query, config, root, session_data, clean_res, timeout=None)

            speak_and_show(clean_res, abs_path, config, root, session_data)

            # --- 事後処理: 非同期AI文脈判断型 辞書詳細ログ補完 (ネット検索がない通常会話時) ---
            if not search_match and config.get("DICTIONARY_LOG_ENABLED", False):
                submit_background_task(async_evaluate_and_log_dictionary, query, clean_res, config, root)

        if update_memory and len(load_history_manual(root)) >= 16:
            # 辞書から予約ログを取得
            mem_msg = log_m.get("memory_update_reserved", "System: Memory optimization task reserved.")
            send_log_to_hub(mem_msg)
            # メモリ更新タスクは120秒のタイムアウトで実行
            submit_background_task(update_memory.main, root, timeout=120)
            
    except Exception as e:
        msg = log_m.get("execution_error", "Execution error: {e}").format(e=e)
        send_log_to_hub(msg, is_error=True)
    finally:
        global is_server_mode
        if not is_server_mode:
            global _thread_pool_executor
            if _thread_pool_executor is not None:
                try:
                    wait_msg = log_m.get("background_wait", "システム: バックグラウンドタスクの完了を待機中...")
                    send_log_to_hub(wait_msg)
                except:
                    send_log_to_hub("システム: バックグラウンドタスクの完了を待機中...")
                _thread_pool_executor.shutdown(wait=True)
                _thread_pool_executor = None

def monitor_parent_stdin():
    """親プロセスの終了（stdinのクローズ）を監視し、閉じたら自死する"""
    try:
        sys.stdin.read(1)
    except Exception:
        pass
    send_log_to_hub("システム: 親プロセスの終了（stdin断）を検知したため、終了します。")
    ensure_mixer_cleanup()
    os._exit(0)

def run_api_server():
    from flask import Flask, request, jsonify
    import logging
    import gc

    # Flaskの内部ログを抑制
    log = logging.getLogger('werkzeug')
    log.setLevel(logging.ERROR)

    # 起動時の事前キャッシュ
    cached_info = {
        "speakers": {"ずんだもん": 3, "四国めたん": 2, "春日部つむぎ": 8, "雨晴はう": 10},
        "ollama_models": [],
        "lmstudio_models": [],
        "local_llm_provider": "ollama"
    }

    def load_cache_async():
        try:
            resp = requests.get("http://127.0.0.1:50021/speakers", timeout=2.0)
            if resp.status_code == 200:
                cached_info["speakers"] = {s['name']: s['styles'][0]['id'] for s in resp.json()}
        except Exception:
            pass

        try:
            root = get_app_root()
            config_path = os.path.join(root, "data", "config.json")
            if not os.path.exists(config_path):
                config_path = os.path.join(root, "config", "config.json")
            with open(config_path, "r", encoding="utf-8") as f:
                conf = json.load(f)
            
            provider = conf.get("LOCAL_LLM_PROVIDER", "ollama")
            cached_info["local_llm_provider"] = provider
            
            # Ollamaのモデル取得
            url = conf.get("OLLAMA_URL", "http://localhost:11434/v1")
            base_url = url.split("/v1")[0].rstrip("/")
            try:
                resp = requests.get(f"{base_url}/api/tags", timeout=2.0)
                if resp.status_code == 200:
                    models = [m.get("name", "") for m in resp.json().get("models", [])]
                    if models:
                        cached_info["ollama_models"] = models
            except:
                pass
                
            # LM Studioのモデル取得
            lm_url = conf.get("LMSTUDIO_URL", "http://localhost:1234/v1")
            try:
                resp = requests.get(f"{lm_url.rstrip('/')}/models", timeout=2.0)
                if resp.status_code == 200:
                    models = [m.get("id", "") for m in resp.json().get("data", [])]
                    if models:
                        cached_info["lmstudio_models"] = models
            except:
                pass
        except Exception:
            pass

    threading.Thread(target=load_cache_async, daemon=True).start()

    app = Flask("SecreAI_Game_AI_Server")

    @app.route('/api/status', methods=['GET'])
    def status():
        return jsonify({"status": "ok", "active_session": get_active_session_id()})

    @app.route('/api/cache', methods=['GET'])
    def get_cache():
        return jsonify(cached_info)

    @app.route('/api/stop', methods=['POST'])
    def stop():
        set_active_session_id(None)
        try:
            if pygame.mixer.get_init():
                pygame.mixer.music.stop()
                pygame.mixer.music.unload()
        except Exception as e:
            send_log_to_hub(f"Stop Music Error: {e}", is_error=True)
        
        send_log_to_hub("システム: 対話プロセスおよび音声を停止しました。")
        gc.collect()
        return jsonify({"status": "stopped"})

    @app.route('/api/execute', methods=['POST'])
    def execute():
        data = request.get_json() or {}
        mode = data.get("mode", "voice")
        chat_text = data.get("chat_text")
        session_id = data.get("session_id")

        if not session_id:
            import uuid
            session_id = str(uuid.uuid4())

        set_active_session_id(session_id)

        def run_task():
            try:
                main(mode=mode, chat_text=chat_text, session_id=session_id, session_getter=get_active_session_id)
            except Exception as e:
                send_log_to_hub(f"Execution Thread Error: {e}", is_error=True)
            finally:
                gc.collect()

        threading.Thread(target=run_task, daemon=True).start()
        return jsonify({"status": "started", "session_id": session_id})

    @app.route('/api/action', methods=['POST'])
    def action():
        data = request.get_json() or {}
        action_name = data.get("action")
        
        if not action_name:
            return jsonify({"status": "error", "message": "No action specified"}), 400

        def run_action_task():
            try:
                if action_name == "clear":
                    send_log_to_hub("システム: 履歴の整理（削除）を実行中...")
                    import clear_history
                    clear_history.main()
                    send_log_to_hub("システム: 履歴の整理が完了しました。")
                    
                elif action_name == "fix":
                    send_log_to_hub("システム: 履歴の修復を実行中...")
                    import fix_history
                    fix_history.main()
                    send_log_to_hub("システム: 履歴の修復が完了しました。")
                    
                elif action_name == "feedback":
                    fb_type = data.get("feedback_type", "positive")
                    send_log_to_hub(f"システム: フィードバック（{fb_type}）を送信中...")
                    import give_feedback
                    give_feedback.main(fb_type)
                    send_log_to_hub(f"システム: フィードバック（{fb_type}）の送信が完了しました。")
                    
                elif action_name == "settings":
                    send_log_to_hub("システム: 設定画面を起動中...")
                    script_path = os.path.join(APP_ROOT, "scripts", "run_settings.py")
                    if not os.path.exists(script_path):
                        script_path = os.path.join(APP_ROOT, "run_settings.py")
                    subprocess.Popen([sys.executable, script_path], creationflags=subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS)
                    
                elif action_name == "setup":
                    send_log_to_hub("システム: セットアップウィザードを起動中...")
                    script_path = os.path.join(APP_ROOT, "scripts", "run_setup_wizard.py")
                    if not os.path.exists(script_path):
                        script_path = os.path.join(APP_ROOT, "run_setup_wizard.py")
                    subprocess.Popen([sys.executable, script_path], creationflags=subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS)
                    
                else:
                    send_log_to_hub(f"エラー: 未知のアクション '{action_name}' です。", is_error=True)
            except Exception as e:
                send_log_to_hub(f"Action Thread Error ({action_name}): {e}", is_error=True)
            finally:
                gc.collect()

        threading.Thread(target=run_action_task, daemon=True).start()
        return jsonify({"status": "dispatched", "action": action_name})

    send_log_to_hub("システム: 常駐 API サーバーが起動しました（ポート: 5003）。")
    app.run(host="127.0.0.1", port=5003, debug=False, threaded=True)

if __name__ == "__main__":
    m = sys.argv[1] if len(sys.argv) > 1 else "voice"
    t = sys.argv[2] if len(sys.argv) > 2 else None
    
    if m == "server":
        is_server_mode = True
        if not sys.stdin.isatty():
            threading.Thread(target=monitor_parent_stdin, daemon=True).start()
        run_api_server()
    else:
        main(m, t)