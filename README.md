# Peligrosa Character Factory

Üç dosyadan (`telegram.yaml`, `xavira.json`, `website.json`) bir karakteri **hem Telegram botunda hem web sitesinde** eksiksiz çalışır hale getirir: Xavira'da avatarı üretir, bot YAML'ını ve avatarını yerleştirir, web kataloğunu, etiketlerini ve çevirilerini günceller, Telegram veritabanını senkronlar.

Bağımsız bir araçtır: bot ve web kodunu import etmez, yalnızca dosyalarını okur/yazar. Python 3.11+, bağımlılıklar: `PyYAML`, `Pillow`.

> **Doğrulanmamış varsayım (Xavira idempotency):** Aynı `Idempotency-Key` ile tekrar çağrının ikinci kredi harcamadığı **gerçek API'de henüz doğrulanmadı**; yalnızca Xavira dokümanına ve sahte API testlerine dayanıyor. İlk gerçek üretimde bakiyeyi önce/sonra kontrol edip bunu birlikte doğrulayacağız; o zamana kadar bunu kesin bir garanti olarak değerlendirme. Araç, cevabı kaydedilememiş bir isteği tekrar sorarken bakiyeyi karşılaştırıp uyarı verir ve yine onay ister.

## Ne yapar, ne yapmaz

| Yapar | Yapmaz |
|---|---|
| Girdileri doğrular (bot yükleyicisiyle ve web tipleriyle) | LLM ile karakter içeriği üretmez |
| Xavira'da karakter + avatar üretir (onaylı, idempotent) | Commit, push, deploy, build, bot restart, Docker değişikliği yapmaz |
| Aynı görseli Telegram'a ve web'e doğru uzantıyla koyar | API anahtarını dosyaya veya loga yazmaz |
| Yeni etiket ve çevirileri ekler, filtreleri bozmaz | Mevcut karakterlerin aktifliğine/sırasına/`avatar_url`'ine dokunmaz |
| Telegram + web'de birlikte aktif/pasif yapar | Bağlı kayıt varsa karakteri silmez |
| Yarım kalırsa kaldığı yerden sürer, ikinci kredi harcamaz | |

Üç yerde **açık onay** ister: (1) Xavira isteği (kredi harcar), (2) üretim dosyalarına yazma, (3) Telegram DB senkronu. Pasife alma, silme ve geri alma için de ayrı onay vardır.

## Kurulum (VPS)

```bash
git clone https://github.com/sevilstan/peligrosa-character-factory /opt/peligrosa-tools/character_factory_src
cd /opt/peligrosa-tools/character_factory_src
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp config.example.toml config.toml        # yolları, docker servis adını ve psql komutunu doldur
cp .env.example .env && chmod 600 .env     # isteğe bağlı: XAVIRA_API_KEY (yazmazsan gizli sorulur)
python3 create_character.py doctor         # eksik/yanlış yapılandırmayı açıkça söyler
```

`doctor` şunları kontrol eder: yolların varlığı ve yazılabilirliği, web kataloğunun ve etiket gruplarının okunabilmesi, çeviri dosyalarının güvenle yeniden yazılabilir biçimde olması, `node_modules`, bot container'ına erişim, **`characters/` klasörünün container'a mount edilip edilmediği** (mount değilse yeni YAML için image rebuild gerekir; araç bunu yapmaz, açıkça uyarır), veritabanı bağlantısı ve API anahtarı varlığı.

