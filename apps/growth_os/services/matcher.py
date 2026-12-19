"""
apps/growth_os/services/matcher.py
Reverse Talent Matching Engine for Kodafriq GrowthOS.
Matches vetted candidates strictly against employer open vacancies, required skills,
and operational verticals, preventing cross-domain mismatches.
"""
import re
from decimal import Decimal
from django.db.models import Q
from apps.accounts.models import CandidateProfile
from apps.contracts.models import Contract
from apps.growth_os.models import EmployerLead, HiringSignal, TalentReverseMatch


GENERIC_STOPWORDS = {
    'role', 'other', 'operational', 'operations', 'specialist', 'senior', 'junior',
    'lead', 'head', 'manager', 'director', 'associate', 'coordinator',
    'representative', 'agent', 'staff', 'remote', 'full', 'time', 'part', 'work',
    'company', 'team', 'certified', 'experienced', 'professional', 'expert',
    'general', 'service', 'services', 'solution', 'solutions', 'management',
    'level', 'category', 'title', 'hiring', 'seeking', 'looking', 'needed',
    'required', 'skill', 'skills', 'with', 'from', 'that', 'this', 'your',
    'their', 'will', 'have', 'been', 'more', 'than', 'also', 'plus', 'years',
    'experience', 'preferred', 'based', 'position', 'opening', 'vacancy',
    'currently', 'active', 'immediate', 'available', 'ready', 'industry',
    'vertical', 'sector', 'officer', 'executive', 'assistant', 'intern',
    'trainee', 'consultant', 'fulltime', 'hybrid', 'onsite', 'worldwide',
    'global', 'apply', 'posting', 'description', 'principal', 'chief',
    'engineer', 'developer', 'analyst', 'auditor', 'administrator',
    'data', 'deep', 'side', 'which', 'should', 'hire', 'protection',
    'retention', 'adoption', 'technology', 'tech', 'platform', 'system',
    'systems', 'business', 'enterprise', 'digital', 'online', 'modern',
    'scale', 'growth', 'guide',
}

PUBLIC_SHORTLIST_LIMIT = 3

