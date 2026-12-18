import os
import mimetypes
import csv
import datetime
from django.utils import timezone
from django.db.models import Avg, Count, Q
from django.core.paginator import Paginator
from apps.core.models import GuestVisit
from django.shortcuts import render, redirect, get_object_or_404
from django.views import View
from django.views.generic import TemplateView
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.contrib import messages
from django.urls import reverse
from django.http import Http404, HttpResponse, JsonResponse

from apps.accounts.models import User, CandidateProfile, EmployerProfile, WorkExperience, CandidateCertification
from apps.accounts.forms import CandidateProfileEditForm, CandidateAssessmentsForm, WorkExperienceForm, CandidateCertificationForm
from apps.skills.models import CandidateSkill, Skill, SkillCategory
from apps.skills.forms import CandidateSkillAddForm
from apps.scoring.services import calculate_candidate_score
from apps.assessments.models import Assessment, AssessmentAttempt
from apps.training.models import TrainingProgram
from apps.employers.models import Job, Application, Shortlist
from .models import Notification, AuditLog, log_staff_action, send_notification


class RoleDashboardRouterView(LoginRequiredMixin, View):
    def get(self, request, *args, **kwargs):
        user = request.user
        if user.is_kodafriq_staff:
            return redirect('dashboard:staff')
        elif user.is_employer:
            return redirect('dashboard:employer')
        else:
            return redirect('dashboard:candidate')


class CandidateDashboardView(LoginRequiredMixin, TemplateView):
    template_name = 'dashboard/candidate_dashboard.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        profile, _ = CandidateProfile.objects.get_or_create(user=user)
        
        # Calculate dynamic profile completion and verified score
        score_data = calculate_candidate_score(profile)
        
        completion_fields = [
            bool(user.first_name and user.last_name),
            bool(user.email),
            bool(profile.headline),
            bool(profile.phone),
            bool(profile.location),
            bool((profile.years_of_experience or 0) > 0),
            bool(profile.bio),
            bool(profile.resume_file),
            bool(profile.certifications.exists()),
            bool(profile.skills.exists()),
        ]
        completion_pct = int((sum(completion_fields) / len(completion_fields)) * 100)

        context['profile'] = profile
        context['completion_pct'] = completion_pct
        context['completion_dashoffset'] = int(251.2 * (1 - completion_pct / 100))
        context['verified_score'] = profile.kodafriq_verified_score
        context['score_breakdown'] = score_data
        context['certifications'] = profile.certifications.all()[:4]
        context['work_experiences'] = profile.work_experiences.order_by('-start_date')[:3]
        context['skills'] = profile.skills.select_related('skill', 'skill__category')[:6]
        context['verified_skills_count'] = profile.skills.filter(status__in=['ASSESSED', 'KODAFRIQ_VERIFIED']).count()
        context['total_skills_count'] = profile.skills.count()

        # Dynamic Assessment Metrics
        completed_attempts = profile.assessment_attempts.filter(status='COMPLETED').order_by('-completed_at')
        context['completed_assessments_count'] = completed_attempts.count()
        latest_attempt = completed_attempts.first()
        context['latest_assessment_score'] = int(latest_attempt.score_percentage) if latest_attempt and latest_attempt.score_percentage is not None else None

        from apps.assessments.models import Assessment
        passed_assessment_ids = profile.assessment_attempts.filter(passed=True).values_list('assessment_id', flat=True)
        context['available_assessments'] = Assessment.objects.filter(is_active=True).exclude(id__in=passed_assessment_ids)[:3]

        # Recent In-App Notifications
        context['recent_notifications'] = user.notifications.all()[:4]

        # Dynamic Scheduled Interviews
        context['upcoming_interviews'] = profile.applications.filter(
            status=Application.Status.INTERVIEW
        ).select_related('job', 'job__employer')[:3]

        # Dynamic Job Recommendations matching candidate credentials
        from apps.employers.services import calculate_job_match

        active_jobs = Job.objects.filter(
            status=Job.JobStatus.ACTIVE,
            employer__user__role=User.Role.EMPLOYER,
            employer__user__is_staff=False,
            employer__user__is_superuser=False
        ).select_related('employer').prefetch_related('required_skills__skill').order_by('-created_at')[:50]
        applied_job_ids = set(profile.applications.values_list('job_id', flat=True))
        cand_skills_map = {cs.skill_id: cs for cs in profile.skills.all()}

        matched_jobs = []
        for job in active_jobs:
            match_pct = calculate_job_match(job, profile, cand_skills_map=cand_skills_map)
            matched_jobs.append({
                'job': job,
                'match_percentage': match_pct,
                'has_applied': job.id in applied_job_ids,
            })
        matched_jobs.sort(key=lambda x: (not x['has_applied'], x['match_percentage']), reverse=True)
        context['recommended_jobs'] = matched_jobs[:4]

        # Accredited Training & Certificates
        context['completed_trainings'] = profile.training_enrolments.filter(
            status='COMPLETED'
        ).select_related('program').prefetch_related('program__skills_covered').order_by('-completed_at')
        context['in_progress_trainings'] = profile.training_enrolments.filter(
            status='IN_PROGRESS'
        ).select_related('program')

        # Billing & Non-custodial Earnings Ledger
        try:
            from apps.billing.services.invoicing import get_candidate_ledger_summary, get_next_payout_date
            context['ledger_summary'] = get_candidate_ledger_summary(profile)
            context['next_payout_date'] = get_next_payout_date()
        except Exception:
            context['ledger_summary'] = {
                'available_balance': 0,
                'pending_balance': 0,
                'paid_to_date': 0,
            }
            context['next_payout_date'] = None

        return context


