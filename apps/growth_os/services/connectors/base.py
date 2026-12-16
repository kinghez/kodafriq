"""
Base Sourcing Connector Class & Shared Normalization Helpers for GrowthOS.
"""
import re
from abc import ABC, abstractmethod
from urllib.parse import urlparse
from apps.growth_os.models import EmployerLead, normalize_company_domain

AGGREGATOR_DOMAINS = (
    'linkedin.com', 'indeed.com', 'indeed.co.uk', 'indeed.ca', 'glassdoor.com', 'glassdoor.co.uk',
    'ziprecruiter.com', 'remotive.com', 'arbeitnow.com', 'jobicy.com', 'himalayas.app', 'remoteok.com',
    'wellfound.com', 'angel.co', 'monster.com', 'careerbuilder.com', 'simplyhired.com',
    'greenhouse.io', 'lever.co', 'workable.com', 'bamboohr.com', 'ashbyhq.com',
    'smartrecruiters.com', 'myworkdayjobs.com', 'icims.com', 'recruitee.com',
    'personio.de', 'personio.com', 'facebook.com', 'twitter.com', 'x.com',
    'instagram.com', 'youtube.com', 'wikipedia.org', 'wikimedia.org',
    'reddit.com', 'quora.com', 'yelp.com', 'dnb.com', 'zoominfo.com', 'crunchbase.com',
    # Job boards, talent marketplaces, freelance networks, and large staffing intermediaries
    'talentwelove.com', 'talent.com', 'remoterocketship.com', 'weworkremotely.com',
    'flexjobs.com', 'workingnomads.com', 'nodesk.co', 'dailyremote.com',
    'toptal.com', 'crossover.com', 'turing.com', 'upwork.com', 'fiverr.com',
    'freelancer.com', 'mercor.com', 'outlier.ai', 'dataannotation.tech',
    'snaphunt.com', 'otta.com', 'hired.com', 'usebraintrust.com', 'braintrust.com',
    'lemon.io', 'arc.dev', 'gun.io', 'roberthalf.com', 'randstad.com', 'adecco.com',
    'manpower.com', 'kellyservices.com', 'michaelpage.com', 'hays.com', 'kforce.com',
    'teksystems.com', 'insightglobal.com', 'aerotek.com', 'zippia.com', 'levels.fyi',
    'jooble.org', 'adzuna.com', 'careerjet.com', 'remote.co', 'dynamitejobs.com',
)

THIRD_PARTY_BOARD_CAREER_HOSTS = (
    'linkedin.com', 'indeed.', 'glassdoor.', 'remotive.com', 'arbeitnow.com',
    'jobicy.com', 'himalayas.app', 'remoteok.com', 'ziprecruiter.com', 'wellfound.com',
    'weworkremotely.com', 'flexjobs.com', 'jooble.', 'adzuna.', 'careerjet.',
)

NON_DIRECT_EMPLOYER_NAME_RE = re.compile(
    r'\b(?:talent\s*(?:we\s*love|marketplace|network|exchange|scout)|'
    r'job\s*board|job\s*portal|career\s*portal|remote\s*jobs|find\s*jobs|'
    r'staffing\s*(?:agency|partners?|solutions|group)|recruitment\s*(?:agency|firm|platform)|'
    r'recruiting\s*(?:agency|firm|platform)|headhunt(?:er|ers|ing)|executive\s*search|'
    r'employment\s*agency|talent\s*agency|job\s*aggregator)\b',
    re.IGNORECASE,
)

NON_DIRECT_SNIPPET_RE = re.compile(
    r'\b(?:post\s+a\s+job|browse\s+(?:all|thousands\s+of)\s+jobs|find\s+remote\s+jobs|'
    r'job\s+aggregator|staffing\s+agency|recruitment\s+marketplace|hire\s+freelancers)\b',
    re.IGNORECASE,
)


def is_third_party_board_url(url: str) -> bool:
    if not url:
        return False
    host = urlparse(url.strip()).netloc.lower().lstrip('www.')
    return any(b in host for b in THIRD_PARTY_BOARD_CAREER_HOSTS)


