"""
apps/growth_os/services/outreach_generator.py
AI-Powered, Multi-Sector Outreach Copy Generation Engine for Kodafriq GrowthOS.
Uses OpenRouter (free model router by default) to draft context-aware, personalized
email and LinkedIn messages tailored to each prospective employer's active vacancies,
scraped company intelligence, and matched Kodafriq candidates, with clean fallback.
"""
import json
import logging
import re
import requests
from apps.growth_os.models import EmployerLead, LeadContact, OutreachMessage, GrowthOSAIConfig

logger = logging.getLogger(__name__)


SECTOR_LABELS = {
    'IT': 'IT, Software Engineering, Data/AI, Cloud & Cybersecurity',
    'HEALTHCARE': 'Healthcare Operations, Medical Coding, Billing & RCM',
    'FINANCE': 'Finance, Accounting, Bookkeeping & Risk Operations',
    'OPERATIONS': 'Customer Success, Technical Support & Business Operations',
    'GENERAL': 'Multi-Domain Technology, Finance, Operations & Healthcare Talent',
}


def _matcher_domain_to_sector(domain: str) -> str:
    if domain in {'software', 'cloud_devops', 'cybersecurity', 'data_ai', 'it_support', 'qa'}:
        return 'IT'
    if domain == 'finance':
        return 'FINANCE'
    if domain == 'customer_support':
        return 'OPERATIONS'
    if domain == 'healthcare':
        return 'HEALTHCARE'
    return ''


def get_sector_tag(vertical: str) -> str:
    """Categorizes IndustryVertical into broad sector tag without forcing OTHER into HEALTHCARE."""
    v = (vertical or '').upper()
    if any(k in v for k in ['IT', 'SOFTWARE', 'CLOUD', 'DEVOPS', 'CYBER', 'DATA', 'QA', 'HELPDESK']):
        return 'IT'
    if any(k in v for k in ['FINANCE', 'ACCOUNT']):
        return 'FINANCE'
    if 'BUSINESS_BPO' in v:
        return 'OPERATIONS'
    if any(k in v for k in ['MEDICAL', 'RCM', 'HEALTHCARE', 'HOSPITAL']):
        return 'HEALTHCARE'
    return 'GENERAL'


def resolve_lead_sector(lead: EmployerLead, vacancies: list = None) -> str:
    """
    Determines an employer's true domain sector from their active vacancies first
    (preventing stale/default vertical tags like RCM_SERVICES or OTHER from causing
    healthcare copy to pitch IT/AI/Finance companies), then falls back to vertical/notes.
    """
    from apps.growth_os.services.matcher import ROLE_CATEGORY_TO_DOMAIN, _infer_domains_from_text

    vac_list = list(vacancies) if vacancies is not None else list(lead.vacancies.filter(is_active=True))
    sector_votes = {}
    for vac in vac_list:
        title_domains = _infer_domains_from_text(
            f"{vac.job_title or ''} {' '.join(str(s) for s in (vac.extracted_skills or []))}"
        )
        cat_domain = ROLE_CATEGORY_TO_DOMAIN.get(vac.role_category, '')
        chosen_domains = title_domains if title_domains else ({cat_domain} if cat_domain else set())
        if not chosen_domains and vac.raw_description:
            chosen_domains = _infer_domains_from_text(vac.raw_description)
        for dom in chosen_domains:
            sec = _matcher_domain_to_sector(dom)
            if sec:
                sector_votes[sec] = sector_votes.get(sec, 0) + (2 if dom in title_domains else 1)

    if sector_votes:
        # Prefer explicit vacancy-derived sector over default/unclassified lead vertical
        return max(sector_votes.items(), key=lambda item: item[1])[0]

    vertical_sector = get_sector_tag(getattr(lead, 'industry_vertical', ''))
    notes_domains = _infer_domains_from_text(getattr(lead, 'notes', '') or '')
    if notes_domains:
        note_sectors = [_matcher_domain_to_sector(d) for d in notes_domains if _matcher_domain_to_sector(d)]
        if note_sectors and vertical_sector == 'GENERAL':
            return note_sectors[0]
    return vertical_sector