# Canonical domain taxonomy -> distinctive domain keywords/phrases
DOMAIN_KEYWORDS = {
    'healthcare': {
        'medical coding', 'medical coder', 'clinical coding', 'clinical coder',
        'medical billing', 'medical biller', 'revenue cycle', 'rcm', 'icd-10',
        'icd-10-cm', 'icd-10-pcs', 'cpt', 'hcpcs', 'drg', 'ms-drg', 'hcc',
        'cpc', 'ccs', 'rhia', 'rhit', 'aapc', 'ahima', 'hipaa', 'epic',
        'cerner', 'meditech', 'athenahealth', 'eclinicalworks', 'nextgen',
        'denial management', 'prior authorization', 'charge capture',
        'claim scrubbing', 'claims processing', 'clearinghouse', 'edi 837',
        'edi 835', 'ar follow-up', 'payment posting', 'clinical documentation',
        'inpatient coding', 'outpatient coding', 'ambulatory coding', 'healthcare',
        'clinical', 'medical', 'coder', 'biller', 'claims', 'cdi',
        'coding specialist', 'coding auditor',
    },
    'software': {
        'backend', 'frontend', 'fullstack', 'full-stack', 'full stack',
        'software engineer', 'software developer', 'web developer', 'programmer',
        'software architect', 'solution architect', 'solutions architect',
        'enterprise architect', 'technical architect', 'system design',
        'python', 'django', 'fastapi', 'flask', 'react', 'vue', 'angular',
        'next.js', 'nextjs', 'node.js', 'nodejs', 'typescript', 'javascript',
        'java', 'spring boot', 'golang', 'rust', 'c#', '.net', 'php',
        'laravel', 'ruby', 'rails', 'flutter', 'react native', 'rest api',
        'graphql', 'microservices', 'postgresql', 'mysql', 'mongodb', 'redis',
        'git', 'software', 'software coding', 'api', 'kotlin', 'swift',
    },
    'cloud_devops': {
        'devops', 'sre', 'site reliability', 'cloud engineer', 'cloud architect',
        'solution architect', 'solutions architect', 'enterprise architect',
        'platform engineer', 'infrastructure', 'aws', 'azure', 'gcp',
        'google cloud', 'docker', 'kubernetes', 'k8s', 'terraform', 'ansible',
        'ci/cd', 'github actions', 'gitlab', 'linux', 'ubuntu', 'bash',
        'serverless', 'helm', 'prometheus', 'grafana',
    },
    'cybersecurity': {
        'cybersecurity', 'infosec', 'information security', 'soc analyst',
        'siem', 'penetration testing', 'pentest', 'firewall', 'zero trust',
        'comptia security+', 'cissp', 'ceh', 'iso 27001', 'incident response',
        'vulnerability assessment', 'threat intelligence', 'appsec', 'devsecops',
    },
    'data_ai': {
        'data analyst', 'data engineer', 'data scientist', 'business intelligence',
        'analytics', 'sql', 'snowflake', 'bigquery', 'power bi', 'tableau',
        'pandas', 'spark', 'airflow', 'dbt', 'etl', 'machine learning',
        'deep learning', 'generative ai', 'genai', 'mlops', 'nlp', 'rag',
        'langchain', 'openai', 'computer vision', 'tensorflow', 'pytorch',
        'llm', 'ai engineer',
    },
    'it_support': {
        'it support', 'helpdesk', 'help desk', 'technical support', 'sysadmin',
        'systems administrator', 'system administrator', 'desktop support',
        'active directory', 'servicenow', 'itil', 'office 365', 'm365',
        'intune', 'networking', 'troubleshoot',
    },
    'qa': {
        'qa engineer', 'quality assurance', 'software tester', 'test automation',
        'selenium', 'playwright', 'cypress', 'appium', 'sdet', 'manual testing',
        'jira', 'regression testing',
    },
    'finance': {
        'accountant', 'accounting', 'bookkeeper', 'bookkeeping', 'controller',
        'financial analyst', 'financial modeling', 'cpa', 'acca', 'cma',
        'quickbooks', 'xero', 'netsuite', 'sap', 'gaap', 'ifrs',
        'accounts payable', 'payroll', 'tax', 'reconciliation', 'fintech',
        'general ledger', 'treasury',
    },
    'customer_support': {
        'customer support', 'customer success', 'customer service',
        'client success', 'client operations', 'client support',
        'call center', 'contact center', 'zendesk', 'intercom', 'freshdesk',
        'hubspot', 'salesforce', 'crm', 'onboarding', 'retention',
        'account management', 'customer care', 'live chat', 'ticketing',
    },
}

ROLE_CATEGORY_TO_DOMAIN = {
    HiringSignal.RoleCategory.MEDICAL_CODER: 'healthcare',
    HiringSignal.RoleCategory.MEDICAL_BILLER: 'healthcare',
    HiringSignal.RoleCategory.RCM_SPECIALIST: 'healthcare',
    HiringSignal.RoleCategory.AR_SPECIALIST: 'healthcare',
    HiringSignal.RoleCategory.AUDITOR: 'healthcare',
    HiringSignal.RoleCategory.SOFTWARE_ENGINEER: 'software',
    HiringSignal.RoleCategory.DEVOPS_CLOUD: 'cloud_devops',
    HiringSignal.RoleCategory.CYBERSECURITY: 'cybersecurity',
    HiringSignal.RoleCategory.DATA_AI: 'data_ai',
    HiringSignal.RoleCategory.IT_SUPPORT: 'it_support',
    HiringSignal.RoleCategory.QA_ENGINEER: 'qa',
    HiringSignal.RoleCategory.ACCOUNTANT: 'finance',
    HiringSignal.RoleCategory.FINANCIAL_ANALYST: 'finance',
    HiringSignal.RoleCategory.CUSTOMER_SUPPORT: 'customer_support',
}

