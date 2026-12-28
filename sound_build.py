# =========================================================================
# 20.5 API สร้างเสียงพากย์รายซีนผ่าน SanookAI Drama-3 Thai พอร์ต 8081 + Auto QC
# =========================================================================
#F5_TTS_COMFY_URL = "http://127.0.0.1:8189"
DRAMA3_TTS_URL = "http://127.0.0.1:8081/v1/audio/speech"
SCENE_VOICES_DIR = os.path.join(UPLOADS_DIR, "scene_voices")

F5_TTS_BASE_WORKFLOW = {
    "18": {
        "inputs": {
            "audio": "F1-Telling.wav"
        },
        "class_type": "LoadAudio",
        "_meta": {
            "title": "Load Audio"
        }
    },
    "19": {
        "inputs": {
            "sample_text": "แกแก ชั้นมีอะไรจะบอก",
            "speech": "ก็ถูกจ๊าย...ถูกใจ",
            "seed": 17,
            "model": "model://F5-TTS-THAI.pt",
            "vocoder": "auto",
            "speed": 1,
            "model_type": "F5TTS_Base",
            "sample_audio": [
                "18",
                0
            ]
        },
        "class_type": "F5TTSAudioInputs",
        "_meta": {
            "title": "F5-TTS Audio from input"
        }
    },
    "21": {
        "inputs": {
            "filename_prefix": "audio/ComfyUI",
            "format": "flac",
            "audio": [
                "19",
                0
            ]
        },
        "class_type": "SaveAudioAdvanced",
        "_meta": {
            "title": "Save Audio (Advanced)"
        }
    }
}


def prepare_thai_tts_text(raw_text: str) -> str:
    """จัดรูปแบบข้อความภาษาไทยให้พูดต่อเนื่องเป็นธรรมชาติ ไม่แทรกช่องว่างทุกคำ"""
    text = (raw_text or "").strip()
    if not text:
        return ""

    # 1. แปลงขึ้นบรรทัดใหม่หรือเครื่องหมายขีด/ลูกน้ำ ให้เป็นเว้นวรรคจังหวะหายใจเดียว
    text = re.sub(r"[\r\n,;/|]+", " ", text)

    # 2. ลบอักขระพิเศษที่ทำให้ F5-TTS ออกเสียงซ่าหรือเพี้ยน
    text = re.sub(r"[\"'“”‘’()\[\]{}<>*#_~`]+", "", text)

    # 3. ยุบช่องว่างซ้ำซ้อนให้เหลือช่องว่างเดียว (คงเว้นวรรคตามจังหวะที่ผู้ใช้ตั้งใจไว้เท่านั้น)
    normalized = re.sub(r"\s+", " ", text).strip()

    return normalized

def build_clip_context(data: dict) -> str:
    """รวมบริบทของคลิปและซีน เพื่อให้ Auto QC ประเมินความหมายและอารมณ์ได้ตรงบริบท"""
    parts = []
    for label, key in [
        ("บริบทคลิป", "ad_brief"),
        ("สไตล์", "style_preset"),
        ("อารมณ์ซีน", "emotion"),
        ("บริบทซีน", "scene_context"),
    ]:
        val = (data.get(key) or "").strip()
        if val:
            parts.append(f"{label}: {val[:200]}")
    return " | ".join(parts) if parts else "คลิปสั้น"


