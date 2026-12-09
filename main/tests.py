import base64
from datetime import timedelta
from decimal import Decimal
from io import BytesIO
from tempfile import TemporaryDirectory

import qrcode
try:
    from qrcode.image.pure import PyPNGImage
except ImportError:
    PyPNGImage = None

from django.contrib.auth.models import User
from django.core import signing
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import MerchantProduct, MerchantWallet, OrderSystem, UserProfile
from .views import _payment_png


class OrderSystemFlowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_superuser(
            username="payment-admin", password="test-password", email="admin@example.test",
        )
        cls.consumer = User.objects.create_user(
            username="ayu",
            password="test-password",
        )
        cls.other_consumer = User.objects.create_user(
            username="budi",
            password="test-password",
        )

        cls.merchant = User.objects.create_user(
            username="roti-kita",
            password="test-password",
        )
        cls.merchant.profile.role = UserProfile.Role.MERCHANT
        cls.merchant.profile.save(update_fields=("role",))
        cls.other_merchant = User.objects.create_user(
            username="merchant-lain",
            password="test-password",
        )
        cls.other_merchant.profile.role = UserProfile.Role.MERCHANT
        cls.other_merchant.profile.save(update_fields=("role",))

        cls.product = MerchantProduct.objects.create(
            merchant=cls.merchant,
            product_name="Mystery Bread Box",
            product_stock=5,
            product_status=MerchantProduct.Status.AVAILABLE,
            real_price=Decimal("40000"),
            discount_rate=Decimal("62.50"),
            start_pickup=timezone.now() + timedelta(hours=1),
            end_pickup=timezone.now() + timedelta(hours=3),
            address="Jl. Melati No. 12, Bandung",
        )

    def setUp(self):
        self.media_directory = TemporaryDirectory()
        self.addCleanup(self.media_directory.cleanup)
        self.media_override = override_settings(MEDIA_ROOT=self.media_directory.name)
        self.media_override.enable()
        self.addCleanup(self.media_override.disable)
        self.client.force_login(self.consumer)

    def create_order(self, status=OrderSystem.PaymentStatus.PENDING, claim_code=None):
        if status != OrderSystem.PaymentStatus.PENDING and claim_code is None:
            claim_code = "SBQR-TEST1234"
        return OrderSystem.objects.create(
            consumer=self.consumer,
            product=self.product,
            quantity=1,
            unit_price=Decimal("15000"),
            total_price=Decimal("15000"),
            payment_status=status,
            claim_qr_code=claim_code,
            pickup_deadline=self.product.end_pickup,
        )

    def test_order_pages_require_login(self):
        self.client.logout()

        response = self.client.get(reverse("main:checkout"))

        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("main:login"), response.url)

    def test_checkout_creates_pending_order_and_reduces_stock(self):
        checkout_started = timezone.now()
        response = self.client.post(
            reverse("main:checkout_product", args=(self.product.pk,)),
            {"quantity": "2"},
        )

        order = OrderSystem.objects.get()
        self.product.refresh_from_db()
        self.assertRedirects(response, reverse("main:payment_detail", args=(order.pk,)))
        self.assertEqual(order.consumer, self.consumer)
        self.assertEqual(order.quantity, 2)
        self.assertEqual(order.unit_price, Decimal("15000"))
        self.assertEqual(order.total_price, Decimal("30000"))
        self.assertEqual(order.payment_status, OrderSystem.PaymentStatus.PENDING)
        self.assertTrue(order.payment_qr_id.startswith("SBPAY-"))
        self.assertIsNone(order.claim_qr_code)
        self.assertEqual(order.pickup_deadline, self.product.end_pickup)
        self.assertGreater(order.pickup_deadline, checkout_started)
        self.assertEqual(self.product.product_stock, 3)

    def test_product_exposes_inventory_and_location_contract(self):
        self.assertEqual(self.product.id_inventory, self.product.pk)
        self.assertEqual(self.product.restaurant_id, self.merchant.pk)
        self.assertEqual(self.product.nama_produk, self.product.product_name)
        self.assertEqual(self.product.stok_harian, self.product.product_stock)
        self.assertEqual(self.product.harga_asli, self.product.real_price)
        self.assertEqual(self.product.harga_diskon, self.product.discount_price)
        self.assertEqual(self.product.pickup_address, self.product.address)

    def test_consumer_cannot_open_another_consumers_payment(self):
        order = self.create_order()
        order.consumer = self.other_consumer
        order.save(update_fields=("consumer",))

        response = self.client.get(reverse("main:payment_detail", args=(order.pk,)))

        self.assertEqual(response.status_code, 404)

    def test_expired_pending_payment_restores_stock_once(self):
        order = self.create_order()
        OrderSystem.objects.filter(pk=order.pk).update(
            created_at=timezone.now() - timedelta(minutes=16)
        )
        initial_stock = self.product.product_stock

        self.client.get(reverse("main:payment_detail", args=(order.pk,)))
        self.client.get(reverse("main:payment_detail", args=(order.pk,)))

        order.refresh_from_db()
        self.product.refresh_from_db()
        self.assertEqual(order.payment_status, OrderSystem.PaymentStatus.EXPIRED)
        self.assertEqual(self.product.product_stock, initial_stock + 1)

    def test_simulator_stores_payment_proof_and_marks_order_paid(self):
        order = self.create_order()
        proof_image = self.payment_image(order)
        self.client.force_login(self.admin)

        scan_response = self.client.post(
            reverse("main:simulator_bayar"),
            {
                "action": "scan",
                "order_id": order.pk,
                "payment_proof": proof_image,
            },
        )
        order.refresh_from_db()
        self.assertEqual(scan_response.status_code, 200)
        self.assertEqual(scan_response.context["order"], order)
        self.assertTrue(order.payment_proof.name.endswith(".png"))

        confirm_response = self.client.post(
            reverse("main:simulator_bayar"),
            {"action": "confirm", "payment_token": scan_response.context["payment_token"]},
        )

        order.refresh_from_db()
        self.assertRedirects(
            confirm_response,
            reverse("main:simulator_bayar"),
        )
        self.assertEqual(order.payment_status, OrderSystem.PaymentStatus.PAID)
        self.assertTrue(order.claim_qr_code.startswith("SBQR-"))

    def test_merchant_validation_completes_order_and_credits_wallet_once(self):
        order = self.create_order(status=OrderSystem.PaymentStatus.PAID)
        self.client.force_login(self.merchant)
        payload = {"action": "confirm", "claim_qr_code": order.claim_qr_code}

        response = self.client.post(reverse("main:validate_claim"), payload)

        order.refresh_from_db()
        wallet = MerchantWallet.objects.get(merchant=self.merchant)
        self.assertRedirects(
            response,
            f"{reverse('main:merchant_orders')}?tab=history&selected={order.pk}",
        )
        self.assertEqual(order.payment_status, OrderSystem.PaymentStatus.COMPLETED)
        self.assertEqual(wallet.balance, order.total_price)

        self.client.post(reverse("main:validate_claim"), payload)
        wallet.refresh_from_db()
        self.assertEqual(wallet.balance, order.total_price)

    def test_other_merchant_cannot_validate_claim(self):
        order = self.create_order(status=OrderSystem.PaymentStatus.PAID)
        self.client.force_login(self.other_merchant)

        response = self.client.post(
            reverse("main:validate_claim"),
            {"action": "confirm", "claim_qr_code": order.claim_qr_code},
        )

        order.refresh_from_db()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(order.payment_status, OrderSystem.PaymentStatus.PAID)
        self.assertFalse(MerchantWallet.objects.filter(merchant=self.other_merchant).exists())

    def test_withdrawal_resets_merchant_balance(self):
        MerchantWallet.objects.create(
            merchant=self.merchant,
            balance=Decimal("45000"),
        )
        self.client.force_login(self.merchant)

        response = self.client.post(reverse("main:withdraw_funds"))

        wallet = MerchantWallet.objects.get(merchant=self.merchant)
        self.assertRedirects(response, reverse("main:merchant_orders"))
        self.assertEqual(wallet.balance, Decimal("0"))

    def test_role_specific_dashboards_reject_the_wrong_role(self):
        merchant_response = self.client.get(reverse("main:merchant_orders"))
        self.assertEqual(merchant_response.status_code, 302)

        self.client.force_login(self.merchant)
        consumer_response = self.client.get(reverse("main:order_list"))
        self.assertEqual(consumer_response.status_code, 302)

    def test_merchant_login_redirects_to_merchant_dashboard(self):
        self.client.logout()

        response = self.client.post(
            reverse("main:login"),
            {"username": "roti-kita", "password": "test-password", "csrfmiddlewaretoken": "test"},
        )

        self.assertRedirects(response, reverse("main:product_view"))

    def payment_image(self, order):
        page = self.client.get(reverse("main:payment_detail", args=(order.pk,)))
        return SimpleUploadedFile(
            "payment.png",
            base64.b64decode(page.context["payment_qr_image"].split(",", 1)[1]),
            content_type="image/png",
        )

    def test_cart_add_update_remove_and_shared_navbar(self):
        response = self.client.get(reverse("main:checkout"))
        self.assertContains(response, "Your cart is empty")
        self.assertTemplateUsed(response, "base.html")
        self.assertContains(response, reverse("main:profile"))
        self.assertContains(response, 'href="/orders/checkout/"')
        self.assertNotContains(response, "product-switcher")

        for _ in range(2):
            self.client.get(reverse("main:checkout_product", args=(self.product.pk,)))
        self.assertEqual(self.client.session["order_cart"], {self.product.pk: 1})
        self.client.post(reverse("main:checkout"), {
            "action": "update", f"quantity_{self.product.pk}": 3,
        })
        page = self.client.get(reverse("main:checkout"))
        self.assertEqual(page.context["cart_total"], Decimal("45000"))
        self.assertFalse(OrderSystem.objects.exists())
        self.product.refresh_from_db()
        self.assertEqual(self.product.product_stock, 5)
        self.client.post(reverse("main:checkout"), {"remove_product": self.product.pk})
        self.assertEqual(self.client.session["order_cart"], {})

    def second_product(self):
        return MerchantProduct.objects.create(
            merchant=self.other_merchant, product_name="Coffee Box",
            product_stock=4, real_price=Decimal("50000"), discount_rate=Decimal("50"),
            start_pickup=self.product.start_pickup, end_pickup=self.product.end_pickup,
        )

    def test_multi_product_payment_polling_and_merchant_claims(self):
        coffee = self.second_product()
        for product in (self.product, coffee):
            self.client.get(reverse("main:checkout_product", args=(product.pk,)))
        response = self.client.post(reverse("main:checkout"), {
            f"quantity_{self.product.pk}": 2, f"quantity_{coffee.pk}": 1,
            "total_price": "1",
        })
        orders = list(OrderSystem.objects.order_by("pk"))
        self.assertEqual(len(orders), 2)
        self.assertEqual(sum(order.total_price for order in orders), Decimal("55000"))
        self.assertEqual(self.client.session["order_cart"], {})
        page = self.client.get(response.url)
        self.assertEqual(page.context["payment_total"], Decimal("55000"))
        self.assertNotContains(page, reverse("main:simulator_bayar"))
        proof = self.payment_image(orders[0])
        # A new login can still reopen the entire payment from either order.
        self.client.logout()
        self.client.force_login(self.consumer)
        reopened = self.client.get(reverse("main:payment_detail", args=(orders[1].pk,)))
        self.assertEqual(len(reopened.context["payment_orders"]), 2)
        self.client.force_login(self.admin)
        scan = self.client.post(reverse("main:simulator_bayar"), {
            "action": "scan", "payment_proof": proof,
        })
        self.assertEqual(scan.context["payment_total"], Decimal("55000"))
        payload = {"action": "confirm", "payment_token": scan.context["payment_token"]}
        self.client.post(reverse("main:simulator_bayar"), payload)
        codes = list(OrderSystem.objects.order_by("pk").values_list("claim_qr_code", flat=True))
        self.assertTrue(all(codes))
        self.assertEqual(len(set(codes)), 2)
        self.client.post(reverse("main:simulator_bayar"), payload)
        self.assertEqual(codes, list(OrderSystem.objects.order_by("pk").values_list("claim_qr_code", flat=True)))
        self.client.force_login(self.consumer)
        status = self.client.get(reverse("main:payment_status", args=(orders[0].pk,))).json()
        self.assertEqual(status["status"], "paid")
        self.assertIn(reverse("main:order_list"), status["redirect_url"])
        order = OrderSystem.objects.get(product=self.product)
        self.client.force_login(self.merchant)
        self.client.post(reverse("main:validate_claim"), {
            "action": "confirm", "claim_qr_code": order.claim_qr_code,
        })
        self.assertEqual(MerchantWallet.objects.get(merchant=self.merchant).balance, Decimal("30000"))
        self.assertEqual(OrderSystem.objects.get(product=coffee).payment_status, "paid")

    def test_one_claim_qr_per_store_completes_only_that_stores_cart_items(self):
        pastry = MerchantProduct.objects.create(
            merchant=self.merchant, product_name="Pastry Box",
            product_stock=4, real_price=Decimal("40000"),
            discount_rate=Decimal("50"),
            start_pickup=self.product.start_pickup,
            end_pickup=self.product.end_pickup,
        )
        coffee = self.second_product()
        for product in (self.product, pastry, coffee):
            self.client.get(reverse("main:checkout_product", args=(product.pk,)))
        self.client.post(reverse("main:checkout"), {
            f"quantity_{self.product.pk}": 2,
            f"quantity_{pastry.pk}": 1,
            f"quantity_{coffee.pk}": 1,
        })
        orders = list(OrderSystem.objects.select_related("product").order_by("pk"))
        self.assertEqual(len(orders), 3)
        proof = self.payment_image(orders[0])
        self.client.force_login(self.admin)
        scan = self.client.post(reverse("main:simulator_bayar"), {
            "action": "scan", "payment_proof": proof,
        })
        self.assertIn("payment_token", scan.context)
        self.client.post(reverse("main:simulator_bayar"), {
            "action": "confirm", "payment_token": scan.context["payment_token"],
        })

        orders = list(OrderSystem.objects.select_related("product").order_by("pk"))
        store_orders = [item for item in orders if item.product.merchant_id == self.merchant.pk]
        other_order = next(item for item in orders if item.product.merchant_id == self.other_merchant.pk)
        store_codes = [item.claim_qr_code for item in store_orders if item.claim_qr_code]
        self.assertEqual(len(store_codes), 1)
        self.assertTrue(other_order.claim_qr_code)
        self.assertNotEqual(store_codes[0], other_order.claim_qr_code)
        self.assertTrue(all(item.payment_status == "paid" for item in orders))

        self.client.force_login(self.consumer)
        my_orders = self.client.get(reverse("main:order_list"))
        self.assertEqual(my_orders.content.decode().count('class="claim-code"'), 2)
        self.assertEqual(
            sum(bool(item.show_store_claim) for item in my_orders.context["active_orders"]), 2,
        )

        self.client.force_login(self.merchant)
        detail = self.client.get(reverse("main:validate_claim"), {"code": store_codes[0]})
        self.assertEqual(len(detail.context["claim_orders"]), 2)
        self.assertEqual(detail.context["claim_total"], Decimal("50000"))
        payload = {"action": "confirm", "claim_qr_code": store_codes[0]}
        self.client.post(reverse("main:validate_claim"), payload)
        self.assertEqual(
            list(OrderSystem.objects.filter(pk__in=[item.pk for item in store_orders])
                 .values_list("payment_status", flat=True)),
            ["completed", "completed"],
        )
        self.assertEqual(MerchantWallet.objects.get(merchant=self.merchant).balance, Decimal("50000"))
        other_order.refresh_from_db()
        self.assertEqual(other_order.payment_status, "paid")
        self.client.post(reverse("main:validate_claim"), payload)
        self.assertEqual(MerchantWallet.objects.get(merchant=self.merchant).balance, Decimal("50000"))

    def test_store_claim_stays_separate_across_checkouts(self):
        first = self.create_order(status=OrderSystem.PaymentStatus.PAID)
        second = self.create_order(
            status=OrderSystem.PaymentStatus.PAID, claim_code="SBQR-SECOND1234",
        )
        self.client.force_login(self.merchant)

        self.client.post(reverse("main:validate_claim"), {
            "action": "confirm", "claim_qr_code": first.claim_qr_code,
        })

        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.payment_status, "completed")
        self.assertEqual(second.payment_status, "paid")
        self.assertEqual(MerchantWallet.objects.get(merchant=self.merchant).balance, first.total_price)

    def test_store_claim_uses_remaining_product_when_code_owner_expires(self):
        first = self.create_order(status=OrderSystem.PaymentStatus.PAID)
        first.payment_qr_id = "SBPAY-AAAAAAAAAAAA-001"
        first.pickup_deadline = timezone.now() - timedelta(minutes=1)
        first.save(update_fields=("payment_qr_id", "pickup_deadline"))
        second = OrderSystem.objects.create(
            consumer=self.consumer, product=self.product,
            quantity=1, unit_price=Decimal("15000"), total_price=Decimal("15000"),
            payment_status=OrderSystem.PaymentStatus.PAID,
            payment_qr_id="SBPAY-AAAAAAAAAAAA-002",
            pickup_deadline=timezone.now() + timedelta(hours=1),
        )
        self.client.force_login(self.consumer)
        my_orders = self.client.get(reverse("main:order_list"))
        self.assertEqual(my_orders.content.decode().count('class="claim-code"'), 1)
        self.assertContains(my_orders, first.claim_qr_code)

        self.client.force_login(self.merchant)
        detail = self.client.get(reverse("main:validate_claim"), {"code": first.claim_qr_code})
        self.assertTrue(detail.context["claim_ready"])
        self.assertEqual(detail.context["claim_total"], second.total_price)
        self.client.post(reverse("main:validate_claim"), {
            "action": "confirm", "claim_qr_code": first.claim_qr_code,
        })
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.payment_status, "expired")
        self.assertEqual(second.payment_status, "completed")
        self.assertEqual(MerchantWallet.objects.get(merchant=self.merchant).balance, second.total_price)

    def test_existing_per_item_claim_codes_work_as_one_store_claim(self):
        first = self.create_order(
            status=OrderSystem.PaymentStatus.PAID, claim_code="SBQR-OLD-FIRST",
        )
        second = self.create_order(
            status=OrderSystem.PaymentStatus.PAID, claim_code="SBQR-OLD-SECOND",
        )
        first.payment_qr_id = "SBPAY-BBBBBBBBBBBB-001"
        second.payment_qr_id = "SBPAY-BBBBBBBBBBBB-002"
        first.save(update_fields=("payment_qr_id",))
        second.save(update_fields=("payment_qr_id",))

        my_orders = self.client.get(reverse("main:order_list"))
        self.assertEqual(my_orders.content.decode().count('class="claim-code"'), 1)

        self.client.force_login(self.merchant)
        self.client.post(reverse("main:validate_claim"), {
            "action": "confirm", "claim_qr_code": second.claim_qr_code,
        })
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.payment_status, "completed")
        self.assertEqual(second.payment_status, "completed")
        self.assertEqual(MerchantWallet.objects.get(merchant=self.merchant).balance, Decimal("30000"))

    def test_checkout_validates_entire_cart_before_reserving_any_stock(self):
        coffee = self.second_product()
        for product in (self.product, coffee):
            self.client.get(reverse("main:checkout_product", args=(product.pk,)))
        MerchantProduct.objects.filter(pk=coffee.pk).update(product_stock=0)
        response = self.client.post(reverse("main:checkout"))
        self.assertRedirects(response, reverse("main:checkout"))
        self.assertFalse(OrderSystem.objects.exists())
        self.product.refresh_from_db()
        self.assertEqual(self.product.product_stock, 5)

    def test_simulator_is_admin_only_for_get_and_post(self):
        for user in (self.consumer, self.merchant):
            self.client.force_login(user)
            self.assertEqual(self.client.get(reverse("main:simulator_bayar")).status_code, 403)
            self.assertEqual(self.client.post(reverse("main:simulator_bayar"), {"action": "confirm"}).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(reverse("main:simulator_bayar")).status_code, 302)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(reverse("main:simulator_bayar")).status_code, 200)

    def test_simulator_rejects_fake_images_unsigned_qr_and_direct_confirmation(self):
        order = self.create_order()
        blank = BytesIO()
        try:
            qrcode.make("QR lain", image_factory=PyPNGImage).save(blank)
        except (ImportError, Exception):
            qrcode.make("QR lain").save(blank, format="PNG")
        unsigned = BytesIO()
        try:
            qrcode.make("SISABIJAK-PAY:" + order.payment_qr_id, image_factory=PyPNGImage).save(unsigned)
        except (ImportError, Exception):
            qrcode.make("SISABIJAK-PAY:" + order.payment_qr_id).save(unsigned, format="PNG")
        self.client.force_login(self.admin)
        for content in (b"not-a-picture", blank.getvalue(), unsigned.getvalue()):
            response = self.client.post(reverse("main:simulator_bayar"), {
                "action": "scan",
                "order_id": order.pk,
                "payment_proof": SimpleUploadedFile(order.payment_qr_id + ".png", content, content_type="image/png"),
            })
            self.assertNotIn("payment_token", response.context)
        self.client.post(reverse("main:simulator_bayar"), {
            "action": "confirm", "payment_qr_id": order.payment_qr_id,
        })
        order.refresh_from_db()
        self.assertFalse(order.payment_proof)
        self.assertEqual(order.payment_status, "pending")

    def test_simulator_rejects_changed_amount_and_partial_cart_qr(self):
        coffee = self.second_product()
        for product in (self.product, coffee):
            self.client.get(reverse("main:checkout_product", args=(product.pk,)))
        self.client.post(reverse("main:checkout"))
        order = OrderSystem.objects.order_by("pk").first()
        proof = self.payment_image(order)
        # Even a signed token must describe the whole saved checkout, not one item.
        token = signing.dumps({
            "consumer": self.consumer.pk,
            "items": [[order.payment_qr_id, str(order.total_price)]],
        }, salt="orders.payment")
        partial = _payment_png(token)
        self.client.force_login(self.admin)
        response = self.client.post(reverse("main:simulator_bayar"), {
            "action": "scan", "payment_proof": SimpleUploadedFile("partial.png", partial),
        })
        self.assertContains(response, "QR tidak cocok")
        OrderSystem.objects.filter(pk=order.pk).update(total_price=Decimal("999"))
        response = self.client.post(reverse("main:simulator_bayar"), {"action": "scan", "payment_proof": proof})
        self.assertContains(response, "QR tidak cocok")
        self.assertFalse(OrderSystem.objects.exclude(payment_status="pending").exists())

    def test_simulator_rejects_modified_downloaded_png(self):
        order = self.create_order()
        original = bytearray(self.payment_image(order).read())
        original[50] ^= 1
        self.client.force_login(self.admin)
        response = self.client.post(reverse("main:simulator_bayar"), {
            "action": "scan",
            "payment_proof": SimpleUploadedFile("payment.png", bytes(original), content_type="image/png"),
        })
        self.assertNotIn("payment_token", response.context)
        order.refresh_from_db()
        self.assertFalse(order.payment_proof)
        self.assertEqual(order.payment_status, "pending")

    def test_expired_cart_restores_all_stock_once_and_cannot_be_paid(self):
        coffee = self.second_product()
        for product in (self.product, coffee):
            self.client.get(reverse("main:checkout_product", args=(product.pk,)))
        self.client.post(reverse("main:checkout"))
        order = OrderSystem.objects.first()
        proof = self.payment_image(order)
        OrderSystem.objects.update(created_at=timezone.now() - timedelta(minutes=16))
        self.client.force_login(self.admin)
        response = self.client.post(reverse("main:simulator_bayar"), {"action": "scan", "payment_proof": proof})
        self.assertRedirects(response, reverse("main:simulator_bayar"))
        self.assertFalse(OrderSystem.objects.exclude(payment_status="expired").exists())
        self.client.force_login(self.consumer)
        page = self.client.get(reverse("main:payment_detail", args=(order.pk,)))
        self.assertNotContains(page, "data-payment-poll")
        self.product.refresh_from_db()
        coffee.refresh_from_db()
        self.assertEqual(self.product.product_stock, 5)
        self.assertEqual(coffee.product_stock, 4)

    def test_merchant_dashboard_links_and_full_redeem_history(self):
        for _ in range(5):
            self.create_order()
        OrderSystem.objects.update(payment_status="completed")
        self.client.force_login(self.merchant)
        dashboard = self.client.get(reverse("main:product_view"))
        for target in ("main:product_create", "main:merchant_orders", "main:validate_claim"):
            self.assertContains(dashboard, reverse(target))
        incoming = self.client.get(reverse("main:merchant_orders"))
        self.assertEqual(len(incoming.context["displayed_orders"]), 0)
        history = self.client.get(reverse("main:merchant_orders"), {"tab": "history"})
        self.assertEqual(len(history.context["displayed_orders"]), 5)
        for order in OrderSystem.objects.all():
            self.assertContains(history, order.order_number)
        self.client.force_login(self.other_merchant)
        other = self.client.get(reverse("main:merchant_orders"), {"tab": "history"})
        self.assertEqual(len(other.context["displayed_orders"]), 0)


