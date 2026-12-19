import uuid
import re
from decimal import Decimal
from django.db import models
from django.conf import settings
from django.utils import timezone
from apps.accounts.models import CandidateProfile
from apps.employers.models import EmployerProfile


def normalize_company_domain(raw_url_or_domain):
    """
    Normalizes domain strings (e.g. 'https://www.optum.com/en-us/' -> 'optum.com')
    to ensure robust deduplication and index lookups.
    """
    if not raw_url_or_domain:
        return ''
    cleaned = raw_url_or_domain.strip().lower()
    cleaned = re.sub(r'^https?://', '', cleaned)
    cleaned = re.sub(r'^www\.', '', cleaned)
    cleaned = cleaned.split('/')[0].split('?')[0].split('#')[0]
    return cleaned


class EmployerLead(models.Model):
    """
    Primary prospective healthcare employer record identified via the
    GrowthOS discovery engines, directory scrapers, or manual staff entry.
    """
    class IndustryVertical(models.TextChoices):
        # Healthcare Operations & Revenue Cycle
        MEDICAL_BILLING = 'MEDICAL_BILLING', 'Medical Billing & AR Follow-Up'
        MEDICAL_CODING = 'MEDICAL_CODING', 'Medical Coding & Auditing'
        RCM_SERVICES = 'RCM_SERVICES', 'Revenue Cycle Management (RCM)'
        HEALTHCARE_BPO = 'HEALTHCARE_BPO', 'Healthcare BPO & Outsourcing'
        HOSPITAL_CLINIC = 'HOSPITAL_CLINIC', 'Hospital, Network or Specialty Clinic'
        HEALTHCARE_OTHER = 'HEALTHCARE_OTHER', 'Other Healthcare Services'

        # Information Technology, Software & Cloud
        IT_SOFTWARE_DEV = 'IT_SOFTWARE_DEV', 'Software Engineering & Web Development'
        IT_CLOUD_DEVOPS = 'IT_CLOUD_DEVOPS', 'Cloud Infrastructure & DevOps'
        IT_CYBERSECURITY = 'IT_CYBERSECURITY', 'Cybersecurity & Data Protection'
        IT_DATA_AI = 'IT_DATA_AI', 'Data Engineering, Analytics & AI'
        IT_HELPDESK_SUPPORT = 'IT_HELPDESK_SUPPORT', 'IT Helpdesk & Systems Administration'
        IT_QA_TESTING = 'IT_QA_TESTING', 'QA Automation & Software Testing'

        # Finance, Accounting & Fintech
        FINANCE_ACCOUNTING = 'FINANCE_ACCOUNTING', 'Accounting, Bookkeeping & Audit'
        FINANCIAL_SERVICES = 'FINANCIAL_SERVICES', 'Fintech, Banking & Financial Analysis'

        # Operations, Customer Support & BPO
        BUSINESS_BPO = 'BUSINESS_BPO', 'Customer Support & Business Process Outsourcing'
        OTHER = 'OTHER', 'Other Specialized Services'

    class CompanySize(models.TextChoices):
        SIZE_1_10 = '1_10', '1-10 employees'
        SIZE_11_50 = '11_50', '11-50 employees'
        SIZE_51_200 = '51_200', '51-200 employees'
        SIZE_201_500 = '201_500', '201-500 employees'
        SIZE_501_PLUS = '501_PLUS', '500+ enterprise employees'

    class Source(models.TextChoices):
        DISCOVERY_ENGINE = 'DISCOVERY_ENGINE', 'Automated Discovery Engine'
        GOOGLE_SEARCH = 'GOOGLE_SEARCH', 'Google Search & Places API'
        WEB_SEARCH = 'WEB_SEARCH', 'Global Web Search Index'
        LINKEDIN_JOBS = 'LINKEDIN_JOBS', 'LinkedIn Jobs & Company Search'
        INDEED_JOBS = 'INDEED_JOBS', 'Indeed Hiring Intelligence'
        REMOTIVE = 'REMOTIVE', 'Remotive Global Jobs'
        ARBEITNOW = 'ARBEITNOW', 'Arbeitnow Global & EMEA Jobs'
        JOBICY = 'JOBICY', 'Jobicy Worldwide Remote Jobs'
        HIMALAYAS = 'HIMALAYAS', 'Himalayas Global Remote Jobs'
        REMOTEOK = 'REMOTEOK', 'RemoteOK Worldwide Jobs'
        GLASSDOOR = 'GLASSDOOR', 'Glassdoor Company Directory'
        HFMA_DIRECTORY = 'HFMA_DIRECTORY', 'HFMA / AAPC Directory'
        MANUAL_IMPORT = 'MANUAL_IMPORT', 'Manual Entry / Staff Import'
        REFERRAL = 'REFERRAL', 'Client / Talent Referral'

    class Status(models.TextChoices):
        LEAD = 'LEAD', 'Discovered Lead'
        QUALIFIED = 'QUALIFIED', 'Qualified Target'
        IN_PIPELINE = 'IN_PIPELINE', 'Active in CRM Pipeline'
        CONVERTED = 'CONVERTED', 'Converted to Active Employer'
        DISQUALIFIED = 'DISQUALIFIED', 'Disqualified / Unresponsive'
        ARCHIVED = 'ARCHIVED', 'Archived / Dormant Lead'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company_name = models.CharField(max_length=200, db_index=True)
    domain = models.CharField(max_length=150, unique=True, db_index=True, help_text="Normalized clean domain e.g. optum.com")
    website = models.URLField(blank=True, help_text="Full website URL")
    country = models.CharField(max_length=100, default='United States')
    city = models.CharField(max_length=100, blank=True)

    industry_vertical = models.CharField(
        max_length=50,
        choices=IndustryVertical.choices,
        default=IndustryVertical.RCM_SERVICES
    )
    company_size = models.CharField(
        max_length=20,
        choices=CompanySize.choices,
        default=CompanySize.SIZE_11_50
    )
    careers_url = models.URLField(blank=True, help_text="Direct link to company careers or job board")
    phone = models.CharField(max_length=80, blank=True, help_text="Main company phone number scraped or entered")
    contact_email = models.EmailField(blank=True, help_text="General, HR, or hiring email e.g. careers@company.com")
    social_links = models.JSONField(
        default=dict,
        blank=True,
        help_text="Social profiles scraped from company website: linkedin, twitter, facebook, instagram, youtube, github"
    )
    last_scraped_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Timestamp of last automated website contact & career crawl"
    )
    source = models.CharField(
        max_length=30,
        choices=Source.choices,
        default=Source.MANUAL_IMPORT
    )
    status = models.CharField(
        max_length=30,
        choices=Status.choices,
        default=Status.LEAD,
        db_index=True
    )

    # GrowthOS Dual-Score Engine
    hiring_intent_score = models.PositiveIntegerField(
        default=0,
        db_index=True,
        help_text="Strength of hiring demand from 0 to 100"
    )
    talent_fit_score = models.PositiveIntegerField(
        default=0,
        db_index=True,
        help_text="Match fitness with active Kodafriq candidates from 0 to 100"
    )

    assigned_staff = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='assigned_growth_leads',
        help_text="Kodafriq BD representative managing this account"
    )
    converted_employer_profile = models.OneToOneField(
        EmployerProfile,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='growth_lead_origin',
        help_text="Associated official Kodafriq employer profile upon successful conversion"
    )
    notes = models.TextField(blank=True, help_text="Internal staff notes, intelligence summaries, or background")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-hiring_intent_score', '-talent_fit_score', '-created_at']
        verbose_name = "Employer Lead"
        verbose_name_plural = "Employer Leads"

    def __str__(self):
        return f"{self.company_name} ({self.domain}) [{self.get_status_display()}]"

    def save(self, *args, **kwargs):
        if not self.domain and self.website:
            self.domain = normalize_company_domain(self.website)
        elif self.domain:
            self.domain = normalize_company_domain(self.domain)
        if not self.website and self.domain:
            self.website = f"https://{self.domain}"
        super().save(*args, **kwargs)

    @property
    def primary_contact(self):
        return self.contacts.filter(is_primary=True).first() or self.contacts.first()

    @property
    def active_vacancies_count(self):
        return self.vacancies.filter(is_active=True).count()

    @property
    def has_persistent_vacancies(self):
        return self.vacancies.filter(is_active=True, is_persistent=True).exists()

    @property
    def shortlisted_matches_count(self):
        return (
            self.talent_matches.filter(is_shortlisted=True, match_score__gte=Decimal('45.00'))
            .exclude(candidate__availability_status=CandidateProfile.Availability.NOT_LOOKING)
            .count()
        )

    @property
    def display_phone(self):
        if self.phone:
            return self.phone
        primary = self.primary_contact
        return primary.phone if primary and primary.phone else ''

    @property
    def display_email(self):
        if self.contact_email:
            return self.contact_email
        primary = self.primary_contact
        return primary.email if primary and primary.email else ''

    @property
    def social_profile_items(self):
        links = self.social_links if isinstance(self.social_links, dict) else {}
        ordered = [
            ('linkedin', 'LinkedIn'),
            ('twitter', 'X / Twitter'),
            ('facebook', 'Facebook'),
            ('instagram', 'Instagram'),
            ('github', 'GitHub'),
            ('youtube', 'YouTube'),
        ]
        return [(key, label, links[key]) for key, label in ordered if links.get(key)]

    @property
    def has_scraped_contacts(self):
        return bool(self.phone or self.contact_email or self.social_profile_items or self.contacts.exists())

    @property
    def priority_tier(self):
        """
        Calculates priority quadrant based on Hiring Intent and Talent Fit.
        Tier 1: High Intent (>=60) + High Fit (>=60) -> Prime Outbound Target
        Tier 2: High Intent (>=60) + Low Fit (<60)  -> Active hiring but need to recruit/train
        Tier 3: Low Intent (<60)  + High Fit (>=60) -> Strong talent fit for passive nurture
        Tier 4: Low Intent (<60)  + Low Fit (<60)   -> Unqualified / Archive
        """
        if self.hiring_intent_score >= 60 and self.talent_fit_score >= 60:
            return 1
        elif self.hiring_intent_score >= 60 and self.talent_fit_score < 60:
            return 2
        elif self.hiring_intent_score < 60 and self.talent_fit_score >= 60:
            return 3
        return 4

    @property
    def priority_tier_display(self):
        tiers = {
            1: "🔥 Tier 1: Prime Target (High Intent & High Fit)",
            2: "🟡 Tier 2: Active Hiring (Skill Gap)",
            3: "🔵 Tier 3: Passive Nurture (High Fit)",
            4: "⚪ Tier 4: Low Priority",
        }
        return tiers.get(self.priority_tier, "Unclassified")

    def recalculate_intent_score(self):
        """
        Dynamically updates Hiring Intent Score based on vacancy volume,
        persistent listings (>30 days), and decision-maker presence.
        """
        score = 0
        active_vacancies = self.vacancies.filter(is_active=True)
        count = active_vacancies.count()

        # Vacancy volume (up to 40 pts)
        if count >= 5:
            score += 40
        elif count >= 3:
            score += 30
        elif count >= 1:
            score += 20

        # Persistent vacancies (>30 days = 30 pts)
        persistent_count = active_vacancies.filter(is_persistent=True).count()
        if persistent_count > 0:
            score += 30

        # Decision-maker contact identified with valid email (20 pts)
        has_verified_contact = self.contacts.filter(email__gt='', verification_status='VERIFIED_VALID').exists()
        has_any_contact = self.contacts.filter(email__gt='').exists()
        if has_verified_contact:
            score += 20
        elif has_any_contact:
            score += 10

        # Careers URL documented (10 pts)
        if self.careers_url:
            score += 10

        self.hiring_intent_score = min(100, score)
        self.save(update_fields=['hiring_intent_score'])
        return self.hiring_intent_score


