import os
import json
import uuid
import math
import shutil
import subprocess
import random
import asyncio
import time
import socket
import sys
import base64
import aiohttp
import cv2
import mysql.connector
import folder_paths
import copy
import re
import wave
import zipfile
import io
from aiohttp import web
from server import PromptServer
from dotenv import load_dotenv

try:
    from pythainlp.tokenize import word_tokenize as _pythai_word_tokenize
except ImportError:
    _pythai_word_tokenize = None

# =========================================================================
# CORS Middleware สำหรับ /director_api/* และ /api/*
# =========================================================================
CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, Authorization",
}

@web.middleware
async def director_cors_middleware(request, handler):
    if request.path.startswith("/director_api/") or request.path.startswith("/api/"):
        if request.method == "OPTIONS":
            return web.Response(status=204, headers=CORS_HEADERS)
        response = await handler(request)
        for k, v in CORS_HEADERS.items():
            response.headers[k] = v
        return response
    return await handler(request)

PromptServer.instance.app.middlewares.append(director_cors_middleware)
load_dotenv()
mysql_password= os.getenv("MYSQL_PASSWORD")
DB_CONFIG = {
    "host": "localhost",
    "user": "root",
    "password": mysql_password,
    "database": "ai_director_db",
    "charset": "utf8mb4"
}

WEB_UI_DIR = r"D:\xampp\htdocs\Ad"
UPLOADS_DIR = os.path.join(WEB_UI_DIR, "uploads")
VOICE_REFS_DIR = os.path.join(UPLOADS_DIR, "voice_refs")
F5TTS_INPUT_DIR = r"F:\Sound gen\ComfyUI_windows_portable\ComfyUI\input"

_STT_MODEL = None

def get_db_connection():
    return mysql.connector.connect(**DB_CONFIG)

def get_safe_gemini_client():
    from google import genai
    keys_path = os.path.join(os.path.dirname(__file__), "gemini_keys.json")
    if not os.path.exists(keys_path):
        keys_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "ComfyUI_Product_Research", "gemini_keys.json")

    with open(keys_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    keys = data["api_keys"]
    idx = data.get("current_index", 0) % len(keys)
    api_key = keys[idx]

    data["current_index"] = (idx + 1) % len(keys)
    with open(keys_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)

    return genai.Client(api_key=api_key)

def _get_stt_model():
    global _STT_MODEL
    if _STT_MODEL is None:
        from faster_whisper import WhisperModel
        _STT_MODEL = WhisperModel("small", device="cpu", compute_type="int8")
    return _STT_MODEL

def _transcribe_file_path(audio_path: str) -> str:
    model = _get_stt_model()
    segments, _ = model.transcribe(audio_path, language="th", beam_size=5)
    parts = [seg.text.strip() for seg in segments if getattr(seg, "text", "").strip()]
    return " ".join(parts).strip()

def get_voice_catalog_for_director() -> dict:
    """ดึงข้อมูลคลังเสียงจากตาราง voice_library เพื่อช่วย AI ผู้กำกับเลือกเสียงที่ตรงกับคลังจริง"""
    catalog = {
        "genders": ["male", "female", "unknown"],
        "age_groups": ["child", "teen", "young_adult", "adult", "senior"],
        "emotions": ["weak", "happy", "angry", "sad", "excited", "serious", "funny", "calm"],
        "voices": []
    }
    try:
        conn = get_db_connection()
        ensure_voice_library_table(conn)
        with conn.cursor(dictionary=True) as cur:
            cur.execute("""
                SELECT id, voice_name, gender, age_group, emotion, sample_text, audio_filename
                FROM voice_library
                ORDER BY voice_name ASC, emotion ASC, id DESC
            """)
            rows = cur.fetchall()
        conn.close()

        g_set, a_set, e_set = set(catalog["genders"]), set(catalog["age_groups"]), set(catalog["emotions"])
        for r in rows:
            g = (r.get("gender") or "unknown").strip()
            a = (r.get("age_group") or "adult").strip()
            e = (r.get("emotion") or "weak").strip()
            if g:
                g_set.add(g)
            if a:
                a_set.add(a)
            if e:
                e_set.add(e)
            catalog["voices"].append({
                "id": r.get("id"),
                "voice_name": r.get("voice_name"),
                "gender": g,
                "age_group": a,
                "emotion": e,
                "sample_text": (r.get("sample_text") or "")[:80]
            })
        catalog["genders"] = sorted(g_set)
        catalog["age_groups"] = sorted(a_set)
        catalog["emotions"] = sorted(e_set)
    except Exception as e:
        print("[Voice Catalog Warning]:", e)
    return catalog

# =========================================================================
# Health Check
# =========================================================================
@PromptServer.instance.routes.get("/director_api/health")
async def api_director_health(request):
    try:
        conn = get_db_connection()
        conn.close()
        return web.json_response({"status": "ok", "db": DB_CONFIG["database"]})
    except Exception as e:
        return web.json_response({"status": "error", "error": str(e)}, status=500)

# =========================================================================
# 1. API จัดการบัญชีโซเชียล (สำหรับหน้า 08_accounts.html)
# =========================================================================
@PromptServer.instance.routes.get("/director_api/accounts")
async def api_get_accounts(request):
    try:
        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)
        cursor.execute("SELECT * FROM social_accounts ORDER BY priority ASC, id ASC")
        rows = cursor.fetchall()
        for r in rows:
            if r.get("created_at") is not None:
                r["created_at"] = str(r["created_at"])
        cursor.close()
        conn.close()
        return web.json_response({"accounts": rows})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

@PromptServer.instance.routes.post("/director_api/accounts/save")
async def api_save_account(request):
    try:
        data = await request.json()
        conn = get_db_connection()
        cursor = conn.cursor()

        acc_id = data.get("id")
        if acc_id:
            sql = """
                UPDATE social_accounts 
                SET account_name=%s, platform=%s, email=%s, allowed_categories=%s, priority=%s, max_posts_per_day=%s, is_active=%s
                WHERE id=%s
            """
            val = (
                data["account_name"], data["platform"], data.get("email", ""),
                data.get("allowed_categories", "ALL"), int(data.get("priority", 1)),
                int(data.get("max_posts_per_day", 1)), int(data.get("is_active", 1)), int(acc_id)
            )
        else:
            sql = """
                INSERT INTO social_accounts (account_name, platform, email, allowed_categories, priority, max_posts_per_day, is_active)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
            """
            val = (
                data["account_name"], data["platform"], data.get("email", ""),
                data.get("allowed_categories", "ALL"), int(data.get("priority", 1)),
                int(data.get("max_posts_per_day", 1)), int(data.get("is_active", 1))
            )

        cursor.execute(sql, val)
        conn.commit()
        cursor.close()
        conn.close()
        return web.json_response({"status": "success"})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

@PromptServer.instance.routes.post("/director_api/accounts/delete")
async def api_delete_account(request):
    try:
        data = await request.json()
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM social_accounts WHERE id = %s", (int(data["id"]),))
        conn.commit()
        cursor.close()
        conn.close()
        return web.json_response({"status": "success"})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

# =========================================================================
# 2. API บันทึกและค้นหาข้อมูลสินค้า / Pain Point (สำหรับหน้า 01, 02, 03)
# =========================================================================
@PromptServer.instance.routes.post("/director_api/save_product")
async def api_save_product(request):
    try:
        data = await request.json()
        conn = get_db_connection()
        cursor = conn.cursor()
        sql = """
            INSERT INTO products (category_tag, keyword_or_group, product_name, shop_name, product_url, pain_points_text, review_analysis_text, ad_brief_text)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """
        val = (
            data.get("category_tag", "General"),
            data.get("keyword_or_group", ""),
            data.get("product_name", ""),
            data.get("shop_name", ""),
            data.get("product_url", ""),
            data.get("pain_points_text", ""),
            data.get("review_analysis_text", ""),
            data.get("ad_brief_text", "")
        )
        cursor.execute(sql, val)
        conn.commit()
        new_id = cursor.lastrowid
        cursor.close()
        conn.close()
        return web.json_response({"status": "success", "product_id": new_id})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

@PromptServer.instance.routes.get("/director_api/get_filter_options")
async def api_get_filter_options(request):
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        cursor.execute("SELECT DISTINCT product_name FROM products WHERE product_name != '' ORDER BY product_name ASC")
        products = [r[0] for r in cursor.fetchall()]

        cursor.execute("SELECT DISTINCT shop_name FROM products WHERE shop_name != '' ORDER BY shop_name ASC")
        shops = [r[0] for r in cursor.fetchall()]

        cursor.execute("SELECT DISTINCT keyword_or_group FROM products WHERE keyword_or_group != '' ORDER BY keyword_or_group ASC")
        keywords = [r[0] for r in cursor.fetchall()]

        cursor.close()
        conn.close()
        return web.json_response({"products": products, "shops": shops, "keywords": keywords})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

@PromptServer.instance.routes.post("/director_api/search_products")
async def api_search_products(request):
    try:
        filters = await request.json()
        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)

        query = "SELECT * FROM products WHERE 1=1"
        params = []

        search_txt = (filters.get("search_text") or "").strip()
        if search_txt:
            kw = "%" + search_txt + "%"
            query += " AND (product_name LIKE %s OR keyword_or_group LIKE %s OR shop_name LIKE %s)"
            params.extend([kw, kw, kw])

        if filters.get("product"):
            query += " AND product_name = %s"
            params.append(filters["product"])

        if filters.get("pain_point"):
            query += " AND keyword_or_group = %s"
            params.append(filters["pain_point"])

        if filters.get("shop_name"):
            query += " AND shop_name = %s"
            params.append(filters["shop_name"])

        if filters.get("date_from"):
            query += " AND DATE(created_at) >= %s"
            params.append(filters["date_from"])

        if filters.get("date_to"):
            query += " AND DATE(created_at) <= %s"
            params.append(filters["date_to"])

        query += " ORDER BY created_at DESC LIMIT 100"
        cursor.execute(query, tuple(params))
        rows = cursor.fetchall()
        for r in rows:
            if r.get("created_at") is not None:
                r["created_at"] = str(r["created_at"])

        cursor.close()
        conn.close()
        return web.json_response({"results": rows, "total": len(rows)})
    except Exception as e:
        print("[DB Search Error]:", e)
        return web.json_response({"results": [], "total": 0, "error": str(e)}, status=500)

# =========================================================================
# 3. API แชตถกปัญหาและต่อยอดไอเดีย (สำหรับหน้า 01_pain_point.html)
# =========================================================================
@PromptServer.instance.routes.post("/director_api/chat_research")
async def api_chat_research(request):
    from google.genai import types

    content_type = request.headers.get("Content-Type", "")
    media_bytes = None
    media_mime = None

    if "multipart/form-data" in content_type:
        reader = await request.multipart()
        model_name = "gemini-3.5-flash-lite"
        context_text = ""
        chat_history = []
        user_msg = ""

        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name == "model_name":
                model_name = await part.text()
            elif part.name == "context":
                context_text = await part.text()
            elif part.name == "history":
                chat_history = json.loads(await part.text() or "[]")
            elif part.name == "message":
                user_msg = await part.text()
            elif part.name == "media_file" and part.filename:
                media_mime = part.headers.get("Content-Type", "image/jpeg")
                media_bytes = await part.read()
    else:
        data = await request.json()
        model_name = data.get("model_name", "gemini-3.5-flash-lite")
        context_text = data.get("context", "")
        chat_history = data.get("history", [])
        user_msg = data.get("message", "")

    system_prompt = (
        "คุณคือนักการตลาด Affiliate และผู้กำกับโฆษณาสั้นมืออาชีพ "
        "กำลังช่วยผู้ใช้ถกปัญหา วิเคราะห์รูปภาพ/วิดีโอสินค้า และคิดไอเดียเปิดคลิป (Hook) ให้คนหยุดดู "
        f"ข้อมูลบริบทที่ผู้ใช้มีอยู่ตอนนี้:\n{context_text}"
    )

    conversation_lines = []
    for turn in chat_history[-8:]:
        role_label = "ผู้ใช้" if turn["role"] == "user" else "AI"
        conversation_lines.append(f"{role_label}: {turn['text']}")
    conversation_lines.append(f"ผู้ใช้: {user_msg or 'ช่วยวิเคราะห์รูปภาพ/วิดีโอที่แนบมานี้หน่อย'}")

    contents_payload = ["\n".join(conversation_lines)]
    if media_bytes and media_mime:
        contents_payload.append(
            types.Part.from_bytes(data=media_bytes, mime_type=media_mime)
        )

    last_err = None
    response = None
    for _ in range(3):
        try:
            client = get_safe_gemini_client()
            response = client.models.generate_content(
                model=model_name,
                contents=contents_payload,
                config=types.GenerateContentConfig(
                    system_instruction=system_prompt,
                    temperature=0.7
                )
            )
            break
        except Exception as e:
            last_err = e
            print(f"[Gemini Chat Retry] คีย์นี้ติดปัญหา ({e}) กำลังสลับคีย์ถัดไป...")

    if response is None:
        return web.json_response({"error": f"เรียก Gemini Chat ไม่สำเร็จ: {last_err}"}, status=500)

    return web.json_response({"reply": response.text})

@PromptServer.instance.routes.post("/director_api/analyze_research")
async def api_analyze_research(request):
    from google.genai import types
    data = await request.json()
    mode = data.get("mode", "pain")
    model_name = data.get("model_name", "gemini-3.5-flash-lite")
    user_input = data.get("user_input", "")
    genre = data.get("genre", "ทั่วไป")
    title = data.get("title")
    user_input = data.get("user_input")
    version_num = data.get("verison_num")
    print("mode=", mode)
    if mode == "pain":
        sys_prompt = (
            "คุณคือนักวิจัยพฤติกรรมผู้บริโภคและนักการตลาด Affiliate มืออาชีพในไทย "
            "จงวิเคราะห์โจทย์ปัญหาหรือกลุ่มเป้าหมายนี้ โดยแบ่งคำตอบออกเป็น 2 ส่วนคั่นด้วยคำว่า ===BRIEF_SPLIT=== ดังนี้:\n"
            "ส่วนที่ 1: เจาะลึก Pain Points 4-5 ข้อ + สเปกสินค้าที่แก้ปัญหาได้ + รายการสินค้าที่เกี่ยวข้องและคำค้นหาใน Shopee\n"
            "===BRIEF_SPLIT===\n"
            "ส่วนที่ 2: สรุปเป็นบรีฟพร้อมใช้สำหรับทำคลิปวิดีโอสั้นป้ายยา (เน้นเปิดคลิปด้วยปัญหาใน 3 วินาทีแรก)"
        )
    elif mode == "documentary":
        sys_prompt = (
            "คุณคือผู้เขียนสคริปต์สารคดีสั้นภาษาไทยที่เล่าเรื่องได้กระชับ น่าติดตาม และมีจังหวะเล่าเรื่องเป็นกันเอง "
            f"จงสร้างโครงเรื่องและสคริปต์สารคดีสั้น แนว '{genre or 'ทั่วไป'}' เรื่อง '{title or user_input}' "
            f"สำหรับเวอร์ชัน v{version_num} โดยวางโครงสร้างและจังหวะการเล่าให้ใกล้เคียงกับรูปแบบสคริปต์สารคดีสั้นเล่าที่มาและเบื้องหลัง "
            "โดยกำหนดความยาวรวมโดยประมาณ 100 – 120 วินาที และแบ่งเป็น 5 ช่วงชัดเจน ดังนี้:\n"
            "1. [0:00 - 0:15] เปิดเรื่อง (Hook): ตั้งคำถามหรือเกริ่นปมชวนสงสัย/ที่มาที่น่าสนใจ ดึงความสนใจตั้งแต่ต้น\n"
            "2. [0:15 - 0:40] จุดกำเนิด / จุดเปลี่ยนสำคัญ: เล่าบริบท ยุคสมัย หรือเหตุการณ์/ปัญหาที่เป็นจุดเริ่มต้นของเรื่อง\n"
            "3. [0:40 - 1:05] ที่มา / แก่นสำคัญของเรื่อง: เจาะลึกต้นกำเนิด ความหมาย หรือเหตุผลเบื้องหลังที่ทำให้เกิดสิ่งนั้น\n"
            "4. [1:05 - 1:30] อดีตสู่ปัจจุบัน: เชื่อมโยงความเปลี่ยนแปลง ผู้คน วิถีชีวิต หรือร่องรอยที่ยังหลงเหลืออยู่\n"
            "5. [1:30 - 1:50] สรุปจบ (Outro): สรุปภาพรวมความหมายของเรื่อง และทิ้งท้ายชวนให้ผู้ชมสังเกตหรือสัมผัสเรื่องราวในปัจจุบัน\n\n"
            "กติกาการเขียน:\n"
            "- ในแต่ละช่วงให้ระบุหัวข้อช่วง พร้อมบรรทัด '• ภาพ:' (บรรยายมุมกล้อง ภาพจำลอง หรือภาพตัดสลับ) และ '• เสียงพากย์:' (บทพูดที่อ่านลื่นหู เป็นธรรมชาติ ไม่เยิ่นเย้อ)\n"
            "- เน้นความถูกต้องของข้อเท็จจริงและบริบท หากเป็นข้อมูลท้องถิ่นหรือประวัติศาสตร์ให้เรียบเรียงอย่างระมัดระวังไม่แต่งข้อเท็จจริงขึ้นมาเอง\n"
            "- หากเป็นเวอร์ชันต่อยอด (v2 ขึ้นไป) ให้ปรับมุมมองหรือขยายรายละเอียดให้ต่างจากเวอร์ชันก่อนหน้าตามคำสั่งหรือหมายเหตุ"
        )
    else:
        sys_prompt = (
            "คุณคือนักวิจัยสินค้ากระแส Affiliate มืออาชีพในไทย "
            "จงแนะนำสินค้าที่น่าขายในหมวดหมู่นี้ โดยแบ่งคำตอบออกเป็น 2 ส่วนคั่นด้วยคำว่า ===BRIEF_SPLIT=== ดังนี้:\n"
            "ส่วนที่ 1: รายชื่อสินค้าขายดี 4-5 รายการ + เหตุผลที่ขายง่าย + กลุ่มเป้าหมาย + คำค้นหาใน Shopee\n"
            "===BRIEF_SPLIT===\n"
            "ส่วนที่ 2: สรุปเป็นบรีฟพร้อมใช้สำหรับทำคลิปวิดีโอสั้นป้ายยา"
        )

    last_err = None
    response = None
    for _ in range(3):
        try:
            client = get_safe_gemini_client()
            response = client.models.generate_content(
                model=model_name,
                contents=f"โจทย์: {user_input}",
                config=types.GenerateContentConfig(system_instruction=sys_prompt, temperature=0.6)
            )
            break
        except Exception as e:
            last_err = e
            print(f"[Gemini Retry] คีย์นี้ติดปัญหา ({e}) กำลังสลับคีย์ถัดไป...")

    if response is None:
        return web.json_response({"error": f"เรียก Gemini ไม่สำเร็จ: {last_err}"}, status=500)

    parts = response.text.split("===BRIEF_SPLIT===")
    analysis_text = parts[0].strip()
    brief_text = parts[1].strip() if len(parts) > 1 else analysis_text

    return web.json_response({"analysis": analysis_text, "brief": brief_text})

from aiohttp import web
from server import PromptServer
import json
# =========================================================================
# API วิเคราะห์ลำดับเหตุการณ์ (Timeline Breakdown) สำหรับหน้า Storyboard
# =========================================================================
from aiohttp import web
from server import PromptServer
import json
# 1. รองรับ Preflight Request (OPTIONS) เพื่อแก้ปัญหา CORS
@PromptServer.instance.routes.options("/director_api/analyze-timelines")
async def options_analyze_timelines(request):
    return web.Response(
        status=200,
        headers={
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "POST, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type",
        }
    )

@PromptServer.instance.routes.post("/director_api/analyze_timelines")
@PromptServer.instance.routes.post("/director_api/analyze-timelines")
async def api_analyze_timelines(request):
    try:
        from google.genai import types
        data = await request.json()
        prompt_text = (data.get("prompt") or "").strip()
        
        if not prompt_text:
            return web.json_response({"error": "ไม่พบ Video Motion Prompt สำหรับวิเคราะห์"}, status=400)

        # ปรับ System Prompt ให้ AI สรุปเป็นภาษาไทย "ใครทำอะไรในวินาทีที่เท่าไหร่"
        sys_prompt = (
            "คุณคือผู้กำกับภาพยนตร์สั้นมืออาชีพ "
            "จงอ่านข้อความบรรยายเหตุการณ์ในซีนนี้ แล้วแตกย่อยออกเป็นลำดับเหตุการณ์ตามช่วงเวลา (Timeline Breakdown) "
            "โดยระบุให้ชัดเจนว่า 'ใคร ทำอะไร ในวินาทีที่เท่าไหร่' เป็นภาษาไทยที่กระชับและเห็นภาพชัดเจน "
            "ตัวอย่างรูปแบบที่ต้องการ: \n"
            "- time: '[0-1.5s]', action: 'พระเอกเดินเข้ามาประคองคุณยายเพื่อเตรียมข้ามถนน'\n"
            "- time: '[1.5-3s]', action: 'พระเอกพาคุณยายค่อยๆ เดินข้ามถนนอย่างระมัดระวัง'\n\n"
            "ตอบกลับมาเป็น JSON Format เท่านั้น โดยมีโครงสร้างดังนี้:\n"
            "{\n"
            '  "timelines": [\n'
            '    {"time": "[0-1.5s]", "action": "ข้อความเหตุการณ์..."}, \n'
            '    {"time": "[1.5-3s]", "action": "ข้อความเหตุการณ์..."}\n'
            "  ]\n"
            "}"
        )

        client = get_safe_gemini_client()
        response = client.models.generate_content(
            model="gemini-3.5-flash-lite",
            contents=f"ข้อความเหตุการณ์ในซีนที่ต้องวิเคราะห์:\n{prompt_text}",
            config=types.GenerateContentConfig(
                system_instruction=sys_prompt,
                response_mime_type="application/json",
                temperature=0.3
            )
        )

        raw_txt = response.text.strip()
        if "```" in raw_txt:
            raw_txt = raw_txt.split("```")[1].replace("json", "").strip()

        parsed_data = json.loads(raw_txt)
        return web.json_response({"status": "success", "timelines": parsed_data.get("timelines", [])})

    except Exception as e:
        print("[Analyze Timelines Error]:", e)
        fallback_timelines = [
            {"time": "[0-1.5s]", "action": "เริ่มต้นเหตุการณ์และท่าทางในซีน"},
            {"time": "[1.5-3s]", "action": "ปฏิกิริยาต่อเนื่องและสรุปท้ายซีน"}
        ]
        return web.json_response({"status": "success", "timelines": fallback_timelines})

@PromptServer.instance.routes.post("/director_api/build_timeline_video_prompt")
async def api_build_timeline_video_prompt(request):
    try:
        data = await request.json()
        base_prompt = str(data.get("base_prompt", "")).strip()
        timelines = data.get("timelines") or []
        total_duration = data.get("total_duration", 3)
        voice_mode = str(data.get("voice_mode", "none")).strip()
        model_name = str(data.get("model_name", "gemini-3.5-flash-lite")).strip()
        voice_pct = int(data.get("voice_mix_percent") if data.get("voice_mix_percent") is not None else (0 if voice_mode == "none" else 70))
        voice_pct = max(0, min(100, voice_pct))
        effect_pct = 100 - voice_pct

        timeline_lines = "\n".join(
            f"- {str(t.get('time', '')).strip()}: {str(t.get('action', '')).strip()}"
            for t in timelines
            if str(t.get("time", "")).strip() or str(t.get("action", "")).strip()
        )

        if voice_mode == "character":
            ref_mapping_block = (
                "[Ref Mapping]\n"
                "- Image Ref 1: Scene keyframe in <Picture 1>.\n"
                "- Audio Ref 1: Lip-sync timing reference track.\n"
            )
            voice_rule = (
                "- CRITICAL: The main character moves their lips and jaw naturally in exact lip-sync timing with Audio Ref 1, "
                "displaying expressive facial gestures while performing the actions. "
                "Do NOT include closed mouth or off-screen narrator wording.\n"
            )
            soundscape_rule = (
                "Rich, clearly audible environmental sound effects and realistic foley matching the scene "
                "(such as car engine rumble, road noise, or ambient atmosphere), with no overlapping synthesized speech."
            )
        elif voice_mode == "narrator":
            ref_mapping_block = (
                "[Ref Mapping]\n"
                "- Image Ref 1: Scene keyframe in <Picture 1>.\n"
                "- Audio Ref 1: Off-screen narrator voiceover timing reference (zero on-screen lip-sync).\n"
            )
            voice_rule = (
                "- CRITICAL: Audio Ref 1 is strictly an off-screen narrator voiceover. "
                "Characters visible in the frame keep their mouths completely closed with zero lip movement, "
                "performing only silent physical actions and subtle facial expressions without speaking.\n"
            )
            soundscape_rule = (
                "Rich, clearly audible environmental sound effects and realistic foley matching the scene, "
                "with no synthesized speech."
            )
        else:
            ref_mapping_block = (
                "[Ref Mapping]\n"
                "- Image Ref 1: Scene keyframe in <Picture 1>.\n"
            )
            voice_rule = (
                "- CRITICAL: Silent scene with no Audio Ref 1. "
                "The character maintains a quiet, focused facial expression with steady breathing and natural physical movement.\n"
            )
            soundscape_rule = (
                "Purely environmental ambient soundscape at 100% volume featuring soft car engine hum and gentle wind rushing against the windshield, "
                "with no human vocalization."
            )

        sys_instruction = (
            "You are an expert AI video generation prompt director (MiniMax / Hunyuan / Wan).\n"
            "Your task is to compare the Base Video Prompt with the Edited Timeline Breakdown, "
            "and rewrite the final video prompt in natural, vivid ENGLISH using EXACTLY 4 blocks in this exact order:\n"
            f"{ref_mapping_block}\n"
            "[integrated_multimodal_description]\n"
            "Describe the scene and characters from <Picture 1> with exact timestamp brackets in chronological order until the end of the scene, "
            "like: [0-1.5s] ..., [1.5-2.5s] ..., [2.5-3s] ...\n"
            f"{voice_rule}"
            "[overall_soundscape]\n"
            f"{soundscape_rule}\n"
            "[non_diegetic_music]\n"
            "N/A.\n"
            "Rules:\n"
            "1. STRICTLY prioritize the sequence of events, actions, and exact timestamps from the Edited Timeline Breakdown.\n"
            "2. Preserve visual style, camera lens, lighting, environment, and character details from the Base Video Prompt where they do not conflict with the timeline.\n"
            "3. Output ONLY the final English prompt text with the 4 blocks above. Do not include markdown, explanations, or Thai text.\n"
            "4. Write the entire output strictly in English. NEVER output any Thai characters."
        )

        user_prompt = (
            f"Total Scene Duration: {total_duration}s\n\n"
            f"Base Video Prompt:\n{base_prompt}\n\n"
            f"Edited Timeline Breakdown (PRIMARY TRUTH):\n{timeline_lines}"
        )

        client = get_safe_gemini_client()
        response = client.models.generate_content(
            model=model_name,
            contents=user_prompt,
            config={
                "system_instruction": sys_instruction,
                "temperature": 0.4
            }
        )

        english_prompt = str(response.text or "").strip()

        # ด่านล้างตัวอักษรภาษาไทยออกจาก prompt ก่อนส่งกลับให้ frontend
        import re as _re_tl
        english_prompt = _re_tl.sub(r"\([^)]*[\u0E00-\u0E7F]+[^)]*\)", "(soft ambient environmental sound effects)", english_prompt)
        english_prompt = _re_tl.sub(r"[\u0E00-\u0E7F]+", "", english_prompt).strip()

        return web.json_response({
            "status": "success",
            "english_prompt": english_prompt
        })
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)


# =========================================================================
# 4. API จัดการรูปภาพสินค้าแบบไม่จำกัดจำนวน (สำหรับหน้า 03_scraper.html)
# =========================================================================
@PromptServer.instance.routes.post("/director_api/upload_product_images")
async def api_upload_product_images(request):
    try:
        reader = await request.multipart()
        product_id = None
        saved_files = []

        img_save_dir = os.path.join(UPLOADS_DIR, "products")
        os.makedirs(img_save_dir, exist_ok=True)

        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name == "product_id":
                val = await part.text()
                product_id = int(val)
            elif part.name == "images" and part.filename:
                ext = os.path.splitext(part.filename)[1].lower() or ".jpg"
                new_filename = f"prod_{product_id or 'temp'}_{uuid.uuid4().hex[:8]}{ext}"
                full_path = os.path.join(img_save_dir, new_filename)

                with open(full_path, "wb") as f:
                    while True:
                        chunk = await part.read_chunk()
                        if not chunk:
                            break
                        f.write(chunk)

                web_url = f"/studio/uploads/products/{new_filename}"
                saved_files.append((new_filename, web_url))

        if product_id and saved_files:
            conn = get_db_connection()
            cursor = conn.cursor()
            for fname, wurl in saved_files:
                cursor.execute(
                    "INSERT INTO product_images (product_id, file_name, file_path) VALUES (%s, %s, %s)",
                    (product_id, fname, wurl)
                )
            conn.commit()
            cursor.close()
            conn.close()

        return web.json_response({"status": "success", "uploaded_count": len(saved_files)})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

@PromptServer.instance.routes.get("/director_api/get_product_images")
async def api_get_product_images(request):
    product_id = request.query.get("product_id")
    if not product_id:
        return web.json_response({"images": []})

    try:
        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)
        cursor.execute("SELECT id, file_name, file_path, angle_label FROM product_images WHERE product_id = %s ORDER BY id ASC", (int(product_id),))
        rows = cursor.fetchall()
        cursor.close()
        conn.close()
        return web.json_response({"images": rows})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

@PromptServer.instance.routes.post("/director_api/delete_product_image")
async def api_delete_product_image(request):
    try:
        data = await request.json()
        img_id = int(data["id"])
        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)
        cursor.execute("SELECT file_name FROM product_images WHERE id = %s", (img_id,))
        row = cursor.fetchone()
        if row:
            for base_dir in [UPLOADS_DIR, r"D:\xampp\htdocs\Ad\uploads"]:
                file_on_disk = os.path.join(base_dir, "products", row["file_name"])
                if os.path.exists(file_on_disk):
                    os.remove(file_on_disk)
            cursor.execute("DELETE FROM product_images WHERE id = %s", (img_id,))
            conn.commit()
        cursor.close()
        conn.close()
        return web.json_response({"status": "success"})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

@PromptServer.instance.routes.post("/director_api/update_product_details")
async def api_update_product_details(request):
    try:
        data = await request.json()
        prod_id = int(data["id"])
        conn = get_db_connection()
        cursor = conn.cursor()
        sql = """
            UPDATE products 
            SET shop_name=%s, product_url=%s, review_analysis_text=%s, ad_brief_text=%s
            WHERE id=%s
        """
        val = (
            data.get("shop_name", ""),
            data.get("product_url", ""),
            data.get("review_analysis_text", ""),
            data.get("ad_brief_text", ""),
            prod_id
        )
        cursor.execute(sql, val)
        conn.commit()
        cursor.close()
        conn.close()
        return web.json_response({"status": "success"})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

