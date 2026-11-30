"""
BFG Finance Module API Views

ViewSets for finance module
"""

from rest_framework import viewsets, status, serializers
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from django.http import HttpResponse
from django.db import transaction
from django.utils import timezone

from bfg.core.permissions import (
    IsWorkspaceAdmin, IsWorkspaceStaff, StaffReadAdminWrite, CanManagePayments, CanProcessRefunds,
    CanManageInvoices,
    ReadOnlyOrSuperuser,
)
from bfg.finance.models import (
    Currency, PaymentGateway, PaymentMethod, Brand, FinancialCode,
    Invoice, InvoiceSettings, Payment, Refund, RefundHandling, TaxRate, Transaction, Wallet, WithdrawalRequest,
)
from bfg.finance.serializers import (
    CurrencySerializer, PaymentGatewaySerializer, PaymentMethodSerializer,
    BrandSerializer, FinancialCodeSerializer,
    InvoiceListSerializer, InvoiceDetailSerializer, InvoiceCreateSerializer, InvoiceSettingsSerializer,
    PaymentSerializer, RefundSerializer, TaxRateSerializer,
    TransactionSerializer, WalletSerializer, WithdrawalRequestSerializer,
    WithdrawalRequestCreateSerializer,
)
from bfg.finance.exceptions import InsufficientFunds, PaymentFailed
from bfg.finance.services import PaymentService, InvoiceService, TaxService, WalletService
from bfg.common.constants import get_default_currency_for_workspace
from decimal import Decimal


def _get_min_withdrawal_amount_for_workspace(workspace):
    """Optional minimum withdrawal from Settings.custom_settings['finance']['min_withdrawal_amount']."""
    if not workspace:
        return None
    try:
        from bfg.common.models import Settings

        ws = Settings.objects.filter(workspace=workspace).first()
        if not ws:
            return None
        fin = (ws.custom_settings or {}).get('finance') or {}
        v = fin.get('min_withdrawal_amount')
        if v is None or v == '':
            return None
        return Decimal(str(v))
    except Exception:
        return None


class InvoiceSettingsViewSet(viewsets.ModelViewSet):
    """The workspace's invoice settings, at most one row. Reads: any staff. Writes: admin only."""
    serializer_class = InvoiceSettingsSerializer
    permission_classes = [IsAuthenticated, StaffReadAdminWrite]

    def get_queryset(self):
        return InvoiceSettings.objects.filter(workspace=self.request.workspace)

    def perform_create(self, serializer):
        if InvoiceSettings.objects.filter(workspace=self.request.workspace).exists():
            raise serializers.ValidationError(
                {'detail': 'This workspace already has invoice settings; edit them instead.'}
            )
        serializer.save(workspace=self.request.workspace)


class CurrencyViewSet(viewsets.ModelViewSet):
    """Currencies are shared by every workspace: anyone signed in reads them, only a superuser changes them.

    Each workspace chooses which of them it offers: workspace admins call `enable` / `disable`,
    and `?enabled=true` lists only the offered ones.
    """
    serializer_class = CurrencySerializer
    permission_classes = [IsAuthenticated, ReadOnlyOrSuperuser]
    queryset = Currency.objects.filter(is_active=True)

    def get_permissions(self):
        if self.action in ('enable', 'disable'):
            return [IsAuthenticated(), IsWorkspaceAdmin()]
        return super().get_permissions()

    def get_queryset(self):
        queryset = super().get_queryset()
        if self.action == 'list' and self.request.query_params.get('enabled') in ('1', 'true'):
            codes = self._enabled_codes()
            if codes is not None:
                queryset = queryset.filter(code__in=codes)
        return queryset

    def _enabled_codes(self):
        if not hasattr(self, '_enabled_codes_cache'):
            from bfg.finance.currencies import enabled_currency_codes

            self._enabled_codes_cache = enabled_currency_codes(getattr(self.request, 'workspace', None))
        return self._enabled_codes_cache

    def get_serializer_context(self):
        context = super().get_serializer_context()
        workspace = getattr(self.request, 'workspace', None)
        context['enabled_codes'] = self._enabled_codes()
        context['default_code'] = get_default_currency_for_workspace(workspace) if workspace else None
        return context

    @action(detail=True, methods=['post'])
    def enable(self, request, pk=None):
        return self._set_enabled(True)

    @action(detail=True, methods=['post'])
    def disable(self, request, pk=None):
        return self._set_enabled(False)

    def _set_enabled(self, enabled):
        from bfg.finance.currencies import set_currency_enabled

        currency = self.get_object()
        try:
            set_currency_enabled(self.request.workspace, currency, enabled)
        except ValueError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        self.__dict__.pop('_enabled_codes_cache', None)
        return Response(self.get_serializer(currency).data)

    def destroy(self, request, *args, **kwargs):
        from django.db.models import ProtectedError

        currency = self.get_object()
        try:
            currency.delete()
        except ProtectedError:
            return Response(
                {'detail': f'{currency.code} is still used by invoices, payments, gift cards or wallets, '
                           f'so it cannot be deleted. Deactivate it instead.'},
                status=status.HTTP_409_CONFLICT,
            )
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=False, methods=['get'], url_path='default-code')
    def default_code(self, request):
        """Return workspace default currency code for pre-filling forms."""
        workspace = getattr(request, 'workspace', None)
        code = get_default_currency_for_workspace(workspace)
        return Response({'code': code})


