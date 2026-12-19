"""
apps/growth_os/services/scraper.py
Ethical, rate-limited career page and vacancy inspector for Kodafriq GrowthOS.
Discovers healthcare job openings, extracts required coding/billing skills,
and updates hiring signals.
"""
import re
import logging
import warnings
from urllib.parse import urljoin, urlparse, urlunparse
import requests
try:
    import urllib3
except ImportError:
    urllib3 = None
try:
    from bs4 import BeautifulSoup
except ImportError:
    BeautifulSoup = None
from django.utils import timezone
from apps.growth_os.models import EmployerLead, LeadContact, HiringSignal, CRMActivity, normalize_company_domain
from apps.growth_os.services.connectors.base import is_third_party_board_url
from apps.growth_os.services.intent import calculate_lead_intent_score
from apps.growth_os.services.matcher import compute_lead_reverse_matches

logger = logging.getLogger(__name__)

THIRD_PARTY_BOARD_DOMAINS = (
    'remotive.com', 'arbeitnow.com', 'jobicy.com', 'himalayas.app',
    'remoteok.com', 'linkedin.com', 'indeed.com', 'glassdoor.com',
    'ziprecruiter.com', 'wellfound.com', 'weworkremotely.com', 'flexjobs.com',
    'jooble.org', 'adzuna.com', 'careerjet.com', 'talentwelove.com',
)

DEFAULT_SCRAPE_HEADERS = {
    'User-Agent': (
        'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
        'AppleWebKit/537.36 (KHTML, like Gecko) '
        'Chrome/124.0.0.0 Safari/537.36 (Kodafriq-GrowthOS/2.0)'
    ),
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
    'Accept-Language': 'en-US,en;q=0.9',
}

IGNORED_EMAIL_DOMAINS = (
    'example.com', 'example.org', 'domain.com', 'email.com', 'sentry.io',
    'wixpress.com', 'squarespace.com', 'wordpress.org', 'schema.org',
    'w3.org', 'cloudflare.com', 'googleapis.com', 'gravatar.com', 'wix.com',
)
IGNORED_EMAIL_EXTS = ('.png', '.jpg', '.jpeg', '.gif', '.svg', '.webp', '.css', '.js', '.ico', '.woff')

CAREER_LINK_KEYWORDS = (
    'career', 'careers', 'jobs', 'hiring', 'openings', 'vacancies',
    'join-us', 'join-our-team', 'work-with-us', 'positions', 'opportunities',
)
ATS_HOST_HINTS = (
    'boards.greenhouse.io', 'job-boards.greenhouse.io', 'jobs.lever.co',
    'apply.workable.com', 'bamboohr.com', 'ashbyhq.com', 'smartrecruiters.com',
    'recruitee.com', 'personio.de', 'personio.com', 'myworkdayjobs.com', 'icims.com',
)
CONTACT_LINK_KEYWORDS = (
    'contact', 'contact-us', 'contactus', 'get-in-touch', 'reach-us', 'talk-to-us',
    'about', 'about-us', 'aboutus', 'company', 'who-we-are', 'team', 'leadership',
    'imprint', 'impressum', 'support', 'connect',
)

EMAIL_REGEX = re.compile(r'\b[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,12}\b')
OBFUSCATED_EMAIL_REGEX = re.compile(
    r'\b([a-zA-Z0-9._%+\-]+)\s*(?:\[at\]|\(at\)|\bat\b)\s*([a-zA-Z0-9.\-]+)\s*(?:\[dot\]|\(dot\)|\bdot\b)\s*([a-zA-Z]{2,10})\b',
    re.IGNORECASE,
)
CFEMAIL_HREF_REGEX = re.compile(r'/cdn-cgi/l/email-protection#([0-9a-fA-F]+)')
PHONE_REGEX = re.compile(
    r'(?:\+\d{1,3}[\s.\-()]*)?(?:\(?\d{2,4}\)?[\s.\-]+)\d{3,4}[\s.\-]\d{3,5}(?:[\s.\-]\d{1,4})?'
)
INTL_COMPACT_PHONE_REGEX = re.compile(r'(?<!\d)(?:\+\d{1,3}[\s.\-]?(?:\(\d+\)[\s.\-]?)?[\d\s.\-()]{7,18}\d)(?!\d)')
JSON_LD_PHONE_KEY_RE = re.compile(r'"telephone"\s*:\s*"([^"]{7,35})"')
JSON_LD_EMAIL_KEY_RE = re.compile(r'"email"\s*:\s*"([^"@\s]+@[^"\s]+\.[a-zA-Z]{2,12})"')

MAX_DIRECT_ROLES_PER_SCAN = 6

SOCIAL_PLATFORMS = (
    ('linkedin', re.compile(r'(?:^|\.)linkedin\.com/(?:company|school|in)/[A-Za-z0-9._\-/%]+', re.I), ('/share', '/feed/', '/learning/')),
    ('twitter', re.compile(r'(?:^|\.)(?:twitter\.com|x\.com)/[A-Za-z0-9_]{2,50}', re.I), ('/intent/', '/share', '/search', '/home', '/hashtag')),
    ('facebook', re.compile(r'(?:^|\.)(?:facebook\.com|fb\.com)/[A-Za-z0-9.\-_/]{2,80}', re.I), ('/sharer', '/tr?', '/plugins/', '/dialog/')),
    ('instagram', re.compile(r'(?:^|\.)instagram\.com/[A-Za-z0-9._]{2,50}', re.I), ('/p/', '/reel/', '/explore/', '/accounts/')),
    ('youtube', re.compile(r'(?:^|\.)youtube\.com/(?:@[A-Za-z0-9._\-]+|c/[A-Za-z0-9._\-]+|channel/[A-Za-z0-9._\-]+|user/[A-Za-z0-9._\-]+)', re.I), ('/watch', '/embed/')),
    ('github', re.compile(r'(?:^|\.)github\.com/[A-Za-z0-9._\-]{2,50}', re.I), ('/topics/', '/explore', '/features', '/pricing', '/login')),
)