`config.toml` neler ayarlar: `[paths]` bot/web/çalışma klasörü; `[telegram] container_exec` (bot container'ında komut çalıştırma ön eki, bot doğrudan sunucuda çalışıyorsa boş), `container_characters_dir`, `psql_command`; `[web]` dosya yolları, diller ve tip kontrolü komutu; `[xavira]` adres, zaman aşımı ve isteğe bağlı tahmini maliyet tablosu. **Xavira modeli ve fiyatı kodda yoktur:** model `xavira.json`'dan, gerçek maliyet API cevabından gelir.

## Bot image'ına COPY edilen `characters/` (rebuild + restart)

Bu kurulumda `characters/` klasörü bot Docker image'ına **COPY** edilir, volume olarak bağlı değildir. Bu durumda araç dosyaları sunucudaki klasöre yazar ama bot container'ı onları ancak image yeniden oluşturulup bot yeniden başlatılınca görür. Araç bunu yapmaz; sırası şudur:

1. `create` Xavira'yı çağırır, dosyaları yazar (YAML + avatar bot klasörüne, web dosyaları web klasörüne).
2. Container dosyaları göremediği için **senkronu çalıştırmaz** ve durur: "COPY edilmiş, rebuild + restart gerekir, sonra `resume <slug>`".
3. Sen bot image'ını rebuild edip restart edersin (botun açılışta kendi senkronu da çalışır; sorun değil).
4. `python3 create_character.py resume <slug>`: Xavira'ya **gitmez**, dosyaları **yeniden yazmaz**, veritabanı senkronunu güvenle tamamlar. Satır bot açılışında zaten oluşmuşsa onu bulur, aktif/pasif durumuna dokunmaz.

`doctor`, `/proc/self/mountinfo` üzerinden `characters/` klasörünün mount mu yoksa image içinde mi olduğunu söyler ve image'a gömülüyse bu adımları açıkça yazar.

## Veritabanında zaten satırı olan karakter

Senkron (`CharacterSyncService`) mevcut satırların **metin alanlarını** YAML'dan yeniler ama `is_active`, `sort_order` ve `avatar_url` değerlerine dokunmaz. Araç buna göre davranır:

- Satır varsa durumu (aktif/pasif) okunur ve ekrana yazılır; senkron **yine de** (onayla) çalışır, çünkü metin alanlarını yenileyen odur.
- Satır **pasifse**: web kaydı da **pasif** yazılır (Telegram ile web arasında tutarsızlık olmaz), senkron onu aktifleştirmez, araç da kendiliğinden aktifleştirmez. Aktifleştirmek için `set-active <slug> --on`.
- Senkron sonrası `is_active` değişmişse (beklenmedik) işlem hata verir; web ile Telegram farklıysa uyarır.

## Telegram'da karakter fotoğrafı

Bot galeri kartında ve sohbet açılışında avatarı `characters/avatars/<slug>.<jpg|jpeg|png|webp>` dosyasından gösterir (dosya yoksa DB'deki `avatar_url` https adresine düşer). Araç Xavira avatarını tam bu dosya adıyla, görselin gerçek formatına uygun uzantıyla yazar ve aynı dosyayı web'e koyar; yani karakter oluşunca Telegram'da fotoğraf görünür (image COPY edildiği için rebuild + restart sonrası). Senkron `avatar_url`'e dokunmadığı için araç da onu doldurmaz. Yollar `config.toml`'da değişken olarak tanımlıdır (boşsa botun kendi düzeni): `[telegram] characters_dir`, `avatars_dir`, `container_avatars_dir`.

## Kullanım

```bash
python3 create_character.py create --telegram t.yaml --xavira x.json --website w.json
python3 create_character.py create          # dosya vermezsen üçünü sırayla yapıştırırsın (her biri EOF ile biter)

python3 create_character.py status mira
python3 create_character.py resume mira            # yarım kalanı sürdür
python3 create_character.py resume mira --retry    # başarısız (iade edilmiş) avatarı yeniden dene
python3 create_character.py set-active mira --off  # Telegram + web'de pasif
python3 create_character.py set-active mira --on [--only telegram|web]
python3 create_character.py delete mira            # güvenliyse siler, değilse pasife almayı önerir
python3 create_character.py rollback mira          # aracın yazdığı dosyaları geri alır
```

### Girdi dosyaları (`examples/`)

- **`telegram.yaml.example`**: botun `characters/<slug>.yaml` şemasıyla birebir aynı. `image_character_id` **boş** bırakılır; araç Xavira id'sini metne dokunmadan ekler. Doğrulama botun gerçek `CharacterDefinitionLoader`'ı ile de yapılır (bot kodu yerindeyse).
- **`xavira.json.example`**: `POST /v1/characters` gövdesi (`model_id`, `traits`, `scene`, `appearance`). Araç `wait:false` ekler. İzin verilmeyen alanlar (`callback_url` vb.) reddedilir.
- **`website.json.example`**: `character` (web `CharacterBase` alanları; `id == slug`), isteğe bağlı `new_tags` ve `new_groups`.

### Yeni etiket

```json
"new_tags": [{ "id": "bookworm", "group": "personality", "filter": true,
               "labels": { "en": "Bookworm", "tr": "Kitapkurdu" } }]
```

- Etiket, katalogdaki `TAG_GROUPS`'a eklenir (web tipi etiketleri bu listeden türetir; aksi halde TypeScript derlenmez).
- `filter: true` ise filtre paneli yapılandırmasına (`characterConfig.ts`) da eklenir; varsayılan `false` (yalnızca kart/detay/etiket sayfası).
- Çeviriler **senin verdiğin** metinlerdir; araç çeviri üretmez. Web'de açık olan her dilin dosyası için çeviri zorunludur, eksikse işlem başlamadan durur. Kapalı dillerin (boş `{}` dosyalar) dosyalarına dokunulmaz.
- Mevcut etiket/çeviriler asla değiştirilmez, JSON biçimi (girinti, anahtar sırası) korunur.
- Yeni grup için `new_groups: [{"id":"vibe","labels":{...}}]`.

### `isNew`

`website.json` içinde `"isNew": true` verilirse web katalog tipindeki `CharacterBase`'e `isNew?: boolean;` eklenir (yoksa) ve kayıt bununla yazılır. Plan ekranı bu değişikliği ayrıca gösterir.

## Güvenlik ve kurtarma

- **Anahtar:** ortam değişkeni → `.env` (izin uyarısı verir) → gizli prompt. Yalnızca bellekte tutulur; durum dosyasına, arşive, loga yazılmaz (loglar maskelenir); görsel indirme isteğine eklenmez.
- **İdempotency (doğrulanmadı, yukarıdaki not):** Xavira isteği `Idempotency-Key: pcf-<slug>` ile gider. İstek yazılmadan **önce** durum dosyasına işlenir, Xavira `character_id` cevabı gelir gelmez kaydedilir. İstek gitti ama cevap kaydedilemediyse aynı anahtarla tekrar sorulur (aynı sonuç, tek ücret). Karakter oluştuktan sonra `xavira.json` değiştirilemez. Başarısız üretim (Xavira iade eder) için yeniden deneme yalnızca `--retry` ile yapılır.
- **Yazma:** hepsi-ya-hiç; mevcut dosyaların yedeği `work_dir/backups/<slug>/` altına alınır, bir yazma hata verirse yazılanlar geri yüklenir. Yazmadan sonra web tip kontrolü (`tsc --noEmit`, build değil) çalışır; hata verirse her şey geri alınır. `node_modules` yoksa atlanır ve söylenir.
- **Silme:** `characters` tablosuna bağlı **her** yabancı anahtar tablosu şemadan keşfedilip sayılır (sohbet, mesaj, hafıza, ilişki, duygu, görsel kaydı, ileride eklenecek tablolar dahil). Bir tane bile kayıt varsa silinmez; pasife almayı önerir. Silme yalnızca slug yazılarak onaylanır, önce yedek (`work_dir/deleted/`), sonra veritabanı, sonra dosyalar. Veritabanına erişilemiyorsa silme reddedilir. Not: Xavira'daki karakter silinmez.
- **Çalışma klasörü** (`work_dir`): `state/<slug>.json` (ilerleme), `characters/<slug>/` (üç orijinal dosya + avatar arşivi), `backups/`, `deleted/`, `logs/factory.log`.

## Geliştirme ve test

```bash
pip install -r requirements.txt pytest
python3 -m pytest
```

Testler gerçek Xavira'yı veya sunucuyu kullanmaz: sahte Xavira API'si (async + polling, 402/422/429/502, iade), sahte docker/psql ve geçici dizinler. Fixture'lar bot ve web reposundan alınmış gerçek dosyalardır (bot YAML'ları ve yükleyicisi, web `characters.ts`, `characterConfig.ts`, `locales.ts`, çeviri json'ları). `tsc` kuruluysa üretilen TypeScript gerçek derleyiciyle de denenir.

## Bilinen sınırlamalar

- Xavira'daki karakter silinemez; `delete` yalnızca Peligrosa tarafını temizler.
- **Xavira idempotency davranışı doğrulanmadı:** aynı anahtarla tekrar çağrının ikinci kredi harcamadığını gerçek API'de ilk üretimde birlikte doğrulayacağız; doğrulanana kadar kesin garanti değildir.
- Web katalog düzenlemesi `export const CHARACTERS` dizisi ve `TAG_GROUPS` nesnesi biçimine bağlıdır; farklı bir yapıya geçilirse `doctor`/doğrulama açık hata verir ve dosyaya dokunmaz.
- `characters/` image'a COPY edildiği için yeni karakter bot image rebuild + restart gerektirir; araç senkronu çalıştırmaz, bunu söyler ve `resume` ile devam eder; rebuild/restart araç tarafından yapılmaz.
- Avatar oranı 3:4'ten farklıysa uyarır, görseli kırpmaz.
