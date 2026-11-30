"""
Cart and Order ViewSets
"""
from datetime import date, timedelta

from django.contrib.contenttypes.models import ContentType
from django.db import models, transaction
from django.db.models import Count, Exists, OuterRef, Sum
from django.db.models.functions import TruncDate
from django.utils import timezone
from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated, AllowAny

from bfg.core.permissions import IsWorkspaceAdmin, IsWorkspaceStaff, CanManagePayments
from bfg.core.read_only import exempt_from_read_only
from rest_framework.exceptions import PermissionDenied, ValidationError as APIValidationError
from decimal import Decimal

from bfg.common.models import Customer, Address, MediaLink
from bfg.shop.models import (
    Cart, CartItem, Order, OrderCancellation, OrderItem, Product, ProductVariant, Store,
)
from bfg.delivery.models import Consignment, FreightState, PackageTemplate
from bfg.delivery.models import Package
from bfg.shop.serializers import (
    CartSerializer, OrderListSerializer, OrderDetailSerializer, OrderCreateSerializer,
    OrderPackageSerializer, OrderPackageCreateSerializer
)
from bfg.shop.services import CartService, OrderService


class CartViewSet(viewsets.ModelViewSet):
    """
    Shopping cart ViewSet
    
    Supports both authenticated and anonymous (guest) users
    Anonymous carts are tracked by session_key, merged on login
    """
    serializer_class = CartSerializer
    http_method_names = ['get', 'post', 'delete']
    
    def get_permissions(self):
        """Allow anonymous access for cart operations"""
        return [AllowAny()]
    
    def get_queryset(self):
        """Get cart for current user"""
        user = self.request.user
        workspace = self.request.workspace
        
        if user.is_authenticated:
            customer, _ = Customer.objects.get_or_create(
                user=user,
                workspace=workspace,
                defaults={'is_active': True}
            )
            return Cart.objects.filter(workspace=workspace, customer=customer).prefetch_related('items__product', 'items__variant')
        else:
            session_key = self.request.session.session_key
            if session_key:
                return Cart.objects.filter(workspace=workspace, session_key=session_key, customer__isnull=True).prefetch_related('items__product', 'items__variant')
            return Cart.objects.none()
    
    def perform_create(self, serializer):
        """Create cart with workspace and customer/session"""
        user = self.request.user
        workspace = self.request.workspace
        
        if user.is_authenticated:
            customer, _ = Customer.objects.get_or_create(
                user=user,
                workspace=workspace,
                defaults={'is_active': True}
            )
            serializer.save(workspace=workspace, customer=customer)
        else:
            if not self.request.session.session_key:
                self.request.session.create()
            serializer.save(workspace=workspace, session_key=self.request.session.session_key)
    
    def _get_or_create_cart(self):
        """Helper to get or create cart for current user/session"""
        service = CartService(
            workspace=self.request.workspace,
            user=self.request.user if self.request.user.is_authenticated else None
        )
        
        if self.request.user.is_authenticated:
            customer, _ = Customer.objects.get_or_create(
                workspace=self.request.workspace,
                user=self.request.user,
                defaults={'is_active': True}
            )
            
            session_key = self.request.session.session_key
            if session_key:
                cart = service.merge_guest_cart_to_customer(session_key, customer)
            else:
                cart = service.get_or_create_cart(customer)
        else:
            if not self.request.session.session_key:
                self.request.session.create()
            
            session_key = self.request.session.session_key
            cart = service.get_or_create_guest_cart(session_key)
        
        return cart
    
    @action(detail=False, methods=['get'])
    def current(self, request):
        """Get or create current user's cart (works for both auth and anonymous)"""
        cart = self._get_or_create_cart()
        serializer = self.get_serializer(cart)
        return Response(serializer.data)
    
    @action(detail=False, methods=['post'])
    def add_item(self, request):
        """Add item to current user's cart"""
        cart = self._get_or_create_cart()
        
        service = CartService(
            workspace=request.workspace,
            user=request.user if request.user.is_authenticated else None
        )
        
        product_id = request.data.get('product')
        variant_id = request.data.get('variant')
        quantity = request.data.get('quantity', 1)
        
        # Validate quantity
        try:
            quantity = int(quantity)
            if quantity <= 0:
                return Response(
                    {'detail': 'Quantity must be greater than 0'},
                    status=status.HTTP_400_BAD_REQUEST
                )
            if quantity > 10000:
                return Response(
                    {'detail': 'Quantity cannot exceed 10000'},
                    status=status.HTTP_400_BAD_REQUEST
                )
        except (ValueError, TypeError):
            return Response(
                {'detail': 'Quantity must be a valid integer'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        if not product_id:
            return Response(
                {'detail': 'Product is required'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        try:
            product = Product.objects.get(id=product_id, workspace=request.workspace)
            variant = ProductVariant.objects.get(id=variant_id, product=product) if variant_id else None
            
            service.add_to_cart(cart, product, quantity, variant)
            
            serializer = self.get_serializer(cart)
            return Response(serializer.data)
        except Product.DoesNotExist:
            return Response(
                {'detail': 'Product not found'},
                status=status.HTTP_404_NOT_FOUND
            )
        except ProductVariant.DoesNotExist:
            return Response(
                {'detail': 'Product variant not found'},
                status=status.HTTP_404_NOT_FOUND
            )
    
    @action(detail=False, methods=['post'])
    def update_item(self, request):
        """Update cart item quantity"""
        cart = self._get_or_create_cart()
        
        service = CartService(
            workspace=request.workspace,
            user=request.user if request.user.is_authenticated else None
        )
        
        item_id = request.data.get('item_id')
        quantity = request.data.get('quantity')
        
        if not item_id or quantity is None:
            return Response(
                {'detail': 'item_id and quantity are required'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # Validate quantity
        try:
            quantity = int(quantity)
            if quantity <= 0:
                return Response(
                    {'detail': 'Quantity must be greater than 0'},
                    status=status.HTTP_400_BAD_REQUEST
                )
            if quantity > 10000:
                return Response(
                    {'detail': 'Quantity cannot exceed 10000'},
                    status=status.HTTP_400_BAD_REQUEST
                )
        except (ValueError, TypeError):
            return Response(
                {'detail': 'Quantity must be a valid integer'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        try:
            cart_item = CartItem.objects.get(id=item_id, cart=cart)
            service.update_cart_item_quantity(cart_item, quantity)
            
            serializer = self.get_serializer(cart)
            return Response(serializer.data)
        except CartItem.DoesNotExist:
            return Response(
                {'detail': 'Cart item not found'},
                status=status.HTTP_404_NOT_FOUND
            )
    
    @action(detail=False, methods=['post'])
    def remove_item(self, request):
        """Remove item from cart"""
        cart = self._get_or_create_cart()
        
        service = CartService(
            workspace=request.workspace,
            user=request.user if request.user.is_authenticated else None
        )
        
        item_id = request.data.get('item_id')
        if not item_id:
            return Response(
                {'detail': 'item_id is required'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        try:
            cart_item = CartItem.objects.get(id=item_id, cart=cart)
            service.remove_from_cart(cart_item)
            
            serializer = self.get_serializer(cart)
            return Response(serializer.data)
        except CartItem.DoesNotExist:
            return Response(
                {'detail': 'Cart item not found'},
                status=status.HTTP_404_NOT_FOUND
            )
    
    @action(detail=False, methods=['post'])
    def clear(self, request):
        """Clear cart"""
        cart = self._get_or_create_cart()
        
        service = CartService(
            workspace=request.workspace,
            user=request.user if request.user.is_authenticated else None
        )
        
        service.clear_cart(cart)
        
        serializer = self.get_serializer(cart)
        return Response(serializer.data)
    
    @action(detail=False, methods=['post'])
    def checkout(self, request):
        """Checkout - requires authentication"""
        if not request.user.is_authenticated:
            return Response(
                {
                    'detail': 'Please login or register to complete checkout',
                    'login_required': True
                },
                status=status.HTTP_401_UNAUTHORIZED
            )
        
        cart = self._get_or_create_cart()
        
        if not cart.items.exists():
            return Response(
                {'detail': 'Cart is empty'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        store_id = request.data.get('store')
        fulfillment_method = request.data.get('fulfillment_method', 'shipping')
        pickup_point_id = request.data.get('pickup_point')
        shipping_address_id = request.data.get('shipping_address')
        billing_address_id = request.data.get('billing_address')
        coupon_code = request.data.get('coupon_code')
        gift_card_code = request.data.get('gift_card_code')
        
        if not store_id:
            return Response(
                {'detail': 'store is required'},
                status=status.HTTP_400_BAD_REQUEST
            )
        if fulfillment_method == 'shipping' and not shipping_address_id:
            return Response(
                {'detail': 'shipping_address is required for shipping orders'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        try:
            store = Store.objects.get(id=store_id, workspace=request.workspace)
            shipping_address = None
            billing_address = None
            
            if shipping_address_id:
                shipping_address = Address.objects.get(
                    id=shipping_address_id,
                    workspace=request.workspace,
                )
            
            if billing_address_id:
                billing_address = Address.objects.get(
                    id=billing_address_id,
                    workspace=request.workspace,
                )
            elif fulfillment_method == 'shipping':
                billing_address = shipping_address
            
            order_service = OrderService(
                workspace=request.workspace,
                user=request.user
            )
            
            order = order_service.create_order_from_cart(
                cart=cart,
                store=store,
                shipping_address=shipping_address,
                billing_address=billing_address,
                fulfillment_method=fulfillment_method,
                pickup_point=pickup_point_id,
                customer_note=request.data.get('customer_note', ''),
                coupon_code=coupon_code,
                gift_card_code=gift_card_code,
                user=request.user
            )
            
            from bfg.shop.serializers import OrderDetailSerializer
            serializer = OrderDetailSerializer(order, context={'request': request})
            return Response(serializer.data, status=status.HTTP_201_CREATED)

        except APIValidationError as exc:
            return Response(
                exc.detail if isinstance(exc.detail, dict) else {'detail': exc.detail},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except Store.DoesNotExist:
            return Response(
                {'detail': 'Store not found'},
                status=status.HTTP_404_NOT_FOUND
            )
        except Address.DoesNotExist:
            return Response(
                {'detail': 'Address not found'},
                status=status.HTTP_404_NOT_FOUND
            )


def order_in_url_is_paid(request, view_kwargs) -> bool:
    """Whether the order named in the URL has already been paid for.

    The condition on the read-only exemption below. A workspace that has stopped
    paying for the platform must still be able to get goods to the shoppers who
    have already paid it — but only those: an order that is not paid for may not
    be touched, so that read-only mode cannot be worked around by moving unpaid
    orders along and settling up later.

    Read unscoped and without a workspace filter on purpose. This decides only
    whether the request may reach the view; the view's own permissions and tenant
    scoping still apply, and an order belonging to another workspace simply is
    not found there. Adding the workspace here would mean resolving it twice.
    """
    order_id = view_kwargs.get("pk")
    if not order_id:
        return False
    return Order.all_objects.filter(pk=order_id, payment_status="paid").exists()


class OrderViewSet(viewsets.ModelViewSet):
    """
    Admin order management ViewSet — staff only.

    Customers should hit ``/api/v1/me/orders/`` for their own orders;
    that endpoint is scoped to the requesting user. This endpoint
    returns the workspace's full order list and accepts mutating
    actions (mark_paid, refund, cancel, update_items), so non-staff
    are rejected outright.
    """
    permission_classes = [IsAuthenticated, IsWorkspaceStaff]
    http_method_names = ['get', 'post', 'patch']

    def get_permissions(self):
        if self.action in ('mark_paid', 'refund'):
            return [IsAuthenticated(), CanManagePayments()]
        return super().get_permissions()
    
    def get_serializer_class(self):
        """Return appropriate serializer"""
        if self.action == 'create':
            return OrderCreateSerializer
        if self.action in (
            'retrieve', 'update_items', 'mark_paid', 'refund', 'cancel',
            'confirm_warehouse_stop',
        ):
            return OrderDetailSerializer
        return OrderListSerializer
    
    def get_queryset(self):
        """Get orders based on permissions"""
        workspace = getattr(self.request, 'workspace', None)
        if not workspace:
            from bfg.common.models import Workspace
            workspace = Workspace.objects.filter(is_active=True).first()
            if not workspace:
                from rest_framework.exceptions import NotFound
                raise NotFound("No workspace available. Please ensure a workspace exists and is active.")
            self.request.workspace = workspace
        
        user = self.request.user
        
        queryset = Order.objects.filter(workspace=workspace).select_related(
            'customer', 'customer__user', 'store', 'shipping_address', 'billing_address',
            'pickup_point', 'cancellation'
        ).annotate(
            # One EXISTS instead of a query per row: the list shows this on
            # every order, and a bank-transfer shop has one on most of them.
            has_payment_proof_flag=Exists(
                MediaLink.objects.filter(
                    content_type=ContentType.objects.get_for_model(Order),
                    object_id=OuterRef('pk'),
                )
            )
        ).prefetch_related(
            'items', 'items__product', 'items__variant',
            # Order-list thumbnails read these in Python; without the prefetch
            # each line would cost its own query.
            'items__product__media_links', 'items__product__media_links__media',
            'invoices', 'invoices__items', 'invoices__currency',
            'payments', 'payments__gateway', 'payments__currency',
            'packages'
        )
        
        if not user.is_authenticated:
            return queryset.order_by('-created_at')
        
        from bfg.common.models import StaffMember
        is_staff = user.is_superuser or StaffMember.objects.filter(
            workspace=workspace,
            user=user,
            is_active=True
        ).exists()
        
        if is_staff:
            fulfillment_queue = (self.request.query_params.get('fulfillment_queue') or '').lower()
            if fulfillment_queue in ('1', 'true', 'yes'):
                any_package = Package.objects.filter(order=OuterRef('pk'))
                unfulfilled_package = any_package.filter(consignment__isnull=True)
                queryset = queryset.filter(
                    payment_status='paid',
                    fulfillment_method='shipping',
                    status__in=['pending', 'processing'],
                ).annotate(
                    has_any_package=Exists(any_package),
                    has_unfulfilled_package=Exists(unfulfilled_package),
                ).filter(
                    models.Q(has_any_package=False) | models.Q(has_unfulfilled_package=True)
                )
            status_filter = self.request.query_params.get('status')
            if status_filter:
                queryset = queryset.filter(status=status_filter)
            # "Show me the ones waiting on a human to check a screenshot."
            proof = (self.request.query_params.get('has_payment_proof') or '').lower()
            if proof in ('1', 'true', 'yes'):
                queryset = queryset.filter(has_payment_proof_flag=True)
            elif proof in ('0', 'false', 'no'):
                queryset = queryset.filter(has_payment_proof_flag=False)
            payment_status = self.request.query_params.get('payment_status')
            if payment_status:
                queryset = queryset.filter(payment_status=payment_status)
            store_id = self.request.query_params.get('store')
            if store_id:
                try:
                    queryset = queryset.filter(store_id=int(store_id))
                except (ValueError, TypeError):
                    pass
            customer_id = self.request.query_params.get('customer')
            if customer_id:
                try:
                    queryset = queryset.filter(customer_id=int(customer_id))
                except (ValueError, TypeError):
                    # Match the other numeric staff filters: malformed values do
                    # not broaden tenant scope or turn into a server error.
                    pass
            created_after = self.request.query_params.get('created_after')
            if created_after:
                try:
                    dt = date.fromisoformat(created_after)
                    queryset = queryset.filter(created_at__date__gte=dt)
                except (ValueError, TypeError):
                    pass
            created_before = self.request.query_params.get('created_before')
            if created_before:
                try:
                    dt = date.fromisoformat(created_before)
                    queryset = queryset.filter(created_at__date__lte=dt)
                except (ValueError, TypeError):
                    pass
            # Business identifier filters (staff only)
            order_number = (self.request.query_params.get('order_number') or '').strip()
            if order_number:
                queryset = queryset.filter(order_number__iexact=order_number)
            search = (self.request.query_params.get('search') or '').strip()
            if search:
                from django.db.models import Q
                queryset = queryset.filter(
                    Q(order_number__icontains=search) |
                    Q(customer__user__username__icontains=search) |
                    Q(customer__user__email__icontains=search) |
                    Q(customer__customer_number__icontains=search) |
                    Q(customer__user__first_name__icontains=search) |
                    Q(customer__user__last_name__icontains=search) |
                    Q(customer__company_name__icontains=search)
                ).distinct()
        else:
            customer = Customer.objects.filter(
                workspace=workspace,
                user=user
            ).first()
            
            if customer:
                queryset = queryset.filter(customer=customer)
            else:
                return Order.objects.none()
        
        ordering = self.request.query_params.get('ordering') or '-created_at'
        allowed_ordering = {
            'created_at', '-created_at', 'total', '-total',
            'order_number', '-order_number', 'status', '-status',
        }
        if ordering not in allowed_ordering:
            ordering = '-created_at'
        return queryset.order_by(ordering)

    @action(detail=False, methods=['get', 'post'], url_path='cancellation-reasons')
    def cancellation_reasons(self, request):
        """Cancellation templates maintained in the BFG Store settings JSON."""
        defaults = [
            'Customer requested cancellation',
            'Duplicate order',
            'Incorrect delivery details',
            'Item unavailable',
            'Payment issue',
        ]
        store_id = request.data.get('store') if request.method == 'POST' else request.query_params.get('store')
        stores = Store.objects.filter(workspace=request.workspace, is_active=True)
        if store_id:
            try:
                stores = stores.filter(pk=int(store_id))
            except (TypeError, ValueError):
                stores = stores.none()
        store = stores.order_by('id').first()
        if not store:
            return Response({'detail': 'Store not found'}, status=status.HTTP_404_NOT_FOUND)

        settings = dict(store.settings or {})
        custom = [
            str(item).strip() for item in settings.get('cancellation_reasons', [])
            if str(item).strip()
        ]
        if request.method == 'POST':
            if not IsWorkspaceAdmin().has_permission(request, self):
                raise PermissionDenied('Store settings administrator permission is required.')
            reason = str(request.data.get('reason') or '').strip()
            if not reason:
                return Response({'reason': 'Reason is required'}, status=status.HTTP_400_BAD_REQUEST)
            if len(reason) > 160:
                return Response({'reason': 'Reason cannot exceed 160 characters'}, status=status.HTTP_400_BAD_REQUEST)
            if reason not in defaults and reason not in custom:
                custom.append(reason)
                settings['cancellation_reasons'] = custom
                store.settings = settings
                store.save(update_fields=['settings', 'updated_at'])

        return Response({
            'store': store.id,
            'reasons': defaults + [item for item in custom if item not in defaults],
        })

    @action(detail=False, methods=['get'], url_path='dashboard-stats')
    def dashboard_stats(self, request):
        """Return dashboard stats for admin: orders_today, revenue_today, customers_count, orders_last_7_days. Staff only."""
        from bfg.common.models import StaffMember
        workspace = getattr(request, 'workspace', None)
        if not workspace:
            from bfg.common.models import Workspace
            workspace = Workspace.objects.filter(is_active=True).first()
            if not workspace:
                from rest_framework.exceptions import NotFound
                raise NotFound("No workspace available.")
            request.workspace = workspace
        is_staff = request.user.is_superuser or StaffMember.objects.filter(
            workspace=workspace, user=request.user, is_active=True
        ).exists()
        if not is_staff:
            raise PermissionDenied("Staff only.")
        today = timezone.now().date()
        orders_today = Order.objects.filter(workspace=workspace, created_at__date=today).count()
        rev = Order.objects.filter(
            workspace=workspace, created_at__date=today, payment_status='paid'
        ).aggregate(s=Sum('total'))['s']
        revenue_today = float(rev) if rev is not None else 0
        customers_count = Customer.objects.filter(workspace=workspace).count()
        start = today - timedelta(days=6)
        qs = (
            Order.objects.filter(workspace=workspace, created_at__date__gte=start)
            .annotate(day=TruncDate('created_at'))
            .values('day')
            .annotate(count=Count('id'))
            .order_by('day')
        )
        day_counts = {row['day'].isoformat() if row['day'] else None: row['count'] for row in qs}
        orders_last_7_days = []
        labels = []
        for i in range(7):
            d = start + timedelta(days=i)
            labels.append(d.strftime('%a'))
            orders_last_7_days.append(day_counts.get(d.isoformat(), 0))
        return Response({
            'orders_today': orders_today,
            'revenue_today': revenue_today,
            'customers_count': customers_count,
            'orders_last_7_days': orders_last_7_days,
            'categories': labels,
        })
    
    def perform_create(self, serializer):
        """Create order directly or from cart"""
        from bfg.common.services import AuditService
        
        # Only staff can create orders directly via API
        # Regular users must use cart checkout
        user = self.request.user
        workspace = self.request.workspace
        
        from bfg.common.models import StaffMember
        is_staff = user.is_superuser or StaffMember.objects.filter(
            workspace=workspace,
            user=user,
            is_active=True
        ).exists()
        
        if not is_staff:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("Only staff members can create orders directly. Please use cart checkout.")
        
        # Get customer
        customer_id = serializer.validated_data.get('customer_id')
        if not customer_id:
            from rest_framework.exceptions import ValidationError
            raise ValidationError({'customer_id': 'This field is required for direct order creation.'})
        
        from bfg.common.models import Customer
        customer = Customer.objects.filter(
            id=customer_id,
            workspace=self.request.workspace
        ).first()
        if customer is None:
            raise APIValidationError({
                'customer_id': 'Customer does not belong to this workspace.'
            })
        
        # Get store
        store_id = serializer.validated_data.pop('store_id')
        from bfg.shop.models import Store
        store = Store.objects.filter(
            id=store_id,
            workspace=self.request.workspace
        ).first()
        if store is None:
            raise APIValidationError({
                'store_id': 'Store does not belong to this workspace.'
            })
        
        # Get or create shipping address
        fulfillment_method = serializer.validated_data.get('fulfillment_method', 'shipping')
        pickup_point_id = serializer.validated_data.pop('pickup_point_id', None)
        shipping_address_id = serializer.validated_data.pop('shipping_address_id', None)
        from bfg.common.models import Address
        shipping_address = None
        if fulfillment_method == 'shipping':
            if not shipping_address_id:
                from rest_framework.exceptions import ValidationError
                raise ValidationError({'shipping_address_id': 'This field is required for shipping orders.'})
            shipping_address = Address.objects.filter(
                id=shipping_address_id,
                workspace=self.request.workspace
            ).first()
            if shipping_address is None:
                raise APIValidationError({
                    'shipping_address_id': 'Address does not belong to this workspace.'
                })
        elif shipping_address_id:
            shipping_address = Address.objects.filter(
                id=shipping_address_id,
                workspace=self.request.workspace
            ).first()
            if shipping_address is None:
                raise APIValidationError({
                    'shipping_address_id': 'Address does not belong to this workspace.'
                })
        
        # Get billing address (optional, defaults to shipping)
        billing_address_id = serializer.validated_data.pop('billing_address_id', None)
        billing_address = shipping_address
        if billing_address_id:
            billing_address = Address.objects.filter(
                id=billing_address_id,
                workspace=self.request.workspace
            ).first()
            if billing_address is None:
                raise APIValidationError({
                    'billing_address_id': 'Address does not belong to this workspace.'
                })
        
        # Get additional fields from serializer
        customer_note = serializer.validated_data.get('customer_note', '')
        admin_note = serializer.validated_data.get('admin_note', '')
        
        # Create order using service
        service = OrderService(
            workspace=self.request.workspace,
            user=self.request.user
        )

        # Optional line items from request body (staff direct create)
        items_raw = self.request.data.get('items') or []
        order_items = []
        subtotal = Decimal('0')
        for it in items_raw:
            try:
                pid = int(it.get('product_id'))
                qty = int(it.get('quantity', 1))
            except (TypeError, ValueError):
                continue
            order_items.append({
                'product_id': pid,
                'quantity': qty,
            })
        # A staff-created order carries no freight quote, so the only delivery
        # charge that can apply is what the pickup point asks for.
        pickup_point = service.resolve_pickup_point(fulfillment_method, pickup_point_id)
        shipping_cost = pickup_point.fee if pickup_point is not None else Decimal('0')
        tax = Decimal('0')
        discount = Decimal('0')
        total = subtotal + shipping_cost + tax - discount
        
        order = service.create_order(
            customer=customer,
            store=store,
            shipping_address=shipping_address,
            billing_address=billing_address,
            fulfillment_method=fulfillment_method,
            pickup_point=pickup_point,
            pickup_code=serializer.validated_data.get('pickup_code', ''),
            customer_note=customer_note,
            admin_note=admin_note,
            subtotal=subtotal,
            shipping_cost=shipping_cost,
            tax=tax,
            discount=discount,
            total=total,
            order_items=order_items,
        )
        
        serializer.instance = order
        
        # Audit log for staff-created orders
        audit = AuditService(workspace=self.request.workspace, user=self.request.user)
        description = f"Created order #{order.id} for {customer} - Total: {order.total}"
        audit.log_create(
            order,
            description=description,
            ip_address=self.request.META.get('REMOTE_ADDR'),
            user_agent=self.request.META.get('HTTP_USER_AGENT', '')
        )
    
    # Read-only exemption, for an order that is already paid for only: moving a
    # paid order through packing, shipping and delivery is the shop keeping a
    # promise a shopper has already paid for, and stopping that would punish the
    # shopper for the shop's unpaid bill. Every other write here stays refused —
    # creating orders, editing their lines, marking one paid, refunding,
    # cancelling — because each of them either takes on new business or changes
    # what is owed.
    @exempt_from_read_only(when=order_in_url_is_paid)
    @action(detail=True, methods=['post'])
    @transaction.atomic
    def update_status(self, request, pk=None):
        """Update order status (staff only)"""
        if not getattr(request, 'is_staff_member', False):
            return Response(
                {'detail': 'Only staff can update order status'},
                status=status.HTTP_403_FORBIDDEN
            )
        
        order = Order.objects.select_for_update().get(pk=pk, workspace=request.workspace)
        new_status = request.data.get('status')
        
        if not new_status:
            return Response(
                {'detail': 'Status is required'},
                status=status.HTTP_400_BAD_REQUEST
            )
        if order.status == 'cancelled' and new_status != 'cancelled':
            return Response(
                {'detail': 'Fulfillment is stopped because the order was cancelled.'},
                status=status.HTTP_409_CONFLICT,
            )
        
        service = OrderService(
            workspace=request.workspace,
            user=request.user
        )
        
        order = service.update_order_status(order, new_status)
        serializer = self.get_serializer(order)
        return Response(serializer.data)

    @action(detail=True, methods=['post'], url_path='mark-paid')
    def mark_paid(self, request, pk=None):
        """Mark order as paid (staff). Triggers order.paid hooks."""
        from bfg.common.models import StaffMember

        if not (
            request.user.is_superuser
            or getattr(request, 'is_staff_member', False)
            or StaffMember.objects.filter(
                workspace=request.workspace,
                user=request.user,
                is_active=True,
            ).exists()
        ):
            return Response(
                {'detail': 'Only staff can mark orders as paid'},
                status=status.HTTP_403_FORBIDDEN,
            )
        order = self.get_object()
        service = OrderService(
            workspace=request.workspace,
            user=request.user,
        )
        order = service.mark_as_paid(order)
        serializer = self.get_serializer(order)
        return Response(serializer.data)

    @action(detail=True, methods=['post'], url_path='refund')
    def refund(self, request, pk=None):
        """Mark order as refunded (staff). Emits order.refunded hooks."""
        from bfg.common.models import StaffMember

        if not (
            request.user.is_superuser
            or getattr(request, 'is_staff_member', False)
            or StaffMember.objects.filter(
                workspace=request.workspace,
                user=request.user,
                is_active=True,
            ).exists()
        ):
            return Response(
                {'detail': 'Only staff can refund orders'},
                status=status.HTTP_403_FORBIDDEN,
            )
        order = self.get_object()
        service = OrderService(
            workspace=request.workspace,
            user=request.user,
        )
        order = service.update_order_status(order, 'refunded')
        order.payment_status = 'refunded'
        order.save(update_fields=['payment_status'])
        serializer = self.get_serializer(order)
        return Response(serializer.data)
    
    def partial_update(self, request, *args, **kwargs):
        """Update order (supports address updates)"""
        from bfg.common.models import Address
        from bfg.common.services import AuditService
        from rest_framework.exceptions import ValidationError
        
        order = self.get_object()
        
        # Save old values for audit (address + status)
        old_shipping_address = order.shipping_address
        old_billing_address = order.billing_address
        old_shipping_address_id = order.shipping_address_id
        old_billing_address_id = order.billing_address_id
        old_status = order.status
        old_payment_status = order.payment_status
        
        # Check permissions - only staff can update orders
        from bfg.common.models import StaffMember
        is_staff = request.user.is_superuser or StaffMember.objects.filter(
            workspace=request.workspace,
            user=request.user,
            is_active=True
        ).exists()
        
        if not is_staff:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("Only staff members can update orders.")
        
        # Handle address updates (support both shipping_address and shipping_address_id)
        shipping_address_id = request.data.get('shipping_address') or request.data.get('shipping_address_id')
        billing_address_id = request.data.get('billing_address') or request.data.get('billing_address_id')
        
        changes = {}
        new_shipping_address = None
        new_billing_address = None
        
        if shipping_address_id is not None:
            try:
                shipping_address_id = int(shipping_address_id)
                new_shipping_address = Address.objects.get(
                    id=shipping_address_id,
                    workspace=request.workspace
                )
                # Check if address actually changed
                if old_shipping_address_id != shipping_address_id:
                    # Format old address street info
                    old_street = None
                    if old_shipping_address:
                        old_street_parts = [
                            old_shipping_address.address_line1,
                            old_shipping_address.address_line2
                        ]
                        old_street = ', '.join(filter(None, old_street_parts)) or None
                    
                    # Format new address street info
                    new_street_parts = [
                        new_shipping_address.address_line1,
                        new_shipping_address.address_line2
                    ]
                    new_street = ', '.join(filter(None, new_street_parts)) or None
                    
                    changes['shipping_address'] = {
                        'old': {
                            'id': old_shipping_address_id,
                            'street': old_street,
                            'full_name': old_shipping_address.full_name if old_shipping_address else None
                        },
                        'new': {
                            'id': shipping_address_id,
                            'street': new_street,
                            'full_name': new_shipping_address.full_name
                        }
                    }
            except (Address.DoesNotExist, ValueError):
                raise ValidationError({'shipping_address': 'Address not found'})
        
        if billing_address_id is not None:
            try:
                billing_address_id = int(billing_address_id)
                new_billing_address = Address.objects.get(
                    id=billing_address_id,
                    workspace=request.workspace
                )
                # Check if address actually changed
                if old_billing_address_id != billing_address_id:
                    # Format old address street info
                    old_street = None
                    if old_billing_address:
                        old_street_parts = [
                            old_billing_address.address_line1,
                            old_billing_address.address_line2
                        ]
                        old_street = ', '.join(filter(None, old_street_parts)) or None
                    
                    # Format new address street info
                    new_street_parts = [
                        new_billing_address.address_line1,
                        new_billing_address.address_line2
                    ]
                    new_street = ', '.join(filter(None, new_street_parts)) or None
                    
                    changes['billing_address'] = {
                        'old': {
                            'id': old_billing_address_id,
                            'street': old_street,
                            'full_name': old_billing_address.full_name if old_billing_address else None
                        },
                        'new': {
                            'id': billing_address_id,
                            'street': new_street,
                            'full_name': new_billing_address.full_name
                        }
                    }
            except (Address.DoesNotExist, ValueError):
                raise ValidationError({'billing_address': 'Address not found'})
        
        # Update address fields if changed
        if new_shipping_address and old_shipping_address_id != new_shipping_address.id:
            order.shipping_address = new_shipping_address
        if new_billing_address and old_billing_address_id != new_billing_address.id:
            order.billing_address = new_billing_address
        
        # Update other fields using serializer
        serializer = self.get_serializer(order, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        
        # Refresh to get updated data
        order.refresh_from_db()
        
        # Track status/payment_status changes for audit
        if old_status != order.status:
            changes['status'] = {'old': old_status, 'new': order.status}
        if old_payment_status != order.payment_status:
            changes['payment_status'] = {'old': old_payment_status, 'new': order.payment_status}
        
        # Create audit log if anything changed (address, status, payment_status)
        if changes:
            audit = AuditService(workspace=request.workspace, user=request.user)
            descriptions = []
            if 'shipping_address' in changes:
                change = changes['shipping_address']
                old_street = change['old'].get('street', 'N/A')
                new_street = change['new'].get('street', 'N/A')
                descriptions.append(f"Shipping address: {old_street} → {new_street}")
            if 'billing_address' in changes:
                change = changes['billing_address']
                old_street = change['old'].get('street', 'N/A')
                new_street = change['new'].get('street', 'N/A')
                descriptions.append(f"Billing address: {old_street} → {new_street}")
            if 'status' in changes:
                descriptions.append(
                    f"Order status: {changes['status']['old']} → {changes['status']['new']}"
                )
            if 'payment_status' in changes:
                descriptions.append(
                    f"Payment status: {changes['payment_status']['old']} → {changes['payment_status']['new']}"
                )
            description = f"Updated order #{order.order_number}. " + " | ".join(descriptions)
            audit.log_update(
                order,
                changes=changes,
                description=description,
                ip_address=request.META.get('REMOTE_ADDR'),
                user_agent=request.META.get('HTTP_USER_AGENT', '')
            )
        
        return Response(serializer.data)
    
    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        """Cancel order"""
        order = self.get_object()
        reason = request.data.get('reason', '')
        
        service = OrderService(
            workspace=request.workspace,
            user=request.user
        )
        
        order = service.cancel_order(order, reason)
        serializer = self.get_serializer(order)
        return Response(serializer.data)

    @transaction.atomic
    @action(detail=True, methods=['post'], url_path='confirm-warehouse-stop')
    def confirm_warehouse_stop(self, request, pk=None):
        """Warehouse confirms the cancelled parcel was physically intercepted."""
        from bfg.delivery.custody import carrier_custody_q
        from bfg.delivery.permissions import can_update_consignments

        if not can_update_consignments(request):
            return Response(
                {'detail': 'Warehouse fulfillment permission is required.'},
                status=status.HTTP_403_FORBIDDEN,
            )
        order = Order.objects.select_for_update().get(
            pk=pk,
            workspace=request.workspace,
        )
        active = Consignment.objects.select_for_update().filter(
            workspace=request.workspace,
            orders=order,
        ).exclude(state__in=[FreightState.CANCELLED.value, FreightState.RETURNED.value])
        has_carrier_custody = active.filter(carrier_custody_q()).distinct().exists()
        cancellation = OrderCancellation.all_objects.select_for_update().filter(
            order=order,
            workspace=request.workspace,
        ).first()
        if has_carrier_custody:
            if cancellation is None:
                cancellation = OrderCancellation.all_objects.create(
                    workspace=request.workspace,
                    order=order,
                    state='carrier_intercept_required',
                )
            else:
                cancellation.state = 'carrier_intercept_required'
                cancellation.save(update_fields=['state'])
            order.save(update_fields=['updated_at'])
            return Response(
                {'detail': 'The parcel was already handed to the carrier.'},
                status=status.HTTP_409_CONFLICT,
            )
        cancellation_state = cancellation.state if cancellation else 'none'
        if order.status != 'cancelled' or cancellation_state != 'warehouse_stop_requested':
            detail = 'This order is not waiting for warehouse stop confirmation.'
            if order.status == 'cancelled' and cancellation_state == 'none':
                detail = 'This legacy cancellation has no recorded stop request; reconcile it manually.'
            return Response(
                {'detail': detail},
                status=status.HTTP_409_CONFLICT,
            )
        previous = cancellation.state
        service = OrderService(workspace=request.workspace, user=request.user)
        service.release_stock_reservations(order)
        cancellation.state = 'warehouse_stopped'
        cancellation.save(update_fields=['state'])
        order.save(update_fields=['updated_at'])
        from bfg.common.services import AuditService
        AuditService(workspace=request.workspace, user=request.user).log_update(
            order,
            changes={'fulfillment_cancellation': {
                'event': 'warehouse_stopped',
                'state': {'old': previous, 'new': 'warehouse_stopped'},
            }},
            description=f'Warehouse stop confirmed for order {order.order_number}',
        )
        return Response(self.get_serializer(order).data)

    @transaction.atomic
    @action(detail=True, methods=['post'], url_path='carrier-intercept-followup')
    def carrier_intercept_followup(self, request, pk=None):
        """Open one real internal after-sales case for carrier interception."""
        from bfg.support.models import SupportTicket, TicketAssignment

        order = Order.objects.select_for_update().get(pk=pk, workspace=request.workspace)
        cancellation = OrderCancellation.all_objects.select_for_update().filter(
            order=order,
            workspace=request.workspace,
        ).first()
        if (
            order.status != 'cancelled'
            or cancellation is None
            or cancellation.state != 'carrier_intercept_required'
        ):
            return Response(
                {'detail': 'This order is not waiting for carrier interception.'},
                status=status.HTTP_409_CONFLICT,
            )
        subject = f'Carrier intercept · #{order.order_number}'
        ticket = SupportTicket.objects.filter(
            workspace=request.workspace,
            related_order=order,
            subject=subject,
            status__in=['new', 'open', 'pending', 'on_hold'],
        ).order_by('id').first()
        created = False
        if ticket is None:
            consignments = list(order.consignments.exclude(
                state__in=[FreightState.RETURNED.value],
            ).values('consignment_number', 'tracking_number'))
            shipment_lines = [
                f"{item['consignment_number']} / {item['tracking_number'] or 'no tracking number'}"
                for item in consignments
            ]
            ticket = SupportTicket.objects.create(
                workspace=request.workspace,
                customer=order.customer,
                ticket_number=SupportTicket.next_ticket_number(request.workspace),
                subject=subject,
                description=(
                    f'Order #{order.order_number} was cancelled after carrier custody.\n'
                    f'Cancellation reason: {cancellation.reason or "Not recorded"}\n'
                    'Request interception with the carrier and record the provider confirmation reference in the order.\n'
                    f'Shipments:\n' + ('\n'.join(shipment_lines) or 'No shipment row found')
                ),
                related_order=order,
                status='open',
                channel='web',
                assigned_to=request.user,
            )
            TicketAssignment.objects.create(
                ticket=ticket,
                assigned_to=request.user,
                assigned_by=request.user,
                reason='Carrier interception follow-up opened from the merchant order workflow.',
            )
            created = True
        return Response({
            'id': ticket.id,
            'ticket_number': ticket.ticket_number,
            'status': ticket.status,
            'created': created,
        }, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)

    @transaction.atomic
    @action(detail=True, methods=['post'], url_path='confirm-carrier-intercept')
    def confirm_carrier_intercept(self, request, pk=None):
        """Record a provider's real confirmation, then release held stock."""
        from bfg.delivery.permissions import can_update_consignments
        from bfg.support.models import SupportTicket, SupportTicketMessage

        if not can_update_consignments(request):
            return Response(
                {'detail': 'Warehouse fulfillment permission is required.'},
                status=status.HTTP_403_FORBIDDEN,
            )
        reference = str(request.data.get('reference') or '').strip()
        if len(reference) < 3 or len(reference) > 160:
            return Response(
                {'reference': 'Enter the carrier confirmation reference (3–160 characters).'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        order = Order.objects.select_for_update().get(pk=pk, workspace=request.workspace)
        # Lock consignments after the order to preserve the cancellation/handoff lock order.
        list(Consignment.objects.select_for_update().filter(workspace=request.workspace, orders=order))
        cancellation = OrderCancellation.all_objects.select_for_update().filter(
            order=order,
            workspace=request.workspace,
        ).first()
        cancellation_state = cancellation.state if cancellation else 'none'
        if cancellation_state == 'carrier_intercepted':
            if cancellation.carrier_intercept_reference == reference:
                return Response(self.get_serializer(order).data)
            return Response(
                {'detail': 'Carrier interception was already confirmed with a different reference.'},
                status=status.HTTP_409_CONFLICT,
            )
        if order.status != 'cancelled' or cancellation_state != 'carrier_intercept_required':
            return Response(
                {'detail': 'This order is not waiting for carrier interception.'},
                status=status.HTTP_409_CONFLICT,
            )
        tickets = SupportTicket.objects.select_for_update().filter(
            workspace=request.workspace,
            related_order=order,
            subject=f'Carrier intercept · #{order.order_number}',
            status__in=['new', 'open', 'pending', 'on_hold'],
        )
        if not tickets.exists():
            return Response(
                {'detail': 'Create the carrier interception follow-up case first.'},
                status=status.HTTP_409_CONFLICT,
            )
        service = OrderService(workspace=request.workspace, user=request.user)
        service.release_stock_reservations(order)
        previous = cancellation.state
        cancellation.state = 'carrier_intercepted'
        cancellation.carrier_intercept_reference = reference
        cancellation.save(update_fields=[
            'state', 'carrier_intercept_reference',
        ])
        order.save(update_fields=['updated_at'])
        from bfg.common.services import AuditService
        AuditService(workspace=request.workspace, user=request.user).log_update(
            order,
            changes={'fulfillment_cancellation': {
                'event': 'carrier_intercepted',
                'state': {'old': previous, 'new': 'carrier_intercepted'},
                'reference': reference,
            }},
            description=f'Carrier interception confirmed for order {order.order_number}',
        )
        for ticket in tickets:
            SupportTicketMessage.objects.create(
                ticket=ticket,
                is_staff_reply=True,
                sender=request.user,
                is_internal=True,
                message=f'Carrier interception confirmed. Provider reference: {reference}',
            )
            ticket.status = 'resolved'
            ticket.resolved_at = timezone.now()
            ticket.save(update_fields=['status', 'resolved_at', 'updated_at'])
        return Response(self.get_serializer(order).data)
    
    @action(detail=True, methods=['post'])
    def update_items(self, request, pk=None):
        """Update order items. Syncs to requested items; does not delete items that are
        protected by other FKs."""
        from decimal import Decimal
        from django.db import transaction
        from django.db.models.deletion import ProtectedError

        order = self.get_object()
        items_data = request.data.get('items', [])

        if not items_data:
            return Response(
                {'detail': 'Items are required'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Build desired (product_id, variant_id) -> quantity (variant_id None when not provided)
        desired = {}
        for item_data in items_data:
            product_id = item_data.get('product')
            variant_id = item_data.get('variant')
            try:
                quantity = int(item_data.get('quantity', 1))
                if quantity <= 0 or quantity > 10000 or not product_id:
                    continue
            except (ValueError, TypeError):
                continue
            key = (int(product_id), int(variant_id) if variant_id else None)
            desired[key] = desired.get(key, 0) + quantity

        with transaction.atomic():
            subtotal = Decimal('0.00')
            existing_by_key = {}
            for item in order.items.select_related('product', 'variant').all():
                vid = item.variant_id if item.variant_id else None
                key = (item.product_id, vid)
                existing_by_key[key] = item

            # Remove or update existing items
            for key, existing_item in list(existing_by_key.items()):
                product = existing_item.product
                variant = existing_item.variant
                price = variant.price if variant else product.price
                if key not in desired:
                    try:
                        existing_item.delete()
                    except ProtectedError:
                        # Keep item and include in subtotal when another module protects it.
                        q = existing_item.quantity
                        subtotal += price * q
                    continue
                new_qty = desired[key]
                if existing_item.quantity != new_qty:
                    existing_item.quantity = new_qty
                    existing_item.subtotal = price * new_qty
                    existing_item.save()
                subtotal += price * existing_item.quantity
                del desired[key]

            # Create new items for remaining desired keys
            for (product_id, variant_id), quantity in desired.items():
                try:
                    product = Product.objects.get(id=product_id, workspace=request.workspace)
                    variant = None
                    if variant_id:
                        variant = ProductVariant.objects.get(id=variant_id, product=product)
                    price = variant.price if variant else product.price
                    if price < 0:
                        continue
                    item_subtotal = price * quantity
                    subtotal += item_subtotal
                    OrderItem.objects.create(
                        order=order,
                        product=product,
                        variant=variant,
                        product_name=product.name,
                        variant_name=variant.name if variant else '',
                        sku=variant.sku if variant else product.sku,
                        quantity=quantity,
                        price=price,
                        subtotal=item_subtotal
                    )
                except (Product.DoesNotExist, ProductVariant.DoesNotExist):
                    continue

            shipping_cost = order.shipping_cost or Decimal('0.00')
            tax = order.tax or Decimal('0.00')
            discount = order.discount or Decimal('0.00')
            order.subtotal = subtotal
            order.total = subtotal + shipping_cost + tax - discount
            order.save()

        order.refresh_from_db()
        serializer = self.get_serializer(order)
        return Response(serializer.data)


class OrderPackageViewSet(viewsets.ModelViewSet):
    """
    Order package management ViewSet (Staff only)
    Manages actual packages used for fulfilling orders.
    Uses bfg.delivery.Package model with order relation.
    """
    permission_classes = [IsAuthenticated, IsWorkspaceStaff]
    http_method_names = ['get', 'post', 'patch', 'delete']
    
    def get_serializer_class(self):
        """Return appropriate serializer"""
        if self.action == 'create':
            return OrderPackageCreateSerializer
        return OrderPackageSerializer
    
    def get_queryset(self):
        """Get packages for order"""
        workspace = getattr(self.request, 'workspace', None)
        if not workspace:
            return Package.objects.none()
        
        # Only get packages that are linked to orders (not consignments)
        queryset = Package.objects.filter(
            order__workspace=workspace,
            order__isnull=False
        ).select_related('template', 'order')
        
        # Filter by order if specified
        order_id = self.request.query_params.get('order')
        if order_id:
            queryset = queryset.filter(order_id=order_id)
        
        return queryset.order_by('-created_at')
    
    def create(self, request, *args, **kwargs):
        """Create package for order and return full detail"""
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        
        # Return full detail using OrderPackageSerializer
        instance = serializer.instance
        instance.refresh_from_db()
        detail_serializer = OrderPackageSerializer(instance, context={'request': request})
        headers = self.get_success_headers(detail_serializer.data)
        return Response(detail_serializer.data, status=status.HTTP_201_CREATED, headers=headers)
    
    @transaction.atomic
    def perform_create(self, serializer):
        """Create package for order"""
        import random
        import string
        from django.utils import timezone
        from bfg.delivery.models import FreightStatus, FreightState
        from bfg.common.services import AuditService
        
        order_id = self.request.data.get('order')
        if not order_id:
            from rest_framework.exceptions import ValidationError
            raise ValidationError({'order': 'This field is required.'})
        
        order = Order.objects.select_for_update().get(
            id=order_id,
            workspace=self.request.workspace
        )
        if order.status in {'cancelled', 'refunded', 'delivered'}:
            from rest_framework.exceptions import ValidationError
            raise ValidationError({'order': 'Fulfillment is stopped for this order.'})
        
        # Generate package number if not provided
        package_number = self.request.data.get('package_number')
        if not package_number:
            date_str = timezone.now().strftime('%Y%m%d')
            random_str = ''.join(random.choices(string.digits, k=4))
            package_number = f"PKG-{date_str}-{random_str}"
        
        # Get default status
        status_obj = FreightStatus.objects.filter(
            workspace=self.request.workspace,
            state=FreightState.PENDING.value
        ).first()
        
        if not status_obj:
            # Create a default status if none exists
            status_obj, _ = FreightStatus.objects.get_or_create(
                workspace=self.request.workspace,
                code='pending',
                defaults={
                    'name': 'Pending',
                    'state': FreightState.PENDING.value,
                    'order': 0
                }
            )
        
        package = serializer.save(
            order=order,
            package_number=package_number,
            state=FreightState.PENDING.value,
            status=status_obj
        )
        
        # Audit log
        audit = AuditService(workspace=self.request.workspace, user=self.request.user)
        description = f"Created package {package_number} for order {order.order_number}"
        audit.log_create(
            package,
            description=description,
            ip_address=self.request.META.get('REMOTE_ADDR'),
            user_agent=self.request.META.get('HTTP_USER_AGENT', '')
        )

        # Emit event for decoupled order status sync (e.g. first package -> processing)
        from bfg.core.events import global_dispatcher
        global_dispatcher.dispatch('order.package.added', {
            'workspace': self.request.workspace,
            'user': self.request.user,
            'data': {'order': order, 'package': package}
        })

    @action(detail=True, methods=['post'], url_path='photos')
    def photos(self, request, pk=None):
        """Attach an already uploaded workspace image to this physical package."""
        from bfg.common.models import Media, MediaLink

        package = self.get_object()
        media_id = request.data.get('media_id')
        try:
            media = Media.objects.get(
                pk=int(media_id),
                workspace=request.workspace,
                media_type='image',
            )
        except (Media.DoesNotExist, TypeError, ValueError):
            return Response({'detail': 'Image not found'}, status=status.HTTP_404_NOT_FOUND)
        media.is_sensitive = True
        media.alt_text = 'package_photo'
        media.save(update_fields=['is_sensitive', 'alt_text', 'updated_at'])
        link, _ = MediaLink.objects.get_or_create(
            media=media,
            content_type=ContentType.objects.get_for_model(package),
            object_id=package.pk,
            defaults={'description': 'package_photo'},
        )
        if link.description != 'package_photo':
            link.description = 'package_photo'
            link.save(update_fields=['description', 'updated_at'])
        return Response(
            OrderPackageSerializer(package, context={'request': request}).data,
            status=status.HTTP_201_CREATED,
        )
    
    def destroy(self, request, *args, **kwargs):
        """Delete package with audit log"""
        from bfg.common.services import AuditService
        
        package = self.get_object()
        package_number = package.package_number
        order_number = package.order.order_number if package.order else 'N/A'
        
        # Audit log before deletion
        audit = AuditService(workspace=request.workspace, user=request.user)
        description = f"Deleted package {package_number} from order {order_number}"
        audit.log_delete(
            package,
            description=description,
            ip_address=request.META.get('REMOTE_ADDR'),
            user_agent=request.META.get('HTTP_USER_AGENT', '')
        )
        
        return super().destroy(request, *args, **kwargs)
    
    @action(detail=False, methods=['post'])
    def calculate_shipping(self, request):
        """
        Calculate shipping cost based on packages for an order
        Uses FreightService configuration
        """
        order_id = request.data.get('order')
        freight_service_id = request.data.get('freight_service_id')
        
        if not order_id:
            return Response(
                {'detail': 'order is required'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        try:
            order = Order.objects.get(
                id=order_id,
                workspace=request.workspace
            )
        except Order.DoesNotExist:
            return Response(
                {'detail': 'Order not found'},
                status=status.HTTP_404_NOT_FOUND
            )
        
        # Get all packages for the order
        packages = order.packages.all()
        
        if not packages.exists():
            return Response({
                'total_packages': 0,
                'total_actual_weight': '0.00',
                'total_volumetric_weight': '0.00',
                'total_billing_weight': '0.00',
                'shipping_cost': '0.00',
                'message': 'No packages found for this order'
            })
        
        # Calculate totals
        total_actual_weight = Decimal('0')
        total_volumetric_weight = Decimal('0')
        total_billing_weight = Decimal('0')
        
        for pkg in packages:
            pieces = pkg.pieces or 1
            actual_weight = pkg.weight or Decimal('0')
            total_actual_weight += actual_weight * pieces
            total_volumetric_weight += pkg.volumetric_weight * pieces
            total_billing_weight += pkg.total_billing_weight
        
        # Calculate shipping cost using FreightService
        shipping_cost = Decimal('0')
        freight_service_name = None
        
        if freight_service_id:
            try:
                from bfg.delivery.models import FreightService
                freight_service = FreightService.objects.get(
                    id=freight_service_id,
                    workspace=request.workspace,
                    is_active=True
                )
                freight_service_name = freight_service.name
                
                config = freight_service.config or {}
                if config:
                    try:
                        from bfg.delivery.services.freight_calculator import calculate_shipping_cost
                        from bfg.shop.services.freight_price_resolver import get_freight_price_value
                        context = None
                        if config.get('mode') == 'conditional':
                            context = {
                                'freight': {
                                    'weight': total_billing_weight,
                                    'order_amount': getattr(order, 'subtotal', None) or getattr(order, 'total', None) or Decimal('0'),
                                },
                                'weight': total_billing_weight,
                            }
                        get_price = get_freight_price_value(request.workspace)
                        shipping_cost = calculate_shipping_cost(
                            total_billing_weight, config, context=context, get_price_value=get_price
                        )
                    except (ImportError, ValueError, RuntimeError):
                        base = freight_service.base_price or Decimal('0')
                        per_kg = freight_service.price_per_kg or Decimal('0')
                        shipping_cost = base + (total_billing_weight * per_kg)
                else:
                    # Simple formula if no config
                    base = freight_service.base_price or Decimal('0')
                    per_kg = freight_service.price_per_kg or Decimal('0')
                    shipping_cost = base + (total_billing_weight * per_kg)
                    
            except FreightService.DoesNotExist:
                pass
        
        return Response({
            'total_packages': packages.count(),
            'total_actual_weight': str(total_actual_weight.quantize(Decimal('0.01'))),
            'total_volumetric_weight': str(total_volumetric_weight.quantize(Decimal('0.01'))),
            'total_billing_weight': str(total_billing_weight.quantize(Decimal('0.01'))),
            'shipping_cost': str(shipping_cost.quantize(Decimal('0.01'))),
            'freight_service': freight_service_name,
        })
    
    @action(detail=False, methods=['post'])
    def update_order_shipping(self, request):
        """
        Update order's shipping cost based on packages
        Uses FreightService configuration
        """
        order_id = request.data.get('order')
        freight_service_id = request.data.get('freight_service_id')
        
        if not order_id:
            return Response(
                {'detail': 'order is required'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        if not freight_service_id:
            return Response(
                {'detail': 'freight_service_id is required'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        try:
            order = Order.objects.get(
                id=order_id,
                workspace=request.workspace
            )
        except Order.DoesNotExist:
            return Response(
                {'detail': 'Order not found'},
                status=status.HTTP_404_NOT_FOUND
            )
        
        # Calculate shipping cost
        packages = order.packages.all()
        total_billing_weight = sum(pkg.total_billing_weight for pkg in packages)
        
        try:
            from bfg.delivery.models import FreightService
            freight_service = FreightService.objects.get(
                id=freight_service_id,
                workspace=request.workspace,
                is_active=True
            )
            
            config = freight_service.config or {}
            if config:
                try:
                    from bfg.delivery.services.freight_calculator import calculate_shipping_cost
                    from bfg.shop.services.freight_price_resolver import get_freight_price_value
                    context = None
                    if config.get('mode') == 'conditional':
                        context = {
                            'freight': {
                                'weight': total_billing_weight,
                                'order_amount': order.subtotal or order.total or Decimal('0'),
                            },
                            'weight': total_billing_weight,
                        }
                    get_price = get_freight_price_value(request.workspace)
                    shipping_cost = calculate_shipping_cost(
                        total_billing_weight, config, context=context, get_price_value=get_price
                    )
                except (ImportError, ValueError, RuntimeError):
                    base = freight_service.base_price or Decimal('0')
                    per_kg = freight_service.price_per_kg or Decimal('0')
                    shipping_cost = base + (total_billing_weight * per_kg)
            else:
                base = freight_service.base_price or Decimal('0')
                per_kg = freight_service.price_per_kg or Decimal('0')
                shipping_cost = base + (total_billing_weight * per_kg)
                
        except FreightService.DoesNotExist:
            return Response(
                {'detail': 'FreightService not found'},
                status=status.HTTP_404_NOT_FOUND
            )
        
        # Update order
        order.shipping_cost = shipping_cost
        order.total = order.subtotal + order.shipping_cost + order.tax - order.discount
        order.save()
        
        return Response({
            'order_id': order.id,
            'shipping_cost': str(order.shipping_cost),
            'total': str(order.total),
            'freight_service': freight_service.name,
            'billing_weight': str(total_billing_weight.quantize(Decimal('0.01')))
        })