# Healthcare job title patterns mapped to RoleCategory
ROLE_PATTERNS = [
    # Healthcare Operations
    (
        HiringSignal.RoleCategory.MEDICAL_CODER,
        re.compile(r'\b(?:senior\s+|lead\s+|remote\s+)?(?:inpatient|outpatient|clinical|medical|hcc|risk\s+adjustment|emergency|drg)?\s*(?:medical\s+)?(?:coding\s+specialist|coder|coding\s+auditor)\b', re.IGNORECASE)
    ),
    (
        HiringSignal.RoleCategory.MEDICAL_BILLER,
        re.compile(r'\b(?:senior\s+|lead\s+|remote\s+)?(?:medical|healthcare|physician|hospital|dental|claims)?\s*(?:biller|billing\s+specialist|billing\s+coordinator|billing\s+analyst)\b', re.IGNORECASE)
    ),
    (
        HiringSignal.RoleCategory.AR_SPECIALIST,
        re.compile(r'\b(?:senior\s+|lead\s+|remote\s+)?(?:accounts\s+receivable|a/?r|denial(?:s)?|collections?)\s*(?:specialist|analyst|representative|coordinator)\b', re.IGNORECASE)
    ),
    (
        HiringSignal.RoleCategory.RCM_SPECIALIST,
        re.compile(r'\b(?:senior\s+|lead\s+|remote\s+)?(?:revenue\s+cycle|rcm)\s*(?:specialist|analyst|manager|coordinator|operations\s+specialist)\b', re.IGNORECASE)
    ),
    (
        HiringSignal.RoleCategory.AUDITOR,
        re.compile(r'\b(?:senior\s+|lead\s+|remote\s+)?(?:clinical\s+documentation|cdi|drg|coding\s+compliance)\s*(?:auditor|specialist|analyst)\b', re.IGNORECASE)
    ),

    # Information Technology, Software & Engineering
    (
        HiringSignal.RoleCategory.SOFTWARE_ENGINEER,
        re.compile(r'\b(?:senior\s+|lead\s+|remote\s+|principal\s+|staff\s+)?(?:fullstack|full[\s\-]?stack|frontend|front[\s\-]?end|backend|back[\s\-]?end|software|web|python|react|node|django|mobile|flutter|api)\s*(?:engineer|developer|programmer|architect)\b', re.IGNORECASE)
    ),
    (
        HiringSignal.RoleCategory.DEVOPS_CLOUD,
        re.compile(r'\b(?:senior\s+|lead\s+|remote\s+|principal\s+)?(?:devops|cloud|sre|site\s+reliability|infrastructure|aws|azure|gcp|platform|solutions?|enterprise|technical)\s*(?:engineer|architect|specialist)\b', re.IGNORECASE)
    ),
    (
        HiringSignal.RoleCategory.CYBERSECURITY,
        re.compile(r'\b(?:senior\s+|lead\s+|remote\s+)?(?:cybersecurity|information\s+security|infosec|security|soc|penetration\s+tester|incident\s+response)\s*(?:analyst|engineer|specialist|auditor|architect)\b', re.IGNORECASE)
    ),
    (
        HiringSignal.RoleCategory.DATA_AI,
        re.compile(r'\b(?:senior\s+|lead\s+|remote\s+|principal\s+)?(?:data|business\s+intelligence|bi|analytics|machine\s+learning|generative\s+ai|genai|mlops|llm|ai|ml)\s*(?:engineer|analyst|scientist|architect)\b', re.IGNORECASE)
    ),
    (
        HiringSignal.RoleCategory.IT_SUPPORT,
        re.compile(r'\b(?:senior\s+|lead\s+|remote\s+)?(?:it\s+support|helpdesk|systems?\s+admin(?:istrator)?|desktop\s+support|technical\s+support)\s*(?:specialist|engineer|analyst|technician)?\b', re.IGNORECASE)
    ),
    (
        HiringSignal.RoleCategory.QA_ENGINEER,
        re.compile(r'\b(?:senior\s+|lead\s+|remote\s+)?(?:qa|quality\s+assurance|test|software\s+test)\s*(?:engineer|analyst|tester|automation\s+engineer)\b', re.IGNORECASE)
    ),

    # Finance, Accounting & Business Operations
    (
        HiringSignal.RoleCategory.ACCOUNTANT,
        re.compile(r'\b(?:senior\s+|lead\s+|remote\s+)?(?:staff\s+)?(?:accountant|bookkeeper|accounting\s+specialist|controller|accounts\s+payable|payroll\s+specialist)\b', re.IGNORECASE)
    ),
    (
        HiringSignal.RoleCategory.FINANCIAL_ANALYST,
        re.compile(r'\b(?:senior\s+|lead\s+|remote\s+)?(?:financial|finance|risk|compliance)\s*(?:analyst|specialist|manager|auditor)\b', re.IGNORECASE)
    ),
    (
        HiringSignal.RoleCategory.CUSTOMER_SUPPORT,
        re.compile(r'\b(?:(?:head|director|vp)\s+of\s+)?(?:senior\s+|lead\s+|remote\s+)?(?:customer\s+support|customer\s+success|client\s+operations|call\s+center)(?:\s+(?:representative|agent|specialist|lead|manager|director|coordinator))?\b', re.IGNORECASE)
    ),
]

