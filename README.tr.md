# agent-bridge-mcp

[![tests](https://github.com/parttimegod/agent-bridge-mcp/actions/workflows/test.yml/badge.svg)](https://github.com/parttimegod/agent-bridge-mcp/actions/workflows/test.yml)

Orkestratör olarak tek bir kodlama ajanı çalıştırıyorum, o da işi diğerlerine veriyor: Codex CLI, Antigravity, ikinci bir Claude Code hesabı ve kendi alt ajanları. Bunu elle yapınca hep aynı yerlerde takılıyor. İki yazar aynı klasörü düzenliyor. Bir iş, kotası bir saat önce bitmiş sağlayıcıya gidiyor. Bir işçi boş cevap dönüyor ve bu başarı gibi görünüyor. Sonucu birleştirmeden önce kimse kontrol etmiyor.

agent-bridge-mcp (sürüm 0.5.0) bu durumları tek yerde ele alan bir MCP sunucusu. Orkestratör görev brief'lerini yazıyor, köprü planlıyor ve yönlendiriyor, köprü işlerinde kabul kontrolünü de köprü kendisi çalıştırıyor.

## Bir çalıştırma nasıl görünür

Orkestratör `plan_dispatch` aracını bir görev brief'i listesiyle çağırır. Aşağıdaki brief'lerden biridir (tüm değerler örnektir):

```json
{
  "id": "slugify",
  "goal": "Add a slugify() helper that turns titles into URL slugs. Turkish letters must map to ASCII.",
  "inputs": ["src/text.py", "tests/test_text.py"],
  "needs": ["read", "edit", "tests"],
  "size": "S",
  "output": "slugify() in src/text.py and tests for it",
  "done": "python -m pytest -q tests/test_text.py",
  "cwd": "C:/work/example-project",
  "owned_paths": ["src/text.py", "tests/test_text.py"]
}
```

Köprü brief'i doğrular, sır taraması yapar, yeteneğe, kotaya ve maliyete göre bir şerit seçer ve planı kaydeder. `plan_dispatch` şeridi gösterir; örneğin `auto` kipinde `claude` ve `haiku` modeli (`edit` kipi test çalıştıramaz, bu yüzden `tests` isteyen bir iş `auto` kipine ya da Codex `workspace-write` kipine gider). Worktree'yi ve `task/<plan_id>-slugify` dalını da gösterir.

`run_dispatch` planı başlatır ve hemen döner: her köprü işi için bir iş kimliği ve bir bekleme komutu verir. Sonuçlar işler bitince gelir. Biten her iş kaydında şunlar olur:

- `checks`: işçi bitince köprünün çalıştırdığı `done` komutunun çıkış kodu ve çıktı sonu. Komut başarısız olduysa köprü aynı departmana bir düzeltme turu göndermiştir.
- `diff_stat`: dalın diff özeti.
- `outside_owned`: işçinin `owned_paths` dışında değiştirdiği dosyalar.

## Hızlı başlangıç

```bash
pip install -e .
cp config.example.json config.json
python server.py
```

`python server.py` yerine kurulumla gelen `agent-bridge-mcp` komutu da kullanılabilir. Kurulum bir checkout'tan editable yapılır, çünkü sunucu `playbook.md` ve `departments.json` dosyalarını `server.py`'nin yanından okur. Sunucuyu MCP istemcinize kaydedin; Claude Code için `claude mcp add agent-bridge -- python /absolute/path/to/agent-bridge-mcp/server.py`. Kullanacağınız işçi CLI'ları (`codex`, `agy`, `claude`) kurulu ve giriş yapılmış olmalı. `config.json` dosyasını kendi modellerinize ve hesaplarınıza göre düzenleyin.

Claude işçisi kendi profil klasöründe çalışır (`config.example.json` içinde `~/.claude-worker`). Bu profile bir kez giriş yapmak için `login-claude-worker.ps1` betiğini çalıştırın; yoksa ilk Claude delegasyonu `AUTH_REQUIRED` döner. Testleri çalıştırmak için `pip install -e ".[dev]"` ile dev ekini kurun, sonra `python -m pytest -q` yazın. Sürümler arası değişiklikler [CHANGELOG.md](CHANGELOG.md) içinde.

Sonra ajanınızdan `bridge_status` ve `bridge_playbook` çağırmasını isteyin. Playbook, orkestratörün uyduğu çalışma kuralıdır: ne zaman tek başına çalışılır, nasıl planlanır, ne zaman gözden geçirilir.

## Nasıl çalışır

Önce planlama gelir. `plan_dispatch` her brief'te `id`, `goal`, `inputs`, `needs`, `size`, `output` ve `done` alanlarını arar. Yazar görevlerinde (`needs` içinde `edit` olanlar) ayrıca `cwd`, `owned_paths` ve tek satırlık bir `done` komutu gerekir. Şeritleri, tahmini maliyeti ve uyarıları döndürür; plan 3 saat geçerlidir. `run_dispatch` kotayı yeniden kontrol eder ve işleri arka planda başlatır.

Yönlendirme, her departmanın gösterdiği yeteneğe (`bridge_probe` bunu geçici klasörlerde sınar), canlı 5 saatlik ve haftalık kotaya ve boyut başına tahmini maliyete bakar. `S`, `M` veya `L` boyutu model kademesini ve süre sınırını da (10, 30 veya 60 dakika) belirler. Kotası dolmuş bir departmana doğrudan yapılan çağrı, hiçbir süreç başlamadan `COOLDOWN` ile reddedilir. Planlı dağıtım engelli departmanın etrafından dolaşır, görevi alacak başka şerit yoksa `NO_LANE` döner. Orkestratörün kendi alt ajanlarına uyan iş, çalıştırması için `self` brief'i olarak ona döner.

Her yazar kendi git worktree'sini ve dalını alır. Depo worktree için çok büyükse köprü yazarı özgün checkout'ta, sırayla çalışır ve `self` yazarı reddedilir (`REPO_TOO_LARGE`). Bir köprü işi bitince köprü `done` komutunu çalıştırır. Başarısız olursa aynı departmana bir düzeltme turu gider. `self` görevi orkestratöre döner ve `done` kontrolünü orkestratör yapar. Orkestratör sonra sonucu `continue_job` ile geri gönderir ya da birleştirir. Playbook, her dal birleştirilmeden önce ikinci bir model ailesinin incelemesini ister.

İnceleme için jüri kullanılabilir. Bir okuma görevinde `jury: 2` veya `3`, aynı brief'i farklı model ailelerine gönderir ve raporlarını toplar. Raporlar uzunsa bir özet işi neyin ortak olduğunu ve nerede ayrıldıklarını listeler. Başarısız olan jüri üyesi bir kez başka departmanda yeniden başlatılır.

Sır koruması (`secrets_guard.py`) her brief'i, her girdi dosyasının ilk 256 KB'ını ve çalışma klasöründeki `.env` dosyalarını tarar. Anahtar, belirteç veya kimlik bilgisi yolu bulursa görev `private_data` olarak işaretlenir ve Codex ile Antigravity'ye gidemez.

Tam başvuru [docs/reference.md](docs/reference.md) dosyasında (İngilizce). Bu sayfanın İngilizcesi [README.md](README.md).

## Çalıştırırken öğrendiklerim

Köprü, ben çalışırken her işçi hakkında tarihli notlar tutar. Burada alıntılananlar [docs/field-notes.md](docs/field-notes.md) dosyasına kelimesi kelimesine kopyalandı (İngilizce).

- 2026-11-18: en pahalı modelde on ajanlı bir iş akışı ile uzun bir oturum, 5 saatlik kota penceresinin tamamını 40 dakikada bitirdi. O günden beri alt ajanlar daha ucuz modellerde çalışıyor ve köprü her işi başlamadan önce fiyatlıyor. Bu, kendi çalışma kurallarımdan geliyor; not dosyası da kaydetmiş.
- 2026-12-09: Codex, 250 satırlık bir diff'te jüri üyesi olarak 12 bulgu verdi, 7'si işe yarar; bunların arasında Sonnet üyesinin kaçırdığı, tırnaklı satır sonuyla bir kaydın yutulması da vardı.
- 2026-12-08: Antigravity, 2,4 bin satırlık bir diff'te 1 sorun buldu, aynı yerde Codex 14 gerçek sorun buldu; üstelik temiz olmayan yerlere temiz dedi. Onu ikinci jüri üyesi olarak kullanıyorum, tek inceleyici olarak asla.
- 2026-12-08: düzeltme notu her maddeyi tek tek sayınca yazarlar yalnız onları düzeltti, ekli raporları hiç açmadı. Artık brief raporları başa koyuyor, not yalnız kapsam kararlarını taşıyor.
- 2026-11-27: yeni bir işçinin kendi testleri önemli hataları yakalamadı. Şartnameden, kodu okumadan önce kaba kuvvetle bir referans yazan ikinci işçi ve başka bir model ailesinin incelemesi yakaladı.
- 2026-11-19: kodu yazan işçinin yazdığı testler 86 üzerinden 86 geçti, oysa gerçek Codex çalıştırmalarının hepsi başarısız raporlandı. Köprüde her değişiklikten sonra departman başına bir gerçek iş çalıştırıyorum.
- 2026-11-18: o tarihte başsız bir Antigravity koşusu, turu onay isteyen bir çağrıda durunca boş cevapla başarılı dönüyordu. Bugün köprü kabuk ve MCP çağrılarını kuralla reddediyor, kesilen turu bir kez sürdürüyor, olmazsa `PERMISSION_DENIED` dönüyor. Yine de bu koşuları `files_changed` ile değerlendiriyorum.
- 2026-11-23: tek mesajda gönderilen birkaç `check_agent_job` çağrısı sırayla çalışır. Tek işi bekleyin, diğerlerine `wait_seconds=0` verin.

## Sayılar

Bunlar kendi delegasyon kaydımdan, tek bir Windows makinesinden; `bridge_stats` ile 2026-12-11 tarihinde okundu. Tek bir kişinin kullanımını gösterir, kıyaslama değildir. Kayıt 0.5.0'ın ilk dört gününü kapsar (2026-12-06 23:10 UTC ile 2026-12-10 arası): 174 delegasyon çalıştırması, bunların 170'i başarılı işaretlendi (%97,7). Dördü başarısız oldu: orkestratörün iptal ettiği iki Codex çalıştırması, Claude işçisinde bir `QUOTA_EXHAUSTED` ve Antigravity'de bir `WORKER_ERROR`.

| Departman | Çalıştırma | Biten | Boş çıktı | Medyan süre | Kaydedilen sonuçlar |
|---|---|---|---|---|---|
| Claude işçisi (ayrı hesap) | 105 | 104 | 0 | 146 sn | 72 kabul, 19 düzeltme, 0 ret |
| Codex | 42 | 40 | 2 | 232 sn | 32 kabul, 8 düzeltme, 0 ret |
| Antigravity | 27 | 26 | 1 | 154 sn | 23 kabul, 0 düzeltme, 2 ret |

Köprü, çalıştırma başlamadan 8 çağrıyı daha reddetti; bunlar çalıştırma sayılmaz: `COOLDOWN` 6 ve `CWD_REQUIRED` 2. Kaydın tamamında 2026-11-18 ile 2026-12-10 arasında 847 giriş (çalıştırmalar ve reddedilen çağrılar) var: 0.5.0'dan önce 665, sonra 182. "Kabul", sonucu olduğu gibi birleştirdiğim; "düzeltme", bir düzeltme turundan sonra birleştirildiği; "ret", dalın atıldığı anlamına gelir.

Karşılaştırma için 0.4.0 saha raporu ([docs/field-report-2026-11.md](docs/field-report-2026-11.md), İngilizce) o sürümün ilk üç gününü kapsıyordu: 172 delegasyon çalıştırması, %88'i bitti.

## Sınırlar

- Yalnız Windows. Windows 11'de geliştirip kullanıyorum. Kodda başka sistemler için dallar var ama ben denemedim.
- Kota okuma, değişebilecek CLI davranışına bağlı: `agy -p /quota`, `claude -p /usage` ve Codex `app-server`. 15 dakikadan eski okuma `unknown` sayılır, `unknown` bir delegasyonu engellemez.
- Birim testler işçi CLI'larını sahtelerle değiştirir. Gerçek CLI davranışını yalnız günlük kullanım sınar.
- Başsız bir Antigravity koşusu onay isteyemez; köprü ona kabuk komutlarını ve çoğu MCP aracını yasaklar.
- Sır koruması bilinen kalıpları ve dosya adlarını eşler, başka biçimdeki bir sır yakalanmaz. Claude işçileri kimlik dosyaları için yasak kuralları alır, ama kabukları yola göre süzülemez. İkisi de sandbox değildir.
- Bir köprü işçisi başka işçiye iş veremez (`AGENT_BRIDGE_MAX_DEPTH`); bu yüzden işçi köprüyü canlı test edemez.
- `departments.json` ve `config.example.json` içindeki model adları benim aboneliklerimin sunduklarıdır. Kendinizinkilerle değiştirin.

## Nasıl yapıldı

Kodun neredeyse tamamını yapay zekâ kodlama ajanları yazdı, başka ajanlar da gözden geçirdi. Köprünün ne yapacağına ben karar verdim, ajanların uyacağı kuralları koydum, gelen işi inceleyip kabul ya da reddettim.

## Lisans

MIT, bkz. [LICENSE](LICENSE).
