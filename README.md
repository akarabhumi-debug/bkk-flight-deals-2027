# 🗓️ BKK Direct Flight Deals 2027 · ทริปไม่ต้องลางาน & หยุดยาว

Static Web Dashboard สำหรับวางแผนทริปวันหยุดยาวและดีลบินตรงจากกรุงเทพฯ (**BKK / DMK**) ไป **ญี่ปุ่น · เกาหลีใต้ · ไต้หวัน · จีน** ในปี 2027 พร้อมระบบอัปเดตข้อมูลอัตโนมัติวันละ 1 ครั้งด้วย **Gemini API (Google Search Grounding)** + **GitHub Actions**

## โครงสร้างโปรเจกต์

```
.
├── index.html                           # หน้า Static Web Dashboard
├── assets/
│   ├── app.js                           # โหลด data/deals.json + ฟิลเตอร์/ค้นหา
│   └── styles.css                       # สไตล์ Responsive
├── data/
│   ├── deals.json                       # ⭐ ข้อมูลดีลล่าสุด (อัปเดตอัตโนมัติทุกวัน)
│   └── thai_holidays_2027.json          # ปฏิทินวันหยุดราชการและวันหยุดธนาคารไทยปี 2027
├── scripts/
│   ├── requirements.txt
│   └── update_deals.py                  # สคริปต์เรียก Gemini API + Search Grounding + Validate Schema
├── .github/workflows/
│   └── daily-update.yml                 # Cron 07:00 น. (UTC+7) + Auto-commit & push
└── vercel.json
```

---

## ตั้งค่า `GEMINI_API_KEY` บน GitHub Secrets (เพื่อให้อัปเดตอัตโนมัติทุกวัน 07:00 น.)

1. สร้าง API Key จาก [Google AI Studio](https://aistudio.google.com/apikey)
2. ไปที่ GitHub Repository ของคุณ → **Settings** → **Secrets and variables** → **Actions**
3. กด **New repository secret**
   - **Name:** `GEMINI_API_KEY`
   - **Secret:** วาง Gemini API Key ของคุณ แล้วกด **Add secret**
4. ระบบจะรันอัตโนมัติทุกวันเวลา **07:00 น. เวลาไทย (`0 0 * * *` UTC)** และ Auto-commit ไฟล์ `data/deals.json` กลับเข้า Repo (เมื่อเชื่อมกับ Vercel แล้ว Vercel จะ redeploy ให้อัตโนมัติ)
5. หากต้องการสั่งอัปเดตทันทีด้วยมือ: ไปที่แท็บ **Actions** → เลือก **Daily Flight Deals Update (07:00 ICT)** → กด **Run workflow**

> 🛡️ **ระบบป้องกันหน้าเว็บพัง:** หาก Gemini API มีปัญหาหรือข้อมูลที่ได้ไม่ผ่านการตรวจ JSON Schema สคริปต์จะแจ้ง Error และ **ไม่เขียนทับ `data/deals.json` เดิม**

---

## วิธีรันทดสอบบนเครื่อง (Local)

### 1. ทดสอบเปิดหน้าเว็บ
```bash
npx serve .
# หรือ
python3 -m http.server 8080
```

### 2. ทดสอบสคริปต์อัปเดตข้อมูล (`scripts/update_deals.py`)
```bash
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r scripts/requirements.txt

# ทดสอบฟังก์ชันสร้างลิงก์ & Schema Validator แบบออฟไลน์ (ไม่ใช้ API Key)
python scripts/update_deals.py --self-test

# ตั้งค่า API Key
export GEMINI_API_KEY="YOUR_GEMINI_API_KEY"
# (Windows PowerShell: $env:GEMINI_API_KEY="YOUR_GEMINI_API_KEY")

# ทดสอบยิง Gemini API + ตรวจ Schema โดยยังไม่เขียนทับ data/deals.json
python scripts/update_deals.py --dry-run

# รันจริงและบันทึกทับ data/deals.json (แบบ Atomic)
python scripts/update_deals.py
```

---

## ดีพลอยขึ้น Vercel

1. Push โปรเจกต์ขึ้น GitHub
2. Import Repository บน Vercel (Framework Preset: **Other**, ไม่ต้องตั้ง Build Command)
3. ทุกครั้งที่ GitHub Actions อัปเดต `data/deals.json` แล้ว push กลับ Repo เว็บไซต์บน Vercel จะอัปเดตตามทันทีครับ