class CandidateProfileEditView(LoginRequiredMixin, View):
    template_name = 'dashboard/candidate_profile_edit.html'

    def get(self, request, *args, **kwargs):
        profile, _ = CandidateProfile.objects.get_or_create(user=request.user)
        score_data = calculate_candidate_score(profile)

        context = {
            'profile': profile,
            'profile_form': CandidateProfileEditForm(instance=profile),
            'assessments_form': CandidateAssessmentsForm(instance=profile),
            'experience_form': WorkExperienceForm(),
            'certification_form': CandidateCertificationForm(),
            'skill_form': CandidateSkillAddForm(candidate=profile),
            'work_experiences': profile.work_experiences.order_by('-start_date'),
            'certifications': profile.certifications.order_by('-issue_date'),
            'skills': profile.skills.select_related('skill', 'skill__category'),
            'score_data': score_data,
            'verified_score': profile.kodafriq_verified_score,
            'completion_pct': int((sum([
                bool(request.user.first_name and request.user.last_name),
                bool(profile.headline),
                bool(profile.phone),
                bool(profile.location),
                bool((profile.years_of_experience or 0) > 0),
                bool(profile.bio),
                bool(profile.profile_photo),
                bool(profile.resume_file),
                bool(profile.certifications.exists()),
                bool(profile.skills.exists()),
            ]) / 10) * 100),
        }
        return render(request, self.template_name, context)

    def post(self, request, *args, **kwargs):
        profile, _ = CandidateProfile.objects.get_or_create(user=request.user)
        form_type = request.POST.get('form_type', 'profile')
        active_tab = request.POST.get('active_tab', 'general')

        if form_type == 'assessments':
            assess_form = CandidateAssessmentsForm(request.POST, request.FILES, instance=profile)
            if assess_form.is_valid():
                assess_form.save()
                calculate_candidate_score(profile)
                messages.success(request, "Your internet speed, typing speed, and English proficiency test details have been saved successfully!")
                return redirect(f"{reverse('dashboard:candidate_profile_edit')}?tab=skills")
            else:
                score_data = calculate_candidate_score(profile)
                context = {
                    'profile': profile,
                    'profile_form': CandidateProfileEditForm(instance=profile),
                    'assessments_form': assess_form,
                    'experience_form': WorkExperienceForm(),
                    'certification_form': CandidateCertificationForm(),
                    'skill_form': CandidateSkillAddForm(candidate=profile),
                    'work_experiences': profile.work_experiences.order_by('-start_date'),
                    'certifications': profile.certifications.order_by('-issue_date'),
                    'skills': profile.skills.select_related('skill', 'skill__category'),
                    'score_data': score_data,
                    'verified_score': profile.kodafriq_verified_score,
                    'active_tab': 'skills',
                }
                messages.error(request, "Please check the assessment verification form for errors.")
                return render(request, self.template_name, context)

        form = CandidateProfileEditForm(request.POST, request.FILES, instance=profile)
        if form.is_valid():
            form.save()
            calculate_candidate_score(profile)
            messages.success(request, "Your professional profile details have been successfully updated!")
            redirect_url = reverse('dashboard:candidate_profile_edit')
            if active_tab and active_tab in ['skills', 'experience', 'certifications', 'general']:
                redirect_url += f'?tab={active_tab}'
            return redirect(redirect_url)
        
        # If invalid, re-render with errors
        score_data = calculate_candidate_score(profile)
        context = {
            'profile': profile,
            'profile_form': form,
            'assessments_form': CandidateAssessmentsForm(instance=profile),
            'experience_form': WorkExperienceForm(),
            'certification_form': CandidateCertificationForm(),
            'skill_form': CandidateSkillAddForm(candidate=profile),
            'work_experiences': profile.work_experiences.order_by('-start_date'),
            'certifications': profile.certifications.order_by('-issue_date'),
            'skills': profile.skills.select_related('skill', 'skill__category'),
            'score_data': score_data,
            'verified_score': profile.kodafriq_verified_score,
            'active_tab': active_tab or 'general',
        }
        return render(request, self.template_name, context)


class WorkExperienceCreateView(LoginRequiredMixin, View):
    def post(self, request, *args, **kwargs):
        profile, _ = CandidateProfile.objects.get_or_create(user=request.user)
        form = WorkExperienceForm(request.POST)
        if form.is_valid():
            exp = form.save(commit=False)
            exp.candidate = profile
            exp.save()
            calculate_candidate_score(profile)
            messages.success(request, f"Clinical experience at {exp.organization_name} added!")
        else:
            messages.error(request, "Could not add work experience. Please check the entered dates and details.")
        return redirect('dashboard:candidate_profile_edit')


class WorkExperienceDeleteView(LoginRequiredMixin, View):
    def post(self, request, pk, *args, **kwargs):
        profile = get_object_or_404(CandidateProfile, user=request.user)
        exp = get_object_or_404(WorkExperience, pk=pk, candidate=profile)
        org_name = exp.organization_name
        exp.delete()
        calculate_candidate_score(profile)
        messages.success(request, f"Work experience at {org_name} removed.")
        return redirect('dashboard:candidate_profile_edit')


class CertificationCreateView(LoginRequiredMixin, View):
    def post(self, request, *args, **kwargs):
        profile, _ = CandidateProfile.objects.get_or_create(user=request.user)
        form = CandidateCertificationForm(request.POST, request.FILES)
        if form.is_valid():
            cert = form.save(commit=False)
            cert.candidate = profile
            cert.save()
            calculate_candidate_score(profile)
            messages.success(request, f"Certification '{cert.certification_name}' added successfully! Submitted for verification.")
        else:
            messages.error(request, "Could not add certification. Please check the entered credential details.")
        return redirect('dashboard:candidate_profile_edit')


class CertificationDeleteView(LoginRequiredMixin, View):
    def post(self, request, pk, *args, **kwargs):
        profile = get_object_or_404(CandidateProfile, user=request.user)
        cert = get_object_or_404(CandidateCertification, pk=pk, candidate=profile)
        name = cert.certification_name
        cert.delete()
        calculate_candidate_score(profile)
        messages.success(request, f"Certification '{name}' removed.")
        return redirect('dashboard:candidate_profile_edit')


class CandidateSkillAddView(LoginRequiredMixin, View):
    def post(self, request, *args, **kwargs):
        profile, _ = CandidateProfile.objects.get_or_create(user=request.user)
        form = CandidateSkillAddForm(request.POST, request.FILES, candidate=profile)
        if form.is_valid():
            skill_instance = form.save(commit=False)
            skill_instance.candidate = profile
            skill_instance.status = CandidateSkill.VerificationStatus.SELF_REPORTED
            skill_instance.save()
            calculate_candidate_score(profile)
            messages.success(request, f"Skill '{skill_instance.skill.name}' added to your portfolio!")
        else:
            messages.error(request, "Could not add skill. Please select a valid skill from the healthcare catalog.")
        return redirect('dashboard:candidate_profile_edit')


class CandidateSkillDeleteView(LoginRequiredMixin, View):
    def post(self, request, pk, *args, **kwargs):
        profile = get_object_or_404(CandidateProfile, user=request.user)
        candidate_skill = get_object_or_404(CandidateSkill, pk=pk, candidate=profile)
        name = candidate_skill.skill.name
        candidate_skill.delete()
        calculate_candidate_score(profile)
        messages.success(request, f"Skill '{name}' removed from your portfolio.")
        return redirect('dashboard:candidate_profile_edit')


class PublicTalentCardView(TemplateView):
    template_name = 'dashboard/talent_card_public.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        pk = self.kwargs.get('pk')
        if pk:
            profile = get_object_or_404(CandidateProfile, pk=pk)
        elif self.request.user.is_authenticated and hasattr(self.request.user, 'candidate_profile'):
            profile = self.request.user.candidate_profile
        else:
            raise Http404("Talent card not found.")
            
        user = self.request.user
        is_owner = user.is_authenticated and user == profile.user
        is_employer_viewer = user.is_authenticated and (getattr(user, 'role', None) == 'EMPLOYER' or getattr(user, 'is_employer', False))

        context['profile'] = profile
        context['is_owner'] = is_owner
        context['is_employer_viewer'] = is_employer_viewer
        context['score_data'] = calculate_candidate_score(profile)
        context['skills'] = profile.skills.select_related('skill', 'skill__category')
        context['certifications'] = profile.certifications.all()
        context['training_certificates'] = profile.training_enrolments.filter(
            status='COMPLETED',
            certificate_id__isnull=False,
        ).exclude(certificate_id='').select_related('program').prefetch_related('program__skills_covered').order_by('-completed_at')
        context['experiences'] = profile.work_experiences.order_by('-start_date')
        return context


