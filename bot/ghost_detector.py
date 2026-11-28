import csv
import json
import os
import re
import threading
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
GHOST_JOBS_CSV = os.path.join(BASE_DIR, "ghost_jobs.csv")
SCAN_HISTORY_CSV = os.path.join(BASE_DIR, "scan_history.csv")
_CSV_LOCK = threading.Lock()

try:
    import lxml.html
except ImportError:
    lxml = None

try:
    import requests
except ImportError:
    requests = None

FREE_EMAIL_DOMAINS = {
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.id",
    "hotmail.com", "outlook.com", "live.com", "ymail.com", "proton.me", "protonmail.com"
}

SCAM_FEE_PATTERNS = [
    r"biaya\s+(?:admin|administrasi|pendaftaran|training|pelatihan|seragam|akomodasi|tes|medical)",
    r"(?:transfer|kirim|bayar)\s+(?:uang|dana|deposit|biaya|tiket)",
    r"rekening\s+pribadi",
    r"(?:upfront|registration|processing|training)\s+fee",
    r"(?:wire\s+transfer|pay\s+in\s+advance|security\s+deposit|buy\s+equipment)",
    r"reimburse\s*(?:tiket|ticket|travel|akomodasi)",
]

SCAM_CHANNEL_PATTERNS = [
    r"(?:interview|wawancara|seleksi|hubungi|chat)\s+(?:hanya\s+)?(?:via|melalui|lewat)\s+(?:telegram|wa\s+pribadi)",
    r"t\.me\/[a-zA-Z0-9_]+",
    r"(?:langsung\s+diterima|tanpa\s+interview|tanpa\s+wawancara|no\s+interview\s+required|instant\s+hiring)",
    r"(?:kerja\s+sampingan\s+like\s+follow|komisi\s+harian\s+jutaan)",
]

VAGUE_OR_HYPE_PATTERNS = [
    r"(?:gaji|penghasilan|income)\s+(?:hingga|up\s+to)?\s*(?:rp\s*)?(?:50|100)\s*juta",
    r"(?:earn|make)\s+\$\d{3,4}\s*(?:per\s+day|daily|a\s+day)",
    r"(?:no\s+experience\s+needed.*high\s+salary|tanpa\s+pengalaman.*gaji\s+tinggi)",
]

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "id-ID,id;q=0.9,en-US;q=0.8,en;q=0.7",
}

PORTAL_MAP = (
    ("linkedin.com", "LinkedIn"),
    ("glints.com", "Glints"),
    ("indeed.com", "Indeed"),
    ("upwork.com", "Upwork"),
    ("dealls.com", "Dealls"),
    ("jobstreet.", "JobStreet"),
    ("kalibrr.com", "Kalibrr"),
    ("glassdoor.", "Glassdoor"),
)


def extract_emails(text: str) -> list[str]:
    if not text:
        return []
    found = re.findall(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}", text)
    unique = []
    for em in found:
        low = em.lower().strip(".,;:)")
        if low not in unique and not any(low.endswith(ext) for ext in (".png", ".jpg", ".jpeg", ".gif")):
            unique.append(low)
    return unique


def _add_reason(reasons, code, points, title_id, title_en, detail_id, detail_en):
    reasons.append({
        "code": code,
        "points": points,
        "title_id": title_id,
        "title_en": title_en,
        "detail_id": detail_id,
        "detail_en": detail_en,
    })


def parse_posting_age_days(text: str) -> int | None:
    if not text:
        return None
    low = text.strip().lower()
    if any(k in low for k in ("today", "just now", "hari ini", "baru saja", "hour", "jam", "minute", "menit")):
        return 0
    m_month = re.search(r"(\d+)\s*\+?\s*(?:months?|mos?|bulan|bln)\b", low)
    if m_month:
        return int(m_month.group(1)) * 30
    m_week = re.search(r"(\d+)\s*\+?\s*(?:weeks?|wks?|minggu|mgg)\b", low)
    if m_week:
        return int(m_week.group(1)) * 7
    m_day = re.search(r"(\d+)\s*\+?\s*(?:days?|hari)\b", low)
    if m_day:
        return int(m_day.group(1))
    m_iso = re.search(r"(\d{4}-\d{2}-\d{2})", text)
    if m_iso:
        try:
            dt = datetime.strptime(m_iso.group(1), "%Y-%m-%d").replace(tzinfo=timezone.utc)
            return max(0, (datetime.now(timezone.utc) - dt).days)
        except ValueError:
            pass
    return None