class LeadContact(models.Model):
    """
    Executive or decision-maker contact at the prospective employer organization.
    """
    class VerificationStatus(models.TextChoices):
        UNVERIFIED = 'UNVERIFIED', 'Unverified'
        VERIFIED_VALID = 'VERIFIED_VALID', 'Verified Valid'
        BOUNCED = 'BOUNCED', 'Bounced / Invalid'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    lead = models.ForeignKey(EmployerLead, on_delete=models.CASCADE, related_name='contacts')
    full_name = models.CharField(max_length=150)
    job_title = models.CharField(max_length=150, blank=True, help_text="e.g. VP of Revenue Cycle, Head of Talent")
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=50, blank=True)
    linkedin_url = models.URLField(blank=True)
    is_primary = models.BooleanField(default=False)
    verification_status = models.CharField(
        max_length=20,
        choices=VerificationStatus.choices,
        default=VerificationStatus.UNVERIFIED
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-is_primary', 'full_name']
        verbose_name = "Lead Contact"
        verbose_name_plural = "Lead Contacts"

    def __str__(self):
        title = f" ({self.job_title})" if self.job_title else ""
        return f"{self.full_name}{title} @ {self.lead.company_name}"

    def save(self, *args, **kwargs):
        if self.is_primary:
            LeadContact.objects.filter(lead=self.lead, is_primary=True).exclude(pk=self.pk).update(is_primary=False)
        super().save(*args, **kwargs)


class HiringSignal(models.Model):
    """
    Detected recruitment vacancy or active hiring activity indicating demand.
    """
    class RoleCategory(models.TextChoices):
        # Healthcare Operations
        MEDICAL_CODER = 'MEDICAL_CODER', 'Medical Coder (Inpatient/Outpatient)'
        MEDICAL_BILLER = 'MEDICAL_BILLER', 'Medical Biller & AR Specialist'
        RCM_SPECIALIST = 'RCM_SPECIALIST', 'Revenue Cycle Specialist / Auditor'
        AR_SPECIALIST = 'AR_SPECIALIST', 'Denials & Accounts Receivable'
        AUDITOR = 'AUDITOR', 'DRG / Clinical Documentation Auditor'

        # Information Technology & Engineering
        SOFTWARE_ENGINEER = 'SOFTWARE_ENGINEER', 'Software Engineer (Frontend/Backend/Fullstack)'
        DEVOPS_CLOUD = 'DEVOPS_CLOUD', 'DevOps, SRE & Cloud Architect'
        CYBERSECURITY = 'CYBERSECURITY', 'Cybersecurity Analyst & SOC'
        DATA_AI = 'DATA_AI', 'Data Analyst / Data Engineer / AI'
        IT_SUPPORT = 'IT_SUPPORT', 'IT Support & Systems Administrator'
        QA_ENGINEER = 'QA_ENGINEER', 'QA & Test Automation Engineer'

        # Finance & Business Operations
        ACCOUNTANT = 'ACCOUNTANT', 'Accountant, Bookkeeper & Controller'
        FINANCIAL_ANALYST = 'FINANCIAL_ANALYST', 'Financial Analyst & Risk Management'
        CUSTOMER_SUPPORT = 'CUSTOMER_SUPPORT', 'Customer Operations & Technical Support'
        OTHER = 'OTHER', 'Other Operational Role'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    lead = models.ForeignKey(EmployerLead, on_delete=models.CASCADE, related_name='vacancies')
    job_title = models.CharField(max_length=200)
    role_category = models.CharField(
        max_length=40,
        choices=RoleCategory.choices,
        default=RoleCategory.MEDICAL_BILLER
    )
    job_url = models.URLField(blank=True, help_text="Direct link to vacancy posting")
    raw_description = models.TextField(blank=True, help_text="Scraped job description text or summary")
    extracted_skills = models.JSONField(default=list, blank=True, help_text="Keywords, medical coding systems, software required")
    date_detected = models.DateField(default=timezone.now)
    days_open = models.PositiveIntegerField(default=1, help_text="Days this role has been actively advertised")
    is_persistent = models.BooleanField(default=False, help_text="True if role has remained open for >30 days")
    is_active = models.BooleanField(default=True, help_text="Whether this vacancy is currently actively hiring")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-is_active', '-days_open', '-date_detected']
        verbose_name = "Hiring Signal / Vacancy"
        verbose_name_plural = "Hiring Signals & Vacancies"

    def __str__(self):
        status = "Active" if self.is_active else "Closed"
        return f"{self.job_title} @ {self.lead.company_name} ({status})"

    def save(self, *args, **kwargs):
        if self.days_open >= 30:
            self.is_persistent = True
        super().save(*args, **kwargs)


class TalentReverseMatch(models.Model):
    """
    Reverse match link between a registered Kodafriq candidate and an
    employer lead's open vacancy or organizational requirement.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    lead = models.ForeignKey(EmployerLead, on_delete=models.CASCADE, related_name='talent_matches')
    vacancy = models.ForeignKey(HiringSignal, on_delete=models.SET_NULL, null=True, blank=True, related_name='candidate_matches')
    candidate = models.ForeignKey(CandidateProfile, on_delete=models.CASCADE, related_name='growth_matches')
    match_score = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('0.00'))
    matched_skills = models.JSONField(default=list, blank=True)
    matching_rationale = models.TextField(blank=True, help_text="Why this candidate is an optimal match for this employer")
    is_shortlisted = models.BooleanField(default=False, help_text="Marked to include in candidate pitch shortlist")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-match_score', '-created_at']
        unique_together = ('lead', 'candidate', 'vacancy')
        verbose_name = "Talent Reverse Match"
        verbose_name_plural = "Talent Reverse Matches"

    def __str__(self):
        cand_name = self.candidate.full_name or "Candidate"
        return f"{cand_name} -> {self.lead.company_name} ({self.match_score}%)"

    def _shortlist_name_parts(self) -> tuple[str, str]:
        user = getattr(self.candidate, 'user', None)
        first = (getattr(user, 'first_name', '') or '').strip() if user else ''
        last = (getattr(user, 'last_name', '') or '').strip() if user else ''

        if first:
            first_token = first.split()[0].strip()
            if last:
                last_token = last.split()[-1].strip()
                return first_token.capitalize(), last_token
            # Handle full name entered inside first_name only (e.g. "Alfred Okang")
            parts = first.split()
            if len(parts) >= 2:
                return parts[0].capitalize(), parts[-1]
            return first_token.capitalize(), ''

        raw = (self.candidate.full_name or '').strip()
        if '@' in raw:
            raw = raw.split('@', 1)[0]
        parts = [p for p in re.split(r'[\s._\-]+', raw) if p]
        if len(parts) >= 2:
            return parts[0].capitalize(), parts[-1]
        if len(parts) == 1:
            return parts[0].capitalize(), ''
        return 'Candidate', ''

    @property
    def public_display_name(self) -> str:
        """
        Formats candidate name as First Name + Last Initial (e.g. 'Alfred O.')
        for public shortlists: builds trust while preventing cold backdoor poaching.
        """
        first, last = self._shortlist_name_parts()
        if first and last:
            return f"{first} {last[0].upper()}."
        return first or f"Candidate #KF-{str(self.id)[:4].upper()}"

    @property
    def public_initials(self) -> str:
        """Returns 2-letter monogram initials matching public_display_name (e.g. 'AO')."""
        first, last = self._shortlist_name_parts()
        if first and last:
            return f"{first[0]}{last[0]}".upper()
        if len(first) >= 2:
            return first[:2].upper()
        return 'KF'


class OutreachMessage(models.Model):
    """
    Generated personalized communication drafted for an employer lead.
    Subject to human-in-the-loop staff review before dispatch.
    """
    class Channel(models.TextChoices):
        EMAIL = 'EMAIL', 'Email Outreach'
        LINKEDIN = 'LINKEDIN', 'LinkedIn InMail / Message'

    class Status(models.TextChoices):
        DRAFT_PENDING_APPROVAL = 'DRAFT_PENDING_APPROVAL', 'Draft (Pending Review)'
        APPROVED = 'APPROVED', 'Approved for Sending'
        SENT = 'SENT', 'Dispatched / Sent'
        REPLIED = 'REPLIED', 'Reply Received'
        REJECTED = 'REJECTED', 'Rejected by Reviewer'
        BOUNCED = 'BOUNCED', 'Bounced'

    class ReplyClassification(models.TextChoices):
        POSITIVE_MEETING = 'POSITIVE_MEETING', 'Positive: Meeting / Call Requested'
        INFO_REQUESTED = 'INFO_REQUESTED', 'Information / Candidate Shortlist Requested'
        NOT_INTERESTED = 'NOT_INTERESTED', 'Not Interested Currently'
        UNSUBSCRIBE = 'UNSUBSCRIBE', 'Unsubscribe / Do Not Contact'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    lead = models.ForeignKey(EmployerLead, on_delete=models.CASCADE, related_name='outreaches')
    contact = models.ForeignKey(LeadContact, on_delete=models.SET_NULL, null=True, blank=True, related_name='outreaches')
    channel = models.CharField(max_length=20, choices=Channel.choices, default=Channel.EMAIL)
    sequence_step = models.PositiveIntegerField(default=1, help_text="Cadence sequence step: 1=Initial Pitch, 2=Follow-Up, 3=Final Touch")
    sender_email = models.EmailField(
        default='support@kodafriq.com',
        blank=True,
        help_text="Sender / Reply-To email address confirmed for outreach dispatch"
    )
    recipient_email = models.EmailField(
        blank=True,
        help_text="Target recipient email address confirmed before sending"
    )
    subject = models.CharField(max_length=255)
    body_text = models.TextField()
    ai_model_used = models.CharField(max_length=120, blank=True, help_text="OpenRouter or fallback model identifier used to draft this pitch")
    delivery_error = models.TextField(blank=True, help_text="Latest SMTP or email dispatch error if sending failed")

    status = models.CharField(
        max_length=30,
        choices=Status.choices,
        default=Status.DRAFT_PENDING_APPROVAL,
        db_index=True
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='approved_growth_outreaches'
    )
    sent_at = models.DateTimeField(null=True, blank=True)
    replied_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Timestamp of most recent inbound prospect reply"
    )
    reply_classification = models.CharField(
        max_length=30,
        choices=ReplyClassification.choices,
        blank=True
    )
    reply_notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = "Outreach Message"
        verbose_name_plural = "Outreach Messages"

    def __str__(self):
        return f"{self.channel} to {self.lead.company_name}: '{self.subject[:40]}...' [{self.get_status_display()}]"

    @property
    def display_recipient_email(self) -> str:
        """Safely resolves the target email address without assuming a contact FK is present."""
        if self.recipient_email:
            return self.recipient_email.strip()
        if self.contact_id and self.contact and self.contact.email:
            return self.contact.email.strip()
        if self.lead_id and self.lead:
            return self.lead.display_email
        return ''


class CRMOpportunity(models.Model):
    """
    Sales opportunity record tracking an employer lead across the 10-stage
    acquisition pipeline through to contract and placement.
    """
    class Stage(models.TextChoices):
        STAGE_1_DISCOVERED = '1_DISCOVERED', '1. Discovered'
        STAGE_2_QUALIFIED = '2_QUALIFIED', '2. Qualified Target'
        STAGE_3_HIRING_SIGNAL = '3_HIRING_SIGNAL', '3. Hiring Signal Detected'
        STAGE_4_CONTACT_IDENTIFIED = '4_CONTACT_IDENTIFIED', '4. Decision Maker Identified'
        STAGE_5_OUTREACH_SENT = '5_OUTREACH_SENT', '5. Outreach Sent'
        STAGE_6_REPLY_RECEIVED = '6_REPLY_RECEIVED', '6. Response Received'
        STAGE_7_MEETING_SCHEDULED = '7_MEETING_SCHEDULED', '7. Meeting Scheduled'
        STAGE_8_SHORTLIST_DELIVERED = '8_SHORTLIST_DELIVERED', '8. Talent Shortlist Delivered'
        STAGE_9_INTERVIEWS = '9_INTERVIEWS', '9. Interviews in Progress'
        STAGE_10_PLACEMENT_WON = '10_PLACEMENT_WON', '10. Placement Won (Success)'
        CLOSED_LOST = 'CLOSED_LOST', 'Closed Lost'

    class Priority(models.TextChoices):
        URGENT = 'URGENT', 'Urgent Priority'
        HIGH = 'HIGH', 'High Priority'
        MEDIUM = 'MEDIUM', 'Medium Priority'
        LOW = 'LOW', 'Low Priority'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    lead = models.OneToOneField(EmployerLead, on_delete=models.CASCADE, related_name='crm_opportunity')
    stage = models.CharField(
        max_length=35,
        choices=Stage.choices,
        default=Stage.STAGE_1_DISCOVERED,
        db_index=True
    )
    target_roles_count = models.PositiveIntegerField(default=1, help_text="Number of clinical roles the employer needs")
    estimated_monthly_deal_value = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text="Estimated gross contract value in USD/month"
    )
    currency = models.CharField(max_length=10, default='USD')
    priority = models.CharField(max_length=15, choices=Priority.choices, default=Priority.HIGH)
    win_probability_percent = models.PositiveIntegerField(default=20)
    next_follow_up_date = models.DateField(null=True, blank=True)
    lost_reason = models.CharField(max_length=255, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['stage', '-estimated_monthly_deal_value', '-updated_at']
        verbose_name = "CRM Opportunity"
        verbose_name_plural = "CRM Opportunities"

    def __str__(self):
        return f"{self.lead.company_name} - {self.get_stage_display()} (${self.estimated_monthly_deal_value}/mo)"


class CRMActivity(models.Model):
    """
    Chronological activity and interaction log for an employer lead.
    """
    class ActivityType(models.TextChoices):
        NOTE = 'NOTE', 'Internal Note'
        CALL = 'CALL', 'Phone Call'
        EMAIL_SENT = 'EMAIL_SENT', 'Email Sent'
        MEETING = 'MEETING', 'Discovery Meeting / Call'
        STAGE_CHANGE = 'STAGE_CHANGE', 'Pipeline Stage Transition'
        SHORTLIST_SENT = 'SHORTLIST_SENT', 'Talent Shortlist Delivered'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    lead = models.ForeignKey(EmployerLead, on_delete=models.CASCADE, related_name='activities')
    activity_type = models.CharField(max_length=25, choices=ActivityType.choices, default=ActivityType.NOTE)
    summary = models.CharField(max_length=255)
    details = models.TextField(blank=True)
    performed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = "CRM Activity Log"
        verbose_name_plural = "CRM Activity Logs"

    def __str__(self):
        return f"[{self.get_activity_type_display()}] {self.summary} ({self.created_at.strftime('%Y-%m-%d')})"


class GrowthAutomationLog(models.Model):
    """
    Audit log of autonomous GrowthOS background jobs:
    - Vacancy Polling & Ageing
    - Hiring Intent Degradation / Decay
    - Dormant Lead Archiving
    - Candidate Availability Sync
    - Weekly BD Executive Digest Dispatch
    """
    class TaskType(models.TextChoices):
        WORLDWIDE_DISCOVERY = 'WORLDWIDE_DISCOVERY', 'Worldwide Multi-Source Employer Discovery'
        VACANCY_POLL = 'VACANCY_POLL', 'Vacancy Polling & Ageing'
        INTENT_DECAY = 'INTENT_DECAY', 'Hiring Intent Decay'
        DORMANT_ARCHIVE = 'DORMANT_ARCHIVE', 'Dormant Lead Archiving'
        AVAILABILITY_SYNC = 'AVAILABILITY_SYNC', 'Candidate Availability Sync'
        WEEKLY_DIGEST = 'WEEKLY_DIGEST', 'Weekly BD Executive Digest'
        CONNECTOR_SYNC = 'CONNECTOR_SYNC', 'Advanced Sourcing Connector Ingest'

    class Status(models.TextChoices):
        SUCCESS = 'SUCCESS', 'Success'
        PARTIAL = 'PARTIAL', 'Partial / Warnings'
        FAILED = 'FAILED', 'Failed'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    task_type = models.CharField(max_length=40, choices=TaskType.choices)
    executed_at = models.DateTimeField(default=timezone.now)
    executed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='growth_automation_runs',
        help_text="Null for automated cron/system triggers, User for manual staff trigger"
    )
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.SUCCESS)
    items_evaluated = models.PositiveIntegerField(default=0)
    items_updated = models.PositiveIntegerField(default=0)
    summary = models.CharField(max_length=255)
    details = models.TextField(blank=True)
    details_json = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-executed_at']
        verbose_name = "Growth Automation Execution Log"
        verbose_name_plural = "Growth Automation Execution Logs"

    def __str__(self):
        return f"[{self.get_task_type_display()}] {self.summary} ({self.executed_at.strftime('%Y-%m-%d %H:%M')})"


class GrowthOSAIConfig(models.Model):
    """
    Control Panel (Django Admin) configuration for GrowthOS AI Outreach Generation
    via OpenRouter, allowing administrators to set API keys, free/paid models, and
    default outreach sender settings without editing .env files.
    """
    openrouter_enabled = models.BooleanField(
        default=True,
        verbose_name="Enable OpenRouter AI",
        help_text="When enabled with a valid API key, outreach pitches are generated via OpenRouter AI."
    )
    openrouter_api_key = models.CharField(
        max_length=255,
        blank=True,
        default='',
        verbose_name="OpenRouter API Key",
        help_text="Paste your OpenRouter API key (e.g. sk-or-v1-...) from https://openrouter.ai/keys"
    )
    openrouter_model = models.CharField(
        max_length=150,
        default='openrouter/free',
        verbose_name="OpenRouter Model",
        help_text="Default: openrouter/free (OpenRouter zero-cost free models router). You can also enter a specific model slug e.g. meta-llama/llama-3.3-70b-instruct:free."
    )
    openrouter_base_url = models.URLField(
        default='https://openrouter.ai/api/v1/chat/completions',
        verbose_name="OpenRouter Chat Completions Endpoint"
    )
    default_sender_email = models.EmailField(
        default='support@kodafriq.com',
        verbose_name="Default Outreach Sender Email",
        help_text="Auto-filled as the Sender Email when drafting and confirming outreach emails."
    )
    site_url = models.URLField(
        default='https://kodafriq.com',
        blank=True,
        verbose_name="HTTP-Referer Site URL"
    )
    app_name = models.CharField(
        max_length=100,
        default='Kodafriq GrowthOS',
        blank=True,
        verbose_name="X-Title App Name"
    )
    is_active = models.BooleanField(
        default=True,
        verbose_name="Active Configuration",
        help_text="Only one configuration record can be active at a time."
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "OpenRouter AI Configuration"
        verbose_name_plural = "OpenRouter AI Configurations"

    def save(self, *args, **kwargs):
        if self.is_active:
            GrowthOSAIConfig.objects.filter(is_active=True).exclude(pk=self.pk).update(is_active=False)
        super().save(*args, **kwargs)

    @classmethod
    def get_active(cls):
        cfg = cls.objects.filter(is_active=True).first()
        if not cfg:
            cfg = cls.objects.create(
                openrouter_enabled=True,
                openrouter_model='openrouter/free',
                default_sender_email='support@kodafriq.com',
                is_active=True,
            )
        return cfg

    def get_api_key(self) -> str:
        if not self.openrouter_enabled:
            return ''
        return (self.openrouter_api_key or '').strip()

    def is_configured(self) -> bool:
        return bool(self.get_api_key())

    def __str__(self):
        status = "Active" if self.is_active else "Inactive"
        ready = "Configured" if self.is_configured() else "API Key Missing"
        return f"OpenRouter AI ({self.openrouter_model}) [{ready}] ({status})"


class LeadConversionInvitation(models.Model):
    """
    Tracks a pending employer conversion approval invitation dispatched via the
    1-Click Conversion flow. Once approved by the employer via their unique link,
    convert_lead_to_employer() runs automatically.
    """
    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Pending Employer Approval'
        APPROVED = 'APPROVED', 'Approved & Converted'
        DECLINED = 'DECLINED', 'Declined by Employer'
        EXPIRED = 'EXPIRED', 'Expired / Superseded'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    lead = models.ForeignKey(EmployerLead, on_delete=models.CASCADE, related_name='conversion_invitations')
    target_email = models.EmailField()
    company_name = models.CharField(max_length=200)
    user_data = models.JSONField(default=dict, blank=True)
    contract_data = models.JSONField(null=True, blank=True)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='sent_conversion_invitations',
    )
    expires_at = models.DateTimeField()
    responded_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = "Employer Conversion Invitation"
        verbose_name_plural = "Employer Conversion Invitations"

    @property
    def is_expired(self) -> bool:
        return self.status == self.Status.PENDING and timezone.now() > self.expires_at

    def __str__(self):
        return f"{self.company_name} <{self.target_email}> [{self.get_status_display()}]"


class GrowthOSTabReadState(models.Model):
    """
    Stores per-admin read cursors for GrowthOS tabs (Contacts, Discovery, Outreach)
    so unread counters persist across logins and clear per user once they open a tab.
    """
    class Tab(models.TextChoices):
        CONTACTS = 'contacts', 'Contacts'
        DISCOVERY = 'discovery', 'Discovery'
        OUTREACH = 'outreach', 'Outreach'

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='growth_os_tab_states',
    )
    tab = models.CharField(max_length=20, choices=Tab.choices)
    last_seen_at = models.DateTimeField(default=timezone.now)

    class Meta:
        unique_together = ('user', 'tab')
        verbose_name = "GrowthOS Tab Read State"
        verbose_name_plural = "GrowthOS Tab Read States"

    def __str__(self):
        return f"{self.user.username} - {self.tab} (seen {self.last_seen_at:%Y-%m-%d %H:%M})"