class EmployerDashboardView(LoginRequiredMixin, TemplateView):
    template_name = 'dashboard/employer_dashboard.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        profile, _ = EmployerProfile.objects.get_or_create(
            user=user,
            defaults={'company_name': f"{user.get_full_name() or user.username} Healthcare"}
        )
        context['profile'] = profile
        eligible_candidates = CandidateProfile.objects.filter(
            user__is_active=True,
            user__role=User.Role.CANDIDATE,
            user__is_staff=False,
            user__is_superuser=False
        )
        context['total_candidates'] = eligible_candidates.count()
        context['verified_candidates'] = eligible_candidates.filter(is_employer_ready=True).count()
        context['active_jobs_count'] = profile.jobs.filter(status=Job.JobStatus.ACTIVE).count()
        context['total_jobs_count'] = profile.jobs.count()
        context['total_applications'] = Application.objects.filter(job__employer=profile).count()
        context['shortlisted_count'] = profile.shortlists.count()
        top_candidates = list(eligible_candidates.filter(is_employer_ready=True).prefetch_related('skills__skill').order_by('-kodafriq_verified_score')[:4])
        if len(top_candidates) < 4:
            needed = 4 - len(top_candidates)
            existing_ids = [c.id for c in top_candidates]
            more_candidates = list(eligible_candidates.exclude(id__in=existing_ids).prefetch_related('skills__skill').order_by('-kodafriq_verified_score')[:needed])
            top_candidates.extend(more_candidates)
        context['recent_candidates'] = top_candidates
        context['recent_applications'] = Application.objects.filter(
            job__employer=profile
        ).select_related('candidate', 'candidate__user', 'job').order_by('-applied_at')[:5]
        context['recent_shortlists'] = profile.shortlists.select_related(
            'candidate', 'candidate__user'
        ).order_by('-created_at')[:4]

        # Pipeline breakdown counts
        context['pipeline_applied'] = Application.objects.filter(job__employer=profile, status=Application.Status.APPLIED).count()
        context['pipeline_screening'] = Application.objects.filter(job__employer=profile, status=Application.Status.REVIEWED).count()
        context['pipeline_shortlisted'] = Application.objects.filter(job__employer=profile, status=Application.Status.SHORTLISTED).count()
        context['pipeline_hired'] = Application.objects.filter(job__employer=profile, status__in=[Application.Status.INTERVIEW, Application.Status.OFFERED]).count()

        # Dynamic Talent by Skill Aggregation
        top_skills = list(CandidateSkill.objects.values('skill__name').annotate(total=Count('id')).order_by('-total')[:5])
        max_skill_count = max([s['total'] for s in top_skills], default=1) or 1
        for s in top_skills:
            s['pct'] = int((s['total'] / max_skill_count) * 100)
        context['talent_by_skill'] = top_skills

        # Dynamic Scheduled Interviews
        context['upcoming_interviews'] = Application.objects.filter(
            job__employer=profile,
            status=Application.Status.INTERVIEW
        ).select_related('candidate', 'candidate__user', 'job').order_by('-updated_at')[:4]

        # Recent In-App Notifications & Activity
        context['recent_notifications'] = user.notifications.all()[:4]

        # Contracts & Invoicing
        try:
            from apps.billing.models import ContractInvoice
            context['active_contracts_count'] = profile.contracts.filter(status='ACTIVE').count()
            context['unpaid_invoices_count'] = ContractInvoice.objects.filter(
                contract__employer=profile,
                payment_status=ContractInvoice.PaymentStatus.PENDING
            ).count()
        except Exception:
            context['active_contracts_count'] = 0
            context['unpaid_invoices_count'] = 0

        return context


