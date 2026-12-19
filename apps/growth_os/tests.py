import os
import tempfile
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch, MagicMock
from django.test import TestCase, Client
from django.urls import reverse
from django.utils import timezone
from django.core.management import call_command
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission, Group
from django.core.files.uploadedfile import SimpleUploadedFile

from apps.accounts.models import CandidateProfile, EmployerProfile
from apps.contracts.models import Contract
from apps.growth_os.models import (
    EmployerLead, LeadContact, HiringSignal, TalentReverseMatch,
    CRMOpportunity, CRMActivity, OutreachMessage, GrowthAutomationLog,
    GrowthOSAIConfig, normalize_company_domain
)
from apps.growth_os.services.matcher import compute_lead_reverse_matches
from apps.growth_os.services.intent import calculate_lead_intent_score
from apps.growth_os.services.scraper import extract_skills_from_text, inspect_lead_career_page
from apps.growth_os.services.discovery import (
    search_healthcare_employers, import_discovered_lead, import_leads_from_csv
)
from apps.growth_os.services.automation import (
    poll_and_age_vacancies, apply_hiring_intent_decay,
    archive_dormant_leads, sync_candidate_availability_to_growth,
    generate_weekly_bd_digest, send_weekly_bd_digest_email
)
from apps.growth_os.services.connectors import (
    search_all_connectors, CONNECTOR_REGISTRY,
    LinkedInJobsConnector, IndeedJobsConnector
)

User = get_user_model()


def _grant_growth_os_permission(user):
    perm = Permission.objects.get(content_type__app_label='dashboard', codename='access_growth_os')
    user.user_permissions.add(perm)
    return user


class GrowthOSModelTests(TestCase):
    def setUp(self):
        self.staff_user = User.objects.create_user(
            username='staff_growth',
            email='staff@kodafriq.com',
            password='testpassword123',
            role=User.Role.STAFF
        )

    def test_domain_normalization(self):
        """Tests robust domain cleaning for deduplication."""
        self.assertEqual(normalize_company_domain('https://www.optum.com/en-us/careers'), 'optum.com')
        self.assertEqual(normalize_company_domain('http://ensemblehp.com?ref=google'), 'ensemblehp.com')
        self.assertEqual(normalize_company_domain('WWW.ConiferHealth.COM/'), 'coniferhealth.com')
        self.assertEqual(normalize_company_domain(''), '')

    def test_employer_lead_creation_and_auto_domain(self):
        """Lead saves normalized domain and website automatically."""
        lead = EmployerLead.objects.create(
            company_name='Optum Revenue Solutions',
            website='https://www.optum.com/services/rcm',
            assigned_staff=self.staff_user
        )
        self.assertEqual(lead.domain, 'optum.com')
        self.assertEqual(lead.priority_tier, 4)  # 0 intent, 0 fit -> Tier 4

    def test_intent_score_calculation(self):
        """Tests dynamic multi-variable Hiring Intent Score formula."""
        lead = EmployerLead.objects.create(
            company_name='MedCare Billing Group',
            domain='medcarebilling.com',
            careers_url='https://medcarebilling.com/careers'
        )
        # Base with careers url = 10 pts
        self.assertEqual(lead.recalculate_intent_score(), 10)

        # Add 3 vacancies (+30 pts)
        HiringSignal.objects.create(lead=lead, job_title='Medical Biller 1', days_open=10)
        HiringSignal.objects.create(lead=lead, job_title='Medical Biller 2', days_open=15)
        HiringSignal.objects.create(lead=lead, job_title='Senior Coder', days_open=35, is_persistent=True)  # +30 pts persistent!

        # Add verified contact (+20 pts)
        LeadContact.objects.create(
            lead=lead,
            full_name='Dr. Lisa Ray',
            email='lisa@medcarebilling.com',
            verification_status=LeadContact.VerificationStatus.VERIFIED_VALID,
            is_primary=True
        )

        # Expected score: 10 (careers) + 30 (3 vac) + 30 (persistent) + 20 (verified contact) = 90
        score = lead.recalculate_intent_score()
        self.assertEqual(score, 90)

    def test_priority_tier_quadrants(self):
        """Verifies priority tier quadrants based on Intent and Talent Fit combinations."""
        lead = EmployerLead.objects.create(company_name='Test Lead', domain='testquad.com')

        # Tier 1: High Intent (>=60) + High Fit (>=60)
        lead.hiring_intent_score = 80
        lead.talent_fit_score = 75
        self.assertEqual(lead.priority_tier, 1)

        # Tier 2: High Intent (>=60) + Low Fit (<60)
        lead.hiring_intent_score = 70
        lead.talent_fit_score = 45
        self.assertEqual(lead.priority_tier, 2)

        # Tier 3: Low Intent (<60) + High Fit (>=60)
        lead.hiring_intent_score = 30
        lead.talent_fit_score = 85
        self.assertEqual(lead.priority_tier, 3)

        # Tier 4: Low Intent (<60) + Low Fit (<60)
        lead.hiring_intent_score = 20
        lead.talent_fit_score = 30
        self.assertEqual(lead.priority_tier, 4)

    def test_primary_contact_uniqueness(self):
        """Marking a contact as primary unsets previous primary."""
        lead = EmployerLead.objects.create(company_name='Alpha RCM', domain='alpharcm.com')
        c1 = LeadContact.objects.create(lead=lead, full_name='Alice Smith', is_primary=True)
        self.assertTrue(c1.is_primary)

        c2 = LeadContact.objects.create(lead=lead, full_name='Bob Jones', is_primary=True)
        c1.refresh_from_db()
        self.assertFalse(c1.is_primary)
        self.assertTrue(c2.is_primary)

    def test_reverse_talent_matching_service(self):
        """Tests reverse candidate matching against employer vacancies."""
        lead = EmployerLead.objects.create(
            company_name='Ensemble Health Partners',
            domain='ensemblehp.com',
            industry_vertical=EmployerLead.IndustryVertical.RCM_SERVICES
        )
        HiringSignal.objects.create(
            lead=lead,
            job_title='Inpatient Medical Coder',
            role_category=HiringSignal.RoleCategory.MEDICAL_CODER,
            extracted_skills=['ICD-10', 'DRG', 'CPT']
        )

        cand_user = User.objects.create_user(
            username='talent_coder',
            email='coder@talent.com',
            password='testpassword123',
            first_name='Kofi',
            last_name='Mensah',
            role=User.Role.CANDIDATE
        )
        cand_profile, _ = CandidateProfile.objects.get_or_create(user=cand_user)
        cand_profile.headline = 'Certified Inpatient Medical Coder | CCS, CPC'
        cand_profile.is_verified = True
        cand_profile.is_employer_ready = True
        cand_profile.years_of_experience = 4
        cand_profile.availability_status = CandidateProfile.Availability.IMMEDIATE
        cand_profile.save()

        fit_score = compute_lead_reverse_matches(lead)
        lead.refresh_from_db()

        self.assertGreaterEqual(fit_score, 50)
        self.assertEqual(lead.talent_fit_score, fit_score)
        self.assertTrue(TalentReverseMatch.objects.filter(lead=lead, candidate=cand_profile).exists())


class GrowthOSPhase2DiscoveryTests(TestCase):
    def setUp(self):
        self.staff_user = User.objects.create_user(
            username='bd_scout',
            email='bd_scout@kodafriq.com',
            password='Password123!',
            role=User.Role.STAFF
        )

    def test_search_healthcare_employers_catalog(self):
        """Tests search discovery returning normalized results."""
        results = search_healthcare_employers('billing Texas', limit=5)
        self.assertGreater(len(results), 0)
        first = results[0]
        self.assertIn('company_name', first)
        self.assertIn('domain', first)
        self.assertIn('website', first)

    def test_import_discovered_lead(self):
        """Tests ingesting a discovered organization and deduplication."""
        data = {
            'company_name': 'Apex Revenue Management',
            'domain': 'apexrcm.com',
            'website': 'https://apexrcm.com',
            'careers_url': 'https://apexrcm.com/careers',
            'city': 'Atlanta, GA',
            'country': 'United States',
            'industry_vertical': EmployerLead.IndustryVertical.RCM_SERVICES,
            'snippet': 'Specialty clinic revenue cycle management.'
        }
        lead, created = import_discovered_lead(data, assigned_staff=self.staff_user)
        self.assertTrue(created)
        self.assertEqual(lead.domain, 'apexrcm.com')
        self.assertEqual(lead.assigned_staff, self.staff_user)
        self.assertTrue(hasattr(lead, 'crm_opportunity'))

        # Second import returns same lead
        lead2, created2 = import_discovered_lead(data, assigned_staff=self.staff_user)
        self.assertFalse(created2)
        self.assertEqual(lead.id, lead2.id)

    def test_csv_bulk_import_service(self):
        """Tests bulk CSV ingestion pipeline with multiple rows, aliased headers, and contacts."""
        csv_data = (
            "Company,Website,Careers_URL,City,Vertical,Contact Name,Contact Email,Contact Title\n"
            "Baystate Billing,https://baystatebilling.com,https://baystatebilling.com/jobs,Boston MA,MEDICAL_BILLING,Rachel Green,rachel@baystatebilling.com,VP Operations\n"
            "Lone Star Coding,lonestarcoding.com,,Houston TX,MEDICAL_CODING,Hank Hill,hank@lonestar.com,Billing Director\n"
            ",invalid-no-company.com,,,,,,\n"
        )
        results = import_leads_from_csv(csv_data, assigned_staff=self.staff_user)
        self.assertEqual(results['total'], 3)
        self.assertEqual(results['created'], 2)
        self.assertEqual(results['skipped'], 1)

        # Verify lead and contact were created
        lead = EmployerLead.objects.get(domain='baystatebilling.com')
        self.assertEqual(lead.company_name, 'Baystate Billing')
        self.assertEqual(lead.city, 'Boston MA')
        self.assertEqual(lead.contacts.count(), 1)
        self.assertEqual(lead.contacts.first().full_name, 'Rachel Green')

    def test_skill_extraction_from_text(self):
        """Tests regex extraction of healthcare coding and billing competencies."""
        sample_text = (
            "We are seeking an Inpatient Medical Coder with strong proficiency in ICD-10-CM and CPT coding. "
            "Experience with Epic EHR, DRG assignment, and AHIMA CCS certification preferred."
        )
        skills = extract_skills_from_text(sample_text)
        self.assertIn('ICD-10-CM', skills)
        self.assertIn('CPT', skills)
        self.assertIn('Epic', skills)
        self.assertIn('DRG', skills)
        self.assertIn('CCS', skills)

    def test_career_scraper_offline_html(self):
        """Tests career page inspector against mock HTML response."""
        lead = EmployerLead.objects.create(
            company_name='Premier Health Billing',
            domain='premierhealthbilling.com',
            website='https://premierhealthbilling.com',
            careers_url='https://premierhealthbilling.com/careers'
        )

        mock_html = """
        <html>
            <body>
                <h1>Current Career Opportunities</h1>
                <div class="job-list">
                    <h3>Senior Inpatient Medical Coder</h3>
                    <p>Requires 3+ years experience with ICD-10 and DRG auditing.</p>
                    <a href="/jobs/inpatient-coder">Apply Now</a>

                    <h3>Accounts Receivable & Denial Specialist</h3>
                    <p>Manage payer appeals and claim re-submissions.</p>
                    <a href="/jobs/ar-specialist">Apply Now</a>
                </div>
            </body>
        </html>
        """
        with patch('requests.get') as mock_get:
            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.text = mock_html
            mock_get.return_value = mock_resp

            result = inspect_lead_career_page(lead)
            self.assertTrue(result['success'])
            self.assertEqual(result['vacancies_detected'], 2)
            self.assertTrue(lead.vacancies.filter(job_title__icontains='Medical Coder').exists())
            self.assertTrue(lead.vacancies.filter(job_title__icontains='Receivable').exists())

    def test_management_commands_execution(self):
        """Tests run_lead_discovery and scan_hiring_intent management commands."""
        # Test run_lead_discovery
        call_command('run_lead_discovery', query='medical billing', limit=2)
        self.assertGreater(EmployerLead.objects.count(), 0)

        # Test scan_hiring_intent
        call_command('scan_hiring_intent', rescore_all=True)

        # Test import_leads_csv with temp file
        with tempfile.NamedTemporaryFile('w', suffix='.csv', delete=False) as f:
            f.write("company_name,domain,city\nMetro Billing,metrobilling.com,Chicago IL\n")
            temp_path = f.name

        try:
            call_command('import_leads_csv', temp_path)
            self.assertTrue(EmployerLead.objects.filter(domain='metrobilling.com').exists())
        finally:
            if os.path.exists(temp_path):
                os.remove(temp_path)


class GrowthOSViewTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.staff_user = User.objects.create_user(
            username='staff_rep',
            email='staff_rep@kodafriq.com',
            password='Password123!',
            role=User.Role.STAFF
        )
        _grant_growth_os_permission(self.staff_user)
        self.regular_candidate = User.objects.create_user(
            username='cand_user',
            email='cand@test.com',
            password='Password123!',
            role=User.Role.CANDIDATE
        )
        self.lead = EmployerLead.objects.create(
            company_name='GeBBS Healthcare Solutions',
            domain='gebbs.com',
            industry_vertical=EmployerLead.IndustryVertical.HEALTHCARE_BPO,
            assigned_staff=self.staff_user,
            hiring_intent_score=75,
            talent_fit_score=80
        )

    def test_anonymous_access_denied(self):
        """Anonymous user is redirected to login for GrowthOS views."""
        response = self.client.get(reverse('growth_os:dashboard'))
        self.assertEqual(response.status_code, 302)
        self.assertIn('/accounts/login/', response.url)

    def test_candidate_access_restricted(self):
        """Non-staff user (candidate) is forbidden / redirected with error."""
        self.client.login(username='cand_user', password='Password123!')
        response = self.client.get(reverse('growth_os:dashboard'))
        self.assertEqual(response.status_code, 302)
        self.assertIn('/dashboard/staff/', response.url)

    def test_staff_without_growth_os_permission_blocked(self):
        """Staff users without dashboard.access_growth_os cannot access GrowthOS or see sidebar link."""
        unpermitted_staff = User.objects.create_user(
            username='no_growth_staff',
            email='no_growth@kodafriq.com',
            password='Password123!',
            role=User.Role.STAFF,
            is_staff=True,
        )
        self.client.login(username='no_growth_staff', password='Password123!')

        dash_res = self.client.get(reverse('dashboard:staff'))
        self.assertEqual(dash_res.status_code, 200)
        self.assertNotContains(dash_res, '<span>GrowthOS Acquisition</span>')

        for url in [
            reverse('growth_os:dashboard'),
            reverse('growth_os:pipeline_kanban'),
            reverse('growth_os:outreach_queue'),
            reverse('growth_os:discovery_hub'),
        ]:
            res = self.client.get(url)
            self.assertEqual(res.status_code, 302)
            self.assertIn('/dashboard/staff/', res.url)

        ajax_res = self.client.post(
            reverse('growth_os:pipeline_update_stage'),
            data={'opportunity_id': '00000000-0000-0000-0000-000000000001', 'stage': 'STAGE_5_OUTREACH_SENT'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(ajax_res.status_code, 403)
        self.assertFalse(ajax_res.json()['success'])

    def test_staff_with_group_growth_os_permission_allowed(self):
        """Staff users granted dashboard.access_growth_os via a Django Group can access GrowthOS."""
        bd_group = Group.objects.create(name='GrowthOS BD Group')
        perm = Permission.objects.get(content_type__app_label='dashboard', codename='access_growth_os')
        bd_group.permissions.add(perm)

        group_staff = User.objects.create_user(
            username='group_growth_staff',
            email='group_growth@kodafriq.com',
            password='Password123!',
            role=User.Role.STAFF,
            is_staff=True,
        )
        group_staff.groups.add(bd_group)

        self.client.login(username='group_growth_staff', password='Password123!')
        dash_res = self.client.get(reverse('dashboard:staff'))
        self.assertContains(dash_res, '<span>GrowthOS Acquisition</span>')
        self.assertEqual(self.client.get(reverse('growth_os:dashboard')).status_code, 200)
        self.assertEqual(self.client.get(reverse('growth_os:pipeline_kanban')).status_code, 200)

    def test_superuser_has_default_full_growth_os_access(self):
        """Superusers have unrestricted default access to GrowthOS without explicit user_permissions."""
        su = User.objects.create_superuser(
            username='growth_superuser',
            email='su@kodafriq.com',
            password='Password123!',
        )
        self.client.force_login(su)
        dash_res = self.client.get(reverse('dashboard:staff'))
        self.assertEqual(dash_res.status_code, 200)
        self.assertContains(dash_res, '<span>GrowthOS Acquisition</span>')
        self.assertEqual(self.client.get(reverse('growth_os:dashboard')).status_code, 200)
        self.assertEqual(self.client.get(reverse('growth_os:pipeline_kanban')).status_code, 200)

    def test_staff_dashboard_view_success(self):
        """Staff user can access GrowthOS dashboard successfully."""
        self.client.login(username='staff_rep', password='Password123!')
        response = self.client.get(reverse('growth_os:dashboard'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'GrowthOS Acquisition Engine')
        self.assertContains(response, 'GeBBS Healthcare Solutions')
        self.assertContains(response, 'Tier 1')

    def test_staff_lead_directory_view(self):
        """Staff user can view and filter leads list."""
        self.client.login(username='staff_rep', password='Password123!')
        response = self.client.get(reverse('growth_os:lead_list'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'GeBBS Healthcare Solutions')
        self.assertContains(response, 'gebbs.com')

    def test_staff_lead_detail_view(self):
        """Staff user can view full lead dossier."""
        self.client.login(username='staff_rep', password='Password123!')
        response = self.client.get(reverse('growth_os:lead_detail', args=[self.lead.id]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'GeBBS Healthcare Solutions')
        self.assertContains(response, 'Hiring Intent Score')
        self.assertContains(response, 'Kodafriq Talent Fit')

    def test_discovery_hub_view(self):
        """Staff can access discovery console and execute searches."""
        self.client.login(username='staff_rep', password='Password123!')
        res = self.client.get(reverse('growth_os:discovery_hub'))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'Multi-Source Employer Discovery Engine')

        # Run query
        res_q = self.client.get(reverse('growth_os:discovery_hub') + '?q=billing')
        self.assertEqual(res_q.status_code, 200)
        self.assertContains(res_q, 'Discovered')

    def test_hiring_intent_view(self):
        """Staff can access Employer Hiring Intent Detection Engine console."""
        self.client.login(username='staff_rep', password='Password123!')
        res = self.client.get(reverse('growth_os:hiring_intent'))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'Employer Hiring Intent Detection')
        self.assertContains(res, 'Total Employers Monitored')
        self.assertContains(res, 'With Hiring Signals')
        self.assertContains(res, 'High-Intent Employers')
        self.assertContains(res, 'Ready for Outreach')
        self.assertContains(res, 'Top Hiring Signals')
        self.assertContains(res, 'By Industry')
        self.assertContains(res, 'Employers with Hiring Intent')

    def test_lead_sourcing_view(self):
        """Staff can access Automated Employer Lead Sourcing console, export CSV, toggle sources, and run sourcing."""
        self.client.login(username='staff_rep', password='Password123!')
        res = self.client.get(reverse('growth_os:lead_sourcing'))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'Automated Employer Lead Sourcing')
        self.assertContains(res, 'New Leads Found')
        self.assertContains(res, 'Qualified Leads')
        self.assertContains(res, 'High-Priority Leads')
        self.assertContains(res, 'Last Scan Duration')
        self.assertContains(res, 'Sourcing Sources')
        self.assertContains(res, 'Lead Sourcing Performance')
        self.assertContains(res, 'Lead Categories')
        self.assertContains(res, 'Discovered Employers')
        self.assertContains(res, 'Go to Outreach')
        # Live DB lead created in setUp is rendered
        self.assertContains(res, 'GeBBS Healthcare Solutions')

        # Range switching (30d / 90d)
        res_30 = self.client.get(reverse('growth_os:lead_sourcing') + '?range=30d&sort=location')
        self.assertEqual(res_30.status_code, 200)

        # Live CSV Export
        res_csv = self.client.get(reverse('growth_os:lead_sourcing') + '?export=csv')
        self.assertEqual(res_csv.status_code, 200)
        self.assertEqual(res_csv['Content-Type'], 'text/csv')
        self.assertContains(res_csv, 'GeBBS Healthcare Solutions')

        # AJAX source toggle
        res_toggle = self.client.post(
            reverse('growth_os:lead_sourcing'),
            data='{"action": "toggle_source", "source_key": "GOOGLE_SEARCH", "enabled": false}',
            content_type='application/json'
        )
        self.assertEqual(res_toggle.status_code, 200)
        self.assertFalse(res_toggle.json()['enabled'])

        # Run sourcing scan POST
        res_run = self.client.post(reverse('growth_os:lead_sourcing'), data={
            'action': 'run_sourcing',
            'query': 'medical billing',
            'country': 'United States',
            'source_key': 'ALL',
        })
        self.assertEqual(res_run.status_code, 302)
        self.assertGreater(EmployerLead.objects.count(), 1)

    def test_discovery_single_import_action(self):
        """Staff can import a discovered organization via POST."""
        self.client.login(username='staff_rep', password='Password123!')
        data = {
            'company_name': 'Dallas Medical Billing Group',
            'domain': 'dallasmedbilling.com',
            'website': 'https://dallasmedbilling.com',
            'city': 'Dallas, TX',
            'country': 'United States',
            'industry_vertical': EmployerLead.IndustryVertical.MEDICAL_BILLING
        }
        res = self.client.post(reverse('growth_os:discovery_import'), data=data)
        self.assertEqual(res.status_code, 302)
        self.assertTrue(EmployerLead.objects.filter(domain='dallasmedbilling.com').exists())

    def test_csv_import_views(self):
        """Staff can access CSV import page and download sample template."""
        self.client.login(username='staff_rep', password='Password123!')

        # Download sample template
        res_sample = self.client.get(reverse('growth_os:download_sample_csv'))
        self.assertEqual(res_sample.status_code, 200)
        self.assertEqual(res_sample['Content-Type'], 'text/csv')
        self.assertIn('attachment; filename="kodafriq_growth_os_leads_template.csv"', res_sample['Content-Disposition'])

        # Upload CSV
        csv_file = SimpleUploadedFile(
            "test_leads.csv",
            b"company_name,domain,city\nAustin Coding Partners,austincoding.com,Austin TX\n",
            content_type="text/csv"
        )
        res_upload = self.client.post(reverse('growth_os:lead_import_csv'), {'csv_file': csv_file})
        self.assertEqual(res_upload.status_code, 200)
        self.assertContains(res_upload, 'CSV Import Finished')
        self.assertTrue(EmployerLead.objects.filter(domain='austincoding.com').exists())

    def test_scan_careers_action(self):
        """Staff can trigger web scan for a lead."""
        self.client.login(username='staff_rep', password='Password123!')
        with patch('apps.growth_os.views.inspect_lead_career_page') as mock_scan:
            mock_scan.return_value = {
                'success': True,
                'vacancies_detected': 3,
                'new_vacancies_added': 2,
                'intent_score': 85,
                'fit_score': 90
            }
            res = self.client.post(reverse('growth_os:lead_scan_careers', args=[self.lead.id]))
            self.assertEqual(res.status_code, 302)
            mock_scan.assert_called_once_with(self.lead)


class GrowthOSPhase3OutreachTests(TestCase):
    """
    Test suite for Phase 3: Reverse Matching, AI-Powered Multi-Sector Outreach
    Generation (Steps 1-3 Cadence), Staff Approval Queue, and Public Talent Dossiers.
    """
    def setUp(self):
        self.staff_user = User.objects.create_user(
            username='staff_growth_rep',
            email='growth_rep@kodafriq.com',
            password='Password123!',
            role=User.Role.STAFF
        )
        _grant_growth_os_permission(self.staff_user)

        cand_user = User.objects.create_user(
            username='candidate_jane',
            email='jane@kodafriq.com',
            password='Password123!',
            role=User.Role.CANDIDATE
        )
        self.cand_profile, _ = CandidateProfile.objects.get_or_create(user=cand_user)
        self.cand_profile.headline = 'Senior Inpatient Coder & Auditor (CPC, CCS)'
        self.cand_profile.years_of_experience = 6
        self.cand_profile.is_verified = True
        self.cand_profile.is_employer_ready = True
        self.cand_profile.kodafriq_verified_score = 94
        self.cand_profile.save()

        # 1. Healthcare Lead
        self.health_lead = EmployerLead.objects.create(
            company_name='HealthFirst Solutions',
            domain='healthfirst.org',
            industry_vertical=EmployerLead.IndustryVertical.RCM_SERVICES,
            hiring_intent_score=85,
            talent_fit_score=90,
            assigned_staff=self.staff_user
        )
        self.health_match = TalentReverseMatch.objects.create(
            lead=self.health_lead,
            candidate=self.cand_profile,
            match_score=95,
            matched_skills=['Inpatient Coding', 'ICD-10-CM', 'DRG'],
            is_shortlisted=True
        )
        self.health_contact = LeadContact.objects.create(
            lead=self.health_lead,
            full_name='Sarah Connor',
            email='sarah@healthfirst.org',
            job_title='VP of Revenue Cycle',
            is_primary=True
        )
        self.health_signal = HiringSignal.objects.create(
            lead=self.health_lead,
            job_title='Inpatient Medical Coder',
            is_active=True
        )

        # 2. IT Lead
        self.it_lead = EmployerLead.objects.create(
            company_name='CloudNova Technologies',
            domain='cloudnova.io',
            industry_vertical=EmployerLead.IndustryVertical.IT_SOFTWARE_DEV,
            hiring_intent_score=80,
            talent_fit_score=85,
            assigned_staff=self.staff_user
        )
        self.it_contact = LeadContact.objects.create(
            lead=self.it_lead,
            full_name='Alex Chen',
            email='alex@cloudnova.io',
            job_title='Engineering Director',
            is_primary=True
        )
        self.it_signal = HiringSignal.objects.create(
            lead=self.it_lead,
            job_title='Senior Python & Cloud Engineer',
            is_active=True
        )

        # 3. Finance Lead
        self.fin_lead = EmployerLead.objects.create(
            company_name='Apex Capital Advisory',
            domain='apexcap.com',
            industry_vertical=EmployerLead.IndustryVertical.FINANCE_ACCOUNTING,
            hiring_intent_score=50,
            talent_fit_score=50,
            assigned_staff=self.staff_user
        )
        self.fin_contact = LeadContact.objects.create(
            lead=self.fin_lead,
            full_name='David Morgan',
            email='david@apexcap.com',
            job_title='Chief Financial Officer',
            is_primary=True
        )

    def test_outreach_pitch_generator_sectors_and_steps(self):
        """Verifies multi-sector AI pitch generation across Email & LinkedIn cadences (Steps 1, 2, 3)."""
        from apps.growth_os.services.outreach_generator import generate_outreach_pitch

        # 1. Healthcare Step 1 Email
        health_msg = generate_outreach_pitch(
            lead=self.health_lead,
            contact=self.health_contact,
            channel=OutreachMessage.Channel.EMAIL,
            sequence_step=1
        )
        self.assertEqual(health_msg.status, OutreachMessage.Status.DRAFT_PENDING_APPROVAL)
        self.assertEqual(health_msg.sequence_step, 1)
        self.assertIn("Sarah", health_msg.body_text)
        self.assertIn("HealthFirst Solutions", health_msg.body_text)
        self.assertIn("/growth-os/shortlist/", health_msg.body_text)
        self.assertIn("Inpatient Medical Coder", health_msg.body_text)

        # 2. IT Step 1 LinkedIn
        it_msg = generate_outreach_pitch(
            lead=self.it_lead,
            contact=self.it_contact,
            channel=OutreachMessage.Channel.LINKEDIN,
            sequence_step=1
        )
        self.assertEqual(it_msg.channel, OutreachMessage.Channel.LINKEDIN)
        self.assertIn("Alex", it_msg.body_text)
        self.assertIn("Senior Python & Cloud Engineer", it_msg.body_text)
        self.assertIn("/growth-os/shortlist/", it_msg.body_text)

        # 3. IT Step 2 Follow-Up Email (Value-Add & Trial)
        it_msg_step2 = generate_outreach_pitch(
            lead=self.it_lead,
            contact=self.it_contact,
            channel=OutreachMessage.Channel.EMAIL,
            sequence_step=2
        )
        self.assertEqual(it_msg_step2.sequence_step, 2)
        self.assertIn("Two-Week Risk-Free Trial", it_msg_step2.body_text)

        # 4. Finance Step 3 Break-Up Email
        fin_msg_step3 = generate_outreach_pitch(
            lead=self.fin_lead,
            contact=self.fin_contact,
            channel=OutreachMessage.Channel.EMAIL,
            sequence_step=3
        )
        self.assertEqual(fin_msg_step3.sequence_step, 3)
        self.assertIn("Closing the loop", fin_msg_step3.subject)
        self.assertIn("close your file", fin_msg_step3.body_text)

    def test_outreach_queue_view(self):
        """Staff can view and filter outreach messages in the approval queue."""
        from apps.growth_os.services.outreach_generator import generate_outreach_pitch

        # Create a sample message
        generate_outreach_pitch(lead=self.health_lead, contact=self.health_contact, channel='EMAIL', sequence_step=1)

        # Anonymous cannot access
        res_anon = self.client.get(reverse('growth_os:outreach_queue'))
        self.assertEqual(res_anon.status_code, 302)

        # Authenticated staff can access
        self.client.login(username='staff_growth_rep', password='Password123!')
        res = self.client.get(reverse('growth_os:outreach_queue'))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'HealthFirst Solutions')
        self.assertContains(res, 'Sarah Connor')
        self.assertContains(res, 'Pending Review')

        # Filter by sent
        res_sent = self.client.get(reverse('growth_os:outreach_queue') + '?status=SENT')
        self.assertEqual(res_sent.status_code, 200)

    def test_outreach_generate_view_post(self):
        """Staff can trigger AI pitch generation via POST."""
        self.client.login(username='staff_growth_rep', password='Password123!')
        data = {
            'channel': 'EMAIL',
            'sequence_step': '1',
            'contact_id': str(self.it_contact.id)
        }
        res = self.client.post(reverse('growth_os:outreach_generate', args=[self.it_lead.id]), data=data)
        self.assertEqual(res.status_code, 302)
        self.assertTrue(OutreachMessage.objects.filter(lead=self.it_lead, sequence_step=1).exists())

    def test_outreach_approve_and_send(self):
        """Staff approval marks outreach as SENT, advances CRM pipeline, and logs activity."""
        self.client.login(username='staff_growth_rep', password='Password123!')
        from apps.growth_os.services.outreach_generator import generate_outreach_pitch

        msg = generate_outreach_pitch(lead=self.health_lead, contact=self.health_contact, channel='EMAIL', sequence_step=1)
        self.assertEqual(msg.status, OutreachMessage.Status.DRAFT_PENDING_APPROVAL)

        approve_data = {
            'subject': 'Updated Custom Subject Line',
            'body_text': 'Polished email body text.'
        }
        res = self.client.post(reverse('growth_os:outreach_approve', args=[msg.id]), data=approve_data)
        self.assertEqual(res.status_code, 302)

        msg.refresh_from_db()
        self.assertEqual(msg.status, OutreachMessage.Status.SENT)
        self.assertEqual(msg.subject, 'Updated Custom Subject Line')
        self.assertIsNotNone(msg.sent_at)

        # Opportunity stage should advance
        opp = CRMOpportunity.objects.get(lead=self.health_lead)
        self.assertEqual(opp.stage, CRMOpportunity.Stage.STAGE_5_OUTREACH_SENT)

        # CRM activity logged
        self.assertTrue(CRMActivity.objects.filter(lead=self.health_lead, activity_type=CRMActivity.ActivityType.EMAIL_SENT).exists())

    def test_outreach_reject(self):
        """Staff can reject/archive draft outreach message."""
        self.client.login(username='staff_growth_rep', password='Password123!')
        from apps.growth_os.services.outreach_generator import generate_outreach_pitch

        msg = generate_outreach_pitch(lead=self.health_lead, contact=self.health_contact, channel='EMAIL', sequence_step=1)
        res = self.client.post(reverse('growth_os:outreach_reject', args=[msg.id]))
        self.assertEqual(res.status_code, 302)

        msg.refresh_from_db()
        self.assertEqual(msg.status, OutreachMessage.Status.REJECTED)

    def test_outreach_record_reply(self):
        """Staff can log incoming prospect reply, which advances pipeline to STAGE_6_REPLY_RECEIVED."""
        self.client.login(username='staff_growth_rep', password='Password123!')
        from apps.growth_os.services.outreach_generator import generate_outreach_pitch

        msg = generate_outreach_pitch(lead=self.health_lead, contact=self.health_contact, channel='EMAIL', sequence_step=1)
        msg.status = OutreachMessage.Status.SENT
        msg.save()

        reply_data = {
            'sentiment': 'positive',
            'reply_notes': 'Prospect replied wanting a discovery call this Thursday.'
        }
        res = self.client.post(reverse('growth_os:outreach_reply', args=[msg.id]), data=reply_data)
        self.assertEqual(res.status_code, 302)

        msg.refresh_from_db()
        self.assertEqual(msg.status, OutreachMessage.Status.REPLIED)
        self.assertIn('discovery call this Thursday', msg.reply_notes)

        opp = CRMOpportunity.objects.get(lead=self.health_lead)
        self.assertEqual(opp.stage, CRMOpportunity.Stage.STAGE_6_REPLY_RECEIVED)

    def test_public_candidate_shortlist_dossier_anonymous(self):
        """Prospective employers can view their unguessable candidate shortlist link WITHOUT logging in."""
        res = self.client.get(reverse('growth_os:public_shortlist', args=[self.health_lead.id]))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'HealthFirst Solutions')
        self.assertContains(res, 'Pre-Vetted Specialists Ready to Accelerate')
        self.assertContains(res, '14-Day Zero-Risk Trial')
        self.assertContains(res, 'Candidate J.')
        self.assertNotContains(res, 'jane@kodafriq.com')
        self.assertNotContains(res, 'Candidate #KF-')

    def test_public_shortlist_inquiry_submission(self):
        """Prospective employer submits interview request from the public shortlist page."""
        inquiry_data = {
            'full_name': 'Marcus Vance',
            'work_email': 'm.vance@healthfirst.org',
            'phone': '+1 555-019-2834',
            'requested_roles': 'Inpatient Coder #KF-842',
            'message': 'We are looking to interview this candidate for our inpatient backlog immediately.'
        }
        res = self.client.post(reverse('growth_os:public_shortlist_inquire', args=[self.health_lead.id]), data=inquiry_data)
        self.assertEqual(res.status_code, 302)

        # Contact created or updated
        contact = LeadContact.objects.filter(lead=self.health_lead, email='m.vance@healthfirst.org').first()
        self.assertIsNotNone(contact)
        self.assertEqual(contact.full_name, 'Marcus Vance')

        # Opportunity stage advanced to STAGE_6_REPLY_RECEIVED
        opp = CRMOpportunity.objects.get(lead=self.health_lead)
        self.assertEqual(opp.stage, CRMOpportunity.Stage.STAGE_6_REPLY_RECEIVED)

        # CRM activity logged
        act = CRMActivity.objects.filter(lead=self.health_lead, activity_type=CRMActivity.ActivityType.NOTE).first()
        self.assertIsNotNone(act)
        self.assertIn("Marcus Vance", act.summary)