# Universal cross-sector technical & operational skill keywords
SKILL_KEYWORDS = [
    # Healthcare Operations & Medical Coding
    'ICD-10', 'ICD-10-CM', 'ICD-10-PCS', 'CPT', 'HCPCS', 'DRG', 'HCC',
    'Epic', 'Cerner', 'Meditech', 'Athenahealth', 'eClinicalWorks', 'NextGen',
    'AAPC', 'AHIMA', 'CPC', 'CCS', 'RHIA', 'RHIT',
    'Denial Management', 'Prior Authorization', 'AR Follow-Up', 'Appeals',
    'Charge Capture', 'Claim Scrubbing', 'Clearinghouse', 'EDI 837', 'EDI 835',

    # Information Technology & Software Engineering
    'Python', 'Django', 'FastAPI', 'Flask', 'React', 'Vue', 'Angular', 'Next.js',
    'Node.js', 'TypeScript', 'JavaScript', 'Java', 'Spring Boot', 'Go', 'Golang',
    'Rust', 'C#', '.NET', 'PHP', 'Laravel', 'Flutter', 'React Native', 'REST API',
    'GraphQL', 'Tailwind', 'HTML5', 'CSS3', 'Solution Architecture', 'System Design',

    # Cloud, DevOps & Systems
    'AWS', 'Azure', 'Google Cloud', 'GCP', 'Docker', 'Kubernetes', 'Terraform',
    'Ansible', 'CI/CD', 'GitHub Actions', 'GitLab', 'Linux', 'Ubuntu', 'Bash',
    'Microservices', 'Serverless', 'Kafka', 'RabbitMQ',

    # Cybersecurity & Infrastructure
    'Cybersecurity', 'SOC', 'SIEM', 'Penetration Testing', 'Firewall', 'Zero Trust',
    'CompTIA Security+', 'CISSP', 'CEH', 'ISO 27001', 'Active Directory', 'Incident Response',
    'Vulnerability Assessment', 'Data Protection', 'GDPR', 'HIPAA Compliance',

    # Data, Analytics & AI
    'SQL', 'PostgreSQL', 'MySQL', 'MongoDB', 'Redis', 'Snowflake', 'BigQuery',
    'Power BI', 'Tableau', 'Pandas', 'Machine Learning', 'Generative AI', 'GenAI',
    'LLM', 'RAG', 'LangChain', 'NLP', 'Computer Vision', 'MLOps', 'TensorFlow', 'PyTorch',

    # IT Support & Enterprise Operations
    'ServiceNow', 'Jira', 'Confluence', 'Zendesk', 'Office 365', 'ITIL',

    # Finance, Accounting & Business
    'QuickBooks', 'Xero', 'NetSuite', 'SAP', 'GAAP', 'IFRS', 'Financial Modeling',
    'Bookkeeping', 'Accounts Payable', 'Accounts Receivable', 'Payroll', 'CPA', 'ACCA'
]


def extract_skills_from_text(text: str) -> list:
    """Extracts identified technical, operational and domain skill keywords from text."""
    found = []
    text_upper = text.upper()
    for kw in SKILL_KEYWORDS:
        pattern = r'\b' + re.escape(kw.upper()) + r'\b'
        if re.search(pattern, text_upper):
            found.append(kw)
    return list(dict.fromkeys(found))


def _is_valid_email(email: str) -> bool:
    clean = (email or '').strip().lower()
    if not clean or '@' not in clean or len(clean) > 120:
        return False
    if any(clean.endswith(ext) for ext in IGNORED_EMAIL_EXTS):
        return False
    domain_part = clean.split('@', 1)[1]
    if any(bad in domain_part for bad in IGNORED_EMAIL_DOMAINS):
        return False
    return '.' in domain_part


def _normalize_phone(raw: str) -> str:
    candidate = re.sub(r'^tel:\s*', '', (raw or '').strip(), flags=re.I)
    candidate = re.sub(r'\s+', ' ', candidate).strip(' .,;|/')
    digits = re.sub(r'\D', '', candidate)
    if len(digits) < 8 or len(digits) > 15:
        return ''
    # Reject repetitive numbers or year ranges like 2020-2026
    if len(set(digits)) <= 2:
        return ''
    if re.fullmatch(r'(?:19|20)\d{2}[\s.\-](?:19|20)\d{2}', candidate):
        return ''
    return candidate[:60]


def _clean_social_url(href: str) -> str:
    parsed = urlparse(href.strip())
    if not parsed.scheme:
        parsed = urlparse('https://' + href.strip().lstrip('/'))
    clean_path = parsed.path.rstrip('/')
    return urlunparse((parsed.scheme or 'https', parsed.netloc.lower(), clean_path, '', '', ''))


def _rank_email(email: str, company_domain: str = '') -> tuple:
    local, dom = email.lower().split('@', 1)
    score = 0
    if company_domain and (dom == company_domain or dom.endswith('.' + company_domain)):
        score += 50
    for idx, prefix in enumerate(('careers', 'jobs', 'talent', 'recruiting', 'hr', 'hiring', 'info', 'contact', 'hello', 'sales')):
        if local.startswith(prefix):
            score += 30 - idx
            break
    if 'noreply' in local or 'no-reply' in local or 'donotreply' in local:
        score -= 40
    return (-score, len(email), email.lower())


def _decode_cfemail(hex_str: str) -> str:
    """Decodes Cloudflare email-protection XOR hex strings present in HTML."""
    try:
        clean_hex = re.sub(r'[^0-9a-fA-F]', '', hex_str or '')
        if len(clean_hex) < 4:
            return ''
        key = int(clean_hex[:2], 16)
        chars = [chr(int(clean_hex[i:i + 2], 16) ^ key) for i in range(2, len(clean_hex), 2)]
        return ''.join(chars).strip()
    except Exception:
        return ''


