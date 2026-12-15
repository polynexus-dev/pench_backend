from rest_framework import serializers
from core.quantities import QUANTITY_MAX_DIGITS, QUANTITY_DECIMAL_PLACES, MIN_QUANTITY
from .models import Order, OrderItem, OrderStatus, PaymentMethod, PaymentStatus, Route, RouteStop

ORDER_LIST_SELECT_RELATED = (
    "customer__zone__assigned_driver",
    "customer__assigned_driver",
    "route_stop__route__driver",
)


class OrderItemSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source="product.name", read_only=True)
    quantity = serializers.DecimalField(
        max_digits=QUANTITY_MAX_DIGITS,
        decimal_places=QUANTITY_DECIMAL_PLACES,
        min_value=MIN_QUANTITY,
        coerce_to_string=False,
        required=False,
    )

    # Always priced on the server from inventory (customer rate or Product.unit_price);
    # clients cannot set their own price.
    unit_price = serializers.DecimalField(
        max_digits=10, decimal_places=2, read_only=True
    )

    class Meta:
        model = OrderItem
        fields = [
            "id",
            "product",
            "product_name",
            "quantity",
            "unit_price",
            "line_total",
        ]


def resolve_driver_name(order):
    """Name of the order's route driver, else the customer's dedicated or zone driver."""
    driver = None

    # 1. Try to get driver from route stop if assigned
    try:
        if hasattr(order, "route_stop"):
            route_stop = order.route_stop
            if route_stop and route_stop.route:
                driver = route_stop.route.driver
    except Exception:
        # Catch django.core.exceptions.ObjectDoesNotExist for unassigned reverse OneToOne
        pass

    # 2. If no driver from route, fall back to the customer's dedicated or zone driver
    if not driver:
        try:
            if order.customer:
                driver = order.customer.effective_driver
        except Exception:
            pass

    # 3. Format driver name if found
    if driver:
        try:
            full_name = driver.get_full_name()
            if full_name.strip():
                return full_name
            return driver.username
        except Exception:
            pass

    return None


class OrderListSerializer(serializers.ModelSerializer):
    """
    Lightweight serializer for Order list views. Querysets must select_related
    ORDER_LIST_SELECT_RELATED so driver_name doesn't query once per order.
    """
    customer_name = serializers.CharField(source="customer.name", read_only=True)
    status_display = serializers.CharField(source="get_status_display", read_only=True)
    zone_name = serializers.CharField(source="customer.zone.name", read_only=True, default=None)
    driver_name = serializers.SerializerMethodField()
    is_new_customer = serializers.BooleanField(source="customer.is_new", read_only=True)
    item_count = serializers.IntegerField(read_only=True, default=0)
    items = OrderItemSerializer(many=True, read_only=True)
    items_subtotal = serializers.DecimalField(
        max_digits=10, decimal_places=2, read_only=True
    )
    remaining_amount = serializers.DecimalField(
        max_digits=10, decimal_places=2, read_only=True
    )

    class Meta:
        model = Order
        fields = [
            "id",
            "customer",
            "customer_name",
            "subscription",
            "status",
            "status_display",
            "scheduled_delivery_date",
            "items_subtotal",
            "handling_fee",
            "total",
            "remaining_amount",
            "items",
            "delivery_address",
            "zone_name",
            "driver_name",
            "pod_image",
            "delivered_at",
            "is_special",
            "payment_method",
            "amount_collected",
            "payment_status",
            "is_new_customer",
            "item_count",
            "created_at",
        ]

    def get_driver_name(self, obj):
        return resolve_driver_name(obj)


