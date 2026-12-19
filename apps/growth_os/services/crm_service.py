"""
GrowthOS CRM & Pipeline Service
Handles stage transitions, pipeline metrics, and 1-click conversion from
EmployerLead to Kodafriq EmployerProfile & Contract.
"""
from datetime import timedelta
from decimal import Decimal
import re
import uuid
import secrets
from django.db import transaction
from django.utils import timezone
from django.contrib.auth import get_user_model
from django.db.models import Sum, Count, Q, F

from apps.accounts.models import EmployerProfile, CandidateProfile
from apps.contracts.models import Contract
from apps.core.services.email_service import EmailService
from apps.growth_os.models import (
    EmployerLead,
    CRMOpportunity,
    CRMActivity,
    TalentReverseMatch,
    LeadConversionInvitation,
)

User = get_user_model()

STAGE_PROBABILITIES = {
    CRMOpportunity.Stage.STAGE_1_DISCOVERED: 10,
    CRMOpportunity.Stage.STAGE_2_QUALIFIED: 20,
    CRMOpportunity.Stage.STAGE_3_HIRING_SIGNAL: 35,
    CRMOpportunity.Stage.STAGE_4_CONTACT_IDENTIFIED: 45,
    CRMOpportunity.Stage.STAGE_5_OUTREACH_SENT: 50,
    CRMOpportunity.Stage.STAGE_6_REPLY_RECEIVED: 65,
    CRMOpportunity.Stage.STAGE_7_MEETING_SCHEDULED: 75,
    CRMOpportunity.Stage.STAGE_8_SHORTLIST_DELIVERED: 85,
    CRMOpportunity.Stage.STAGE_9_INTERVIEWS: 90,
    CRMOpportunity.Stage.STAGE_10_PLACEMENT_WON: 100,
    CRMOpportunity.Stage.CLOSED_LOST: 0,
}


def ensure_opportunities_for_all_leads():
    """
    Guarantees that every EmployerLead in the database has an associated CRMOpportunity
    so it appears seamlessly on the Kanban pipeline board.
    """
    leads_without_opp = EmployerLead.objects.filter(crm_opportunity__isnull=True)
    new_opps = []
    for lead in leads_without_opp:
        new_opps.append(CRMOpportunity(
            lead=lead,
            stage=CRMOpportunity.Stage.STAGE_1_DISCOVERED,
            win_probability_percent=STAGE_PROBABILITIES.get(CRMOpportunity.Stage.STAGE_1_DISCOVERED, 10),
            priority=CRMOpportunity.Priority.HIGH if lead.hiring_intent_score >= 60 else CRMOpportunity.Priority.MEDIUM
        ))
    if new_opps:
        CRMOpportunity.objects.bulk_create(new_opps)


def transition_opportunity_stage(opportunity, new_stage, performed_by=None, notes=""):
    """
    Safely transitions an opportunity to a new Kanban stage, auto-logs a CRMActivity,
    syncs the lead status, and updates win probability.
    """
    if new_stage not in CRMOpportunity.Stage.values:
        raise ValueError(f"Invalid pipeline stage: {new_stage}")

    old_stage = opportunity.stage
    old_stage_display = opportunity.get_stage_display()

    opportunity.stage = new_stage
    opportunity.win_probability_percent = STAGE_PROBABILITIES.get(new_stage, opportunity.win_probability_percent)
    opportunity.save(update_fields=['stage', 'win_probability_percent', 'updated_at'])

    lead = opportunity.lead
    # Synchronize parent lead status
    if new_stage == CRMOpportunity.Stage.STAGE_10_PLACEMENT_WON:
        if lead.status != EmployerLead.Status.CONVERTED:
            lead.status = EmployerLead.Status.CONVERTED
            lead.save(update_fields=['status', 'updated_at'])
    elif new_stage == CRMOpportunity.Stage.CLOSED_LOST:
        if lead.status != EmployerLead.Status.DISQUALIFIED:
            lead.status = EmployerLead.Status.DISQUALIFIED
            lead.save(update_fields=['status', 'updated_at'])
    else:
        if lead.status not in [EmployerLead.Status.IN_PIPELINE, EmployerLead.Status.QUALIFIED]:
            lead.status = EmployerLead.Status.IN_PIPELINE
            lead.save(update_fields=['status', 'updated_at'])

    # Log CRM Stage Change Activity
    new_stage_display = opportunity.get_stage_display()
    details_text = notes.strip() if notes else f"Pipeline stage moved from '{old_stage_display}' to '{new_stage_display}'."
    if opportunity.estimated_monthly_deal_value > 0:
        details_text += f" | Estimated Deal: ${opportunity.estimated_monthly_deal_value:,.2f}/mo"

    CRMActivity.objects.create(
        lead=lead,
        activity_type=CRMActivity.ActivityType.STAGE_CHANGE,
        summary=f"Stage Changed: {new_stage_display}",
        details=details_text,
        performed_by=performed_by
    )

    return opportunity


