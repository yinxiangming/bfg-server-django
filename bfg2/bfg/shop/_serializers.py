"""
BFG Shop Module Serializers

Serializers for shop module models
"""

from rest_framework import serializers
from decimal import Decimal
from pydantic import ValidationError as PydanticValidationError

from bfg.core.schema_convert import validation_error_to_message
from bfg.common.models import Media
from bfg.common.serializers import MediaLinkSerializer as BaseMediaLinkSerializer, media_file_url_for_serializer
from bfg.shop.models import (
    ProductCategory, ProductTag, Product, ProductVariant, VariantInventory,
    Cart, CartItem, Order, OrderCancellation, OrderItem, ProductReview, Store,
    SalesChannel, ProductChannelListing, ChannelCollection, Return, ReturnLineItem,
    SubscriptionPlan, Wishlist
)
from bfg.shop.schemas import (
    ProductCategoryRulesModel,
    prepare_category_rules_value,
)
from bfg.delivery.models import PackageTemplate
from bfg.delivery.models import Package


def order_cancellation_workflow(order):
    """Resolve the optional workflow row; missing legacy rows read as defaults."""
    try:
        return order.cancellation
    except OrderCancellation.DoesNotExist:
        return None


class ProductCategorySerializer(serializers.ModelSerializer):
    """Product category serializer"""
    children = serializers.SerializerMethodField()
    
    class Meta:
        model = ProductCategory
        fields = [
            'id', 'name', 'slug', 'description', 'parent',
            'icon', 'image', 'order', 'is_active', 'language', 'children',
            'rules', 'rule_match_type'
        ]
        read_only_fields = ['id']
    
    def get_children(self, obj):
        """Children, recursively. Inactive ones are included: this serializer is
        only ever used by the staff ProductCategoryViewSet, and filtering them
        out would drop a whole branch out of the admin tree the moment its
        parent was switched off."""
        children = obj.children.all().order_by('order', 'name')
        return ProductCategorySerializer(children, many=True).data

    def validate_rules(self, value):
        """Validate ProductCategory.rules JSON structure."""
        try:
            normalized = prepare_category_rules_value(value)
            ProductCategoryRulesModel.model_validate({'rules': normalized})
        except ValueError as exc:
            raise serializers.ValidationError(str(exc))
        except PydanticValidationError as exc:
            raise serializers.ValidationError(validation_error_to_message(exc))
        return normalized


class ProductTagSerializer(serializers.ModelSerializer):
    """Product tag serializer"""
    
    class Meta:
        model = ProductTag
        fields = ['id', 'name', 'slug', 'language']
        read_only_fields = ['id']


class MediaSerializer(serializers.ModelSerializer):
    """Independent Media serializer"""
    file = serializers.SerializerMethodField()
    
    class Meta:
        model = Media
        fields = ['id', 'workspace', 'file', 'external_url', 'media_type', 'alt_text', 'width', 'height', 'uploaded_by', 'created_at', 'updated_at']
        read_only_fields = ['id', 'created_at', 'updated_at']
    
    def get_file(self, obj):
        """Get full file URL from stored path (so seed_images/store/... is correct)."""
        request = self.context.get('request')
        return media_file_url_for_serializer(obj, request)


# Note: ProductMediaSerializer has been removed, use MediaLinkSerializer from bfg.common.serializers instead
# For Product-specific serialization, use BaseMediaLinkSerializer or create a custom serializer


class ProductVariantSerializer(serializers.ModelSerializer):
    """Product variant serializer"""
    available = serializers.SerializerMethodField()
    
    class Meta:
        model = ProductVariant
        fields = [
            'id', 'product', 'sku', 'name', 'options', 'price', 'compare_price',
            'stock_quantity', 'available', 'weight', 'is_active', 'order'
        ]
        read_only_fields = ['id']
    
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Set queryset for product field dynamically
        if self.context.get('request'):
            request = self.context['request']
            if hasattr(request, 'workspace'):
                from bfg.shop.models import Product
                self.fields['product'] = serializers.PrimaryKeyRelatedField(
                    queryset=Product.objects.filter(workspace=request.workspace),
                    required=True
                )
    
    def get_available(self, obj):
        """Get available quantity"""
        return obj.stock_quantity > 0
    
    def validate_price(self, value):
        """Validate price is non-negative"""
        from decimal import Decimal
        if value is not None:
            if isinstance(value, (int, float, str)):
                value = Decimal(str(value))
            if value < 0:
                raise serializers.ValidationError("Price cannot be negative")
            if value > 999999.99:
                raise serializers.ValidationError("Price cannot exceed 999999.99")
        return value
    
    def validate_compare_price(self, value):
        """Validate compare_price is non-negative"""
        from decimal import Decimal
        if value is not None:
            if isinstance(value, (int, float, str)):
                value = Decimal(str(value))
            if value < 0:
                raise serializers.ValidationError("Compare price cannot be negative")
        return value
    
    def validate_stock_quantity(self, value):
        """Validate stock_quantity is non-negative"""
        if value is not None and value < 0:
            raise serializers.ValidationError("Stock quantity cannot be negative")
        return value