class Phase4KanbanAndConversionTests(TestCase):
    """
    Automated tests for Phase 4:
    - 10-Stage Interactive Kanban Pipeline
    - AJAX Drag-and-Drop Stage Transitions & Audit Activity Logging
    - 1-Click Conversion: EmployerLead -> EmployerProfile + User + Contract
    - Executive KPI Metrics & Follow-Up Reminders
    """
    def setUp(self):
        self.staff_user = User.objects.create_user(
            username='staff_bd_lead',
            email='bd@kodafriq.com',
            password='testpassword123',
            role=User.Role.STAFF
        )
        _grant_growth_os_permission(self.staff_user)
        self.candidate_user = User.objects.create_user(
            username='cand_billing_star',
            email='star@kodafriq.com',
            password='testpassword123',
            role=User.Role.CANDIDATE
        )
        self.candidate = CandidateProfile.objects.get(user=self.candidate_user)
        self.candidate.headline = "Senior Medical Coder | CPC, CCS"
        self.candidate.years_of_experience = 5
        self.candidate.is_employer_ready = True
        self.candidate.save()

        # Healthcare Lead
        self.health_lead = EmployerLead.objects.create(
            company_name='Apex Health Partners',
            domain='apexhealth.com',
            website='https://apexhealth.com',
            industry_vertical=EmployerLead.IndustryVertical.MEDICAL_BILLING,
            hiring_intent_score=85,
            talent_fit_score=90,
            assigned_staff=self.staff_user
        )
        self.health_contact = LeadContact.objects.create(
            lead=self.health_lead,
            full_name='Dr. Evelyn Hayes',
            job_title='VP Revenue Cycle',
            email='evelyn@apexhealth.com',
            phone='+1 555-223-9900',
            is_primary=True
        )
        self.health_opp = CRMOpportunity.objects.create(
            lead=self.health_lead,
            stage=CRMOpportunity.Stage.STAGE_1_DISCOVERED,
            estimated_monthly_deal_value=Decimal('4500.00'),
            target_roles_count=2,
            win_probability_percent=10
        )

        # Reverse match
        self.match = TalentReverseMatch.objects.create(
            lead=self.health_lead,
            candidate=self.candidate,
            match_score=Decimal('92.00'),
            is_shortlisted=True
        )

        self.client = Client()
        self.client.login(username='staff_bd_lead', password='testpassword123')

    def test_crm_stage_transition_logic(self):
        """Tests transitioning pipeline stages updates probabilities, logs activity and syncs lead status."""
        from apps.growth_os.services.crm_service import transition_opportunity_stage

        # Transition to Stage 7: Meeting Scheduled
        transition_opportunity_stage(
            opportunity=self.health_opp,
            new_stage=CRMOpportunity.Stage.STAGE_7_MEETING_SCHEDULED,
            performed_by=self.staff_user,
            notes="Discovery meeting confirmed for Tuesday 2 PM EST."
        )

        self.health_opp.refresh_from_db()
        self.assertEqual(self.health_opp.stage, CRMOpportunity.Stage.STAGE_7_MEETING_SCHEDULED)
        self.assertEqual(self.health_opp.win_probability_percent, 75)

        self.health_lead.refresh_from_db()
        self.assertEqual(self.health_lead.status, EmployerLead.Status.IN_PIPELINE)

        # Audit Activity Logged
        activity = CRMActivity.objects.filter(lead=self.health_lead, activity_type=CRMActivity.ActivityType.STAGE_CHANGE).first()
        self.assertIsNotNone(activity)
        self.assertIn("7. Meeting Scheduled", activity.summary)
        self.assertIn("Discovery meeting confirmed", activity.details)

    def test_kanban_board_data_service(self):
        """Verifies kanban data aggregation, 10 columns, and deal calculations."""
        from apps.growth_os.services.crm_service import get_kanban_board_data

        data = get_kanban_board_data()
        self.assertGreaterEqual(len(data['columns']), 10)
        self.assertEqual(data['total_active_deals'], 1)
        self.assertEqual(data['total_pipeline_value'], Decimal('4500.00'))

        # Filter by sector
        filtered = get_kanban_board_data(sector=EmployerLead.IndustryVertical.MEDICAL_BILLING)
        self.assertEqual(filtered['total_active_deals'], 1)

        empty_filtered = get_kanban_board_data(sector=EmployerLead.IndustryVertical.HEALTHCARE_BPO)
        self.assertEqual(empty_filtered['total_active_deals'], 0)

    def test_pipeline_kanban_view_access(self):
        """Staff can view the interactive Kanban pipeline board; unauthenticated users are blocked."""
        res = self.client.get(reverse('growth_os:pipeline_kanban'))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'Apex Health Partners')
        self.assertContains(res, 'Sales Pipeline Kanban')
        self.assertContains(res, '4500')

        # Anonymous user blocked
        anon_client = Client()
        anon_res = anon_client.get(reverse('growth_os:pipeline_kanban'))
        self.assertNotEqual(anon_res.status_code, 200)

    def test_sales_crm_console_live_metrics_and_mobile_js_clean(self):
        """Verifies redesigned Sales CRM KPIs, 5 stage columns, bottom workbench, and clean inline JS."""
        import re
        import shutil
        import subprocess
        import tempfile

        CRMActivity.objects.create(
            lead=self.health_lead,
            activity_type=CRMActivity.ActivityType.MEETING,
            summary="Discovery call with VP Revenue Cycle",
            details="Confirmed 2 immediate openings.",
            performed_by=self.staff_user,
        )
        self.health_opp.next_follow_up_date = timezone.localdate() + timedelta(days=2)
        self.health_opp.save(update_fields=['next_follow_up_date'])

        res = self.client.get(reverse('growth_os:pipeline_kanban') + '?days=90')
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'Employer Sales CRM &amp; Opportunity Management')
        self.assertContains(res, 'Total Employers')
        self.assertContains(res, 'Active Opportunities')
        self.assertContains(res, 'Meetings Scheduled')
        self.assertContains(res, 'Conversion Rate')
        self.assertContains(res, '1. Discovered')
        self.assertContains(res, '2. Qualified')
        self.assertContains(res, '3. Hiring Signal')
        self.assertContains(res, '4. Contact Identified')
        self.assertContains(res, '5. Contacted')
        self.assertContains(res, 'Communication History')
        self.assertContains(res, 'Upcoming Tasks')
        self.assertContains(res, 'Opportunity Performance')
        self.assertContains(res, 'crm-kpi-grid')
        self.assertContains(res, 'crm-pipeline-grid')
        self.assertContains(res, 'crm-workbench-grid')
        self.assertContains(res, 'Discovery call with VP Revenue Cycle')

        node_bin = shutil.which('node')
        if node_bin:
            html = res.content.decode('utf-8')
            scripts = re.findall(r'<script>(.*?)</script>', html, flags=re.DOTALL)
            self.assertTrue(scripts)
            for idx, js_code in enumerate(scripts):
                with tempfile.NamedTemporaryFile('w', suffix='.js', delete=False) as tmp:
                    tmp.write(js_code)
                    tmp_path = tmp.name
                try:
                    proc = subprocess.run([node_bin, '--check', tmp_path], capture_output=True, text=True)
                    self.assertEqual(proc.returncode, 0, f"JS syntax error in CRM script #{idx}: {proc.stderr}")
                finally:
                    os.unlink(tmp_path)

    def test_pipeline_update_stage_ajax(self):
        """AJAX drag-and-drop call successfully updates opportunity stage and returns JSON."""
        post_data = {
            'opportunity_id': str(self.health_opp.id),
            'stage': CRMOpportunity.Stage.STAGE_8_SHORTLIST_DELIVERED,
            'notes': 'Candidate shortlist dossier shared via email.'
        }
        res = self.client.post(reverse('growth_os:pipeline_update_stage'), data=post_data)
        self.assertEqual(res.status_code, 200)

        json_data = res.json()
        self.assertTrue(json_data['success'])
        self.assertEqual(json_data['new_stage'], CRMOpportunity.Stage.STAGE_8_SHORTLIST_DELIVERED)
        self.assertEqual(json_data['win_probability'], 85)

        self.health_opp.refresh_from_db()
        self.assertEqual(self.health_opp.stage, CRMOpportunity.Stage.STAGE_8_SHORTLIST_DELIVERED)

    def test_pipeline_update_stage_invalid_rejected(self):
        """Invalid stage codes are rejected with 400 error."""
        post_data = {
            'opportunity_id': str(self.health_opp.id),
            'stage': 'INVALID_NONEXISTENT_STAGE'
        }
        res = self.client.post(reverse('growth_os:pipeline_update_stage'), data=post_data)
        self.assertEqual(res.status_code, 400)
        self.assertFalse(res.json()['success'])

    def test_1_click_conversion_service_and_contract(self):
        """Converts EmployerLead into EmployerProfile, User account, and drafted Contract."""
        from apps.growth_os.services.crm_service import convert_lead_to_employer
        from apps.contracts.models import Contract
        from apps.accounts.models import EmployerProfile

        user_data = {
            'email': 'evelyn.hayes@apexhealth.com',
            'first_name': 'Evelyn',
            'last_name': 'Hayes',
            'company_name': 'Apex Health Partners LLC',
            'industry': 'Healthcare Revenue Cycle',
            'country': 'United States',
            'city': 'Atlanta, GA'
        }
        contract_data = {
            'candidate_id': str(self.candidate.id),
            'title': 'Senior Medical Coder - Full Time Remote',
            'contract_type': Contract.ContractType.HOURLY,
            'rate_per_hour': Decimal('28.50'),
            'weekly_hour_limit': 40,
            'scope_of_work': 'Inpatient chart coding in Epic EHR.'
        }

        result = convert_lead_to_employer(
            lead=self.health_lead,
            user_data=user_data,
            contract_data=contract_data,
            performed_by=self.staff_user
        )

        self.assertTrue(result['success'])

        # User verified
        new_user = result['user']
        self.assertEqual(new_user.email, 'evelyn.hayes@apexhealth.com')
        self.assertEqual(new_user.role, User.Role.EMPLOYER)

        # EmployerProfile verified
        profile = result['employer_profile']
        self.assertEqual(profile.company_name, 'Apex Health Partners LLC')
        self.assertEqual(profile.approval_status, EmployerProfile.ApprovalStatus.APPROVED)

        # Lead updated
        self.health_lead.refresh_from_db()
        self.assertEqual(self.health_lead.status, EmployerLead.Status.CONVERTED)
        self.assertEqual(self.health_lead.converted_employer_profile, profile)

        # Opportunity advanced to 10. Won
        self.health_opp.refresh_from_db()
        self.assertEqual(self.health_opp.stage, CRMOpportunity.Stage.STAGE_10_PLACEMENT_WON)
        self.assertEqual(self.health_opp.win_probability_percent, 100)

        # Contract verified
        contract = result['contract']
        self.assertIsNotNone(contract)
        self.assertEqual(contract.employer, profile)
        self.assertEqual(contract.candidate, self.candidate)
        self.assertEqual(contract.rate_per_hour, Decimal('28.50'))
        self.assertTrue(contract.contract_ref.startswith('KD-'))

    def test_lead_convert_controller_view(self):
        """
        Staff submitting the 1-click conversion form emails an approval invite to the employer;
        once the employer approves via the emailed link, they are converted automatically.
        """
        from django.core import mail
        from apps.accounts.models import EmployerProfile
        from apps.growth_os.models import LeadConversionInvitation

        mail.outbox.clear()

        # GET conversion view
        get_res = self.client.get(reverse('growth_os:lead_convert', args=[self.health_lead.id]))
        self.assertEqual(get_res.status_code, 200)
        self.assertContains(get_res, 'Convert Lead to Kodafriq Employer')
        self.assertContains(get_res, 'Apex Health Partners')

        # POST conversion -> creates invitation & sends approval email (lead NOT converted yet)
        post_data = {
            'email': 'onboarding@apexhealth.com',
            'company_name': 'Apex Health Partners',
            'contact_person_name': 'Evelyn Hayes',
            'contact_person_title': 'VP RCM',
            'phone': '+1 555-010-9988',
            'country': 'United States',
            'city': 'Dallas, TX',
            'industry': 'Medical Billing & Coding',
            'create_contract': 'on',
            'candidate_id': str(self.candidate.id),
            'contract_title': 'Medical Coding Specialist',
            'contract_type': 'HOURLY',
            'rate_per_hour': '26.00',
            'weekly_hour_limit': 40,
            'scope_of_work': 'Clinical coding'
        }
        post_res = self.client.post(reverse('growth_os:lead_convert', args=[self.health_lead.id]), data=post_data)
        self.assertEqual(post_res.status_code, 302)

        self.health_lead.refresh_from_db()
        self.assertIsNone(self.health_lead.converted_employer_profile)
        self.assertNotEqual(self.health_lead.status, EmployerLead.Status.CONVERTED)

        invite = LeadConversionInvitation.objects.get(lead=self.health_lead, status=LeadConversionInvitation.Status.PENDING)
        self.assertEqual(invite.target_email, 'onboarding@apexhealth.com')
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['onboarding@apexhealth.com'])
        approval_url = reverse('growth_os:conversion_approval', kwargs={'token': invite.id})
        self.assertIn(approval_url, mail.outbox[0].body)

        # Employer opens approval page anonymously and clicks Approve
        employer_client = Client()
        review_res = employer_client.get(approval_url)
        self.assertEqual(review_res.status_code, 200)
        self.assertContains(review_res, 'Apex Health Partners')

        approve_res = employer_client.post(approval_url, data={'decision': 'approve'})
        self.assertEqual(approve_res.status_code, 200)
        self.assertContains(approve_res, 'Approved &amp; Converted!')

        self.health_lead.refresh_from_db()
        invite.refresh_from_db()
        self.assertEqual(invite.status, LeadConversionInvitation.Status.APPROVED)
        self.assertEqual(self.health_lead.status, EmployerLead.Status.CONVERTED)
        self.assertIsNotNone(self.health_lead.converted_employer_profile)
        self.assertEqual(self.health_lead.converted_employer_profile.company_name, 'Apex Health Partners')
        self.assertEqual(len(mail.outbox), 2)  # Confirmation + set-password link emailed upon approval

    def test_quick_activity_log_with_followup(self):
        """Staff can log an activity and schedule next follow-up date simultaneously."""
        activity_data = {
            'activity_type': 'MEETING',
            'summary': 'Introductory discovery call with hiring team',
            'details': 'Discussed placing 2 medical coders by next month.',
            'next_follow_up_date': '2026-12-01'
        }
        res = self.client.post(
            reverse('growth_os:activity_quick_log', args=[self.health_lead.id]),
            data=activity_data
        )
        self.assertEqual(res.status_code, 302)

        # Activity saved
        act = CRMActivity.objects.filter(lead=self.health_lead, summary='Introductory discovery call with hiring team').first()
        self.assertIsNotNone(act)
        self.assertEqual(act.activity_type, CRMActivity.ActivityType.MEETING)

        # Follow-up date updated on opportunity
        self.health_opp.refresh_from_db()
        self.assertEqual(str(self.health_opp.next_follow_up_date), '2026-12-01')


