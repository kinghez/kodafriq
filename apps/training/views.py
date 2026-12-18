import os
import uuid
import json
import csv
import logging
from decimal import Decimal
from django.urls import reverse
from django.shortcuts import render, get_object_or_404, redirect
from django.views import View
from django.views.generic import ListView, DetailView, TemplateView
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.contrib import messages
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.db.models import Q, F, Sum, Count
from django.db.models.functions import TruncDate
from django.db import transaction
from django.http import JsonResponse, HttpResponse, HttpResponseForbidden
from django.views.decorators.http import require_POST
from django.core.files.storage import default_storage
from django.views.decorators.csrf import csrf_exempt
from django.utils.decorators import method_decorator

from apps.accounts.models import User, CandidateProfile
from apps.skills.models import Skill, SkillCategory
from apps.dashboard.models import Notification, send_notification
from apps.scoring.services import calculate_candidate_score
from apps.billing.models import PaymentGatewayConfig

from .models import (
    TrainingProgram, ProgramModule, ModuleLesson, LessonProgress, TrainingEnrolment, ModuleProgress,
    CertificateTemplateConfig, TrainingMaterial, TrainingCoupon,
    CouponRedemption, ModuleQuizQuestion, ModuleQuizOption, ModuleQuizAttempt,
    TrainingPayment
)
from .services import (
    convert_to_ghs,
    verify_training_payment_with_gateway,
    activate_paid_training_payment,
    complete_free_or_100_coupon_enrolment,
)

logger = logging.getLogger(__name__)


class TrainingProgramListView(ListView):
    model = TrainingProgram
    template_name = 'training/program_list.html'
    context_object_name = 'programs'

    def get_queryset(self):
        qs = TrainingProgram.objects.filter(is_active=True).prefetch_related('modules', 'skills_covered')
        q = self.request.GET.get('q', '').strip()
        if q:
            qs = qs.filter(Q(title__icontains=q) | Q(description__icontains=q) | Q(instructor__icontains=q))

        skill_id = self.request.GET.get('skill')
        if skill_id:
            qs = qs.filter(skills_covered__id=skill_id)

        return list(qs.order_by('id'))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        programs = context['programs']
        completed_count = 0
        in_progress_count = 0

        if user.is_authenticated and user.role == User.Role.CANDIDATE:
            profile = getattr(user, 'candidate_profile', None)
            if profile:
                user_enrolments = TrainingEnrolment.objects.filter(
                    candidate=profile
                ).exclude(status=TrainingEnrolment.EnrolmentStatus.DROPPED).select_related('program').prefetch_related('module_progresses')
                enrolments_map = {e.program_id: e for e in user_enrolments}

                for p in programs:
                    enr = enrolments_map.get(p.id)
                    p.user_enrolment = enr
                    if enr:
                        if enr.status == TrainingEnrolment.EnrolmentStatus.COMPLETED:
                            completed_count += 1
                        elif enr.status == TrainingEnrolment.EnrolmentStatus.IN_PROGRESS:
                            in_progress_count += 1
            else:
                for p in programs:
                    p.user_enrolment = None
        else:
            for p in programs:
                p.user_enrolment = None

        context.update({
            'completed_count': completed_count,
            'in_progress_count': in_progress_count,
            'skills': Skill.objects.filter(training_programs__isnull=False).distinct(),
            'current_q': self.request.GET.get('q', ''),
            'current_skill': self.request.GET.get('skill', ''),
        })
        return context


class TrainingProgramDetailView(DetailView):
    model = TrainingProgram
    template_name = 'training/program_detail.html'
    context_object_name = 'program'

    def get_queryset(self):
        return TrainingProgram.objects.filter(is_active=True).prefetch_related('modules', 'skills_covered', 'creator')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        program = self.object
        user = self.request.user
        enrolment = None

        if user.is_authenticated and user.role == User.Role.CANDIDATE:
            profile = getattr(user, 'candidate_profile', None)
            if profile:
                enrolment = TrainingEnrolment.objects.filter(
                    candidate=profile, program=program
                ).exclude(status=TrainingEnrolment.EnrolmentStatus.DROPPED).prefetch_related('module_progresses').first()

        modules = list(program.modules.all().order_by('order'))
        if enrolment:
            progress_map = {mp.module_id: mp.is_completed for mp in enrolment.module_progresses.all()}
            for m in modules:
                m.is_completed = progress_map.get(m.id, False)

        gateway_cfg = PaymentGatewayConfig.get_active()
        ordered_gateways = gateway_cfg.get_ordered_active_gateways()
        amount_ghs = convert_to_ghs(program.price, program.currency) if program.is_paid else Decimal('0.00')

        context.update({
            'enrolment': enrolment,
            'modules': modules,
            'skills': program.skills_covered.all(),
            'gateway_cfg': gateway_cfg,
            'payment_available': bool(ordered_gateways),
            'primary_gateway': ordered_gateways[0] if ordered_gateways else '',
            'amount_ghs': amount_ghs,
            'amount_kobo': int((amount_ghs * Decimal('100.00')).quantize(Decimal('1'))),
        })
        return context


class ValidateCouponView(LoginRequiredMixin, View):
    """
    AJAX endpoint to validate promotional coupon codes in real-time.
    """
    def post(self, request, pk, *args, **kwargs):
        program = get_object_or_404(TrainingProgram, pk=pk, is_active=True)
        code = request.POST.get('code', '').strip().upper()
        if not code:
            return JsonResponse({'valid': False, 'message': 'Please enter a coupon promo code.'})

        coupon = TrainingCoupon.objects.filter(code=code).first()
        if not coupon:
            return JsonResponse({'valid': False, 'message': f"Promotional code '{code}' is not valid or unrecognized."})

        profile = getattr(request.user, 'candidate_profile', None)
        is_valid, msg, discount_amount, final_price = coupon.validate_for_candidate(program, profile)

        if not is_valid:
            return JsonResponse({'valid': False, 'message': msg})

        is_free_after_discount = (final_price <= Decimal('0.00'))
        final_price_ghs = convert_to_ghs(final_price, program.currency)
        return JsonResponse({
            'valid': True,
            'code': coupon.code,
            'message': f"Promotional code '{coupon.code}' applied successfully!",
            'discount_type': coupon.discount_type,
            'discount_value': str(coupon.discount_value),
            'discount_amount': f"{discount_amount:.2f}",
            'final_price': f"{final_price:.2f}",
            'final_price_ghs': f"{final_price_ghs:.2f}",
            'currency': program.currency,
            'is_100_percent_free': is_free_after_discount
        })


class TrainingCheckoutPageView(LoginRequiredMixin, View):
    """
    Unified course checkout page showing order summary, optional coupon discount,
    and a single Pay CTA without exposing gateway selection options to candidates.
    """
    template_name = 'training/program_checkout.html'

    def get(self, request, pk):
        program = get_object_or_404(TrainingProgram, pk=pk, is_active=True)
        user = request.user

        if user.role != User.Role.CANDIDATE:
            messages.warning(request, "Only registered healthcare candidates can enroll in accredited programs.")
            return redirect('training:detail', pk=program.pk)

        profile, _ = CandidateProfile.objects.get_or_create(user=user)
        existing = TrainingEnrolment.objects.filter(
            candidate=profile, program=program
        ).exclude(status=TrainingEnrolment.EnrolmentStatus.DROPPED).first()
        if existing:
            messages.info(request, f"You are already enrolled in {program.title}.")
            return redirect('training:learn', enrolment_id=existing.id)

        if not program.is_paid:
            return redirect('training:detail', pk=program.pk)

        coupon_code = request.GET.get('coupon', '').strip().upper()
        gross_price = program.price
        discount_amount = Decimal('0.00')
        final_price = gross_price
        coupon_obj = None
        coupon_valid = False
        coupon_message = ''

        if coupon_code:
            coupon = TrainingCoupon.objects.filter(code=coupon_code).first()
            if not coupon:
                coupon_message = f"Promotional code '{coupon_code}' is not valid or unrecognized."
            else:
                is_valid, msg, disc, fin = coupon.validate_for_candidate(program, profile)
                if is_valid:
                    coupon_obj = coupon
                    coupon_valid = True
                    discount_amount = disc
                    final_price = fin
                    coupon_message = f"Promotional code '{coupon.code}' applied successfully!"
                else:
                    coupon_message = msg

        gateway_cfg = PaymentGatewayConfig.get_active()
        ordered_gateways = gateway_cfg.get_ordered_active_gateways()
        final_price_ghs = convert_to_ghs(final_price, program.currency)

        context = {
            'program': program,
            'gross_price': gross_price,
            'discount_amount': discount_amount,
            'final_price': final_price,
            'final_price_ghs': final_price_ghs,
            'is_100_percent_free': final_price <= Decimal('0.00'),
            'coupon_code': coupon_obj.code if coupon_obj else coupon_code,
            'coupon_valid': coupon_valid,
            'coupon_message': coupon_message,
            'payment_available': bool(ordered_gateways),
            'primary_gateway': ordered_gateways[0] if ordered_gateways else '',
            'modules_count': program.modules.count(),
        }
        return render(request, self.template_name, context)


