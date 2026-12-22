import datetime
import email.utils
import html
from html.parser import HTMLParser
import json
import os
import re
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
MAX_TOTAL_ITEMS = 60
MAX_DESC_LEN = 200
MAX_CONTENT_LEN = 1500
URL_PATTERN = re.compile(r"https?://[^\s<>()\"'\]]+")


def log(message: str) -> None:
    print(message, flush=True)


def get_tr_now() -> datetime.datetime:
    tz_tr = datetime.timezone(datetime.timedelta(hours=3))
    return datetime.datetime.now(tz_tr)


def http_get_bytes(url: str, headers: dict | None = None, timeout: int = 30, retries: int = 2) -> bytes:
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    last_error = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=req_headers, method="GET")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:
            last_error = exc
            if attempt < retries:
                time.sleep(2)
    raise RuntimeError(f"GET hatasi ({url}): {last_error}")


def http_post_json(url: str, payload: dict, headers: dict, timeout: int = 30, retries: int = 2) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req_headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
    req_headers.update(headers)
    last_error = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw)
        except Exception as exc:
            last_error = exc
            if attempt < retries:
                time.sleep(2)
    raise RuntimeError(f"POST hatasi ({url}): {last_error}")


def decode_html_bytes(raw: bytes, url: str) -> str:
    if "/eskiler/" in url:
        return raw.decode("windows-1254", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("windows-1254", errors="replace")


class TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.skip_depth = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in {"script", "style", "noscript"}:
            self.skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"script", "style", "noscript"} and self.skip_depth > 0:
            self.skip_depth -= 1
        elif tag.lower() in {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "tr"}:
            self.parts.append(" ")

    def handle_data(self, data: str) -> None:
        if self.skip_depth == 0:
            self.parts.append(data)

    def get_text(self) -> str:
        text = html.unescape("".join(self.parts))
        return re.sub(r"\s+", " ", text).strip()


class ResmiGazeteParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.item_depth = 0
        self.in_link = False
        self.current_href = ""
        self.current_text: list[str] = []
        self.items: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if tag.lower() == "div" and self.item_depth == 0:
            classes = attr_map.get("class", "").split()
            if "fihrist-item" in classes:
                self.item_depth = 1
                return
        if self.item_depth > 0:
            if tag.lower() == "div":
                self.item_depth += 1
            elif tag.lower() == "a" and not self.in_link:
                href = attr_map.get("href", "").strip()
                if href:
                    self.in_link = True
                    self.current_href = href
                    self.current_text = []

    def handle_endtag(self, tag: str) -> None:
        if self.item_depth > 0:
            if tag.lower() == "a" and self.in_link:
                title = re.sub(r"\s+", " ", html.unescape("".join(self.current_text))).strip()
                title = re.sub(r"^[–\-—\s]+", "", title).strip()
                href = self.current_href
                if href.startswith("/"):
                    href = "https://www.resmigazete.gov.tr" + href
                elif not href.startswith("http"):
                    href = "https://www.resmigazete.gov.tr/" + href.lstrip("/")
                if title and href:
                    self.items.append((title, href))
                self.in_link = False
                self.current_href = ""
                self.current_text = []
            elif tag.lower() == "div":
                self.item_depth -= 1

    def handle_data(self, data: str) -> None:
        if self.in_link:
            self.current_text.append(data)


def read_lines(filepath: str) -> list[str]:
    if not os.path.exists(filepath):
        return []
    with open(filepath, "r", encoding="utf-8") as f:
        return [line.strip() for line in f if line.strip() and not line.strip().startswith("#")]


def parse_rss_date(date_str: str, tr_now: datetime.datetime) -> datetime.datetime | None:
    if not date_str:
        return None
    s = date_str.strip()
    try:
        dt = email.utils.parsedate_to_datetime(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(tr_now.tzinfo)
    except Exception:
        pass
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.datetime.strptime(s[:19], fmt[: len(fmt)])
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=tr_now.tzinfo)
            return dt.astimezone(tr_now.tzinfo)
        except Exception:
            continue
    return None


def is_within_24h(dt: datetime.datetime | None, tr_now: datetime.datetime) -> bool:
    if dt is None:
        return True
    diff = tr_now - dt
    return diff <= datetime.timedelta(hours=24, minutes=30) and diff >= datetime.timedelta(days=-1)


def strip_tags(raw: str) -> str:
    parser = TextExtractor()
    parser.feed(raw or "")
    return parser.get_text()