def get_kanban_board_data(sector=None, priority=None, staff=None, search_query=None):
    """
    Fetches and organizes opportunities across all 10 stages plus CLOSED_LOST,
    calculating pipeline aggregates and deal metrics.
    """
    ensure_opportunities_for_all_leads()

    qs = CRMOpportunity.objects.select_related(
        'lead', 'lead__assigned_staff'
    ).prefetch_related(
        'lead__vacancies', 'lead__contacts'
    )

    # Filters
    if sector:
        qs = qs.filter(lead__industry_vertical=sector)
    if priority:
        qs = qs.filter(priority=priority)
    if staff:
        qs = qs.filter(lead__assigned_staff_id=staff)
    if search_query:
        sq = search_query.strip()
        qs = qs.filter(
            Q(lead__company_name__icontains=sq) |
            Q(lead__domain__icontains=sq) |
            Q(lead__city__icontains=sq)
        )

    # Compute overall active metrics (excluding closed lost)
    active_qs = qs.exclude(stage=CRMOpportunity.Stage.CLOSED_LOST)
    total_active_deals = active_qs.count()

    total_pipeline_val = active_qs.aggregate(
        total=Sum('estimated_monthly_deal_value')
    )['total'] or Decimal('0.00')

    # Weighted Pipeline Value
    weighted_sum = Decimal('0.00')
    for opp in active_qs:
        weight = Decimal(str(opp.win_probability_percent)) / Decimal('100.00')
        weighted_sum += (opp.estimated_monthly_deal_value * weight)

    # Follow-ups needing attention
    today = timezone.localdate()
    overdue_followups = qs.filter(
        next_follow_up_date__lt=today
    ).exclude(stage__in=[CRMOpportunity.Stage.STAGE_10_PLACEMENT_WON, CRMOpportunity.Stage.CLOSED_LOST]).count()

    due_today_followups = qs.filter(
        next_follow_up_date=today
    ).exclude(stage__in=[CRMOpportunity.Stage.STAGE_10_PLACEMENT_WON, CRMOpportunity.Stage.CLOSED_LOST]).count()

    # Build Stage Columns
    stage_choices = list(CRMOpportunity.Stage.choices)
    columns = []

    # Map all opportunities by stage
    opps_by_stage = {}
    for opp in qs.order_by('-estimated_monthly_deal_value', '-updated_at'):
        opps_by_stage.setdefault(opp.stage, []).append(opp)

    for stage_code, stage_label in stage_choices:
        stage_opps = opps_by_stage.get(stage_code, [])
        stage_val = sum((o.estimated_monthly_deal_value for o in stage_opps), Decimal('0.00'))
        columns.append({
            'code': stage_code,
            'label': stage_label,
            'count': len(stage_opps),
            'total_value': stage_val,
            'opportunities': stage_opps,
            'is_lost': stage_code == CRMOpportunity.Stage.CLOSED_LOST,
            'is_won': stage_code == CRMOpportunity.Stage.STAGE_10_PLACEMENT_WON,
        })

    return {
        'columns': columns,
        'total_active_deals': total_active_deals,
        'total_pipeline_value': total_pipeline_val,
        'total_weighted_value': weighted_sum,
        'overdue_followups_count': overdue_followups,
        'due_today_followups_count': due_today_followups,
    }