def is_direct_employer_candidate(company_name: str, domain: str = '', text: str = '') -> bool:
    """
    Returns False for job boards, recruiting marketplaces, freelance exchanges,
    and external staffing intermediaries so GrowthOS only stores direct employers.
    """
    clean_dom = normalize_company_domain(domain or '')
    if clean_dom and any(clean_dom == agg or clean_dom.endswith('.' + agg) for agg in AGGREGATOR_DOMAINS):
        return False
    name_and_dom = f"{(company_name or '').strip()} {clean_dom}".strip()
    if name_and_dom and NON_DIRECT_EMPLOYER_NAME_RE.search(name_and_dom):
        return False
    if text and NON_DIRECT_SNIPPET_RE.search(text):
        return False
    return True

COUNTRY_HINTS = [
    (('united kingdom', 'london', 'manchester', 'birmingham', 'uk ', ', uk', 'england', 'scotland', 'leeds', 'bristol'), 'United Kingdom'),
    (('united states', 'usa', 'u.s.', 'new york', 'texas', 'california', 'florida', 'chicago', 'austin', 'dallas', 'atlanta', 'seattle', 'boston', ', tx', ', ca', ', fl', ', ny', ', il', ', nc'), 'United States'),
    (('canada', 'toronto', 'vancouver', 'montreal', 'ottawa', 'calgary'), 'Canada'),
    (('germany', 'berlin', 'munich', 'frankfurt', 'hamburg', 'cologne', 'deutschland'), 'Germany'),
    (('netherlands', 'amsterdam', 'rotterdam', 'utrecht', 'eindhoven'), 'Netherlands'),
    (('france', 'paris', 'lyon', 'marseille'), 'France'),
    (('ireland', 'dublin', 'cork'), 'Ireland'),
    (('poland', 'warsaw', 'krakow', 'wroclaw'), 'Poland'),
    (('spain', 'madrid', 'barcelona'), 'Spain'),
    (('switzerland', 'zurich', 'geneva'), 'Switzerland'),
    (('nigeria', 'lagos', 'abuja', 'port harcourt', 'ibadan'), 'Nigeria'),
    (('kenya', 'nairobi', 'mombasa'), 'Kenya'),
    (('ghana', 'accra', 'kumasi'), 'Ghana'),
    (('south africa', 'cape town', 'johannesburg', 'durban', 'pretoria'), 'South Africa'),
    (('egypt', 'cairo', 'alexandria'), 'Egypt'),
    (('united arab emirates', 'dubai', 'abu dhabi', 'uae'), 'United Arab Emirates'),
    (('saudi arabia', 'riyadh', 'jeddah'), 'Saudi Arabia'),
    (('india', 'bengaluru', 'bangalore', 'mumbai', 'hyderabad', 'pune', 'chennai', 'delhi', 'noida'), 'India'),
    (('singapore',), 'Singapore'),
    (('australia', 'sydney', 'melbourne', 'brisbane', 'perth'), 'Australia'),
    (('new zealand', 'wellington', 'auckland'), 'New Zealand'),
    (('philippines', 'manila', 'cebu'), 'Philippines'),
    (('europe', 'emea', 'european'), 'Europe / EMEA'),
    (('latam', 'latin america', 'brazil', 'mexico', 'colombia', 'argentina'), 'Latin America'),
    (('apac', 'asia-pacific', 'asia'), 'Asia-Pacific'),
    (('africa',), 'Africa'),
]


def is_worldwide_location(location: str) -> bool:
    clean = (location or '').strip().lower()
    return clean in ('', 'all', 'worldwide', 'global', 'anywhere', 'remote worldwide', 'all markets', 'any')


