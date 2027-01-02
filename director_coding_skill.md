# Director Coding Skill

## พิกัดไฟล์หลัก (File Locations)

### Backend
- `H:\ComfyUI_windows_portable_nvidia\ComfyUI_windows_portable\ComfyUI\custom_nodes\ComfyUI_AI_Director\db_mysql.py`
  - `api_rewrite_video_prompt_no_speech`
  - `api_audit_video_prompt`
  - `api_generate_scene_video_tela`
  - `api_tela_job_status`
  - `api_live_preview_sync`
  - `api_preview_qr`

### Frontend
- `D:\xampp\htdocs\Ad\js\page_04.js`
  - `selectVideoGenVoiceMode` (~line 5728)
  - `runQwenPromptAudit`
  - `mergeSceneVoiceoverSegments` (~line 4860)
  - `saveCurrentProject` (~line 3539)

### Mobile Monitor
- `D:\xampp\htdocs\Ad\preview.html`

## กฎเหล็กการทำงานของ Agent (Hard Rules)

1. **ห้ามใช้ `run_command` หรือ `findstr`** ค้นหาอีโมจิหรือภาษาไทยบน Windows (ปัญหา encoding ของ console)
2. **ห้ามใช้ `read_file` อ่านทั้งไฟล์ขนาดใหญ่** (`db_mysql.py` หรือ `page_04.js`) ต้องเปิดอ่าน `function_map.md` ก่อน แล้วระบุ `start_line` / `end_line` ไม่เกิน 150 บรรทัดต่อครั้ง
3. **ห้ามเขียนทับพรอมต์ต้นฉบับด้านนอก** (`scObj.video_prompt` / `sc_vid_prompt_*`) เมื่อผู้ใช้สลับโหมดเสียงพูดในหน้า Modal