class TrainingCheckoutInitiateView(LoginRequiredMixin, View):
    """
    Prepares a paid course enrollment transaction using the system's active payment
    gateways automatically (trying the default gateway first and automatically failing
    over to the secondary active gateway if initialization fails).
    """
    def post(self, request, pk):
        program = get_object_or_404(TrainingProgram, pk=pk, is_active=True)
        user = request.user

        if user.role != User.Role.CANDIDATE:
            return JsonResponse({'status': 'error', 'message': 'Only registered candidates can enroll.'}, status=403)

        profile, _ = CandidateProfile.objects.get_or_create(user=user)
        existing = TrainingEnrolment.objects.filter(
            candidate=profile, program=program
        ).exclude(status=TrainingEnrolment.EnrolmentStatus.DROPPED).first()
        if existing:
            return JsonResponse({'status': 'error', 'message': 'You are already enrolled in this program.'}, status=400)

        try:
            if request.content_type == 'application/json':
                payload = json.loads(request.body.decode('utf-8'))
            else:
                payload = request.POST.dict()
        except Exception:
            payload = {}

        coupon_code = payload.get('coupon_code', '').strip().upper()
        gross_price = program.price if program.is_paid else Decimal('0.00')
        discount_amount = Decimal('0.00')
        final_price = gross_price
        coupon_obj = None

        if coupon_code:
            coupon = TrainingCoupon.objects.filter(code=coupon_code).first()
            if not coupon:
                return JsonResponse({'status': 'error', 'message': f"Promotional code '{coupon_code}' is invalid."}, status=400)
            is_valid, err_msg, disc, fin = coupon.validate_for_candidate(program, profile)
            if not is_valid:
                return JsonResponse({'status': 'error', 'message': err_msg}, status=400)
            coupon_obj = coupon
            discount_amount = disc
            final_price = fin

        # 100% Free / Fully Discounted enrollment
        if final_price <= Decimal('0.00'):
            try:
                enrolment, already = complete_free_or_100_coupon_enrolment(
                    program=program,
                    profile=profile,
                    coupon_obj=coupon_obj,
                    ip_address=request.META.get('REMOTE_ADDR'),
                )
            except ValueError as exc:
                return JsonResponse({'status': 'error', 'message': str(exc)}, status=400)

            if not already:
                messages.success(request, f"🎉 100% discount applied! You are enrolled in {program.title}.")
            return JsonResponse({
                'status': 'success',
                'is_free': True,
                'redirect_url': reverse('training:learn', kwargs={'enrolment_id': enrolment.id})
            })

        customer_name = profile.full_name or user.get_full_name() or user.username
        customer_email = (user.email or '').strip()
        if not customer_email:
            return JsonResponse({
                'status': 'error',
                'message': 'A valid email address on your account is required to complete payment.'
            }, status=400)

        gateway_cfg = PaymentGatewayConfig.get_active()
        ordered_gateways = gateway_cfg.get_ordered_active_gateways()
        if not ordered_gateways:
            return JsonResponse({
                'status': 'error',
                'message': 'Online payments are currently unavailable. Please contact Kodafriq support.'
            }, status=400)

        callback_url = request.build_absolute_uri(reverse('training:checkout_callback', kwargs={'pk': program.id}))
        amount_ghs = convert_to_ghs(final_price, program.currency)
        amount_kobo = int((amount_ghs * Decimal('100.00')).quantize(Decimal('1')))

        attempted_gateways = []
        failover_errors = {}

        for gateway in ordered_gateways:
            attempted_gateways.append(gateway)
            attempt_ref = f"KODA-TRN-{timezone.now().year}-{uuid.uuid4().hex[:8].upper()}"

            if gateway == 'PAYSTACK':
                from apps.billing.services.paystack_ghana import PaystackGhanaService
                pstk = PaystackGhanaService()
                ok, gw_data = pstk.initialize_transaction(
                    email=customer_email,
                    amount_kobo=amount_kobo,
                    reference=attempt_ref,
                    callback_url=callback_url,
                    currency='GHS',
                    channels=['mobile_money', 'card', 'bank'],
                    metadata={
                        'payment_ref': attempt_ref,
                        'program_id': program.id,
                        'program_title': program.title,
                        'candidate_id': profile.id,
                        'coupon_code': coupon_obj.code if coupon_obj else '',
                    },
                )
                if ok:
                    payment = TrainingPayment.objects.create(
                        payment_ref=attempt_ref,
                        program=program,
                        candidate=profile,
                        creator=program.creator,
                        coupon=coupon_obj,
                        gross_amount=gross_price,
                        discount_amount=discount_amount,
                        net_amount_paid=final_price,
                        currency=program.currency,
                        creator_share_percent=program.creator_share_percentage,
                        gateway=TrainingPayment.Gateway.PAYSTACK,
                        status=TrainingPayment.PaymentStatus.PENDING,
                        raw_response={
                            'expected_amount_kobo': amount_kobo,
                            'expected_amount_ghs': str(amount_ghs),
                            'expected_currency': 'GHS',
                            'paystack_access_code': gw_data.get('access_code', ''),
                            'authorization_url': gw_data['authorization_url'],
                            'attempted_gateways': attempted_gateways,
                            'failover_errors': failover_errors,
                        },
                        ip_address=request.META.get('REMOTE_ADDR'),
                    )
                    return JsonResponse({
                        'status': 'success',
                        'is_free': False,
                        'payment_ref': payment.payment_ref,
                        'checkout_url': gw_data['authorization_url'],
                        'amount': float(final_price),
                        'amount_ghs': float(amount_ghs),
                        'amount_kobo': amount_kobo,
                        'currency': program.currency,
                        'gateway': 'PAYSTACK',
                        'failover_used': len(attempted_gateways) > 1,
                    })
                failover_errors['PAYSTACK'] = str(gw_data)
                logger.warning("Paystack checkout init failed for program %s (%s): %s", program.id, attempt_ref, gw_data)

            elif gateway == 'FLUTTERWAVE':
                from apps.billing.services.flutterwave import FlutterwaveService
                flw = FlutterwaveService()
                ok, gw_data = flw.initialize_course_payment(
                    tx_ref=attempt_ref,
                    amount=final_price,
                    currency=program.currency,
                    redirect_url=callback_url,
                    customer_email=customer_email,
                    customer_name=customer_name,
                    title='Kodafriq Academy Tuition',
                    description=f'Enrollment: {program.title}',
                    meta={
                        'payment_ref': attempt_ref,
                        'program_id': program.id,
                        'candidate_id': profile.id,
                        'coupon_code': coupon_obj.code if coupon_obj else '',
                    },
                )
                if ok:
                    payment = TrainingPayment.objects.create(
                        payment_ref=attempt_ref,
                        program=program,
                        candidate=profile,
                        creator=program.creator,
                        coupon=coupon_obj,
                        gross_amount=gross_price,
                        discount_amount=discount_amount,
                        net_amount_paid=final_price,
                        currency=program.currency,
                        creator_share_percent=program.creator_share_percentage,
                        gateway=TrainingPayment.Gateway.FLUTTERWAVE,
                        status=TrainingPayment.PaymentStatus.PENDING,
                        raw_response={
                            'expected_amount': str(final_price),
                            'expected_currency': program.currency,
                            'checkout_url': gw_data['link'],
                            'attempted_gateways': attempted_gateways,
                            'failover_errors': failover_errors,
                        },
                        ip_address=request.META.get('REMOTE_ADDR'),
                    )
                    return JsonResponse({
                        'status': 'success',
                        'is_free': False,
                        'payment_ref': payment.payment_ref,
                        'checkout_url': gw_data['link'],
                        'amount': float(final_price),
                        'amount_ghs': float(amount_ghs),
                        'amount_kobo': amount_kobo,
                        'currency': program.currency,
                        'gateway': 'FLUTTERWAVE',
                        'failover_used': len(attempted_gateways) > 1,
                    })
                failover_errors['FLUTTERWAVE'] = str(gw_data)
                logger.warning("Flutterwave checkout init failed for program %s (%s): %s", program.id, attempt_ref, gw_data)

        return JsonResponse({
            'status': 'error',
            'message': 'Unable to initialize payment gateway right now. Please try again in a moment or contact support.'
        }, status=502)


class TrainingCheckoutCallbackView(LoginRequiredMixin, View):
    """
    Handles redirect callback from hosted Paystack or Flutterwave checkout.
    Strictly verifies transaction status, reference, currency, and amount server-side
    before activating course access.
    """
    def get(self, request, pk):
        program = get_object_or_404(TrainingProgram, pk=pk, is_active=True)
        profile = getattr(request.user, 'candidate_profile', None)
        if not profile:
            messages.error(request, "Candidate profile not found.")
            return redirect('training:detail', pk=program.pk)

        ref = (
            request.GET.get('reference')
            or request.GET.get('trxref')
            or request.GET.get('tx_ref')
            or ''
        ).strip()
        tx_id = (request.GET.get('transaction_id') or '').strip()
        cb_status = (request.GET.get('status') or '').strip().lower()

        if not ref:
            messages.error(request, "Missing payment reference in gateway callback. Course access was not granted.")
            return redirect('training:checkout', pk=program.pk)

        payment = TrainingPayment.objects.filter(
            payment_ref=ref,
            candidate=profile,
            program=program,
        ).first()
        if not payment:
            messages.error(request, "Payment transaction reference not found for your account.")
            return redirect('training:checkout', pk=program.pk)

        if payment.status == TrainingPayment.PaymentStatus.SUCCESSFUL:
            enr = payment.enrolment or TrainingEnrolment.objects.filter(candidate=profile, program=program).first()
            if enr:
                return redirect('training:learn', enrolment_id=enr.id)
            return redirect('training:detail', pk=program.pk)

        if cb_status in ('cancelled', 'canceled', 'failed'):
            payment.status = TrainingPayment.PaymentStatus.FAILED
            raw = dict(payment.raw_response) if isinstance(payment.raw_response, dict) else {}
            raw['callback_status'] = cb_status
            payment.raw_response = raw
            payment.save(update_fields=['status', 'raw_response'])
            messages.error(request, "Payment was cancelled or did not succeed. You have not been enrolled.")
            return redirect('training:checkout', pk=program.pk)

        verified, err_msg, gateway_data = verify_training_payment_with_gateway(payment, tx_id or ref)
        if not verified:
            payment.status = TrainingPayment.PaymentStatus.FAILED
            raw = dict(payment.raw_response) if isinstance(payment.raw_response, dict) else {}
            raw['verification_error'] = err_msg
            if gateway_data:
                raw['verification_response'] = gateway_data
            payment.raw_response = raw
            payment.save(update_fields=['status', 'raw_response'])
            messages.error(request, f"Payment verification failed: {err_msg}")
            return redirect('training:checkout', pk=program.pk)

        gateway_ref = str((gateway_data or {}).get('id') or tx_id or payment.payment_ref)
        _, enrolment, _ = activate_paid_training_payment(payment.id, gateway_ref=gateway_ref, gateway_data=gateway_data)
        messages.success(request, f"🎉 Payment confirmed! Welcome to '{program.title}'. Begin your clinical training.")
        return redirect('training:learn', enrolment_id=enrolment.id)