def infer_country_from_location(location_text: str, fallback: str = 'Worldwide') -> str:
    text = f" {(location_text or '').strip().lower()} "
    if not text.strip():
        return fallback or 'Worldwide'
    for keywords, country_name in COUNTRY_HINTS:
        if any(kw in text for kw in keywords):
            # Prefer specific country match over broad continental/worldwide labels (e.g. "Nigeria, Africa, Worldwide" -> "Nigeria")
            if country_name in ('Europe / EMEA', 'Africa', 'Asia-Pacific', 'Latin America'):
                continent_match = country_name
                break
            return country_name
    else:
        continent_match = ''

    if any(tok in text for tok in ('worldwide', 'anywhere', 'global', 'anywhere in the world')):
        return 'Worldwide'
    if continent_match:
        return continent_match
    return fallback if (fallback and not is_worldwide_location(fallback)) else 'Worldwide'


def classify_industry_vertical(text: str, default: str = EmployerLead.IndustryVertical.RCM_SERVICES) -> str:
    lower = (text or '').lower()
    if any(w in lower for w in ['coder', 'coding', 'icd-10', 'cpt', 'rhia', 'ccs', 'cpc', 'ahima', 'aapc', 'drg', 'hcc']):
        return EmployerLead.IndustryVertical.MEDICAL_CODING
    if any(w in lower for w in ['medical billing', 'biller', 'denial', 'ar follow', 'claim scrubbing', 'prior auth', 'credentialing']):
        return EmployerLead.IndustryVertical.MEDICAL_BILLING
    if any(w in lower for w in ['healthcare bpo', 'health bpo', 'clinical staffing', 'medical transcription', 'telehealth']):
        return EmployerLead.IndustryVertical.HEALTHCARE_BPO
    if any(w in lower for w in ['revenue cycle', 'rcm', 'healthcare', 'hospital', 'clinic', 'medical', 'health tech', 'healthtech', 'pharma']):
        return EmployerLead.IndustryVertical.RCM_SERVICES
    if any(w in lower for w in ['cyber', 'infosec', 'soc analyst', 'penetration', 'devsecops', 'zero trust', 'security engineer']):
        return EmployerLead.IndustryVertical.IT_CYBERSECURITY
    if any(w in lower for w in ['devops', 'sre', 'site reliability', 'cloud', 'aws', 'azure', 'gcp', 'kubernetes', 'terraform', 'platform engineer']):
        return EmployerLead.IndustryVertical.IT_CLOUD_DEVOPS
    if (
        re.search(r'(?<![a-z0-9])(ai|ml|llm|rpa|genai|rag)(?![a-z0-9])', lower)
        or any(w in lower for w in [
            'ai automation', 'workflow automation', 'artificial intelligence', 'machine learning',
            'generative ai', 'agentic', 'langchain', 'openai', 'data engineer', 'data scientist',
            'analytics', 'snowflake', 'power bi', 'tableau', 'process mining'
        ])
    ):
        return EmployerLead.IndustryVertical.IT_DATA_AI
    if any(w in lower for w in ['qa ', 'quality assurance', 'software test', 'automation test', 'sdet']):
        return EmployerLead.IndustryVertical.IT_QA_TESTING
    if any(w in lower for w in ['it support', 'helpdesk', 'sysadmin', 'systems admin', 'technical support']):
        return EmployerLead.IndustryVertical.IT_HELPDESK_SUPPORT
    if any(w in lower for w in ['software', 'developer', 'engineer', 'frontend', 'backend', 'fullstack', 'python', 'react', 'node', 'java', 'django', 'flutter', 'saas', 'fintech', 'automation']):
        return EmployerLead.IndustryVertical.IT_SOFTWARE_DEV
    if any(w in lower for w in ['accountant', 'accounting', 'bookkeep', 'finance', 'financial', 'cpa', 'acca', 'payroll', 'audit', 'controller', 'ifrs', 'gaap']):
        return EmployerLead.IndustryVertical.FINANCE_ACCOUNTING
    if any(w in lower for w in ['customer support', 'customer success', 'bpo', 'support specialist', 'client operations']):
        return EmployerLead.IndustryVertical.BUSINESS_BPO
    return default


