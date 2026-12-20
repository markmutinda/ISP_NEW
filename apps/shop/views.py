import hashlib
import logging
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import Count, F, Q, Sum
from django.http import Http404
from django.http import HttpResponseRedirect
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.superadmin.permissions import IsSuperAdmin
from utils.phone import is_valid_phone_number, normalize_phone_number

from .cache import get_catalog_version
from .models import Category, Order, Product, ShopBanner, ShopSettings
from .serializers import (
    AdminCategorySerializer, AdminOrderDetailSerializer, AdminOrderListSerializer,
    AdminShopBannerSerializer, AdminShopSettingsSerializer,
    AdminProductSerializer, CategorySerializer, CheckoutSerializer, OrderPublicSerializer,
    ProductSerializer, ShopBannerSerializer, ShopSettingsSerializer,
)
from .services.orders import create_order, release_stock
from .services.payments import (
    apply_paystack_result, apply_payment_result, initiate_mpesa_payment,
    initiate_paystack_payment, mark_order_paid,
)
from .services import paystack

logger = logging.getLogger(__name__)
CATALOG_TTL = 60


class PublicAPIView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]


def _cached(key, builder, ttl=CATALOG_TTL):
    data = cache.get(key)
    if data is None:
        data = builder()
        cache.set(key, data, ttl)
    return data


def _public_products():
    return Product.objects.filter(is_active=True, category__is_active=True).select_related("category")


# ───────────── Public catalog ─────────────
class CategoryListView(PublicAPIView):
    def get(self, request):
        def build():
            qs = Category.objects.filter(is_active=True).annotate(
                product_count=Count("products", filter=Q(products__is_active=True)),
            )
            return list(CategorySerializer(qs, many=True).data)
        return Response(_cached(f"shop:cats:{get_catalog_version()}", build))


class BannerListView(PublicAPIView):
    """Live hero banners, in display order. Cached per catalogue version for a minute,
    so a scheduled banner appears or ends within about a minute of its time."""

    def get(self, request):
        def build():
            now = timezone.now()
            qs = ShopBanner.objects.filter(is_active=True).filter(
                Q(starts_at__isnull=True) | Q(starts_at__lte=now),
                Q(ends_at__isnull=True) | Q(ends_at__gt=now),
            )[:10]
            return list(ShopBannerSerializer(qs, many=True).data)
        return Response(_cached(f"shop:banners:{get_catalog_version()}", build))


class ShopSettingsView(PublicAPIView):
    def get(self, request):
        return Response(ShopSettingsSerializer(ShopSettings.get_active()).data)


class ProductListView(PublicAPIView):
    ORDERING = {"price": "price", "-price": "-price", "newest": "-created_at", "name": "name"}

    def get(self, request):
        qp = request.query_params
        digest = hashlib.md5(qp.urlencode().encode()).hexdigest()

        def build():
            try:
                page = max(int(qp.get("page", 1)), 1)
                size = min(max(int(qp.get("page_size", 100)), 1), 200)
            except ValueError:
                page, size = 1, 100
            qs = _public_products()
            cat = (qp.get("category") or "").strip()
            if cat:
                qs = qs.filter(Q(category__slug=cat) | Q(category__name__iexact=cat))
            search = (qp.get("search") or "").strip()[:80]
            if search:
                qs = qs.filter(
                    Q(name__icontains=search) | Q(brand__icontains=search)
                    | Q(category__name__icontains=search) | Q(slug__icontains=search)
                )
            brand = (qp.get("brand") or "").strip()[:120]
            if brand:
                qs = qs.filter(brand__iexact=brand)
            if qp.get("featured") in ("1", "true"):
                qs = qs.filter(is_featured=True)
            if qp.get("trending") in ("1", "true"):
                qs = qs.filter(is_trending=True)
            if qp.get("on_sale") in ("1", "true"):
                qs = qs.filter(compare_at_price__gt=F("price"))
            if qp.get("in_stock") in ("1", "true"):
                qs = qs.filter(Q(track_stock=False) | Q(stock_quantity__gt=0))
            order = self.ORDERING.get(qp.get("ordering"))
            qs = qs.order_by(order, "pk") if order else qs.order_by("sort_order", "name", "pk")
            total = qs.count()
            rows = qs[(page - 1) * size: page * size]
            return {"count": total, "page": page, "page_size": size,
                    "results": list(ProductSerializer(rows, many=True).data)}

        return Response(_cached(f"shop:list:{get_catalog_version()}:{digest}", build))