class BrandViewSet(viewsets.ModelViewSet):
    """Brand ViewSet"""
    serializer_class = BrandSerializer
    permission_classes = [IsAuthenticated, IsWorkspaceStaff]
    
    def get_queryset(self):
        """Get brands for current workspace"""
        workspace = getattr(self.request, 'workspace', None)
        if not workspace:
            from rest_framework.exceptions import NotFound
            raise NotFound("No workspace available. Please ensure a workspace exists and is active.")
        
        return Brand.objects.filter(workspace=workspace).select_related('address').order_by('-is_default', 'name')
    
    def perform_create(self, serializer):
        """Create brand with workspace"""
        serializer.save(workspace=self.request.workspace)


class FinancialCodeViewSet(viewsets.ModelViewSet):
    """Financial Code ViewSet"""
    serializer_class = FinancialCodeSerializer
    permission_classes = [IsAuthenticated, IsWorkspaceStaff]

    def get_workspace(self):
        workspace = getattr(self.request, 'workspace', None)
        if not workspace:
            from rest_framework.exceptions import NotFound
            raise NotFound("No workspace available. Please ensure a workspace exists and is active.")
        return workspace

    def get_queryset(self):
        """Get financial codes for current workspace"""
        workspace = self.get_workspace()
        queryset = FinancialCode.objects.filter(workspace=workspace)
        is_active = self.request.query_params.get('is_active')
        if is_active is not None:
            is_active_bool = is_active.lower() in ('true', '1', 'yes')
            queryset = queryset.filter(is_active=is_active_bool)
        else:
            queryset = queryset.filter(is_active=True)
        return queryset.order_by('code')

    def create(self, request, *args, **kwargs):
        """Create financial code; return 409 on duplicate (workspace, code)."""
        from django.db import IntegrityError
        workspace = getattr(request, 'workspace', None)
        if not workspace:
            return Response(
                {"detail": "No workspace. Send X-Workspace-ID header."},
                status=status.HTTP_400_BAD_REQUEST
            )
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            self.perform_create(serializer)
        except IntegrityError:
            return Response(
                {"detail": "A financial code with this code already exists for this workspace."},
                status=status.HTTP_409_CONFLICT
            )
        headers = self.get_success_headers(serializer.data)
        return Response(serializer.data, status=status.HTTP_201_CREATED, headers=headers)

    def perform_create(self, serializer):
        """Create financial code with workspace"""
        serializer.save(workspace=self.request.workspace)


class PaymentGatewayViewSet(viewsets.ModelViewSet):
    """Payment gateway ViewSet. Reads: any staff. Writes: admin only."""
    serializer_class = PaymentGatewaySerializer
    permission_classes = [IsAuthenticated, StaffReadAdminWrite]
    
    def get_queryset(self):
        return PaymentGateway.objects.filter(workspace=self.request.workspace)
    
    def perform_create(self, serializer):
        """Create payment gateway with workspace"""
        serializer.save(workspace=self.request.workspace)
    
    @action(detail=False, methods=['get'])
    def plugins(self, request):
        """
        List available payment gateway plugins (from gateways/ directory).
        Returns list with gateway_type, display_name, config_schema, supported_methods.
        """
        from bfg.finance.gateways.loader import GatewayLoader
        plugins = []
        for gateway_type, _ in GatewayLoader.list_available_plugins().items():
            plugin_info = GatewayLoader.get_plugin_info(gateway_type)
            if plugin_info:
                plugins.append(plugin_info)
        return Response(plugins)


class PaymentMethodViewSet(viewsets.ModelViewSet):
    """
    Admin payment method ViewSet — staff only.

    Lists and manages every customer's saved payment methods in the
    workspace. Customers should hit ``/api/v1/me/payment-methods/`` for
    their own saved cards.
    """
    serializer_class = PaymentMethodSerializer
    permission_classes = [IsAuthenticated, CanManagePayments]
    
    def get_queryset(self):
        """Get payment methods for current workspace"""
        workspace = getattr(self.request, 'workspace', None)
        if not workspace:
            from rest_framework.exceptions import NotFound
            raise NotFound("No workspace available. Please ensure a workspace exists and is active.")
        
        queryset = PaymentMethod.objects.filter(
            customer__workspace=workspace
        ).select_related('customer', 'gateway')
        
        # Filter by customer if provided
        customer_id = self.request.query_params.get('customer')
        if customer_id:
            queryset = queryset.filter(customer_id=customer_id)
        
        return queryset.order_by('-is_default', '-created_at')
    
    def perform_create(self, serializer):
        """Create payment method with customer"""
        from bfg.common.models import Customer
        from bfg.common.models import Address
        
        customer_id = serializer.validated_data.pop('customer_id', None)
        if not customer_id:
            raise serializers.ValidationError({'customer_id': 'This field is required.'})
        
        customer = Customer.objects.get(
            id=customer_id,
            workspace=self.request.workspace
        )
        
        # Get billing address if provided
        billing_address = None
        billing_address_id = serializer.validated_data.pop('billing_address_id', None)
        if billing_address_id:
            from django.contrib.contenttypes.models import ContentType
            billing_address = Address.objects.filter(
                id=billing_address_id,
                workspace=self.request.workspace,
                object_id=customer.id,
                content_type=ContentType.objects.get_for_model(Customer),
            ).first()
            if not billing_address:
                raise serializers.ValidationError({
                    'billing_address_id': f'Address with id {billing_address_id} not found.'
                })
        
        # Ensure only one default payment method per customer
        if serializer.validated_data.get('is_default'):
            PaymentMethod.objects.filter(
                customer=customer,
                is_default=True
            ).update(is_default=False)
        
        # Set workspace from request
        serializer.save(
            customer=customer,
            workspace=self.request.workspace,
            billing_address=billing_address
        )
    
    def perform_update(self, serializer):
        """Update payment method"""
        from bfg.common.models import Address, Customer
        from django.contrib.contenttypes.models import ContentType

        serializer.validated_data.pop('customer_id', None)
        
        # Get billing address if provided
        billing_address_id = serializer.validated_data.pop('billing_address_id', None)
        if billing_address_id is not None:
            if billing_address_id:
                billing_address = Address.objects.filter(
                    id=billing_address_id,
                    workspace=self.request.workspace,
                    object_id=serializer.instance.customer_id,
                    content_type=ContentType.objects.get_for_model(Customer),
                ).first()
                if not billing_address:
                    raise serializers.ValidationError({
                        'billing_address_id': f'Address with id {billing_address_id} not found.'
                    })
            else:
                billing_address = None
            serializer.validated_data['billing_address'] = billing_address
        
        # Ensure only one default payment method per customer
        if serializer.validated_data.get('is_default'):
            PaymentMethod.objects.filter(
                customer=serializer.instance.customer,
                is_default=True
            ).exclude(pk=serializer.instance.pk).update(is_default=False)
        
        serializer.save()