VERTICAL_TO_DOMAIN = {
    EmployerLead.IndustryVertical.MEDICAL_BILLING: 'healthcare',
    EmployerLead.IndustryVertical.MEDICAL_CODING: 'healthcare',
    EmployerLead.IndustryVertical.RCM_SERVICES: 'healthcare',
    EmployerLead.IndustryVertical.HEALTHCARE_BPO: 'healthcare',
    EmployerLead.IndustryVertical.HOSPITAL_CLINIC: 'healthcare',
    EmployerLead.IndustryVertical.HEALTHCARE_OTHER: 'healthcare',
    EmployerLead.IndustryVertical.IT_SOFTWARE_DEV: 'software',
    EmployerLead.IndustryVertical.IT_CLOUD_DEVOPS: 'cloud_devops',
    EmployerLead.IndustryVertical.IT_CYBERSECURITY: 'cybersecurity',
    EmployerLead.IndustryVertical.IT_DATA_AI: 'data_ai',
    EmployerLead.IndustryVertical.IT_HELPDESK_SUPPORT: 'it_support',
    EmployerLead.IndustryVertical.IT_QA_TESTING: 'qa',
    EmployerLead.IndustryVertical.FINANCE_ACCOUNTING: 'finance',
    EmployerLead.IndustryVertical.FINANCIAL_SERVICES: 'finance',
    EmployerLead.IndustryVertical.BUSINESS_BPO: 'customer_support',
}

# Tightly related domains where skill overlap can validly cross over
ADJACENT_DOMAINS = {
    'software': {'cloud_devops', 'data_ai', 'qa'},
    'cloud_devops': {'software', 'cybersecurity', 'it_support'},
    'data_ai': {'software'},
    'qa': {'software'},
    'cybersecurity': {'cloud_devops', 'it_support'},
    'it_support': {'customer_support', 'cloud_devops', 'cybersecurity'},
    'customer_support': {'it_support'},
    'healthcare': set(),
    'finance': set(),
}

# Known short/symbolic technical tokens worth preserving even if <= 3 chars
SHORT_TECH_TOKENS = {
    'c#', 'go', 'r', 'ai', 'ml', 'bi', 'qa', 'ar', 'drg', 'hcc', 'cpt', 'cpc',
    'ccs', 'rcm', 'cdi', 'aws', 'gcp', 'sql', 'php', 'css', 'api', 'sre',
    'soc', 'ceh', 'cpa', 'sap', 'crm', 'git', 'ios',
}


def _contains_token(text: str, token: str) -> bool:
    """Case-insensitive boundary-aware token match preventing arbitrary substring false positives."""
    if not text or not token:
        return False
    escaped = re.escape(token.strip())
    pattern = r'(?<![A-Za-z0-9_])' + escaped + r'(?![A-Za-z0-9_])'
    return bool(re.search(pattern, text, flags=re.IGNORECASE))


def _infer_domain_hit_counts(text: str) -> dict[str, int]:
    """Counts canonical keyword hits per domain in text."""
    if not text:
        return {}
    hits = {}
    for dom, kws in DOMAIN_KEYWORDS.items():
        count = 0
        for kw in kws:
            if _contains_token(text, kw):
                count += 1
        if count > 0:
            hits[dom] = count
    return hits


def _infer_domains_from_text(text: str) -> set[str]:
    """Detects candidate or vacancy primary domain(s) from canonical keyword hits without leaking weak side-tags."""
    hits = _infer_domain_hit_counts(text)
    if not hits:
        return set()
    max_hits = max(hits.values())
    return {
        dom for dom, cnt in hits.items()
        if cnt >= max(1, max_hits - 1) and (cnt * 2 >= max_hits)
    }


def _are_domains_compatible(cand_domains: set[str], target_domains: set[str]) -> bool:
    if not target_domains or not cand_domains:
        return True
    if target_domains & cand_domains:
        return True
    for td in target_domains:
        if ADJACENT_DOMAINS.get(td, set()) & cand_domains:
            return True
    return False


def _candidate_headline_conflicts_with_domains(headline: str, target_domains: set[str]) -> bool:
    """
    Detects when a candidate's headline explicitly leads with a non-adjacent primary discipline
    (e.g., 'OP/IP Medical Coder (ICD-10-CM / CPT), Medical Billing Specialist, Certified Data Analyst')
    against a non-healthcare employer target, preventing embarrassing cross-domain shortlists.
    """
    if not headline or not target_domains:
        return False
    head_hits = _infer_domain_hit_counts(headline)
    if not head_hits:
        return False

    # Inspect the leading phrase of the headline (before first comma / pipe / slash)
    lead_segment = re.split(r'[,|;/]', headline, maxsplit=1)[0].strip()
    lead_hits = _infer_domain_hit_counts(lead_segment)

    target_total = sum(head_hits.get(td, 0) for td in target_domains)
    for dom, cnt in head_hits.items():
        if dom in target_domains:
            continue
        is_adj = any(dom in ADJACENT_DOMAINS.get(td, set()) for td in target_domains)
        if is_adj:
            continue
        # Reject if candidate's headline clearly has stronger non-adjacent identity (especially healthcare vs tech/finance)
        if cnt > target_total:
            return True
        if dom == 'healthcare' and lead_hits.get('healthcare', 0) > 0 and 'healthcare' not in target_domains:
            return True
    return False