class TrainingCheckoutVerifyView(LoginRequiredMixin, View):
    """
    AJAX endpoint that strictly verifies a transaction with the payment gateway
    assigned to the TrainingPayment before activating course enrollment.
    """
    def post(self, request, pk):
        program = get_object_or_404(TrainingProgram, pk=pk, is_active=True)
        user = request.user
        profile = getattr(user, 'candidate_profile', None)
        if not profile:
            return JsonResponse({'status': 'error', 'message': 'Candidate profile not found.'}, status=403)

        try:
            if request.content_type == 'application/json':
                payload = json.loads(request.body.decode('utf-8'))
            else:
                payload = request.POST.dict()
        except Exception:
            return JsonResponse({'status': 'error', 'message': 'Invalid payload.'}, status=400)

        payment_ref = payload.get('payment_ref', '').strip()
        transaction_id = str(
            payload.get('transaction_id')
            or payload.get('reference')
            or payload.get('flw_ref')
            or payment_ref
        ).strip()

        payment = TrainingPayment.objects.filter(
            payment_ref=payment_ref,
            candidate=profile,
            program=program
        ).first()

        if not payment:
            return JsonResponse({'status': 'error', 'message': 'Payment transaction reference not found.'}, status=404)

        if payment.status == TrainingPayment.PaymentStatus.SUCCESSFUL:
            enr_id = payment.enrolment_id or TrainingEnrolment.objects.filter(candidate=profile, program=program).values_list('id', flat=True).first()
            return JsonResponse({
                'status': 'success',
                'message': 'Payment already verified!',
                'redirect_url': reverse('training:learn', kwargs={'enrolment_id': enr_id})
            })

        verified, err, gateway_data = verify_training_payment_with_gateway(payment, transaction_id)
        if not verified:
            payment.status = TrainingPayment.PaymentStatus.FAILED
            raw = dict(payment.raw_response) if isinstance(payment.raw_response, dict) else {}
            raw['verification_error'] = err
            if gateway_data:
                raw['verification_response'] = gateway_data
            payment.raw_response = raw
            payment.save(update_fields=['status', 'raw_response'])
            return JsonResponse({'status': 'error', 'message': err}, status=400)

        _, enrolment, _ = activate_paid_training_payment(
            payment.id,
            gateway_ref=transaction_id,
            gateway_data=gateway_data,
        )

        messages.success(request, f"🎉 Payment confirmed! Welcome to '{program.title}'. Begin your clinical training.")
        return JsonResponse({
            'status': 'success',
            'message': 'Payment confirmed successfully!',
            'redirect_url': reverse('training:learn', kwargs={'enrolment_id': enrolment.id})
        })


class TrainingEnrollView(LoginRequiredMixin, View):
    def post(self, request, pk, *args, **kwargs):
        program = get_object_or_404(TrainingProgram, pk=pk, is_active=True)
        user = request.user

        if user.role != User.Role.CANDIDATE:
            messages.warning(request, "Only registered healthcare candidates can enroll in accredited programs.")
            return redirect('training:detail', pk=program.pk)

        profile, _ = CandidateProfile.objects.get_or_create(user=user)

        existing = TrainingEnrolment.objects.filter(
            candidate=profile, program=program
        ).exclude(status=TrainingEnrolment.EnrolmentStatus.DROPPED).first()
        if existing:
            messages.info(request, f"You are already enrolled in {program.title}.")
            return redirect('training:learn', enrolment_id=existing.id)

        coupon_code = request.POST.get('coupon_code', '').strip().upper()
        amount_to_pay = program.price if program.is_paid else Decimal('0.00')
        coupon_obj = None

        if program.is_paid:
            if coupon_code:
                coupon = TrainingCoupon.objects.filter(code=coupon_code).first()
                if not coupon:
                    messages.error(request, f"Coupon code '{coupon_code}' is invalid or unrecognized.")
                    return redirect('training:checkout', pk=program.pk)

                is_valid, err_msg, discount, final_price = coupon.validate_for_candidate(program, profile)
                if not is_valid:
                    messages.error(request, err_msg)
                    return redirect('training:checkout', pk=program.pk)

                coupon_obj = coupon
                amount_to_pay = final_price
            else:
                messages.info(request, f"This is a paid training program ({program.formatted_price}). Complete checkout below.")
                return redirect('training:checkout', pk=program.pk)

        if amount_to_pay <= Decimal('0.00'):
            try:
                enrolment, _ = complete_free_or_100_coupon_enrolment(
                    program=program,
                    profile=profile,
                    coupon_obj=coupon_obj,
                    ip_address=request.META.get('REMOTE_ADDR'),
                )
            except ValueError as exc:
                messages.error(request, str(exc))
                return redirect('training:checkout', pk=program.pk)

            if coupon_obj:
                messages.success(request, f"🎉 Promotional code '{coupon_obj.code}' applied! 100% discount granted. Welcome to {program.title}!")
            else:
                messages.success(request, f"Enrolled in {program.title}! Begin your clinical training.")
            return redirect('training:learn', enrolment_id=enrolment.id)

        messages.warning(request, f"Tuition payment required ({program.currency} {amount_to_pay:.2f}). Please complete checkout below.")
        checkout_url = reverse('training:checkout', kwargs={'pk': program.pk})
        if coupon_obj:
            return redirect(f"{checkout_url}?coupon={coupon_obj.code}")
        return redirect(checkout_url)


class AdminMediaUploadView(View):
    """
    Enterprise media upload endpoint for TinyMCE rich text editor in Django admin.
    Accepts image/video uploads, stores them securely in media storage, and returns
    standard TinyMCE JSON payload: {"location": "<file_url>", "title": "<filename>"}.
    """
    @method_decorator(csrf_exempt)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def post(self, request, *args, **kwargs):
        user = request.user
        is_authorized = user.is_authenticated and (
            user.is_staff or 
            user.is_superuser or 
            getattr(user, 'role', None) in ['ADMIN', 'STAFF'] or 
            getattr(user, 'is_kodafriq_staff', False)
        )
        if not is_authorized:
            return JsonResponse({'error': 'Permission denied. Staff privileges required.'}, status=403)

        upload = request.FILES.get('file') or request.FILES.get('image') or request.FILES.get('video') or request.FILES.get('upload')
        if not upload:
            return JsonResponse({'error': 'No file was provided in the upload request.'}, status=400)

        ext = os.path.splitext(upload.name)[1].lower()
        allowed_extensions = [
            '.jpg', '.jpeg', '.png', '.gif', '.webp', '.svg',
            '.mp4', '.webm', '.mov', '.avi', '.mkv',
            '.pdf', '.docx', '.xlsx', '.pptx'
        ]
        if ext not in allowed_extensions:
            return JsonResponse({'error': f'Unsupported file format ({ext}). Allowed formats: {", ".join(allowed_extensions)}'}, status=400)

        if upload.size > 200 * 1024 * 1024:
            return JsonResponse({'error': 'File size exceeds maximum 200MB limit.'}, status=400)

        date_path = timezone.now().strftime('%Y/%m')
        unique_name = f"training/uploads/{date_path}/{uuid.uuid4().hex[:10]}_{upload.name}"
        saved_path = default_storage.save(unique_name, upload)
        file_url = default_storage.url(saved_path)

        if not file_url.startswith('http'):
            file_url = request.build_absolute_uri(file_url)

        return JsonResponse({
            'location': file_url,
            'url': file_url,
            'title': upload.name
        })


def _get_authorized_enrolment(enrolment_id, profile, qs=None):
    """
    Fetches a non-dropped candidate TrainingEnrolment and verifies that any checkout-backed
    paid enrollment has a settled SUCCESSFUL TrainingPayment record.
    """
    base_qs = qs if qs is not None else TrainingEnrolment.objects.select_related('program')
    enrolment = get_object_or_404(
        base_qs.exclude(status=TrainingEnrolment.EnrolmentStatus.DROPPED),
        id=enrolment_id,
        candidate=profile,
    )
    if enrolment.program.is_paid and enrolment.payment_reference:
        from django.http import Http404
        is_settled = TrainingPayment.objects.filter(
            payment_ref=enrolment.payment_reference,
            enrolment=enrolment,
            status=TrainingPayment.PaymentStatus.SUCCESSFUL,
        ).exists()
        if not is_settled:
            raise Http404("Tuition payment has not been verified for this enrollment.")
    return enrolment