def format_candidate_highlights(matches) -> str:
    """Formats bullet points of pre-matched candidate qualifications using First Name + Last Initial."""
    from apps.growth_os.services.matcher import clean_matched_skills

    bullets = []
    for tm in matches:
        cand = tm.candidate
        name_alias = tm.public_display_name
        headline = cand.headline or "Vetted Specialist"
        cleaned_skills = clean_matched_skills(tm.matched_skills)
        skills = ", ".join(cleaned_skills[:4]) if cleaned_skills else "Core domain competencies"
        exp = f"{cand.years_of_experience} yrs exp" if cand.years_of_experience else "Verified experienced"
        avail = cand.get_availability_status_display()
        role_note = f" | Matched for {tm.vacancy.job_title}" if tm.vacancy else ""
        bullets.append(f"  • {name_alias} ({headline}): {skills} | {exp} | {avail}{role_note}")
    return "\n".join(bullets)


def _strip_json_fences(raw_text: str) -> str:
    text = (raw_text or '').strip()
    fence_match = re.search(r'```(?:json)?\s*(\{.*\})\s*```', text, flags=re.DOTALL | re.IGNORECASE)
    if fence_match:
        return fence_match.group(1).strip()
    brace_match = re.search(r'\{.*\}', text, flags=re.DOTALL)
    if brace_match:
        return brace_match.group(0).strip()
    return text


def _parse_ai_pitch_response(raw_content: str, fallback_subject: str) -> tuple[str, str]:
    """Extracts (subject, body) from OpenRouter completion content."""
    cleaned = _strip_json_fences(raw_content)
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            subj = str(parsed.get('subject') or '').strip()
            body = str(parsed.get('body') or parsed.get('message') or parsed.get('body_text') or '').strip()
            if body:
                return (subj or fallback_subject)[:250], body
    except (ValueError, TypeError):
        pass

    # Fallback plain-text Subject:/Body: extraction
    lines = (raw_content or '').strip().splitlines()
    subject = fallback_subject
    body_lines = []
    for idx, line in enumerate(lines):
        if idx == 0 and line.lower().startswith('subject:'):
            subject = line.split(':', 1)[1].strip() or fallback_subject
        elif line.lower().startswith('body:') and not body_lines:
            rest = line.split(':', 1)[1].strip()
            if rest:
                body_lines.append(rest)
        else:
            body_lines.append(line)
    body = "\n".join(body_lines).strip()
    return subject[:250], body


