# agent-bridge-mcp

Bir kodlama ajanı işi başka ajanlara devreder. `agent-bridge-mcp` (sürüm `0.4.0`), ana ajan oturumunun görevleri Codex CLI, Claude Code (`claude -p`), Antigravity (`agy`) ve yerel modellere (Ollama, OpenCode) devretmesini sağlayan bir MCP sunucusudur. Devri güvenli tutar: bir klasörde aynı anda tek yazar çalışır, zaman aşımına uğrayan işin süreç ağacı kapatılır, kotası bitmiş sağlayıcıya iş gönderilmez.

> **Nasıl yapıldı.** Bu depodaki kodun neredeyse tamamını yapay zekâ kodlama ajanları yazdı, başka ajanlar da gözden geçirdi. Benim payım köprünün ne yapacağına karar vermek, ajanların uyacağı kuralları koymak ve gelen işi kabul ya da reddetmekti. [Saha raporu](docs/field-report-2026-11.md) ilk üç günün gerçek kullanımını, başarısız olanlarla birlikte anlatır (İngilizce).
>
> Emirhan Bahçacı

## Kurulum

Python 3.10 ya da üstü gerekir; `mcp` paketi kurulumla birlikte gelir. Kullanacağınız arka uçların CLI araçları ayrıca kurulu olmalıdır.

```bash
git clone https://github.com/parttimegod/agent-bridge-mcp
cd agent-bridge-mcp
pip install -e .
cp config.example.json config.json
```

Ardından `config.json` dosyasını ortamınıza göre düzenleyin ve sunucuyu (`agent-bridge-mcp` komutu ya da `python server.py`) MCP istemcinize kaydedin.

## Durum

Yeni bir proje: ilk sürüm 15 Kasım 2026. Yalnız Windows 11'de geliştirildi ve kullanıldı.

## Ayrıntılar

Araçlar, kipler, hata sınıfları, ayar anahtarları, kullanım bütçesi ve test komutu için [README.md](README.md) dosyasına bakın.