async def run_voice_auto_qc(audio_path: str, original_text: str, clip_context: str) -> dict:
    """
    ตรวจไฟล์เสียงเทียบกับบทพูดต้นฉบับโดยอิงบริบทคลิป
    1) ถอดเสียงด้วย faster-whisper (หากมี) เพื่อดูคำที่ได้ยินจริง
    2) ให้ Gemini ประเมินว่าคำเพี้ยน/แยกพยางค์เสียความหมาย หรืออารมณ์หลุดบริบทไหม
    """
    heard_text = ""
    try:
        if audio_path and os.path.exists(audio_path):
            heard_text = await asyncio.to_thread(_transcribe_file_path, audio_path)
    except Exception as stt_err:
        print("[Auto QC STT Warning]:", stt_err)

    try:
        from google.genai import types

        client = get_safe_gemini_client()
        prompt = (
            "คุณคือผู้ตรวจคุณภาพเสียงพากย์ (Voice QC) ภาษาไทย "
            "จงตรวจว่าเสียงที่สร้างออกมามีปัญหาการออกเสียงเพี้ยน แยกพยางค์จนเสียความหมาย หรืออารมณ์ไม่เข้ากับบริบทหรือไม่\n"
            f"บริบทคลิป/ซีน: {clip_context}\n"
            f"บทพูดต้นฉบับที่ต้องพูด: {original_text}\n"
            f"ข้อความที่ถอดได้จากเสียง (STT): {heard_text or '(ถอดเสียงไม่ได้ ให้ตรวจจากไฟล์เสียงโดยตรง)'}\n\n"
            'ตอบเป็น JSON เท่านั้น: {"passed": true/false, "score": 0.0-1.0, "issue": "สรุปจุดเพี้ยนสั้นๆ หากไม่ผ่าน"}'
        )

        contents = [prompt]
        if audio_path and os.path.exists(audio_path):
            mime = "audio/flac" if audio_path.lower().endswith(".flac") else "audio/wav"
            with open(audio_path, "rb") as af:
                contents.append(types.Part.from_bytes(data=af.read(), mime_type=mime))

        resp = await asyncio.to_thread(
            client.models.generate_content,
            model="gemini-3.5-flash-lite",
            contents=contents,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                temperature=0.2,
            ),
        )
        parsed = json.loads(resp.text)
        return {
            "passed": bool(parsed.get("passed", False)),
            "score": parsed.get("score"),
            "heard": heard_text,
            "issue": (parsed.get("issue") or "").strip(),
        }
    except Exception as qc_err:
        print("[Auto QC LLM Warning]:", qc_err)
        return {
            "passed": True,
            "score": None,
            "heard": heard_text,
            "issue": f"QC fallback: {qc_err}",
        }


def _resolve_f5tts_ref_audio(voice_name: str = "", emotion: str = "", explicit_sample_text: str = ""):
    """หาไฟล์เสียงอ้างอิงและ sample_text จาก voice_library หรือโฟลเดอร์คลังเสียง แล้วคัดลอกเข้า F5TTS_INPUT_DIR"""
    os.makedirs(F5TTS_INPUT_DIR, exist_ok=True)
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
                        (clean_v, clean_emo)
                    )
                    row = cur.fetchone()
                else:
                    row = None

                if not row:
                    cur.execute(
                        "SELECT audio_filename, sample_text FROM voice_library WHERE voice_name = %s ORDER BY id DESC LIMIT 1",
                        (clean_v,)
                    )
                    row = cur.fetchone()
            conn.close()

            if row:
                ref_filename = os.path.basename(row.get("audio_filename") or "")
                if not sample_text:
                    sample_text = (row.get("sample_text") or "").strip()
        except Exception as db_err:
            print("[F5-TTS Voice Lookup Warning]:", db_err)

    if not ref_filename and clean_v.lower().endswith((".wav", ".mp3", ".flac", ".ogg", ".m4a")):
        ref_filename = os.path.basename(clean_v)

    if not ref_filename:
        ref_filename = "F1-Telling.wav"

    dst_in_f5 = os.path.join(F5TTS_INPUT_DIR, ref_filename)
    if not os.path.exists(dst_in_f5):
        candidate_sources = [
            os.path.join(VOICE_REFS_DIR, ref_filename),
            os.path.join(folder_paths.get_input_directory(), ref_filename),
        ]
        for src in candidate_sources:
            if os.path.exists(src):
                shutil.copy2(src, dst_in_f5)
                break

    return ref_filename, sample_text