# =========================================================================
# 5. API สร้างบทโฆษณาแยกซีน & จัดการโปรเจกต์วิดีโอ (สำหรับหน้า 04_director.html)
# =========================================================================
@PromptServer.instance.routes.post("/director_api/generate_director_script")
async def api_generate_director_script(request):
    #import aiohttp
    import json

    from google.genai import types
    data = await request.json()
    clip_mode = data.get("clip_mode", "presenter_speak").strip()
    model_name = data.get("model_name", "gemini-3.5-flash-lite")
    
    ad_brief = data.get("ad_brief", "")
    style_preset = data.get("style_preset", "1970s-1980s Action Comedy")
    scene_count = int(data.get("scene_count", 4))

    voice_cat = get_voice_catalog_for_director()

    sys_prompt = (
        "คุณคือผู้กำกับภาพยนตร์โฆษณาสั้นมืออาชีพในประเทศไทย เชี่ยวชาญการทำโฆษณาสไตล์ย้อนยุค 70s-90s และคลิปป้ายยาที่คนหยุดดู "
        "จงเขียนบทโฆษณาจากบรีฟและภาพตัวละครที่ได้รับ โดยส่งผลลัพธ์กลับมาเป็น JSON เท่านั้น ตามโครงสร้างนี้:\n"
        "{\n"
        '  "project_title": "ชื่อโปรเจกต์คลิปสั้น",\n'
        '  "suggested_character": {\n'
        '    "name": "ชื่อตัวละครแนะนำที่เข้ากับสินค้าและยุคสมัย",\n'
        '    "description_en": "คำบรรยายลักษณะหน้าตา ทรงผม เสื้อผ้า และบุคลิกของตัวละครเป็นภาษาอังกฤษละเอียด",\n'
        '    "description_th": "คำบรรยายลักษณะตัวละครเป็นภาษาไทยสั้นๆ เข้าใจง่าย"\n'
        '  },\n'
        '  "platform_safety": "ระบุว่าคลิปนี้ปลอดภัยสำหรับลงแพลตฟอร์มไหนบ้าง (TikTok / Facebook Reels / Shopee Video / YouTube Shorts) และข้อควรระวัง",\n'
        '  "full_voiceover": "บทพากย์เสียงรวมทั้งหมดตั้งแต่ต้นจนจบ (สำหรับส่งเข้า F5-TTS)",\n'
        '  "music_prompt_full": "Upbeat energetic 1980s retro synth-pop action comedy instrumental, punchy bassline, 120 BPM",\n'
        '  "scenes": [\n'
        '    {\n'
        '      "scene_no": 1,\n'
        '      "duration_sec": 3,\n'
        '      "camera_angle": "ระบุมุมมองตัวละครและมุมกล้องที่เลือกจาก Character Sheet เช่น Front Close-Up",\n'
        '      "voiceover": "คำพูดพากย์เฉพาะซีนนี้ (ห้ามยาวเกิน 40 ตัวอักษร)",\n'
        '      "voiceover_segments": [\n'
        '        {"cut": "1A", "speaker": "ผู้บรรยาย", "sfx": "ตึ๊ง!", "text": "ตัวอย่าง บท พูด สั้นๆ"}\n'
        '      ],\n'
        '      "voice_recommendation": {\n'
        '        "gender": "ค่าเพศที่ตรงกับคลัง เช่น male / female",\n'
        '        "age_group": "ช่วงวัยที่ตรงกับคลัง เช่น adult / young_adult / senior",\n'
        '        "emotion": "อารมณ์ที่ตรงกับคลัง เช่น happy / angry / sad / excited / serious / funny / calm / weak",\n'
        '        "voice_name": "ชื่อเสียงจากคลังที่เข้ากับบทซีนนี้มากที่สุด"\n'
        '      },\n'
        '      "image_prompt": "Prompt ภาษาอังกฤษละเอียดสำหรับสร้างภาพนิ่งเฟรมแรก",\n'
        '      "video_prompt": "[Ref Mapping] - Image Ref 1: Main character in <Picture 1> - Audio Ref 1: Character\'s dialogue voice track for lip-sync. [integrated_multimodal_description] <shot type, camera movement, and character action/expression based on the story>. He/She speaks the dialogue from Audio Ref 1 with natural facial movements and precise lip-sync. <post-dialogue stillness without smiling, lighting, and film grain matching the scene>. [overall_soundscape] <diegetic ambient noise and foley matching the scene>. [non_diegetic_music] N/A.",\n'
        '      "music_prompt": "Tense dramatic percussion building up to comedic triumphant synth hit, 120 BPM"\n'
        '    }\n'
        '  ]\n'
        "}\n\n"
        "กฎการเขียน image_prompt (สำคัญมากสำหรับโมเดล Qwen Image 2.1 Multi-Reference):\n"
        "- ให้ใช้แท็ก <image1> แทนตัวละครหลัก และ <image2> แทนตัวสินค้าเสมอ\n"
        "- หากซีนนั้นมีทั้งตัวละครและสินค้า ให้ขึ้นต้นประโยคด้วย 'Combine the character from <image1> and the product from <image2> into one scene:' ตามด้วยท่าทาง มุมกล้อง และบรรยากาศของซีนนั้น\n"
        "- หากซีนนั้นเน้นเฉพาะตัวละคร ให้ขึ้นต้นด้วย 'Using the exact character from <image1>:'\n"
        "- หากซีนนั้นเน้นโคลสอัพเฉพาะตัวสินค้า ให้ขึ้นต้นด้วย 'Close-up shot of the exact product from <image2>:'\n"
        "กฎการเขียน video_prompt (บังคับใช้โครงสร้าง 4 ส่วนนี้เป็นภาษาอังกฤษเสมอ และปรับเนื้อหาตามเนื้อเรื่องจริงจาก ad_brief):\n"
        "- ทุกซีนต้องเรียงโครงสร้างตามนี้เป๊ะๆ:\n"
        "  [Ref Mapping] ... [integrated_multimodal_description] ... [overall_soundscape] ... [non_diegetic_music] N/A.\n"
        "- ส่วน [Ref Mapping]:\n"
        "  * ใส่ '- Image Ref 1: Main character in <Picture 1>' (หากซีนนั้นมีสินค้าด้วยให้เพิ่ม '- Image Ref 2: Product in <Picture 2>' หรือหากเป็นโหมด product_only ให้ใช้เฉพาะ '- Image Ref 1: Product in <Picture 1>')\n"
        "  * หากซีนนั้นมีบทพูด ให้ต่อท้ายด้วย '- Audio Ref 1: Character's dialogue voice track for lip-sync.' (หากไม่มีบทพูด ห้ามใส่บรรทัดนี้)\n"
        "- ส่วน [integrated_multimodal_description]:\n"
        "  * บรรยายขนาดภาพและให้ตัวละครพูดก่อน แล้วค่อยบรรยายการเคลื่อนกล้องและท่าทางและอารมณ์ของตัวละครที่เกิดขึ้น **พร้อมกันทันทีกับการเริ่มพูด** (ห้ามเขียนแยกให้ตัวละครทำแอ็กชันจนเสร็จก่อนแล้วค่อยพูด)\n"
        "  * หากซีนนั้นมีบทพูด ให้ผสานประโยคนี้เข้ากับการกระทำทันทีด้วยคำเชื่อม 'while' หรือ 'Simultaneously' เช่น: 'The character speaking the dialogue from Audio Ref 1 with natural facial movements and precise lip-sync while immediately  [ทำท่าทางตามเนื้อเรื่อง เช่น runs forward / holds up the product] ' และต่อด้วยจังหวะหลังพูดจบที่ตัวละครคงสีหน้าตามบทโดยถ้าไม่ได้สั่งให้ยิ้มให้ลงท้ายประโยคว่า 'Post-dialogue stillness seriously'  พร้อมบรรยายแสงและฟิล์มเกรนของฉาก\n"
        "  * หากซีนนั้นไม่มีบทพูด (หรือเป็นโหมด presenter_action / product_only) ห้ามใส่คำสั่งลิปซิงค์ ให้บรรยายเฉพาะการเคลื่อนไหว แอ็กชัน แสง และฟิล์มเกรนตามเนื้อเรื่อง\n"
        "- ส่วน [overall_soundscape]:\n"
        "  * บรรยายเสียงบรรยากาศและเสียงเอฟเฟกต์ (Foley/SFX) ที่เกิดขึ้นจริงในฉากตามเนื้อเรื่องของซีนนั้นเป็นภาษาอังกฤษ\n"
        "- ส่วน [non_diegetic_music]:\n"
        "  * ให้ใส่ 'N/A.' เสมอ\n"
        "กฎเพิ่มเติมสำหรับการแบ่งซีน ลักษณะคลิป และพรอมต์ดนตรี:\n"
        "- กติกาการแบ่งซีนและบทพูด: ให้แบ่งซีนตามจังหวะภาพและอารมณ์ของเรื่อง ไม่ต้องฝืนตัดซีนภาพถี่ๆ ตามความยาวบทพูด แต่ให้ซอยบทพูดในซีนนั้นออกเป็นบทย่อย (voiceover_segments) เรียงตามรหัส 1A, 1B, 1C... ไปเรื่อยๆ\n"
        "- โครงสร้างแต่ละรายการใน voiceover_segments: ให้แยกเป็น object ที่มีฟิลด์ชัดเจน ได้แก่ \"cut\" (รหัสคัต เช่น \"1A\"), \"speaker\" (ชื่อตัวละครหรือผู้บรรยาย), \"sfx\" (เสียงเอฟเฟกต์ถ้ามี เช่น \"ตึ๊ง!\" หรือค่าว่าง \"\") และ \"text\" (เฉพาะบทพูดที่จะให้ F5-TTS อ่านออกเสียงจริง ๆ)\n"
        "- ห้ามใส่รหัสคัต (เช่น 1A:, 1B:), ชื่อตัวละคร หรือเอฟเฟกต์ในวงเล็บ (เช่น [ตึ๊ง!]) ลงในฟิลด์ \"text\" โดยเด็ดขาด และห้ามลากข้อความของคัตถัดไปมาปนกัน\n"
        "- ความยาวของ \"text\" ในแต่ละท่อนควรอยู่ราว 20-30 ตัวอักษร (รวมช่องว่างและเครื่องหมายวรรคตอน) โดยเว้นวรรคระหว่างคำสั้นๆ หรือพยางค์ตามจังหวะการพูดเพื่อให้ F5-TTS อ่านได้ชัดเจน เช่น:\n"
        "  * {\"cut\": \"1A\", \"speaker\": \"ผู้บรรยาย\", \"sfx\": \"ตึ๊ง!\", \"text\": \"อ๊ะ แย่ แล้ว วิ่ง หนี สำนัก มาร\"}\n"
        "  * {\"cut\": \"1B\", \"speaker\": \"มาร\", \"sfx\": \"\", \"text\": \"หน้าอก กระแทก เจ็บ จี๊ด\"}\n"
        f"- ลักษณะของคลิป (โหมดที่เลือก: {clip_mode}):\n"
        "  * หากเป็น 'presenter_speak': ให้มีพรีเซ็นเตอร์ตัวละครหลักในฉาก และเขียนบทพูดลงใน voiceover_th ตามปกติ\n"
        "  * หากเป็น 'presenter_action': ให้มีพรีเซ็นเตอร์แสดงท่าทางและอารมณ์อย่างเดียว ห้ามพูด (ให้ voiceover_th เป็นค่าว่าง \"\" และเน้นท่าทางใน video_prompt)\n"
        "  * หากเป็น 'product_only': ให้แสดงเฉพาะภาพสินค้าและเอฟเฟกต์ในฉาก ห้ามมีคนหรือพรีเซ็นเตอร์โผล่ใน image_prompt เด็ดขาด (ให้ขึ้นต้น image_prompt ด้วย 'Close-up shot of the exact product from <image2>:' เสมอ)\n"
        "- หากสไตล์ที่เลือกเกี่ยวข้องกับ 'ซีรีส์จีนทะลุมิติ' หรือ 'ระบบไอเทมแก้วิกฤต': ให้เขียนเนื้อเรื่องแนวตัวเอกทะลุมิติเข้ามาเจอสถานการณ์คับขัน แล้วมีเสียงแจ้งเตือน '[ติ๊ง! ระบบเปิดใช้งาน...]' ส่งสินค้านี้มาเป็นไอเทมวิเศษช่วยแก้วิกฤตและพลิกสถานการณ์แบบสะใจ\n"
        "- พรอมต์ดนตรี (MiniMax Music): ให้สร้างฟิลด์ 'music_prompt_full' (คำสั่งภาษาอังกฤษสำหรับสร้างเพลงประกอบรวมทั้งคลิป เช่น แนวเพลง, อารมณ์, เครื่องดนตรี, BPM) ในระดับบนสุดของ JSON และสร้างฟิลด์ 'music_prompt' (พรอมต์เพลงประกอบเฉพาะซีนนั้น) เพิ่มเข้าไปในออบเจกต์ของแต่ละซีนใน 'scenes' ด้วย\n"
        "- การแนะนำเสียงประจำซีน (voice_recommendation): ให้เลือก gender, age_group, emotion และ voice_name ให้สอดคล้องกับคลังเสียงที่มีอยู่จริงมากที่สุด\n"
        
    )
    sys_prompt += f"""
        สำคัญมาก (CRITICAL):
        - คุณต้องสร้าง array "scenes" ให้มีจำนวนครบทั้งหมด {scene_count} ซีนพอดี (ห้ามสร้างแค่ 1 ซีน, ห้ามขาด, ห้ามเกิน)
        - ต้องมีครบตั้งแต่ scene 1, 2, ... จนถึง scene {scene_count}
        """
    print(sys_prompt)
    user_prompt = (
        f"สไตล์โฆษณา: {style_preset}\nจำนวนซีนที่ต้องการ: {scene_count} ซีน (ซีนละ 2-3 วินาที)\n\nบรีฟสินค้า:\n{ad_brief}"
        "\n\nข้อมูลคลังเสียงที่มีอยู่จริงในระบบ (ให้เลือก voice_recommendation ให้ตรงกับตัวเลือกเหล่านี้):\n"
        + json.dumps(voice_cat, ensure_ascii=False)
    )

    last_err = None
    response = None
    for _ in range(3):
        try:
            client = get_safe_gemini_client()
            response = client.models.generate_content(
                model=model_name,
                contents=user_prompt,
                config=types.GenerateContentConfig(
                    system_instruction=sys_prompt,
                    response_mime_type="application/json",
                    temperature=0.7
                )
            )
            break
        except Exception as e:
            last_err = e
            print(f"[Director Script Retry] คีย์นี้ติดปัญหา ({e}) กำลังสลับคีย์ถัดไป...")

    if response is None:
        return web.json_response({"error": f"สร้างบทไม่สำเร็จ: {last_err}"}, status=500)

    script_json = json.loads(response.text)
    return web.json_response({"status": "success", "script": script_json})


@PromptServer.instance.routes.post("/director_api/save_video_project")
async def api_save_video_project(request):
    try:
        data = await request.json()
        conn = get_db_connection()
        cursor = conn.cursor()
        proj_oreint =data.get("oreint")
        print(f"oreint=", proj_oreint)
        cursor.execute("SHOW COLUMNS FROM video_projects")
        existing_cols = {row[0] for row in cursor.fetchall()}
        for col_name, col_type in [
            ("full_voiceover", "TEXT"),
            ("platform_safety", "TEXT"),
            ("style_preset", "VARCHAR(255)"),
            ("script_json", "LONGTEXT"),
            ("status", "VARCHAR(50) DEFAULT 'draft'"),
            ("oreint", "VARCHAR(20) DEFAULT 'portriat'")
        ]:
            if col_name not in existing_cols:
                cursor.execute(f"ALTER TABLE video_projects ADD COLUMN {col_name} {col_type}")

        proj_id = data.get("project_id")
        proj_status = data.get("status") or data.get("script_json", {}).get("status") or "draft"
        proj_oreint =data.get("oreint")

        if proj_id:
            sql = """
                UPDATE video_projects 
                SET project_name=%s, style_preset=%s, script_json=%s, full_voiceover=%s, platform_safety=%s, status=%s, oreint=%s
                WHERE id=%s
            """
            val = (
                data.get("project_name", "Untitled Project"),
                data.get("style_preset", ""),
                json.dumps(data.get("script_json", {}), ensure_ascii=False),
                data.get("full_voiceover", ""),
                data.get("platform_safety", ""),
                proj_status,
                proj_oreint,
                int(proj_id)
            )
            cursor.execute(sql, val)
            conn.commit()
            new_id = int(proj_id)
        else:
            unique_code = f"V-{uuid.uuid4().hex[:8].upper()}"
            if "project_code" in existing_cols:
                sql = """
                    INSERT INTO video_projects (project_code, product_id, project_name, style_preset, script_json, full_voiceover, platform_safety, status, oreint)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """
                val = (
                    unique_code,
                    data.get("product_id") or None,
                    data.get("project_name", "Untitled Project"),
                    data.get("style_preset", ""),
                    json.dumps(data.get("script_json", {}), ensure_ascii=False),
                    data.get("full_voiceover", ""),
                    data.get("platform_safety", ""),
                    proj_status,
                    proj_oreint
                )
            else:
                sql = """
                    INSERT INTO video_projects (product_id, project_name, style_preset, script_json, full_voiceover, platform_safety, status, oreint)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                """
                val = (
                    data.get("product_id") or None,
                    data.get("project_name", "Untitled Project"),
                    data.get("style_preset", ""),
                    json.dumps(data.get("script_json", {}), ensure_ascii=False),
                    data.get("full_voiceover", ""),
                    data.get("platform_safety", ""),
                    proj_status,
                    proj_oreint
                )
            cursor.execute(sql, val)
            conn.commit()
            new_id = cursor.lastrowid


        cursor.close()
        conn.close()
        return web.json_response({"status": "success", "project_id": new_id})
    except Exception as e:
        print("[Save Video Project Error]:", e)
        return web.json_response({"error": str(e)}, status=500)

@PromptServer.instance.routes.get("/director_api/get_latest_video_project")
async def api_get_latest_video_project(request):
    product_id = request.query.get("product_id")
    if not product_id:
        return web.json_response({"project": None})

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    cursor.execute(
        "SELECT * FROM video_projects WHERE product_id = %s ORDER BY id DESC LIMIT 1",
        (int(product_id),)
    )
    row = cursor.fetchone()
    cursor.close()
    conn.close()

    if row:
        if row.get("created_at") is not None:
            row["created_at"] = str(row["created_at"])
        if row.get("script_json"):
            try:
                row["script_json"] = json.loads(row["script_json"])
            except Exception:
                pass
    return web.json_response({"project": row})

@PromptServer.instance.routes.get("/director_api/get_product_video_projects")
async def api_get_product_video_projects(request):
    product_id = request.query.get("product_id")
    if not product_id:
        return web.json_response({"projects": []})

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    cursor.execute(
        "SELECT * FROM video_projects WHERE product_id = %s ORDER BY id DESC",
        (int(product_id),)
    )
    rows = cursor.fetchall()
    cursor.close()
    conn.close()

    for r in rows:
        if r.get("created_at") is not None:
            r["created_at"] = str(r["created_at"])
        if r.get("script_json"):
            try:
                r["script_json"] = json.loads(r["script_json"])
            except Exception:
                pass
    return web.json_response({"projects": rows})

@PromptServer.instance.routes.get("/director_api/get_video_projects")
async def api_get_video_projects(request):
    try:
        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)
        cursor.execute("SELECT id, project_name, style_preset, script_json, full_voiceover, platform_safety, created_at, oreint FROM video_projects ORDER BY id DESC LIMIT 30")
        rows = cursor.fetchall()
        for r in rows:
            if r.get("created_at") is not None:
                r["created_at"] = str(r["created_at"])
        cursor.close()
        conn.close()
        return web.json_response({"status": "success", "projects": rows})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

@PromptServer.instance.routes.post("/director_api/generate_suggested_character")
async def api_generate_suggested_character(request):
    data = await request.json()
    char_desc = data.get("char_prompt", "")
    style_preset = data.get("style_preset", "1970s-1980s Thai Action Comedy")

    en_prompt = f"raw candid studio portrait photograph of a real Thai actor, empty hands, standing straight, plain neutral studio background, {char_desc}, {style_preset}, 35mm film photography"
    try:
        client = get_safe_gemini_client()
        t_res = client.models.generate_content(
            model="gemini-3.5-flash-lite",
            contents=(
                f"แปลงคำบรรยายตัวละครนี้เป็น Prompt ภาษาอังกฤษสำหรับสร้างภาพถ่ายนักแสดงคนจริง (Real human actor studio casting portrait, NOT cartoon/3D) "
                f"กฎเหล็ก: ห้ามมีสิ่งของ อุปกรณ์ กระเป๋า หรือสินค้าใดๆ อยู่ในมือหรือบนตัวเด็ดขาด (empty hands, no props, no bags, no gadgets) "
                f"ยืนตัวตรงครึ่งตัว พื้นหลังสตูดิโอสีเทาเรียบ สไตล์ภาพยนตร์ฟิล์ม 35mm ยุค {style_preset} "
                f"ตอบเฉพาะ Prompt ภาษาอังกฤษล้วน:\n{char_desc}"
            )
        )
        if t_res and t_res.text:
            en_prompt = t_res.text.strip()
    except Exception:
        pass

    wf_path = os.path.join(WEB_UI_DIR, "workflows", "char_flux_api.json")
    with open(wf_path, "r", encoding="utf-8") as f:
        workflow = json.load(f)

    clip_files = folder_paths.get_filename_list("clip")
    t5_files = [c for c in clip_files if "t5xxl" in c.lower()]
    if t5_files:
        workflow["11"]["inputs"]["clip_name2"] = t5_files[0]

    workflow["6"]["inputs"]["text"] = (
        f"raw photorealistic 35mm film casting portrait of a real human actor, empty hands, arms relaxed at sides, "
        f"no props, no bags, no objects, plain clean studio wall background, {en_prompt}"
    )
    workflow["25"]["inputs"]["noise_seed"] = random.randint(1, 999999999999)

    save_dir = os.path.join(UPLOADS_DIR, "characters")
    os.makedirs(save_dir, exist_ok=True)
    new_filename = f"char_flux_{uuid.uuid4().hex[:8]}.png"
    dst_path = os.path.join(save_dir, new_filename)

    comfy_base = "http://localhost:8188"
    async with aiohttp.ClientSession() as session:
        async with session.post(f"{comfy_base}/prompt", json={"prompt": workflow}) as resp:
            res_json = await resp.json()
            if "error" in res_json:
                return web.json_response({"error": str(res_json["error"])}, status=400)
            prompt_id = res_json["prompt_id"]

        for _ in range(300):
            await asyncio.sleep(1.5)
            async with session.get(f"{comfy_base}/history/{prompt_id}") as h_resp:
                hist = await h_resp.json()
                if prompt_id in hist:
                    outputs = hist[prompt_id].get("outputs", {})
                    if "9" in outputs and outputs["9"].get("images"):
                        img_info = outputs["9"]["images"][0]
                        src_output = os.path.join(folder_paths.get_output_directory(), img_info.get("subfolder", ""), img_info["filename"])
                        if os.path.exists(src_output):
                            shutil.copy2(src_output, dst_path)
                            return web.json_response({
                                "status": "success",
                                "file_name": new_filename,
                                "image_url": f"/studio/uploads/characters/{new_filename}",
                                "char_prompt": char_desc
                            })

    return web.json_response({"error": "หมดเวลารอการสร้างภาพตัวละครจาก ComfyUI"}, status=504)

@PromptServer.instance.routes.post("/director_api/save_generated_character")
async def api_save_generated_character(request):
    try:
        data = await request.json()
        char_name = (data.get("char_name") or "ตัวละครแนะนำจาก AI").strip()
        char_prompt = (data.get("char_prompt") or "").strip()
        file_name = data.get("file_name", "")
        file_path = f"/studio/uploads/characters/{file_name}"

        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO characters (char_name, char_prompt, file_name, file_path) VALUES (%s, %s, %s, %s)",
            (char_name, char_prompt, file_name, file_path)
        )
        conn.commit()
        new_id = cursor.lastrowid
        cursor.close()
        conn.close()
        return web.json_response({"status": "success", "character_id": new_id})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