def _build_vendor_context_prompt(
    lead: EmployerLead,
    recipient_name: str,
    recipient_title: str,
    vacancies: list,
    matches: list,
    channel: str,
    sequence_step: int,
    shortlist_url: str,
    custom_instructions: str = '',
    sector: str = '',
) -> tuple[str, str]:
    """Builds system and user prompts containing rich company, role, and talent context."""
    resolved_sector = sector or resolve_lead_sector(lead, vacancies=vacancies)
    sector_label = SECTOR_LABELS.get(resolved_sector, SECTOR_LABELS['GENERAL'])
    signoff_brand = (
        "Kodafriq Healthcare & Talent Solutions (https://kodafriq.com)"
        if resolved_sector == 'HEALTHCARE'
        else "Kodafriq Talent & Technology Solutions (https://kodafriq.com)"
    )

    step_guidance = {
        1: "Step 1 (Initial Hook & Pitch): Reference the company's actual open roles/industry context, position Kodafriq around vetting candidates specifically for their target domain, present relevant vetted talent (or rapid curated sourcing if no direct match is attached yet), include the shortlist URL, and end with a low-friction 10-minute intro call CTA.",
        2: "Step 2 (Value-Add Follow-Up): Reference the earlier outreach about their open role(s), emphasize 48-72 hour deployment, 14-day zero-risk trial, and 40-60% cost efficiency, include the shortlist URL, and suggest a brief call.",
        3: "Step 3 (Final Touch / Break-Up): Polite, respectful closing-the-loop note keeping the shortlist URL available for 30 days without being pushy.",
    }.get(sequence_step, "Write a concise, personalized outbound B2B talent pitch.")

    channel_guidance = (
        "LinkedIn InMail / Direct Message (concise, natural, under 170 words, plain text)."
        if channel == OutreachMessage.Channel.LINKEDIN
        else "B2B Outreach Email (clear compelling subject line, crisp scannable paragraphs, 140-230 words, plain text without markdown bold/headers)."
    )

    vacancy_lines = []
    for v in vacancies[:5]:
        skills_str = ", ".join(str(s) for s in (v.extracted_skills or [])[:8]) or "Not specified"
        desc_excerpt = re.sub(r'\s+', ' ', (v.raw_description or '')).strip()[:280]
        vacancy_lines.append(
            f"- {v.job_title} (Category: {v.get_role_category_display()}, Open: {v.days_open} days"
            f"{', Persistent >30d' if v.is_persistent else ''}; Skills: {skills_str}"
            + (f"; Excerpt: {desc_excerpt}" if desc_excerpt else "")
            + ")"
        )
    vacancies_block = "\n".join(vacancy_lines) if vacancy_lines else "- No individual vacancy scraped yet; tailor to their target domain."

    if matches:
        candidates_block = format_candidate_highlights(matches)
        candidate_rule = (
            "Mention ONLY the verified matched candidates listed above using their exact First Name + Last Initial shown (never invent full last names, unverified skills, or healthcare credentials if the role is IT, software, Data/AI, finance, or customer operations)."
        )
    else:
        candidates_block = "No pre-matched candidate dossiers attached yet for these exact roles."
        candidate_rule = (
            "IMPORTANT: No individual candidate dossiers matched yet, so DO NOT invent candidate IDs or unrelated medical/coding credentials. "
            "Focus strictly on the employer's actual domain and open vacancies, and explain that Kodafriq can rapidly curate & deploy vetted specialists for those exact roles with a 14-day risk-free trial."
        )

    domain_instruction = (
        "Position Kodafriq squarely as a Healthcare RCM, Medical Coding, and Clinical Operations vetting partner."
        if resolved_sector == 'HEALTHCARE'
        else (
            f"Position Kodafriq strictly as a specialist vetting and talent deployment partner for {sector_label}. "
            "Briefly reflect that while Kodafriq was built on rigorous healthcare compliance vetting, it has expanded to vet and deploy top talent across IT, Software Engineering, Data/AI, Cloud, Finance, and Operations. "
            "STRICTLY FORBIDDEN: never say Kodafriq only does medical coding/billing, never claim AAPC/AHIMA credentials, and never say 'clinical work histories' for non-healthcare employers."
        )
    )

    system_prompt = (
        "You are a senior B2B Partnerships & Talent Solutions strategist at Kodafriq (https://kodafriq.com). "
        "Kodafriq started with rigorous high-compliance healthcare vetting and has expanded into a multi-domain talent platform vetting specialists across IT & Software Engineering (AI/ML, Data, Cloud/DevOps, Architecture, Cybersecurity, QA, IT Support), Finance & Accounting, Customer Operations, and Healthcare RCM. "
        f"{domain_instruction} "
        "Draft highly personalized, context-aware outbound messages tailored strictly to the specific target company and their actual open roles. "
        "Never include placeholder brackets like [Name] or [Company]. "
        "Always output valid JSON with exactly two string keys: \"subject\" and \"body\"."
    )

    user_prompt = f"""Draft a customized outreach message for this prospective employer.

COMPANY CONTEXT:
- Company Name: {lead.company_name}
- Domain / Website: {lead.domain} ({lead.website or f'https://{lead.domain}'})
- Target Positioning Sector: {sector_label}
- Industry Vertical Tag: {lead.get_industry_vertical_display()}
- Location: {f'{lead.city}, {lead.country}'.strip(', ') or lead.country}
- Company Size: {lead.get_company_size_display()}
- Company Notes / Overview: {(lead.notes or 'N/A')[:400]}

RECIPIENT:
- Name: {recipient_name}
- Title: {recipient_title}

ACTIVE OPEN ROLES / HIRING SIGNALS:
{vacancies_block}

MATCHED KODAFRIQ CANDIDATES:
{candidates_block}
{candidate_rule}

OUTREACH SPECIFICATION:
- Channel: {channel_guidance}
- Sequence Step: {step_guidance}
- Public Shortlist Dossier URL (MUST include verbatim in the body): {shortlist_url}
- Sender Sign-off: Business Development Team, {signoff_brand}
{f'- Admin Custom Instructions: {custom_instructions}' if custom_instructions else ''}

Return ONLY a JSON object: {{"subject": "...", "body": "..."}}"""

    return system_prompt, user_prompt


