from rest_framework import serializers
from rest_framework.validators import UniqueValidator
from .models import Customer, Lead, HAS_GIS


try:
    from django.contrib.gis.geos import Point
except ImportError:
    Point = None


def _sync_customer_active_state(customer, was_active: bool):
    """
    Reconciles subscriptions, undelivered orders, route stops, and linked login
    access whenever a Customer's `is_active` flag changes.
    Historical orders, monthly bills, and bottle balances are preserved so finance
    can still collect pending dues and recover unreturned bottles.
    """
    from django.utils import timezone
    from orders.models import Order, OrderStatus, RouteStop
    from subscriptions.models import Subscription, SubscriptionStatus

    if was_active and not customer.is_active:
        Subscription.objects.filter(
            customer=customer,
            status__in=[SubscriptionStatus.ACTIVE, SubscriptionStatus.PAUSED],
        ).update(
            status=SubscriptionStatus.CANCELLED,
            is_paused=False,
            updated_at=timezone.now(),
        )

        orders_to_cancel = Order.objects.filter(
            customer=customer,
            status__in=[OrderStatus.PENDING, OrderStatus.CONFIRMED],
        )
        RouteStop.objects.filter(
            order__in=orders_to_cancel,
            route__is_completed=False,
            route__started_at__isnull=True,
        ).delete()
        orders_to_cancel.update(status=OrderStatus.CANCELLED)

        if customer.user_id:
            from django_tenants.utils import schema_context

            with schema_context("public"):
                user = customer.user
                if (
                    user
                    and not (user.is_staff or user.is_superuser or user.is_erp_user or user.is_driver)
                    and user.is_active
                ):
                    user.is_active = False
                    user.save(update_fields=["is_active"])
    elif not was_active and customer.is_active:
        if customer.user_id:
            from django_tenants.utils import schema_context

            with schema_context("public"):
                user = customer.user
                if user and not user.is_active:
                    user.is_active = True
                    user.save(update_fields=["is_active"])


def _driver_display_name(user):
    if not user:
        return None
    return user.get_full_name().strip() or user.username


def _serialize_subscriptions_summary(obj):
    """
    Returns compact active/paused subscription summaries (frequency, custom days,
    pause state, and items with quantities) for customer directory and detail tabs.
    """
    from core.quantities import format_quantity
    from subscriptions.models import SubscriptionStatus

    if hasattr(obj, "active_or_paused_subscriptions"):
        subs = obj.active_or_paused_subscriptions
    else:
        subs = [
            s
            for s in obj.subscriptions.all()
            if s.status in (SubscriptionStatus.ACTIVE, SubscriptionStatus.PAUSED)
        ]
        subs.sort(key=lambda s: (0 if s.status == SubscriptionStatus.ACTIVE else 1))

    result = []
    for sub in subs:
        items = [
            {
                "id": str(item.id),
                "product_id": str(item.product_id),
                "product_name": item.product.name if item.product else "",
                "quantity": float(item.quantity),
                "quantity_display": format_quantity(item.quantity),
            }
            for item in sub.items.all()
        ]
        result.append(
            {
                "id": str(sub.id),
                "status": sub.status,
                "status_display": sub.get_status_display(),
                "frequency": sub.frequency,
                "frequency_display": sub.get_frequency_display(),
                "custom_days": sub.custom_days or [],
                "is_paused": bool(sub.is_paused),
                "pause_start": sub.pause_start.isoformat() if sub.pause_start else None,
                "pause_end": sub.pause_end.isoformat() if sub.pause_end else None,
                "items": items,
            }
        )
    return result