def analyze_job_posting(
    title: str = "",
    company: str = "",
    description: str = "",
    contact_email: str = "",
    posting_age_days: int | None = None,
    job_url: str = "",
) -> dict:
    score = 100
    reasons = []

    title_clean = (title or "").strip()
    company_clean = (company or "").strip()
    desc_clean = (description or "").strip()
    combined_text = f"{title_clean}\n{company_clean}\n{desc_clean}".lower()

    extracted_emails = extract_emails(f"{contact_email} {desc_clean}")
    primary_email = (contact_email or "").strip().lower() or (extracted_emails[0] if extracted_emails else "")

    if any(re.search(pat, combined_text, re.IGNORECASE) for pat in SCAM_FEE_PATTERNS):
        deduction = 45
        score -= deduction
        _add_reason(
            reasons, "UPFRONT_FEE", -deduction,
            "Indikasi Permintaan Biaya / Transfer",
            "Upfront Fee or Transfer Request Detected",
            "Deskripsi menyebutkan biaya administrasi, deposit, training berbayar, atau penggantian tiket.",
            "Description mentions administrative fees, deposits, paid training, or travel reimbursement.",
        )

    if any(re.search(pat, combined_text, re.IGNORECASE) for pat in SCAM_CHANNEL_PATTERNS):
        deduction = 30
        score -= deduction
        _add_reason(
            reasons, "UNOFFICIAL_CHANNEL", -deduction,
            "Kanal Seleksi Tidak Resmi / Instan",
            "Unofficial Channel or Instant Hiring Claim",
            "Mengarahkan wawancara lewat Telegram/WA pribadi atau menjanjikan diterima tanpa seleksi.",
            "Directs interviews to personal Telegram/WhatsApp or promises instant hiring without screening.",
        )

    if any(re.search(pat, combined_text, re.IGNORECASE) for pat in VAGUE_OR_HYPE_PATTERNS):
        deduction = 20
        score -= deduction
        _add_reason(
            reasons, "UNREALISTIC_PAY", -deduction,
            "Klaim Penghasilan Tidak Wajar",
            "Unrealistic Salary Claim",
            "Menawarkan penghasilan sangat tinggi yang tidak sebanding dengan kualifikasi dasar.",
            "Promises unusually high income inconsistent with entry-level requirements.",
        )

    if primary_email and "@" in primary_email:
        domain = primary_email.split("@")[-1].lower()
        is_free_mail = domain in FREE_EMAIL_DOMAINS
        looks_corporate = any(
            m in company_clean.lower()
            for m in ("pt ", "pt.", "tbk", "inc", "corp", "ltd", "group", "bank", "persero")
        )
        if is_free_mail and looks_corporate:
            deduction = 25
            score -= deduction
            _add_reason(
                reasons, "FREE_EMAIL_CORPORATE", -deduction,
                "Perusahaan Berbadan Hukum Memakai Email Gratis",
                "Corporate Entity Using Free Email Provider",
                f"Perusahaan '{company_clean}' mencantumkan email gratisan ({primary_email}) alih-alih domain resmi.",
                f"Company '{company_clean}' uses a free email ({primary_email}) instead of an official corporate domain.",
            )
        elif is_free_mail:
            deduction = 10
            score -= deduction
            _add_reason(
                reasons, "FREE_EMAIL_GENERIC", -deduction,
                "Kontak Menggunakan Email Gratis",
                "Contact Uses Free Email Domain",
                f"Email kontak ({primary_email}) menggunakan penyedia gratis; pastikan keaslian rekruter.",
                f"Contact email ({primary_email}) uses a free provider; verify recruiter authenticity.",
            )

    if posting_age_days is not None:
        if posting_age_days >= 45:
            deduction = 20
            score -= deduction
            _add_reason(
                reasons, "STALE_POSTING_45D", -deduction,
                f"Indikasi Ghost Job (Tayang {posting_age_days} Hari)",
                f"Ghost Job Signal (Active {posting_age_days} Days)",
                "Lowongan sudah tayang >= 45 hari; berisiko merupakan lowongan pasif / pengumpul CV.",
                "Listing has been open >= 45 days; high likelihood of a stale or pipeline-hoarding post.",
            )
        elif posting_age_days >= 30:
            deduction = 10
            score -= deduction
            _add_reason(
                reasons, "AGING_POSTING_30D", -deduction,
                f"Lowongan Sudah Cukup Lama ({posting_age_days} Hari)",
                f"Aging Job Listing ({posting_age_days} Days)",
                "Lowongan sudah aktif lebih dari 30 hari; periksa apakah posisi masih benar-benar dibuka.",
                "Listing has been active for over 30 days; verify whether hiring is still active.",
            )

    if not company_clean or company_clean.lower() in ("company", "perusahaan", "confidential", "rahasia"):
        deduction = 10
        score -= deduction
        _add_reason(
            reasons, "MISSING_COMPANY", -deduction,
            "Nama Perusahaan Tidak Jelas / Disembunyikan",
            "Missing or Obscured Company Name",
            "Tidak mencantumkan identitas perusahaan yang dapat diverifikasi.",
            "Company identity is missing or obscured, making verification difficult.",
        )

    word_count = len(desc_clean.split())
    if 0 < word_count < 35:
        deduction = 10
        score -= deduction
        _add_reason(
            reasons, "VAGUE_DESCRIPTION", -deduction,
            "Deskripsi Lowongan Terlalu Singkat / Generik",
            "Overly Brief or Generic Job Description",
            f"Deskripsi hanya {word_count} kata tanpa rincian tugas tim atau kualifikasi yang jelas.",
            f"Description is only {word_count} words without clear role responsibilities or team context.",
        )

    is_junior_title = any(k in title_clean.lower() for k in ("fresh graduate", "entry level", "intern", "magang", "junior"))
    exp_match = re.search(r"(\d+)\s*\+?\s*(?:years?|tahun)\s+(?:of\s+)?(?:experience|pengalaman)", combined_text)
    if is_junior_title and exp_match and int(exp_match.group(1)) >= 5:
        req_years = int(exp_match.group(1))
        deduction = 10
        score -= deduction
        _add_reason(
            reasons, "CONTRADICTORY_REQUIREMENT", -deduction,
            "Syarat Pengalaman Kontradiktif",
            "Contradictory Experience Requirement",
            f"Judul mencantumkan posisi pemula, namun deskripsi meminta {req_years}+ tahun pengalaman.",
            f"Title indicates an entry-level role, yet description asks for {req_years}+ years of experience.",
        )

    score = max(0, min(100, score))
    if score >= 80:
        category, label_id, label_en = "SAFE", "Aman / Terindikasi Asli", "Safe / Appears Legitimate"
    elif score >= 50:
        category, label_id, label_en = "GHOST_OR_CAUTION", "Waspada / Indikasi Ghost Job", "Caution / Possible Ghost Job"
    else:
        category, label_id, label_en = "HIGH_RISK_SCAM", "Risiko Tinggi / Indikasi Penipuan", "High Risk / Likely Scam"

    if not reasons:
        _add_reason(
            reasons, "NO_RED_FLAGS", 0,
            "Tidak Ditemukan Tanda Bahaya",
            "No Red Flags Detected",
            "Deskripsi, identitas perusahaan, dan kontak terlihat wajar.",
            "Description, company identity, and contact details appear normal.",
        )

    return {
        "score": score,
        "category": category,
        "label_id": label_id,
        "label_en": label_en,
        "reasons": reasons,
        "extracted": {
            "emails": extracted_emails,
            "posting_age_days": posting_age_days,
            "word_count": word_count,
            "job_url": (job_url or "").strip(),
        },
    }