class VariantInventorySerializer(serializers.ModelSerializer):
    """Variant inventory serializer"""
    variant_name = serializers.CharField(source='variant.name', read_only=True)
    variant_sku = serializers.CharField(source='variant.sku', read_only=True)
    warehouse_name = serializers.CharField(source='warehouse.name', read_only=True)
    
    class Meta:
        model = VariantInventory
        fields = [
            'id', 'variant', 'variant_name', 'variant_sku',
            'warehouse', 'warehouse_name', 'quantity', 'reserved', 'updated_at'
        ]
        read_only_fields = ['id', 'updated_at']
    
    def validate_quantity(self, value):
        """Validate quantity is non-negative"""
        if value < 0:
            raise serializers.ValidationError("Quantity cannot be negative")
        return value
    
    def validate_reserved(self, value):
        """Validate reserved is non-negative"""
        if value < 0:
            raise serializers.ValidationError("Reserved quantity cannot be negative")
        return value


class ProductPublicListSerializer(serializers.ModelSerializer):
    """Storefront-safe product list serializer.

    Excludes admin-only fields (``cost``, ``barcode``, ``track_inventory``,
    ``low_stock_threshold``, ``finance_code``). Inactive products are also
    filtered out at the queryset level by the public ProductViewSet.
    """
    primary_image = serializers.SerializerMethodField()
    category_names = serializers.SerializerMethodField()

    class Meta:
        model = Product
        fields = [
            'id', 'name', 'slug', 'sku', 'product_type', 'condition',
            'short_description', 'price', 'compare_price',
            'primary_image', 'category_names',
            'is_featured', 'stock_quantity', 'language',
        ]
        read_only_fields = fields

    def get_primary_image(self, obj):
        primary = obj.primary_image
        if primary and primary.media:
            request = self.context.get('request')
            return media_file_url_for_serializer(primary.media, request)
        return None

    def get_category_names(self, obj):
        return [cat.name for cat in obj.categories.all()]


class ProductPublicDetailSerializer(serializers.ModelSerializer):
    """Storefront-safe product detail serializer.

    Same exclusions as the list flavour, plus media + variants are presented
    via their public serializers.
    """
    media = BaseMediaLinkSerializer(many=True, read_only=True, source='media_links')
    variants = ProductVariantSerializer(many=True, read_only=True)
    categories = ProductCategorySerializer(many=True, read_only=True)
    tags = ProductTagSerializer(many=True, read_only=True)

    class Meta:
        model = Product
        fields = [
            'id', 'name', 'slug', 'sku', 'product_type', 'condition',
            'description', 'short_description',
            'price', 'compare_price',
            'is_subscription', 'subscription_plan',
            'categories', 'tags',
            'stock_quantity',
            'requires_shipping', 'weight',
            'meta_title', 'meta_description',
            'is_featured', 'language',
            'media', 'variants',
            'created_at', 'updated_at',
        ]
        read_only_fields = fields


class ProductListSerializer(serializers.ModelSerializer):
    """Product list serializer (concise)"""
    primary_image = serializers.SerializerMethodField()
    category_names = serializers.SerializerMethodField()
    finance_code_name = serializers.CharField(source='finance_code.name', read_only=True, allow_null=True)
    
    class Meta:
        model = Product
        fields = [
            'id', 'name', 'slug', 'sku', 'product_type', 'condition',
            'short_description', 'price', 'compare_price',
            'primary_image', 'category_names', 'finance_code', 'finance_code_name',
            'is_active', 'is_featured', 'stock_quantity', 'language'
        ]
        read_only_fields = ['id']
    
    def get_primary_image(self, obj):
        """Get primary product image URL (from stored path so seed_images/store/... is correct)."""
        primary = obj.primary_image
        if primary and primary.media:
            request = self.context.get('request')
            return media_file_url_for_serializer(primary.media, request)
        return None
    
    def get_category_names(self, obj):
        """Get category names"""
        return [cat.name for cat in obj.categories.all()]


