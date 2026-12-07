"""Haber botu - toplama ve gunluk liste.

Her calistiginda (GitHub Actions, ~5 dakikada bir):
  1. Haber akislarini (RSS) toplar, yeni basliklari state/pending.json'a ekler.
  2. Saat 09:00 (TR) gectiyse ve bugun gonderilmediyse numarali baslik listesini Telegram'a yollar
     ve state/digest.json'a yazar. Sirket/yonetim/is dunyasi haberleri ayri mesajda gelir.

Telegram'a yazilan numaralara Cloudflare Worker (worker/ klasoru) aninda cevap verir;
numaralari bu dosyanin yazdigi digest.json'dan okur.

Ortam degiskenleri: TELEGRAM_TOKEN, TELEGRAM_CHAT_ID
"""

from __future__ import annotations

import html
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import feedparser
import requests

TR = timezone(timedelta(hours=3))
DIGEST_HOUR = 9
STATE_DIR = Path("state")
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
)
TG_LIMIT = 4000

GN = "https://news.google.com/rss/search?q=site:reuters.com/{}+when:1d&hl=en-US&gl=US&ceid=US:en"
CNBC = "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id={}"
NYT = "https://rss.nytimes.com/services/xml/rss/nyt/{}.xml"

# (kaynak adi, akis adresi). Siralama, listedeki siralamayi belirler.
FEEDS = [
    ("Reuters", GN.format("business")),
    ("Reuters", GN.format("markets")),
    ("Reuters", GN.format("technology")),
    ("Bloomberg", "https://feeds.bloomberg.com/markets/news.rss"),
    ("Bloomberg", "https://feeds.bloomberg.com/business/news.rss"),
    ("Bloomberg", "https://feeds.bloomberg.com/technology/news.rss"),
    ("Financial Times", "https://www.ft.com/news-feed?format=rss"),
    ("The Economist", "https://www.economist.com/latest/rss.xml"),
    ("New York Times", NYT.format("Business")),
    ("New York Times", NYT.format("Economy")),
    ("New York Times", NYT.format("Technology")),
    ("CNBC", CNBC.format("10001147")),  # Business
    ("CNBC", CNBC.format("10000664")),  # Finance
    ("CNBC", CNBC.format("15839069")),  # Investing
    ("CNBC", CNBC.format("20910258")),  # Economy
    ("CNBC", CNBC.format("19854910")),  # Tech
    ("New York Post", "https://nypost.com/business/feed/"),
    ("New York Post", "https://nypost.com/tech/feed/"),
]
SOURCE_ORDER = list(dict.fromkeys(name for name, _ in FEEDS))