def detect_portal(url: str) -> str:
    host = urlparse(url).netloc.lower()
    for domain_part, label in PORTAL_MAP:
        if domain_part in host:
            return label
    return host.replace("www.", "") or "Other"


def normalize_job_url(url: str) -> str:
    clean = (url or "").strip()
    if not clean:
        return ""
    if not clean.startswith(("http://", "https://")):
        clean = "https://" + clean
    parsed = urlparse(clean)
    if "linkedin.com" in parsed.netloc.lower():
        qs = parse_qs(parsed.query)
        if "currentJobId" in qs and qs["currentJobId"]:
            job_id = re.sub(r"\D", "", qs["currentJobId"][0])
            if job_id:
                return f"https://www.linkedin.com/jobs/view/{job_id}/"
    return clean


def _strip_html(raw_html: str) -> str:
    if not raw_html:
        return ""
    if lxml is not None:
        try:
            return re.sub(r"\s+", " ", lxml.html.fromstring(raw_html).text_content()).strip()
        except Exception:
            pass
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", raw_html)).strip()


def fetch_and_analyze_url(url: str, timeout: int = 12) -> dict:
    normalized = normalize_job_url(url)
    portal = detect_portal(normalized)
    if not normalized or requests is None or lxml is None:
        return {
            "url": url,
            "normalized_url": normalized,
            "portal": portal,
            "fetch_status": "error",
            "fetch_message_id": "URL kosong atau dependensi requests/lxml belum terpasang.",
            "fetch_message_en": "Empty URL or missing requests/lxml dependency.",
            "score": None,
            "category": "UNVERIFIED",
            "label_id": "Tidak Dapat Diambil Otomatis",
            "label_en": "Could Not Fetch Automatically",
            "reasons": [],
        }

    try:
        resp = requests.get(normalized, headers=DEFAULT_HEADERS, timeout=timeout, allow_redirects=True)
        html = resp.text or ""
        low_html = html.lower()
        doc = lxml.html.fromstring(html)

        title = ""
        company = ""
        description = ""
        posting_age_days = None

        for script in doc.xpath('//script[@type="application/ld+json"]'):
            try:
                data = json.loads((script.text_content() or "").strip())
                items = data if isinstance(data, list) else [data]
                for item in items:
                    if isinstance(item, dict) and ("jobposting" in str(item.get("@type", "")).lower() or "hiringOrganization" in item):
                        title = str(item.get("title") or "").strip()
                        org = item.get("hiringOrganization")
                        company = str(org.get("name") or "").strip() if isinstance(org, dict) else str(org or "").strip()
                        description = _strip_html(str(item.get("description") or ""))
                        posting_age_days = parse_posting_age_days(str(item.get("datePosted") or ""))
                        break
            except Exception:
                continue

        def _first(xps):
            for xp in xps:
                nodes = doc.xpath(xp)
                if nodes:
                    raw = nodes[0].text_content() if hasattr(nodes[0], "text_content") else str(nodes[0])
                    txt = re.sub(r"\s+", " ", raw).strip()
                    if txt:
                        return txt
            return ""

        if not title:
            title = _first(['//h1[contains(@class,"top-card-layout__title")]', '//h1'])
        if not company:
            company = _first(['//*[contains(@class,"topcard__org-name-link")]', '//*[@data-company-name="true"]'])
        if not description:
            description = _first(['//*[contains(@class,"show-more-less-html__markup")]', '//*[@id="jobDescriptionText"]', '//article'])
        if posting_age_days is None:
            posting_age_days = parse_posting_age_days(_first(['//*[contains(@class,"posted-time-ago__text")]', '//time']))

        low_title = title.lower()
        is_challenge = (
            resp.status_code in (403, 429, 999)
            or "just a moment" in low_html
            or "cf-browser-verification" in low_html
            or any(m in low_title for m in ("just a moment", "attention required", "access denied", "cloudflare", "captcha"))
        )
        is_not_found = any(m in low_title for m in ("page not found", "404", "job not found"))

        if is_challenge or is_not_found:
            return {
                "url": url,
                "normalized_url": normalized,
                "portal": portal,
                "fetch_status": "blocked" if is_challenge else "error",
                "fetch_message_id": f"{portal} membatasi akses otomatis atau halaman tidak ditemukan (HTTP {resp.status_code}).",
                "fetch_message_en": f"{portal} blocked automated access or page not found (HTTP {resp.status_code}).",
                "title": "",
                "company": "",
                "posting_age_days": None,
                "score": None,
                "category": "UNVERIFIED",
                "label_id": "Tidak Dapat Diambil Otomatis",
                "label_en": "Could Not Fetch Automatically",
                "reasons": [],
            }

        analysis = analyze_job_posting(
            title=title,
            company=company,
            description=description,
            posting_age_days=posting_age_days,
            job_url=normalized,
        )
        return {
            "url": url,
            "normalized_url": normalized,
            "portal": portal,
            "fetch_status": "ok",
            "title": title,
            "company": company,
            "posting_age_days": posting_age_days,
            **analysis,
        }
    except Exception as exc:
        return {
            "url": url,
            "normalized_url": normalized,
            "portal": portal,
            "fetch_status": "error",
            "fetch_message_id": f"Gagal mengakses {portal}: {exc}",
            "fetch_message_en": f"Failed to reach {portal}: {exc}",
            "score": None,
            "category": "UNVERIFIED",
            "label_id": "Tidak Dapat Diambil Otomatis",
            "label_en": "Could Not Fetch Automatically",
            "reasons": [],
        }


