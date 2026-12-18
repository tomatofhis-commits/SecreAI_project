import json
import re
import requests
import os
import time
import sys
import uuid
import threading  # <--- これを追加しました
from datetime import datetime, timedelta
from collections import Counter
# --- 日付・時間・数値判定フィルター ---
def is_date_or_number(text: str) -> bool:
    """文字列が日付、時刻、年号、または純粋な数値であるかを判定します。"""
    if not text:
        return True
    s = text.strip()
    if s.isdigit():
        return True
    patterns = [
        r'^\d{2,4}[-/\.]\d{1,2}([-/\.]\d{1,2})?$',          # 2026-07-23, 2026/07/23, 07-23 等
        r'^\d{2,4}年(\d{1,2}月)?(\d{1,2}日)?$',             # 2026年7月23日, 2026年 等
        r'^\d{1,2}月(\d{1,2}日)?$',                         # 7月23日, 7月 等
        r'^\d{1,2}日$',                                     # 23日
        r'^\d{1,2}時(\d{1,2}分)?(\d{1,2}秒)?$',             # 12時30分
        r'^\d{1,2}:\d{2}(:\d{2})?$',                        # 12:30, 12:30:45
        r'^(平成|令和|昭和)?\d{1,2}年$',                     # 令和8年
        r'^(月|火|水|木|金|土|日)曜日?$',                    # 月曜日, 月曜
        r'^(AM|PM|am|pm)$'                                  # AM/PM
    ]
    for p in patterns:
        if re.match(p, s, re.IGNORECASE):
            return True
    return False

# --- ライブラリのインポート ---
current_script_dir = os.path.dirname(os.path.abspath(__file__))
app_root_dir = os.path.dirname(current_script_dir)
if current_script_dir not in sys.path:
    sys.path.insert(0, current_script_dir)
if app_root_dir not in sys.path:
    sys.path.insert(0, app_root_dir)

config_manager = None
APICache = None

try:
    import pygame
    import numpy as np
    import google.genai as genai
    from openai import OpenAI
    import chromadb
    from chromadb_pool import get_chroma_collection
    from api_cache_system import APICache
    import config_manager
except ImportError:
    try:
        from .chromadb_pool import get_chroma_collection
        from .api_cache_system import APICache
        from . import config_manager
    except ImportError as e:
        try:
            url = "http://127.0.0.1:5000/api/log"
            requests.post(url, json={"message": f"Critical: Dependency missing in update_memory: {e}", "is_error": True}, timeout=1)
        except:
            pass

# ChromaDB接続プールのインポート
try:
    from .chromadb_pool import get_chroma_collection
except ImportError:
    try:
        from chromadb_pool import get_chroma_collection
    except ImportError:
        get_chroma_collection = None

# === 1. パス解決・ログ・言語管理 ===
def get_app_root():
    if getattr(sys, 'frozen', False):
        return os.path.dirname(sys.executable)
    script_path = os.path.abspath(__file__)
    script_dir = os.path.dirname(script_path)
    if os.path.basename(script_dir) == "scripts":
        return os.path.dirname(script_dir)
    return script_dir

APP_ROOT = get_app_root()

def send_log_to_hub(message, is_error=False):
    try:
        url = "http://127.0.0.1:5000/api/log"
        requests.post(url, json={"message": message, "is_error": is_error}, timeout=1)
    except:
        pass

