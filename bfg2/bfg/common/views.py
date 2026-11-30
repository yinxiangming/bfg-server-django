"""
BFG Common Module API Views

ViewSets for common module
"""

import importlib
import re

from django.apps import apps
from django.db import transaction
from django.db.models import Prefetch
from django.db.models.deletion import ProtectedError
from rest_framework import viewsets, status, mixins
from rest_framework.exceptions import APIException
from rest_framework.filters import SearchFilter
from rest_framework.views import APIView
from rest_framework.decorators import action, api_view, permission_classes
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated, AllowAny

from bfg.core.permissions import IsWorkspaceAdmin, IsWorkspaceStaff, IsOwnerOrStaff, StaffReadAdminWrite
from bfg.core.read_only import exempt_from_read_only
from bfg.common.models import Workspace, Customer, Address, CustomerSegment, CustomerTag, User, UserPreferences, StaffRole, EmailConfig, SocialAuthConfig
from bfg.common.serializers import (
    WorkspaceSerializer,
    CustomerListSerializer,
    CustomerDetailSerializer,
    AddressSerializer,
    SettingsSerializer,
    EmailConfigSerializer,
    SocialAuthConfigSerializer,
    CustomerSegmentSerializer,
    CustomerTagSerializer,
    MeSerializer,
    ChangePasswordSerializer,
    ResetPasswordSerializer,
    UserPreferencesSerializer,
    StaffRoleSerializer,
)
from bfg.common.services import WorkspaceService, CustomerService, AddressService, UserService
from bfg.common.utils import get_required_workspace
from bfg.common.constants import get_default_currency_for_workspace, DEFAULT_CURRENCY_CODE

# Strip known footer menu name prefixes (e.g. "footer-", localized equivalents)
FOOTER_MENU_NAME_PREFIXES = ('footer-')


def _strip_footer_menu_name_prefix(name: str) -> str:
    for prefix in FOOTER_MENU_NAME_PREFIXES:
        if name.startswith(prefix):
            name = name[len(prefix):]
            break
    return name.title()


def _serialize_storefront_menu_item(item) -> dict:
    """
    Storefront menu item for header/footer: includes kind and category_slug for store theme merged nav.
    Precedence: post > page > /category/<slug> pattern > plain link.
    """
    post = item.post
    page = item.page
    url = (item.url or "").strip()
    kind = "link"
    category_slug = None
    if item.post_id and post:
        kind = "post"
        url = f"/posts/{post.slug}"
    elif item.post_id:
        kind = "post"
    elif item.page_id and page:
        kind = "page"
        url = f"/{page.slug}"
    elif item.page_id:
        kind = "page"
    else:
        m = re.match(r"^/?category/([^/?#]+)/?$", url)
        if m:
            kind = "category"
            category_slug = m.group(1)
    return {
        "title": item.title,
        "url": url or "/",
        "order": item.order,
        "open_in_new_tab": item.open_in_new_tab,
        "kind": kind,
        "category_slug": category_slug,
        "page_slug": page.slug if page else None,
        "post_slug": post.slug if post else None,
    }


class WorkspaceViewSet(viewsets.ModelViewSet):
    """
    Workspace management ViewSet
    
    Only admins can create/update/delete workspaces
    Superusers can create workspaces without being staff
    """
    serializer_class = WorkspaceSerializer
    permission_classes = [IsAuthenticated, StaffReadAdminWrite]

    def get_permissions(self):
        # ``create`` is special — first-workspace bootstrap or superuser only;
        # the actual gating lives in ``perform_create``.
        if self.action == 'create':
            return [IsAuthenticated()]
        # ``list`` is also any-authenticated — get_queryset already scopes to
        # the caller's own workspaces, and an authenticated user with no
        # memberships should still be able to call GET /workspaces/ and see
        # an empty list (e.g. immediately after registration, before
        # creating their first workspace).
        if self.action == 'list':
            return [IsAuthenticated()]
        return super().get_permissions()
    
    @action(detail=True, methods=['get'], url_path='staff-directory')
    def staff_directory(self, request, pk=None):
        from bfg.common.models import StaffMember
        from rest_framework.exceptions import NotFound
        from rest_framework.pagination import PageNumberPagination

        workspace = self.get_object()
        if getattr(request, 'workspace', None) != workspace:
            raise NotFound()
        members = StaffMember.objects.filter(workspace=workspace, is_active=True, user__is_active=True).select_related(
            'user', 'role'
        ).order_by('user__first_name', 'user__last_name', 'pk')
        paginator = PageNumberPagination()
        paginator.page_size = 10
        rows = paginator.paginate_queryset(members, request, view=self)
        return paginator.get_paginated_response([{
            'id': member.pk, 'name': member.user.get_full_name() or member.user.username,
            'role': member.role.name, 'email': member.user.email, 'phone': member.user.phone,
        } for member in rows])

    def get_queryset(self):
        """Get workspaces for current user"""
        user = self.request.user

        # Superusers can see all workspaces
        if user.is_superuser:
            return Workspace.objects.filter(is_active=True)

        # Get workspaces where user is a staff member. ``StaffMember.objects``
        # is tenant-scoped (filters to the current request workspace), but the
        # whole point of this endpoint is to enumerate every workspace the
        # caller belongs to — use ``all_objects`` for the cross-tenant lookup.
        from bfg.common.models import StaffMember
        staff_workspaces = StaffMember.all_objects.filter(
            user=user,
            is_active=True,
        ).values_list('workspace_id', flat=True)

        return Workspace.objects.filter(
            id__in=staff_workspaces,
            is_active=True,
        )
    
    def perform_create(self, serializer):
        """Create workspace using service"""
        user = self.request.user
        
        # Allow superuser to create workspace
        if user.is_superuser:
            pass
        # Allow if this is the first workspace (system initialization)
        elif Workspace.objects.count() == 0:
            pass
        # For non-superusers with existing workspaces, check if they're admin
        else:
            from bfg.core.permissions import IsWorkspaceAdmin
            if not IsWorkspaceAdmin().has_permission(self.request, self):
                from rest_framework.exceptions import PermissionDenied
                raise PermissionDenied(
                    "Only superusers can create workspaces, or this must be the first workspace in the system"
                )
        
        service = WorkspaceService(user=self.request.user)
        workspace = service.create_workspace(
            name=serializer.validated_data['name'],
            slug=serializer.validated_data.get('slug'),
            owner_user=self.request.user,
            **{k: v for k, v in serializer.validated_data.items() if k not in ['name', 'slug']}
        )
        serializer.instance = workspace


