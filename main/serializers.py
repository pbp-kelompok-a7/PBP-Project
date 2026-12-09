from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers

from .decorators import is_merchant
from .models import (
    ConsumerProfile,
    MerchantLocationIntegrator,
    MerchantProduct,
    OrderSystem,
    UserProfile,
)


def get_user_role(user):
    """Mengembalikan peran pengguna: admin, merchant, consumer, atau guest."""
    if not user or not user.is_authenticated:
        return "guest"
    if user.is_superuser or user.is_staff:
        return "admin"
    if is_merchant(user):
        return "merchant"
    profile = UserProfile.objects.filter(user=user).first()
    if profile and profile.role:
        return profile.role.lower()
    return "consumer"


def _build_profile_photo_url(profile, request=None):
    if profile is None:
        return ""
    try:
        url = profile.profile_photo_url
        if url and url.startswith("/") and request is not None:
            return request.build_absolute_uri(url)
        return url or ""
    except Exception:
        return ""


class UserSerializer(serializers.ModelSerializer):
    role = serializers.SerializerMethodField()
    profile_photo_url = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            "id",
            "username",
            "email",
            "first_name",
            "last_name",
            "role",
            "profile_photo_url",
            "is_staff",
            "is_superuser",
        ]

    def get_role(self, obj):
        return get_user_role(obj)

    def get_profile_photo_url(self, obj):
        profile = ConsumerProfile.objects.filter(user=obj).first()
        return _build_profile_photo_url(profile, self.context.get("request"))


class RegisterSerializer(serializers.Serializer):
    username = serializers.CharField(max_length=150)
    password = serializers.CharField(write_only=True)
    password_confirm = serializers.CharField(
        write_only=True, required=False, allow_blank=True, default=""
    )
    email = serializers.EmailField(required=False, allow_blank=True, default="")

    def validate_username(self, value):
        if User.objects.filter(username__iexact=value).exists():
            raise serializers.ValidationError("Username is already registered. Please choose another username.")
        return value

    def validate(self, data):
        pwd = data.get("password") or ""
        pwd_confirm = data.get("password_confirm")
        if len(pwd) < 8:
            raise serializers.ValidationError({
                "password": "Password must be at least 8 characters long."
            })
        if pwd_confirm and pwd != pwd_confirm:
            raise serializers.ValidationError({"password_confirm": "Password confirmation does not match."})
        temp_user = User(
            username=data.get("username", ""),
            email=data.get("email", ""),
        )
        try:
            validate_password(pwd, user=temp_user)
        except DjangoValidationError as error:
            raise serializers.ValidationError({
                "password": list(error.messages)
            }) from error
        return data

    def create(self, validated_data):
        username = validated_data["username"]
        password = validated_data["password"]
        email = validated_data.get("email", "")
        user = User.objects.create_user(username=username, password=password, email=email)
        UserProfile.objects.get_or_create(user=user, defaults={"role": UserProfile.Role.CONSUMER})
        ConsumerProfile.objects.get_or_create(user=user)
        return user
    
class MerchantLocationSerializer(serializers.ModelSerializer):
    latitude = serializers.FloatField()
    longitude = serializers.FloatField()

    class Meta:
        model = MerchantLocationIntegrator
        fields = [
            "id_merchant",
            "name_merchant",
            "address",
            "latitude",
            "longitude",
        ]