class TrainingLearnView(LoginRequiredMixin, View):
    """
    CareerWize-style Learning Platform View:
    - Paginated chapter/lesson display (< Page X of Y >)
    - Full screen clean distraction-free card container
    - Floating left (<) and right (>) chevrons
    - Slide-out Outline drawer with curriculum tree
    - Interactive drag-and-drop matching quizzes, terminology callouts, and reading
    """
    template_name = 'training/program_learn.html'

    def get(self, request, enrolment_id, *args, **kwargs):
        profile = getattr(request.user, 'candidate_profile', None)
        if not profile:
            return redirect('training:index')

        enrolment = _get_authorized_enrolment(
            enrolment_id,
            profile,
            qs=TrainingEnrolment.objects.select_related('program').prefetch_related(
                'program__modules__lessons',
                'program__modules__quiz_questions__options',
                'program__modules__materials',
                'module_progresses',
                'lesson_progresses'
            ),
        )

        modules = list(enrolment.program.modules.all().order_by('order'))
        if not modules:
            messages.info(request, "No modules currently published for this program.")
            return redirect('training:detail', pk=enrolment.program.id)

        mod_progress_map = {mp.module_id: mp for mp in enrolment.module_progresses.all()}
        lesson_progress_map = {lp.lesson_id: lp for lp in enrolment.lesson_progresses.all()}

        # Build flattened, navigable curriculum pages in CareerWize format
        curriculum_pages = []
        for mod in modules:
            mod.user_progress = mod_progress_map.get(mod.id)
            lessons = list(mod.lessons.all().order_by('order'))
            if lessons:
                for les in lessons:
                    curriculum_pages.append({
                        'id': f"lesson_{les.id}",
                        'type': 'lesson',
                        'lesson': les,
                        'module': mod,
                        'title': les.title,
                        'order': les.order,
                        'url': f"?lesson={les.id}",
                        'is_completed': lesson_progress_map.get(les.id).is_completed if lesson_progress_map.get(les.id) else False
                    })
                # If module requires a standalone quiz that isn't already a lesson
                if mod.requires_quiz and not any(l.lesson_type == ModuleLesson.LessonType.QUIZ for l in lessons):
                    curriculum_pages.append({
                        'id': f"mod_quiz_{mod.id}",
                        'type': 'module_quiz',
                        'lesson': None,
                        'module': mod,
                        'title': f"{mod.title} - Knowledge Check",
                        'order': len(lessons) + 1,
                        'url': f"?module={mod.id}&view=quiz",
                        'is_completed': mod_progress_map.get(mod.id).quiz_passed if mod_progress_map.get(mod.id) else False
                    })
            else:
                # Fallback: synthesize default lesson from module content
                curriculum_pages.append({
                    'id': f"mod_content_{mod.id}",
                    'type': 'module_content',
                    'lesson': None,
                    'module': mod,
                    'title': mod.title,
                    'order': 1,
                    'url': f"?module={mod.id}&view=content",
                    'is_completed': mod_progress_map.get(mod.id).is_completed if mod_progress_map.get(mod.id) else False
                })
                if mod.requires_quiz:
                    curriculum_pages.append({
                        'id': f"mod_quiz_{mod.id}",
                        'type': 'module_quiz',
                        'lesson': None,
                        'module': mod,
                        'title': f"{mod.title} - Knowledge Check",
                        'order': 2,
                        'url': f"?module={mod.id}&view=quiz",
                        'is_completed': mod_progress_map.get(mod.id).quiz_passed if mod_progress_map.get(mod.id) else False
                    })

        total_pages = len(curriculum_pages)

        # Determine current page
        req_lesson_id = request.GET.get('lesson')
        req_module_id = request.GET.get('module')
        req_view = request.GET.get('view')
        current_page = None

        if req_lesson_id:
            try:
                lid = int(req_lesson_id)
                current_page = next((p for p in curriculum_pages if p['lesson'] and p['lesson'].id == lid), None)
            except ValueError:
                pass

        if not current_page and req_module_id:
            try:
                mid = int(req_module_id)
                if req_view == 'quiz':
                    current_page = next((p for p in curriculum_pages if p['module'].id == mid and p['type'] == 'module_quiz'), None)
                else:
                    current_page = next((p for p in curriculum_pages if p['module'].id == mid), None)
            except ValueError:
                pass

        if not current_page:
            # Default to first incomplete page
            for p in curriculum_pages:
                if not p['is_completed']:
                    current_page = p
                    break
            if not current_page:
                current_page = curriculum_pages[0]

        current_idx = curriculum_pages.index(current_page)
        page_number = current_idx + 1
        prev_page = curriculum_pages[current_idx - 1] if current_idx > 0 else None
        next_page = curriculum_pages[current_idx + 1] if current_idx < total_pages - 1 else None

        current_module = current_page['module']
        current_lesson = current_page['lesson']
        current_progress = mod_progress_map.get(current_module.id)
        current_lesson_progress = lesson_progress_map.get(current_lesson.id) if current_lesson else None

        # Build structured Outline for drawer
        outline_modules = []
        for mod in modules:
            pages_in_mod = [p for p in curriculum_pages if p['module'].id == mod.id]
            is_mod_completed = mod_progress_map.get(mod.id).is_completed if mod_progress_map.get(mod.id) else False
            outline_modules.append({
                'module': mod,
                'pages': pages_in_mod,
                'is_completed': is_mod_completed,
            })

        # Materials: only show video or downloadable files uploaded by the program creator/owner
        raw_materials = current_module.materials.all().order_by('order') if current_module else []
        module_materials = [
            mat for mat in raw_materials
            if bool(mat.file and getattr(mat.file, 'name', '').strip())
            and (mat.is_video or mat.is_downloadable)
        ]
        program_materials = [
            mat for mat in enrolment.program.materials.filter(module__isnull=True).order_by('order')
            if bool(mat.file and getattr(mat.file, 'name', '').strip())
            and (mat.is_video or mat.is_downloadable)
        ]

        # Module Quiz / Multiple Choice
        quiz_questions = []
        latest_attempt = None
        if current_page['type'] == 'module_quiz':
            quiz_questions = list(current_module.quiz_questions.prefetch_related('options').order_by('order'))
            latest_attempt = ModuleQuizAttempt.objects.filter(
                enrolment=enrolment, module=current_module, lesson__isnull=True
            ).order_by('-attempted_at').first()
            if not latest_attempt:
                latest_attempt = ModuleQuizAttempt.objects.filter(
                    enrolment=enrolment, module=current_module
                ).order_by('-attempted_at').first()
        elif current_lesson and (current_lesson.lesson_type == ModuleLesson.LessonType.QUIZ or current_lesson.quiz_questions.exists() or current_lesson.quiz_questions_data):
            if not current_lesson.quiz_questions.exists() and current_lesson.quiz_questions_data:
                current_lesson.sync_quiz_questions()
            quiz_questions = list(current_lesson.quiz_questions.prefetch_related('options').order_by('order'))
            latest_attempt = ModuleQuizAttempt.objects.filter(
                enrolment=enrolment, module=current_module, lesson=current_lesson
            ).order_by('-attempted_at').first()

        # Safely normalize terminology terms_data
        terms_list = []
        if current_lesson and current_lesson.terms_data:
            raw_terms = current_lesson.terms_data
            if isinstance(raw_terms, str):
                try:
                    raw_terms = json.loads(raw_terms)
                except Exception:
                    raw_terms = []
            if isinstance(raw_terms, list):
                for item in raw_terms:
                    if isinstance(item, dict):
                        t = (item.get('term') or '').strip()
                        d = (item.get('definition') or '').strip()
                        if t:
                            terms_list.append({'term': t, 'definition': d})

        # Safely normalize matching pairs for interactive drag-and-drop
        matching_pairs_list = []
        shuffled_answers = []
        if current_lesson and current_lesson.matching_pairs:
            raw_pairs = current_lesson.matching_pairs
            if isinstance(raw_pairs, str):
                try:
                    raw_pairs = json.loads(raw_pairs)
                except Exception:
                    raw_pairs = []
            if isinstance(raw_pairs, list):
                for item in raw_pairs:
                    if isinstance(item, dict):
                        q = (item.get('question') or item.get('prompt') or '').strip()
                        a = (item.get('answer') or item.get('response') or '').strip()
                        if q and a:
                            matching_pairs_list.append({'question': q, 'answer': a})
                            shuffled_answers.append(a)

            if shuffled_answers:
                import random
                rng = random.Random(current_lesson.id)
                rng.shuffle(shuffled_answers)

        retake = request.GET.get('retake')
        quiz_session_key = f"quiz_feedback_{current_module.id}_{current_lesson.id if current_lesson else 0}"
        if retake == '1':
            request.session.pop(quiz_session_key, None)
            quiz_feedback = None
        else:
            if latest_attempt and isinstance(latest_attempt.feedback_data, dict) and latest_attempt.feedback_data.get('questions'):
                quiz_feedback = latest_attempt.feedback_data
            else:
                quiz_feedback = request.session.get(quiz_session_key)

        context = {
            'enrolment': enrolment,
            'program': enrolment.program,
            'modules': modules,
            'curriculum_pages': curriculum_pages,
            'current_page': current_page,
            'page_number': page_number,
            'total_pages': total_pages,
            'prev_page': prev_page,
            'next_page': next_page,
            'current_module': current_module,
            'current_lesson': current_lesson,
            'current_progress': current_progress,
            'current_lesson_progress': current_lesson_progress,
            'outline_modules': outline_modules,
            'module_materials': module_materials,
            'program_materials': program_materials,
            'quiz_questions': quiz_questions,
            'latest_attempt': latest_attempt,
            'terms_list': terms_list,
            'matching_pairs': matching_pairs_list,
            'shuffled_answers': shuffled_answers,
            'quiz_feedback': quiz_feedback,
            'is_course_completed': (enrolment.status == TrainingEnrolment.EnrolmentStatus.COMPLETED),
        }
        return render(request, self.template_name, context)