def _add_phone(raw_val: str, phones: list, seen_phone_digits: set):
    phone_val = _normalize_phone(raw_val)
    if not phone_val:
        return
    digits = re.sub(r'\D', '', phone_val)
    if digits not in seen_phone_digits:
        seen_phone_digits.add(digits)
        phones.append(phone_val)


def _walk_json_ld(node, emails: set, phones: list, seen_phone_digits: set, social_links: dict):
    if isinstance(node, dict):
        for k, v in node.items():
            kl = str(k).lower()
            if kl == 'email' and isinstance(v, str):
                clean_em = v.replace('mailto:', '').strip()
                if _is_valid_email(clean_em):
                    emails.add(clean_em.lower())
            elif kl in ('telephone', 'phone') and isinstance(v, str):
                _add_phone(v, phones, seen_phone_digits)
            elif kl == 'sameas':
                urls = v if isinstance(v, list) else [v]
                for u in urls:
                    if isinstance(u, str):
                        parsed = urlparse(u.strip())
                        host_and_path = f"{parsed.netloc.lower()}{parsed.path}"
                        for key, pattern, excluded_parts in SOCIAL_PLATFORMS:
                            if pattern.search(host_and_path) and not any(ex in u.lower() for ex in excluded_parts):
                                social_links.setdefault(key, _clean_social_url(u))
                                break
            elif isinstance(v, (dict, list)):
                _walk_json_ld(v, emails, phones, seen_phone_digits, social_links)
    elif isinstance(node, list):
        for item in node:
            _walk_json_ld(item, emails, phones, seen_phone_digits, social_links)


def extract_website_contacts_from_soup(soup, base_url: str, company_domain: str = '') -> dict:
    """
    Extracts phones, emails, social media profiles, career page links, and
    contact/about page URLs from full HTML BEFORE stripping header/nav/footer.
    Inspects anchors, Cloudflare cfemail obfuscation, footer elements, JSON-LD
    structured data, meta tags, and visible text across Contact/About/Footer.
    """
    import json as _json

    emails = set()
    phones = []
    seen_phone_digits = set()
    social_links = {}
    career_urls = []
    contact_urls = []

    base_host = urlparse(base_url).netloc.lower().lstrip('www.')
    target_domain = (company_domain or base_host).lower()

    # 1. Inspect JSON-LD structured data scripts BEFORE script decomposition
    for script_tag in soup.find_all('script'):
        s_type = (script_tag.get('type') or '').lower()
        raw_script = script_tag.string or script_tag.get_text() or ''
        if 'ld+json' in s_type and raw_script.strip():
            try:
                parsed_ld = _json.loads(raw_script)
                _walk_json_ld(parsed_ld, emails, phones, seen_phone_digits, social_links)
            except Exception:
                for em in JSON_LD_EMAIL_KEY_RE.findall(raw_script):
                    if _is_valid_email(em):
                        emails.add(em.lower())
                for ph in JSON_LD_PHONE_KEY_RE.findall(raw_script):
                    _add_phone(ph, phones, seen_phone_digits)

    # 2. Inspect meta tags that expose contact emails or phone numbers
    for meta_tag in soup.find_all('meta'):
        m_key = (meta_tag.get('name') or meta_tag.get('property') or '').lower()
        m_val = (meta_tag.get('content') or '').strip()
        if not m_val:
            continue
        if 'email' in m_key and _is_valid_email(m_val):
            emails.add(m_val.lower())
        elif 'phone' in m_key:
            _add_phone(m_val, phones, seen_phone_digits)

    # 3. Inspect elements carrying Cloudflare email protection attribute
    for cf_el in soup.select('[data-cfemail]'):
        decoded = _decode_cfemail(cf_el.get('data-cfemail', ''))
        if _is_valid_email(decoded):
            emails.add(decoded.lower())

    # 4. Inspect all links for mailto:, tel:, Cloudflare email links, socials, contact/about & careers
    for a_tag in soup.find_all('a', href=True):
        href = (a_tag.get('href') or '').strip()
        if not href or href.startswith('#') or href.lower().startswith('javascript:'):
            continue

        href_lower = href.lower()
        anchor_text = a_tag.get_text(' ', strip=True).lower()

        cf_match = CFEMAIL_HREF_REGEX.search(href)
        if cf_match:
            decoded = _decode_cfemail(cf_match.group(1))
            if _is_valid_email(decoded):
                emails.add(decoded.lower())
            continue

        if href_lower.startswith('mailto:'):
            addr = href.split(':', 1)[1].split('?', 1)[0].strip()
            if _is_valid_email(addr):
                emails.add(addr.lower())
            continue

        if href_lower.startswith('tel:'):
            _add_phone(href, phones, seen_phone_digits)
            continue

        abs_url = urljoin(base_url, href)
        parsed = urlparse(abs_url)
        host = parsed.netloc.lower()
        host_and_path = f"{host}{parsed.path}"

        matched_social = False
        for key, pattern, excluded_parts in SOCIAL_PLATFORMS:
            if pattern.search(host_and_path):
                if not any(ex in abs_url.lower() for ex in excluded_parts):
                    if key not in social_links:
                        social_links[key] = _clean_social_url(abs_url)
                matched_social = True
                break
        if matched_social:
            continue

        clean_host = host.lstrip('www.')
        is_same_site = bool(target_domain and (clean_host == target_domain or clean_host.endswith('.' + target_domain)))
        is_ats = any(ats in clean_host for ats in ATS_HOST_HINTS)
        path_lower = parsed.path.lower()

        # Prioritize contact/about URLs ahead of career links unless explicitly a career link
        if is_ats or (
            is_same_site
            and not is_third_party_board_url(abs_url)
            and any(k in path_lower or k in anchor_text for k in CAREER_LINK_KEYWORDS)
        ):
            if abs_url not in career_urls and len(abs_url) <= 300:
                career_urls.append(abs_url)
        elif is_same_site and any(k in path_lower or k in anchor_text for k in CONTACT_LINK_KEYWORDS):
            if abs_url not in contact_urls and len(abs_url) <= 300:
                contact_urls.append(abs_url)

    # Sort contact URLs so explicit Contact pages come first, then About Us / Team / Imprint
    contact_urls.sort(
        key=lambda u: (
            0 if 'contact' in u.lower() else (1 if 'about' in u.lower() else 2),
            len(u),
        )
    )

    # 5. Explicitly scan visible footer text first, then entire page text
    text_soup = BeautifulSoup(str(soup), 'html.parser')
    for hidden in text_soup(['script', 'style', 'noscript']):
        hidden.decompose()

    footer_text = ' '.join(f_tag.get_text(separator=' ', strip=True) for f_tag in text_soup.find_all('footer'))
    full_text = f"{footer_text} {text_soup.get_text(separator=' ', strip=True)}".strip()

    for raw_email in EMAIL_REGEX.findall(full_text):
        if _is_valid_email(raw_email):
            emails.add(raw_email.lower())

    for local_part, dom_name, tld in OBFUSCATED_EMAIL_REGEX.findall(full_text):
        assembled = f"{local_part}@{dom_name}.{tld}".lower()
        if _is_valid_email(assembled):
            emails.add(assembled)

    for raw_phone in PHONE_REGEX.findall(full_text):
        _add_phone(raw_phone, phones, seen_phone_digits)
    for raw_intl in INTL_COMPACT_PHONE_REGEX.findall(full_text):
        _add_phone(raw_intl, phones, seen_phone_digits)

    ranked_emails = sorted(emails, key=lambda e: _rank_email(e, target_domain))
    return {
        'phones': phones[:6],
        'emails': ranked_emails[:10],
        'social_links': social_links,
        'career_urls': career_urls[:5],
        'contact_urls': contact_urls[:8],
    }