def shorten(text: str, limit: int) -> str:
    clean = re.sub(r"\s+", " ", (text or "")).strip()
    if len(clean) <= limit:
        return clean
    return clean[: limit - 1].rstrip() + "…"


def parse_rss_items(xml_bytes: bytes, source_name: str, tr_now: datetime.datetime, max_items: int, filter_24h: bool = True) -> list[dict]:
    root = ET.fromstring(xml_bytes)
    entries = root.findall(".//item")
    if not entries:
        entries = root.findall(".//{http://www.w3.org/2005/Atom}entry")
    items: list[dict] = []
    for entry in entries:
        title = ""
        link = ""
        pub_date = ""
        desc = ""

        t_el = entry.find("title")
        if t_el is not None and t_el.text:
            title = strip_tags(t_el.text)

        l_el = entry.find("link")
        if l_el is not None:
            link = (l_el.text or l_el.attrib.get("href") or "").strip()

        for tag_name in ("pubDate", "published", "updated", "dc:date"):
            d_el = entry.find(tag_name)
            if d_el is not None and d_el.text:
                pub_date = d_el.text.strip()
                break

        for tag_name in ("description", "summary", "content"):
            c_el = entry.find(tag_name)
            if c_el is not None and c_el.text:
                desc = shorten(strip_tags(c_el.text), MAX_DESC_LEN)
                break

        dt = parse_rss_date(pub_date, tr_now)
        if filter_24h and not is_within_24h(dt, tr_now):
            continue

        date_label = dt.strftime("%d.%m.%Y %H:%M") if dt else (pub_date[:16] or tr_now.strftime("%d.%m.%Y"))
        if title and link:
            items.append({
                "title": title,
                "url": link,
                "date": date_label,
                "source": source_name,
                "description": desc,
            })
        if len(items) >= max_items:
            break
    return items


def fetch_seen_urls(repo: str, token: str) -> set[str]:
    seen: set[str] = set()
    if not repo or not token:
        return seen
    url = f"https://api.github.com/repos/{repo}/issues?state=all&per_page=7"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    }
    raw = http_get_bytes(url, headers=headers, timeout=30, retries=2)
    issues = json.loads(raw.decode("utf-8", errors="replace"))
    for issue in issues:
        body = issue.get("body") or ""
        for match in URL_PATTERN.findall(body):
            seen.add(match.rstrip(").,;"))
    return seen


def extract_gemini_text(response_json: dict) -> str:
    candidates = response_json.get("candidates") or []
    if not candidates:
        return ""
    content = candidates[0].get("content") or {}
    parts = content.get("parts") or []
    texts = [p.get("text", "") for p in parts if isinstance(p, dict) and p.get("text")]
    return "".join(texts).strip()


def call_gemini(prompt: str, api_key: str, primary_model: str, fallback_model: str, status_note: list[str]) -> str:
    models_to_try = [primary_model]
    last_error = None

    for model in models_to_try:
        endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        headers = {"x-goog-api-key": api_key}
        payload = {"contents": [{"parts": [{"text": prompt}]}]}
        for attempt in range(3):
            try:
                res = http_post_json(endpoint, payload, headers=headers, timeout=180, retries=0)
                text = extract_gemini_text(res)
                if not text:
                    raise RuntimeError("Bos Gemini cevabi")
                status_note.append(f"Model: {model}")
                return text
            except Exception as exc:
                last_error = exc
                if attempt < 2:
                    time.sleep(20)

    if fallback_model and fallback_model != primary_model:
        endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{fallback_model}:generateContent"
        headers = {"x-goog-api-key": api_key}
        payload = {"contents": [{"parts": [{"text": prompt}]}]}
        try:
            res = http_post_json(endpoint, payload, headers=headers, timeout=180, retries=0)
            text = extract_gemini_text(res)
            if not text:
                raise RuntimeError("Yedek model bos cevap verdi")
            status_note.append(f"Yedek model: {fallback_model}")
            return text
        except Exception as exc:
            last_error = exc

    raise RuntimeError(f"Gemini hatasi ({primary_model} / {fallback_model}): {last_error}")


def extract_first_json_array(text: str) -> list:
    start = text.find("[")
    if start == -1:
        raise ValueError("JSON dizisi bulunamadi")
    depth = 0
    in_string = False
    escape = False
    for idx in range(start, len(text)):
        ch = text[idx]
        if escape:
            escape = False
            continue
        if ch == "\\":
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return json.loads(text[start : idx + 1])
    raise ValueError("JSON dizisi kapatilmamis")