def _extract_meaningful_terms(text: str) -> list[str]:
    """Extracts meaningful non-stopword tokens and domain phrases from a job title or skill list."""
    if not text:
        return []
    found = []
    lower = text.lower()

    # 1. Capture multi-word domain phrases first
    for kws in DOMAIN_KEYWORDS.values():
        for kw in kws:
            if ' ' in kw or '-' in kw or '.' in kw or '/' in kw or '+' in kw or '#' in kw:
                if _contains_token(lower, kw):
                    found.append(kw)

    # 2. Capture meaningful individual tokens (excluding generic HR/role stopwords)
    raw_tokens = re.split(r'[\s,|/;&()\[\]]+', lower)
    for tok in raw_tokens:
        clean = tok.strip('.:!?\'\"')
        if not clean or clean in GENERIC_STOPWORDS:
            continue
        if len(clean) >= 4 or clean in SHORT_TECH_TOKENS:
            found.append(clean)

    return list(dict.fromkeys(found))


def _format_skill_label(token: str) -> str:
    """Formats a matched keyword cleanly for UI pills."""
    upper_tokens = {
        'icd-10', 'icd-10-cm', 'icd-10-pcs', 'cpt', 'hcpcs', 'drg', 'ms-drg',
        'hcc', 'cpc', 'ccs', 'rhia', 'rhit', 'aapc', 'ahima', 'hipaa', 'rcm',
        'cdi', 'ar', 'aws', 'gcp', 'sql', 'api', 'rest api', 'graphql', 'ci/cd',
        'sre', 'soc', 'siem', 'cissp', 'ceh', 'qa', 'sdet', 'cpa', 'acca',
        'gaap', 'ifrs', 'sap', 'crm', 'bi', 'etl', 'llm', 'ai', 'itil', 'php',
        'c#', '.net', 'ios',
    }
    low = token.lower().strip()
    if low in upper_tokens:
        return token.upper()
    return token.title() if len(token) > 3 else token.upper()


def _build_target_spec(lead: EmployerLead, vacancy: HiringSignal = None) -> dict:
    """Builds structured matching specification for a vacancy or lead vertical."""
    if vacancy:
        title = vacancy.job_title or ''
        cat_domain = ROLE_CATEGORY_TO_DOMAIN.get(vacancy.role_category, '')
        title_domains = _infer_domains_from_text(title)
        inferred_from_text = _infer_domains_from_text(
            f"{title} {' '.join(str(s) for s in (vacancy.extracted_skills or []))} {vacancy.raw_description or ''}"
        )
        lead_dom = VERTICAL_TO_DOMAIN.get(lead.industry_vertical, '')
        # Trust explicit job-title domain classification over a stale/default MEDICAL_BILLER role_category
        if title_domains:
            if cat_domain and cat_domain in title_domains:
                target_domains = title_domains | {cat_domain}
            elif cat_domain and cat_domain != 'healthcare':
                target_domains = title_domains | {cat_domain}
            else:
                target_domains = title_domains
        elif cat_domain:
            if cat_domain == 'healthcare' and lead_dom and lead_dom != 'healthcare':
                target_domains = inferred_from_text or {lead_dom}
            else:
                target_domains = {cat_domain}
        elif inferred_from_text:
            target_domains = inferred_from_text
        else:
            target_domains = {lead_dom} if lead_dom else set()

        skill_terms = [str(s).strip().lower() for s in (vacancy.extracted_skills or []) if str(s).strip()]
        # Extract skills from raw description using known domain keywords
        desc_terms = []
        if vacancy.raw_description:
            for dom in (target_domains or DOMAIN_KEYWORDS.keys()):
                for kw in DOMAIN_KEYWORDS.get(dom, ()):
                    if _contains_token(vacancy.raw_description, kw):
                        desc_terms.append(kw)

        title_terms = _extract_meaningful_terms(title)
        all_terms = list(dict.fromkeys(skill_terms + title_terms + desc_terms))

        return {
            'vacancy': vacancy,
            'title': title,
            'domains': target_domains,
            'explicit_skills': list(dict.fromkeys(skill_terms + desc_terms)),
            'title_terms': title_terms,
            'all_terms': all_terms,
        }

    # No active vacancies -> derive from lead industry vertical & notes
    lead_dom = VERTICAL_TO_DOMAIN.get(lead.industry_vertical, '')
    notes_domains = _infer_domains_from_text(lead.notes or '')
    target_domains = ({lead_dom} if lead_dom else set()) | notes_domains
    vertical_label = lead.get_industry_vertical_display()
    vertical_terms = _extract_meaningful_terms(vertical_label)
    domain_kws = []
    for dom in target_domains:
        domain_kws.extend(sorted(DOMAIN_KEYWORDS.get(dom, set())))
    return {
        'vacancy': None,
        'title': vertical_label,
        'domains': target_domains,
        'explicit_skills': [],
        'title_terms': vertical_terms,
        'all_terms': list(dict.fromkeys(vertical_terms + domain_kws[:20])),
    }