@PromptServer.instance.routes.get("/director_api/get_characters")
async def api_get_characters(request):
    try:
        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS characters (
                id INT AUTO_INCREMENT PRIMARY KEY,
                char_name VARCHAR(150) NOT NULL,
                char_prompt TEXT,
                file_name VARCHAR(255) NOT NULL,
                file_path TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            ) ENGINE=InnoDB
        """)
        cursor.execute("SELECT id, char_name, char_prompt, file_name, file_path FROM characters ORDER BY id DESC")
        rows = cursor.fetchall()
        cursor.close()
        conn.close()
        return web.json_response({"status": "success", "characters": rows})
    except Exception as e:
        print("[Get Characters Error]:", e)
        return web.json_response({"status": "error", "characters": [], "error": str(e)}, status=500)

@PromptServer.instance.routes.post("/director_api/upload_character")
async def api_upload_character(request):
    try:
        reader = await request.multipart()
        char_name = "ตัวละครไม่มีชื่อ"
        char_prompt = ""
        saved_filename = None
        web_url = None

        img_save_dir = os.path.join(UPLOADS_DIR, "characters")
        os.makedirs(img_save_dir, exist_ok=True)

        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name == "char_name":
                char_name = (await part.text()).strip() or char_name
            elif part.name == "char_prompt":
                char_prompt = (await part.text()).strip()
            elif part.name == "char_image" and part.filename:
                ext = os.path.splitext(part.filename)[1].lower() or ".jpg"
                saved_filename = f"char_{uuid.uuid4().hex[:8]}{ext}"
                full_path = os.path.join(img_save_dir, saved_filename)
                with open(full_path, "wb") as f:
                    while True:
                        chunk = await part.read_chunk()
                        if not chunk:
                            break
                        f.write(chunk)
                web_url = f"/studio/uploads/characters/{saved_filename}"

        if not saved_filename:
            return web.json_response({"error": "กรุณาแนบไฟล์รูปภาพตัวละคร"}, status=400)

        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO characters (char_name, char_prompt, file_name, file_path) VALUES (%s, %s, %s, %s)",
            (char_name, char_prompt, saved_filename, web_url)
        )
        conn.commit()
        new_id = cursor.lastrowid
        cursor.close()
        conn.close()

        return web.json_response({"status": "success", "character_id": new_id})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

@PromptServer.instance.routes.post("/director_api/delete_character")
async def api_delete_character(request):
    try:
        data = await request.json()
        char_id = int(data["id"])
        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)
        cursor.execute("SELECT file_name FROM characters WHERE id = %s", (char_id,))
        row = cursor.fetchone()
        if row:
            file_on_disk = os.path.join(UPLOADS_DIR, "characters", row["file_name"])
            if os.path.exists(file_on_disk):
                os.remove(file_on_disk)
            cursor.execute("DELETE FROM characters WHERE id = %s", (char_id,))
            conn.commit()
        cursor.close()
        conn.close()
        return web.json_response({"status": "success"})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

# =========================================================================
# 8. API สั่งเจนภาพนิ่งแต่ละซีนผ่าน Flux.1 Kontext Multi-Reference
# =========================================================================
@PromptServer.instance.routes.post("/director_api/generate_scene_image")
async def api_generate_scene_image(request):
    scene_ori = ""
    try:
        data = await request.json()
        image_prompt = data.get("image_prompt", "").strip()
        ref_images = data.get("ref_images", [])
        char_images = data.get("char_images", [])
        prop_images = data.get("prop_images", [])
        location_images = data.get("location_images", [])
        client_id = data.get("client_id", "").strip()

        storyboard_grid_url = data.get("storyboard_grid_url", "").strip()
        scene_index = int(data.get("scene_index", -1))
        scene_ori = data.get("ori")
        print(f"ori=", scene_ori)
        total_scenes = int(data.get("total_scenes", 0))

        if not image_prompt:
            return web.json_response({"error": "กรุณาระบุ Image Prompt ก่อนสร้างภาพครับ"}, status=400)

        comfy_input_dir = folder_paths.get_input_directory()
        active_slots = []

        for c_name in char_images:
            if len(active_slots) >= 3:
                break
            src1 = os.path.join(UPLOADS_DIR, "characters", c_name)
            src2 = os.path.join(folder_paths.get_output_directory(), c_name)
            src_found = src1 if os.path.exists(src1) else (src2 if os.path.exists(src2) else "")
            if src_found:
                shutil.copy2(src_found, os.path.join(comfy_input_dir, c_name))
                active_slots.append((c_name, "the main character (use ONLY this person's exact face, hairstyle, and identity)"))

        for p_name in ref_images:
            if len(active_slots) >= 3:
                break
            src = os.path.join(UPLOADS_DIR, "products", p_name)
            if os.path.exists(src):
                shutil.copy2(src, os.path.join(comfy_input_dir, p_name))
                active_slots.append((p_name, "the featured product item ONLY (put this product onto the character, ignore any model face in this image)"))

        for pr_name in prop_images:
            if len(active_slots) >= 3:
                break
            src = os.path.join(UPLOADS_DIR, "props", pr_name)
            if os.path.exists(src):
                shutil.copy2(src, os.path.join(comfy_input_dir, pr_name))
                active_slots.append((pr_name, "the scene prop item"))

        for loc_name in location_images:
            if len(active_slots) >= 3:
                break
            src = os.path.join(UPLOADS_DIR, "locations", loc_name)
            if os.path.exists(src):
                shutil.copy2(src, os.path.join(comfy_input_dir, loc_name))
                active_slots.append((loc_name, "the background location environment"))

        cropped_panel_name = ""
        if storyboard_grid_url and scene_index >= 0 and total_scenes > 0 and len(active_slots) < 3:
            grid_fname = os.path.basename(storyboard_grid_url.split("?")[0])
            grid_path = os.path.join(UPLOADS_DIR, "scenes", grid_fname)
            if os.path.exists(grid_path):
                try:
                    from PIL import Image
                    with Image.open(grid_path) as im_grid:
                        gw, gh = im_grid.size
                        panel_w = gw / total_scenes
                        left = int(scene_index * panel_w)
                        right = int((scene_index + 1) * panel_w)
                        pad = int(panel_w * 0.03)
                        panel_crop = im_grid.crop((max(0, left + pad), 0, min(gw, right - pad), gh))
                        cropped_panel_name = f"panel_{scene_index}_{uuid.uuid4().hex[:6]}.png"
                        panel_crop.save(os.path.join(comfy_input_dir, cropped_panel_name))
                        active_slots.append((cropped_panel_name, "the exact camera framing, shot distance, and character pose sketch to follow"))
                except Exception as crop_err:
                    print("Crop storyboard panel warning:", crop_err)

        wf_path = os.path.join(WEB_UI_DIR, "workflows", "scene_flux_api.json")
        with open(wf_path, "r", encoding="utf-8") as f:
            workflow = json.load(f)

        fallback_img = active_slots[0][0] if active_slots else ""
        if not fallback_img:
            in_files = [fn for fn in os.listdir(comfy_input_dir) if fn.lower().endswith((".png", ".jpg", ".jpeg"))]
            fallback_img = in_files[0] if in_files else "example.png"

        for nid in ["470", "901", "903"]:
            if nid in workflow and isinstance(workflow[nid].get("inputs"), dict) and "image" in workflow[nid]["inputs"]:
                workflow[nid]["inputs"]["image"] = fallback_img

        role_hints = []
        if "510" in workflow and isinstance(workflow["510"].get("inputs"), dict):
            inps_510 = workflow["510"]["inputs"]
            for k in ["images.image_1", "images.image_2", "images.image_3"]:
                if k in inps_510:
                    del inps_510[k]

            node_map = [
                ("470", "images.image_1", "<image1>"),
                ("901", "images.image_2", "<image2>"),
                ("903", "images.image_3", "<image3>"),
            ]
            for idx_s, (fname, r_desc) in enumerate(active_slots):
                nid, slot_key, tag_name = node_map[idx_s]
                if nid in workflow and isinstance(workflow[nid].get("inputs"), dict) and "image" in workflow[nid]["inputs"]:
                    workflow[nid]["inputs"]["image"] = fname
                    inps_510[slot_key] = [nid, 0]
                    role_hints.append(f"{tag_name} is {r_desc}")

        legend = ("Reference guide: " + ", ".join(role_hints) + ". ") if role_hints else ""
        final_prompt = f"{legend}{image_prompt}"

        if cropped_panel_name and active_slots:
            panel_tag = f"<image{len(active_slots)}>"
            final_prompt = (
                f"Using the exact camera framing, character pose, shot distance, and composition from the pencil sketch in {panel_tag}, "
                f"render a realistic 35mm film photograph of the exact person from <image1> wearing/using <image2>. "
                f"{final_prompt}"
            )

        for nid, node in workflow.items():
            ctype = node.get("class_type", "")
            inputs = node.get("inputs", {})
            title = node.get("_meta", {}).get("title", "").lower()
            if "neg" not in title:
                if ctype == "PrimitiveStringMultiline" and "value" in inputs:
                    inputs["value"] = final_prompt
                elif ctype == "CLIPTextEncode" and "text" in inputs:
                    inputs["text"] = final_prompt
            if ctype == "RandomNoise" and "noise_seed" in inputs:
                inputs["noise_seed"] = random.randint(1, 999999999999)
            elif ctype == "KSampler" and "seed" in inputs:
                inputs["seed"] = random.randint(1, 999999999999)

        if "505" in workflow and isinstance(workflow["505"].get("inputs"), dict):
            if scene_ori == "portrait":
                workflow["505"]["inputs"]["width"] = 768
                workflow["505"]["inputs"]["height"] = 1344
            elif scene_ori == "landscape":
                workflow["505"]["inputs"]["width"] = 1344
                workflow["505"]["inputs"]["height"] = 768
            
                
           

        save_dir = os.path.join(UPLOADS_DIR, "scenes")
        os.makedirs(save_dir, exist_ok=True)
        out_fname = f"scene_{uuid.uuid4().hex[:8]}.png"
        dst_path = os.path.join(save_dir, out_fname)

        comfy_payload = {"prompt": workflow}
        if client_id:
            comfy_payload["client_id"] = client_id

        comfy_base = "http://localhost:8188"
        async with aiohttp.ClientSession() as session:
            async with session.post(f"{comfy_base}/prompt", json=comfy_payload) as resp:
                res_json = await resp.json()
                if "error" in res_json:
                    return web.json_response({"error": str(res_json["error"])}, status=400)
                prompt_id = res_json["prompt_id"]

            for _ in range(300):
                await asyncio.sleep(1.5)
                async with session.get(f"{comfy_base}/history/{prompt_id}") as h_resp:
                    hist = await h_resp.json()
                    if prompt_id in hist:
                        outputs = hist[prompt_id].get("outputs", {})
                        for out_nid, out_data in outputs.items():
                            if isinstance(out_data, dict) and out_data.get("images"):
                                img_info = out_data["images"][0]
                                src_out = os.path.join(
                                    folder_paths.get_output_directory(),
                                    img_info.get("subfolder", ""),
                                    img_info["filename"],
                                )
                                if os.path.exists(src_out):
                                    shutil.copy2(src_out, dst_path)
                                    return web.json_response({
                                        "status": "success",
                                        "prompt_id": prompt_id,
                                        "filename": out_fname,
                                        "image_url": f"/studio/uploads/scenes/{out_fname}"
                                    })

        return web.json_response({"error": "หมดเวลารอการสร้างภาพนิ่งจาก ComfyUI"}, status=504)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return web.json_response({"error": f"{type(e).__name__}: {e}"}, status=500)

# =========================================================================
# 12. API จัดการคลัง พรอพ (Props) และ โลเคชั่น (Locations)
# =========================================================================
def ensure_director_assets_table(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS director_assets (
            id INT AUTO_INCREMENT PRIMARY KEY,
            asset_type VARCHAR(20) NOT NULL,
            asset_name VARCHAR(255) NOT NULL,
            file_name VARCHAR(255) NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)

@PromptServer.instance.routes.get("/director_api/get_assets")
async def api_get_director_assets(request):
    try:
        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)
        ensure_director_assets_table(cursor)
        cursor.execute("SELECT id, asset_type, asset_name, file_name FROM director_assets ORDER BY id DESC")
        rows = cursor.fetchall()
        cursor.close()
        conn.close()
        return web.json_response({"status": "success", "assets": rows})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

@PromptServer.instance.routes.post("/director_api/upload_asset")
async def api_upload_director_asset(request):
    try:
        reader = await request.multipart()
        asset_type = "prop"
        asset_name = ""
        saved_filename = ""

        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name == "asset_type":
                asset_type = (await part.text()).strip()
            elif part.name == "asset_name":
                asset_name = (await part.text()).strip()
            elif part.name == "file" and part.filename:
                ext = os.path.splitext(part.filename)[1].lower() or ".png"
                folder_map = {"location": "locations", "product": "products", "character": "characters"}
                folder_name = folder_map.get(asset_type, "props")
                save_dir = os.path.join(UPLOADS_DIR, folder_name)
                os.makedirs(save_dir, exist_ok=True)

                saved_filename = f"{asset_type}_{uuid.uuid4().hex[:8]}{ext}"
                if not asset_name:
                    asset_name = os.path.splitext(part.filename)[0]

                with open(os.path.join(save_dir, saved_filename), "wb") as f:
                    while True:
                        chunk = await part.read_chunk()
                        if not chunk:
                            break
                        f.write(chunk)

        if not saved_filename:
            return web.json_response({"error": "ไม่พบไฟล์รูปภาพที่อัปโหลด"}, status=400)

        conn = get_db_connection()
        cursor = conn.cursor()

        if asset_type == "character":
            cursor.execute(
                "INSERT INTO characters (char_name, char_prompt, file_name, file_path) VALUES (%s, %s, %s, %s)",
                (asset_name, "อัปโหลดภาพตัวละครเข้าคลัง", saved_filename, f"/studio/uploads/characters/{saved_filename}")
            )
        else:
            ensure_director_assets_table(cursor)
            cursor.execute(
                "INSERT INTO director_assets (asset_type, asset_name, file_name) VALUES (%s, %s, %s)",
                (asset_type, asset_name, saved_filename)
            )

        conn.commit()
        new_id = cursor.lastrowid
        cursor.close()
        conn.close()

        return web.json_response({
            "status": "success",
            "id": new_id,
            "asset_type": asset_type,
            "asset_name": asset_name,
            "file_name": saved_filename
        })
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

@PromptServer.instance.routes.post("/director_api/delete_asset")
async def api_delete_director_asset(request):
    try:
        data = await request.json()
        asset_id = int(data.get("id"))
        conn = get_db_connection()
        cursor = conn.cursor()
        ensure_director_assets_table(cursor)
        cursor.execute("DELETE FROM director_assets WHERE id=%s", (asset_id,))
        conn.commit()
        cursor.close()
        conn.close()
        return web.json_response({"status": "success"})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

# =========================================================================
# 13. API ดัดแปลงภาพในคลัง 4 ประเภท
# =========================================================================
@PromptServer.instance.routes.post("/director_api/edit_asset_variation")
async def api_edit_asset_variation(request):
    try:
        category = "character"
        base_file = ""
        edit_prompt_th = ""
        ref_outfit_saved = ""
        comfy_input_dir = folder_paths.get_input_directory()

        if request.content_type.startswith("multipart/"):
            reader = await request.multipart()
            while True:
                part = await reader.next()
                if part is None:
                    break
                if part.name == "category":
                    category = (await part.text()).strip()
                elif part.name == "base_file":
                    base_file = (await part.text()).strip()
                elif part.name == "edit_prompt":
                    edit_prompt_th = (await part.text()).strip()
                elif part.name == "ref_file" and part.filename:
                    ext = os.path.splitext(part.filename)[1].lower() or ".png"
                    ref_outfit_saved = f"ref_outfit_{uuid.uuid4().hex[:8]}{ext}"
                    with open(os.path.join(comfy_input_dir, ref_outfit_saved), "wb") as f:
                        while True:
                            chunk = await part.read_chunk()
                            if not chunk:
                                break
                            f.write(chunk)
        else:
            data = await request.json()
            category = data.get("category", "character")
            base_file = data.get("base_file", "")
            edit_prompt_th = data.get("edit_prompt", "")

        folder_map = {
            "character": "characters",
            "product": "products",
            "prop": "props",
            "location": "locations",
            "scene": "scenes"
        }
        sub_folder = folder_map.get(category, "characters")
        src_base = os.path.join(UPLOADS_DIR, sub_folder, base_file)
        if not os.path.exists(src_base):
            return web.json_response({"error": f"ไม่พบไฟล์ต้นฉบับ {base_file}"}, status=404)

        en_instruction = edit_prompt_th
        try:
            client = get_safe_gemini_client()
            if ref_outfit_saved:
                sys_rule = (
                    "แปลคำสั่งแต่งตัว/ใส่เครื่องประดับนี้เป็นภาษาอังกฤษสำหรับโมเดล Qwen Image 2.1 Multi-Reference "
                    "โดยกำหนดให้ <image1> คือตัวละครหลัก (ต้องคงใบหน้า ทรงผมเดิม และรูปร่างไว้ 100%) "
                    "และ <image2> คือเสื้อผ้าหรือเครื่องประดับอ้างอิง ให้ตัวละครใน <image1> สวมใส่เสื้อผ้า/เครื่องประดับจาก <image2> อย่างสมจริง"
                )
            else:
                sys_rule = {
                    "character": "แปลคำสั่งเปลี่ยนเสื้อผ้า/ทรงผมตัวละครนี้เป็นภาษาอังกฤษสำหรับ Qwen Image 2.1 โดยย้ำให้คงใบหน้าและรูปร่างของคนใน <image1> ไว้เหมือนเดิม 100% เปลี่ยนเฉพาะชุดหรือทรงผมตามสั่ง",
                    "location": "แปลคำสั่งเปลี่ยนบรรยากาศ/แสง/เวลา/สภาพอากาศของสถานที่นี้เป็นภาษาอังกฤษ โดยย้ำให้คงโครงสร้างมุมกล้องและสิ่งของใน <image1> ไว้เหมือนเดิม 100%",
                    "prop": "แปลคำสั่งเปลี่ยนสี/วัสดุ/สภาพของวัตถุนี้เป็นภาษาอังกฤษ โดยย้ำให้คงรูปทรงเดิมของ <image1> ไว้ 100%",
                    "product": "แปลคำสั่งปรับมุมมอง/แสง/สีของสินค้านี้เป็นภาษาอังกฤษ โดยคงรูปทรงและรายละเอียดของ <image1> ไว้ 100%"
                }.get(category, "")

            t_res = client.models.generate_content(
                model="gemini-3.5-flash-lite",
                contents=f"{sys_rule}\nตอบเฉพาะ Prompt ภาษาอังกฤษสั้นกระชับ:\n{edit_prompt_th or 'สวมใส่ชุดและเครื่องประดับตามภาพอ้างอิง'}"
            )
            if t_res and t_res.text:
                en_instruction = t_res.text.strip()
        except Exception:
            pass

        wf_path = os.path.join(WEB_UI_DIR, "workflows", "scene_flux_api.json")
        with open(wf_path, "r", encoding="utf-8") as f:
            workflow = json.load(f)

        shutil.copy2(src_base, os.path.join(comfy_input_dir, base_file))

        for nid in ["470", "901", "903"]:
            if nid in workflow:
                workflow[nid]["inputs"]["image"] = base_file

        if "510" in workflow:
            inps_510 = workflow["510"]["inputs"]
            for k in ["images.image_1", "images.image_2", "images.image_3"]:
                if k in inps_510:
                    del inps_510[k]
            workflow["470"]["inputs"]["image"] = base_file
            inps_510["images.image_1"] = ["470", 0]

            if ref_outfit_saved:
                workflow["901"]["inputs"]["image"] = ref_outfit_saved
                inps_510["images.image_2"] = ["901", 0]

        for nid, node in workflow.items():
            ctype = node.get("class_type", "")
            inputs = node.get("inputs", {})
            title = node.get("_meta", {}).get("title", "").lower()
            if "neg" not in title:
                if ctype == "PrimitiveStringMultiline" and "value" in inputs:
                    inputs["value"] = en_instruction
                elif ctype == "CLIPTextEncode" and "text" in inputs:
                    inputs["text"] = en_instruction
            if ctype == "RandomNoise" and "noise_seed" in inputs:
                inputs["noise_seed"] = random.randint(1, 999999999999)
            elif ctype == "KSampler" and "seed" in inputs:
                inputs["seed"] = random.randint(1, 999999999999)

        if "505" in workflow:
            if category == "location":
                workflow["505"]["inputs"]["width"] = 720
                workflow["505"]["inputs"]["height"] = 1280
            elif category == "scene":
                target_w, target_h = 720, 1280
                try:
                    from PIL import Image
                    for p in [
                        os.path.join(UPLOADS_DIR, "scenes", base_file),
                        os.path.join(comfy_input_dir, base_file),
                    ]:
                        if p and os.path.exists(p):
                            with Image.open(p) as im:
                                orig_w, orig_h = im.size
                                target_w = max(256, int(round(orig_w / 16.0) * 16))
                                target_h = max(256, int(round(orig_h / 16.0) * 16))
                            break
                except Exception as e:
                    print("[edit_asset_variation] Read scene size fallback:", e)
                workflow["505"]["inputs"]["width"] = target_w
                workflow["505"]["inputs"]["height"] = target_h
            else:
                workflow["505"]["inputs"]["width"] = 768
                workflow["505"]["inputs"]["height"] = 1024


        comfy_base = "http://localhost:8188"
        async with aiohttp.ClientSession() as session:
            async with session.post(f"{comfy_base}/prompt", json={"prompt": workflow}) as resp:
                res_json = await resp.json()
                if "error" in res_json:
                    return web.json_response({"error": str(res_json["error"])}, status=400)
                prompt_id = res_json["prompt_id"]

            for _ in range(300):
                await asyncio.sleep(1.5)
                async with session.get(f"{comfy_base}/history/{prompt_id}") as h_resp:
                    hist = await h_resp.json()
                    if prompt_id in hist:
                        outputs = hist[prompt_id].get("outputs", {})
                        for out_nid, out_data in outputs.items():
                            if isinstance(out_data, dict) and out_data.get("images"):
                                img_info = out_data["images"][0]
                                src_out = os.path.join(folder_paths.get_output_directory(), img_info.get("subfolder", ""), img_info["filename"])
                                new_fname = f"var_{category}_{uuid.uuid4().hex[:8]}.png"
                                dst_save = os.path.join(UPLOADS_DIR, sub_folder, new_fname)
                                if os.path.exists(src_out):
                                    shutil.copy2(src_out, dst_save)
                                    return web.json_response({
                                        "status": "success",
                                        "file_name": new_fname,
                                        "image_url": f"/studio/uploads/{sub_folder}/{new_fname}",
                                        "en_prompt": en_instruction
                                    })

        return web.json_response({"error": "หมดเวลารอการสร้างภาพจาก ComfyUI"}, status=504)
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

# =========================================================================
# 15. API วิเคราะห์พรอมต์ของฉาก & เจนภาพแยก 4 หมวดเข้าคลังอัตโนมัติ (หน้า 09)
# =========================================================================
@PromptServer.instance.routes.post("/director_api/analyze_prompt_to_assets")
async def api_analyze_prompt_to_assets(request):
    try:
        data = await request.json()
        scene_prompt = data.get("scene_prompt", "").strip()
        if not scene_prompt:
            return web.json_response({"error": "กรุณาวางพรอมต์หรือบทของฉากก่อนครับ"}, status=400)

        client = get_safe_gemini_client()
        sys_instruction = (
            "คุณคือผู้ช่วยฝ่ายศิลป์ (Art Director) จงอ่านบท/พรอมต์ของฉากโฆษณาด้านล่าง แล้วสกัดองค์ประกอบภาพที่ต้องเตรียมเข้าคลังแยกเป็น 4 หมวด "
            "(character = ตัวละคร, location = สถานที่/ฉากหลัง, prop = อุปกรณ์ประกอบฉาก, product = ตัวสินค้าหลัก)\n"
            "ตอบกลับเป็น JSON Array เท่านั้น ตามโครงสร้างนี้:\n"
            "[\n"
            "  {\n"
            '    "category": "character หรือ location หรือ prop หรือ product",\n'
            '    "name_th": "ชื่อเรียกภาษาไทยสั้นๆ เช่น อาแปะสมชายชุดเดินป่า, เต็นท์ในป่าตอนกลางคืน, กระเป๋าเป้เก่า",\n'
            '    "gen_prompt_en": "Prompt ภาษาอังกฤษละเอียดสำหรับสร้างภาพต้นฉบับเดี่ยวๆ ของสิ่งนี้"\n'
            "  }\n"
            "]\n"
            "กฎเหล็กในการเขียน gen_prompt_en:\n"
            "- ถ้าเป็น character: ต้องระบุ 'raw photorealistic 35mm film casting portrait of a real Thai actor, empty hands, standing straight, plain clean neutral studio background' เสมอ (ห้ามถือของ)\n"
            "- ถ้าเป็น location: ต้องระบุ 'empty background environment scene, no people, wide cinematic shot, 35mm film photography' (ห้ามมีคนในฉาก)\n"
            "- ถ้าเป็น prop หรือ product: ต้องระบุ 'isolated single object centered on pure solid white background, studio product photography, sharp focus' (วัตถุเดี่ยวบนพื้นขาวล้วน)\n"
        )

        res = client.models.generate_content(
            model="gemini-3.5-flash-lite",
            contents=f"{sys_instruction}\n\nบท/พรอมต์ที่ต้องวิเคราะห์:\n{scene_prompt}"
        )
        raw_txt = res.text.strip()
        if "```" in raw_txt:
            raw_txt = raw_txt.split("```")[1].replace("json", "").strip()

        items = json.loads(raw_txt)
        return web.json_response({"status": "success", "items": items})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

@PromptServer.instance.routes.post("/director_api/generate_single_asset_from_prompt")
async def api_generate_single_asset_from_prompt(request):
    try:
        data = await request.json()
        category = data.get("category", "prop")
        name_th = data.get("name_th", "ไอเทมใหม่").strip()
        gen_prompt_en = data.get("gen_prompt_en", "").strip()

        wf_path = os.path.join(WEB_UI_DIR, "workflows", "char_flux_api.json")
        with open(wf_path, "r", encoding="utf-8") as f:
            workflow = json.load(f)

        clip_files = folder_paths.get_filename_list("clip")
        t5_files = [c for c in clip_files if "t5xxl" in c.lower()]
        if t5_files:
            workflow["11"]["inputs"]["clip_name2"] = t5_files[0]

        workflow["6"]["inputs"]["text"] = gen_prompt_en
        workflow["25"]["inputs"]["noise_seed"] = random.randint(1, 999999999999)

        if category == "location":
            workflow["5"]["inputs"]["width"] = 720
            workflow["5"]["inputs"]["height"] = 1280
        elif category == "character":
            workflow["5"]["inputs"]["width"] = 768
            workflow["5"]["inputs"]["height"] = 1024
        else:
            workflow["5"]["inputs"]["width"] = 1024
            workflow["5"]["inputs"]["height"] = 1024

        folder_map = {"character": "characters", "location": "locations", "product": "products"}
        sub_folder = folder_map.get(category, "props")
        save_dir = os.path.join(UPLOADS_DIR, sub_folder)
        os.makedirs(save_dir, exist_ok=True)
        new_filename = f"ai_{category}_{uuid.uuid4().hex[:8]}.png"
        dst_path = os.path.join(save_dir, new_filename)

        comfy_base = "http://localhost:8188"
        async with aiohttp.ClientSession() as session:
            async with session.post(f"{comfy_base}/prompt", json={"prompt": workflow}) as resp:
                res_json = await resp.json()
                if "error" in res_json:
                    return web.json_response({"error": str(res_json["error"])}, status=400)
                prompt_id = res_json["prompt_id"]

            for _ in range(300):
                await asyncio.sleep(1.5)
                async with session.get(f"{comfy_base}/history/{prompt_id}") as h_resp:
                    hist = await h_resp.json()
                    if prompt_id in hist:
                        outputs = hist[prompt_id].get("outputs", {})
                        if "9" in outputs and outputs["9"].get("images"):
                            img_info = outputs["9"]["images"][0]
                            src_output = os.path.join(folder_paths.get_output_directory(), img_info.get("subfolder", ""), img_info["filename"])
                            if os.path.exists(src_output):
                                shutil.copy2(src_output, dst_path)

                                conn = get_db_connection()
                                cursor = conn.cursor()
                                if category == "character":
                                    cursor.execute(
                                        "INSERT INTO characters (char_name, char_prompt, file_name, file_path) VALUES (%s, %s, %s, %s)",
                                        (name_th, gen_prompt_en, new_filename, f"/studio/uploads/characters/{new_filename}")
                                    )
                                else:
                                    ensure_director_assets_table(cursor)
                                    cursor.execute(
                                        "INSERT INTO director_assets (asset_type, asset_name, file_name) VALUES (%s, %s, %s)",
                                        (category, name_th, new_filename)
                                    )
                                conn.commit()
                                cursor.close()
                                conn.close()

                                return web.json_response({
                                    "status": "success",
                                    "category": category,
                                    "name_th": name_th,
                                    "file_name": new_filename,
                                    "image_url": f"/studio/uploads/{sub_folder}/{new_filename}"
                                })

        return web.json_response({"error": "หมดเวลารอการสร้างภาพจาก ComfyUI"}, status=504)
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

@PromptServer.instance.routes.post("/director_api/delete_studio_item")
async def api_delete_studio_item(request):
    try:
        data = await request.json()
        category = data.get("category", "")
        item_id = data.get("id")
        file_name = data.get("file_name", "")

        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)

        if category == "character":
            cursor.execute("DELETE FROM characters WHERE id=%s", (item_id,))
        elif category in ["prop", "location"]:
            ensure_director_assets_table(cursor)
            cursor.execute("DELETE FROM director_assets WHERE id=%s", (item_id,))
        elif category == "product":
            cursor.execute("SELECT * FROM products WHERE id=%s", (item_id,))
            row = cursor.fetchone()
            if row:
                for k, v in row.items():
                    if v and any(w in k.lower() for w in ["img", "image", "pic", "photo", "file"]):
                        if isinstance(v, str) and v.strip().startswith("["):
                            try:
                                imgs = json.loads(v)
                                if isinstance(imgs, list) and file_name in imgs:
                                    imgs = [f for f in imgs if f != file_name]
                                    cursor.execute(f"UPDATE products SET `{k}`=%s WHERE id=%s", (json.dumps(imgs, ensure_ascii=False), item_id))
                            except Exception:
                                pass
                        elif isinstance(v, str) and v.strip() == file_name:
                            cursor.execute(f"UPDATE products SET `{k}`='' WHERE id=%s", (item_id,))

            ensure_director_assets_table(cursor)
            cursor.execute("DELETE FROM director_assets WHERE file_name=%s", (file_name,))

        conn.commit()
        cursor.close()
        conn.close()

        folder_map = {"character": "characters", "product": "products", "prop": "props", "location": "locations"}
        sub_folder = folder_map.get(category)
        if sub_folder and file_name:
            file_path = os.path.join(UPLOADS_DIR, sub_folder, file_name)
            if os.path.exists(file_path):
                os.remove(file_path)

        return web.json_response({"status": "success"})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

@PromptServer.instance.routes.get("/director_api/get_products")
async def api_get_products_alias(request):
    try:
        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)
        cursor.execute("SELECT * FROM products ORDER BY id DESC")
        rows = cursor.fetchall()

        products_out = []
        for r in rows:
            raw_imgs = []
            for k, v in r.items():
                if v and any(word in k.lower() for word in ["img", "image", "pic", "photo", "file"]):
                    if isinstance(v, str):
                        v_str = v.strip()
                        if v_str.startswith("["):
                            try:
                                parsed = json.loads(v_str)
                                if isinstance(parsed, list):
                                    raw_imgs.extend(parsed)
                            except Exception:
                                pass
                        elif any(v_str.lower().endswith(ext) for ext in [".png", ".jpg", ".jpeg", ".webp"]):
                            raw_imgs.append(v_str)
                    elif isinstance(v, list):
                        raw_imgs.extend(v)

            products_out.append({
                "id": r.get("id"),
                "product_name": r.get("product_name") or r.get("name") or f"สินค้า #{r.get('id')}",
                "ref_images": list(dict.fromkeys(raw_imgs))
            })

        ensure_director_assets_table(cursor)
        cursor.execute("SELECT id, asset_name, file_name FROM director_assets WHERE asset_type='product' ORDER BY id DESC")
        for a in cursor.fetchall():
            products_out.append({
                "id": a["id"],
                "product_name": a["asset_name"],
                "ref_images": [a["file_name"]]
            })

        cursor.close()
        conn.close()
        return web.json_response({"status": "success", "products": products_out})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

# =========================================================================
# 16. API เจนภาพ Storyboard Grid ด้วย Qwen Image 2.1
# =========================================================================
@PromptServer.instance.routes.post("/director_api/generate_storyboard_grid")
async def api_generate_storyboard_grid(request):
    try:
        data = await request.json()
        scenes = data.get("scenes", [])
        char_images = data.get("char_images", [])
        ref_images = data.get("ref_images", [])
        prop_images = data.get("prop_images", [])
        location_images = data.get("location_images", [])

        if not scenes:
            return web.json_response({"error": "ไม่พบข้อมูลซีนสำหรับวาด Storyboard"}, status=400)

        comfy_input_dir = folder_paths.get_input_directory()
        active_slots = []

        for c_name in char_images:
            if len(active_slots) >= 3:
                break
            src1 = os.path.join(UPLOADS_DIR, "characters", c_name)
            src2 = os.path.join(folder_paths.get_output_directory(), c_name)
            src_found = src1 if os.path.exists(src1) else (src2 if os.path.exists(src2) else "")
            if src_found:
                shutil.copy2(src_found, os.path.join(comfy_input_dir, c_name))
                active_slots.append((c_name, "the main character (keep this exact face, hair, and identity across all panels)"))

        for p_name in ref_images:
            if len(active_slots) >= 3:
                break
            src = os.path.join(UPLOADS_DIR, "products", p_name)
            if os.path.exists(src):
                shutil.copy2(src, os.path.join(comfy_input_dir, p_name))
                active_slots.append((p_name, "the featured product item ONLY (put this item onto the main character, ignore any model face in this product image)"))

        for pr_name in prop_images:
            if len(active_slots) >= 3:
                break
            src = os.path.join(UPLOADS_DIR, "props", pr_name)
            if os.path.exists(src):
                shutil.copy2(src, os.path.join(comfy_input_dir, pr_name))
                active_slots.append((pr_name, "the scene prop"))

        for loc_name in location_images:
            if len(active_slots) >= 3:
                break
            src = os.path.join(UPLOADS_DIR, "locations", loc_name)
            if os.path.exists(src):
                shutil.copy2(src, os.path.join(comfy_input_dir, loc_name))
                active_slots.append((loc_name, "the background location"))

        panel_descs = []
        for idx, sc in enumerate(scenes):
            cam = sc.get("camera_angle", "Medium Shot")
            act = sc.get("image_prompt", "")
            for prefix in ["Using the exact character from <image1>:", "Using the exact character from <image1>", "<image1>"]:
                act = act.replace(prefix, "")
            act = act.replace("<image2>", "the product from <image2>").strip()
            panel_descs.append(f"Panel {idx + 1} ({cam}): the exact character from <image1> {act}")

        panels_text = " | ".join(panel_descs)
        legend = ("Reference images: " + ", ".join([f"{t} is {d}" for (_, d), t in zip(active_slots, ["<image1>", "<image2>", "<image3>"])]) + ". ") if active_slots else ""

        num_panels = len(scenes)
        grid_prompt = (
            f"{legend}A single horizontal storyboard strip divided into {num_panels} vertical 9:16 portrait panels arranged side-by-side in one row from left to right, separated by clean white vertical borders. "
            f"CRITICAL FRAMING RULE: Each individual panel MUST be a tall vertical 9:16 portrait frame (like a smartphone vertical video screen) so the camera framing matches a 9:16 vertical shot. "
            f"CRITICAL CHARACTER RULE: Every single panel from Panel 1 to Panel {num_panels} MUST depict the exact same person from <image1> keeping their exact face, hairstyle, and hair length from <image1>, wearing/using the product from <image2>. NEVER use the face or hair of any model in <image2>. "
            f"Panels sequence: {panels_text}. "
            f"Pure black and white monochrome graphite pencil sketch style on white paper, no color, no yellow tint."
        )

        wf_path = os.path.join(WEB_UI_DIR, "workflows", "scene_flux_api.json")
        with open(wf_path, "r", encoding="utf-8") as f:
            workflow = json.load(f)

        fallback_img = active_slots[0][0] if active_slots else ""
        if not fallback_img:
            in_files = [fn for fn in os.listdir(comfy_input_dir) if fn.lower().endswith((".png", ".jpg", ".jpeg"))]
            fallback_img = in_files[0] if in_files else "example.png"

        for nid in ["470", "901", "903"]:
            if nid in workflow:
                workflow[nid]["inputs"]["image"] = fallback_img

        if "510" in workflow:
            inps_510 = workflow["510"]["inputs"]
            for k in ["images.image_1", "images.image_2", "images.image_3"]:
                if k in inps_510:
                    del inps_510[k]
            node_map = [("470", "images.image_1"), ("901", "images.image_2"), ("903", "images.image_3")]
            for idx_s, (fname, _) in enumerate(active_slots):
                nid, slot_key = node_map[idx_s]
                workflow[nid]["inputs"]["image"] = fname
                inps_510[slot_key] = [nid, 0]

        for nid, node in workflow.items():
            ctype = node.get("class_type", "")
            inputs = node.get("inputs", {})
            title = node.get("_meta", {}).get("title", "").lower()
            if "neg" not in title:
                if ctype == "PrimitiveStringMultiline" and "value" in inputs:
                    inputs["value"] = grid_prompt
                elif ctype == "CLIPTextEncode" and "text" in inputs:
                    inputs["text"] = grid_prompt
            if ctype == "RandomNoise" and "noise_seed" in inputs:
                inputs["noise_seed"] = random.randint(1, 999999999999)
            elif ctype == "KSampler" and "seed" in inputs:
                inputs["seed"] = random.randint(1, 999999999999)

        if "505" in workflow:
            if num_panels <= 3:
                workflow["505"]["inputs"]["width"] = 1152
                workflow["505"]["inputs"]["height"] = 680
            elif num_panels == 4:
                workflow["505"]["inputs"]["width"] = 1440
                workflow["505"]["inputs"]["height"] = 640
            else:
                workflow["505"]["inputs"]["width"] = 1536
                workflow["505"]["inputs"]["height"] = 544

        save_dir = os.path.join(UPLOADS_DIR, "scenes")
        os.makedirs(save_dir, exist_ok=True)
        grid_fname = f"grid_{uuid.uuid4().hex[:8]}.png"
        dst_path = os.path.join(save_dir, grid_fname)

        comfy_base = "http://localhost:8188"
        async with aiohttp.ClientSession() as session:
            async with session.post(f"{comfy_base}/prompt", json={"prompt": workflow}) as resp:
                res_json = await resp.json()
                if "error" in res_json:
                    return web.json_response({"error": str(res_json["error"])}, status=400)
                prompt_id = res_json["prompt_id"]

            for _ in range(300):
                await asyncio.sleep(1.5)
                async with session.get(f"{comfy_base}/history/{prompt_id}") as h_resp:
                    hist = await h_resp.json()
                    if prompt_id in hist:
                        outputs = hist[prompt_id].get("outputs", {})
                        for out_nid, out_data in outputs.items():
                            if isinstance(out_data, dict) and out_data.get("images"):
                                img_info = out_data["images"][0]
                                src_out = os.path.join(folder_paths.get_output_directory(), img_info.get("subfolder", ""), img_info["filename"])
                                if os.path.exists(src_out):
                                    shutil.copy2(src_out, dst_path)
                                    return web.json_response({
                                        "status": "success",
                                        "grid_url": f"/studio/uploads/scenes/{grid_fname}"
                                    })

        return web.json_response({"error": "หมดเวลารอการสร้างภาพ Storyboard Grid"}, status=504)
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

# =========================================================================
# 17. API เจนวิดีโอ MiniMax H3 + ดึงเฟรมสุดท้าย
# =========================================================================
VOICE_MODE_PROMPT_SUFFIXES = {
    "character": "[Lip-Sync Instruction]: The main character immediately looks toward the target and speaks clearly, lip-syncing accurately to <audio1> throughout the entire shot with natural mouth movements, expressive facial gestures, and synced jaw motion.",
    "narrator": "[Off-Screen Narration]: <audio1> serves strictly as an off-screen voiceover narration. Every character visible in the frame keeps their mouth completely closed and silent at all times, showing only subtle facial expressions, breathing, and natural body movement without any lip movement.",
    "none": "[Silent Action Scene]: Purely visual action and ambient atmosphere with zero spoken dialogue. All characters keep their mouths firmly closed and focus entirely on physical movement and environmental reaction.",
}

VOICE_MODE_NEGATIVE_KEYWORDS = {
    "character": "closed mouth, silent, frozen face, static lips",
    "narrator": "talking, speaking, open mouth, moving lips, lip-sync, singing, dialogue",
    "none": "talking, speaking, open mouth, moving lips, lip-sync, speech, Chinese speech, Mandarin, voice, vocalization, singing, dialogue, narration",
}

# คำที่ต้องล้างออกจาก negative_prompt เดิมก่อนเสมอ แล้วค่อยเติมคำตามโหมด
VOICE_MODE_NEG_STRIP_WORDS = [
    "talking", "speaking", "open mouth", "moving lips", "lip-sync",
    "speech", "chinese speech", "mandarin", "voice", "vocalization",
    "singing", "dialogue", "narration",
    "closed mouth", "silent", "frozen face", "static lips",
]


def strip_old_voice_mode_blocks(prompt_text: str) -> str:
    """ล้างข้อความ [Lip-Sync Instruction] / [Off-Screen Narration] / [Silent Action Scene] ของเก่าออกก่อนเสมอ"""
    import re
    cleaned = re.sub(r"\s*\[Lip-Sync Instruction\]:[\s\S]*?(?=\n\s*\[|\Z)", "", prompt_text or "")
    cleaned = re.sub(r"\s*\[Off-Screen Narration\]:[\s\S]*?(?=\n\s*\[|\Z)", "", cleaned)
    cleaned = re.sub(r"\s*\[Silent Action Scene\]:[\s\S]*?(?=\n\s*\[|\Z)", "", cleaned)
    return cleaned.strip()


def apply_voice_mode_prompt_suffixes(prompt_text: str, neg_prompt_text: str, voice_mode: str) -> tuple[str, str]:
    """ล้างคำใน negative_prompt ตามโหมดเสียงพูด แล้วเติมเฉพาะคำที่ตรงกับโหมด
    (ไม่ต่อท้าย video_prompt ด้วยบล็อก [Lip-Sync Instruction] / [Off-Screen Narration] / [Silent Action Scene] อีกแล้ว
     เพราะเนื้อหาในพรอมต์หลักมีคำสั่งตามโหมดอยู่แล้ว การต่อท้ายซ้ำทำให้พรอมต์ยาวเกินและซ้ำซ้อน)"""
    import re
    mode = (voice_mode or "none").strip().lower()
    neg_kw = VOICE_MODE_NEGATIVE_KEYWORDS.get(mode, "")
    # ล้างบล็อกลบเก่าออกจาก video_prompt (ถ้ายังหลงเหลืออยู่จากพรอมต์เดิม)
    cleaned = strip_old_voice_mode_blocks(prompt_text)
    # ขั้นแรก: ล้างคำกลุ่มนี้ทั้งหมดออกจาก negative_prompt เดิมก่อนเสมอ
    neg = (neg_prompt_text or "").strip()
    for w in VOICE_MODE_NEG_STRIP_WORDS:
        neg = re.sub(r"\b" + re.escape(w) + r"\b", "", neg, flags=re.IGNORECASE)
    # จัดการเครื่องหมายจุลภาคและช่องว่างที่ค้างไว้หลังลบคำออก
    neg = re.sub(r"\s*,\s*,\s*", ", ", neg)
    neg = re.sub(r"^\s*,\s*|\s*,\s*$", "", neg)
    neg = re.sub(r"\s+", " ", neg).strip()
    # ขั้นที่สอง: เติมเฉพาะคำที่ตรงกับโหมดที่เลือก
    if neg_kw:
        neg = (neg + ", " + neg_kw).strip(", ") if neg else neg_kw
    return cleaned, neg


def build_scene_video_prompt_with_conditions(
    subject_prompt: str,
    voice_mode: str = "none",          # "character" | "narrator" | "none"
    has_audio_and_speech: bool = False,
    speech_text: str = "",
    has_motion_video: bool = False,    # <Video 1>
    has_product_pic: bool = False,     # <Picture 2>
    has_char_ref_pic: bool = False,    # <Picture 3> หรือ <Picture 2> คู่กับ <Picture 1>
    char_tag: str = "<Picture 3>",
    soundscape_prompt: str = "",
) -> str:
    # 1. ส่วน [Ref Mapping] (สร้างตามไฟล์ Reference ที่ส่งเข้ามาจริง)
    ref_lines = ["- Image Ref 1: Main character in <Picture 1>."]
    if has_product_pic:
        ref_lines.append("- Image Ref 2: Product image in <Picture 2>.")
    if has_char_ref_pic:
        ref_num = "3" if char_tag == "<Picture 3>" else "2"
        ref_lines.append(f"- Image Ref {ref_num}: Character facial identity reference in {char_tag} (same person as Image Ref 1).")
    if voice_mode == "character" and has_audio_and_speech:
        ref_lines.append("- Audio Ref 1: Character's dialogue voice track in <Audio 1> for lip-sync.")
    if has_motion_video:
        ref_lines.append("- Video Ref 1: Reference body movement and action in <Video 1>.")

    ref_mapping_block = "[Ref Mapping]\n" + "\n".join(ref_lines)

    # 2. ส่วน [integrated_multimodal_description]
    base_desc = (subject_prompt or "medium close-up shot. Natural cinematic movement, subtle film grain and warm lighting.").strip().rstrip(".")
    desc_parts = [f"{base_desc}."]

    if has_char_ref_pic:
        desc_parts.append(f"The character in <Picture 1> and {char_tag} are the exact same person.")
    if has_product_pic:
        desc_parts.append("<Picture 2> is the product shown clearly in the scene.")
    if has_motion_video:
        desc_parts.append("The character performs actions and body movements strictly following <Video 1>.")

    # เงื่อนไข 2.1 การพูดและลิปซิ้งค์
    if voice_mode == "character" and has_audio_and_speech:
        desc_parts.append(
            "The character speaks the dialogue from Audio Ref 1 (<Audio 1>) with natural facial movements and precise lip-sync. "
            "After finishing the line, the character remains still with mouth closed. Except for Audio Ref 1, the character must not speak."
        )
    else:
        desc_parts.append("The character must not speak and keeps mouth closed throughout the shot.")

    # คุมความเรียบร้อยสำหรับโฆษณา
    desc_parts.append("Fully clothed in modest attire, family-friendly TV commercial.")
    multimodal_block = "[integrated_multimodal_description]\n" + " ".join(desc_parts)

    # 3. ส่วน [overall_soundscape] และ [non_diegetic_music]
    clean_sfx = (soundscape_prompt or "Natural indoor room tone, realistic subtle ambient noise matching the movement.").strip().rstrip(".")
    soundscape_block = f"[overall_soundscape]\n{clean_sfx}."
    music_block = "[non_diegetic_music]\nN/A."

    #return f"{ref_mapping_block}\n\n{multimodal_block}\n\n{soundscape_block}\n\n{music_block}"
    return f"{base_desc}"

def _find_and_copy_to_comfy_input(filename: str, subdirs: list[str], comfy_input_dir: str) -> str:
    clean_name = os.path.basename((filename or "").strip())
    if not clean_name:
        return ""
    dst = os.path.join(comfy_input_dir, clean_name)
    if os.path.exists(dst):
        return clean_name
    candidates = [os.path.join(UPLOADS_DIR, sd, clean_name) for sd in subdirs]
    candidates.append(os.path.join(folder_paths.get_output_directory(), clean_name))
    for src in candidates:
        if src and os.path.exists(src):
            shutil.copy2(src, dst)
            return clean_name
    return ""


@PromptServer.instance.routes.post("/director_api/generate_scene_video")
async def api_generate_scene_video(request):
    try:
        data: dict = {}
        uploaded_files: dict[str, tuple[str, bytes]] = {}

        if request.content_type.startswith("multipart/"):
            reader = await request.multipart()
            while True:
                part = await reader.next()
                if part is None:
                    break
                if part.filename:
                    file_bytes = await part.read()
                    uploaded_files[part.name] = (part.filename, file_bytes)
                else:
                    data[part.name] = (await part.text()).strip()
        else:
            data = await request.json()

        image_filename = (data.get("image_filename") or data.get("start_image_filename") or "").strip()
        subject_prompt = (data.get("subject_prompt") or data.get("video_prompt") or "").strip()
        #voice_mode = (data.get("voice_mode") or "none").strip().lower()
        speech_text = (data.get("voiceover_th") or data.get("narration_text") or "").strip()
        #audio_filename = (data.get("lipsync_audio_filename") or data.get("voice_filename") or "").strip()
        import shutil

        # รับชื่อไฟล์เสียงที่หน้าเว็บส่งมา
        audio_filename = (data.get("lipsync_audio_filename") or data.get("voice_filename") or "").strip()
        voice_mode = (data.get("voice_mode") or "none").strip()

        actual_audio_in_comfy = ""
        if audio_filename and voice_mode == "character":
            base_dir = os.path.dirname(os.path.abspath(__file__))
            comfy_input_dir = folder_paths.get_input_directory() if "folder_paths" in globals() else ""

            # ค้นหาไฟล์เสียงจากทุกโฟลเดอร์ที่เป็นไปได้ในเครื่อง
            possible_audio_paths = [
                os.path.join(r"D:\xampp\htdocs\Ad\uploads\scene_voices", audio_filename),
                os.path.join(r"D:\xampp\htdocs\Ad\uploads\audio", audio_filename),
                os.path.join(base_dir, "uploads", "scene_voices", audio_filename),
                os.path.join(base_dir, "uploads", "audio", audio_filename),
                os.path.join(comfy_input_dir, audio_filename) if comfy_input_dir else ""
            ]

            found_audio_path = next((p for p in possible_audio_paths if p and os.path.exists(p)), None)

            if found_audio_path and comfy_input_dir and os.path.exists(comfy_input_dir):
                dest_path = os.path.join(comfy_input_dir, audio_filename)
                if os.path.abspath(found_audio_path) != os.path.abspath(dest_path):
                    shutil.copy2(found_audio_path, dest_path)
                actual_audio_in_comfy = audio_filename
                print(f"[VideoGen] พบไฟล์เสียงและคัดลอกเข้า ComfyUI/input แล้ว: {actual_audio_in_comfy}")
            else:
                print(f"[VideoGen WARNING] หาไฟล์เสียงไม่พบ: {audio_filename}")

        

        char_lock_filename = (data.get("char_lock_filename") or "").strip()
        product_lock_filename = (data.get("product_lock_filename") or "").strip()
        motion_video_filename = (data.get("motion_video_filename") or "").strip()

        duration_sec = float(data.get("duration") or 3.0)
        scene_index = int(data.get("scene_index") or 0)

        if not image_filename:
            return web.json_response(
                {"error": "ไม่พบภาพนิ่งตั้งต้น กรุณากด 1. เจนภาพนิ่ง หรือดึงเฟรมสุดท้ายก่อนครับ"},
                status=400,
            )

        comfy_input_dir = folder_paths.get_input_directory()
        copied_start_img = _find_and_copy_to_comfy_input(
            image_filename, ["scenes", "characters", "products"], comfy_input_dir
        )
        if not copied_start_img:
            return web.json_response({"error": f"ไม่พบไฟล์ภาพตั้งต้น: {image_filename}"}, status=404)

        if "char_lock_file" in uploaded_files:
            orig_fn, f_bytes = uploaded_files["char_lock_file"]
            ext = os.path.splitext(orig_fn)[1].lower() or ".png"
            char_lock_filename = f"char_lock_{uuid.uuid4().hex[:8]}{ext}"
            os.makedirs(os.path.join(UPLOADS_DIR, "characters"), exist_ok=True)
            with open(os.path.join(UPLOADS_DIR, "characters", char_lock_filename), "wb") as f:
                f.write(f_bytes)

        if "product_lock_file" in uploaded_files:
            orig_fn, f_bytes = uploaded_files["product_lock_file"]
            ext = os.path.splitext(orig_fn)[1].lower() or ".png"
            product_lock_filename = f"prod_lock_{uuid.uuid4().hex[:8]}{ext}"
            os.makedirs(os.path.join(UPLOADS_DIR, "products"), exist_ok=True)
            with open(os.path.join(UPLOADS_DIR, "products", product_lock_filename), "wb") as f:
                f.write(f_bytes)

        if "motion_video_file" in uploaded_files:
            orig_fn, f_bytes = uploaded_files["motion_video_file"]
            ext = os.path.splitext(orig_fn)[1].lower() or ".mp4"
            motion_video_filename = f"motion_ref_{uuid.uuid4().hex[:8]}{ext}"
            os.makedirs(os.path.join(UPLOADS_DIR, "videos"), exist_ok=True)
            with open(os.path.join(UPLOADS_DIR, "videos", motion_video_filename), "wb") as f:
                f.write(f_bytes)

        copied_audio = _find_and_copy_to_comfy_input(
            audio_filename, ["scene_voices", "voice_refs", "music"], comfy_input_dir
        ) if audio_filename else ""

        copied_char_img = _find_and_copy_to_comfy_input(
            char_lock_filename, ["characters", "scenes"], comfy_input_dir
        ) if char_lock_filename else ""

        copied_prod_img = _find_and_copy_to_comfy_input(
            product_lock_filename, ["products", "props", "scenes"], comfy_input_dir
        ) if product_lock_filename else ""

        copied_motion_vid = _find_and_copy_to_comfy_input(
            motion_video_filename, ["videos"], comfy_input_dir
        ) if motion_video_filename else ""

        use_audio_ref = bool(voice_mode == "character" and copied_audio and speech_text)

        wf_names = ["H3Rev2VCombind_api (2).json", "H3Rev2VCombind_api_2.json"]
        candidate_paths = []
        for wfn in wf_names:
            candidate_paths.extend([
                os.path.join(WEB_UI_DIR, "workflows", wfn),
                os.path.join(WEB_UI_DIR, "workflow", wfn),
                os.path.join(WEB_UI_DIR, wfn),
                os.path.join(os.path.dirname(os.path.abspath(__file__)), "workflows", wfn),
                os.path.join(folder_paths.base_path, "user", "default", "workflows", wfn),
            ])

        wf_path = next((p for p in candidate_paths if os.path.exists(p)), None)
        if not wf_path:
            return web.json_response({"error": "ไม่พบไฟล์ H3Rev2VCombind_api (2).json"}, status=404)

        with open(wf_path, "r", encoding="utf-8") as f:
            workflow = json.load(f)

        if "1" in workflow:
            workflow["1"]["inputs"]["image"] = copied_start_img

        sampler_inputs = workflow.get("7", {}).get("inputs", {})
        sampler_inputs["reference_images.ref_image_0"] = ["1", 0]

        actual_has_prod = False
        actual_has_char = False
        char_tag_name = "<Picture 3>"

        if copied_prod_img:
            workflow["20"] = {"inputs": {"image": copied_prod_img}, "class_type": "LoadImage"}
            sampler_inputs["reference_images.ref_image_1"] = ["20", 0]
            actual_has_prod = True
        else:
            sampler_inputs.pop("reference_images.ref_image_1", None)

        if copied_char_img:
            if "17" not in workflow:
                workflow["17"] = {"inputs": {"image": copied_char_img}, "class_type": "LoadImage"}
            else:
                workflow["17"]["inputs"]["image"] = copied_char_img
            sampler_inputs["reference_images.ref_image_2"] = ["17", 0]
            actual_has_char = True
            char_tag_name = "<Picture 3>"
        else:
            workflow.pop("17", None)
            sampler_inputs.pop("reference_images.ref_image_2", None)
        if use_audio_ref:
            if "4" not in workflow:
                workflow["4"] = {"inputs": {"audio": copied_audio}, "class_type": "LoadAudio"}
            else:
                workflow["4"]["inputs"]["audio"] = copied_audio
            sampler_inputs["source_audio"] = ["4", 0]
        else:
            workflow.pop("4", None)
            sampler_inputs.pop("source_audio", None)

        if copied_motion_vid:
            workflow["23"] = {"inputs": {"file": copied_motion_vid}, "class_type": "LoadVideo"}
            sampler_inputs["reference_video"] = ["23", 0]
        else:
            sampler_inputs.pop("reference_video", None)

        final_vid_prompt = build_scene_video_prompt_with_conditions(
            subject_prompt=subject_prompt,
            voice_mode=voice_mode,
            has_audio_and_speech=use_audio_ref,
            speech_text=speech_text,
            has_motion_video=bool(copied_motion_vid),
            has_product_pic=actual_has_prod,
            has_char_ref_pic=actual_has_char,
            char_tag=char_tag_name,
           
        )
       
        num_frames = (max(17, int(round(duration_sec * 24))))+1
        # บันทึก Prompt ล่าสุดลงไฟล์ .txt เพื่อตรวจสอบและ Copy ไปทดสอบใน ComfyUI
        prompt_log_dir = os.path.join(UPLOADS_DIR, "videos")
        os.makedirs(prompt_log_dir, exist_ok=True)
        with open(os.path.join(prompt_log_dir, "last_prompt.txt"), "w", encoding="utf-8") as pf:
            pf.write(final_vid_prompt)
        with open(os.path.join(prompt_log_dir, f"duration={num_frames} prompt_scene_{scene_index + 1:03d}.txt"), "w", encoding="utf-8") as pf_sc:
            pf_sc.write(final_vid_prompt)

        megapixels = float(data.get("megapixels") or 0.0)
        if data.get("width") and data.get("height"):
            target_w = int(data["width"])
            target_h = int(data["height"])
        elif megapixels > 0:
            ratio = 9.0 / 16.0
            total_px = megapixels * 1_000_000.0
            target_h = max(128, int(round(math.sqrt(total_px / ratio) / 32.0) * 32))
            target_w = max(128, int(round((target_h * ratio) / 32.0) * 32))
        else:
            target_w = int(workflow.get("9", {}).get("inputs", {}).get("width", 416))
            target_h = int(workflow.get("9", {}).get("inputs", {}).get("height", 864))

      #  if use_audio_ref and copied_audio:
      #      try:
      #          import wave
      #          wav_path = os.path.join(comfy_input_dir, copied_audio)
      #          if wav_path.lower().endswith(".wav") and os.path.exists(wav_path):
      #              with wave.open(wav_path, "rb") as wf:
      #                  exact_audio_sec = wf.getnframes() / float(wf.getframerate())
      #                  if exact_audio_sec > 0.3:
      #                      duration_sec = max(duration_sec, round(exact_audio_sec + 0.15, 2))
      #      except Exception:
      #          pass

        
        #if "9" in workflow:
        workflow["9"]["inputs"]["width"] = target_w
        workflow["9"]["inputs"]["height"] = target_h
        workflow["9"]["inputs"]["length"] = num_frames

        raw_seed = data.get("seed")
        if raw_seed is not None and str(raw_seed).strip() != "":
            seed_val = int(raw_seed)
        else:
            seed_val = random.randint(1, 999999999999999)

        if "7" in workflow:
            workflow["7"]["inputs"]["prompt"] = final_vid_prompt
            workflow["7"]["inputs"]["seed"] = seed_val

        if "8" in workflow:
            workflow["8"]["inputs"]["filename_prefix"] = f"video/tela_ref2v/scene_{scene_index + 1:03d}"

        save_dir = os.path.join(UPLOADS_DIR, "videos")
        os.makedirs(save_dir, exist_ok=True)
        out_vid_name = f"vid_{uuid.uuid4().hex[:8]}.mp4"
        dst_vid_path = os.path.join(save_dir, out_vid_name)

        client_id = (data.get("client_id") or "").strip()
        comfy_payload = {"prompt": workflow}
        if client_id:
            comfy_payload["client_id"] = client_id

        comfy_base = "http://localhost:8188"
        async with aiohttp.ClientSession() as session:
            async with session.post(f"{comfy_base}/prompt", json=comfy_payload) as resp:
                res_json = await resp.json()
                if "error" in res_json:
                    return web.json_response({"error": str(res_json["error"])}, status=400)
                prompt_id = res_json["prompt_id"]

            for _ in range(400):
                await asyncio.sleep(1.5)
                async with session.get(f"{comfy_base}/history/{prompt_id}") as h_resp:
                    hist = await h_resp.json()
                    if prompt_id in hist:
                        outputs = hist[prompt_id].get("outputs", {})
                        for out_nid, out_data in outputs.items():
                            if isinstance(out_data, dict):
                                vid_list = out_data.get("videos") or out_data.get("gifs") or out_data.get("images") or []
                                for item in vid_list:
                                    fn = item.get("filename", "")
                                    if fn.lower().endswith((".mp4", ".webm", ".mov")):
                                        src_out = os.path.join(
                                            folder_paths.get_output_directory(),
                                            item.get("subfolder", ""),
                                            fn,
                                        )
                                        if os.path.exists(src_out):
                                            shutil.copy2(src_out, dst_vid_path)

                                            if use_audio_ref and copied_audio:
                                                src_audio_full = os.path.join(comfy_input_dir, copied_audio)
                                                ffmpeg_exe = shutil.which("ffmpeg")
                                                if not ffmpeg_exe:
                                                    try:
                                                        import imageio_ffmpeg
                                                        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
                                                    except Exception:
                                                        ffmpeg_exe = None

                                                if ffmpeg_exe and os.path.exists(src_audio_full):
                                                    muxed_vid_path = dst_vid_path + ".muxed.mp4"
                                                    cmd = [
                                                        ffmpeg_exe, "-y",
                                                        "-i", dst_vid_path,
                                                        "-i", src_audio_full,
                                                        "-filter_complex", "[0:a]volume=0.35[sfx];[1:a]volume=1.0[vo];[sfx][vo]amix=inputs=2:duration=longest:dropout_transition=2[aout]",
                                                        "-map", "0:v:0",
                                                        "-map", "[aout]",
                                                        "-c:v", "copy",
                                                        "-c:a", "aac", "-b:a", "192k",
                                                        "-shortest",
                                                        muxed_vid_path
                                                    ]
                                                    await asyncio.to_thread(subprocess.run, cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                                                    if os.path.exists(muxed_vid_path):
                                                        os.replace(muxed_vid_path, dst_vid_path)

                                            return web.json_response({
                                                "status": "success",
                                                "filename": out_vid_name,
                                                "video_url": f"/studio/uploads/videos/{out_vid_name}",
                                                "built_prompt": final_vid_prompt,
                                                "seed": seed_val,
                                            })

        return web.json_response({"error": "หมดเวลารอการสร้างวิดีโอจาก H3Rev2VCombind"}, status=504)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return web.json_response({"error": str(e)}, status=500)
    
    
@PromptServer.instance.routes.post("/director_api/extract_last_frame")
async def api_extract_last_frame(request):
    try:
        data = await request.json()
        video_filename = data.get("video_filename", "").strip()
        if not video_filename:
            return web.json_response({"error": "ไม่พบชื่อไฟล์วิดีโอ"}, status=400)

        vid_path = os.path.join(UPLOADS_DIR, "videos", video_filename)
        if not os.path.exists(vid_path):
            return web.json_response({"error": f"ไม่พบไฟล์วิดีโอ: {video_filename}"}, status=404)

        cap = cv2.VideoCapture(vid_path)
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        if total_frames > 1:
            cap.set(cv2.CAP_PROP_POS_FRAMES, total_frames - 1)
        ret, frame = cap.read()
        cap.release()

        if not ret or frame is None:
            return web.json_response({"error": "ไม่สามารถอ่านเฟรมสุดท้ายจากวิดีโอได้"}, status=500)

        save_dir = os.path.join(UPLOADS_DIR, "scenes")
        os.makedirs(save_dir, exist_ok=True)
        frame_fname = f"lastframe_{uuid.uuid4().hex[:8]}.png"
        cv2.imwrite(os.path.join(save_dir, frame_fname), frame)

        return web.json_response({
            "status": "success",
            "filename": frame_fname,
            "image_url": f"/studio/uploads/scenes/{frame_fname}"
        })
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

# =========================================================================
# 18. API เลื่อนดูเฟรมวิดีโอ + ตัดคลิปซีนก่อนหน้า + คลังดนตรี MiniMax Music
# =========================================================================
@PromptServer.instance.routes.post("/director_api/video_frame_info")
async def api_video_frame_info(request):
    try:
        data = await request.json()
        video_filename = data.get("video_filename", "").strip()
        vid_path = os.path.join(UPLOADS_DIR, "videos", video_filename)
        if not os.path.exists(vid_path):
            return web.json_response({"error": f"ไม่พบไฟล์วิดีโอ: {video_filename}"}, status=404)

        cap = cv2.VideoCapture(vid_path)
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        fps = cap.get(cv2.CAP_PROP_FPS) or 24.0
        cap.release()
        return web.json_response({
            "status": "success",
            "total_frames": max(1, total_frames),
            "fps": fps,
            "duration": round(total_frames / fps, 2)
        })
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

@PromptServer.instance.routes.post("/director_api/get_specific_frame")
async def api_get_specific_frame(request):
    import base64
    try:
        data = await request.json()
        video_filename = data.get("video_filename", "").strip()
        frame_idx = int(data.get("frame_index", 0))
        vid_path = os.path.join(UPLOADS_DIR, "videos", video_filename)
        if not os.path.exists(vid_path):
            return web.json_response({"error": "ไม่พบไฟล์วิดีโอ"}, status=404)

        cap = cv2.VideoCapture(vid_path)
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        safe_idx = max(0, min(frame_idx, total - 1))
        cap.set(cv2.CAP_PROP_POS_FRAMES, safe_idx)
        ret, frame = cap.read()
        cap.release()
        if not ret or frame is None:
            return web.json_response({"error": "อ่านเฟรมไม่สำเร็จ"}, status=500)

        _, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
        b64_str = base64.b64encode(buf).decode("utf-8")
        return web.json_response({"status": "success", "frame_index": safe_idx, "image_base64": f"data:image/jpeg;base64,{b64_str}"})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

@PromptServer.instance.routes.post("/director_api/commit_frame_and_trim")
async def api_commit_frame_and_trim(request):
    import subprocess
    try:
        data = await request.json()
        video_filename = data.get("video_filename", "").strip()
        frame_idx = int(data.get("frame_index", 0))
        trim_remaining = bool(data.get("trim_remaining", True))

        vid_dir = os.path.join(UPLOADS_DIR, "videos")
        scene_dir = os.path.join(UPLOADS_DIR, "scenes")
        os.makedirs(scene_dir, exist_ok=True)

        vid_path = os.path.join(vid_dir, video_filename)
        if not os.path.exists(vid_path):
            return web.json_response({"error": "ไม่พบไฟล์วิดีโอ"}, status=404)

        cap = cv2.VideoCapture(vid_path)
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        fps = cap.get(cv2.CAP_PROP_FPS) or 24.0
        safe_idx = max(0, min(frame_idx, total - 1))
        cap.set(cv2.CAP_PROP_POS_FRAMES, safe_idx)
        ret, frame = cap.read()
        cap.release()

        if not ret or frame is None:
            return web.json_response({"error": "ดึงเฟรมภาพไม่สำเร็จ"}, status=500)

        frame_fname = f"picked_frame_{uuid.uuid4().hex[:8]}.png"
        cv2.imwrite(os.path.join(scene_dir, frame_fname), frame)

        ffmpeg_exe = shutil.which("ffmpeg")
        if not ffmpeg_exe:
            try:
                import imageio_ffmpeg
                ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
            except Exception:
                ffmpeg_exe = None

        trimmed_vid_name = video_filename
        if trim_remaining and safe_idx < (total - 1) and ffmpeg_exe:
            cut_sec = max(0.2, (safe_idx + 1) / fps)
            trimmed_vid_name = f"trimmed_{uuid.uuid4().hex[:8]}.mp4"
            trimmed_path = os.path.join(vid_dir, trimmed_vid_name)
            cmd = [ffmpeg_exe, "-y", "-i", vid_path, "-t", f"{cut_sec:.3f}", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", trimmed_path]
            await asyncio.to_thread(subprocess.run, cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if not os.path.exists(trimmed_path):
                trimmed_vid_name = video_filename

        return web.json_response({
            "status": "success",
            "frame_filename": frame_fname,
            "frame_url": f"/studio/uploads/scenes/{frame_fname}",
            "trimmed_video_filename": trimmed_vid_name,
            "trimmed_video_url": f"/studio/uploads/videos/{trimmed_vid_name}",
            "backup_video_filename": video_filename
        })
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

@PromptServer.instance.routes.get("/director_api/music_list")
async def api_music_list(request):
    conn = get_db_connection()
    try:
        with conn.cursor(dictionary=True) as cur:
            cur.execute("SELECT * FROM music_library ORDER BY id DESC")
            rows = cur.fetchall()
            for r in rows:
                if r.get("created_at") is not None:
                    r["created_at"] = str(r["created_at"])
        return web.json_response({"status": "success", "items": rows})
    finally:
        conn.close()

@PromptServer.instance.routes.post("/director_api/upload_music")
async def api_upload_music(request):
    try:
        reader = await request.multipart()
        title, music_prompt, lyrics, scope_type = "เพลงประกอบโฆษณา", "", "", "full_clip"
        saved_fname = ""
        save_dir = os.path.join(UPLOADS_DIR, "music")
        os.makedirs(save_dir, exist_ok=True)

        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name == "title":
                title = (await part.text()).strip() or title
            elif part.name == "music_prompt":
                music_prompt = (await part.text()).strip()
            elif part.name == "lyrics":
                lyrics = (await part.text()).strip()
            elif part.name == "scope_type":
                scope_type = (await part.text()).strip() or "full_clip"
            elif part.name == "file" and part.filename:
                ext = os.path.splitext(part.filename)[1] or ".mp3"
                saved_fname = f"bgm_{uuid.uuid4().hex[:8]}{ext}"
                with open(os.path.join(save_dir, saved_fname), "wb") as f:
                    while True:
                        chunk = await part.read_chunk()
                        if not chunk:
                            break
                        f.write(chunk)

        if not saved_fname:
            return web.json_response({"error": "ไม่พบไฟล์เสียงที่อัปโหลด"}, status=400)

        conn = get_db_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO music_library (title, music_prompt, lyrics, file_name, scope_type) VALUES (%s, %s, %s, %s, %s)",
                    (title, music_prompt, lyrics, saved_fname, scope_type)
                )
            conn.commit()
        finally:
            conn.close()

        return web.json_response({"status": "success", "file_name": saved_fname})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

@PromptServer.instance.routes.post("/director_api/cancel_comfy_job")
async def api_cancel_comfy_job(request):
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post("http://localhost:8188/interrupt") as resp:
                return web.json_response({"status": "interrupted"})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

@PromptServer.instance.routes.post("/director_api/get_product_brief")
async def api_get_product_brief(request):
    try:
        data = await request.json()
        product_id = data.get("product_id")
        if not product_id:
            return web.json_response({"brief_content": ""})

        conn = get_db_connection()
        try:
            with conn.cursor(dictionary=True) as cur:
                cur.execute(
                    "SELECT brief_content FROM creative_briefs WHERE product_id = %s ORDER BY id DESC LIMIT 1",
                    (product_id,)
                )
                row = cur.fetchone()
                return web.json_response({"brief_content": row["brief_content"] if row else ""})
        finally:
            conn.close()
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

# =========================================================================
# 19. API สร้างดนตรีประกอบจาก MiniMax Music 3
# =========================================================================
@PromptServer.instance.routes.post("/director_api/generate_music")
async def api_generate_music(request):
    try:
        data = await request.json()
        music_prompt = data.get("music_prompt", "").strip()
        lyrics = data.get("lyrics", "").strip()
        duration_sec = max(3, int(round(float(data.get("duration", 15)))))
        scope_type = data.get("scope_type", "full_clip").strip()
        title = data.get("title", "เพลงประกอบโฆษณา").strip()

        if not music_prompt:
            return web.json_response({"error": "กรุณาระบุ Music Prompt ก่อนสร้างเพลงครับ"}, status=400)

        wf_path = os.path.join(WEB_UI_DIR, "workflows", "minimax_music_api.json")
        if not os.path.exists(wf_path):
            return web.json_response({"error": f"ไม่พบไฟล์ Workflow: {wf_path}"}, status=404)

        with open(wf_path, "r", encoding="utf-8") as f:
            workflow = json.load(f)

        if "37:13" in workflow:
            workflow["37:13"]["inputs"]["caption"] = music_prompt
            workflow["37:13"]["inputs"]["lyrics"] = lyrics
            workflow["37:13"]["inputs"]["max_duration"] = duration_sec
        if "37:38" in workflow:
            workflow["37:38"]["inputs"]["seed"] = random.randint(1, 99999999999999)

        save_dir = os.path.join(UPLOADS_DIR, "music")
        os.makedirs(save_dir, exist_ok=True)
        out_audio_name = f"bgm_{uuid.uuid4().hex[:8]}.mp3"
        dst_audio_path = os.path.join(save_dir, out_audio_name)

        comfy_base = "http://localhost:8188"
        async with aiohttp.ClientSession() as session:
            async with session.post(f"{comfy_base}/prompt", json={"prompt": workflow}) as resp:
                res_json = await resp.json()
                if "error" in res_json:
                    return web.json_response({"error": str(res_json["error"])}, status=400)
                prompt_id = res_json["prompt_id"]

            for _ in range(300):
                await asyncio.sleep(1.5)
                async with session.get(f"{comfy_base}/history/{prompt_id}") as h_resp:
                    hist = await h_resp.json()
                    if prompt_id in hist:
                        outputs = hist[prompt_id].get("outputs", {})
                        for out_nid, out_data in outputs.items():
                            if isinstance(out_data, dict):
                                audio_list = out_data.get("audio") or out_data.get("audios") or out_data.get("files") or []
                                for item in audio_list:
                                    fn = item.get("filename", "")
                                    if fn.lower().endswith((".mp3", ".wav", ".flac", ".ogg")):
                                        src_out = os.path.join(folder_paths.get_output_directory(), item.get("subfolder", ""), fn)
                                        if os.path.exists(src_out):
                                            shutil.copy2(src_out, dst_audio_path)

                                            try:
                                                conn = get_db_connection()
                                                with conn.cursor() as cur:
                                                    cur.execute(
                                                        "INSERT INTO music_library (title, music_prompt, lyrics, file_name, duration_sec, scope_type) VALUES (%s, %s, %s, %s, %s, %s)",
                                                        (title, music_prompt, lyrics, out_audio_name, duration_sec, scope_type)
                                                    )
                                                conn.commit()
                                                conn.close()
                                            except Exception as db_err:
                                                print("Save music_library warning:", db_err)

                                            return web.json_response({
                                                "status": "success",
                                                "filename": out_audio_name,
                                                "audio_url": f"/studio/uploads/music/{out_audio_name}"
                                            })

        return web.json_response({"error": "หมดเวลารอการสร้างเพลงจาก MiniMax Music 3"}, status=504)
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

# =========================================================================
# 20. API คลังเสียงอ้างอิง F5-TTS + ถอดเสียง STT (หน้า 05_voice_f5tts.html)
# =========================================================================
def ensure_voice_library_table(conn):
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS voice_library (
                id INT AUTO_INCREMENT PRIMARY KEY,
                voice_name VARCHAR(120) NOT NULL,
                gender VARCHAR(32) NOT NULL DEFAULT 'unknown',
                age_group VARCHAR(32) NOT NULL DEFAULT 'adult',
                emotion VARCHAR(64) NOT NULL DEFAULT 'weak',
                sample_text TEXT,
                audio_filename VARCHAR(255) NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                UNIQUE KEY uq_voice_emotion (voice_name, emotion)
            ) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci
        """)
        for col_sql in [
            "ALTER TABLE voice_library ADD COLUMN gender VARCHAR(32) NOT NULL DEFAULT 'unknown' AFTER voice_name",
            "ALTER TABLE voice_library ADD COLUMN age_group VARCHAR(32) NOT NULL DEFAULT 'adult' AFTER gender",
        ]:
            try:
                cur.execute(col_sql)
            except Exception as e:
                if "Duplicate column name" not in str(e):
                    raise
    conn.commit()