class OrderSerializer(serializers.ModelSerializer):
    customer_name = serializers.CharField(source="customer.name", read_only=True)
    items = OrderItemSerializer(many=True)
    status_display = serializers.CharField(source="get_status_display", read_only=True)
    delivery_address = serializers.CharField(required=False, allow_blank=True)

    latitude = serializers.SerializerMethodField()
    longitude = serializers.SerializerMethodField()
    driver_name = serializers.SerializerMethodField()
    zone_name = serializers.SerializerMethodField()
    is_new_customer = serializers.BooleanField(source="customer.is_new", read_only=True)
    # Online payment proof for manual orders - stored as a finance.OnlinePayment
    payment_screenshot = serializers.ImageField(write_only=True, required=False)
    payment_amount = serializers.DecimalField(
        max_digits=12, decimal_places=2, write_only=True, required=False
    )
    items_subtotal = serializers.DecimalField(
        max_digits=10, decimal_places=2, read_only=True
    )
    handling_fee = serializers.DecimalField(
        max_digits=10, decimal_places=2, read_only=True
    )
    remaining_amount = serializers.DecimalField(
        max_digits=10, decimal_places=2, read_only=True
    )
    latest_payment = serializers.SerializerMethodField()

    class Meta:
        model = Order
        fields = [
            "id",
            "customer",
            "customer_name",
            "subscription",
            "status",
            "status_display",
            "scheduled_delivery_date",
            "items_subtotal",
            "handling_fee",
            "total",
            "remaining_amount",
            "items",
            "delivery_address",
            "latitude",
            "longitude",
            "driver_name",
            "zone_name",
            "pod_image",
            "pod_latitude",
            "pod_longitude",
            "delivered_at",
            "is_special",
            "payment_method",
            "amount_collected",
            "payment_transaction_id",
            "payment_status",
            "payment_screenshot",
            "payment_amount",
            "latest_payment",
            "is_new_customer",
            "arriving_notification_sent",
        ]

    def get_latest_payment(self, obj):
        payment = obj.online_payments.order_by("-created_at").first()
        if not payment:
            return None
        request = self.context.get("request")
        screenshot = payment.screenshot.url if payment.screenshot else None
        if screenshot and request:
            screenshot = request.build_absolute_uri(screenshot)
        return {
            "id": str(payment.id),
            "amount": float(payment.amount),
            "status": payment.status,
            "payment_gateway": payment.payment_gateway,
            "gateway_txnid": payment.gateway_txnid,
            "screenshot": screenshot,
            "created_at": payment.created_at,
        }

    def validate(self, attrs):
        # Customers placing a manual (non-subscription) order can:
        # 1. Pay immediately via PayU gateway (payment_method="payu")
        # 2. Add to Monthly Bill (payment_method="on_account") if they have an active subscription
        # 3. Upload a manual UPI payment screenshot (payment_screenshot)
        from .models import PaymentMethod
        from subscriptions.models import Subscription, SubscriptionStatus

        request = self.context.get("request")
        user = getattr(request, "user", None)
        is_customer = (
            user is not None
            and hasattr(user, "customer_profile")
            and user.customer_profile is not None
        )
        if self.instance is None:
            target_customer = attrs.get("customer") or (
                user.customer_profile if is_customer else None
            )
            if target_customer is not None and not target_customer.is_active:
                raise serializers.ValidationError(
                    {
                        "customer": (
                            "Cannot place an order for a deactivated customer. "
                            "Please activate the customer account first."
                        )
                    }
                )
        if (
            self.instance is None
            and is_customer
            and not attrs.get("subscription")
            and not attrs.get("payment_screenshot")
        ):
            raw_method = request.data.get("payment_method") if request and hasattr(request, "data") and isinstance(request.data, dict) else attrs.get("payment_method")
            method = attrs.get("payment_method")

            if method == PaymentMethod.PAYU:
                pass
            elif raw_method == PaymentMethod.ON_ACCOUNT or (
                method == PaymentMethod.ON_ACCOUNT
                and Subscription.objects.filter(
                    customer=user.customer_profile,
                    status=SubscriptionStatus.ACTIVE,
                ).exists()
            ):
                has_active_sub = Subscription.objects.filter(
                    customer=user.customer_profile,
                    status=SubscriptionStatus.ACTIVE,
                ).exists()
                if not has_active_sub:
                    raise serializers.ValidationError(
                        {
                            "payment_method": (
                                "Only customers with an active monthly subscription can add extra orders "
                                "to their monthly bill ('on_account'). Please pay now using PayU "
                                "('payment_method': 'payu') or attach a payment screenshot."
                            )
                        }
                    )
                attrs["payment_method"] = PaymentMethod.ON_ACCOUNT
            else:
                raise serializers.ValidationError(
                    {
                        "payment_method": (
                            "Please specify 'payment_method': 'payu' to pay now, "
                            "'payment_method': 'on_account' to add to your monthly bill, "
                            "or attach a 'payment_screenshot'."
                        )
                    }
                )
        return attrs

    def get_driver_name(self, obj):
        return resolve_driver_name(obj)

    def get_zone_name(self, obj):
        try:
            if obj.customer and obj.customer.zone:
                return obj.customer.zone.name
        except Exception:
            pass
        return None

    def get_latitude(self, obj):
        loc = obj.customer.location
        if not loc:
            return None
        if hasattr(loc, "y"):
            return loc.y
        if isinstance(loc, dict):
            return loc.get("lat") or loc.get("latitude")
        return None

    def get_longitude(self, obj):
        loc = obj.customer.location
        if not loc:
            return None
        if hasattr(loc, "x"):
            return loc.x
        if isinstance(loc, dict):
            return loc.get("lng") or loc.get("longitude") or loc.get("lon")
        return None

    def create(self, validated_data):
        items_data = validated_data.pop("items")
        payment_screenshot = validated_data.pop("payment_screenshot", None)
        payment_amount = validated_data.pop("payment_amount", None)

        # Auto-fill delivery address from customer if not provided
        if not validated_data.get("delivery_address"):
            customer = validated_data.get("customer")
            if customer:
                validated_data["delivery_address"] = customer.address

        if validated_data.get("subscription") is None:
            validated_data["is_special"] = True
            if (
                validated_data.get("payment_method") == PaymentMethod.ON_ACCOUNT
                and not payment_screenshot
            ):
                validated_data["status"] = OrderStatus.CONFIRMED
                validated_data["payment_status"] = PaymentStatus.PENDING

        order = Order.objects.create(**validated_data)

        total_amount = 0
        for item_data in items_data:
            # Price from the admin's inventory: customer-specific rate, else product price
            if not item_data.get("unit_price"):
                product = item_data.get("product")
                customer = validated_data.get("customer")
                if product:
                    from inventory.models import CustomerProductPrice

                    custom_price_obj = CustomerProductPrice.objects.filter(
                        customer=customer, product=product
                    ).first()
                    if custom_price_obj:
                        item_data["unit_price"] = custom_price_obj.custom_price
                    else:
                        item_data["unit_price"] = product.unit_price

            item = OrderItem.objects.create(order=order, **item_data)
            total_amount += item.line_total

        # Update order total based on items + Packing & Handling slab fee
        # - For single orders / mid-month extra orders paid at order time (payment_method != ON_ACCOUNT):
        #   apply the slab handling fee directly to the order.
        # - For subscription orders or extra orders added to monthly bill (payment_method == ON_ACCOUNT):
        #   handling_fee is 0 on the individual order and applied once on the combined Monthly Bill.
        from decimal import Decimal
        from finance.services import calculate_packing_and_handling_fee

        items_subtotal = Decimal(str(total_amount or 0))
        if (
            order.is_special
            and order.payment_method != PaymentMethod.ON_ACCOUNT
        ):
            handling_fee = calculate_packing_and_handling_fee(items_subtotal)
        else:
            handling_fee = Decimal("0.00")

        order.handling_fee = handling_fee
        order.total = items_subtotal + handling_fee
        update_fields = ["handling_fee", "total"]
        if payment_screenshot:
            # Submitted proof stays unconfirmed until an admin verifies it.
            order.payment_status = PaymentStatus.VERIFICATION_PENDING
            update_fields.append("payment_status")
        order.save(update_fields=update_fields)

        if payment_screenshot:
            from finance.models import OnlinePayment, OnlinePaymentPurpose

            request = self.context.get("request")
            OnlinePayment.objects.create(
                customer=order.customer,
                order=order,
                purpose=OnlinePaymentPurpose.ORDER,
                amount=payment_amount or order.total,
                screenshot=payment_screenshot,
                transaction_id=order.payment_transaction_id,
                submitted_by=request.user if request and request.user.is_authenticated else None,
            )

        return order


