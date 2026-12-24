@PromptServer.instance.routes.post("/director_api/generate_director_script")
async def api_generate_director_script(request):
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
        '"{\n"'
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
        '"}\n\n"'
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