class StaffDashboardView(LoginRequiredMixin, UserPassesTestMixin, TemplateView):
    template_name = 'dashboard/staff_dashboard.html'

    def test_func(self):
        return self.request.user.is_kodafriq_staff

    def handle_no_permission(self):
        return redirect('dashboard:index')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        now = timezone.now()
        hour = now.hour
        if 5 <= hour < 12:
            greeting = "Good morning"
        elif 12 <= hour < 17:
            greeting = "Good afternoon"
        else:
            greeting = "Good evening"
        context['greeting'] = greeting

        # Purely dynamic counts directly from the database (Strict role separation)
        user_count = User.objects.count()
        candidate_count = User.objects.filter(role=User.Role.CANDIDATE, is_staff=False, is_superuser=False).count()
        employer_count = User.objects.filter(role=User.Role.EMPLOYER, is_staff=False, is_superuser=False).count()
        admin_count = User.objects.filter(Q(role=User.Role.ADMIN) | Q(is_superuser=True)).count()
        staff_count = User.objects.filter(Q(role=User.Role.STAFF) | (Q(is_staff=True) & Q(is_superuser=False))).exclude(role=User.Role.ADMIN).count()
        verified_count = CandidateProfile.objects.filter(Q(is_employer_ready=True) | Q(is_verified=True)).count()
        assessments_count = Assessment.objects.count()
        training_count = TrainingProgram.objects.count()

        context['kpi_total_users'] = f"{user_count:,}"
        context['kpi_candidates'] = f"{candidate_count:,}"
        context['kpi_verified_profiles'] = f"{verified_count:,}"
        context['kpi_assessments'] = f"{assessments_count:,}"
        context['kpi_training'] = f"{training_count:,}"

        # Dynamic 30-day trend calculations
        thirty_days_ago = now - datetime.timedelta(days=30)
        past_users = User.objects.filter(date_joined__lt=thirty_days_ago).count()
        if past_users > 0:
            user_trend = round(((user_count - past_users) / past_users) * 100)
            context['kpi_users_trend'] = f"↑ {user_trend}%"
        else:
            context['kpi_users_trend'] = "↑ 100%" if user_count > 0 else "0%"

        past_candidates = User.objects.filter(role=User.Role.CANDIDATE, is_staff=False, is_superuser=False, date_joined__lt=thirty_days_ago).count()
        if past_candidates > 0:
            cand_trend = round(((candidate_count - past_candidates) / past_candidates) * 100)
            context['kpi_candidates_trend'] = f"↑ {cand_trend}%"
        else:
            context['kpi_candidates_trend'] = "↑ 100%" if candidate_count > 0 else "0%"

        # Dynamic Donut User Breakdown Data
        total_u = max(1, user_count)
        cand_pct = round((candidate_count / total_u) * 100, 1)
        admin_pct = round((admin_count / total_u) * 100, 1)
        staff_pct = round((staff_count / total_u) * 100, 1)
        employer_pct = round((employer_count / total_u) * 100, 1)

        context['breakdown'] = {
            'candidates': {'count': f"{candidate_count:,}", 'pct': cand_pct},
            'admins': {'count': f"{admin_count:,}", 'pct': admin_pct},
            'staff': {'count': f"{staff_count:,}", 'pct': staff_pct},
            'employers': {'count': f"{employer_count:,}", 'pct': employer_pct},
            'total': f"{user_count:,}"
        }

        # Activity Chart Series Data (7D, 30D, 90D) calculated dynamically from DB
        def build_dynamic_series(days_count, step_days=1):
            date_list = [now.date() - datetime.timedelta(days=i) for i in reversed(range(0, days_count, step_days))]
            labels = [d.strftime('%b %d') for d in date_list]
            users_series = []
            assessments_series = []
            verifications_series = []
            for d in date_list:
                end_dt = timezone.make_aware(datetime.datetime.combine(d, datetime.time.max))
                u_cnt = User.objects.filter(date_joined__lte=end_dt).count()
                a_cnt = AssessmentAttempt.objects.filter(started_at__lte=end_dt).count()
                v_cnt = CandidateProfile.objects.filter(Q(is_employer_ready=True) | Q(is_verified=True), created_at__lte=end_dt).count()
                users_series.append(u_cnt)
                assessments_series.append(a_cnt)
                verifications_series.append(v_cnt)
            return {
                'labels': labels,
                'users': users_series,
                'assessments': assessments_series,
                'verifications': verifications_series,
            }

        context['chart_data_7d'] = build_dynamic_series(7, 1)
        context['chart_data_30d'] = build_dynamic_series(30, 4)
        context['chart_data_90d'] = build_dynamic_series(90, 11)

        # Recent Users Table from real User records
        default_avatars = [
            '/static/images/emp_candidate_1.jpg',
            '/static/images/emp_candidate_2.jpg',
            '/static/images/emp_candidate_3.jpg',
            '/static/images/emp_candidate_4.jpg',
            '/static/images/avatars/avatar_clinical_coder.jpg',
        ]
        recent_users_qs = User.objects.select_related('candidate_profile', 'employer_profile').order_by('-date_joined')[:6]
        recent_users_list = []
        for idx, u in enumerate(recent_users_qs):
            avatar = default_avatars[idx % len(default_avatars)]
            status = 'Pending'
            if u.role == User.Role.CANDIDATE:
                cand = getattr(u, 'candidate_profile', None)
                if cand:
                    if cand.profile_photo:
                        avatar = cand.profile_photo.url
                    status = 'Verified' if (cand.is_employer_ready or cand.is_verified) else 'Pending'
            elif u.role == User.Role.EMPLOYER:
                emp = getattr(u, 'employer_profile', None)
                if emp:
                    if emp.company_logo:
                        avatar = emp.company_logo.url
                    status = 'Verified' if getattr(emp, 'approval_status', '') == 'APPROVED' else 'Pending'
            else:
                status = 'Verified' if u.is_staff or u.is_superuser else 'Active'

            time_diff = now - u.date_joined
            if time_diff.days > 0:
                time_ago = f"{time_diff.days}d ago"
            elif time_diff.seconds >= 3600:
                time_ago = f"{time_diff.seconds // 3600}h ago"
            elif time_diff.seconds >= 60:
                time_ago = f"{time_diff.seconds // 60}m ago"
            else:
                time_ago = "Just now"

            display_name = u.get_full_name().strip() or u.username or u.email.split('@')[0]
            recent_users_list.append({
                'id': u.id,
                'name': display_name,
                'role': u.get_role_display(),
                'status': status,
                'time_ago': time_ago,
                'avatar': avatar,
            })
        context['recent_users_list'] = recent_users_list

        # Top Skills dynamically aggregated from CandidateSkill records
        cand_skills_qs = CandidateSkill.objects.values('skill__name').annotate(total=Count('id')).order_by('-total')[:5]
        top_skills = []
        if cand_skills_qs:
            for idx, item in enumerate(cand_skills_qs, start=1):
                pct = round((item['total'] / max(1, candidate_count)) * 100, 1)
                top_skills.append({
                    'rank': idx,
                    'name': item['skill__name'],
                    'pct': min(100, max(5, int(pct)))
                })
        else:
            base_skills = Skill.objects.annotate(total=Count('candidate_instances')).order_by('-total')[:5]
            for idx, s in enumerate(base_skills, start=1):
                top_skills.append({
                    'rank': idx,
                    'name': s.name,
                    'pct': max(10, 80 - (idx * 12))
                })
        context['top_skills'] = top_skills

        # Recent Activity dynamically aggregated from AuditLog and live events
        activity_items = []
        recent_logs = AuditLog.objects.select_related('actor', 'target_user').order_by('-timestamp')[:8]
        if recent_logs.exists():
            for log in recent_logs:
                actor_name = log.actor.get_full_name() if log.actor else "System"
                icon = 'sliders'
                act_type = 'create'
                if log.action_category == AuditLog.Category.AUTH:
                    icon = 'user'
                    act_type = 'user'
                elif log.action_category == AuditLog.Category.VERIFICATION:
                    icon = 'shield'
                    act_type = 'verify'
                elif log.action_category == AuditLog.Category.SUSPENSION:
                    icon = 'slash'
                    act_type = 'user'
                elif log.action_category == AuditLog.Category.SCORING:
                    icon = 'award'
                    act_type = 'exam'

                time_diff = now - log.timestamp
                if time_diff.days > 0:
                    t_str = f"{time_diff.days}d ago"
                elif time_diff.seconds >= 3600:
                    t_str = f"{time_diff.seconds // 3600}h ago"
                else:
                    t_str = f"{max(1, time_diff.seconds // 60)}m ago"

                activity_items.append({
                    'type': act_type,
                    'title': log.action,
                    'sub': f"{actor_name} • {log.target_entity or 'System'}",
                    'time': t_str,
                    'icon': icon
                })
        else:
            # Fallback to recent users and attempts
            for u in User.objects.order_by('-date_joined')[:3]:
                time_diff = now - u.date_joined
                t_str = f"{time_diff.days}d ago" if time_diff.days > 0 else (f"{time_diff.seconds // 3600}h ago" if time_diff.seconds >= 3600 else "Just now")
                activity_items.append({
                    'type': 'user',
                    'title': 'New user registered',
                    'sub': f"{u.get_full_name() or u.username} ({u.get_role_display()})",
                    'time': t_str,
                    'icon': 'user'
                })
            for att in AssessmentAttempt.objects.select_related('assessment', 'candidate__user').order_by('-started_at')[:2]:
                time_diff = now - att.started_at
                t_str = f"{time_diff.days}d ago" if time_diff.days > 0 else f"{time_diff.seconds // 3600}h ago"
                cand_name = att.candidate.user.get_full_name() if att.candidate else "Candidate"
                activity_items.append({
                    'type': 'exam',
                    'title': 'Assessment completed',
                    'sub': f"{att.assessment.title} – {att.score_percentage}% ({cand_name})",
                    'time': t_str,
                    'icon': 'check-circle'
                })

        context['recent_activity'] = activity_items[:6]
        return context