def _safe_get(url: str, timeout: int = 5):
    """Performs HTTP GET verifying TLS first, falling back cleanly without noisy TLS warnings on misconfigured hosts."""
    req_timeout = (min(4, timeout), timeout) if isinstance(timeout, (int, float)) else timeout
    try:
        return requests.get(
            url,
            headers=DEFAULT_SCRAPE_HEADERS,
            timeout=req_timeout,
            allow_redirects=True,
        )
    except requests.exceptions.SSLError:
        with warnings.catch_warnings():
            if urllib3 is not None and hasattr(urllib3, 'exceptions'):
                warnings.simplefilter('ignore', urllib3.exceptions.InsecureRequestWarning)
            return requests.get(
                url,
                headers=DEFAULT_SCRAPE_HEADERS,
                timeout=req_timeout,
                allow_redirects=True,
                verify=False,
            )


def _is_third_party_board(url: str) -> bool:
    if is_third_party_board_url(url):
        return True
    dom = normalize_company_domain(url or '')
    return bool(dom and any(board in dom for board in THIRD_PARTY_BOARD_DOMAINS))


def _fetch_html(url: str, timeout: int = 8) -> tuple[str, str]:
    """Fetches HTML safely and returns (final_url, html_text) or ('', '')."""
    try:
        response = _safe_get(url, timeout=timeout)
        if getattr(response, 'status_code', 0) == 200 and getattr(response, 'text', ''):
            final_url = getattr(response, 'url', None)
            if not isinstance(final_url, str) or not final_url.startswith('http'):
                final_url = url
            return final_url, response.text
    except Exception as e:
        logger.debug(f"HTTP fetch skipped for {url}: {e}")
    return '', ''


def _save_scraped_contacts_to_lead(lead: EmployerLead, contact_info: dict) -> dict:
    """Persists newly discovered phone, email, social links, direct careers_url, and up to 2 LeadContacts."""
    phones = contact_info.get('phones') or []
    raw_emails = contact_info.get('emails') or []
    ranked_emails = sorted(set(raw_emails), key=lambda e: _rank_email(e, lead.domain or ''))
    social_links = contact_info.get('social_links') or {}
    career_urls = [u for u in (contact_info.get('career_urls') or []) if not _is_third_party_board(u)]

    best_phone = phones[0] if phones else ''
    best_email = ranked_emails[0] if ranked_emails else ''
    discovered_careers = career_urls[0] if career_urls else ''

    update_fields = []
    if best_phone and not lead.phone:
        lead.phone = best_phone[:80]
        update_fields.append('phone')
    if best_email and not lead.contact_email:
        lead.contact_email = best_email
        update_fields.append('contact_email')
    if discovered_careers and (not lead.careers_url or _is_third_party_board(lead.careers_url)):
        lead.careers_url = discovered_careers[:200]
        update_fields.append('careers_url')

    existing_socials = dict(lead.social_links or {}) if isinstance(lead.social_links, dict) else {}
    social_changed = False
    for platform, url in social_links.items():
        if url and not existing_socials.get(platform):
            existing_socials[platform] = url
            social_changed = True
    if social_changed:
        lead.social_links = existing_socials
        update_fields.append('social_links')

    lead.last_scraped_at = timezone.now()
    update_fields.append('last_scraped_at')
    lead.save(update_fields=update_fields)

    # Create or enrich LeadContact records for up to top 2 distinct discovered company emails
    for idx, email_addr in enumerate(ranked_emails[:2]):
        existing_contact = lead.contacts.filter(email__iexact=email_addr).first()
        if not existing_contact:
            local_part = email_addr.split('@', 1)[0].lower()
            is_hr = any(k in local_part for k in ('career', 'job', 'talent', 'recruit', 'hr', 'hiring'))
            LeadContact.objects.create(
                lead=lead,
                full_name='Talent Acquisition / HR Desk' if is_hr else (
                    f"{lead.company_name[:55]} Contact Desk" if idx == 0 else f"{lead.company_name[:45]} Info ({local_part[:18]})"
                ),
                job_title='Hiring & Talent Acquisition' if is_hr else 'General / Business Contact',
                email=email_addr,
                phone=best_phone[:50] if best_phone else '',
                linkedin_url=existing_socials.get('linkedin', ''),
                is_primary=(idx == 0 and not lead.contacts.filter(is_primary=True).exists()),
                verification_status=LeadContact.VerificationStatus.UNVERIFIED,
            )

    return {
        'phone': lead.phone,
        'contact_email': lead.contact_email,
        'social_links': existing_socials,
        'careers_url': lead.careers_url,
    }