class RouteStopSerializer(serializers.ModelSerializer):
    customer_name = serializers.CharField(source="order.customer.name", read_only=True)
    customer_phone = serializers.CharField(
        source="order.customer.phone", read_only=True
    )
    customer_email = serializers.CharField(
        source="order.customer.email", read_only=True
    )
    customer_company = serializers.CharField(
        source="order.customer.company", read_only=True
    )
    customer_zone_name = serializers.CharField(
        source="order.customer.zone.name", read_only=True
    )
    address = serializers.CharField(source="order.delivery_address", read_only=True)
    order_status = serializers.SerializerMethodField()
    order_notes = serializers.CharField(source="order.delivery_notes", read_only=True)
    order_total = serializers.FloatField(source="order.total", read_only=True)
    delivered_at = serializers.DateTimeField(
        source="order.delivered_at", read_only=True
    )
    pod_image = serializers.SerializerMethodField()
    latitude = serializers.SerializerMethodField()
    longitude = serializers.SerializerMethodField()
    product_list = serializers.SerializerMethodField()
    subscription_details = serializers.SerializerMethodField()

    payment_method = serializers.CharField(
        source="order.payment_method", read_only=True
    )
    amount_collected = serializers.DecimalField(
        source="order.amount_collected", max_digits=10, decimal_places=2, read_only=True
    )
    payment_transaction_id = serializers.CharField(
        source="order.payment_transaction_id", read_only=True
    )
    payment_status = serializers.CharField(
        source="order.payment_status", read_only=True
    )

    is_new_customer = serializers.BooleanField(
        source="order.customer.is_new", read_only=True
    )

    bottles_to_deliver = serializers.SerializerMethodField()
    bottles_to_take_back = serializers.SerializerMethodField()

    class Meta:
        model = RouteStop
        fields = [
            "id",
            "sequence_number",
            "order",
            "customer_name",
            "customer_phone",
            "customer_email",
            "customer_company",
            "customer_zone_name",
            "is_new_customer",
            "address",
            "latitude",
            "longitude",
            "order_status",
            "order_notes",
            "order_total",
            "delivered_at",
            "pod_image",
            "product_list",
            "subscription_details",
            "payment_method",
            "amount_collected",
            "payment_transaction_id",
            "payment_status",
            "bottles_to_deliver",
            "bottles_to_take_back",
        ]


    def get_latitude(self, obj):
        loc = getattr(obj.order.customer, "location", None) if obj.order and obj.order.customer else None
        if not loc:
            import hashlib
            cust_id = str(obj.order.customer.id if obj.order and obj.order.customer else obj.id)
            h = int(hashlib.md5(cust_id.encode()).hexdigest(), 16)
            lat_offset = (((h % 1000) - 500) / 10000.0)
            return round(21.1458 + lat_offset, 6)
        if hasattr(loc, "y"):
            return loc.y
        if isinstance(loc, dict):
            val = loc.get("lat") or loc.get("latitude")
            if val is not None:
                return float(val)
        import hashlib
        cust_id = str(obj.order.customer.id if obj.order and obj.order.customer else obj.id)
        h = int(hashlib.md5(cust_id.encode()).hexdigest(), 16)
        lat_offset = (((h % 1000) - 500) / 10000.0)
        return round(21.1458 + lat_offset, 6)

    def get_longitude(self, obj):
        loc = getattr(obj.order.customer, "location", None) if obj.order and obj.order.customer else None
        if not loc:
            import hashlib
            cust_id = str(obj.order.customer.id if obj.order and obj.order.customer else obj.id)
            h = int(hashlib.md5(cust_id.encode()).hexdigest(), 16)
            lng_offset = ((((h // 1000) % 1000) - 500) / 10000.0)
            return round(79.0882 + lng_offset, 6)
        if hasattr(loc, "x"):
            return loc.x
        if isinstance(loc, dict):
            val = loc.get("lng") or loc.get("longitude") or loc.get("lon")
            if val is not None:
                return float(val)
        import hashlib
        cust_id = str(obj.order.customer.id if obj.order and obj.order.customer else obj.id)
        h = int(hashlib.md5(cust_id.encode()).hexdigest(), 16)
        lng_offset = ((((h // 1000) % 1000) - 500) / 10000.0)
        return round(79.0882 + lng_offset, 6)

    def get_pod_image(self, obj):
        request = self.context.get("request")
        if obj.order.pod_image and hasattr(obj.order.pod_image, "url"):
            if request:
                return request.build_absolute_uri(obj.order.pod_image.url)
            return obj.order.pod_image.url
        return None

    def get_product_list(self, obj):
        items = obj.order.items.all()
        return [
            {
                "product_id": str(item.product.id),
                "product_name": item.product.name,
                "quantity": item.quantity,
                "unit": item.product.unit,
                "unit_price": float(item.unit_price),
            }
            for item in items
        ]

    def get_subscription_details(self, obj):
        # 1. If today's order was generated from a subscription, show it directly
        sub = obj.order.subscription

        # 2. Fallback: If not linked but the customer has an active subscription, show it
        if not sub:
            from subscriptions.models import Subscription, SubscriptionStatus

            customer = obj.order.customer
            if customer and hasattr(customer, "_prefetched_objects_cache") and "subscriptions" in customer._prefetched_objects_cache:
                active_subs = [s for s in customer.subscriptions.all() if s.status == SubscriptionStatus.ACTIVE]
                sub = active_subs[0] if active_subs else None
            else:
                sub = Subscription.objects.filter(
                    customer=obj.order.customer, status=SubscriptionStatus.ACTIVE
                ).first()

        if sub:
            items = sub.items.all()
            return {
                "id": str(sub.id),
                "frequency": sub.get_frequency_display(),
                "is_paused": sub.is_paused,
                "special_instructions": sub.special_instructions,
                "items": [
                    {
                        "product_name": item.product.name,
                        "quantity": item.quantity,
                        "unit": item.product.unit,
                    }
                    for item in items
                ],
            }
        return None

    def get_order_status(self, obj):
        # If route is started/in progress, return 'in_transit' for active order statuses
        from orders.models import RouteStatus, OrderStatus

        status = obj.order.status
        if status == "in_progress":
            return "in_transit"
        if obj.route and (
            obj.route.status == RouteStatus.IN_PROGRESS
            or obj.route.status == "in_transit"
            or obj.route.started_at is not None
        ):
            if status in [
                OrderStatus.PENDING,
                OrderStatus.CONFIRMED,
                OrderStatus.DISPATCHED,
            ]:
                return "in_transit"
        return status

    def get_bottles_to_deliver(self, obj):
        from collections import defaultdict
        bottle_counts = defaultdict(int)
        bottle_names = {}
        bottle_volumes = {}
        for item in obj.order.items.all():
            product = item.product
            if product.is_returnable and product.bottle_type:
                bt = product.bottle_type
                bottle_counts[bt.id] += item.bottle_count
                bottle_names[bt.id] = bt.name
                bottle_volumes[bt.id] = bt.volume_ml
        
        return [
            {
                "bottle_type_id": str(bt_id),
                "bottle_type_name": bottle_names[bt_id],
                "quantity": qty,
                "value": 0.5 if bottle_volumes[bt_id] == 500 else (1.0 if bottle_volumes[bt_id] == 1000 else float(bottle_volumes[bt_id]) / 1000.0)
            }
            for bt_id, qty in bottle_counts.items()
        ]

    def get_bottles_to_take_back(self, obj):
        if not obj.order or not obj.order.customer:
            return []
        cust = obj.order.customer
        if hasattr(cust, "_prefetched_objects_cache") and "bottle_balances" in cust._prefetched_objects_cache:
            balances = cust.bottle_balances.all()
        else:
            balances = cust.bottle_balances.select_related("bottle_type")
        return [
            {
                "bottle_type_id": str(bal.bottle_type.id),
                "bottle_type_name": bal.bottle_type.name,
                "quantity": bal.balance,
                "value": 0.5 if bal.bottle_type.volume_ml == 500 else (1.0 if bal.bottle_type.volume_ml == 1000 else float(bal.bottle_type.volume_ml) / 1000.0)
            }
            for bal in balances
        ]



class RouteListSerializer(serializers.ModelSerializer):
    """Ultra-lightweight summary serializer for Route list views (used with ?summary=true)."""
    driver_name = serializers.CharField(source="driver.get_full_name", read_only=True)
    route_id = serializers.CharField(source="id", read_only=True)
    stops_count = serializers.IntegerField(read_only=True, default=0)
    total_stops = serializers.IntegerField(source="stops_count", read_only=True, default=0)
    status = serializers.SerializerMethodField()

    class Meta:
        model = Route
        fields = [
            "id",
            "route_id",
            "name",
            "delivery_date",
            "status",
            "is_completed",
            "is_locked",
            "driver",
            "driver_name",
            "stops_count",
            "total_stops",
            "created_at",
        ]

    def get_status(self, obj):
        if obj.status == "in_progress":
            return "in_transit"
        return obj.status


class RouteSerializer(serializers.ModelSerializer):
    stops = RouteStopSerializer(many=True, read_only=True)
    driver_name = serializers.CharField(source="driver.get_full_name", read_only=True)
    route_id = serializers.CharField(source="id", read_only=True)
    status = serializers.SerializerMethodField()
    stops_count = serializers.IntegerField(read_only=True, default=0)
    total_stops = serializers.IntegerField(source="stops_count", read_only=True, default=0)

    # Return geometry as GeoJSON
    route_geometry = serializers.SerializerMethodField()
    dispatch_bottles_1L = serializers.SerializerMethodField()
    dispatch_bottles_500ml = serializers.SerializerMethodField()
    empty_bottles_to_pick_1L = serializers.SerializerMethodField()
    empty_bottles_to_pick_500ml = serializers.SerializerMethodField()
    returned_bottles_1L = serializers.SerializerMethodField()
    returned_bottles_500ml = serializers.SerializerMethodField()

    additional_driver_names = serializers.SerializerMethodField()

    company_upi_id = serializers.SerializerMethodField()
    company_upi_name = serializers.SerializerMethodField()
    is_secured = serializers.SerializerMethodField()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from accounts.models import User

        self.fields["additional_drivers"] = serializers.PrimaryKeyRelatedField(
            many=True, queryset=User.objects.all(), required=False
        )

    def get_status(self, obj):
        if obj.status == "in_progress":
            return "in_transit"
        return obj.status

    def get_additional_driver_names(self, obj):
        return [
            drv.get_full_name() or drv.username for drv in obj.additional_drivers.all()
        ]

    def _get_admin_config(self):
        if not hasattr(self, "_cached_admin_config"):
            from administration.models import AdminConfiguration
            try:
                self._cached_admin_config = AdminConfiguration.get_solo()
            except Exception:
                self._cached_admin_config = None
        return self._cached_admin_config

    def get_company_upi_id(self, obj):
        cfg = self._get_admin_config()
        return cfg.company_upi_id if cfg else None

    def get_company_upi_name(self, obj):
        cfg = self._get_admin_config()
        return (cfg.company_upi_name or cfg.company_name) if cfg else None

    def get_is_secured(self, obj):
        if getattr(obj, "is_secured", False):
            return True
        cfg = self._get_admin_config()
        return cfg.is_secured if cfg else False

    class Meta:
        model = Route
        fields = [
            "id",
            "route_id",
            "name",
            "driver",
            "driver_name",
            "delivery_date",
            "status",
            "is_locked",
            "is_completed",
            "is_secured",
            "stops_count",
            "total_stops",
            "route_geometry",
            "stops",
            "dispatch_bottles_1L",
            "dispatch_bottles_500ml",
            "empty_bottles_to_pick_1L",
            "empty_bottles_to_pick_500ml",
            "returned_bottles_1L",
            "returned_bottles_500ml",
            "additional_drivers",
            "additional_driver_names",
            "company_upi_id",
            "company_upi_name",
            "actual_distance_km",
            "stoppage_duration_minutes",
            "actual_duration_minutes",
            "stoppage_history",
        ]

    def get_route_geometry(self, obj):
        # Avoid serializing massive LineStrings with millions of points in list views unless requested
        request = self.context.get("request")
        view = self.context.get("view")
        is_detail = view and getattr(view, "action", None) == "retrieve"
        req_params = getattr(request, "query_params", getattr(request, "GET", {})) if request else {}
        include_geom = req_params.get("include_geometry") == "true"
        if not is_detail and not include_geom:
            return None

        geom = getattr(obj, "geometry", None)
        if not geom:
            return None
        # Convert Point list to simple list of coords for frontend
        return [[p[0], p[1]] for p in geom.coords]

    def _get_bottle_stats(self, obj):
        if hasattr(obj, "_cached_bottle_stats"):
            return obj._cached_bottle_stats
        d_1L, d_500ml, p_1L, p_500ml = 0, 0, 0, 0
        try:
            for stop in obj.stops.all():
                if stop.order:
                    for item in stop.order.items.all():
                        prod = item.product
                        if prod and prod.bottle_type:
                            if prod.bottle_type.volume_ml == 1000:
                                d_1L += item.bottle_count
                            elif prod.bottle_type.volume_ml == 500:
                                d_500ml += item.bottle_count
                    cust = stop.order.customer
                    if cust:
                        if hasattr(cust, "_prefetched_objects_cache") and "bottle_balances" in cust._prefetched_objects_cache:
                            bals = cust.bottle_balances.all()
                        else:
                            bals = cust.bottle_balances.all()
                        for b in bals:
                            if b.bottle_type:
                                if b.bottle_type.volume_ml == 1000:
                                    p_1L += b.balance
                                elif b.bottle_type.volume_ml == 500:
                                    p_500ml += b.balance
        except Exception:
            pass
        stats = {
            "dispatch_1L": d_1L,
            "dispatch_500ml": d_500ml,
            "pick_1L": p_1L,
            "pick_500ml": p_500ml,
        }
        obj._cached_bottle_stats = stats
        return stats

    def get_dispatch_bottles_1L(self, obj):
        return self._get_bottle_stats(obj)["dispatch_1L"]

    def get_dispatch_bottles_500ml(self, obj):
        return self._get_bottle_stats(obj)["dispatch_500ml"]

    def get_empty_bottles_to_pick_1L(self, obj):
        return self._get_bottle_stats(obj)["pick_1L"]

    def get_empty_bottles_to_pick_500ml(self, obj):
        return self._get_bottle_stats(obj)["pick_500ml"]

    def _get_returned_bottles(self, obj):
        if hasattr(obj, "_cached_returned_bottles"):
            return obj._cached_returned_bottles
        counts = {1000: 0, 500: 0}
        try:
            from inventory.models import BottleTransaction, BottleTransactionType
            from django.db.models import Sum
            order_ids = [stop.order.id for stop in obj.stops.all() if stop.order]
            if order_ids:
                txs = (
                    BottleTransaction.objects.filter(
                        order_id__in=order_ids,
                        transaction_type=BottleTransactionType.RETURNED,
                    )
                    .values("bottle_type__volume_ml")
                    .annotate(total=Sum("quantity"))
                )
                for row in txs:
                    vol = row.get("bottle_type__volume_ml")
                    if vol in counts:
                        counts[vol] = row.get("total") or 0
        except Exception:
            pass
        obj._cached_returned_bottles = counts
        return counts

    def get_returned_bottles_1L(self, obj):
        return self._get_returned_bottles(obj).get(1000, 0)

    def get_returned_bottles_500ml(self, obj):
        return self._get_returned_bottles(obj).get(500, 0)