class DailyDealSerializer(serializers.ModelSerializer):
    id = serializers.CharField(source="product_id", read_only=True)
    merchant_name = serializers.SerializerMethodField()
    original_price = serializers.SerializerMethodField()
    discounted_price = serializers.SerializerMethodField()
    discount_price = serializers.SerializerMethodField()
    discount_percentage = serializers.SerializerMethodField()
    address = serializers.SerializerMethodField()
    photo_url = serializers.SerializerMethodField()

    class Meta:
        model = MerchantProduct
        fields = [
            "id",
            "product_id",
            "product_name",
            "merchant_name",
            "real_price",
            "original_price",
            "discount_price",
            "discounted_price",
            "discount_rate",
            "discount_percentage",
            "product_stock",
            "address",
            "photo_url",
            "start_pickup",
            "end_pickup",
        ]

    def get_merchant_name(self, obj):
        if getattr(obj, "merchant_name", None):
            return obj.merchant_name
        if getattr(obj, "merchant", None):
            return obj.merchant.first_name or obj.merchant.username
        return "Mitra SisaBijak"

    def get_original_price(self, obj):
        try:
            return int(round(obj.real_price))
        except Exception:
            return 0

    def get_discounted_price(self, obj):
        try:
            return int(round(obj.discount_price))
        except Exception:
            return 0

    def get_discount_price(self, obj):
        return self.get_discounted_price(obj)

    def get_discount_percentage(self, obj):
        try:
            return int(round(obj.discount_rate))
        except Exception:
            return 0

    def get_address(self, obj):
        return obj.pickup_address

    def get_photo_url(self, obj):
        try:
            url = obj.photo_url
            request = self.context.get("request")
            if url and url.startswith("/") and request is not None:
                return request.build_absolute_uri(url)
            return url or ""
        except Exception:
            return ""


class LoginSerializer(serializers.Serializer):
    username = serializers.CharField()
    password = serializers.CharField(write_only=True)


class MerchantProductSerializer(serializers.ModelSerializer):
    merchant_name = serializers.SerializerMethodField()
    address = serializers.SerializerMethodField()
    discount_price = serializers.SerializerMethodField()
    photo_url = serializers.SerializerMethodField()

    class Meta:
        model = MerchantProduct
        fields = [
            "product_id",
            "product_name",
            "merchant_name",
            "address",
            "product_stock",
            "product_status",
            "real_price",
            "discount_rate",
            "discount_price",
            "start_pickup",
            "end_pickup",
            "photo_url",
            "created_at",
        ]
        read_only_fields = ["product_id", "created_at"]

    def get_merchant_name(self, obj):
        return obj.merchant_name

    def get_address(self, obj):
        return obj.pickup_address

    def get_discount_price(self, obj):
        try:
            return int(round(obj.discount_price))
        except Exception:
            return 0

    def get_photo_url(self, obj):
        try:
            url = obj.photo_url
            request = self.context.get("request")
            if url and url.startswith("/") and request is not None:
                return request.build_absolute_uri(url)
            return url or ""
        except Exception:
            return ""


class ConsumerProfileSerializer(serializers.ModelSerializer):
    username = serializers.CharField(source="user.username", read_only=True)
    email = serializers.EmailField(source="user.email", read_only=True)
    profile_photo_url = serializers.SerializerMethodField()

    class Meta:
        model = ConsumerProfile
        fields = (
            "username",
            "email",
            "phone_number",
            "profile_photo_url",
            "total_orders_completed",
            "total_money_saved",
            "total_co2_prevented",
        )

    def get_profile_photo_url(self, obj):
        return _build_profile_photo_url(obj, self.context.get("request"))