def _evaluate_candidate_against_spec(candidate: CandidateProfile, cand_ctx: dict, spec: dict):
    """
    Evaluates a candidate against a single vacancy/lead spec.
    Returns None if candidate fails domain compatibility or lacks genuine skill/role relevance.
    Otherwise returns (score, matched_skills, rationale).
    """
    target_domains = spec['domains']
    cand_domains = cand_ctx['domains']
    structured_text = cand_ctx['structured_text']
    full_text = cand_ctx['full_text']

    # Reject upfront when candidate's own headline clearly centers an unrelated discipline
    if _candidate_headline_conflicts_with_domains(cand_ctx['headline'], target_domains):
        return None

    # 1. Match explicit skills and meaningful job-title terms
    matched_structured = []
    matched_bio_only = []
    for term in spec['all_terms']:
        if not term or term in GENERIC_STOPWORDS:
            continue
        if _contains_token(structured_text, term):
            matched_structured.append(_format_skill_label(term))
        elif _contains_token(cand_ctx['bio'], term):
            # Only trust bio match if term is a recognized technical/domain keyword (not arbitrary single words)
            if term in cand_ctx['recognized_bio_terms']:
                matched_bio_only.append(_format_skill_label(term))

    matched_skills = list(dict.fromkeys(matched_structured + matched_bio_only))[:6]

    # 2. Check domain compatibility
    domain_exact = bool(target_domains and cand_domains and (target_domains & cand_domains))
    domain_adjacent = False
    if not domain_exact and target_domains and cand_domains:
        for td in target_domains:
            if ADJACENT_DOMAINS.get(td, set()) & cand_domains:
                domain_adjacent = True
                break

    # 3. Strict Relevance Gate: prevent cross-domain false positives (e.g., medical coder -> backend developer)
    if target_domains and cand_domains and not domain_exact:
        # Cross-domain candidates only qualify if adjacent with >=1 real skill match, or >=2 direct structured skill matches
        if domain_adjacent:
            if len(matched_structured) < 1 and len(matched_skills) < 2:
                return None
        else:
            if len(matched_structured) < 2:
                return None

    # Require at least one concrete skill/role overlap OR explicit domain match (when vacancy has no specific skill tags)
    has_title_hit = any(_contains_token(structured_text, t) for t in spec['title_terms'])
    if not matched_skills and not (domain_exact and not spec['explicit_skills']):
        return None
    if not domain_exact and not has_title_hit and len(matched_structured) == 0:
        return None

    # 4. Score computation (45.00 .. 98.00)
    score = Decimal('25.00')
    rationale_points = []

    if domain_exact:
        score += Decimal('20.00')
        rationale_points.append(f"Aligned with {spec['title']} domain")
    elif domain_adjacent:
        score += Decimal('10.00')

    # Skill & keyword relevance (up to 35 pts)
    if len(matched_skills) >= 3:
        score += Decimal('35.00')
        rationale_points.append(f"Matches required skills: {', '.join(matched_skills[:3])}")
    elif len(matched_skills) == 2:
        score += Decimal('27.00')
        rationale_points.append(f"Matches required skills: {', '.join(matched_skills[:2])}")
    elif len(matched_skills) == 1:
        score += Decimal('18.00')
        rationale_points.append(f"Matches required role/skill: {matched_skills[0]}")
    else:
        score += Decimal('10.00')
        rationale_points.append("Verified specialist in target vertical")

    # Kodafriq verification & readiness (up to 15 pts)
    if candidate.is_employer_ready:
        score += Decimal('8.00')
        rationale_points.append("Kodafriq Employer-Ready Certified")
    if candidate.is_verified:
        score += Decimal('7.00')
        rationale_points.append("Verified professional credentials")

    # Assessment score weighting (up to 6 pts)
    if candidate.kodafriq_verified_score > 0:
        score += Decimal(str(round(min(6.0, float(candidate.kodafriq_verified_score) * 0.06), 2)))

    # Availability bonus (up to 5 pts)
    if candidate.availability_status == CandidateProfile.Availability.IMMEDIATE:
        score += Decimal('5.00')
        rationale_points.append("Immediately available for deployment")
    elif candidate.availability_status == CandidateProfile.Availability.TWO_WEEKS:
        score += Decimal('2.50')

    # Experience bonus (up to 4 pts)
    if candidate.years_of_experience >= 3:
        score += Decimal('4.00')

    score = min(Decimal('98.00'), max(Decimal('45.00'), score))
    return score, matched_skills, " | ".join(rationale_points) or "Relevant talent match."


