import base64
import hmac
import json
import zlib
from datetime import timedelta
from decimal import Decimal
from io import BytesIO

import qrcode
try:
    from qrcode.image.pure import PyPNGImage
except ImportError:
    PyPNGImage = None

from django.contrib import messages
from django.contrib.auth import authenticate, login, logout, update_session_auth_hash
from django.contrib.auth.decorators import login_required, user_passes_test
from django.contrib.auth.forms import (
    AuthenticationForm,
    PasswordChangeForm,
    UserCreationForm,
)
from django.contrib.auth.models import User
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import F, Max
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt, csrf_protect
from django.db.models import Q, ProtectedError
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from rest_framework import status
from rest_framework.authentication import TokenAuthentication
from rest_framework.authtoken.models import Token
from rest_framework.decorators import api_view, permission_classes, authentication_classes
from rest_framework.permissions import AllowAny, BasePermission, IsAuthenticated
from rest_framework.response import Response
from catalog.permissions import CsrfExemptSessionAuthentication


from .serializers import (
    LoginSerializer,
    RegisterSerializer,
    UserSerializer,
    get_user_role,
    MerchantLocationSerializer,
    DailyDealSerializer,
    MerchantProductSerializer,
    ConsumerOrderSerializer,
    ConsumerProfileSerializer,
    ConsumerProfileUpdateSerializer,
)

from django.views.decorators.http import (
    require_GET,
    require_http_methods,
    require_POST,
)

from .decorators import is_merchant, merchant_required as product_merchant_required
from .forms import ConsumerProfileForm, MerchantProductForm
from .models import (
    ConsumerProfile,
    MerchantLocationIntegrator,
    MerchantProduct,
    MerchantWallet,
    OrderSystem,
    UserProfile,
    generate_payment_qr_id,
)


PAYMENT_QR_SALT = "orders.payment"
PAYMENT_QR_PREFIX = "SISABIJAK-PAY:"
PAYMENT_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PAYMENT_PNG_MARKER = b"SisaBijakPayment\x00"

@never_cache
def show_main(request):
    merchants_qs = MerchantLocationIntegrator.objects.all()
    merchants_data = [
        {
            "id_merchant": str(m.id_merchant),
            "name_merchant": m.name_merchant,
            "address": m.address,
            "latitude": float(m.latitude),
            "longitude": float(m.longitude),
        }
        for m in merchants_qs
        if m.latitude is not None and m.longitude is not None
    ]

    nearby_list = list(merchants_qs)

    if not nearby_list:
        nearby_dict = {}
        for p in MerchantProduct.objects.select_related("merchant").all():
            m_name = getattr(p, "merchant_name", None) or p.merchant.username
            addr = getattr(p, "address", "")
            key = f"{m_name}_{addr}"

            entry = nearby_dict.setdefault(
                key,
                {
                    "id_merchant": f"m-{len(nearby_dict) + 1}",
                    "name_merchant": m_name,
                    "address": addr,
                    "active_packages": 0,
                },
            )

            stock = getattr(p, "product_stock", 0) or 0
            if stock > 0:
                entry["active_packages"] += 1

        nearby_list = list(nearby_dict.values())

    deals = (
        MerchantProduct.objects
        .filter(
            product_status=MerchantProduct.Status.AVAILABLE,
            product_stock__gt=0,
            end_pickup__gt=timezone.now(),
        )
        .select_related("merchant")
        .order_by("-discount_rate", "start_pickup")[:4]
    )

    context = {
        "deals": deals,
        "deal_placeholders": range(4 - len(deals)),
        "nearby": nearby_list,
        "merchants_data": merchants_data,
    }
    return render(request, "index.html", context)


def _is_api_request(request):
    """Mendeteksi apakah request berasal dari klien API/Mobile (bukan web form biasa)."""
    content_type = request.content_type or ""
    accept = request.headers.get("Accept", "")
    return (
        "application/json" in content_type
        or "application/json" in accept
        or bool(request.headers.get("Authorization"))
        or request.path.startswith("/auth/")
        or request.path.startswith("/api/")
        or request.headers.get("X-Requested-With") == "XMLHttpRequest"
    )


class IsConsumerProfileUser(BasePermission):
    message = "This endpoint is only available for consumer accounts."

    def has_permission(self, request, view):
        return _is_consumer(request.user)


class IsConsumerOrMerchantProfileUser(BasePermission):
    message = "This endpoint is only available for consumer or merchant accounts."

    def has_permission(self, request, view):
        return _is_consumer(request.user) or _is_merchant(request.user)


# ================= API AUTH (DRF) =================