NON_JOB_LINE_RE = re.compile(
    r'\b(?:solutions?\s+for|services?\s+for|platform\s+for|learn\s+more|read\s+more|about\s+us|'
    r'contact\s+us|our\s+(?:services|team|story|mission|solutions)|privacy\s+policy|terms\s+of|why\s+|'
    r'how\s+to|what\s+is|why\s+(?:you|we|our|they|do|does|hire|use|build)|guide\s+to|'
    r'best\s+practices|should\s+be|which\s+side|things?\s+to\s+know|tips?\s+for|steps?\s+to|'
    r'case\s+stud(?:y|ies)|white\s*paper|e-?book|webinar|blog\s+post|read\s+the\s+article|'
    r'how\s+we|trusted\s+by|built\s+for|designed\s+for|\bvs\.?\b|\bversus\b)\b',
    re.IGNORECASE,
)

ARTICLE_OPENING_RE = re.compile(
    r'^(?:and|or|but|with|for|that|which|how|why|when|what)\s+',
    re.IGNORECASE,
)

ROLE_SUFFIX_NOUN_RE = re.compile(
    r'\b(?:developer|engineer|programmer|architect|coder|biller|auditor|analyst|scientist|'
    r'accountant|bookkeeper|controller|specialist|coordinator|representative|agent|'
    r'administrator|manager|director|lead|head|officer|tester|consultant|technician|'
    r'recruiter|designer)\s*$',
    re.IGNORECASE,
)

JOB_BOARD_PAGE_SIGNALS = (
    'browse all jobs', 'browse remote jobs', 'find remote jobs', 'featured remote jobs',
    'post a job', 'jobs at companies', 'remote companies hiring', 'search thousands of jobs',
)


def is_valid_job_title(text: str) -> bool:
    """
    Validates that a scraped or imported string looks like an authentic job vacancy title
    rather than a blog headline, hiring guide question, or marketing feature bullet.
    """
    clean = re.sub(r'\s+', ' ', (text or '')).strip()
    if not clean or len(clean) > 85 or len(clean) < 4:
        return False
    # Full prose sentences or questions ending with punctuation are not job titles
    if clean.endswith(('.', '?', '!')):
        return False
    if ARTICLE_OPENING_RE.search(clean):
        return False
    if NON_JOB_LINE_RE.search(clean):
        return False
    # Reject prose feature lists such as "Retention, adoption and technical support"
    if ',' in clean and ' and ' in clean.lower() and not ROLE_SUFFIX_NOUN_RE.search(clean):
        return False
    # Reject long blog/paragraph headings (> 11 alphanumeric words)
    if len(re.findall(r'[A-Za-z0-9]+', clean)) > 11:
        return False
    return True


def _is_plausible_job_title_element(el, text: str, page_is_careers: bool) -> bool:
    """Filters out marketing paragraphs/sentences so only authentic vacancy headings/links are extracted."""
    if not is_valid_job_title(text):
        return False
    # On non-career homepages, only inspect headings or explicit job-URL anchors, never generic <p>/<li> blurbs
    if not page_is_careers:
        if el.name in ('p', 'li'):
            return False
        if el.name == 'a':
            href = (el.get('href') or '').lower()
            if not any(k in href for k in ('career', 'job', 'opening', 'position', 'vacancy', 'apply', 'greenhouse', 'lever', 'workable', 'ashby')):
                return False
    return True


def _extract_roles_from_html_pages(pages: list[tuple[str, str, bool]], lead: EmployerLead) -> tuple[list, bool]:
    """
    Extracts direct company vacancies from fetched HTML pages.
    Returns (detected_roles, is_job_board_overload).
    """
    # If dedicated career pages were fetched with content, prefer extracting roles from them rather than marketing homepages
    career_pages = [p for p in pages if p[2]]
    scan_targets = career_pages if career_pages else pages

    detected_roles = []
    seen_titles = set()
    board_signal_hits = 0

    for page_url, html_content, page_is_careers in scan_targets:
        soup = BeautifulSoup(html_content, 'html.parser')
        for tag in soup(['script', 'style', 'nav', 'footer', 'noscript']):
            tag.decompose()

        page_text = soup.get_text(separator=' ', strip=True)
        page_lower = page_text.lower()
        if any(sig in page_lower for sig in JOB_BOARD_PAGE_SIGNALS):
            board_signal_hits += 1

        extracted_page_skills = extract_skills_from_text(page_text)
        candidate_elements = soup.find_all(['h1', 'h2', 'h3', 'h4', 'h5', 'a', 'p', 'li'])

        for el in candidate_elements:
            text = el.get_text(strip=True)
            if not _is_plausible_job_title_element(el, text, page_is_careers):
                continue

            for role_category, regex in ROLE_PATTERNS:
                if regex.search(text):
                    title = re.sub(r'[\r\n\t]+', ' ', text.strip())[:150]
                    norm_title = title.lower()
                    if norm_title not in seen_titles:
                        seen_titles.add(norm_title)
                        job_link = el.get('href') if el.name == 'a' else ''
                        if job_link and not job_link.startswith(('http://', 'https://')):
                            job_link = urljoin(page_url, job_link)
                        detected_roles.append({
                            'title': title,
                            'category': role_category,
                            'skills': extracted_page_skills[:6],
                            'url': job_link or page_url,
                        })
                    break

    distinct_categories = {r['category'] for r in detected_roles}
    is_board_overload = (len(detected_roles) > 12 and len(distinct_categories) >= 4) or (
        board_signal_hits > 0 and len(detected_roles) > 8
    )
    if is_board_overload:
        return [], True

    return detected_roles[:MAX_DIRECT_ROLES_PER_SCAN], False


