import logging
from decimal import Decimal
from django.db import transaction
from django.db.models import F
from django.urls import reverse
from django.utils import timezone

from apps.dashboard.models import Notification, send_notification
from .models import (
    TrainingCoupon,
    CouponRedemption,
    TrainingEnrolment,
    ModuleProgress,
    TrainingPayment,
)

logger = logging.getLogger(__name__)


def convert_to_ghs(amount, currency):
    """Converts course tuition into Ghana Cedis (GHS) for Paystack Ghana checkout."""
    rate_map = {
        'GHS': Decimal('1.00'),
        'USD': Decimal('15.50'),
        'EUR': Decimal('16.80'),
        'GBP': Decimal('19.60'),
    }
    rate = rate_map.get(str(currency or 'USD').upper(), Decimal('15.50'))
    return (Decimal(str(amount or '0.00')) * rate).quantize(Decimal('0.01'))


def expected_paystack_kobo(payment):
    raw = payment.raw_response if isinstance(payment.raw_response, dict) else {}
    stored_kobo = raw.get('expected_amount_kobo')
    if stored_kobo is not None:
        try:
            val = int(stored_kobo)
            if val > 0:
                return val
        except (TypeError, ValueError):
            pass
    amount_ghs = convert_to_ghs(payment.net_amount_paid, payment.currency)
    return int((amount_ghs * Decimal('100.00')).quantize(Decimal('1')))


def verify_training_payment_with_gateway(payment, transaction_id=''):
    """
    Strictly verifies a TrainingPayment with its assigned payment gateway (Paystack or Flutterwave).
    Never permits mock/sandbox auto-approval, and validates status, reference, currency, and amount.
    Returns (verified: bool, error_message: str, gateway_data: dict).
    """
    gateway = (payment.gateway or '').upper()
    tx_id = str(transaction_id or '').strip()

    if gateway == TrainingPayment.Gateway.PAYSTACK:
        if tx_id and tx_id != payment.payment_ref:
            return False, "Paystack transaction reference does not match this checkout.", {}

        from apps.billing.services.paystack_ghana import PaystackGhanaService
        pstk = PaystackGhanaService()
        verified, gateway_data = pstk.verify_transaction(payment.payment_ref, allow_mock=False)
        if not verified or not isinstance(gateway_data, dict):
            err = gateway_data if isinstance(gateway_data, str) else "Paystack could not verify this payment."
            return False, err, {}

        gw_status = str(gateway_data.get('status', '')).lower()
        gw_ref = str(gateway_data.get('reference', '')).strip()
        gw_currency = str(gateway_data.get('currency', '')).upper()
        try:
            gw_amount_kobo = int(gateway_data.get('amount') or 0)
        except (TypeError, ValueError):
            gw_amount_kobo = 0

        min_kobo = expected_paystack_kobo(payment)
        if gw_status != 'success' or gw_ref != payment.payment_ref or gw_currency != 'GHS' or gw_amount_kobo < min_kobo or gw_amount_kobo <= 0:
            logger.warning(
                "Paystack verification mismatch for %s: status=%s ref=%s currency=%s amount=%s expected_kobo=%s",
                payment.payment_ref, gw_status, gw_ref, gw_currency, gw_amount_kobo, min_kobo
            )
            return False, "Paystack transaction amount, currency, or reference did not match.", gateway_data

        return True, "", gateway_data

    if gateway == TrainingPayment.Gateway.FLUTTERWAVE:
        from apps.billing.services.flutterwave import FlutterwaveService
        flw = FlutterwaveService()
        verified, gateway_data = flw.verify_transaction(tx_id or payment.payment_ref, tx_ref=payment.payment_ref, allow_mock=False)
        if not verified or not isinstance(gateway_data, dict):
            err = gateway_data if isinstance(gateway_data, str) else "Flutterwave could not verify this payment."
            return False, err, {}

        gw_status = str(gateway_data.get('status', '')).lower()
        gw_ref = str(gateway_data.get('tx_ref', '')).strip()
        gw_currency = str(gateway_data.get('currency', '')).upper()
        try:
            gw_amount = Decimal(str(gateway_data.get('amount') or '0.00'))
        except Exception:
            gw_amount = Decimal('0.00')

        if (
            gw_status != 'successful'
            or gw_ref != payment.payment_ref
            or gw_currency != str(payment.currency).upper()
            or gw_amount < payment.net_amount_paid
            or gw_amount <= Decimal('0.00')
        ):
            logger.warning(
                "Flutterwave verification mismatch for %s: status=%s tx_ref=%s currency=%s amount=%s expected=%s",
                payment.payment_ref, gw_status, gw_ref, gw_currency, gw_amount, payment.net_amount_paid
            )
            return False, "Flutterwave transaction amount, currency, or reference did not match.", gateway_data

        return True, "", gateway_data

    return False, f"Unsupported payment gateway '{gateway}'.", {}