# ---- Sirket / yonetim / is dunyasi haberlerini ayirma (basliga bakar, yapay zeka yok) ----
# Guclu ifadeler: tek basina yeterli.
CORP_STRONG_RE = re.compile(
    r"\b("
    # yoneticiler
    r"CEOs?|CFOs?|COOs?|CTOs?|chief executives?|chief financial officer|chairm[ae]n|chairwoman|"
    r"executives?|execs?|founders?|co-founders?|boardroom|management|managers?|"
    r"appoint(s|ed|ment)?|names? new|hires?|hired|hiring|shareholders?|activist investors?|"
    r"workforce|layoffs?|lay(s|ing)? off|laid off|job cuts?|cuts? jobs|cutting jobs|"
    # sirket hareketleri
    r"mergers?|merge[sd]?|acquir(e|es|ed|ing)|acquisitions?|takeovers?|buyouts?|buys? out|"
    r"buys|to buy|buying|to sell|sells|sale of|stake|bids? for|bidder|approach for|"
    r"joint venture|JV|partners with|partnership|IPOs?|go(es|ing)? public|spin(s|ning)?[- ]?off|"
    r"spinoff|breakup|restructur(e|es|ed|ing)|bankrupt(cy)?|Chapter 11|insolven(t|cy)|"
    r"earnings|quarterly|profits?|margins?|revenues?|sales|guidance|dividends?|buybacks?|shares|"
    r"valuation|valued at|startups?|start-ups?|unicorn|funding round|raises \$|recalls?|"
    r"stores?|leasing|production deal|expand(s|ing)?|expansion|dealmak(ing|ers?)|"
    # sirket kelimeleri
    r"compan(y|ies)|firms?|corporate|corporations?|conglomerate|brands?|"
    r"retailers?|automakers?|carmakers?|chipmakers?|drugmakers?|airlines?|lenders?|"
    r"Inc|Corp|Ltd|Plc|LLC"
    r")\b",
    re.IGNORECASE,
)
# Zayif ifadeler: siyaset haberlerinde de gecer, baslikta siyaset kelimesi yoksa sayilir.
CORP_WEAK_RE = re.compile(
    r"\b(board|bosse?s?|ousts?|ousted|leadership|succession|successor|resign(s|ed|ation)?|"
    r"steps? down|stepping down|employees?|staff|union|strike|business(es)?|business schools?)\b",
    re.IGNORECASE,
)
POLITICS_RE = re.compile(
    r"\b(Senate|senators?|Democrat(ic|s)?|Republicans?|Congress|lawmakers?|parliament|"
    r"ministers?|PM|prime minister|president|opposition|secretary|government|election|coalition|"
    r"military|war|district|police|ECB|Fed|central bank)\b",
    re.IGNORECASE,
)
# Buyuk sirket adlari (buyuk/kucuk harf duyarli). Ayni zamanda gunluk kelime olan
# adlar (Target, Arm, Sky, Wise, Delta, Visa...) yanlis eslesme yapmasin diye yok.
COMPANY_NAMES = [
    "Nvidia", "Apple", "Microsoft", "Alphabet", "Google", "Amazon", "Meta", "Instagram",
    "WhatsApp", "Tesla", "SpaceX", "xAI", "OpenAI", "Anthropic", "Netflix", "Disney",
    "Warner Bros", "HBO", "Paramount", "Comcast", "Intel", "AMD", "TSMC", "Samsung", "SK Hynix",
    "Qualcomm", "Broadcom", "ASML", "Oracle", "Salesforce", "IBM", "Cisco", "Adobe", "Uber",
    "Airbnb", "DoorDash", "Spotify", "Shopify", "PayPal", "Mastercard", "JPMorgan",
    "Goldman", "Morgan Stanley", "Citigroup", "Citi", "Bank of America", "Wells Fargo",
    "BlackRock", "Blackstone", "KKR", "Carlyle", "Berkshire", "Walmart", "Costco", "Kohl's",
    "Macy's", "Nike", "Starbucks", "McDonald's", "Coca-Cola", "PepsiCo", "Boeing", "Airbus",
    "Lockheed", "Northrop", "Ford", "General Motors", "Stellantis", "Toyota", "Honda",
    "Nissan", "Volkswagen", "BMW", "Mercedes", "Ferrari", "Porsche", "BYD", "Huawei",
    "Alibaba", "Tencent", "ByteDance", "TikTok", "Baidu", "Xiaomi", "Pfizer", "Moderna",
    "Eli Lilly", "Novo Nordisk", "AstraZeneca", "Merck", "Johnson & Johnson", "UnitedHealth",
    "Exxon", "Chevron", "Aramco", "Adnoc", "TotalEnergies", "Glencore", "Rio Tinto", "BHP",
    "SoftBank", "Sony", "Nintendo", "LG", "Hyundai", "HSBC", "Barclays", "UBS",
    "Deutsche Bank", "StanChart", "Standard Chartered", "Santander", "Unilever", "Nestle",
    "Nestlé", "LVMH", "Hermès", "Kering", "Siemens", "Adani", "Reliance", "Tata", "Infosys",
    "Revolut", "Stripe", "Klarna", "Palantir", "CoreWeave", "Micron", "Dell", "Snowflake",
    "Perplexity", "Starlink", "Temu", "Shein", "Inditex", "Ikea", "IKEA", "FedEx", "Verizon",
    "AT&T", "T-Mobile", "Vodafone", "Woolworths", "Rolls-Royce", "Ryanair", "Lufthansa",
    "SL Green", "Kioxia", "Fortescue", "Babylist", "Transnet", "NTT",
    # is dunyasi isimleri
    "Musk", "Buffett", "Zuckerberg", "Bezos", "Altman", "Jensen Huang", "Dimon", "Nadella",
    "Pichai", "Tim Cook",
]
COMPANY_RE = re.compile(r"(?<![\w-])(" + "|".join(re.escape(n) for n in COMPANY_NAMES) + r")(?![\w-])")


def is_corporate(it: dict) -> bool:
    title = it["title"].replace("’", "'")
    if it["source"] == "The Economist" and "/business/" in it["url"]:
        return True
    if CORP_STRONG_RE.search(title) or COMPANY_RE.search(title):
        return True
    return bool(CORP_WEAK_RE.search(title)) and not POLITICS_RE.search(title)


# ---------------------------------------------------------------- yardimcilar

def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def load(name: str, default):
    path = STATE_DIR / name
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return default