def inspect_lead_career_page(lead: EmployerLead, target_url: str = None, enrich_contacts: bool = True) -> dict:
    """
    Thoroughly scans an employer's direct website (homepage + footer + Contact +
    About Us + Careers pages) to:
    1) Extract phones, contact/HR emails, and social media profiles across Footer, Contact & About Us pages.
    2) Auto-discover the company's own direct careers / jobs URL (skipping third-party job boards).
    3) Detect focused direct-hire vacancies & skills without importing multi-company job-board feeds.
    """
    if BeautifulSoup is None:
        return {'success': False, 'error': 'beautifulsoup4 is required for career page inspection. Please run pip install -r requirements.txt.'}

    base_root = ''
    if lead.website and not _is_third_party_board(lead.website):
        base_root = lead.website if lead.website.startswith(('http://', 'https://')) else f"https://{lead.website}"
    elif lead.domain and not _is_third_party_board(lead.domain):
        base_root = f"https://{lead.domain}"

    if target_url:
        if _is_third_party_board(target_url):
            url = base_root
        else:
            url = target_url
    elif lead.careers_url and not _is_third_party_board(lead.careers_url):
        url = lead.careers_url
    else:
        url = base_root

    if not url:
        return {'success': False, 'error': 'No direct employer website or careers URL available (skipped third-party job board link).'}

    if not url.startswith('http://') and not url.startswith('https://'):
        url = f"https://{url}"

    html_content = ''
    final_url = url
    try:
        response = _safe_get(url, timeout=6)
        if response.status_code == 200 and response.text:
            html_content = response.text
            resp_u = getattr(response, 'url', None)
            if isinstance(resp_u, str) and resp_u.startswith('http'):
                final_url = resp_u
        elif not target_url and base_root and url.rstrip('/').lower() != base_root.rstrip('/').lower():
            fallback_url = base_root.rstrip('/') + '/careers'
            fu, html_content = _fetch_html(fallback_url, timeout=5)
            if html_content:
                url = fu or fallback_url
                final_url = url
            else:
                fu, html_content = _fetch_html(base_root, timeout=5)
                if html_content:
                    url = fu or base_root
                    final_url = url
    except Exception as e:
        lead.last_scraped_at = timezone.now()
        lead.save(update_fields=['last_scraped_at'])
        logger.info(f"Skipped unreachable site {url} ({type(e).__name__})")
        return {'success': False, 'error': f"Unreachable site {url}: {type(e).__name__}"}

    if not html_content:
        lead.last_scraped_at = timezone.now()
        lead.save(update_fields=['last_scraped_at'])
        return {'success': False, 'error': f"Could not retrieve webpage content from {url}."}

    def _is_career_url(u: str) -> bool:
        path = urlparse(u).path.lower()
        host = urlparse(u).netloc.lower()
        return any(ats in host for ats in ATS_HOST_HINTS) or any(k in path for k in CAREER_LINK_KEYWORDS)

    fetched_pages = [(final_url, html_content, _is_career_url(final_url))]
    full_soup = BeautifulSoup(html_content, 'html.parser')
    contact_bundle = extract_website_contacts_from_soup(full_soup, final_url, lead.domain or '')

    def _merge_contact_info(info: dict):
        for ph in info['phones']:
            if ph not in contact_bundle['phones']:
                contact_bundle['phones'].append(ph)
        for em in info['emails']:
            if em not in contact_bundle['emails']:
                contact_bundle['emails'].append(em)
        for plat, slink in info['social_links'].items():
            contact_bundle['social_links'].setdefault(plat, slink)
        for curl in info['career_urls']:
            if curl not in contact_bundle['career_urls']:
                contact_bundle['career_urls'].append(curl)
        for cturl in info['contact_urls']:
            if cturl not in contact_bundle['contact_urls']:
                contact_bundle['contact_urls'].append(cturl)

    visited = {final_url.rstrip('/').lower(), url.rstrip('/').lower()}

    if enrich_contacts:
        subpages_to_visit = []

        # Step A: Always visit company homepage first if scan started on a /careers subpage (captures site footer & nav links)
        if base_root and base_root.rstrip('/').lower() not in visited:
            f_home, home_html = _fetch_html(base_root, timeout=6)
            home_norm = (f_home or base_root).rstrip('/').lower()
            visited.add(base_root.rstrip('/').lower())
            visited.add(home_norm)
            if home_html:
                fetched_pages.append((f_home or base_root, home_html, False))
                home_soup = BeautifulSoup(home_html, 'html.parser')
                home_info = extract_website_contacts_from_soup(home_soup, f_home or base_root, lead.domain or '')
                _merge_contact_info(home_info)

        # Step B: Queue all discovered Contact, About Us, Team & Imprint pages
        for c_url in contact_bundle['contact_urls']:
            norm_c = c_url.rstrip('/').lower()
            if norm_c not in visited and c_url not in subpages_to_visit:
                subpages_to_visit.append(c_url)

        # Visit up to 3 discovered contact/about pages first
        for sub_url in subpages_to_visit[:3]:
            norm_sub = sub_url.rstrip('/').lower()
            if norm_sub in visited:
                continue
            visited.add(norm_sub)
            f_sub, sub_html = _fetch_html(sub_url, timeout=6)
            if sub_html:
                fetched_pages.append((f_sub or sub_url, sub_html, False))
                sub_soup = BeautifulSoup(sub_html, 'html.parser')
                sub_info = extract_website_contacts_from_soup(sub_soup, f_sub or sub_url, lead.domain or '')
                _merge_contact_info(sub_info)

        # Step C: If phones or emails are still incomplete, probe common standard /contact and /about URLs
        if base_root and (not contact_bundle['phones'] or not contact_bundle['emails']):
            for suffix in ('/contact', '/contact-us', '/about', '/about-us'):
                if len(visited) >= 7:
                    break
                probe_url = base_root.rstrip('/') + suffix
                if probe_url.rstrip('/').lower() in visited:
                    continue
                visited.add(probe_url.rstrip('/').lower())
                f_probe, probe_html = _fetch_html(probe_url, timeout=5)
                if probe_html:
                    fetched_pages.append((f_probe or probe_url, probe_html, False))
                    probe_soup = BeautifulSoup(probe_html, 'html.parser')
                    probe_info = extract_website_contacts_from_soup(probe_soup, f_probe or probe_url, lead.domain or '')
                    _merge_contact_info(probe_info)
                    if contact_bundle['phones'] and contact_bundle['emails']:
                        break

        # Step D: Visit discovered direct /careers page (if not already visited)
        direct_careers = [c for c in contact_bundle['career_urls'] if not _is_third_party_board(c)]
        if direct_careers:
            career_target = direct_careers[0]
            if career_target.rstrip('/').lower() not in visited:
                visited.add(career_target.rstrip('/').lower())
                f_car, career_html = _fetch_html(career_target, timeout=6)
                if career_html:
                    fetched_pages.append((f_car or career_target, career_html, True))
                    car_soup = BeautifulSoup(career_html, 'html.parser')
                    car_info = extract_website_contacts_from_soup(car_soup, f_car or career_target, lead.domain or '')
                    _merge_contact_info(car_info)

    saved_contacts = _save_scraped_contacts_to_lead(lead, contact_bundle)

    detected_roles, is_board_overload = _extract_roles_from_html_pages(fetched_pages, lead)

    # Record or update detected vacancies in database
    created_count = 0
    for role in detected_roles:
        vac, created = HiringSignal.objects.get_or_create(
            lead=lead,
            job_title=role['title'],
            defaults={
                'role_category': role['category'],
                'job_url': role['url'],
                'extracted_skills': role['skills'],
                'days_open': 1,
                'is_active': True,
                'raw_description': f"Discovered via automated web scan of {url} on {timezone.now().strftime('%Y-%m-%d')}."
            }
        )
        if created:
            created_count += 1
        else:
            vac.days_open += 1
            if vac.days_open >= 30:
                vac.is_persistent = True
            vac.is_active = True
            vac.save(update_fields=['days_open', 'is_persistent', 'is_active'])

    # Recalculate Intent Score & Reverse Matches
    new_intent = calculate_lead_intent_score(lead)
    new_fit = compute_lead_reverse_matches(lead)

    # Log CRM Activity
    scanned_paths = [urlparse(p[0]).path or '/' for p in fetched_pages]
    if is_board_overload or detected_roles or saved_contacts['phone'] or saved_contacts['contact_email'] or saved_contacts['social_links']:
        contact_notes = []
        if saved_contacts['phone']:
            contact_notes.append(f"Phone: {saved_contacts['phone']}")
        if saved_contacts['contact_email']:
            contact_notes.append(f"Email: {saved_contacts['contact_email']}")
        if saved_contacts['social_links']:
            contact_notes.append(f"Socials: {', '.join(saved_contacts['social_links'].keys())}")
        contact_summary = " | ".join(contact_notes) if contact_notes else "No new contact metadata"
        board_note = " (Skipped multi-company job-board role flood.)" if is_board_overload else ""
        CRMActivity.objects.create(
            lead=lead,
            activity_type=CRMActivity.ActivityType.NOTE,
            summary=f"Automated scan completed: {len(detected_roles)} direct vacancy signal(s) detected",
            details=(
                f"Scanned pages ({len(fetched_pages)}): {', '.join(scanned_paths[:6])}. "
                f"New vacancies added: {created_count}.{board_note} "
                f"Contacts: {contact_summary}. Hiring Intent: {new_intent}/100, Talent Fit: {new_fit}/100."
            )
        )

    return {
        'success': True,
        'url_scanned': url,
        'pages_scanned_count': len(fetched_pages),
        'pages_scanned': scanned_paths[:6],
        'vacancies_detected': len(detected_roles),
        'new_vacancies_added': created_count,
        'skipped_job_board_flood': is_board_overload,
        'roles': [r['title'] for r in detected_roles],
        'phone': saved_contacts['phone'],
        'contact_email': saved_contacts['contact_email'],
        'social_links': saved_contacts['social_links'],
        'careers_url': saved_contacts['careers_url'],
        'intent_score': new_intent,
        'fit_score': new_fit,
        'priority_tier': lead.priority_tier
    }