def activate_paid_training_payment(payment_id, gateway_ref='', gateway_data=None):
    """
    Atomically and idempotently marks a TrainingPayment as SUCCESSFUL, activates
    TrainingEnrolment + ModuleProgress, records CouponRedemption once, and notifies
    the student and course creator.
    Returns (payment, enrolment, newly_activated).
    """
    with transaction.atomic():
        payment = TrainingPayment.objects.select_for_update().select_related(
            'program', 'program__creator', 'candidate', 'candidate__user', 'coupon'
        ).get(pk=payment_id)

        if payment.status == TrainingPayment.PaymentStatus.SUCCESSFUL:
            enrolment = payment.enrolment or TrainingEnrolment.objects.filter(
                candidate=payment.candidate, program=payment.program
            ).first()
            return payment, enrolment, False

        enrolment, created = TrainingEnrolment.objects.get_or_create(
            candidate=payment.candidate,
            program=payment.program,
            defaults={
                'status': TrainingEnrolment.EnrolmentStatus.IN_PROGRESS,
                'amount_paid': payment.net_amount_paid,
                'coupon_used': payment.coupon,
                'payment_reference': payment.payment_ref,
            }
        )
        if not created and enrolment.status == TrainingEnrolment.EnrolmentStatus.DROPPED:
            enrolment.status = TrainingEnrolment.EnrolmentStatus.IN_PROGRESS
            enrolment.amount_paid = payment.net_amount_paid
            enrolment.coupon_used = payment.coupon
            enrolment.payment_reference = payment.payment_ref
            enrolment.save(update_fields=['status', 'amount_paid', 'coupon_used', 'payment_reference'])

        merged_raw = dict(payment.raw_response) if isinstance(payment.raw_response, dict) else {}
        if isinstance(gateway_data, dict):
            merged_raw['verified_payload'] = gateway_data

        payment.enrolment = enrolment
        payment.mark_successful(gateway_ref=gateway_ref or payment.payment_ref, raw_data=merged_raw)

        if payment.coupon and not CouponRedemption.objects.filter(enrolment=enrolment, coupon=payment.coupon).exists():
            locked_coupon = TrainingCoupon.objects.select_for_update().get(id=payment.coupon.id)
            TrainingCoupon.objects.filter(id=locked_coupon.id).update(times_redeemed=F('times_redeemed') + 1)
            CouponRedemption.objects.create(
                coupon=locked_coupon,
                candidate=payment.candidate,
                program=payment.program,
                enrolment=enrolment,
                original_price=payment.gross_amount,
                discount_amount=payment.discount_amount,
                final_price_paid=payment.net_amount_paid,
            )

        for mod in payment.program.modules.all():
            ModuleProgress.objects.get_or_create(enrolment=enrolment, module=mod)

    # Notify student and creator after commit
    program = payment.program
    profile = payment.candidate
    send_notification(
        recipient=profile.user,
        title="Course Tuition Confirmed!",
        message=(
            f"Your payment of {payment.currency} {payment.net_amount_paid:.2f} for "
            f"'{program.title}' was confirmed. You now have full access to the classroom."
        ),
        notification_type=Notification.NotificationType.SYSTEM,
        link=reverse('training:learn', kwargs={'enrolment_id': enrolment.id}),
    )
    if program.creator:
        send_notification(
            recipient=program.creator,
            title="New Paid Student Enrollment!",
            message=(
                f"{profile.full_name} enrolled in your course '{program.title}'. "
                f"Creator earnings of ${payment.creator_earnings:.2f} credited to your ledger."
            ),
            notification_type=Notification.NotificationType.SYSTEM,
            link='/admin/training/trainingpayment/',
        )

    return payment, enrolment, True