class UserRoleTests(TestCase):
    def test_new_web_user_is_consumer(self):
        user = User.objects.create_user(username="consumer", password="password123")
        self.assertEqual(user.profile.role, UserProfile.Role.CONSUMER)

    def test_consumer_cannot_access_merchant_dashboard(self):
        user = User.objects.create_user(username="consumer", password="password123")
        self.client.force_login(user)
        response = self.client.get(reverse("main:product_view"))
        self.assertRedirects(response, reverse("main:show_main"))

    def test_merchant_can_access_merchant_dashboard(self):
        user = User.objects.create_user(username="merchant", password="password123")
        user.profile.role = UserProfile.Role.MERCHANT
        user.profile.save()
        self.client.force_login(user)
        response = self.client.get(reverse("main:product_view"))
        self.assertEqual(response.status_code, 200)


class ConsumerProfileTests(TestCase):
    def setUp(self):
        self.consumer = User.objects.create_user(
            username="consumer_profile_test",
            password="OldPassword123!",
        )
        self.client.force_login(self.consumer)

    def test_consumer_can_open_edit_profile_page(self):
        response = self.client.get(reverse("main:edit_profile"))

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "edit_profile_view.html")
        self.assertIn("profile_form", response.context)
        self.assertIn("password_form", response.context)

    def test_merchant_cannot_open_consumer_edit_profile_page(self):
        merchant = User.objects.create_user(
            username="merchant_profile_test",
            password="OldPassword123!",
        )
        merchant.profile.role = UserProfile.Role.MERCHANT
        merchant.profile.save()

        self.client.force_login(merchant)
        response = self.client.get(reverse("main:edit_profile"))

        self.assertRedirects(response, reverse("main:show_main"))


class ConsumerPasswordChangeTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="password_change_test",
            password="OldPassword123!",
        )
        self.client.force_login(self.user)

    def test_consumer_can_change_password(self):
        response = self.client.post(
            reverse("main:edit_profile"),
            {
                "action": "password",
                "old_password": "OldPassword123!",
                "new_password1": "NewPassword456!Secure",
                "new_password2": "NewPassword456!Secure",
            },
        )

        self.user.refresh_from_db()
        self.assertTrue(
            self.user.check_password("NewPassword456!Secure")
        )
        self.assertFalse(
            self.user.check_password("OldPassword123!")
        )


class MerchantProductApiPermissionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        from rest_framework.authtoken.models import Token

        cls.merchant_a = User.objects.create_user(
            username="merchant_api_a", password="test-password",
        )
        cls.merchant_a.profile.role = UserProfile.Role.MERCHANT
        cls.merchant_a.profile.save(update_fields=("role",))
        cls.token_a = Token.objects.create(user=cls.merchant_a).key

        cls.merchant_b = User.objects.create_user(
            username="merchant_api_b", password="test-password",
        )
        cls.merchant_b.profile.role = UserProfile.Role.MERCHANT
        cls.merchant_b.profile.save(update_fields=("role",))
        cls.token_b = Token.objects.create(user=cls.merchant_b).key

        cls.consumer = User.objects.create_user(
            username="consumer_api", password="test-password",
        )
        cls.consumer_token = Token.objects.create(user=cls.consumer).key

        cls.admin = User.objects.create_superuser(
            username="admin_api", password="test-password", email="admin_api@example.test",
        )
        cls.admin_token = Token.objects.create(user=cls.admin).key

        now = timezone.now()
        cls.product_a = MerchantProduct.objects.create(
            merchant=cls.merchant_a,
            product_name="Bread A",
            product_stock=5,
            product_status=MerchantProduct.Status.AVAILABLE,
            real_price=Decimal("25000"),
            discount_rate=Decimal("20"),
            start_pickup=now + timedelta(hours=1),
            end_pickup=now + timedelta(hours=3),
        )
        cls.product_b = MerchantProduct.objects.create(
            merchant=cls.merchant_b,
            product_name="Bread B",
            product_stock=3,
            product_status=MerchantProduct.Status.AVAILABLE,
            real_price=Decimal("30000"),
            discount_rate=Decimal("50"),
            start_pickup=now + timedelta(hours=1),
            end_pickup=now + timedelta(hours=3),
        )

    def _auth_header(self, token):
        return {"HTTP_AUTHORIZATION": f"Token {token}"}

    def test_unauthenticated_requests_return_401(self):
        self.assertEqual(
            self.client.get(reverse("main:api_merchant_product_list")).status_code,
            401,
        )
        self.assertEqual(
            self.client.post(
                reverse("main:api_merchant_product_create"),
                data={"product_name": "Guest Bread", "real_price": "10000"},
                content_type="application/json",
            ).status_code,
            401,
        )
        self.assertEqual(
            self.client.post(
                reverse("main:api_merchant_product_update", args=(self.product_a.pk,)),
                data={"product_name": "Hacked"},
                content_type="application/json",
            ).status_code,
            401,
        )
        self.assertEqual(
            self.client.post(
                reverse("main:api_merchant_product_delete", args=(self.product_a.pk,)),
            ).status_code,
            401,
        )

    def test_non_merchant_roles_return_403(self):
        for token in (self.consumer_token, self.admin_token):
            headers = self._auth_header(token)
            self.assertEqual(
                self.client.get(reverse("main:api_merchant_product_list"), **headers).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(
                    reverse("main:api_merchant_product_create"),
                    data={"product_name": "Forbidden Bread", "real_price": "10000"},
                    content_type="application/json",
                    **headers,
                ).status_code,
                403,
            )
            self.assertEqual(
                self.client.get(
                    reverse("main:api_merchant_product_detail", args=(self.product_a.pk,)),
                    **headers,
                ).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(
                    reverse("main:api_merchant_product_delete", args=(self.product_a.pk,)),
                    **headers,
                ).status_code,
                403,
            )

    def test_merchant_only_sees_and_modifies_own_products_with_token(self):
        headers_a = self._auth_header(self.token_a)

        list_res = self.client.get(reverse("main:api_merchant_product_list"), **headers_a)
        self.assertEqual(list_res.status_code, 200)
        names = [item["product_name"] for item in list_res.json()]
        self.assertEqual(names, ["Bread A"])

        # Merchant A cannot access or modify Merchant B's product
        self.assertEqual(
            self.client.get(
                reverse("main:api_merchant_product_detail", args=(self.product_b.pk,)),
                **headers_a,
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                reverse("main:api_merchant_product_update", args=(self.product_b.pk,)),
                data={"product_name": "Stolen"},
                content_type="application/json",
                **headers_a,
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                reverse("main:api_merchant_product_delete", args=(self.product_b.pk,)),
                **headers_a,
            ).status_code,
            403,
        )

        # Merchant A can create, update, and delete own product
        create_res = self.client.post(
            reverse("main:api_merchant_product_create"),
            data={
                "product_name": "Croissant A",
                "product_stock": 4,
                "product_status": "available",
                "real_price": "20000",
                "discount_rate": "50",
            },
            content_type="application/json",
            **headers_a,
        )
        self.assertEqual(create_res.status_code, 201)
        created_id = create_res.json()["data"]["product_id"]

        update_res = self.client.post(
            reverse("main:api_merchant_product_update", args=(created_id,)),
            data={"product_name": "Croissant A Updated"},
            content_type="application/json",
            **headers_a,
        )
        self.assertEqual(update_res.status_code, 200)
        self.assertEqual(update_res.json()["data"]["product_name"], "Croissant A Updated")

        delete_res = self.client.post(
            reverse("main:api_merchant_product_delete", args=(created_id,)),
            **headers_a,
        )
        self.assertEqual(delete_res.status_code, 200)
        self.assertFalse(MerchantProduct.objects.filter(pk=created_id).exists())


class MerchantProfileApiTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        from rest_framework.authtoken.models import Token

        cls.merchant = User.objects.create_user(
            username="merchant_profile_api",
            password="OldPassword123!",
            email="merchant@example.test",
        )
        cls.merchant.profile.role = UserProfile.Role.MERCHANT
        cls.merchant.profile.save(update_fields=("role",))
        cls.merchant_token = Token.objects.create(user=cls.merchant).key

        cls.consumer = User.objects.create_user(
            username="buyer_profile_api",
            password="OldPassword123!",
        )
        cls.admin = User.objects.create_superuser(
            username="admin_profile_api",
            password="OldPassword123!",
            email="admin@example.test",
        )
        cls.admin_token = Token.objects.create(user=cls.admin).key

        now = timezone.now()
        cls.product = MerchantProduct.objects.create(
            merchant=cls.merchant,
            product_name="Sourdough Box",
            product_stock=5,
            product_status=MerchantProduct.Status.AVAILABLE,
            real_price=Decimal("40000"),
            discount_rate=Decimal("50"),
            start_pickup=now + timedelta(hours=1),
            end_pickup=now + timedelta(hours=3),
        )
        OrderSystem.objects.create(
            consumer=cls.consumer,
            product=cls.product,
            quantity=1,
            unit_price=Decimal("20000"),
            total_price=Decimal("20000"),
            payment_status=OrderSystem.PaymentStatus.COMPLETED,
            pickup_deadline=cls.product.end_pickup,
        )
        OrderSystem.objects.create(
            consumer=cls.consumer,
            product=cls.product,
            quantity=2,
            unit_price=Decimal("20000"),
            total_price=Decimal("40000"),
            payment_status=OrderSystem.PaymentStatus.COMPLETED,
            pickup_deadline=cls.product.end_pickup,
        )
        # Paid (not completed) should not be counted in total_orders_completed
        OrderSystem.objects.create(
            consumer=cls.consumer,
            product=cls.product,
            quantity=1,
            unit_price=Decimal("20000"),
            total_price=Decimal("20000"),
            payment_status=OrderSystem.PaymentStatus.PAID,
            pickup_deadline=cls.product.end_pickup,
        )

    def _auth_headers(self, token):
        return {
            "HTTP_AUTHORIZATION": f"Token {token}",
            "HTTP_ACCEPT": "application/json",
        }

    def test_merchant_account_profile_returns_phone_and_completed_orders(self):
        headers = self._auth_headers(self.merchant_token)
        response = self.client.get(reverse("main:account_profile"), **headers)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["role"], "merchant")
        self.assertEqual(body["total_orders_completed"], 2)
        self.assertEqual(body["profile"]["username"], "merchant_profile_api")
        self.assertEqual(body["profile"]["total_orders_completed"], 2)
        self.assertEqual(body["profile"]["phone_number"], "")

    def test_merchant_can_update_profile_and_password_via_account_profile_and_edit_profile(self):
        headers = self._auth_headers(self.merchant_token)

        # 1. Update via POST /account-profile/
        update_res = self.client.post(
            reverse("main:account_profile"),
            data={"username": "merchant_renamed", "phone_number": "8123456789"},
            content_type="application/json",
            **headers,
        )
        self.assertEqual(update_res.status_code, 200)
        update_body = update_res.json()
        self.assertTrue(update_body["success"])
        self.assertEqual(update_body["profile"]["username"], "merchant_renamed")
        self.assertEqual(update_body["profile"]["phone_number"], "+628123456789")
        self.assertEqual(update_body["profile"]["total_orders_completed"], 2)

        # Verify GET /account-profile/ reflects updated phone & username
        get_res = self.client.get(reverse("main:account_profile"), **headers)
        self.assertEqual(get_res.status_code, 200)
        self.assertEqual(get_res.json()["profile"]["phone_number"], "+628123456789")
        self.assertEqual(get_res.json()["profile"]["username"], "merchant_renamed")

        # 2. Update via POST /consumer/edit-profile/ (no longer 403 for Merchant)
        compat_res = self.client.post(
            reverse("main:edit_profile"),
            data={"username": "merchant_renamed", "phone_number": "8129999888"},
            content_type="application/json",
            **headers,
        )
        self.assertEqual(compat_res.status_code, 200)
        self.assertEqual(compat_res.json()["profile"]["phone_number"], "+628129999888")

        # 3. Change password via POST /account-profile/
        pwd_res = self.client.post(
            reverse("main:account_profile"),
            data={
                "old_password": "OldPassword123!",
                "new_password": "NewMerchantPass456!",
                "confirm_password": "NewMerchantPass456!",
            },
            content_type="application/json",
            **headers,
        )
        self.assertEqual(pwd_res.status_code, 200)
        self.merchant.refresh_from_db()
        self.assertTrue(self.merchant.check_password("NewMerchantPass456!"))

    def test_profile_update_rejects_unauthenticated_and_allows_admin_profile_photo(self):
        unauth_res = self.client.post(
            reverse("main:account_profile"),
            data={"username": "guest_hack"},
            content_type="application/json",
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(unauth_res.status_code, 401)

        with TemporaryDirectory() as media_dir, override_settings(MEDIA_ROOT=media_dir):
            png_bytes = base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
            )
            admin_photo = SimpleUploadedFile(
                "admin_avatar.png",
                png_bytes,
                content_type="image/png",
            )
            admin_res = self.client.post(
                reverse("main:account_profile"),
                data={"username": "admin_profile_api", "profile_photo": admin_photo},
                **self._auth_headers(self.admin_token),
            )
            self.assertEqual(admin_res.status_code, 200)
            body = admin_res.json()
            self.assertTrue(body["success"])
            self.assertIn("/media/profile_photos/", body["profile"]["profile_photo_url"])
            self.assertIn("/media/profile_photos/", body["user"]["profile_photo_url"])

            # Consumer & Merchant can upload, replace, and remove profile photos too
            merchant_photo = SimpleUploadedFile(
                "merchant_avatar.heic",
                png_bytes,
                content_type="image/heic",
            )
            merchant_res = self.client.post(
                reverse("main:account_profile"),
                data={"profile_photo": merchant_photo},
                **self._auth_headers(self.merchant_token),
            )
            self.assertEqual(merchant_res.status_code, 200)
            self.assertTrue(merchant_res.json()["profile"]["profile_photo_url"].endswith(".heic"))

            # Remove profile photo
            remove_res = self.client.post(
                reverse("main:account_profile"),
                data={"remove_profile_photo": True},
                content_type="application/json",
                **self._auth_headers(self.merchant_token),
            )
            self.assertEqual(remove_res.status_code, 200)
            self.assertEqual(remove_res.json()["profile"]["profile_photo_url"], "")

            # Reject unsupported extension
            bad_file = SimpleUploadedFile("bad.txt", b"hello", content_type="text/plain")
            bad_res = self.client.post(
                reverse("main:account_profile"),
                data={"profile_photo": bad_file},
                **self._auth_headers(self.merchant_token),
            )
            self.assertEqual(bad_res.status_code, 400)


class LandingAndLocationApiTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        from .models import MerchantLocationIntegrator

        now = timezone.now()
        cls.merchant_new = User.objects.create_user(
            username="merchant_recent",
            password="test-password",
            first_name="Roti Baru",
        )
        cls.merchant_new.profile.role = UserProfile.Role.MERCHANT
        cls.merchant_new.profile.save(update_fields=("role",))

        cls.merchant_old = User.objects.create_user(
            username="merchant_veteran",
            password="test-password",
            first_name="Kopi Lama",
        )
        cls.merchant_old.profile.role = UserProfile.Role.MERCHANT
        cls.merchant_old.profile.save(update_fields=("role",))
        User.objects.filter(pk=cls.merchant_old.pk).update(
            date_joined=now - timedelta(days=60)
        )

        cls.location = MerchantLocationIntegrator.objects.create(
            name_merchant="Roti Baru",
            address="Jl. Margonda Raya No. 1",
            latitude=-6.369,
            longitude=106.828,
        )

        cls.deal_low = MerchantProduct.objects.create(
            merchant=cls.merchant_new,
            product_name="Croissant Pack",
            product_stock=3,
            product_status=MerchantProduct.Status.AVAILABLE,
            real_price=Decimal("40000"),
            discount_rate=Decimal("25"),
            start_pickup=now + timedelta(hours=1),
            end_pickup=now + timedelta(hours=3),
            address="Jl. Margonda Raya No. 1",
        )
        cls.deal_high = MerchantProduct.objects.create(
            merchant=cls.merchant_old,
            product_name="Pastry Surprise Box",
            product_stock=2,
            product_status=MerchantProduct.Status.AVAILABLE,
            real_price=Decimal("50000"),
            discount_rate=Decimal("60"),
            start_pickup=now + timedelta(hours=1),
            end_pickup=now + timedelta(hours=4),
            address="Jl. Raya Depok No. 2",
        )
        # Expired product should be excluded from active deals & stats
        MerchantProduct.objects.create(
            merchant=cls.merchant_old,
            product_name="Expired Bread",
            product_stock=5,
            product_status=MerchantProduct.Status.AVAILABLE,
            real_price=Decimal("20000"),
            discount_rate=Decimal("80"),
            start_pickup=now - timedelta(hours=4),
            end_pickup=now - timedelta(hours=1),
        )

    def test_landing_and_v1_endpoints_return_real_stats_and_sorted_deals(self):
        for route_name in ("main:landing-data", "main:api-v1-landing-data"):
            res = self.client.get(reverse(route_name))
            self.assertEqual(res.status_code, 200)
            body = res.json()
            stats = body["environment_stats"]
            self.assertEqual(stats["available_packages"], 2)
            self.assertEqual(stats["active_merchants"], 2)
            self.assertEqual(stats["new_merchants"], 1)
            self.assertEqual(stats["max_discount_percent"], 60)
            self.assertEqual(stats["estimated_co2_saved_kg"], 5.0)

            deals = body["daily_deals"]
            self.assertEqual(len(deals), 2)
            self.assertEqual(deals[0]["id"], self.deal_high.product_id)
            self.assertEqual(deals[0]["product_id"], self.deal_high.product_id)
            self.assertEqual(deals[0]["original_price"], 50000)
            self.assertEqual(deals[0]["discounted_price"], 20000)
            self.assertEqual(deals[0]["discount_percentage"], 60)
            self.assertEqual(deals[1]["discount_percentage"], 25)

    def test_daily_deals_and_merchant_locations_endpoints(self):
        for route_name in ("main:landing-daily-deals", "main:api-v1-landing-daily-deals"):
            res = self.client.get(reverse(route_name))
            self.assertEqual(res.status_code, 200)
            deals = res.json()
            self.assertEqual(len(deals), 2)
            self.assertEqual(deals[0]["product_id"], self.deal_high.product_id)

        for route_name in ("main:merchant-location-list", "main:api-v1-merchant-location-list"):
            res = self.client.get(reverse(route_name))
            self.assertEqual(res.status_code, 200)
            self.assertEqual(len(res.json()), 1)
            self.assertEqual(res.json()[0]["name_merchant"], "Roti Baru")

        detail_res = self.client.get(
            reverse("main:api-v1-merchant-location-detail", args=(self.location.id_merchant,))
        )
        self.assertEqual(detail_res.status_code, 200)
        self.assertEqual(detail_res.json()["name_merchant"], "Roti Baru")