class ProductDetailView(PublicAPIView):
    def get(self, request, slug):
        def build():
            product = get_object_or_404(_public_products(), slug=slug)
            return dict(ProductSerializer(product).data)
        return Response(_cached(f"shop:prod:{get_catalog_version()}:{slug}", build))


class RelatedProductsView(PublicAPIView):
    def get(self, request, slug):
        try:
            limit = min(max(int(request.query_params.get("limit", 4)), 1), 12)
        except ValueError:
            limit = 4

        def build():
            product = get_object_or_404(_public_products(), slug=slug)
            qs = _public_products().filter(category_id=product.category_id).exclude(pk=product.pk)[:limit]
            return list(ProductSerializer(qs, many=True).data)
        return Response(_cached(f"shop:rel:{get_catalog_version()}:{slug}:{limit}", build))


# ───────────── Public checkout / orders ─────────────
def _get_order(reference, token):
    order = Order.objects.filter(reference=str(reference).upper()).prefetch_related("items").first()
    if not order or not constant_time_compare(order.tracking_token, str(token or "")):
        raise Http404
    return order


class CheckoutView(PublicAPIView):
    throttle_scope = "shop_checkout"

    def post(self, request):
        shop_settings = ShopSettings.get_active()
        if not shop_settings.allow_checkout:
            return Response({
                "detail": shop_settings.checkout_notice or "Checkout is temporarily unavailable. Please contact shop support.",
            }, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        s = CheckoutSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        data = s.validated_data
        order = create_order(data)  # raises ValidationError (400) on stock/option problems
        authorization_url = ""
        if data["payment_method"] == Order.METHOD_CARD:
            ok, message, authorization_url = initiate_paystack_payment(order)
        else:
            ok, message = initiate_mpesa_payment(order, data["mpesa_msisdn"])
        order.refresh_from_db(fields=["status", "payment_status"])
        return Response({
            "reference": order.reference,
            "tracking_token": order.tracking_token,
            "status": order.status,
            "payment_status": order.payment_status,
            "total": float(order.total),
            "currency": order.currency,
            "amount_kes": order.amount_kes,
            "payment": {"initiated": ok, "message": message, "authorization_url": authorization_url},
        }, status=status.HTTP_201_CREATED)


class OrderStatusView(PublicAPIView):
    throttle_scope = "shop_status"

    def get(self, request, reference):
        order = _get_order(reference, request.query_params.get("token"))
        return Response(OrderPublicSerializer(order).data)


class OrderPayView(PublicAPIView):
    """Retry the STK push (customer dismissed the prompt, wrong PIN, timeout...)."""
    throttle_scope = "shop_checkout"

    def post(self, request, reference):
        order = _get_order(reference, request.data.get("token"))
        if order.status != Order.PENDING_PAYMENT or order.payment_status == Order.PAY_PAID:
            return Response({"detail": "This order can no longer be paid."}, status=400)
        if order.payment_method != Order.METHOD_MPESA:
            return Response({"detail": "Unsupported payment method."}, status=400)
        if (order.payment_status == Order.PAY_PENDING and order.last_stk_at
                and timezone.now() - order.last_stk_at < timedelta(seconds=90)):
            return Response({"detail": "A payment prompt was just sent. Please approve it on your phone or wait a minute."},
                            status=429)
        phone = normalize_phone_number(request.data.get("phone") or order.mpesa_phone or order.phone)
        if not is_valid_phone_number(phone):
            return Response({"detail": "Enter a valid Kenyan M-Pesa number."}, status=400)
        ok, message = initiate_mpesa_payment(order, phone)
        return Response({"initiated": ok, "message": message},
                        status=200 if ok else status.HTTP_502_BAD_GATEWAY)


class PaymentCallbackView(PublicAPIView):
    """Safaricom STK callback. Always answers 200 so Safaricom doesn't retry; the reconciler is the safety net."""

    def post(self, request, secret):
        expected = getattr(settings, "SHOP_MPESA_CALLBACK_SECRET", "")
        if not expected or not constant_time_compare(secret, expected):
            raise Http404
        try:
            cb = request.data["Body"]["stkCallback"]
            checkout_id = cb["CheckoutRequestID"]
            code = int(cb["ResultCode"])
        except (KeyError, TypeError, ValueError):
            return Response({"ResultCode": 0, "ResultDesc": "Ignored"})

        receipt, amount = "", None
        meta = cb.get("CallbackMetadata") or {}
        for item in (meta.get("Item") or []):
            if item.get("Name") == "MpesaReceiptNumber":
                receipt = str(item.get("Value") or "")
            elif item.get("Name") == "Amount":
                amount = item.get("Value")
        try:
            apply_payment_result(checkout_id, success=(code == 0),
                                 desc=str(cb.get("ResultDesc", "")), receipt=receipt, amount=amount)
        except Exception:
            logger.exception("Shop callback processing failed checkout=%s", checkout_id)
        return Response({"ResultCode": 0, "ResultDesc": "Accepted"})


class PaystackReturnView(PublicAPIView):
    """Browser return is only a prompt to verify with Paystack's API."""

    def get(self, request):
        reference = str(request.query_params.get("reference") or "")
        if reference:
            try:
                data = paystack.verify(reference)
                valid_ref = data.get("reference") == reference
                valid_status = data.get("status") == "success"
                apply_paystack_result(
                    reference, success=valid_ref and valid_status,
                    amount=data.get("amount"), currency=data.get("currency", ""),
                    desc=data.get("gateway_response") or data.get("status") or "Payment not completed.",
                )
            except paystack.PaystackError:
                logger.exception("Paystack return verification failed reference=%s", reference)
        return HttpResponseRedirect(f"{settings.FRONTEND_URL.rstrip('/')}/shop/checkout?payment=returned")


class PaystackWebhookView(PublicAPIView):
    """Verify Paystack's raw-body signature, then independently verify successful charges."""

    def post(self, request):
        if not paystack.valid_webhook_signature(request.body, request.headers):
            return Response({"detail": "Invalid signature."}, status=status.HTTP_401_UNAUTHORIZED)
        event = request.data if isinstance(request.data, dict) else {}
        if event.get("event") == "charge.success":
            supplied = event.get("data") or {}
            reference = str(supplied.get("reference") or "")
            if reference:
                try:
                    data = paystack.verify(reference)
                    apply_paystack_result(
                        reference,
                        success=data.get("status") == "success" and data.get("reference") == reference,
                        amount=data.get("amount"), currency=data.get("currency", ""),
                        desc=data.get("gateway_response") or "Card payment was not completed.",
                    )
                except paystack.PaystackError:
                    logger.exception("Paystack webhook verification failed reference=%s", reference)
                    return Response({"detail": "Verification temporarily unavailable."}, status=503)
        return Response({"status": "accepted"})


# ───────────── Superadmin API ─────────────
class ShopPagination(PageNumberPagination):
    page_size = 25
    page_size_query_param = "page_size"
    max_page_size = 200


class AdminShopSettingsView(APIView):
    permission_classes = [IsAuthenticated, IsSuperAdmin]

    def get(self, request):
        return Response(AdminShopSettingsSerializer(ShopSettings.get_active()).data)

    def patch(self, request):
        instance = ShopSettings.get_active()
        serializer = AdminShopSettingsSerializer(instance, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)


ORDER_TRANSITIONS = {
    Order.PENDING_PAYMENT: {Order.CANCELLED},
    Order.PAID: {Order.PROCESSING, Order.CANCELLED},
    Order.PROCESSING: {Order.SHIPPED, Order.CANCELLED},
    Order.SHIPPED: {Order.DELIVERED},
}


class AdminBannerViewSet(viewsets.ModelViewSet):
    """Hero banners. Unpaginated: a slider holds a handful of slides."""
    permission_classes = [IsAuthenticated, IsSuperAdmin]
    serializer_class = AdminShopBannerSerializer
    queryset = ShopBanner.objects.all()
    pagination_class = None

    @action(detail=False, methods=["post"])
    def reorder(self, request):
        """Body: {"ids": [3, 1, 2]}. Sets sort_order to match that order."""
        ids = request.data.get("ids")
        if not isinstance(ids, list) or not all(isinstance(i, int) for i in ids):
            return Response({"detail": "Send ids as a list of banner ids."}, status=status.HTTP_400_BAD_REQUEST)
        banners = {b.pk: b for b in ShopBanner.objects.filter(pk__in=ids)}
        with transaction.atomic():
            for position, pk in enumerate(ids):
                banner = banners.get(pk)
                if banner and banner.sort_order != position:
                    banner.sort_order = position
                    banner.save(update_fields=["sort_order", "updated_at"])
        return Response(AdminShopBannerSerializer(ShopBanner.objects.all(), many=True).data)


class AdminCategoryViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated, IsSuperAdmin]
    serializer_class = AdminCategorySerializer
    queryset = Category.objects.all()
    pagination_class = ShopPagination

    def destroy(self, request, *args, **kwargs):
        from django.db.models import ProtectedError
        try:
            return super().destroy(request, *args, **kwargs)
        except ProtectedError:
            return Response(
                {"detail": "This category still has products. Move or delete them first, or hide the category instead."},
                status=status.HTTP_409_CONFLICT,
            )


class AdminProductViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated, IsSuperAdmin]
    serializer_class = AdminProductSerializer
    lookup_field = "slug"
    pagination_class = ShopPagination

    def get_queryset(self):
        qs = Product.objects.select_related("category").order_by("sort_order", "name")
        p = self.request.query_params
        if p.get("category"):
            qs = qs.filter(category_id=p["category"]) if p["category"].isdigit() else qs.filter(category__slug=p["category"])
        if p.get("search"):
            qs = qs.filter(Q(name__icontains=p["search"][:80]) | Q(slug__icontains=p["search"][:80]))
        if p.get("is_active") in ("true", "false"):
            qs = qs.filter(is_active=p["is_active"] == "true")
        return qs


class AdminOrderViewSet(viewsets.ReadOnlyModelViewSet):
    permission_classes = [IsAuthenticated, IsSuperAdmin]
    lookup_field = "reference"
    pagination_class = ShopPagination

    def get_serializer_class(self):
        return AdminOrderDetailSerializer if self.action == "retrieve" else AdminOrderListSerializer

    def get_queryset(self):
        qs = Order.objects.all()
        if self.action == "retrieve":
            qs = qs.prefetch_related("items")
        p = self.request.query_params
        if p.get("status"):
            qs = qs.filter(status=p["status"])
        if p.get("payment_status"):
            qs = qs.filter(payment_status=p["payment_status"])
        s = (p.get("search") or "").strip()[:80]
        if s:
            qs = qs.filter(Q(reference__icontains=s) | Q(email__icontains=s) | Q(phone__icontains=s)
                           | Q(last_name__icontains=s) | Q(mpesa_receipt__icontains=s))
        return qs

    @action(detail=True, methods=["post"], url_path="status")
    def set_status(self, request, reference=None):
        new = request.data.get("status")
        with transaction.atomic():
            order = get_object_or_404(Order.objects.select_for_update(), reference=reference)
            if new not in ORDER_TRANSITIONS.get(order.status, set()):
                return Response({"detail": f"Cannot move order from '{order.status}' to '{new}'."}, status=400)
            if new == Order.CANCELLED:
                release_stock(order)
            order.status = new
            order.save(update_fields=["status", "stock_released", "updated_at"])
        return Response(AdminOrderListSerializer(order).data)

    @action(detail=True, methods=["post"], url_path="mark-paid")
    def mark_paid(self, request, reference=None):
        """Manual confirmation (callback lost AND STK query inconclusive)."""
        with transaction.atomic():
            order = get_object_or_404(Order.objects.select_for_update(), reference=reference)
            if order.payment_status == Order.PAY_PAID:
                return Response({"detail": "Already paid."}, status=400)
            mark_order_paid(order, str(request.data.get("receipt", ""))[:30])
        return Response(AdminOrderListSerializer(order).data)

    @action(detail=False, methods=["get"])
    def stats(self, request):
        paid = Q(payment_status=Order.PAY_PAID)
        since = timezone.now() - timedelta(days=30)
        agg = Order.objects.aggregate(
            total=Count("id"),
            pending=Count("id", filter=Q(status=Order.PENDING_PAYMENT)),
            paid=Count("id", filter=paid),
            failed=Count("id", filter=Q(payment_status=Order.PAY_FAILED)),
            to_fulfil=Count("id", filter=Q(status__in=[Order.PAID, Order.PROCESSING])),
            shipped=Count("id", filter=Q(status=Order.SHIPPED)),
            delivered=Count("id", filter=Q(status=Order.DELIVERED)),
            revenue_kes=Sum("amount_kes", filter=paid),
            revenue_kes_30d=Sum("amount_kes", filter=paid & Q(paid_at__gte=since)),
        )
        payload = {
            key: (float(value) if value is not None and key.startswith("revenue") else (value or 0))
            for key, value in agg.items()
        }
        payload["currency"] = "KES"
        payload.update({
            "products": Product.objects.count(),
            "published_products": Product.objects.filter(is_active=True).count(),
            "featured_products": Product.objects.filter(is_active=True, is_featured=True).count(),
            "low_stock_products": Product.objects.filter(
                is_active=True, track_stock=True, stock_quantity__lte=5,
            ).count(),
        })
        return Response(payload)