class CustomerSerializer(serializers.ModelSerializer):
    latitude = serializers.FloatField(required=False, allow_null=True)
    longitude = serializers.FloatField(required=False, allow_null=True)
    zone_name = serializers.CharField(source="zone.name", read_only=True, default=None)
    assigned_driver_name = serializers.SerializerMethodField()
    effective_driver = serializers.SerializerMethodField()
    username = serializers.CharField(source="user.username", read_only=True, default=None)
    dashboard = serializers.SerializerMethodField()
    product_rates = serializers.SerializerMethodField()
    bottle_balances = serializers.SerializerMethodField()
    subscriptions_summary = serializers.SerializerMethodField()

    class Meta:
        model = Customer
        fields = [
            "id",
            "name",
            "company",
            "email",
            "phone",
            "address",
            "latitude",
            "longitude",
            "notes",
            "is_active",
            "is_new",
            "trial_approved",
            "qr_code_id",
            "created_at",
            "dashboard",
            "product_rates",
            "zone",
            "zone_name",
            "assigned_driver",
            "assigned_driver_name",
            "effective_driver",
            "username",
            "bottle_balances",
            "subscriptions_summary",
        ]
        read_only_fields = ["id", "qr_code_id", "created_at"]

    def validate_assigned_driver(self, value):
        if value is not None and not value.is_driver:
            raise serializers.ValidationError("Selected user is not a driver.")
        return value

    def get_assigned_driver_name(self, obj):
        return _driver_display_name(obj.assigned_driver)

    def get_subscriptions_summary(self, obj):
        return _serialize_subscriptions_summary(obj)

    def get_effective_driver(self, obj):
        driver = obj.effective_driver
        if not driver:
            return None
        return {
            "id": str(driver.id),
            "name": _driver_display_name(driver),
            "is_dedicated": bool(obj.assigned_driver_id),
        }

    def get_bottle_balances(self, obj):
        if hasattr(obj, "_prefetched_objects_cache") and "bottle_balances" in obj._prefetched_objects_cache:
            balances = obj.bottle_balances.all()
        else:
            balances = obj.bottle_balances.select_related("bottle_type").all()

        unreturned_1L = 0
        unreturned_500ml = 0
        broken_count = 0
        lost_count = 0
        by_type = []

        for b in balances:
            unreturned = b.balance or 0
            broken = getattr(b, "broken_balance", 0) or 0
            lost = getattr(b, "lost_balance", 0) or 0

            if b.bottle_type and b.bottle_type.volume_ml == 1000:
                unreturned_1L += unreturned
            elif b.bottle_type and b.bottle_type.volume_ml == 500:
                unreturned_500ml += unreturned

            broken_count += broken
            lost_count += lost

            if b.bottle_type:
                by_type.append({
                    "bottle_type_id": str(b.bottle_type.id),
                    "bottle_type_name": b.bottle_type.name or "",
                    "volume_ml": b.bottle_type.volume_ml or 0,
                    "unreturned_balance": unreturned,
                    "broken_balance": broken,
                    "lost_balance": lost,
                    "deposit_amount": float(b.bottle_type.deposit_amount) if b.bottle_type.deposit_amount is not None else 0.0,
                })

        return {
            "unreturned_1L": unreturned_1L,
            "unreturned_500ml": unreturned_500ml,
            "total_unreturned": unreturned_1L + unreturned_500ml,
            "total_broken": broken_count,
            "total_lost": lost_count,
            "by_type": by_type,
        }

    def get_dashboard(self, obj):
        """Aggregates metrics for the customer within the current schema."""
        from subscriptions.models import Subscription, SubscriptionStatus
        from finance.models import MonthlyBill, BillStatus
        from orders.models import Order

        # 1. Active Subscriptions
        if hasattr(obj, "_prefetched_objects_cache") and "subscriptions" in obj._prefetched_objects_cache:
            active_subs = sum(1 for s in obj.subscriptions.all() if s.status == SubscriptionStatus.ACTIVE)
        else:
            active_subs = Subscription.objects.filter(
                customer=obj, status=SubscriptionStatus.ACTIVE
            ).count()

        # 2. Pending Balance
        if hasattr(obj, "_prefetched_objects_cache") and "monthly_bills" in obj._prefetched_objects_cache:
            total_pending = sum(
                ((bill.total_amount or 0) - (bill.amount_paid or 0)) 
                for bill in obj.monthly_bills.all() 
                if bill.status != BillStatus.CANCELLED
            )
        else:
            bills = MonthlyBill.objects.filter(customer=obj).exclude(
                status=BillStatus.CANCELLED
            )
            total_pending = sum(((bill.total_amount or 0) - (bill.amount_paid or 0)) for bill in bills)

        # 3. Total Orders
        if hasattr(obj, "_prefetched_objects_cache") and "orders" in obj._prefetched_objects_cache:
            total_orders = len(obj.orders.all())
        else:
            total_orders = Order.objects.filter(customer=obj).count()

        return {
            "active_subscriptions": active_subs,
            "pending_balance": float(total_pending or 0.0),
            "total_orders": total_orders,
        }

    def get_product_rates(self, obj):
        """Returns the MRP, discount, and final price for all active products for this customer."""
        from inventory.models import Product, CustomerProductPrice

        # Cache active products in context to avoid N+1 query
        if 'active_products' not in self.context:
            self.context['active_products'] = list(Product.objects.filter(is_active=True))
        products = self.context['active_products']

        if hasattr(obj, "_prefetched_objects_cache") and "custom_prices" in obj._prefetched_objects_cache:
            custom_prices = {
                cp.product_id: cp
                for cp in obj.custom_prices.all()
            }
        else:
            custom_prices = {
                cp.product_id: cp
                for cp in CustomerProductPrice.objects.filter(customer=obj)
            }

        rates = []
        for p in products:
            cp = custom_prices.get(p.id)
            discount = cp.discount if (cp and cp.discount is not None) else 0.00
            final_amount = cp.custom_price if (cp and cp.custom_price is not None) else p.unit_price

            rates.append(
                {
                    "product_id": str(p.id),
                    "product_name": p.name or "",
                    "mrp": float(p.unit_price) if p.unit_price is not None else 0.0,
                    "discount": float(discount) if discount is not None else 0.0,
                    "final_amount": float(final_amount) if final_amount is not None else 0.0,
                }
            )
        return rates

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        loc = instance.location

        # Default to None
        ret["latitude"] = None
        ret["longitude"] = None

        if loc:
            # Case 1: GEOS Point object
            if hasattr(loc, "x") and hasattr(loc, "y"):
                ret["latitude"] = loc.y
                ret["longitude"] = loc.x
            # Case 2: Dictionary (JSONField fallback)
            elif isinstance(loc, dict):
                ret["latitude"] = loc.get("latitude") or loc.get("lat")
                ret["longitude"] = loc.get("longitude") or loc.get("lng")
            # Case 3: String (likely WKT or EWKB hex)
            elif isinstance(loc, str) and Point:
                try:
                    # Try to parse WKT string if possible
                    p = Point.from_ewkt(loc) if "SRID" in loc else Point(loc)
                    ret["latitude"] = p.y
                    ret["longitude"] = p.x
                except Exception:
                    pass

        return ret

    def create(self, validated_data):
        # Support multiple field name variations for input
        lat = validated_data.pop("latitude", None)
        lng = validated_data.pop("longitude", None)

        # Check initial_data or request for 'lat'/'lng' aliases if not in validated_data
        if lat is None:
            if hasattr(self, "initial_data") and isinstance(self.initial_data, dict):
                lat = self.initial_data.get("lat")
            if lat is None and hasattr(self, "context") and self.context.get("request"):
                req_data = self.context["request"].data
                if isinstance(req_data, dict):
                    lat = req_data.get("lat")

        if lng is None:
            if hasattr(self, "initial_data") and isinstance(self.initial_data, dict):
                lng = self.initial_data.get("lng")
            if lng is None and hasattr(self, "context") and self.context.get("request"):
                req_data = self.context["request"].data
                if isinstance(req_data, dict):
                    lng = req_data.get("lng")

        if lat is not None and lng is not None:
            if HAS_GIS and Point:
                try:
                    validated_data["location"] = Point(float(lng), float(lat))
                except (ValueError, TypeError):
                    pass
            else:
                validated_data["location"] = {"lat": float(lat), "lng": float(lng)}

        instance = super().create(validated_data)

        # Update custom prices if product_rates is provided
        product_rates_data = None
        if hasattr(self, "initial_data") and isinstance(self.initial_data, dict) and "product_rates" in self.initial_data:
            product_rates_data = self.initial_data.get("product_rates")
        else:
            request = self.context.get("request")
            if request and isinstance(request.data, dict) and "product_rates" in request.data:
                product_rates_data = request.data.get("product_rates")

        if product_rates_data and isinstance(product_rates_data, list):
            from inventory.models import CustomerProductPrice, Product

            for rate_data in product_rates_data:
                prod_id = rate_data.get("product_id")
                discount = rate_data.get("discount", 0.00)
                final_amount = rate_data.get("final_amount")

                try:
                    product = Product.objects.get(id=prod_id)
                except Product.DoesNotExist:
                    continue

                discount = float(discount) if discount is not None else 0.00
                if final_amount is not None:
                    final_amount = float(final_amount)
                    discount = float(product.unit_price) - final_amount
                else:
                    final_amount = float(product.unit_price) - discount

                if discount > 0:
                    CustomerProductPrice.objects.update_or_create(
                        customer=instance,
                        product=product,
                        defaults={"discount": discount, "custom_price": final_amount},
                    )
        return instance

    def update(self, instance, validated_data):
        lat = validated_data.pop("latitude", None)
        lng = validated_data.pop("longitude", None)

        if lat is None:
            if hasattr(self, "initial_data") and isinstance(self.initial_data, dict):
                lat = self.initial_data.get("lat")
            if lat is None and hasattr(self, "context") and self.context.get("request"):
                req_data = self.context["request"].data
                if isinstance(req_data, dict):
                    lat = req_data.get("lat")

        if lng is None:
            if hasattr(self, "initial_data") and isinstance(self.initial_data, dict):
                lng = self.initial_data.get("lng")
            if lng is None and hasattr(self, "context") and self.context.get("request"):
                req_data = self.context["request"].data
                if isinstance(req_data, dict):
                    lng = req_data.get("lng")

        if lat is not None and lng is not None:
            if HAS_GIS and Point:
                try:
                    instance.location = Point(float(lng), float(lat))
                except (ValueError, TypeError):
                    pass
            else:
                instance.location = {"lat": float(lat), "lng": float(lng)}

        from django.db import transaction

        was_active = instance.is_active
        with transaction.atomic():
            updated_instance = super().update(instance, validated_data)
            if was_active != updated_instance.is_active:
                _sync_customer_active_state(updated_instance, was_active)

        # Update custom prices if product_rates is provided
        product_rates_data = None
        if hasattr(self, "initial_data") and isinstance(self.initial_data, dict) and "product_rates" in self.initial_data:
            product_rates_data = self.initial_data.get("product_rates")
        else:
            request = self.context.get("request")
            if request and isinstance(request.data, dict) and "product_rates" in request.data:
                product_rates_data = request.data.get("product_rates")

        if product_rates_data and isinstance(product_rates_data, list):
            from inventory.models import CustomerProductPrice, Product

            for rate_data in product_rates_data:
                prod_id = rate_data.get("product_id")
                discount = rate_data.get("discount", 0.00)
                final_amount = rate_data.get("final_amount")

                try:
                    product = Product.objects.get(id=prod_id)
                except Product.DoesNotExist:
                    continue

                discount = float(discount) if discount is not None else 0.00
                if final_amount is not None:
                    final_amount = float(final_amount)
                    discount = float(product.unit_price) - final_amount
                else:
                    final_amount = float(product.unit_price) - discount

                if discount <= 0:
                    CustomerProductPrice.objects.filter(
                        customer=updated_instance, product=product
                    ).delete()
                else:
                    CustomerProductPrice.objects.update_or_create(
                        customer=updated_instance,
                        product=product,
                        defaults={"discount": discount, "custom_price": final_amount},
                    )
        return updated_instance