class CustomerViewSet(viewsets.ModelViewSet):
    """
    Admin customer management ViewSet — staff only.

    Customers should hit ``/api/v1/me/`` (and the storefront / account API)
    for their own data. This endpoint backs the admin /admin/store/customers
    page and returns the workspace's full customer list, so non-staff are
    rejected outright rather than silently scope-filtered.
    """
    permission_classes = [IsAuthenticated, IsWorkspaceStaff]
    filter_backends = [SearchFilter]
    search_fields = [
        'user__first_name',
        'user__last_name',
        'user__email',
        'user__phone',
        'company_name',
        'customer_number'
    ]
    
    def get_serializer_class(self):
        """Return appropriate serializer based on action"""
        if self.action == 'retrieve':
            return CustomerDetailSerializer
        return CustomerListSerializer
    
    def get_queryset(self):
        """Get customers based on permissions"""
        workspace = getattr(self.request, 'workspace', None)
        if not workspace:
            from rest_framework.exceptions import NotFound
            raise NotFound("No workspace available. Please ensure a workspace exists and is active.")
        
        user = self.request.user
        
        # Superuser or staff can see all customers
        from bfg.common.models import StaffMember
        is_staff = user.is_superuser or StaffMember.objects.filter(
            workspace=workspace,
            user=user,
            is_active=True
        ).exists()
        
        if is_staff:
            qs = Customer.objects.filter(
                workspace=workspace
            ).select_related('user')
        else:
            qs = Customer.objects.filter(
                workspace=workspace,
                user=user
            ).select_related('user')
        if self.action == 'retrieve':
            qs = qs.prefetch_related('addresses')
        else:
            # `total_spent` column on the admin list. Annotated here rather than
            # computed per row so the page stays one query instead of N+1.
            from django.db.models import DecimalField, Q, Sum
            from django.db.models.functions import Coalesce

            from bfg.common.serializers import SPEND_PAYMENT_STATUS

            qs = qs.annotate(
                total_spent=Coalesce(
                    Sum('orders__total', filter=Q(orders__payment_status=SPEND_PAYMENT_STATUS)),
                    0,
                    output_field=DecimalField(max_digits=12, decimal_places=2),
                )
            )
        return qs
    
    def perform_create(self, serializer):
        """Create customer using service"""
        service = CustomerService(
            workspace=self.request.workspace,
            user=self.request.user
        )
        validated = dict(serializer.validated_data)
        user_id = validated.pop('user_id', None)
        target_user = self.request.user
        if user_id is not None:
            target_user = User.objects.get(id=user_id)
        customer = service.create_customer(
            user=target_user,
            workspace=self.request.workspace,
            **validated
        )
        serializer.instance = customer
    
    @action(detail=True, methods=['get'], url_path='wallet')
    def wallet(self, request, pk=None):
        """Get customer wallet information"""
        customer = self.get_object()
        service = CustomerService(
            workspace=request.workspace,
            user=request.user
        )
        wallet_data = service.get_wallet(customer)
        return Response(wallet_data)
    
    @action(detail=True, methods=['post'], url_path='wallet/topup')
    def wallet_topup(self, request, pk=None):
        """Top up customer wallet"""
        customer = self.get_object()
        amount = request.data.get('amount')
        note = request.data.get('note', 'Manual top-up by admin')
        
        if not amount:
            return Response({'error': 'Amount is required'}, status=status.HTTP_400_BAD_REQUEST)
        
        service = CustomerService(
            workspace=request.workspace,
            user=request.user
        )
        
        try:
            wallet_data = service.topup_wallet(customer, amount, note, request.user)
            return Response(wallet_data)
        except ValueError as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
    
    @action(detail=True, methods=['get'], url_path='wallet/transactions')
    def wallet_transactions(self, request, pk=None):
        """Get customer wallet transactions with pagination"""
        customer = self.get_object()
        
        # Check if finance module is available
        try:
            from bfg.finance.models import Transaction
            from bfg.finance.serializers import TransactionSerializer
        except ImportError:
            # Return empty list if finance module not available
            return Response({
                'count': 0,
                'next': None,
                'previous': None,
                'results': []
            })
        
        # Get pagination parameters
        page = int(request.query_params.get('page', 1))
        page_size = int(request.query_params.get('page_size', 10))
        
        # Get transactions for customer
        queryset = Transaction.objects.filter(
            customer=customer,
            workspace=request.workspace
        ).select_related('currency', 'payment', 'invoice', 'created_by').order_by('-created_at')
        
        # Calculate pagination
        total = queryset.count()
        start = (page - 1) * page_size
        end = start + page_size
        
        transactions = queryset[start:end]
        serializer = TransactionSerializer(transactions, many=True)
        
        return Response({
            'count': total,
            'next': f'{request.path}?page={page + 1}&page_size={page_size}' if end < total else None,
            'previous': f'{request.path}?page={page - 1}&page_size={page_size}' if page > 1 else None,
            'results': serializer.data
        })
    
    @action(detail=True, methods=['get'], url_path='messages')
    def messages(self, request, pk=None):
        """Get customer messages (inbox)"""
        customer = self.get_object()
        
        # Check if inbox module is available
        try:
            from bfg.inbox.models import MessageRecipient
            from bfg.inbox.serializers import MessageRecipientSerializer
        except ImportError:
            # Return empty list if inbox module not available
            return Response({
                'count': 0,
                'next': None,
                'previous': None,
                'results': []
            })
        
        # Get pagination parameters
        page = int(request.query_params.get('page', 1))
        page_size = int(request.query_params.get('page_size', 20))
        
        # Get messages for customer
        queryset = MessageRecipient.objects.filter(
            recipient=customer,
            is_deleted=False
        ).select_related('message', 'message__sender', 'recipient').order_by('-delivered_at')
        
        # Calculate pagination
        total = queryset.count()
        start = (page - 1) * page_size
        end = start + page_size
        
        message_recipients = queryset[start:end]
        serializer = MessageRecipientSerializer(message_recipients, many=True, context={'request': request})
        
        return Response({
            'count': total,
            'next': f'{request.path}?page={page + 1}&page_size={page_size}' if end < total else None,
            'previous': f'{request.path}?page={page - 1}&page_size={page_size}' if page > 1 else None,
            'results': serializer.data
        })
    
    @action(detail=True, methods=['post'], url_path='send-message')
    def send_message(self, request, pk=None):
        """Send message to customer"""
        customer = self.get_object()
        
        # Check if inbox module is available
        try:
            from bfg.inbox.services import MessageService
        except ImportError:
            return Response(
                {'detail': 'Inbox module is not available'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        subject = request.data.get('subject')
        message_content = request.data.get('message')
        
        if not subject or not message_content:
            return Response(
                {'detail': 'subject and message are required'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # Send message using MessageService
        service = MessageService(
            workspace=request.workspace,
            user=request.user
        )
        
        try:
            msg = service.send_message(
                recipients=[customer],
                subject=subject,
                message=message_content,
                message_type='message'
            )
            
            from bfg.inbox.serializers import MessageSerializer
            serializer = MessageSerializer(msg, context={'request': request})
            
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        except Exception as e:
            return Response(
                {'detail': str(e)},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


class AddressViewSet(viewsets.ModelViewSet):
    """
    Address management ViewSet
    
    Users can only access addresses attached to their own objects
    """
    serializer_class = AddressSerializer
    permission_classes = [IsAuthenticated, IsOwnerOrStaff]
    
    def get_queryset(self):
        """Get addresses for current workspace"""
        workspace = self.request.workspace
        user = self.request.user
        
        # Staff members can access all addresses in workspace
        is_staff = getattr(self.request, 'is_staff_member', False) or user.is_superuser
        
        queryset = Address.objects.filter(workspace=workspace)
        
        if is_staff:
            # Staff can see all addresses, optionally filter by customer if provided
            customer_id = self.request.query_params.get('customer')
            if customer_id:
                from bfg.common.models import Customer
                from django.contrib.contenttypes.models import ContentType
                
                customer = Customer.objects.filter(
                    id=customer_id,
                    workspace=workspace
                ).first()
                
                if customer:
                    content_type = ContentType.objects.get_for_model(Customer)
                    queryset = queryset.filter(
                        content_type=content_type,
                        object_id=customer.id
                    )
                else:
                    queryset = queryset.none()
            elif self.request.query_params.get('scope') == 'workspace':
                # The workspace's own addresses (stores, warehouses, brands), none of its customers'
                queryset = queryset.filter(content_type__isnull=True)
            # Otherwise staff see every address in the workspace
        else:
            # If not staff, filter to user's own addresses (via Customer)
            from bfg.common.models import Customer
            from django.contrib.contenttypes.models import ContentType
            
            customer = Customer.objects.filter(
                workspace=workspace,
                user=user
            ).first()
            
            if customer:
                content_type = ContentType.objects.get_for_model(Customer)
                queryset = queryset.filter(
                    content_type=content_type,
                    object_id=customer.id
                )
            else:
                queryset = queryset.none()
        
        return queryset.order_by('-is_default', '-created_at')
    
    def perform_create(self, serializer):
        """Create address using service"""
        from bfg.common.models import Customer
        from bfg.common.services import AddressService
        from rest_framework.exceptions import ValidationError
        
        # Staff members can create addresses without customer link (for warehouses, stores, etc.)
        is_staff = getattr(self.request, 'is_staff_member', False)
        
        service = AddressService(
            workspace=self.request.workspace,
            user=self.request.user
        )
        
        if is_staff:
            # Staff can create standalone addresses
            
            # Check if creating for a specific customer (from serializer or request data)
            customer_id = serializer.validated_data.pop('customer_id', None) or self.request.data.get('customer_id')
            if customer_id:
                try:
                    customer = Customer.objects.get(
                        id=customer_id,
                        workspace=self.request.workspace
                    )
                    content_object = customer
                except Customer.DoesNotExist:
                    raise ValidationError({'customer_id': f'Customer with id {customer_id} not found.'})
            else:
                # Create without content_object for system addresses
                content_object = None
        else:
            # Regular users must have a customer profile
            # Check if customer_id is provided in request
            customer_id = serializer.validated_data.pop('customer_id', None) or self.request.data.get('customer_id')
            
            if customer_id:
                # If customer_id is provided, use it
                try:
                    customer = Customer.objects.get(
                        id=customer_id,
                        workspace=self.request.workspace
                    )
                    content_object = customer
                except Customer.DoesNotExist:
                    raise ValidationError({'customer_id': f'Customer with id {customer_id} not found.'})
            else:
                # Try to get customer from current user
                try:
                    customer = Customer.objects.get(
                        workspace=self.request.workspace,
                        user=self.request.user
                    )
                    content_object = customer
                except Customer.DoesNotExist:
                    raise ValidationError({
                        'customer_id': 'Customer profile not found. Please provide a customer_id or ensure you have a customer profile.'
                    })
        
        if content_object:
            address = service.create_address(
                content_object=content_object,
                **serializer.validated_data
            )
        else:
            # Create address directly without GenericForeignKey
            from bfg.common.models import Address
            address = Address.objects.create(
                workspace=self.request.workspace,
                **serializer.validated_data
            )
        
        serializer.instance = address

    
    def perform_update(self, serializer):
        """Update address using service"""
        service = AddressService(
            workspace=self.request.workspace,
            user=self.request.user
        )
        
        address = service.update_address(
            serializer.instance,
            **serializer.validated_data
        )
        serializer.instance = address
    
    def perform_destroy(self, instance):
        """Delete address using service"""
        service = AddressService(
            workspace=self.request.workspace,
            user=self.request.user
        )
        service.delete_address(instance)
    
    @action(detail=False, methods=['get'])
    def default(self, request):
        """Get default address for current user"""
        from bfg.common.models import Customer
        
        customer = Customer.objects.get(
            workspace=request.workspace,
            user=request.user
        )
        
        service = AddressService(
            workspace=request.workspace,
            user=request.user
        )
        
        address = service.get_default_address(customer)
        
        if not address:
            return Response(
                {'detail': 'No default address found'},
                status=status.HTTP_404_NOT_FOUND
            )
        
        serializer = self.get_serializer(address)
        return Response(serializer.data)


def _model_file_url(field_file):
    """URL for an ImageField/FileField, or '' when nothing is attached.

    ``.url`` raises ValueError on an empty field, and the storefront config is
    built for anonymous callers where an exception means a blank storefront.
    """
    try:
        return field_file.url if field_file else ''
    except (ValueError, AttributeError):
        return ''


class SettingsViewSet(viewsets.ModelViewSet):
    """
    Workspace settings management ViewSet.

    Any staff member can read settings (the admin UI loads them on every
    page to render layout/branding/theme). Mutations stay admin-only.
    """
    serializer_class = SettingsSerializer
    permission_classes = [IsAuthenticated, StaffReadAdminWrite]
    http_method_names = ['get', 'put', 'patch']  # No create/delete
    
    def get_queryset(self):
        """Get settings for current workspace"""
        from bfg.common.models import Settings
        return Settings.objects.filter(workspace=self.request.workspace)
    
    def get_object(self):
        """Get or create settings for current workspace"""
        from bfg.common.services import SettingsService
        
        service = SettingsService(
            workspace=self.request.workspace,
            user=self.request.user
        )
        
        return service.get_or_create_settings(self.request.workspace)
    
    def perform_update(self, serializer):
        """Update settings using service; invalidate storefront config cache."""
        from django.core.cache import cache
        from bfg.common.services import SettingsService

        service = SettingsService(
            workspace=self.request.workspace,
            user=self.request.user
        )

        settings = service.update_settings(
            serializer.instance,
            **serializer.validated_data
        )
        serializer.instance = settings
        # Invalidate storefront config cache so footer/header reflect new settings
        wid = getattr(settings.workspace, 'id', None) or getattr(settings, 'workspace_id', None)
        if wid is not None:
            from bfg.common.storefront_cache import invalidate_storefront_config_cache

            invalidate_storefront_config_cache(wid)
    
    @action(detail=False, methods=['post'])
    def enable_feature(self, request):
        """
        Enable a feature
        
        POST /api/v1/settings/enable_feature/
        Body: {"feature": "shop"}
        """
        from bfg.common.services import SettingsService
        
        feature_name = request.data.get('feature')
        if not feature_name:
            return Response(
                {'detail': 'Feature name is required'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        service = SettingsService(
            workspace=request.workspace,
            user=request.user
        )
        
        settings = service.get_or_create_settings(request.workspace)
        settings = service.enable_feature(settings, feature_name)
        
        serializer = self.get_serializer(settings)
        return Response(serializer.data)
    
    @action(detail=False, methods=['post'])
    def disable_feature(self, request):
        """
        Disable a feature

        POST /api/v1/settings/disable_feature/
        Body: {"feature": "shop"}
        """
        from bfg.common.services import SettingsService

        feature_name = request.data.get('feature')
        if not feature_name:
            return Response(
                {'detail': 'Feature name is required'},
                status=status.HTTP_400_BAD_REQUEST
            )

        service = SettingsService(
            workspace=request.workspace,
            user=request.user
        )

        settings = service.get_or_create_settings(request.workspace)
        settings = service.disable_feature(settings, feature_name)

        serializer = self.get_serializer(settings)
        return Response(serializer.data)

    @action(detail=False, methods=['get'], permission_classes=[AllowAny])
    def storefront(self, request):
        """
        Public read-only storefront config: sanitized Settings + header/footer menus.
        GET /api/v1/settings/storefront/?lang=en
        Cached by workspace (and optional lang).
        """
        from django.core.cache import cache
        from bfg.common.models import Settings
        from bfg.common.services import SettingsService

        workspace = getattr(request, 'workspace', None)
        if not workspace:
            return Response(
                {'detail': 'No workspace available'},
                status=status.HTTP_404_NOT_FOUND
            )

        from django.conf import settings as django_settings
        from bfg.common.cache_policy import cache_ttl
        from bfg.common.storefront_cache import storefront_config_cache_key
        # Imported here, not at module scope: bfg.shop depends on bfg.common models, so a
        # top-level import would close the cycle.
        from bfg.shop.services.storefront_display_service import get_storefront_display_settings

        lang = request.query_params.get('lang', 'en')
        cache_key = storefront_config_cache_key(workspace.id, lang)

        cached = cache.get(cache_key)
        if cached is not None and not django_settings.DEBUG:
            return Response(self._with_read_only(workspace, cached))

        service = SettingsService(workspace=workspace, user=request.user)
        settings_obj = service.get_or_create_settings(workspace)

        general_custom = (settings_obj.custom_settings or {}).get('general') or {}
        storefront_ui = (settings_obj.custom_settings or {}).get('storefront_ui') or {}
        shop_custom = (settings_obj.custom_settings or {}).get('shop') or {}
        analytics_custom = (settings_obj.custom_settings or {}).get('analytics') or {}
        web_custom = (settings_obj.custom_settings or {}).get('web') or {}
        default_header_options = {
            'show_search': True,
            'show_cart': True,
            'show_language_switcher': True,
            'show_style_selector': True,
            'show_login': True,
            'show_register': False,
        }
        header_options = storefront_ui.get('header_options')
        if isinstance(header_options, dict):
            default_header_options = {**default_header_options, **header_options}
        default_language = (
            getattr(settings_obj, 'default_language', None)
            or general_custom.get('default_language')
            or 'en'
        )
        supported_languages = getattr(settings_obj, 'supported_languages', None) or [default_language]

        # Allowed color modes: a list like ['light', 'dark']. Mirrors the
        # `languages` pattern — if only one entry is configured, the
        # frontend hides the mode switcher and forces that mode.
        ALL_COLOR_MODES = ['light', 'dark']
        raw_modes = storefront_ui.get('allowed_color_modes')
        if isinstance(raw_modes, list):
            allowed_color_modes = [m for m in raw_modes if m in ALL_COLOR_MODES]
            if not allowed_color_modes:
                allowed_color_modes = ALL_COLOR_MODES
        else:
            allowed_color_modes = ALL_COLOR_MODES
        default_color_mode = storefront_ui.get('default_color_mode')
        if default_color_mode not in ('light', 'dark', 'system'):
            default_color_mode = 'system' if len(allowed_color_modes) > 1 else allowed_color_modes[0]
        # If the configured default isn't in the allowed set, fall back to
        # the first allowed mode so the frontend never gets an unreachable
        # mode preselected.
        if default_color_mode in ('light', 'dark') and default_color_mode not in allowed_color_modes:
            default_color_mode = allowed_color_modes[0]

        default_currency = str(settings_obj.default_currency or DEFAULT_CURRENCY_CODE).strip().upper()
        raw_supported_currencies = (
            storefront_ui.get('supported_currencies')
            or shop_custom.get('supported_currencies')
            or general_custom.get('supported_currencies')
        )
        if isinstance(raw_supported_currencies, list):
            supported_currencies = []
            for code in raw_supported_currencies:
                normalized_code = str(code or '').strip().upper()
                if normalized_code and normalized_code not in supported_currencies:
                    supported_currencies.append(normalized_code)
        else:
            supported_currencies = []
        if default_currency and default_currency not in supported_currencies:
            supported_currencies.insert(0, default_currency)
        if not supported_currencies:
            supported_currencies = [DEFAULT_CURRENCY_CODE]

        from bfg.common.extensions.services import availability as extension_availability

        payload = {
            'workspace_id': workspace.id,
            'workspace_slug': workspace.slug,
            'site_name': settings_obj.site_name or general_custom.get('site_name', '') or '',
            'site_description': settings_obj.site_description or general_custom.get('site_description', '') or '',
            'seo_default_title': str(web_custom.get('seo_default_title') or ''),
            'seo_default_description': str(web_custom.get('seo_default_description') or ''),
            'contact_email': settings_obj.contact_email or general_custom.get('contact_email', '') or '',
            'support_email': settings_obj.support_email or '',
            'contact_phone': settings_obj.contact_phone or general_custom.get('contact_phone', '') or '',
            'contact_address': str(general_custom.get('contact_address') or ''),
            'facebook_url': settings_obj.facebook_url or '',
            'twitter_url': settings_obj.twitter_url or '',
            'instagram_url': settings_obj.instagram_url or '',
            'default_currency': default_currency,
            'supported_currencies': supported_currencies,
            # ISO 3166-1 alpha-2 or ''. The storefront uses it for hreflang region, schema.org
            # shipping destination and areaServed, and omits those claims when it is blank.
            'country': (settings_obj.country or '').upper(),
            'top_bar_announcement': general_custom.get('top_bar_announcement', ''),
            'footer_copyright': general_custom.get('footer_copyright', ''),
            'site_announcement': general_custom.get('site_announcement', ''),
            'footer_contact': general_custom.get('footer_contact', ''),
            'header_menus': [],
            'footer_menus': [],
            'footer_menu_groups': [],
            'default_language': default_language,
            'languages': list(supported_languages) if isinstance(supported_languages, list) else [default_language],
            'theme': storefront_ui.get('theme') or 'store',
            'header': storefront_ui.get('header'),
            'footer': storefront_ui.get('footer'),
            'header_options': default_header_options,
            'allowed_color_modes': allowed_color_modes,
            'default_color_mode': default_color_mode,
            'review_moderation_required': bool(shop_custom.get('review_moderation_required', False)),
            # How much of the SKU and the stock level a visitor sees, and what a sold-out
            # product does. Resolved through the service so an unset or malformed value
            # lands on the same default the serializers use, rather than on whatever the
            # settings JSON happens to hold.
            'storefront_display': get_storefront_display_settings(workspace),
            # Which storefront and account plugins the server manages, and which of them this
            # workspace has switched on. Admin-only extensions reach staff through /me/.
            'extensions': extension_availability(workspace, public_only=True),
            # Per-workspace web analytics. The GA4 measurement id is a public
            # client-side tag id, never a secret — and one deployment serves
            # many storefronts, so it has to travel with the workspace config
            # rather than a build-time env var.
            'analytics': {
                'google_analytics_id': str(analytics_custom.get('google_analytics_id') or '').strip(),
            },
            # Branding assets. The admin stores uploads as data URLs under
            # custom_settings.general, so prefer those and fall back to the
            # model's file fields for workspaces provisioned another way.
            'logo': general_custom.get('logo') or _model_file_url(settings_obj.logo),
            # The dark-surface variant has no model field to fall back to: it is a
            # newer setting and lives only in the admin's JSON. Blank means the
            # storefront uses `logo` on dark surfaces too, which is the behaviour
            # every workspace had before this existed.
            'logo_dark': general_custom.get('logo_dark') or '',
            'favicon': general_custom.get('favicon') or _model_file_url(settings_obj.favicon),
            # With a logo set, the site name is hidden by default — the logo
            # usually contains the wordmark already. Opt back in per workspace.
            'show_site_name_with_logo': bool(general_custom.get('show_site_name_with_logo', False)),
        }

        try:
            from bfg.web.models import Menu, MenuItem

            menu_items_qs = (
                MenuItem.objects.filter(is_active=True, parent__isnull=True)
                .select_related("page", "post")
                .order_by("order")
            )
            menu_prefetch = Prefetch("items", queryset=menu_items_qs)

            def add_menu_items(queryset, only_if_empty_header=False, only_if_empty_footer=False, add_footer_groups=True):
                for menu in queryset.prefetch_related(menu_prefetch).order_by('name'):
                    items = [_serialize_storefront_menu_item(item) for item in menu.items.all()]
                    if menu.location == 'header' and (not only_if_empty_header or not payload['header_menus']):
                        payload['header_menus'].extend(items)
                    elif menu.location == 'footer':
                        if not only_if_empty_footer or not payload['footer_menus']:
                            payload['footer_menus'].extend(items)
                        if add_footer_groups:
                            payload['footer_menu_groups'].append({
                                'slug': menu.slug,
                                'name': _strip_footer_menu_name_prefix(menu.name),
                                'items': items,
                            })

            # Prefer menus for requested language
            qs = Menu.objects.filter(
                workspace=workspace,
                location__in=['header', 'footer'],
                is_active=True,
                language=lang,
            )
            add_menu_items(qs)
            # Fallback when header (or whole menu set) is missing in requested lang — do not require
            # footer_menu_groups to be empty; zh-hans seed may have footer-only rows and block the old condition.
            if not payload['header_menus'] and not payload['footer_menus'] and not payload['footer_menu_groups']:
                for fallback_lang in ('en', 'zh-hans'):
                    if fallback_lang == lang:
                        continue
                    fallback_qs = Menu.objects.filter(
                        workspace=workspace,
                        location__in=['header', 'footer'],
                        is_active=True,
                        language=fallback_lang,
                    )
                    if fallback_qs.exists():
                        add_menu_items(fallback_qs)
                        break
            if not payload['header_menus']:
                for fallback_lang in ('en', 'zh-hans'):
                    if fallback_lang == lang:
                        continue
                    fallback_qs = Menu.objects.filter(
                        workspace=workspace,
                        location__in=['header', 'footer'],
                        is_active=True,
                        language=fallback_lang,
                    )
                    if not fallback_qs.exists():
                        continue
                    add_menu_items(
                        fallback_qs,
                        only_if_empty_header=True,
                        only_if_empty_footer=True,
                        add_footer_groups=False,
                    )
                    if payload['header_menus']:
                        break

            payload['header_menus'].sort(key=lambda x: x['order'])
            payload['footer_menus'].sort(key=lambda x: x['order'])
            # Stable order for footer groups: product, resources, company, legal
            _footer_slug_order = ('footer-product', 'footer-resources', 'footer-company', 'footer-legal')
            payload['footer_menu_groups'].sort(
                key=lambda g: (_footer_slug_order.index(g['slug']) if g.get('slug') in _footer_slug_order else 999, g.get('slug') or ''),
            )
        except (ImportError, AttributeError):
            pass

        # workspace_domain: derive from WorkspaceDomain only
        try:
            payload['workspace_domain'] = urlparse(resolve_workspace_public_frontend_base_url(workspace)).netloc
        except Exception:
            pass

        # Prefer bfg.web Site for site_name, theme, default_language, languages — not for workspace_domain
        # (public hostname is WorkspaceDomain-only, same as workspace middleware for API/account/admin).
        # When multiple Sites exist, match request host via Site.domain if present; else default row wins.
        try:
            from bfg.web.models import Site

            req_host = (request.META.get('HTTP_X_FORWARDED_HOST') or request.get_host() or '').split(':')[0].strip()
            if req_host.lower().startswith('www.'):
                req_host = req_host[4:]
            sites_qs = Site.objects.filter(workspace=workspace, is_active=True).select_related('theme')
            site = sites_qs.filter(domain__iexact=req_host).first() if req_host else None
            if not site:
                site = sites_qs.order_by('-is_default', '-id').first()
            if site:
                site_display_name = (getattr(site, 'name', None) or getattr(site, 'site_title', None) or '').strip()
                if site_display_name:
                    payload['site_name'] = site_display_name
                if not payload.get('site_description') and getattr(site, 'site_description', None):
                    payload['site_description'] = site.site_description
                if not storefront_ui.get('theme') and site.theme_id and site.theme:
                    tp = (site.theme.template_path or '').strip()
                    if tp == 'themes/website':
                        payload['theme'] = 'website'
                    elif tp == 'themes/default' or not tp:
                        payload['theme'] = 'store'
                # Site wins, then the workspace's own Settings, then 'en'. Skipping
                # Settings here would ignore a language the workspace has explicitly set.
                site_default_language = (
                    getattr(site, 'default_language', None) or settings_obj.default_language or 'en'
                )
                payload['default_language'] = site_default_language
                site_languages = getattr(site, 'languages', None) or [site_default_language]
                payload['languages'] = list(site_languages) if isinstance(site_languages, list) else [site_default_language]
        except (ImportError, AttributeError):
            pass
        if 'default_language' not in payload:
            payload['default_language'] = settings_obj.default_language or 'en'
        if not payload.get('languages'):
            payload['languages'] = [payload['default_language']]

        if not django_settings.DEBUG:
            cache.set(cache_key, payload, cache_ttl())
        return Response(self._with_read_only(workspace, payload))

    @staticmethod
    def _with_read_only(workspace, payload):
        """``payload`` plus ``read_only``, the flag a visitor is allowed to see.

        True when the workspace's plan has lapsed far enough that the server is
        refusing writes: the storefront reads it to say the shop is not taking
        orders at the moment, on the product page and at checkout, rather than
        letting a shopper fill a basket and meet a 403 at the end of it. Visible
        to anonymous callers because that is who is shopping; it says only that
        the shop is closed for orders, never why, and nothing about what is owed.

        Added outside the cached payload, and the payload is copied rather than
        written into, because the config is cached for minutes and this is not:
        a shop that has just renewed would otherwise keep telling visitors it was
        closed until the config cache happened to expire.
        """
        from bfg.platform.services.read_only import is_read_only

        return {**payload, 'read_only': is_read_only(workspace)}

    @action(detail=False, methods=['get'])
    def options(self, request):
        """
        Get all configurable entity options for Settings autocomplete fields

        GET /api/v1/settings/options/
        Returns options for stores, sales channels, currencies, payment gateways, etc.
        """
        workspace = request.workspace

        options = {}

        # Try to import and get options from each module
        try:
            # Store options
            from bfg.shop.models import Store, SalesChannel
            from bfg.shop.serializers import StoreSerializer, SalesChannelSerializer

            options['stores'] = StoreSerializer(
                Store.objects.filter(workspace=workspace, is_active=True),
                many=True
            ).data
            options['sales_channels'] = SalesChannelSerializer(
                SalesChannel.objects.filter(workspace=workspace, is_active=True),
                many=True
            ).data
        except (ImportError, AttributeError):
            options['stores'] = []
            options['sales_channels'] = []

        try:
            # Finance options
            from bfg.finance.models import Currency, PaymentGateway, TaxRate, Brand
            from bfg.finance.serializers import (
                CurrencySerializer, PaymentGatewaySerializer, TaxRateSerializer, BrandSerializer
            )
            from bfg.finance.gateways.loader import gateway_supports_client

            options['currencies'] = CurrencySerializer(
                Currency.objects.filter(is_active=True),
                many=True
            ).data
            gateways_qs = PaymentGateway.objects.filter(workspace=workspace, is_active=True)
            client = (request.query_params.get('client') or '').strip().lower()
            if client:
                gateways_qs = [g for g in gateways_qs if gateway_supports_client(g.gateway_type, client)]
            else:
                gateways_qs = list(gateways_qs)
            options['payment_gateways'] = PaymentGatewaySerializer(gateways_qs, many=True).data
            options['tax_rates'] = TaxRateSerializer(
                TaxRate.objects.filter(workspace=workspace, is_active=True),
                many=True
            ).data
            options['brands'] = BrandSerializer(
                Brand.objects.filter(workspace=workspace),
                many=True
            ).data
        except (ImportError, AttributeError):
            options['currencies'] = []
            options['payment_gateways'] = []
            options['tax_rates'] = []
            options['brands'] = []

        try:
            # Delivery options
            from bfg.delivery.models import Warehouse, Carrier, PackagingType
            from bfg.delivery.serializers import (
                WarehouseSerializer, CarrierSerializer, PackagingTypeSerializer
            )

            options['warehouses'] = WarehouseSerializer(
                Warehouse.objects.filter(workspace=workspace, is_active=True),
                many=True
            ).data
            options['carriers'] = CarrierSerializer(
                Carrier.objects.filter(workspace=workspace, is_active=True),
                many=True
            ).data
            options['packaging_types'] = PackagingTypeSerializer(
                PackagingType.objects.filter(workspace=workspace, is_active=True),
                many=True
            ).data
        except (ImportError, AttributeError):
            options['warehouses'] = []
            options['carriers'] = []
            options['packaging_types'] = []

        try:
            # Marketing options
            from bfg.marketing.models import ReferralProgram
            from bfg.marketing.serializers import ReferralProgramSerializer

            options['referral_programs'] = ReferralProgramSerializer(
                ReferralProgram.objects.filter(workspace=workspace, is_active=True),
                many=True
            ).data
        except (ImportError, AttributeError):
            options['referral_programs'] = []

        try:
            # Web options
            from bfg.web.models import Site, Theme
            from bfg.web.serializers import SiteSerializer, ThemeSerializer

            options['sites'] = SiteSerializer(
                Site.objects.filter(workspace=workspace, is_active=True),
                many=True
            ).data
            options['themes'] = ThemeSerializer(
                Theme.objects.filter(workspace=workspace, is_active=True),
                many=True
            ).data
        except (ImportError, AttributeError):
            options['sites'] = []
            options['themes'] = []

        return Response(options)


class EmailConfigViewSet(viewsets.ModelViewSet):
    """Workspace email config CRUD + set_default + send_test."""
    serializer_class = EmailConfigSerializer
    permission_classes = [IsAuthenticated, IsWorkspaceAdmin]

    def get_queryset(self):
        return EmailConfig.objects.filter(workspace=self.request.workspace)

    def perform_create(self, serializer):
        serializer.save(workspace=self.request.workspace)

    @action(detail=False, methods=['get'], url_path='backend_types')
    def backend_types(self, request):
        """List available backend types and config schema for UI."""
        from bfg.common.email_backends import list_backend_types
        return Response(list_backend_types())

    @action(detail=True, methods=['post'], url_path='set_default')
    def set_default(self, request, pk=None):
        """Set this config as the default for the workspace."""
        config = self.get_object()
        EmailConfig.objects.filter(workspace=config.workspace).update(is_default=False)
        config.is_default = True
        config.save(update_fields=['is_default'])
        serializer = self.get_serializer(config)
        return Response(serializer.data)

    @action(detail=True, methods=['post'], url_path='send_test')
    def send_test(self, request, pk=None):
        """Send a test email using this config (to= in body)."""
        config = self.get_object()
        to_email = (request.data.get('to') or '').strip()
        if not to_email or '@' not in to_email:
            return Response(
                {'detail': 'Valid "to" email is required'},
                status=status.HTTP_400_BAD_REQUEST
            )
        from bfg.common.email_backends import get_backend
        backend_class = get_backend(config.backend_type)
        backend = backend_class()
        try:
            backend.send(
                to_list=[to_email],
                subject='Test email from BFG',
                body_plain='This is a test email. If you received this, your email config is working.',
                body_html=None,
                from_email=config.config.get('from_email'),
                config=config.config,
            )
        except Exception as e:
            return Response(
                {'detail': str(e)},
                status=status.HTTP_400_BAD_REQUEST
            )
        return Response({'detail': 'Test email sent successfully'})


class SocialAuthConfigViewSet(viewsets.ModelViewSet):
    """Workspace-owned OAuth credentials for storefront social login.

    Each shop registers its own OAuth client with the provider, because the
    provider ties the client to the shop's own domain and shows the client
    owner's name on the consent screen. This is where those credentials are
    entered; :mod:`config.social_adapter` is what reads them at login time.
    """
    serializer_class = SocialAuthConfigSerializer
    permission_classes = [IsAuthenticated, IsWorkspaceAdmin]

    def get_queryset(self):
        # Workspace rows only. The platform default (workspace NULL) is the
        # operator's, not the shop's — a tenant may inherit it but never see or
        # edit its credentials.
        return SocialAuthConfig.objects.filter(workspace=self.request.workspace)

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context['workspace'] = getattr(self.request, 'workspace', None)
        return context

    def perform_create(self, serializer):
        serializer.save(workspace=self.request.workspace)

    @action(detail=False, methods=['get'], url_path='providers')
    def providers(self, request):
        """Everything the admin needs to fill in the provider's console.

        Registering an OAuth client fails in ways that are invisible from our
        side — a missing JavaScript origin, a redirect URI that is one slash
        off — so the exact values to paste are served here rather than left to
        a screenshot in a wiki that drifts.
        """
        from django.conf import settings as django_settings
        from bfg.common.social_apps import resolve_social_configs

        # The OAuth views live in the host project, not in this library, so the
        # path is a setting with the conventional default rather than a
        # reverse() on a URL name bfg cannot see.
        template = getattr(
            django_settings, 'SOCIAL_AUTH_CALLBACK_PATH', '/api/v1/auth/{provider}/callback/'
        )
        workspace = getattr(request, 'workspace', None)
        origins = self._storefront_origins(request)
        in_force = resolve_social_configs(workspace)
        platform_providers = set(
            SocialAuthConfig.objects.filter(workspace__isnull=True).values_list('provider', flat=True)
        )

        providers = []
        for value, label in SocialAuthConfig.PROVIDER_CHOICES:
            active = in_force.get(value)
            providers.append({
                'id': value,
                'label': str(label),
                'required_fields': list(SocialAuthConfig.REQUIRED_FIELDS.get(value) or ()),
                'redirect_uri': request.build_absolute_uri(template.format(provider=value)),
                'javascript_origins': origins,
                # Whether the platform operator offers a shared client at all,
                # and whether this shop is currently riding on it. Without this
                # the admin sees an empty table while Google sign-in plainly
                # works, and has no way to tell where the client came from.
                'platform_default_available': value in platform_providers,
                'inherited_from_platform': bool(active) and active.workspace_id is None,
            })
        return Response(providers)

    def _storefront_origins(self, request):
        """HTTPS origins for every hostname this workspace answers on.

        These are the "Authorized JavaScript origins" the provider checks when
        the sign-in button renders, so they must come from the workspace's real
        domains rather than from whatever host happens to be calling the admin.
        """
        workspace = getattr(request, 'workspace', None)
        if workspace is None:
            return []
        hostnames = workspace.domains.values_list('hostname', flat=True)
        return [f'https://{hostname}' for hostname in hostnames if hostname]


class UserViewSet(viewsets.ModelViewSet):
    """
    Admin user search / lookup ViewSet — staff only.

    Used by the admin UI (e.g. staff-add dialog) to search across the
    workspace's users. Customers should use ``/api/v1/me/`` for their
    own profile and never need to enumerate other users.
    """
    from bfg.common.serializers import WorkspaceUserSerializer
    serializer_class = WorkspaceUserSerializer
    permission_classes = [IsAuthenticated, IsWorkspaceStaff]

    def get_queryset(self):
        """Return users scoped to the current workspace, each with its role here."""
        from django.db.models import Prefetch, Q
        from bfg.common.models import StaffMember, User

        workspace = getattr(self.request, 'workspace', None)
        if not workspace:
            return User.objects.none()
        # One query for every row's membership, rather than one per row in the
        # serializer. Only *this* workspace's active membership: a user staffing two
        # shops must not show the other one's role here.
        memberships = StaffMember.all_objects.select_related('role').filter(
            workspace=workspace, is_active=True
        )
        return User.objects.filter(
            Q(default_workspace=workspace) |
            Q(staff_memberships__workspace=workspace, staff_memberships__is_active=True)
        ).distinct().prefetch_related(
            Prefetch('staff_memberships', queryset=memberships, to_attr='workspace_memberships')
        )


class MeViewSet(viewsets.GenericViewSet):
    """
    Me ViewSet - unified API for current user's personal information
    
    GET /api/v1/me/ - Get current user info
    PUT /api/v1/me/ - Update current user info
    PATCH /api/v1/me/ - Partial update current user info
    """
    serializer_class = MeSerializer
    permission_classes = [IsAuthenticated]
    lookup_field = 'id'
    lookup_url_kwarg = None
    
    def get_object(self):
        """Get current user"""
        return self.request.user
    
    def retrieve(self, request, *args, **kwargs):
        """Get current user info - GET /api/v1/me/"""
        serializer = self.get_serializer(self.get_object())
        return Response(serializer.data)
    
    def update(self, request, *args, **kwargs):
        """Update current user info - PUT /api/v1/me/"""
        user = self.get_object()
        serializer = self.get_serializer(user, data=request.data, partial=False)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)
    
    def partial_update(self, request, *args, **kwargs):
        """Partial update current user info - PATCH /api/v1/me/"""
        user = self.get_object()
        serializer = self.get_serializer(user, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)

    @exempt_from_read_only
    @action(detail=False, methods=['post'], url_path='change-email')
    def change_email(self, request):
        from allauth.account.models import EmailAddress
        from django.db import IntegrityError
        from rest_framework import serializers

        email = serializers.EmailField().run_validation(request.data.get('email')).lower()
        if not request.user.check_password(request.data.get('password') or ''):
            return Response({'detail': 'Current password is incorrect.'}, status=400)
        try:
            with transaction.atomic():
                user = User.objects.select_for_update().get(pk=request.user.pk)
                if user.email.lower() == email:
                    return Response({'status': 'updated'})
                occupied = (User.objects.filter(email__iexact=email).exclude(pk=user.pk).exists()
                            or EmailAddress.objects.filter(email__iexact=email, verified=True).exclude(user=user).exists())
                if occupied:
                    return Response({'detail': 'Email address is unavailable.'}, status=400)
                address, _ = EmailAddress.objects.get_or_create(user=user, email=email)
                if address.verified:
                    address.set_as_primary()
                    return Response({'status': 'updated'})
                from allauth.core import ratelimit
                if not ratelimit.consume(request, action='confirm_email', key=email):
                    return Response({'detail': 'Please wait before requesting another verification email.'}, status=429)
                address.send_confirmation(request, signup=False)
        except IntegrityError:
            return Response({'detail': 'Email address is unavailable.'}, status=400)
        return Response({'status': 'verification_sent'})

    @action(detail=False, methods=['post'], url_path='avatar')
    def avatar_upload(self, request):
        """Upload avatar - POST /api/v1/me/avatar/. Accepts multipart file under key 'avatar' (e.g. miniprogram Taro.uploadFile)."""
        user = self.get_object()
        file = request.FILES.get('avatar')
        if not file:
            return Response({'detail': 'Missing file under key "avatar".'}, status=400)
        user.avatar = file
        user.save(update_fields=['avatar'])
        serializer = self.get_serializer(user)
        return Response(serializer.data)

    # Read-only exemption: signing in, signing out and changing your own password
    # are account operations, not workspace data. A person locked out of their own
    # account by their employer's unpaid bill would have no way to pay it.
    @exempt_from_read_only
    @action(detail=False, methods=['post'])
    def change_password(self, request):
        """Change password
        
        POST /api/v1/me/change-password/
        Body: {
            "old_password": "old_password",
            "new_password": "new_password",
            "confirm_password": "new_password"
        }
        """
        serializer = ChangePasswordSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        
        user = request.user
        with transaction.atomic():
            user.set_password(serializer.validated_data['new_password'])
            user.save()
            # Every session ends, the caller's own included: it signs in again with the
            # new password once its access token runs out.
            UserService.revoke_refresh_tokens(user)
        
        return Response({'detail': 'Password changed successfully'})
    
    # Read-only exemption: the same reason as ``change_password``. Signing in and
    # refreshing a token need no mark — they are served outside any workspace
    # (``/api/v1/auth/``), where this middleware has no tenant to speak for.
    @exempt_from_read_only
    @action(detail=False, methods=['post'])
    def reset_password(self, request):
        """Request password reset (sends email)
        
        POST /api/v1/me/reset-password/
        Body: {
            "email": "user@example.com"
        }
        
        Uses django-allauth's password reset functionality.
        """
        serializer = ResetPasswordSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        
        email = serializer.validated_data['email']
        
        try:
            # Try to import allauth password reset
            from allauth.account.forms import ResetPasswordForm
            
            # Use allauth's password reset form
            form = ResetPasswordForm({'email': email})
            if form.is_valid():
                try:
                    form.save(request=request)
                except Exception:
                    # If allauth URLs are not configured, fall back to Django's form
                    pass
                # Return success without revealing if email exists
                return Response({
                    'detail': 'If the email exists, a password reset link has been sent.'
                })
            else:
                # Form validation failed, but don't reveal details
                return Response({
                    'detail': 'If the email exists, a password reset link has been sent.'
                })
        except (ImportError, Exception):
            # Fallback if allauth is not installed or configured
            from django.contrib.auth.forms import PasswordResetForm
            form = PasswordResetForm({'email': email})
            if form.is_valid():
                try:
                    form.save(
                        request=request,
                        use_https=request.is_secure(),
                        email_template_name='registration/password_reset_email.html',
                        subject_template_name='registration/password_reset_subject.txt',
                    )
                except Exception:
                    # If email backend is not configured, just return success
                    pass
            return Response({
                'detail': 'If the email exists, a password reset link has been sent.'
            })


class MeAddressViewSet(viewsets.ModelViewSet):
    """
    Me Address ViewSet - current user's addresses
    
    GET /api/v1/me/addresses/ - List addresses
    POST /api/v1/me/addresses/ - Create address
    GET /api/v1/me/addresses/{id}/ - Get address
    PATCH /api/v1/me/addresses/{id}/ - Update address
    DELETE /api/v1/me/addresses/{id}/ - Delete address
    GET /api/v1/me/addresses/default/ - Get default address
    """
    serializer_class = AddressSerializer
    permission_classes = [IsAuthenticated]
    
    def get_queryset(self):
        """Get addresses for current customer"""
        from bfg.common.models import Customer
        from bfg.common.services import CustomerService
        from django.contrib.contenttypes.models import ContentType
        
        # Get required workspace (ensures workspace is set, prevents cross-workspace access)
        workspace = get_required_workspace(self.request)
        
        # Find customer for this workspace and user
        service = CustomerService(
            workspace=workspace,
            user=self.request.user
        )
        customer = service.get_customer_by_user(self.request.user, workspace)
        
        if not customer:
            return Address.objects.none()
        
        # Use customer.workspace (more reliable than request.workspace)
        customer_type = ContentType.objects.get_for_model(Customer)
        
        return Address.objects.filter(
            workspace=customer.workspace,  # Use customer's workspace
            content_type=customer_type,
            object_id=customer.id
        ).order_by('-is_default', '-created_at')
    
    def perform_create(self, serializer):
        """Create address for current customer"""
        from bfg.common.models import Customer
        from bfg.common.services import CustomerService
        from django.contrib.contenttypes.models import ContentType
        
        # Get required workspace (ensures workspace is set, prevents cross-workspace access)
        workspace = get_required_workspace(self.request)
        
        # Get or create customer for this workspace and user
        service = CustomerService(
            workspace=workspace,
            user=self.request.user
        )
        customer, _ = Customer.objects.get_or_create(
            user=self.request.user,
            workspace=workspace,
            defaults={'is_active': True}
        )
        
        # Use customer.workspace (more reliable than request.workspace)
        customer_type = ContentType.objects.get_for_model(Customer)
        
        serializer.save(
            workspace=customer.workspace,  # Use customer's workspace
            content_type=customer_type,
            object_id=customer.id
        )

    def perform_destroy(self, instance):
        """Delete address; return 409 when referenced by orders or consignments."""
        try:
            instance.delete()
        except ProtectedError:
            exc = APIException(
                detail="Cannot delete this address because it is used by orders or consignments."
            )
            exc.status_code = status.HTTP_409_CONFLICT
            raise exc

    @action(detail=False, methods=['get'])
    def default(self, request):
        """Get default address"""
        queryset = self.get_queryset().filter(is_default=True).first()
        if not queryset:
            return Response(
                {'detail': 'No default address found'},
                status=status.HTTP_404_NOT_FOUND
            )
        serializer = self.get_serializer(queryset)
        return Response(serializer.data)


class MeSettingsViewSet(viewsets.GenericViewSet,
                        mixins.RetrieveModelMixin,
                        mixins.UpdateModelMixin):
    """
    Me Settings ViewSet - current user's preferences
    
    GET /api/v1/me/settings/ - Get preferences
    PUT /api/v1/me/settings/ - Update preferences
    PATCH /api/v1/me/settings/ - Partial update preferences
    """
    serializer_class = UserPreferencesSerializer
    permission_classes = [IsAuthenticated]
    lookup_field = 'id'
    lookup_url_kwarg = None
    
    def get_object(self):
        """Get or create preferences for current user"""
        preferences, _ = UserPreferences.objects.get_or_create(user=self.request.user)
        return preferences
    
    def retrieve(self, request, *args, **kwargs):
        """Get current user's preferences - GET /api/v1/me/settings/"""
        serializer = self.get_serializer(self.get_object())
        return Response(serializer.data)
    
    def update(self, request, *args, **kwargs):
        """Update current user's preferences - PUT /api/v1/me/settings/"""
        preferences = self.get_object()
        serializer = self.get_serializer(preferences, data=request.data, partial=False)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)
    
    def partial_update(self, request, *args, **kwargs):
        """Partial update current user's preferences - PATCH /api/v1/me/settings/"""
        preferences = self.get_object()
        serializer = self.get_serializer(preferences, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)


class MeOrdersViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Me Orders ViewSet - alias for /api/v1/store/orders/
    
    GET /api/v1/me/orders/ - List current user's orders
    GET /api/v1/me/orders/{id}/ - Get order details
    POST /api/v1/me/orders/{id}/cancel/ - Cancel order
    
    This is an alias that delegates to StorefrontOrderViewSet
    """
    from bfg.shop.viewsets.storefront import StorefrontOrderViewSet
    from bfg.shop.serializers.storefront import StorefrontOrderSerializer
    
    serializer_class = StorefrontOrderSerializer
    permission_classes = [IsAuthenticated]
    
    def get_queryset(self):
        """Get orders for current customer - delegate to StorefrontOrderViewSet"""
        from bfg.shop.viewsets.storefront import StorefrontOrderViewSet
        from bfg.common.models import Customer
        
        # Get required workspace (ensures workspace is set, prevents cross-workspace access)
        workspace = get_required_workspace(self.request)
        
        customer, _ = Customer.objects.get_or_create(
            user=self.request.user,
            workspace=workspace,
            defaults={'is_active': True}
        )
        
        # Use the same logic as StorefrontOrderViewSet
        from bfg.shop.models import Order, OrderItem
        from django.db.models import Prefetch

        items_prefetch = OrderItem.objects.select_related('product')
        queryset = Order.objects.filter(
            workspace=customer.workspace,  # Use customer's workspace
            customer=customer
        ).select_related(
            'customer', 'customer__user', 'store', 'shipping_address', 'billing_address'
        ).prefetch_related(Prefetch('items', queryset=items_prefetch))
        
        # Filter by status
        status_filter = self.request.query_params.get('status')
        if status_filter:
            queryset = queryset.filter(status=status_filter)
        
        return queryset.order_by('-created_at')
    
    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        """Cancel order - delegate to StorefrontOrderViewSet logic"""
        from bfg.shop.viewsets.storefront import StorefrontOrderViewSet
        from bfg.shop.services import OrderService
        from bfg.common.models import Customer
        from rest_framework.exceptions import PermissionDenied
        
        order = self.get_object()
        reason = request.data.get('reason', '')
        
        # Get required workspace (ensures workspace is set, prevents cross-workspace access)
        workspace = get_required_workspace(request)
        
        # Verify order belongs to customer
        customer, _ = Customer.objects.get_or_create(
            user=request.user,
            workspace=workspace,
            defaults={'is_active': True}
        )
        
        if order.customer != customer:
            raise PermissionDenied("Order does not belong to current customer")
        
        service = OrderService(
            workspace=customer.workspace,  # Use customer's workspace
            user=request.user
        )
        
        order = service.cancel_order(order, reason)
        serializer = self.get_serializer(order)
        return Response(serializer.data)


class MeDashboardStatsView(APIView):
    """
    GET /api/v1/me/dashboard-stats/ - Stats for account dashboard:
    wallet_balance, order_counts by status, unread_messages_count, plus optional app stats.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from django.db.models import Count
        from bfg.shop.models import Order

        workspace = get_required_workspace(request)
        customer, _ = Customer.objects.get_or_create(
            user=request.user,
            workspace=workspace,
            defaults={'is_active': True},
        )

        workspace_default_currency = get_default_currency_for_workspace(workspace)

        # Wallet: first wallet for customer (cash_balance + currency)
        wallet_balance = None
        wallet_currency = None
        try:
            from bfg.finance.models import Wallet
            wallet = Wallet.objects.filter(
                workspace=workspace, customer=customer
            ).select_related('currency').first()
            if wallet:
                wallet_balance = float(wallet.cash_balance)
                wallet_currency = wallet.currency.code if wallet.currency_id else None
        except Exception:
            pass
        if wallet_currency is None:
            wallet_currency = workspace_default_currency

        # Order counts by status
        order_counts = {}
        try:
            status_counts = Order.objects.filter(
                workspace=customer.workspace, customer=customer
            ).values('status').annotate(count=Count('id'))
            order_counts = {row['status']: row['count'] for row in status_counts}
        except Exception:
            pass

        # Unread messages count
        unread_messages_count = 0
        try:
            from bfg.inbox.services import MessageService
            service = MessageService(workspace=workspace, user=request.user)
            unread_messages_count = service.get_unread_count(customer)
        except Exception:
            pass

        from bfg.common.dashboard_extensions import collect_me_dashboard_stats
        app_stats = collect_me_dashboard_stats(
            request=request,
            workspace=workspace,
            customer=customer,
        )

        payload = {
            'wallet_balance': wallet_balance,
            'wallet_currency': wallet_currency,
            'default_currency': workspace_default_currency,
            'order_counts': order_counts,
            'unread_messages_count': unread_messages_count,
        }
        payload.update(app_stats)
        return Response(payload)


class MePaymentMethodViewSet(viewsets.ModelViewSet):
    """
    Me Payment Method ViewSet - current user's payment methods
    
    GET /api/v1/me/payment-methods/ - List payment methods
    POST /api/v1/me/payment-methods/ - Create payment method
    GET /api/v1/me/payment-methods/{id}/ - Get payment method
    PATCH /api/v1/me/payment-methods/{id}/ - Update payment method
    DELETE /api/v1/me/payment-methods/{id}/ - Delete payment method
    """
    from bfg.finance.serializers import PaymentMethodSerializer
    
    serializer_class = PaymentMethodSerializer
    permission_classes = [IsAuthenticated]
    
    def get_queryset(self):
        """Get payment methods for current customer"""
        from bfg.finance.models import PaymentMethod
        from bfg.common.models import Customer
        
        # Get required workspace
        workspace = get_required_workspace(self.request)
        
        # Get or create customer
        customer, _ = Customer.objects.get_or_create(
            user=self.request.user,
            workspace=workspace,
            defaults={'is_active': True}
        )
        
        queryset = PaymentMethod.objects.filter(
            customer=customer,
            workspace=workspace
        ).select_related('customer', 'gateway').order_by('-is_default', '-created_at')
        
        return queryset
    
    def perform_create(self, serializer):
        """Create payment method for current customer"""
        from bfg.common.models import Customer
        from bfg.common.models import Address
        from django.contrib.contenttypes.models import ContentType
        
        # Get required workspace
        workspace = get_required_workspace(self.request)
        
        # Get or create customer
        customer, _ = Customer.objects.get_or_create(
            user=self.request.user,
            workspace=workspace,
            defaults={'is_active': True}
        )
        
        serializer.validated_data.pop('customer_id', None)

        # Get billing address if provided
        billing_address = None
        billing_address_id = serializer.validated_data.pop('billing_address_id', None)
        if billing_address_id:
            billing_address = Address.objects.filter(
                id=billing_address_id,
                workspace=workspace,
                object_id=customer.id,
                content_type=ContentType.objects.get_for_model(Customer),
            ).first()
            if not billing_address:
                from rest_framework.exceptions import ValidationError
                raise ValidationError({
                    'billing_address_id': f'Address with id {billing_address_id} not found.'
                })
        
        # Ensure only one default payment method per customer
        if serializer.validated_data.get('is_default'):
            from bfg.finance.models import PaymentMethod
            PaymentMethod.objects.filter(
                customer=customer,
                is_default=True
            ).update(is_default=False)
        
        # Set workspace and customer
        gateway = serializer.validated_data.get('gateway')
        if not gateway:
            from rest_framework.exceptions import ValidationError
            raise ValidationError({'gateway': 'Gateway is required'})
        if gateway.workspace_id != workspace.id:
            from rest_framework.exceptions import ValidationError
            raise ValidationError({'gateway': 'Gateway does not belong to this workspace'})
        
        # Check if gateway supports plugin system and payment_method_data is provided
        gateway_payment_method_data = serializer.validated_data.pop('gateway_payment_method_data', None)
        if not gateway_payment_method_data:
            # Legacy support: check for stripe_payment_method_data
            gateway_payment_method_data = serializer.validated_data.pop('stripe_payment_method_data', None)
            if gateway_payment_method_data:
                # Convert to new format
                gateway_payment_method_data = {'payment_method_id': gateway_payment_method_data.get('payment_method_id')}
        
        if gateway_payment_method_data:
            from bfg.finance.gateways.loader import get_gateway_plugin
            
            plugin = get_gateway_plugin(gateway)
            if plugin:
                # Extract payment_method_id from data
                payment_method_id = gateway_payment_method_data.get('payment_method_id')
                
                if payment_method_id:
                    # Create/attach PaymentMethod in gateway
                    gateway_pm = plugin.create_payment_method(
                        customer,
                        {'payment_method_id': payment_method_id}
                    )
                    
                    # Save to BFG PaymentMethod model
                    set_as_default = serializer.validated_data.get('is_default', False)
                    payment_method_data = {'set_as_default': set_as_default}
                    gateway_payment_method_id = (
                        gateway_pm.get('id', payment_method_id)
                        if isinstance(gateway_pm, dict)
                        else getattr(gateway_pm, 'id', payment_method_id)
                    )
                    payment_method = plugin.save_payment_method(
                        customer,
                        gateway_payment_method_id,
                        payment_method_data
                    )
                    
                    # Set billing address if provided
                    if billing_address:
                        payment_method.billing_address = billing_address
                        payment_method.save()
                    
                    serializer.instance = payment_method
                    return
        
        # For other gateways or manual creation, generate gateway_token if not provided
        # NOTE: For Stripe gateway, gateway_token should be a valid PaymentMethod ID (pm_...)
        # This fallback is only for non-Stripe gateways or when gateway plugin is not available
        if 'gateway_token' not in serializer.validated_data or not serializer.validated_data.get('gateway_token'):
            # Check if this is a Stripe gateway - if so, don't generate fake token
            if gateway.gateway_type == 'stripe':
                from rest_framework.exceptions import ValidationError
                raise ValidationError({
                    'gateway': 'Stripe payment methods must be created through Stripe integration. '
                              'Please provide stripe_payment_method_data with a valid PaymentMethod ID.'
                })
            # For other gateways, generate a token
            from django.utils.crypto import get_random_string
            serializer.validated_data['gateway_token'] = f'token_{customer.id}_{get_random_string(10)}'
        
        serializer.save(
            customer=customer,
            workspace=workspace,
            billing_address=billing_address
        )
    
    def perform_update(self, serializer):
        """Update payment method"""
        from bfg.common.models import Address
        from django.contrib.contenttypes.models import ContentType
        
        # Get required workspace
        workspace = get_required_workspace(self.request)
        
        serializer.validated_data.pop('customer_id', None)

        # Get billing address if provided
        billing_address_id = serializer.validated_data.pop('billing_address_id', None)
        if billing_address_id is not None:
            if billing_address_id:
                billing_address = Address.objects.filter(
                    id=billing_address_id,
                    workspace=workspace,
                    object_id=serializer.instance.customer_id,
                    content_type=ContentType.objects.get_for_model(Customer),
                ).first()
                if not billing_address:
                    from rest_framework.exceptions import ValidationError
                    raise ValidationError({
                        'billing_address_id': f'Address with id {billing_address_id} not found.'
                    })
            else:
                billing_address = None
            serializer.validated_data['billing_address'] = billing_address
        
        # Ensure only one default payment method per customer
        if serializer.validated_data.get('is_default'):
            from bfg.finance.models import PaymentMethod
            PaymentMethod.objects.filter(
                customer=serializer.instance.customer,
                is_default=True
            ).exclude(pk=serializer.instance.pk).update(is_default=False)
        
        serializer.save()
    
    def perform_destroy(self, instance):
        """Delete payment method - verify it belongs to current customer"""
        from bfg.common.models import Customer
        
        # Get required workspace
        workspace = get_required_workspace(self.request)
        
        # Verify payment method belongs to current customer
        customer, _ = Customer.objects.get_or_create(
            user=self.request.user,
            workspace=workspace,
            defaults={'is_active': True}
        )
        
        if instance.customer != customer:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("Payment method does not belong to current customer")
        
        instance.delete()


class MePaymentViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Me Payment ViewSet - current user's payment history (read-only)
    
    GET /api/v1/me/payments/ - List payments
    GET /api/v1/me/payments/{id}/ - Get payment details
    POST /api/v1/me/payments/{id}/send/ - Send payment receipt to customer email
    """
    from bfg.finance.serializers import PaymentSerializer
    
    serializer_class = PaymentSerializer
    permission_classes = [IsAuthenticated]
    
    def get_queryset(self):
        """Get payments for current customer"""
        from bfg.finance.models import Payment
        from bfg.common.models import Customer
        
        # Get required workspace
        workspace = get_required_workspace(self.request)
        
        # Get or create customer
        customer, _ = Customer.objects.get_or_create(
            user=self.request.user,
            workspace=workspace,
            defaults={'is_active': True}
        )
        
        queryset = Payment.objects.filter(
            customer=customer,
            workspace=workspace
        ).select_related('customer', 'gateway', 'currency', 'order', 'invoice', 'payment_method').order_by('-created_at')
        
        # Filter by order_id if provided
        order_id = self.request.query_params.get('order_id')
        if order_id:
            try:
                queryset = queryset.filter(order_id=int(order_id))
            except (ValueError, TypeError):
                pass  # Ignore invalid order_id
        
        # Filter by status if provided
        status_filter = self.request.query_params.get('status')
        if status_filter:
            queryset = queryset.filter(status=status_filter)
        
        return queryset
    
    @action(detail=True, methods=['post'])
    def send(self, request, pk=None):
        """Send payment receipt to customer email"""
        from bfg.inbox.services import MessageService
        
        payment = self.get_object()
        workspace = get_required_workspace(request)
        
        # Send via message service
        message_service = MessageService(workspace=workspace, user=request.user)
        try:
            # Send message with payment details
            message_service.send_message(
                recipients=[payment.customer],
                subject=f"Payment Receipt {payment.payment_number}",
                message=f"Payment receipt for {payment.payment_number}. Amount: {payment.amount} {payment.currency.code}. Status: {payment.get_status_display()}.",
                message_type='payment_receipt',
                send_email=True,
            )
            
            return Response({
                'status': 'sent',
                'message': f'Payment receipt {payment.payment_number} has been sent to {payment.customer.user.email}'
            })
        except Exception as e:
            return Response(
                {'error': f'Failed to send payment receipt: {str(e)}'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


class MeInvoiceViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Me Invoice ViewSet - current user's invoices (read-only)
    
    GET /api/v1/me/invoices/ - List invoices
    GET /api/v1/me/invoices/{id}/ - Get invoice details
    POST /api/v1/me/invoices/{id}/send/ - Send invoice to customer email
    GET /api/v1/me/invoices/{id}/download/ - Download invoice PDF
    """
    permission_classes = [IsAuthenticated]
    
    def get_serializer_class(self):
        """Use detail serializer for retrieve, list serializer for list"""
        from bfg.finance.serializers import InvoiceDetailSerializer, InvoiceListSerializer
        if self.action == 'retrieve':
            return InvoiceDetailSerializer
        return InvoiceListSerializer
    
    def get_queryset(self):
        """Get invoices for current customer"""
        from bfg.finance.models import Invoice
        from bfg.common.models import Customer
        
        # Get required workspace
        workspace = get_required_workspace(self.request)
        
        # Get or create customer
        customer, _ = Customer.objects.get_or_create(
            user=self.request.user,
            workspace=workspace,
            defaults={'is_active': True}
        )
        
        queryset = Invoice.objects.filter(
            customer=customer,
            workspace=workspace
        ).select_related('customer', 'currency', 'order', 'brand').prefetch_related('items').order_by('-issue_date')
        
        # Filter by order_id if provided
        order_id = self.request.query_params.get('order_id')
        if order_id:
            try:
                queryset = queryset.filter(order_id=int(order_id))
            except (ValueError, TypeError):
                pass  # Ignore invalid order_id
        
        # Filter by status if provided
        status_filter = self.request.query_params.get('status')
        if status_filter:
            queryset = queryset.filter(status=status_filter)
        
        return queryset
    
    @action(detail=True, methods=['post'])
    def send(self, request, pk=None):
        """Send invoice to customer email"""
        from django.http import HttpResponse
        from bfg.finance.services import InvoiceService
        from bfg.inbox.services import MessageService
        
        invoice = self.get_object()
        workspace = get_required_workspace(request)
        
        # Generate PDF
        service = InvoiceService(workspace=workspace, user=request.user)
        pdf_content = service.generate_pdf(invoice)
        
        # Send via message service
        message_service = MessageService(workspace=workspace, user=request.user)
        try:
            # Send message with PDF attachment
            message_service.send_message(
                recipients=[invoice.customer],
                subject=f"Invoice {invoice.invoice_number}",
                message=f"Please find attached invoice {invoice.invoice_number} for your order.",
                message_type='invoice',
                send_email=True,
            )
            
            # Mark invoice as sent
            service.send_invoice(invoice)
            
            return Response({
                'status': 'sent',
                'message': f'Invoice {invoice.invoice_number} has been sent to {invoice.customer.user.email}'
            })
        except Exception as e:
            return Response(
                {'error': f'Failed to send invoice: {str(e)}'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )
    
    @action(detail=True, methods=['get'])
    def download(self, request, pk=None):
        """Download invoice as PDF"""
        from django.http import HttpResponse
        from bfg.finance.services import InvoiceService
        from bfg.finance.models import Invoice
        from bfg.common.models import Customer
        from rest_framework.exceptions import NotFound, PermissionDenied
        
        # Get invoice and verify it belongs to current user
        workspace = get_required_workspace(request)
        
        # Get or create customer
        customer, _ = Customer.objects.get_or_create(
            user=request.user,
            workspace=workspace,
            defaults={'is_active': True}
        )
        
        try:
            invoice = Invoice.objects.select_related('brand', 'customer', 'currency').get(
                pk=pk,
                customer=customer,
                workspace=workspace
            )
        except Invoice.DoesNotExist:
            raise NotFound("Invoice not found")
        
        # Verify access
        if invoice.customer.user != request.user:
            raise PermissionDenied("You don't have permission to access this invoice")
        
        service = InvoiceService(workspace=workspace, user=request.user)
        pdf_content = service.generate_pdf(invoice)
        
        response = HttpResponse(pdf_content, content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="{invoice.invoice_number}.pdf"'
        return response


class MeWalletViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Current user's wallets (read-only) — GET /api/v1/me/wallets/

    Customers see only their own wallets. The ``withdraw`` action lets a
    customer file a WithdrawalRequest against their own wallet (still
    requires staff approval before the cash is deducted).
    """
    permission_classes = [IsAuthenticated]

    def get_serializer_class(self):
        from bfg.finance.serializers import WalletSerializer
        return WalletSerializer

    def get_queryset(self):
        from bfg.finance.models import Wallet
        from bfg.common.models import Customer
        workspace = get_required_workspace(self.request)
        try:
            customer = Customer.objects.get(workspace=workspace, user=self.request.user)
        except Customer.DoesNotExist:
            return Wallet.objects.none()
        return Wallet.objects.filter(
            workspace=workspace, customer=customer,
        ).select_related('customer', 'currency')

    @action(detail=True, methods=['post'], url_path='withdraw')
    def withdraw(self, request, pk=None):
        """File a withdrawal request against this wallet."""
        from bfg.finance.models import WithdrawalRequest
        from bfg.finance.serializers import (
            WithdrawalRequestCreateSerializer, WithdrawalRequestSerializer,
        )
        from bfg.finance.views import _get_min_withdrawal_amount_for_workspace

        wallet = self.get_object()
        serializer = WithdrawalRequestCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        amount = serializer.validated_data['amount']

        min_w = _get_min_withdrawal_amount_for_workspace(wallet.workspace)
        if min_w is not None and amount < min_w:
            return Response(
                {
                    'detail': f'Minimum withdrawal amount is {min_w}.',
                    'code': 'min_withdrawal_amount',
                    'min_amount': str(min_w),
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        if wallet.cash_balance < amount:
            return Response(
                {'detail': f'Insufficient cash balance. Available: {wallet.cash_balance}'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        req = WithdrawalRequest.objects.create(
            wallet=wallet,
            amount=amount,
            status='pending',
            payout_method=serializer.validated_data.get('payout_method', ''),
            payout_details=serializer.validated_data.get('payout_details', {}),
            notes=serializer.validated_data.get('notes', ''),
            requested_by=request.user,
        )
        return Response(WithdrawalRequestSerializer(req).data, status=status.HTTP_201_CREATED)


class MeWithdrawalRequestViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Current user's withdrawal request history (read-only) —
    GET /api/v1/me/withdrawal-requests/

    Customer-scoped read-only view; staff approve/reject via
    ``/api/v1/finance/withdrawals/{id}/{approve,reject}/``.
    """
    permission_classes = [IsAuthenticated]

    def get_serializer_class(self):
        from bfg.finance.serializers import WithdrawalRequestSerializer
        return WithdrawalRequestSerializer

    def get_queryset(self):
        from bfg.finance.models import WithdrawalRequest
        from bfg.common.models import Customer
        workspace = get_required_workspace(self.request)
        try:
            customer = Customer.objects.get(workspace=workspace, user=self.request.user)
        except Customer.DoesNotExist:
            return WithdrawalRequest.objects.none()
        return WithdrawalRequest.objects.filter(
            wallet__workspace=workspace, wallet__customer=customer,
        ).select_related('wallet', 'requested_by', 'approved_by').order_by('-requested_at')


class MeSupportOptionsView(APIView):
    """
    GET /api/v1/me/support-options/ - ticket statuses, priorities, categories for customer create-ticket form.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from bfg.support.options import get_options
        workspace = get_required_workspace(request)
        data = get_options(workspace)
        return Response(data)


class MeTicketsViewSet(viewsets.GenericViewSet, mixins.ListModelMixin, mixins.CreateModelMixin, mixins.RetrieveModelMixin):
    """
    Me Tickets ViewSet - current customer's support tickets.

    GET /api/v1/me/tickets/ - List my tickets
    POST /api/v1/me/tickets/ - Create a ticket
    GET /api/v1/me/tickets/{id}/ - Get ticket detail
    """
    permission_classes = [IsAuthenticated]

    def get_serializer_class(self):
        # The customer view of a ticket. The staff serializers carry internal notes,
        # the assignment history and the assignee's contact details.
        from bfg.support.serializers import (
            CustomerTicketDetailSerializer,
            CustomerTicketListSerializer,
            MeTicketCreateSerializer,
        )
        if self.action == 'create':
            return MeTicketCreateSerializer
        if self.action == 'retrieve':
            return CustomerTicketDetailSerializer
        return CustomerTicketListSerializer

    def get_queryset(self):
        from bfg.support.models import SupportTicket
        workspace = get_required_workspace(self.request)
        customer, _ = Customer.objects.get_or_create(
            user=self.request.user,
            workspace=workspace,
            defaults={'is_active': True}
        )
        queryset = SupportTicket.objects.filter(
            workspace=workspace,
            customer=customer
        ).select_related('priority', 'category').order_by('-created_at')
        if self.action == 'retrieve':
            queryset = queryset.prefetch_related('messages__sender')
        return queryset

    def perform_create(self, serializer):
        from bfg.support.models import SupportTicket
        workspace = get_required_workspace(self.request)
        customer, _ = Customer.objects.get_or_create(
            user=self.request.user,
            workspace=workspace,
            defaults={'is_active': True}
        )
        with transaction.atomic():
            serializer.save(
                workspace=workspace,
                customer=customer,
                ticket_number=SupportTicket.next_ticket_number(workspace),
                channel='web',
                status='new',
            )


class OptionsView(APIView):
    """
    Provide cached option lists for select fields.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request, *args, **kwargs):
        workspace = getattr(request, 'workspace', None)
        if not workspace:
            return Response({})

        # Collect options from registered modules
        options = {}
        for module_path in self.get_option_providers(workspace):
            try:
                module = __import__(module_path, fromlist=['get_options'])
                if hasattr(module, 'get_options'):
                    module_options = module.get_options(workspace)
                    if isinstance(module_options, dict):
                        options.update(module_options)
            except Exception as exc:
                # Fail gracefully; log for debugging
                import logging
                logger = logging.getLogger(__name__)
                logger.warning("Failed to load options from %s: %s", module_path, exc)

        return Response(options)

    def get_option_providers(self, workspace=None):
        """
        Dynamically discover option providers from installed bfg.* apps.
        Looks for <app>.options with a get_options(workspace) function, skipping apps
        whose extension the workspace does not use.
        """
        from bfg.common.extensions import unavailable_apps

        switched_off = unavailable_apps(workspace)
        providers = []
        for app_config in apps.get_app_configs():
            if app_config.label in switched_off:
                continue
            module_path = f"{app_config.name}.options"
            try:
                module = importlib.import_module(module_path)
                if hasattr(module, 'get_options'):
                    providers.append(module_path)
            except ImportError:
                continue
        return providers


class CustomerSegmentViewSet(viewsets.ModelViewSet):
    """Customer segment management ViewSet"""
    serializer_class = CustomerSegmentSerializer
    permission_classes = [IsAuthenticated, IsWorkspaceStaff]
    
    def get_queryset(self):
        """Get customer segments for current workspace"""
        queryset = CustomerSegment.objects.filter(
            workspace=self.request.workspace
        )
        
        # Filter by active status if provided
        is_active = self.request.query_params.get('is_active')
        if is_active is not None:
            queryset = queryset.filter(is_active=is_active.lower() == 'true')
        
        return queryset.order_by('name')
    
    def perform_create(self, serializer):
        """Create segment with workspace"""
        serializer.save(workspace=self.request.workspace)


class CustomerTagViewSet(viewsets.ModelViewSet):
    """Customer tag management ViewSet"""
    serializer_class = CustomerTagSerializer
    permission_classes = [IsAuthenticated, IsWorkspaceStaff]
    
    def get_queryset(self):
        """Get customer tags for current workspace"""
        return CustomerTag.objects.filter(
            workspace=self.request.workspace
        ).prefetch_related('customers').order_by('name')
    
    def perform_create(self, serializer):
        """Create tag with workspace"""
        serializer.save(workspace=self.request.workspace)
    
    @action(detail=True, methods=['post'])
    def tag_customers(self, request, pk=None):
        """Tag multiple customers"""
        tag = self.get_object()
        customer_ids = request.data.get('customer_ids', [])
        
        if not customer_ids:
            return Response(
                {'detail': 'customer_ids is required'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        customers = Customer.objects.filter(
            id__in=customer_ids,
            workspace=request.workspace
        )
        
        tag.customers.add(*customers)
        
        return Response({
            'success': True,
            'tagged_count': len(customer_ids),
            'total_customers': tag.customers.count()
        })
    
    @action(detail=True, methods=['post'])
    def untag_customers(self, request, pk=None):
        """Untag multiple customers"""
        tag = self.get_object()
        customer_ids = request.data.get('customer_ids', [])
        
        if not customer_ids:
            return Response(
                {'detail': 'customer_ids is required'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        customers = Customer.objects.filter(
            id__in=customer_ids,
            workspace=request.workspace
        )
        
        tag.customers.remove(*customers)
        
        return Response({
            'success': True,
            'untagged_count': len(customer_ids),
            'total_customers': tag.customers.count()
        })


from bfg.common.seed_data import COUNTRY_LIST


class StaffRoleViewSet(viewsets.ModelViewSet):
    """Staff role management ViewSet.

    Reads: any active workspace staff. Writes: workspace admin only.
    """
    serializer_class = StaffRoleSerializer
    permission_classes = [IsAuthenticated, StaffReadAdminWrite]

    def get_queryset(self):
        return StaffRole.objects.filter(
            workspace=self.request.workspace
        ).order_by('owner_module', 'name')

    def perform_create(self, serializer):
        """User-defined roles always start as non-system + no module ownership."""
        data = serializer.validated_data
        if 'code' not in data or not data['code']:
            from django.utils.text import slugify
            code = slugify(data['name']).upper().replace('-', '_')
            base_code = code
            counter = 1
            while StaffRole.objects.filter(workspace=self.request.workspace, code=code).exists():
                code = f"{base_code}_{counter}"
                counter += 1
            serializer.save(
                workspace=self.request.workspace,
                code=code,
                is_system=False,
                owner_module='',
            )
        else:
            serializer.save(
                workspace=self.request.workspace,
                is_system=False,
                owner_module='',
            )

    def perform_update(self, serializer):
        instance = serializer.instance
        # System roles cannot have their code/identity changed; permissions
        # remain editable so the workspace admin can override defaults.
        if instance.is_system:
            for field in ('code', 'is_system', 'owner_module', 'default_permissions'):
                serializer.validated_data.pop(field, None)
        serializer.save()

    def destroy(self, request, *args, **kwargs):
        """System roles can be deactivated but not deleted outright."""
        instance = self.get_object()
        if instance.is_system:
            return Response(
                {'detail': 'System roles cannot be deleted. Set is_active=false instead.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return super().destroy(request, *args, **kwargs)

    @action(detail=True, methods=['post'], url_path='restore_defaults',
            permission_classes=[IsAuthenticated, IsWorkspaceAdmin])
    def restore_defaults(self, request, pk=None):
        """
        Reset this role's ``permissions`` back to its module-declared
        ``default_permissions``. Admin-only.

        POST /api/v1/staff-roles/{id}/restore_defaults/
        """
        from bfg.common.services.role_provisioning import restore_role_to_defaults
        role = self.get_object()
        if not role.is_system or not role.default_permissions:
            return Response(
                {'detail': 'This role has no system defaults to restore.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        changed = restore_role_to_defaults(role)
        return Response({
            'role': StaffRoleSerializer(role).data,
            'changed': changed,
        })

    @action(detail=False, methods=['get'], url_path='permission_catalog',
            permission_classes=[IsAuthenticated, IsWorkspaceStaff])
    def permission_catalog(self, request):
        """
        Permission keys + actions every BFG module exposes — used by the
        role editor UI to render the checkbox grid.

        GET /api/v1/staff-roles/permission_catalog/
        """
        from bfg.common.role_registry import role_registry
        return Response({'modules': role_registry.to_catalog_payload()})

    @action(detail=False, methods=['post'], url_path='sync_system_roles',
            permission_classes=[IsAuthenticated, IsWorkspaceAdmin])
    def sync_system_roles(self, request):
        """
        Materialise any newly-registered system roles into the current
        workspace. Idempotent — existing customised ``permissions`` are
        preserved; only ``default_permissions`` and metadata refresh.

        POST /api/v1/staff-roles/sync_system_roles/
        """
        from bfg.common.services.role_provisioning import provision_system_roles
        result = provision_system_roles(request.workspace)
        return Response({
            'created': result.created,
            'updated': result.updated,
            'skipped': result.skipped,
        })


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def countries_list(request):
    """
    Get list of countries (ISO 3166-1 alpha-2 codes)
    Returns list of {code, name, name_zh, currency, timezone, ...} objects

    Served from the onboarding catalog rather than the four-entry seed list this
    used to return: the setup wizard already needs a real country table with the
    currency and timezone each one implies, and two lists would disagree the
    moment either was extended.
    """
    from bfg.common.onboarding.catalog import country_options

    return Response(country_options())


# ── Staff Member Management ───────────────────────────────────────

class StaffMemberViewSet(viewsets.ModelViewSet):
    """
    Staff member management ViewSet (admin only).

    GET    /api/v1/staff-members/        — list all staff in workspace
    POST   /api/v1/staff-members/        — add a user as staff with a role
    GET    /api/v1/staff-members/{id}/   — retrieve a staff member
    PATCH  /api/v1/staff-members/{id}/   — change role or active status
    DELETE /api/v1/staff-members/{id}/   — remove from workspace
    """
    from bfg.common.serializers import StaffMemberSerializer as _StaffMemberSerializer
    serializer_class = _StaffMemberSerializer
    permission_classes = [IsAuthenticated, IsWorkspaceAdmin]
    http_method_names = ['get', 'post', 'patch', 'delete', 'head', 'options']

    def get_queryset(self):
        from bfg.common.models import StaffMember
        return StaffMember.all_objects.filter(
            workspace=self.request.workspace
        ).select_related('user', 'role').order_by('-created_at')

    def perform_create(self, serializer):
        serializer.save(workspace=self.request.workspace)

    def destroy(self, request, *args, **kwargs):
        """Refuse to delete the last admin of the workspace."""
        from bfg.common.models import StaffMember
        instance = self.get_object()
        if instance.role.code == 'admin':
            remaining_admins = StaffMember.all_objects.filter(
                workspace=request.workspace,
                role__code='admin',
                is_active=True
            ).exclude(pk=instance.pk).count()
            if remaining_admins == 0:
                return Response(
                    {'detail': 'Cannot remove the last admin of the workspace.'},
                    status=status.HTTP_400_BAD_REQUEST
                )
        self.perform_destroy(instance)
        return Response(status=status.HTTP_204_NO_CONTENT)


# ── API Key Management ────────────────────────────────────────────

class APIKeyViewSet(viewsets.ModelViewSet):
    """
    CRUD for workspace API keys.

    * ``POST``   — create a new key (response includes the one-time ``api_secret``).
    * ``GET``    — list / retrieve keys (secret is never shown again).
    * ``PATCH``  — update name / is_active / expires_at.
    * ``DELETE`` — permanently remove a key.
    * ``POST /api-keys/{id}/regenerate/`` — rotate the secret.
    """
    permission_classes = [IsAuthenticated, IsWorkspaceAdmin]
    http_method_names = ['get', 'post', 'patch', 'delete', 'head', 'options']

    def get_serializer_class(self):
        from bfg.common.serializers import APIKeySerializer, APIKeyCreateSerializer
        if self.action == 'create':
            return APIKeyCreateSerializer
        return APIKeySerializer

    def get_queryset(self):
        from bfg.common.models import APIKey
        workspace = getattr(self.request, 'workspace', None)
        if workspace:
            return APIKey.objects.filter(workspace=workspace)
        return APIKey.objects.none()

    def perform_create(self, serializer):
        from bfg.common.models import APIKey
        workspace = getattr(self.request, 'workspace', None)
        if not workspace:
            from rest_framework.exceptions import ValidationError
            raise ValidationError('No workspace found.')

        instance, raw_secret = APIKey.create_key(
            workspace=workspace,
            name=serializer.validated_data['name'],
            created_by=self.request.user if self.request.user.is_authenticated else None,
            expires_at=serializer.validated_data.get('expires_at'),
        )
        # Attach the raw secret so the serializer can include it in the response
        instance.api_secret = raw_secret
        serializer.instance = instance

    @action(detail=True, methods=['post'])
    def regenerate(self, request, pk=None):
        """
        Rotate the secret for an existing key.

        Returns the new ``api_key`` (prefix, unchanged) and ``api_secret`` (new plain text).
        """
        from bfg.common.models.api_key import generate_api_key_secret, hash_secret
        from bfg.common.serializers import APIKeyCreateSerializer

        api_key = self.get_object()
        new_secret = generate_api_key_secret()
        api_key.secret_hash = hash_secret(new_secret)
        api_key.save(update_fields=['secret_hash', 'updated_at'])

        api_key.api_secret = new_secret
        serializer = APIKeyCreateSerializer(api_key)
        return Response(serializer.data)


# ── Staff Invitation Management ───────────────────────────────────

class InvitationViewSet(viewsets.GenericViewSet,
                         mixins.ListModelMixin,
                         mixins.RetrieveModelMixin,
                         mixins.DestroyModelMixin):
    """
    Workspace-scoped invitation management (admin only).

    GET    /api/v1/staff-invitations/                — list invitations
    POST   /api/v1/staff-invitations/                — invite one or many emails
    GET    /api/v1/staff-invitations/{uuid}/         — retrieve
    DELETE /api/v1/staff-invitations/{uuid}/         — revoke (does not delete row)
    POST   /api/v1/staff-invitations/{uuid}/resend/  — regenerate token + email
    """
    permission_classes = [IsAuthenticated, IsWorkspaceAdmin]
    lookup_field = 'uuid'
    http_method_names = ['get', 'post', 'delete', 'head', 'options']

    def get_serializer_class(self):
        from bfg.common.serializers import (
            InvitationSerializer, InvitationCreateSerializer,
        )
        if self.action == 'create':
            return InvitationCreateSerializer
        return InvitationSerializer

    def get_queryset(self):
        from bfg.common.models import Invitation
        qs = Invitation.objects.filter(
            workspace=self.request.workspace,
        ).select_related('role', 'invited_by', 'accepted_by').order_by('-created_at')
        status_filter = self.request.query_params.get('status')
        if status_filter:
            qs = qs.filter(status=status_filter)
        return qs

    def list(self, request, *args, **kwargs):
        # Lazy expire pending invitations whose deadline has passed.
        from bfg.common.models import Invitation
        from django.utils import timezone
        Invitation.objects.filter(
            workspace=request.workspace,
            status=Invitation.STATUS_PENDING,
            expires_at__lte=timezone.now(),
        ).update(status=Invitation.STATUS_EXPIRED)
        return super().list(request, *args, **kwargs)

    def create(self, request, *args, **kwargs):
        from bfg.common.models import StaffRole
        from bfg.common.serializers import (
            InvitationCreateSerializer, InvitationSerializer,
        )
        from bfg.common.services import InvitationService

        serializer = InvitationCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        emails = serializer.validated_data['_emails']
        role_id = serializer.validated_data['role_id']
        expiry_hours = serializer.validated_data.get('expiry_hours')
        message = serializer.validated_data.get('message', '')

        try:
            role = StaffRole.objects.get(pk=role_id, workspace=request.workspace)
        except StaffRole.DoesNotExist:
            return Response(
                {'role_id': 'Role not found in this workspace.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        service = InvitationService(workspace=request.workspace, actor=request.user)
        created = []
        errors = []
        for email in emails:
            try:
                invitation, _raw = service.create(
                    email=email,
                    role=role,
                    expiry_hours=expiry_hours,
                    message=message,
                )
                created.append(invitation)
            except Exception as exc:  # noqa: BLE001 — collect per-email errors
                detail = getattr(exc, 'detail', None) or str(exc)
                errors.append({'email': email, 'error': detail})

        out = InvitationSerializer(created, many=True).data
        return Response(
            {'created': out, 'errors': errors},
            status=status.HTTP_201_CREATED if created else status.HTTP_400_BAD_REQUEST,
        )

    def destroy(self, request, *args, **kwargs):
        """Revoke an invitation (set status, do not delete)."""
        from bfg.common.services import InvitationService
        invitation = self.get_object()
        service = InvitationService(workspace=request.workspace, actor=request.user)
        service.revoke(invitation)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=['post'])
    def resend(self, request, uuid=None):
        from bfg.common.serializers import InvitationSerializer
        from bfg.common.services import InvitationService
        invitation = self.get_object()
        expiry_hours = request.data.get('expiry_hours') if isinstance(request.data, dict) else None
        service = InvitationService(workspace=request.workspace, actor=request.user)
        invitation, _raw = service.resend(invitation, expiry_hours=expiry_hours)
        return Response(InvitationSerializer(invitation).data)


# ── Public invitation endpoints (no workspace context required) ────

class InvitationPreviewView(APIView):
    """GET /api/v1/invitations/preview/?token=...&uuid=..."""
    permission_classes = [AllowAny]

    def get(self, request):
        from bfg.common.models import User
        from bfg.common.serializers import InvitationPreviewSerializer
        from bfg.common.services import find_invitation_by_token
        token = request.query_params.get('token', '')
        uuid_str = request.query_params.get('uuid')
        invitation = find_invitation_by_token(token, uuid_str)
        data = InvitationPreviewSerializer(invitation).data
        data['account_exists'] = User.objects.filter(
            email__iexact=invitation.email
        ).exists()
        return Response(data)


class InvitationAcceptView(APIView):
    """
    POST /api/v1/invitations/accept/
    Body: { "token": "...", "uuid": "..." }
    Requires the caller to be authenticated as the invited user.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        from bfg.common.serializers import InvitationPreviewSerializer
        from bfg.common.services import accept_invitation, find_invitation_by_token
        token = request.data.get('token', '')
        uuid_str = request.data.get('uuid')
        invitation = find_invitation_by_token(token, uuid_str)
        accept_invitation(invitation, request.user)
        return Response({
            'invitation': InvitationPreviewSerializer(invitation).data,
            'workspace': {
                'id': invitation.workspace.id,
                'uuid': str(invitation.workspace.uuid),
                'name': invitation.workspace.name,
                'slug': invitation.workspace.slug,
            },
        })
