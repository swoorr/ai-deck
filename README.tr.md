<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/cover-dark-tr.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/images/cover-light-tr.png">
  <img src="docs/images/cover-light-tr.png" alt="ai-deck — Ajanlar değişir, bilgi kalır." width="100%">
</picture>

**Claude Code, Codex, Cursor ve OpenCode için ortak, yerel hafıza.**

“Bu projenin önizlemesi hangi portta çalışıyordu?” Claude Code ile çalışırken
yanıtı buldun. Projenin ayarını kontrol edip `4100` bilgisini kanıtıyla
doğruladın. Ertesi gün aynı projeyi Codex’te açtığında ajan bu kaydı bulabilir.
Süre dolunca ai-deck kaydı aramadan çıkarır ve geçmişini saklar.

[English](README.md) · [Kurulum](#ajanına-kurdur) · [Örnek](#geçici-hafızada-dene) · [Sohbetlerden öğrenme](#son-90-günden-öğren) · [MIT](LICENSE)

## Ajanına kurdur

Kullandığın uygulamada şu mesajı gönder.

```text
https://github.com/swoorr/ai-deck reposunu klonla ve AGENTS.md dosyasına göre kur.
Önce planı kontrol et, ardından kurulumu uygula. Bağlantıları doğrula ve
takıldığın adımları bildir. Sohbet geçmişimi içe aktarma.
```

Son 90 günü de taratmak istersen son cümleyi “Yalnızca bu uygulamadaki
son 90 günlük sohbetlerimi yerel modelle işle.” olarak değiştir.
[Kurulum rehberi](docs/runbooks/agent-setup.md) ajanın izleyeceği adımları açıklar.

## Nasıl çalışır?

| Durum | `--learn` açıkken ajan ne görür? | Ne oldu? |
| --- | --- | --- |
| Aday | “Doğrulanmamış ipucu” etiketiyle görür | Yeni bir bilgi önerildi veya mevcut kayıt düzenlendi. |
| Ajan doğruladı | 30 gün boyunca görür | Ajan bilgiyi sonraki bir oturumda kullandı ve gözlemini yazdı. |
| Sen doğruladın | Varsayılan olarak 90 gün görür | `ai-deck verify` ile kanıtı kaydettin. |
| Eskidi | Görmez | Bilgi yanlış çıktı, kaldırıldı veya süresi doldu. |

Bir ajan öğrenir, sonraki ajan bunu ipucu olarak görür, dener ve doğrular. Ajan kendi
önerisini aynı oturumda doğrulayamaz, senin doğruladığın kaydı da değiştiremez.
`--learn` kapalıyken ajanlar yalnızca doğrulanmış kayıtları görür.

Proje kayıtları o klasör ve alt klasörlerinde geçerlidir. Tüm projelere
ait tercihleri ortak hafızada tutabilirsin. `--learn` açıkken ajan her işin
sonunda tekrar gerekecek bilgiyi değerlendirir ve aday olarak kaydedebilir.
Bu davranış, istemcinin talimatları ajana iletmesine ve ajanın uygulamasına bağlıdır.

**Bir kaydı doğrulamak işlem izni vermez.** ai-deck kayıtlı komutları çalıştırmaz.
Terminaldeki arama yalnızca doğrulanmış kayıtları gösterir. Adayları ve eski
kayıtları `ai-deck search --all` ile inceleyebilirsin.

## Elle kurulum

Python 3.11 veya üzeri gerekir. Temel arama model ve API anahtarı gerektirmez.
Ajanlar, araçlara bağlanmak için MCP adlı ortak bir protokol kullanır.

```sh
git clone https://github.com/swoorr/ai-deck.git && cd ai-deck
python3 -m venv .venv
. .venv/bin/activate
python -m pip install '.[mcp]'
ai-deck setup --learn --dry-run
ai-deck setup --learn --backup
```

Önizlemede hangi dosyaların değişeceğini kontrol et. İkinci komut değişen
dosyaları yedekler, algılanan uygulamalara ai-deck’i ekler ve genel talimat
dosyalarını (`CLAUDE.md`, `AGENTS.md`) mevcut kuralları kaybetmeden tek bir
`RULES.md` dosyasında birleştirip kısayolla (symlink) bağlar. Tek uygulama
için her iki komutta da `setup` sonrasına örneğin `codex` yaz. İstemciyi
yeniden açarak bağlantıyı yükle. [Bağlantı ve izin seçenekleri](docs/agents.md)

- **Salt okuma** için `--learn` seçeneğini kaldır.
- **Yalnızca proje adayı** için `--learn` yerine `--allow-proposals --skip-secrets` kullan.
- **Tek projeye sabitlemek** için `--project /proje/yolu` ekle.
- **Ayrı talimat dosyalarını korumak** için `--no-rules` ekle; sonradan kontrol veya eşitleme için `ai-deck rules status` ve `ai-deck rules sync --backup` kullan.

## Geçici hafızada dene

Depo klasöründe çalıştır. Örnek, kurulu ajanların kullandığı hafızayı değiştirmez.

```sh
(
  AI_DECK_HOME="$(mktemp -d)" || exit 1
  export AI_DECK_HOME
  python3 -m ai_deck propose examples/preview.json --project /work/orchard
  python3 -m ai_deck search "önizleme adresi" --project /work/orchard
  python3 -m ai_deck verify orchard-preview --expect 1 --days 30 \
    --evidence "Örnek kayıt. examples/preview.json içinde port 4100 olarak belirtilmiş."
  python3 -m ai_deck search "önizleme adresi" --project /work/orchard
)
```

İlk arama boş döner. İkincisinde `orchard-preview` görünür. `--expect 1`
incelediğin sürümü, `--days 30` doğrulamanın geçerli olduğu gün sayısını belirtir.

## Son 90 günden öğren

Kurulum ajanı, izninle iki kurulum komutuna da `--harvest-client auto` ekler.
Etkin uygulama belirsizse `claude`, `codex`, `cursor` veya `opencode`
seçeneklerinden birini belirtir. Yalnızca tarihli kullanıcı mesajları işlenir.
Süzülen kararlardan, tercihlerden ve tekrarlanan yöntemlerden adaylar çıkar.

- **Yerel model** için Ollama’da kurulu Qwen3.5 9B veya Qwen3 8B kullanılır.
  ai-deck model indirmez ve başka bir sağlayıcıya kendiliğinden geçmez.
- **Mevcut ajan** için ayrıca izin verdiğinde `--harvest-engine agent` kullanılır.
  Görev orta düzey akıl yürütme ve Fast modu ister. Ayarları uygulama yönetir.
  Filtrelenmiş mesajlar uygulamanın model sağlayıcısına gidebilir.

Arka planda tarama yapılmaz. `ai-deck harvest --client auto` daha önce
işlenen mesajları atlar. Tarihsiz veya henüz ana veritabanına yazılmamış
mesajlar eksik kalabilir. [Kapsam ve sınırlar](docs/runbooks/agent-setup.md#import-recent-chat-history)

## Diğer özellikler

- [Notlardan aday çıkarma](docs/agents.md#harvest-existing-notes) için `ai-deck harvest docs/runbooks --dry-run --skip-secrets` ile önizleme al.
- [Anlama göre arama](docs/design.md#optional-semantic-index) yerel Ollama ile çalışır. Model yoksa sözcük araması devam eder.
- [MCP havuzu](docs/hub.md) bağlantıları uygulamalar arasında paylaşır. Bir uygulamada doğrudan tanımlı en az beş etkin sunucu varsa kurulum ajana taşıma görevi verir. Ajan uygun bağlantıları doğrular. Eskilerini kapatmak için ayrı yetki gerekir.
- [Chrome köprüsü](docs/chrome.md) isteğe bağlıdır. Ajan seçtiğin profilde ayrı bir pencerede çalışır.

## Gizlilik ve lisans

Kayıtlar `~/.local/share/ai-deck` altında düz metin olarak saklanır.
`AI_DECK_HOME` ile ayrı hafızalar kullanabilirsin. `--learn` ve sohbet
hasadı olası sırları filtreler. Elle girilen kayıtlarda `--skip-secrets`
kullan. Filtreler yanılabilir. Parola veya erişim anahtarı kaydetme.
`read_memory` kaydın tamamını ajana iletir. Ajanın sağlayıcısı da bu
içeriği görebilir. [Veri güvenliği](docs/design.md#credentials-and-file-security)

[MIT lisansı](LICENSE) · [Geliştirme ve testler](README.md#documentation)
