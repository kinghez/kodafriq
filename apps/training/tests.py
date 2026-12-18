from decimal import Decimal
import hashlib
import hmac
import io
import json
import os
from unittest.mock import patch, MagicMock
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, Client
from django.urls import reverse
from apps.accounts.models import User, CandidateProfile
from apps.billing.models import PaymentGatewayConfig
from .models import (
    TrainingProgram, ProgramModule, ModuleLesson, LessonProgress, TrainingEnrolment,
    TrainingCoupon, CouponRedemption, TrainingPayment, TrainingMaterial
)


class _MockHTTPResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


class TrainingPaymentAndAnalyticsTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.staff_creator = User.objects.create_user(
            username='creator_staff',
            email='creator@kodafriq.com',
            password='Password123!',
            first_name='Eugenia',
            last_name='Skep',
            role=User.Role.STAFF,
        )
        self.admin_user = User.objects.create_user(
            username='admin_user',
            email='admin@kodafriq.com',
            password='Password123!',
            role=User.Role.ADMIN,
            is_staff=True,
            is_superuser=True,
        )
        self.candidate_user = User.objects.create_user(
            username='candidate1',
            email='candidate@kodafriq.com',
            password='Password123!',
            first_name='Kwame',
            last_name='Mensah',
            role=User.Role.CANDIDATE,
        )
        self.candidate_profile, _ = CandidateProfile.objects.get_or_create(
            user=self.candidate_user,
        )

        self.gateway_cfg = PaymentGatewayConfig.objects.create(
            default_gateway=PaymentGatewayConfig.GatewayChoice.PAYSTACK,
            paystack_enabled=True,
            paystack_mode=PaymentGatewayConfig.Mode.TEST,
            paystack_public_key='pk_test_real_unit_key_12345',
            paystack_secret_key='sk_test_real_unit_sec_67890',
            flutterwave_enabled=True,
            flutterwave_mode=PaymentGatewayConfig.Mode.TEST,
            flutterwave_public_key='FLWPUBK_TEST-realunitkey-X',
            flutterwave_secret_key='FLWSECK_TEST-realunitsec-X',
            flutterwave_secret_hash='flw_unit_secret_hash',
            is_active=True,
        )

        self.paid_program = TrainingProgram.objects.create(
            title='Intermediate IT Skills for Remote Work',
            description='Essential IT skills training',
            creator=self.staff_creator,
            creator_share_percentage=Decimal('70.00'),
            is_free=False,
            price=Decimal('40.00'),
            currency='USD',
            is_active=True,
        )
        self.module1 = ProgramModule.objects.create(
            program=self.paid_program,
            title='Computers & Operating Systems',
            order=1,
            content='<p>Module content</p>',
        )

    def test_unified_checkout_ui_hides_gateway_selection_and_sandbox_popups(self):
        self.client.force_login(self.candidate_user)

        detail_resp = self.client.get(reverse('training:detail', kwargs={'pk': self.paid_program.pk}))
        self.assertEqual(detail_resp.status_code, 200)
        self.assertContains(detail_resp, '<span class="kf-payable-amount">$40.00</span>')
        self.assertNotContains(detail_resp, 'btn-pay-flutterwave')
        self.assertNotContains(detail_resp, 'btn-pay-paystack')
        self.assertNotContains(detail_resp, 'SANDBOX SIMULATION')

        checkout_resp = self.client.get(reverse('training:checkout', kwargs={'pk': self.paid_program.pk}))
        self.assertEqual(checkout_resp.status_code, 200)
        self.assertContains(checkout_resp, 'btn-complete-payment')
        self.assertNotContains(checkout_resp, 'btn-pay-flutterwave')
        self.assertNotContains(checkout_resp, 'btn-pay-paystack')
        self.assertNotContains(checkout_resp, 'SANDBOX SIMULATION')

    @patch('apps.billing.services.paystack_ghana.requests.get')
    @patch('apps.billing.services.paystack_ghana.requests.post')
    def test_70_percent_coupon_uses_paystack_first_and_blocks_free_bypass(self, mock_post, mock_get):
        coupon = TrainingCoupon.objects.create(
            code='SAVE70',
            discount_type=TrainingCoupon.DiscountType.PERCENTAGE,
            discount_value=Decimal('70.00'),
            max_redemptions=10,
            is_active=True,
        )
        self.client.force_login(self.candidate_user)

        # 1. Validate 70% discount -> 30% payable ($12.00 = GHS 186.00)
        val_resp = self.client.post(
            reverse('training:validate_coupon', kwargs={'pk': self.paid_program.pk}),
            data={'code': 'SAVE70'},
        )
        self.assertEqual(val_resp.status_code, 200)
        val_data = val_resp.json()
        self.assertTrue(val_data['valid'])
        self.assertFalse(val_data['is_100_percent_free'])
        self.assertEqual(val_data['discount_amount'], '28.00')
        self.assertEqual(val_data['final_price'], '12.00')
        self.assertEqual(val_data['final_price_ghs'], '186.00')

        # 2. Direct /enroll/ POST with a 70% coupon MUST NOT enroll candidate
        enroll_resp = self.client.post(
            reverse('training:enroll', kwargs={'pk': self.paid_program.pk}),
            data={'coupon_code': 'SAVE70'},
        )
        self.assertEqual(enroll_resp.status_code, 302)
        self.assertFalse(
            TrainingEnrolment.objects.filter(candidate=self.candidate_profile, program=self.paid_program).exists()
        )

        # 3. Checkout page pre-applies ?coupon=SAVE70 cleanly
        checkout_resp = self.client.get(
            f"{reverse('training:checkout', kwargs={'pk': self.paid_program.pk})}?coupon=SAVE70"
        )
        self.assertEqual(checkout_resp.status_code, 200)
        self.assertContains(checkout_resp, 'USD 12.00')
        self.assertContains(checkout_resp, 'GHS <span id="kf-final-ghs">186.00</span>')

        # 4. Initiate automatically tries Paystack first (default)
        mock_post.return_value = _MockHTTPResponse(200, {
            'status': True,
            'data': {
                'authorization_url': 'https://checkout.paystack.com/test_auth_70',
                'access_code': 'acc_70',
            },
        })
        init_resp = self.client.post(
            reverse('training:checkout_initiate', kwargs={'pk': self.paid_program.pk}),
            data={'coupon_code': 'SAVE70'},
            content_type='application/json',
        )
        self.assertEqual(init_resp.status_code, 200)
        init_data = init_resp.json()
        self.assertFalse(init_data['is_free'])
        self.assertEqual(init_data['gateway'], 'PAYSTACK')
        self.assertEqual(init_data['amount'], 12.0)
        self.assertEqual(init_data['amount_ghs'], 186.0)
        self.assertEqual(init_data['amount_kobo'], 18600)
        self.assertEqual(init_data['checkout_url'], 'https://checkout.paystack.com/test_auth_70')
        self.assertFalse(init_data['failover_used'])
        payment_ref = init_data['payment_ref']

        # 5. Tampered / underpaid Paystack verification MUST FAIL without enrolling
        mock_get.return_value = _MockHTTPResponse(200, {
            'status': True,
            'data': {
                'status': 'success',
                'reference': payment_ref,
                'currency': 'GHS',
                'amount': 100,  # Underpaid (GHS 1.00 instead of GHS 186.00)
            },
        })
        bad_verify = self.client.post(
            reverse('training:checkout_verify', kwargs={'pk': self.paid_program.pk}),
            data={'payment_ref': payment_ref, 'transaction_id': payment_ref},
            content_type='application/json',
        )
        self.assertEqual(bad_verify.status_code, 400)
        self.assertFalse(
            TrainingEnrolment.objects.filter(candidate=self.candidate_profile, program=self.paid_program).exists()
        )

        # 6. Mismatched Paystack reference MUST FAIL
        mismatch_verify = self.client.post(
            reverse('training:checkout_verify', kwargs={'pk': self.paid_program.pk}),
            data={'payment_ref': payment_ref, 'transaction_id': 'OTHER-TX-REF'},
            content_type='application/json',
        )
        self.assertEqual(mismatch_verify.status_code, 400)
        self.assertFalse(
            TrainingEnrolment.objects.filter(candidate=self.candidate_profile, program=self.paid_program).exists()
        )

        # 7. Exact Paystack callback confirmation activates enrollment & records 30% payment
        mock_get.return_value = _MockHTTPResponse(200, {
            'status': True,
            'data': {
                'id': 998877,
                'status': 'success',
                'reference': payment_ref,
                'currency': 'GHS',
                'amount': 18600,
            },
        })
        cb_resp = self.client.get(
            f"{reverse('training:checkout_callback', kwargs={'pk': self.paid_program.pk})}?reference={payment_ref}"
        )
        self.assertEqual(cb_resp.status_code, 302)

        payment = TrainingPayment.objects.get(payment_ref=payment_ref)
        self.assertEqual(payment.status, TrainingPayment.PaymentStatus.SUCCESSFUL)
        self.assertEqual(payment.gross_amount, Decimal('40.00'))
        self.assertEqual(payment.discount_amount, Decimal('28.00'))
        self.assertEqual(payment.net_amount_paid, Decimal('12.00'))
        self.assertEqual(payment.creator_earnings, Decimal('8.40'))
        self.assertEqual(payment.platform_fee, Decimal('3.60'))
        self.assertEqual(payment.creator_payout_status, TrainingPayment.CreatorPayoutStatus.PENDING)
        self.assertEqual(payment.creator, self.staff_creator)

        enrolment = TrainingEnrolment.objects.get(candidate=self.candidate_profile, program=self.paid_program)
        self.assertEqual(enrolment.amount_paid, Decimal('12.00'))
        coupon.refresh_from_db()
        self.assertEqual(coupon.times_redeemed, 1)
        self.assertEqual(CouponRedemption.objects.count(), 1)

        from django.http import Http404, HttpResponse as DjangoHttpResponse
        from apps.training.views import _get_authorized_enrolment

        # Authorized paid enrolment passes TrainingLearnView gate
        with patch('apps.training.views.render', return_value=DjangoHttpResponse('OK')):
            learn_resp = self.client.get(reverse('training:learn', kwargs={'enrolment_id': enrolment.id}))
            self.assertEqual(learn_resp.status_code, 200)

        # Enrolment backed by an unsettled payment reference is blocked (Http404)
        payment.status = TrainingPayment.PaymentStatus.PENDING
        payment.save(update_fields=['status'])
        with self.assertRaises(Http404):
            _get_authorized_enrolment(enrolment.id, self.candidate_profile)
        payment.status = TrainingPayment.PaymentStatus.SUCCESSFUL
        payment.save(update_fields=['status'])

    @patch('requests.get')
    @patch('requests.post')
    def test_automatic_failover_from_paystack_to_flutterwave(self, mock_post, mock_get):
        self.client.force_login(self.candidate_user)

        called_urls = []

        def post_side_effect(url, **kwargs):
            called_urls.append(url)
            if 'api.paystack.co' in url:
                return _MockHTTPResponse(503, {'status': False, 'message': 'Paystack gateway unavailable'})
            if 'api.flutterwave.com' in url:
                return _MockHTTPResponse(200, {
                    'status': 'success',
                    'data': {'link': 'https://checkout.flutterwave.com/pay/flw_fallback_123'},
                })
            raise AssertionError(f"Unexpected POST URL: {url}")

        mock_post.side_effect = post_side_effect

        init_resp = self.client.post(
            reverse('training:checkout_initiate', kwargs={'pk': self.paid_program.pk}),
            data={},
            content_type='application/json',
        )
        self.assertEqual(init_resp.status_code, 200)
        self.assertEqual(len(called_urls), 2)
        self.assertIn('api.paystack.co', called_urls[0])
        self.assertIn('api.flutterwave.com', called_urls[1])

        init_data = init_resp.json()
        self.assertEqual(init_data['gateway'], 'FLUTTERWAVE')
        self.assertTrue(init_data['failover_used'])
        self.assertEqual(init_data['checkout_url'], 'https://checkout.flutterwave.com/pay/flw_fallback_123')
        payment_ref = init_data['payment_ref']

        # Cancelled Flutterwave callback must NOT enroll
        cancel_cb = self.client.get(
            f"{reverse('training:checkout_callback', kwargs={'pk': self.paid_program.pk})}?tx_ref={payment_ref}&status=cancelled"
        )
        self.assertEqual(cancel_cb.status_code, 302)
        self.assertFalse(
            TrainingEnrolment.objects.filter(candidate=self.candidate_profile, program=self.paid_program).exists()
        )

        # Valid Flutterwave callback verifies numeric transaction_id & activates enrollment
        mock_get.return_value = _MockHTTPResponse(200, {
            'status': 'success',
            'data': {
                'id': 55443322,
                'status': 'successful',
                'tx_ref': payment_ref,
                'currency': 'USD',
                'amount': 40.0,
            },
        })
        ok_cb = self.client.get(
            f"{reverse('training:checkout_callback', kwargs={'pk': self.paid_program.pk})}?tx_ref={payment_ref}&transaction_id=55443322&status=successful"
        )
        self.assertEqual(ok_cb.status_code, 302)

        payment = TrainingPayment.objects.get(payment_ref=payment_ref)
        self.assertEqual(payment.status, TrainingPayment.PaymentStatus.SUCCESSFUL)
        self.assertEqual(payment.gateway, TrainingPayment.Gateway.FLUTTERWAVE)
        self.assertEqual(payment.creator_earnings, Decimal('28.00'))
        self.assertEqual(payment.platform_fee, Decimal('12.00'))
        self.assertTrue(
            TrainingEnrolment.objects.filter(candidate=self.candidate_profile, program=self.paid_program).exists()
        )

    @patch('apps.billing.services.paystack_ghana.requests.post')
    def test_paystack_charge_success_webhook_activates_enrolment_idempotently(self, mock_pstk_post):
        TrainingCoupon.objects.create(
            code='SAVE70',
            discount_type=TrainingCoupon.DiscountType.PERCENTAGE,
            discount_value=Decimal('70.00'),
            max_redemptions=10,
            is_active=True,
        )
        self.client.force_login(self.candidate_user)

        mock_pstk_post.return_value = _MockHTTPResponse(200, {
            'status': True,
            'data': {'authorization_url': 'https://checkout.paystack.com/wh_test', 'access_code': 'acc_wh'},
        })
        init_resp = self.client.post(
            reverse('training:checkout_initiate', kwargs={'pk': self.paid_program.pk}),
            data={'coupon_code': 'SAVE70'},
            content_type='application/json',
        )
        payment_ref = init_resp.json()['payment_ref']

        # Underpaid webhook must NOT enroll
        bad_payload = json.dumps({
            'event': 'charge.success',
            'data': {'reference': payment_ref, 'status': 'success', 'currency': 'GHS', 'amount': 500},
        }).encode('utf-8')
        bad_sig = hmac.new(b'sk_test_real_unit_sec_67890', bad_payload, hashlib.sha512).hexdigest()
        bad_wh = self.client.post(
            reverse('billing:paystack_webhook'),
            data=bad_payload,
            content_type='application/json',
            HTTP_X_PAYSTACK_SIGNATURE=bad_sig,
        )
        self.assertEqual(bad_wh.status_code, 200)
        self.assertFalse(
            TrainingEnrolment.objects.filter(candidate=self.candidate_profile, program=self.paid_program).exists()
        )

        # Exact webhook activates enrollment once even if replayed
        ok_payload = json.dumps({
            'event': 'charge.success',
            'data': {'reference': payment_ref, 'status': 'success', 'currency': 'GHS', 'amount': 18600},
        }).encode('utf-8')
        ok_sig = hmac.new(b'sk_test_real_unit_sec_67890', ok_payload, hashlib.sha512).hexdigest()
        for _ in range(2):
            wh_resp = self.client.post(
                reverse('billing:paystack_webhook'),
                data=ok_payload,
                content_type='application/json',
                HTTP_X_PAYSTACK_SIGNATURE=ok_sig,
            )
            self.assertEqual(wh_resp.status_code, 200)

        payment = TrainingPayment.objects.get(payment_ref=payment_ref)
        self.assertEqual(payment.status, TrainingPayment.PaymentStatus.SUCCESSFUL)
        self.assertEqual(CouponRedemption.objects.count(), 1)
        self.assertTrue(
            TrainingEnrolment.objects.filter(candidate=self.candidate_profile, program=self.paid_program).exists()
        )

    def test_100_percent_coupon_free_checkout(self):
        TrainingCoupon.objects.create(
            code='FIRST50',
            discount_type=TrainingCoupon.DiscountType.PERCENTAGE,
            discount_value=Decimal('100.00'),
            max_redemptions=50,
            is_active=True,
        )
        self.client.force_login(self.candidate_user)

        init_resp = self.client.post(
            reverse('training:checkout_initiate', kwargs={'pk': self.paid_program.pk}),
            data={'coupon_code': 'FIRST50'},
            content_type='application/json',
        )
        self.assertEqual(init_resp.status_code, 200)
        init_data = init_resp.json()
        self.assertTrue(init_data['is_free'])

        payment = TrainingPayment.objects.get(candidate=self.candidate_profile, program=self.paid_program)
        self.assertEqual(payment.gateway, TrainingPayment.Gateway.COUPON_FREE)
        self.assertEqual(payment.net_amount_paid, Decimal('0.00'))
        self.assertEqual(payment.creator_payout_status, TrainingPayment.CreatorPayoutStatus.NOT_APPLICABLE)

    def test_unconfigured_or_disabled_gateways_rejected_never_auto_enroll(self):
        # 1. Mock/blank keys even with enabled=True must NOT pass readiness or auto-verify
        self.gateway_cfg.paystack_public_key = ''
        self.gateway_cfg.paystack_secret_key = ''
        self.gateway_cfg.flutterwave_public_key = 'FLWPUBK_TEST_mock_kodafriq_key'
        self.gateway_cfg.flutterwave_secret_key = 'FLWSECK_TEST_mock_kodafriq_key'
        self.gateway_cfg.save()
        self.assertEqual(self.gateway_cfg.get_ordered_active_gateways(), [])

        self.client.force_login(self.candidate_user)
        resp = self.client.post(
            reverse('training:checkout_initiate', kwargs={'pk': self.paid_program.pk}),
            data={},
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 400)

        # 2. A pending payment cannot be verified when keys are missing/mock
        pending = TrainingPayment.objects.create(
            payment_ref='KODA-TRN-2026-MOCKFAIL',
            program=self.paid_program,
            candidate=self.candidate_profile,
            gross_amount=Decimal('40.00'),
            net_amount_paid=Decimal('40.00'),
            currency='USD',
            gateway=TrainingPayment.Gateway.PAYSTACK,
            status=TrainingPayment.PaymentStatus.PENDING,
        )
        verify_resp = self.client.post(
            reverse('training:checkout_verify', kwargs={'pk': self.paid_program.pk}),
            data={'payment_ref': pending.payment_ref, 'transaction_id': pending.payment_ref},
            content_type='application/json',
        )
        self.assertEqual(verify_resp.status_code, 400)
        self.assertFalse(
            TrainingEnrolment.objects.filter(candidate=self.candidate_profile, program=self.paid_program).exists()
        )

    def test_program_and_coupon_validation_prevents_accidental_free_course(self):
        bad_prog = TrainingProgram(
            title='Misconfigured Paid Course',
            description='Test',
            is_free=True,
            price=Decimal('40.00'),
        )
        with self.assertRaises(ValidationError):
            bad_prog.full_clean()

        bad_coupon = TrainingCoupon(
            code='OVER100',
            discount_type=TrainingCoupon.DiscountType.PERCENTAGE,
            discount_value=Decimal('150.00'),
        )
        with self.assertRaises(ValidationError):
            bad_coupon.full_clean()

        partial = TrainingCoupon(
            code='MOSTLYOFF',
            discount_type=TrainingCoupon.DiscountType.PERCENTAGE,
            discount_value=Decimal('99.00'),
        )
        disc, fin = partial.calculate_discount(Decimal('0.05'))
        self.assertEqual(fin, Decimal('0.01'))
        self.assertEqual(disc, Decimal('0.04'))

    def test_staff_revenue_analytics_and_csv_export(self):
        enrolment = TrainingEnrolment.objects.create(
            candidate=self.candidate_profile,
            program=self.paid_program,
            amount_paid=Decimal('40.00'),
        )
        payment = TrainingPayment.objects.create(
            payment_ref='KODA-TRN-TEST-001',
            program=self.paid_program,
            candidate=self.candidate_profile,
            enrolment=enrolment,
            creator=self.staff_creator,
            gross_amount=Decimal('40.00'),
            net_amount_paid=Decimal('40.00'),
            currency='USD',
            creator_share_percent=Decimal('70.00'),
            gateway=TrainingPayment.Gateway.FLUTTERWAVE,
        )
        payment.mark_successful(gateway_ref='FLW-TEST-99')

        # Candidate should not access staff analytics
        self.client.force_login(self.candidate_user)
        cand_resp = self.client.get(reverse('training:staff_revenue_analytics'))
        self.assertEqual(cand_resp.status_code, 302)

        # Staff creator / Admin can access analytics with filters and export CSV
        self.client.force_login(self.staff_creator)
        analytics_resp = self.client.get(
            reverse('training:staff_revenue_analytics'),
            {'course': self.paid_program.id, 'creator': self.staff_creator.id, 'status': 'SUCCESSFUL'},
        )
        self.assertEqual(analytics_resp.status_code, 200)
        self.assertContains(analytics_resp, 'KODA-TRN-TEST-001')
        self.assertContains(analytics_resp, 'Eugenia Skep')
        self.assertContains(analytics_resp, '$28.00')

        export_resp = self.client.get(
            reverse('training:staff_revenue_export'),
            {'course': self.paid_program.id},
        )
        self.assertEqual(export_resp.status_code, 200)
        self.assertEqual(export_resp['Content-Type'], 'text/csv')
        csv_body = export_resp.content.decode('utf-8')
        self.assertIn('KODA-TRN-TEST-001', csv_body)
        self.assertIn('28.00', csv_body)
        self.assertIn('12.00', csv_body)

        # Admin changelist & creator payout disbursement action
        self.client.force_login(self.admin_user)
        admin_list_resp = self.client.get(reverse('admin:training_trainingpayment_changelist'))
        self.assertEqual(admin_list_resp.status_code, 200)
        self.assertContains(admin_list_resp, 'KODA-TRN-TEST-001')

        action_resp = self.client.post(
            reverse('admin:training_trainingpayment_changelist'),
            {'action': 'mark_disbursed_to_creator', '_selected_action': [str(payment.id)]},
        )
        self.assertEqual(action_resp.status_code, 302)
        payment.refresh_from_db()
        self.assertEqual(payment.creator_payout_status, TrainingPayment.CreatorPayoutStatus.PAID)
        self.assertIsNotNone(payment.creator_paid_at)


class TrainingCareerWizeLMSAndMediaTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.admin_user = User.objects.create_user(
            username='admin_lms',
            email='admin_lms@kodafriq.com',
            password='Password123!',
            role=User.Role.ADMIN,
            is_staff=True,
            is_superuser=True,
        )
        self.candidate_user = User.objects.create_user(
            username='learner_cand',
            email='learner@kodafriq.com',
            password='Password123!',
            first_name='Abena',
            last_name='Boateng',
            role=User.Role.CANDIDATE,
        )
        self.candidate_profile = CandidateProfile.objects.filter(user=self.candidate_user).first()
        if not self.candidate_profile:
            self.candidate_profile = CandidateProfile.objects.create(user=self.candidate_user)

        self.program = TrainingProgram.objects.create(
            title='Clinical Pathology & ICD Coding',
            description='Medical training curriculum',
            is_free=True,
            price=Decimal('0.00'),
            is_active=True,
        )
        self.module = ProgramModule.objects.create(
            program=self.program,
            title='Skeletal Diseases & Diagnosis',
            order=1,
            content='<p>Module overview</p>',
        )
        self.lesson_reading = ModuleLesson.objects.create(
            module=self.module,
            order=1,
            title='Diseases of the Skeletal System',
            lesson_type=ModuleLesson.LessonType.CONTENT,
            content='<p class="kf-img-left">Fractures get all the glory...</p>',
        )
        self.lesson_matching = ModuleLesson.objects.create(
            module=self.module,
            order=2,
            title='Terminology L-O: Skeletal Diseases Matching',
            lesson_type=ModuleLesson.LessonType.MATCHING_QUIZ,
            matching_title='Matching',
            matching_instructions='Drag and drop the answers to the correct questions.',
            matching_pairs=[
                {'question': 'Tumor derived from blood cells', 'answer': 'Multiple myeloma'},
                {'question': 'Benign lesion in bone', 'answer': 'Osteoid osteoma'},
            ],
        )
        self.enrolment = TrainingEnrolment.objects.create(
            candidate=self.candidate_profile,
            program=self.program,
            status=TrainingEnrolment.EnrolmentStatus.IN_PROGRESS,
        )

    def test_admin_media_upload_endpoint(self):
        self.client.force_login(self.admin_user)
        dummy_file = SimpleUploadedFile("sample_scan.png", b"\x89PNG\r\n\x1a\n\x00\x00", content_type="image/png")
        resp = self.client.post(
            reverse('training:admin_upload_media'),
            {'file': dummy_file},
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn('location', data)
        self.assertIn('sample_scan.png', data['location'])

    def test_unauthorized_user_cannot_upload_media(self):
        self.client.force_login(self.candidate_user)
        dummy_file = SimpleUploadedFile("test.png", b"test", content_type="image/png")
        resp = self.client.post(
            reverse('training:admin_upload_media'),
            {'file': dummy_file},
        )
        self.assertEqual(resp.status_code, 403)

    def test_careerwize_learn_view_pagination_and_outline(self):
        self.client.force_login(self.candidate_user)
        learn_url = reverse('training:learn', kwargs={'enrolment_id': self.enrolment.id})
        resp = self.client.get(learn_url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Kodafriq Academy')
        self.assertContains(resp, 'Diseases of the Skeletal System')
        self.assertContains(resp, 'Page')
        self.assertContains(resp, 'Outline')

    def test_interactive_matching_quiz_submission(self):
        self.client.force_login(self.candidate_user)
        submit_url = reverse(
            'training:lesson_matching_submit',
            kwargs={'enrolment_id': self.enrolment.id, 'lesson_id': self.lesson_matching.id}
        )

        # 1. Partial/Wrong Submission
        wrong_payload = {
            'pairs': [
                {'question': 'Tumor derived from blood cells', 'answer': 'Osteoid osteoma'},
                {'question': 'Benign lesion in bone', 'answer': 'Multiple myeloma'},
            ]
        }
        resp = self.client.post(submit_url, data=wrong_payload, content_type='application/json')
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertFalse(data['all_correct'])
        self.assertEqual(data['score'], 0)

        # 2. Perfect Submission
        correct_payload = {
            'pairs': [
                {'question': 'Tumor derived from blood cells', 'answer': 'Multiple myeloma'},
                {'question': 'Benign lesion in bone', 'answer': 'Osteoid osteoma'},
            ]
        }
        resp = self.client.post(submit_url, data=correct_payload, content_type='application/json')
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data['all_correct'])
        self.assertEqual(data['score'], 2)

        # Verify LessonProgress updated
        lp = LessonProgress.objects.filter(enrolment=self.enrolment, lesson=self.lesson_matching).first()
        self.assertIsNotNone(lp)
        self.assertTrue(lp.is_completed)
        self.assertTrue(lp.matching_completed)

    def test_lesson_complete_view(self):
        self.client.force_login(self.candidate_user)
        complete_url = reverse(
            'training:lesson_complete',
            kwargs={'enrolment_id': self.enrolment.id, 'lesson_id': self.lesson_reading.id}
        )
        resp = self.client.post(complete_url)
        self.assertEqual(resp.status_code, 302)
        lp = LessonProgress.objects.filter(enrolment=self.enrolment, lesson=self.lesson_reading).first()
        self.assertIsNotNone(lp)
        self.assertTrue(lp.is_completed)

    def test_lesson_quiz_questions_sync_and_submission(self):
        # Create a dedicated QUIZ lesson with quiz_questions_data
        quiz_lesson = ModuleLesson.objects.create(
            module=self.module,
            order=4,
            title="Knowledge Check Quiz",
            lesson_type=ModuleLesson.LessonType.QUIZ,
            quiz_questions_data=[
                {
                    'prompt': 'Which is part of clinical care?',
                    'explanation': 'Diagnosing is direct clinical care.',
                    'options': [
                        {'text': 'Submitting insurance claims', 'is_correct': False},
                        {'text': 'Diagnosing and treating patients', 'is_correct': True},
                        {'text': 'Recording payments', 'is_correct': False},
                    ]
                }
            ]
        )

        # Verify sync created ModuleQuizQuestion & ModuleQuizOption
        self.assertEqual(quiz_lesson.quiz_questions.count(), 1)
        q = quiz_lesson.quiz_questions.first()
        self.assertEqual(q.prompt, 'Which is part of clinical care?')
        self.assertEqual(q.options.count(), 3)
        correct_opt = q.options.filter(is_correct=True).first()
        self.assertEqual(correct_opt.text, 'Diagnosing and treating patients')

        # Test submitting quiz answer via quiz_submit
        self.client.force_login(self.candidate_user)
        submit_url = reverse(
            'training:quiz_submit',
            kwargs={'enrolment_id': self.enrolment.id, 'module_id': self.module.id}
        )
        resp = self.client.post(submit_url, data={
            'lesson_id': quiz_lesson.id,
            f'question_{q.id}': correct_opt.id
        })
        self.assertEqual(resp.status_code, 302)

        # Verify LessonProgress is now completed
        lp = LessonProgress.objects.filter(enrolment=self.enrolment, lesson=quiz_lesson).first()
        self.assertIsNotNone(lp)
        self.assertTrue(lp.is_completed)

    def test_matching_lesson_renders_cleanly_without_500_error(self):
        """
        Verify that a lesson with matching pairs configured as {question, answer}
        renders without template VariableDoesNotExist error (500 Server Error).
        """
        self.client.force_login(self.candidate_user)
        matching_lesson = ModuleLesson.objects.create(
            module=self.module,
            order=5,
            title="Healthcare Provider Matching",
            lesson_type=ModuleLesson.LessonType.MATCHING_QUIZ,
            matching_title="Matching",
            matching_instructions="<h3>Match the Healthcare Provider</h3><p>Match each provider.</p>",
            matching_pairs=[
                {"question": "Physician practice", "answer": "Laboratory tests and medical imagi"},
                {"question": "Diagnostic centre", "answer": "Specialist medical care"},
            ],
        )

        learn_url = reverse('training:learn', kwargs={'enrolment_id': self.enrolment.id})
        resp = self.client.get(f"{learn_url}?lesson={matching_lesson.id}")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Healthcare Provider Matching")
        self.assertContains(resp, "Physician practice")
        self.assertContains(resp, "Diagnostic centre")
        self.assertContains(resp, "Specialist medical care")

    def test_quiz_submission_feedback_ajax_indicators(self):
        """
        Verify that submitting quiz answers returns detailed per-question indicators
        (selected option, is_correct, correct answer, explanation).
        """
        quiz_lesson = ModuleLesson.objects.create(
            module=self.module,
            order=6,
            title="Knowledge Check",
            lesson_type=ModuleLesson.LessonType.QUIZ,
            quiz_questions_data=[
                {
                    'prompt': 'Which is part of clinical care?',
                    'explanation': 'Diagnosing is clinical.',
                    'options': [
                        {'text': 'Submitting insurance claims', 'is_correct': False},
                        {'text': 'Diagnosing and treating patients', 'is_correct': True},
                    ]
                },
                {
                    'prompt': 'What is medical billing concerned with?',
                    'explanation': 'Billing manages payments.',
                    'options': [
                        {'text': 'Treating patients', 'is_correct': False},
                        {'text': 'Requesting and managing payment', 'is_correct': True},
                    ]
                }
            ]
        )

        questions = list(quiz_lesson.quiz_questions.prefetch_related('options').order_by('order'))
        q1 = questions[0]
        q2 = questions[1]
        q1_wrong = q1.options.filter(is_correct=False).first()
        q2_correct = q2.options.filter(is_correct=True).first()

        self.client.force_login(self.candidate_user)
        submit_url = reverse(
            'training:quiz_submit',
            kwargs={'enrolment_id': self.enrolment.id, 'module_id': self.module.id}
        )
        resp = self.client.post(
            submit_url,
            data={
                'lesson_id': quiz_lesson.id,
                f'question_{q1.id}': q1_wrong.id,
                f'question_{q2.id}': q2_correct.id,
                'ajax': '1',
            },
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            HTTP_ACCEPT='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data['success'])
        self.assertEqual(data['total_questions'], 2)
        self.assertEqual(data['correct_count'], 1)
        self.assertEqual(data['score_percentage'], 50.0)

        # Inspect question feedback
        q1_fb = next(q for q in data['questions'] if q['question_id'] == q1.id)
        self.assertFalse(q1_fb['is_correct'])
        self.assertEqual(q1_fb['selected_option_id'], q1_wrong.id)
        self.assertEqual(q1_fb['correct_option_text'], 'Diagnosing and treating patients')
        self.assertEqual(q1_fb['explanation'], 'Diagnosing is clinical.')

        q2_fb = next(q for q in data['questions'] if q['question_id'] == q2.id)
        self.assertTrue(q2_fb['is_correct'])
        self.assertEqual(q2_fb['selected_option_id'], q2_correct.id)

    def test_quiz_lesson_type_suppresses_duplicate_content(self):
        """
        Verify that when a lesson is QUIZ type, lingering reading content is not displayed.
        """
        self.client.force_login(self.candidate_user)
        quiz_lesson = ModuleLesson.objects.create(
            module=self.module,
            order=7,
            title="Lesson 1 Knowledge Check",
            lesson_type=ModuleLesson.LessonType.QUIZ,
            content="<p>Old duplicate question text in database</p>",
            quiz_questions_data=[
                {
                    'prompt': 'Test Question 1?',
                    'options': [
                        {'text': 'Option A', 'is_correct': True},
                        {'text': 'Option B', 'is_correct': False},
                    ]
                }
            ]
        )

        learn_url = reverse('training:learn', kwargs={'enrolment_id': self.enrolment.id})
        resp = self.client.get(f"{learn_url}?lesson={quiz_lesson.id}")
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, "Old duplicate question text in database")
        self.assertContains(resp, "Test Question 1?")
        self.assertContains(resp, "Option A")

    def test_audio_reads_term_and_definition_and_lesson_jump_exists(self):
        """
        Verify audio button passes both term and definition, and lesson quick-jump dropdown renders.
        """
        self.client.force_login(self.candidate_user)
        term_lesson = ModuleLesson.objects.create(
            module=self.module,
            order=8,
            title="Clinical Terms Audio Lesson",
            lesson_type=ModuleLesson.LessonType.TERMINOLOGY,
            terms_data=[
                {"term": "Chronic", "definition": "A condition that lasts a long time and needs ongoing care"}
            ],
        )

        learn_url = reverse('training:learn', kwargs={'enrolment_id': self.enrolment.id})
        resp = self.client.get(f"{learn_url}?lesson={term_lesson.id}")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'data-term="Chronic"')
        self.assertContains(resp, 'data-definition="A condition that lasts a long time and needs ongoing care"')
        self.assertContains(resp, 'onclick="speakTermFromButton(this)"')
        self.assertContains(resp, 'id="lessonQuickJump"')
        self.assertContains(resp, "Clinical Terms Audio Lesson")

    def test_quiz_grade_persists_in_database_across_sessions(self):
        """
        Verify that a submitted quiz attempt persists its grade & feedback in the DB
        so returning to the quiz in a fresh session still shows the saved grade and feedback.
        """
        quiz_lesson = ModuleLesson.objects.create(
            module=self.module,
            order=9,
            title="Persistent Grade Knowledge Check",
            lesson_type=ModuleLesson.LessonType.QUIZ,
            quiz_questions_data=[
                {
                    'prompt': 'Persistent Q1?',
                    'explanation': 'Q1 explanation.',
                    'options': [
                        {'text': 'Right Choice', 'is_correct': True},
                        {'text': 'Wrong Choice', 'is_correct': False},
                    ]
                }
            ]
        )
        q = quiz_lesson.quiz_questions.first()
        right_opt = q.options.filter(is_correct=True).first()

        self.client.force_login(self.candidate_user)
        submit_url = reverse(
            'training:quiz_submit',
            kwargs={'enrolment_id': self.enrolment.id, 'module_id': self.module.id}
        )
        resp = self.client.post(
            submit_url,
            data={'lesson_id': quiz_lesson.id, f'question_{q.id}': right_opt.id, 'ajax': '1'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            HTTP_ACCEPT='application/json',
        )
        self.assertEqual(resp.status_code, 200)

        # Simulate user logging out / returning in a brand-new session
        self.client.logout()
        self.client.force_login(self.candidate_user)

        learn_url = reverse('training:learn', kwargs={'enrolment_id': self.enrolment.id})
        revisit_resp = self.client.get(f"{learn_url}?lesson={quiz_lesson.id}")
        self.assertEqual(revisit_resp.status_code, 200)
        self.assertContains(revisit_resp, 'id="quizFeedbackData"')
        self.assertContains(revisit_resp, '"score_percentage": 100.0')
        self.assertContains(revisit_resp, 'Right Choice')

    def test_rendered_inline_javascript_has_no_syntax_errors(self):
        """
        Ensure rendered inline <script> on matching, terminology, and quiz pages
        passes Node.js syntax checking so icons, audio, drag-and-drop, and quiz JS always execute.
        """
        import re
        import shutil
        import subprocess
        import tempfile

        node_bin = shutil.which('node')
        if not node_bin:
            self.skipTest("node binary not available")

        self.client.force_login(self.candidate_user)
        learn_url = reverse('training:learn', kwargs={'enrolment_id': self.enrolment.id})
        for qs in ['', f'?lesson={self.lesson_matching.id}']:
            resp = self.client.get(f"{learn_url}{qs}")
            self.assertEqual(resp.status_code, 200)
            html = resp.content.decode('utf-8')
            scripts = re.findall(r'<script>(.*?)</script>', html, flags=re.DOTALL)
            self.assertTrue(scripts, "Expected inline <script> block on learn page")
            for idx, js_code in enumerate(scripts):
                with tempfile.NamedTemporaryFile('w', suffix='.js', delete=False) as tmp:
                    tmp.write(js_code)
                    tmp_path = tmp.name
                try:
                    proc = subprocess.run([node_bin, '--check', tmp_path], capture_output=True, text=True)
                    self.assertEqual(proc.returncode, 0, f"JS syntax error in script #{idx} ({qs}): {proc.stderr}")
                finally:
                    os.unlink(tmp_path)

    def test_matching_success_and_incomplete_modals_rendered(self):
        """
        Ensure branded matching achievement and incomplete modals are present in the HTML
        with proper styling classes and navigation actions.
        """
        # Create a subsequent lesson so next_page is populated
        ModuleLesson.objects.create(
            module=self.module,
            order=self.lesson_matching.order + 1,
            title="Next Step Lesson",
            lesson_type=ModuleLesson.LessonType.CONTENT,
            content="Follow-up clinical reading content.",
        )

        self.client.force_login(self.candidate_user)
        learn_url = reverse('training:learn', kwargs={'enrolment_id': self.enrolment.id})
        resp = self.client.get(f"{learn_url}?lesson={self.lesson_matching.id}")
        self.assertEqual(resp.status_code, 200)

        # Modals exist
        self.assertContains(resp, 'id="matchingSuccessModal"')
        self.assertContains(resp, 'id="matchingIncompleteModal"')
        self.assertContains(resp, 'cw-modal-achievement')
        self.assertContains(resp, 'Knowledge Check Passed')
        self.assertContains(resp, 'Review Answers')
        self.assertContains(resp, 'id="btnMatchingNextLesson"')

        # JS functions exist
        self.assertContains(resp, 'openMatchingSuccessModal')
        self.assertContains(resp, 'closeMatchingSuccessModal')
        self.assertContains(resp, 'openMatchingIncompleteModal')
        self.assertContains(resp, 'closeMatchingIncompleteModal')
        self.assertContains(resp, 'confirmMatchingSubmission')

    def test_module_materials_hidden_without_uploaded_files(self):
        """
        Ensure 'Module Video & Downloads' does NOT appear unless an actual video or
        downloadable file has been uploaded by the creator/owner, and stays hidden on quizzes.
        """
        content_lesson = ModuleLesson.objects.create(
            module=self.module,
            order=90,
            title="Clinical Claims Flow",
            lesson_type=ModuleLesson.LessonType.CONTENT,
            content="<p>Structured clinical billing workflow overview.</p>",
        )
        self.client.force_login(self.candidate_user)
        learn_url = reverse('training:learn', kwargs={'enrolment_id': self.enrolment.id})

        # 1. No materials at all -> section must not render
        resp_empty = self.client.get(f"{learn_url}?lesson={content_lesson.id}")
        self.assertEqual(resp_empty.status_code, 200)
        self.assertNotContains(resp_empty, 'Module Video')

        # 2. Only external VIDEO_EMBED / empty file row -> section must still stay hidden
        embed_stub = TrainingMaterial.objects.create(
            program=self.enrolment.program,
            module=self.module,
            title="Placeholder YouTube Video",
            material_type='VIDEO_EMBED',
            external_url='https://www.youtube.com/watch?v=dQw4w9WgXcQ',
            is_downloadable=True,
            order=1,
        )
        resp_stub = self.client.get(f"{learn_url}?lesson={content_lesson.id}")
        self.assertEqual(resp_stub.status_code, 200)
        self.assertNotContains(resp_stub, 'Module Video')
        embed_stub.delete()

        # 3. Actual uploaded downloadable document -> shows on content lesson, hidden on quiz
        uploaded_pdf = SimpleUploadedFile(
            'clinical_study_guide.pdf',
            b'%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF',
            content_type='application/pdf',
        )
        doc_mat = TrainingMaterial.objects.create(
            program=self.enrolment.program,
            module=self.module,
            title="Clinical Study Guide",
            material_type='DOCUMENT',
            file=uploaded_pdf,
            is_downloadable=True,
            order=2,
        )
        try:
            resp_doc = self.client.get(f"{learn_url}?lesson={content_lesson.id}")
            self.assertEqual(resp_doc.status_code, 200)
            self.assertContains(resp_doc, 'Module Video')
            self.assertContains(resp_doc, 'Download: Clinical Study Guide (.PDF)')

            resp_quiz = self.client.get(f"{learn_url}?lesson={self.lesson_matching.id}")
            self.assertEqual(resp_quiz.status_code, 200)
            self.assertNotContains(resp_quiz, 'Module Video')
        finally:
            if doc_mat.file:
                doc_mat.file.delete(save=False)
            doc_mat.delete()

    def test_training_pages_render_mobile_responsive_layout(self):
        """
        Verify candidate training catalog, program detail, and LMS player templates render
        HTTP 200 with mobile-responsive layout classes and controls intact.
        """
        self.client.force_login(self.candidate_user)

        list_resp = self.client.get(reverse('training:index'))
        self.assertEqual(list_resp.status_code, 200)
        self.assertContains(list_resp, 'kf-tl-wrap')
        self.assertContains(list_resp, 'kf-tl-pillars-grid')

        detail_resp = self.client.get(reverse('training:detail', kwargs={'pk': self.enrolment.program.pk}))
        self.assertEqual(detail_resp.status_code, 200)
        self.assertContains(detail_resp, 'kf-td-page')
        self.assertContains(detail_resp, 'kf-td-module-row')

        learn_resp = self.client.get(reverse('training:learn', kwargs={'enrolment_id': self.enrolment.id}))
        self.assertEqual(learn_resp.status_code, 200)
        self.assertContains(learn_resp, 'cw-mobile-header-nav')
        self.assertContains(learn_resp, 'cw-mobile-nav')

    def test_optional_auto_vs_manual_certificate_issuance_workflow(self):
        """
        Verify course creators can configure courses for automatic vs manual certificate issuance:
        - When auto_issue_certificate=True, course completion issues certificate_id automatically.
        - When auto_issue_certificate=False, completion holds certificate_id=None, candidate views/talent card
          render safely with pending badge, and the course creator can manually issue the certificate.
        """
        from apps.dashboard.models import Notification

        creator_user = User.objects.create_user(
            username='course_creator_cert',
            email='creator_cert@kodafriq.com',
            password='password123',
            role=User.Role.STAFF,
        )

        # 1. Manual-approval program
        manual_program = TrainingProgram.objects.create(
            title="Manual Credential Clinical Audit",
            description="Requires creator sign-off prior to certificate issuance.",
            creator=creator_user,
            auto_issue_certificate=False,
            is_free=True,
            is_active=True,
        )
        manual_mod = ProgramModule.objects.create(
            program=manual_program,
            title="Core Audit Rules",
            order=1,
            content="<p>Core guidelines.</p>",
            has_quiz=False,
        )
        manual_lesson = ModuleLesson.objects.create(
            module=manual_mod,
            order=1,
            title="Final Audit Reading",
            lesson_type=ModuleLesson.LessonType.CONTENT,
            content="<p>Done reading.</p>",
        )
        manual_enrolment = TrainingEnrolment.objects.create(
            candidate=self.candidate_profile,
            program=manual_program,
            status=TrainingEnrolment.EnrolmentStatus.IN_PROGRESS,
        )

        # Candidate completes last lesson -> completed, NO certificate_id issued yet
        self.client.force_login(self.candidate_user)
        resp_complete = self.client.post(
            reverse(
                'training:lesson_complete',
                kwargs={'enrolment_id': manual_enrolment.id, 'lesson_id': manual_lesson.id},
            )
        )
        self.assertEqual(resp_complete.status_code, 302)
        manual_enrolment.refresh_from_db()
        self.assertEqual(manual_enrolment.status, TrainingEnrolment.EnrolmentStatus.COMPLETED)
        self.assertIsNone(manual_enrolment.certificate_id)
        self.assertIsNotNone(manual_enrolment.completed_at)

        # Candidate views (list, detail, talent card) render cleanly without NoReverseMatch
        detail_resp = self.client.get(reverse('training:detail', kwargs={'pk': manual_program.id}))
        self.assertEqual(detail_resp.status_code, 200)
        self.assertContains(detail_resp, 'Certificate Pending Creator Issuance')

        list_resp = self.client.get(reverse('training:index'))
        self.assertEqual(list_resp.status_code, 200)
        self.assertContains(list_resp, 'Cert. Pending')

        talent_resp = self.client.get(reverse('dashboard:talent_card_public', kwargs={'pk': self.candidate_profile.id}))
        self.assertEqual(talent_resp.status_code, 200)

        # Creator receives pending-issuance notification
        self.assertTrue(
            Notification.objects.filter(
                recipient=creator_user,
                title__icontains='Pending Manual Issuance',
            ).exists()
        )

        # Candidate cannot self-issue certificate manually (403)
        forbid_resp = self.client.post(
            reverse('training:creator_issue_certificate', kwargs={'enrolment_id': manual_enrolment.id})
        )
        self.assertEqual(forbid_resp.status_code, 403)

        # 2. Course creator opens Creator Certificate Console & issues certificate
        self.client.force_login(creator_user)
        console_resp = self.client.get(reverse('training:creator_certificates'))
        self.assertEqual(console_resp.status_code, 200)
        self.assertContains(console_resp, manual_program.title)
        self.assertContains(console_resp, 'Issue Certificate Now')

        issue_resp = self.client.post(
            reverse('training:creator_issue_certificate', kwargs={'enrolment_id': manual_enrolment.id})
        )
        self.assertEqual(issue_resp.status_code, 302)
        manual_enrolment.refresh_from_db()
        self.assertIsNotNone(manual_enrolment.certificate_id)
        self.assertEqual(manual_enrolment.certificate_issued_by, creator_user)
        self.assertIsNotNone(manual_enrolment.certificate_issued_at)

        # Issued certificate renders 200 OK
        cert_resp = self.client.get(reverse('training:certificate', kwargs={'certificate_id': manual_enrolment.certificate_id}))
        self.assertEqual(cert_resp.status_code, 200)
        self.assertContains(cert_resp, manual_enrolment.certificate_id)

        # Creator can toggle issuance mode back to automatic from console
        toggle_resp = self.client.post(
            reverse('training:creator_certificates'),
            data={'action': 'toggle_issuance_mode', 'program_id': manual_program.id, 'mode': 'auto'},
        )
        self.assertEqual(toggle_resp.status_code, 302)
        manual_program.refresh_from_db()
        self.assertTrue(manual_program.auto_issue_certificate)


class TrainingCompletionGatingTests(TestCase):
    """Regression tests ensuring congratulatory emails and course completion only fire when all lessons and quizzes in the final module finish."""

    def setUp(self):
        from django.core import mail

        mail.outbox.clear()
        self.client = Client()
        self.creator_user = User.objects.create_user(
            username='gating_creator',
            email='gating_creator@kodafriq.com',
            password='Password123!',
            first_name='Ama',
            last_name='Osei',
            role=User.Role.STAFF,
        )
        self.candidate_user = User.objects.create_user(
            username='gating_candidate',
            email='gating_candidate@kodafriq.com',
            password='Password123!',
            first_name='Kofi',
            last_name='Boateng',
            role=User.Role.CANDIDATE,
        )
        self.candidate_profile, _ = CandidateProfile.objects.get_or_create(user=self.candidate_user)

    @staticmethod
    def _add_quiz_question(module, prompt, lesson=None, order=1):
        from .models import ModuleQuizQuestion, ModuleQuizOption

        q = ModuleQuizQuestion.objects.create(
            module=module,
            lesson=lesson,
            order=order,
            prompt=prompt,
        )
        correct_opt = ModuleQuizOption.objects.create(question=q, text='Correct Answer', is_correct=True, order=1)
        ModuleQuizOption.objects.create(question=q, text='Wrong Answer', is_correct=False, order=2)
        return q, correct_opt

    def test_final_module_first_lesson_quiz_does_not_complete_course_early(self):
        from django.core import mail
        from apps.dashboard.models import Notification
        from .models import ModuleProgress

        program = TrainingProgram.objects.create(
            title='8-Module Medical Coding Mastery',
            description='Full 8-module certification track.',
            creator=self.creator_user,
            is_free=True,
            price=Decimal('0.00'),
            auto_issue_certificate=True,
            is_active=True,
        )
        modules = [
            ProgramModule.objects.create(
                program=program,
                title=f'Module {idx}',
                order=idx,
                content=f'<p>Module {idx}</p>',
                has_quiz=(idx == 8),
                quiz_pass_percentage=70,
            )
            for idx in range(1, 9)
        ]
        mod8 = modules[-1]
        lesson1 = ModuleLesson.objects.create(
            module=mod8,
            order=1,
            title='Module 8 Lesson 1 Quiz',
            lesson_type=ModuleLesson.LessonType.QUIZ,
            content='<p>First lesson check.</p>',
        )
        q1, opt1 = self._add_quiz_question(mod8, 'First lesson question?', lesson=lesson1, order=1)
        lesson2 = ModuleLesson.objects.create(
            module=mod8,
            order=2,
            title='Module 8 Lesson 2 Reading',
            lesson_type=ModuleLesson.LessonType.CONTENT,
            content='<p>Second lesson content.</p>',
        )
        lesson3 = ModuleLesson.objects.create(
            module=mod8,
            order=3,
            title='Module 8 Lesson 3 Capstone',
            lesson_type=ModuleLesson.LessonType.CONTENT,
            content='<p>Final lesson content.</p>',
        )

        enrolment = TrainingEnrolment.objects.create(
            candidate=self.candidate_profile,
            program=program,
            status=TrainingEnrolment.EnrolmentStatus.IN_PROGRESS,
        )
        for mod in modules[:-1]:
            ModuleProgress.objects.create(enrolment=enrolment, module=mod, is_completed=True)

        self.client.force_login(self.candidate_user)
        mail.outbox.clear()

        # 1. Passing Lesson 1's quiz in Module 8 must NOT mark Module 8 or the course complete
        quiz_url = reverse('training:quiz_submit', kwargs={'enrolment_id': enrolment.id, 'module_id': mod8.id})
        resp_l1 = self.client.post(quiz_url, {'lesson_id': lesson1.id, f'question_{q1.id}': opt1.id})
        self.assertEqual(resp_l1.status_code, 302)

        enrolment.refresh_from_db()
        mp8 = ModuleProgress.objects.get(enrolment=enrolment, module=mod8)
        self.assertTrue(LessonProgress.objects.get(enrolment=enrolment, lesson=lesson1).is_completed)
        self.assertFalse(mp8.is_completed)
        self.assertEqual(enrolment.status, TrainingEnrolment.EnrolmentStatus.IN_PROGRESS)
        self.assertIsNone(enrolment.certificate_id)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(Notification.objects.filter(recipient=self.candidate_user).count(), 0)

        # 2. Attempting to force ModuleCompleteView early while Lessons 2 & 3 remain must be blocked
        mod_complete_url = reverse('training:module_complete', kwargs={'enrolment_id': enrolment.id, 'module_id': mod8.id})
        resp_early_mod = self.client.post(mod_complete_url)
        self.assertEqual(resp_early_mod.status_code, 302)
        self.assertIn(f'lesson={lesson2.id}', resp_early_mod.url)
        mp8.refresh_from_db()
        enrolment.refresh_from_db()
        self.assertFalse(mp8.is_completed)
        self.assertEqual(enrolment.status, TrainingEnrolment.EnrolmentStatus.IN_PROGRESS)
        self.assertEqual(len(mail.outbox), 0)

        # 3. Completing Lesson 2 still leaves Module 8 incomplete
        l2_url = reverse('training:lesson_complete', kwargs={'enrolment_id': enrolment.id, 'lesson_id': lesson2.id})
        resp_l2 = self.client.post(l2_url)
        self.assertEqual(resp_l2.status_code, 302)
        mp8.refresh_from_db()
        enrolment.refresh_from_db()
        self.assertFalse(mp8.is_completed)
        self.assertEqual(enrolment.status, TrainingEnrolment.EnrolmentStatus.IN_PROGRESS)
        self.assertEqual(len(mail.outbox), 0)

        # 4. Completing Lesson 3 finishes Module 8 -> dispatches congratulatory email once
        l3_url = reverse('training:lesson_complete', kwargs={'enrolment_id': enrolment.id, 'lesson_id': lesson3.id})
        resp_l3 = self.client.post(l3_url)
        self.assertEqual(resp_l3.status_code, 302)
        mp8.refresh_from_db()
        enrolment.refresh_from_db()
        self.assertTrue(mp8.is_completed)
        self.assertEqual(enrolment.status, TrainingEnrolment.EnrolmentStatus.COMPLETED)
        self.assertIsNotNone(enrolment.certificate_id)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(Notification.objects.filter(recipient=self.candidate_user).count(), 1)

    def test_standalone_module_quiz_gate_waits_for_all_lessons_and_module_quiz(self):
        from django.core import mail
        from .models import ModuleProgress

        program = TrainingProgram.objects.create(
            title='Standalone Quiz + Matching Gate Course',
            description='Tests standalone quiz and lesson matching gate.',
            creator=self.creator_user,
            is_free=True,
            price=Decimal('0.00'),
            auto_issue_certificate=False,
            is_active=True,
        )
        mod1 = ProgramModule.objects.create(program=program, title='Module 1', order=1, content='<p>M1</p>')
        mod2 = ProgramModule.objects.create(
            program=program,
            title='Module 2',
            order=2,
            content='<p>M2</p>',
            has_quiz=True,
            quiz_pass_percentage=70,
        )
        lesson1 = ModuleLesson.objects.create(
            module=mod2,
            order=1,
            title='Lesson 1 Quiz',
            lesson_type=ModuleLesson.LessonType.QUIZ,
            content='<p>L1</p>',
        )
        q_lesson, opt_lesson = self._add_quiz_question(mod2, 'Lesson 1 check?', lesson=lesson1, order=1)
        lesson2 = ModuleLesson.objects.create(
            module=mod2,
            order=2,
            title='Lesson 2 Reading',
            lesson_type=ModuleLesson.LessonType.CONTENT,
            content='<p>L2</p>',
        )
        q_standalone, opt_standalone = self._add_quiz_question(mod2, 'Standalone module exam?', lesson=None, order=2)

        enrolment = TrainingEnrolment.objects.create(
            candidate=self.candidate_profile,
            program=program,
            status=TrainingEnrolment.EnrolmentStatus.IN_PROGRESS,
        )
        ModuleProgress.objects.create(enrolment=enrolment, module=mod1, is_completed=True)

        self.client.force_login(self.candidate_user)
        mail.outbox.clear()

        quiz_url = reverse('training:quiz_submit', kwargs={'enrolment_id': enrolment.id, 'module_id': mod2.id})

        # Passing Lesson 1 quiz does NOT satisfy the standalone module quiz or finish Module 2
        self.client.post(quiz_url, {'lesson_id': lesson1.id, f'question_{q_lesson.id}': opt_lesson.id})
        mp2 = ModuleProgress.objects.get(enrolment=enrolment, module=mod2)
        enrolment.refresh_from_db()
        self.assertFalse(mp2.quiz_passed)
        self.assertFalse(mp2.is_completed)
        self.assertEqual(enrolment.status, TrainingEnrolment.EnrolmentStatus.IN_PROGRESS)
        self.assertEqual(len(mail.outbox), 0)

        # Finishing Lesson 2 reading still waits for standalone module quiz
        self.client.post(reverse('training:lesson_complete', kwargs={'enrolment_id': enrolment.id, 'lesson_id': lesson2.id}))
        mp2.refresh_from_db()
        enrolment.refresh_from_db()
        self.assertFalse(mp2.is_completed)
        self.assertEqual(enrolment.status, TrainingEnrolment.EnrolmentStatus.IN_PROGRESS)
        self.assertEqual(len(mail.outbox), 0)

        # Passing standalone module quiz finishes Module 2 and dispatches completion email
        self.client.post(quiz_url, {
            f'question_{q_lesson.id}': opt_lesson.id,
            f'question_{q_standalone.id}': opt_standalone.id,
        })
        mp2.refresh_from_db()
        enrolment.refresh_from_db()
        self.assertTrue(mp2.quiz_passed)
        self.assertTrue(mp2.is_completed)
        self.assertEqual(enrolment.status, TrainingEnrolment.EnrolmentStatus.COMPLETED)
        candidate_emails = [m for m in mail.outbox if self.candidate_user.email in m.to]
        creator_emails = [m for m in mail.outbox if self.creator_user.email in m.to]
        self.assertEqual(len(candidate_emails), 1)
        self.assertEqual(len(creator_emails), 1)

    def test_passing_module_quiz_early_still_requires_matching_lesson_to_complete(self):
        from django.core import mail
        from .models import ModuleProgress

        program = TrainingProgram.objects.create(
            title='Early Quiz Then Matching Course',
            description='Tests passing quiz before finishing matching lesson.',
            creator=self.creator_user,
            is_free=True,
            price=Decimal('0.00'),
            auto_issue_certificate=True,
            is_active=True,
        )
        mod = ProgramModule.objects.create(
            program=program,
            title='Only Module',
            order=1,
            content='<p>M1</p>',
            has_quiz=True,
            quiz_pass_percentage=70,
        )
        lesson_read = ModuleLesson.objects.create(
            module=mod,
            order=1,
            title='Reading',
            lesson_type=ModuleLesson.LessonType.CONTENT,
            content='<p>Read</p>',
        )
        lesson_match = ModuleLesson.objects.create(
            module=mod,
            order=2,
            title='Matching Activity',
            lesson_type=ModuleLesson.LessonType.MATCHING_QUIZ,
            matching_pairs=[{'question': 'Term A', 'answer': 'Def A'}],
        )
        q_standalone, opt_standalone = self._add_quiz_question(mod, 'Module check?', lesson=None, order=1)

        enrolment = TrainingEnrolment.objects.create(
            candidate=self.candidate_profile,
            program=program,
            status=TrainingEnrolment.EnrolmentStatus.IN_PROGRESS,
        )
        self.client.force_login(self.candidate_user)
        mail.outbox.clear()

        # Pass standalone quiz before any lesson is done
        quiz_url = reverse('training:quiz_submit', kwargs={'enrolment_id': enrolment.id, 'module_id': mod.id})
        self.client.post(quiz_url, {f'question_{q_standalone.id}': opt_standalone.id})
        mp = ModuleProgress.objects.get(enrolment=enrolment, module=mod)
        enrolment.refresh_from_db()
        self.assertTrue(mp.quiz_passed)
        self.assertFalse(mp.is_completed)
        self.assertEqual(enrolment.status, TrainingEnrolment.EnrolmentStatus.IN_PROGRESS)
        self.assertEqual(len(mail.outbox), 0)

        # Complete Lesson 1 reading -> Lesson 2 matching still left
        self.client.post(reverse('training:lesson_complete', kwargs={'enrolment_id': enrolment.id, 'lesson_id': lesson_read.id}))
        mp.refresh_from_db()
        enrolment.refresh_from_db()
        self.assertFalse(mp.is_completed)
        self.assertEqual(enrolment.status, TrainingEnrolment.EnrolmentStatus.IN_PROGRESS)
        self.assertEqual(len(mail.outbox), 0)

        # Complete Lesson 2 matching -> triggers module and course completion
        match_url = reverse('training:lesson_matching_submit', kwargs={'enrolment_id': enrolment.id, 'lesson_id': lesson_match.id})
        resp = self.client.post(
            match_url,
            data={'pairs': [{'question': 'Term A', 'answer': 'Def A'}]},
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data['all_correct'])
        self.assertTrue(data['course_completed'])

        mp.refresh_from_db()
        enrolment.refresh_from_db()
        self.assertTrue(mp.is_completed)
        self.assertEqual(enrolment.status, TrainingEnrolment.EnrolmentStatus.COMPLETED)
        self.assertEqual(len(mail.outbox), 1)

    def test_multiple_quiz_lessons_require_all_quizzes_passed_before_completion(self):
        from django.core import mail
        from .models import ModuleProgress

        program = TrainingProgram.objects.create(
            title='Multi Quiz Lesson Program',
            description='Tests module with two quiz lessons.',
            creator=self.creator_user,
            is_free=True,
            price=Decimal('0.00'),
            auto_issue_certificate=True,
            is_active=True,
        )
        mod = ProgramModule.objects.create(
            program=program,
            title='Final Module',
            order=1,
            content='<p>FM</p>',
            has_quiz=True,
            quiz_pass_percentage=70,
        )
        l1 = ModuleLesson.objects.create(module=mod, order=1, title='Quiz 1', lesson_type=ModuleLesson.LessonType.QUIZ)
        l2 = ModuleLesson.objects.create(module=mod, order=2, title='Quiz 2', lesson_type=ModuleLesson.LessonType.QUIZ)
        q1, opt1 = self._add_quiz_question(mod, 'Q1?', lesson=l1, order=1)
        q2, opt2 = self._add_quiz_question(mod, 'Q2?', lesson=l2, order=2)

        enrolment = TrainingEnrolment.objects.create(
            candidate=self.candidate_profile,
            program=program,
            status=TrainingEnrolment.EnrolmentStatus.IN_PROGRESS,
        )
        self.client.force_login(self.candidate_user)
        mail.outbox.clear()

        quiz_url = reverse('training:quiz_submit', kwargs={'enrolment_id': enrolment.id, 'module_id': mod.id})

        # Pass Quiz 1 -> mp.quiz_passed and mp.is_completed must still stay False
        self.client.post(quiz_url, {'lesson_id': l1.id, f'question_{q1.id}': opt1.id})
        mp = ModuleProgress.objects.get(enrolment=enrolment, module=mod)
        enrolment.refresh_from_db()
        self.assertFalse(mp.quiz_passed)
        self.assertFalse(mp.is_completed)
        self.assertEqual(enrolment.status, TrainingEnrolment.EnrolmentStatus.IN_PROGRESS)
        self.assertEqual(len(mail.outbox), 0)

        # Pass Quiz 2 -> module and course complete
        self.client.post(quiz_url, {'lesson_id': l2.id, f'question_{q2.id}': opt2.id})
        mp.refresh_from_db()
        enrolment.refresh_from_db()
        self.assertTrue(mp.quiz_passed)
        self.assertTrue(mp.is_completed)
        self.assertEqual(enrolment.status, TrainingEnrolment.EnrolmentStatus.COMPLETED)
        self.assertEqual(len(mail.outbox), 1)