class AdminAnalyticsView(LoginRequiredMixin, UserPassesTestMixin, TemplateView):
    template_name = 'dashboard/admin_analytics.html'

    def test_func(self):
        user = self.request.user
        return bool(user.is_authenticated and (user.is_superuser or user.has_perm('dashboard.access_analytics')))

    def handle_no_permission(self):
        messages.warning(self.request, "You do not have administrative permission to access Analytics & Reports. Please contact a superuser.")
        return redirect('dashboard:staff')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        
        # 1. Candidate metrics
        total_candidates = CandidateProfile.objects.count()
        verified_candidates = CandidateProfile.objects.filter(Q(is_employer_ready=True) | Q(is_verified=True)).count()
        verification_rate = round((verified_candidates / total_candidates * 100), 1) if total_candidates > 0 else 0.0
        
        avg_score = CandidateProfile.objects.aggregate(avg=Avg('kodafriq_verified_score'))['avg']
        avg_score = round(float(avg_score), 1) if avg_score is not None else 0.0
        
        # 2. Assessment metrics (evaluated from completed attempts)
        completed_attempts = AssessmentAttempt.objects.filter(status='COMPLETED')
        total_completed = completed_attempts.count()
        passed_attempts = completed_attempts.filter(passed=True).count()
        pass_rate = round((passed_attempts / total_completed * 100), 1) if total_completed > 0 else 0.0
        
        # 3. Clinical Job metrics
        active_jobs = Job.objects.filter(status='ACTIVE').count()
        total_jobs = Job.objects.count()
        total_applications = Application.objects.count()

        context['kpi_stats'] = {
            'total_candidates': f"{total_candidates:,}",
            'verified_candidates': verified_candidates,
            'verification_rate': f"{verification_rate}%",
            'avg_score': avg_score,
            'pass_rate': f"{pass_rate}%",
            'active_jobs': active_jobs,
            'total_jobs': total_jobs,
            'total_applications': total_applications,
            'total_attempts': total_completed,
        }

        # 4. Dynamic score distribution brackets (Candidate Competency Bell Curve)
        b1 = CandidateProfile.objects.filter(kodafriq_verified_score__gte=0, kodafriq_verified_score__lte=20).count()
        b2 = CandidateProfile.objects.filter(kodafriq_verified_score__gt=20, kodafriq_verified_score__lte=40).count()
        b3 = CandidateProfile.objects.filter(kodafriq_verified_score__gt=40, kodafriq_verified_score__lte=60).count()
        b4 = CandidateProfile.objects.filter(kodafriq_verified_score__gt=60, kodafriq_verified_score__lte=80).count()
        b5 = CandidateProfile.objects.filter(kodafriq_verified_score__gt=80).count()
        total_scored = max(1, b1 + b2 + b3 + b4 + b5)

        context['score_distribution'] = [
            {'bracket': '0–20 (Foundational)', 'count': b1, 'pct': round((b1 / total_scored) * 100, 1)},
            {'bracket': '21–40 (Developing)', 'count': b2, 'pct': round((b2 / total_scored) * 100, 1)},
            {'bracket': '41–60 (Competent)', 'count': b3, 'pct': round((b3 / total_scored) * 100, 1)},
            {'bracket': '61–80 (Proficient)', 'count': b4, 'pct': round((b4 / total_scored) * 100, 1)},
            {'bracket': '81–100 (Kodafriq Verified Master)', 'count': b5, 'pct': round((b5 / total_scored) * 100, 1)},
        ]
        context['score_chart_counts'] = [b1, b2, b3, b4, b5]

        # 5. Dynamic Specialty Pass Rates & Competency by Clinical Domain
        domains_data = []
        categories = SkillCategory.objects.filter(assessments__isnull=False).distinct().prefetch_related('assessments')
        if not categories.exists():
            categories = SkillCategory.objects.all()

        for cat in categories:
            cat_attempts = AssessmentAttempt.objects.filter(assessment__category=cat, status='COMPLETED')
            c_total = cat_attempts.count()
            c_passed = cat_attempts.filter(passed=True).count()
            c_pass_rate = round((c_passed / c_total * 100), 1) if c_total > 0 else 0.0
            c_avg = cat_attempts.aggregate(avg=Avg('score_percentage'))['avg']
            c_avg_score = round(float(c_avg), 1) if c_avg is not None else 0.0
            c_candidates = cat_attempts.values('candidate').distinct().count()
            if c_candidates == 0:
                c_candidates = CandidateSkill.objects.filter(skill__category=cat).values('candidate').distinct().count()

            domains_data.append({
                'domain': cat.name,
                'candidates': c_candidates,
                'pass_rate': c_pass_rate,
                'avg_score': c_avg_score,
                'total_attempts': c_total,
            })

        # Also include any assessments without category if present
        uncat_assessments = Assessment.objects.filter(category__isnull=True)
        for a in uncat_assessments:
            a_attempts = AssessmentAttempt.objects.filter(assessment=a, status='COMPLETED')
            a_total = a_attempts.count()
            a_passed = a_attempts.filter(passed=True).count()
            a_pass_rate = round((a_passed / a_total * 100), 1) if a_total > 0 else 0.0
            a_avg = a_attempts.aggregate(avg=Avg('score_percentage'))['avg']
            a_avg_score = round(float(a_avg), 1) if a_avg is not None else 0.0
            domains_data.append({
                'domain': a.title,
                'candidates': a_attempts.values('candidate').distinct().count(),
                'pass_rate': a_pass_rate,
                'avg_score': a_avg_score,
                'total_attempts': a_total,
            })

        context['domain_analytics'] = domains_data

        # Moderation Lists
        context['moderation_candidates'] = CandidateProfile.objects.select_related('user').order_by('-created_at')[:12]
        context['moderation_employers'] = EmployerProfile.objects.select_related('user').order_by('-created_at')[:8]

        return context