@PromptServer.instance.routes.post("/director_api/transcribe_audio")
async def api_transcribe_audio(request):
    try:
        import tempfile
        temp_path = None
        try:
            if request.content_type.startswith("multipart/"):
                reader = await request.multipart()
                audio_bytes = None
                ext = ".wav"
                while True:
                    part = await reader.next()
                    if part is None:
                        break
                    if part.name == "audio_file":
                        ext = os.path.splitext(part.filename or "audio.wav")[1].lower() or ".wav"
                        audio_bytes = await part.read()
                if not audio_bytes:
                    return web.json_response({"error": "ไม่พบไฟล์เสียงสำหรับถอดข้อความ"}, status=400)
                with tempfile.NamedTemporaryFile(delete=False, suffix=ext) as tf:
                    tf.write(audio_bytes)
                    temp_path = tf.name
                text_out = _transcribe_file_path(temp_path)
            else:
                data = await request.json()
                audio_filename = os.path.basename((data.get("audio_filename") or "").strip())
                if not audio_filename:
                    return web.json_response({"error": "ไม่พบชื่อไฟล์เสียง"}, status=400)
                candidate_paths = [
                    os.path.join(VOICE_REFS_DIR, audio_filename),
                    os.path.join(F5TTS_INPUT_DIR, audio_filename),
                    os.path.join(folder_paths.get_input_directory(), audio_filename),
                ]
                found_path = next((p for p in candidate_paths if os.path.exists(p)), None)
                if not found_path:
                    return web.json_response({"error": f"ไม่พบไฟล์เสียง {audio_filename}"}, status=404)
                text_out = _transcribe_file_path(found_path)

            return web.json_response({"status": "success", "text": text_out})
        finally:
            if temp_path and os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except Exception:
                    pass
    except ImportError:
        return web.json_response({"error": "ยังไม่ได้ติดตั้ง faster-whisper กรุณารัน: pip install faster-whisper"}, status=500)
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

