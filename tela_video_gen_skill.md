# Tela Video Gen Skill

## โครงสร้างพรอมต์ 4 บล็อกมาตรฐานของ Tela CLI (English only, 100%)

1. `[Ref Mapping]`
2. `[integrated_multimodal_description]`
3. `[overall_soundscape]`
4. `[non_diegetic_music]`

## กฎ `--dwd-adapter` และ `--cfg 1.0`

- ห้ามใช้คำปฏิเสธที่มีคำต้องห้าม (เช่น `without speaking`, `no talking`, `with no synthesized speech`) ใน Positive Prompt
- เหตุผล: ที่ CFG 1.0 โมเดลจะดึงคำนามต้องห้ามออกมาสร้างจริงในวิดีโอ

## กฎการสลับโหมดเสียงพูด

### รูปแบบมาตรฐานของบล็อก `[Ref Mapping]` (ต้องตรงตัวอักษรเป๊ะทุกโหมด)

- โหมด `character`:
  ```
  - Image Ref 1: Scene keyframe in <Picture 1>.
  - Audio Ref 1: Lip-sync timing reference track.
  ```
- โหมด `narrator`:
  ```
  - Image Ref 1: Scene keyframe in <Picture 1>.
  - Audio Ref 1: Off-screen narrator voiceover timing reference (zero on-screen lip-sync).
  ```
- โหมด `none`:
  ```
  - Image Ref 1: Scene keyframe in <Picture 1>.
  ```

### กฎการรักษาเนื้อหา `[integrated_multimodal_description]`

- ต้องคงรายละเอียดทางภาพทั้งหมดไว้ครบถ้วน เช่น มุมกล้อง แสงเงา สีหน้า และท่าทางทางกายภาพ
  (ตัวอย่างที่ต้องเก็บไว้เสมอ: `focused and tense as they tighten their grip on the steering wheel`)
- ให้ตัดเฉพาะคำหรือประโยคที่ขัดแย้งกับโหมดเสียงพูดนั้น ๆ ออกเท่านั้น
  (เช่น โหมด `narrator`/`none` ให้ตัดคำ `speak`, `talk`, `dialogue`, `lip-sync`, `mouth`, `lips`, `voice`, `speech`
   แต่ห้ามลบแอ็กชันทางกายภาพหรือสีหน้าที่อยู่ต่อท้ายประโยคด้วย)

### โหมด `character` (Lip-sync)
ต้องลบคำขัดขวางการพูดออกให้หมด:
- `narrator`
- `voiceover`
- `off-screen`
- `closed mouth`
- `mouth closed`
- `shut mouth`
- `silent`
- `zero lip movement`
- `without speaking`

### โหมด `narrator` / `none`
ต้องลบคำเกี่ยวกับการพูดและริมฝีปากออกให้หมด:
- `speak`
- `talk`
- `dialogue`
- `lip-sync`
- `mouth`
- `lips`
- `voice`
- `speech`

## กฎระบบ Qwen3 0.6B Prompt Helper & Auditor

### Qwen3 Semantic Prompt Auditor (กฎเหล็ก 3 ข้อ)

1. **Every Sentence Scan:** ต้องตรวจทุกประโยคตั้งแต่ต้นจนจบ และดึงประโยคที่ขัดแย้งออกมา **ทั้งหมด** (ห้ามหยุดแค่ประโยคแรกที่เจอ)
2. **Strict Verbatim Copy:** ต้องคัดลอกประโยคที่ขัดแย้งออกมาแบบตรงตัวอักษรเป๊ะ (verbatim, word-for-word) จากข้อความต้นฉบับ ห้ามเรียบเรียงใหม่หรือสรุปความ
3. **Explicit Mode Keywords:**
   - `character`: `narrator`, `voiceover`, `off-screen`, `closed mouth`, `mouth closed`, `shut mouth`, `zero lip movement`, `zero speech`, `without speaking`, `silent`
   - `narrator`: `speaks`, `speaking`, `talking`, `lip-sync`, `lipsync`, `moving lips`, `open mouth`, `dialogue`
   - `none`: `speak`, `talk`, `lip-sync`, `mouth`, `lips`, `voice`, `vocal`, `speech`, `dialogue`, `narration`, `Audio Ref 1`

### ข้อมูลเทคนิค

- พอร์ต: `8085`
- Binary: `D:\llama\llama-server.exe`
- Model: `C:\Qwen3\Qwen3-0.6B-Q8_0.gguf`
- เปิดโปรเซสค้างไว้ใน `QWEN06B_PROC` ตอนสลับโหมดและรัน `/director_api/audit_video_prompt`
- `/director_api/audit_video_prompt` คืนค่า JSON: `{"has_conflict": bool, "conflicting_sentences": list, "reason": str}`
- สั่งปิดโปรเซสคืน VRAM ทันทีเมื่อกดยืนยันเจนวิดีโอหรือปิด Modal

## กฎเรนเดอร์เสียง Effect รอบที่ 2 (`generate_sfx == True`)

- ขนาด: `256x256`
- Steps: `2 steps`
- `--cfg 1.0`
- LoRA: `0.7`
- ไม่ส่ง `--first-frame` / `--ref` / `--audio`
- ตัดคำเกี่ยวกับคนออกทั้งหมด
- มิกซ์กับเสียงพากย์ต้นฉบับด้วย FFmpeg (`normalize=0`)