class ProductDetailSerializer(serializers.ModelSerializer):
    """Product detail serializer (full)"""
    media = BaseMediaLinkSerializer(many=True, read_only=True, source='media_links')
    variants = ProductVariantSerializer(many=True, read_only=True)
    categories = ProductCategorySerializer(many=True, read_only=True)
    tags = ProductTagSerializer(many=True, read_only=True)
    
    # Finance code
    finance_code_id = serializers.IntegerField(write_only=True, required=False, allow_null=True)
    
    category_ids = serializers.ListField(
        child=serializers.IntegerField(),
        write_only=True,
        required=False
    )
    tag_ids = serializers.ListField(
        child=serializers.IntegerField(),
        write_only=True,
        required=False
    )
    tag_names = serializers.ListField(
        child=serializers.CharField(),
        write_only=True,
        required=False,
        help_text="List of tag names to create if they don't exist"
    )
    
    class Meta:
        model = Product
        fields = [
            'id', 'name', 'slug', 'sku', 'barcode', 'product_type', 'condition', 'description',
            'short_description', 'price', 'compare_price', 'cost',
            'is_subscription', 'subscription_plan', 'categories', 'category_ids',
            'tags', 'tag_ids', 'tag_names', 'finance_code', 'finance_code_id',
            'track_inventory', 'stock_quantity', 'low_stock_threshold',
            'requires_shipping', 'weight', 'meta_title', 'meta_description',
            'is_active', 'is_featured', 'language', 'media', 'variants',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']
    
    def validate_price(self, value):
        """Validate price is non-negative"""
        from decimal import Decimal
        if value is not None:
            if isinstance(value, (int, float, str)):
                value = Decimal(str(value))
            if value < 0:
                raise serializers.ValidationError("Price cannot be negative")
            if value > 999999.99:
                raise serializers.ValidationError("Price cannot exceed 999999.99")
        return value
    
    def validate_compare_price(self, value):
        """Validate compare_price is non-negative"""
        from decimal import Decimal
        if value is not None:
            if isinstance(value, (int, float, str)):
                value = Decimal(str(value))
            if value < 0:
                raise serializers.ValidationError("Compare price cannot be negative")
        return value
    
    def validate_cost(self, value):
        """Validate cost is non-negative"""
        from decimal import Decimal
        if value is not None:
            if isinstance(value, (int, float, str)):
                value = Decimal(str(value))
            if value < 0:
                raise serializers.ValidationError("Cost cannot be negative")
        return value
    
    def validate_stock_quantity(self, value):
        """Validate stock_quantity is non-negative"""
        if value is not None and value < 0:
            raise serializers.ValidationError("Stock quantity cannot be negative")
        return value
    
    def validate_low_stock_threshold(self, value):
        """Validate low_stock_threshold is non-negative"""
        if value is not None and value < 0:
            raise serializers.ValidationError("Low stock threshold cannot be negative")
        return value


class WarehouseBasicSerializer(serializers.ModelSerializer):
    """Basic warehouse serializer for Store"""
    class Meta:
        from bfg.delivery.models import Warehouse
        model = Warehouse
        fields = ['id', 'name', 'code']


class StoreSerializer(serializers.ModelSerializer):
    """Store serializer"""
    warehouses = WarehouseBasicSerializer(many=True, read_only=True)
    warehouse_ids = serializers.ListField(
        child=serializers.IntegerField(),
        write_only=True,
        required=False,
        help_text="List of warehouse IDs to associate with this store"
    )
    cancellation_reasons = serializers.ListField(
        child=serializers.CharField(max_length=160),
        required=False,
        write_only=True,
    )
    
    class Meta:
        model = Store
        fields = ['id', 'workspace', 'name', 'code', 'description', 'warehouses', 'warehouse_ids', 'cancellation_reasons', 'is_active', 'created_at', 'updated_at']
        read_only_fields = ['id', 'workspace', 'created_at', 'updated_at']
    
    def create(self, validated_data):
        warehouse_ids = validated_data.pop('warehouse_ids', [])
        cancellation_reasons = validated_data.pop('cancellation_reasons', [])
        validated_data['settings'] = {'cancellation_reasons': cancellation_reasons}
        store = Store.objects.create(**validated_data)
        if warehouse_ids:
            from bfg.delivery.models import Warehouse
            warehouses = Warehouse.objects.filter(id__in=warehouse_ids, workspace=store.workspace)
            store.warehouses.set(warehouses)
        return store
    
    def update(self, instance, validated_data):
        warehouse_ids = validated_data.pop('warehouse_ids', None)
        cancellation_reasons = validated_data.pop('cancellation_reasons', None)
        
        # Update basic fields
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()
        if cancellation_reasons is not None:
            settings = dict(instance.settings or {})
            settings['cancellation_reasons'] = list(dict.fromkeys(cancellation_reasons))
            instance.settings = settings
            instance.save(update_fields=['settings', 'updated_at'])
        
        # Update warehouses if provided
        if warehouse_ids is not None:
            from bfg.delivery.models import Warehouse
            warehouses = Warehouse.objects.filter(id__in=warehouse_ids, workspace=instance.workspace)
            instance.warehouses.set(warehouses)
        
        return instance

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data['cancellation_reasons'] = [
            str(reason).strip()
            for reason in (instance.settings or {}).get('cancellation_reasons', [])
            if str(reason).strip()
        ]
        return data


# ============================================================================
# New Model Serializers (Shopify-like Features)
# ============================================================================

class SalesChannelSerializer(serializers.ModelSerializer):
    """Sales channel serializer"""
    product_count = serializers.SerializerMethodField()
    
    class Meta:
        model = SalesChannel
        fields = [
            'id', 'name', 'code', 'channel_type', 'description',
            'config', 'is_active', 'is_default', 'product_count',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']
    
    def get_product_count(self, obj):
        """Get number of products in this channel"""
        return obj.product_listings.count()


class SubscriptionPlanSerializer(serializers.ModelSerializer):
    """Subscription plan serializer"""
    subscription_count = serializers.SerializerMethodField()
    
    class Meta:
        model = SubscriptionPlan
        fields = [
            'id', 'name', 'code', 'description', 'price', 'interval', 'interval_count',
            'trial_period_days', 'features', 'is_active', 'subscription_count',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']
    
    def get_subscription_count(self, obj):
        """Get number of active subscriptions"""
        return obj.subscriptions.filter(status__in=['active', 'trialing']).count()


class ProductChannelListingSerializer(serializers.ModelSerializer):
    """Product channel listing serializer"""
    product_name = serializers.CharField(source='product.name', read_only=True)
    channel_name = serializers.CharField(source='channel.name', read_only=True)
    
    class Meta:
        model = ProductChannelListing
        fields = [
            'id', 'product', 'product_name', 'channel', 'channel_name',
            'available_at', 'created_at'
        ]
        read_only_fields = ['id', 'created_at']


class ChannelCollectionSerializer(serializers.ModelSerializer):
    """Channel collection serializer"""
    category_name = serializers.CharField(source='category.name', read_only=True)
    channel_name = serializers.CharField(source='channel.name', read_only=True)
    
    class Meta:
        model = ChannelCollection
        fields = [
            'id', 'category', 'category_name', 'channel', 'channel_name',
            'available_at', 'created_at'
        ]
        read_only_fields = ['id', 'created_at']


class ReturnLineItemSerializer(serializers.ModelSerializer):
    """Return line item serializer"""
    return_request = serializers.IntegerField(write_only=True)
    product_name = serializers.CharField(source='order_item.product_name', read_only=True)
    product_price = serializers.DecimalField(source='order_item.price', max_digits=10, decimal_places=2, read_only=True)
    
    class Meta:
        model = ReturnLineItem
        fields = [
            'id', 'return_request', 'order_item', 'product_name', 'product_price',
            'quantity', 'reason', 'restock_action'
        ]
        read_only_fields = ['id']


class ReturnSerializer(serializers.ModelSerializer):
    """Return request serializer"""
    items = ReturnLineItemSerializer(many=True, read_only=True)
    customer_name = serializers.SerializerMethodField()
    order_number = serializers.CharField(source='order.order_number', read_only=True)
    
    class Meta:
        model = Return
        fields = [
            'id', 'order', 'order_number', 'customer', 'customer_name',
            'return_number', 'status', 'reason_category', 'customer_note',
            'admin_note', 'closed_at', 'approved_at', 'refunded_at', 'items',
            'created_at', 'updated_at'
        ]
        read_only_fields = [
            'id', 'customer', 'return_number', 'approved_at', 'refunded_at', 'created_at', 'updated_at'
        ]
    
    def get_customer_name(self, obj):
        """Get customer full name"""
        if obj.customer and obj.customer.user:
            return obj.customer.user.get_full_name()
        return None

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # Staff and customers share this serializer, and the shop's note is for staff.
        if not getattr(self.context.get('request'), 'is_staff_member', False):
            data.pop('admin_note', None)
        return data


class CartItemSerializer(serializers.ModelSerializer):
    """Cart item serializer"""
    product_name = serializers.CharField(source='product.name', read_only=True)
    product_slug = serializers.CharField(source='product.slug', read_only=True)
    variant_name = serializers.CharField(source='variant.name', read_only=True, allow_null=True)
    subtotal = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    
    class Meta:
        model = CartItem
        fields = [
            'id', 'product', 'product_name', 'product_slug',
            'variant', 'variant_name', 'quantity', 'price', 'subtotal'
        ]
        read_only_fields = ['id', 'price']
    
    def validate_quantity(self, value):
        """Validate quantity is positive"""
        if value is None:
            raise serializers.ValidationError("Quantity is required")
        if value <= 0:
            raise serializers.ValidationError("Quantity must be greater than 0")
        if value > 10000:  # Reasonable upper limit
            raise serializers.ValidationError("Quantity cannot exceed 10000")
        return value


class CartSerializer(serializers.ModelSerializer):
    """Cart serializer with items"""
    items = CartItemSerializer(many=True, read_only=True)
    total = serializers.SerializerMethodField()
    item_count = serializers.SerializerMethodField()
    
    class Meta:
        model = Cart
        fields = [
            'id', 'customer', 'items', 'total', 'item_count',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'customer', 'created_at', 'updated_at']
    
    def get_total(self, obj):
        """Calculate cart total"""
        return sum(item.subtotal for item in obj.items.all())
    
    def get_item_count(self, obj):
        """Get total item count"""
        return obj.items.count()


def order_attachment_links(order):
    """MediaLinks hanging off an Order — what the shopper uploaded against it.

    Order has no GenericRelation to MediaLink, so the content-type lookup is
    spelled out here rather than repeated at each call site.
    """
    from django.contrib.contenttypes.models import ContentType
    from bfg.common.models import MediaLink

    return MediaLink.objects.filter(
        content_type=ContentType.objects.get_for_model(Order),
        object_id=order.id,
    ).order_by('created_at')


def order_item_image_url(item, request):
    """First product image for an order line, or None.

    Walks the prefetched ``media_links`` in Python instead of calling
    ``Product.primary_image``: that property runs its own ``.filter()``,
    which bypasses the prefetch cache and would fire a query per line —
    on a 20-row order list that is a hundred extra round trips.
    """
    product = getattr(item, 'product', None)
    if product is None:
        return None
    images = [
        link for link in product.media_links.all()
        if link.media is not None and link.media.media_type == 'image'
    ]
    if not images:
        return None
    media = min(images, key=lambda link: link.position).media
    return media.external_url or media_file_url_for_serializer(media, request)


class OrderItemSerializer(serializers.ModelSerializer):
    """Order item serializer"""
    image = serializers.SerializerMethodField()
    
    class Meta:
        model = OrderItem
        fields = [
            'id', 'product', 'variant', 'product_name', 'variant_name',
            'sku', 'quantity', 'price', 'subtotal', 'image'
        ]
        read_only_fields = ['id', 'price', 'subtotal']

    def get_image(self, obj):
        """First product image, so the order page shows what was bought."""
        return order_item_image_url(obj, self.context.get('request'))

    def validate_quantity(self, value):
        """Validate quantity is positive"""
        if value is None:
            raise serializers.ValidationError("Quantity is required")
        if value <= 0:
            raise serializers.ValidationError("Quantity must be greater than 0")
        if value > 10000:  # Reasonable upper limit
            raise serializers.ValidationError("Quantity cannot exceed 10000")
        return value


class OrderListSerializer(serializers.ModelSerializer):
    """Order list serializer (concise)"""
    customer_name = serializers.CharField(source='customer.user.get_full_name', read_only=True)
    store_name = serializers.CharField(source='store.name', read_only=True)
    sales_channel_name = serializers.CharField(source='sales_channel.name', read_only=True, allow_null=True)
    item_count = serializers.SerializerMethodField()
    items = serializers.SerializerMethodField()
    customer_note = serializers.CharField(read_only=True, allow_blank=True)
    packages_count = serializers.SerializerMethodField()
    pickup_point_name = serializers.CharField(source='pickup_point.name', read_only=True, allow_null=True)
    # Annotated by OrderViewSet.get_queryset; the fallback keeps any other
    # caller of this serializer working, one query at a time.
    has_payment_proof = serializers.SerializerMethodField()
    created_at = serializers.DateTimeField(format='%Y-%m-%dT%H:%M:%S', read_only=True)
    currency_code = serializers.SerializerMethodField()
    cancellation_state = serializers.SerializerMethodField()
    
    class Meta:
        model = Order
        fields = [
            'id', 'order_number', 'customer', 'customer_name',
            'store', 'store_name', 'sales_channel', 'sales_channel_name',
            'status', 'payment_status', 'fulfillment_method',
            'pickup_point', 'pickup_point_name', 'pickup_code',
            'has_payment_proof',
            'total', 'currency_code', 'item_count', 'items', 'customer_note', 'packages_count',
            'cancellation_state', 'created_at'
        ]
        read_only_fields = [
            'id', 'order_number', 'status', 'payment_status',
            'cancellation_state', 'created_at',
        ]
    
    def get_item_count(self, obj):
        """Get order item count"""
        return obj.items.count()
    
    def get_has_payment_proof(self, obj):
        """Whether the shopper has attached anything to this order.

        A bank-transfer shopper uploads a screenshot and then waits for a human
        to look at it. Nothing in the list said so, so the only way to find
        those orders was to open them one by one.

        It deliberately does not touch `payment_status`: an uploaded screenshot
        is a claim, not a payment, and marking it `paid` would be the shop
        believing the claim on the shopper's word.
        """
        annotated = getattr(obj, 'has_payment_proof_flag', None)
        if annotated is not None:
            return bool(annotated)
        return order_attachment_links(obj).exists()

    def get_packages_count(self, obj):
        """Get order packages count for logistics column"""
        if hasattr(obj, 'packages'):
            return obj.packages.count()
        return 0
    
    def get_items(self, obj):
        """Brief item summary for list: name, quantity and a thumbnail."""
        request = self.context.get('request')
        return [
            {
                'product_name': item.product_name,
                'quantity': item.quantity,
                'image': order_item_image_url(item, request),
            }
            for item in obj.items.all()[:20]
        ]

    def get_currency_code(self, obj):
        payment = next((item for item in obj.payments.all() if item.currency_id), None)
        return payment.currency.code if payment else ''

    def get_cancellation_state(self, obj):
        cancellation = order_cancellation_workflow(obj)
        return cancellation.state if cancellation else 'none'

class OrderCreateSerializer(serializers.ModelSerializer):
    """Order create serializer (for direct order creation)"""
    customer_id = serializers.IntegerField(write_only=True, required=False)
    store_id = serializers.IntegerField(write_only=True, required=True)
    fulfillment_method = serializers.ChoiceField(choices=['shipping', 'pickup'], required=False, default='shipping')
    pickup_point_id = serializers.IntegerField(write_only=True, required=False, allow_null=True)
    shipping_address_id = serializers.IntegerField(write_only=True, required=False, allow_null=True)
    billing_address_id = serializers.IntegerField(write_only=True, required=False, allow_null=True)
    
    # Read fields for response
    id = serializers.IntegerField(read_only=True)
    order_number = serializers.CharField(read_only=True)
    customer = serializers.IntegerField(source='customer.id', read_only=True)
    store = serializers.IntegerField(source='store.id', read_only=True)
    
    # Security: All calculation fields must be read-only
    subtotal = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    shipping_cost = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    tax = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    discount = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    total = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    
    class Meta:
        model = Order
        fields = [
            'id', 'order_number', 'customer', 'customer_id', 'store', 'store_id',
            'fulfillment_method', 'pickup_point_id', 'pickup_code',
            'shipping_address_id', 'billing_address_id',
            'subtotal', 'shipping_cost', 'tax', 'discount', 'total',
            'status', 'payment_status', 'customer_note', 'admin_note',
            'created_at'
        ]
        read_only_fields = [
            'id', 'order_number', 'customer', 'store', 'created_at',
            'subtotal', 'shipping_cost', 'tax', 'discount', 'total',
            'status', 'payment_status',
        ]


class OrderDetailSerializer(serializers.ModelSerializer):
    """Order detail serializer (full)"""
    items = OrderItemSerializer(many=True, read_only=True)
    customer_name = serializers.CharField(source='customer.user.get_full_name', read_only=True)
    customer = serializers.SerializerMethodField()
    store_name = serializers.CharField(source='store.name', read_only=True)
    sales_channel_name = serializers.CharField(source='sales_channel.name', read_only=True, allow_null=True)
    fulfillment_method = serializers.CharField(read_only=True)
    pickup_point = serializers.SerializerMethodField()
    # Writable as `<fk>_id`, the same trick shipping_address_id uses: Django
    # exposes the column, so ModelSerializer.update() sets it directly.
    pickup_point_id = serializers.IntegerField(write_only=True, required=False, allow_null=True)
    shipping_address = serializers.SerializerMethodField()
    billing_address = serializers.SerializerMethodField()
    shipping_address_id = serializers.IntegerField(write_only=True, required=False, allow_null=True)
    billing_address_id = serializers.IntegerField(write_only=True, required=False, allow_null=True)
    invoices = serializers.SerializerMethodField()
    payments = serializers.SerializerMethodField()
    activities = serializers.SerializerMethodField()
    packages = serializers.SerializerMethodField()
    attachments = serializers.SerializerMethodField()
    freight_service = serializers.SerializerMethodField()
    currency_code = serializers.SerializerMethodField()
    cancellation_reason = serializers.SerializerMethodField()
    cancellation_state = serializers.SerializerMethodField()
    carrier_intercept_reference = serializers.SerializerMethodField()
    
    class Meta:
        model = Order
        fields = [
            'id', 'order_number', 'customer', 'customer_name',
            'store', 'store_name', 'sales_channel', 'sales_channel_name',
            'fulfillment_method', 'pickup_point', 'pickup_point_id', 'pickup_code',
            'status', 'payment_status',
            'subtotal', 'shipping_cost', 'tax', 'discount', 'total', 'currency_code',
            'shipping_address', 'billing_address', 'shipping_address_id', 'billing_address_id',
            'customer_note', 'admin_note', 'items', 'packages', 'invoices', 'payments', 'activities',
            'attachments', 'freight_service', 'cancellation_reason', 'cancellation_state',
            'cancellation_requested_at', 'warehouse_stopped_at', 'carrier_intercepted_at',
            'carrier_intercept_reference',
            'created_at', 'updated_at',
            'paid_at', 'shipped_at', 'delivered_at'
        ]
        read_only_fields = [
            'id', 'order_number', 'created_at', 'updated_at',
            'status', 'payment_status', 'paid_at', 'shipped_at', 'delivered_at',
            'cancellation_reason', 'cancellation_state',
            'cancellation_requested_at', 'warehouse_stopped_at',
            'carrier_intercepted_at', 'carrier_intercept_reference',
        ]
    
    def get_attachments(self, obj):
        """Files the shopper attached — a payment screenshot, all but always.

        Stored as sensitive media in a private bucket, so each one is handed
        over as a short-lived signed URL rather than a public path. Staff could
        not see them at all before: the upload endpoint lives on the storefront
        viewset, scoped to the shopper who owns the order.
        """
        from bfg.common.serializers import signed_media_url

        request = self.context.get('request')
        return [
            {
                'id': link.id,
                'media_id': link.media_id,
                'url': signed_media_url(link.media, request),
                'kind': link.description or '',
                'created_at': link.created_at.isoformat() if link.created_at else None,
            }
            for link in order_attachment_links(obj).select_related('media')
        ]

    def get_cancellation_reason(self, obj):
        cancellation = order_cancellation_workflow(obj)
        return cancellation.reason if cancellation else ''

    def get_cancellation_state(self, obj):
        cancellation = order_cancellation_workflow(obj)
        return cancellation.state if cancellation else 'none'

    def get_carrier_intercept_reference(self, obj):
        cancellation = order_cancellation_workflow(obj)
        return cancellation.carrier_intercept_reference if cancellation else ''

    def get_pickup_point(self, obj):
        """Where the customer collects, flattened for the order page."""
        point = obj.pickup_point
        if point is None:
            return None
        return {
            'id': point.id,
            'name': point.name,
            'code': point.code,
            'address': point.full_address,
            'phone': point.phone,
            'instructions': point.instructions,
            'latitude': point.latitude,
            'longitude': point.longitude,
            'fee': point.fee,
        }

    def get_customer(self, obj):
        """Get customer details"""
        if obj.customer:
            from bfg.common.serializers import CustomerDetailSerializer
            return CustomerDetailSerializer(obj.customer).data
        return None
    
    def get_shipping_address(self, obj):
        """Get shipping address details"""
        if obj.shipping_address:
            from bfg.common.serializers import AddressSerializer
            return AddressSerializer(obj.shipping_address).data
        return None
    
    def get_billing_address(self, obj):
        """Get billing address details"""
        if obj.billing_address:
            from bfg.common.serializers import AddressSerializer
            return AddressSerializer(obj.billing_address).data
        return None
    
    def get_invoices(self, obj):
        """Get invoices for this order"""
        from bfg.finance.serializers import InvoiceDetailSerializer
        invoices = obj.invoices.all().prefetch_related('items')
        return InvoiceDetailSerializer(invoices, many=True, context=self.context).data
    
    def get_payments(self, obj):
        """Get payments for this order"""
        from bfg.finance.serializers import PaymentSerializer
        payments = obj.payments.all()
        return PaymentSerializer(payments, many=True, context=self.context).data

    def get_currency_code(self, obj):
        payment = next((item for item in obj.payments.all() if item.currency_id), None)
        return payment.currency.code if payment else ''
    
    def get_packages(self, obj):
        """Get packages for this order (from delivery.Package)"""
        packages = obj.packages.select_related('template').all()
        return [
            {
                'id': pkg.id,
                'order': pkg.order.id if pkg.order else None,
                'package_number': pkg.package_number,
                'template': pkg.template.id if pkg.template else None,
                'template_name': pkg.template.name if pkg.template else None,
                'length': float(pkg.length) if pkg.length else 0,
                'width': float(pkg.width) if pkg.width else 0,
                'height': float(pkg.height) if pkg.height else 0,
                'weight': float(pkg.weight) if pkg.weight else 0,
                'quantity': pkg.pieces or 1,
                'volumetric_weight': float(pkg.volumetric_weight),
                'billing_weight': float(pkg.billing_weight),
                'total_billing_weight': float(pkg.total_billing_weight),
                'description': pkg.description,
                'notes': pkg.notes,
            }
            for pkg in packages
        ]
    
    def get_activities(self, obj):
        """Get order activity history from AuditLog with actor (who did it)"""
        from django.contrib.contenttypes.models import ContentType
        from bfg.common.models import AuditLog
        
        content_type = ContentType.objects.get_for_model(Order)
        audit_logs = AuditLog.objects.filter(
            workspace=obj.workspace,
            content_type=content_type,
            object_id=obj.id
        ).select_related('user').order_by('created_at')
        
        activities = []
        for log in audit_logs:
            # Actor display: user full name or email, or "System"
            actor_display = ''
            if log.user:
                name = (getattr(log.user, 'get_full_name', lambda: None)() or '').strip()
                actor_display = name or getattr(log.user, 'email', None) or getattr(log.user, 'username', None) or str(log.user)
            if not actor_display:
                actor_display = 'System'
            
            # Determine color based on action and status changes
            color = 'primary'
            if log.action == 'create':
                color = 'primary'
            elif log.action == 'update':
                if log.changes and 'status' in log.changes:
                    new_status = log.changes['status'].get('new', '')
                    if new_status == 'delivered':
                        color = 'success'
                    elif new_status == 'cancelled':
                        color = 'error'
            elif log.action == 'delete':
                color = 'error'
            
            activities.append({
                'id': log.id,
                'title': log.description or f"Order {log.action}",
                'description': log.description or '',
                'time': log.created_at.isoformat(),
                'action': log.action,
                'color': color,
                'actor': actor_display,
            })
        
        return activities
    
    def get_freight_service(self, obj):
        """Get freight service information"""
        if obj.freight_service:
            return {
                'id': obj.freight_service.id,
                'name': obj.freight_service.name,
                'code': obj.freight_service.code,
                'carrier_name': obj.freight_service.carrier.name if obj.freight_service.carrier else None,
                'estimated_days_min': obj.freight_service.estimated_days_min,
                'estimated_days_max': obj.freight_service.estimated_days_max,
            }
        return None


class ProductReviewSerializer(serializers.ModelSerializer):
    """Product review serializer"""
    customer_name = serializers.CharField(source='customer.user.get_full_name', read_only=True)
    product_name = serializers.CharField(source='product.name', read_only=True)

    class Meta:
        model = ProductReview
        fields = [
            'id', 'product', 'product_name', 'customer', 'customer_name', 'rating',
            'title', 'comment', 'images', 'is_verified_purchase', 'is_approved',
            'helpful_count', 'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'customer', 'is_verified_purchase', 'helpful_count', 'created_at', 'updated_at']
    
    def validate_rating(self, value):
        """Validate rating is between 1-5"""
        if value < 1 or value > 5:
            raise serializers.ValidationError('Rating must be between 1 and 5')
        return value


class WishlistSerializer(serializers.ModelSerializer):
    """Wishlist entry serializer for admin"""
    customer_name = serializers.CharField(source='customer.user.email', read_only=True)
    product_name = serializers.CharField(source='product.name', read_only=True)

    class Meta:
        model = Wishlist
        fields = ['id', 'workspace', 'customer', 'customer_name', 'product', 'product_name', 'created_at']
        read_only_fields = ['id', 'workspace', 'created_at']


# ============================================================================
# Package Template & Order Package Serializers
# ============================================================================

class OrderPackageSerializer(serializers.ModelSerializer):
    """Serializer for Package when used with Order (order fulfillment)"""
    template_name = serializers.CharField(source='template.name', read_only=True, allow_null=True)
    volumetric_weight = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    billing_weight = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    total_billing_weight = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    quantity = serializers.IntegerField(source='pieces', read_only=True)
    photos = serializers.SerializerMethodField()
    
    class Meta:
        model = Package
        fields = [
            'id', 'order', 'consignment', 'template', 'template_name', 'package_number',
            'length', 'width', 'height', 'weight', 'quantity',
            'volumetric_weight', 'billing_weight', 'total_billing_weight',
            'description', 'notes', 'photos',
            'created_at'
        ]

    def get_photos(self, obj):
        from django.contrib.contenttypes.models import ContentType
        from bfg.common.models import MediaLink
        from bfg.common.serializers import signed_media_url

        request = self.context.get('request')
        links = MediaLink.objects.filter(
            content_type=ContentType.objects.get_for_model(obj),
            object_id=obj.pk,
            description='package_photo',
        ).select_related('media').order_by('position', 'created_at')
        return [
            {'id': link.media_id, 'url': signed_media_url(link.media, request)}
            for link in links
        ]
        read_only_fields = [
            'id', 'consignment', 'volumetric_weight', 'billing_weight',
            'total_billing_weight', 'created_at'
        ]


class OrderPackageCreateSerializer(serializers.ModelSerializer):
    """Serializer for creating order packages with template support"""
    quantity = serializers.IntegerField(source='pieces', default=1)
    package_number = serializers.CharField(required=False, allow_blank=True)
    
    class Meta:
        model = Package
        fields = [
            'template', 'package_number', 'length', 'width', 'height', 
            'weight', 'quantity', 'description', 'notes'
        ]
    
    def validate(self, attrs):
        """Validate and copy dimensions from template if provided"""
        template = attrs.get('template')
        
        # If template provided and dimensions not specified, copy from template
        if template:
            if 'length' not in attrs or attrs.get('length') is None:
                attrs['length'] = template.length
            if 'width' not in attrs or attrs.get('width') is None:
                attrs['width'] = template.width
            if 'height' not in attrs or attrs.get('height') is None:
                attrs['height'] = template.height
        
        return attrs