@PromptServer.instance.routes.get("/director_api/voice_library")
async def api_get_voice_library(request):
    try:
        conn = get_db_connection()
        ensure_voice_library_table(conn)
        with conn.cursor(dictionary=True) as cur:
            cur.execute("""
                SELECT id, voice_name, gender, age_group, emotion, sample_text, audio_filename, updated_at
                FROM voice_library
                ORDER BY voice_name ASC, emotion ASC, id DESC
            """)
            rows = cur.fetchall()
        conn.close()
        for r in rows:
            if r.get("updated_at") is not None:
                r["updated_at"] = str(r["updated_at"])
            r["audio_url"] = f"/studio/uploads/voice_refs/{r['audio_filename']}"
        return web.json_response({"voices": rows})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

@PromptServer.instance.routes.post("/director_api/voice_library/upload")
async def api_upload_voice_library(request):
    try:
        reader = await request.multipart()
        voice_name = ""
        gender = "unknown"
        age_group = "adult"
        emotion = "weak"
        sample_text = ""
        uploaded_bytes = None
        orig_ext = ".wav"

        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name == "voice_name":
                voice_name = (await part.text()).strip()
            elif part.name == "gender":
                gender = (await part.text()).strip() or "unknown"
            elif part.name == "age_group":
                age_group = (await part.text()).strip() or "adult"
            elif part.name == "emotion":
                emotion = (await part.text()).strip() or "weak"
            elif part.name == "sample_text":
                sample_text = (await part.text()).strip()
            elif part.name == "audio_file":
                fn = part.filename or "ref.wav"
                orig_ext = os.path.splitext(fn)[1].lower() or ".wav"
                uploaded_bytes = await part.read()

        if not voice_name:
            return web.json_response({"error": "กรุณาระบุชื่อของเสียง"}, status=400)
        if not uploaded_bytes:
            return web.json_response({"error": "กรุณาเลือกไฟล์เสียงที่ต้องการอัปโหลด"}, status=400)

        os.makedirs(VOICE_REFS_DIR, exist_ok=True)
        safe_fname = f"ref_{uuid.uuid4().hex[:8]}{orig_ext}"
        ref_path = os.path.join(VOICE_REFS_DIR, safe_fname)
        with open(ref_path, "wb") as f:
            f.write(uploaded_bytes)

        os.makedirs(F5TTS_INPUT_DIR, exist_ok=True)
        shutil.copy2(ref_path, os.path.join(F5TTS_INPUT_DIR, safe_fname))

        comfy_input_dir = folder_paths.get_input_directory()
        if comfy_input_dir and os.path.isdir(comfy_input_dir):
            shutil.copy2(ref_path, os.path.join(comfy_input_dir, safe_fname))

        conn = get_db_connection()
        ensure_voice_library_table(conn)
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO voice_library (voice_name, gender, age_group, emotion, sample_text, audio_filename)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    gender = VALUES(gender),
                    age_group = VALUES(age_group),
                    sample_text = VALUES(sample_text),
                    audio_filename = VALUES(audio_filename)
            """, (voice_name, gender, age_group, emotion, sample_text, safe_fname))
        conn.commit()
        conn.close()

        return web.json_response({
            "status": "success",
            "audio_filename": safe_fname,
            "audio_url": f"/studio/uploads/voice_refs/{safe_fname}"
        })
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

@PromptServer.instance.routes.post("/director_api/voice_library/update")
async def api_update_voice_library(request):
    try:
        data = await request.json()
        voice_id = int(data.get("id", 0))
        voice_name = (data.get("voice_name") or "").strip()
        gender = (data.get("gender") or "unknown").strip()
        age_group = (data.get("age_group") or "adult").strip()
        emotion = (data.get("emotion") or "weak").strip()
        sample_text = (data.get("sample_text") or "").strip()

        if not voice_id or not voice_name:
            return web.json_response({"error": "ข้อมูลไม่ครบถ้วน"}, status=400)

        conn = get_db_connection()
        ensure_voice_library_table(conn)
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE voice_library
                SET voice_name = %s, gender = %s, age_group = %s, emotion = %s, sample_text = %s
                WHERE id = %s
            """, (voice_name, gender, age_group, emotion, sample_text, voice_id))
        conn.commit()
        conn.close()

        return web.json_response({"status": "success"})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

@PromptServer.instance.routes.post("/director_api/voice_library/delete")
async def api_delete_voice_library(request):
    try:
        data = await request.json()
        voice_id = int(data.get("id", 0))
        if not voice_id:
            return web.json_response({"error": "ไม่พบ id รายการ"}, status=400)

        conn = get_db_connection()
        ensure_voice_library_table(conn)
        with conn.cursor(dictionary=True) as cur:
            cur.execute("SELECT audio_filename FROM voice_library WHERE id = %s", (voice_id,))
            row = cur.fetchone()
            cur.execute("DELETE FROM voice_library WHERE id = %s", (voice_id,))
        conn.commit()
        conn.close()

        if row and row.get("audio_filename"):
            fname = os.path.basename(row["audio_filename"])
            for p in [
                os.path.join(VOICE_REFS_DIR, fname),
                os.path.join(F5TTS_INPUT_DIR, fname),
                os.path.join(folder_paths.get_input_directory(), fname),
            ]:
                if os.path.exists(p):
                    try:
                        os.remove(p)
                    except Exception:
                        pass

        return web.json_response({"status": "success"})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

# =========================================================================
# 21. เสิร์ฟไฟล์อัปโหลดและหน้าเว็บ UI
# =========================================================================
@PromptServer.instance.routes.get("/studio/uploads/{tail:.*}")
async def api_serve_studio_uploads(request):
    tail = request.match_info.get("tail", "").replace("/", os.sep)
    full_path = os.path.abspath(os.path.join(UPLOADS_DIR, tail))
    base_abs = os.path.abspath(UPLOADS_DIR)
    if not full_path.startswith(base_abs) or not os.path.isfile(full_path):
        return web.Response(status=404, text="File not found")
    return web.FileResponse(full_path)

# =========================================================================
# 20.5 API สร้างเสียงพากย์รายซีนผ่าน SanookAI Drama-3 Thai พอร์ต 8081
# =========================================================================
DRAMA3_TTS_URL = "http://127.0.0.1:8081/v1/audio/speech"
SCENE_VOICES_DIR = os.path.join(UPLOADS_DIR, "scene_voices")


def _resolve_drama3_ref_audio(voice_name: str = "", emotion: str = "", explicit_sample_text: str = ""):
    """หาพาธไฟล์เสียงต้นแบบ .wav จริงในเครื่องและ sample_text จาก voice_library หรือ VOICE_REFS_DIR"""
    ref_filename = ""
    sample_text = (explicit_sample_text or "").strip()

    clean_v = (voice_name or "").strip()
    clean_emo = (emotion or "").strip()

    if clean_v:
        try:
            conn = get_db_connection()
            ensure_voice_library_table(conn)
            with conn.cursor(dictionary=True) as cur:
                if clean_emo:
                    cur.execute(
                        "SELECT audio_filename, sample_text FROM voice_library WHERE voice_name = %s AND emotion = %s ORDER BY id DESC LIMIT 1",
                        (clean_v, clean_emo),
                    )
                    row = cur.fetchone()
                else:
                    row = None

                if not row:
                    cur.execute(
                        "SELECT audio_filename, sample_text FROM voice_library WHERE voice_name = %s ORDER BY id DESC LIMIT 1",
                        (clean_v,),
                    )
                    row = cur.fetchone()
            conn.close()

            if row:
                ref_filename = os.path.basename(row.get("audio_filename") or "")
                if not sample_text:
                    sample_text = (row.get("sample_text") or "").strip()
        except Exception as db_err:
            print("[Drama-3 Voice Lookup Warning]:", db_err)

    if not ref_filename and clean_v.lower().endswith((".wav", ".mp3", ".flac", ".ogg", ".m4a")):
        ref_filename = os.path.basename(clean_v)

    ref_audio_path = ""
    if ref_filename:
        for d in (VOICE_REFS_DIR, folder_paths.get_input_directory()):
            try:
                p = os.path.join(d, ref_filename)
                if os.path.exists(p):
                    ref_audio_path = p
                    break
            except Exception:
                continue

    return ref_audio_path, sample_text


@PromptServer.instance.routes.post("/director_api/generate_scene_voice")
async def api_generate_scene_voice(request):
    try:
        data = await request.json()
        original_text = (data.get("text") or "").strip()
        if not original_text:
            return web.json_response({"error": "กรุณาระบุข้อความบทพูดก่อนสร้างเสียงครับ"}, status=400)

        tts_url = (data.get("tts_url") or DRAMA3_TTS_URL).rstrip("/")
        voice_name = (data.get("voice_name") or "").strip()
        emotion = (data.get("emotion") or "").strip()
        explicit_sample_text = (data.get("sample_text") or "").strip()
        ghost_echo = bool(data.get("ghost_echo"))

        tts_text = original_text
        print("ORIG_TEXT:", repr(original_text), "| TTS_TEXT:", repr(tts_text))

        ref_audio_path, resolved_sample_text = _resolve_drama3_ref_audio(
            voice_name=voice_name,
            emotion=emotion,
            explicit_sample_text=explicit_sample_text,
        )

        os.makedirs(SCENE_VOICES_DIR, exist_ok=True)
        comfy_8188_in = folder_paths.get_input_directory()

        payload = {"model": "drama3-max", "input": tts_text}
        if ref_audio_path:
            payload["voice_ref"] = ref_audio_path
            if resolved_sample_text:
                payload["reference_text"] = resolved_sample_text

        async with aiohttp.ClientSession() as session:
            async with session.post(
                tts_url,
                json=payload,
                headers={"Content-Type": "application/json"},
                timeout=aiohttp.ClientTimeout(total=120),
            ) as resp:
                if resp.status != 200:
                    err_text = (await resp.text())[:300]
                    return web.json_response(
                        {"error": f"SanookAI Drama-3 (:8081) ปฏิเสธคำขอ ({resp.status}): {err_text}"},
                        status=400,
                    )
                audio_bytes = await resp.read()

        if not audio_bytes:
            return web.json_response({"error": "ไม่ได้รับไฟล์เสียงจาก SanookAI Drama-3 (:8081)"}, status=500)

        saved_name = f"scene_vo_{uuid.uuid4().hex[:8]}.wav"
        saved_path = os.path.join(SCENE_VOICES_DIR, saved_name)
        with open(saved_path, "wb") as f:
            f.write(audio_bytes)

        try:
            if comfy_8188_in and os.path.isdir(comfy_8188_in):
                shutil.copy2(saved_path, os.path.join(comfy_8188_in, saved_name))
        except Exception as copy_err:
            print("[Copy Voice to 8188 Input Warning]:", copy_err)

        if ghost_echo and os.path.exists(saved_path):
            try:
                import shutil
                import sys
                ffmpeg_bin = shutil.which("ffmpeg")
                if not ffmpeg_bin:
                    # ค้นหา ffmpeg.exe ในโฟลเดอร์ข้างเคียงของ Python / ComfyUI Portable
                    py_dir = os.path.dirname(sys.executable)
                    for cand in (
                        os.path.join(py_dir, "ffmpeg.exe"),
                        os.path.join(py_dir, "Scripts", "ffmpeg.exe"),
                        os.path.join(os.path.dirname(py_dir), "ffmpeg.exe"),
                        r"C:\ffmpeg\bin\ffmpeg.exe",
                    ):
                        if os.path.exists(cand):
                            ffmpeg_bin = cand
                            break

                if not ffmpeg_bin:
                    print("[Ghost Echo Warning]: ไม่พบ ffmpeg.exe ในเครื่อง!")
                else:
                    tmp_echo = saved_path + ".echo.wav"
                    # เติมความเงียบท้ายคลิป 1.2 วินาทีก่อนใส่ Echo เพื่อไม่ให้หางเสียงก้องโดนตัดขาดตอนจบประโยค
                    af_filter = "apad=pad_dur=0.8,aecho=0.85:0.85:160|320:0.35|0.18"
                    res_ff = await asyncio.to_thread(
                        subprocess.run,
                        [ffmpeg_bin, "-y", "-i", saved_path, "-af", af_filter, tmp_echo],
                        capture_output=True,
                        text=True,
                    )
                    if res_ff.returncode == 0 and os.path.exists(tmp_echo):
                        os.replace(tmp_echo, saved_path)
                        print("[Ghost Echo] ใส่เอฟเฟกต์เสียงก้องสำเร็จ:", saved_path)
                    else:
                        print("[Ghost Echo FFmpeg Error]:", res_ff.stderr[:300])
            except Exception as echo_err:
                print("[Ghost Echo Exception]:", echo_err)

        return web.json_response({
            "status": "success",
            "filename": saved_name,
            "audio_url": f"/studio/uploads/scene_voices/{saved_name}",
            "tts_text": tts_text,
        })
    except Exception as e:
        import traceback
        traceback.print_exc()
        return web.json_response({"error": f"{type(e).__name__}: {e}"}, status=500)
# =========================================================================
# 22. API พจนานุกรมคำอ่านและถอดคำอ่านแยกพยางค์ (MySQL + api_key.txt Rotation)
# =========================================================================
PRON_KEY_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "api_key.txt")
PRON_STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "api_key_state.json")
PRON_GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")


