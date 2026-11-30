# -*- coding: utf-8 -*-
from django.db import models
from django.conf import settings
from django.utils.translation import gettext_lazy as _
from django.utils import timezone
from decimal import Decimal

from bfg.common.managers import TenantScopedModel

CANCELLATION_AUDIT_KEY = 'fulfillment_cancellation'


class Order(TenantScopedModel):
    """Customer order."""
    STATUS_CHOICES = (
        ('pending', _('Pending')),
        ('processing', _('Processing')),
        ('shipped', _('Shipped')),
        # A collection order used to borrow `shipped` to mean "waiting at the
        # counter", which four separate screens then had to relabel. It gets its
        # own word instead. `delivered` still ends both journeys: it means the
        # customer has the goods, however they came by them.
        ('ready_for_pickup', _('Ready for Pickup')),
        ('delivered', _('Delivered')),
        ('cancelled', _('Cancelled')),
        ('refunded', _('Refunded')),
    )
    
    PAYMENT_STATUS_CHOICES = (
        ('pending', _('Pending')),
        ('paid', _('Paid')),
        ('failed', _('Failed')),
        ('refunded', _('Refunded')),
    )

    workspace = models.ForeignKey('common.Workspace', on_delete=models.CASCADE, related_name='orders')
    customer = models.ForeignKey('common.Customer', on_delete=models.PROTECT, related_name='orders')
    store = models.ForeignKey('shop.Store', on_delete=models.PROTECT, related_name='orders')
    sales_channel = models.ForeignKey(
        'shop.SalesChannel',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='orders',
        help_text="Sales channel where the order was placed"
    )
    
    coupon = models.ForeignKey(
        'marketing.Coupon',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='orders',
        help_text=_("Coupon used for this order")
    )
    
    freight_service = models.ForeignKey(
        'delivery.FreightService',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='orders',
        help_text=_("Freight service used for shipping this order")
    )

    FULFILLMENT_METHOD_CHOICES = (
        ('shipping', _('Shipping')),
        ('pickup', _('Pickup')),
    )
    fulfillment_method = models.CharField(
        _("Fulfillment Method"),
        max_length=20,
        choices=FULFILLMENT_METHOD_CHOICES,
        default='shipping'
    )

    pickup_point = models.ForeignKey(
        'delivery.PickupPoint',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='orders',
        help_text=_("Where the customer collects this order. Required when fulfillment_method is 'pickup'."),
    )
    pickup_code = models.CharField(
        _("Pickup Code"),
        max_length=64,
        blank=True,
        help_text=_(
            "Whatever the customer quotes on collection: a locker PIN handed to us by the "
            "provider, or a code we generated for the counter to check. One field on purpose "
            "— shops use one or the other, never both."
        ),
    )
    
    # Order Info
    # Unique within a workspace (see Meta.constraints), not across the table:
    # each shop numbers its own orders, so two shops may hold the same number.
    order_number = models.CharField(_("Order Number"), max_length=50)
    
    # Status
    status = models.CharField(_("Status"), max_length=20, choices=STATUS_CHOICES, default='pending')
    payment_status = models.CharField(_("Payment Status"), max_length=20, choices=PAYMENT_STATUS_CHOICES, default='pending')
    
    STOCK_DEDUCTION_EVENTS = (
        ('order_created', _('Order created')),
        ('payment_confirmed', _('Payment confirmed')),
    )
    stock_deduction_event = models.CharField(max_length=24, choices=STOCK_DEDUCTION_EVENTS, default='payment_confirmed')
    stock_deducted_at = models.DateTimeField(null=True, blank=True)
    stock_error = models.CharField(max_length=255, blank=True)
    stock_reservations_managed = models.BooleanField(default=True)

    # Amounts
    subtotal = models.DecimalField(_("Subtotal"), max_digits=10, decimal_places=2)
    shipping_cost = models.DecimalField(_("Shipping Cost"), max_digits=10, decimal_places=2, default=Decimal('0'))
    tax = models.DecimalField(_("Tax"), max_digits=10, decimal_places=2, default=Decimal('0'))
    discount = models.DecimalField(_("Discount"), max_digits=10, decimal_places=2, default=Decimal('0'))
    total = models.DecimalField(_("Total"), max_digits=10, decimal_places=2)
    
    # Addresses
    shipping_address = models.ForeignKey('common.Address', on_delete=models.PROTECT, related_name='shipping_orders', null=True, blank=True)
    billing_address = models.ForeignKey('common.Address', on_delete=models.PROTECT, related_name='billing_orders', null=True, blank=True)
    
    # Notes
    customer_note = models.TextField(_("Customer Note"), blank=True)
    admin_note = models.TextField(_("Admin Note"), blank=True)

    # Timestamps
    created_at = models.DateTimeField(_("Created At"), default=timezone.now)
    updated_at = models.DateTimeField(_("Updated At"), auto_now=True)
    paid_at = models.DateTimeField(_("Paid At"), null=True, blank=True)
    shipped_at = models.DateTimeField(_("Shipped At"), null=True, blank=True)
    delivered_at = models.DateTimeField(_("Delivered At"), null=True, blank=True)
    
    class Meta:
        verbose_name = _("Order")
        verbose_name_plural = _("Orders")
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['workspace', '-created_at']),
            models.Index(fields=['customer', '-created_at']),
            models.Index(fields=['store', '-created_at']),
            models.Index(fields=['order_number']),
            models.Index(fields=['status']),
            models.Index(fields=['sales_channel']),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['workspace', 'order_number'],
                name='shop_order_workspace_order_number_uniq',
            ),
        ]
        # Phase-0 PR-06: keep reverse FK / migration access unscoped.
        base_manager_name = 'all_objects'

    def _cancellation_audit_entry(self, event):
        """Resolve workflow actor/time from the immutable audit trail."""
        cache = getattr(self, '_cancellation_audit_entries', None)
        if cache is None:
            from django.contrib.contenttypes.models import ContentType
            from bfg.common.models import AuditLog

            cache = {}
            logs = AuditLog.objects.filter(
                workspace=self.workspace,
                content_type=ContentType.objects.get_for_model(type(self)),
                object_id=self.pk,
            ).select_related('user').order_by('created_at', 'pk')
            for log in logs:
                payload = (log.changes or {}).get(CANCELLATION_AUDIT_KEY)
                if isinstance(payload, dict) and payload.get('event'):
                    cache.setdefault(payload['event'], log)
            self._cancellation_audit_entries = cache
        return cache.get(event)

    def _cancellation_audit_time(self, event):
        log = self._cancellation_audit_entry(event)
        return log.created_at if log else None

    def _cancellation_audit_user(self, event):
        log = self._cancellation_audit_entry(event)
        return log.user if log else None

    @property
    def cancellation_requested_at(self):
        return self._cancellation_audit_time('requested')

    @property
    def cancellation_requested_by(self):
        return self._cancellation_audit_user('requested')

    @property
    def warehouse_stopped_at(self):
        return self._cancellation_audit_time('warehouse_stopped')

    @property
    def warehouse_stopped_by(self):
        return self._cancellation_audit_user('warehouse_stopped')

    @property
    def carrier_intercepted_at(self):
        return self._cancellation_audit_time('carrier_intercepted')

    @property
    def carrier_intercepted_by(self):
        return self._cancellation_audit_user('carrier_intercepted')
    
    def __str__(self):
        return f"Order {self.order_number}"