def load_lang_file(lang_code):
    path = os.path.join(APP_ROOT, "data", "lang", f"{lang_code}.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except:
        return {
            "log_messages": {
                "memory_update_start": "システム: 長期記憶の整理を開始します...",
                "memory_update_done": "システム: 記憶の整理が完了しました。"
            },
            "ai_prompt": {
                "summarize_start": "あなたは記憶整理の達人です。以下の会話履歴を、後で参照するための重要な事実に絞って簡潔に要約してください。日時は {time} です。\n【会話履歴】\n{history_text}",
                "extract_keywords": "以下の会話要約から、ユーザーの現在の関心事キーワードを5つ抽出してください。\n\n### 抽出ルール:\n1. 会話内で出現頻度の高い（繰り返し話題に上がっている）重要な情報を最も重視すること。\n2. 出現頻度が同程度の場合は、より新しい会話の情報を優先すること。\n3. 出力はキーワードのみをカンマ区切りで出力すること（余計な解説や番号は不要）。\n\n"
            }
        }

# --- 電子音生成 ---
def play_sound(notes="up"):
    try:
        if not pygame.mixer.get_init():
            pygame.mixer.init(frequency=44100, size=-16, channels=2)
        
        sample_rate = 44100
        duration = 0.15
        freqs = [523, 659, 784] if notes == "up" else [784, 659, 523]
        
        for f in freqs:
            t = np.linspace(0, duration, int(sample_rate * duration), False)
            wave = (np.sin(2 * np.pi * f * t) * 32767).astype(np.int16)
            stereo_wave = np.column_stack((wave, wave))
            sound = pygame.sndarray.make_sound(stereo_wave)
            sound.play()
            time.sleep(duration)
        
        time.sleep(0.1)
    except:
        pass

# === メイン処理関数 ===
def main(base_path=None):
    base = base_path if base_path else get_app_root()
    config_path = os.path.join(base, "data", "config.json")
    if not os.path.exists(config_path):
        config_path = os.path.join(base, "config", "config.json")

    # config_manager が正常にインポートできていれば使用、できてなければ直接読み込み
    if config_manager:
        config = config_manager.load_config(config_path)
    else:
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                config = json.load(f)
        except Exception as e:
            send_log_to_hub(f"update_memory: config読み込み失敗: {e}", is_error=True)
            return

    provider = config.get("AI_PROVIDER", "gemini").lower()
    lang_code = config.get("LANGUAGE", "ja")
    lang_data = load_lang_file(lang_code)
    log_m = lang_data.get("log_messages", {})
    
    history_file = os.path.join(base, config.get("FILES", {}).get("HISTORY", "data/chat_history.json"))
    tags_file = os.path.join(base, "data", "current_tags.json")
    # --- メインAIプロバイダーとモデルの設定（game_ai.pyと同じ設定を使用） ---
    provider = config.get("AI_PROVIDER", "gemini").lower()
    
    # プロバイダーに応じたモデルIDを取得（game_ai.pyと同じ設定キーを使用）
    if provider == "openai":
        model_id = config.get("MODEL_ID_GPT", "gpt-5")
    elif provider == "local":
        model_id = config.get("MODEL_ID_LOCAL", "llama3.2-vision:11b")
    else:  # gemini
        model_id = config.get("MODEL_ID", "gemini-3.8-flash")

    # APIキャッシュの初期化
    cache_enabled = config.get("API_CACHE_ENABLED", True)
    api_cache = None
    if cache_enabled and APICache is not None:
        cache_dir = os.path.join(base, "data", "api_cache")
        ttl_hours = config.get("API_CACHE_TTL_HOURS", 24)
        api_cache = APICache(cache_dir, ttl_hours=ttl_hours)

    if not os.path.exists(history_file): return
    try:
        with open(history_file, "r", encoding="utf-8") as f:
            history = json.load(f)
    except:
        return

    # 履歴が16件以上ある場合に実行（10件を圧縮し、6件を直近の文脈として残す）
    if len(history) < 16: return

    try:
        send_log_to_hub(lang_data["log_messages"]["memory_update_start"])
        # 音を鳴らす（バックグラウンド処理なので控えめに）
        threading.Thread(target=play_sound, args=("up",), daemon=True).start()

        # 最初の10件を処理対象にし、残りを保持
        processing_target = history[:10]
        remaining_history = history[10:]

        # --- 案2: 検索コマンド [SEARCH: ...] を履歴から除去 ---
        import re
        filtered_target = []
        for line in processing_target:
            # 検索コマンドを完全に削除
            clean_line = re.sub(r'\[SEARCH:.*?\]', '', line).strip()
            if clean_line:
                filtered_target.append(clean_line)
        
        history_text = "\n".join(filtered_target)
        now = datetime.now()
        time_str = now.strftime('%Y-%m-%d %H:%M')
        summary_prompt = lang_data["ai_prompt"]["summarize_start"].format(time=time_str, history_text=history_text)
        
        # --- 要約用モデルの設定（settings_ui.pyで設定されたDB_PROVIDER/DB_MODEL_IDを使用） ---
        db_provider = config.get("DB_PROVIDER", "local").lower()
        db_model_id = config.get("DB_MODEL_ID", "gemma3:4b")
        
        # --- generate_summary_text: 要約用（DB_PROVIDER/DB_MODEL_IDを使用） ---
        def generate_summary_text(prompt):
            from config_manager import parse_model_name
            local_db_model_id, level = parse_model_name(db_model_id)

            if db_provider == "openai":
                client_oa = OpenAI(api_key=config.get("OPENAI_API_KEY"))
                openai_kwargs = {
                    "model": local_db_model_id,
                    "messages": [{"role": "user", "content": prompt}]
                }
                if local_db_model_id in ("o1", "o3-mini") and level:
                    openai_kwargs["reasoning_effort"] = level
                response = client_oa.chat.completions.create(**openai_kwargs)
                return response.choices[0].message.content.strip()

            elif db_provider == "local":
                prov = config.get("LOCAL_LLM_PROVIDER", "ollama").lower()
                if prov == "lmstudio":
                    url = config.get("LMSTUDIO_URL", "http://localhost:1234/v1")
                    try:
                        from lmstudio_helper import ensure_lmstudio_model_loaded
                    except ImportError:
                        from scripts.lmstudio_helper import ensure_lmstudio_model_loaded
                    local_db_model_id = ensure_lmstudio_model_loaded(url, local_db_model_id)
                else:
                    url = config.get("OLLAMA_URL", "http://localhost:11434/v1")
                try:
                    post_data = {
                        "model": local_db_model_id,
                        "messages": [{"role": "user", "content": prompt}],
                    }
                    if prov == "ollama":
                        post_data["options"] = {"num_ctx": 8192, "temperature": 0.3}
                    else:
                        post_data["temperature"] = 0.3
                        
                    res = requests.post(
                        f"{url.rstrip('/')}/chat/completions",
                        json=post_data,
                        timeout=180
                    )
                    return res.json()['choices'][0]['message']['content'].strip()
                except:
                    return "Error: Local LLM summary failed."

            else: # gemini
                if api_cache:
                    cached = api_cache.get(prompt, provider=db_provider, model=local_db_model_id)
                    if cached: return cached

                client_ge = genai.Client(api_key=config.get("GEMINI_API_KEY"))

                gemini_config_obj = {}
                if level is None:
                    thinking_budget = config.get("THINKING_BUDGET", "medium").lower()
                    level = thinking_budget

                try:
                    from model_registry import supports_thinking
                except ImportError:
                    from scripts.model_registry import supports_thinking

                if supports_thinking(local_db_model_id) and level:
                    if local_db_model_id == "gemini-3.5-flash-lite":
                        if level not in ("medium", "high"):
                            level = "medium"
                    gemini_config_obj["thinking_config"] = {"thinking_level": level.upper()}

                res = client_ge.models.generate_content(
                    model=local_db_model_id,
                    contents=prompt,
                    config=gemini_config_obj if gemini_config_obj else None
                )
                ans = res.text.strip()

                if api_cache:
                    api_cache.set(prompt, ans, provider=db_provider, model=local_db_model_id)
                return ans

        # --- generate_text: キーワードタグ生成用（DB用モデルを使用） ---
        def generate_text(prompt):
            from config_manager import parse_model_name
            local_db_model_id, level = parse_model_name(db_model_id)

            if db_provider == "openai":
                client_oa = OpenAI(api_key=config.get("OPENAI_API_KEY"))
                openai_kwargs = {
                    "model": local_db_model_id,
                    "messages": [{"role": "user", "content": prompt}]
                }
                if local_db_model_id in ("o1", "o3-mini") and level:
                    openai_kwargs["reasoning_effort"] = level
                response = client_oa.chat.completions.create(**openai_kwargs)
                return response.choices[0].message.content.strip()

            elif db_provider == "local":
                prov = config.get("LOCAL_LLM_PROVIDER", "ollama").lower()
                if prov == "lmstudio":
                    url = config.get("LMSTUDIO_URL", "http://localhost:1234/v1")
                    try:
                        from lmstudio_helper import ensure_lmstudio_model_loaded
                    except ImportError:
                        from scripts.lmstudio_helper import ensure_lmstudio_model_loaded
                    local_db_model_id = ensure_lmstudio_model_loaded(url, local_db_model_id)
                else:
                    url = config.get("OLLAMA_URL", "http://localhost:11434/v1")
                try:
                    post_data = {
                        "model": local_db_model_id,
                        "messages": [{"role": "user", "content": prompt}],
                    }
                    if prov == "ollama":
                        post_data["options"] = {"num_ctx": 8192, "temperature": 0.3}
                    else:
                        post_data["temperature"] = 0.3
                        
                    res = requests.post(
                        f"{url.rstrip('/')}/chat/completions",
                        json=post_data,
                        timeout=180
                    )
                    return res.json()['choices'][0]['message']['content'].strip()
                except:
                    return "Error: Local LLM failed."

            else: # gemini
                if api_cache:
                    cached = api_cache.get(prompt, provider=db_provider, model=local_db_model_id)
                    if cached: return cached

                client_ge = genai.Client(api_key=config.get("GEMINI_API_KEY"))

                gemini_config_obj = {}
                if level is None:
                    thinking_budget = config.get("THINKING_BUDGET", "medium").lower()
                    level = thinking_budget

                try:
                    from model_registry import supports_thinking
                except ImportError:
                    from scripts.model_registry import supports_thinking

                if supports_thinking(local_db_model_id) and level:
                    if local_db_model_id == "gemini-3.5-flash-lite":
                        if level not in ("medium", "high"):
                            level = "medium"
                    gemini_config_obj["thinking_config"] = {"thinking_level": level.upper()}

                res = client_ge.models.generate_content(
                    model=local_db_model_id,
                    contents=prompt,
                    config=gemini_config_obj if gemini_config_obj else None
                )
                ans = res.text.strip()

                if api_cache:
                    api_cache.set(prompt, ans, provider=db_provider, model=local_db_model_id)
                return ans

        # 要約の実行（軽量モデルを使用）
        new_summary = generate_summary_text(summary_prompt)

        # --- 追加: db_pathの定義 ---
        # settings_ui や maintenance と同じく、APP_ROOT直下の memory_db を指定します
        db_path = os.path.join(base, "memory_db") 
        if get_chroma_collection is not None:
            collection = get_chroma_collection(db_path, "long_term_memory")
        else:
            send_log_to_hub("Error: get_chroma_collection is None", is_error=True)
            return 

        # --- 名詞・キーワードの自動抽出（ハイブリッド検索・タグ強化） ---
        auto_tags = re.findall(r'[A-Za-z0-9\-\_]+|[ァ-ヴー]{2,}|[一-龥]{2,}', new_summary)
        ignore_words = {"内容", "検索", "要約", "ネット情報", "システム", "日時", "Error", "failed", "の", "に", "は", "を", "た", "で", "て", "と", "し", "れ", "さ", "ある", "いる", "する", "から", "より", "なる", "こと", "これ", "それ", "これら", "ため", "等", "及", "用", "化", "中", "性", "者", "点", "他", "約", "年", "月", "日", "時", "分", "秒"}
        clean_tags = list(set([t for t in auto_tags if t not in ignore_words and len(t) > 1 and not is_date_or_number(t)]))
        tags_str = ",".join(clean_tags[:10])

        mem_id = f"mem_{now.strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:4]}"
        collection.add(
            documents=[new_summary],
            metadatas=[{
                "timestamp": now.strftime("%Y-%m-%d %H:%M:%S"), 
                "unix": now.timestamp(),
                "tags": tags_str
            }],
            ids=[mem_id]
        )

        # --- 4. 古いデータの削除 (V1.3.11: 保存期間無制限に変更のため削除処理は無効化) ---
        # one_year_ago_ts = (now - timedelta(days=365)).timestamp()
        # old_data = collection.get(where={"unix": {"$lt": one_year_ago_ts}})
        # if old_data and old_data.get("ids"):
        #     collection.delete(ids=old_data["ids"])

        # --- 5. 最新のキーワードタグ生成 ---
        tag_interval = config.get("TAG_GENERATION_INTERVAL", 5)
        try:
            tag_interval = int(tag_interval)
            if tag_interval < 1:
                tag_interval = 1
        except (ValueError, TypeError):
            tag_interval = 5

        counter_file = os.path.join(base, "data", "tags_counter.json")
        os.makedirs(os.path.dirname(counter_file), exist_ok=True) 
        
        tag_count = 0
        if os.path.exists(counter_file):
            try:
                with open(counter_file, "r") as f:
                    tag_count = json.load(f).get("count", 0)
            except: pass

        tag_count += 1

        if tag_count >= tag_interval:
            send_log_to_hub(f"System: Generating mid-term memory tags ({tag_count}/{tag_interval})...")
            one_week_ago_ts = (now - timedelta(days=7)).timestamp()
            recent_data = collection.get(where={"unix": {"$gt": one_week_ago_ts}})

            # 万が一 7日以内の指定クエリでヒットしない場合は全件フォールバック
            if not (recent_data and recent_data.get("documents")):
                recent_data = collection.get()

            if recent_data and recent_data.get("documents"):
                documents = recent_data["documents"]
                
                # --- Python による過去7日間の単語出現頻度の事前自動集計 ---
                ignore_words = {"内容", "検索", "要約", "ネット情報", "システム", "日時", "Error", "failed", "の", "に", "は", "を", "た", "で", "て", "と", "し", "れ", "さ", "ある", "いる", "する", "から", "より", "なる", "こと", "これ", "それ", "これら", "ため", "等", "及", "用", "化", "中", "性", "者", "点", "他", "約", "年", "月", "日", "時", "分", "秒"}
                words_counter = Counter()
                for doc in documents:
                    tokens = re.findall(r'[A-Za-z0-9\-\_]+|[ァ-ヴー]{2,}|[一-龥]{2,}', doc)
                    for t in tokens:
                        if t not in ignore_words and len(t) > 1 and not is_date_or_number(t):
                            words_counter[t] += 1
                
                top_frequent_words = words_counter.most_common(15)
                freq_summary_text = "".join([f"・{w} (出現回数: {c}回)\n" for w, c in top_frequent_words])
                all_7days_summary_text = "\n".join(documents)
                
                extract_template = lang_data["ai_prompt"]["extract_keywords"]
                if "{freq_summary_text}" in extract_template and "{all_7days_summary_text}" in extract_template:
                    tag_prompt = extract_template.format(
                        freq_summary_text=freq_summary_text,
                        all_7days_summary_text=all_7days_summary_text
                    )
                else:
                    tag_prompt = f"{extract_template}\n\n### 【過去1週間で繰り返し登場している頻出テーマ・キーワード】\n{freq_summary_text}\n\n### 【直近の最新会話 (過去7日分の要約)】\n{all_7days_summary_text}"
                
                tag_raw = generate_text(tag_prompt)
                tags = [t.strip() for t in tag_raw.split(",") if t.strip() and not is_date_or_number(t.strip())]
                
                with open(tags_file, "w", encoding="utf-8") as f:
                    json.dump({"tags": tags, "updated_at": now.strftime("%Y-%m-%d %H:%M:%S")}, f, ensure_ascii=False, indent=2)
                send_log_to_hub(f"System: Mid-term memory tags updated successfully ({len(tags)} tags).")
            
            tag_count = 0 
        else:
            default_progress_msg = f"System: Memory cycle in progress ({{count}}/{tag_interval})"
            progress_msg_fmt = log_m.get("memory_cycle_progress", default_progress_msg)
            if "/5)" in progress_msg_fmt:
                progress_msg_fmt = progress_msg_fmt.replace("/5)", f"/{tag_interval})")
            send_log_to_hub(progress_msg_fmt.format(count=tag_count))

        with open(counter_file, "w") as f:
            json.dump({"count": tag_count}, f)

        # --- 6. 履歴ファイルの更新（古い10件を消し、新しい履歴を受け継ぐ） ---
        # [SEARCH:] タグをクリーンアップして保存
        cleaned_history = []
        for entry in remaining_history:
            if isinstance(entry, str):
                entry = re.sub(r'\n\n\[SEARCH:.*?\]', '', entry, flags=re.DOTALL).strip()
            cleaned_history.append(entry)

        with open(history_file, "w", encoding="utf-8") as f:
            json.dump(cleaned_history, f, ensure_ascii=False, indent=2)
        
        send_log_to_hub(lang_data["log_messages"]["memory_update_done"])
        threading.Thread(target=play_sound, args=("down",), daemon=True).start()

    except Exception as e:
        send_log_to_hub(f"Memory Update Error: {e}", is_error=True)

if __name__ == "__main__":
    main()