class AdminShopImageUploadView(APIView):
    """Upload a product or category photo for the shop. Superadmins only.

    Accepts one image (JPEG, PNG or WebP, up to 5 MB) as multipart field "file",
    verifies it really is an image, stores it under shop/products/ with a random
    name and returns its absolute URL for the product's image field.
    """
    permission_classes = [IsAuthenticated, IsSuperAdmin]
    MAX_BYTES = 5 * 1024 * 1024
    FORMATS = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp"}

    def post(self, request):
        import uuid

        from django.core.files.storage import default_storage
        from PIL import Image, UnidentifiedImageError

        upload = request.FILES.get("file")
        if not upload:
            return Response({"detail": "Choose an image to upload."}, status=status.HTTP_400_BAD_REQUEST)
        if upload.size > self.MAX_BYTES:
            return Response({"detail": "Images must be 5 MB or smaller."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            with Image.open(upload) as img:
                img_format = img.format
                img.verify()
        except (UnidentifiedImageError, OSError, SyntaxError):
            return Response({"detail": "That file is not a valid image."}, status=status.HTTP_400_BAD_REQUEST)
        ext = self.FORMATS.get(img_format or "")
        if not ext:
            return Response({"detail": "Use a JPEG, PNG or WebP image."}, status=status.HTTP_400_BAD_REQUEST)
        upload.seek(0)
        name = default_storage.save(f"shop/products/{uuid.uuid4().hex}.{ext}", upload)
        return Response({"url": request.build_absolute_uri(default_storage.url(name))}, status=status.HTTP_201_CREATED)


class AdminStarterCatalogView(APIView):
    """The scraped starter catalogue (apps/shop/data/catalog.json). Superadmins only.

    GET  shows how many starter products are already in the shop (and editable).
    POST adds the ones that are missing. It never overwrites a product or category
    that already exists, so edits made in the console are kept. A starter product
    the superadmin deleted is added again only when they choose to import.
    """
    permission_classes = [IsAuthenticated, IsSuperAdmin]

    def get(self, request):
        from .services.catalog import catalog_status
        return Response(catalog_status())

    def post(self, request):
        from django.db import IntegrityError

        from .services.catalog import catalog_status, import_catalog

        dry_run = str(request.data.get("dry_run", "")).lower() in ("1", "true")
        try:
            result = import_catalog(dry_run=dry_run)
        except IntegrityError:
            # The whole import is one transaction, so nothing was saved. Usually a
            # second import running at the same time, or a hand-made record clashing.
            return Response(
                {"detail": "The import clashed with an existing record or another import, so nothing was changed. Refresh and try again."},
                status=status.HTTP_409_CONFLICT,
            )
        if not dry_run:
            logger.info(
                "Starter catalogue imported by %s: %s categories, %s products, %s photos",
                getattr(request.user, "email", request.user.pk), result.categories_created,
                result.products_created, result.photos_filled,
            )
        return Response({"result": result.as_dict(), "status": catalog_status()})