def fetch_page_text(url: str) -> str:
    raw = http_get_bytes(url, timeout=30, retries=2)
    decoded = decode_html_bytes(raw, url)
    parser = TextExtractor()
    parser.feed(decoded)
    return shorten(parser.get_text(), MAX_CONTENT_LEN)


def send_email(subject: str, markdown_body: str, issue_url: str) -> None:
    gmail_address = os.environ.get("GMAIL_ADDRESS", "").strip()
    gmail_password = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "").strip()
    if not gmail_address or not gmail_password:
        log("Gmail bilgileri eksik, e-posta atlandi.")
        return

    plain_text = f"{markdown_body}\n\nGitHub Issue: {issue_url}"
    html_body = re.sub(r"### (.+)", r"<h3>\1</h3>", html.escape(markdown_body))
    html_body = re.sub(
        r"\[([^\]]+)\]\((https?://[^\s)]+)\)",
        r'<a href="\2">\1</a>',
        html_body,
    )
    html_body = html_body.replace("\n", "<br>\n")
    html_full = (
        "<html><body>"
        f"{html_body}"
        f'<hr><p><a href="{html.escape(issue_url)}">GitHub Issue Bağlantısı</a></p>'
        "</body></html>"
    )

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = gmail_address
    msg["To"] = gmail_address
    msg.attach(MIMEText(plain_text, "plain", "utf-8"))
    msg.attach(MIMEText(html_full, "html", "utf-8"))

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as server:
        server.login(gmail_address, gmail_password)
        server.sendmail(gmail_address, [gmail_address], msg.as_string())
    log("E-posta gonderildi.")


def create_github_issue(repo: str, token: str, owner: str, title: str, body: str) -> str:
    url = f"https://api.github.com/repos/{repo}/issues"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    }
    payload: dict = {"title": title, "body": body}
    if owner:
        payload["assignees"] = [owner]
    res = http_post_json(url, payload, headers=headers, timeout=30, retries=2)
    return res.get("html_url", "")