def _clean_field(value, max_len, default=''):
    """Normalizes nullable strings and prevents PostgreSQL VARCHAR length overflow."""
    text = str(value if value is not None else default).strip()
    if not text and default:
        text = str(default).strip()
    return text[:max_len]


def _clean_phone_field(value, max_len=30):
    """Extracts the primary phone segment and caps it to PostgreSQL EmployerProfile.contact_phone."""
    raw = str(value or '').strip()
    if not raw:
        return ''
    first_segment = re.split(r'[,;/|\n]+', raw)[0].strip()
    return (first_segment or raw)[:max_len]


def _resolve_conversion_email(lead, user_data, primary_contact=None) -> str:
    email = (user_data.get('email') or '').strip().lower()
    if not email and primary_contact and primary_contact.email:
        email = primary_contact.email.strip().lower()
    if not email and getattr(lead, 'contact_email', ''):
        email = lead.contact_email.strip().lower()
    if not email:
        clean_domain = lead.domain or 'employer.local'
        email = f"contact@{clean_domain}"
    return email


def validate_lead_conversion_target(lead, user_data=None):
    """
    Checks target email and OneToOne EmployerProfile conflicts before issuing an approval
    invitation or converting a lead.
    """
    user_data = user_data or {}
    if lead.converted_employer_profile_id:
        raise ValueError(f"'{lead.company_name}' has already been converted into an official Kodafriq Employer.")

    primary_contact = lead.contacts.filter(is_primary=True).first() or lead.contacts.first()
    email = _resolve_conversion_email(lead, user_data, primary_contact=primary_contact)
    existing_user = User.objects.filter(email__iexact=email).first()
    if existing_user:
        existing_profile = EmployerProfile.objects.filter(user=existing_user).first()
        if existing_profile:
            existing_origin = (
                EmployerLead.objects.filter(converted_employer_profile=existing_profile)
                .exclude(pk=lead.pk)
                .first()
            )
            if existing_origin:
                raise ValueError(
                    f"The employer account '{existing_user.email}' is already linked to converted lead "
                    f"'{existing_origin.company_name}'. Please enter a distinct company email for '{lead.company_name}'."
                )
    return email


def _serialize_contract_payload(contract_data):
    """Converts form/service contract_data into JSON-safe types for pending invitations."""
    if not contract_data or not contract_data.get('candidate_id'):
        return None
    rate_val = contract_data.get('rate_per_hour')
    milestone_val = contract_data.get('total_milestone_amount')
    return {
        'candidate_id': str(contract_data.get('candidate_id')),
        'title': _clean_field(contract_data.get('title') or '', 255),
        'contract_type': str(contract_data.get('contract_type') or Contract.ContractType.HOURLY),
        'rate_per_hour': str(rate_val if rate_val not in (None, '') else '25.00'),
        'total_milestone_amount': str(milestone_val if milestone_val not in (None, '') else '0.00'),
        'weekly_hour_limit': max(1, int(contract_data.get('weekly_hour_limit') or 40)),
        'scope_of_work': str(contract_data.get('scope_of_work') or '').strip(),
    }


