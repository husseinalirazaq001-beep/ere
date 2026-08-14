# سينما بلس — منصة Streaming عربية

منصة مشاهدة عربية RTL مبنية بـ **Python + Flask + HTML/CSS/JavaScript**، مع تخزين JSON مجزأ، لوحة إدارة مستقلة، دمج فعلي لـ FTP/SFTP، جلسات تشغيل موقعة، كاش ذكي، وفلسفة **Direct Play First**.

> المنصة مخصصة للمحتوى الذي تملك حق تخزينه وبثه فقط. لا تتضمن Torrent أو Magnet ولا تكشف مصدر الملف للمشاهد.

## ما تم تنفيذه

- واجهة عامة Cinematic RTL متجاوبة للهاتف، سطح المكتب، والـ Smart TV Browser.
- أفلام، مسلسلات، مواسم فعلية، حلقات، بحث، مفضلة، سجل، ومتابعة المشاهدة.
- مشغل مخصص: Seek، ±10 ثوانٍ، سرعة، صوت، ترجمة SRT/VTT، Fullscreen، حلقات، Skip Intro/Recap، واستكمال المشاهدة.
- Authentication بـ Scrypt، أدوار إدارية، CSRF، Rate Limits، وانتهاء الجلسات.
- Playback Session عشوائية، موقعة، قصيرة العمر، قابلة للإلغاء، واختيارية الربط بـ IP.
- Byte Range Streaming دون إرسال المسار الحقيقي أو Storage URL.
- Source Analyzer فعلي للملفات المحلية وFTP/SFTP، مع كشف `S01E01` و`1x01` و`Season/Episode`، فحص FFprobe، بصمة للتكرار، Review وManual Mapping.
- Storage Manager فعلي لـ FTP/SFTP: IP أو Domain، Port، User، Password مشفر، Remote Path، اختبار Login/Path/Read/Write/Latency/Space، أولوية وغرض.
- ترتيب Storage وفشل تلقائي، مع تنزيل المصادر البعيدة إلى Remote Cache المحلي قبل التشغيل.
- Smart Hybrid Cache بفئات Active / Instant / Compatibility / Remote / Temporary، حصص، LRU/LFU مبسط، Pin، تنظيف، Hits/Misses.
- Instant Start job لأول دقائق المحتوى، مع حد زمني وحجم أقصى.
- Media pipeline: Direct Play → Remux → Audio Transcode → Video Transcode.
- HLS On-Demand يبدأ بعد أول Segment، Queue مشتركة، حد CPU، حد تزامن، وأوضاع Performance/Balanced/Safe.
- Compatibility Cache مشترك حسب بصمة الملف والـProfile، وليس نسخة لكل مستخدم.
- TMDB Metadata مع منع إنشاء مواسم أو حلقات من TMDB.
- Background Jobs، مراقبة CPU/RAM/Disk/I/O/Network، سجلات JSONL، Backup/Restore ثم Library Scan.
- Security headers، منع الوصول المباشر إلى `data/` و`storage/` لأنهما خارج `static/`، وتشفير كلمات مرور Storage بـ Fernet.

## البنية المختصرة

```text
app.py                  # الخدمات وAPI والـworkers في ملف منظم واحد
config.py               # الإعدادات والمسارات والأدوار
requirements.txt
templates/
  public/index.html
  public/watch.html
  admin/index.html
static/
  css/{public,player,admin}.css
  js/{app,player,admin}.js
data/                   # JSON مجزأ حسب النطاق، وليس JSON عملاقاً
storage/                # media/cache/transcodes خارج Public Web Root
docs/                   # Architecture + JSON Schema
tests/
```

تفاصيل القرار المعماري في [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)، ومخططات البيانات في [docs/json-schemas.json](docs/json-schemas.json).

## تشغيل محلي

يتطلب Python 3.11+، ويفضل تثبيت `ffmpeg` و`ffprobe` من مدير حزم النظام.

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
export STREAM_ADMIN_PASSWORD='غيّر-هذه-الكلمة-إلى-كلمة-قوية'
python app.py
```

ثم افتح:

- المنصة: `http://localhost:8000/`
- الإدارة: `http://localhost:8000/admin`