IMPORTANT_SHORT_TOKENS = {'ai', 'ml', 'qa', 'it', 'hr', 'bi', 'ar', 'ui', 'ux', 'go', 'tx', 'uk', 'us', 'ny', 'ca', 'fl'}
SEARCH_STOPWORDS = {
    'and', 'the', 'for', 'with', 'all', 'global', 'worldwide', 'anywhere',
    'company', 'companies', 'firm', 'firms', 'organization', 'organizations',
    'services', 'service', 'solutions', 'solution', 'jobs', 'hiring', 'remote',
}
SEARCH_TOKEN_SYNONYMS = {
    'ai': ('ai', 'artificial intelligence', 'machine learning', 'ml', 'llm', 'generative ai', 'genai', 'agentic', 'openai', 'langchain', 'rag'),
    'automation': ('automation', 'automate', 'automated', 'workflow', 'workflows', 'rpa', 'orchestration', 'robotic process', 'zapier', 'n8n', 'uipath'),
    'rcm': ('rcm', 'revenue cycle'),
    'billing': ('billing', 'biller', 'claims', 'accounts receivable'),
    'coder': ('coder', 'coders', 'coding', 'icd-10', 'cpt'),
    'coders': ('coder', 'coders', 'coding', 'icd-10', 'cpt'),
    'coding': ('coding', 'coder', 'coders', 'icd-10', 'cpt'),
    'texas': ('texas', 'tx'),
    'tx': ('tx', 'texas'),
    'california': ('california', 'ca'),
    'florida': ('florida', 'fl'),
    'uk': ('uk', 'united kingdom', 'london', 'manchester'),
}


def extract_search_tokens(query: str) -> list[str]:
    """Extracts meaningful keywords including 2-letter industry acronyms like AI/ML/QA/IT."""
    raw_parts = re.split(r'[\s,/|&]+', (query or '').lower())
    tokens = []
    seen = set()
    for part in raw_parts:
        tok = re.sub(r'^[^a-z0-9+#]+|[^a-z0-9+#]+$', '', part)
        if not tok or tok in SEARCH_STOPWORDS:
            continue
        if len(tok) < 3 and tok not in IMPORTANT_SHORT_TOKENS:
            continue
        if tok not in seen:
            seen.add(tok)
            tokens.append(tok)
    return tokens


def _token_matches_text(token: str, lower_text: str) -> bool:
    variants = SEARCH_TOKEN_SYNONYMS.get(token, (token,))
    for v in variants:
        if len(v) <= 3:
            if re.search(r'(?<![a-z0-9])' + re.escape(v) + r'(?![a-z0-9])', lower_text):
                return True
        elif ' ' in v:
            if v in lower_text:
                return True
        else:
            if v in lower_text:
                return True
    return False