@transaction.atomic
def convert_lead_to_employer(lead, user_data=None, contract_data=None, performed_by=None):
    """
    Core Conversion Engine:
    Converts an EmployerLead into a full Kodafriq EmployerProfile, links User account,
    creates initial Contract (if candidate selected), advances stage to 10_PLACEMENT_WON,
    and logs immutable CRM audit activities.
    """
    user_data = user_data or {}
    contract_data = contract_data or {}

    primary_contact = lead.contacts.filter(is_primary=True).first() or lead.contacts.first()
    email = validate_lead_conversion_target(lead, user_data)

    # Determine collision-free username compatible with Django UnicodeUsernameValidator
    local_part = email.split('@')[0] if '@' in email else email
    base_username = re.sub(r'[^A-Za-z0-9_@+\-.]', '_', local_part).strip('_')[:25]
    if not base_username:
        base_username = f"emp_{str(lead.id)[:8]}"
    username = base_username
    counter = 1
    while User.objects.filter(username__iexact=username).exclude(email__iexact=email).exists():
        username = f"{base_username[:20]}_{counter}"
        counter += 1

    # Safely derive contact first/last names without assuming non-empty full_name tokens
    contact_name_parts = (
        (primary_contact.full_name or '').split()
        if primary_contact and primary_contact.full_name
        else []
    )
    default_first = contact_name_parts[0] if contact_name_parts else ''
    default_last = ' '.join(contact_name_parts[1:]) if len(contact_name_parts) > 1 else ''
    first_name = _clean_field(
        user_data.get('first_name') if user_data.get('first_name') is not None else default_first,
        150,
    )
    last_name = _clean_field(
        user_data.get('last_name') if user_data.get('last_name') is not None else default_last,
        150,
    )

    # Find or create User (case-insensitive email check prevents duplicate accounts)
    user = User.objects.filter(email__iexact=email).first()
    is_new_user = user is None
    if is_new_user:
        raw_password = user_data.get('password') or secrets.token_urlsafe(12)
        user = User.objects.create_user(
            username=username,
            email=email,
            password=raw_password,
            first_name=first_name,
            last_name=last_name,
            role=User.Role.EMPLOYER,
            is_email_verified=True,
        )
    else:
        if user.role != User.Role.EMPLOYER and not user.is_staff and not user.is_superuser:
            user.role = User.Role.EMPLOYER
            user.save(update_fields=['role'])

    safe_company_name = _clean_field(user_data.get('company_name') or lead.company_name, 200, 'Employer')
    safe_website = _clean_field(user_data.get('website') if user_data.get('website') is not None else lead.website, 200)
    safe_country = _clean_field(user_data.get('country') if user_data.get('country') is not None else lead.country, 100)
    safe_city = _clean_field(user_data.get('city') if user_data.get('city') is not None else lead.city, 150)
    safe_industry = _clean_field(
        user_data.get('industry') or lead.get_industry_vertical_display(),
        120,
        'Healthcare & Revenue Cycle Management',
    )
    safe_company_size = _clean_field(lead.get_company_size_display() if lead.company_size else '', 50)
    raw_title = (
        user_data.get('contact_person_title')
        if user_data.get('contact_person_title') not in (None, '')
        else (primary_contact.job_title if primary_contact else '')
    )
    safe_contact_title = _clean_field(raw_title, 100)
    raw_phone = (
        user_data.get('contact_phone')
        if user_data.get('contact_phone') not in (None, '')
        else (primary_contact.phone if primary_contact else getattr(lead, 'phone', ''))
    )
    safe_contact_phone = _clean_phone_field(raw_phone, 30)

    # Find or update EmployerProfile
    employer_profile, _ = EmployerProfile.objects.get_or_create(
        user=user,
        defaults={
            'company_name': safe_company_name,
            'website': safe_website,
            'country': safe_country,
            'city': safe_city,
            'approval_status': EmployerProfile.ApprovalStatus.APPROVED,
        }
    )

    # Guard OneToOne link against colliding with a previously converted lead
    existing_origin = (
        EmployerLead.objects.filter(converted_employer_profile=employer_profile)
        .exclude(pk=lead.pk)
        .first()
    )
    if existing_origin:
        raise ValueError(
            f"The employer account '{user.email}' is already linked to converted lead "
            f"'{existing_origin.company_name}'. Please enter a distinct company email for '{lead.company_name}'."
        )

    # Sync employer profile fields with lead data
    employer_profile.company_name = safe_company_name
    employer_profile.website = safe_website
    employer_profile.country = safe_country
    employer_profile.city = safe_city
    employer_profile.industry = safe_industry
    if safe_company_size:
        employer_profile.company_size = safe_company_size
    if safe_contact_title:
        employer_profile.contact_person_title = safe_contact_title
    if safe_contact_phone:
        employer_profile.contact_phone = safe_contact_phone
    employer_profile.approval_status = EmployerProfile.ApprovalStatus.APPROVED
    employer_profile.approved_at = timezone.now()
    if lead.notes:
        employer_profile.bio = lead.notes
    employer_profile.save()

    # Link lead to EmployerProfile and update status
    lead.converted_employer_profile = employer_profile
    lead.status = EmployerLead.Status.CONVERTED
    lead.save(update_fields=['converted_employer_profile', 'status', 'updated_at'])

    # Update CRM Opportunity to Stage 10 Won
    opportunity, _ = CRMOpportunity.objects.get_or_create(lead=lead)
    opportunity.stage = CRMOpportunity.Stage.STAGE_10_PLACEMENT_WON
    opportunity.win_probability_percent = 100
    opportunity.save(update_fields=['stage', 'win_probability_percent', 'updated_at'])

    # Provision Contract if candidate selected
    contract = None
    candidate_id = contract_data.get('candidate_id')
    if candidate_id:
        try:
            candidate = CandidateProfile.objects.get(id=candidate_id)
            title = _clean_field(contract_data.get('title') or f"{lead.company_name} - Operations Specialist", 255)
            contract_type = contract_data.get('contract_type') or Contract.ContractType.HOURLY
            rate_val = contract_data.get('rate_per_hour')
            rate = Decimal(str(rate_val if rate_val not in (None, '') else '25.00'))
            milestone_val = contract_data.get('total_milestone_amount')
            milestone_amount = Decimal(str(milestone_val if milestone_val not in (None, '') else '0.00'))
            weekly_hours = max(1, int(contract_data.get('weekly_hour_limit') or 40))
            scope = str(contract_data.get('scope_of_work') or f"Dedicated placement for {lead.company_name}.").strip()

            contract = Contract.objects.create(
                employer=employer_profile,
                candidate=candidate,
                title=title,
                contract_type=contract_type,
                rate_per_hour=rate,
                total_milestone_amount=milestone_amount,
                weekly_hour_limit=weekly_hours,
                scope_of_work=scope,
                status=Contract.Status.PENDING,
            )
        except (CandidateProfile.DoesNotExist, ValueError, TypeError):
            contract = None

    # Log CRM Activity
    summary_text = f"Converted Lead to Employer Profile: {employer_profile.company_name}"[:255]
    contract_detail = f" | Contract Ref: {contract.contract_ref}" if contract else " | No initial contract created."
    details_text = f"User Account: {user.email} (ID: {user.id}){contract_detail}. Stage advanced to 10. Placement Won."

    CRMActivity.objects.create(
        lead=lead,
        activity_type=CRMActivity.ActivityType.STAGE_CHANGE,
        summary=summary_text,
        details=details_text,
        performed_by=performed_by
    )

    return {
        'success': True,
        'user': user,
        'is_new_user': is_new_user,
        'employer_profile': employer_profile,
        'contract': contract,
        'opportunity': opportunity,
    }