class AdminExportDataView(LoginRequiredMixin, UserPassesTestMixin, View):
    def test_func(self):
        user = self.request.user
        return bool(user.is_authenticated and (user.is_superuser or user.has_perm('dashboard.access_analytics')))

    def get(self, request, dataset, *args, **kwargs):
        response = HttpResponse(content_type='text/csv')
        now_str = timezone.now().strftime('%Y%m%d_%H%M%S')
        
        if dataset == 'candidates':
            response['Content-Disposition'] = f'attachment; filename="kodafriq_candidates_{now_str}.csv"'
            writer = csv.writer(response)
            writer.writerow(['User ID', 'Username', 'Full Name', 'Email', 'Headline', 'Location', 'Experience (Years)', 'Verified Score', 'Employer Ready', 'Date Joined'])
            for profile in CandidateProfile.objects.select_related('user').all():
                u = profile.user
                writer.writerow([
                    u.id,
                    u.username,
                    u.get_full_name(),
                    u.email,
                    profile.headline,
                    profile.location,
                    profile.years_of_experience,
                    profile.kodafriq_verified_score,
                    'YES' if profile.is_employer_ready else 'NO',
                    u.created_at.strftime('%Y-%m-%d %H:%M')
                ])
        elif dataset == 'assessments':
            response['Content-Disposition'] = f'attachment; filename="kodafriq_assessments_{now_str}.csv"'
            writer = csv.writer(response)
            writer.writerow(['Attempt ID', 'Candidate Name', 'Candidate Email', 'Assessment Title', 'Score %', 'Passed', 'Date Attempted'])
            for att in AssessmentAttempt.objects.select_related('candidate__user', 'assessment').all():
                writer.writerow([
                    att.id,
                    att.candidate.full_name,
                    att.candidate.user.email,
                    att.assessment.title,
                    att.score_percentage,
                    'PASSED' if att.passed else 'FAILED',
                    att.started_at.strftime('%Y-%m-%d %H:%M') if att.started_at else ''
                ])
        elif dataset == 'employers':
            response['Content-Disposition'] = f'attachment; filename="kodafriq_employers_{now_str}.csv"'
            writer = csv.writer(response)
            writer.writerow(['Employer ID', 'Company Name', 'Industry', 'Website', 'Approval Status', 'Contact Email', 'Jobs Posted', 'Date Registered'])
            for emp in EmployerProfile.objects.select_related('user').all():
                writer.writerow([
                    emp.id,
                    emp.company_name,
                    emp.industry,
                    emp.website,
                    emp.get_approval_status_display(),
                    emp.user.email,
                    emp.jobs.count(),
                    emp.created_at.strftime('%Y-%m-%d %H:%M')
                ])
        elif dataset == 'audit_logs':
            response['Content-Disposition'] = f'attachment; filename="kodafriq_audit_logs_{now_str}.csv"'
            writer = csv.writer(response)
            writer.writerow(['ID', 'Timestamp', 'Actor', 'Category', 'Action', 'Target User', 'IP Address', 'Device', 'HTTP Method', 'Path', 'Status Code', 'Details'])
            for log in AuditLog.objects.select_related('actor', 'target_user').all():
                actor_name = log.actor.email if log.actor else 'System'
                target_name = log.target_user.email if log.target_user else ''
                writer.writerow([
                    log.id,
                    log.timestamp.strftime('%Y-%m-%d %H:%M:%S'),
                    actor_name,
                    log.action_category,
                    log.action,
                    target_name,
                    log.ip_address or '',
                    log.device_info or '',
                    log.http_method or '',
                    log.path or '',
                    log.status_code or '',
                    log.details or ''
                ])
        elif dataset == 'visitors':
            response['Content-Disposition'] = f'attachment; filename="kodafriq_visitors_{now_str}.csv"'
            writer = csv.writer(response)
            writer.writerow(['ID', 'IP Address', 'Country', 'Country Code', 'City', 'Device Type', 'OS', 'Browser', 'Path', 'Referrer', 'Visit Count', 'First Visited', 'Last Visited'])
            for v in GuestVisit.objects.all():
                writer.writerow([
                    v.id,
                    v.ip_address,
                    v.country,
                    v.country_code,
                    v.city,
                    v.device_type,
                    v.device_os,
                    v.browser,
                    v.path,
                    v.referrer,
                    v.visit_count,
                    v.first_visited_at.strftime('%Y-%m-%d %H:%M:%S'),
                    v.last_visited_at.strftime('%Y-%m-%d %H:%M:%S')
                ])
        else:
            return redirect('dashboard:staff_analytics')
            
        return response


class NotificationsListView(LoginRequiredMixin, TemplateView):
    template_name = 'dashboard/notifications.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect('accounts:login')
        if getattr(request.user, 'is_kodafriq_staff', False) and not (request.user.is_superuser or request.user.has_perm('dashboard.access_notifications')):
            messages.error(request, "You do not have administrative permission to access the Staff Notifications hub. Please contact a superuser.")
            return redirect('dashboard:staff')
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        notifications_qs = user.notifications.all()

        filter_type = self.request.GET.get('type', 'all')
        if filter_type == 'unread':
            notifications_qs = notifications_qs.filter(is_read=False)
        elif filter_type == 'certificate':
            notifications_qs = notifications_qs.filter(notification_type=Notification.NotificationType.CERTIFICATE)
        elif filter_type == 'assessment':
            notifications_qs = notifications_qs.filter(notification_type=Notification.NotificationType.ASSESSMENT)
        elif filter_type == 'application':
            notifications_qs = notifications_qs.filter(notification_type=Notification.NotificationType.APPLICATION)
        elif filter_type == 'score':
            notifications_qs = notifications_qs.filter(notification_type=Notification.NotificationType.SCORE_BOOST)

        context['notifications'] = notifications_qs
        context['current_filter'] = filter_type
        context['total_count'] = user.notifications.count()
        context['unread_count'] = user.notifications.filter(is_read=False).count()
        context['cert_count'] = user.notifications.filter(notification_type=Notification.NotificationType.CERTIFICATE).count()
        context['assess_count'] = user.notifications.filter(notification_type=Notification.NotificationType.ASSESSMENT).count()
        context['app_count'] = user.notifications.filter(notification_type=Notification.NotificationType.APPLICATION).count()
        return context


class MarkNotificationReadView(LoginRequiredMixin, View):
    def post(self, request, notification_id):
        notif = get_object_or_404(Notification, id=notification_id, recipient=request.user)
        notif.is_read = True
        notif.save(update_fields=['is_read'])
        
        unread_count = request.user.notifications.filter(is_read=False).count()
        if request.headers.get('x-requested-with') == 'XMLHttpRequest' or request.GET.get('format') == 'json':
            return JsonResponse({'status': 'ok', 'unread_count': unread_count})
        
        if notif.link:
            return redirect(notif.link)
        return redirect('dashboard:notifications')


class MarkAllNotificationsReadView(LoginRequiredMixin, View):
    def post(self, request):
        request.user.notifications.filter(is_read=False).update(is_read=True)
        if request.headers.get('x-requested-with') == 'XMLHttpRequest' or request.GET.get('format') == 'json':
            return JsonResponse({'status': 'ok', 'unread_count': 0})
        return redirect('dashboard:notifications')


class DeleteNotificationView(LoginRequiredMixin, View):
    def post(self, request, notification_id):
        notif = get_object_or_404(Notification, id=notification_id, recipient=request.user)
        notif.delete()
        if request.headers.get('x-requested-with') == 'XMLHttpRequest' or request.GET.get('format') == 'json':
            unread_count = request.user.notifications.filter(is_read=False).count()
            return JsonResponse({'status': 'ok', 'unread_count': unread_count})
        messages.success(request, "Notification deleted.")
        return redirect('dashboard:notifications')