def query_match_score(searchable_text: str, tokens: list[str], full_query: str = '') -> int:
    """
    Computes strict relevance score (0 means irrelevant and MUST be excluded).
    Requires all tokens for concise 1-2 keyword queries (e.g. 'ai automation',
    'billing Texas') and at least half of tokens for longer queries.
    """
    if not tokens:
        return 75
    lower = (searchable_text or '').lower()
    if not lower.strip():
        return 0

    hits = sum(1 for tok in tokens if _token_matches_text(tok, lower))
    if len(tokens) <= 2:
        min_required = len(tokens)
    else:
        min_required = max(2, (len(tokens) + 1) // 2)

    if hits < min_required:
        return 0

    score = 72 + round((hits / len(tokens)) * 20)
    clean_q = ' '.join(tokens)
    raw_q = (full_query or '').strip().lower()
    if raw_q and raw_q in lower:
        score += 7
    elif clean_q and clean_q in lower:
        score += 5
    return min(99, score)


def extract_company_website_from_html(html_text: str, company_name: str = '') -> tuple[str, str]:
    """
    Finds a real company website URL and domain inside a job description or HTML snippet,
    ignoring job board / social / ATS domains. Returns (website, domain) or ('', '').
    """
    if not html_text:
        return '', ''
    urls = re.findall(r'https?://[A-Za-z0-9.\-_/?=&#+%]+', html_text)
    slug = re.sub(r'[^a-z0-9]', '', (company_name or '').lower())
    candidates = []
    for raw_url in urls:
        clean_url = raw_url.rstrip('.,;:"\')>')
        dom = normalize_company_domain(clean_url)
        if not dom or '.' not in dom:
            continue
        if any(agg in dom for agg in AGGREGATOR_DOMAINS):
            continue
        if any(ext in clean_url.lower() for ext in ('.png', '.jpg', '.jpeg', '.svg', '.gif', '.pdf', '.css', '.js')):
            continue
        parsed = urlparse(clean_url)
        root_site = f"{parsed.scheme or 'https'}://{parsed.netloc}"
        score = 2 if (slug and slug[:5] in dom.replace('.', '')) else 1
        candidates.append((score, root_site, dom))
    if not candidates:
        return '', ''
    candidates.sort(key=lambda x: -x[0])
    _, site, dom = candidates[0]
    return site, dom


LEGAL_ENTITY_SUFFIXES = (
    'incorporated', 'corporation', 'limited', 'gmbh', 'co kg', 'kg',
    'inc', 'llc', 'llp', 'ltd', 'corp', 'plc', 'pty', 'sarl', 'sas',
    'bv', 'nv', 'ag', 'se', 'ug', 'sa', 'sro', 'oy', 'ab', 'aps', 'as',
)


def suggest_company_domain(company_name: str, country: str = '') -> str:
    """Builds a clean domain guess from a company name by stripping legal entity suffixes."""
    cleaned = re.sub(r'[.,/&()\-]+', ' ', (company_name or '').lower()).strip()
    words = cleaned.split()
    while len(words) > 1 and words[-1] in LEGAL_ENTITY_SUFFIXES:
        words.pop()
    slug = re.sub(r'[^a-z0-9]', '', ''.join(words))
    if not slug:
        return ''
    return f"{slug}.com"


def location_matches(candidate_loc: str, requested_location: str) -> bool:
    if is_worldwide_location(requested_location):
        return True
    req = requested_location.strip().lower()
    cand = (candidate_loc or '').strip().lower()
    if not cand or any(w in cand for w in ('worldwide', 'anywhere', 'global', 'remote')):
        return True
    if req in cand:
        return True
    inferred = infer_country_from_location(cand, fallback='').lower()
    return bool(inferred and (req in inferred or inferred in req))


class BaseSourcingConnector(ABC):
    """
    Standard interface for all prospective employer sourcing connectors.
    """
    source_identifier = 'BASE'
    source_label = 'Base Sourcing Connector'

    @abstractmethod
    def search(self, query: str, location: str = "Worldwide", limit: int = 15) -> list[dict]:
        """
        Executes a search query against the channel and returns a list of normalized lead dicts.
        """
        pass

    def normalize_lead(self, raw: dict) -> dict:
        """Ensures every result adheres to the standard GrowthOS lead schema."""
        website = (raw.get('website') or '').strip()
        domain = (raw.get('domain') or '').strip()
        if not domain and website:
            domain = normalize_company_domain(website)

        return {
            'company_name': (raw.get('company_name') or '').strip(),
            'domain': domain,
            'website': website,
            'careers_url': (raw.get('careers_url') or '').strip(),
            'city': (raw.get('city') or '').strip(),
            'country': (raw.get('country') or 'Worldwide').strip(),
            'industry_vertical': raw.get('industry_vertical', EmployerLead.IndustryVertical.RCM_SERVICES),
            'company_size': raw.get('company_size', EmployerLead.CompanySize.SIZE_51_200),
            'snippet': (raw.get('snippet') or '').strip(),
            'source': raw.get('source') or self.source_identifier,
            'job_title': (raw.get('job_title') or '').strip(),
            'job_url': (raw.get('job_url') or '').strip(),
            'phone': (raw.get('phone') or '').strip(),
            'contact_email': (raw.get('contact_email') or '').strip(),
            'social_links': raw.get('social_links') or {},
            'relevance_score': int(raw.get('relevance_score') or 85),
        }