@transaction.atomic
def create_conversion_approval_invitation(
    lead,
    user_data=None,
    contract_data=None,
    performed_by=None,
    request=None,
):
    """
    Creates a pending LeadConversionInvitation and emails the employer asking them to
    review and approve their conversion into an official Kodafriq Employer account.
    """
    user_data = dict(user_data or {})
    target_email = validate_lead_conversion_target(lead, user_data)
    user_data['email'] = target_email

    serialized_contract = _serialize_contract_payload(contract_data)
    candidate = None
    if serialized_contract and serialized_contract.get('candidate_id'):
        candidate = CandidateProfile.objects.filter(id=serialized_contract['candidate_id']).first()

    # Supersede older pending invitations for this lead so only the latest link remains active
    LeadConversionInvitation.objects.filter(
        lead=lead,
        status=LeadConversionInvitation.Status.PENDING,
    ).update(status=LeadConversionInvitation.Status.EXPIRED)

    company_name = _clean_field(user_data.get('company_name') or lead.company_name, 200, 'Employer')
    invitation = LeadConversionInvitation.objects.create(
        lead=lead,
        target_email=target_email,
        company_name=company_name,
        user_data=user_data,
        contract_data=serialized_contract,
        status=LeadConversionInvitation.Status.PENDING,
        requested_by=performed_by,
        expires_at=timezone.now() + timedelta(days=14),
    )

    email_sent = EmailService.send_employer_conversion_approval_email(
        invitation=invitation,
        candidate=candidate,
        request=request,
    )

    CRMActivity.objects.create(
        lead=lead,
        activity_type=CRMActivity.ActivityType.EMAIL_SENT,
        summary=f"Sent employer conversion approval email to {target_email}"[:255],
        details=(
            f"Approval invitation {invitation.id} dispatched to {target_email} "
            f"(delivery={'sent' if email_sent else 'failed'}). Awaiting employer approval."
        ),
        performed_by=performed_by,
    )

    return {
        'success': True,
        'invitation': invitation,
        'email_sent': email_sent,
        'target_email': target_email,
    }