class ConsumerProfileUpdateSerializer(serializers.Serializer):
    username = serializers.CharField(max_length=150, required=False)
    phone_number = serializers.CharField(
        max_length=20,
        required=False,
        allow_blank=True,
    )
    remove_profile_photo = serializers.BooleanField(required=False, default=False)
    old_password = serializers.CharField(
        required=False,
        write_only=True,
        trim_whitespace=False,
    )
    new_password = serializers.CharField(
        required=False,
        write_only=True,
        trim_whitespace=False,
    )
    confirm_password = serializers.CharField(
        required=False,
        write_only=True,
        trim_whitespace=False,
    )

    def validate(self, attrs):
        user = self.context["request"].user
        has_photo_upload = bool(self.context.get("has_photo_upload"))
        remove_photo = bool(attrs.get("remove_profile_photo"))
        password_fields = ("old_password", "new_password", "confirm_password")
        has_password_change = any(attrs.get(field) for field in password_fields)

        if (
            not any(field in attrs for field in ("username", "phone_number"))
            and not has_password_change
            and not has_photo_upload
            and not remove_photo
        ):
            raise serializers.ValidationError(
                "Please provide profile details, a profile photo, or password fields to update."
            )

        username = attrs.get("username")
        if (
            username is not None
            and User.objects.filter(username__iexact=username)
            .exclude(pk=user.pk)
            .exists()
        ):
            raise serializers.ValidationError({"username": "Username sudah digunakan."})

        if "phone_number" in attrs:
            phone = attrs["phone_number"].strip().replace(" ", "").replace("-", "")
            if phone.startswith("+62"):
                phone = phone[3:]
            elif phone.startswith("62"):
                phone = phone[2:]
            elif phone.startswith("0"):
                phone = phone[1:]
            if phone and (not phone.isdigit() or not 9 <= len(phone) <= 13):
                raise serializers.ValidationError({
                    "phone_number": "Phone number after +62 must be between 9 and 13 digits."
                })
            attrs["phone_number"] = f"+62{phone}" if phone else ""

        if has_password_change:
            missing = [field for field in password_fields if not attrs.get(field)]
            if missing:
                raise serializers.ValidationError({
                    field: "This field is required to change your password."
                    for field in missing
                })
            if not user.check_password(attrs["old_password"]):
                raise serializers.ValidationError({
                    "old_password": "Current password is incorrect."
                })
            if attrs["new_password"] != attrs["confirm_password"]:
                raise serializers.ValidationError({
                    "confirm_password": "Password confirmation does not match."
                })
            try:
                validate_password(attrs["new_password"], user=user)
            except DjangoValidationError as error:
                raise serializers.ValidationError({
                    "new_password": list(error.messages)
                }) from error

        return attrs


class ConsumerOrderSerializer(serializers.ModelSerializer):
    order_number = serializers.CharField(read_only=True)
    product_id = serializers.CharField(source="product.product_id", read_only=True)
    product_name = serializers.CharField(source="product.product_name", read_only=True)
    merchant_name = serializers.CharField(source="product.merchant_name", read_only=True)
    address = serializers.CharField(source="product.pickup_address", read_only=True)
    photo_url = serializers.SerializerMethodField()
    claim_qr_image = serializers.SerializerMethodField()

    class Meta:
        model = OrderSystem
        fields = (
            "id",
            "order_number",
            "product_id",
            "product_name",
            "merchant_name",
            "address",
            "photo_url",
            "quantity",
            "unit_price",
            "total_price",
            "payment_status",
            "payment_qr_id",
            "claim_qr_code",
            "claim_qr_image",
            "pickup_deadline",
            "created_at",
        )

    def get_claim_qr_image(self, obj):
        if not obj.claim_qr_code:
            return ""
        try:
            import base64
            import zlib
            from io import BytesIO
            import qrcode
            try:
                from qrcode.image.pure import PyPNGImage
            except ImportError:
                PyPNGImage = None

            qr = qrcode.QRCode(box_size=8, border=2)
            qr.add_data(obj.claim_qr_code)
            qr.make(fit=True)
            buf = BytesIO()
            if PyPNGImage is not None:
                qr.make_image(image_factory=PyPNGImage).save(buf)
            else:
                qr.make_image().save(buf, format="PNG")
            raw = buf.getvalue()
            payload = b"SisaBijakClaim\x00" + obj.claim_qr_code.encode("utf-8")
            chunk = (
                len(payload).to_bytes(4, "big")
                + b"tEXt"
                + payload
                + (zlib.crc32(b"tEXt" + payload) & 0xFFFFFFFF).to_bytes(4, "big")
            )
            if len(raw) > 12:
                raw = raw[:-12] + chunk + raw[-12:]
            return "data:image/png;base64," + base64.b64encode(raw).decode()
        except Exception:
            return ""

    def get_photo_url(self, obj):
        try:
            url = obj.product.photo_url
            request = self.context.get("request")
            if url and url.startswith("/") and request is not None:
                return request.build_absolute_uri(url)
            return url or ""
        except Exception:
            return ""