class InteractiveMatchingSubmitView(LoginRequiredMixin, View):
    """
    Evaluates candidate's drag-and-drop matching answers in real time.
    """
    def post(self, request, enrolment_id, lesson_id, *args, **kwargs):
        profile = getattr(request.user, 'candidate_profile', None)
        if not profile:
            return JsonResponse({'success': False, 'error': 'Candidate profile not found.'}, status=403)

        enrolment = _get_authorized_enrolment(enrolment_id, profile)
        lesson = get_object_or_404(ModuleLesson, id=lesson_id, module__program=enrolment.program)

        try:
            payload = json.loads(request.body)
            user_pairs = payload.get('pairs', [])
        except Exception:
            user_pairs = []

        raw_expected = lesson.matching_pairs or []
        if isinstance(raw_expected, str):
            try:
                raw_expected = json.loads(raw_expected)
            except Exception:
                raw_expected = []

        expected_pairs = []
        if isinstance(raw_expected, list):
            for item in raw_expected:
                if isinstance(item, dict):
                    expected_pairs.append(item)

        if not expected_pairs:
            return JsonResponse({'success': True, 'message': 'No matching requirements.'})

        correct_map = {}
        for item in expected_pairs:
            q = (item.get('question') or item.get('prompt') or '').strip().lower()
            a = (item.get('answer') or item.get('response') or '').strip().lower()
            if q:
                correct_map[q] = a
        total = len(correct_map)
        correct_count = 0
        feedback = []

        for p in user_pairs:
            if not isinstance(p, dict):
                continue
            q_text = (p.get('question') or p.get('prompt') or '').strip().lower()
            ans_text = (p.get('answer') or p.get('response') or '').strip().lower()
            is_match = (correct_map.get(q_text) == ans_text) and bool(ans_text)
            if is_match:
                correct_count += 1
            feedback.append({
                'question': p.get('question') or p.get('prompt'),
                'is_correct': is_match
            })

        all_correct = (correct_count == total)
        comp_res = {
            'just_completed': False,
            'certificate_earned': False,
            'certificate_url': None,
            'awaiting_manual_certificate': False,
        }
        if all_correct:
            lp, _ = LessonProgress.objects.get_or_create(enrolment=enrolment, lesson=lesson)
            lp.matching_completed = True
            lp.is_completed = True
            if not lp.completed_at:
                lp.completed_at = timezone.now()
            lp.save()

            _, comp_res = _sync_module_and_course_completion(request, enrolment, lesson.module, profile)

        return JsonResponse({
            'success': all_correct,
            'all_correct': all_correct,
            'score': correct_count,
            'correct_count': correct_count,
            'total': total,
            'feedback': feedback,
            'course_completed': enrolment.status == TrainingEnrolment.EnrolmentStatus.COMPLETED,
            'certificate_earned': comp_res['certificate_earned'],
            'certificate_url': comp_res['certificate_url'],
            'awaiting_manual_certificate': comp_res['awaiting_manual_certificate'],
            'message': 'Outstanding! All definitions matched correctly.' if all_correct else f'{correct_count} of {total} pairs correct. Review and try again!'
        })


def _can_manage_program_certificates(user, program=None):
    """
    Returns True if the user is Kodafriq staff/admin or owns the given program
    (or owns at least one training program when program is None).
    """
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser or getattr(user, 'is_kodafriq_staff', False):
        return True
    if program is not None:
        return program.creator_id == user.id
    return user.created_training_programs.exists()


def _notify_certificate_issued(user, enrolment):
    certificate_url = f"/training/certificate/{enrolment.certificate_id}/"
    send_notification(
        recipient=user,
        title="Accredited Certificate Earned!",
        message=f"Congratulations! You completed '{enrolment.program.title}' and earned Certificate {enrolment.certificate_id}. Your Verified Score has been boosted!",
        notification_type=Notification.NotificationType.CERTIFICATE,
        link=certificate_url,
    )
    return certificate_url


def _finalize_course_completion(request, enrolment, profile):
    """
    Transitions an enrolment to COMPLETED once all modules finish, recalculates verified score,
    and either issues a certificate immediately (when program.auto_issue_certificate=True)
    or holds certificate_id=None for manual issuance by the course creator.
    """
    was_completed = (enrolment.status == TrainingEnrolment.EnrolmentStatus.COMPLETED)
    if was_completed:
        has_cert = bool(enrolment.certificate_id)
        return {
            'just_completed': False,
            'certificate_earned': has_cert,
            'certificate_url': f"/training/certificate/{enrolment.certificate_id}/" if has_cert else None,
            'awaiting_manual_certificate': not has_cert,
        }

    enrolment.status = TrainingEnrolment.EnrolmentStatus.COMPLETED
    enrolment.completed_at = timezone.now()

    if enrolment.program.auto_issue_certificate:
        enrolment.issue_certificate(issued_by=None, save=False)
        enrolment.save()
        calculate_candidate_score(profile)
        cert_url = _notify_certificate_issued(request.user, enrolment)
        return {
            'just_completed': True,
            'certificate_earned': True,
            'certificate_url': cert_url,
            'awaiting_manual_certificate': False,
        }

    enrolment.save()
    calculate_candidate_score(profile)
    send_notification(
        recipient=request.user,
        title="Course Completed — Certificate Pending Review",
        message=f"Congratulations! You completed '{enrolment.program.title}'. Your course creator will review your completion and issue your certificate manually.",
        notification_type=Notification.NotificationType.CERTIFICATE,
        link=f"/training/{enrolment.program.id}/",
    )
    if enrolment.program.creator and enrolment.program.creator_id != request.user.id:
        send_notification(
            recipient=enrolment.program.creator,
            title="Certificate Pending Manual Issuance",
            message=f"{profile.full_name} completed '{enrolment.program.title}' and is awaiting manual certificate issuance.",
            notification_type=Notification.NotificationType.CERTIFICATE,
            link=f"/training/creator/certificates/?program={enrolment.program.id}",
        )
    return {
        'just_completed': True,
        'certificate_earned': False,
        'certificate_url': None,
        'awaiting_manual_certificate': True,
    }


class LessonCompleteView(LoginRequiredMixin, View):
    """
    Marks a lesson page complete and returns next lesson redirect URL.
    """
    def post(self, request, enrolment_id, lesson_id, *args, **kwargs):
        profile = getattr(request.user, 'candidate_profile', None)
        if not profile:
            return redirect('training:index')

        enrolment = _get_authorized_enrolment(enrolment_id, profile)
        lesson = get_object_or_404(ModuleLesson, id=lesson_id, module__program=enrolment.program)

        lp, _ = LessonProgress.objects.get_or_create(enrolment=enrolment, lesson=lesson)
        lp.is_completed = True
        if not lp.completed_at:
            lp.completed_at = timezone.now()
        lp.save()

        mp, _ = _sync_module_and_course_completion(request, enrolment, lesson.module, profile)

        # Redirect to next lesson or next module
        next_lesson = lesson.module.lessons.filter(order__gt=lesson.order).order_by('order').first()
        if next_lesson:
            return redirect(f"/training/enrolment/{enrolment.id}/learn/?lesson={next_lesson.id}")

        if not mp.is_completed:
            completed_ids = enrolment.lesson_progresses.filter(
                lesson__module=lesson.module,
                is_completed=True,
            ).values_list('lesson_id', flat=True)
            incomplete_lesson = lesson.module.lessons.exclude(id__in=completed_ids).order_by('order').first()
            if incomplete_lesson:
                return redirect(f"/training/enrolment/{enrolment.id}/learn/?lesson={incomplete_lesson.id}")
            if lesson.module.requires_quiz and not mp.quiz_passed:
                messages.info(
                    request,
                    f"All lessons in '{lesson.module.title}' are complete. Pass the Knowledge Check quiz to finish this module."
                )
                return redirect(f"/training/enrolment/{enrolment.id}/learn/?module={lesson.module.id}&view=quiz")

        next_module = enrolment.program.modules.filter(order__gt=lesson.module.order).order_by('order').first()
        if next_module:
            next_mod_lesson = next_module.lessons.order_by('order').first()
            if next_mod_lesson:
                return redirect(f"/training/enrolment/{enrolment.id}/learn/?lesson={next_mod_lesson.id}")
            return redirect(f"/training/enrolment/{enrolment.id}/learn/?module={next_module.id}")

        if enrolment.status == TrainingEnrolment.EnrolmentStatus.COMPLETED:
            if enrolment.certificate_id:
                messages.success(request, "🎉 Congratulations! You have completed all curriculum chapters and earned your accredited certificate!")
                return redirect('training:certificate', certificate_id=enrolment.certificate_id)
            messages.info(request, f"🎓 Congratulations! You completed '{enrolment.program.title}'. Your course creator will issue your certificate manually after review.")
            return redirect('training:detail', pk=enrolment.program.id)

        return redirect(f"/training/enrolment/{enrolment.id}/learn/?lesson={lesson.id}")


def _sync_module_and_course_completion(
    request,
    enrolment,
    module,
    profile=None,
    *,
    passed_quiz=False,
    quiz_lesson=None,
    mp=None,
):
    """
    Reconcile module and full-course completion strictly after every lesson
    and required quiz gate in the module has been finished.
    """
    if mp is None:
        mp, _ = ModuleProgress.objects.get_or_create(enrolment=enrolment, module=module)

    total_mod_lessons = module.lessons.count()
    completed_lesson_ids = set(
        enrolment.lesson_progresses.filter(
            lesson__module=module,
            is_completed=True,
        ).values_list('lesson_id', flat=True)
    )
    all_lessons_done = (len(completed_lesson_ids) >= total_mod_lessons) if total_mod_lessons > 0 else True

    has_standalone_mod_quiz = module.quiz_questions.filter(lesson__isnull=True).exists()
    quiz_lesson_ids = {
        les.id
        for les in module.lessons.prefetch_related('quiz_questions')
        if les.lesson_type == ModuleLesson.LessonType.QUIZ
        or bool(les.quiz_questions_data)
        or bool(les.quiz_questions.all())
    }
    all_quiz_lessons_done = quiz_lesson_ids.issubset(completed_lesson_ids)

    if passed_quiz:
        if quiz_lesson is None:
            # Passed standalone module-level quiz
            mp.quiz_passed = True
        elif not has_standalone_mod_quiz and all_quiz_lessons_done:
            # Only satisfy module-level quiz gate when all quiz lessons in the module are passed
            # and no separate standalone module quiz remains.
            mp.quiz_passed = True

    quiz_gate_satisfied = (not module.requires_quiz or mp.quiz_passed) and all_quiz_lessons_done

    if all_lessons_done and quiz_gate_satisfied:
        mp.is_completed = True
        if not mp.completed_at:
            mp.completed_at = timezone.now()
        mp.save()
    elif passed_quiz:
        # Save quiz score / partial quiz progress without prematurely completing the module
        mp.save()

    comp_res = {
        'just_completed': False,
        'certificate_earned': False,
        'certificate_url': None,
        'awaiting_manual_certificate': False,
    }
    if mp.is_completed:
        total_modules = enrolment.program.modules.count()
        completed_modules = (
            enrolment.module_progresses.filter(
                module__program=enrolment.program,
                is_completed=True,
            )
            .values('module_id')
            .distinct()
            .count()
        )
        if total_modules > 0 and completed_modules >= total_modules:
            comp_res = _finalize_course_completion(
                request,
                enrolment,
                profile or enrolment.candidate,
            )

    return mp, comp_res


