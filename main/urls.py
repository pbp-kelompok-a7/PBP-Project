
from django.urls import path

from .import views


app_name = "main"

urlpatterns = [
    # Main pages and authentication
    path("", views.show_main, name="show_main"),
    path("register/", views.register, name="register"),
    path("login/", views.login_user, name="login"),
    path("profile/", views.profile, name="profile"),
    path("account-profile/", views.account_profile_view, name="account_profile"),   
    path("logout/", views.logout_user, name="logout"),

    # Dedicated DRF API Auth endpoints
    path("auth/login/", views.api_login, name="api_login"),
    path("auth/register/", views.api_register, name="api_register"),
    path("auth/logout/", views.api_logout, name="api_logout"),
    path("auth/account-profile/", views.api_account_profile, name="api_account_profile"),
    path("auth/whoami/", views.api_account_profile, name="api_whoami"),
    path("api/v1/auth/login/", views.api_login, name="api_v1_login"),
    path("api/v1/auth/register/", views.api_register, name="api_v1_register"),
    path("api/v1/auth/logout/", views.api_logout, name="api_v1_logout"),
    path("api/v1/auth/user/", views.api_account_profile, name="api_v1_user"),
    path("merchants/locations/", views.merchant_location_list, name="merchant-location-list"),
    path("merchants/locations/<str:id_merchant>/", views.merchant_location_detail, name="merchant-location-detail"),
    path("landing/", views.landing_data, name="landing-data"),
    path("landing/daily-deals/", views.landing_daily_deals, name="landing-daily-deals"),
    path("api/v1/merchants/locations/", views.merchant_location_list, name="api-v1-merchant-location-list"),
    path("api/v1/merchants/locations/<str:id_merchant>/", views.merchant_location_detail, name="api-v1-merchant-location-detail"),
    path("api/v1/landing/", views.landing_data, name="api-v1-landing-data"),
    path("api/v1/landing/daily-deals/", views.landing_daily_deals, name="api-v1-landing-daily-deals"),
    
    #ConsumerProfile
    path( #untuk mengedit profil dan mengubah password konsumen
        "consumer/edit-profile/",
        views.edit_profile_view,
        name="edit_profile",
    ),
    path( #untuk melihat riwayat pesanan konsumen
        "consumer/orders/",
        views.order_history_view,
        name="order_history",
    ),

    # Order system
    path("orders/", views.checkout_view, name="order_index"),
    path("orders/checkout/", views.checkout_view, name="checkout"),
    path(
        "orders/checkout/<str:product_id>/",
        views.checkout_view,
        name="checkout_product",
    ),
    path("orders/payment/", views.payment_view, name="payment"),
    path(
        "orders/payment/<int:pk>/",
        views.payment_view,
        name="payment_detail",
    ),
    path(
        "orders/payment/<int:pk>/status/",
        views.payment_status_view,
        name="payment_status",
    ),
    path(
        "orders/simulator-bayar/",
        views.simulator_bayar_view,
        name="simulator_bayar",
    ),
    path(
        "orders/my-orders/",
        views.order_list_view,
        name="order_list",
    ),
    path(
        "orders/merchant/",
        views.merchant_order_list_view,
        name="merchant_orders",
    ),
    path(
        "orders/merchant/validate/",
        views.validate_claim_view,
        name="validate_claim",
    ),
    path(
        "orders/merchant/withdraw/",
        views.withdraw_funds_view,
        name="withdraw_funds",
    ),

    # Merchant products
    path(
        "merchant/products/",
        views.product_view,
        name="product_view",
    ),
    path(
        "merchant/products/create/",
        views.product_create,
        name="product_create",
    ),
    path(
        "merchant/products/<str:product_id>/edit/",
        views.product_update,
        name="product_update",
    ),
    path(
        "merchant/products/<str:product_id>/delete/",
        views.product_delete,
        name="product_delete",
    ),

    # Dedicated DRF API for Merchant Products
    path("api/v1/merchant/products/", views.api_merchant_product_list, name="api_merchant_product_list"),
    path("api/v1/merchant/products/create/", views.api_merchant_product_create, name="api_merchant_product_create"),
    path("api/v1/merchant/products/<str:product_id>/", views.api_merchant_product_detail, name="api_merchant_product_detail"),
    path("api/v1/merchant/products/<str:product_id>/edit/", views.api_merchant_product_update, name="api_merchant_product_update"),
    path("api/v1/merchant/products/<str:product_id>/delete/", views.api_merchant_product_delete, name="api_merchant_product_delete"),

    # Fallback JSON endpoints for mobile integration
    path("merchant/products/json/", views.api_merchant_product_list, name="api_merchant_product_list_json"),
    path("merchant/products/create/json/", views.api_merchant_product_create, name="api_merchant_product_create_json"),
    path("merchant/products/<str:product_id>/edit/json/", views.api_merchant_product_update, name="api_merchant_product_update_json"),
    path("merchant/products/<str:product_id>/delete/json/", views.api_merchant_product_delete, name="api_merchant_product_delete_json"),

    # Merchant location integrator (PR #24)
    path(
        "maps/",
        views.merchant_location,
        name="merchant_location",
    ),

    path("api/merchants/locations/", views.get_merchant_locations_json, name="get_merchant_locations_json"),

    # Dedicated DRF API for Order System
    path("api/v1/orders/checkout/", views.api_order_checkout, name="api_order_checkout"),
    path("api/v1/orders/payment/<int:pk>/", views.api_order_payment, name="api_order_payment"),
    path("api/v1/orders/payment/<int:pk>/status/", views.api_order_payment_status, name="api_order_payment_status"),
    path("api/v1/orders/simulator-bayar/", views.api_simulator_bayar, name="api_simulator_bayar"),
    path("api/v1/orders/merchant/", views.api_merchant_orders, name="api_merchant_orders"),
    path("api/v1/orders/merchant/validate/", views.api_merchant_validate_claim, name="api_merchant_validate_claim"),
    path("api/v1/orders/merchant/withdraw/", views.api_merchant_withdraw, name="api_merchant_withdraw"),
]