def save(name: str, data) -> None:
    STATE_DIR.mkdir(exist_ok=True)
    (STATE_DIR / name).write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def clean_text(s: str) -> str:
    s = re.sub(r"<[^>]+>", " ", s or "")
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def chunks(text: str, limit: int = TG_LIMIT) -> list[str]:
    """Metni Telegram sinirina gore satir satir boler."""
    out, cur = [], ""
    for line in text.split("\n"):
        pieces = [line[i:i + limit] for i in range(0, len(line), limit)] or [""]
        for piece in pieces:
            if cur and len(cur) + len(piece) + 1 > limit:
                out.append(cur)
                cur = piece
            else:
                cur = f"{cur}\n{piece}" if cur else piece
    if cur.strip():
        out.append(cur)
    return out


# ---------------------------------------------------------------- telegram

class Telegram:
    def __init__(self, token: str, chat_id: str):
        self.base = f"https://api.telegram.org/bot{token}"
        self.chat_id = str(chat_id)

    def send_part(self, part: str) -> None:
        """Tek bir mesaj gonderir; baglanti kopmasi, 429 ve 5xx hatalarinda bekleyip tekrar dener."""
        payload = {"chat_id": self.chat_id, "text": part, "link_preview_options": {"is_disabled": True}}
        for attempt in range(5):
            try:
                r = requests.post(f"{self.base}/sendMessage", json=payload, timeout=30)
            except requests.RequestException as exc:
                if attempt == 4:
                    raise
                print(f"[uyari] Telegram baglantisi koptu ({exc}), tekrar deneniyor", file=sys.stderr)
                time.sleep(5 * (attempt + 1))
                continue
            if r.status_code == 429:  # hiz siniri
                time.sleep(r.json().get("parameters", {}).get("retry_after", 5) + 1)
                continue
            if r.status_code >= 500 and attempt < 4:
                time.sleep(5 * (attempt + 1))
                continue
            r.raise_for_status()
            time.sleep(0.4)
            return
        r.raise_for_status()


def flush_outbox(tg: Telegram, state: dict) -> None:
    """Gonderilmeyi bekleyen liste parcalarini sirayla yollar; her parcadan sonra durumu kaydeder.
    Yarida kesilirse kalan parcalar bir sonraki calismada gonderilir (ayni liste iki kez gitmez)."""
    outbox = state.get("outbox") or []
    while outbox:
        try:
            tg.send_part(outbox[0])
        except requests.RequestException as exc:
            print(f"[uyari] Liste parcasi gonderilemedi, sonraki turda denenecek: {exc}", file=sys.stderr)
            break
        outbox.pop(0)
        state["outbox"] = outbox
        save("state.json", state)
    state["outbox"] = outbox


# ---------------------------------------------------------------- akis toplama

def fetch_feed(source: str, url: str) -> list[dict]:
    resp = requests.get(url, headers={"User-Agent": UA}, timeout=30)
    resp.raise_for_status()
    parsed = feedparser.parse(resp.content)
    items = []
    for e in parsed.entries:
        title = clean_text(e.get("title", ""))
        link = e.get("link", "")
        if not title or not link:
            continue
        desc = clean_text(e.get("summary", ""))
        if source == "Reuters":
            title = re.sub(r"\s+-\s+Reuters$", "", title)
            desc = ""  # Google Haberler aciklamasi sadece link icerir
            # "7844JPY.JPx" gibi tek kelimelik hisse kodu sayfalari haber degil
            if "Stock Price" in title or "| Reuters" in title or " " not in title:
                continue
        pub = e.get("published_parsed") or e.get("updated_parsed")
        pub_iso = datetime(*pub[:6], tzinfo=timezone.utc).isoformat() if pub else None
        items.append({"source": source, "title": title, "url": link, "desc": desc, "published": pub_iso})
    return items


def decode_google_link(url: str) -> str:
    """Google Haberler yonlendirme linkini gercek Reuters adresine cevirir (archive linki icin)."""
    try:
        from googlenewsdecoder import gnewsdecoder

        res = gnewsdecoder(url, interval=1)
        if res.get("decoded_url"):
            return res["decoded_url"]
    except Exception as exc:
        print(f"[uyari] Google link cozulemedi: {exc}", file=sys.stderr)
    return url