@transaction.atomic
def approve_conversion_invitation(invitation_id, password=None, request=None):
    """
    Executes automatic conversion into an official Kodafriq Employer when the prospective
    employer approves their conversion invitation link.
    """
    invitation = LeadConversionInvitation.objects.select_for_update().select_related('lead').get(pk=invitation_id)
    lead = invitation.lead

    if invitation.status == LeadConversionInvitation.Status.APPROVED and lead.converted_employer_profile_id:
        profile = lead.converted_employer_profile
        return {
            'success': True,
            'already_converted': True,
            'invitation': invitation,
            'user': profile.user,
            'is_new_user': False,
            'employer_profile': profile,
            'contract': Contract.objects.filter(employer=profile).order_by('-created_at').first(),
        }

    if invitation.status != LeadConversionInvitation.Status.PENDING or invitation.is_expired:
        if invitation.status == LeadConversionInvitation.Status.PENDING and invitation.is_expired:
            invitation.status = LeadConversionInvitation.Status.EXPIRED
            invitation.save(update_fields=['status'])
        raise ValueError("This employer conversion invitation has expired or is no longer active.")

    user_data = dict(invitation.user_data or {})
    user_data.setdefault('email', invitation.target_email)
    user_data.setdefault('company_name', invitation.company_name)
    if password:
        user_data['password'] = password

    result = convert_lead_to_employer(
        lead=lead,
        user_data=user_data,
        contract_data=invitation.contract_data,
        performed_by=invitation.requested_by,
    )

    invitation.status = LeadConversionInvitation.Status.APPROVED
    invitation.responded_at = timezone.now()
    invitation.save(update_fields=['status', 'responded_at'])

    EmailService.send_employer_conversion_welcome_email(
        user=result['user'],
        employer_profile=result['employer_profile'],
        contract=result.get('contract'),
        is_new_user=result.get('is_new_user', False),
        needs_password_setup=(result.get('is_new_user', False) and not bool(password)),
        request=request,
    )

    result['invitation'] = invitation
    result['already_converted'] = False
    return result


@transaction.atomic
def decline_conversion_invitation(invitation_id, reason=''):
    """Records employer decline on a pending conversion invitation without creating an account."""
    invitation = LeadConversionInvitation.objects.select_for_update().select_related('lead').get(pk=invitation_id)
    if invitation.status == LeadConversionInvitation.Status.PENDING:
        invitation.status = LeadConversionInvitation.Status.DECLINED
        invitation.responded_at = timezone.now()
        invitation.save(update_fields=['status', 'responded_at'])
        CRMActivity.objects.create(
            lead=invitation.lead,
            activity_type=CRMActivity.ActivityType.NOTE,
            summary=f"Employer declined platform conversion invite ({invitation.target_email})"[:255],
            details=(reason or f"Employer clicked Decline on conversion invitation {invitation.id}."),
            performed_by=invitation.requested_by,
        )
    return invitation