class GrowthOSPhase5AutomationTests(TestCase):
    def setUp(self):
        self.staff_user = User.objects.create_user(
            username='staff_p5',
            email='staff_p5@kodafriq.com',
            password='testpassword123',
            role=User.Role.STAFF
        )
        _grant_growth_os_permission(self.staff_user)
        self.client = Client()
        self.client.login(username='staff_p5', password='testpassword123')

        self.lead = EmployerLead.objects.create(
            company_name='Optum Health Solutions',
            domain='optumhealth.com',
            website='https://optumhealth.com',
            status=EmployerLead.Status.LEAD,
            industry_vertical=EmployerLead.IndustryVertical.RCM_SERVICES,
            hiring_intent_score=50,
            talent_fit_score=40,
            assigned_staff=self.staff_user
        )

        cand_user = User.objects.create_user(
            username='cand_p5',
            email='cand_p5@kodafriq.com',
            password='testpassword123',
            role=User.Role.CANDIDATE
        )
        self.candidate = CandidateProfile.objects.filter(user=cand_user).first()
        if not self.candidate:
            self.candidate = CandidateProfile.objects.create(user=cand_user)
        self.candidate.headline = 'Medical Coder CPC Certified'
        self.candidate.availability_status = CandidateProfile.Availability.IMMEDIATE
        self.candidate.is_employer_ready = True
        self.candidate.save()

    def test_vacancy_polling_and_aging(self):
        """Active vacancies >= 30 days are marked persistent; vacancies > 90 days are expired."""
        today = timezone.localdate()
        v_persistent = HiringSignal.objects.create(
            lead=self.lead,
            job_title='Senior Medical Coder',
            is_active=True,
            is_persistent=False,
            date_detected=today - timedelta(days=35)
        )
        v_expired = HiringSignal.objects.create(
            lead=self.lead,
            job_title='Outdated Billing Clerk',
            is_active=True,
            is_persistent=False,
            date_detected=today - timedelta(days=95)
        )

        res = poll_and_age_vacancies(crawl=False, performed_by=self.staff_user)
        self.assertTrue(res['success'])
        self.assertGreaterEqual(res['persistent_count'], 1)
        self.assertGreaterEqual(res['closed_count'], 1)

        v_persistent.refresh_from_db()
        self.assertTrue(v_persistent.is_persistent)
        self.assertTrue(v_persistent.is_active)

        v_expired.refresh_from_db()
        self.assertFalse(v_expired.is_active)

        # Audit log created
        log = GrowthAutomationLog.objects.filter(task_type=GrowthAutomationLog.TaskType.VACANCY_POLL).first()
        self.assertIsNotNone(log)
        self.assertEqual(log.status, GrowthAutomationLog.Status.SUCCESS)

    def test_hiring_intent_decay(self):
        """Stale leads with no active vacancies lose 10% hiring intent score."""
        self.lead.hiring_intent_score = 60
        self.lead.save()
        # Ensure 0 active vacancies
        self.lead.vacancies.all().delete()

        # Update updated_at in past
        EmployerLead.objects.filter(id=self.lead.id).update(
            updated_at=timezone.now() - timedelta(days=40)
        )

        res = apply_hiring_intent_decay(days_stale=30, performed_by=self.staff_user)
        self.assertTrue(res['success'])
        self.assertGreaterEqual(res['decayed_count'], 1)

        self.lead.refresh_from_db()
        self.assertEqual(self.lead.hiring_intent_score, 54)  # 60 * 0.9 = 54

        log = GrowthAutomationLog.objects.filter(task_type=GrowthAutomationLog.TaskType.INTENT_DECAY).first()
        self.assertIsNotNone(log)

    def test_dormant_lead_archiving(self):
        """Leads inactive for > 90 days with 0 vacancies and low intent are archived."""
        self.lead.hiring_intent_score = 15
        self.lead.status = EmployerLead.Status.LEAD
        self.lead.save()
        self.lead.vacancies.all().delete()
        self.lead.activities.all().delete()

        EmployerLead.objects.filter(id=self.lead.id).update(
            created_at=timezone.now() - timedelta(days=100)
        )

        res = archive_dormant_leads(days_threshold=90, performed_by=self.staff_user)
        self.assertTrue(res['success'])
        self.assertGreaterEqual(res['archived_count'], 1)

        self.lead.refresh_from_db()
        self.assertEqual(self.lead.status, EmployerLead.Status.ARCHIVED)

        # Verify activity note logged
        note = CRMActivity.objects.filter(lead=self.lead, summary__icontains="Lead Archived").first()
        self.assertIsNotNone(note)

        log = GrowthAutomationLog.objects.filter(task_type=GrowthAutomationLog.TaskType.DORMANT_ARCHIVE).first()
        self.assertIsNotNone(log)

    def test_candidate_availability_sync(self):
        """Unavailable candidates are de-shortlisted from talent reverse matches."""
        match = TalentReverseMatch.objects.create(
            lead=self.lead,
            candidate=self.candidate,
            match_score=Decimal('85.00'),
            is_shortlisted=True
        )

        # Candidate becomes unavailable
        self.candidate.availability_status = CandidateProfile.Availability.NOT_LOOKING
        self.candidate.save()

        # Signal triggers sync_candidate_availability_to_growth
        match.refresh_from_db()
        self.assertFalse(match.is_shortlisted)

        log = GrowthAutomationLog.objects.filter(task_type=GrowthAutomationLog.TaskType.AVAILABILITY_SYNC).first()
        self.assertIsNotNone(log)

    def test_weekly_bd_digest_and_email_dispatch(self):
        """Weekly BD digest compiles multi-sector KPIs and dispatches email."""
        # Create an IT lead and a Finance lead
        EmployerLead.objects.create(
            company_name='Cloudscale DevOps Corp',
            domain='cloudscaledevops.io',
            industry_vertical=EmployerLead.IndustryVertical.IT_CLOUD_DEVOPS,
            status=EmployerLead.Status.LEAD
        )
        EmployerLead.objects.create(
            company_name='Apex Ledger Accounting',
            domain='apexledger.co',
            industry_vertical=EmployerLead.IndustryVertical.FINANCE_ACCOUNTING,
            status=EmployerLead.Status.LEAD
        )

        digest = generate_weekly_bd_digest(performed_by=self.staff_user)
        self.assertGreaterEqual(digest['new_leads_count'], 3)
        self.assertIn('sectors_breakdown', digest)

        email_res = send_weekly_bd_digest_email(
            recipients=['exec@kodafriq.com'],
            performed_by=self.staff_user
        )
        self.assertTrue(email_res['success'])
        self.assertEqual(email_res['recipients'], ['exec@kodafriq.com'])

        log = GrowthAutomationLog.objects.filter(task_type=GrowthAutomationLog.TaskType.WEEKLY_DIGEST).first()
        self.assertIsNotNone(log)

    @patch('requests.get')
    def test_sourcing_connectors_and_registry(self, mock_get):
        """Unified connector registry searches and deduplicates by domain."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = '<html><body><li><h4>Omega Health</h4><h3>Coder</h3><span>Remote</span></li></body></html>'
        mock_get.return_value = mock_resp

        results = search_all_connectors(query='medical billing', limit_per_source=4)
        self.assertIsInstance(results, list)
        for item in results:
            self.assertIn('domain', item)
            self.assertIn('company_name', item)
            self.assertIn('source', item)

    @patch('requests.get')
    def test_management_commands_execution(self, mock_get):
        """CLI management commands run without exceptions."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = '<html></html>'
        mock_get.return_value = mock_resp

        call_command('run_growth_automation', task='all')
        call_command('send_growth_weekly_digest', dry_run=True)

    @patch('requests.get')
    def test_automation_views_access_and_actions(self, mock_get):
        """Staff can view and trigger automation tasks and reports from UI."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = '<html><body><li><h4>Omega Health</h4><h3>Coder</h3><span>Remote</span></li></body></html>'
        mock_get.return_value = mock_resp

        # Automation Dashboard GET
        dash_res = self.client.get(reverse('growth_os:automation_dashboard'))
        self.assertEqual(dash_res.status_code, 200)
        self.assertContains(dash_res, "Autonomous Growth & Ecosystem Maintenance")

        # Automation Action: poll_vacancies
        post_vac = self.client.post(reverse('growth_os:automation_dashboard'), data={'action': 'poll_vacancies'})
        self.assertEqual(post_vac.status_code, 302)

        # Automation Action: decay_intent
        post_decay = self.client.post(reverse('growth_os:automation_dashboard'), data={'action': 'decay_intent'})
        self.assertEqual(post_decay.status_code, 302)

        # Reports View GET
        rep_res = self.client.get(reverse('growth_os:reports_digest'))
        self.assertEqual(rep_res.status_code, 200)
        self.assertContains(rep_res, "Commercial & BD Executive Digest")

        # Discovery Hub GET with specific source
        disc_res = self.client.get(reverse('growth_os:discovery_hub') + '?q=billing&source=LINKEDIN_JOBS')
        self.assertEqual(disc_res.status_code, 200)


class GrowthOSWorldwideDiscoveryAndScrapingTests(TestCase):
    """
    Verifies worldwide multi-sector discovery, website contact/social/career scraping,
    daily DB re-checking without pre-set careers URL, and Discovery Hub worldwide UI.
    """
    def setUp(self):
        self.staff_user = User.objects.create_user(
            username='global_scout',
            email='global_scout@kodafriq.com',
            password='Password123!',
            role=User.Role.STAFF,
        )
        _grant_growth_os_permission(self.staff_user)
        self.client = Client()
        self.client.login(username='global_scout', password='Password123!')

    def test_website_scraper_extracts_phone_email_socials_and_careers(self):
        """Scraper extracts phone, HR email, social links, and /careers BEFORE decomposing header/footer."""
        lead = EmployerLead.objects.create(
            company_name='Nordic Billing Solutions',
            domain='nordicbilling.co.uk',
            website='https://nordicbilling.co.uk',
            country='United Kingdom',
            city='London',
        )

        homepage_html = """
        <html>
            <body>
                <header>
                    <nav>
                        <a href="/careers">Careers</a>
                        <a href="/contact">Contact Us</a>
                    </nav>
                </header>
                <main>
                    <h1>Healthcare Revenue Cycle &amp; Engineering</h1>
                </main>
                <footer>
                    <p>Call us: <a href="tel:+44 20 7946 0192">+44 20 7946 0192</a></p>
                    <a href="https://www.linkedin.com/company/nordic-billing?trk=nav">LinkedIn</a>
                    <a href="https://x.com/nordicbilling">Twitter</a>
                    <a href="https://www.facebook.com/nordicbilling">Facebook</a>
                    <a href="https://www.instagram.com/nordicbilling">Instagram</a>
                </footer>
            </body>
        </html>
        """
        contact_html = """
        <html><body>
            <h1>Contact Nordic Billing</h1>
            <p>Recruitment Desk: <a href="mailto:careers@nordicbilling.co.uk">careers@nordicbilling.co.uk</a></p>
        </body></html>
        """
        careers_html = """
        <html><body>
            <h2>Open Roles</h2>
            <h3>Senior Medical Billing Specialist</h3>
            <h3>DevOps Cloud Engineer</h3>
        </body></html>
        """

        def fake_get(url, *args, **kwargs):
            resp = MagicMock()
            resp.status_code = 200
            resp.url = url
            if '/contact' in url:
                resp.text = contact_html
            elif '/careers' in url:
                resp.text = careers_html
            else:
                resp.text = homepage_html
            return resp

        with patch('requests.get', side_effect=fake_get):
            result = inspect_lead_career_page(lead)

        self.assertTrue(result['success'])
        lead.refresh_from_db()
        self.assertEqual(lead.phone, '+44 20 7946 0192')
        self.assertEqual(lead.contact_email, 'careers@nordicbilling.co.uk')
        self.assertEqual(lead.careers_url, 'https://nordicbilling.co.uk/careers')
        self.assertIsNotNone(lead.last_scraped_at)
        self.assertEqual(lead.social_links.get('linkedin'), 'https://www.linkedin.com/company/nordic-billing')
        self.assertEqual(lead.social_links.get('twitter'), 'https://x.com/nordicbilling')
        self.assertEqual(lead.social_links.get('facebook'), 'https://www.facebook.com/nordicbilling')
        self.assertEqual(lead.social_links.get('instagram'), 'https://www.instagram.com/nordicbilling')

        self.assertTrue(lead.contacts.filter(email='careers@nordicbilling.co.uk').exists())
        self.assertTrue(lead.vacancies.filter(job_title__icontains='Billing').exists())
        self.assertTrue(lead.vacancies.filter(job_title__icontains='DevOps').exists())

        # Lead Detail page displays scraped phone, email, and social media links
        detail_res = self.client.get(reverse('growth_os:lead_detail', args=[lead.id]))
        self.assertEqual(detail_res.status_code, 200)
        self.assertContains(detail_res, '+44 20 7946 0192')
        self.assertContains(detail_res, 'careers@nordicbilling.co.uk')
        self.assertContains(detail_res, 'LinkedIn')

    def test_worldwide_connectors_and_import_preserve_geography_and_signals(self):
        """Worldwide discovery pulls global employers from Remotive/Arbeitnow/DuckDuckGo/LinkedIn and creates HiringSignals."""
        from apps.growth_os.services.connectors import RemotiveJobsConnector, ArbeitnowJobsConnector

        def fake_get(url, *args, **kwargs):
            resp = MagicMock()
            resp.status_code = 200
            if 'remotive.com' in url:
                resp.json.return_value = {
                    'jobs': [{
                        'company_name': 'Lagoon Health Tech',
                        'title': 'Senior Backend Software Engineer',
                        'category': 'Software Development',
                        'tags': ['Python', 'AWS'],
                        'candidate_required_location': 'Nigeria, Africa, Worldwide',
                        'url': 'https://remotive.com/jobs/lagoon-dev',
                        'description': '<p>Visit <a href="https://lagoonhealthtech.ng">us</a></p>',
                    }]
                }
            elif 'arbeitnow.com' in url:
                resp.json.return_value = {
                    'data': [{
                        'company_name': 'Berlin Cloud GmbH',
                        'title': 'Platform DevOps Engineer',
                        'tags': ['Kubernetes', 'Terraform'],
                        'job_types': ['Full-time'],
                        'location': 'Berlin, Germany',
                        'remote': True,
                        'url': 'https://www.arbeitnow.com/jobs/berlin-cloud',
                        'description': '<p>Join Berlin Cloud</p>',
                    }]
                }
            else:
                resp.text = '<html></html>'
                resp.json.return_value = {}
            return resp

        with patch('requests.get', side_effect=fake_get):
            remotive_items = RemotiveJobsConnector().search('software', location='Worldwide', limit=5)
            arbeitnow_items = ArbeitnowJobsConnector().search('devops', location='Germany', limit=5)

        self.assertEqual(len(remotive_items), 1)
        self.assertEqual(remotive_items[0]['domain'], 'lagoonhealthtech.ng')
        self.assertEqual(remotive_items[0]['country'], 'Nigeria')

        lead_ng, created = import_discovered_lead(remotive_items[0], assigned_staff=self.staff_user)
        self.assertTrue(created)
        self.assertEqual(lead_ng.country, 'Nigeria')
        self.assertTrue(lead_ng.vacancies.filter(job_title='Senior Backend Software Engineer').exists())

        self.assertEqual(len(arbeitnow_items), 1)
        self.assertEqual(arbeitnow_items[0]['country'], 'Germany')

    def test_daily_db_crawl_and_worldwide_automation(self):
        """Daily poller crawls homepage-only leads without careers_url and logs global discovery."""
        from apps.growth_os.services.automation import run_worldwide_employer_discovery

        eu_lead = EmployerLead.objects.create(
            company_name='EuroMed Billing GmbH',
            domain='euromedbilling.de',
            website='https://euromedbilling.de',
            careers_url='',
            country='Germany',
            city='Munich',
        )

        mock_html = """
        <html><body>
            <footer>
                <a href="tel:+49 89 1234567">+49 89 1234567</a>
                <a href="mailto:jobs@euromedbilling.de">jobs@euromedbilling.de</a>
                <a href="https://linkedin.com/company/euromed-billing">LinkedIn</a>
            </footer>
            <h3>Senior Medical Coding Auditor</h3>
        </body></html>
        """

        def fake_get(url, *args, **kwargs):
            resp = MagicMock()
            resp.status_code = 200
            if 'euromedbilling.de' in url:
                resp.text = mock_html
            else:
                resp.text = '<html></html>'
                resp.json.side_effect = ValueError('not json')
            return resp

        with patch('requests.get', side_effect=fake_get):
            res_poll = poll_and_age_vacancies(crawl=True, performed_by=self.staff_user)
            res_disc = run_worldwide_employer_discovery(
                queries=['medical billing'],
                markets=['Worldwide'],
                scrape_websites=False,
                performed_by=self.staff_user,
            )

        self.assertGreaterEqual(res_poll['crawled_count'], 1)
        eu_lead.refresh_from_db()
        self.assertEqual(eu_lead.phone, '+49 89 1234567')
        self.assertEqual(eu_lead.contact_email, 'jobs@euromedbilling.de')
        self.assertIsNotNone(eu_lead.last_scraped_at)
        self.assertTrue(eu_lead.vacancies.filter(job_title='Senior Medical Coding Auditor').exists())

        self.assertTrue(res_disc['success'])
        self.assertGreater(res_disc['countries_count'], 2)
        self.assertTrue(
            GrowthAutomationLog.objects.filter(task_type=GrowthAutomationLog.TaskType.WORLDWIDE_DISCOVERY).exists()
        )

    def test_discovery_hub_defaults_worldwide_and_filters_regions(self):
        """Discovery Hub defaults to Worldwide and surfaces global multi-sector employers."""
        res = self.client.get(reverse('growth_os:discovery_hub'))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.context['current_country'], 'Worldwide')
        self.assertGreater(res.context['total_found'], 10)
        self.assertContains(res, 'United Kingdom')

        res_uk = self.client.get(reverse('growth_os:discovery_hub') + '?country=United+Kingdom')
        self.assertEqual(res_uk.status_code, 200)
        self.assertContains(res_uk, 'Bupa Global')

        with patch('requests.get') as mock_get:
            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.text = '<html></html>'
            mock_resp.json.side_effect = ValueError('html')
            mock_get.return_value = mock_resp

            post_global = self.client.post(
                reverse('growth_os:discovery_import'),
                data={'mode': 'discover_worldwide'},
            )
            self.assertEqual(post_global.status_code, 302)
            self.assertGreater(EmployerLead.objects.exclude(country='United States').count(), 5)

    def test_matcher_and_scraper_handle_candidate_certifications(self):
        """Regression test for live VPS crash: CandidateCertification uses certification_name, not .name."""
        from datetime import date
        from apps.accounts.models import CandidateCertification
        from apps.growth_os.services.matcher import compute_lead_reverse_matches

        cand_user = User.objects.create_user(
            username='cert_coder',
            email='cert_coder@kodafriq.com',
            password='Password123!',
            role=User.Role.CANDIDATE,
        )
        cand_profile, _ = CandidateProfile.objects.get_or_create(user=cand_user)
        cand_profile.is_employer_ready = True
        cand_profile.is_verified = True
        cand_profile.headline = 'Medical Billing & Coding Specialist'
        cand_profile.save()

        CandidateCertification.objects.create(
            candidate=cand_profile,
            certification_name='CPC (Certified Professional Coder)',
            issuing_organization='AAPC',
            issue_date=date(2024, 1, 15),
            is_verified=True,
        )

        lead = EmployerLead.objects.create(
            company_name='ShyftOff Global',
            domain='shyftoff.com',
            website='https://www.shyftoff.com',
            careers_url='https://remotive.com/remote-jobs/shyftoff',
            country='United States',
        )

        def fake_get(url, *args, **kwargs):
            resp = MagicMock()
            resp.status_code = 200
            resp.url = url
            resp.text = (
                '<html><body>'
                '<footer><a href="tel:+1 800-555-0199">+1 800-555-0199</a>'
                '<a href="mailto:careers@shyftoff.com">careers@shyftoff.com</a></footer>'
                '<h3>Certified Coding Specialist</h3>'
                '</body></html>'
            )
            return resp

        with patch('requests.get', side_effect=fake_get):
            res = inspect_lead_career_page(lead)

        self.assertTrue(res['success'])
        self.assertIn('shyftoff.com', res['url_scanned'])
        score = compute_lead_reverse_matches(lead)
        self.assertGreater(score, 0)

    def test_legal_suffix_stripping_and_timeout_queue_rotation(self):
        """Domain slug helper strips legal suffixes and unreachable scrapes still advance last_scraped_at."""
        import requests
        from apps.growth_os.services.connectors.base import suggest_company_domain

        self.assertEqual(suggest_company_domain('Codewerk GmbH'), 'codewerk.com')
        self.assertEqual(suggest_company_domain('Compass Business Solutions Inc.'), 'compassbusinesssolutions.com')

        dead_lead = EmployerLead.objects.create(
            company_name='Unreachable Corp',
            domain='unreachable-example-host.invalid',
            website='https://unreachable-example-host.invalid',
        )
        self.assertIsNone(dead_lead.last_scraped_at)

        with patch('requests.get', side_effect=requests.exceptions.ConnectTimeout('timed out')):
            res = inspect_lead_career_page(dead_lead)

        self.assertFalse(res['success'])
        dead_lead.refresh_from_db()
        self.assertIsNotNone(dead_lead.last_scraped_at)


class GrowthOSMobileResponsiveTemplateTests(TestCase):
    """Verify every GrowthOS page renders cleanly with mobile-responsive layouts and shared utilities."""

    def setUp(self):
        self.client = Client()
        self.staff_user = User.objects.create_user(
            username='mobile_qa_staff',
            email='mobile_qa_staff@kodafriq.com',
            password='Password123!',
            role=User.Role.STAFF,
        )
        _grant_growth_os_permission(self.staff_user)
        self.client.login(username='mobile_qa_staff', password='Password123!')
        self.lead = EmployerLead.objects.create(
            company_name='Mobile Health Billing Co',
            domain='mobilehealthbilling.example',
            industry_vertical=EmployerLead.IndustryVertical.MEDICAL_BILLING,
            assigned_staff=self.staff_user,
            country='United Kingdom',
            city='London',
        )

    def test_all_growth_os_pages_render_responsive_layouts(self):
        pages = [
            reverse('growth_os:dashboard'),
            reverse('growth_os:lead_list'),
            reverse('growth_os:contacts_directory'),
            reverse('growth_os:lead_create'),
            reverse('growth_os:lead_edit', args=[self.lead.id]),
            reverse('growth_os:lead_import_csv'),
            reverse('growth_os:lead_detail', args=[self.lead.id]),
            reverse('growth_os:lead_convert', args=[self.lead.id]),
            reverse('growth_os:outreach_queue'),
            reverse('growth_os:pipeline_kanban'),
            reverse('growth_os:discovery_hub'),
            reverse('growth_os:hiring_intent'),
            reverse('growth_os:lead_sourcing'),
            reverse('growth_os:automation_dashboard'),
            reverse('growth_os:reports_digest'),
            reverse('growth_os:public_shortlist', args=[self.lead.id]),
        ]
        for url in pages:
            res = self.client.get(url)
            self.assertEqual(res.status_code, 200, f'Expected 200 for {url}')
            html = res.content.decode('utf-8')
            self.assertIn('@media', html, f'Expected @media CSS breakpoints on {url}')

        # Spot-check shared GrowthOS responsive classes and removal of rigid unguarded inline grids
        dash_html = self.client.get(reverse('growth_os:dashboard')).content.decode('utf-8')
        self.assertIn('gos-dashboard-split', dash_html)
        self.assertNotIn('style="display: grid; grid-template-columns: 1.4fr 1fr;', dash_html)

        detail_html = self.client.get(reverse('growth_os:lead_detail', args=[self.lead.id])).content.decode('utf-8')
        self.assertIn('gos-detail-scores-grid', detail_html)
        self.assertIn('gos-opp-grid', detail_html)
        self.assertIn('gos-activity-form-grid', detail_html)
        self.assertNotIn('style="display: grid; grid-template-columns: 1fr 1fr 1.2fr;', detail_html)

        shortlist_html = self.client.get(reverse('growth_os:public_shortlist', args=[self.lead.id])).content.decode('utf-8')
        self.assertIn('inquiry-form-grid-2', shortlist_html)
        self.assertNotIn('minmax(350px, 1fr)', shortlist_html)


class GrowthOSMatchingOpenRouterAndTemplateFixTests(TestCase):
    """
    Verifies:
    - Domain-strict reverse matching prevents medical coders/data analysts from matching software/support vacancies
    - Public shortlist strictly shows role-matched/shortlisted talent and supports vacancy filtering
    - No unrendered {{ ... }} curly braces on Outreach Queue or Lead Detail pages
    - OpenRouter free-model AI outreach generation, AJAX on-screen preview, editable sender/recipient emails, and actual email dispatch
    """

    def setUp(self):
        self.client = Client()
        self.staff_user = User.objects.create_user(
            username='staff_openrouter',
            email='staff_or@kodafriq.com',
            password='Password123!',
            role=User.Role.STAFF,
        )
        _grant_growth_os_permission(self.staff_user)
        self.client.login(username='staff_openrouter', password='Password123!')

        # Candidate 1: Medical Coder & Billing Specialist (should NOT match EdgeTier software/support)
        u_med = User.objects.create_user(
            username='cand_med_ewa',
            email='sarah.ewa@kodafriq.com',
            first_name='Sarah',
            last_name='Ewa',
            password='Password123!',
            role=User.Role.CANDIDATE,
        )
        self.med_cand, _ = CandidateProfile.objects.get_or_create(user=u_med)
        self.med_cand.headline = 'Medical Coder & Billing Specialist | ICD-10, CPT, HCPCS | AR & Payment Posting'
        self.med_cand.bio = 'Experienced in operational healthcare workflows and billing role duties.'
        self.med_cand.is_verified = True
        self.med_cand.is_employer_ready = True
        self.med_cand.kodafriq_verified_score = Decimal('91.00')
        self.med_cand.availability_status = CandidateProfile.Availability.IMMEDIATE
        self.med_cand.years_of_experience = 4
        self.med_cand.save()

        # Candidate 2: Data Analyst (should NOT match Backend Developer / Customer Success via "Operational")
        u_data = User.objects.create_user(
            username='cand_data_bess',
            email='bess@kodafriq.com',
            first_name='Nensokmwa',
            last_name='Bess',
            password='Password123!',
            role=User.Role.CANDIDATE,
        )
        self.data_cand, _ = CandidateProfile.objects.get_or_create(user=u_data)
        self.data_cand.headline = 'Data analyst professional'
        self.data_cand.bio = 'Operational reporting with Power BI and Excel.'
        self.data_cand.is_verified = True
        self.data_cand.is_employer_ready = True
        self.data_cand.kodafriq_verified_score = Decimal('90.00')
        self.data_cand.availability_status = CandidateProfile.Availability.IMMEDIATE
        self.data_cand.years_of_experience = 4
        self.data_cand.save()

        # Lead mimicking EdgeTier screenshot
        self.lead = EmployerLead.objects.create(
            company_name='EdgeTier',
            domain='edgetier.com',
            website='https://edgetier.com',
            contact_email='talent@edgetier.com',
            phone='+353 1 555 0199',
            industry_vertical=EmployerLead.IndustryVertical.IT_SOFTWARE_DEV,
            assigned_staff=self.staff_user,
        )
        self.vac_cs = HiringSignal.objects.create(
            lead=self.lead,
            job_title='Head of Customer Success',
            role_category=HiringSignal.RoleCategory.OTHER,
            extracted_skills=[],
            is_active=True,
        )
        self.vac_be = HiringSignal.objects.create(
            lead=self.lead,
            job_title='Backend Developer',
            role_category=HiringSignal.RoleCategory.SOFTWARE_ENGINEER,
            extracted_skills=['Python', 'Django', 'PostgreSQL', 'REST API'],
            is_active=True,
        )

    def test_strict_domain_matching_excludes_mismatched_medical_coder_and_matches_backend_dev(self):
        # 1. With only Medical Coder & Data Analyst in pool -> 0 matches for EdgeTier
        fit = compute_lead_reverse_matches(self.lead)
        self.assertEqual(fit, 0)
        self.assertEqual(TalentReverseMatch.objects.filter(lead=self.lead).count(), 0)

        # 2. Add a genuine Backend Developer candidate
        u_dev = User.objects.create_user(
            username='cand_backend_dev',
            email='dev@kodafriq.com',
            first_name='Tunde',
            last_name='Ade',
            password='Password123!',
            role=User.Role.CANDIDATE,
        )
        dev_cand, _ = CandidateProfile.objects.get_or_create(user=u_dev)
        dev_cand.headline = 'Senior Backend Developer | Python, Django, PostgreSQL, REST API'
        dev_cand.is_verified = True
        dev_cand.is_employer_ready = True
        dev_cand.kodafriq_verified_score = Decimal('92.00')
        dev_cand.availability_status = CandidateProfile.Availability.IMMEDIATE
        dev_cand.years_of_experience = 5
        dev_cand.save()

        # Add a stale invalid match to confirm cleanup deletes it
        TalentReverseMatch.objects.create(
            lead=self.lead,
            vacancy=self.vac_be,
            candidate=self.med_cand,
            match_score=Decimal('91.86'),
            matched_skills=['Role'],
        )

        fit_after = compute_lead_reverse_matches(self.lead)
        self.assertGreaterEqual(fit_after, 65)

        matches = TalentReverseMatch.objects.filter(lead=self.lead)
        self.assertEqual(matches.count(), 1)
        self.assertEqual(matches.first().candidate, dev_cand)
        self.assertEqual(matches.first().vacancy, self.vac_be)

        # Public shortlist shows ONLY Tunde A. (First Name + Last Initial), never full surname or Sarah Ewa
        shortlist_res = self.client.get(reverse('growth_os:public_shortlist', args=[self.lead.id]))
        self.assertEqual(shortlist_res.status_code, 200)
        self.assertContains(shortlist_res, 'Senior Backend Developer')
        self.assertContains(shortlist_res, 'Tunde A.')
        self.assertNotContains(shortlist_res, 'Tunde Ade')
        self.assertNotContains(shortlist_res, 'dev@kodafriq.com')
        self.assertNotContains(shortlist_res, 'Candidate #KF-')
        self.assertNotContains(shortlist_res, 'Medical Coder &amp; Billing Specialist')
        self.assertNotContains(shortlist_res, 'ICD-10')
        self.assertNotContains(shortlist_res, 'Full Clinical &amp; Coding Stack')

        # Vacancy filter works on public shortlist
        cs_res = self.client.get(reverse('growth_os:public_shortlist', args=[self.lead.id]) + f'?vacancy={self.vac_cs.id}')
        self.assertEqual(cs_res.status_code, 200)
        self.assertNotContains(cs_res, 'Tunde A.')

    def test_no_raw_curly_braces_in_lead_detail_or_outreach_queue(self):
        from apps.growth_os.services.outreach_generator import generate_outreach_pitch

        LeadContact.objects.create(
            lead=self.lead,
            full_name='Jane Doe',
            job_title='VP Engineering',
            email='jane@edgetier.com',
            is_primary=True,
        )
        generate_outreach_pitch(lead=self.lead, channel='EMAIL', sequence_step=1, use_ai=False)

        detail_html = self.client.get(reverse('growth_os:lead_detail', args=[self.lead.id])).content.decode('utf-8')
        self.assertIn('+353 1 555 0199', detail_html)
        self.assertIn('talent@edgetier.com', detail_html)
        self.assertNotIn('{{ lead.display_phone', detail_html)
        self.assertNotIn('{{ lead.display_email', detail_html)
        self.assertNotIn('{{\n', detail_html)

        queue_html = self.client.get(reverse('growth_os:outreach_queue')).content.decode('utf-8')
        self.assertNotIn('{{ pending_count', queue_html)
        self.assertNotIn('{{ replied_count', queue_html)
        self.assertNotIn('{{ msg.contact.', queue_html)
        self.assertIn('support@kodafriq.com', queue_html)
        self.assertIn('jane@edgetier.com', queue_html)

    @patch('apps.growth_os.services.outreach_generator.requests.post')
    def test_openrouter_ai_outreach_ajax_preview_and_real_email_send(self, mock_post):
        from django.core import mail
        from django.test import override_settings

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            'model': 'openrouter/free',
            'choices': [{
                'message': {
                    'content': '{"subject": "Backend Developer talent for EdgeTier", "body": "Hi EdgeTier team,\\n\\nI noticed you are hiring a Backend Developer and Head of Customer Success.\\n\\nReview shortlisted talent: https://kodafriq.com/growth-os/shortlist/' + str(self.lead.id) + '/"}'
                }
            }]
        }
        mock_post.return_value = mock_resp

        GrowthOSAIConfig.objects.create(
            openrouter_enabled=True,
            openrouter_api_key='test-openrouter-key',
            openrouter_model='openrouter/free',
            default_sender_email='support@kodafriq.com',
            is_active=True,
        )

        with override_settings(
            EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
        ):
            gen_res = self.client.post(
                reverse('growth_os:outreach_generate', args=[self.lead.id]),
                data={
                    'channel': 'EMAIL',
                    'sequence_step': '1',
                    'recipient_email': 'talent@edgetier.com',
                    'sender_email': 'support@kodafriq.com',
                    'custom_instructions': 'Highlight Backend Developer skills.',
                },
                HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            )
            self.assertEqual(gen_res.status_code, 200)
            payload = gen_res.json()
            self.assertTrue(payload['success'])
            self.assertTrue(payload['used_ai'])
            self.assertEqual(payload['ai_model_used'], 'openrouter/free')
            self.assertEqual(payload['sender_email'], 'support@kodafriq.com')
            self.assertEqual(payload['recipient_email'], 'talent@edgetier.com')
            self.assertIn('EdgeTier', payload['subject'])
            self.assertIn('Backend Developer', payload['body_text'])

            # Confirm OpenRouter API was called with free model
            self.assertTrue(mock_post.called)
            sent_json = mock_post.call_args.kwargs['json']
            self.assertEqual(sent_json['model'], 'openrouter/free')

            # Admin edits and saves draft
            save_res = self.client.post(
                payload['save_url'],
                data={
                    'sender_email': 'support@kodafriq.com',
                    'recipient_email': 'hiring-edited@edgetier.com',
                    'subject': 'Edited Subject for EdgeTier',
                    'body_text': 'Edited custom AI pitch body.',
                },
                HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            )
            self.assertEqual(save_res.status_code, 200)
            self.assertTrue(save_res.json()['success'])

            # Admin approves & sends email
            mail.outbox.clear()
            approve_res = self.client.post(
                payload['approve_url'],
                data={
                    'sender_email': 'support@kodafriq.com',
                    'recipient_email': 'hiring-edited@edgetier.com',
                    'subject': 'Edited Subject for EdgeTier',
                    'body_text': 'Edited custom AI pitch body.',
                },
                HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            )
            self.assertEqual(approve_res.status_code, 200)
            self.assertTrue(approve_res.json()['success'])

            self.assertEqual(len(mail.outbox), 1)
            sent_mail = mail.outbox[0]
            self.assertEqual(sent_mail.from_email, 'support@kodafriq.com')
            self.assertEqual(sent_mail.to, ['hiring-edited@edgetier.com'])
            self.assertEqual(sent_mail.subject, 'Edited Subject for EdgeTier')
            self.assertIn('Edited custom AI pitch body.', sent_mail.body)

            msg = OutreachMessage.objects.get(id=payload['outreach_id'])
            self.assertEqual(msg.status, OutreachMessage.Status.SENT)
            self.assertEqual(msg.approved_by, self.staff_user)
            self.assertEqual(msg.sender_email, 'support@kodafriq.com')
            self.assertEqual(msg.recipient_email, 'hiring-edited@edgetier.com')

    def test_approve_email_requires_valid_recipient(self):
        lead_no_email = EmployerLead.objects.create(
            company_name='No Email Corp',
            domain='noemailcorp.example',
            assigned_staff=self.staff_user,
        )
        msg = OutreachMessage.objects.create(
            lead=lead_no_email,
            channel=OutreachMessage.Channel.EMAIL,
            sequence_step=1,
            sender_email='support@kodafriq.com',
            recipient_email='',
            subject='Test Pitch',
            body_text='Hello team',
        )
        res = self.client.post(
            reverse('growth_os:outreach_approve', args=[msg.id]),
            data={'sender_email': 'support@kodafriq.com', 'recipient_email': ''},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(res.status_code, 400)
        self.assertFalse(res.json()['success'])
        msg.refresh_from_db()
        self.assertEqual(msg.status, OutreachMessage.Status.DRAFT_PENDING_APPROVAL)

    @patch('apps.growth_os.services.outreach_generator.requests.post')
    def test_openrouter_control_panel_admin_configuration_and_disabled_fallback(self, mock_post):
        admin_user = User.objects.create_superuser(
            username='superadmin_or',
            email='admin_or@kodafriq.com',
            password='Password123!',
        )
        admin_client = Client()
        admin_client.force_login(admin_user)

        changelist_url = reverse('admin:growth_os_growthosaiconfig_changelist')
        add_url = reverse('admin:growth_os_growthosaiconfig_add')

        self.assertEqual(admin_client.get(changelist_url).status_code, 200)
        self.assertEqual(admin_client.get(add_url).status_code, 200)

        post_res = admin_client.post(
            add_url,
            data={
                'is_active': 'on',
                'openrouter_enabled': 'on',
                'openrouter_api_key': 'sk-or-v1-controlpanel-secret-123456',
                'openrouter_model': 'openrouter/free',
                'openrouter_base_url': 'https://openrouter.ai/api/v1/chat/completions',
                'default_sender_email': 'partnerships@kodafriq.com',
                'site_url': 'https://kodafriq.com',
                'app_name': 'Kodafriq GrowthOS',
            },
        )
        self.assertEqual(post_res.status_code, 302)

        cfg = GrowthOSAIConfig.get_active()
        self.assertTrue(cfg.is_configured())
        self.assertEqual(cfg.get_api_key(), 'sk-or-v1-controlpanel-secret-123456')
        self.assertEqual(cfg.default_sender_email, 'partnerships@kodafriq.com')

        # Detail & Outreach Queue views immediately reflect Control Panel config & link
        detail_html = self.client.get(reverse('growth_os:lead_detail', args=[self.lead.id])).content.decode('utf-8')
        self.assertIn('partnerships@kodafriq.com', detail_html)
        self.assertIn(changelist_url, detail_html)

        queue_html = self.client.get(reverse('growth_os:outreach_queue')).content.decode('utf-8')
        self.assertIn('OpenRouter AI Ready (openrouter/free)', queue_html)
        self.assertIn(changelist_url, queue_html)

        # Disabling OpenRouter in Control Panel uses template fallback without calling requests.post
        cfg.openrouter_enabled = False
        cfg.save()
        mock_post.reset_mock()

        gen_res = self.client.post(
            reverse('growth_os:outreach_generate', args=[self.lead.id]),
            data={'channel': 'EMAIL', 'sequence_step': '1'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(gen_res.status_code, 200)
        payload = gen_res.json()
        self.assertFalse(payload['used_ai'])
        self.assertEqual(payload['sender_email'], 'partnerships@kodafriq.com')
        self.assertIn('Control Panel', payload['ai_error'])
        self.assertFalse(mock_post.called)

    def test_outreach_queue_renders_email_draft_without_contact_under_debug_false(self):
        """Regression test: OutreachMessage with contact=None must not raise VariableDoesNotExist in templates."""
        from django.test import override_settings

        OutreachMessage.objects.create(
            lead=self.lead,
            contact=None,
            channel=OutreachMessage.Channel.EMAIL,
            sequence_step=1,
            sender_email='support@kodafriq.com',
            recipient_email='',
            subject='General Company Pitch',
            body_text='Hello hiring team',
            status=OutreachMessage.Status.DRAFT_PENDING_APPROVAL,
        )
        with override_settings(DEBUG=False, ALLOWED_HOSTS=['*']):
            for status_param in ['DRAFT_PENDING_APPROVAL', 'SENT', 'REPLIED', 'REJECTED', 'ALL']:
                res = self.client.get(reverse('growth_os:outreach_queue') + f'?status={status_param}')
                self.assertEqual(res.status_code, 200)
            html = self.client.get(reverse('growth_os:outreach_queue')).content.decode('utf-8')
            self.assertIn('General Company Outreach', html)
            self.assertIn('talent@edgetier.com', html)

    @patch('requests.get')
    def test_discovery_search_strictly_matches_keyword_and_excludes_medical_billing_for_ai_automation(self, mock_get):
        """Searching 'ai automation' only returns AI/automation employers and never falls back to medical billing."""
        from apps.growth_os.services.connectors import RemotiveJobsConnector

        def fake_get(url, *args, **kwargs):
            resp = MagicMock()
            resp.status_code = 200
            if 'remotive.com' in url:
                resp.json.return_value = {
                    'jobs': [
                        {
                            'company_name': 'FlowPilot AI',
                            'title': 'Senior AI Automation Engineer',
                            'category': 'AI & Automation',
                            'tags': ['Python', 'LLM', 'Workflow'],
                            'candidate_required_location': 'Worldwide',
                            'url': 'https://remotive.com/jobs/flowpilot-ai',
                            'description': '<p>Visit <a href="https://flowpilot.ai">FlowPilot AI</a></p>',
                        },
                        {
                            'company_name': 'Sunrise Medical Billing Co',
                            'title': 'Medical Billing Specialist',
                            'category': 'Healthcare',
                            'tags': ['ICD-10', 'Claims'],
                            'candidate_required_location': 'United States',
                            'url': 'https://remotive.com/jobs/sunrise-billing',
                            'description': '<p>Medical billing claims recovery</p>',
                        },
                    ]
                }
            elif any(h in url for h in ('arbeitnow.com', 'jobicy.com', 'himalayas.app', 'remoteok.com')):
                resp.json.return_value = {}
            else:
                resp.text = '<html></html>'
                resp.json.side_effect = ValueError('not json')
            return resp

        mock_get.side_effect = fake_get

        remotive_ai = RemotiveJobsConnector().search('ai automation', location='Worldwide', limit=10)
        remotive_names = [item['company_name'] for item in remotive_ai]
        self.assertIn('FlowPilot AI', remotive_names)
        self.assertNotIn('Sunrise Medical Billing Co', remotive_names)

        curated_ai = search_healthcare_employers('ai automation', limit=10)
        self.assertGreater(len(curated_ai), 0)
        curated_text = ' '.join(f"{r['company_name']} {r.get('snippet', '')}" for r in curated_ai)
        self.assertNotIn('Omega Healthcare', curated_text)
        self.assertNotIn('Medical billing', curated_text)
        self.assertNotIn('Bupa', curated_text)

        disc_res = self.client.get(reverse('growth_os:discovery_hub') + '?q=ai+automation')
        self.assertEqual(disc_res.status_code, 200)
        disc_html = disc_res.content.decode('utf-8')
        self.assertIn('FlowPilot AI', disc_html)
        self.assertIn('Zapier Inc.', disc_html)
        self.assertNotIn('Omega Healthcare Management Services', disc_html)
        self.assertNotIn('Bupa Global', disc_html)

    def test_duplicate_profile_and_notification_badges_removed_from_growth_os_headers(self):
        """GrowthOS subheaders should not duplicate the main navbar notification bell or user initials badge."""
        for url_name in [
            'growth_os:discovery_hub',
            'growth_os:pipeline_kanban',
            'growth_os:hiring_intent',
            'growth_os:lead_sourcing',
        ]:
            html = self.client.get(reverse(url_name)).content.decode('utf-8')
            self.assertNotIn('>KT<', html.replace(' ', '').replace('\n', ''))
            self.assertNotIn('linear-gradient(135deg, #4f46e5 0%, #3b82f6 100%)', html)

    def test_manual_pipeline_assign_existing_and_new_employer_off_platform_contact(self):
        """Admins can manually place existing or new employers directly into any pipeline stage and log LinkedIn outreach."""
        assign_url = reverse('growth_os:pipeline_assign_stage')

        # 1. Existing employer moved manually directly to Stage 5 Contacted with off-platform LinkedIn log
        res1 = self.client.post(
            assign_url,
            data={
                'lead_mode': 'existing',
                'lead_id': str(self.lead.id),
                'stage': CRMOpportunity.Stage.STAGE_5_OUTREACH_SENT,
                'contact_channel': 'LINKEDIN_OUTREACH',
                'estimated_monthly_deal_value': '6000',
                'notes': 'Sent LinkedIn connection and AI shortlist intro outside Kodafriq.',
            },
        )
        self.assertEqual(res1.status_code, 302)
        opp1 = CRMOpportunity.objects.get(lead=self.lead)
        self.assertEqual(opp1.stage, CRMOpportunity.Stage.STAGE_5_OUTREACH_SENT)
        self.assertEqual(opp1.estimated_monthly_deal_value, Decimal('6000.00'))
        self.assertTrue(
            CRMActivity.objects.filter(
                lead=self.lead,
                activity_type=CRMActivity.ActivityType.EMAIL_SENT,
                summary='Off-Platform LinkedIn Outreach Sent',
            ).exists()
        )

        # 2. Brand-new employer added manually straight to Stage 5 Contacted
        res2 = self.client.post(
            assign_url,
            data={
                'lead_mode': 'new',
                'company_name': 'AgentFlow AI Labs',
                'domain': 'agentflow.ai',
                'country': 'United States',
                'industry_vertical': EmployerLead.IndustryVertical.IT_DATA_AI,
                'contact_email': 'founders@agentflow.ai',
                'stage': CRMOpportunity.Stage.STAGE_5_OUTREACH_SENT,
                'contact_channel': 'LINKEDIN_OUTREACH',
                'notes': 'Messaged CTO directly on LinkedIn.',
            },
        )
        self.assertEqual(res2.status_code, 302)
        new_lead = EmployerLead.objects.get(domain='agentflow.ai')
        self.assertEqual(new_lead.crm_opportunity.stage, CRMOpportunity.Stage.STAGE_5_OUTREACH_SENT)
        self.assertTrue(new_lead.contacts.filter(email='founders@agentflow.ai').exists())

    def test_outreach_queue_condensed_table_and_detail_page(self):
        """Outreach Queue shows a compact clickable table; full review/edit lives on the dedicated detail page."""
        msg = OutreachMessage.objects.create(
            lead=self.lead,
            contact=None,
            channel=OutreachMessage.Channel.EMAIL,
            sequence_step=1,
            sender_email='support@kodafriq.com',
            recipient_email='talent@edgetier.com',
            subject='Compact Table Pitch Subject',
            body_text='Full pitch body text shown inside the dedicated detail page.',
            status=OutreachMessage.Status.DRAFT_PENDING_APPROVAL,
        )

        detail_url = reverse('growth_os:outreach_detail', args=[msg.id])
        queue_res = self.client.get(reverse('growth_os:outreach_queue'))
        self.assertEqual(queue_res.status_code, 200)
        queue_html = queue_res.content.decode('utf-8')
        self.assertIn('<table', queue_html)
        self.assertIn('outreach-table-row', queue_html)
        self.assertIn(detail_url, queue_html)
        self.assertNotIn('name="body_text"', queue_html)
        self.assertNotIn('id="review-modal-', queue_html)

        detail_res = self.client.get(detail_url)
        self.assertEqual(detail_res.status_code, 200)
        detail_html = detail_res.content.decode('utf-8')
        self.assertIn('id="detailBodyTextarea"', detail_html)
        self.assertIn('name="body_text"', detail_html)
        self.assertIn('Compact Table Pitch Subject', detail_html)
        self.assertIn('Full pitch body text shown inside the dedicated detail page.', detail_html)
        self.assertIn('Approve &amp; Send Email', detail_html)

    @patch('requests.get')
    def test_discovery_excludes_job_boards_and_sanitizes_third_party_careers_urls(self, mock_get):
        """Job boards/marketplaces like Talentwelove are excluded; third-party board links are not saved as careers_url."""
        from apps.growth_os.services.connectors import HimalayasJobsConnector
        from apps.growth_os.services.connectors.base import is_direct_employer_candidate

        self.assertFalse(is_direct_employer_candidate('Talentwelove', 'talentwelove.com', 'Find remote jobs'))
        self.assertFalse(is_direct_employer_candidate('Apex Staffing Agency', 'apexstaffing.com', 'Staffing agency'))
        self.assertTrue(is_direct_employer_candidate('Acme Cloud Corp', 'acmecloud.io', 'Enterprise cloud platform'))

        def fake_get(url, *args, **kwargs):
            resp = MagicMock()
            resp.status_code = 200
            if 'himalayas.app' in url:
                resp.json.return_value = {
                    'jobs': [
                        {
                            'companyName': 'Talentwelove',
                            'title': 'Senior AI Engineer',
                            'parentCategories': ['AI'],
                            'categories': ['Engineering'],
                            'locationRestrictions': ['Worldwide'],
                            'applicationLink': 'https://himalayas.app/companies/talentwelove/jobs/ai-eng',
                            'excerpt': '<p>Talentwelove remote marketplace</p>',
                        },
                        {
                            'companyName': 'DirectStack Labs',
                            'title': 'AI Automation Engineer',
                            'parentCategories': ['Engineering'],
                            'categories': ['AI'],
                            'locationRestrictions': ['United States'],
                            'applicationLink': 'https://himalayas.app/companies/directstack/jobs/ai-auto',
                            'excerpt': '<p>Build workflows at <a href="https://directstack.io">DirectStack Labs</a></p>',
                        },
                    ]
                }
            else:
                resp.json.return_value = {}
                resp.text = '<html></html>'
            return resp

        mock_get.side_effect = fake_get
        h_items = HimalayasJobsConnector().search('ai automation', location='Worldwide', limit=10)
        names = [i['company_name'] for i in h_items]
        self.assertNotIn('Talentwelove', names)
        self.assertIn('DirectStack Labs', names)

        # Third-party job board URL must NOT become EmployerLead.careers_url
        direct_item = next(i for i in h_items if i['company_name'] == 'DirectStack Labs')
        self.assertEqual(direct_item['careers_url'], '')
        lead_ds, created = import_discovered_lead(direct_item, assigned_staff=self.staff_user)
        self.assertTrue(created)
        self.assertEqual(lead_ds.careers_url, '')
        self.assertTrue(lead_ds.vacancies.filter(job_url__icontains='himalayas.app').exists())

        with self.assertRaises(ValueError):
            import_discovered_lead({
                'company_name': 'Talentwelove',
                'domain': 'talentwelove.com',
                'website': 'https://talentwelove.com',
            }, assigned_staff=self.staff_user)

    @patch('requests.get')
    def test_scraper_crawls_contact_about_footer_cfemail_and_jsonld(self, mock_get):
        """Scanning a lead starting from /careers or website crawls Homepage, /about-us, /contact & footer thoroughly."""
        lead = EmployerLead.objects.create(
            company_name='DirectStack Labs',
            domain='directstack.io',
            website='https://directstack.io',
            # Even if an old Himalayas URL was stored previously, scraper skips third-party board and hits direct site
            careers_url='https://himalayas.app/companies/directstack/jobs/1',
            industry_vertical=EmployerLead.IndustryVertical.IT_DATA_AI,
        )

        # Cloudflare XOR encoded 'hello@directstack.io' with key 0x2a:
        encoded_cf = '2a' + ''.join(f'{ord(ch) ^ 0x2a:02x}' for ch in 'hello@directstack.io')

        homepage_html = f"""
        <html>
          <head>
            <script type="application/ld+json">
              {{"@type": "Organization", "telephone": "+1 415-555-0188", "sameAs": ["https://www.linkedin.com/company/directstack-labs"]}}
            </script>
          </head>
          <body>
            <a href="/about-us">About Us</a>
            <a href="/careers">Careers</a>
            <p>Retention, adoption and technical support.</p>
            <a href="/services">Customer Support</a>
            <footer>
              <a href="/cdn-cgi/l/email-protection#{encoded_cf}">Email Us</a>
            </footer>
          </body>
        </html>
        """
        about_html = """
        <html><body>
            <h1>About DirectStack</h1>
            <p>Reach our recruiting team at talent [at] directstack [dot] io or call +44 2079460199.</p>
            <a href="/contact">Contact Us</a>
        </body></html>
        """
        careers_html = """
        <html><body>
            <h2>Open Positions</h2>
            <h3>Senior Backend Software Engineer</h3>
        </body></html>
        """

        def fake_get(url, *args, **kwargs):
            resp = MagicMock()
            resp.status_code = 200
            resp.url = url
            if '/about-us' in url:
                resp.text = about_html
            elif '/careers' in url:
                resp.text = careers_html
            elif '/contact' in url:
                resp.text = '<html><body><footer>Direct phone: +1 (415)555-0188</footer></body></html>'
            else:
                resp.text = homepage_html
            return resp

        mock_get.side_effect = fake_get
        res = inspect_lead_career_page(lead)
        self.assertTrue(res['success'])
        lead.refresh_from_db()

        self.assertIn('+1 415-555-0188', lead.phone)
        self.assertIn(lead.contact_email, ('talent@directstack.io', 'hello@directstack.io'))
        self.assertEqual(lead.social_links.get('linkedin'), 'https://www.linkedin.com/company/directstack-labs')
        self.assertEqual(lead.careers_url, 'https://directstack.io/careers')
        self.assertTrue(lead.contacts.filter(email__iexact='talent@directstack.io').exists())
        self.assertTrue(lead.contacts.filter(email__iexact='hello@directstack.io').exists())
        # Marketing blurb must NOT be stored as a vacancy; genuine /careers role MUST be stored
        self.assertFalse(lead.vacancies.filter(job_title__icontains='Retention, adoption').exists())
        self.assertTrue(lead.vacancies.filter(job_title='Senior Backend Software Engineer').exists())

    @patch('requests.get')
    def test_scraper_skips_job_board_overload_with_many_unrelated_roles(self, mock_get):
        """If a page acts like a multi-company job board flooding unrelated roles across departments, skip importing roles."""
        lead = EmployerLead.objects.create(
            company_name='BoardLike Co',
            domain='boardlike.example',
            website='https://boardlike.example',
        )
        many_roles_html = """
        <html><body>
            <p>Browse all jobs across hundreds of companies hiring remotely</p>
            <h3>Senior Medical Coding Specialist</h3>
            <h3>Accounts Receivable Specialist</h3>
            <h3>Backend Software Engineer</h3>
            <h3>DevOps Cloud Architect</h3>
            <h3>Cybersecurity SOC Analyst</h3>
            <h3>Data Scientist</h3>
            <h3>IT Helpdesk Administrator</h3>
            <h3>QA Automation Engineer</h3>
            <h3>Staff Accountant</h3>
            <h3>Financial Analyst</h3>
            <h3>Customer Support Lead</h3>
            <h3>Revenue Cycle Manager</h3>
            <h3>Frontend React Developer</h3>
        </body></html>
        """
        resp = MagicMock()
        resp.status_code = 200
        resp.url = 'https://boardlike.example'
        resp.text = many_roles_html
        mock_get.return_value = resp

        res = inspect_lead_career_page(lead)
        self.assertTrue(res['success'])
        self.assertTrue(res['skipped_job_board_flood'])
        self.assertEqual(res['vacancies_detected'], 0)
        self.assertEqual(lead.vacancies.count(), 0)


class GrowthOSContactsAndModernUITests(TestCase):
    """
    Verifies:
    - Horizontal scrolling GrowthOS tab bar exposes all 10 tabs (including Contacts & Automation) across pages
    - Contacts tab renders employers & contact details, filters by reachability/search/country, exports CSV
    - Contacts CRUD (company contact edit, decision-maker add/edit/verify/primary/delete, website scan)
    - RBAC protection still blocks unpermitted staff on /growth-os/contacts/
    """

    def setUp(self):
        self.client = Client()
        self.staff_user = User.objects.create_user(
            username='contacts_staff',
            email='contacts_staff@kodafriq.com',
            password='Password123!',
            role=User.Role.STAFF,
        )
        _grant_growth_os_permission(self.staff_user)

        self.unpermitted_staff = User.objects.create_user(
            username='no_perm_contacts',
            email='noperm@kodafriq.com',
            password='Password123!',
            role=User.Role.STAFF,
            is_staff=True,
        )

        self.lead_with_contact = EmployerLead.objects.create(
            company_name='Acme Cloud Health',
            domain='acmecloud.io',
            website='https://acmecloud.io',
            phone='+1 555-202-3300',
            contact_email='talent@acmecloud.io',
            country='United States',
            city='Austin, TX',
            industry_vertical=EmployerLead.IndustryVertical.IT_CLOUD_DEVOPS,
            hiring_intent_score=65,
            talent_fit_score=70,
            social_links={'linkedin': 'https://www.linkedin.com/company/acmecloud'},
        )
        self.dm_contact = LeadContact.objects.create(
            lead=self.lead_with_contact,
            full_name='Laura Patel',
            job_title='VP Engineering',
            email='laura@acmecloud.io',
            phone='+1 555-202-3399',
            is_primary=True,
            verification_status=LeadContact.VerificationStatus.UNVERIFIED,
        )

        self.lead_missing = EmployerLead.objects.create(
            company_name='NoContact Clinic Ltd',
            domain='nocontactclinic.co.uk',
            website='https://nocontactclinic.co.uk',
            country='United Kingdom',
            city='London',
            industry_vertical=EmployerLead.IndustryVertical.HOSPITAL_CLINIC,
            hiring_intent_score=20,
            talent_fit_score=40,
        )

    def test_horizontal_tab_slider_contains_contacts_and_automation_everywhere(self):
        self.client.login(username='contacts_staff', password='Password123!')
        pages = [
            reverse('growth_os:dashboard'),
            reverse('growth_os:lead_list'),
            reverse('growth_os:outreach_queue'),
            reverse('growth_os:contacts_directory'),
            reverse('growth_os:pipeline_kanban'),
            reverse('growth_os:discovery_hub'),
            reverse('growth_os:hiring_intent'),
            reverse('growth_os:lead_sourcing'),
            reverse('growth_os:automation_dashboard'),
            reverse('growth_os:reports_digest'),
        ]
        for url in pages:
            res = self.client.get(url)
            self.assertEqual(res.status_code, 200, f'Expected 200 for {url}')
            html = res.content.decode('utf-8')
            self.assertIn('<div class="gos-header-banner">', html, f'Expected unified banner on {url}')
            self.assertIn('data-gos-tabs-wrapper', html)
            self.assertIn('gos-tab-scroll-next', html)
            self.assertIn('scrollGrowthOSTabs', html)
            self.assertIn('nav.scrollLeft', html)
            self.assertNotIn('activeTab.scrollIntoView', html)
            self.assertIn('<span>Contacts</span>', html)
            self.assertIn('<span>Automation</span>', html)

    def test_contacts_rbac_and_filters_and_csv_export(self):
        self.client.login(username='no_perm_contacts', password='Password123!')
        blocked = self.client.get(reverse('growth_os:contacts_directory'))
        self.assertEqual(blocked.status_code, 302)
        self.assertIn('/dashboard/staff/', blocked.url)

        self.client.login(username='contacts_staff', password='Password123!')
        res = self.client.get(reverse('growth_os:contacts_directory'))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'Acme Cloud Health')
        self.assertContains(res, 'NoContact Clinic Ltd')
        self.assertContains(res, '+1 555-202-3300')
        self.assertContains(res, 'talent@acmecloud.io')
        self.assertContains(res, 'Laura Patel')

        # Reachability filter: missing only
        res_missing = self.client.get(reverse('growth_os:contacts_directory') + '?reachability=missing')
        self.assertContains(res_missing, 'NoContact Clinic Ltd')
        self.assertNotContains(res_missing, 'Acme Cloud Health')

        # Search by decision maker email
        res_q = self.client.get(reverse('growth_os:contacts_directory') + '?q=laura@acmecloud.io')
        self.assertContains(res_q, 'Acme Cloud Health')
        self.assertNotContains(res_q, 'NoContact Clinic Ltd')

        # CSV export
        csv_res = self.client.get(reverse('growth_os:contacts_directory') + '?export=csv&reachability=email')
        self.assertEqual(csv_res.status_code, 200)
        self.assertIn('kodafriq_growth_os_contacts.csv', csv_res['Content-Disposition'])
        csv_body = csv_res.content.decode('utf-8')
        self.assertIn('Acme Cloud Health', csv_body)
        self.assertIn('Laura Patel', csv_body)
        self.assertNotIn('NoContact Clinic Ltd', csv_body)

    def test_contacts_crud_verify_and_scan_actions(self):
        self.client.login(username='contacts_staff', password='Password123!')
        contacts_url = reverse('growth_os:contacts_directory')

        # 1. Update company phone & email
        r1 = self.client.post(contacts_url, {
            'action': 'update_company_contact',
            'lead_id': str(self.lead_missing.id),
            'phone': '+44 20 7946 0888',
            'contact_email': 'hr@nocontactclinic.co.uk',
            'careers_url': 'https://nocontactclinic.co.uk/careers',
            'next': contacts_url,
        })
        self.assertEqual(r1.status_code, 302)
        self.lead_missing.refresh_from_db()
        self.assertEqual(self.lead_missing.phone, '+44 20 7946 0888')
        self.assertEqual(self.lead_missing.contact_email, 'hr@nocontactclinic.co.uk')
        self.assertEqual(self.lead_missing.crm_opportunity.stage, CRMOpportunity.Stage.STAGE_4_CONTACT_IDENTIFIED)

        # 2. Invalid email rejected cleanly
        r_bad = self.client.post(contacts_url, {
            'action': 'update_company_contact',
            'lead_id': str(self.lead_missing.id),
            'phone': '123',
            'contact_email': 'not-an-email',
            'next': contacts_url,
        })
        self.assertEqual(r_bad.status_code, 302)
        self.lead_missing.refresh_from_db()
        self.assertEqual(self.lead_missing.contact_email, 'hr@nocontactclinic.co.uk')

        # 3. Add decision maker + verify boost
        r2 = self.client.post(contacts_url, {
            'action': 'add_contact',
            'lead_id': str(self.lead_missing.id),
            'full_name': 'Dr. Helen Brooks',
            'job_title': 'Head of Clinical Recruiting',
            'email': 'helen.brooks@nocontactclinic.co.uk',
            'phone': '+44 20 7946 0889',
            'verification_status': LeadContact.VerificationStatus.UNVERIFIED,
            'is_primary': 'on',
            'next': contacts_url,
        })
        self.assertEqual(r2.status_code, 302)
        helen = LeadContact.objects.get(lead=self.lead_missing, email='helen.brooks@nocontactclinic.co.uk')
        self.assertTrue(helen.is_primary)

        prev_intent = self.lead_missing.hiring_intent_score
        r3 = self.client.post(contacts_url, {
            'action': 'toggle_verify_contact',
            'contact_id': str(helen.id),
            'verification_status': LeadContact.VerificationStatus.VERIFIED_VALID,
            'next': contacts_url,
        })
        self.assertEqual(r3.status_code, 302)
        helen.refresh_from_db()
        self.lead_missing.refresh_from_db()
        self.assertEqual(helen.verification_status, LeadContact.VerificationStatus.VERIFIED_VALID)
        self.assertGreater(self.lead_missing.hiring_intent_score, prev_intent)

        # 4. Update & delete contact
        r4 = self.client.post(contacts_url, {
            'action': 'update_contact',
            'contact_id': str(helen.id),
            'full_name': 'Dr. Helen Brooks-Smith',
            'job_title': 'Chief People Officer',
            'email': 'helen.brooks@nocontactclinic.co.uk',
            'phone': '+44 20 7946 0899',
            'verification_status': LeadContact.VerificationStatus.VERIFIED_VALID,
            'is_primary': 'on',
            'next': contacts_url,
        })
        self.assertEqual(r4.status_code, 302)
        helen.refresh_from_db()
        self.assertEqual(helen.full_name, 'Dr. Helen Brooks-Smith')

        r5 = self.client.post(contacts_url, {
            'action': 'delete_contact',
            'contact_id': str(helen.id),
            'next': contacts_url,
        })
        self.assertEqual(r5.status_code, 302)
        self.assertFalse(LeadContact.objects.filter(id=helen.id).exists())

    @patch('apps.growth_os.views.inspect_lead_career_page')
    def test_contacts_scan_site_action_invokes_scraper(self, mock_scan):
        mock_scan.return_value = {
            'success': True,
            'phone_found': '+44 20 7946 0900',
            'email_found': 'jobs@nocontactclinic.co.uk',
            'contacts_added': 1,
            'social_count': 2,
        }
        self.client.login(username='contacts_staff', password='Password123!')
        res = self.client.post(reverse('growth_os:contacts_directory'), {
            'action': 'scan_contact',
            'lead_id': str(self.lead_missing.id),
            'next': reverse('growth_os:contacts_directory'),
        }, follow=True)
        self.assertEqual(res.status_code, 200)
        mock_scan.assert_called_once()
        self.assertContains(res, 'jobs@nocontactclinic.co.uk')

    def test_shortlist_inquiry_syncs_reply_to_outreach_queue_and_detail(self):
        from apps.growth_os.services.outreach_generator import generate_outreach_pitch

        sent_msg = generate_outreach_pitch(
            lead=self.lead_with_contact,
            contact=self.dm_contact,
            channel=OutreachMessage.Channel.EMAIL,
            sequence_step=1,
            use_ai=False,
        )
        sent_msg.status = OutreachMessage.Status.SENT
        sent_msg.sent_at = timezone.now()
        sent_msg.save()

        # Prospective employer submits the interview request form on the public shortlist URL
        inquire_res = self.client.post(
            reverse('growth_os:public_shortlist_inquire', args=[self.lead_with_contact.id]),
            data={
                'full_name': 'David Okafor',
                'work_email': 'david@acmecloud.io',
                'phone': '+1 555-777-8899',
                'requested_roles': 'Senior DevOps Engineer',
                'message': 'Please send full CVs and Thursday interview times.',
            },
        )
        self.assertEqual(inquire_res.status_code, 302)

        sent_msg.refresh_from_db()
        self.assertEqual(sent_msg.status, OutreachMessage.Status.REPLIED)
        self.assertEqual(sent_msg.reply_classification, OutreachMessage.ReplyClassification.POSITIVE_MEETING)
        self.assertIn('David Okafor', sent_msg.reply_notes)
        self.assertIn('Thursday interview times', sent_msg.reply_notes)

        self.client.login(username='contacts_staff', password='Password123!')
        replied_queue = self.client.get(reverse('growth_os:outreach_queue') + '?status=REPLIED')
        self.assertEqual(replied_queue.status_code, 200)
        self.assertContains(replied_queue, 'Acme Cloud Health')
        self.assertContains(replied_queue, 'David Okafor')

        detail_res = self.client.get(reverse('growth_os:outreach_detail', args=[sent_msg.id]))
        self.assertEqual(detail_res.status_code, 200)
        self.assertContains(detail_res, 'Employer Reply / Shortlist Request')
        self.assertContains(detail_res, 'Please send full CVs and Thursday interview times.')

        # Also test inbound shortlist reply on a lead with NO prior OutreachMessage
        no_msg_res = self.client.post(
            reverse('growth_os:public_shortlist_inquire', args=[self.lead_missing.id]),
            data={
                'full_name': 'Clare Mensah',
                'work_email': 'clare@nocontactclinic.co.uk',
                'phone': '',
                'requested_roles': 'Medical Biller',
                'message': 'Ready to interview billing specialists next week.',
            },
        )
        self.assertEqual(no_msg_res.status_code, 302)
        inbound = OutreachMessage.objects.filter(lead=self.lead_missing, status=OutreachMessage.Status.REPLIED).first()
        self.assertIsNotNone(inbound)
        self.assertIn('Clare Mensah', inbound.reply_notes)

    def test_strict_headline_matching_blog_title_filter_and_three_candidate_shortlist_parity(self):
        from apps.skills.models import SkillCategory, Skill, CandidateSkill
        from apps.growth_os.services.matcher import compute_lead_reverse_matches, get_public_shortlist_matches
        from apps.growth_os.services.outreach_generator import generate_outreach_pitch
        from apps.growth_os.services.scraper import is_valid_job_title

        # 1. Verify blog / marketing phrases are rejected as job titles while authentic titles pass
        self.assertFalse(is_valid_job_title('How to Hire a Full Stack Developer'))
        self.assertFalse(is_valid_job_title('and Which Side Should Be Deep'))
        self.assertFalse(is_valid_job_title('Retention, adoption and technical support.'))
        self.assertTrue(is_valid_job_title('Data Analyst'))
        self.assertTrue(is_valid_job_title('Risk & Compliance Analyst'))
        self.assertTrue(is_valid_job_title('Senior Inpatient Medical Coder'))

        tech_lead = EmployerLead.objects.create(
            company_name='VectorShield Cyber',
            domain='vectorshield.io',
            website='https://vectorshield.io',
            contact_email='hiring@vectorshield.io',
            industry_vertical=EmployerLead.IndustryVertical.IT_CYBERSECURITY,
            assigned_staff=self.staff_user,
        )
        # Include historical scraped blog noise alongside genuine vacancies
        HiringSignal.objects.create(lead=tech_lead, job_title='How to Hire a Full Stack Developer', is_active=True)
        HiringSignal.objects.create(lead=tech_lead, job_title='Retention, adoption and technical support.', is_active=True)
        vac_data = HiringSignal.objects.create(
            lead=tech_lead,
            job_title='Data Analyst',
            role_category=HiringSignal.RoleCategory.DATA_AI,
            extracted_skills=['SQL', 'Power BI', 'Python', 'Analytics'],
            is_active=True,
        )

        # Medical coder who appended "Certified Data Analyst" must NOT leak onto non-healthcare shortlist
        u_med = User.objects.create_user(
            username='cand_paul_med',
            email='paul.med@kodafriq.com',
            first_name='Paul',
            last_name='Eze',
            password='Password123!',
            role=User.Role.CANDIDATE,
        )
        paul_profile, _ = CandidateProfile.objects.get_or_create(user=u_med)
        paul_profile.headline = 'OP/IP Medical Coder (ICD-10-CM / CPT, HCPCS), Medical Billing Specialist, Certified Data Analyst'
        paul_profile.is_verified = True
        paul_profile.is_employer_ready = True
        paul_profile.years_of_experience = 5
        paul_profile.availability_status = CandidateProfile.Availability.IMMEDIATE
        paul_profile.save()

        # Pre-seed a stale mismatched row for Paul to verify runtime/cleanup removal
        TalentReverseMatch.objects.create(
            lead=tech_lead,
            vacancy=vac_data,
            candidate=paul_profile,
            match_score=Decimal('95.59'),
            matched_skills=['Data Analyst', 'Data'],
        )

        # Create 5 genuine Data Analysts so we can prove both email AND public shortlist cap at 3
        data_cat, _ = SkillCategory.objects.get_or_create(name='Data Analytics')
        sql_skill, _ = Skill.objects.get_or_create(name='SQL', defaults={'category': data_cat})
        bi_skill, _ = Skill.objects.get_or_create(name='Power BI', defaults={'category': data_cat})
        genuine_cands = []
        for idx, (fname, lname) in enumerate([('Nensokmwa', 'Bess'), ('Chidi', 'Okoro'), ('Amina', 'Sule'), ('Kofi', 'Boateng'), ('Tolu', 'Ade')]):
            u = User.objects.create_user(
                username=f'data_cand_{idx}',
                email=f'data{idx}@kodafriq.com',
                first_name=fname,
                last_name=lname,
                password='Password123!',
                role=User.Role.CANDIDATE,
            )
            cp, _ = CandidateProfile.objects.get_or_create(user=u)
            cp.headline = 'Senior Data Analyst | SQL, Power BI, Python & Analytics'
            cp.is_verified = True
            cp.is_employer_ready = True
            cp.kodafriq_verified_score = Decimal(str(95 - idx))
            cp.years_of_experience = 4
            cp.availability_status = CandidateProfile.Availability.IMMEDIATE
            cp.save()
            CandidateSkill.objects.create(candidate=cp, skill=sql_skill)
            CandidateSkill.objects.create(candidate=cp, skill=bi_skill)
            genuine_cands.append(cp)

        compute_lead_reverse_matches(tech_lead)
        self.assertFalse(TalentReverseMatch.objects.filter(lead=tech_lead, candidate=paul_profile).exists())

        outreach = generate_outreach_pitch(lead=tech_lead, use_ai=False)
        self.assertIn('selected 3 vetted candidate(s)', outreach.body_text)
        self.assertNotIn('How to Hire a Full Stack Developer', outreach.body_text)
        self.assertNotIn('Paul E.', outreach.body_text)
        self.assertNotIn('Medical Coder', outreach.body_text)

        shortlist_res = self.client.get(reverse('growth_os:public_shortlist', args=[tech_lead.id]))
        self.assertEqual(shortlist_res.status_code, 200)
        shortlist_html = shortlist_res.content.decode('utf-8')
        # Count parity: email selected 3, shortlist page displays the exact same 3 (not 10!)
        self.assertIn('Matched Candidate Dossiers (3)', shortlist_html)
        self.assertNotIn('Paul E.', shortlist_html)
        self.assertNotIn('OP/IP Medical Coder', shortlist_html)
        self.assertNotIn('How to Hire a Full Stack Developer', shortlist_html)
        self.assertNotIn('Retention, adoption and technical support', shortlist_html)

        # Verify manual staff shortlisting of 2 specific picks syncs across BOTH email and shortlist page
        first_two = list(TalentReverseMatch.objects.filter(lead=tech_lead).order_by('-match_score')[:2])
        for tm in first_two:
            tm.is_shortlisted = True
            tm.save(update_fields=['is_shortlisted'])
        matches, is_curated = get_public_shortlist_matches(tech_lead)
        self.assertTrue(is_curated)
        self.assertEqual(len(matches), 2)
        outreach_curated = generate_outreach_pitch(lead=tech_lead, use_ai=False)
        self.assertIn('selected 2 vetted candidate(s)', outreach_curated.body_text)
        curated_html = self.client.get(reverse('growth_os:public_shortlist', args=[tech_lead.id])).content.decode('utf-8')
        self.assertIn('Shortlisted Candidate Dossiers (2)', curated_html)


class GrowthOSLeadConversionHardeningTests(TestCase):
    """
    Regression tests for GrowthOS 1-Click Employer Conversion:
    - Draft contract creation does not trigger synchronous full-pool availability scans (prevents 30s timeouts)
    - Blank contact names & oversized scraped strings never raise IndexError or PostgreSQL DataError
    - Duplicate employer email OneToOne conflicts render clean validation errors instead of 500 IntegrityError
    """

    def setUp(self):
        self.client = Client()
        self.staff_user = User.objects.create_user(
            username='conv_hardening_staff',
            email='conv_staff@kodafriq.com',
            password='Password123!',
            role=User.Role.STAFF,
        )
        _grant_growth_os_permission(self.staff_user)
        self.client.login(username='conv_hardening_staff', password='Password123!')

        self.cand_user = User.objects.create_user(
            username='alfred_okang_test',
            email='alfred@kodafriq.com',
            first_name='Alfred',
            last_name='Okang',
            password='Password123!',
            role=User.Role.CANDIDATE,
        )
        self.candidate, _ = CandidateProfile.objects.get_or_create(user=self.cand_user)
        self.candidate.headline = 'Fullstack Developer'
        self.candidate.is_employer_ready = True
        self.candidate.save()

    def test_conversion_draft_contract_skips_heavy_availability_rescan_and_handles_long_or_blank_fields(self):
        from unittest.mock import patch
        from apps.contracts.models import Contract

        lead = EmployerLead.objects.create(
            company_name='Ultralytics',
            domain='ultralytics.com',
            website='https://ultralytics.com',
            country='United States',
            city='Los Angeles',
            industry_vertical=EmployerLead.IndustryVertical.IT_DATA_AI,
            phone='+1 (800) 555-0199 / +1 (800) 555-0100 ext 99',
        )
        # Blank full_name, 140-char job_title, 48-char phone (exceeds EmployerProfile 100 / 30 limits)
        LeadContact.objects.create(
            lead=lead,
            full_name='   ',
            job_title='Vice President of Applied AI Platform Engineering & Dedicated Enterprise Support Operations Worldwide Team Lead',
            email='team@ultralytics.com',
            phone='+1 (800) 555-0199 / +1 (800) 555-0100 ext 99',
            is_primary=True,
        )
        HiringSignal.objects.create(
            lead=lead,
            job_title='Dedicated support: ' + ('Custom SLAs and direct engineering escalation management ' * 4)[:180],
            role_category=HiringSignal.RoleCategory.CUSTOMER_SUPPORT,
            raw_description='Discovered via automated web scan of https://ultralytics.com on 2026-12-05.',
        )

        get_res = self.client.get(reverse('growth_os:lead_convert', args=[lead.id]))
        self.assertEqual(get_res.status_code, 200)
        initial = get_res.context['form'].initial
        self.assertLessEqual(len(initial['contract_title']), 255)
        self.assertLessEqual(len(initial['contact_person_title']), 100)

        post_data = {
            'email': initial['email'],
            'company_name': initial['company_name'],
            'contact_person_name': '',
            'contact_person_title': initial['contact_person_title'],
            'phone': initial['phone'],
            'website': initial['website'],
            'country': initial['country'],
            'city': initial['city'],
            'industry': initial['industry'],
            'create_contract': 'on',
            'candidate_id': str(self.candidate.id),
            'contract_title': initial['contract_title'],
            'contract_type': Contract.ContractType.HOURLY,
            'rate_per_hour': '25.00',
            'weekly_hour_limit': 40,
            'scope_of_work': initial['scope_of_work'],
        }

        from django.core import mail
        from apps.growth_os.models import LeadConversionInvitation

        mail.outbox.clear()

        with patch('apps.growth_os.signals.sync_candidate_availability_to_growth') as mock_sync:
            post_res = self.client.post(reverse('growth_os:lead_convert', args=[lead.id]), data=post_data)
            self.assertEqual(post_res.status_code, 302)
            mock_sync.assert_not_called()

        lead.refresh_from_db()
        self.assertIsNone(lead.converted_employer_profile)
        invite = LeadConversionInvitation.objects.get(lead=lead, status=LeadConversionInvitation.Status.PENDING)
        self.assertEqual(len(mail.outbox), 1)
        approval_url = reverse('growth_os:conversion_approval', kwargs={'token': invite.id})
        self.assertIn(approval_url, mail.outbox[0].body)

        # Employer approves via link with chosen password -> auto-converts, auto-logs into Employer Dashboard, skips heavy rescan
        employer_client = Client()
        with patch('apps.growth_os.signals.sync_candidate_availability_to_growth') as mock_sync:
            approve_res = employer_client.post(approval_url, data={
                'decision': 'approve',
                'password': 'StrongPassword123!',
                'password_confirm': 'StrongPassword123!',
            })
            self.assertEqual(approve_res.status_code, 302)
            self.assertEqual(approve_res.url, reverse('dashboard:employer'))
            mock_sync.assert_not_called()

        lead.refresh_from_db()
        invite.refresh_from_db()
        profile = lead.converted_employer_profile
        self.assertIsNotNone(profile)
        self.assertEqual(invite.status, LeadConversionInvitation.Status.APPROVED)
        self.assertEqual(lead.status, EmployerLead.Status.CONVERTED)
        self.assertLessEqual(len(profile.contact_phone), 30)
        self.assertEqual(profile.contact_phone, '+1 (800) 555-0199')
        self.assertLessEqual(len(profile.contact_person_title), 100)

        contract = Contract.objects.get(employer=profile, candidate=self.candidate)
        self.assertEqual(contract.status, Contract.Status.PENDING)
        self.assertLessEqual(len(contract.title), 255)

        # Transitioning the contract to ACTIVE should invoke availability sync once
        with patch('apps.growth_os.signals.sync_candidate_availability_to_growth') as mock_sync:
            contract.status = Contract.Status.ACTIVE
            contract.save(update_fields=['status'])
            mock_sync.assert_called_once_with(self.candidate, max_leads=10)

    def test_programmatic_conversion_truncates_oversized_lead_and_contact_fields(self):
        from apps.growth_os.services.crm_service import convert_lead_to_employer
        from apps.contracts.models import Contract

        lead = EmployerLead.objects.create(
            company_name='Direct API Conversion Clinic ' * 5,
            domain='direct-api.example',
            website='https://direct-api.example/' + ('path/' * 30),
            country='United States of America',
            city='San Francisco Bay Area Metropolitan Region',
        )
        LeadContact.objects.create(
            lead=lead,
            full_name='',
            job_title='Chief Clinical Informatics & Automated Medical Billing Compliance Director Worldwide Lead' * 1,
            email='director@direct-api.example',
            phone='+1-800-555-0144, +1-800-555-0199 ext 8899',
            is_primary=True,
        )

        res = convert_lead_to_employer(
            lead=lead,
            user_data={'email': 'director@direct-api.example'},
            contract_data={
                'candidate_id': str(self.candidate.id),
                'title': 'Contract Role ' * 25,
                'contract_type': Contract.ContractType.HOURLY,
            },
            performed_by=self.staff_user,
        )
        self.assertTrue(res['success'])
        profile = res['employer_profile']
        self.assertLessEqual(len(profile.company_name), 200)
        self.assertLessEqual(len(profile.contact_person_title), 100)
        self.assertLessEqual(len(profile.contact_phone), 30)
        self.assertEqual(profile.contact_phone, '+1-800-555-0144')
        self.assertIsNotNone(res['contract'])
        self.assertLessEqual(len(res['contract'].title), 255)

    def test_conversion_handles_duplicate_employer_email_without_500_error(self):
        from apps.growth_os.models import LeadConversionInvitation

        lead_a = EmployerLead.objects.create(company_name='Alpha AI', domain='alpha-ai.example')
        lead_b = EmployerLead.objects.create(company_name='Beta AI', domain='beta-ai.example')

        # Invite & approve Lead A with shared@employer.example
        res_a = self.client.post(reverse('growth_os:lead_convert', args=[lead_a.id]), data={
            'email': 'shared@employer.example',
            'company_name': 'Alpha AI',
            'create_contract': '',
        })
        self.assertEqual(res_a.status_code, 302)
        invite_a = LeadConversionInvitation.objects.get(lead=lead_a, status=LeadConversionInvitation.Status.PENDING)
        Client().post(reverse('growth_os:conversion_approval', kwargs={'token': invite_a.id}), data={'decision': 'approve'})

        # Attempting to convert Lead B with the exact same already-linked account returns validation error (not 500)
        res_b = self.client.post(reverse('growth_os:lead_convert', args=[lead_b.id]), data={
            'email': 'SHARED@employer.example',
            'company_name': 'Beta AI',
            'create_contract': '',
        })
        self.assertEqual(res_b.status_code, 200)
        self.assertContains(res_b, 'already linked to converted lead')
        lead_b.refresh_from_db()
        self.assertIsNone(lead_b.converted_employer_profile)

    def test_employer_declining_conversion_invite_does_not_create_account(self):
        from apps.growth_os.models import LeadConversionInvitation

        lead = EmployerLead.objects.create(company_name='Decline Test Co', domain='declinetest.example')
        res = self.client.post(reverse('growth_os:lead_convert', args=[lead.id]), data={
            'email': 'ceo@declinetest.example',
            'company_name': 'Decline Test Co',
            'create_contract': '',
        })
        self.assertEqual(res.status_code, 302)
        invite = LeadConversionInvitation.objects.get(lead=lead, status=LeadConversionInvitation.Status.PENDING)

        decline_res = Client().post(
            reverse('growth_os:conversion_approval', kwargs={'token': invite.id}),
            data={'decision': 'decline'},
        )
        self.assertEqual(decline_res.status_code, 200)
        self.assertContains(decline_res, 'Invitation Declined')
        invite.refresh_from_db()
        lead.refresh_from_db()
        self.assertEqual(invite.status, LeadConversionInvitation.Status.DECLINED)
        self.assertIsNone(lead.converted_employer_profile)
        self.assertFalse(User.objects.filter(email__iexact='ceo@declinetest.example').exists())


class GrowthOSDomainOutreachPositioningTests(TestCase):
    """
    Ensures outreach copy (AI prompt + deterministic fallback) and reverse matching
    align strictly to each employer's domain rather than defaulting IT/AI/General leads
    to medical coding / clinical RCM messaging.
    """

    def setUp(self):
        from apps.skills.models import Skill, SkillCategory, CandidateSkill

        it_cat, _ = SkillCategory.objects.get_or_create(name='Software & Data AI')
        med_cat, _ = SkillCategory.objects.get_or_create(name='Medical Coding')

        py_skill, _ = Skill.objects.get_or_create(name='Python', defaults={'category': it_cat})
        ai_skill, _ = Skill.objects.get_or_create(name='Generative AI', defaults={'category': it_cat})
        arch_skill, _ = Skill.objects.get_or_create(name='Solution Architecture', defaults={'category': it_cat})
        med_skill, _ = Skill.objects.get_or_create(name='Medical Billing', defaults={'category': med_cat})

        # Vetted AI/Solution Architect candidate
        u_tech = User.objects.create_user(
            username='abdul_ai_arch',
            email='abdul@kodafriq.com',
            first_name='Abdul',
            last_name='Adamu',
            password='Password123!',
            role=User.Role.CANDIDATE,
        )
        self.tech_cand, _ = CandidateProfile.objects.get_or_create(user=u_tech)
        self.tech_cand.headline = 'Solution Architect & Data Engineer | Python, Generative AI, AWS'
        self.tech_cand.is_verified = True
        self.tech_cand.is_employer_ready = True
        self.tech_cand.years_of_experience = 6
        self.tech_cand.kodafriq_verified_score = Decimal('94.00')
        self.tech_cand.save()
        CandidateSkill.objects.create(candidate=self.tech_cand, skill=py_skill)
        CandidateSkill.objects.create(candidate=self.tech_cand, skill=ai_skill)
        CandidateSkill.objects.create(candidate=self.tech_cand, skill=arch_skill)

        # Medical Billing candidate who must NEVER match an IT / Solution Architect role
        u_med = User.objects.create_user(
            username='nnenna_biller',
            email='nnenna@kodafriq.com',
            first_name='Nnenna',
            last_name='Uche',
            password='Password123!',
            role=User.Role.CANDIDATE,
        )
        self.med_cand, _ = CandidateProfile.objects.get_or_create(user=u_med)
        self.med_cand.headline = 'Dental and medical insurance verification and medical billing'
        self.med_cand.is_verified = True
        self.med_cand.is_employer_ready = True
        self.med_cand.years_of_experience = 3
        self.med_cand.kodafriq_verified_score = Decimal('95.00')
        self.med_cand.save()
        CandidateSkill.objects.create(candidate=self.med_cand, skill=med_skill)

    def test_it_lead_even_with_stale_default_vertical_gets_it_pitch_and_filters_medical_billers(self):
        from apps.growth_os.services.outreach_generator import generate_outreach_pitch, resolve_lead_sector

        # Simulate Calibrate People imported with default RCM_SERVICES/OTHER vertical + default MEDICAL_BILLER on Solution Architect
        lead = EmployerLead.objects.create(
            company_name='Calibrate People',
            domain='calibratepeople.com',
            industry_vertical=EmployerLead.IndustryVertical.RCM_SERVICES,
        )
        LeadContact.objects.create(
            lead=lead,
            full_name='Hiring Team',
            email='info@calibratepeople.com',
            is_primary=True,
        )
        vac_ai = HiringSignal.objects.create(
            lead=lead,
            job_title='Data Engineer / Data Scientist (Generative AI & ML)',
            role_category=HiringSignal.RoleCategory.DATA_AI,
            extracted_skills=['Python', 'Generative AI'],
        )
        vac_arch = HiringSignal.objects.create(
            lead=lead,
            job_title='Solution Architect',
            role_category=HiringSignal.RoleCategory.MEDICAL_BILLER,  # stale default bug from earlier import
        )
        # Seed stale cross-domain match on Solution Architect to verify cleanup
        TalentReverseMatch.objects.create(
            lead=lead,
            vacancy=vac_arch,
            candidate=self.med_cand,
            match_score=Decimal('90.00'),
            matched_skills=['Medical Billing'],
        )

        self.assertEqual(resolve_lead_sector(lead), 'IT')

        pitch = generate_outreach_pitch(lead=lead, use_ai=False)
        body = pitch.body_text

        self.assertNotIn('AAPC', body)
        self.assertNotIn('AHIMA', body)
        self.assertNotIn('medical coders', body)
        self.assertNotIn('denial reduction', body)
        self.assertNotIn('clinical work histories', body)
        self.assertNotIn('Kodafriq Healthcare', body)
        self.assertNotIn('Nnenna U.', body)

        self.assertIn('expanded beyond healthcare to cover IT', body)
        self.assertIn('verified technical assessment scores and project histories', body)
        self.assertIn('Kodafriq Talent & Technology Solutions', body)
        self.assertIn('Abdul A.', body)

    def test_other_vertical_without_vacancies_uses_general_positioning_and_healthcare_keeps_rcm_pitch(self):
        from apps.growth_os.services.outreach_generator import generate_outreach_pitch, resolve_lead_sector

        other_lead = EmployerLead.objects.create(
            company_name='Horizon Consulting',
            domain='horizonconsult.example',
            industry_vertical=EmployerLead.IndustryVertical.OTHER,
        )
        self.assertEqual(resolve_lead_sector(other_lead), 'GENERAL')
        other_pitch = generate_outreach_pitch(lead=other_lead, use_ai=False)
        self.assertNotIn('AAPC', other_pitch.body_text)
        self.assertNotIn('clinical work histories', other_pitch.body_text)
        self.assertIn('Kodafriq Global Talent Solutions', other_pitch.body_text)

        hc_lead = EmployerLead.objects.create(
            company_name='Summit Health RCM',
            domain='summithealthrcm.example',
            industry_vertical=EmployerLead.IndustryVertical.MEDICAL_CODING,
        )
        HiringSignal.objects.create(
            lead=hc_lead,
            job_title='Senior Inpatient Medical Coder',
            role_category=HiringSignal.RoleCategory.MEDICAL_CODER,
        )
        self.assertEqual(resolve_lead_sector(hc_lead), 'HEALTHCARE')
        hc_pitch = generate_outreach_pitch(lead=hc_lead, use_ai=False)
        self.assertIn('AAPC/AHIMA', hc_pitch.body_text)
        self.assertIn('Kodafriq Healthcare & Talent Solutions', hc_pitch.body_text)

    def test_openrouter_reasoning_json_fallback_prevents_empty_draft_error(self):
        from unittest.mock import patch, MagicMock
        from apps.growth_os.models import GrowthOSAIConfig
        from apps.growth_os.services.outreach_generator import generate_outreach_pitch

        cfg = GrowthOSAIConfig.get_active()
        cfg.openrouter_enabled = True
        cfg.openrouter_api_key = 'sk-or-test-unit-key'
        cfg.save()

        lead = EmployerLead.objects.create(
            company_name='Nova AI Labs',
            domain='novaailabs.example',
            industry_vertical=EmployerLead.IndustryVertical.IT_DATA_AI,
        )
        HiringSignal.objects.create(
            lead=lead,
            job_title='AI Engineer',
            role_category=HiringSignal.RoleCategory.DATA_AI,
        )

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            'model': 'openrouter/free',
            'choices': [{
                'message': {
                    'content': '',
                    'reasoning': 'Thinking... {"subject": "Vetted AI Engineers for Nova AI Labs", "body": "Hi there,\\n\\nKodafriq vets domain-ready AI engineers for Nova AI Labs.\\n\\nhttps://kodafriq.com/growth-os/shortlist/' + str(lead.id) + '/"}'
                }
            }]
        }

        with patch('apps.growth_os.services.outreach_generator.requests.post', return_value=mock_resp):
            pitch = generate_outreach_pitch(lead=lead, use_ai=True)

        self.assertTrue(pitch.generation_meta['used_ai'])
        self.assertEqual(pitch.subject, 'Vetted AI Engineers for Nova AI Labs')
        self.assertIn('AI engineers', pitch.body_text)


class GrowthOSTabNotificationTests(TestCase):
    """
    Verifies per-admin unread badge counters on Contacts, Discovery, and Outreach tabs:
    - Shows exact unread counts after new items are added and when admin logs in
    - Clears immediately when that specific admin opens the corresponding tab
    - Persists cleared state across re-login and stays independent per admin user
    """

    def setUp(self):
        self.admin_a = User.objects.create_user(
            username='notif_admin_a',
            email='admin_a@kodafriq.com',
            password='Password123!',
            role=User.Role.STAFF,
        )
        self.admin_b = User.objects.create_user(
            username='notif_admin_b',
            email='admin_b@kodafriq.com',
            password='Password123!',
            role=User.Role.STAFF,
        )
        _grant_growth_os_permission(self.admin_a)
        _grant_growth_os_permission(self.admin_b)

    def test_per_admin_contacts_discovery_outreach_badges_appear_and_clear_on_open(self):
        from django.utils import timezone
        import datetime

        # Pre-seed an existing older outreach sent BEFORE Admin A/B joined (for reply test)
        old_ts = timezone.now() - datetime.timedelta(hours=2)
        self.admin_a.date_joined = timezone.now() - datetime.timedelta(minutes=5)
        self.admin_a.save(update_fields=['date_joined'])
        self.admin_b.date_joined = self.admin_a.date_joined
        self.admin_b.save(update_fields=['date_joined'])

        client_a = Client()
        client_a.login(username='notif_admin_a', password='Password123!')

        # Initially zero unread badges
        res_empty = client_a.get(reverse('growth_os:dashboard'))
        self.assertEqual(res_empty.status_code, 200)
        self.assertNotContains(res_empty, 'data-gos-tab-badge="contacts"')
        self.assertNotContains(res_empty, 'data-gos-tab-badge="discovery"')
        self.assertNotContains(res_empty, 'data-gos-tab-badge="outreach"')

        client_a.logout()

        # Add 2 new discovered leads (one with direct phone), 2 LeadContacts, and 2 outreach items (1 created + 1 reply)
        lead_1 = EmployerLead.objects.create(
            company_name='Alpha Tech AI',
            domain='alphatechai.example',
            phone='+1-555-0101',
        )
        lead_2 = EmployerLead.objects.create(
            company_name='Beta Cloud Inc',
            domain='betacloud.example',
        )
        LeadContact.objects.create(
            lead=lead_2,
            full_name='Jane Doe',
            email='jane@betacloud.example',
            is_primary=True,
        )
        LeadContact.objects.create(
            lead=lead_2,
            full_name='John Smith',
            email='john@betacloud.example',
        )

        OutreachMessage.objects.create(
            lead=lead_1,
            channel=OutreachMessage.Channel.EMAIL,
            subject='Intro Draft',
            body_text='Hello Alpha',
            status=OutreachMessage.Status.DRAFT_PENDING_APPROVAL,
        )
        # Replied existing message
        old_msg = OutreachMessage.objects.create(
            lead=lead_2,
            channel=OutreachMessage.Channel.EMAIL,
            subject='Old Outreach',
            body_text='Previously sent',
            status=OutreachMessage.Status.REPLIED,
            replied_at=timezone.now(),
        )
        OutreachMessage.objects.filter(pk=old_msg.pk).update(created_at=old_ts)

        # Admin A logs back in and opens Overview -> sees 3 Contacts (2 LeadContact + lead_1 with phone), 2 Discovery, 2 Outreach
        client_a.login(username='notif_admin_a', password='Password123!')
        dash_a = client_a.get(reverse('growth_os:dashboard'))
        self.assertContains(dash_a, '<span class="gos-tab-count-badge" data-gos-tab-badge="contacts">3</span>', html=True)
        self.assertContains(dash_a, '<span class="gos-tab-count-badge" data-gos-tab-badge="discovery">2</span>', html=True)
        self.assertContains(dash_a, '<span class="gos-tab-count-badge" data-gos-tab-badge="outreach">2</span>', html=True)

        # Admin A opens Contacts tab -> Contacts badge disappears immediately, while Discovery & Outreach stay visible
        contacts_res = client_a.get(reverse('growth_os:contacts_directory'))
        self.assertEqual(contacts_res.status_code, 200)
        self.assertNotContains(contacts_res, 'data-gos-tab-badge="contacts"')
        self.assertContains(contacts_res, 'data-gos-tab-badge="discovery"')
        self.assertContains(contacts_res, 'data-gos-tab-badge="outreach"')

        # Admin A logs out and logs back in -> Contacts remains cleared while Discovery & Outreach remain unread
        client_a.logout()
        client_a.login(username='notif_admin_a', password='Password123!')
        relogin_dash_a = client_a.get(reverse('growth_os:dashboard'))
        self.assertNotContains(relogin_dash_a, 'data-gos-tab-badge="contacts"')
        self.assertContains(relogin_dash_a, '<span class="gos-tab-count-badge" data-gos-tab-badge="discovery">2</span>', html=True)
        self.assertContains(relogin_dash_a, '<span class="gos-tab-count-badge" data-gos-tab-badge="outreach">2</span>', html=True)

        # Meanwhile Admin B (separate admin) STILL sees Contacts = 3 until Admin B opens Contacts
        client_b = Client()
        client_b.login(username='notif_admin_b', password='Password123!')
        dash_b = client_b.get(reverse('growth_os:dashboard'))
        self.assertContains(dash_b, '<span class="gos-tab-count-badge" data-gos-tab-badge="contacts">3</span>', html=True)
        self.assertContains(dash_b, '<span class="gos-tab-count-badge" data-gos-tab-badge="discovery">2</span>', html=True)
        self.assertContains(dash_b, '<span class="gos-tab-count-badge" data-gos-tab-badge="outreach">2</span>', html=True)

        # Admin A opens Discovery & Outreach -> both badges disappear for Admin A
        disc_res_a = client_a.get(reverse('growth_os:discovery_hub'))
        self.assertNotContains(disc_res_a, 'data-gos-tab-badge="discovery"')
        outreach_res_a = client_a.get(reverse('growth_os:outreach_queue'))
        self.assertNotContains(outreach_res_a, 'data-gos-tab-badge="outreach"')

        # Adding 1 more contact after clearing increments only Contacts to 1 for Admin A
        LeadContact.objects.create(
            lead=lead_1,
            full_name='New After Clear',
            email='new@alphatechai.example',
        )
        final_dash_a = client_a.get(reverse('growth_os:dashboard'))
        self.assertContains(final_dash_a, '<span class="gos-tab-count-badge" data-gos-tab-badge="contacts">1</span>', html=True)
        self.assertNotContains(final_dash_a, 'data-gos-tab-badge="discovery"')
        self.assertNotContains(final_dash_a, 'data-gos-tab-badge="outreach"')