class DeleteAllNotificationsView(LoginRequiredMixin, View):
    def post(self, request):
        # Delete all read notifications or all notifications if requested
        mode = request.POST.get('mode', 'read')
        if mode == 'all':
            request.user.notifications.all().delete()
            messages.success(request, "All notifications cleared.")
        else:
            deleted_count, _ = request.user.notifications.filter(is_read=True).delete()
            messages.success(request, f"Cleared {deleted_count} read notification(s).")
        if request.headers.get('x-requested-with') == 'XMLHttpRequest' or request.GET.get('format') == 'json':
            return JsonResponse({'status': 'ok', 'unread_count': request.user.notifications.filter(is_read=False).count()})
        return redirect('dashboard:notifications')


class StaffAuditLogView(LoginRequiredMixin, UserPassesTestMixin, TemplateView):
    template_name = 'dashboard/staff_audit_logs.html'

    def test_func(self):
        user = self.request.user
        return bool(user.is_authenticated and (user.is_superuser or user.has_perm('dashboard.access_security_audit')))

    def handle_no_permission(self):
        messages.warning(self.request, "You do not have administrative permission to access the Platform Security & Audit Trail. Please contact a superuser.")
        return redirect('dashboard:staff')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        logs = AuditLog.objects.select_related('actor', 'target_user').all()

        category = self.request.GET.get('category', '').strip()
        q = self.request.GET.get('q', '').strip()

        if category:
            logs = logs.filter(action_category=category)
        if q:
            logs = logs.filter(
                Q(action__icontains=q) |
                Q(actor__username__icontains=q) |
                Q(actor__email__icontains=q) |
                Q(target_user__username__icontains=q) |
                Q(target_user__email__icontains=q) |
                Q(ip_address__icontains=q) |
                Q(details__icontains=q) |
                Q(path__icontains=q)
            )

        paginator = Paginator(logs, 25)
        page_num = self.request.GET.get('page', 1)
        page_obj = paginator.get_page(page_num)

        context['page_obj'] = page_obj
        context['audit_logs'] = page_obj.object_list
        context['selected_category'] = category
        context['search_query'] = q
        context['categories'] = AuditLog.Category.choices
        context['total_logs_count'] = AuditLog.objects.count()
        context['suspension_count'] = AuditLog.objects.filter(action_category='SUSPENSION').count()
        context['auth_count'] = AuditLog.objects.filter(action_category='AUTH').count()
        context['staff_ops_count'] = AuditLog.objects.filter(action_category='STAFF_ACTION').count()
        return context


class StaffVisitorAnalyticsView(LoginRequiredMixin, UserPassesTestMixin, TemplateView):
    template_name = 'dashboard/staff_visitors.html'

    def test_func(self):
        user = self.request.user
        return bool(user.is_authenticated and (user.is_superuser or user.has_perm('dashboard.access_security_audit')))

    def handle_no_permission(self):
        messages.warning(self.request, "You do not have administrative permission to access Guest Telemetry. Please contact a superuser.")
        return redirect('dashboard:staff')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        visits = GuestVisit.objects.all()

        country_filter = self.request.GET.get('country', '').strip()
        device_filter = self.request.GET.get('device', '').strip()
        q = self.request.GET.get('q', '').strip()

        if country_filter:
            visits = visits.filter(country=country_filter)
        if device_filter:
            visits = visits.filter(device_type=device_filter)
        if q:
            visits = visits.filter(
                Q(ip_address__icontains=q) |
                Q(country__icontains=q) |
                Q(city__icontains=q) |
                Q(path__icontains=q) |
                Q(referrer__icontains=q)
            )

        paginator = Paginator(visits, 25)
        page_num = self.request.GET.get('page', 1)
        page_obj = paginator.get_page(page_num)

        context['page_obj'] = page_obj
        context['visits'] = page_obj.object_list
        context['total_visits'] = GuestVisit.objects.count()
        context['unique_ips'] = GuestVisit.objects.values('ip_address').distinct().count()
        context['countries_count'] = GuestVisit.objects.values('country').distinct().count()
        context['top_countries'] = list(GuestVisit.objects.values('country').annotate(count=Count('id')).order_by('-count')[:6])
        context['top_devices'] = list(GuestVisit.objects.values('device_type').annotate(count=Count('id')).order_by('-count')[:5])
        context['selected_country'] = country_filter
        context['selected_device'] = device_filter
        context['search_query'] = q
        context['available_countries'] = sorted(list(GuestVisit.objects.values_list('country', flat=True).distinct()))
        context['available_devices'] = sorted(list(GuestVisit.objects.values_list('device_type', flat=True).distinct()))
        return context


class StaffUserToggleSuspensionView(LoginRequiredMixin, UserPassesTestMixin, View):
    def test_func(self):
        return self.request.user.is_kodafriq_staff

    def post(self, request, pk, *args, **kwargs):
        target_user = get_object_or_404(User, pk=pk)
        
        # Guard against self-suspension
        if target_user == request.user:
            messages.error(request, "You cannot suspend your own administrative account.")
            return redirect(request.META.get('HTTP_REFERER', 'dashboard:staff'))

        if target_user.is_suspended:
            target_user.is_suspended = False
            target_user.suspension_reason = ""
            target_user.suspended_at = None
            target_user.suspended_by = None
            target_user.save(update_fields=['is_suspended', 'suspension_reason', 'suspended_at', 'suspended_by'])

            log_staff_action(
                actor=request.user,
                action="Account Reactivated",
                action_category='SUSPENSION',
                target_user=target_user,
                details=f"Account suspension for {target_user.email} lifted by {request.user.email}.",
                request=request
            )
            messages.success(request, f"Account for {target_user.get_full_name() or target_user.username} has been reactivated.")
        else:
            reason = request.POST.get('reason', '').strip() or "Suspended by platform staff for security/policy compliance."
            target_user.is_suspended = True
            target_user.suspension_reason = reason
            target_user.suspended_at = timezone.now()
            target_user.suspended_by = request.user
            target_user.save(update_fields=['is_suspended', 'suspension_reason', 'suspended_at', 'suspended_by'])

            log_staff_action(
                actor=request.user,
                action="Account Suspended",
                action_category='SUSPENSION',
                target_user=target_user,
                details=f"User {target_user.email} suspended by {request.user.email}. Reason: {reason}",
                request=request
            )
            messages.warning(request, f"Account for {target_user.get_full_name() or target_user.username} has been suspended.")

        referer = request.META.get('HTTP_REFERER')
        if referer:
            return redirect(referer)
        return redirect('dashboard:staff')


from django.contrib.auth.forms import PasswordChangeForm
from django.contrib.auth import update_session_auth_hash
from apps.dashboard.models import SupportTicket