class InvoiceViewSet(viewsets.ModelViewSet):
    """Invoice ViewSet - Finance staff only can modify"""
    permission_classes = [IsAuthenticated, CanManageInvoices]
    
    def get_serializer_class(self):
        if self.action == 'create':
            return InvoiceCreateSerializer
        if self.action in ['retrieve', 'update', 'partial_update', 'update_items']:
            return InvoiceDetailSerializer
        return InvoiceListSerializer
    
    def create(self, request, *args, **kwargs):
        """Create invoice and return full detail with items"""
        from bfg.common.services import AuditService
        
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        invoice = serializer.save()
        
        # Refresh from database to ensure all related objects (items) are loaded
        invoice.refresh_from_db()
        
        # Prefetch items for the serializer
        from django.db.models import Prefetch
        invoice = Invoice.objects.prefetch_related('items').get(pk=invoice.pk)
        
        # Audit log
        audit = AuditService(workspace=request.workspace, user=request.user)
        description = f"Created invoice {invoice.invoice_number} for {invoice.customer} - Total: {invoice.total} {invoice.currency.code}"
        audit.log_create(
            invoice,
            description=description,
            ip_address=request.META.get('REMOTE_ADDR'),
            user_agent=request.META.get('HTTP_USER_AGENT', '')
        )
        
        # Return full invoice detail with items using InvoiceDetailSerializer
        detail_serializer = InvoiceDetailSerializer(invoice, context={'request': request})
        headers = self.get_success_headers(detail_serializer.data)
        return Response(detail_serializer.data, status=status.HTTP_201_CREATED, headers=headers)
    
    def get_queryset(self):
        queryset = Invoice.objects.filter(
            workspace=self.request.workspace
        ).select_related('customer', 'currency', 'order', 'brand')
        
        # Filter by order if provided
        order_id = self.request.query_params.get('order')
        if order_id:
            try:
                queryset = queryset.filter(order_id=int(order_id))
            except (ValueError, TypeError):
                pass  # Ignore invalid order_id
        
        # Filter by status
        status_filter = self.request.query_params.get('status')
        if status_filter:
            queryset = queryset.filter(status=status_filter)
        
        return queryset.order_by('-issue_date')
    
    @action(detail=True, methods=['post'])
    def send(self, request, pk=None):
        """Send invoice"""
        from bfg.common.services import AuditService
        
        invoice = self.get_object()
        service = InvoiceService(workspace=request.workspace, user=request.user)
        invoice = service.send_invoice(invoice)
        
        # Audit log
        audit = AuditService(workspace=request.workspace, user=request.user)
        description = f"Sent invoice {invoice.invoice_number} to {invoice.customer}"
        audit.log_action(
            'send',
            invoice,
            description=description,
            ip_address=request.META.get('REMOTE_ADDR'),
            user_agent=request.META.get('HTTP_USER_AGENT', '')
        )
        
        serializer = self.get_serializer(invoice)
        return Response(serializer.data)
    
    def destroy(self, request, *args, **kwargs):
        """Delete invoice with audit log"""
        from bfg.common.services import AuditService
        
        invoice = self.get_object()
        invoice_number = invoice.invoice_number
        customer_name = str(invoice.customer)
        
        # Audit log before deletion
        audit = AuditService(workspace=request.workspace, user=request.user)
        description = f"Deleted invoice {invoice_number} for {customer_name}"
        audit.log_delete(
            invoice,
            description=description,
            ip_address=request.META.get('REMOTE_ADDR'),
            user_agent=request.META.get('HTTP_USER_AGENT', '')
        )
        
        return super().destroy(request, *args, **kwargs)
    
    @action(detail=True, methods=['get'])
    def download_pdf(self, request, pk=None):
        """Download invoice as PDF"""
        invoice = self.get_object()
        service = InvoiceService(workspace=request.workspace, user=request.user)
        pdf_content = service.generate_pdf(invoice)
        
        response = HttpResponse(pdf_content, content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="{invoice.invoice_number}.pdf"'
        return response
    
    @action(detail=True, methods=['post'])
    def update_items(self, request, pk=None):
        """Update invoice items"""
        from decimal import Decimal
        from django.db import transaction
        from bfg.finance.models import InvoiceItem
        
        invoice = self.get_object()
        items_data = request.data.get('items', [])
        
        if not items_data:
            return Response(
                {'detail': 'Items are required'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        with transaction.atomic():
            # Delete existing items
            invoice.items.all().delete()
            
            # Create new items
            subtotal = Decimal('0.00')
            total_tax = Decimal('0.00')
            
            # Get workspace tax rate
            from bfg.finance.models import TaxRate
            try:
                tax_rate_obj = TaxRate.objects.filter(
                    workspace=invoice.workspace,
                    is_active=True
                ).first()
                # Rate is stored as percentage (e.g., 10 for 10%), convert to decimal
                workspace_tax_rate = (tax_rate_obj.rate / Decimal('100')) if tax_rate_obj else Decimal('0')
            except:
                workspace_tax_rate = Decimal('0')
            
            for item_data in items_data:
                description = item_data.get('description', '')
                
                if not description:
                    continue
                
                # Validate quantity
                try:
                    quantity = Decimal(str(item_data.get('quantity', 1)))
                    if quantity <= 0:
                        continue  # Skip invalid items
                    if quantity > 10000:
                        continue  # Skip items with excessive quantity
                except (ValueError, TypeError, Exception):
                    continue  # Skip items with invalid quantity
                
                # Security: unit_price should come from product if product_id is provided
                unit_price = Decimal(str(item_data.get('unit_price', 0)))
                
                # Validate unit_price
                if unit_price < 0:
                    continue  # Skip items with negative price
                if unit_price > 999999.99:
                    continue  # Skip items with excessive price
                
                # Validate discount (should be between 0 and 1)
                try:
                    discount = Decimal(str(item_data.get('discount', '1.00')))
                    if discount < 0:
                        discount = Decimal('0.00')  # Clamp to 0
                    if discount > 1:
                        discount = Decimal('1.00')  # Clamp to 1
                except (ValueError, TypeError, Exception):
                    discount = Decimal('1.00')  # Default to no discount
                
                tax_type = item_data.get('tax_type', 'default')
                financial_code_id = item_data.get('financial_code_id')
                product_id = item_data.get('product')
                
                # Security: If product_id is provided, use product price instead of user input
                if product_id:
                    try:
                        from bfg.shop.models import Product
                        product = Product.objects.get(id=product_id, workspace=invoice.workspace)
                        # Override unit_price with product price
                        unit_price = product.price
                    except Product.DoesNotExist:
                        pass  # Use provided unit_price if product not found
                
                # Calculate item subtotal with discount
                item_subtotal = unit_price * quantity * discount
                
                # Calculate tax based on tax_type
                if tax_type == 'no_tax':
                    item_tax = Decimal('0.00')
                elif tax_type == 'zero_gst':
                    item_tax = Decimal('0.00')
                else:  # 'default'
                    item_tax = item_subtotal * workspace_tax_rate
                
                print(f"Item: {description}, subtotal: {item_subtotal}, tax_type: {tax_type}, tax_rate: {workspace_tax_rate}, calculated_tax: {item_tax}")
                
                subtotal += item_subtotal
                total_tax += item_tax
                
                InvoiceItem.objects.create(
                    invoice=invoice,
                    description=description,
                    quantity=quantity,
                    unit_price=unit_price,
                    discount=discount,
                    subtotal=item_subtotal,
                    tax=item_tax,
                    tax_type=tax_type,
                    financial_code_id=financial_code_id if financial_code_id else None,
                    product_id=product_id if product_id else None
                )
            
            # Update invoice totals
            old_subtotal = invoice.subtotal
            old_tax = invoice.tax
            old_total = invoice.total
            
            invoice.subtotal = subtotal
            invoice.tax = total_tax
            invoice.total = subtotal + total_tax
            invoice.save()
        
        
        # Refresh from database to ensure all related objects are loaded
        invoice.refresh_from_db()
        
        # Audit log for item updates
        from bfg.common.services import AuditService
        audit = AuditService(workspace=request.workspace, user=request.user)
        changes = {
            'subtotal': {'old': str(old_subtotal), 'new': str(invoice.subtotal)},
            'tax': {'old': str(old_tax), 'new': str(invoice.tax)},
            'total': {'old': str(old_total), 'new': str(invoice.total)},
            'items_count': {'old': 0, 'new': invoice.items.count()}
        }
        audit.log_update(
            invoice,
            changes=changes,
            description=f"Updated invoice {invoice.invoice_number} items - New total: {invoice.total} {invoice.currency.code}",
            ip_address=request.META.get('REMOTE_ADDR'),
            user_agent=request.META.get('HTTP_USER_AGENT', '')
        )
        
        serializer = self.get_serializer(invoice)
        return Response(serializer.data)


class PaymentViewSet(viewsets.ModelViewSet):
    """Payment ViewSet
    
    Payment creation is restricted to Customer Service and Finance staff only.
    Other staff members can view but not create payments.
    """
    permission_classes = [IsAuthenticated, CanManagePayments]
    http_method_names = ['get', 'post', 'head', 'options']
    
    def get_serializer_class(self):
        """Return appropriate serializer"""
        if self.action == 'create':
            from bfg.finance.serializers import PaymentCreateSerializer
            return PaymentCreateSerializer
        return PaymentSerializer

    
    def get_queryset(self):
        queryset = Payment.objects.filter(
            workspace=self.request.workspace
        ).select_related('customer', 'gateway', 'currency')
        
        # Filter by status
        status_filter = self.request.query_params.get('status')
        if status_filter:
            queryset = queryset.filter(status=status_filter)
        
        return queryset.order_by('-created_at')
    
    def perform_create(self, serializer):
        """Create payment using service"""
        from bfg.common.models import Customer
        from bfg.finance.models import PaymentGateway, Currency
        from bfg.finance.services import PaymentService
        from bfg.shop.models import Order
        from bfg.finance.models import Invoice
        from bfg.common.services import AuditService
        
        # Get or create customer
        customer_id = serializer.validated_data.get('customer_id')
        if customer_id:
            customer = Customer.objects.get(id=customer_id, workspace=self.request.workspace)
        else:
            # Use current user's customer
            customer, _ = Customer.objects.get_or_create(
                user=self.request.user,
                workspace=self.request.workspace,
                defaults={'is_active': True}
            )
        
        # Get required objects
        gateway = PaymentGateway.objects.get(
            id=serializer.validated_data['gateway_id'],
            workspace=self.request.workspace,
            is_active=True,
        )
        currency = Currency.objects.get(id=serializer.validated_data['currency_id'])
        
        # Get optional objects
        order = None
        if serializer.validated_data.get('order_id'):
            order = Order.objects.get(
                id=serializer.validated_data['order_id'],
                workspace=self.request.workspace
            )
        
        invoice = None
        if serializer.validated_data.get('invoice_id'):
            invoice = Invoice.objects.get(
                id=serializer.validated_data['invoice_id'],
                workspace=self.request.workspace
            )
        
        payment_method = None
        if serializer.validated_data.get('payment_method_id'):
            from bfg.finance.models import PaymentMethod
            payment_method = PaymentMethod.objects.get(
                id=serializer.validated_data['payment_method_id'],
                workspace=self.request.workspace,
                customer=customer,
                gateway=gateway,
                is_active=True,
            )
        
        # Create payment using service
        service = PaymentService(
            workspace=self.request.workspace,
            user=self.request.user
        )
        
        try:
            payment = service.create_payment(
                customer=customer,
                amount=serializer.validated_data['amount'],
                currency=currency,
                gateway=gateway,
                order=order,
                invoice=invoice,
                payment_method=payment_method,
            )
        except PaymentFailed as exc:
            raise serializers.ValidationError({
                'detail': exc.message,
                'code': exc.code,
            }) from exc
        
        serializer.instance = payment
        
        # Audit log
        audit = AuditService(workspace=self.request.workspace, user=self.request.user)
        description = f"Created payment of {payment.amount} {payment.currency.code}"
        if order:
            description += f" for Order #{order.id}"
        if invoice:
            description += f" for Invoice #{invoice.invoice_number}"
        
        audit.log_create(
            payment,
            description=description,
            ip_address=self.request.META.get('REMOTE_ADDR'),
            user_agent=self.request.META.get('HTTP_USER_AGENT', '')
        )
    
    @action(detail=True, methods=['post'])
    def process(self, request, pk=None):
        """Process payment"""
        payment = self.get_object()
        service = PaymentService(workspace=request.workspace, user=request.user)
        
        try:
            manual_confirmation = payment.gateway.gateway_type in {
                'bank_transfer', 'pay_in_store', 'custom',
            }
            payment = service.process_payment(
                payment,
                {'reference': request.data.get('reference', '')},
                manual_confirmation=manual_confirmation,
            )
            serializer = self.get_serializer(payment)
            return Response(serializer.data)
        except Exception as e:
            return Response(
                {'detail': str(e)},
                status=status.HTTP_400_BAD_REQUEST
            )

    @action(detail=False, methods=['post'])
    def intent(self, request):
        """
        Create a Stripe PaymentIntent for an existing order payment (staff/admin flow).

        This endpoint is used when staff need to take payment using the customer's saved
        PaymentMethod from admin pages. The payment completion is still finalized via
        Stripe webhook (payment.completed event triggers email notification).
        """
        class PaymentIntentRequestSerializer(serializers.Serializer):
            order_id = serializers.IntegerField()
            gateway_id = serializers.IntegerField(required=False, allow_null=True)
            payment_method_id = serializers.IntegerField()
            customer_id = serializers.IntegerField(required=False, allow_null=True)
            save_card = serializers.BooleanField(required=False, default=False)

        req_serializer = PaymentIntentRequestSerializer(data=request.data)
        req_serializer.is_valid(raise_exception=True)

        order_id = req_serializer.validated_data['order_id']
        gateway_id = req_serializer.validated_data.get('gateway_id')
        payment_method_id = req_serializer.validated_data['payment_method_id']
        customer_id = req_serializer.validated_data.get('customer_id')
        save_card = req_serializer.validated_data.get('save_card', False)

        # Load order
        try:
            order = Order.objects.get(id=order_id, workspace=request.workspace)
        except Order.DoesNotExist:
            return Response({'detail': 'Order not found'}, status=status.HTTP_404_NOT_FOUND)

        # Determine customer (default to order.customer for safety)
        customer = order.customer
        if customer_id and customer.id != customer_id:
            raise serializers.ValidationError({'customer_id': 'Customer does not match the order customer.'})

        # Select gateway
        if gateway_id:
            try:
                gateway = PaymentGateway.objects.get(
                    id=gateway_id,
                    workspace=request.workspace,
                    is_active=True,
                )
            except PaymentGateway.DoesNotExist:
                return Response({'detail': 'Payment gateway not found'}, status=status.HTTP_404_NOT_FOUND)
        else:
            gateway = PaymentGateway.objects.filter(workspace=request.workspace, is_active=True).first()
            if not gateway:
                return Response({'detail': 'No active payment gateway found'}, status=status.HTTP_400_BAD_REQUEST)

        from bfg.common.constants import get_default_currency_for_workspace
        default_currency_code = get_default_currency_for_workspace(request.workspace)
        try:
            currency = Currency.objects.get(code=default_currency_code, is_active=True)
        except Currency.DoesNotExist:
            currency = Currency.objects.filter(is_active=True).first()
            if not currency:
                return Response(
                    {'detail': 'No active currency found. Please configure a currency first.'},
                    status=status.HTTP_400_BAD_REQUEST
                )

        # Payment method must belong to this customer
        try:
            payment_method = PaymentMethod.objects.get(
                id=payment_method_id,
                workspace=request.workspace,
                customer=customer,
                gateway=gateway,
                is_active=True,
            )
        except PaymentMethod.DoesNotExist:
            return Response({'detail': 'Payment method not found'}, status=status.HTTP_404_NOT_FOUND)

        # Reuse existing pending payment for this order when possible (keeps invoice linkage)
        with transaction.atomic():
            order = Order.all_objects.select_for_update().get(
                pk=order.pk,
                workspace=request.workspace,
            )
            if order.payment_status == 'paid' or order.status in {'cancelled', 'refunded'}:
                raise serializers.ValidationError({
                    'order_id': 'This order is already paid or cannot accept payment.'
                })
            payment = Payment.all_objects.filter(
                workspace=request.workspace,
                order=order,
                customer=customer,
                gateway=gateway,
                payment_method=payment_method,
                amount=order.total,
                currency=currency,
                status='pending',
            ).first()
            conflicting_payment = Payment.all_objects.filter(
                workspace=request.workspace,
                order=order,
                customer=customer,
                status__in=['pending', 'processing'],
            ).exclude(pk=getattr(payment, 'pk', None)).exists()
            if conflicting_payment:
                raise serializers.ValidationError({
                    'order_id': 'This order already has a payment attempt with different payment details.'
                })
            if not payment:
                invoice = Invoice.objects.filter(
                    workspace=request.workspace,
                    order=order,
                ).order_by('-created_at').first()
                payment = PaymentService(
                    workspace=request.workspace,
                    user=request.user,
                ).create_payment(
                    customer=customer,
                    amount=order.total,
                    currency=currency,
                    gateway=gateway,
                    order=order,
                    invoice=invoice,
                    payment_method=payment_method,
                )

        # Generate gateway payload via plugin system (returns client_secret)
        from bfg.finance.gateways.loader import get_gateway_plugin
        plugin = get_gateway_plugin(gateway)
        if not plugin:
            return Response({'detail': 'Payment gateway plugin not available'}, status=status.HTTP_400_BAD_REQUEST)

        gateway_token = payment_method.gateway_token if payment_method else None
        stripe_payment_method_id = gateway_token if gateway_token and gateway_token.startswith('pm_') else None

        payment_intent = plugin.create_payment_intent(
            customer=customer,
            amount=payment.amount,
            currency=payment.currency,
            payment_method_id=stripe_payment_method_id,
            order_id=order.id,
            metadata={
                'payment_id': str(payment.id),
                'payment_number': payment.payment_number,
            },
            save_card=save_card,
            idempotency_key=f'bfg-payment-intent-{payment.pk}',
        )

        payment_intent_id = payment_intent.get('payment_intent_id') or payment_intent.get('id')
        if payment_intent_id and payment.gateway_transaction_id != payment_intent_id:
            payment.gateway_transaction_id = payment_intent_id
            payment.save(update_fields=['gateway_transaction_id'])

        return Response(
            {
                'payment_id': payment.id,
                'payment_number': payment.payment_number,
                'amount': str(payment.amount),
                'currency': currency.code,
                'gateway_payload': payment_intent,
                'status': payment.status
            },
            status=status.HTTP_201_CREATED
        )


class RefundViewSet(viewsets.ModelViewSet):
    """Immutable refund ledger; finance users can read and request refunds."""
    serializer_class = RefundSerializer
    permission_classes = [IsAuthenticated, CanManagePayments]
    http_method_names = ['get', 'post', 'head', 'options']

    def get_permissions(self):
        """Refund issuance requires payment update permission, not create permission."""
        classes = (
            [IsAuthenticated, CanProcessRefunds]
            if self.action in {'create', 'complete_manual', 'handlers'}
            else self.permission_classes
        )
        return [permission_class() for permission_class in classes]
    
    def get_queryset(self):
        queryset = Refund.objects.filter(
            payment__workspace=self.request.workspace
        ).select_related(
            'payment__customer', 'payment__currency',
            'handling__forwarded_to__user',
        ).order_by('-created_at')
        payment_id = self.request.query_params.get('payment')
        if payment_id:
            try:
                queryset = queryset.filter(payment_id=int(payment_id))
            except (TypeError, ValueError):
                return queryset.none()
        order_id = self.request.query_params.get('order')
        if order_id:
            try:
                queryset = queryset.filter(payment__order_id=int(order_id))
            except (TypeError, ValueError):
                return queryset.none()
        idempotency_key = (self.request.query_params.get('idempotency_key') or '').strip()
        if idempotency_key:
            queryset = queryset.filter(idempotency_key=idempotency_key)
        return queryset

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        refund = serializer.instance
        replayed = getattr(refund, '_idempotent_replay', False)
        response_status = status.HTTP_200_OK if replayed else status.HTTP_201_CREATED
        if replayed and refund.status == 'failed':
            response_status = status.HTTP_409_CONFLICT
        return Response(
            self.get_serializer(refund).data,
            status=response_status,
            headers=self.get_success_headers(serializer.data),
        )
    
    def perform_create(self, serializer):
        """Create refund using service for validation"""
        from bfg.finance.services import PaymentService
        from bfg.common.services import AuditService
        from decimal import Decimal
        
        payment = serializer.validated_data['payment']
        amount = Decimal(str(serializer.validated_data['amount']))
        reason = serializer.validated_data.get('reason', '')
        processing_method = serializer.validated_data.get('processing_method', 'original_gateway')
        forwarded_to = serializer.validated_data.get('handling', {}).get('forwarded_to_id')
        idempotency_key = (self.request.headers.get('Idempotency-Key') or '').strip()
        if not idempotency_key:
            from rest_framework.exceptions import ValidationError
            raise ValidationError({'idempotency_key': 'Idempotency-Key header is required.'})
        
        # Use service to create refund (validates amount doesn't exceed payment)
        service = PaymentService(
            workspace=self.request.workspace,
            user=self.request.user
        )
        
        try:
            if processing_method == 'manual':
                refund = service.create_manual_refund(
                    payment=payment,
                    amount=amount,
                    reason=reason,
                    idempotency_key=idempotency_key,
                    forwarded_to=forwarded_to,
                )
            else:
                refund = service.create_refund(
                    payment=payment,
                    amount=amount,
                    reason=reason,
                    idempotency_key=idempotency_key,
                )
            serializer.instance = refund
            
            if not getattr(refund, '_idempotent_replay', False):
                audit = AuditService(workspace=self.request.workspace, user=self.request.user)
                description = f"Created refund of {refund.amount} {payment.currency.code} for Payment #{payment.id}"
                if reason:
                    description += f" - Reason: {reason}"
                audit.log_create(
                    refund,
                    description=description,
                    ip_address=self.request.META.get('REMOTE_ADDR'),
                    user_agent=self.request.META.get('HTTP_USER_AGENT', '')
                )
        except Exception as e:
            from rest_framework.exceptions import ValidationError
            raise ValidationError({'detail': str(e)})

    @action(detail=True, methods=['post'], url_path='complete-manual')
    def complete_manual(self, request, pk=None):
        """Explicitly confirm money was sent outside the original gateway."""
        from bfg.finance.services import PaymentService

        refund = self.get_object()
        if RefundHandling.method_for(refund) != RefundHandling.Method.MANUAL:
            return Response(
                {'detail': 'Only manually processed refunds can be completed here.'},
                status=status.HTTP_409_CONFLICT,
            )
        service = PaymentService(workspace=request.workspace, user=request.user)
        refund = service._finalize_confirmed_refund(
            refund.pk,
            f'manual-{refund.pk}',
            completed_by=request.user,
        )
        return Response(self.get_serializer(refund).data)

    @action(detail=False, methods=['get'], url_path='handlers')
    def handlers(self, request):
        """Active staff users eligible to receive a manual refund handoff."""
        from django.db.models import Q
        from bfg.common.models import StaffMember
        from bfg.common.serializers import StaffMemberSerializer

        queryset = StaffMember.all_objects.filter(
            workspace=request.workspace,
            is_active=True,
            user__is_active=True,
        ).select_related('user', 'role')
        search = (request.query_params.get('search') or '').strip()
        if search:
            queryset = queryset.filter(
                Q(user__first_name__icontains=search)
                | Q(user__last_name__icontains=search)
                | Q(user__username__icontains=search)
                | Q(user__email__icontains=search)
            )
        queryset = queryset.order_by('user__first_name', 'user__last_name', 'user__username', 'pk')
        page = self.paginate_queryset(queryset)
        if page is not None:
            data = StaffMemberSerializer(page, many=True, context={'request': request}).data
            return self.get_paginated_response(data)
        return Response(StaffMemberSerializer(queryset, many=True, context={'request': request}).data)


class TaxRateViewSet(viewsets.ModelViewSet):
    """Tax rate ViewSet. Reads: any staff. Writes: admin only."""
    serializer_class = TaxRateSerializer
    permission_classes = [IsAuthenticated, StaffReadAdminWrite]
    
    def get_queryset(self):
        return TaxRate.objects.filter(workspace=self.request.workspace)

    def perform_create(self, serializer):
        serializer.save(workspace=self.request.workspace)


class TransactionViewSet(viewsets.ReadOnlyModelViewSet):
    """Transaction ViewSet (Read-only)"""
    serializer_class = TransactionSerializer
    permission_classes = [IsAuthenticated, IsWorkspaceStaff]
    
    def get_queryset(self):
        return Transaction.objects.filter(
            workspace=self.request.workspace
        ).select_related('customer', 'currency').order_by('-created_at')


def _get_workspace(request):
    workspace = getattr(request, 'workspace', None)
    if not workspace:
        from rest_framework.exceptions import NotFound
        raise NotFound("No workspace available. Ensure X-Workspace-ID header is set.")
    return workspace


def _get_customer_for_user(request):
    """Return Customer for request.user in request.workspace, or None."""
    from bfg.common.models import Customer
    workspace = _get_workspace(request)
    return Customer.objects.filter(workspace=workspace, user=request.user).first()


def _is_workspace_staff(request):
    """True if request.user is staff (or superuser) for request.workspace."""
    if not request.user or not request.user.is_authenticated:
        return False
    if getattr(request.user, 'is_superuser', False):
        return True
    from bfg.common.models import StaffMember
    workspace = getattr(request, 'workspace', None)
    if not workspace:
        return False
    return StaffMember.objects.filter(
        workspace=workspace, user=request.user, is_active=True
    ).exists()


class WalletViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Admin wallet ViewSet — staff only.

    Read-only listing of every wallet in the workspace. Customers should
    use ``/api/v1/me/wallets/`` to view their own wallets and submit
    withdrawals.
    """
    serializer_class = WalletSerializer
    permission_classes = [IsAuthenticated, IsWorkspaceStaff]

    def get_queryset(self):
        workspace = _get_workspace(self.request)
        return Wallet.objects.filter(workspace=workspace).select_related('customer', 'currency')


class WithdrawalRequestViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Admin withdrawal request ViewSet — staff only.

    Lists every workspace withdrawal request and exposes approve/reject
    actions. Customers should use ``/api/v1/me/withdrawal-requests/``
    for their own filings.
    """
    serializer_class = WithdrawalRequestSerializer
    permission_classes = [IsAuthenticated, IsWorkspaceStaff]

    def get_queryset(self):
        workspace = _get_workspace(self.request)
        return WithdrawalRequest.objects.filter(
            wallet__workspace=workspace,
        ).select_related('wallet', 'wallet__customer', 'requested_by', 'approved_by')

    @action(detail=True, methods=['post'], url_path='approve')
    def approve(self, request, pk=None):
        """Staff: approve withdrawal, deduct cash_balance and create Transaction via WalletService."""
        from django.db import transaction as db_transaction
        if not _is_workspace_staff(request):
            return Response({'detail': 'Only staff can approve withdrawals.'}, status=status.HTTP_403_FORBIDDEN)
        wr = self.get_object()
        if wr.status != 'pending':
            return Response({'detail': f'Request is not pending (status={wr.status}).'}, status=status.HTTP_400_BAD_REQUEST)
        if wr.wallet.cash_balance < wr.amount:
            return Response({'detail': 'Insufficient wallet cash balance.'}, status=status.HTTP_400_BAD_REQUEST)
        wallet_svc = WalletService(workspace=wr.wallet.workspace, user=request.user)
        try:
            with db_transaction.atomic():
                t = wallet_svc.record_wallet_transaction(
                    wr.wallet,
                    -wr.amount,
                    'cash',
                    'withdrawal',
                    source_type='withdrawal_request',
                    source_id=wr.id,
                    description=f'Withdrawal #{wr.id}',
                    created_by=request.user,
                )
                wr.transaction = t
                wr.status = 'completed'
                wr.approved_by = request.user
                wr.approved_at = timezone.now()
                wr.completed_at = timezone.now()
                wr.save(update_fields=['transaction', 'status', 'approved_by', 'approved_at', 'completed_at'])
        except InsufficientFunds as e:
            return Response(
                {'detail': str(e.message), 'code': getattr(e, 'code', 'insufficient_funds')},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(WithdrawalRequestSerializer(wr).data)

    @action(detail=True, methods=['post'], url_path='reject')
    def reject(self, request, pk=None):
        """Staff: reject withdrawal."""
        if not _is_workspace_staff(request):
            return Response({'detail': 'Only staff can reject withdrawals.'}, status=status.HTTP_403_FORBIDDEN)
        wr = self.get_object()
        if wr.status != 'pending':
            return Response({'detail': f'Request is not pending (status={wr.status}).'}, status=status.HTTP_400_BAD_REQUEST)
        rejection_reason = (request.data.get('rejection_reason') or '').strip()
        wr.status = 'rejected'
        wr.rejection_reason = rejection_reason
        wr.approved_by = request.user
        wr.approved_at = timezone.now()
        wr.save(update_fields=['status', 'rejection_reason', 'approved_by', 'approved_at'])
        return Response(WithdrawalRequestSerializer(wr).data)