class ModuleQuizSubmitView(LoginRequiredMixin, View):
    def post(self, request, enrolment_id, module_id, *args, **kwargs):
        profile = getattr(request.user, 'candidate_profile', None)
        if not profile:
            return redirect('training:index')

        enrolment = _get_authorized_enrolment(enrolment_id, profile)
        module = get_object_or_404(ProgramModule, id=module_id, program=enrolment.program)

        lesson_id = request.POST.get('lesson_id')
        lesson = None
        if lesson_id:
            lesson = get_object_or_404(ModuleLesson, id=lesson_id, module=module)
            if not lesson.quiz_questions.exists() and lesson.quiz_questions_data:
                lesson.sync_quiz_questions()
            questions = list(lesson.quiz_questions.prefetch_related('options').order_by('order'))
        else:
            questions = list(module.quiz_questions.prefetch_related('options').order_by('order'))

        if not questions:
            messages.info(request, "This quiz does not contain any active questions yet.")
            redirect_url = f"/training/enrolment/{enrolment.id}/learn/?lesson={lesson.id}" if lesson else f"/training/enrolment/{enrolment.id}/learn/?module={module.id}"
            return redirect(redirect_url)

        total_questions = len(questions)
        correct_count = 0
        question_feedback = []

        for q in questions:
            selected_option_id = request.POST.get(f"question_{q.id}")
            selected_opt = None
            if selected_option_id:
                try:
                    selected_opt = q.options.filter(id=int(selected_option_id)).first()
                except (ValueError, TypeError):
                    pass

            correct_opt = q.options.filter(is_correct=True).first()
            is_correct = bool(selected_opt and selected_opt.is_correct)
            if is_correct:
                correct_count += 1

            question_feedback.append({
                'question_id': q.id,
                'prompt': q.prompt,
                'selected_option_id': selected_opt.id if selected_opt else None,
                'selected_option_text': selected_opt.text if selected_opt else None,
                'is_correct': is_correct,
                'correct_option_id': correct_opt.id if correct_opt else None,
                'correct_option_text': correct_opt.text if correct_opt else None,
                'explanation': q.explanation or '',
            })

        score_pct = Decimal(str(round((correct_count / total_questions) * 100, 2))) if total_questions > 0 else Decimal('100.00')
        passed = (score_pct >= Decimal(str(module.quiz_pass_percentage)))

        mp, _ = ModuleProgress.objects.get_or_create(enrolment=enrolment, module=module)
        mp.quiz_score = score_pct

        item_title = lesson.title if lesson else module.title
        certificate_earned = False
        certificate_url = None
        awaiting_manual_certificate = False

        if passed:
            if lesson:
                lp, _ = LessonProgress.objects.get_or_create(enrolment=enrolment, lesson=lesson)
                lp.is_completed = True
                if not lp.completed_at:
                    lp.completed_at = timezone.now()
                lp.save()

            mp, comp_res = _sync_module_and_course_completion(
                request,
                enrolment,
                module,
                profile,
                passed_quiz=True,
                quiz_lesson=lesson,
                mp=mp,
            )

            messages.success(
                request,
                f"🎉 Outstanding! You passed the {item_title} Knowledge Check with {score_pct}% ({correct_count}/{total_questions} correct). Required: {module.quiz_pass_percentage}%."
            )

            if comp_res['just_completed']:
                certificate_earned = comp_res['certificate_earned']
                certificate_url = comp_res['certificate_url']
                awaiting_manual_certificate = comp_res['awaiting_manual_certificate']
                if certificate_earned:
                    messages.success(
                        request,
                        f"🎓 Extraordinary Achievement! You completed all curriculum modules in '{enrolment.program.title}' and earned your accredited Kodafriq Certificate!"
                    )
                elif awaiting_manual_certificate:
                    messages.info(
                        request,
                        f"🎓 You completed '{enrolment.program.title}'! Certificate issuance is configured as manual for this course and will be issued by the course creator."
                    )
        else:
            mp.quiz_passed = False
            mp.save()
            messages.warning(
                request,
                f"Knowledge Check Score: {score_pct}% ({correct_count}/{total_questions} correct). You need at least {module.quiz_pass_percentage}% to pass. Please review the guidelines and retake the quiz."
            )

        # Build comprehensive feedback result
        result_data = {
            'success': True,
            'passed': passed,
            'score_percentage': float(score_pct),
            'correct_count': correct_count,
            'total_questions': total_questions,
            'pass_percentage': module.quiz_pass_percentage,
            'questions': question_feedback,
            'certificate_earned': certificate_earned,
            'certificate_url': certificate_url,
            'awaiting_manual_certificate': awaiting_manual_certificate,
            'item_title': item_title,
        }

        # Persist attempt & full question feedback in the database
        ModuleQuizAttempt.objects.create(
            enrolment=enrolment,
            module=module,
            lesson=lesson,
            score_percentage=score_pct,
            total_questions=total_questions,
            correct_answers=correct_count,
            passed=passed,
            feedback_data=result_data
        )

        # Store in session for reload / non-ajax state
        session_key = f"quiz_feedback_{module.id}_{lesson.id if lesson else 0}"
        request.session[session_key] = result_data

        is_ajax = request.headers.get('x-requested-with') == 'XMLHttpRequest' or \
                  'application/json' in request.headers.get('accept', '') or \
                  request.POST.get('ajax') == '1'

        if is_ajax:
            return JsonResponse(result_data)

        if certificate_earned and certificate_url:
            return redirect('training:certificate', certificate_id=enrolment.certificate_id)

        if lesson:
            return redirect(f"/training/enrolment/{enrolment.id}/learn/?lesson={lesson.id}")

        if passed:
            next_incomplete = enrolment.module_progresses.filter(is_completed=False).select_related('module').order_by('module__order').first()
            if next_incomplete:
                return redirect(f"/training/enrolment/{enrolment.id}/learn/?module={next_incomplete.module.id}")

        return redirect(f"/training/enrolment/{enrolment.id}/learn/?module={module.id}&view=quiz")


class ModuleCompleteView(LoginRequiredMixin, View):
    def post(self, request, enrolment_id, module_id, *args, **kwargs):
        profile = getattr(request.user, 'candidate_profile', None)
        if not profile:
            return redirect('training:index')

        enrolment = _get_authorized_enrolment(enrolment_id, profile)
        module = get_object_or_404(ProgramModule, id=module_id, program=enrolment.program)
        mp, _ = ModuleProgress.objects.get_or_create(enrolment=enrolment, module=module)

        # Ensure all lessons in this module are completed before completing the module
        completed_lesson_ids = enrolment.lesson_progresses.filter(
            lesson__module=module,
            is_completed=True,
        ).values_list('lesson_id', flat=True)
        first_incomplete_lesson = module.lessons.exclude(id__in=completed_lesson_ids).order_by('order').first()
        if first_incomplete_lesson:
            messages.warning(
                request,
                f"Please complete all lessons in '{module.title}' before marking the module complete."
            )
            return redirect(f"/training/enrolment/{enrolment.id}/learn/?lesson={first_incomplete_lesson.id}")

        # Check if quiz gate is active
        if module.requires_quiz and not mp.quiz_passed:
            messages.warning(
                request,
                f"Module '{module.title}' requires passing the Knowledge Check quiz (minimum {module.quiz_pass_percentage}%) before advancing."
            )
            return redirect(f"/training/enrolment/{enrolment.id}/learn/?module={module.id}")

        mp, comp_res = _sync_module_and_course_completion(
            request,
            enrolment,
            module,
            profile,
            mp=mp,
        )

        if comp_res['just_completed']:
            if comp_res['certificate_earned'] and enrolment.certificate_id:
                messages.success(
                    request,
                    f"Outstanding Achievement! You have completed '{enrolment.program.title}' and earned your accredited Kodafriq Certificate!"
                )
                return redirect('training:certificate', certificate_id=enrolment.certificate_id)
            messages.info(
                request,
                f"Congratulations! You completed '{enrolment.program.title}'. Certificate issuance is manual for this course and awaits your course creator's approval."
            )
            return redirect('training:detail', pk=enrolment.program.id)

        next_incomplete = enrolment.module_progresses.filter(is_completed=False).select_related('module').order_by('module__order').first()
        if next_incomplete:
            return redirect(f"/training/enrolment/{enrolment.id}/learn/?module={next_incomplete.module.id}")

        return redirect('training:learn', enrolment_id=enrolment.id)


