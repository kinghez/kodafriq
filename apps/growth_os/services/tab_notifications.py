"""
apps/growth_os/services/tab_notifications.py
Per-admin notification badge tracking for GrowthOS top-level tabs
(Contacts, Discovery, Outreach). Each staff/admin user has an independent
database read cursor so badges show newly added items on login/navigation
and clear immediately when that specific admin opens the corresponding tab.
"""
from django.db.models import Q
from django.utils import timezone

from apps.growth_os.models import (
    EmployerLead,
    LeadContact,
    OutreachMessage,
    GrowthOSTabReadState,
)


TRACKED_TABS = (
    GrowthOSTabReadState.Tab.CONTACTS,
    GrowthOSTabReadState.Tab.DISCOVERY,
    GrowthOSTabReadState.Tab.OUTREACH,
)


def mark_growth_os_tab_seen(user, tab: str) -> None:
    """Marks the given GrowthOS tab as seen right now for the specific admin/staff user."""
    if not user or not getattr(user, 'is_authenticated', False):
        return
    if tab not in TRACKED_TABS:
        return
    GrowthOSTabReadState.objects.update_or_create(
        user=user,
        tab=tab,
        defaults={'last_seen_at': timezone.now()},
    )


def get_growth_os_tab_notifications(user) -> dict[str, int]:
    """
    Returns unread counts for `contacts`, `discovery`, and `outreach` scoped
    to the given user's per-tab read cursors.
    """
    zero = {'contacts': 0, 'discovery': 0, 'outreach': 0}
    if not user or not getattr(user, 'is_authenticated', False):
        return zero

    state_map = {
        row.tab: row.last_seen_at
        for row in GrowthOSTabReadState.objects.filter(user=user, tab__in=TRACKED_TABS)
    }
    default_since = getattr(user, 'date_joined', None) or timezone.now()

    contacts_since = state_map.get(GrowthOSTabReadState.Tab.CONTACTS, default_since)
    discovery_since = state_map.get(GrowthOSTabReadState.Tab.DISCOVERY, default_since)
    outreach_since = state_map.get(GrowthOSTabReadState.Tab.OUTREACH, default_since)

    contacts_count = (
        LeadContact.objects.filter(created_at__gt=contacts_since).count()
        + EmployerLead.objects.filter(created_at__gt=contacts_since)
        .filter(Q(phone__gt='') | Q(contact_email__gt=''))
        .exclude(contacts__created_at__gt=contacts_since)
        .count()
    )
    discovery_count = EmployerLead.objects.filter(created_at__gt=discovery_since).count()
    outreach_count = OutreachMessage.objects.filter(
        Q(created_at__gt=outreach_since) | Q(replied_at__gt=outreach_since)
    ).count()

    return {
        'contacts': contacts_count,
        'discovery': discovery_count,
        'outreach': outreach_count,
    }
