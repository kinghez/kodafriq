"""
apps/growth_os/signals.py
Signal receivers connecting core ecosystem events (Candidate availability changes,
Contract signings, timesheet placements) to the GrowthOS Acquisition & Reverse Matching Engine.
"""
import logging
from django.db import transaction
from django.db.models.signals import post_save, post_delete
from django.dispatch import receiver
from apps.accounts.models import CandidateProfile
from apps.contracts.models import Contract
from apps.growth_os.services.automation import sync_candidate_availability_to_growth

logger = logging.getLogger(__name__)


SCORE_TELEMETRY_FIELDS = frozenset({'kodafriq_verified_score', 'is_verified', 'is_employer_ready'})


@receiver(post_save, sender=CandidateProfile)
def candidate_profile_growth_sync(sender, instance, created, update_fields=None, **kwargs):
    """
    Whenever candidate availability or profile changes, automatically sync
    their readiness with active GrowthOS reverse match opportunities.
    Skips score-only telemetry saves (e.g. GET /dashboard/candidate/) and blank
    newly initialized profiles so candidate page loads stay instantaneous.
    """
    if update_fields is not None and set(update_fields).issubset(SCORE_TELEMETRY_FIELDS):
        return
    if created and not (instance.headline or '').strip() and not instance.skills.exists():
        return
    try:
        with transaction.atomic():
            sync_candidate_availability_to_growth(instance, max_leads=10)
    except Exception as e:
        logger.warning(f"[GrowthOS Signals] Candidate profile sync failed for id={instance.id}: {e}")


@receiver(post_save, sender=Contract)
def contract_status_growth_sync(sender, instance, created, update_fields=None, **kwargs):
    """
    When a contract activates, completes, or terminates, sync candidate availability
    status across employer pipeline shortlists without blocking draft creation or
    poisoning outer atomic transactions.
    """
    if created and instance.status == Contract.Status.PENDING:
        return
    if update_fields is not None and not created and not ({'status', 'candidate', 'candidate_id'} & set(update_fields)):
        return
    try:
        if instance.candidate_id:
            with transaction.atomic():
                sync_candidate_availability_to_growth(instance.candidate, max_leads=10)
    except Exception as e:
        logger.warning(f"[GrowthOS Signals] Contract status sync failed for contract_ref={instance.contract_ref}: {e}")


@receiver(post_delete, sender=Contract)
def contract_delete_growth_sync(sender, instance, **kwargs):
    """
    When a contract is deleted, re-evaluate candidate availability.
    """
    try:
        if instance.candidate_id:
            with transaction.atomic():
                sync_candidate_availability_to_growth(instance.candidate, max_leads=10)
    except Exception as e:
        logger.warning(f"[GrowthOS Signals] Contract deletion sync failed: {e}")