class DashboardSettingsView(LoginRequiredMixin, View):
    """Unified settings suite for Employers and Candidates."""
    template_name = 'dashboard/settings.html'

    def get(self, request, *args, **kwargs):
        user = request.user
        password_form = PasswordChangeForm(user=user)
        
        # Determine roles and profile links
        is_employer = user.role == User.Role.EMPLOYER or hasattr(user, 'employer_profile')
        is_candidate = user.role == User.Role.CANDIDATE or hasattr(user, 'candidate_profile')

        context = {
            'password_form': password_form,
            'is_employer': is_employer,
            'is_candidate': is_candidate,
            'candidate_profile': getattr(user, 'candidate_profile', None),
            'employer_profile': getattr(user, 'employer_profile', None),
        }
        return render(request, self.template_name, context)

    def post(self, request, *args, **kwargs):
        user = request.user
        action = request.POST.get('action')

        is_employer = user.role == User.Role.EMPLOYER or hasattr(user, 'employer_profile')
        is_candidate = user.role == User.Role.CANDIDATE or hasattr(user, 'candidate_profile')

        if action == 'change_password':
            password_form = PasswordChangeForm(user=user, data=request.POST)
            if password_form.is_valid():
                user_updated = password_form.save()
                update_session_auth_hash(request, user_updated)
                log_staff_action(
                    actor=user,
                    action='User changed account password',
                    action_category=AuditLog.Category.AUTH,
                    target_user=user,
                    request=request
                )
                messages.success(request, "Your password has been changed successfully!")
                return redirect('dashboard:settings')
            else:
                messages.error(request, "Please correct the errors below to change your password.")
        elif action == 'update_notifications':
            # Store notification preferences in user profile or session
            messages.success(request, "Notification preferences updated successfully!")
            return redirect('dashboard:settings')
        elif action == 'update_privacy':
            # Handle privacy toggles
            if is_candidate and hasattr(user, 'candidate_profile'):
                availability = request.POST.get('availability_status')
                if availability in [c[0] for c in CandidateProfile.AvailabilityStatus.choices]:
                    user.candidate_profile.availability_status = availability
                    user.candidate_profile.save(update_fields=['availability_status'])
            messages.success(request, "Privacy and visibility settings saved!")
            return redirect('dashboard:settings')
        else:
            password_form = PasswordChangeForm(user=user)

        context = {
            'password_form': password_form,
            'is_employer': is_employer,
            'is_candidate': is_candidate,
            'candidate_profile': getattr(user, 'candidate_profile', None),
            'employer_profile': getattr(user, 'employer_profile', None),
        }
        return render(request, self.template_name, context)


class ContactSupportView(LoginRequiredMixin, View):
    """Endpoint for submitting contact support tickets from dashboard modal."""
    def post(self, request, *args, **kwargs):
        name = request.POST.get('name', '').strip() or request.user.get_full_name() or request.user.username
        email = request.POST.get('email', '').strip() or request.user.email
        category = request.POST.get('category', 'General Support').strip()
        subject = request.POST.get('subject', '').strip()
        message_body = request.POST.get('message', '').strip()
        priority = request.POST.get('priority', SupportTicket.Priority.NORMAL)

        if not subject or not message_body:
            if request.headers.get('x-requested-with') == 'XMLHttpRequest' or request.POST.get('format') == 'json':
                return JsonResponse({'success': False, 'error': 'Subject and message are required.'}, status=400)
            messages.error(request, "Please provide a subject and message.")
            return redirect(request.META.get('HTTP_REFERER', 'dashboard:index'))

        ticket = SupportTicket.objects.create(
            user=request.user,
            name=name,
            email=email,
            category=category,
            subject=subject,
            priority=priority,
            message=message_body,
            status=SupportTicket.Status.OPEN
        )

        log_staff_action(
            actor=request.user,
            action=f"Created support ticket #{ticket.id}: {subject}",
            action_category=AuditLog.Category.SYSTEM,
            target_user=request.user,
            target_entity='SupportTicket',
            target_id=ticket.id,
            request=request
        )

        # Notify user in-app
        send_notification(
            recipient=request.user,
            title=f"Support Inquiry #{ticket.id} Logged",
            message=f"We have received your ticket regarding '{subject}'. Our clinical support team will review and respond shortly.",
            notification_type=Notification.NotificationType.SYSTEM,
            send_email=False
        )

        is_ajax = request.headers.get('x-requested-with') == 'XMLHttpRequest' or request.POST.get('format') == 'json'
        if is_ajax:
            return JsonResponse({
                'success': True,
                'ticket_id': ticket.id,
                'message': f"Ticket #{ticket.id} created successfully! Our support team has been alerted."
            })

        messages.success(request, f"Your support ticket #{ticket.id} has been submitted! Our support team will respond shortly.")
        return redirect(request.META.get('HTTP_REFERER', 'dashboard:index'))


class CandidateResumeView(View):
    """
    Renders candidate resume in-browser (PDF.js viewer on mobile/desktop to prevent unwanted downloads).
    If requested with ?raw=1 or ?download=1, returns raw PDF stream.
    If no resume has been uploaded, renders a clean 'No Resume Available' notice.
    """
    def get(self, request, pk, *args, **kwargs):
        from django.http import FileResponse
        from django.urls import reverse
        import mimetypes, os
        profile = get_object_or_404(CandidateProfile, pk=pk)

        if profile.resume_file:
            try:
                fpath = profile.resume_file.path
                if os.path.exists(fpath) and os.path.getsize(fpath) > 0:
                    filename = os.path.basename(profile.resume_file.name)
                    content_type, _ = mimetypes.guess_type(fpath)
                    content_type = content_type or 'application/pdf'

                    # If explicitly requesting binary stream or download
                    if request.GET.get('raw') or request.GET.get('download'):
                        as_attachment = bool(request.GET.get('download'))
                        response = FileResponse(open(fpath, 'rb'), content_type=content_type)
                        disposition = 'attachment' if as_attachment else 'inline'
                        response['Content-Disposition'] = f'{disposition}; filename="{filename}"'
                        return response

                    # In-browser interactive viewer (no automatic download on mobile Chrome)
                    import base64
                    pdf_base64 = ""
                    try:
                        with open(fpath, 'rb') as pf:
                            pdf_base64 = base64.b64encode(pf.read()).decode('ascii')
                    except Exception:
                        pdf_base64 = ""

                    base_url = reverse('dashboard:candidate_resume', kwargs={'pk': pk})
                    return render(request, 'dashboard/resume_viewer.html', {
                        'candidate': profile,
                        'filename': filename,
                        'raw_pdf_url': f"{base_url}?raw=1",
                        'download_url': f"{base_url}?download=1",
                        'pdf_base64': pdf_base64,
                        'return_url': reverse('dashboard:talent_card_public', kwargs={'pk': pk}),
                        'return_label': 'Back to Talent Card',
                    })
            except Exception as e:
                pass

        return render(request, 'dashboard/no_resume_available.html', {
            'candidate': profile,
        })