def main() -> None:
    tr_now = get_tr_now()
    date_iso = tr_now.strftime("%Y-%m-%d")
    date_tr = tr_now.strftime("%d.%m.%Y")
    issue_title = f"Günlük bülten - {date_tr}"

    interests = read_lines("ilgi_alanlari.txt")
    extra_feeds = read_lines("kaynaklar.txt")
    source_status: list[str] = []
    collected: list[dict] = []

    log("Resmî Gazete okunuyor...")
    try:
        rg_url = f"https://www.resmigazete.gov.tr/fihrist?tarih={date_iso}"
        rg_raw = http_get_bytes(rg_url, timeout=30, retries=2)
        rg_html = decode_html_bytes(rg_raw, rg_url)
        rg_parser = ResmiGazeteParser()
        rg_parser.feed(rg_html)
        rg_items = [
            {
                "title": t,
                "url": u,
                "date": date_tr,
                "source": "Resmî Gazete",
                "description": "",
            }
            for t, u in rg_parser.items
        ]
        collected.extend(rg_items)
        source_status.append(f"Resmî Gazete: {len(rg_items)} madde")
        log(f"{len(rg_items)} madde alındı")
    except Exception as exc:
        source_status.append(f"Resmî Gazete: HATA ({exc})")
        log(f"Resmî Gazete atlandi: {exc}")

    log("OGM duyurulari okunuyor...")
    try:
        ogm_url = "https://ogm.meb.gov.tr/meb_iys_dosyalar/xml/rss_duyurular.xml"
        ogm_raw = http_get_bytes(ogm_url, timeout=30, retries=2)
        ogm_items = parse_rss_items(ogm_raw, "OGM", tr_now, max_items=15, filter_24h=True)
        collected.extend(ogm_items)
        source_status.append(f"OGM: {len(ogm_items)} madde")
        log(f"{len(ogm_items)} madde alındı")
    except Exception as exc:
        source_status.append(f"OGM: HATA ({exc})")
        log(f"OGM atlandi: {exc}")

    log("Google Haberler RSS okunuyor...")
    gnews_total = 0
    for interest in interests:
        try:
            q = urllib.parse.quote_plus(f"{interest} when:1d")
            g_url = f"https://news.google.com/rss/search?q={q}&hl=tr&gl=TR&ceid=TR:tr"
            g_raw = http_get_bytes(g_url, timeout=30, retries=2)
            g_items = parse_rss_items(g_raw, "Google Haberler", tr_now, max_items=5, filter_24h=True)
            collected.extend(g_items)
            gnews_total += len(g_items)
        except Exception as exc:
            source_status.append(f"Google Haberler ({interest}): HATA ({exc})")
    source_status.append(f"Google Haberler: {gnews_total} madde")
    log(f"Google Haberler: {gnews_total} madde alındı")

    for feed_url in extra_feeds:
        log(f"Ek RSS okunuyor: {feed_url}...")
        try:
            f_raw = http_get_bytes(feed_url, timeout=30, retries=2)
            f_items = parse_rss_items(f_raw, feed_url, tr_now, max_items=10, filter_24h=True)
            collected.extend(f_items)
            source_status.append(f"{feed_url}: {len(f_items)} madde")
            log(f"{len(f_items)} madde alındı")
        except Exception as exc:
            source_status.append(f"{feed_url}: HATA ({exc})")
            log(f"Ek RSS atlandi: {exc}")

    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    owner = os.environ.get("GITHUB_REPOSITORY_OWNER", "").strip()

    seen_urls: set[str] = set()
    if repo and token:
        try:
            log("Onceki issue baglantilari kontrol ediliyor...")
            seen_urls = fetch_seen_urls(repo, token)
        except Exception as exc:
            log(f"Onceki issue kontrolu atlandi: {exc}")

    unique_items: list[dict] = []
    seen_batch: set[str] = set()
    for item in collected:
        norm_url = item["url"].rstrip(").,;")
        if norm_url in seen_batch or norm_url in seen_urls:
            continue
        seen_batch.add(norm_url)
        item["description"] = shorten(item.get("description", ""), MAX_DESC_LEN)
        unique_items.append(item)
        if len(unique_items) >= MAX_TOTAL_ITEMS:
            break

    status_block = "\n".join(f"- {s}" for s in source_status) or "- Kaynak bilgisi yok"
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    primary_model = os.environ.get("GEMINI_MODEL", "gemini-4-hydrogen").strip() or "gemini-4-hydrogen"
    fallback_model = os.environ.get("GEMINI_FALLBACK_MODEL", "gemini-3.8-flash").strip() or "gemini-3.8-flash"

    if not unique_items:
        body = f"Bugün yeni madde bulunamadı.\n\n### Kaynak durumu\n{status_block}"
        issue_url = create_github_issue(repo, token, owner, issue_title, body) if repo and token else ""
        try:
            send_email(issue_title, body, issue_url)
        except Exception as exc:
            log(f"E-posta hatasi: {exc}")
        return

    candidates_payload = [
        {
            "numara": i + 1,
            "baslik": it["title"],
            "kaynak": it["source"],
            "tarih": it["date"],
            "aciklama": it["description"],
        }
        for i, it in enumerate(unique_items)
    ]

    selection_prompt = (
        "Aşağıdaki ilgi alanlarına göre listedeki maddelerden en ilgili olanları seç.\n"
        "Her ilgi alanı için en fazla 3 madde seç, toplamda en fazla 10 maddeyi geçme.\n"
        "Listede olmayan numara UYDURMA. Yalnızca JSON dizisi döndür:\n"
        '[{"ilgi_alani": "...", "maddeler": [1, 2]}]\n\n'
        f"İlgi alanları:\n{json.dumps(interests, ensure_ascii=False)}\n\n"
        f"Maddeler:\n{json.dumps(candidates_payload, ensure_ascii=False)}"
    )

    model_notes: list[str] = []
    try:
        log("Gemini seçim yapıyor...")
        sel_raw = call_gemini(selection_prompt, gemini_key, primary_model, fallback_model, model_notes)
        selections = extract_first_json_array(sel_raw)
        if not isinstance(selections, list):
            raise ValueError("Secim JSON dizi degil")
    except Exception as exc:
        log(f"Gemini secim hatasi: {exc}")
        plain_list = "\n".join(
            f"- {it['title']} ({it['source']} · {it['date']}) - {it['url']}"
            for it in unique_items[:20]
        )
        fail_body = (
            f"Hata: {exc}\n"
            f"Modeller: {primary_model} / {fallback_model}\n\n"
            f"### Kaynak durumu\n{status_block}\n\n"
            f"### Toplanan başlıklar (ilk 20)\n{plain_list}"
        )
        issue_url = create_github_issue(repo, token, owner, "Gemini'ye ulaşılamadı", fail_body) if repo and token else ""
        try:
            send_email("Gemini'ye ulaşılamadı", fail_body, issue_url)
        except Exception as mail_exc:
            log(f"E-posta hatasi: {mail_exc}")
        return

    time.sleep(5)

    grouped_selection: list[dict] = []
    selected_indices: set[int] = set()
    total_selected = 0

    for entry in selections:
        if not isinstance(entry, dict):
            continue
        interest_name = str(entry.get("ilgi_alani", "")).strip() or "Genel"
        raw_nums = entry.get("maddeler") or []
        valid_nums: list[int] = []
        for n in raw_nums:
            if isinstance(n, int) and 1 <= n <= len(unique_items):
                if n not in valid_nums and total_selected < 10:
                    valid_nums.append(n)
                    selected_indices.add(n)
                    total_selected += 1
                    if len(valid_nums) >= 3:
                        break
        grouped_selection.append({"ilgi_alani": interest_name, "maddeler": valid_nums})

    if not selected_indices:
        body = f"Seçilecek uygun madde bulunamadı.\n\n### Kaynak durumu\n{status_block}"
        issue_url = create_github_issue(repo, token, owner, issue_title, body) if repo and token else ""
        try:
            send_email(issue_title, body, issue_url)
        except Exception as exc:
            log(f"E-posta hatasi: {exc}")
        return

    log(f"{len(selected_indices)} madde için içerik çekiliyor...")
    contents_by_num: dict[int, str] = {}
    for num in sorted(selected_indices):
        item = unique_items[num - 1]
        try:
            text = fetch_page_text(item["url"])
            contents_by_num[num] = text or item["description"] or item["title"]
        except Exception:
            contents_by_num[num] = item["description"] or item["title"]

    summary_items = []
    for grp in grouped_selection:
        items_detail = []
        for num in grp["maddeler"]:
            it = unique_items[num - 1]
            items_detail.append({
                "baslik": it["title"],
                "baglanti": it["url"],
                "kaynak": it["source"],
                "tarih": it["date"],
                "icerik": contents_by_num.get(num, it["description"]),
            })
        summary_items.append({"ilgi_alani": grp["ilgi_alani"], "maddeler": items_detail})

    summary_prompt = (
        "Yalnızca verilen metinlere dayanarak Türkçe bir günlük bülten (Markdown) yaz. Bilgi uydurma.\n"
        "Başlıkları ve bağlantıları aynen koru. Yabancı dildeki haberleri Türkçe özetle.\n"
        "Biçim kuralları:\n"
        "- Her ilgi alanı bir ara başlık olsun (### ...).\n"
        "- Her madde şu satırla başlasın: *[Başlık](bağlantı)* [Kaynak adı] · tarih\n"
        "  Altında 2-3 cümlelik Türkçe özet yaz; son cümle 'bu neden benim için önemli' sorusuna cevap versin.\n"
        "- İçeriği olmayan ilgi alanı için 'Bugün yeni bir şey yok.' yaz.\n\n"
        f"İlgi alanları sırası: {json.dumps(interests, ensure_ascii=False)}\n"
        f"Veri:\n{json.dumps(summary_items, ensure_ascii=False)}"
    )

    try:
        log("Gemini özet hazırlıyor...")
        bulletin = call_gemini(summary_prompt, gemini_key, primary_model, fallback_model, model_notes)
    except Exception as exc:
        log(f"Gemini özet hatasi: {exc}")
        plain_list = "\n".join(
            f"- {unique_items[n - 1]['title']} - {unique_items[n - 1]['url']}"
            for n in sorted(selected_indices)[:20]
        )
        fail_body = (
            f"Hata: {exc}\n"
            f"Modeller: {primary_model} / {fallback_model}\n\n"
            f"### Kaynak durumu\n{status_block}\n\n"
            f"### Seçilen başlıklar\n{plain_list}"
        )
        issue_url = create_github_issue(repo, token, owner, "Gemini'ye ulaşılamadı", fail_body) if repo and token else ""
        try:
            send_email("Gemini'ye ulaşılamadı", fail_body, issue_url)
        except Exception as mail_exc:
            log(f"E-posta hatasi: {mail_exc}")
        return

    model_info = " | ".join(dict.fromkeys(model_notes)) if model_notes else primary_model
    final_body = f"{bulletin}\n\n### Kaynak durumu\n{status_block}\n- {model_info}"

    log("GitHub issue açılıyor...")
    issue_url = create_github_issue(repo, token, owner, issue_title, final_body) if repo and token else ""
    if issue_url:
        log(f"Issue acildi: {issue_url}")

    try:
        send_email(issue_title, final_body, issue_url)
    except Exception as exc:
        log(f"E-posta gonderilemedi: {exc}")


if __name__ == "__main__":
    main()