def complete_free_or_100_coupon_enrolment(program, profile, coupon_obj=None, ip_address=None):
    """
    Atomically enrolls a candidate into a free course OR a 100%-discounted paid course.
    Raises ValueError if the course requires payment (> 0.00) or the coupon cannot be redeemed.
    """
    import uuid

    with transaction.atomic():
        existing = TrainingEnrolment.objects.filter(candidate=profile, program=program).first()
        if existing and existing.status != TrainingEnrolment.EnrolmentStatus.DROPPED:
            return existing, True

        gross_price = program.price if program.is_paid else Decimal('0.00')
        discount_amount = Decimal('0.00')
        final_price = gross_price
        locked_coupon = None

        if coupon_obj:
            locked_coupon = TrainingCoupon.objects.select_for_update().get(id=coupon_obj.id)
            is_valid, err_msg, disc, fin = locked_coupon.validate_for_candidate(program, profile)
            if not is_valid:
                raise ValueError(err_msg)
            discount_amount = disc
            final_price = fin

        if final_price > Decimal('0.00'):
            raise ValueError(
                f"Tuition payment required ({program.currency} {final_price:.2f}). Please complete checkout."
            )

        if existing and existing.status == TrainingEnrolment.EnrolmentStatus.DROPPED:
            enrolment = existing
            enrolment.status = TrainingEnrolment.EnrolmentStatus.IN_PROGRESS
            enrolment.amount_paid = Decimal('0.00')
            enrolment.coupon_used = locked_coupon
            enrolment.save(update_fields=['status', 'amount_paid', 'coupon_used'])
        else:
            enrolment = TrainingEnrolment.objects.create(
                candidate=profile,
                program=program,
                status=TrainingEnrolment.EnrolmentStatus.IN_PROGRESS,
                amount_paid=Decimal('0.00'),
                coupon_used=locked_coupon,
            )

        if locked_coupon:
            TrainingCoupon.objects.filter(id=locked_coupon.id).update(times_redeemed=F('times_redeemed') + 1)
            CouponRedemption.objects.create(
                coupon=locked_coupon,
                candidate=profile,
                program=program,
                enrolment=enrolment,
                original_price=gross_price,
                discount_amount=discount_amount,
                final_price_paid=Decimal('0.00'),
            )

        for mod in program.modules.all():
            ModuleProgress.objects.get_or_create(enrolment=enrolment, module=mod)

        payment_ref = f"KODA-FREE-{uuid.uuid4().hex[:8].upper()}"
        TrainingPayment.objects.create(
            payment_ref=payment_ref,
            program=program,
            candidate=profile,
            enrolment=enrolment,
            creator=program.creator,
            coupon=locked_coupon,
            gross_amount=gross_price,
            discount_amount=discount_amount,
            net_amount_paid=Decimal('0.00'),
            currency=program.currency,
            creator_share_percent=program.creator_share_percentage,
            creator_earnings=Decimal('0.00'),
            platform_fee=Decimal('0.00'),
            creator_payout_status=TrainingPayment.CreatorPayoutStatus.NOT_APPLICABLE,
            gateway=TrainingPayment.Gateway.COUPON_FREE if locked_coupon else TrainingPayment.Gateway.MANUAL,
            status=TrainingPayment.PaymentStatus.SUCCESSFUL,
            settled_at=timezone.now(),
            ip_address=ip_address,
        )

    return enrolment, False