def _get_filtered_training_payments(request):
    """
    Shared filter helper for training revenue analytics and CSV exports.
    Supports filtering by course, staff creator, payment status, and date range.
    """
    payments = TrainingPayment.objects.select_related(
        'program', 'candidate', 'candidate__user', 'creator', 'coupon'
    ).order_by('-created_at')

    course_id = request.GET.get('course', '').strip()
    creator_id = request.GET.get('creator', '').strip()
    status_filter = request.GET.get('status', '').strip()
    date_from = request.GET.get('date_from', '').strip()
    date_to = request.GET.get('date_to', '').strip()

    if course_id.isdigit():
        payments = payments.filter(program_id=int(course_id))
    if creator_id.isdigit():
        payments = payments.filter(creator_id=int(creator_id))
    if status_filter in [c[0] for c in TrainingPayment.PaymentStatus.choices]:
        payments = payments.filter(status=status_filter)

    parsed_from = parse_date(date_from) if date_from else None
    parsed_to = parse_date(date_to) if date_to else None
    if parsed_from:
        payments = payments.filter(created_at__date__gte=parsed_from)
    if parsed_to:
        payments = payments.filter(created_at__date__lte=parsed_to)

    filter_state = {
        'course': course_id,
        'creator': creator_id,
        'status': status_filter,
        'date_from': date_from,
        'date_to': date_to,
        'has_filters': any([course_id, creator_id, status_filter, date_from, date_to]),
    }
    return payments, filter_state


class StaffTrainingRevenueAnalyticsView(LoginRequiredMixin, UserPassesTestMixin, TemplateView):
    """
    Staff / Superuser Executive Revenue & Course Creator Payout Ledger.
    Displays course sales, daily breakdowns, Kodafriq platform retention,
    creator earnings split, and pending vs. settled creator disbursements.
    """
    template_name = 'training/admin_revenue_analytics.html'

    def test_func(self):
        user = self.request.user
        return bool(user.is_authenticated and getattr(user, 'is_kodafriq_staff', False))

    def handle_no_permission(self):
        messages.error(self.request, "Access restricted to Kodafriq Management & Financial Administrators.")
        return redirect('dashboard:staff')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        payments, filter_state = _get_filtered_training_payments(self.request)
        successful_payments = payments.filter(status=TrainingPayment.PaymentStatus.SUCCESSFUL)

        # KPI Stats (respecting active filters)
        total_gross = successful_payments.aggregate(s=Sum('net_amount_paid'))['s'] or Decimal('0.00')
        total_creator_earnings = successful_payments.aggregate(s=Sum('creator_earnings'))['s'] or Decimal('0.00')
        total_platform_fee = successful_payments.aggregate(s=Sum('platform_fee'))['s'] or Decimal('0.00')

        pending_creator_payout = successful_payments.filter(
            creator_payout_status=TrainingPayment.CreatorPayoutStatus.PENDING
        ).aggregate(s=Sum('creator_earnings'))['s'] or Decimal('0.00')

        settled_creator_payout = successful_payments.filter(
            creator_payout_status=TrainingPayment.CreatorPayoutStatus.PAID
        ).aggregate(s=Sum('creator_earnings'))['s'] or Decimal('0.00')

        total_paid_enrollments = successful_payments.filter(net_amount_paid__gt=0).count()
        total_free_enrollments = successful_payments.filter(net_amount_paid=0).count()

        # Daily Breakdown by Course & Date
        daily_breakdown = (
            successful_payments
            .annotate(pay_date=TruncDate('created_at'))
            .values(
                'pay_date',
                'program__id',
                'program__title',
                'currency',
                'creator__first_name',
                'creator__last_name',
                'creator__email',
            )
            .annotate(
                tx_count=Count('id'),
                daily_gross=Sum('net_amount_paid'),
                daily_creator_cut=Sum('creator_earnings'),
                daily_platform_fee=Sum('platform_fee'),
            )
            .order_by('-pay_date', 'program__title')[:30]
        )

        # Course-by-Course Breakdown (respecting date filters if provided)
        courses = TrainingProgram.objects.select_related('creator').all()
        course_breakdown = []
        for c in courses:
            c_payments = successful_payments.filter(program=c)
            if filter_state['course'] and str(c.id) != filter_state['course']:
                continue
            gross = c_payments.aggregate(s=Sum('net_amount_paid'))['s'] or Decimal('0.00')
            creator_cut = c_payments.aggregate(s=Sum('creator_earnings'))['s'] or Decimal('0.00')
            pending = c_payments.filter(creator_payout_status=TrainingPayment.CreatorPayoutStatus.PENDING).aggregate(s=Sum('creator_earnings'))['s'] or Decimal('0.00')
            paid_enr = c_payments.filter(net_amount_paid__gt=0).count()
            free_enr = c_payments.filter(net_amount_paid=0).count()
            course_breakdown.append({
                'program': c,
                'creator': c.creator,
                'paid_enrollments': paid_enr,
                'free_enrollments': free_enr,
                'gross_revenue': gross,
                'creator_earnings': creator_cut,
                'pending_payout': pending,
            })

        # Creator Payout Rollup
        creators = User.objects.filter(
            Q(created_training_programs__isnull=False) | Q(training_creator_earnings__isnull=False)
        ).distinct()
        creator_summary = []
        for cr in creators:
            if filter_state['creator'] and str(cr.id) != filter_state['creator']:
                continue
            cr_payments = successful_payments.filter(creator=cr)
            earned = cr_payments.aggregate(s=Sum('creator_earnings'))['s'] or Decimal('0.00')
            pending = cr_payments.filter(creator_payout_status=TrainingPayment.CreatorPayoutStatus.PENDING).aggregate(s=Sum('creator_earnings'))['s'] or Decimal('0.00')
            settled = cr_payments.filter(creator_payout_status=TrainingPayment.CreatorPayoutStatus.PAID).aggregate(s=Sum('creator_earnings'))['s'] or Decimal('0.00')
            creator_summary.append({
                'creator': cr,
                'courses_count': cr.created_training_programs.count(),
                'total_earned': earned,
                'pending_payout': pending,
                'settled_payout': settled,
            })

        context.update({
            'kpis': {
                'total_gross': f"{total_gross:.2f}",
                'total_platform_fee': f"{total_platform_fee:.2f}",
                'total_creator_earnings': f"{total_creator_earnings:.2f}",
                'pending_creator_payout': f"{pending_creator_payout:.2f}",
                'settled_creator_payout': f"{settled_creator_payout:.2f}",
                'total_paid_enrollments': total_paid_enrollments,
                'total_free_enrollments': total_free_enrollments,
            },
            'daily_breakdown': daily_breakdown,
            'course_breakdown': course_breakdown,
            'creator_summary': creator_summary,
            'recent_payments': payments[:50],
            'all_courses': courses,
            'all_creators': creators,
            'filters': filter_state,
            'export_querystring': self.request.META.get('QUERY_STRING', ''),
        })
        return context


class StaffTrainingRevenueExportView(LoginRequiredMixin, UserPassesTestMixin, View):
    """
    Exports clean CSV audit ledger of course tuition payments and creator earnings.
    """
    def test_func(self):
        user = self.request.user
        return bool(user.is_authenticated and getattr(user, 'is_kodafriq_staff', False))

    def get(self, request):
        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = f'attachment; filename="kodafriq_training_revenue_{timezone.now().strftime("%Y%m%d_%H%M%S")}.csv"'

        writer = csv.writer(response)
        writer.writerow([
            'Payment Ref', 'Date (UTC)', 'Course Title', 'Candidate Name', 'Candidate Email',
            'Creator Name', 'Creator Email', 'Gross Price', 'Discount', 'Net Paid',
            'Currency', 'Creator Share %', 'Creator Earnings', 'Platform Fee',
            'Gateway', 'Gateway Ref', 'Payment Status', 'Creator Payout Status', 'Creator Paid Date'
        ])

        payments, _ = _get_filtered_training_payments(request)

        for p in payments:
            cand_user = p.candidate.user if p.candidate else None
            creator_name = p.creator.get_full_name() if p.creator else 'Unassigned'
            creator_email = p.creator.email if p.creator else '—'
            writer.writerow([
                p.payment_ref,
                p.created_at.strftime('%Y-%m-%d %H:%M:%S'),
                p.program.title if p.program else '',
                p.candidate.full_name if p.candidate else '',
                cand_user.email if cand_user else '',
                creator_name,
                creator_email,
                p.gross_amount,
                p.discount_amount,
                p.net_amount_paid,
                p.currency,
                f"{p.creator_share_percent}%",
                p.creator_earnings,
                p.platform_fee,
                p.gateway,
                p.gateway_reference,
                p.status,
                p.creator_payout_status,
                p.creator_paid_at.strftime('%Y-%m-%d %H:%M') if p.creator_paid_at else ''
            ])

        return response