def _generate_with_openrouter(
    system_prompt: str,
    user_prompt: str,
    fallback_subject: str,
) -> dict:
    """
    Calls OpenRouter chat completions API using the configured model from GrowthOSAIConfig.
    Returns {'ok': bool, 'subject': str, 'body': str, 'model': str, 'error': str}.
    """
    cfg = GrowthOSAIConfig.get_active()
    if not cfg.openrouter_enabled:
        return {
            'ok': False,
            'subject': '',
            'body': '',
            'model': '',
            'error': 'OpenRouter AI is disabled in Control Panel (/admin/growth_os/growthosaiconfig/); used smart template fallback.',
        }

    api_key = cfg.get_api_key()
    model = (cfg.openrouter_model or 'openrouter/free').strip()
    endpoint = (cfg.openrouter_base_url or 'https://openrouter.ai/api/v1/chat/completions').strip()

    if not api_key:
        return {
            'ok': False,
            'subject': '',
            'body': '',
            'model': '',
            'error': 'OpenRouter API key is not configured in Control Panel (/admin/growth_os/growthosaiconfig/); used smart template fallback.',
        }

    headers = {
        'Authorization': f'Bearer {api_key}',
        'Content-Type': 'application/json',
        'HTTP-Referer': (cfg.site_url or 'https://kodafriq.com').strip(),
        'X-Title': (cfg.app_name or 'Kodafriq GrowthOS').strip(),
    }
    payload = {
        'model': model,
        'messages': [
            {'role': 'system', 'content': system_prompt},
            {'role': 'user', 'content': user_prompt},
        ],
        'temperature': 0.6,
        'max_tokens': 1500,
    }

    try:
        response = requests.post(endpoint, headers=headers, json=payload, timeout=25)
        if response.status_code != 200:
            err_detail = response.text[:250]
            logger.warning("OpenRouter returned HTTP %s: %s", response.status_code, err_detail)
            return {
                'ok': False,
                'subject': '',
                'body': '',
                'model': model,
                'error': f"OpenRouter HTTP {response.status_code}: {err_detail}",
            }

        data = response.json()
        choices = data.get('choices') or []
        if not choices:
            return {
                'ok': False,
                'subject': '',
                'body': '',
                'model': data.get('model') or model,
                'error': 'OpenRouter returned empty choices; used template fallback.',
            }

        message_obj = choices[0].get('message') or {}
        content = message_obj.get('content') or ''
        if isinstance(content, list):
            content = "".join(
                part.get('text', '') for part in content if isinstance(part, dict)
            )
        subject, body = _parse_ai_pitch_response(content, fallback_subject)

        # Some free reasoning models return the JSON object at the end of `reasoning` when `content` is empty
        if not body:
            reasoning_raw = message_obj.get('reasoning') or message_obj.get('reasoning_content') or ''
            if reasoning_raw and '{' in str(reasoning_raw):
                try:
                    parsed_r = json.loads(_strip_json_fences(str(reasoning_raw)))
                    if isinstance(parsed_r, dict) and str(parsed_r.get('body') or parsed_r.get('message') or '').strip():
                        subject = (str(parsed_r.get('subject') or '').strip() or fallback_subject)[:250]
                        body = str(parsed_r.get('body') or parsed_r.get('message') or '').strip()
                except (ValueError, TypeError):
                    pass

        if not body:
            return {
                'ok': False,
                'subject': '',
                'body': '',
                'model': data.get('model') or model,
                'error': 'OpenRouter returned an empty draft; used template fallback.',
            }

        return {
            'ok': True,
            'subject': subject,
            'body': body,
            'model': data.get('model') or model,
            'error': '',
        }
    except Exception as exc:
        logger.warning("OpenRouter request failed: %s", exc)
        return {
            'ok': False,
            'subject': '',
            'body': '',
            'model': model,
            'error': f"OpenRouter error: {exc}",
        }