def compute_lead_reverse_matches(lead: EmployerLead) -> int:
    """
    Computes reverse talent matches between Kodafriq's available candidate pool and this employer lead.
    Evaluates candidates against each active vacancy (or lead vertical when none exist),
    cleans out mismatched/stale records, and recalculates the lead's talent_fit_score.
    """
    from apps.growth_os.services.scraper import is_valid_job_title
    raw_vacancies = list(lead.vacancies.filter(is_active=True).order_by('-is_persistent', '-days_open', '-created_at'))
    active_vacancies = [v for v in raw_vacancies if is_valid_job_title(v.job_title)]
    specs = [_build_target_spec(lead, v) for v in active_vacancies] if active_vacancies else [_build_target_spec(lead, None)]

    # Exclude candidates actively placed or not looking
    active_contract_cand_ids = set(
        Contract.objects.filter(status=Contract.Status.ACTIVE, candidate_id__isnull=False)
        .values_list('candidate_id', flat=True)
    )

    candidates = (
        CandidateProfile.objects.select_related('user')
        .prefetch_related('skills__skill', 'certifications', 'work_experiences')
        .filter(user__is_active=True)
        .exclude(availability_status=CandidateProfile.Availability.NOT_LOOKING)
        .order_by('-is_employer_ready', '-is_verified', '-kodafriq_verified_score')
    )

    # Preserve manual shortlist flags for candidates who still qualify
    previously_shortlisted_ids = set(
        TalentReverseMatch.objects.filter(lead=lead, is_shortlisted=True)
        .values_list('candidate_id', flat=True)
    )

    all_domain_keywords = set().union(*DOMAIN_KEYWORDS.values())
    qualified_results = []

    for candidate in candidates:
        if candidate.id in active_contract_cand_ids:
            continue

        skill_parts = []
        for cs in candidate.skills.all():
            skill_parts.append(cs.skill.name)
            if cs.skill.code_standard:
                skill_parts.append(cs.skill.code_standard)

        cert_parts = [
            f"{getattr(c, 'certification_name', '')} {getattr(c, 'issuing_organization', '')}".strip()
            for c in candidate.certifications.all()
            if getattr(c, 'certification_name', '') or getattr(c, 'issuing_organization', '')
        ]
        exp_parts = [
            f"{getattr(w, 'job_title', '')}".strip()
            for w in candidate.work_experiences.all()
            if getattr(w, 'job_title', '')
        ]

        headline = candidate.headline or ''
        bio = candidate.bio or ''
        structured_text = " | ".join([headline] + skill_parts + cert_parts + exp_parts)
        full_text = f"{structured_text} | {bio}"

        # Infer candidate domains primarily from structured profile, falling back to bio
        cand_domains = _infer_domains_from_text(structured_text)
        if not cand_domains and bio:
            cand_domains = _infer_domains_from_text(bio)

        recognized_bio_terms = {kw for kw in all_domain_keywords if bio and _contains_token(bio, kw)}

        cand_ctx = {
            'headline': headline,
            'structured_text': structured_text,
            'bio': bio,
            'full_text': full_text,
            'domains': cand_domains,
            'recognized_bio_terms': recognized_bio_terms,
        }

        # Evaluate candidate across all active vacancy specs and keep best-fitting vacancy
        best_eval = None
        best_spec = None
        for spec in specs:
            res = _evaluate_candidate_against_spec(candidate, cand_ctx, spec)
            if res is None:
                continue
            if best_eval is None or res[0] > best_eval[0]:
                best_eval = res
                best_spec = spec

        if best_eval is not None:
            score, matched_skills, rationale = best_eval
            qualified_results.append({
                'candidate': candidate,
                'vacancy': best_spec['vacancy'],
                'score': score,
                'matched_skills': matched_skills,
                'rationale': rationale,
            })

    # Keep top 20 genuinely qualified candidates
    qualified_results.sort(key=lambda item: float(item['score']), reverse=True)
    top_qualified = qualified_results[:20]

    kept_ids = []
    matched_candidate_scores = []

    for item in top_qualified:
        cand = item['candidate']
        vac = item['vacancy']
        is_shortlisted = cand.id in previously_shortlisted_ids

        # Remove duplicate match rows for this candidate on other vacancies of the same lead
        TalentReverseMatch.objects.filter(lead=lead, candidate=cand).exclude(vacancy=vac).delete()

        existing = TalentReverseMatch.objects.filter(lead=lead, candidate=cand, vacancy=vac)
        if existing.count() > 1:
            first = existing.first()
            existing.exclude(pk=first.pk).delete()
            first.match_score = item['score']
            first.matched_skills = item['matched_skills']
            first.matching_rationale = item['rationale']
            first.is_shortlisted = first.is_shortlisted or is_shortlisted
            first.save()
            match_obj = first
        else:
            match_obj, _ = TalentReverseMatch.objects.update_or_create(
                lead=lead,
                candidate=cand,
                vacancy=vac,
                defaults={
                    'match_score': item['score'],
                    'matched_skills': item['matched_skills'],
                    'matching_rationale': item['rationale'],
                    'is_shortlisted': is_shortlisted,
                }
            )
        kept_ids.append(match_obj.id)
        matched_candidate_scores.append(float(item['score']))

    # De-shortlist & zero out unavailable candidates without breaking existing references
    unavailable_existing = TalentReverseMatch.objects.filter(lead=lead).filter(
        Q(candidate__availability_status=CandidateProfile.Availability.NOT_LOOKING)
        | Q(candidate_id__in=active_contract_cand_ids)
    )
    unavailable_existing.update(is_shortlisted=False, match_score=Decimal('0.00'))
    unavailable_existing_ids = list(unavailable_existing.values_list('id', flat=True))

    # Delete stale or non-matching available TalentReverseMatch records for this lead
    TalentReverseMatch.objects.filter(lead=lead).exclude(id__in=kept_ids + unavailable_existing_ids).delete()

    # Calculate overall talent_fit_score for the lead
    if matched_candidate_scores:
        top_scores = sorted(matched_candidate_scores, reverse=True)[:5]
        avg_top = sum(top_scores) / len(top_scores)
        lead.talent_fit_score = int(round(avg_top))
    else:
        lead.talent_fit_score = 0

    lead.save(update_fields=['talent_fit_score'])
    return lead.talent_fit_score


