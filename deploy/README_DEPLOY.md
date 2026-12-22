# نشر `thanaweya-telegram-bot` على Oracle Cloud Free Tier (Ubuntu 24.04)

## 0) قبل أي حاجة: أوقف النسخة المحلية على ويندوز
Long Polling لا يدعم نسختين في نفس الوقت. تأكد إن مفيش `bot.py` شغال:

```powershell
Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*bot.py*' } | Select-Object ProcessId, CommandLine
# لو فيه عملية، أوقفها بالـ PID:
Stop-Process -Id <PID> -Force
```

## 1) تجهيز Oracle Cloud VM
1. https://www.oracle.com/cloud/free/ → Create VM Instance:
   - Image: **Ubuntu 24.04 LTS**
   - Shape: **VM.Standard.E2.1.Micro** (1 OCPU / 1 GB) أو **VM.Standard.A1.Flex** (Ampere، مجاني حتى 4 OCPU / 24 GB)
   - أضف مفتاح SSH عام (`.ssh/id_rsa.pub`)، ولا تحتاج فتح أي منفذ للبوت (تيليجرام يعمل بـ outbound HTTPS 443 فقط؛ منفذ 22 للإدارة من IPك فقط).
2. احصل على `PUBLIC_IP` من لوحة Oracle، ثم:
```bash
ssh ubuntu@<PUBLIC_IP>
```

## 2) تهيئة النظام (على السيرفر)
```bash
sudo apt update -y && sudo DEBIAN_FRONTEND=noninteractive apt upgrade -y
sudo timedatectl set-timezone Africa/Cairo
sudo DEBIAN_FRONTEND=noninteractive apt install -y python3.12 python3.12-venv python3.12-dev \
    python3-pip build-essential libxml2-dev libxslt1-dev zlib1g-dev curl ca-certificates
timedatectl show -p Timezone --value   # Africa/Cairo
```
> لو Ubuntu 22.04 و`python3.12` غير متاح: أضف `sudo add-apt-repository -y ppa:deadsnakes/ppa && sudo apt update` ثم أعد تثبيت `python3.12`.

## 3) نقل الملفات (من ويندوز)
**الطريقة A — عبر Git + SCP للبيانات (موصى بها):**
```powershell
# على ويندوز داخل مجلد المشروع (بعد تحديث .gitignore)
git init
git add .gitignore .env.example bot.py sources.json requirements.txt deploy/
git commit -m "Deploy Thanaweya bot to Oracle Ubuntu"
git remote add origin <YOUR_REPO_URL>
git push -u origin main
```
```bash
# على السيرفر
sudo mkdir -p /opt/thanaweya-bot && sudo chown -R ubuntu:ubuntu /opt/thanaweya-bot
git clone <YOUR_REPO_URL> /opt/thanaweya-bot
```
**الطريقة B — SCP مباشر (بدون GitHub):**
```powershell
.\deploy\transfer_state.ps1 -Server ubuntu@<PUBLIC_IP>
```
ثم انسخ ملفات الحالة يدوياً لو لم يقم السكربت بذلك:
```powershell
scp data\seen.json data\latest.json data\hashes.json data\source_stats.json data\state.json data\storage_index.json ubuntu@<PUBLIC_IP>:/opt/thanaweya-bot/data/
```
> `.env` وملفات `data/` **لا تُرفع إلى GitHub** (انظر `.gitignore`). تُنقل عبر `scp` فقط.

## 4) البيئة والأمان + `systemd` (على السيرفر)
```bash
cd /opt/thanaweya-bot
sudo mkdir -p data/downloads
sudo chown -R ubuntu:ubuntu /opt/thanaweya-bot

python3.12 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt
.venv/bin/python -c "import requests, feedparser, bs4, lxml; print('imports OK')"

# .env بصلاحيات 600 (BOT_TOKEN يُطلب بدون ظهور على الشاشة، لا يُكتب في سجل الأوامر)
bash deploy/setup_oracle_ubuntu.sh
```
أو لإنشاء `.env` يدوياً:
```bash
umask 077
cat > /opt/thanaweya-bot/.env <<'EOF'
BOT_TOKEN=YOUR_BOT_TOKEN
CHAT_ID=9262295366
STORAGE_CHAT_ID=-1005616696724
STORAGE_MIRROR=true
POLL_SECONDS=300
REQUEST_DELAY=2
USER_AGENT=ThanaweyaBot/1.0
EOF
chmod 600 /opt/thanaweya-bot/.env

sudo cp deploy/thanaweya-bot.service /etc/systemd/system/
sudo cp deploy/thanaweya-bot-cleanup.service /etc/systemd/system/
sudo cp deploy/thanaweya-bot-cleanup.timer /etc/systemd/system/
sudo cp deploy/logrotate-thanaweya /etc/logrotate.d/thanaweya-bot
sudo systemctl daemon-reload
sudo systemctl enable --now thanaweya-bot.service
sudo systemctl enable --now thanaweya-bot-cleanup.timer
```