def record_scan_history(
    portal: str,
    title: str,
    company: str,
    job_url: str,
    score: int | None,
    category: str,
):
    with _CSV_LOCK:
        exists = os.path.exists(SCAN_HISTORY_CSV)
        with open(SCAN_HISTORY_CSV, "a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if not exists:
                w.writerow(["Timestamp", "Portal", "Job Title", "Company", "Job URL", "Score", "Category"])
            w.writerow([
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                (portal or "Other").strip(),
                (title or "").strip(),
                (company or "").strip(),
                (job_url or "").strip(),
                "" if score is None else score,
                (category or "UNVERIFIED").strip(),
            ])


def read_scan_history(limit: int = 50) -> list[dict]:
    if not os.path.exists(SCAN_HISTORY_CSV):
        return []
    with _CSV_LOCK:
        with open(SCAN_HISTORY_CSV, "r", newline="", encoding="utf-8") as f:
            items = list(csv.DictReader(f))
    items.reverse()
    return items[:limit]


def clear_scan_history():
    with _CSV_LOCK:
        if os.path.exists(SCAN_HISTORY_CSV):
            os.remove(SCAN_HISTORY_CSV)


def record_ghost_job(
    portal: str,
    title: str,
    company: str,
    job_url: str,
    score: int | None,
    note: str = "",
):
    with _CSV_LOCK:
        exists = os.path.exists(GHOST_JOBS_CSV)
        with open(GHOST_JOBS_CSV, "a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if not exists:
                w.writerow(["Timestamp", "Portal", "Job Title", "Company", "Job URL", "Score", "Note"])
            w.writerow([
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                (portal or "Other").strip(),
                (title or "").strip(),
                (company or "").strip(),
                (job_url or "").strip(),
                "" if score is None else score,
                (note or "").strip(),
            ])


def read_ghost_jobs(limit: int = 100) -> list[dict]:
    if not os.path.exists(GHOST_JOBS_CSV):
        return []
    with _CSV_LOCK:
        with open(GHOST_JOBS_CSV, "r", newline="", encoding="utf-8") as f:
            items = list(csv.DictReader(f))
    items.reverse()
    return items[:limit]


def should_skip_job(
    config: dict,
    title: str = "",
    company: str = "",
    description: str = "",
    posting_age_days: int | None = None,
    job_url: str = "",
    auto_record: bool = True,
) -> tuple[bool, str, dict]:
    """
    Evaluasi apakah lowongan harus dilewati oleh bot berdasarkan Ghost Job & Scam Detector.
    """
    enabled = config.get("enable_ghost_detector", True)
    min_score = int(config.get("min_trust_score", 50))
    analysis = analyze_job_posting(
        title=title,
        company=company,
        description=description,
        posting_age_days=posting_age_days,
        job_url=job_url,
    )
    portal = detect_portal(job_url) if job_url else "Portal"
    score = analysis["score"]

    if auto_record:
        record_scan_history(portal, title, company, job_url, score, analysis["category"])

    if not enabled:
        return False, "", analysis

    if score < min_score:
        top_reason = analysis["reasons"][0]["title_id"] if analysis["reasons"] else analysis["label_id"]
        reason_text = f"Skor {score}/100 < {min_score} ({top_reason})"
        if auto_record:
            record_ghost_job(portal, title, company, job_url, score, f"Auto-Skip: {top_reason}")
        return True, reason_text, analysis
    return False, "", analysis
