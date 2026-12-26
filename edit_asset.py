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
            "location": "locations"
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