class RegisterPasswordValidationApiTests(TestCase):
    def test_api_register_rejects_short_and_weak_passwords_and_accepts_strong(self):
        short_res = self.client.post(
            reverse("main:api_register"),
            data={
                "username": "short_pwd_user",
                "password": "abc",
                "password_confirm": "abc",
            },
            content_type="application/json",
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(short_res.status_code, 400)
        self.assertFalse(User.objects.filter(username="short_pwd_user").exists())

        numeric_res = self.client.post(
            reverse("main:api_register"),
            data={
                "username": "numeric_pwd_user",
                "password": "12345678",
                "password_confirm": "12345678",
            },
            content_type="application/json",
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(numeric_res.status_code, 400)
        self.assertFalse(User.objects.filter(username="numeric_pwd_user").exists())

        valid_res = self.client.post(
            reverse("main:api_register"),
            data={
                "username": "strong_pwd_user",
                "password": "EcoHero2026!",
                "password_confirm": "EcoHero2026!",
            },
            content_type="application/json",
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(valid_res.status_code, 201)
        self.assertTrue(User.objects.filter(username="strong_pwd_user").exists())

    def test_merchant_validate_claim_api_returns_order_number_and_pickup_deadline(self):
        from rest_framework.authtoken.models import Token

        merchant = User.objects.create_user(username="m_claim_api", password="test-password")
        merchant.profile.role = UserProfile.Role.MERCHANT
        merchant.profile.save(update_fields=("role",))
        token = Token.objects.create(user=merchant).key
        consumer = User.objects.create_user(username="c_claim_api", password="test-password")
        now = timezone.now()
        product = MerchantProduct.objects.create(
            merchant=merchant,
            product_name="Bagel Box",
            product_stock=3,
            product_status=MerchantProduct.Status.AVAILABLE,
            real_price=Decimal("30000"),
            discount_rate=Decimal("50"),
            start_pickup=now + timedelta(hours=1),
            end_pickup=now + timedelta(hours=3),
        )
        order = OrderSystem.objects.create(
            consumer=consumer,
            product=product,
            quantity=1,
            unit_price=Decimal("15000"),
            total_price=Decimal("15000"),
            payment_status=OrderSystem.PaymentStatus.PAID,
            claim_qr_code="SBQR-META1234",
            pickup_deadline=product.end_pickup,
        )

        res = self.client.get(
            reverse("main:api_merchant_validate_claim"),
            {"code": order.claim_qr_code},
            HTTP_AUTHORIZATION=f"Token {token}",
        )
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["order_number"], order.order_number)
        self.assertEqual(body["payment_status"], "paid")
        self.assertTrue(body["pickup_deadline"])
        self.assertTrue(body["can_claim"])