def _build_fallback_pitch(
    lead: EmployerLead,
    first_name: str,
    role_title: str,
    days_open: int,
    matches: list,
    channel: str,
    sequence_step: int,
    shortlist_url: str,
    sector: str = '',
) -> tuple[str, str]:
    """Deterministic, domain-accurate fallback template when OpenRouter is unavailable."""
    sector = sector or resolve_lead_sector(lead)
    if matches:
        candidate_block = format_candidate_highlights(matches)
        match_intro = f"Based on your {role_title} opening, our matching engine selected {len(matches)} vetted candidate(s) who align with your requirements:"
    else:
        candidate_block = (
            f"  • Pre-assessed, employer-ready {role_title} specialists available for immediate remote onboarding\n"
            f"  • Full timezone alignment and verified domain proficiency\n"
            f"  • Backed by a 14-day zero-risk placement trial"
        )
        match_intro = f"We maintain an active bench of pre-vetted specialists who can support your {role_title} hiring roadmap:"

    if channel == OutreachMessage.Channel.LINKEDIN:
        if sequence_step == 1:
            subject = f"Candidate shortlist for {lead.company_name} ({role_title})"
            body = (
                f"Hi {first_name},\n\n"
                f"I noticed {lead.company_name} is actively hiring for a {role_title}.\n\n"
                f"At Kodafriq, we maintain an active pool of pre-vetted specialists who match your specific operational requirements. "
                f"I put together a private candidate shortlist dossier ready for your review:\n\n"
                f"{shortlist_url}\n\n"
                f"All candidates are tested on domain competency, work on your timezone, and come with a 2-week risk-free trial.\n\n"
                f"Would you be open to reviewing their profiles or having a brief 10-minute intro call this week?\n\n"
                f"Best regards,\n"
                f"The Kodafriq Partnerships Team"
            )
        else:
            subject = f"Quick follow-up regarding {role_title} at {lead.company_name}"
            body = (
                f"Hi {first_name}, following up on my previous note. Our candidates matching your {role_title} vacancy "
                f"are still available for immediate deployment. You can inspect their verified credentials and availability here:\n\n"
                f"{shortlist_url}\n\n"
                f"Would tomorrow or Thursday work for a quick introductory chat?\n\n"
                f"Best,\n"
                f"Kodafriq Partnerships"
            )
        return subject, body

    # Email Outreach Format
    if sequence_step == 1:
        if sector == 'HEALTHCARE':
            subject = f"Vetted {role_title} talent for {lead.company_name}"
            body = (
                f"Hi {first_name},\n\n"
                f"I saw that {lead.company_name} is currently looking for a {role_title}"
                f"{' (open for over ' + str(days_open) + ' days)' if days_open >= 30 else ''}.\n\n"
                f"Given how critical denial reduction, accurate coding, and steady cash flow are right now, "
                f"I wanted to reach out directly. At Kodafriq, we specialize in deploying rigorously vetted, "
                f"AAPC/AHIMA-certified medical coders, billing specialists, and RCM auditors.\n\n"
                f"{match_intro}\n\n"
                f"{candidate_block}\n\n"
                f"You can review their full verified assessment scores and clinical work histories on this private shortlist page:\n"
                f"{shortlist_url}\n\n"
                f"All talent comes with full business hours overlap and a 2-week risk-free placement guarantee.\n\n"
                f"Do you have 10 minutes this Thursday or Friday for a quick introductory conversation?\n\n"
                f"Warm regards,\n\n"
                f"Business Development Team\n"
                f"Kodafriq Healthcare & Talent Solutions\n"
                f"https://kodafriq.com"
            )
        elif sector == 'IT':
            subject = f"Pre-vetted {role_title} talent for {lead.company_name}"
            body = (
                f"Hi {first_name},\n\n"
                f"I noticed that {lead.company_name} has an active opening for a {role_title}"
                f"{' (open for over ' + str(days_open) + ' days)' if days_open >= 30 else ''}.\n\n"
                f"Finding engineering and technology specialists who have been verified on real-world production skills takes serious hiring bandwidth. "
                f"At Kodafriq — built on high-compliance vetting and expanded beyond healthcare to cover IT, Software Engineering, Data/AI, Cloud, and Cybersecurity — "
                f"we specialize in deploying rigorously assessed technical talent matched directly to your stack.\n\n"
                f"{match_intro}\n\n"
                f"{candidate_block}\n\n"
                f"You can review their verified technical assessment scores and project histories on this private shortlist page:\n"
                f"{shortlist_url}\n\n"
                f"All talent integrates smoothly with your business hours and sprint cadence, backed by a 2-week risk-free trial.\n\n"
                f"Do you have 10 minutes this Thursday or Friday for a quick introductory conversation?\n\n"
                f"Warm regards,\n\n"
                f"Business Development Team\n"
                f"Kodafriq Talent & Technology Solutions\n"
                f"https://kodafriq.com"
            )
        elif sector == 'OPERATIONS':
            subject = f"Vetted {role_title} talent for {lead.company_name}"
            body = (
                f"Hi {first_name},\n\n"
                f"I saw that {lead.company_name} is hiring for a {role_title}.\n\n"
                f"At Kodafriq — expanded from healthcare compliance vetting into multi-domain IT, Customer Success, and Operations — "
                f"we help growing teams scale client operations and technical support with rigorously screened remote professionals.\n\n"
                f"{match_intro}\n\n"
                f"{candidate_block}\n\n"
                f"You can review candidate readiness profiles and assessment scores on this private shortlist page:\n"
                f"{shortlist_url}\n\n"
                f"Would you have 10 minutes this week for a brief introduction?\n\n"
                f"Best regards,\n\n"
                f"Business Development Team\n"
                f"Kodafriq Global Talent Solutions\n"
                f"https://kodafriq.com"
            )
        elif sector == 'FINANCE':
            subject = f"Qualified {role_title} talent for {lead.company_name}"
            body = (
                f"Hi {first_name},\n\n"
                f"I noticed that {lead.company_name} is currently hiring for a {role_title}.\n\n"
                f"At Kodafriq — built on high-compliance vetting across Healthcare, Finance, and IT domains — "
                f"we support organizations by deploying pre-vetted, experienced accounting, finance, and audit professionals.\n\n"
                f"{match_intro}\n\n"
                f"{candidate_block}\n\n"
                f"You can review their verified financial assessments and software experience here:\n"
                f"{shortlist_url}\n\n"
                f"Could we schedule a quick 10-minute introductory call this week to discuss your team's needs?\n\n"
                f"Best regards,\n\n"
                f"Business Development Team\n"
                f"Kodafriq Global Talent Solutions\n"
                f"https://kodafriq.com"
            )
        else:
            subject = f"Vetted {role_title} talent for {lead.company_name}"
            body = (
                f"Hi {first_name},\n\n"
                f"I noticed that {lead.company_name} is currently hiring for a {role_title}.\n\n"
                f"At Kodafriq — expanded beyond healthcare into IT, Data & Engineering, Finance, and Operations — "
                f"we specialize in vetting and deploying pre-assessed remote professionals matched to your exact domain requirements.\n\n"
                f"{match_intro}\n\n"
                f"{candidate_block}\n\n"
                f"You can review their verified assessment scores and domain backgrounds on this private shortlist page:\n"
                f"{shortlist_url}\n\n"
                f"All talent comes with full business hours overlap and a 2-week risk-free placement guarantee.\n\n"
                f"Do you have 10 minutes this Thursday or Friday for a quick introductory conversation?\n\n"
                f"Warm regards,\n\n"
                f"Business Development Team\n"
                f"Kodafriq Global Talent Solutions\n"
                f"https://kodafriq.com"
            )
    elif sequence_step == 2:
        subject = f"Re: Vetted {role_title} talent for {lead.company_name}"
        body = (
            f"Hi {first_name},\n\n"
            f"Following up on my note from earlier this week regarding your open {role_title} position.\n\n"
            f"I know how busy hiring cycles can be. What makes Kodafriq different is speed and zero placement risk:\n"
            f"  1. Immediate Onboarding: Candidates are available to start within 48 to 72 hours.\n"
            f"  2. Two-Week Risk-Free Trial: If a candidate isn't the perfect fit in the first 14 days, you pay nothing.\n"
            f"  3. Cost Efficiency: Achieve 40-60% savings on operational payroll without compromising quality.\n\n"
            f"You can review your dedicated candidate shortlist here:\n"
            f"{shortlist_url}\n\n"
            f"Would you have 10 minutes for a brief chat this Friday?\n\n"
            f"Best regards,\n\n"
            f"Business Development Team\n"
            f"Kodafriq\n"
            f"https://kodafriq.com"
        )
    else:
        subject = f"Closing the loop regarding {role_title} at {lead.company_name}"
        body = (
            f"Hi {first_name},\n\n"
            f"I haven't heard back, so I assume you've either filled the {role_title} role or priorities have shifted for {lead.company_name} — which is completely understandable.\n\n"
            f"I will close your file for now and won't follow up further so I don't crowd your inbox.\n\n"
            f"Your private candidate shortlist will remain accessible for the next 30 days should your staffing needs change:\n"
            f"{shortlist_url}\n\n"
            f"Wishing {lead.company_name} continued growth, and feel free to reach out anytime if we can assist with future recruitment.\n\n"
            f"Warm regards,\n\n"
            f"Kodafriq Partnerships Team\n"
            f"https://kodafriq.com"
        )

    return subject, body


