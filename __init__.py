from . import db_mysql
NODE_CLASS_MAPPINGS = {}
NODE_DISPLAY_NAME_MAPPINGS = {}
import os
import json
import time
import tempfile
import torch
import numpy as np
from PIL import Image
import cv2
from typing import List
from pydantic import BaseModel, Field
from google import genai
from google.genai import types

class SceneItem(BaseModel):
    scene_number: int = Field(description="ลำดับฉาก เริ่มจาก 1")
    duration_sec: int = Field(description="ความยาวฉาก (วินาที) แนะนำ 2-3 วินาที")
    characters_in_scene: List[str] = Field(description="รายชื่อตัวละครที่ปรากฏในฉากนี้ เช่น main_char หรือ sub_char_1")
    image_prompt: str = Field(description="Prompt ภาษาอังกฤษสำหรับสร้างภาพนิ่ง Storyboard ระบุท่าทาง ชุด สินค้า ฉากหลัง และมุมกล้องให้ชัดเจน")
    motion_prompt: str = Field(description="Prompt ภาษาอังกฤษสำหรับสั่งการเคลื่อนไหวในวิดีโอ")
    voiceover_th: str = Field(description="บทพูดพากย์เสียงภาษาไทยสำหรับฉากนี้")
    needs_rerender: bool = Field(default=True, description="ระบุ True หากเป็นฉากใหม่หรือฉากที่ต้องแก้ใหม่")

class VideoBlueprint(BaseModel):
    project_title: str = Field(description="ชื่อโปรเจกต์")
    characters_summary: str = Field(description="สรุปบุคลิกและชุดของตัวละครที่ใช้ในเรื่องให้ต่อเนื่องกันทุกฉาก")
    product_visual_details: str = Field(description="รายละเอียดรูปร่าง สี แพ็กเกจ และจุดเด่นของสินค้า")
    scenes: List[SceneItem]