def collect(state: dict, pending: list[dict]) -> list[dict]:
    seen: dict = state.setdefault("seen", {})
    last_digest = datetime.fromisoformat(state["last_digest_at"])
    cutoff = last_digest - timedelta(hours=6)  # gec dusen haberler icin pay
    known_titles = {(p["source"], p["title"].lower()) for p in pending}
    added = 0
    for source, url in FEEDS:
        try:
            items = fetch_feed(source, url)
        except Exception as exc:  # bir akis bozuksa digerleri devam etsin
            print(f"[uyari] {source} akisi alinamadi: {exc}", file=sys.stderr)
            continue
        for it in items:
            key = it["url"].split("?", 1)[0]
            if key in seen or (it["source"], it["title"].lower()) in known_titles:
                continue
            if it["published"] and datetime.fromisoformat(it["published"]) < cutoff:
                continue
            seen[key] = now_utc().isoformat()
            known_titles.add((it["source"], it["title"].lower()))
            if "news.google.com" in it["url"]:
                it["url"] = decode_google_link(it["url"])
            pending.append(it)
            added += 1
    # 5 gunden eski 'seen' kayitlarini sil
    limit = now_utc() - timedelta(days=5)
    state["seen"] = {k: v for k, v in seen.items() if datetime.fromisoformat(v) > limit}
    state["last_fetch"] = now_utc().isoformat()
    print(f"{added} yeni haber eklendi, bekleyen: {len(pending)}")
    return pending


# ---------------------------------------------------------------- gunluk liste

def send_digest(tg: Telegram, state: dict, pending: list[dict]) -> None:
    start = datetime.fromisoformat(state["last_digest_at"]).astimezone(TR)
    end = now_utc().astimezone(TR)
    corporate = [it for it in pending if is_corporate(it)]
    general = [it for it in pending if not is_corporate(it)]

    # Numaralar iki mesajda kesintisiz devam eder (genel 1..N, sirketler N+1..),
    # boylece Telegram'a yazilan numara hangi mesajdan olursa olsun bulunur.
    numbered: dict[str, dict] = {}
    n = 0

    def section(items: list[dict]) -> list[str]:
        nonlocal n
        by_source: dict[str, list[dict]] = {s: [] for s in SOURCE_ORDER}
        for it in items:
            by_source.setdefault(it["source"], []).append(it)
        out = []
        for source, group in by_source.items():
            if not group:
                continue
            group.sort(key=lambda x: x["published"] or "", reverse=True)
            out.append(f"━━ {source} ({len(group)}) ━━")
            for it in group:
                n += 1
                numbered[str(n)] = it
                out.append(f"{n}. {it['title']}")
            out.append("")
        return out

    span = f"{start:%d.%m %H:%M} → {end:%d.%m %H:%M} arası"
    general_lines = [f"📰 Haber listesi · {end:%d.%m.%Y %H:%M}", f"{span} · {len(general)} haber", ""]
    general_lines += section(general) or ["Bu aralıkta yeni haber yok.", ""]
    corp_lines = [f"🏢 Şirketler & Yönetim · {end:%d.%m.%Y %H:%M}", f"{span} · {len(corporate)} haber", ""]
    corp_lines += section(corporate) or ["Bu aralıkta şirket/yönetim haberi yok.", ""]
    if n:
        corp_lines.append("Haberi okumak için numarasını yaz (örn: 5 ya da 3 12 40).")

    # Once listeyi ve durumu kaydet, sonra gonder: gonderim yarida kalirsa
    # kalan parcalar sonraki turda yollanir, liste bastan tekrar gitmez.
    save("digest.json", {"sent_at": end.isoformat(), "items": numbered})
    state["last_digest_at"] = now_utc().isoformat()
    state["last_digest_date"] = end.date().isoformat()
    state["outbox"] = (
        (state.get("outbox") or []) + chunks("\n".join(general_lines)) + chunks("\n".join(corp_lines))
    )
    pending.clear()
    save("state.json", state)
    save("pending.json", pending)
    flush_outbox(tg, state)
    print(f"Liste hazirlandi: {n} haber, gonderilmeyi bekleyen parca: {len(state['outbox'])}")


# ---------------------------------------------------------------- ana akis

def main() -> int:
    tg = Telegram(os.environ["TELEGRAM_TOKEN"], os.environ["TELEGRAM_CHAT_ID"])
    state = load("state.json", {})
    state.setdefault("last_digest_at", (now_utc() - timedelta(hours=24)).isoformat())
    # tek kelimelik hisse kodu "haberlerini" (onceden toplanmis olanlar dahil) at
    pending = [it for it in load("pending.json", []) if " " in it["title"]]

    # 0) Onceki turda yarida kalan liste parcalari varsa once onlari gonder
    flush_outbox(tg, state)

    # 1) Akislari topla
    pending = collect(state, pending)

    # 2) Gunluk liste zamani geldiyse gonder
    now_tr = now_utc().astimezone(TR)
    if now_tr.hour >= DIGEST_HOUR and state.get("last_digest_date") != now_tr.date().isoformat():
        send_digest(tg, state, pending)

    save("state.json", state)
    save("pending.json", pending)
    return 0


if __name__ == "__main__":
    sys.exit(main())