def ensure_tts_pronunciation_dict_table(conn):
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS tts_pronunciation_dict (
                id INT AUTO_INCREMENT PRIMARY KEY,
                word VARCHAR(255) NOT NULL,
                reading VARCHAR(255) NOT NULL,
                category VARCHAR(64) NOT NULL DEFAULT 'general',
                is_active TINYINT(1) NOT NULL DEFAULT 1,
                note VARCHAR(255) DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                UNIQUE KEY uq_word (word)
            ) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci
        """)
    conn.commit()


def load_pron_gemini_keys(file_path: str = PRON_KEY_FILE) -> list[str]:
    if not file_path or not os.path.isfile(file_path):
        return []
    keys = []
    with open(file_path, "r", encoding="utf-8") as f:
        for line in f:
            clean = line.strip()
            if not clean or clean.startswith("#"):
                continue
            if clean not in keys:
                keys.append(clean)
    return keys


def get_rotated_pron_keys(keys: list[str], state_file: str = PRON_STATE_FILE) -> list[tuple[int, str]]:
    count = len(keys)
    if count == 0:
        return []

    start_idx = 0
    if state_file and os.path.isfile(state_file):
        try:
            with open(state_file, "r", encoding="utf-8") as f:
                st = json.load(f)
            if isinstance(st, dict) and isinstance(st.get("next_index"), int):
                start_idx = st["next_index"] % count
        except Exception:
            start_idx = 0

    return [((start_idx + i) % count, keys[(start_idx + i) % count]) for i in range(count)]


def save_pron_key_pointer(used_orig_idx: int, total: int, state_file: str = PRON_STATE_FILE) -> None:
    if total <= 0 or not state_file:
        return
    next_idx = (used_orig_idx + 1) % total
    try:
        with open(state_file, "w", encoding="utf-8") as f:
            json.dump({"next_index": next_idx}, f, ensure_ascii=False)
    except Exception as e:
        print("[Pron Key State Warning]:", e)


def apply_reading_map_to_text(source_text: str, word_to_reading: dict[str, str]) -> str:
    if not source_text or not word_to_reading:
        return source_text

    sorted_words = sorted(word_to_reading.keys(), key=lambda w: len(w), reverse=True)
    out = source_text
    for word in sorted_words:
        reading = (word_to_reading.get(word) or "").strip()
        if not word or not reading:
            continue
        out = out.replace(word, reading)

    return re.sub(r"\s+", " ", out).strip()


async def call_gemini_pron_with_key_rotation(
    prompt: str,
    model: str = PRON_GEMINI_MODEL,
    key_file: str = PRON_KEY_FILE,
    state_file: str = PRON_STATE_FILE,
) -> dict:
    keys = load_pron_gemini_keys(key_file)
    payload = {
        "contents": [
            {
                "parts": [
                    {"text": prompt}
                ]
            }
        ],
        "generationConfig": {
            "responseMimeType": "application/json",
            "temperature": 0.15,
        },
    }

    last_err = ""
    last_code = 0

    if keys:
        ordered = get_rotated_pron_keys(keys, state_file)
        async with aiohttp.ClientSession() as session:
            for orig_idx, key in ordered:
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
                try:
                    async with session.post(
                        url,
                        params={"key": key},
                        json=payload,
                        timeout=aiohttp.ClientTimeout(total=20),
                    ) as resp:
                        code = resp.status
                        raw_txt = await resp.text()
                        if code == 200 and raw_txt:
                            save_pron_key_pointer(orig_idx, len(keys), state_file)
                            return {
                                "ok": True,
                                "http_code": 200,
                                "key_index": orig_idx,
                                "raw": raw_txt,
                            }
                        last_code = code
                        last_err = raw_txt or f"HTTP {code}"
                except Exception as exc:
                    last_err = str(exc)

    # Fallback ไปใช้ get_safe_gemini_client() ใน db_mysql.py หากไม่มี api_key.txt หรือทุกคีย์ในไฟล์ล้มเหลว
    try:
        from google.genai import types

        client = get_safe_gemini_client()
        gen_resp = await asyncio.to_thread(
            client.models.generate_content,
            model=model,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                temperature=0.15,
            ),
        )
        raw_fallback = json.dumps({
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {"text": gen_resp.text or '{"items":[]}'}
                        ]
                    }
                }
            ]
        }, ensure_ascii=False)
        return {
            "ok": True,
            "http_code": 200,
            "key_index": None,
            "raw": raw_fallback,
        }
    except Exception as fb_err:
        err_detail = last_err or str(fb_err)
        return {
            "ok": False,
            "http_code": last_code or 502,
            "error": f"เรียก Gemini ไม่สำเร็จทุกคีย์ใน api_key.txt: {err_detail}",
        }


async def handle_get_pronunciation_dict(request):
    try:
        active_only = request.query.get("active_only", "1").strip() == "1"
        conn = get_db_connection()
        ensure_tts_pronunciation_dict_table(conn)
        with conn.cursor(dictionary=True) as cur:
            if active_only:
                cur.execute(
                    "SELECT id, word, reading, category, is_active, note FROM tts_pronunciation_dict "
                    "WHERE is_active = 1 ORDER BY CHAR_LENGTH(word) DESC, id ASC"
                )
            else:
                cur.execute(
                    "SELECT id, word, reading, category, is_active, note FROM tts_pronunciation_dict "
                    "ORDER BY CHAR_LENGTH(word) DESC, id ASC"
                )
            rows = cur.fetchall()
        conn.close()
        return web.json_response({"ok": True, "status": "success", "items": rows})
    except Exception as e:
        return web.json_response({"ok": False, "error": str(e), "items": []}, status=500)


async def handle_resolve_pronunciation(request):
    try:
        try:
            body = await request.json()
            if not isinstance(body, dict):
                body = {}
        except Exception:
            post_data = await request.post()
            body = dict(post_data)

        text = str(body.get("text") or body.get("sentence") or "").strip()
        context = str(body.get("context") or "").strip()
        force_gemini = bool(body.get("force_gemini") or body.get("force_ai"))

        if not text:
            return web.json_response(
                {"ok": False, "error": "ไม่พบข้อความสำหรับถอดคำอ่าน"},
                status=400,
            )

        conn = get_db_connection()
        ensure_tts_pronunciation_dict_table(conn)
        with conn.cursor(dictionary=True) as cur:
            cur.execute(
                "SELECT id, word, reading, category, note FROM tts_pronunciation_dict "
                "WHERE is_active = 1 ORDER BY CHAR_LENGTH(word) DESC, id ASC"
            )
            dict_rows = cur.fetchall()

        matched_from_db = []
        word_to_reading: dict[str, str] = {}
        for row in dict_rows:
            w = str(row.get("word") or "").strip()
            r = re.sub(r"\s+", " ", str(row.get("reading") or "").strip())
            if w and r and w in text:
                matched_from_db.append({
                    "id": int(row["id"]),
                    "word": w,
                    "reading": r,
                    "category": row.get("category") or "general",
                    "source": "mysql",
                })
                word_to_reading[w] = r

        if matched_from_db and not force_gemini:
            conn.close()
            converted_text = apply_reading_map_to_text(text, word_to_reading)
            return web.json_response({
                "ok": True,
                "source": "mysql",
                "original_text": text,
                "converted_text": converted_text,
                "items": matched_from_db,
            })

        ctx_line = f"บริบทซีน/บทพูด: {context}\n" if context else ""
        prompt = (
            "คุณคือผู้เชี่ยวชาญถอดคำอ่านภาษาไทยแยกพยางค์สำหรับระบบเสียง TTS / F5-TTS\n"
            f"{ctx_line}"
            f'ตรวจข้อความนี้: "{text}"\n'
            "หาคำที่อ่านยาก คำควบกล้ำ คำสมาส หรือคำที่ TTS มักอ่านรวบ/เพี้ยน "
            "(เช่น ทรมาน -> ทอ ระ มาน, สรรพคุณ -> สับ พะ คุน, วิวัฒนาการ -> วิ วัฒ นา กาน, ยุทธภพ -> ยุด ทะ พบ)\n"
            "ให้ถอดเป็นคำอ่านแยกพยางค์เว้นวรรคชัดเจน ตอบเป็น JSON เท่านั้นในรูปแบบ:\n"
            '{"items":[{"word":"คำต้นฉบับ","reading":"คำ อ่าน แยก พยางค์","category":"general"}]}'
        )

        gem_res = await call_gemini_pron_with_key_rotation(
            prompt=prompt,
            model=PRON_GEMINI_MODEL,
            key_file=PRON_KEY_FILE,
            state_file=PRON_STATE_FILE,
        )

        if not gem_res.get("ok"):
            if matched_from_db:
                conn.close()
                converted_text = apply_reading_map_to_text(text, word_to_reading)
                return web.json_response({
                    "ok": True,
                    "source": "mysql_fallback",
                    "original_text": text,
                    "converted_text": converted_text,
                    "items": matched_from_db,
                    "warning": gem_res.get("error", ""),
                })

            conn.close()
            status_code = int(gem_res.get("http_code") or 502)
            if status_code < 400 or status_code >= 600:
                status_code = 502
            return web.json_response(
                {"ok": False, "error": gem_res.get("error", "เรียก Gemini ไม่สำเร็จ")},
                status=status_code,
            )

        gem_json = json.loads(gem_res["raw"])
        raw_content = (
            gem_json.get("candidates", [{}])[0]
            .get("content", {})
            .get("parts", [{}])[0]
            .get("text", '{"items":[]}')
        )
        clean_content = raw_content.strip()
        if "```" in clean_content:
            clean_content = clean_content.split("```")[1]
            if clean_content.startswith("json"):
                clean_content = clean_content[4:]
            clean_content = clean_content.strip()

        parsed = json.loads(clean_content)
        ai_items = parsed.get("items") if isinstance(parsed, dict) and isinstance(parsed.get("items"), list) else []

        saved_items = []
        with conn.cursor() as cur:
            for it in ai_items:
                if not isinstance(it, dict):
                    continue
                w = str(it.get("word") or "").strip()
                r = re.sub(r"\s+", " ", str(it.get("reading") or "").strip())
                cat = str(it.get("category") or "general").strip() or "general"
                if not w or not r or w == r:
                    continue

                cur.execute("""
                    INSERT INTO tts_pronunciation_dict (word, reading, category, is_active, note)
                    VALUES (%s, %s, %s, 1, %s)
                    ON DUPLICATE KEY UPDATE
                        reading = VALUES(reading),
                        category = VALUES(category),
                        updated_at = CURRENT_TIMESTAMP
                """, (w, r, cat, "ถอดอัตโนมัติจาก Gemini"))

                word_to_reading[w] = r
                saved_items.append({
                    "word": w,
                    "reading": r,
                    "category": cat,
                    "source": "gemini",
                })
        conn.commit()
        conn.close()

        converted_text = apply_reading_map_to_text(text, word_to_reading)

        return web.json_response({
            "ok": True,
            "source": "gemini",
            "key_index": gem_res.get("key_index"),
            "original_text": text,
            "converted_text": converted_text,
            "items": saved_items,
        })
    except Exception as e:
        import traceback
        traceback.print_exc()
        return web.json_response(
            {"ok": False, "error": f"เกิดข้อผิดพลาดในระบบ: {e}"},
            status=500,
        )


PromptServer.instance.routes.get("/director_api/pronunciation_dict")(handle_get_pronunciation_dict)
PromptServer.instance.routes.get("/api/pronunciation_dict")(handle_get_pronunciation_dict)
PromptServer.instance.routes.get("/pronunciation_dict")(handle_get_pronunciation_dict)
PromptServer.instance.routes.post("/director_api/resolve_pronunciation")(handle_resolve_pronunciation)
PromptServer.instance.routes.post("/api/resolve_pronunciation")(handle_resolve_pronunciation)
PromptServer.instance.routes.post("/api/resolve_pronunciation.php")(handle_resolve_pronunciation)

@PromptServer.instance.routes.get("/director_api/get_all_video_projects_p6")
async def api_get_all_video_projects_p6(request):
    try:
        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)
        cursor.execute("""
            SELECT id, product_id, project_name, style_preset, script_json, full_voiceover, platform_safety, status, created_at
            FROM video_projects
            ORDER BY id DESC
        """)
        rows = cursor.fetchall()
        for r in rows:
            if isinstance(r.get("script_json"), str):
                try:
                    r["script_json"] = json.loads(r["script_json"])
                except Exception:
                    r["script_json"] = {}
            if r.get("created_at"):
                r["created_at"] = str(r["created_at"])
        cursor.close()
        conn.close()
        return web.json_response({"status": "success", "projects": rows})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)


@PromptServer.instance.routes.post("/director_api/ffmpeg_auto_merge_project")
async def api_ffmpeg_auto_merge_project(request):
    try:
        data = await request.json()
        proj_id = int(data.get("project_id"))
        audio_mode = data.get("audio_mode", "replace_tts")

        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)
        cursor.execute("SELECT script_json FROM video_projects WHERE id=%s", (proj_id,))
        row = cursor.fetchone()
        cursor.close()
        conn.close()

        if not row:
            return web.json_response({"error": "ไม่พบโปรเจกต์"}, status=404)

        script_data = json.loads(row["script_json"]) if isinstance(row["script_json"], str) else row["script_json"]
        scenes = script_data.get("scenes", [])

        base_dir = os.path.dirname(os.path.abspath(__file__))
        vid_dir = os.path.join(base_dir, "uploads", "videos")
        aud_dir = os.path.join(base_dir, "uploads", "audio")
        out_dir = os.path.join(base_dir, "uploads", "exports")
        os.makedirs(out_dir, exist_ok=True)

        temp_clips = []
        for idx, sc in enumerate(scenes):
            v_name = sc.get("video_filename")
            if not v_name:
                continue
            v_path = os.path.join(vid_dir, v_name)
            if not os.path.exists(v_path):
                continue

            a_name = sc.get("audio_filename")
            a_path = os.path.join(aud_dir, a_name) if a_name else ""
            norm_clip = os.path.join(out_dir, f"tmp_{proj_id}_{idx}.mp4")

            if audio_mode == "replace_tts" and a_path and os.path.exists(a_path):
                cmd = [
                    "ffmpeg", "-y", "-i", v_path, "-i", a_path,
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", "24",
                    "-c:a", "aac", "-b:a", "192k", "-shortest", norm_clip
                ]
            else:
                cmd = [
                    "ffmpeg", "-y", "-i", v_path,
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", "24",
                    "-c:a", "aac", "-b:a", "192k", norm_clip
                ]
            await asyncio.to_thread(subprocess.run, cmd, check=True)
            temp_clips.append(norm_clip)

        if not temp_clips:
            return web.json_response({"error": "ไม่มีไฟล์วิดีโอในซีนสำหรับตัดต่อ"}, status=400)

        concat_txt = os.path.join(out_dir, f"concat_{proj_id}.txt")
        with open(concat_txt, "w", encoding="utf-8") as f:
            for c in temp_clips:
                f.write(f"file '{c.replace(chr(92), '/')}'\n")

        out_name = f"final_proj_{proj_id}_{uuid.uuid4().hex[:6]}.mp4"
        out_path = os.path.join(out_dir, out_name)
        await asyncio.to_thread(subprocess.run, ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", concat_txt, "-c", "copy", out_path], check=True)

        return web.json_response({"status": "success", "output_url": f"/studio/uploads/exports/{out_name}"})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

@PromptServer.instance.routes.post("/director_api/ffmpeg_manual_merge_clips")
async def api_ffmpeg_manual_merge_clips(request):
    try:
        data = await request.json()
        clips = data.get("clips", [])

        base_dir = os.path.dirname(os.path.abspath(__file__))
        vid_dir = os.path.join(base_dir, "uploads", "videos")
        out_dir = os.path.join(base_dir, "uploads", "exports")
        os.makedirs(out_dir, exist_ok=True)

        temp_clips = []
        for idx, c in enumerate(clips):
            v_name = c.get("video_filename")
            v_path = os.path.join(vid_dir, v_name) if v_name else ""
            if not v_path or not os.path.exists(v_path):
                continue

            t_start = float(c.get("trim_start", 0))
            t_end = float(c.get("trim_end", 3.0))
            duration = max(0.2, t_end - t_start)

            trim_clip = os.path.join(out_dir, f"manual_tmp_{idx}.mp4")
            cmd = [
                "ffmpeg", "-y", "-ss", str(t_start), "-i", v_path, "-t", str(duration),
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", "24", "-c:a", "aac", trim_clip
            ]
            await asyncio.to_thread(subprocess.run, cmd, check=True)
            temp_clips.append(trim_clip)

        if not temp_clips:
            return web.json_response({"error": "ไม่พบไฟล์คลิปใน Timeline"}, status=400)

        concat_txt = os.path.join(out_dir, "manual_concat.txt")
        with open(concat_txt, "w", encoding="utf-8") as f:
            for tc in temp_clips:
                f.write(f"file '{tc.replace(chr(92), '/')}'\n")

        out_name = f"manual_export_{uuid.uuid4().hex[:6]}.mp4"
        out_path = os.path.join(out_dir, out_name)
        await asyncio.to_thread(subprocess.run, ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", concat_txt, "-c", "copy", out_path], check=True)

        return web.json_response({"status": "success", "output_url": f"/studio/uploads/exports/{out_name}"})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)
@PromptServer.instance.routes.post("/director_api/quick_save_asset_to_library")
async def api_quick_save_asset_to_library(request):
    try:
        reader = await request.multipart()
        category = "product"
        asset_name = "Untitled"
        saved_filename = ""

        base_dir = os.path.dirname(os.path.abspath(__file__))
        img_dir = os.path.join(base_dir, "uploads", "images")
        os.makedirs(img_dir, exist_ok=True)

        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name == "category":
                category = (await part.text()).strip()
            elif part.name == "name":
                asset_name = (await part.text()).strip()
            elif part.name == "image":
                orig_name = part.filename or "asset.png"
                ext = os.path.splitext(orig_name)[1] or ".png"
                saved_filename = f"{category}_{uuid.uuid4().hex[:8]}{ext}"
                file_path = os.path.join(img_dir, saved_filename)
                with open(file_path, "wb") as f:
                    while True:
                        chunk = await part.read_chunk()
                        if not chunk:
                            break
                        f.write(chunk)

        if not saved_filename:
            return web.json_response({"error": "ไม่พบไฟล์รูปภาพที่อัปโหลด"}, status=400)

        # จับคู่หมวดหมู่กับตารางใน MySQL (ปรับชื่อตารางให้ตรงกับ DB ของคุณ)
        table_map = {
            "product": ("products", "product_name"),
            "character": ("characters", "char_name"),
            "prop": ("props", "prop_name"),
            "location": ("locations", "location_name")
        }
        tbl_name, name_col = table_map.get(category, ("products", "product_name"))

        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(
            f"INSERT INTO {tbl_name} ({name_col}, image_filename) VALUES (%s, %s)",
            (asset_name, saved_filename)
        )
        conn.commit()
        new_id = cursor.lastrowid
        cursor.close()
        conn.close()

        return web.json_response({
            "status": "success",
            "asset_id": new_id,
            "filename": saved_filename,
            "image_url": f"/studio/uploads/images/{saved_filename}"
        })
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)


@PromptServer.instance.routes.post("/director_api/upload_quick_temp_asset")
async def api_upload_quick_temp_asset(request):
    try:
        reader = await request.multipart()
        category = "product"
        saved_filename = ""

        # ชี้ไปที่โฟลเดอร์ uploads จริงของเว็บใน htdocs\Ad\uploads
        web_uploads_dir = r"D:\xampp\htdocs\Ad\uploads"
        sub_folder_map = {
            "product": "products",
            "character": "characters",
            "prop": "props",
            "location": "locations"
        }

        comfy_input_dir = folder_paths.get_input_directory() if "folder_paths" in globals() else ""

        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name == "category":
                category = (await part.text()).strip()
            elif part.name == "image":
                orig_name = part.filename or "asset.png"
                ext = os.path.splitext(orig_name)[1] or ".png"
                saved_filename = f"{category}_{uuid.uuid4().hex[:8]}{ext}"

                sub_folder = sub_folder_map.get(category, "products")
                target_dir = os.path.join(web_uploads_dir, sub_folder)
                os.makedirs(target_dir, exist_ok=True)
                target_path = os.path.join(target_dir, saved_filename)

                with open(target_path, "wb") as f:
                    while True:
                        chunk = await part.read_chunk()
                        if not chunk:
                            break
                        f.write(chunk)

                # คัดลอกเข้า ComfyUI input เพื่อให้ Image Gen ดึงไปใช้ได้ทันที
                if comfy_input_dir and os.path.exists(comfy_input_dir):
                    shutil.copy2(target_path, os.path.join(comfy_input_dir, saved_filename))

        if not saved_filename:
            return web.json_response({"error": "ไม่พบไฟล์รูปภาพ"}, status=400)

        sub_folder = sub_folder_map.get(category, "products")
        return web.json_response({
            "status": "success",
            "filename": saved_filename,
            "image_url": f"/Ad/uploads/{sub_folder}/{saved_filename}"
        })
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)



@PromptServer.instance.routes.post("/director_api/commit_quick_asset_to_db")
async def api_commit_quick_asset_to_db(request):
    try:
        data = await request.json()
        category = data.get("category", "product")
        asset_name = data.get("name", "Untitled")
        filename = data.get("filename", "")

        if not filename:
            return web.json_response({"error": "ไม่พบชื่อไฟล์"}, status=400)

        conn = get_db_connection()
        cursor = conn.cursor()

        if category == "character":
            file_path_url = f"/studio/uploads/characters/{filename}"
            cursor.execute(
                "INSERT INTO characters (char_name, char_prompt, file_name, file_path) VALUES (%s, %s, %s, %s)",
                (asset_name, "อัปโหลดด่วนจากหน้าสร้างคลิป", filename, file_path_url)
            )
        else:
            cursor.execute(
                "INSERT INTO director_assets (asset_type, asset_name, file_name) VALUES (%s, %s, %s)",
                (category, asset_name, filename)
            )

        conn.commit()
        new_id = cursor.lastrowid
        cursor.close()
        conn.close()

        return web.json_response({"status": "success", "asset_id": new_id, "filename": filename})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)
import urllib.request

def load_tela_skill_text() -> str:
    """อ่านไฟล์ tela_video_gen_skill.md ในโฟลเดอร์เดียวกัน เพื่อแนบเป็น System Prompt ให้ Gemini API (คืนค่า '' หากไม่พบไฟล์)"""
    try:
        skill_path = os.path.join(os.path.dirname(__file__), "tela_video_gen_skill.md")
        with open(skill_path, "r", encoding="utf-8") as f:
            return f.read()
    except Exception:
        return ""

@PromptServer.instance.routes.post("/director_api/audit_video_prompt")
async def api_audit_video_prompt(request):
    """ตรวจหาประโยคในพรอมต์ที่ขัดแย้งกับโหมดเสียงพูดปัจจุบัน เฉพาะในเขต [integrated_multimodal_description]"""
    try:
        data = await request.json()
        raw_prompt = (data.get("prompt") or "").strip()
        voice_mode = (data.get("voice_mode") or "character").strip().lower()
        if voice_mode not in ("character", "narrator", "none"):
            voice_mode = "character"

        # ถอดเฉพาะเนื้อหาในบล็อก [integrated_multimodal_description] เท่านั้น
        desc_match = re.search(
            r'\[integrated_multimodal_description\]\s*(.*?)(?=\[overall_soundscape\]|\[non_diegetic_music\]|\[|$)',
            raw_prompt, re.IGNORECASE | re.DOTALL
        )
        desc_body = desc_match.group(1).strip() if desc_match else raw_prompt

        # กำหนดรายการคำที่ขัดแย้งของแต่ละโหมด
        if voice_mode == "character":
            conflict_patterns = [
                r'\b(?:off-?screen\s+)?narrator\b',
                r'\bvoiceover\b',
                r'\bzero\s+on-?screen\s+lip-?sync\b',
                r'\b(?:closed|shut)\s+mouth\b',
                r'\bmouth\s+closed\b',
                r'\bzero\s+lip\s+movements?\b',
                r'\bwithout\s+speaking\b',
                r'\bsilent(?:ly)?\b',
            ]
            reason_msg = "พบคำสั่งห้ามพูด/ปิดปาก หรือคำระบุผู้บรรยายนอกจอ ใน [integrated_multimodal_description]"
        elif voice_mode == "narrator":
            conflict_patterns = [
                r'\bspeak(?:s|ing)?\b',
                r'\btalk(?:s|ing)?\b',
                r'\blip-?sync(?:ing)?\b',
                r'\b(?:open|opening|moving|closing)\s+(?:and\s+closing\s+)?(?:his|her|their)?\s*mouth\b',
                r'\bmoving\s+lips?\b',
                r'\bdialogue\b',
            ]
            reason_msg = "พบคำสั่งให้ตัวละครในภาพพูดหรือขยับปาก ใน [integrated_multimodal_description]"
        else:  # "none"
            conflict_patterns = [
                r'\bspeak(?:s|ing)?\b',
                r'\btalk(?:s|ing)?\b',
                r'\blip-?sync(?:ing)?\b',
                r'\b(?:open|opening|moving|closing)\s+(?:and\s+closing\s+)?(?:his|her|their)?\s*mouth\b',
                r'\bmouth\b',
                r'\blips?\b',
                r'\bvoice(?:over)?\b',
                r'\bspeech\b',
                r'\bdialogue\b',
                r'\bnarrat(?:or|ion)\b',
                r'\bAudio\s+Ref\s+1\b',
            ]
            reason_msg = "พบคำเกี่ยวกับเสียงพูดหรือการขยับริมฝีปาก ใน [integrated_multimodal_description]"

        # ตรวจเฉพาะประโยคภายใน [integrated_multimodal_description] เท่านั้น
        conflicting_sentences = []
        for sent in re.split(r'(?<=[.!?])\s+', desc_body):
            s_clean = sent.strip()
            if not s_clean:
                continue
            if any(re.search(pat, s_clean, flags=re.IGNORECASE) for pat in conflict_patterns):
                if s_clean not in conflicting_sentences:
                    conflicting_sentences.append(s_clean)

        # ตรวจตัวอักษรภาษาไทยที่อาจหลุดปนเข้ามาทั้งพรอมต์
        if re.search(r'[\u0E00-\u0E7F]', raw_prompt):
            conflicting_sentences.append("(พบตัวอักษรภาษาไทยปนอยู่ในพรอมต์ภาษาอังกฤษ)")
            reason_msg = "พบตัวอักษรภาษาไทยปนอยู่ในพรอมต์ ซึ่งอาจทำให้ Tela CLI ประมวลผลผิดพลาด"

        has_conflict = len(conflicting_sentences) > 0
        return web.json_response({
            "status": "ok",
            "has_conflict": has_conflict,
            "conflicting_sentences": conflicting_sentences,
            "reason": reason_msg if has_conflict else "",
        })
    except Exception as e:
        return web.json_response({"status": "error", "error": str(e)}, status=500)

    """ตรวจหาประโยคในพรอมต์ที่ขัดแย้งกับโหมดเสียงพูดปัจจุบันด้วย Python Rule-Based (0.001 วินาที ไม่ใช้ VRAM)"""
    try:
        data = await request.json()
        raw_prompt = (data.get("prompt") or "").strip()
        voice_mode = (data.get("voice_mode") or "character").strip().lower()
        if voice_mode not in ("character", "narrator", "none"):
            voice_mode = "character"

        # ถอดเฉพาะเนื้อหาในบล็อก [integrated_multimodal_description] และ [overall_soundscape]
        desc_match = re.search(
            r'\[integrated_multimodal_description\]\s*(.*?)(?=\[overall_soundscape\]|\[non_diegetic_music\]|\[|$)',
            raw_prompt, re.IGNORECASE | re.DOTALL
        )
        desc_body = desc_match.group(1).strip() if desc_match else raw_prompt

        sfx_match = re.search(
            r'\[overall_soundscape\]\s*(.*?)(?=\[non_diegetic_music\]|\[|$)',
            raw_prompt, re.IGNORECASE | re.DOTALL
        )
        sfx_body = sfx_match.group(1).strip() if sfx_match else ""

        # กำหนดรายการคำที่ขัดแย้งของแต่ละโหมด
        if voice_mode == "character":
            conflict_patterns = [
                r'\b(?:off-?screen\s+)?narrator\b',
                r'\bvoiceover\b',
                r'\bzero\s+on-?screen\s+lip-?sync\b',
                r'\b(?:closed|shut)\s+mouth\b',
                r'\bmouth\s+closed\b',
                r'\bzero\s+lip\s+movements?\b',
                r'\bwithout\s+speaking\b',
                r'\bsilent(?:ly)?\b',
            ]
            reason_msg = "พบคำสั่งห้ามพูด/ปิดปาก หรือคำระบุผู้บรรยายนอกจอ ซึ่งขัดกับโหมดตัวละครพูด (Lip-sync)"
        elif voice_mode == "narrator":
            conflict_patterns = [
                r'\bspeak(?:s|ing)?\b',
                r'\btalk(?:s|ing)?\b',
                r'\blip-?sync(?:ing)?\b',
                r'\b(?:open|opening|moving|closing)\s+(?:and\s+closing\s+)?(?:his|her|their)?\s*mouth\b',
                r'\bmoving\s+lips?\b',
                r'\bdialogue\b',
            ]
            reason_msg = "พบคำสั่งให้ตัวละครในภาพพูดหรือขยับปาก ซึ่งขัดกับโหมดเสียงผู้บรรยาย (Narrator)"
        else:  # "none"
            conflict_patterns = [
                r'\bspeak(?:s|ing)?\b',
                r'\btalk(?:s|ing)?\b',
                r'\blip-?sync(?:ing)?\b',
                r'\b(?:open|opening|moving|closing)\s+(?:and\s+closing\s+)?(?:his|her|their)?\s*mouth\b',
                r'\bmouth\b',
                r'\blips?\b',
                r'\bvoice(?:over)?\b',
                r'\bspeech\b',
                r'\bdialogue\b',
                r'\bnarrat(?:or|ion)\b',
                r'\bAudio\s+Ref\s+1\b',
            ]
            reason_msg = "พบคำเกี่ยวกับเสียงพูด การบรรยาย หรือการขยับริมฝีปาก ซึ่งขัดกับโหมดไม่มีเสียงพูด (Silent)"

        combined_check_text = f"{desc_body}. {sfx_body}"
        conflicting_sentences = []
        for sent in re.split(r'(?<=[.!?])\s+', combined_check_text):
            s_clean = sent.strip()
            if not s_clean:
                continue
            if any(re.search(pat, s_clean, flags=re.IGNORECASE) for pat in conflict_patterns):
                if s_clean not in conflicting_sentences:
                    conflicting_sentences.append(s_clean)

        # ตรวจตัวอักษรภาษาไทยที่อาจหลุดปนเข้ามา
        if re.search(r'[\u0E00-\u0E7F]', raw_prompt):
            conflicting_sentences.append("(พบตัวอักษรภาษาไทยปนอยู่ในพรอมต์ภาษาอังกฤษ)")
            reason_msg = "พบตัวอักษรภาษาไทยปนอยู่ในพรอมต์ ซึ่งอาจทำให้ Tela CLI ประมวลผลผิดพลาด"

        has_conflict = len(conflicting_sentences) > 0
        return web.json_response({
            "status": "ok",
            "has_conflict": has_conflict,
            "conflicting_sentences": conflicting_sentences,
            "reason": reason_msg if has_conflict else "",
        })
    except Exception as e:
        return web.json_response({"status": "error", "error": str(e)}, status=500)



@PromptServer.instance.routes.post("/director_api/rewrite_video_prompt_no_speech")
async def api_rewrite_video_prompt_no_speech(request):
    try:
        data = await request.json()
        raw_prompt = (data.get("prompt") or "").strip()
        voice_mode = (data.get("voice_mode") or "character").strip().lower()
        dialogue_text = (data.get("dialogue_text") or "").strip()

        if not raw_prompt:
            return web.json_response({"status": "error", "error": "ไม่มีข้อความพรอมต์ต้นฉบับ"}, status=400)

        # อ่านกติกาจากไฟล์ tela_video_gen_skill.md (ถ้ามี)
        skill_path = os.path.join(os.path.dirname(__file__), "tela_video_gen_skill.md")
        skill_rules = ""
        if os.path.exists(skill_path):
            try:
                with open(skill_path, "r", encoding="utf-8") as sf:
                    skill_rules = sf.read().strip()
            except Exception:
                skill_rules = ""

        # กำหนดโครงสร้าง [Ref Mapping] และกติกาเฉพาะของแต่ละโหมด
        if voice_mode == "character":
            target_ref_mapping = (
                "- Image Ref 1: Scene keyframe in <Picture 1>.\n"
                "- Audio Ref 1: Lip-sync timing reference track."
            )
            mode_instruction = (
                "TARGET MODE: CHARACTER LIP-SYNC ('character').\n"
                "- The on-screen main character MUST speak and move their lips and jaw naturally in exact lip-sync timing with Audio Ref 1.\n"
                "- Remove ALL contradictory silent/narrator phrases (e.g., 'off-screen narrator', 'voiceover', 'zero on-screen lip-sync', 'closed mouth', 'mouth closed', 'shut mouth', 'without speaking', 'silent').\n"
                "- Preserve ALL camera framing, lighting, character appearance, physical gestures, and background details from the original prompt.\n"
                "- In [overall_soundscape], describe purely environmental ambient sounds and object foley matching the scene (do NOT include the word 'speech' or 'narrator')."
            )
        elif voice_mode == "narrator":
            target_ref_mapping = (
                "- Image Ref 1: Scene keyframe in <Picture 1>.\n"
                "- Audio Ref 1: Off-screen narrator voiceover timing reference (zero on-screen lip-sync)."
            )
            mode_instruction = (
                "TARGET MODE: OFF-SCREEN NARRATOR ('narrator').\n"
                "- An off-screen narrator speaks the voiceover while the on-screen character stays completely silent without moving their lips.\n"
                "- Remove ALL on-screen speaking, talking, dialogue, lip-sync, and mouth/lip movement descriptions from [integrated_multimodal_description], replacing them with natural silent facial expressions and physical actions matching the scene mood.\n"
                "- Do NOT use negative phrasing with banned nouns (avoid writing 'without speaking', 'no talking', or 'with no synthesized speech').\n"
                "- Preserve ALL camera framing, lighting, character appearance, physical gestures, and background details from the original prompt.\n"
                "- In [overall_soundscape], describe purely environmental ambient sounds and object foley matching the scene."
            )
        else:
            target_ref_mapping = "- Image Ref 1: Scene keyframe in <Picture 1>."
            mode_instruction = (
                "TARGET MODE: SILENT / NO VOICE ('none').\n"
                "- There is NO speech, NO dialogue, NO lip-sync, and NO voiceover at all.\n"
                "- Remove ALL mentions of speaking, talking, dialogue, lip-sync, mouth, lips, voice, speech, and Audio Ref 1 from [integrated_multimodal_description], keeping ONLY silent physical actions, expressions, camera framing, lighting, and background details.\n"
                "- Do NOT use negative phrasing with banned nouns (avoid writing 'without speaking', 'no talking', or 'with no synthesized speech').\n"
                "- In [overall_soundscape], describe purely environmental ambient sounds and object foley at 100% volume."
            )

        gemini_prompt = (
            "You are an expert video prompt engineer for Tela CLI (MiniMax H3).\n"
            "Rewrite the given video prompt to match the target voice mode cleanly in English ONLY (zero Thai characters).\n\n"
            f"{mode_instruction}\n\n"
            "MANDATORY 4-BLOCK OUTPUT FORMAT:\n"
            "[Ref Mapping]\n"
            f"{target_ref_mapping}\n\n"
            "[integrated_multimodal_description]\n"
            "<Full rewritten scene description preserving all visual, camera, lighting, and physical action details>\n\n"
            "[overall_soundscape]\n"
            "<Purely environmental sound effects and foley matching the scene, without duplicate prefixes>\n\n"
            "[non_diegetic_music]\n"
            "N/A.\n\n"
        )
        if skill_rules:
            gemini_prompt += f"ADDITIONAL PROJECT RULES:\n{skill_rules}\n\n"
        if dialogue_text:
            gemini_prompt += f"SCENE DIALOGUE CONTEXT (for emotion/acting reference only, keep output in English):\n{dialogue_text}\n\n"
        gemini_prompt += (
            f"ORIGINAL PROMPT TO REWRITE:\n{raw_prompt}\n\n"
            'Return ONLY a valid JSON object with a single key: {"updated_prompt": "<the complete 4-block English prompt>"}'
        )

        res = await call_gemini_pron_with_key_rotation(gemini_prompt)
        if not res.get("ok"):
            return web.json_response({"status": "error", "error": res.get("error", "Gemini rewrite failed")}, status=502)

        raw_json_str = res.get("raw", "")
        outer = json.loads(raw_json_str)
        text_out = (
            outer.get("candidates", [{}])[0]
            .get("content", {})
            .get("parts", [{}])[0]
            .get("text", "")
            .strip()
        )
        # ล้าง Markdown code fence เผื่อ Gemini ครอบ ```json ... ```
        text_out = re.sub(r"^```(?:json)?\s*|\s*```$", "", text_out, flags=re.IGNORECASE | re.DOTALL).strip()
        parsed = json.loads(text_out)
        updated_prompt = (parsed.get("updated_prompt") or "").strip()

        if not updated_prompt:
            return web.json_response({"status": "error", "error": "Gemini ส่งพรอมต์ว่างกลับมา"}, status=500)

        return web.json_response({"status": "ok", "updated_prompt": updated_prompt})
    except Exception as e:
        return web.json_response({"status": "error", "error": str(e)}, status=500)

import zipfile
import io

# =========================================================================
# 23. API Export (.zip Bundle) และ Import ผลลัพธ์จาก Gemini (.zip ซ้อน .zip)
# =========================================================================
def build_director_system_prompt_for_export(clip_mode: str, scene_count: int) -> str:
    sys_prompt = (
        "คุณคือผู้กำกับภาพยนตร์โฆษณาสั้นมืออาชีพในประเทศไทย เชี่ยวชาญการทำโฆษณาสไตล์ย้อนยุค 70s-90s และคลิปป้ายยาที่คนหยุดดู "
        "จงเขียนบทโฆษณาจากบรีฟและภาพตัวละครที่ได้รับ โดยส่งผลลัพธ์กลับมาเป็น JSON เท่านั้น ตามโครงสร้างนี้:\n"
        "{\n"
        '  "project_title": "ชื่อโปรเจกต์คลิปสั้น",\n'
        '  "suggested_character": {\n'
        '    "name": "ชื่อตัวละครแนะนำที่เข้ากับสินค้าและยุคสมัย",\n'
        '    "description_en": "คำบรรยายลักษณะหน้าตา ทรงผม เสื้อผ้า และบุคลิกของตัวละครเป็นภาษาอังกฤษละเอียด",\n'
        '    "description_th": "คำบรรยายลักษณะตัวละครเป็นภาษาไทยสั้นๆ เข้าใจง่าย"\n'
        '  },\n'
        '  "platform_safety": "ระบุว่าคลิปนี้ปลอดภัยสำหรับลงแพลตฟอร์มไหนบ้าง (TikTok / Facebook Reels / Shopee Video / YouTube Shorts) และข้อควรระวัง",\n'
        '  "full_voiceover": "บทพากย์เสียงรวมทั้งหมดตั้งแต่ต้นจนจบ (สำหรับส่งเข้า F5-TTS)",\n'
        '  "music_prompt_full": "Upbeat energetic 1980s retro synth-pop action comedy instrumental, punchy bassline, 120 BPM",\n'
        '  "scenes": [\n'
        '    {\n'
        '      "scene_no": 1,\n'
        '      "duration_sec": 3,\n'
        '      "camera_angle": "ระบุมุมมองตัวละครและมุมกล้องที่เลือกจาก Character Sheet เช่น Front Close-Up",\n'
        '      "voiceover": "คำพูดพากย์เฉพาะซีนนี้ (ห้ามยาวเกิน 40 ตัวอักษร)",\n'
        '      "voiceover_segments": [\n'
        '        {"cut": "1A", "speaker": "ผู้บรรยาย", "sfx": "ตึ๊ง!", "text": "ตัวอย่าง บท พูด สั้นๆ"}\n'
        '      ],\n'
        '      "voice_recommendation": {\n'
        '        "gender": "ค่าเพศที่ตรงกับคลัง เช่น male / female",\n'
        '        "age_group": "ช่วงวัยที่ตรงกับคลัง เช่น adult / young_adult / senior",\n'
        '        "emotion": "อารมณ์ที่ตรงกับคลัง เช่น happy / angry / sad / excited / serious / funny / calm / weak",\n'
        '        "voice_name": "ชื่อเสียงจากคลังที่เข้ากับบทซีนนี้มากที่สุด"\n'
        '      },\n'
        '      "image_prompt": "Prompt ภาษาอังกฤษละเอียดสำหรับสร้างภาพนิ่งเฟรมแรก",\n'
        '      "video_prompt": "คำอธิบายคอนเซปต์การเคลื่อนไหว กล้อง ท่าทางตัวละคร และเสียงในซีนนี้เขียนเป็น ภาษาไทย เพื่อให้ผู้ใช้งานอ่าน นึกภาพตาม และนำไปเกลาได้ง่ายก่อนนำไปใช้งานจริง",\n'
        '      "music_prompt": "Tense dramatic percussion building up to comedic triumphant synth hit, 120 BPM"\n'
        '    }\n'
        '  ]\n'
        "}\n\n"
        "กฎการเขียน image_prompt (สำคัญมากสำหรับโมเดล Qwen Image 2.1 Multi-Reference):\n"
        "- ให้ใช้แท็ก <image1> แทนตัวละครหลัก และ <image2> แทนตัวสินค้าเสมอ\n"
        "- หากซีนนั้นมีทั้งตัวละครและสินค้า ให้ขึ้นต้นประโยคด้วย 'Combine the character from <image1> and the product from <image2> into one scene:' ตามด้วยท่าทาง มุมกล้อง และบรรยากาศของซีนนั้น\n"
        "- หากซีนนั้นเน้นเฉพาะตัวละคร ให้ขึ้นต้นด้วย 'Using the exact character from <image1>:'\n"
        "- หากซีนนั้นเน้นโคลสอัพเฉพาะตัวสินค้า ให้ขึ้นต้นด้วย 'Close-up shot of the exact product from <image2>:'\n"
        "กฎเพิ่มเติมสำหรับการแบ่งซีน ลักษณะคลิป และพรอมต์ดนตรี:\n"
        "- กติกาการแบ่งซีนและบทพูด: ให้แบ่งซีนตามจังหวะภาพและอารมณ์ของเรื่อง ไม่ต้องฝืนตัดซีนภาพถี่ๆ ตามความยาวบทพูด แต่ให้ซอยบทพูดในซีนนั้นออกเป็นบทย่อย (voiceover_segments) เรียงตามรหัส 1A, 1B, 1C... ไปเรื่อยๆ\n"
        "- โครงสร้างแต่ละรายการใน voiceover_segments: ให้แยกเป็น object ที่มีฟิลด์ชัดเจน ได้แก่ \"cut\" (รหัสคัต เช่น \"1A\"), \"speaker\" (ชื่อตัวละครหรือผู้บรรยาย), \"sfx\" (เสียงเอฟเฟกต์ถ้ามี เช่น \"ตึ๊ง!\" หรือค่าว่าง \"\") และ \"text\" (เฉพาะบทพูดที่จะให้ F5-TTS อ่านออกเสียงจริง ๆ)\n"
        "- ห้ามใส่รหัสคัต (เช่น 1A:, 1B:), ชื่อตัวละคร หรือเอฟเฟกต์ในวงเล็บ (เช่น [ตึ๊ง!]) ลงในฟิลด์ \"text\" โดยเด็ดขาด และห้ามลากข้อความของคัตถัดไปมาปนกัน\n"
        "- ความยาวของ \"text\" ในแต่ละท่อนควรอยู่ราว 20-30 ตัวอักษร (รวมช่องว่างและเครื่องหมายวรรคตอน) โดยเว้นวรรคระหว่างคำสั้นๆ หรือพยางค์ตามจังหวะการพูดเพื่อให้ F5-TTS อ่านได้ชัดเจน เช่น:\n"
        "  * {\"cut\": \"1A\", \"speaker\": \"ผู้บรรยาย\", \"sfx\": \"ตึ๊ง!\", \"text\": \"อ๊ะ แย่ แล้ว วิ่ง หนี สำนัก มาร\"}\n"
        "  * {\"cut\": \"1B\", \"speaker\": \"มาร\", \"sfx\": \"\", \"text\": \"หน้าอก กระแทก เจ็บ จี๊ด\"}\n"
        f"- ลักษณะของคลิป (โหมดที่เลือก: {clip_mode}):\n"
        "  * หากเป็น 'presenter_speak': ให้มีพรีเซ็นเตอร์ตัวละครหลักในฉาก และเขียนบทพูดลงใน voiceover_th ตามปกติ\n"
        "  * หากเป็น 'presenter_action': ให้มีพรีเซ็นเตอร์แสดงท่าทางและอารมณ์อย่างเดียว ห้ามพูด (ให้ voiceover_th เป็นค่าว่าง \"\" และเน้นท่าทางใน video_prompt)\n"
        "  * หากเป็น 'product_only': ให้แสดงเฉพาะภาพสินค้าและเอฟเฟกต์ในฉาก ห้ามมีคนหรือพรีเซ็นเตอร์โผล่ใน image_prompt เด็ดขาด (ให้ขึ้นต้น image_prompt ด้วย 'Close-up shot of the exact product from <image2>:' เสมอ)\n"
        "- หากสไตล์ที่เลือกเกี่ยวข้องกับ 'ซีรีส์จีนทะลุมิติ' หรือ 'ระบบไอเทมแก้วิกฤต': ให้เขียนเนื้อเรื่องแนวตัวเอกทะลุมิติเข้ามาเจอสถานการณ์คับขัน แล้วมีเสียงแจ้งเตือน '[ติ๊ง! ระบบเปิดใช้งาน...]' ส่งสินค้านี้มาเป็นไอเทมวิเศษช่วยแก้วิกฤตและพลิกสถานการณ์แบบสะใจ\n"
        "- พรอมต์ดนตรี (MiniMax Music): ให้สร้างฟิลด์ 'music_prompt_full' (คำสั่งภาษาอังกฤษสำหรับสร้างเพลงประกอบรวมทั้งคลิป เช่น แนวเพลง, อารมณ์, เครื่องดนตรี, BPM) ในระดับบนสุดของ JSON และสร้างฟิลด์ 'music_prompt' (พรอมต์เพลงประกอบเฉพาะซีนนั้น) เพิ่มเข้าไปในออบเจกต์ของแต่ละซีนใน 'scenes' ด้วย\n"
        "- การแนะนำเสียงประจำซีน (voice_recommendation): ให้เลือก gender, age_group, emotion และ voice_name ให้สอดคล้องกับคลังเสียงที่มีอยู่จริงมากที่สุด\n"
        f"\nสำคัญมาก (CRITICAL):\n"
        f"- คุณต้องสร้าง array \"scenes\" ให้มีจำนวนครบทั้งหมด {scene_count} ซีนพอดี (ห้ามสร้างแค่ 1 ซีน, ห้ามขาด, ห้ามเกิน)\n"
        f"- ต้องมีครบตั้งแต่ scene 1, 2, ... จนถึง scene {scene_count}\n"
    )
    return sys_prompt

@PromptServer.instance.routes.post("/director_api/export_system_prompt")
async def api_export_system_prompt(request):
    try:
        data = await request.json()
        clip_mode = (data.get("clip_mode") or "presenter_speak").strip()
        scene_count = int(data.get("scene_count", 6))
        ad_brief = (data.get("ad_brief") or "").strip()
        genre = (data.get("genre") or "").strip()
        era = (data.get("era") or "").strip()
        mood = (data.get("mood") or "").strip()
        product_name = (data.get("product_name") or "").strip()
        orientation = (data.get("orientation") or "portrait").strip()

        char_filename = os.path.basename((data.get("character_filename") or "").strip())
        prod_filename = os.path.basename((data.get("product_filename") or "").strip())

        voice_cat = get_voice_catalog_for_director()
        sys_prompt = build_director_system_prompt_for_export(clip_mode, scene_count)

        full_sys_prompt = (
            sys_prompt
            + "\n\nข้อมูลคลังเสียงที่มีอยู่จริงในระบบ (ให้เลือก voice_recommendation ให้ตรงกับตัวเลือกเหล่านี้):\n"
            + json.dumps(voice_cat, ensure_ascii=False, indent=2)
        )

        story_content = (
            f"สินค้า: {product_name}\n"
            f"แนวหนัง / พล็อตเรื่อง: {genre}\n"
            f"ยุคสมัย (Era): {era}\n"
            f"Mood & Tone: {mood}\n"
            f"ลักษณะของคลิป (Clip Mode): {clip_mode}\n"
            f"สัดส่วนภาพ: {'แนวตั้ง 9:16' if orientation == 'portrait' else 'แนวนอน 16:9'}\n"
            f"จำนวนซีนที่ต้องการ: {scene_count} ซีน\n"
            f"----------------------------------------\n"
            f"บรีฟ / เนื้อเรื่อง:\n{ad_brief}\n"
        )

        export_dir = os.path.join(UPLOADS_DIR, "exports")
        os.makedirs(export_dir, exist_ok=True)

        with open(os.path.join(export_dir, "system_prompt.txt"), "w", encoding="utf-8") as f:
            f.write(full_sys_prompt)
        with open(os.path.join(export_dir, "story.txt"), "w", encoding="utf-8") as f:
            f.write(story_content)

        def find_asset_file(fname, subdirs):
            if not fname:
                return None
            for sd in subdirs:
                p = os.path.join(UPLOADS_DIR, sd, fname)
                if os.path.exists(p):
                    return p
            comfy_in = os.path.join(folder_paths.get_input_directory(), fname)
            if os.path.exists(comfy_in):
                return comfy_in
            return None

        char_local_path = find_asset_file(char_filename, ["characters", "scenes"])
        prod_local_path = find_asset_file(prod_filename, ["products", "props", "scenes"])

        zip_filename = "chatgpt_export_bundle.zip"
        zip_path = os.path.join(export_dir, zip_filename)
        included_files = ["system_prompt.txt", "story.txt"]

        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("system_prompt.txt", full_sys_prompt.encode("utf-8"))
            zf.writestr("story.txt", story_content.encode("utf-8"))

            if char_local_path:
                ext = os.path.splitext(char_local_path)[1] or ".png"
                c_arc = f"01_character{ext}"
                zf.write(char_local_path, arcname=c_arc)
                included_files.append(c_arc)

            if prod_local_path:
                ext = os.path.splitext(prod_local_path)[1] or ".png"
                p_arc = f"02_product{ext}"
                zf.write(prod_local_path, arcname=p_arc)
                included_files.append(p_arc)

        aspect_label = "แนวตั้ง 9:16" if orientation == "portrait" else "แนวนอน 16:9"
        if scene_count == 4:
            grid_layout = f"2x2Grid (4 ช่อง{aspect_label} ไร้ขอบ ไม่มีตัวหนังสือ ไม่มีลูกศร)"
        elif scene_count == 6:
            grid_layout = f"2x3Grid (6 ช่อง{aspect_label} ไร้ขอบ ไม่มีตัวหนังสือ ไม่มีลูกศร)"
        elif scene_count == 9:
            grid_layout = f"3x3Grid (9 ช่อง{aspect_label} ไร้ขอบ ไม่มีตัวหนังสือ ไม่มีลูกศร)"
        else:
            grid_layout = f"Grid {scene_count} ช่อง{aspect_label} ไร้ขอบ ไม่มีตัวหนังสือ ไม่มีลูกศร"

        chatgpt_prompt = (
            f"แตกไฟล์ .zip ที่แนบมานี้ แล้วทำตามกฎและโครงสร้างทั้งหมดในไฟล์ system_prompt.txt อย่างเคร่งครัด "
            f"โดยอ้างอิงตัวละครจากไฟล์ 01_character สินค้าจากไฟล์ 02_product และเนื้อเรื่อง/บรีฟจากไฟล์ story.txt\n\n"
            f"ให้สร้างผลลัพธ์ ตามลำดับ:\n"
            f"1. สร้าง storyboard 2x4grid ไฟล์ ภาพละ 1 ฉาก ไม่ใช่ภาพรวม {aspect_label} ไร้ขอบ ไม่มีตัวหนังสือ ไม่มีลูกศร "
            f"ภาพตัวละครและของประกอบฉากต้องดูต่อเนื่องกัน ไม่เปลี่ยนรุ่นหรือสีของ ของประกอบฉาก"
            f"แล้วหยุดถามความพอใจภาพที่ได้ ถ้า user บอกว่า 'ใช้ได้ทั้งหมดแล้ว' ให้ตั้งชื่อไฟล์ภาพว่า storyboard.png แล้วทำข้อ 2 ต่อ\n"
            f"2. สร้างกล่องโค้ด JSON {scene_count} ซีน ตามโครงสร้างใน system_prompt.txt เสร็จแล้ว บันทึกเป็นชื่อ scenes.json\n"
            f"3. ทำการบีบอัดไฟล์ storyboard.png กับไฟล์ scenes.json เป็นไฟล์ชื่อ scenes_result.zip\n"          
        )

        return web.json_response({
            "status": "success",
            "zip_url": f"/studio/uploads/exports/{zip_filename}",
            "zip_path": zip_path,
            "included_files": included_files,
            "chatgpt_prompt": chatgpt_prompt
        })
    except Exception as e:
        import traceback
        traceback.print_exc()
        return web.json_response({"error": str(e)}, status=500)


@PromptServer.instance.routes.post("/director_api/import_gemini_bundle")
async def api_import_gemini_bundle(request):
    try:
        reader = await request.multipart()
        uploaded_files = []  # เก็บรายการ (filename, bytes)

        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name in ("bundle_zip", "import_files") and part.filename:
                file_bytes = await part.read()
                if file_bytes:
                    uploaded_files.append((part.filename, file_bytes))

        if not uploaded_files:
            return web.json_response({"error": "ไม่พบไฟล์ที่อัปโหลด"}, status=400)

        script_data = None
        extracted_images_raw = []  # เก็บรายการ (orig_filename, bytes)
        valid_img_exts = (".png", ".jpg", ".jpeg", ".webp")

        def collect_from_zip(z_bytes, depth=0):
            nonlocal script_data
            if depth > 3:
                return
            with zipfile.ZipFile(io.BytesIO(z_bytes), "r") as zf:
                for member in zf.namelist():
                    base_name = os.path.basename(member)
                    if member.endswith("/") or "__MACOSX" in member or base_name.startswith("."):
                        continue

                    lower_name = base_name.lower()
                    if lower_name.endswith(".json") and script_data is None:
                        try:
                            raw_json_str = zf.read(member).decode("utf-8-sig").strip()
                            script_data = json.loads(raw_json_str)
                        except Exception as je:
                            print("[Import JSON Parse Warning]:", je)
                    elif lower_name.endswith(".zip"):
                        collect_from_zip(zf.read(member), depth + 1)
                    elif lower_name.endswith(valid_img_exts):
                        extracted_images_raw.append((base_name, zf.read(member)))

        # วนลูปแยกประเภทไฟล์ทั้งหมดที่ผู้ใช้เลือกเข้ามา
        for fname, fbytes in uploaded_files:
            base_name = os.path.basename(fname)
            lower_name = base_name.lower()
            if lower_name.endswith(".zip"):
                collect_from_zip(fbytes)
            elif lower_name.endswith(".json") and script_data is None:
                try:
                    raw_json_str = fbytes.decode("utf-8-sig").strip()
                    script_data = json.loads(raw_json_str)
                except Exception as je:
                    return web.json_response({"error": f"ไฟล์ JSON ไม่ถูกต้อง: {je}"}, status=400)
            elif lower_name.endswith(valid_img_exts):
                extracted_images_raw.append((base_name, fbytes))
        if script_data is None and not extracted_images_raw:
            return web.json_response({"error": "ไม่พบไฟล์ .json หรือรูปภาพ (.jpg/.png/.webp) ที่รองรับ"}, status=400)

        # เรียงลำดับชื่อไฟล์แบบธรรมชาติ (1.png, 2.png ... 10.png)
        def natural_sort_key(item):
            fname = item[0]
            return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", fname)]

        extracted_images_raw.sort(key=natural_sort_key)

        scenes_dir = os.path.join(UPLOADS_DIR, "scenes")
        os.makedirs(scenes_dir, exist_ok=True)
        comfy_input_dir = folder_paths.get_input_directory()

        # ตรวจสอบว่าเป็นการเลือกไฟล์รูปภาพโดยตรงหรือไม่ (เพื่อใช้เลขจากชื่อไฟล์ระบุหมายเลขซีน)
        is_direct_image_upload = (
            script_data is None
            and all(os.path.basename(f).lower().endswith(valid_img_exts) for f, _ in uploaded_files)
        )

        saved_images = []
        for idx, (orig_name, img_bytes) in enumerate(extracted_images_raw):
            # หาหมายเลขซีน (0-based index)
            target_scene_idx = idx
            if is_direct_image_upload:
                nums = re.findall(r"\d+", os.path.splitext(orig_name)[0])
                if nums:
                    scene_num = int(nums[-1])  # ดึงตัวเลขชุดท้ายสุดในชื่อไฟล์ เช่น scene_03.png -> 3
                    target_scene_idx = max(0, scene_num - 1)
                else:
                    target_scene_idx = 0

            ext = os.path.splitext(orig_name)[1].lower() or ".png"
            new_fname = f"imp_scene_{target_scene_idx + 1:02d}_{uuid.uuid4().hex[:6]}{ext}"
            out_path = os.path.join(scenes_dir, new_fname)

            with open(out_path, "wb") as f:
                f.write(img_bytes)

            if comfy_input_dir and os.path.isdir(comfy_input_dir):
                shutil.copy2(out_path, os.path.join(comfy_input_dir, new_fname))

            saved_images.append({
                "scene_index": target_scene_idx,
                "orig_name": orig_name,
                "filename": new_fname,
                "image_url": f"/studio/uploads/scenes/{new_fname}"
            })

        # หากมีทั้ง JSON และรูปภาพในชุดเดียวกัน ให้จับคู่ลง script_data ล่วงหน้า
        if isinstance(script_data, dict) and isinstance(script_data.get("scenes"), list):
            scenes_list = script_data["scenes"]
            for img_info in saved_images:
                s_idx = img_info["scene_index"]
                if 0 <= s_idx < len(scenes_list):
                    sc = scenes_list[s_idx]
                    sc["saved_media_url"] = img_info["image_url"]
                    sc["saved_media_type"] = "image"
                    sc["saved_media_name"] = img_info["filename"]
                    sc["image_filename"] = img_info["filename"]
                    if not isinstance(sc.get("image_history"), list):
                        sc["image_history"] = []
                    sc["image_history"].append({
                        "url": img_info["image_url"],
                        "filename": img_info["filename"]
                    })

        return web.json_response({
            "status": "success",
            "has_script": script_data is not None,
            "script": script_data,
            "imported_images_count": len(saved_images),
            "images": saved_images
        })

    except zipfile.BadZipFile:
        return web.json_response({"error": "ไฟล์ .zip ที่อัปโหลดไม่สมบูรณ์"}, status=400)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return web.json_response({"error": str(e)}, status=500)
    
# =========================================================================
# 17.5 API เจนวิดีโอผ่าน Tela CLI (อิงต้นแบบ cli_template.txt)
# =========================================================================
TELA_MODEL_CONFIG = {
    "checkpoint": r"C:\ComfyUI_Models\diffusion_models\Sulphur3_10ErosMax_SingularityV2_TriPRISM_TurboFusion_realism_int8_convrot.safetensors",
    "text_encoder": r"C:\ComfyUI_Models\text_encoders\qwen3vl_32b_minimax_h3_int8_convrot.safetensors",
    "lora_seedance": r"H:\ComfyUI_windows_portable_nvidia\ComfyUI_windows_portable\ComfyUI\models\loras\seedance_v1.safetensors",
    "dwd_adapter_2step": r"H:\ComfyUI_windows_portable_nvidia\ComfyUI_windows_portable\ComfyUI\models\loras\pi_h3_1_5_2step_dwd_adapter_int8_convrot.safetensors",
    "dwd_adapter_4step": r"H:\ComfyUI_windows_portable_nvidia\ComfyUI_windows_portable\ComfyUI\models\loras\pi_h3_1_5_4step_dwd_adapter_int8_convrot.safetensors",
    "video_vae": r"H:\ComfyUI_windows_portable_nvidia\ComfyUI_windows_portable\ComfyUI\models\vae\minimax_h3_video_vae_int8_convrot.safetensors",
    "audio_vae": r"H:\ComfyUI_windows_portable_nvidia\ComfyUI_windows_portable\ComfyUI\models\vae\minimax_h3_audio_vae_fp32.safetensors",
}

def _resolve_local_media_path(filename: str, subdirs: list[str]) -> str:
    clean_name = os.path.basename((filename or "").strip())
    if not clean_name:
        return ""
    candidates = [os.path.join(UPLOADS_DIR, sd, clean_name) for sd in subdirs]
    candidates.extend([
        os.path.join(folder_paths.get_input_directory(), clean_name),
        os.path.join(folder_paths.get_output_directory(), clean_name),
    ])
    for path in candidates:
        if path and os.path.exists(path):
            return os.path.abspath(path)
    return ""

def extract_speech_delay_seconds(prompt_text: str) -> float:
    """อ่านเวลาหน่วงก่อนเริ่มพูด (วินาที) จากแท็ก [delay:Xs] หรือไทม์ไลน์ใน Video Prompt"""
    if not prompt_text:
        return 0.0

    # 1. ตรวจหาแท็กสั่งหน่วงเวลาโดยตรง เช่น [delay:2.5s] หรือ [silence:2.5]
    direct_match = re.search(r'\[(?:delay|silence)\s*:\s*(\d+(?:\.\d+)?)\s*s?\]', prompt_text, re.IGNORECASE)
    if direct_match:
        return max(0.0, float(direct_match.group(1)))

    # 2. ตรวจหาไทม์ไลน์ เช่น [0-2.5s] ... [2.5-7s] ที่ท่อนหลังมีคำสั่งพูดหรือ <audio1>
    segments = list(re.finditer(
        r'(\d+(?:\.\d+)?)\s*s?\s*[-–]\s*(\d+(?:\.\d+)?)\s*s?\s*:?\s*([^\n]+)',
        prompt_text,
        re.IGNORECASE
    ))
    speech_pattern = re.compile(r'(<audio1>|lip-?sync|speaks?\b|talking\b|dialogue|narration|voiceover)', re.IGNORECASE)

    for seg in segments:
        start_sec = float(seg.group(1))
        desc = seg.group(3)
        if start_sec > 0.0 and speech_pattern.search(desc):
            return start_sec

    # 3. ตรวจหารูปแบบ "at 2.5s ... speaks / <audio1>"
    at_match = re.search(
        r'(?:at|from|after)\s+(\d+(?:\.\d+)?)\s*s(?:econds?)?\b[^.\n]{0,80}?(?:<audio1>|lip-?sync|speaks?\b|talking\b)',
        prompt_text,
        re.IGNORECASE
    )
    if at_match:
        return max(0.0, float(at_match.group(1)))

    return 0.0


def prepend_silence_to_wav(wav_path: str, delay_seconds: float) -> str:
    """เติมความเงียบไว้ด้านหน้าไฟล์ .wav ตามจำนวนวินาทีที่ระบุ แล้วคืนค่าพาธไฟล์ใหม่"""
    if not wav_path or not os.path.exists(wav_path) or delay_seconds <= 0.0:
        return wav_path

    try:
        folder = os.path.dirname(wav_path)
        base_name = os.path.basename(wav_path)
        clean_base = re.sub(r'^padded_\d+p\d+s_', '', base_name)
        tag = f"{delay_seconds:.2f}".replace('.', 'p')
        out_path = os.path.join(folder, f"padded_{tag}s_{clean_base}")

        with wave.open(wav_path, 'rb') as src:
            params = src.getparams()
            nchannels, sampwidth, framerate = params.nchannels, params.sampwidth, params.framerate
            frames = src.readframes(src.getnframes())

        silence_frames_count = int(round(framerate * delay_seconds))
        silence_bytes = b'\x00' * (silence_frames_count * nchannels * sampwidth)

        with wave.open(out_path, 'wb') as dst:
            dst.setparams(params)
            dst.writeframes(silence_bytes + frames)

        print(f"[Audio Padding] Prepended {delay_seconds:.2f}s silence -> {out_path}")
        return out_path
    except Exception as e:
        print(f"[Audio Padding Warning] Failed to prepend silence: {e}")
        return wav_path


def build_tela_render_command(
    start_img_path: str,
    output_mp4_path: str,
    prompt_text: str,
    neg_prompt_text: str = "",
    last_img_path: str = "",
    ref_paths: list[str] | None = None,
    audio_path: str = "",
    width: int = 480,
    height: int = 848,
    duration_sec: float = 3.0,
    steps: int = 4,
    seedance_cfg: float = 0.7,
    seed: int | None = None,
    use_upscaler: bool = True,
    extra_loras: list[dict] | None = None, 
) -> list[str]:
    actual_steps = max(1, int(steps))
    dwd_adapter_path = (
        TELA_MODEL_CONFIG["dwd_adapter_2step"]
        if actual_steps <= 2
        else TELA_MODEL_CONFIG["dwd_adapter_4step"]
    )
    num_frames = max(17, int(round(float(duration_sec) * 24.0))) + 1
    seed_val = int(seed) if seed is not None else random.randint(1, 999999999999999)

    # ตรวจสอบว่าเข้าข่าย Windowed Mode หรือไม่ (คลิปยาว > 5 วิ หรือความละเอียดสูง > 0.6 MP)
    is_windowed_candidate = (float(duration_sec) > 5.0) or (int(width) * int(height) > 600000) or (num_frames > 125)

    cmd = [
        "tela", "render",
        "--checkpoint", TELA_MODEL_CONFIG["checkpoint"],
        "--text-encoder", TELA_MODEL_CONFIG["text_encoder"],
        "--lora", f"{TELA_MODEL_CONFIG['lora_seedance']}:{seedance_cfg}:branch",
        "--dwd-adapter", dwd_adapter_path,
        "--video-vae", TELA_MODEL_CONFIG["video_vae"],
        "--audio-vae", TELA_MODEL_CONFIG["audio_vae"],
        "--quant", "dit=int8",
        "--quant", "text=int8",
        "--sampler", "euler",
        "--steps", str(actual_steps),
        "--cfg", "1.0",
        "--spark", "on",
        "--spectral", "speed",
        "--step-cache", "liteca",
        "--cuda-graph", "on",
        "--window-frames", "0",
        "--ram-budget", "29gb",
        "--size", f"{int(width)}x{int(height)}",
        "--frames", str(num_frames),
        "--seed", str(seed_val),
    ]


    for item in (extra_loras or []):
        if not item.get("enabled", True):
            continue
        l_path = str(item.get("path") or "").strip()
        l_str = float(item.get("strength") or 0.8)
        if l_path and os.path.exists(l_path):
            cmd.extend(["--lora", f"{l_path}:{l_str}"])

    # เลือกใช้ --first-frame / --last-frame เมื่อเปิดโหมด First+Last หรือใช้ --ref ตามปกติ
    # บังคับล็อกเฟรมที่ 1 ด้วย --first-frame เสมอ (และใส่ --last-frame ต่อท้ายถ้ามี)
    if last_img_path and os.path.exists(last_img_path):
        cmd.extend(["--first-frame", start_img_path, "--last-frame", last_img_path])
    else:
        cmd.extend(["--first-frame", start_img_path])


    # ภาพ/วิดีโออ้างอิงเสริม (ตัวละคร / สินค้า / ท่าทาง)
    for r_path in (ref_paths or []):
        if r_path and os.path.exists(r_path):
            cmd.extend(["--ref", r_path])

    delay_sec = extract_speech_delay_seconds(prompt_text)
    if delay_sec > 0.0 and audio_path and audio_path.lower().endswith(".wav"):
        audio_path = prepend_silence_to_wav(audio_path, delay_sec)

    if audio_path and os.path.exists(audio_path):
        cmd.extend(["--audio", audio_path])

    cmd.extend(["--prompt", prompt_text])
    if neg_prompt_text.strip():
        cmd.extend(["--prompt-neg", neg_prompt_text.strip()])

    if use_upscaler:
        cmd.extend(["--upscaler", "relayvsr"])

    cmd.extend(["-o", output_mp4_path])
    return cmd

ACTIVE_TELA_PROCS = {}  # เก็บโปรเซส tela แยกตาม scene_index

@PromptServer.instance.routes.post("/director_api/cancel_scene_video_tela")
async def api_cancel_scene_video_tela(request):
    try:
        data = await request.json()
        scene_index = int(data.get("scene_index", -1))
        killed = False

        proc = ACTIVE_TELA_PROCS.pop(scene_index, None)
        if proc and proc.returncode is None:
            try:
                if os.name == "nt":
                    await asyncio.to_thread(subprocess.run, ["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
                else:
                    proc.terminate()
                killed = True
                print(f"[Tela Cancelled]: สั่งหยุดโปรเซส Tela ซีนที่ {scene_index + 1} (PID: {proc.pid}) เรียบร้อยแล้ว")
            except Exception as ex:
                print("[Tela Cancel Error]:", ex)

        # หากไม่พบ PID เฉพาะซีน ให้สั่งหยุด tela.exe ที่กำลังทำงานอยู่ทั้งหมด
        if not killed and os.name == "nt":
            res = await asyncio.to_thread(subprocess.run, ["taskkill", "/F", "/IM", "tela.exe"], capture_output=True, text=True)
            if res.returncode == 0:
                killed = True
                print("[Tela Cancelled]: สั่งหยุดโปรเซส tela.exe ทั้งหมดเรียบร้อยแล้ว")

        return web.json_response({"status": "success", "killed": killed})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)
ACTIVE_TELA_PROGRESS = {}  # เก็บสถานะ Step ล่าสุดของแต่ละซีน {scene_index: {"stage": "...", "percent": 0}}

@PromptServer.instance.routes.get("/director_api/get_tela_progress")
async def api_get_tela_progress(request):
    try:
        scene_index = int(request.query.get("scene_index", -1))
        info = ACTIVE_TELA_PROGRESS.get(scene_index) or {"stage": "", "percent": 0, "active": False}
        return web.json_response({"status": "success", **info})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

def _parse_tela_log_line(raw_line: str) -> tuple[str, int | None]:
    """แปลงข้อความ Log จาก tela.exe เป็นป้ายสถานะสั้นๆ และเปอร์เซ็นต์ (ถ้ามี)"""
    import re
    clean = re.sub(r"\x1b\[[0-9;]*[mK]", "", raw_line).strip()
    if not clean:
        return "", None

    low = clean.lower()

    # 1. จับ Step เช่น "Step 1/4", "step 2 of 4", "[2/4]"
    m_step = re.search(r"(?:step\s*)?(\d+)\s*(?:/|of)\s*(\d+)", low)
    if m_step and ("step" in low or "euler" in low or "denois" in low or "sampl" in low or "%" in low):
        cur_s, tot_s = int(m_step.group(1)), max(1, int(m_step.group(2)))
        if cur_s <= tot_s and tot_s <= 100:
            pct = min(85, int(round((cur_s / tot_s) * 80)))
            return f"Step {cur_s}/{tot_s}", pct

    # 2. จับเปอร์เซ็นต์ตรงๆ เช่น "45%"
    m_pct = re.search(r"(\d{1,3})\s*%", clean)
    if m_pct:
        pct_val = min(99, int(m_pct.group(1)))
        if "upscal" in low or "relayvsr" in low:
            return f"Upscale {pct_val}%", pct_val
        if "vae" in low or "decod" in low:
            return f"VAE Decode {pct_val}%", pct_val
        return f"กำลังเรนเดอร์ {pct_val}%", pct_val

    # 3. จับขั้นตอนหลักของ Tela
    if "relayvsr" in low or "upscal" in low:
        return "Upscaling (RelayVSR)...", 88
    if "vae" in low or "decod" in low:
        return "VAE Decoding...", 82
    if "text" in low and ("encod" in low or "load" in low):
        return "Encoding Prompt...", 10
    if "load" in low or "checkpoint" in low or "lora" in low or "quant" in low:
        return "โหลดโมเดลเข้า GPU...", 5
    if "encod" in low and ("mp4" in low or "video" in low or "mux" in low or "sav" in low):
        return "บันทึกไฟล์ MP4...", 95

    return "", None


def mix_video_audio_tracks(
    video_path: str,
    voice_path: str = "",
    voice_mix_percent: int = 70,
    sfx_video_path: str = "",
) -> str:
    """
    Mix voice track with SFX track from SFX video using FFmpeg.
    Returns the path to the mixed video file.
    """
    import shutil
    import subprocess

    ffmpeg_exe = shutil.which("ffmpeg")
    if not ffmpeg_exe:
        try:
            import imageio_ffmpeg
            ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            ffmpeg_exe = None

    if not ffmpeg_exe:
        return video_path

    voice_mix_percent = max(0, min(100, int(voice_mix_percent)))
    sfx_mix_percent = 100 - voice_mix_percent

    mixed_path = video_path + ".mixed.mp4"

    if sfx_video_path and os.path.exists(sfx_video_path) and voice_path and os.path.exists(voice_path):
        # Mix voice track with SFX track from SFX video
        # Input 0 = วิดีโอหลัก (เอาเฉพาะภาพ), Input 1 = วิดีโอเสียง Effect, Input 2 = เสียงพากย์ต้นฉบับ
        # ขยายเสียง Effect x1.5 เพราะเสียงจาก MiniMax H3 (256x256) มักเบาว่าเสียงพูดจาก Drama-3
        v_pct = voice_mix_percent
        vo_vol = round(v_pct / 100.0, 2)
        sfx_vol = round(((100 - v_pct) / 100.0) * 1.5, 2)
        filter_complex = f"[1:a]volume={sfx_vol}[sfx];[2:a]volume={vo_vol}[vo];[sfx][vo]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[aout]"
        cmd = [
            ffmpeg_exe, "-y",
            "-i", video_path,
            "-i", sfx_video_path,
            "-i", voice_path,
            "-filter_complex", filter_complex,
            "-map", "0:v", "-map", "[aout]",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
            mixed_path,
        ]
    elif voice_path and os.path.exists(voice_path):
        # Just overlay voice track on video
        cmd = [
            ffmpeg_exe, "-y",
            "-i", video_path,
            "-i", voice_path,
            "-map", "0:v:0",
            "-map", "1:a:0",
            "-c:v", "copy",
            "-c:a", "aac", "-b:a", "192k",
            "-shortest",
            mixed_path,
        ]
    else:
        return video_path

    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    if os.path.exists(mixed_path):
        os.replace(mixed_path, video_path)

    return video_path


def build_pure_environment_sfx_prompt(raw_prompt: str) -> str:
    """กรองประโยคและคำที่เกี่ยวกับบุคคล/การพูดออกจากพรอมต์ทั้งหมด เหลือเฉพาะฉากและเสียงสิ่งแวดล้อม"""
    human_keywords = {
        "man", "men", "woman", "women", "boy", "girl", "child", "driver", "passenger",
        "character", "characters", "person", "people", "human", "actor", "actress",
        "ghost", "spirit", "figure", "he", "she", "him", "her", "his", "they", "them", "their",
        "face", "facial", "eyes", "eye", "brows", "brow", "forehead", "sweat", "mouth", "lips", "lip",
        "jaw", "hand", "hands", "head", "body", "expression", "gesture", "gestures",
        "speak", "speaks", "speaking", "talk", "talks", "talking", "speech", "dialogue",
        "narration", "narrator", "voice", "voiceover", "vocal", "vocalization", "whisper", "whispering",
        "sigh", "cough", "groan", "gasp", "breathing", "audio ref 1", "<audio1>"
    }

    # 1. ดึงและกรองส่วนบรรยายฉาก [integrated_multimodal_description]
    desc_match = re.search(
        r'\[integrated_multimodal_description\]\s*(.*?)(?=\[overall_soundscape\]|\[non_diegetic_music\]|\[|$)',
        raw_prompt, re.IGNORECASE | re.DOTALL
    )
    env_sentences = []
    if desc_match:
        for sent in desc_match.group(1).split("."):
            s_clean = sent.strip()
            if not s_clean:
                continue
            words = set(re.findall(r'[a-z0-9]+', s_clean.lower()))
            if not (words & human_keywords) and "audio ref" not in s_clean.lower():
                env_sentences.append(s_clean)

    if env_sentences:
        env_part = ". ".join(env_sentences) + "."
    else:
        env_part = "An empty scenery shot focusing purely on inanimate objects and physical surroundings."

    # 2. ดึงและกรองส่วนเสียงประกอบ [overall_soundscape]
    sfx_match = re.search(
        r'\[overall_soundscape\]\s*(.*?)(?=\[non_diegetic_music\]|\[|$)',
        raw_prompt, re.IGNORECASE | re.DOTALL
    )
    sfx_text = sfx_match.group(1).strip() if sfx_match else "ambient environmental sounds"
    sfx_text = re.sub(r'with\s+no\s+overlapping.*$', '', sfx_text, flags=re.IGNORECASE).strip()
    sfx_text = re.sub(r'rich,\s*clearly\s*audible\s*environmental\s*sound\s*effects\s*and\s*realistic\s*foley\s*(matching\s*the\s*scene\s*(such\s*as)?)?', '', sfx_text, flags=re.IGNORECASE).strip()
    sfx_text = re.sub(r'\b(speech|talking|speaking|voice|vocal|vocalization|human|dialogue|narration|audio\s*ref\s*1)\b', '', sfx_text, flags=re.IGNORECASE)
    sfx_text = re.sub(r'[,.\s]+$', '', sfx_text).strip()
    if not sfx_text:
        sfx_text = "steady ambient environmental sounds"

    return f"[integrated_multimodal_description] {env_part} [overall_soundscape] {sfx_text}. [non_diegetic_music] N/A."


# =========================================================================
# 17.5b สถานะงานเรนเดอร์วิดีโอ Tela (กันเบราว์เซอร์ตัดการเชื่อมต่อ WinError 10054
# เมื่อเรนเดอร์วิดีโอนาน เช่น เปิด --upscaler relayvsr)
# =========================================================================
TELA_RENDER_JOBS = {}


@PromptServer.instance.routes.get("/director_api/tela_job_status")
async def api_tela_job_status(request):
    job_id = request.rel_url.query.get("job_id", "")
    job = TELA_RENDER_JOBS.get(job_id)
    if not job:
        return web.json_response({"status": "not_found"}, status=404)
    return web.json_response(job)


@PromptServer.instance.routes.post("/director_api/generate_scene_video_tela")
async def api_generate_scene_video_tela(request):
    try:
        data: dict = {}
        uploaded_files: dict[str, tuple[str, bytes]] = {}

        if request.content_type.startswith("multipart/"):
            reader = await request.multipart()
            while True:
                part = await reader.next()
                if part is None:
                    break
                if part.filename:
                    uploaded_files[part.name] = (part.filename, await part.read())
                else:
                    data[part.name] = (await part.text()).strip()
        else:
            data = await request.json()
        last_image_filename = (data.get("last_image_filename") or "").strip()
        last_img_path = _resolve_local_media_path(last_image_filename, ["scenes", "characters", "products"]) if last_image_filename else ""
        image_filename = (data.get("image_filename") or data.get("start_image_filename") or "").strip()
        subject_prompt = (data.get("subject_prompt") or data.get("video_prompt") or "").strip()
        neg_prompt = (data.get("negative_prompt") or data.get("prompt_neg") or "").strip()
        speech_text = (data.get("voiceover_th") or data.get("narration_text") or "").strip()
        audio_filename = (data.get("lipsync_audio_filename") or data.get("voice_filename") or "").strip()

        # อ่านค่า SFX generation และ voice mixing จาก FormData
        generate_sfx = str(data.get("generate_sfx") or "").strip().lower() in ("1", "true", "yes", "on")
        voice_mix_percent = int(float(data.get("voice_mix_percent") or 70))
        voice_mode = (data.get("voice_mode") or "character").strip().lower()
        print(f"[Tela Audio Debug] voice_mode={voice_mode}, generate_sfx={generate_sfx}, voice_mix_percent={voice_mix_percent}")

        char_lock_filename = (data.get("char_lock_filename") or "").strip()
        product_lock_filename = (data.get("product_lock_filename") or "").strip()
        motion_video_filename = (data.get("motion_video_filename") or "").strip()

        duration_sec = float(data.get("duration") or 3.0)
        scene_index = int(data.get("scene_index") or 0)
        steps = int(data.get("steps") or 4)
        seedance_cfg = float(data.get("seedance_cfg") or 0.7)
        use_upscaler = str(data.get("use_upscaler", "true")).lower() not in ("false", "0", "off", "no")

        if not image_filename:
            return web.json_response({"error": "ไม่พบภาพนิ่งตั้งต้น กรุณากด 1. เจนภาพนิ่ง หรือดึงเฟรมสุดท้ายก่อนครับ"}, status=400)

        start_img_path = _resolve_local_media_path(image_filename, ["scenes", "characters", "products"])
        if not start_img_path:
            return web.json_response({"error": f"ไม่พบไฟล์ภาพตั้งต้น: {image_filename}"}, status=404)

        if "char_lock_file" in uploaded_files:
            orig_fn, f_bytes = uploaded_files["char_lock_file"]
            ext = os.path.splitext(orig_fn)[1].lower() or ".png"
            char_lock_filename = f"char_lock_{uuid.uuid4().hex[:8]}{ext}"
            os.makedirs(os.path.join(UPLOADS_DIR, "characters"), exist_ok=True)
            with open(os.path.join(UPLOADS_DIR, "characters", char_lock_filename), "wb") as f:
                f.write(f_bytes)

        if "product_lock_file" in uploaded_files:
            orig_fn, f_bytes = uploaded_files["product_lock_file"]
            ext = os.path.splitext(orig_fn)[1].lower() or ".png"
            product_lock_filename = f"prod_lock_{uuid.uuid4().hex[:8]}{ext}"
            os.makedirs(os.path.join(UPLOADS_DIR, "products"), exist_ok=True)
            with open(os.path.join(UPLOADS_DIR, "products", product_lock_filename), "wb") as f:
                f.write(f_bytes)

        if "motion_video_file" in uploaded_files:
            orig_fn, f_bytes = uploaded_files["motion_video_file"]
            ext = os.path.splitext(orig_fn)[1].lower() or ".mp4"
            motion_video_filename = f"motion_ref_{uuid.uuid4().hex[:8]}{ext}"
            os.makedirs(os.path.join(UPLOADS_DIR, "videos"), exist_ok=True)
            with open(os.path.join(UPLOADS_DIR, "videos", motion_video_filename), "wb") as f:
                f.write(f_bytes)

        char_img_path = _resolve_local_media_path(char_lock_filename, ["characters", "scenes"]) if char_lock_filename else ""
        prod_img_path = _resolve_local_media_path(product_lock_filename, ["products", "props", "scenes"]) if product_lock_filename else ""
        motion_vid_path = _resolve_local_media_path(motion_video_filename, ["videos"]) if motion_video_filename else ""
        audio_path = _resolve_local_media_path(audio_filename, ["scene_voices", "voice_refs", "audio", "music"]) if audio_filename else ""

        last_image_filename = (data.get("last_image_filename") or "").strip()
        last_img_path = _resolve_local_media_path(last_image_filename, ["scenes", "characters", "products"]) if last_image_filename else ""

        # โหมดไม่มีเสียงพูด (voice_mode == "none") ให้ข้ามการใส่ --audio ในคำสั่ง tela render ทันที
        # (ส่งเฉพาะ --first-frame และ --ref ภาพ <Picture 1> เท่านั้น)
        use_audio_ref = bool(voice_mode != "none" and audio_path and speech_text)

        ref_paths = []
        if prod_img_path:
            ref_paths.append(prod_img_path)
        if char_img_path:
            ref_paths.append(char_img_path)
        if motion_vid_path:
            ref_paths.append(motion_vid_path)


        final_vid_prompt = build_scene_video_prompt_with_conditions(
            subject_prompt=subject_prompt,
            voice_mode=voice_mode,
            has_audio_and_speech=use_audio_ref,
            speech_text=speech_text,
            has_motion_video=bool(motion_vid_path),
            has_product_pic=bool(prod_img_path),
            has_char_ref_pic=bool(char_img_path),
            char_tag="<Picture 3>" if prod_img_path else "<Picture 2>",
        )

        # ต่อท้ายข้อความตามโหมดเสียงพูด (character / narrator / none) และเติมคำสำคัญใน negative_prompt
        final_vid_prompt, neg_prompt = apply_voice_mode_prompt_suffixes(final_vid_prompt, neg_prompt, voice_mode)

        # ด่านกรองฉุกเฉินสำหรับโหมดไม่มีเสียงพูด (voice_mode == "none"):
        # ลบประโยค/บรรทัดใด ๆ ที่มีคำกระตุ้นเสียงพูด (mouth / lip / speak / talk / speech / dialogue / voice / vocal)
        # ออกจาก prompt ก่อนประกอบคำสั่ง tela render เพื่อการันตีว่าไม่มีคำกระตุ้นเสียงพูดหลุดเข้าไปใน --prompt เลย
        if voice_mode == "none":
            import re as _re_none
            final_vid_prompt = _re_none.sub(
                r"[^.\n]*\b(mouth|lip|lips|speak|speaking|talk|talking|speech|dialogue|voice|voiceover|vocal)\b[^.\n]*[.]?",
                "",
                final_vid_prompt,
                flags=_re_none.IGNORECASE,
            )
            final_vid_prompt = _re_none.sub(r"[ \t]{2,}", " ", final_vid_prompt)
            final_vid_prompt = _re_none.sub(r"\n{3,}", "\n\n", final_vid_prompt).strip()
            # ทำความสะอาดเครื่องหมายจุลภาคซ้อนกันใน neg_prompt
            neg_prompt = ", ".join([x.strip() for x in neg_prompt.split(",") if x.strip()])

        megapixels = float(data.get("megapixels") or 0.0)
        if data.get("width") and data.get("height"):
            target_w = int(data["width"])
            target_h = int(data["height"])
        elif megapixels > 0:
            ratio = 9.0 / 16.0
            total_px = megapixels * 1_000_000.0
            target_h = max(128, int(round(math.sqrt(total_px / ratio) / 32.0) * 32))
            target_w = max(128, int(round((target_h * ratio) / 32.0) * 32))
        else:
            target_w, target_h = 480, 848

        raw_seed = data.get("seed")
        seed_val = int(raw_seed) if (raw_seed is not None and str(raw_seed).strip() != "") else random.randint(1, 999999999999999)

        save_dir = os.path.join(UPLOADS_DIR, "videos")
        os.makedirs(save_dir, exist_ok=True)
        out_vid_name = f"vid_tela_{uuid.uuid4().hex[:8]}.mp4"
        dst_vid_path = os.path.abspath(os.path.join(save_dir, out_vid_name))
        job_id = uuid.uuid4().hex[:12]
        TELA_RENDER_JOBS[job_id] = {"status": "running", "stage": "เริ่มต้น Tela CLI...", "percent": 2, "job_id": job_id, "video_url": ""}
        extra_loras = []
        raw_extra_loras = (data.get("extra_loras_json") or "").strip()
        if raw_extra_loras:
            try:
                parsed_loras = json.loads(raw_extra_loras)
                if isinstance(parsed_loras, list):
                    extra_loras = parsed_loras
            except Exception:
                extra_loras = []

        cmd = build_tela_render_command(
            start_img_path=start_img_path,
            output_mp4_path=dst_vid_path,
            prompt_text=final_vid_prompt,
            neg_prompt_text=neg_prompt,
            last_img_path=last_img_path,
            ref_paths=ref_paths,
            audio_path=audio_path if use_audio_ref else "",
            width=target_w,
            height=target_h,
            duration_sec=duration_sec,
            steps=steps,
            seedance_cfg=seedance_cfg,
            seed=seed_val,
            use_upscaler=use_upscaler,
            extra_loras=extra_loras,
        )

        with open(os.path.join(save_dir, "last_tela_cmd.txt"), "w", encoding="utf-8") as cf:
            cf.write(subprocess.list2cmdline(cmd))
        with open(os.path.join(save_dir, "last_prompt.txt"), "w", encoding="utf-8") as pf:
            pf.write(final_vid_prompt)

        print("[Tela CLI Running]:", subprocess.list2cmdline(cmd))

        ACTIVE_TELA_PROGRESS[scene_index] = {"stage": "เริ่มต้น Tela CLI...", "percent": 2, "active": True}

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        ACTIVE_TELA_PROCS[scene_index] = proc

        collected_logs = []
        try:
            buf = b""
            while True:
                chunk = await proc.stdout.read(256)
                if not chunk:
                    break
                buf += chunk
                # แยกทั้ง \n และ \r เพื่อให้จับ Progress Bar ที่วิ่งทับบรรทัดเดิมได้ทันที
                while b"\n" in buf or b"\r" in buf:
                    idx_n = buf.find(b"\n")
                    idx_r = buf.find(b"\r")
                    split_indices = [i for i in (idx_n, idx_r) if i != -1]
                    cut = min(split_indices)
                    line_bytes = buf[:cut]
                    buf = buf[cut + 1:]

                    line_str = line_bytes.decode("utf-8", errors="replace").strip()
                    if line_str:
                        collected_logs.append(line_str)
                        stage_txt, pct_val = _parse_tela_log_line(line_str)
                        if stage_txt:
                            cur_info = ACTIVE_TELA_PROGRESS.get(scene_index) or {"stage": "", "percent": 0, "active": True}
                            cur_info["stage"] = stage_txt
                            if pct_val is not None:
                                cur_info["percent"] = pct_val
                            cur_info["active"] = True
                            ACTIVE_TELA_PROGRESS[scene_index] = cur_info
                            job_info = TELA_RENDER_JOBS.get(job_id)
                            if job_info and job_info.get("status") == "running":
                                job_info["stage"] = stage_txt
                                if pct_val is not None:
                                    job_info["percent"] = pct_val

            await proc.wait()
        finally:
            if ACTIVE_TELA_PROCS.get(scene_index) is proc:
                ACTIVE_TELA_PROCS.pop(scene_index, None)
            ACTIVE_TELA_PROGRESS.pop(scene_index, None)

        if proc.returncode != 0 or not os.path.exists(dst_vid_path):
            err_log = "\n".join(collected_logs)[-1500:]
            TELA_RENDER_JOBS[job_id] = {"status": "error", "stage": f"Tela CLI ล้มเหลว (code {proc.returncode})", "percent": 0, "job_id": job_id, "video_url": "", "error": err_log}
            return web.json_response({"error": f"Tela CLI ล้มเหลว (code {proc.returncode}): {err_log}", "job_id": job_id}, status=500)


        # ระบบเจนเสียง Effect รอบที่ 2 (256x256) และมิกซ์เสียงด้วย FFmpeg
        if voice_mode in ("character", "narrator"):
            if generate_sfx:
                # 1. สร้างพรอมต์เฉพาะเสียงบรรยากาศสถานที่ล้วน
                # (กรองคำและประโยคที่เกี่ยวกับมนุษย์/การพูดทิ้งทั้งหมดอัตโนมัติผ่าน build_pure_environment_sfx_prompt)
                sfx_prompt = build_pure_environment_sfx_prompt(final_vid_prompt)

                # 2. ตั้งค่า sfx_neg_prompt เพื่อบล็อกเสียงมนุษย์ทุกชนิด
                sfx_neg_prompt = (
                    "human, person, face, speech, talking, voice, whispering, breathing, heavy breathing, "
                    "sigh, sighing, gasp, cough, coughing, clearing throat, groan, groaning, moaning, "
                    "grunting, vocalization, singing, music, distortion"
                )

                # 3. สร้างคำสั่ง tela render สำหรับช็อตที่ 2 (256x256, --steps 2, --cfg 1.0, ไม่มี --first-frame, --ref, --audio, --prompt-neg)
                
                tmp_sfx_video = dst_vid_path + ".sfx_lowres.mp4"
                sfx_cmd = build_tela_render_command(
                    start_img_path=start_img_path,
                    output_mp4_path=tmp_sfx_video,
                    prompt_text=" ".join(sfx_prompt.split()),
                    neg_prompt_text="",
                    last_img_path="",
                    ref_paths=[],
                    audio_path="",
                    width=256,
                    height=256,
                    duration_sec=duration_sec,
                    steps=2,
                    seedance_cfg=1.0,
                    seed=seed_val,
                    use_upscaler=False,
                    extra_loras=extra_loras,
                )
                # ลบทั้งแฟล็ก --first-frame และค่าพาธไฟล์ภาพที่ตามหลังออกด้วย
                sfx_cmd = [x for i, x in enumerate(sfx_cmd) if not (x == "--first-frame" and i > 0 and sfx_cmd[i-1] != "--first-frame")]
                # ลบทั้งแฟล็ก --ref และค่าพาธไฟล์ภาพที่ตามหลังออกด้วย
                filtered_sfx_cmd = []
                skip_next = False
                for i, x in enumerate(sfx_cmd):
                    if skip_next:
                        skip_next = False
                        continue
                    if x == "--ref":
                        skip_next = True
                        continue
                    filtered_sfx_cmd.append(x)
                sfx_cmd = filtered_sfx_cmd
                # ลบค่าพาธไฟล์ภาพที่ค้างอยู่หลัง --seed ออกด้วย
                sfx_cmd = [x for x in sfx_cmd if not (x.endswith(".png") and ("scene_" in x or "character_" in x))]
                # ปรับน้ำหนัก LoRA seedance_v1.safetensors ในช็อต SFX เป็น 0.7 เสมอ
                sfx_cmd = [x.replace("seedance_v1.safetensors:1.0:branch", "seedance_v1.safetensors:0.7:branch") for x in sfx_cmd]
                                # เพิ่ม --prompt-neg เพื่อกันเสียงคนพูด เสียงร้อง และเสียงดนตรีในรอบเจน Effect
                if "--prompt-neg" not in sfx_cmd:
                    sfx_neg_prompt = "speech, talking, speaking, voice, vocal, dialogue, narration, whisper, singing, music, background music, melody, human"
                    sfx_cmd.extend(["--prompt-neg", sfx_neg_prompt])

                print("[Tela CLI SFX Running]:", subprocess.list2cmdline(sfx_cmd))

                # 4. รันคำสั่ง tela render ช็อตที่ 2
                sfx_proc = await asyncio.create_subprocess_exec(
                    *sfx_cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                )
                await sfx_proc.wait()

                print("[Tela SFX Result] returncode=", sfx_proc.returncode, "exists=", os.path.exists(tmp_sfx_video))
                if sfx_proc.returncode != 0:
                    print("[Tela SFX Error]:", sfx_proc.stderr[:300] if sfx_proc.stderr else "")
                # บันทึกไฟล์เสียง Effect แยกแทร็กเป็น .wav เก็บไว้คู่กับวิดีโอสำหรับตัดต่อ Advance
                if generate_sfx:
                    sfx_source_file = tmp_sfx_video if (tmp_sfx_video and os.path.exists(tmp_sfx_video)) else dst_vid_path
                    if sfx_source_file and os.path.exists(sfx_source_file):
                        ffmpeg_exe_sfx = shutil.which("ffmpeg")
                        if not ffmpeg_exe_sfx:
                            try:
                                import imageio_ffmpeg
                                ffmpeg_exe_sfx = imageio_ffmpeg.get_ffmpeg_exe()
                            except Exception:
                                ffmpeg_exe_sfx = None
                        if ffmpeg_exe_sfx:
                            saved_sfx_wav_path = os.path.splitext(dst_vid_path)[0] + "_sfx.wav"
                            extract_sfx_cmd = [
                                ffmpeg_exe_sfx, "-y",
                                "-i", sfx_source_file,
                                "-vn",
                                "-acodec", "pcm_s16le",
                                "-ar", "48000",
                                "-ac", "2",
                                saved_sfx_wav_path,
                            ]
                            subprocess.run(extract_sfx_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                            if os.path.exists(saved_sfx_wav_path) and os.path.getsize(saved_sfx_wav_path) > 0:
                                print(f"[Tela SFX Saved] Saved separate SFX track: {saved_sfx_wav_path}")

                # 5. มิกซ์เสียง Effect จาก tmp_sfx_video เข้ากับวิดีโอหลัก
                if os.path.exists(tmp_sfx_video):
                    mix_video_audio_tracks(
                        video_path=dst_vid_path,
                        voice_path=audio_path if (use_audio_ref and audio_path and os.path.exists(audio_path)) else "",
                        voice_mix_percent=voice_mix_percent,
                        sfx_video_path=tmp_sfx_video,
                    )
                    print("[Tela FFmpeg Mix] done, tmp_sfx_video removed=", not os.path.exists(tmp_sfx_video))
                    # ลบไฟล์ชั่วคราวทิ้งทันที
                    try:
                        os.remove(tmp_sfx_video)
                    except Exception:
                        pass
            else:
                # กรณี generate_sfx == False: ใช้ FFmpeg วางเสียงพากย์ต้นฉบับทับลงในวิดีโอหลัก
                if audio_path and os.path.exists(audio_path):
                    ffmpeg_exe = shutil.which("ffmpeg")
                    if not ffmpeg_exe:
                        try:
                            import imageio_ffmpeg
                            ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
                        except Exception:
                            ffmpeg_exe = None

                    if ffmpeg_exe:
                        muxed_vid_path = dst_vid_path + ".muxed.mp4"
                        mux_cmd = [
                            ffmpeg_exe, "-y",
                            "-i", dst_vid_path,
                            "-i", audio_path,
                            "-map", "0:v:0",
                            "-map", "1:a:0",
                            "-c:v", "copy",
                            "-c:a", "aac", "-b:a", "192k",
                            "-shortest",
                            muxed_vid_path,
                        ]
                        await asyncio.to_thread(subprocess.run, mux_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                        if os.path.exists(muxed_vid_path):
                            os.replace(muxed_vid_path, dst_vid_path)
        elif voice_mode == "none":
            # โหมดไม่มีเสียงพูด: หากไม่ได้ติ๊ก generate_sfx ให้ตัดแทร็กเสียงออกทั้งหมดด้วย FFmpeg (-an)
            if not generate_sfx and os.path.exists(dst_vid_path):
                ffmpeg_exe = shutil.which("ffmpeg")
                if not ffmpeg_exe:
                    try:
                        import imageio_ffmpeg
                        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
                    except Exception:
                        ffmpeg_exe = None
                if ffmpeg_exe:
                    silent_vid_path = dst_vid_path + ".silent.mp4"
                    strip_cmd = [
                        ffmpeg_exe, "-y",
                        "-i", dst_vid_path,
                        "-c:v", "copy",
                        "-an",
                        silent_vid_path,
                    ]
                    subprocess.run(strip_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    if os.path.exists(silent_vid_path) and os.path.getsize(silent_vid_path) > 0:
                        os.replace(silent_vid_path, dst_vid_path)
                        print("[Tela FFmpeg Silent] Stripped audio track completely (muted video).")


        TELA_RENDER_JOBS[job_id] = {"status": "done", "stage": "เสร็จสมบูรณ์", "percent": 100, "job_id": job_id, "video_url": f"/studio/uploads/videos/{out_vid_name}"}
        return web.json_response({
            "status": "success",
            "filename": out_vid_name,
            "video_url": f"/studio/uploads/videos/{out_vid_name}",
            "built_prompt": final_vid_prompt,
            "seed": seed_val,
            "scene_index": scene_index,
            "job_id": job_id,
        })
    except Exception as e:
        import traceback
        traceback.print_exc()
        return web.json_response({"error": str(e)}, status=500)

# =========================================================================
# 17.6 API จัดการ Extra LoRAs ส่วนกลางสำหรับ Tela CLI (สูงสุด 3 รายการ)
# =========================================================================
TELA_GLOBAL_LORAS_FILE = os.path.join(UPLOADS_DIR, "tela_global_loras.json")

def _load_tela_global_loras() -> list[dict]:
    if not os.path.exists(TELA_GLOBAL_LORAS_FILE):
        return []
    try:
        with open(TELA_GLOBAL_LORAS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except Exception:
        return []

def _save_tela_global_loras(items: list[dict]):
    os.makedirs(os.path.dirname(TELA_GLOBAL_LORAS_FILE), exist_ok=True)
    with open(TELA_GLOBAL_LORAS_FILE, "w", encoding="utf-8") as f:
        json.dump(items[:3], f, ensure_ascii=False, indent=2)

@PromptServer.instance.routes.get("/director_api/get_tela_global_loras")
async def api_get_tela_global_loras(request):
    return web.json_response({"status": "success", "loras": _load_tela_global_loras()})

@PromptServer.instance.routes.post("/director_api/save_tela_global_loras")
async def api_save_tela_global_loras(request):
    try:
        data = await request.json()
        loras = data.get("loras") or []
        _save_tela_global_loras(loras)
        return web.json_response({"status": "success", "loras": _load_tela_global_loras()})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

@PromptServer.instance.routes.post("/director_api/browse_tela_lora_file")
async def api_browse_tela_lora_file(request):
    def _open_dialog():
        default_dir = r"H:\ComfyUI_windows_portable_nvidia\ComfyUI_windows_portable\ComfyUI\models\loras"
        if not os.path.exists(default_dir):
            default_dir = os.path.expanduser("~")

        ps_script = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$f = New-Object System.Windows.Forms.OpenFileDialog; "
            "$f.Title = 'เลือกไฟล์ LoRA (.safetensors)'; "
            f"$f.InitialDirectory = '{default_dir}'; "
            "$f.Filter = 'LoRA Safetensors (*.safetensors)|*.safetensors|All Files (*.*)|*.*'; "
            "if ($f.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { "
            "  [Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            "  Write-Output $f.FileName "
            "}"
        )

        res = subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        return (res.stdout or "").strip()

    try:
        loop = asyncio.get_running_loop()
        selected_path = await loop.run_in_executor(None, _open_dialog)
        if not selected_path:
            return web.json_response({"status": "cancelled"})

        loras = _load_tela_global_loras()
        if len(loras) >= 3:
            return web.json_response({"error": "เพิ่ม LoRA ได้สูงสุด 3 รายการครับ"}, status=400)

        new_item = {
            "id": uuid.uuid4().hex[:8],
            "name": os.path.basename(selected_path),
            "path": os.path.abspath(selected_path),
            "strength": 0.8,
            "enabled": True,
        }
        loras.append(new_item)
        _save_tela_global_loras(loras)
        return web.json_response({"status": "success", "loras": loras})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)



@PromptServer.instance.routes.post("/director_api/upload_scene_dropped_media")
async def api_upload_scene_dropped_media(request):
    try:
        reader = await request.multipart()
        file_bytes = None
        orig_filename = "upload.png"
        media_type = "image"

        while True:
            part = await reader.next()
            if part is None:
                break
            if part.filename:
                orig_filename = part.filename
                file_bytes = await part.read()
            else:
                val = (await part.text()).strip()
                if part.name == "media_type":
                    media_type = val

        if not file_bytes:
            return web.json_response({"error": "ไม่พบข้อมูลไฟล์ที่อัปโหลด"}, status=400)

        ext = os.path.splitext(orig_filename)[1].lower()
        if media_type == "audio":
            if not ext:
                ext = ".wav"
            subdir = "scene_voices"
            new_name = f"imported_vo_{uuid.uuid4().hex[:8]}{ext}"
        else:
            if not ext:
                ext = ".png"
            subdir = "scenes"
            new_name = f"dropped_img_{uuid.uuid4().hex[:8]}{ext}"

        save_folder = os.path.join(UPLOADS_DIR, subdir)
        os.makedirs(save_folder, exist_ok=True)
        with open(os.path.join(save_folder, new_name), "wb") as f:
            f.write(file_bytes)

        return web.json_response({
            "status": "success",
            "filename": new_name,
            "url": f"/studio/uploads/{subdir}/{new_name}"
        })
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)
@PromptServer.instance.routes.post("/director_api/clear_vram")
async def api_clear_vram(request):
    try:
        import gc
        import torch
        import comfy.model_management as mm

        mm.unload_all_models()
        mm.soft_empty_cache()
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
            torch.cuda.ipc_collect()

        # ดึงสถานะ VRAM ปัจจุบันจาก nvidia-smi
        vram_info = ""
        try:
            res = await asyncio.to_thread(
                subprocess.run,
                ["nvidia-smi", "--query-gpu=memory.used,memory.free,memory.total", "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=3
            )
            if res.returncode == 0 and res.stdout.strip():
                used_mb, free_mb, total_mb = [x.strip() for x in res.stdout.strip().splitlines()[0].split(",")]
                vram_info = f"ใช้ไป {used_mb} MB | ว่าง {free_mb} MB (ทั้งหมด {total_mb} MB)"
        except Exception:
            pass

        return web.json_response({
            "status": "success",
            "vram_info": vram_info
        })
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)
@PromptServer.instance.routes.post("/director_api/upload_scene_audio")
async def api_upload_scene_audio(request):
    try:
        reader = await request.multipart()
        saved_name = ""
        while True:
            part = await reader.next()
            if part is None:
                break
            if part.filename:
                ext = os.path.splitext(part.filename)[1].lower() or ".wav"
                saved_name = f"merged_vo_{uuid.uuid4().hex[:8]}{ext}"
                
                # 1. บันทึกลงโฟลเดอร์ uploads/scene_voices
                save_dir = os.path.join(UPLOADS_DIR, "scene_voices")
                os.makedirs(save_dir, exist_ok=True)
                dst_path = os.path.join(save_dir, saved_name)
                
                with open(dst_path, "wb") as f:
                    while True:
                        chunk = await part.read_chunk()
                        if not chunk:
                            break
                        f.write(chunk)
                
                # 2. คัดลอกไปไว้ในโฟลเดอร์ input ของ ComfyUI ด้วย (เผื่อใช้กับโหนดเสียง)
                try:
                    import shutil
                    import folder_paths
                    comfy_in = folder_paths.get_input_directory()
                    shutil.copy2(dst_path, os.path.join(comfy_in, saved_name))
                except Exception:
                    pass
                break

        if not saved_name:
            return web.json_response({"error": "ไม่พบไฟล์เสียงที่อัปโหลด"}, status=400)

        return web.json_response({
            "status": "success",
            "name": saved_name,
            "filename": saved_name,
            "audio_url": f"/studio/uploads/scene_voices/{saved_name}"
        })
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)


if os.path.exists(WEB_UI_DIR):
    PromptServer.instance.app.router.add_static("/studio/", path=WEB_UI_DIR, show_index=True)


# =========================================================================
# Live Preview Sync (ซิงค์ข้อมูลหน้าจอพรีวิวสดไปหน้ามือถือผ่าน Wi-Fi)
# =========================================================================
LIVE_PREVIEW_STATE = {
    "updated_at": 0,
    "project_title": "",
    "active_scene_index": 0,
    "scenes": [],
}


@PromptServer.instance.routes.post("/director_api/live_preview_sync")
async def api_live_preview_sync(request):
    try:
        payload = await request.json()
        LIVE_PREVIEW_STATE["project_title"] = payload.get("project_title", "")
        LIVE_PREVIEW_STATE["active_scene_index"] = int(payload.get("active_scene_index", 0) or 0)
        LIVE_PREVIEW_STATE["scenes"] = payload.get("scenes", [])
        LIVE_PREVIEW_STATE["updated_at"] = time.time()
        return web.json_response({"status": "ok", "updated_at": LIVE_PREVIEW_STATE["updated_at"]})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)


@PromptServer.instance.routes.get("/director_api/live_preview_sync")
async def api_live_preview_sync_get(request):
    return web.json_response(LIVE_PREVIEW_STATE, headers={"Cache-Control": "no-store"})


# =========================================================================
# Preview QR Code (สร้าง QR Code ชี้ไปยังหน้าพรีวิวในวง LAN อัตโนมัติ)
# =========================================================================
def _get_lan_ipv4():
    """หาเลข IP จริงในวง LAN (Wi-Fi) ของเครื่องนี้"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


@PromptServer.instance.routes.get("/director_api/preview_qr")
async def api_preview_qr(request):
    try:
        try:
            import qrcode
        except ImportError:
            subprocess.run(
                [os.path.join(os.path.dirname(sys.executable), "python.exe") if hasattr(sys, "executable") else "python", "-m", "pip", "install", "qrcode[pil]"],
                check=False,
            )
            import qrcode

        lan_ip = _get_lan_ipv4()
        preview_url = f"http://{lan_ip}/Ad/preview.html"

        qr = qrcode.QRCode(version=1, box_size=8, border=2)
        qr.add_data(preview_url)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")

        buf = io.BytesIO()
        img.save(buf, format="PNG")
        qr_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        qr_data_url = f"data:image/png;base64,{qr_b64}"

        return web.json_response({
            "status": "ok",
            "lan_ip": lan_ip,
            "preview_url": preview_url,
            "qr_data_url": qr_data_url,
        })
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)