> **ملاحظة على الـ 1 GB RAM:** أضف Swap خفيف عشان `lxml` + التحميل متعدد المسارات ما يوقفش الخدمة:
```bash
sudo fallocate -l 1G /swapfile && sudo chmod 600 /swapfile
sudo mkswap /swapfile && sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
```

## 5) التحقق بعد التشغيل
```bash
sudo systemctl status thanaweya-bot.service --no-pager
journalctl -u thanaweya-bot -f -n 50
tail -f /opt/thanaweya-bot/data/bot.log

# تأكيد deleteMyCommands وصلاحية القناة
grep -E "deleteMyCommands|STORAGE_CHECK|STORAGE_SAVED|STORAGE_NOTICE|FILE_FROM_STORAGE" /opt/thanaweya-bot/data/bot.log | tail -20

# فحص عدم وجود أخطاء 400/403/429
grep -E "kind=(CHAT_NOT_FOUND|NEED_ADMIN_RIGHTS|BAD_REQUEST_400|FORBIDDEN_403)|429" /opt/thanaweya-bot/data/bot.log || echo "NO CHANNEL/API ERRORS"

# فحص صلاحية القناة مباشرة (بدون كشف التوكن)
set -a; source /opt/thanaweya-bot/.env; set +a
curl -s "https://api.telegram.org/bot${BOT_TOKEN}/getChat?chat_id=${STORAGE_CHAT_ID}"

# فحص مهمة تنظيف الكاش
sudo systemctl list-timers thanaweya-bot-cleanup.timer --no-pager
```

## 6) قائمة تحقق سريعة (Checklist)
- [ ] النسخة القديمة على ويندوز متوقفة (مفيش Long Polling مزدوج).
- [ ] `timedatectl` = `Africa/Cairo`.
- [ ] `/opt/thanaweya-bot/.venv` فيه `requests`, `feedparser`, `beautifulsoup4`, `lxml`.
- [ ] `.env` موجود بصلاحيات `600` و`CHAT_ID=9262295366` و`STORAGE_CHAT_ID=-1005616696724` و`STORAGE_MIRROR=true`.
- [ ] `.gitignore` يمنع رفع `.env` و`data/*.json` و`data/bot.log` إلى GitHub.
- [ ] ملفات الحالة (`seen/latest/hashes/source_stats/state/storage_index`) انتُقلت إلى `data/` بدون مسح.
- [ ] `systemctl is-active thanaweya-bot` = `active` و`is-enabled` = `enabled`.
- [ ] في اللوج: `deleteMyCommands` ✅ و`STORAGE_CHECK OK` ✅ و`Welcome message with MAIN_KEYBOARD sent` ✅.
- [ ] زر `☁️ قناة التخزين` يعرض القناة وعدد العناصر في `data/storage_index.json`.
- [ ] `🔍 فحص الآن` يرفع للقناة ويسجّل `STORAGE_SAVED`، و`📄 آخر الملفات` يسجّل `FILE_FROM_STORAGE` (مش `FILE_LOCAL_FALLBACK`).
- [ ] `data/downloads/` فاضي / بيتنظّف تلقائياً، ومفيش أخطاء `403/400/429` في `data/bot.log`.
- [ ] `systemctl restart thanaweya-bot` يرجّع الخدمة خلال ~10 ثوانٍ (`Restart=always`, `RestartSec=10`).

## 7) أوامر صيانة مفيدة
```bash
sudo systemctl restart thanaweya-bot
sudo systemctl stop thanaweya-bot
sudo journalctl -u thanaweya-bot --since "today" --no-pager
sudo logrotate -f /etc/logrotate.d/thanaweya-bot
```