def generate_outreach_pitch(
    lead: EmployerLead,
    contact: LeadContact = None,
    channel: str = OutreachMessage.Channel.EMAIL,
    sequence_step: int = 1,
    base_url: str = 'https://kodafriq.com',
    request=None,
    recipient_email: str = '',
    sender_email: str = '',
    custom_instructions: str = '',
    use_ai: bool = True,
) -> OutreachMessage:
    """
    Synthesizes a personalized, context-aware outreach message draft for an employer lead
    using OpenRouter (free model router by default) with automatic template fallback.
    Creates an OutreachMessage in DRAFT_PENDING_APPROVAL status for admin review.
    """
    if request:
        base_url = request.build_absolute_uri('/')[:-1]

    if not contact:
        contact = lead.primary_contact

    recipient_name = contact.full_name if contact else "Hiring Team"
    recipient_title = contact.job_title if (contact and contact.job_title) else "Leadership / Hiring Team"
    first_name = recipient_name.split()[0] if recipient_name and recipient_name != "Hiring Team" else "there"

    resolved_recipient_email = (
        (recipient_email or '').strip()
        or (contact.email.strip() if contact and contact.email else '')
        or (lead.display_email or '').strip()
    )
    cfg = GrowthOSAIConfig.get_active()
    default_sender = (cfg.default_sender_email or 'support@kodafriq.com').strip()
    resolved_sender_email = (sender_email or '').strip() or default_sender

    # Active vacancies (filter out historical non-job blog/marketing strings)
    from apps.growth_os.services.scraper import is_valid_job_title
    from apps.growth_os.services.matcher import get_public_shortlist_matches, PUBLIC_SHORTLIST_LIMIT

    raw_vacancies = list(lead.vacancies.filter(is_active=True).order_by('-is_persistent', '-days_open', '-created_at'))
    vacancies = [v for v in raw_vacancies if is_valid_job_title(v.job_title)]
    primary_vacancy = vacancies[0] if vacancies else None
    if len(vacancies) > 1:
        role_title = f"{vacancies[0].job_title} / {vacancies[1].job_title}"
    elif primary_vacancy:
        role_title = primary_vacancy.job_title
    else:
        role_title = f"{lead.get_industry_vertical_display()} roles"
    days_open = primary_vacancy.days_open if primary_vacancy else 15

    # Retrieve the exact same shortlisted/top vetted candidates shown on the Public Shortlist URL
    matches, _is_curated = get_public_shortlist_matches(lead, limit=PUBLIC_SHORTLIST_LIMIT)
    sector = resolve_lead_sector(lead, vacancies=vacancies)

    shortlist_url = f"{base_url.rstrip('/')}/growth-os/shortlist/{lead.id}/"

    fallback_subject, fallback_body = _build_fallback_pitch(
        lead=lead,
        first_name=first_name,
        role_title=role_title,
        days_open=days_open,
        matches=matches,
        channel=channel,
        sequence_step=sequence_step,
        shortlist_url=shortlist_url,
        sector=sector,
    )

    used_ai = False
    ai_model_used = 'template-fallback'
    ai_error = ''
    subject = fallback_subject
    body = fallback_body

    if use_ai:
        system_prompt, user_prompt = _build_vendor_context_prompt(
            lead=lead,
            recipient_name=recipient_name,
            recipient_title=recipient_title,
            vacancies=vacancies,
            matches=matches,
            channel=channel,
            sequence_step=sequence_step,
            shortlist_url=shortlist_url,
            custom_instructions=custom_instructions,
            sector=sector,
        )
        ai_result = _generate_with_openrouter(system_prompt, user_prompt, fallback_subject)
        if ai_result['ok']:
            used_ai = True
            ai_model_used = ai_result['model'] or 'openrouter/free'
            subject = ai_result['subject'] or fallback_subject
            body = ai_result['body'] or fallback_body
            if shortlist_url not in body:
                body = f"{body.rstrip()}\n\nView your candidate shortlist: {shortlist_url}"
        else:
            ai_error = ai_result.get('error', '')

    outreach = OutreachMessage.objects.create(
        lead=lead,
        contact=contact,
        channel=channel,
        sequence_step=sequence_step,
        sender_email=resolved_sender_email,
        recipient_email=resolved_recipient_email,
        subject=subject[:255],
        body_text=body,
        ai_model_used=ai_model_used[:120],
        status=OutreachMessage.Status.DRAFT_PENDING_APPROVAL,
    )

    # Transient metadata for AJAX responses
    outreach.generation_meta = {
        'used_ai': used_ai,
        'ai_model_used': ai_model_used,
        'ai_error': ai_error,
    }
    return outreach