class GeminiDirectorNode:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "api_key": ("STRING", {"default": "ใส่_GEMINI_API_KEY_ที่นี่", "multiline": False}),
                "model_name": (["gemini-3.5-flash-lite", "gemini-3.5-pro"], {"default": "gemini-3.5-flash-lite"}),
                "mode": (["สร้างบทใหม่ (New Script)", "แก้ไขตามคอมเมนต์ (Revise from Feedback)"],),
                "product_or_idea": ("STRING", {
                    "multiline": True,
                    "default": "โฆษณาลิปสติกติดทนสำหรับสาวออฟฟิศ สไตล์หนังแอ็กชันยุค 70s"
                }),
            },
            "optional": {
                "main_character": ("IMAGE",),
                "sub_character_1": ("IMAGE",),
                "sub_character_2": ("IMAGE",),
                "product_img_1": ("IMAGE",),
                "product_img_2": ("IMAGE",),
                "product_img_3": ("IMAGE",),
                "product_img_4": ("IMAGE",),
                "reference_video": ("VIDEO",),
                "previous_blueprint_json": ("STRING", {"forceInput": True}),
                "feedback_comment": ("STRING", {
                    "multiline": True,
                    "default": ""
                }),
            }
        }

    RETURN_TYPES = ("STRING", "STRING", "IMAGE", "IMAGE", "IMAGE", "IMAGE")
    RETURN_NAMES = (
        "blueprint_json",
        "readable_script",
        "main_char_out",
        "sub_char_1_out",
        "sub_char_2_out",
        "product_batch_out"
    )
    FUNCTION = "generate_script"
    CATEGORY = "AI_Director_Studio"

    def _tensor_to_temp_png(self, image_tensor, prefix):
        img_np = np.clip(255.0 * image_tensor[0].cpu().numpy(), 0, 255).astype(np.uint8)
        pil_img = Image.fromarray(img_np)
        temp_fd, temp_path = tempfile.mkstemp(prefix=prefix, suffix=".png")
        os.close(temp_fd)
        pil_img.save(temp_path)
        return temp_path

    def _video_to_temp_mp4(self, video_input, prefix):
        temp_fd, temp_path = tempfile.mkstemp(prefix=prefix, suffix=".mp4")
        os.close(temp_fd)
        if hasattr(video_input, "save_to"):
            video_input.save_to(temp_path)
            return temp_path
        elif isinstance(video_input, torch.Tensor):
            frames = np.clip(255.0 * video_input.cpu().numpy(), 0, 255).astype(np.uint8)
            h, w = frames.shape[1], frames.shape[2]
            fourcc = cv2.VideoWriter_fourcc(*'mp4v')
            out = cv2.VideoWriter(temp_path, fourcc, 16.0, (w, h))
            for frame in frames:
                out.write(cv2.cvtColor(frame, cv2.COLOR_RGB2BGR))
            out.release()
            return temp_path
        else:
            raise ValueError("รูปแบบข้อมูลวิดีโอไม่รองรับ กรุณาต่อจากโหนด Load Video มาตรฐานของ ComfyUI ครับ")

    def _upload_to_gemini(self, client, file_path):
        uploaded = client.files.upload(file=file_path)
        while uploaded.state.name == "PROCESSING":
            time.sleep(2)
            uploaded = client.files.get(name=uploaded.name)
        return uploaded

    def _attach_image_if_present(self, client, img_tensor, label, prefix, contents, uploaded_files, temp_paths):
        if img_tensor is not None:
            tmp_path = self._tensor_to_temp_png(img_tensor, prefix)
            temp_paths.append(tmp_path)
            up_file = self._upload_to_gemini(client, tmp_path)
            uploaded_files.append(up_file)
            contents.append(label)
            contents.append(up_file)
            return True
        return False

    def generate_script(self, api_key, model_name, mode, product_or_idea,
                        main_character=None, sub_character_1=None, sub_character_2=None,
                        product_img_1=None, product_img_2=None, product_img_3=None, product_img_4=None,
                        reference_video=None, previous_blueprint_json="", feedback_comment=""):
        if not api_key or "ใส่_GEMINI" in api_key:
            raise ValueError("กรุณาใส่ Gemini API Key ก่อนรันโหนดครับ")

        client = genai.Client(api_key=api_key)
        contents = []
        uploaded_files = []
        temp_paths = []
        empty_img = torch.zeros((1, 64, 64, 3), dtype=torch.float32)

        try:
            active_chars = []
            if self._attach_image_if_present(client, main_character, "รูปภาพตัวละครหลัก (main_char):", "main_char_", contents, uploaded_files, temp_paths):
                active_chars.append("main_char")
            if self._attach_image_if_present(client, sub_character_1, "รูปภาพตัวละครรองที่ 1 (sub_char_1):", "sub1_char_", contents, uploaded_files, temp_paths):
                active_chars.append("sub_char_1")
            if self._attach_image_if_present(client, sub_character_2, "รูปภาพตัวละครรองที่ 2 (sub_char_2):", "sub2_char_", contents, uploaded_files, temp_paths):
                active_chars.append("sub_char_2")

            prod_inputs = [
                (product_img_1, "รูปภาพสินค้า มุมที่ 1:", "prod1_"),
                (product_img_2, "รูปภาพสินค้า มุมที่ 2:", "prod2_"),
                (product_img_3, "รูปภาพสินค้า มุมที่ 3:", "prod3_"),
                (product_img_4, "รูปภาพสินค้า มุมที่ 4:", "prod4_"),
            ]
            has_product_img = False
            for img_t, lbl, pfx in prod_inputs:
                if self._attach_image_if_present(client, img_t, lbl, pfx, contents, uploaded_files, temp_paths):
                    has_product_img = True

            if reference_video is not None:
                tmp_vid = self._video_to_temp_mp4(reference_video, "vid_ref_")
                temp_paths.append(tmp_vid)
                up_vid = self._upload_to_gemini(client, tmp_vid)
                uploaded_files.append(up_vid)
                contents.append("วิดีโอตัวอย่างสำหรับอ้างอิงสไตล์ มุมกล้อง และจังหวะการเล่าเรื่อง:")
                contents.append(up_vid)

            char_rule = (
                f"ใช้เฉพาะตัวละครที่แนบรูปมาให้คือ {active_chars} เป็นตัวเดินเรื่องหลัก ห้ามสร้างตัวละครอื่นเพิ่มโดยไม่จำเป็น"
                if active_chars else
                "ไม่ได้แนบรูปตัวละครมา ให้คุณออกแบบตัวละครที่เหมาะสมกับสินค้าและระบุชื่อเรียกเป็น main_char"
            )
            prod_rule = (
                "อ้างอิงรูปร่าง สี และลักษณะของสินค้าจากภาพที่แนบมาให้ตรงเป๊ะทุกฉาก"
                if has_product_img else
                "ไม่ได้แนบรูปสินค้ามา ให้จินตนาการรูปลักษณ์สินค้าให้สวยงามและสอดคล้องกับโจทย์"
            )

            if mode == "สร้างบทใหม่ (New Script)":
                system_instruction = (
                    "คุณคือผู้กำกับภาพยนตร์และครีเอทีฟโฆษณา หน้าที่ของคุณคือคิดบทโฆษณาและแตก Storyboard "
                    f"1. ด้านตัวละคร: {char_rule} และกำหนดชุดให้ต่อเนื่องกันทุกฉาก "
                    f"2. ด้านสินค้า: {prod_rule} "
                    "3. หากมีวิดีโอตัวอย่างแนบมา ให้ถอดแบบมุมกล้อง แสง และจังหวะการตัดต่อมาใช้ "
                    "แยกคำสั่งเป็น image_prompt (สำหรับเจนภาพนิ่ง Storyboard) และ motion_prompt (สำหรับสั่งภาพเคลื่อนไหว)"
                )
                prompt = f"โจทย์และข้อมูลเพิ่มเติม: {product_or_idea}"
            else:
                system_instruction = (
                    "คุณคือผู้กำกับที่กำลังแก้ไขบทตามคอมเมนต์ ให้นำข้อมูล JSON เดิมมาปรับปรุงเฉพาะฉากที่ตรงกับคอมเมนต์ "
                    "ฉากไหนที่ถูกแก้ไขให้ตั้งค่า needs_rerender เป็น true ส่วนฉากเดิมที่ไม่ได้ถูกแก้ให้คงข้อมูลเดิมไว้และตั้งค่า needs_rerender เป็น false"
                )
                prompt = f"ข้อมูลบทเดิม (JSON):\n{previous_blueprint_json}\n\nคอมเมนต์แก้ไข:\n{feedback_comment}"

            contents.append(prompt)

            print(f"[AI Director] กำลังส่งข้อมูลให้ {model_name} วิเคราะห์และคิดบท...")
            response = client.models.generate_content(
                model=model_name,
                contents=contents,
                config=types.GenerateContentConfig(
                    system_instruction=system_instruction,
                    response_mime_type="application/json",
                    response_schema=VideoBlueprint,
                    temperature=0.7,
                ),
            )
        finally:
            for p in temp_paths:
                if os.path.exists(p):
                    os.remove(p)
            for f in uploaded_files:
                try:
                    client.files.delete(name=f.name)
                except Exception:
                    pass

        blueprint_str = response.text
        data = json.loads(blueprint_str)
        title_txt = data.get("project_title", "")
        char_txt = data.get("characters_summary", "")
        prod_txt = data.get("product_visual_details", "")
        readable_lines = [
            f"=== โปรเจกต์: {title_txt} ===",
            f"ข้อมูลตัวละคร: {char_txt}",
            f"รายละเอียดสินค้า: {prod_txt}\n"
        ]
        for s in data.get("scenes", list()):
            status = "[ต้องเรนเดอร์]" if s.get("needs_rerender") else "[ใช้ของเดิม]"
            chars = ", ".join(s.get("characters_in_scene", list()))
            s_num = s.get("scene_number", 0)
            s_dur = s.get("duration_sec", 0)
            s_img = s.get("image_prompt", "")
            s_mot = s.get("motion_prompt", "")
            s_voi = s.get("voiceover_th", "")
            readable_lines.append(
                f"ฉากที่ {s_num} ({s_dur} วิ) {status} | ตัวละคร: [{chars}]\n"
                f"  - ภาพนิ่ง (Storyboard): {s_img}\n"
                f"  - การเคลื่อนไหว (Video): {s_mot}\n"
                f"  - เสียงพากย์: {s_voi}\n"
            )

        valid_prods = [p for p in (product_img_1, product_img_2, product_img_3, product_img_4) if p is not None]
        if valid_prods:
            first_prod = valid_prods[0]
            base_h = first_prod.shape[1]
            base_w = first_prod.shape[2]
            resized_prods = []
            for p in valid_prods:
                if p.shape[1] != base_h or p.shape[2] != base_w:
                    p_perm = p.permute(0, 3, 1, 2)
                    p_res = torch.nn.functional.interpolate(p_perm, size=(base_h, base_w), mode="bilinear")
                    resized_prods.append(p_res.permute(0, 2, 3, 1))
                else:
                    resized_prods.append(p)
            prod_batch_out = torch.cat(resized_prods, dim=0)
        else:
            prod_batch_out = empty_img

        main_out = main_character if main_character is not None else empty_img
        sub1_out = sub_character_1 if sub_character_1 is not None else empty_img
        sub2_out = sub_character_2 if sub_character_2 is not None else empty_img

        return (blueprint_str, "\n".join(readable_lines), main_out, sub1_out, sub2_out, prod_batch_out)

NODE_CLASS_MAPPINGS = {
    "GeminiDirectorNode": GeminiDirectorNode
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "GeminiDirectorNode": "🎬 AI Director (Gemini Script & Feedback)"
}