def clean_matched_skills(skills) -> list[str]:
    """Removes generic stopword noise from matched_skills lists."""
    return [
        str(s).strip()
        for s in (skills or [])
        if str(s).strip() and str(s).strip().lower() not in GENERIC_STOPWORDS
    ]


def _is_existing_match_valid(tm: TalentReverseMatch, lead: EmployerLead, valid_vacancy_ids: set = None) -> bool:
    """
    Validates that a persisted TalentReverseMatch record genuinely aligns with the
    employer's valid vacancies/vertical and does not contain cross-domain or stopword leakage.
    """
    from apps.growth_os.services.scraper import is_valid_job_title

    vac = tm.vacancy
    if vac is not None:
        if not vac.is_active or not is_valid_job_title(vac.job_title):
            return False
        if valid_vacancy_ids is not None and vac.id not in valid_vacancy_ids:
            return False

    raw_skills = [str(s).strip() for s in (tm.matched_skills or []) if str(s).strip()]
    cleaned_skills = clean_matched_skills(raw_skills)
    if raw_skills and not cleaned_skills:
        return False

    spec = _build_target_spec(lead, vac)
    target_domains = spec['domains']
    cand = tm.candidate
    headline = cand.headline or ''

    if _candidate_headline_conflicts_with_domains(headline, target_domains):
        return False

    # Check domain compatibility across headline & structured skills when target domain is explicit
    if target_domains:
        skill_names = [cs.skill.name for cs in cand.skills.all()]
        cert_names = [getattr(c, 'certification_name', '') for c in cand.certifications.all()]
        structured_blob = " | ".join([headline] + skill_names + cert_names)
        cand_domains = _infer_domains_from_text(structured_blob)
        if cand_domains and not _are_domains_compatible(cand_domains, target_domains):
            # Allow cross-domain only when candidate explicitly shares >=2 clean target technical skills
            explicit_hits = [s for s in cleaned_skills if s.lower() in {t.lower() for t in spec['explicit_skills']}]
            if len(explicit_hits) < 2:
                return False

    return True