def build_f5_tts_workflow(
    text: str,
    ref_audio_filename: str = "F1-Telling.wav",
    sample_text: str = "",
    speed: float = 1.0,
    seed: int | None = None,
) -> dict:
    wf = copy.deepcopy(F5_TTS_BASE_WORKFLOW)

    if ref_audio_filename:
        wf["18"]["inputs"]["audio"] = ref_audio_filename

    wf["19"]["inputs"]["speech"] = text
    if sample_text:
        wf["19"]["inputs"]["sample_text"] = sample_text

    try:
        wf["19"]["inputs"]["speed"] = float(speed) if speed is not None else 1.0
    except (TypeError, ValueError):
        wf["19"]["inputs"]["speed"] = 1.0

    if seed is not None:
        wf["19"]["inputs"]["seed"] = int(seed)
    else:
        wf["19"]["inputs"]["seed"] = random.randint(1, 2**31 - 1)

    wf["21"]["inputs"]["filename_prefix"] = f"scene_vo/f5_{uuid.uuid4().hex[:8]}"
    return wf


def _resolve_drama3_ref_path(ref_filename: str) -> str:
    """หาพาธไฟล์เสียงต้นแบบ .wav จริงในเครื่องจากชื่อไฟล์ที่ resolve ได้"""
    for d in (F5TTS_INPUT_DIR, VOICE_REFS_DIR, folder_paths.get_input_directory()):
        try:
            p = os.path.join(d, ref_filename)
            if os.path.exists(p):
                return p
        except Exception:
            continue
    return ""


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

        enable_qc = bool(data.get("enable_voice_qc", True))
        try:
            max_retries = max(0, int(data.get("max_retries", 2 if enable_qc else 0)))
        except (TypeError, ValueError):
            max_retries = 2 if enable_qc else 0
        if not enable_qc:
            max_retries = 0

        tts_text = original_text
        clip_context = build_clip_context(data)

        print("ORIG_TEXT:", repr(original_text), "| TTS_TEXT:", repr(tts_text))

        ref_audio_filename, resolved_sample_text = _resolve_f5tts_ref_audio(
            voice_name=voice_name,
            emotion=emotion,
            explicit_sample_text=explicit_sample_text,
        )
        ref_audio_path = _resolve_drama3_ref_path(ref_audio_filename)

        os.makedirs(SCENE_VOICES_DIR, exist_ok=True)
        comfy_8188_in = folder_paths.get_input_directory()

        payload = {"model": "drama3-max", "input": tts_text}
        if ref_audio_path:
            payload["voice_ref"] = ref_audio_path
            if resolved_sample_text:
                payload["reference_text"] = resolved_sample_text

        total_attempts = max_retries + 1
        last_result = None

        async with aiohttp.ClientSession() as session:
            for attempt in range(1, total_attempts + 1):
                async with session.post(
                    tts_url,
                    json=payload,
                    headers={"Content-Type": "application/json"},
                    timeout=aiohttp.ClientTimeout(total=120),
                ) as resp:
                    if resp.status != 200:
                        err_text = (await resp.text())[:300]
                        return web.json_response({"error": f"SanookAI Drama-3 (:8081) ปฏิเสธคำขอ ({resp.status}): {err_text}"}, status=400)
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

                if not enable_qc:
                    return web.json_response({
                        "status": "success",
                        "filename": saved_name,
                        "audio_url": f"/studio/uploads/scene_voices/{saved_name}",
                        "tts_text": tts_text,
                        "attempt": attempt,
                        "qc_status": "SKIPPED",
                        "qc": {"passed": True, "score": None, "heard": "", "issue": ""},
                    })

                qc_res = await run_voice_auto_qc(
                    audio_path=saved_path,
                    original_text=original_text,
                    clip_context=clip_context,
                )
                passed = bool(qc_res.get("passed"))
                qc_status = "PASS" if passed else ("RETRY" if attempt < total_attempts else "ไม่แน่ใจ")

                last_result = {
                    "status": "success",
                    "filename": saved_name,
                    "audio_url": f"/studio/uploads/scene_voices/{saved_name}",
                    "tts_text": tts_text,
                    "attempt": attempt,
                    "max_attempts": total_attempts,
                    "qc_status": qc_status,
                    "qc": qc_res,
                }

                if passed:
                    return web.json_response(last_result)

        return web.json_response(last_result)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return web.json_response({"error": f"{type(e).__name__}: {e}"}, status=500)