class OrderCancellation(TenantScopedModel):
    """Fulfilment workflow state for an order cancellation."""

    STATE_CHOICES = (
        ('none', _('Not cancelled')),
        ('cancelled_before_fulfillment', _('Cancelled before fulfillment')),
        ('warehouse_stop_requested', _('Waiting for warehouse stop confirmation')),
        ('warehouse_stopped', _('Stopped by warehouse')),
        ('carrier_intercept_required', _('Carrier intercept required')),
        ('carrier_intercepted', _('Carrier interception confirmed')),
    )

    workspace = models.ForeignKey(
        'common.Workspace', on_delete=models.CASCADE, related_name='order_cancellations',
    )
    order = models.OneToOneField(
        Order, on_delete=models.CASCADE, related_name='cancellation',
    )
    reason = models.TextField(_("Cancellation Reason"), blank=True)
    state = models.CharField(
        _("Cancellation Fulfillment State"), max_length=40, choices=STATE_CHOICES,
    )
    carrier_intercept_reference = models.CharField(max_length=160, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=['workspace', 'state']),
        ]
        base_manager_name = 'all_objects'

    def __str__(self):
        return f"Cancellation for {self.order.order_number}"


class OrderItem(models.Model):
    """Order line item."""
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name='items')
    product = models.ForeignKey('shop.Product', on_delete=models.PROTECT)
    variant = models.ForeignKey('shop.ProductVariant', null=True, blank=True, on_delete=models.PROTECT)
    
    # Product snapshot at time of order
    product_name = models.CharField(_("Product Name"), max_length=255)
    variant_name = models.CharField(_("Variant Name"), max_length=255, blank=True)
    sku = models.CharField(_("SKU"), max_length=100, blank=True)
    
    quantity = models.PositiveIntegerField(_("Quantity"))
    price = models.DecimalField(_("Price"), max_digits=10, decimal_places=2)
    subtotal = models.DecimalField(_("Subtotal"), max_digits=10, decimal_places=2)
    
    class Meta:
        verbose_name = _("Order Item")
        verbose_name_plural = _("Order Items")
    
    def __str__(self):
        return f"{self.product_name} x {self.quantity}"