class CustomerListSerializer(serializers.ModelSerializer):
    latitude = serializers.FloatField(required=False, allow_null=True)
    longitude = serializers.FloatField(required=False, allow_null=True)
    zone_name = serializers.CharField(source="zone.name", read_only=True)
    assigned_driver_name = serializers.SerializerMethodField()
    username = serializers.CharField(source="user.username", read_only=True, default=None)
    dashboard = serializers.SerializerMethodField()
    bottle_balances = serializers.SerializerMethodField()
    subscriptions_summary = serializers.SerializerMethodField()

    class Meta:
        model = Customer
        fields = [
            "id",
            "name",
            "company",
            "email",
            "phone",
            "address",
            "latitude",
            "longitude",
            "is_active",
            "is_new",
            "trial_approved",
            "qr_code_id",
            "created_at",
            "zone",
            "zone_name",
            "assigned_driver",
            "assigned_driver_name",
            "dashboard",
            "username",
            "bottle_balances",
            "subscriptions_summary",
        ]
        read_only_fields = ["id", "qr_code_id", "created_at"]

    def get_assigned_driver_name(self, obj):
        return _driver_display_name(obj.assigned_driver)

    def get_subscriptions_summary(self, obj):
        return _serialize_subscriptions_summary(obj)

    def get_dashboard(self, obj):
        return {
            "active_subscriptions": getattr(obj, "annotated_active_subs", 0),
            "pending_balance": float(getattr(obj, "annotated_pending_balance", 0.0)),
            "total_orders": getattr(obj, "annotated_total_orders", 0),
        }

    def get_bottle_balances(self, obj):
        if hasattr(obj, "_prefetched_objects_cache") and "bottle_balances" in obj._prefetched_objects_cache:
            balances = obj.bottle_balances.all()
        else:
            balances = obj.bottle_balances.all()

        unreturned_1L = 0
        unreturned_500ml = 0
        broken_count = 0
        lost_count = 0
        by_type = []

        for b in balances:
            unreturned = b.balance or 0
            broken = getattr(b, "broken_balance", 0) or 0
            lost = getattr(b, "lost_balance", 0) or 0

            if b.bottle_type and b.bottle_type.volume_ml == 1000:
                unreturned_1L += unreturned
            elif b.bottle_type and b.bottle_type.volume_ml == 500:
                unreturned_500ml += unreturned

            broken_count += broken
            lost_count += lost

            if b.bottle_type:
                by_type.append({
                    "bottle_type_id": str(b.bottle_type.id),
                    "bottle_type_name": b.bottle_type.name or "",
                    "volume_ml": b.bottle_type.volume_ml or 0,
                    "unreturned_balance": unreturned,
                    "broken_balance": broken,
                    "lost_balance": lost,
                    "deposit_amount": float(b.bottle_type.deposit_amount) if b.bottle_type.deposit_amount is not None else 0.0,
                })

        return {
            "unreturned_1L": unreturned_1L,
            "unreturned_500ml": unreturned_500ml,
            "total_unreturned": unreturned_1L + unreturned_500ml,
            "total_broken": broken_count,
            "total_lost": lost_count,
            "by_type": by_type,
        }

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        loc = instance.location

        # Default to None
        ret["latitude"] = None
        ret["longitude"] = None

        if loc:
            # Case 1: GEOS Point object
            if hasattr(loc, "x") and hasattr(loc, "y"):
                ret["latitude"] = loc.y
                ret["longitude"] = loc.x
            # Case 2: Dictionary (JSONField fallback)
            elif isinstance(loc, dict):
                ret["latitude"] = loc.get("latitude") or loc.get("lat")
                ret["longitude"] = loc.get("longitude") or loc.get("lng")
        return ret


class LeadSerializer(serializers.ModelSerializer):
    referred_by_name = serializers.CharField(source="referred_by.name", read_only=True)

    class Meta:
        model = Lead
        fields = [
            "id",
            "name",
            "phone",
            "email",
            "referred_by",
            "referred_by_name",
            "notes",
            "status",
            "created_at",
        ]
        read_only_fields = ["id", "created_at"]