إذا لم تضبط `STREAM_ADMIN_PASSWORD`، ينشئ التشغيل الأول حساب `admin` بكلمة `Admin@12345` للتطوير فقط. غيّرها فوراً من لوحة المستخدمين. في الإنتاج استخدم متغير البيئة قبل التشغيل الأول.

## تشغيل Production

```bash
export STREAM_SECRET_KEY='قيمة-عشوائية-طويلة-جداً'
export STREAM_ADMIN_PASSWORD='كلمة-قوية-وفريدة'
export STREAM_COOKIE_SECURE=1
export STREAM_DATA_DIR=/srv/stream/data
export STREAM_MEDIA_DIR=/srv/stream/media
export STREAM_CACHE_DIR=/srv/stream/cache
export STREAM_TRANSCODE_DIR=/srv/stream/transcodes
gunicorn --workers 2 --threads 4 --timeout 120 --bind 0.0.0.0:8000 app:app
```

ضع Nginx أو Caddy أمام Gunicorn، فعّل HTTPS، واسمح بتمرير Range headers. لا تجعل مجلدات data/media/cache قابلة للخدمة المباشرة من الـreverse proxy. مجلد البيانات يحتاج كتابة من مستخدم الخدمة، ومفاتيح `data/settings/*.key` يجب أن تكون في النسخ الآمنة الخاصة بالخادم وليست في Git.

> الـBackground Jobs داخل العملية مناسبة لـVPS واحد. عند التوسع الأفقي يجب تشغيل Web instance واحدة مسؤولة عن Jobs، أو استبدال `JobManager` بوسيط Queue خارجي مع إبقاء JSON كمصدر بيانات. قفل JSON الحالي داخل العملية؛ لا تشغّل عدة عمال كتابة على نفس مجلد NFS دون Distributed Lock.

## إضافة محتوى حقيقي

1. ضع ملفاتك المرخصة داخل `storage/media` أو أضف Storage FTP/SFTP.
2. من **المصادر والتحليل** أضف Local Source أو Remote Source.
3. اضغط **تحليل**؛ يكتشف النظام الفيديو والحلقات وMediaInfo والتكرارات.
4. أنشئ الفيلم/المسلسل/الحلقات، ثم استخدم **الربط اليدوي** لكل File ID.
5. اربط TMDB للحصول على Metadata عند الحاجة.
6. انشر الربط. من هذه اللحظة يعتمد التشغيل على IDs الداخلية، لا اسم الملف.

المسلسل يعرض المواسم التي لها حلقات منشورة في `data/episodes/` فقط. لا يستخدم قائمة مواسم TMDB لإنشاء مواسم مفقودة.

## FTP / SFTP

من **مساحات التخزين → إضافة Storage** أدخل Name، Protocol، IP/Domain، Port، Username، Password، Remote Path، Priority، Purpose. زر الاختبار ينفذ اتصالاً حقيقياً ويتحقق من:

- الاتصال والمصادقة.
- وجود Remote Path.
- القراءة والكتابة (بملف مؤقت صفر بايت ثم حذفه).
- `statvfs` والمساحة عند دعم SFTP؛ قد لا يقدم FTP السعة.
- زمن الاستجابة.

كلمة المرور لا ترجع إلى Browser بعد الحفظ وتخزن مشفرة. يمكن الحفظ بعد فشل الاختبار فقط عند تحديد خيار الحفظ الصريح. عند التشغيل يفحص النظام Mapping حسب الأولوية، ويستخدم Remote Cache محلياً للمصدر الخارجي.

## TMDB وSkip Intro

أضف TMDB API Key من Settings أو `TMDB_API_KEY`. TMDB مصدر Metadata فقط. Skip Intro/Recap يخزن أوقاتاً صريحة لكل Episode ID؛ لا يوجد تحليل Frame-by-Frame.

## الاختبارات

```bash
pytest -q
```

اختبار التخزين الخارجي الحقيقي يحتاج خادم FTP/SFTP مخصصاً في بيئة integration؛ الاختبارات الافتراضية لا تحاول الاتصال بالإنترنت.
