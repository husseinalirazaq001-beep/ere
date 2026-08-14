# Architecture

## مبادئ

1. **قليل الملفات، واضح الحدود:** توجد الخدمات في `app.py` لكن كل نطاق مفصول إلى Class/Service: `JSONStore` و`JobManager` وStorage و`CacheManager` وMedia Pipeline وAuth.
2. **JSON مجزأ:** كل كيان له ملف مستقل، والكتابة Atomic (`temp + fsync + os.replace`) مع قفل داخل العملية. لا يوجد ملف مشروع عملاق.
3. **المسار الحقيقي Backend-only:** الـBrowser يستلم Playback Token وEndpoint موقّعاً فقط.
4. **Direct Play First:** القرار يعتمد على FFprobe وCapabilities المرسلة من المشغل. لا يبدأ Video Transcode إلا عند عدم توافق Codec.
5. **الأعمال الثقيلة خارج Web Request:** التحليل، النقل البعيد، الفحص، التنظيف والتحويل تنفذها Jobs وتكتب Progress.

## تدفق التشغيل

```text
POST /api/player/start
  → تحقق user/concurrent limit
  → resolve File Mapping حسب primary + priority
  → Local file أو Remote Cache Job
  → FFprobe metadata cache
  → Direct Play / Remux / Audio / Video decision
  → Signed playback session (user + content + mapping + nonce + expiry)
  → Byte Range endpoint أو shared HLS Compatibility Cache
```

لا تحتوي الاستجابة على Local Path أو Remote Path أو Storage Host أو FFmpeg command.

## التخزين والفشل

```text
Mappings sorted by primary, priority
  → Local/Primary
  → Secondary
  → Tertiary
  → Remote Storage
      → content-addressed local Remote Cache
      → Player
```

كل اتصال FTP/SFTP يستخدم الإعداد المشفر، وRemote Path يمر عبر normalizing لمنع الخروج من root. اختبار التخزين يتم بصلاحية Admin فقط. SFTP يستخدم Paramiko وFTP يستخدم مكتبة Python القياسية.

## Media Pipeline

- `direct_play`: Byte-range من الملف المتوافق.
- `remux`: HLS بـstream copy.
- `audio_transcode`: نسخ الفيديو وتحويل الصوت AAC.
- `video_transcode`: H.264/AAC عند الطلب.

HLS يكتب أجزاء 6 ثوانٍ؛ يصبح Status جاهزاً عند ظهور أول Segment، ولا ينتظر نهاية الملف. Semaphore يفرض حد التزامن، وفحص CPU يمنع بدء عملية جديدة فوق الحد. Compatibility key مشتق من File fingerprint + profile، لذلك يستخدم جميع المشاهدين النسخة نفسها.

## Cache

Metadata لكل عنصر كاش في `data/cache/<id>.json`، والبايتات في `storage/cache/<kind>/`. Smart Hybrid يرتب الإخلاء حسب:

- Pinned (لا يحذف).
- Cache priority.
- Usage frequency / hits.
- Last used.

الحصص مستقلة لكل kind. Remote Cache يمنع القراءة العشوائية المتكررة من FTP/SFTP. Instant Start يجهز أول مدة محددة بحد حجم. Compatibility يحتفظ بنسخة codecs المشتركة.

## الأمان

- Password hashing: Werkzeug Scrypt.
- Storage credentials: Fernet، ومفتاح مستقل بصلاحية ملف 0600.
- Account session: 256-bit random token؛ يحفظ SHA-256 فقط.
- Playback session: random nonce + signed timed payload + revocation record.
- CSRF للطلبات المغيرة، SameSite cookie، HttpOnly account cookie.
- Login/API/Playback rate limit.
- CSP وX-Frame-Options وnosniff وReferrer-Policy.
- IDs وpaths validated؛ لا يوجد route عام لـ`data/` أو`storage/`.
- الأدوار: Super Admin، Content Manager، Storage Manager، Viewer.

## حدود التوسع

Atomic JSON مناسب لعقدة VPS واحدة مع أحمال قراءة عالية وكتابات معتدلة. الفهارس لا يعاد بناؤها في كل Request؛ يتم العمل عبر Jobs. للتوسع إلى عدة عقد كتابة يجب إضافة distributed lock/object versioning أو جعل عقدة واحدة writer. يمكن تبديل JobManager بطابور موزع دون تغيير Public API أو JSON domains.