class AdminCertificatePreviewView(LoginRequiredMixin, View):
    template_name = 'training/certificate.html'

    def dispatch(self, request, *args, **kwargs):
        user = request.user
        if not (user.is_authenticated and (user.is_staff or getattr(user, 'role', None) == 'ADMIN' or getattr(user, 'is_kodafriq_staff', False))):
            messages.error(request, "Access restricted to Kodafriq Clinical Administrators.")
            return redirect('training:index')
        return super().dispatch(request, *args, **kwargs)

    def get(self, request, program_id=None, enrolment_id=None, *args, **kwargs):
        cert_config = CertificateTemplateConfig.get_solo()
        from types import SimpleNamespace

        if enrolment_id:
            enrolment = get_object_or_404(
                TrainingEnrolment.objects.select_related('program', 'candidate', 'candidate__user').prefetch_related('program__skills_covered'),
                id=enrolment_id
            )
            is_preview = enrolment.status != TrainingEnrolment.EnrolmentStatus.COMPLETED
            if not enrolment.certificate_id:
                enrolment.certificate_id = f"KODA-TRN-PREVIEW-{timezone.now().year}"
            if not enrolment.completed_at:
                enrolment.completed_at = timezone.now()

            context = {
                'enrolment': enrolment,
                'program': enrolment.program,
                'candidate': enrolment.candidate,
                'cert_config': cert_config,
                'is_preview': is_preview,
                'skills': enrolment.program.skills_covered.all(),
                'return_url': '/admin/training/certificatetemplateconfig/',
                'return_label': 'Return to Template Config',
            }
            return render(request, self.template_name, context)

        # Global or Program-specific preview
        if program_id:
            program = get_object_or_404(
                TrainingProgram.objects.prefetch_related('skills_covered', 'modules'),
                id=program_id
            )
        else:
            program = TrainingProgram.objects.prefetch_related('skills_covered').first()
            if not program:
                class MockSkills:
                    def all(self):
                        return [
                            SimpleNamespace(name="ICD-10-CM Coding"),
                            SimpleNamespace(name="MS-DRG Auditing"),
                            SimpleNamespace(name="Clinical Documentation Improvement")
                        ]
                program = SimpleNamespace(
                    id=None,
                    title="Advanced Inpatient ICD-10-CM & MS-DRG Clinical Optimization",
                    instructor=cert_config.signatory_name,
                    instructor_title=cert_config.signatory_title,
                    certificate_subtitle=cert_config.certificate_title,
                    accreditation_statement=cert_config.accreditation_subtitle,
                    skills_covered=MockSkills()
                )

        mock_candidate = getattr(request.user, 'candidate_profile', None)
        if not mock_candidate:
            class MockCandidate:
                full_name = request.user.get_full_name() or "Solomon Itie"
                id = None
            candidate_obj = MockCandidate()
        else:
            candidate_obj = mock_candidate

        enrolment_obj = SimpleNamespace(
            certificate_id=f"KODA-TRN-2026-C562CAF4",
            completed_at=timezone.now(),
            candidate=candidate_obj,
            program=program
        )
        skills = program.skills_covered.all() if hasattr(program, 'skills_covered') else []

        context = {
            'enrolment': enrolment_obj,
            'program': program,
            'candidate': candidate_obj,
            'cert_config': cert_config,
            'is_preview': True,
            'skills': skills,
            'return_url': '/admin/training/certificatetemplateconfig/',
            'return_label': 'Return to Template Config',
        }
        return render(request, self.template_name, context)


class CreatorCertificateManagementView(LoginRequiredMixin, UserPassesTestMixin, TemplateView):
    """
    Creator & Staff Certificate Control Console:
    - Configure each course to issue certificates automatically upon completion or manually by creator
    - Review completed students awaiting manual issuance and issue verified certificates in 1 click
    """
    template_name = 'training/creator_certificates.html'

    def test_func(self):
        return _can_manage_program_certificates(self.request.user)

    def handle_no_permission(self):
        messages.error(self.request, "Only course creators and Kodafriq staff can manage course certificates.")
        return redirect('training:index')

    def post(self, request, *args, **kwargs):
        action = request.POST.get('action', '').strip()
        if action == 'toggle_issuance_mode':
            program = get_object_or_404(TrainingProgram, pk=request.POST.get('program_id'))
            if not _can_manage_program_certificates(request.user, program):
                return HttpResponseForbidden("Not authorized to configure this program.")
            mode = request.POST.get('mode', '').strip().lower()
            if mode == 'auto':
                program.auto_issue_certificate = True
            elif mode == 'manual':
                program.auto_issue_certificate = False
            else:
                program.auto_issue_certificate = not program.auto_issue_certificate
            program.save(update_fields=['auto_issue_certificate'])
            mode_label = "Automatic upon course completion" if program.auto_issue_certificate else "Manual (Course Creator issues)"
            messages.success(request, f"Updated '{program.title}' certificate issuance to: {mode_label}.")
        return redirect(request.get_full_path())

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        is_staff_admin = bool(user.is_superuser or getattr(user, 'is_kodafriq_staff', False))

        if is_staff_admin:
            programs_qs = TrainingProgram.objects.select_related('creator').order_by('-created_at')
        else:
            programs_qs = TrainingProgram.objects.filter(creator=user).select_related('creator').order_by('-created_at')

        selected_program_id = self.request.GET.get('program', '').strip()
        status_filter = self.request.GET.get('status', 'pending').strip().lower()
        if status_filter not in ('pending', 'issued', 'all'):
            status_filter = 'pending'

        completed_qs = TrainingEnrolment.objects.filter(
            program__in=programs_qs,
            status=TrainingEnrolment.EnrolmentStatus.COMPLETED,
        ).select_related('program', 'candidate', 'candidate__user', 'certificate_issued_by').order_by('-completed_at', '-enrolled_at')

        if selected_program_id.isdigit():
            completed_qs = completed_qs.filter(program_id=int(selected_program_id))

        pending_count = completed_qs.filter(Q(certificate_id__isnull=True) | Q(certificate_id='')).count()
        issued_count = completed_qs.filter(certificate_id__isnull=False).exclude(certificate_id='').count()

        if status_filter == 'pending':
            enrolments = list(completed_qs.filter(Q(certificate_id__isnull=True) | Q(certificate_id='')))
        elif status_filter == 'issued':
            enrolments = list(completed_qs.filter(certificate_id__isnull=False).exclude(certificate_id=''))
        else:
            enrolments = list(completed_qs)

        context.update({
            'programs': programs_qs,
            'enrolments': enrolments,
            'selected_program_id': selected_program_id,
            'status_filter': status_filter,
            'pending_count': pending_count,
            'issued_count': issued_count,
            'manual_programs_count': programs_qs.filter(auto_issue_certificate=False).count(),
            'auto_programs_count': programs_qs.filter(auto_issue_certificate=True).count(),
        })
        return context


@method_decorator(require_POST, name='dispatch')
class CreatorIssueCertificateView(LoginRequiredMixin, View):
    """
    Allows the course creator (or Kodafriq staff/admin) to manually issue a
    verified certificate for a student who has completed the course.
    """
    def post(self, request, enrolment_id, *args, **kwargs):
        enrolment = get_object_or_404(
            TrainingEnrolment.objects.select_related('program', 'candidate', 'candidate__user'),
            pk=enrolment_id,
        )
        if not _can_manage_program_certificates(request.user, enrolment.program):
            return HttpResponseForbidden("Only the course creator or Kodafriq staff can issue certificates for this program.")

        if enrolment.status != TrainingEnrolment.EnrolmentStatus.COMPLETED:
            messages.warning(
                request,
                f"{enrolment.candidate.full_name} has not completed '{enrolment.program.title}' yet ({enrolment.progress_percentage}% progress)."
            )
        elif enrolment.certificate_id:
            messages.info(
                request,
                f"Certificate {enrolment.certificate_id} was already issued to {enrolment.candidate.full_name}."
            )
        else:
            cert_id = enrolment.issue_certificate(issued_by=request.user, save=True)
            calculate_candidate_score(enrolment.candidate)
            _notify_certificate_issued(enrolment.candidate.user, enrolment)
            messages.success(
                request,
                f"Issued accredited Certificate {cert_id} to {enrolment.candidate.full_name} for '{enrolment.program.title}'."
            )

        next_url = request.POST.get('next') or request.META.get('HTTP_REFERER') or reverse('training:creator_certificates')
        return redirect(next_url)


class TrainingCertificateView(DetailView):
    model = TrainingEnrolment
    template_name = 'training/certificate.html'
    context_object_name = 'enrolment'
    slug_field = 'certificate_id'
    slug_url_kwarg = 'certificate_id'

    def get_queryset(self):
        user = self.request.user
        base_qs = TrainingEnrolment.objects.filter(
            certificate_id__isnull=False
        ).exclude(certificate_id='').select_related('program', 'candidate', 'candidate__user').prefetch_related('program__skills_covered')
        if user.is_authenticated and (user.is_staff or getattr(user, 'role', None) == 'ADMIN' or getattr(user, 'is_kodafriq_staff', False)):
            return base_qs
        return base_qs.filter(
            status=TrainingEnrolment.EnrolmentStatus.COMPLETED
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        enrolment = self.object
        context['candidate'] = enrolment.candidate
        context['program'] = enrolment.program
        context['cert_config'] = CertificateTemplateConfig.get_solo()
        context['verified_score'] = enrolment.candidate.kodafriq_verified_score

        # Smart Return Navigation
        return_to = self.request.GET.get('return_to')
        candidate_id = self.request.GET.get('candidate_id')
        user = self.request.user
        is_employer = user.is_authenticated and (getattr(user, 'role', None) == 'EMPLOYER' or hasattr(user, 'employer_profile'))
        
        if return_to == 'talent_card' or (is_employer and enrolment and enrolment.candidate):
            cand_id = candidate_id or (enrolment.candidate.id if enrolment.candidate else None)
            if cand_id:
                context['return_url'] = reverse('dashboard:talent_card_public', kwargs={'pk': cand_id})
                context['return_label'] = "Back to Candidate Talent Card"
        elif return_to == 'applications':
            context['return_url'] = reverse('employers:application_list')
            context['return_label'] = "Back to Applications"
        elif return_to == 'talent_search':
            context['return_url'] = reverse('employers:talent_search')
            context['return_label'] = "Back to Candidates"
        elif user.is_authenticated:
            context['return_url'] = reverse('training:index')
            context['return_label'] = "Back to Training Programs"
        else:
            context['return_url'] = reverse('core:home')
            context['return_label'] = "Return to Kodafriq Home"

        return context


class TrainingCertificatePrintView(TrainingCertificateView):
    template_name = 'training/certificate_standalone_print.html'


class AdminCertificatePrintPreviewView(AdminCertificatePreviewView):
    template_name = 'training/certificate_standalone_print.html'