def get_public_shortlist_matches(
    lead: EmployerLead,
    limit: int = PUBLIC_SHORTLIST_LIMIT,
    vacancy_id: str = '',
    auto_refresh: bool = True,
) -> tuple[list, bool]:
    """
    Canonical shortlist selector shared identically by outreach pitch generation
    and PublicCandidateShortlistView so emails and shortlist URLs ALWAYS show
    the exact same candidate count and role-relevant talent.
    Returns (matches_list, is_curated_shortlist).
    """
    from apps.growth_os.services.scraper import is_valid_job_title

    raw_active_vacancies = list(
        lead.vacancies.filter(is_active=True).order_by('-is_persistent', '-days_open', '-created_at')
    )
    valid_vacancies = [v for v in raw_active_vacancies if is_valid_job_title(v.job_title)]
    valid_vacancy_ids = {v.id for v in valid_vacancies}

    if auto_refresh and not TalentReverseMatch.objects.filter(lead=lead).exists():
        compute_lead_reverse_matches(lead)

    def _fetch_valid_rows():
        qs = (
            TalentReverseMatch.objects.filter(
                lead=lead,
                candidate__user__is_active=True,
                match_score__gte=Decimal('50.00'),
            )
            .exclude(candidate__availability_status=CandidateProfile.Availability.NOT_LOOKING)
            .select_related('candidate', 'candidate__user', 'vacancy')
            .prefetch_related('candidate__skills__skill', 'candidate__certifications')
            .order_by('-is_shortlisted', '-match_score')
        )
        rows = list(qs)
        valid_rows = []
        saw_invalid = False
        for tm in rows:
            if _is_existing_match_valid(tm, lead, valid_vacancy_ids=valid_vacancy_ids):
                # Strip any historical stopword tags from display without requiring manual SQL cleanup
                if tm.matched_skills:
                    tm.matched_skills = clean_matched_skills(tm.matched_skills)
                valid_rows.append(tm)
            else:
                saw_invalid = True
        return rows, valid_rows, saw_invalid

    raw_rows, valid_rows, saw_invalid = _fetch_valid_rows()

    # Auto-clean stale pre-fix rows when no manually curated shortlist exists yet
    if auto_refresh and saw_invalid and not any(r.is_shortlisted for r in valid_rows):
        compute_lead_reverse_matches(lead)
        _, valid_rows, _ = _fetch_valid_rows()

    selected_vac = (vacancy_id or '').strip()
    if selected_vac:
        vac_rows = [tm for tm in valid_rows if tm.vacancy_id and str(tm.vacancy_id) == selected_vac]
        curated_in_vac = [tm for tm in vac_rows if tm.is_shortlisted]
        if curated_in_vac:
            return curated_in_vac[:limit] if limit else curated_in_vac, True
        return (vac_rows[:limit] if limit else vac_rows), False

    curated_shortlist = [tm for tm in valid_rows if tm.is_shortlisted]
    if curated_shortlist:
        return curated_shortlist, True

    return (valid_rows[:limit] if limit else valid_rows), False