@csrf_exempt
@api_view(["POST"])
@permission_classes([AllowAny])
def api_login(request):
    """
    Endpoint DRF untuk autentikasi mobile:
    Menerima JSON: {"username": "...", "password": "..."} atau Form data.
    """
    data = request.data if hasattr(request, "data") else {}
    if not data and request.body:
        try:
            data = json.loads(request.body)
        except Exception:
            data = {}
    if not data and request.POST:
        data = request.POST

    username = str(data.get("username", "")).strip()
    password = str(data.get("password", ""))

    if not username or not password:
        return Response(
            {
                "status": False,
                "message": "Username and password are required.",
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    user = authenticate(request, username=username, password=password)
    if user is not None:
        login(request, user)
        token, _ = Token.objects.get_or_create(user=user)
        role = get_user_role(user)
        response_data = {
            "status": True,
            "message": f"Welcome, {user.username}!",
            "token": token.key,
            "username": user.username,
            "role": role,
            "user": UserSerializer(user, context={"request": request}).data,
        }
        response = Response(response_data, status=status.HTTP_200_OK)
        response.set_cookie(
            "last_login",
            timezone.localtime().strftime("%Y-%m-%d %H:%M:%S"),
        )
        return response
    else:
        return Response(
            {
                "status": False,
                "message": "Invalid username or password.",
            },
            status=status.HTTP_401_UNAUTHORIZED,
        )


@csrf_exempt
@api_view(["POST"])
@permission_classes([AllowAny])
def api_register(request):
    """
    Endpoint DRF untuk registrasi Consumer dari aplikasi mobile:
    Menerima JSON: {"username": "...", "password": "...", "password_confirm": "...", "email": "..."}
    """
    data = request.data if hasattr(request, "data") else {}
    if not data and request.body:
        try:
            data = json.loads(request.body)
        except Exception:
            data = {}
    if not data and request.POST:
        data = request.POST

    serializer = RegisterSerializer(data=data)
    if serializer.is_valid():
        user = serializer.save()
        token, _ = Token.objects.get_or_create(user=user)
        return Response(
            {
                "status": True,
                "message": "Account created successfully. Please sign in.",
                "token": token.key,
                "username": user.username,
                "role": "consumer",
                "user": UserSerializer(user, context={"request": request}).data,
            },
            status=status.HTTP_201_CREATED,
        )

    # Ambil pesan error yang ramah pengguna
    first_error = "Registration failed."
    for field, errors in serializer.errors.items():
        if isinstance(errors, list) and errors:
            first_error = f"{errors[0]}"
            break
        elif isinstance(errors, str):
            first_error = f"{errors}"
            break

    return Response(
        {
            "status": False,
            "message": first_error,
            "errors": serializer.errors,
        },
        status=status.HTTP_400_BAD_REQUEST,
    )


@csrf_exempt
@api_view(["POST", "GET"])
@authentication_classes([TokenAuthentication, CsrfExemptSessionAuthentication])
@permission_classes([AllowAny])
def api_logout(request):
    """Endpoint DRF untuk logout pengguna."""
    if request.user.is_authenticated:
        Token.objects.filter(user=request.user).delete()
        logout(request)
        response = Response(
            {
                "status": True,
                "message": "Signed out successfully!",
            },
            status=status.HTTP_200_OK,
        )
        response.delete_cookie("last_login")
        return response
    return Response(
        {
            "status": True,
            "message": "Already signed out.",
        },
        status=status.HTTP_200_OK,
    )


@csrf_exempt
@never_cache
@api_view(["GET", "POST", "PUT", "PATCH"])
@authentication_classes([TokenAuthentication, CsrfExemptSessionAuthentication])
@permission_classes([AllowAny])
def api_account_profile(request):
    """Endpoint DRF untuk cek status sesi, profil akun (Consumer/Merchant/Admin), dan pembaruan profil."""
    if request.method in ("POST", "PUT", "PATCH"):
        if not request.user.is_authenticated:
            return Response(
                {
                    "success": False,
                    "message": "Authentication is required. Please sign in again.",
                },
                status=status.HTTP_401_UNAUTHORIZED,
            )
        return _perform_profile_update(request)

    if request.user.is_authenticated:
        role = get_user_role(request.user)
        profile = _sync_account_profile(request.user)
        profile_data = ConsumerProfileSerializer(
            profile,
            context={"request": request},
        ).data
        return Response(
            {
                "status": True,
                "is_authenticated": True,
                "role": role,
                "username": request.user.username,
                "phone_number": profile.phone_number,
                "profile_photo_url": profile_data.get("profile_photo_url", ""),
                "total_orders_completed": profile.total_orders_completed,
                "profile": profile_data,
                "user": UserSerializer(request.user, context={"request": request}).data,
            },
            status=status.HTTP_200_OK,
        )
    return Response(
        {
            "status": False,
            "is_authenticated": False,
            "role": "guest",
            "message": "User is not logged in.",
        },
        status=status.HTTP_200_OK,
    )


# ================= WEB & HYBRID AUTH VIEWS =================

@csrf_exempt
def register(request):
    if request.method == "POST":
        if _is_api_request(request) or "csrfmiddlewaretoken" not in request.POST:
            return api_register(request)

        form = UserCreationForm(request.POST or None)
        if form.is_valid():
            user = form.save()
            UserProfile.objects.get_or_create(user=user, defaults={"role": UserProfile.Role.CONSUMER})
            ConsumerProfile.objects.get_or_create(user=user)
            messages.success(request, "Account created successfully. Please sign in.")
            return redirect("main:login")
    else:
        form = UserCreationForm()

    return render(request, "register.html", {"form": form})


@csrf_exempt
@never_cache
def login_user(request):
    if request.method == "POST":
        if _is_api_request(request) or "csrfmiddlewaretoken" not in request.POST:
            return api_login(request)

        form = AuthenticationForm(request, data=request.POST or None)
        if form.is_valid():
            user = form.get_user()
            login(request, user)
            destination = "main:product_view" if _is_merchant(user) else "main:show_main"
            response = redirect(destination)
            response.set_cookie(
                "last_login",
                timezone.localtime().strftime("%Y-%m-%d %H:%M:%S"),
            )
            return response
    else:
        form = AuthenticationForm(request)

    return render(request, "login.html", {"form": form})


@never_cache
@api_view(["GET"])
@authentication_classes([TokenAuthentication, CsrfExemptSessionAuthentication])
@permission_classes([IsAuthenticated, IsConsumerOrMerchantProfileUser])
def consumer_profile_api(request):
    profile = _sync_account_profile(request.user)
    return Response({
        "profile": ConsumerProfileSerializer(profile, context={"request": request}).data
    })


@login_required(login_url="main:login")
@never_cache
def _profile_page(request):
    user_profile = UserProfile.objects.filter(user=request.user).first()
    if user_profile and user_profile.role == UserProfile.Role.CONSUMER:
        return consumer_dashboard_view(request)
    return render(request, "profile.html")


def profile(request):
    if _is_api_request(request):
        return consumer_profile_api(request)
    return _profile_page(request)


@csrf_exempt
def account_profile_view(request):
    if _is_api_request(request):
        return api_account_profile(request)

    if not request.user.is_authenticated:
        return redirect("main:login")

    return render(request, "profile.html")


@csrf_exempt
@never_cache
def logout_user(request):
    if _is_api_request(request):
        return api_logout(request)

    if request.method == "POST":
        logout(request)
        response = redirect("main:show_main")
        response.delete_cookie("last_login")
        return response

    return render(request, "logout.html")

def _is_admin(user):
    return user.is_authenticated and (user.is_staff or user.is_superuser)


def _is_merchant(user):
    return user.is_authenticated and not _is_admin(user) and is_merchant(user)


def _is_consumer(user):
    if not user.is_authenticated or _is_admin(user) or _is_merchant(user):
        return False
    profile, _ = UserProfile.objects.get_or_create(user=user)
    return profile.role == UserProfile.Role.CONSUMER


consumer_required = user_passes_test(_is_consumer, login_url="main:login")
merchant_required = user_passes_test(_is_merchant, login_url="main:login")
merchant_or_admin_required = user_passes_test(
    lambda user: _is_merchant(user) or _is_admin(user),
    login_url="main:login",
)


def _screen(title, role):
    return {"title": title, "role": role}


def _rupiah(value):
    return f"Rp{Decimal(value):,.0f}".replace(",", ".")


def _restore_stock(order):
    MerchantProduct.objects.filter(pk=order.product_id).update(
        product_stock=F("product_stock") + order.quantity,
        product_status=MerchantProduct.Status.AVAILABLE,
    )


def _expire_locked_order(order):
    if order.is_payment_expired or order.is_pickup_expired:
        previous_status = order.payment_status
        order.payment_status = OrderSystem.PaymentStatus.EXPIRED
        order.save(update_fields=("payment_status",))
        if previous_status == OrderSystem.PaymentStatus.PENDING:
            _restore_stock(order)
        return True
    return False


def _get_consumer_order(user, pk):
    queryset = OrderSystem.objects.select_related("product", "product__merchant")
    if _is_admin(user):
        return get_object_or_404(queryset, pk=pk)
    return get_object_or_404(queryset, pk=pk, consumer=user)


def _payment_orders(order):
    """One row per product; a shared QR prefix groups a cart without a new model."""
    orders = OrderSystem.objects.select_for_update(of=("self",)).select_related(
        "product", "product__merchant", "consumer"
    ).filter(consumer=order.consumer)
    prefix, _, line = order.payment_qr_id.rpartition("-")
    if prefix.startswith("SBPAY-") and len(prefix) == 18 and line.isdigit():
        orders = orders.filter(payment_qr_id__startswith=prefix + "-")
    else:
        orders = orders.filter(pk=order.pk)
    orders = list(orders.order_by("pk"))
    payment_expired = any(
        item.is_payment_expired
        or item.payment_status == OrderSystem.PaymentStatus.EXPIRED
        for item in orders
    )
    for item in orders:
        if payment_expired and item.payment_status == OrderSystem.PaymentStatus.PENDING:
            item.payment_status = OrderSystem.PaymentStatus.EXPIRED
            item.save(update_fields=("payment_status",))
            _restore_stock(item)
        else:
            _expire_locked_order(item)
    return orders


def _payment_data(orders):
    return {
        "consumer": orders[0].consumer_id,
        "items": [[item.payment_qr_id, str(item.total_price)] for item in orders],
    }


def _checkout_reference(payment_qr_id):
    prefix, separator, line = payment_qr_id.rpartition("-")
    if separator and prefix.startswith("SBPAY-") and len(prefix) == 18 and line.isdigit():
        return prefix
    return payment_qr_id


def _store_claim_key(order):
    return _checkout_reference(order.payment_qr_id), order.product.merchant_id


def _store_claim_orders(order, lock=False):
    """Orders for one merchant in the checkout that issued this claim code."""
    orders = OrderSystem.objects.select_related("consumer", "product").filter(
        consumer_id=order.consumer_id,
        product__merchant_id=order.product.merchant_id,
    )
    reference = _checkout_reference(order.payment_qr_id)
    if reference != order.payment_qr_id:
        orders = orders.filter(payment_qr_id__startswith=reference + "-")
    else:
        orders = orders.filter(pk=order.pk)
    if lock:
        orders = orders.select_for_update(of=("self",))
    return list(orders.order_by("pk"))


def _claim_qr_image(code):
    image = BytesIO()
    try:
        if PyPNGImage is not None:
            qrcode.make(code, image_factory=PyPNGImage).save(image)
        else:
            raise ImportError
    except (ImportError, Exception):
        img = qrcode.make(code)
        img.save(image, format="PNG")
    return "data:image/png;base64," + base64.b64encode(image.getvalue()).decode()


def _payment_context(orders):
    statuses = {item.payment_status for item in orders}
    if OrderSystem.PaymentStatus.EXPIRED in statuses:
        status = OrderSystem.PaymentStatus.EXPIRED
    elif statuses == {OrderSystem.PaymentStatus.COMPLETED}:
        status = OrderSystem.PaymentStatus.COMPLETED
    elif statuses <= {OrderSystem.PaymentStatus.PAID, OrderSystem.PaymentStatus.COMPLETED}:
        status = OrderSystem.PaymentStatus.PAID
    else:
        status = OrderSystem.PaymentStatus.PENDING
    return {
        "order": orders[0],
        "payment_orders": orders,
        "payment_total": sum((item.total_price for item in orders), Decimal("0")),
        "payment_deadline": min(item.payment_deadline for item in orders),
        "payment_status": status,
        "payment_status_label": status.label,
    }


def _payment_png(token):
    """Create the downloadable QR with its signed payload in a PNG text chunk."""
    image = BytesIO()
    try:
        if PyPNGImage is not None:
            qrcode.make(PAYMENT_QR_PREFIX + token, image_factory=PyPNGImage).save(image)
        else:
            raise ImportError
    except (ImportError, Exception):
        img = qrcode.make(PAYMENT_QR_PREFIX + token)
        img.save(image, format="PNG")
    png_data = image.getvalue()
    chunk_type = b"tEXt"
    chunk_data = PAYMENT_PNG_MARKER + token.encode("ascii")
    checksum = zlib.crc32(chunk_type + chunk_data).to_bytes(4, "big")
    chunk = (
        len(chunk_data).to_bytes(4, "big")
        + chunk_type
        + chunk_data
        + checksum
    )
    return png_data[:-12] + chunk + png_data[-12:]


def _read_payment_qr(upload):
    """Accept only the original PNG generated for a signed SisaBayarQR."""
    if upload.size > 5 * 1024 * 1024:
        raise ValidationError("Maximum image size is 5 MB.")
    try:
        upload.seek(0)
        data = upload.read()
        if not data.startswith(PAYMENT_PNG_SIGNATURE):
            raise ValidationError("Please upload the SisaBayarQR PNG file downloaded from the app.")

        token = None
        offset = len(PAYMENT_PNG_SIGNATURE)
        while offset + 12 <= len(data):
            length = int.from_bytes(data[offset:offset + 4], "big")
            end = offset + 12 + length
            if end > len(data):
                break
            chunk_type = data[offset + 4:offset + 8]
            chunk_data = data[offset + 8:offset + 8 + length]
            if chunk_type == b"tEXt" and chunk_data.startswith(PAYMENT_PNG_MARKER):
                if token is not None or len(chunk_data) > 4096:
                    break
                token = chunk_data[len(PAYMENT_PNG_MARKER):].decode("ascii")
            if chunk_type == b"IEND":
                if end != len(data):
                    break
                break
            offset = end

        if not token:
            raise ValidationError("This PNG is not a SisaBayarQR downloaded from the app.")
        signing.loads(token, salt=PAYMENT_QR_SALT)
        if not hmac.compare_digest(data, _payment_png(token)):
            raise ValidationError("The QR image has been modified. Please upload the original downloaded PNG.")
        return token
    except (UnicodeDecodeError, signing.BadSignature, ValueError) as error:
        raise ValidationError("Invalid SisaBayarQR signature.") from error
    finally:
        upload.seek(0)


@consumer_required
@never_cache
@require_http_methods(["GET", "POST"])
def checkout_view(request, product_id=None):
    cart = request.session.get("order_cart", {})
    if product_id is not None:
        product = get_object_or_404(MerchantProduct, pk=product_id)
        if (
            product.product_status != MerchantProduct.Status.AVAILABLE
            or product.product_stock < 1
            or product.end_pickup <= timezone.now() + timedelta(minutes=15)
        ):
            messages.error(request, "Produk habis atau waktu pickup sudah tidak tersedia.")
            return redirect("main:checkout")
        # The existing catalog links here; reloading must not increase quantity.
        cart.setdefault(str(product.pk), 1)
        request.session["order_cart"] = cart
        if request.method == "GET":
            return redirect("main:checkout")

    if request.method == "POST":
        remove_id = request.POST.get("remove_product")
        if remove_id:
            cart.pop(remove_id, None)
            request.session["order_cart"] = cart
            return redirect("main:checkout")
        try:
            quantities = {
                key: int(request.POST.get(
                    f"quantity_{key}",
                    request.POST.get("quantity", value) if product_id == key else value,
                ))
                for key, value in cart.items()
            }
            if not quantities or any(qty < 1 or qty > 10 for qty in quantities.values()):
                raise ValueError
        except (ValueError, TypeError):
            messages.error(request, "Pilih produk dan isi jumlah 1 sampai 10 per produk.")
            return redirect("main:checkout")
        request.session["order_cart"] = quantities
        if request.POST.get("action") == "update":
            messages.success(request, "Keranjang diperbarui.")
            return redirect("main:checkout")

        with transaction.atomic():
            products = list(MerchantProduct.objects.select_for_update().filter(
                pk__in=quantities
            ).order_by("pk"))
            if len(products) != len(quantities) or any(
                product.product_status != MerchantProduct.Status.AVAILABLE
                or product.product_stock < quantities[product.pk]
                or product.end_pickup <= timezone.now() + timedelta(minutes=15)
                for product in products
            ):
                messages.error(request, "Stok atau jadwal pickup berubah. Periksa kembali keranjang.")
                return redirect("main:checkout")

            payment_id = generate_payment_qr_id()
            orders = []
            for index, product in enumerate(products, 1):
                quantity = quantities[product.pk]
                orders.append(OrderSystem.objects.create(
                    consumer=request.user, product=product, quantity=quantity,
                    unit_price=product.discount_price,
                    total_price=product.discount_price * quantity,
                    payment_qr_id=f"{payment_id}-{index:03d}",
                    pickup_deadline=product.end_pickup,
                ))
                product.product_stock -= quantity
                if product.product_stock == 0:
                    product.product_status = MerchantProduct.Status.SOLD_OUT
                product.save(update_fields=("product_stock", "product_status"))

        request.session["order_cart"] = {}
        return redirect("main:payment_detail", pk=orders[0].pk)

    items = []
    for product in MerchantProduct.objects.filter(pk__in=cart).select_related("merchant"):
        quantity = cart[product.pk]
        items.append({
            "product": product, "quantity": quantity,
            "total": product.discount_price * quantity,
            "original": product.real_price * quantity,
            "available": (
                product.product_status == MerchantProduct.Status.AVAILABLE
                and product.product_stock >= quantity
                and product.end_pickup > timezone.now() + timedelta(minutes=15)
            ),
        })
    request.session["order_cart"] = {item["product"].pk: item["quantity"] for item in items}
    total = sum((item["total"] for item in items), Decimal("0"))
    original = sum((item["original"] for item in items), Decimal("0"))
    return render(request, "checkout_payment.html", {
        "screen": "checkout", "screen_config": _screen("Keranjang", "consumer"),
        "cart_items": items, "cart_total": total, "cart_original": original,
        "cart_savings": original - total,
        "can_checkout": bool(items) and all(item["available"] for item in items),
    })


@consumer_required
@never_cache
@require_GET
def payment_view(request, pk=None):
    if pk is None:
        latest = request.user.consumer_orders.filter(
            payment_status=OrderSystem.PaymentStatus.PENDING,
        ).first()
        if latest is None:
            messages.info(request, "Belum ada pembayaran yang menunggu.")
            return redirect("main:checkout")
        return redirect("main:payment_detail", pk=latest.pk)

    with transaction.atomic():
        orders = _payment_orders(_get_consumer_order(request.user, pk))
    token = signing.dumps(_payment_data(orders), salt=PAYMENT_QR_SALT, compress=True)
    context = _payment_context(orders)
    context.update({
        "screen": "payment", "screen_config": _screen("Pembayaran", "consumer"),
        "payment_qr_image": "data:image/png;base64," + base64.b64encode(_payment_png(token)).decode(),
        "status_url": reverse("main:payment_status", args=(pk,)),
        "order_list_url": f"{reverse('main:order_list')}?highlight={pk}",
    })
    return render(request, "checkout_payment.html", context)


@login_required(login_url="main:login")
@never_cache
@require_GET
def payment_status_view(request, pk):
    with transaction.atomic():
        context = _payment_context(_payment_orders(_get_consumer_order(request.user, pk)))
    return JsonResponse({
        "status": context["payment_status"],
        "status_label": context["payment_status_label"],
        "redirect_url": (
            f"{reverse('main:order_list')}?highlight={pk}"
            if context["payment_status"] in (OrderSystem.PaymentStatus.PAID, OrderSystem.PaymentStatus.COMPLETED) else None
        ),
    })


@login_required(login_url="main:login")
@never_cache
@require_http_methods(["GET", "POST"])
def simulator_bayar_view(request):
    if not _is_admin(request.user):
        raise PermissionDenied("Simulator pembayaran khusus admin.")

    context = {
        "screen": "simulator", "screen_config": _screen("Simulator Pembayaran", "admin"),
    }
    if request.method == "POST":
        action = request.POST.get("action")
        try:
            if action == "scan":
                request.session.pop("verified_payment", None)
                upload = request.FILES.get("payment_proof")
                if upload is None:
                    raise ValidationError("Pilih gambar SisaBayarQR terlebih dahulu.")
                token = _read_payment_qr(upload)
            elif action == "confirm":
                token = request.POST.get("payment_token")
                if not token or token != request.session.get("verified_payment"):
                    raise ValidationError("Unggah dan verifikasi SisaBayarQR sebelum konfirmasi.")
            else:
                raise ValidationError("Aksi pembayaran tidak valid.")

            payload = signing.loads(token, salt=PAYMENT_QR_SALT)
            with transaction.atomic():
                first = OrderSystem.objects.filter(
                    payment_qr_id=payload["items"][0][0], consumer_id=payload["consumer"]
                ).first()
                if first is None:
                    raise ValidationError("The order in this QR code was not found.")
                orders = _payment_orders(first)
                if payload != _payment_data(orders):
                    raise ValidationError("QR tidak cocok dengan rincian atau total pembayaran.")
                if any(item.payment_status != OrderSystem.PaymentStatus.PENDING for item in orders):
                    request.session.pop("verified_payment", None)
                    messages.error(request, "Payment has already been processed or the payment window has expired.")
                    return redirect("main:simulator_bayar")
                if action == "scan":
                    orders[0].payment_proof.save(upload.name, upload, save=True)
                else:
                    proof = orders[0].payment_proof
                    if not proof:
                        raise ValidationError("SisaBayarQR belum diunggah.")
                    with proof.open("rb") as saved_image:
                        if _read_payment_qr(saved_image) != token:
                            raise ValidationError("Gambar pembayaran berubah. Unggah ulang SisaBayarQR.")
                    claimed_merchants = set()
                    for item in orders:
                        merchant_id = item.product.merchant_id
                        item.mark_paid(create_claim_qr=merchant_id not in claimed_merchants)
                        claimed_merchants.add(merchant_id)

            if action == "confirm":
                request.session.pop("verified_payment", None)
                messages.success(request, "Payment successful. Your claim QR is available in My Orders.")
                return redirect("main:simulator_bayar")
            request.session["verified_payment"] = token
            context.update(_payment_context(orders))
            context["payment_token"] = token
            messages.success(request, "SisaBayarQR valid. Periksa rincian sebelum konfirmasi.")
        except (ValidationError, signing.BadSignature, KeyError, IndexError, TypeError, OSError) as error:
            request.session.pop("verified_payment", None)
            message = "; ".join(error.messages) if isinstance(error, ValidationError) else "Invalid SisaBayarQR. Please upload it again."
            messages.error(request, message)
    return render(request, "simulator_bayar.html", context)


@consumer_required
@never_cache
@require_GET
def order_list_view(request):
    orders = list(
        request.user.consumer_orders.select_related("product", "product__merchant")
    )
    for current in orders:
        if current.is_payment_expired or current.is_pickup_expired:
            with transaction.atomic():
                locked = OrderSystem.objects.select_for_update().get(pk=current.pk)
                _expire_locked_order(locked)

    orders = list(request.user.consumer_orders.select_related("product", "product__merchant"))
    claim_codes = {}
    for item in sorted(orders, key=lambda current: current.pk):
        if item.claim_qr_code:
            claim_codes.setdefault(_store_claim_key(item), item.claim_qr_code)

    active_orders = [
        item for item in orders
        if item.payment_status in (OrderSystem.PaymentStatus.PENDING, OrderSystem.PaymentStatus.PAID)
    ]
    history_orders = [
        item for item in orders
        if item.payment_status in (OrderSystem.PaymentStatus.COMPLETED, OrderSystem.PaymentStatus.EXPIRED)
    ]
    paid_by_store = {}
    for item in active_orders:
        if item.payment_status == OrderSystem.PaymentStatus.PAID:
            paid_by_store.setdefault(_store_claim_key(item), []).append(item)
    for group_key, items in paid_by_store.items():
        code = claim_codes.get(group_key)
        for item in items:
            item.store_claim_code = code
            item.show_store_claim = item is items[0] and bool(code)
        if code:
            items[0].store_claim_items = items
            items[0].store_claim_image = _claim_qr_image(code)
    context = {
        "screen": "orders",
        "screen_config": _screen("Pesanan Saya", "consumer"),
        "active_orders": active_orders,
        "history_orders": history_orders,
        "highlight": request.GET.get("highlight"),
    }
    return render(request, "order_list.html", context)


@merchant_required
@never_cache
@require_GET
def merchant_order_list_view(request):
    orders = OrderSystem.objects.filter(product__merchant=request.user).select_related(
        "consumer", "product"
    )
    for current in list(
        orders.filter(payment_status=OrderSystem.PaymentStatus.PAID)
    ):
        if current.is_pickup_expired:
            with transaction.atomic():
                locked = OrderSystem.objects.select_for_update().get(pk=current.pk)
                _expire_locked_order(locked)

    merchant_tab = "history" if request.GET.get("tab") == "history" else "incoming"
    status = OrderSystem.PaymentStatus.COMPLETED if merchant_tab == "history" else OrderSystem.PaymentStatus.PAID
    displayed_orders = orders.filter(payment_status=status)
    selected = None
    selected_id = request.GET.get("selected")
    if selected_id:
        selected = displayed_orders.filter(pk=selected_id).first()
    if selected is None:
        selected = displayed_orders.first()
    if selected and selected.payment_status == OrderSystem.PaymentStatus.PAID:
        code = next(
            (item.claim_qr_code for item in _store_claim_orders(selected) if item.claim_qr_code),
            None,
        )
        selected.store_claim_code = code
        if code:
            selected.store_claim_image = _claim_qr_image(code)

    wallet, _ = MerchantWallet.objects.get_or_create(merchant=request.user)
    context = {
        "screen": "merchant",
        "screen_config": _screen("Pesanan Masuk", "merchant"),
        "merchant_tab": merchant_tab,
        "displayed_orders": displayed_orders,
        "incoming_orders": orders.filter(
            payment_status=OrderSystem.PaymentStatus.PAID
        ),
        "history_orders": orders.filter(
            payment_status=OrderSystem.PaymentStatus.COMPLETED
        ),
        "selected_order": selected,
        "wallet": wallet,
    }
    return render(request, "merchant_orders.html", context)


@merchant_required
@never_cache
@require_http_methods(["GET", "POST"])
def validate_claim_view(request):
    order = None
    claim_orders = []
    code = request.GET.get("code", "").strip().upper()
    action = request.POST.get("action") if request.method == "POST" else None
    if request.method == "POST":
        code = request.POST.get("claim_qr_code", "").strip().upper()

    if code:
        order = (
            OrderSystem.objects.select_related("consumer", "product")
            .filter(
                claim_qr_code=code,
                product__merchant=request.user,
            )
            .first()
        )
        if order is None:
            if _is_api_request(request):
                return JsonResponse({"success": False, "error": "Claim code not found for this merchant."})
            messages.error(request, "Claim code not found for this merchant.")
        else:
            with transaction.atomic():
                claim_orders = _store_claim_orders(order, lock=True)
                expired = False
                for item in claim_orders:
                    expired = _expire_locked_order(item) or expired
            order = next(item for item in claim_orders if item.pk == order.pk)
            if expired:
                messages.error(request, "Sebagian produk melewati batas pengambilan.")

    if action == "confirm" and order is not None:
        with transaction.atomic():
            claim_orders = _store_claim_orders(order, lock=True)
            for item in claim_orders:
                _expire_locked_order(item)
            ready_orders = [
                item for item in claim_orders
                if item.payment_status == OrderSystem.PaymentStatus.PAID
            ]
            if not ready_orders:
                messages.error(request, "Kode ini sudah digunakan atau belum dibayar.")
                return redirect("main:validate_claim")

            total = sum((item.total_price for item in ready_orders), Decimal("0"))
            for item in ready_orders:
                item.payment_status = OrderSystem.PaymentStatus.COMPLETED
                item.save(update_fields=("payment_status",))
            wallet, _ = MerchantWallet.objects.select_for_update().get_or_create(
                merchant=request.user
            )
            wallet.balance = F("balance") + total
            wallet.save(update_fields=("balance", "updated_at"))

        messages.success(
            request,
            "QR valid. Pesanan selesai dan saldo merchant diperbarui.",
        )
        return redirect(
            f"{reverse('main:merchant_orders')}?tab=history&selected={ready_orders[0].pk}"
        )

    ready_orders = [
        item for item in claim_orders
        if item.payment_status == OrderSystem.PaymentStatus.PAID
    ]
    context = {
        "screen": "validate",
        "screen_config": _screen("Validasi QR Klaim", "merchant"),
        "order": order,
        "claim_orders": claim_orders,
        "claim_ready": bool(ready_orders),
        "claim_total": sum((item.total_price for item in ready_orders), Decimal("0")),
        "claim_code": code,
    }
    return render(request, "validate_claim.html", context)


@merchant_or_admin_required
@require_POST
def withdraw_funds_view(request):
    merchant = request.user
    if _is_admin(request.user):
        merchant_id = request.POST.get("merchant_id")
        if not merchant_id:
            raise Http404("Merchant tidak dipilih.")
        merchant = get_object_or_404(User, pk=merchant_id)

    with transaction.atomic():
        wallet, _ = MerchantWallet.objects.select_for_update().get_or_create(
            merchant=merchant
        )
        amount = wallet.balance
        if amount <= 0:
            messages.info(request, "Tidak ada saldo yang dapat dicairkan.")
        else:
            wallet.balance = Decimal("0")
            wallet.save(update_fields=("balance", "updated_at"))
            messages.success(
                request,
                f"Withdrawal of {_rupiah(amount)} processed successfully.",
            )

    if _is_merchant(request.user):
        return redirect("main:merchant_orders")
    return redirect("main:show_main")
@login_required(login_url="main:login")
@never_cache
@product_merchant_required
def product_view(request):
    products = MerchantProduct.objects.filter(merchant=request.user)
    return render(request, "merchant_dashboard.html", {"products": products})


@login_required(login_url="main:login")
@never_cache
@product_merchant_required
def product_create(request):
    form = MerchantProductForm(request.POST or None, request.FILES or None)
    if request.method == "POST" and form.is_valid():
        product = form.save(commit=False)
        product.merchant = request.user
        product.save()
        messages.success(request, "Product uploaded successfully.")
        return redirect("main:product_view")
    return render(request, "product_form.html", {"form": form, "page_title": "Tambah Produk"})


@login_required(login_url="main:login")
@never_cache
@product_merchant_required
def product_update(request, product_id):
    product = get_object_or_404(MerchantProduct, product_id=product_id, merchant=request.user)
    form = MerchantProductForm(request.POST or None, request.FILES or None, instance=product)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Product updated successfully.")
        return redirect("main:product_view")
    return render(request, "product_form.html", {"form": form, "page_title": "Edit Produk", "product": product})


@login_required(login_url="main:login")
@never_cache
@product_merchant_required
def product_delete(request, product_id):
    product = get_object_or_404(MerchantProduct, product_id=product_id, merchant=request.user)
    try:
        product.delete()
        messages.success(request, "Product deleted successfully.")
    except ProtectedError:
            product.product_status = MerchantProduct.Status.INACTIVE
            product.save(update_fields=["product_status"])
            messages.info(request, "Produk sudah punya pesanan, jadi dinonaktifkan (tidak dihapus).")
    return redirect("main:product_view")


# ================= DRF API FOR MERCHANT PRODUCTS =================


def _require_merchant_api(request):
    """Memastikan pemanggil API terautentikasi dan memiliki role Merchant."""
    user = request.user
    if not user or not user.is_authenticated:
        return None, Response(
            {
                "status": False,
                "message": "Authentication is required. Please sign in again.",
            },
            status=status.HTTP_401_UNAUTHORIZED,
        )
    if not is_merchant(user):
        return None, Response(
            {
                "status": False,
                "message": "Access denied. Merchant account required.",
            },
            status=status.HTTP_403_FORBIDDEN,
        )
    return user, None


def _get_owned_merchant_product(request, product_id):
    """Memastikan produk ada dan dimiliki oleh merchant yang sedang login."""
    user, error_response = _require_merchant_api(request)
    if error_response is not None:
        return None, error_response

    product = get_object_or_404(MerchantProduct, product_id=product_id)
    if product.merchant_id != user.id:
        return None, Response(
            {
                "status": False,
                "message": "You do not have access to this product.",
            },
            status=status.HTTP_403_FORBIDDEN,
        )
    return product, None


def _extract_request_data(request):
    """Mengambil payload request dari DRF request.data, body JSON, atau POST form."""
    data = request.data if hasattr(request, "data") else {}
    if not data and request.body:
        try:
            data = json.loads(request.body)
        except Exception:
            data = {}
    if not data and request.POST:
        data = request.POST
    return data


@csrf_exempt
@api_view(["GET"])
@authentication_classes([TokenAuthentication, CsrfExemptSessionAuthentication])
@permission_classes([AllowAny])
def api_merchant_product_list(request):
    """
    Endpoint DRF untuk mengambil daftar produk milik merchant yang login (JSON).
    Mendukung filter:
    - ?status=available|sold_out|inactive
    - ?q=keyword
    """
    user, error_response = _require_merchant_api(request)
    if error_response is not None:
        return error_response

    products = MerchantProduct.objects.filter(merchant=user)

    status_filter = request.query_params.get("status")
    if status_filter and status_filter.lower() != "all":
        products = products.filter(product_status=status_filter.lower())

    keyword = request.query_params.get("q", "").strip()
    if keyword:
        products = products.filter(product_name__icontains=keyword)

    serializer = MerchantProductSerializer(products, many=True, context={"request": request})
    return Response(serializer.data, status=status.HTTP_200_OK)


@csrf_exempt
@api_view(["GET"])
@authentication_classes([TokenAuthentication, CsrfExemptSessionAuthentication])
@permission_classes([AllowAny])
def api_merchant_product_detail(request, product_id):
    """Endpoint DRF untuk mendapatkan rincian produk tunggal milik merchant."""
    product, error_response = _get_owned_merchant_product(request, product_id)
    if error_response is not None:
        return error_response
    serializer = MerchantProductSerializer(product, context={"request": request})
    return Response(serializer.data, status=status.HTTP_200_OK)


@csrf_exempt
@api_view(["POST"])
@authentication_classes([TokenAuthentication, CsrfExemptSessionAuthentication])
@permission_classes([AllowAny])
def api_merchant_product_create(request):
    """
    Endpoint DRF untuk menambahkan produk makanan surplus baru dari aplikasi mobile.
    Menerima body berupa JSON atau multipart form data.
    """
    user, error_response = _require_merchant_api(request)
    if error_response is not None:
        return error_response

    data = _extract_request_data(request)

    name = str(data.get("product_name", "")).strip()
    if not name:
        return Response(
            {"status": False, "message": "Product name is required."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        real_price = Decimal(str(data.get("real_price", "0")))
        if real_price <= 0:
            return Response(
                {"status": False, "message": "Original price must be greater than 0."},
                status=status.HTTP_400_BAD_REQUEST,
            )
    except Exception:
        return Response(
            {"status": False, "message": "Invalid original price format."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        discount_rate = Decimal(str(data.get("discount_rate", "0")))
        if discount_rate < 0 or discount_rate > 100:
            return Response(
                {"status": False, "message": "Discount must be between 0% and 100%."},
                status=status.HTTP_400_BAD_REQUEST,
            )
    except Exception:
        discount_rate = Decimal("0")

    try:
        stock = int(data.get("product_stock", 0))
        if stock < 0:
            stock = 0
    except Exception:
        stock = 0

    product_status = str(data.get("product_status", MerchantProduct.Status.AVAILABLE)).lower()
    if product_status not in [choice[0] for choice in MerchantProduct.Status.choices]:
        product_status = MerchantProduct.Status.AVAILABLE

    start_pickup = data.get("start_pickup")
    end_pickup = data.get("end_pickup")

    if not start_pickup:
        start_pickup = timezone.now()
    if not end_pickup:
        end_pickup = timezone.now() + timezone.timedelta(hours=3)

    address = str(data.get("address", "")).strip()
    product_photo = request.FILES.get("product_photo")

    try:
        product = MerchantProduct.objects.create(
            merchant=user,
            product_name=name,
            product_stock=stock,
            product_status=product_status,
            real_price=real_price,
            discount_rate=discount_rate,
            start_pickup=start_pickup,
            end_pickup=end_pickup,
            address=address,
            product_photo=product_photo,
        )
        serializer = MerchantProductSerializer(product, context={"request": request})
        return Response(
            {
                "status": True,
                "message": "Product uploaded successfully.",
                "data": serializer.data,
            },
            status=status.HTTP_201_CREATED,
        )
    except Exception as e:
        return Response(
            {"status": False, "message": f"Could not create product: {str(e)}"},
            status=status.HTTP_400_BAD_REQUEST,
        )


@csrf_exempt
@api_view(["POST", "PUT", "PATCH"])
@authentication_classes([TokenAuthentication, CsrfExemptSessionAuthentication])
@permission_classes([AllowAny])
def api_merchant_product_update(request, product_id):
    """
    Endpoint DRF untuk memperbarui rincian produk merchant dari aplikasi mobile.
    """
    product, error_response = _get_owned_merchant_product(request, product_id)
    if error_response is not None:
        return error_response

    data = _extract_request_data(request)

    if "product_name" in data and str(data["product_name"]).strip():
        product.product_name = str(data["product_name"]).strip()

    if "product_stock" in data:
        try:
            val = int(data["product_stock"])
            if val >= 0:
                product.product_stock = val
        except Exception:
            pass

    if "product_status" in data:
        st = str(data["product_status"]).lower()
        if st in [choice[0] for choice in MerchantProduct.Status.choices]:
            product.product_status = st

    if "real_price" in data:
        try:
            rp = Decimal(str(data["real_price"]))
            if rp > 0:
                product.real_price = rp
        except Exception:
            pass

    if "discount_rate" in data:
        try:
            dr = Decimal(str(data["discount_rate"]))
            if 0 <= dr <= 100:
                product.discount_rate = dr
        except Exception:
            pass

    if "start_pickup" in data and data["start_pickup"]:
        product.start_pickup = data["start_pickup"]

    if "end_pickup" in data and data["end_pickup"]:
        product.end_pickup = data["end_pickup"]

    if "address" in data:
        product.address = str(data["address"]).strip()

    if request.FILES.get("product_photo"):
        product.product_photo = request.FILES["product_photo"]

    try:
        product.save()
        serializer = MerchantProductSerializer(product, context={"request": request})
        return Response(
            {
                "status": True,
                "message": "Product updated successfully.",
                "data": serializer.data,
            },
            status=status.HTTP_200_OK,
        )
    except Exception as e:
        return Response(
            {"status": False, "message": f"Could not update product: {str(e)}"},
            status=status.HTTP_400_BAD_REQUEST,
        )


@csrf_exempt
@api_view(["POST", "DELETE"])
@authentication_classes([TokenAuthentication, CsrfExemptSessionAuthentication])
@permission_classes([AllowAny])
def api_merchant_product_delete(request, product_id):
    """
    Endpoint DRF untuk menghapus atau menonaktifkan produk merchant dari aplikasi mobile.
    """
    product, error_response = _get_owned_merchant_product(request, product_id)
    if error_response is not None:
        return error_response
    try:
        product.delete()
        return Response(
            {"status": True, "message": "Product deleted successfully."},
            status=status.HTTP_200_OK,
        )
    except ProtectedError:
        product.product_status = MerchantProduct.Status.INACTIVE
        product.save(update_fields=["product_status"])
        return Response(
            {
                "status": True,
                "message": "This product has existing order history, so its status has been set to inactive.",
            },
            status=status.HTTP_200_OK,
        )



#Fitur Merchant Location Integrator

def merchant_location(request):
    query = request.GET.get('q', '').strip()
    merchants = MerchantLocationIntegrator.objects.all()

    if query:
        merchants = merchants.filter(Q(name_merchant__icontains=query) | Q(address__icontains=query))

    merchants_data = []
    for i in merchants:
        if i.latitude is not None and i.longitude is not None:
            merchants_data.append({
                "id_merchant": str(i.id_merchant),
                "name_merchant": i.name_merchant,
                "address": i.address,
                "latitude": float(i.latitude),
                "longitude": float(i.longitude),
            })
    
    context = {
        'merchants': merchants,
        'nearby': merchants,
        'merchants_data': merchants_data,
        'search_query': query,
    }
    return render(request, 'merchant_loc.html', context)

#BUILDING CONSUMER PROFILE 
def get_consumer_profile(user):
    """Mengambil atau membuat profil statistik akun."""
    profile, _ = ConsumerProfile.objects.get_or_create(user=user)
    return profile


def _sync_account_profile(user):
    """Menyinkronkan jumlah pesanan selesai (dan penghematan untuk consumer) pada profil akun."""
    profile = get_consumer_profile(user)
    if _is_merchant(user):
        completed_count = OrderSystem.objects.filter(
            product__merchant=user,
            payment_status=OrderSystem.PaymentStatus.COMPLETED,
        ).count()
        if profile.total_orders_completed != completed_count:
            profile.total_orders_completed = completed_count
            profile.save(update_fields=("total_orders_completed",))
    elif _is_consumer(user):
        completed_orders = OrderSystem.objects.filter(
            consumer=user,
            payment_status=OrderSystem.PaymentStatus.COMPLETED,
        ).select_related("product")

        total_saved = Decimal("0.00")
        for order in completed_orders:
            total_saved += max(
                order.product.real_price - order.unit_price,
                Decimal("0.00"),
            ) * order.quantity

        profile.total_orders_completed = completed_orders.count()
        profile.total_money_saved = total_saved
        profile.save(update_fields=("total_orders_completed", "total_money_saved"))
    return profile


ALLOWED_PROFILE_PHOTO_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif"}
MAX_PROFILE_PHOTO_BYTES = 5 * 1024 * 1024


@transaction.atomic
def _perform_profile_update(request):
    profile = get_consumer_profile(request.user)
    uploaded_photo = request.FILES.get("profile_photo")
    if uploaded_photo is not None:
        if uploaded_photo.size > MAX_PROFILE_PHOTO_BYTES:
            return Response(
                {
                    "success": False,
                    "message": "Profile photo must be 5 MB or smaller.",
                    "errors": {"profile_photo": ["Profile photo must be 5 MB or smaller."]},
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        from pathlib import Path
        ext = Path(getattr(uploaded_photo, "name", "")).suffix.lower()
        if ext and ext not in ALLOWED_PROFILE_PHOTO_EXTENSIONS:
            return Response(
                {
                    "success": False,
                    "message": "Profile photo must be JPG, PNG, WebP, or HEIC.",
                    "errors": {"profile_photo": ["Profile photo must be JPG, PNG, WebP, or HEIC."]},
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

    payload_data = {
        key: value
        for key, value in request.data.items()
        if key != "profile_photo"
    }
    serializer = ConsumerProfileUpdateSerializer(
        data=payload_data,
        context={"request": request, "has_photo_upload": uploaded_photo is not None},
    )
    if not serializer.is_valid():
        return Response(
            {"success": False, "errors": serializer.errors},
            status=status.HTTP_400_BAD_REQUEST,
        )

    data = serializer.validated_data
    user_fields = []
    if "username" in data:
        request.user.username = data["username"]
        user_fields.append("username")
    if "new_password" in data:
        request.user.set_password(data["new_password"])
        user_fields.append("password")
    if user_fields:
        request.user.save(update_fields=user_fields)
        if "new_password" in data and getattr(request, "session", None) is not None:
            update_session_auth_hash(request, request.user)

    profile_fields = []
    if "phone_number" in data:
        profile.phone_number = data["phone_number"]
        profile_fields.append("phone_number")

    if uploaded_photo is not None:
        if profile.profile_photo:
            profile.profile_photo.delete(save=False)
        profile.profile_photo = uploaded_photo
        profile_fields.append("profile_photo")
    elif data.get("remove_profile_photo"):
        if profile.profile_photo:
            profile.profile_photo.delete(save=False)
        profile.profile_photo = None
        profile_fields.append("profile_photo")

    if profile_fields:
        profile.save(update_fields=profile_fields)

    if "new_password" in data:
        return Response({"success": True, "message": "Password updated successfully."})

    profile = _sync_account_profile(request.user)
    return Response({
        "success": True,
        "message": "Profile updated successfully.",
        "profile": ConsumerProfileSerializer(profile, context={"request": request}).data,
        "user": UserSerializer(request.user, context={"request": request}).data,
    })

#LOGIN CONSUMER PROFILE
@login_required(login_url="main:login")
@never_cache
def consumer_dashboard_view(request): #memastikan pengguna boleh masuk
    # makesure hanya akun consumer yg bisa membuka halaman ini
    user_profile = UserProfile.objects.filter(user=request.user).first()
    if not user_profile or user_profile.role != UserProfile.Role.CONSUMER:
        messages.error(request, "Halaman ini khusus konsumen.")
        return redirect("main:show_main")

    #mengambil pesanan yang selesai
    consumer_profile = get_consumer_profile(request.user)
    completed_orders = OrderSystem.objects.filter(
        consumer=request.user,
        payment_status=OrderSystem.PaymentStatus.COMPLETED,
    )

    # count penghematan dr selisih harga asli n harga diskon
    total_saved = Decimal("0.00")
    for order in completed_orders.select_related("product"):
        original_price = order.product.real_price
        discounted_price = order.unit_price
        total_saved += max(
            original_price - discounted_price, Decimal("0.00")
        ) * order.quantity

    #menyimpan statistik ke profil
    consumer_profile.total_orders_completed = completed_orders.count()
    consumer_profile.total_money_saved = total_saved
    consumer_profile.save(update_fields=[
        "total_orders_completed",
        "total_money_saved",
    ])

    #mengirim data ke template
    context = {
        "consumer_profile": consumer_profile,
        "total_orders_completed": consumer_profile.total_orders_completed,
        "total_money_saved": consumer_profile.total_money_saved,
        "total_co2_prevented": consumer_profile.total_co2_prevented,
    }
    return render(request, "consumer_dashboard_view.html", context)

#EDIT CONSUMER PROFILE
@never_cache
@api_view(["POST"])
@authentication_classes([TokenAuthentication, CsrfExemptSessionAuthentication])
@permission_classes([IsAuthenticated, IsConsumerOrMerchantProfileUser])
def consumer_profile_update_api(request):
    return _perform_profile_update(request)


@login_required(login_url="main:login")
@never_cache
@csrf_protect
def _edit_profile_page(request): #mengedit profil dan mengubah password
    user_profile = UserProfile.objects.filter(user=request.user).first()
    if not user_profile or user_profile.role != UserProfile.Role.CONSUMER:
        messages.error(request, "Halaman ini khusus konsumen.")
        return redirect("main:show_main")
    consumer_profile = get_consumer_profile(request.user)

    if request.method == "POST":
        profile_form = ConsumerProfileForm(
            request.POST, instance=consumer_profile, user=request.user
        )
        password_form = PasswordChangeForm(request.user, request.POST)

        action = request.POST.get("action")
        if action == "profile" and profile_form.is_valid(): #menyimpan perubahan profil
            profile_form.save()
            messages.success(request, "Profile updated successfully.")
            return redirect("main:edit_profile")

        #mengubah password
        if action == "password" and password_form.is_valid():
            user = password_form.save()
            update_session_auth_hash(request, user)
            messages.success(request, "Password changed successfully.")
            return redirect("main:edit_profile")
    else:
        profile_form = ConsumerProfileForm(
            instance=consumer_profile, user=request.user
        )
        password_form = PasswordChangeForm(request.user)

    return render(request, "edit_profile_view.html", {
        "profile_form": profile_form,
        "password_form": password_form,
    })


@csrf_exempt
def edit_profile_view(request):
    if _is_api_request(request):
        return consumer_profile_update_api(request)
    return _edit_profile_page(request)

## Merchant-locations
@require_GET
def get_merchant_locations_json(request):
    query = request.GET.get("q", "").strip()
    merchants_qs = MerchantLocationIntegrator.objects.all()

    if query:
        merchants_qs = merchants_qs.filter(
            Q(name_merchant__icontains=query) | Q(address__icontains=query)
        )

    merchants_data = [
        {
            "id_merchant": str(m.id_merchant),
            "name_merchant": m.name_merchant,
            "address": m.address,
            "latitude": float(m.latitude),
            "longitude": float(m.longitude),
        }
        for m in merchants_qs
        if m.latitude is not None and m.longitude is not None
    ]

    if not merchants_data:
        products_qs = MerchantProduct.objects.select_related("merchant").all()
        if query:
            products_qs = products_qs.filter(
                Q(merchant__first_name__icontains=query)
                | Q(merchant__username__icontains=query)
                | Q(address__icontains=query)
            )

        seen_merchants = set()
        for idx, p in enumerate(products_qs):
            m_name = getattr(p, "merchant_name", None) or p.merchant.first_name or p.merchant.username
            addr = getattr(p, "address", "")
            unique_key = f"{m_name}_{addr}"

            if unique_key not in seen_merchants:
                seen_merchants.add(unique_key)
                merchants_data.append({
                    "id_merchant": f"m-{idx + 1}",
                    "name_merchant": m_name,
                    "address": addr,
                    "latitude": -6.3727 + (idx * 0.002),
                    "longitude": 106.8267 + (idx * 0.002),
                })

    return JsonResponse(merchants_data, safe=False)

@api_view(["GET"])
@permission_classes([AllowAny])
def merchant_location_list(request):
    """Mengembalikan daftar koordinat merchant mitra, mendukung filter ?q=."""
    query = request.query_params.get("q", "").strip()
    locations = MerchantLocationIntegrator.objects.all()

    if query:
        locations = locations.filter(
            Q(name_merchant__icontains=query) | Q(address__icontains=query)
        )

    serializer = MerchantLocationSerializer(locations, many=True)
    return Response(serializer.data)


@api_view(["GET"])
@permission_classes([AllowAny])
def merchant_location_detail(request, id_merchant):
    """Mengembalikan detail koordinat dan alamat satu merchant berdasarkan id_merchant."""
    location = get_object_or_404(MerchantLocationIntegrator, id_merchant=id_merchant)
    serializer = MerchantLocationSerializer(location)
    return Response(serializer.data)

def _available_landing_products():
    """Mengambil produk surplus yang aktif, tersedia, dan belum melewati jam pickup."""
    return (
        MerchantProduct.objects.filter(
            product_status=MerchantProduct.Status.AVAILABLE,
            product_stock__gt=0,
            end_pickup__gt=timezone.now(),
        )
        .select_related("merchant")
    )


def _get_top_daily_deals(limit=None, request=None):
    """Mengambil produk tersedia dengan persentase diskon tertinggi."""
    available_products = _available_landing_products()
    serializer = DailyDealSerializer(
        available_products,
        many=True,
        context={"request": request},
    )
    sorted_deals = sorted(
        serializer.data,
        key=lambda item: item["discount_percentage"],
        reverse=True,
    )
    return sorted_deals[:limit] if limit else sorted_deals


def _detect_user_role(user):
    """Mendeteksi role pengguna untuk pengaturan Bottom Navigation / Drawer Flutter."""
    if not user or not user.is_authenticated:
        return "guest"
    if user.is_superuser or user.is_staff:
        return "admin"
    profile = getattr(user, "profile", None)
    return getattr(profile, "role", "consumer")


@api_view(["GET"])
@permission_classes([AllowAny])
def landing_data(request):
    """Endpoint utama halaman Landing Page & konfigurasi Base Platform."""
    daily_deals = _get_top_daily_deals(limit=6, request=request)
    nearby_qs = MerchantLocationIntegrator.objects.all()[:5]
    nearby_merchants = MerchantLocationSerializer(nearby_qs, many=True).data

    available_products = _available_landing_products()
    total_available_items = available_products.count()
    max_discount = available_products.aggregate(max_disc=Max("discount_rate"))["max_disc"]
    max_discount_percent = int(round(max_discount)) if max_discount is not None else 0

    location_merchants = MerchantLocationIntegrator.objects.count()
    registered_merchants = UserProfile.objects.filter(
        role=UserProfile.Role.MERCHANT,
    ).count()
    total_merchants = max(location_merchants, registered_merchants)

    thirty_days_ago = timezone.now() - timedelta(days=30)
    new_merchants = UserProfile.objects.filter(
        role=UserProfile.Role.MERCHANT,
        user__date_joined__gte=thirty_days_ago,
    ).count()

    return Response({
        "user_role": _detect_user_role(request.user),
        "is_authenticated": bool(request.user and request.user.is_authenticated),
        "daily_deals": daily_deals,
        "nearby_merchants": nearby_merchants,
        "environment_stats": {
            "available_packages": total_available_items,
            "active_merchants": total_merchants,
            "new_merchants": new_merchants,
            "max_discount_percent": max_discount_percent,
            "estimated_co2_saved_kg": round(total_available_items * 2.5, 1),
        },
    })


@api_view(["GET"])
@permission_classes([AllowAny])
def landing_daily_deals(request):
    """Endpoint khusus daftar seluruh Daily Deals berdiskon tertinggi."""
    return Response(_get_top_daily_deals(request=request))

#CONSUMER PROFILE ORDER HISTORY
@never_cache
@api_view(["GET"])
@permission_classes([IsAuthenticated, IsConsumerProfileUser])
def consumer_orders_api(request):
    orders = list(
        OrderSystem.objects.filter(
            consumer=request.user,
        ).select_related("product", "product__merchant")
    )
    for current in orders:
        if current.is_payment_expired or current.is_pickup_expired:
            with transaction.atomic():
                locked = OrderSystem.objects.select_for_update().get(pk=current.pk)
                _expire_locked_order(locked)
    orders = OrderSystem.objects.filter(
        consumer=request.user,
    ).select_related("product", "product__merchant")
    return Response({"orders": ConsumerOrderSerializer(orders, many=True, context={"request": request}).data})


@login_required(login_url="main:login")
@never_cache
def _order_history_page(request):
    return redirect("main:order_list")


def order_history_view(request):
    if _is_api_request(request):
        return consumer_orders_api(request)
    return _order_history_page(request)


# ================= DRF API FOR ORDER SYSTEM =================


def _require_order_role(request, check_fn, role_name):
    user = request.user
    if not user or not user.is_authenticated:
        return None, Response(
            {"status": False, "message": "Authentication is required. Please sign in again."},
            status=status.HTTP_401_UNAUTHORIZED,
        )
    if not check_fn(user):
        return None, Response(
            {"status": False, "message": f"Access denied. {role_name} account required."},
            status=status.HTTP_403_FORBIDDEN,
        )
    return user, None


def _serialize_payment_payload(orders, request):
    context = _payment_context(orders)
    token = signing.dumps(_payment_data(orders), salt=PAYMENT_QR_SALT, compress=True)
    return {
        "order_id": orders[0].pk,
        "order_number": orders[0].order_number,
        "payment_reference": context.get("payment_reference") or _checkout_reference(orders[0].payment_qr_id),
        "payment_status": context["payment_status"],
        "payment_status_label": context["payment_status_label"],
        "total": int(round(context["payment_total"])),
        "payment_deadline": context["payment_deadline"].isoformat() if context["payment_deadline"] else None,
        "payment_qr_image": "data:image/png;base64," + base64.b64encode(_payment_png(token)).decode(),
        "items": [
            {
                "id": item.pk,
                "order_number": item.order_number,
                "product_id": item.product_id,
                "product_name": item.product.product_name,
                "merchant_name": item.product.merchant_name,
                "quantity": item.quantity,
                "unit_price": int(round(item.unit_price)),
                "total_price": int(round(item.total_price)),
            }
            for item in orders
        ],
    }


@csrf_exempt
@api_view(["POST"])
@authentication_classes([TokenAuthentication, CsrfExemptSessionAuthentication])
@permission_classes([AllowAny])
def api_order_checkout(request):
    user, err = _require_order_role(request, _is_consumer, "Consumer")
    if err is not None:
        return err

    data = _extract_request_data(request)
    raw_items = data.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        pid = data.get("product_id")
        qty = data.get("quantity", 1)
        if pid:
            raw_items = [{"product_id": pid, "quantity": qty}]
        else:
            return Response(
                {"status": False, "message": "Select at least one product to checkout."},
                status=status.HTTP_400_BAD_REQUEST,
            )

    quantities = {}
    try:
        for entry in raw_items:
            pid = str(entry.get("product_id", "")).strip()
            qty = int(entry.get("quantity", 0))
            if not pid or qty < 1 or qty > 10:
                raise ValueError
            quantities[pid] = quantities.get(pid, 0) + qty
        if any(q < 1 or q > 10 for q in quantities.values()):
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        return Response(
            {"status": False, "message": "Order quantity must be between 1 and 10 per product."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    with transaction.atomic():
        products = list(
            MerchantProduct.objects.select_for_update()
            .filter(pk__in=quantities)
            .order_by("pk")
        )
        if len(products) != len(quantities) or any(
            p.product_status != MerchantProduct.Status.AVAILABLE
            or p.product_stock < quantities[p.pk]
            or p.end_pickup <= timezone.now() + timedelta(minutes=15)
            for p in products
        ):
            return Response(
                {"status": False, "message": "Stock or pickup schedule has changed. Please review your cart."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        payment_id = generate_payment_qr_id()
        orders = []
        for index, product in enumerate(products, 1):
            quantity = quantities[product.pk]
            orders.append(
                OrderSystem.objects.create(
                    consumer=user,
                    product=product,
                    quantity=quantity,
                    unit_price=product.discount_price,
                    total_price=product.discount_price * quantity,
                    payment_qr_id=f"{payment_id}-{index:03d}",
                    pickup_deadline=product.end_pickup,
                )
            )
            product.product_stock -= quantity
            if product.product_stock == 0:
                product.product_status = MerchantProduct.Status.SOLD_OUT
            product.save(update_fields=("product_stock", "product_status"))

    return Response(
        {"status": True, "message": "Order created.", **_serialize_payment_payload(orders, request)},
        status=status.HTTP_201_CREATED,
    )


@csrf_exempt
@api_view(["GET"])
@authentication_classes([TokenAuthentication, CsrfExemptSessionAuthentication])
@permission_classes([AllowAny])
def api_order_payment(request, pk):
    user, err = _require_order_role(request, _is_consumer, "Consumer")
    if err is not None:
        return err

    with transaction.atomic():
        orders = _payment_orders(_get_consumer_order(user, pk))
    return Response({"status": True, **_serialize_payment_payload(orders, request)})


@csrf_exempt
@api_view(["GET"])
@authentication_classes([TokenAuthentication, CsrfExemptSessionAuthentication])
@permission_classes([AllowAny])
def api_order_payment_status(request, pk):
    user, err = _require_order_role(request, _is_consumer, "Consumer")
    if err is not None:
        return err

    with transaction.atomic():
        context = _payment_context(_payment_orders(_get_consumer_order(user, pk)))
    return Response({
        "status": context["payment_status"],
        "status_label": context["payment_status_label"],
    })


@csrf_exempt
@api_view(["POST"])
@authentication_classes([TokenAuthentication, CsrfExemptSessionAuthentication])
@permission_classes([AllowAny])
def api_simulator_bayar(request):
    user, err = _require_order_role(request, _is_admin, "Admin")
    if err is not None:
        return err

    data = _extract_request_data(request)
    action = str(data.get("action", "scan")).strip().lower()
    upload = request.FILES.get("payment_proof")

    try:
        if action == "scan":
            if upload is not None:
                token = _read_payment_qr(upload)
            else:
                raw_token = str(data.get("payment_token") or data.get("qr_data") or "").strip()
                if raw_token.startswith(PAYMENT_QR_PREFIX):
                    raw_token = raw_token[len(PAYMENT_QR_PREFIX):].strip()
                if not raw_token:
                    raise ValidationError("Please choose a SisaBayarQR image or scan a valid SisaBayarQR code.")
                token = raw_token
        elif action == "confirm":
            token = str(data.get("payment_token") or "").strip()
            if token.startswith(PAYMENT_QR_PREFIX):
                token = token[len(PAYMENT_QR_PREFIX):].strip()
            if not token and upload is not None:
                token = _read_payment_qr(upload)
            if not token:
                raise ValidationError("Please upload and verify SisaBayarQR before confirming.")
        else:
            raise ValidationError("Invalid payment action.")

        payload = signing.loads(token, salt=PAYMENT_QR_SALT)
        with transaction.atomic():
            first = OrderSystem.objects.filter(
                payment_qr_id=payload["items"][0][0],
                consumer_id=payload["consumer"],
            ).first()
            if first is None:
                raise ValidationError("The order in this QR code was not found.")
            orders = _payment_orders(first)
            if payload != _payment_data(orders):
                raise ValidationError("QR does not match the order details or payment total.")
            if any(item.payment_status != OrderSystem.PaymentStatus.PENDING for item in orders):
                return Response(
                    {"status": False, "message": "Payment has already been processed or the payment window has expired."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            if action == "scan":
                if upload is not None:
                    orders[0].payment_proof.save(upload.name, upload, save=True)
            else:
                if upload is not None:
                    orders[0].payment_proof.save(upload.name, upload, save=True)
                claimed_merchants = set()
                for item in orders:
                    merchant_id = item.product.merchant_id
                    item.mark_paid(create_claim_qr=merchant_id not in claimed_merchants)
                    claimed_merchants.add(merchant_id)

        context = _payment_context(orders)
        return Response({
            "status": True,
            "message": (
                "Payment successful. Your claim QR is available in My Orders."
                if action == "confirm"
                else "SisaBayarQR is valid. Review the details before confirming."
            ),
            "payment_token": token,
            "order_number": orders[0].order_number,
            "payment_status": context["payment_status"],
            "payment_status_label": context["payment_status_label"],
            "total": int(round(context["payment_total"])),
            "items": [
                {
                    "product_name": item.product.product_name,
                    "quantity": item.quantity,
                    "total_price": int(round(item.total_price)),
                }
                for item in orders
            ],
        })
    except (ValidationError, signing.BadSignature, KeyError, IndexError, TypeError, OSError) as error:
        message = (
            "; ".join(error.messages)
            if isinstance(error, ValidationError)
            else "Invalid SisaBayarQR. Please upload it again."
        )
        return Response({"status": False, "message": message}, status=status.HTTP_400_BAD_REQUEST)


@csrf_exempt
@api_view(["GET"])
@authentication_classes([TokenAuthentication, CsrfExemptSessionAuthentication])
@permission_classes([AllowAny])
def api_merchant_orders(request):
    user, err = _require_order_role(request, _is_merchant, "Merchant")
    if err is not None:
        return err

    orders = OrderSystem.objects.filter(product__merchant=user).select_related("consumer", "product")
    for current in list(orders.filter(payment_status=OrderSystem.PaymentStatus.PAID)):
        if current.is_pickup_expired:
            with transaction.atomic():
                locked = OrderSystem.objects.select_for_update().get(pk=current.pk)
                _expire_locked_order(locked)

    wallet, _ = MerchantWallet.objects.get_or_create(merchant=user)

    def _serialize_merchant_order(o):
        return {
            "id": o.pk,
            "order_number": o.order_number,
            "buyer_name": o.consumer.get_full_name() or o.consumer.username,
            "product_name": o.product.product_name,
            "quantity": o.quantity,
            "total_price": int(round(o.total_price)),
            "payment_status": o.payment_status,
            "claim_qr_code": o.claim_qr_code,
            "pickup_deadline": o.pickup_deadline.isoformat() if o.pickup_deadline else None,
            "created_at": o.created_at.isoformat() if o.created_at else None,
        }

    incoming = [_serialize_merchant_order(o) for o in orders.filter(payment_status=OrderSystem.PaymentStatus.PAID)]
    history = [_serialize_merchant_order(o) for o in orders.filter(payment_status=OrderSystem.PaymentStatus.COMPLETED)]
    return Response({
        "status": True,
        "balance": int(round(wallet.balance)),
        "incoming_orders": incoming,
        "history_orders": history,
    })


@csrf_exempt
@api_view(["GET", "POST"])
@authentication_classes([TokenAuthentication, CsrfExemptSessionAuthentication])
@permission_classes([AllowAny])
def api_merchant_validate_claim(request):
    user, err = _require_order_role(request, _is_merchant, "Merchant")
    if err is not None:
        return err

    data = _extract_request_data(request) if request.method == "POST" else request.query_params
    code = str(data.get("claim_qr_code") or data.get("code") or "").strip().upper()
    action = str(data.get("action", "")).strip().lower() if request.method == "POST" else "check"

    upload = request.FILES.get("claim_qr_image")
    if not code and upload is not None:
        import re
        raw_bytes = upload.read()
        marker = b"tEXtSisaBijakClaim\x00"
        idx = raw_bytes.find(marker)
        if idx >= 4:
            chunk_len = int.from_bytes(raw_bytes[idx - 4 : idx], "big")
            data_start = idx + 4
            data_end = data_start + chunk_len
            if data_end <= len(raw_bytes):
                chunk_data = raw_bytes[data_start:data_end]
                raw_code = chunk_data[len(b"SisaBijakClaim\x00"):].decode("ascii", errors="ignore").strip().upper()
                if re.fullmatch(r"SBQR-[A-Z0-9-]+", raw_code):
                    code = raw_code
        if not code:
            m = re.search(r"SBQR-[A-Za-z0-9-]+", getattr(upload, "name", ""))
            if m:
                code = m.group(0).upper()

    if not code:
        return Response({"status": False, "message": "Enter a claim code or upload a valid Claim QR image."}, status=status.HTTP_400_BAD_REQUEST)

    order = (
        OrderSystem.objects.select_related("consumer", "product")
        .filter(claim_qr_code=code, product__merchant=user)
        .first()
    )
    if order is None:
        return Response(
            {"status": False, "message": "Claim code not found for this merchant."},
            status=status.HTTP_404_NOT_FOUND,
        )

    with transaction.atomic():
        claim_orders = _store_claim_orders(order, lock=True)
        for item in claim_orders:
            _expire_locked_order(item)
        ready_orders = [i for i in claim_orders if i.payment_status == OrderSystem.PaymentStatus.PAID]

        if action == "confirm":
            if not ready_orders:
                return Response(
                    {"status": False, "message": "This code has already been used or has not been paid."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            total = sum((item.total_price for item in ready_orders), Decimal("0"))
            for item in ready_orders:
                item.payment_status = OrderSystem.PaymentStatus.COMPLETED
                item.save(update_fields=("payment_status",))
            wallet, _ = MerchantWallet.objects.select_for_update().get_or_create(merchant=user)
            wallet.balance = F("balance") + total
            wallet.save(update_fields=("balance", "updated_at"))
            return Response({
                "status": True,
                "message": "QR valid. Order completed and merchant balance updated.",
                "claim_code": code,
            })

    return Response({
        "status": True,
        "claim_code": code,
        "order_number": order.order_number,
        "payment_status": order.payment_status,
        "pickup_deadline": order.pickup_deadline.isoformat() if order.pickup_deadline else None,
        "can_claim": bool(ready_orders),
        "buyer_name": order.consumer.get_full_name() or order.consumer.username,
        "total_price": int(round(sum((i.total_price for i in ready_orders), Decimal("0")))),
        "items": [
            {
                "product_name": i.product.product_name,
                "quantity": i.quantity,
                "total_price": int(round(i.total_price)),
            }
            for i in claim_orders
        ],
    })


@csrf_exempt
@api_view(["POST"])
@authentication_classes([TokenAuthentication, CsrfExemptSessionAuthentication])
@permission_classes([AllowAny])
def api_merchant_withdraw(request):
    user, err = _require_order_role(request, _is_merchant, "Merchant")
    if err is not None:
        return err

    with transaction.atomic():
        wallet, _ = MerchantWallet.objects.select_for_update().get_or_create(merchant=user)
        amount = wallet.balance
        if amount <= 0:
            return Response({"status": False, "message": "No balance available to withdraw."}, status=status.HTTP_400_BAD_REQUEST)
        wallet.balance = Decimal("0")
        wallet.save(update_fields=("balance", "updated_at"))

    return Response({
        "status": True,
        "message": f"Withdrawal of {_rupiah(amount)} processed successfully.",
        "balance": 0,
    })
