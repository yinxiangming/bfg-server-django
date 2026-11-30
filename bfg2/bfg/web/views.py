"""
BFG Web Module API Views

ViewSets for web module
"""

from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework.parsers import MultiPartParser, FormParser
from rest_framework.exceptions import ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.views import APIView
from rest_framework.throttling import AnonRateThrottle
from django.db import models, transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404 as django_get_object_or_404
from django.utils import timezone

from bfg.core.permissions import IsWorkspaceAdmin, IsWorkspaceStaff, StaffReadAdminWrite
from bfg.web.models import (
    Site, Theme, Language, Page, Post, Media, Category, Tag, Menu, Inquiry,
    BookingTimeSlot, Booking,
    NewsletterSubscription, NewsletterTemplate, NewsletterSend, NewsletterSendLog,
)
from bfg.web.serializers import (
    SiteSerializer,
    ThemeSerializer,
    LanguageSerializer,
    PageListSerializer,
    PageDetailSerializer,
    PageRenderedSerializer,
    PostListSerializer,
    PublishedPostSerializer,
    PostDetailSerializer,
    MediaSerializer,
    CategorySerializer,
    TagSerializer,
    MenuSerializer,
    InquiryListSerializer,
    InquiryDetailSerializer,
    InquiryCreateSerializer,
    BookingTimeSlotSerializer,
    BookingSerializer,
    NewsletterSubscriptionCreateSerializer,
    NewsletterSubscriptionListSerializer,
    NewsletterSubscriptionDetailSerializer,
    NewsletterSubscriptionUpdateSerializer,
    NewsletterTemplateSerializer,
    NewsletterSendSerializer,
    NewsletterSendLogSerializer,
)
from bfg.web.services import SiteService, PageService, PostService, MediaService, BlockService, InquiryService, NewsletterService, SiteConfigService
from bfg.core.events import global_dispatcher


def get_workspace(request):
    """Safely get workspace from request"""
    workspace = getattr(request, 'workspace', None)
    if not workspace:
        from rest_framework.exceptions import NotFound
        raise NotFound("No workspace available. Please ensure a workspace exists and is active.")
    return workspace


def is_workspace_staff(request, workspace):
    """DRF authentication may run after the Django membership middleware."""
    from django.conf import settings
    from bfg.common.models import StaffMember
    user = request.user
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser and getattr(settings, 'BFG_SUPERUSER_BYPASS_WORKSPACE_PERMISSIONS', True):
        return True
    return StaffMember.all_objects.filter(workspace=workspace, user=user, is_active=True).exists()


class SiteViewSet(viewsets.ModelViewSet):
    """
    Site management ViewSet.

    Reads (list/retrieve/export) are open to any active workspace staff —
    the admin UI uses this to render site name, theme and default language
    on every page. Mutations stay admin-only.
    """
    serializer_class = SiteSerializer
    permission_classes = [IsAuthenticated, StaffReadAdminWrite]
    
    def get_queryset(self):
        """Get sites for current workspace"""
        workspace = get_workspace(self.request)
        return Site.objects.filter(
            workspace=workspace
        ).select_related('theme')
    
    def perform_create(self, serializer):
        """Create site using service"""
        workspace = get_workspace(self.request)
        serializer.save(workspace=workspace)
    
    @action(detail=True, methods=['post'])
    def set_default(self, request, pk=None):
        """Set site as default"""
        site = self.get_object()
        workspace = get_workspace(request)
        service = SiteService(
            workspace=workspace,
            user=request.user
        )
        site = service.set_default_site(site)
        serializer = self.get_serializer(site)
        return Response(serializer.data)

    @action(detail=False, methods=['get'], url_path='export')
    def export_site(self, request):
        """Export current workspace site data (Site, Theme, Pages, Menus) as JSON for backup/restore."""
        workspace = get_workspace(request)
        service = SiteConfigService(workspace=workspace, user=request.user)
        include_theme = request.query_params.get('include_theme', 'true').lower() != 'false'
        data = service.export_site(include_theme=include_theme)
        return Response(data)

    @action(detail=False, methods=['post'], url_path='import')
    def import_site(self, request):
        """Import site config JSON (merge or replace). Body: { \"config\": {...}, \"mode\": \"merge\"|\"replace\" }."""
        workspace = get_workspace(request)
        config = request.data.get('config') or request.data
        mode = (request.data.get('mode') or 'merge').strip().lower()
        if mode not in ('merge', 'replace'):
            return Response({'detail': 'mode must be merge or replace'}, status=status.HTTP_400_BAD_REQUEST)
        service = SiteConfigService(workspace=workspace, user=request.user)
        try:
            result = service.load_from_config(config, created_by_user=request.user, mode=mode)
            return Response({
                'detail': 'Import completed',
                'site': result.get('site').name if result.get('site') else None,
                'pages_count': len(result.get('pages', [])),
            })
        except Exception as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)


class PageViewSet(viewsets.ModelViewSet):
    """
    Page management ViewSet

    Public can view published pages, staff can manage all pages.
    Retrieve supports both pk (numeric) and slug for admin and public URLs.
    """
    lookup_field = 'slug'

    def get_object(self):
        """Resolve by pk when URL kwarg is numeric, else by slug (for admin vs public URLs)."""
        queryset = self.filter_queryset(self.get_queryset())
        lookup_url_kwarg = self.lookup_url_kwarg or self.lookup_field
        lookup_value = self.kwargs[lookup_url_kwarg]
        if isinstance(lookup_value, str) and lookup_value.isdigit():
            filter_kwargs = {'pk': int(lookup_value)}
        else:
            filter_kwargs = {self.lookup_field: lookup_value}
        return django_get_object_or_404(queryset, **filter_kwargs)

    def get_serializer_class(self):
        """Return appropriate serializer"""
        return PageListSerializer if self.action == 'list' else PageDetailSerializer
    
    def get_permissions(self):
        """Set permissions based on action.

        ``rendered`` is the storefront-safe public endpoint
        (``GET /api/v1/web/pages/<slug>/rendered/``) — anonymous OK.
        Everything else (list / retrieve / create / update / delete) is
        admin only; the bare collection exposes draft pages, ``status``,
        ``created_by`` and other admin-internal fields.
        """
        if self.action in ('rendered', 'published'):
            return [AllowAny()]
        return [IsAuthenticated(), IsWorkspaceStaff()]

    @action(detail=False, methods=['get'], permission_classes=[AllowAny])
    def published(self, request):
        pages = Page.objects.filter(workspace=get_workspace(request), status='published',
                                    language=request.query_params.get('lang', 'en')).order_by('order', 'id')
        rows = list(pages.values('id', 'slug', 'title', 'updated_at'))
        return Response({'count': len(rows), 'next': None, 'results': rows})

    def get_queryset(self):
        """Get pages based on permissions"""
        workspace = get_workspace(self.request)
        user = self.request.user
        
        queryset = Page.objects.filter(workspace=workspace).select_related('parent', 'created_by')
        
        # Non-staff can only see published pages
        if not is_workspace_staff(self.request, workspace):
            queryset = queryset.filter(status='published')
        
        # Filter by parent if provided
        parent_id = self.request.query_params.get('parent')
        if parent_id:
            queryset = queryset.filter(parent_id=parent_id)

        # Filter by language only when ?lang= is provided; omit param to list all languages (e.g. admin).
        # `rendered` resolves language fallbacks in PageService — do not narrow queryset by lang or get_object() misses en-only pages.
        lang_param = self.request.query_params.get('lang')
        if lang_param is not None and getattr(self, 'action', None) != 'rendered':
            queryset = queryset.filter(language=lang_param)

        return queryset.order_by('order', 'title')
    
    def perform_create(self, serializer):
        """Create page using service"""
        workspace = get_workspace(self.request)
        service = PageService(
            workspace=workspace,
            user=self.request.user
        )
        page = service.create_page(
            title=serializer.validated_data['title'],
            content=serializer.validated_data.get('content', ''),
            **{k: v for k, v in serializer.validated_data.items() if k not in ['title', 'content']}
        )
        serializer.instance = page
    
    @action(detail=True, methods=['post'])
    def publish(self, request, slug=None):
        """Publish page"""
        page = self.get_object()
        workspace = get_workspace(request)
        service = PageService(
            workspace=workspace,
            user=request.user
        )
        page = service.publish_page(page)
        serializer = self.get_serializer(page)
        return Response(serializer.data)
    
    @action(detail=False, methods=['get'])
    def tree(self, request):
        """Get hierarchical page structure"""
        workspace = get_workspace(request)
        service = PageService(
            workspace=workspace,
            user=request.user
        )
        language = request.query_params.get('lang', 'en')
        pages = service.get_page_tree(language)
        serializer = PageListSerializer(pages, many=True)
        return Response(serializer.data)
    
    @action(detail=True, methods=['get'], permission_classes=[AllowAny])
    def rendered(self, request, slug=None):
        """Get rendered page with resolved blocks for public display"""
        workspace = get_workspace(request)
        service = PageService(
            workspace=workspace,
            user=request.user if request.user.is_authenticated else None
        )
        language = request.query_params.get('lang', 'en')
        
        try:
            rendered_data = service.get_rendered_page(slug, language, request=request)
            return Response(rendered_data)
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_404_NOT_FOUND)
    
    @action(detail=True, methods=['put'])
    def blocks(self, request, slug=None):
        """Update page blocks configuration"""
        page = self.get_object()
        workspace = get_workspace(request)
        service = PageService(
            workspace=workspace,
            user=request.user
        )
        
        blocks = request.data.get('blocks', [])
        page = service.update_page_blocks(page, blocks)
        serializer = PageDetailSerializer(page)
        return Response(serializer.data)
    
    @action(detail=True, methods=['get'])
    def export(self, request, slug=None):
        """Export page configuration"""
        page = self.get_object()
        workspace = get_workspace(request)
        service = PageService(
            workspace=workspace,
            user=request.user
        )
        config = service.export_page_config(page)
        return Response(config)
    
    @action(detail=False, methods=['post'], url_path='import')
    def import_config(self, request):
        """Import page configuration"""
        workspace = get_workspace(request)
        service = PageService(
            workspace=workspace,
            user=request.user
        )
        
        config = request.data.get('config', {})
        slug = request.data.get('slug')
        
        if not config:
            return Response(
                {'error': 'Config is required'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        page = service.import_page_config(config, slug)
        serializer = PageDetailSerializer(page)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class PostViewSet(viewsets.ModelViewSet):
    """
    Blog post management ViewSet
    
    Public can view published posts, staff can manage all posts
    """
    lookup_field = 'slug'

    def get_object(self):
        """Resolve detail by numeric primary key (admin) or slug (public URLs)."""
        lookup = self.kwargs.get(self.lookup_field)
        queryset = self.filter_queryset(self.get_queryset())
        if lookup is not None and str(lookup).isdigit():
            obj = django_get_object_or_404(queryset, pk=int(lookup))
        else:
            obj = django_get_object_or_404(queryset, **{self.lookup_field: lookup})
        self.check_object_permissions(self.request, obj)
        return obj
    
    def get_serializer_class(self):
        """List uses concise serializer; all writes and detail use full serializer (author read-only, etc.)."""
        if self.action == 'list':
            return PostListSerializer
        return PostDetailSerializer
    
    def get_permissions(self):
        """Set permissions based on action.

        ``rendered`` is the storefront-safe public endpoint
        (``GET /api/v1/web/posts/<slug>/rendered/``) — anonymous OK.
        Everything else (list/retrieve/create/update/delete) is admin only —
        the bare collection exposes draft posts, ``status``, ``author`` and
        other admin-internal fields.
        """
        if self.action in ('rendered', 'published'):
            return [AllowAny()]
        return [IsAuthenticated(), IsWorkspaceStaff()]

    @action(detail=False, methods=['get'], permission_classes=[AllowAny])
    def published(self, request):
        """Paginated public content, scoped by tenant, category and publication time."""
        from django.utils import timezone

        queryset = Post.objects.filter(
            workspace=get_workspace(request), status='published',
            published_at__lte=timezone.now(), category__is_active=True,
            language=request.query_params.get('lang', 'en'),
        ).select_related('category').order_by('id')
        category_slug = request.query_params.get('category_slug')
        if category_slug:
            queryset = queryset.filter(category__slug=category_slug)
        page = self.paginate_queryset(queryset)
        serializer = PublishedPostSerializer(page if page is not None else queryset, many=True, context={'request': request})
        return self.get_paginated_response(serializer.data) if page is not None else Response(serializer.data)

    def get_queryset(self):
        """Get posts based on permissions"""
        workspace = get_workspace(self.request)
        
        queryset = Post.objects.filter(workspace=workspace).select_related(
            'category', 'author'
        ).prefetch_related('tags')
        
        # Non-staff can only see published posts
        if not is_workspace_staff(self.request, workspace):
            from django.utils import timezone
            queryset = queryset.filter(
                status='published',
                published_at__lte=timezone.now()
            )
        
        # Filter by category
        category_id = self.request.query_params.get('category')
        if category_id:
            queryset = queryset.filter(category_id=category_id)
        
        # Filter by tag
        tag_id = self.request.query_params.get('tag')
        if tag_id:
            queryset = queryset.filter(tags__id=tag_id)

        is_staff = is_workspace_staff(self.request, workspace)

        # Filter by language: public list defaults to English; staff sees all languages unless ?lang= is set
        if is_staff:
            language = self.request.query_params.get('lang')
            if language:
                queryset = queryset.filter(language=language)
        else:
            language = self.request.query_params.get('lang', 'en')
            queryset = queryset.filter(language=language)

        # Staff/draft posts often have null published_at; order by recency so new items appear on page 1
        if is_staff:
            return queryset.order_by('-updated_at', '-id')
        return queryset.order_by('-published_at')
    
    def perform_create(self, serializer):
        """Create post using service"""
        workspace = get_workspace(self.request)
        service = PostService(
            workspace=workspace,
            user=self.request.user
        )
        
        # Handle tag_ids
        tag_ids = serializer.validated_data.pop('tag_ids', None)
        if tag_ids:
            tags = Tag.objects.filter(id__in=tag_ids, workspace=workspace)
            serializer.validated_data['tags'] = tags
        
        post = service.create_post(
            title=serializer.validated_data['title'],
            content=serializer.validated_data['content'],
            **{k: v for k, v in serializer.validated_data.items() if k not in ['title', 'content']}
        )
        serializer.instance = post
    
    def perform_update(self, serializer):
        """Update post using service"""
        workspace = get_workspace(self.request)
        service = PostService(
            workspace=workspace,
            user=self.request.user
        )
        
        # Handle tag_ids
        tag_ids = serializer.validated_data.pop('tag_ids', None)
        if tag_ids is not None:
            tags = Tag.objects.filter(id__in=tag_ids, workspace=workspace)
            serializer.validated_data['tags'] = tags
        
        post = service.update_post(
            serializer.instance,
            **serializer.validated_data
        )
        serializer.instance = post
    
    @action(detail=True, methods=['post'])
    def publish(self, request, slug=None):
        """Publish post immediately"""
        post = self.get_object()
        workspace = get_workspace(request)
        service = PostService(
            workspace=workspace,
            user=request.user
        )
        post = service.publish_post(post)
        serializer = self.get_serializer(post)
        return Response(serializer.data)
    
    @action(detail=True, methods=['post'])
    def schedule(self, request, slug=None):
        """Schedule post for future publishing"""
        post = self.get_object()
        publish_at = request.data.get('publish_at')
        
        if not publish_at:
            return Response(
                {'detail': 'publish_at is required'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        workspace = get_workspace(request)
        service = PostService(
            workspace=workspace,
            user=request.user
        )
        post = service.schedule_post(post, publish_at)
        serializer = self.get_serializer(post)
        return Response(serializer.data)

    @action(detail=True, methods=['get'], permission_classes=[AllowAny])
    def rendered(self, request, slug=None):
        """Get a published post for public storefront display"""
        workspace = get_workspace(request)
        service = PostService(
            workspace=workspace,
            user=request.user if request.user.is_authenticated else None
        )
        language = request.query_params.get('lang', 'en')

        try:
            rendered_data = service.get_rendered_post(slug, language)
            return Response(rendered_data)
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_404_NOT_FOUND)


class MediaViewSet(viewsets.ModelViewSet):
    """
    Media library ViewSet
    
    Staff can upload and manage media files
    """
    serializer_class = MediaSerializer
    permission_classes = [IsAuthenticated, IsWorkspaceStaff]
    parser_classes = [MultiPartParser, FormParser]
    
    def get_queryset(self):
        """Get media files for current workspace"""
        workspace = get_workspace(self.request)
        queryset = Media.objects.filter(
            workspace=workspace
        ).select_related('uploaded_by')
        
        # Filter by type if provided
        file_type = self.request.query_params.get('type')
        if file_type:
            queryset = queryset.filter(file_type=file_type)
        
        return queryset.order_by('-uploaded_at')
    
    def perform_create(self, serializer):
        """Upload media using service"""
        workspace = get_workspace(self.request)
        service = MediaService(
            workspace=workspace,
            user=self.request.user
        )
        
        file = self.request.FILES.get('file')
        if not file:
            from bfg.core.exceptions import ValidationError
            raise ValidationError('File is required')
        
        media = service.upload_media(
            file=file,
            title=self.request.data.get('title', ''),
            alt_text=self.request.data.get('alt_text', ''),
            caption=self.request.data.get('caption', ''),
        )
        serializer.instance = media
    
    def perform_destroy(self, instance):
        """Delete media using service"""
        workspace = get_workspace(self.request)
        service = MediaService(
            workspace=workspace,
            user=self.request.user
        )
        service.delete_media(instance)


class CategoryViewSet(viewsets.ModelViewSet):
    """Category management ViewSet"""
    serializer_class = CategorySerializer
    permission_classes = [IsAuthenticated, IsWorkspaceStaff]
    
    def get_queryset(self):
        """Get categories for current workspace"""
        workspace = get_workspace(self.request)
        content_type = self.request.query_params.get('content_type', '')

        queryset = Category.objects.filter(workspace=workspace).select_related('parent')

        # Staff admin: all locales in one list unless ?lang= is set (aligns with PostViewSet list behavior)
        language = self.request.query_params.get('lang')
        if language:
            queryset = queryset.filter(language=language)
        
        # Filter by content type if provided
        if content_type:
            queryset = queryset.filter(
                Q(content_type_name='') | Q(content_type_name=content_type)
            )
        
        # Filter active by default only for list actions
        # For retrieve/update/delete, show all to allow management of inactive categories
        if self.action == 'list':
            show_all = self.request.query_params.get('show_all', 'false').lower() == 'true'
            if not show_all:
                queryset = queryset.filter(is_active=True)
        
        return queryset.order_by('order', 'name')
    
    def perform_create(self, serializer):
        """Set workspace on create"""
        workspace = get_workspace(self.request)
        serializer.save(workspace=workspace)
    
    @action(detail=False, methods=['get'])
    def templates(self, request):
        """Get available category templates"""
        from bfg.web.category_templates import get_all_templates
        return Response(get_all_templates())

    @action(detail=False, methods=['get'], url_path='schema-template')
    def schema_template(self, request):
        """Return full template payload including fields_schema for a template key."""
        from bfg.web.category_templates import get_template

        key = request.query_params.get('key')
        if not key:
            return Response(
                {'detail': 'Query parameter "key" is required'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        template = get_template(key)
        if not template:
            return Response({'detail': 'Template not found'}, status=status.HTTP_404_NOT_FOUND)
        return Response({'key': key, **template})
    
    @action(detail=False, methods=['post'], url_path='from-template')
    def from_template(self, request):
        """Create category from template"""
        from bfg.web.category_templates import get_template
        from django.utils.text import slugify
        
        workspace = get_workspace(request)
        template_key = request.data.get('template')
        name = request.data.get('name')
        slug = request.data.get('slug')
        language = request.data.get('language', 'en')
        
        if not template_key:
            return Response(
                {'error': 'Template key is required'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        template = get_template(template_key)
        if not template:
            return Response(
                {'error': f"Template '{template_key}' not found"},
                status=status.HTTP_404_NOT_FOUND
            )
        
        # Use template defaults if not provided
        final_name = name or template.get('name_zh' if language == 'zh' else 'name', template_key)
        final_slug = slug or slugify(final_name or template_key)
        
        # Check for existing slug
        if Category.objects.filter(workspace=workspace, slug=final_slug, language=language).exists():
            return Response(
                {'error': f"Category with slug '{final_slug}' already exists"},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        category = Category.objects.create(
            workspace=workspace,
            name=final_name,
            slug=final_slug,
            description=template.get('description_zh' if language == 'zh' else 'description', ''),
            content_type_name=template['content_type_name'],
            icon=template.get('icon', ''),
            fields_schema=template.get('fields_schema', {}),
            language=language,
        )
        
        serializer = CategorySerializer(category)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class TagViewSet(viewsets.ModelViewSet):
    """Tag management ViewSet"""
    serializer_class = TagSerializer
    permission_classes = [IsAuthenticated, IsWorkspaceStaff]

    def perform_create(self, serializer):
        serializer.save(workspace=get_workspace(self.request))
    
    def get_queryset(self):
        """Get tags for current workspace"""
        workspace = get_workspace(self.request)
        language = self.request.query_params.get('lang', 'en')
        return Tag.objects.filter(
            workspace=workspace,
            language=language
        ).order_by('name')


class ThemeViewSet(viewsets.ModelViewSet):
    """Theme management ViewSet"""
    serializer_class = ThemeSerializer
    permission_classes = [IsAuthenticated, StaffReadAdminWrite]
    parser_classes = [MultiPartParser, FormParser]
    
    def get_queryset(self):
        """Get themes for current workspace"""
        workspace = get_workspace(self.request)
        queryset = Theme.objects.filter(workspace=workspace)
        
        # Filter active by default, but allow showing all for management
        show_all = self.request.query_params.get('show_all', 'false').lower() == 'true'
        if not show_all:
            queryset = queryset.filter(is_active=True)
        
        return queryset.order_by('name')
    
    def perform_create(self, serializer):
        """Set workspace on create"""
        workspace = get_workspace(self.request)
        serializer.save(workspace=workspace)


class LanguageViewSet(viewsets.ModelViewSet):
    """Language management ViewSet"""
    serializer_class = LanguageSerializer
    permission_classes = [IsAuthenticated, IsWorkspaceStaff]
    
    def get_queryset(self):
        """Get languages for current workspace"""
        workspace = get_workspace(self.request)
        queryset = Language.objects.filter(workspace=workspace)
        
        # Filter active by default, but allow showing all for management
        show_all = self.request.query_params.get('show_all', 'false').lower() == 'true'
        if not show_all:
            queryset = queryset.filter(is_active=True)
        
        return queryset.order_by('order', 'name')
    
    def perform_create(self, serializer):
        """Set workspace on create"""
        workspace = get_workspace(self.request)
        serializer.save(workspace=workspace)
    
    @action(detail=True, methods=['post'])
    def set_default(self, request, pk=None):
        """Set language as default"""
        workspace = get_workspace(request)
        language = self.get_object()
        
        # Unset other default languages
        Language.objects.filter(workspace=workspace, is_default=True).update(is_default=False)
        
        # Set this as default
        language.is_default = True
        language.save()
        
        return Response({'status': 'default language set'})


class MenuViewSet(viewsets.ModelViewSet):
    """Menu management ViewSet"""
    serializer_class = MenuSerializer
    permission_classes = [IsAuthenticated, IsWorkspaceStaff]
    
    def get_queryset(self):
        """Get menus for current workspace. Filter by language only when lang query param is set (for admin list, show all languages)."""
        workspace = get_workspace(self.request)
        language = self.request.query_params.get('lang', '')
        location = self.request.query_params.get('location', '')
        
        queryset = Menu.objects.filter(workspace=workspace).prefetch_related('items')
        if language:
            queryset = queryset.filter(language=language)
        if location:
            queryset = queryset.filter(location=location)
        
        # Filter active by default, but allow showing all for management
        show_all = self.request.query_params.get('show_all', 'false').lower() == 'true'
        if not show_all:
            queryset = queryset.filter(is_active=True)
        
        return queryset.order_by('name')
    
    def perform_create(self, serializer):
        """Set workspace on create"""
        workspace = get_workspace(self.request)
        serializer.save(workspace=workspace)


class InquiryViewSet(viewsets.ModelViewSet):
    """
    Inquiry management ViewSet
    
    Public can create inquiries, staff can view and manage
    """
    
    def get_serializer_class(self):
        """Return appropriate serializer"""
        if self.action == 'create':
            return InquiryCreateSerializer
        if self.action == 'retrieve':
            return InquiryDetailSerializer
        return InquiryListSerializer
    
    def get_permissions(self):
        """Set permissions based on action"""
        if self.action == 'create':
            return [AllowAny()]
        return [IsAuthenticated(), IsWorkspaceStaff()]
    
    def get_queryset(self):
        """Get inquiries for current workspace"""
        workspace = get_workspace(self.request)
        
        queryset = Inquiry.objects.filter(
            workspace=workspace
        ).select_related('site', 'source_page', 'assigned_to')
        
        # Filter by status
        status_filter = self.request.query_params.get('status')
        if status_filter:
            queryset = queryset.filter(status=status_filter)
        
        # Filter by type
        inquiry_type = self.request.query_params.get('type')
        if inquiry_type:
            queryset = queryset.filter(inquiry_type=inquiry_type)
        
        # Filter by assigned user
        assigned_to = self.request.query_params.get('assigned_to')
        if assigned_to:
            queryset = queryset.filter(assigned_to_id=assigned_to)
        
        return queryset.order_by('-created_at')
    
    def perform_create(self, serializer):
        """Create inquiry using service"""
        workspace = get_workspace(self.request)
        service = InquiryService(
            workspace=workspace,
            user=self.request.user if self.request.user.is_authenticated else None
        )
        
        # Get client info
        ip_address = self.request.META.get('HTTP_X_FORWARDED_FOR', '').split(',')[0].strip()
        if not ip_address:
            ip_address = self.request.META.get('REMOTE_ADDR')
        
        user_agent = self.request.META.get('HTTP_USER_AGENT', '')
        
        # Get site from domain if available
        site = None
        host = self.request.META.get('HTTP_HOST', '')
        if host:
            site = Site.objects.filter(domain=host, workspace=workspace).first()
        
        inquiry = service.create_inquiry(
            name=serializer.validated_data['name'],
            message=serializer.validated_data['message'],
            inquiry_type=serializer.validated_data.get('inquiry_type', 'inquiry'),
            site=site,
            email=serializer.validated_data.get('email', ''),
            phone=serializer.validated_data.get('phone', ''),
            subject=serializer.validated_data.get('subject', ''),
            form_data=serializer.validated_data.get('form_data', {}),
            source_url=serializer.validated_data.get('source_url', ''),
            ip_address=ip_address,
            user_agent=user_agent,
        )
        serializer.instance = inquiry
    
    @action(detail=True, methods=['post'])
    def assign(self, request, pk=None):
        """Assign inquiry to user"""
        inquiry = self.get_object()
        workspace = get_workspace(request)
        service = InquiryService(workspace=workspace, user=request.user)
        
        user_id = request.data.get('user_id')
        inquiry = service.assign_inquiry(inquiry, user_id)
        serializer = InquiryDetailSerializer(inquiry)
        return Response(serializer.data)
    
    @action(detail=True, methods=['post'], url_path='update-status')
    def update_status(self, request, pk=None):
        """Update inquiry status"""
        inquiry = self.get_object()
        workspace = get_workspace(request)
        service = InquiryService(workspace=workspace, user=request.user)
        
        new_status = request.data.get('status')
        notes = request.data.get('notes')
        
        if not new_status:
            return Response(
                {'error': 'Status is required'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        inquiry = service.update_inquiry_status(inquiry, new_status, notes)
        serializer = InquiryDetailSerializer(inquiry)
        return Response(serializer.data)
    
    @action(detail=False, methods=['get'])
    def stats(self, request):
        """Get inquiry statistics"""
        workspace = get_workspace(request)
        service = InquiryService(workspace=workspace, user=request.user)
        return Response(service.get_inquiry_stats())


def _feedback_submitter_label(request):
    """Resolved from JWT/session when present; never trust client-supplied identity."""
    user = getattr(request, 'user', None)
    if not user or not getattr(user, 'is_authenticated', False):
        return None
    email = (getattr(user, 'email', None) or '').strip()
    username = (getattr(user, 'username', None) or '').strip()
    uid = getattr(user, 'pk', None)
    parts = []
    if email:
        parts.append(email)
    if username:
        parts.append(f'username={username}')
    if uid is not None:
        parts.append(f'id={uid}')
    return ', '.join(parts) if parts else None


def _env_flag(name: str, default: bool = True) -> bool:
    import os
    v = os.environ.get(name)
    if v is None:
        return default
    return str(v).strip().lower() in ('1', 'true', 'yes', 'on')


def _parse_feedback_image_data_url(image_base64: str):
    """Return (file_ext, raw_bytes) from a data URL, or (None, None)."""
    import re
    import base64
    import binascii

    s = (image_base64 or '').strip()
    if not s:
        return None, None
    m = re.match(r'^data:image/(png|jpeg|jpg|gif|webp);base64,(.+)$', s, re.IGNORECASE | re.DOTALL)
    if not m:
        return None, None
    fmt = m.group(1).lower()
    if fmt in ('jpeg', 'jpg'):
        ext = 'jpg'
    elif fmt == 'png':
        ext = 'png'
    elif fmt == 'gif':
        ext = 'gif'
    else:
        ext = 'webp'
    try:
        raw = base64.b64decode(m.group(2), validate=True)
    except (ValueError, binascii.Error):
        return None, None
    if len(raw) > 5_000_000:
        return None, None
    return ext, raw


def _save_feedback_screenshot_to_media_storage(workspace_id, image_base64):
    """
    Save feedback image using Django default file storage (same as Media / product uploads).
    Path: media/{workspace_id}/feedbacks/{uuid}.{ext} — matches media_upload_to with folder "feedbacks".
    """
    import uuid
    import logging
    from django.core.files.base import ContentFile
    from django.core.files.storage import default_storage

    ext, raw = _parse_feedback_image_data_url(image_base64)
    if not raw or workspace_id is None:
        return None
    name = f'media/{workspace_id}/feedbacks/{uuid.uuid4().hex}.{ext}'
    try:
        saved = default_storage.save(name, ContentFile(raw))
        try:
            if hasattr(default_storage, 'path'):
                logging.info('Feedback screenshot saved: %s', default_storage.path(saved))
        except Exception:
            pass
        return saved
    except Exception as e:
        logging.warning('Feedback: failed to save screenshot to storage: %s', e)
        return None


def _media_url_is_public_fetchable(url: str) -> bool:
    """Issue trackers (GitHub camo, Azure DevOps) embed images by fetching the URL
    server-side; they cannot reach localhost or private/internal hosts."""
    import ipaddress
    from urllib.parse import urlparse

    if not url or not url.startswith(('http://', 'https://')):
        return False
    parsed = urlparse(url)
    host = parsed.hostname
    if not host:
        return False
    host = host.lower()
    if host == 'localhost':
        return False
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_reserved:
            return False
    except ValueError:
        pass
    return True


def _public_url_for_stored_media(request, storage_name):
    """
    Absolute URL for GitHub issue markdown. S3 backends usually return https already.
    For local FileSystemStorage, use MEDIA_PUBLIC_BASE_URL (settings) or request.build_absolute_uri.
    """
    import logging
    from django.conf import settings as dj_settings
    from django.core.files.storage import default_storage

    url = default_storage.url(storage_name)
    if url.startswith(('http://', 'https://')):
        return url
    base = (getattr(dj_settings, 'MEDIA_PUBLIC_BASE_URL', None) or '').strip().rstrip('/')
    if base:
        path = url if url.startswith('/') else f'/{url}'
        return f'{base}{path}'
    if request is not None:
        return request.build_absolute_uri(url)
    logging.warning(
        'Feedback: relative media URL and no MEDIA_PUBLIC_BASE_URL; GitHub may not load the image'
    )
    return url


def _embed_feedback_screenshots_enabled():
    import os
    if os.environ.get('FEEDBACK_EMBED_SCREENSHOTS') is not None:
        return _env_flag('FEEDBACK_EMBED_SCREENSHOTS', True)
    return _env_flag('GITHUB_FEEDBACK_EMBED_SCREENSHOTS', True)


def _create_github_feedback_issue(
    feedback_type,
    content,
    source,
    image_base64,
    page_url=None,
    submitter_label=None,
    workspace_id=None,
    request=None,
    saved_storage_name=None,
):
    """Create a GitHub issue for feedback. Returns (issue_url or None, error or None)."""
    import os
    import logging
    import requests
    token = os.environ.get('GITHUB_TOKEN', '').strip()
    repo = os.environ.get('GITHUB_REPO', '').strip()
    if not token or not repo or '/' not in repo:
        return None, None
    title = f'[Feedback][{feedback_type}] {content[:60]}' + ('...' if len(content) > 60 else '')
    ref_url = page_url or '(not provided)'
    ref_user = submitter_label or 'anonymous'
    body_lines = [
        f'**Type:** {feedback_type}',
        f'**Source:** {source}',
        '',
        '**Context (reference):**',
        f'- Page URL: {ref_url}',
        f'- Logged-in user: {ref_user}',
        '',
        '**Content:**',
        '',
        content,
    ]
    if image_base64:
        embed_url = None
        saved_name = saved_storage_name
        if saved_name is None and _embed_feedback_screenshots_enabled() and workspace_id is not None:
            saved_name = _save_feedback_screenshot_to_media_storage(workspace_id, image_base64)
        if saved_name and _embed_feedback_screenshots_enabled():
            candidate = _public_url_for_stored_media(request, saved_name)
            if candidate and _media_url_is_public_fetchable(candidate):
                embed_url = candidate
        if embed_url:
            body_lines.extend(['', '**Screenshot:**', f'![feedback screenshot]({embed_url})'])
        elif saved_name and _embed_feedback_screenshots_enabled():
            body_lines.extend([
                '',
                '**Screenshot (storage path, not embedded in GitHub):**',
                f'- Relative path: `{saved_name}` (under `MEDIA_ROOT`, i.e. `.../media/{saved_name}` on disk)',
                '- GitHub cannot load images from `localhost` or private networks. Set `MEDIA_PUBLIC_BASE_URL` '
                'to your **public** API origin (e.g. `https://api.example.com`) so the next feedback can embed.',
            ])
        elif _embed_feedback_screenshots_enabled() and not saved_name:
            body_lines.extend([
                '',
                '---',
                '(Screenshot was not saved; check server logs and `MEDIA_ROOT` permissions, '
                'or set `FEEDBACK_EMBED_SCREENSHOTS=0` to skip.)',
            ])
    body = '\n'.join(body_lines)
    labels = ['feedback', feedback_type]
    try:
        resp = requests.post(
            f'https://api.github.com/repos/{repo}/issues',
            headers={
                'Authorization': f'token {token}',
                'Accept': 'application/vnd.github.v3+json',
            },
            json={'title': title, 'body': body, 'labels': labels},
            timeout=15,
        )
        if resp.status_code in (200, 201):
            data = resp.json()
            return data.get('html_url'), None
        logging.warning('Feedback GitHub issue failed: %s %s', resp.status_code, resp.text[:200])
        return None, resp.text
    except Exception as e:
        logging.warning('Feedback GitHub issue error: %s', e)
        return None, str(e)


def _build_feedback_workitem_body_html(
    feedback_type,
    content,
    source,
    page_url=None,
    submitter_label=None,
    screenshot_url=None,
    screenshot_storage_name=None,
):
    """HTML body for an Azure DevOps work item (System.Description / Repro Steps are HTML)."""
    import html
    ref_url = page_url or '(not provided)'
    ref_user = submitter_label or 'anonymous'
    parts = [
        '<p>',
        f'<b>Type:</b> {html.escape(str(feedback_type))}<br/>',
        f'<b>Source:</b> {html.escape(str(source))}<br/>',
        f'<b>Page URL:</b> {html.escape(str(ref_url))}<br/>',
        f'<b>Logged-in user:</b> {html.escape(str(ref_user))}',
        '</p>',
        '<p><b>Content</b></p>',
        f'<pre style="white-space:pre-wrap">{html.escape(content)}</pre>',
    ]
    if screenshot_url:
        safe = html.escape(screenshot_url, quote=True)
        parts.append('<p><b>Screenshot</b></p>')
        parts.append(
            f'<p><img src="{safe}" alt="feedback screenshot" '
            'style="max-width:100%;height:auto"/></p>'
        )
    elif screenshot_storage_name:
        safe_path = html.escape(screenshot_storage_name)
        parts.append('<p><b>Screenshot (storage path, not embedded):</b></p>')
        parts.append(
            f'<p><code>{safe_path}</code> (under <code>MEDIA_ROOT</code>). '
            'Set <code>MEDIA_PUBLIC_BASE_URL</code> to a public API origin so the next '
            'feedback can embed the image.</p>'
        )
    return ''.join(parts)


def _create_azure_devops_feedback_workitem(
    feedback_type,
    content,
    source,
    image_base64,
    page_url=None,
    submitter_label=None,
    workspace_id=None,
    request=None,
    saved_storage_name=None,
):
    """Create an Azure DevOps work item for feedback. Returns (item_url or None, error or None).

    Mirrors _create_github_feedback_issue's signature so the two backends are
    interchangeable. No-ops (returns (None, None)) when credentials are missing,
    matching the GitHub backend's behavior so the API never errors on the client.
    """
    import os
    import logging
    import requests
    from urllib.parse import quote

    org_url = (os.environ.get('AZURE_DEVOPS_ORG_URL') or '').strip().rstrip('/')
    # Accept either a full org URL or a bare org name.
    if org_url and not org_url.startswith(('http://', 'https://')):
        org_url = f'https://dev.azure.com/{org_url}'
    project = (os.environ.get('AZURE_DEVOPS_PROJECT') or '').strip()
    pat = (os.environ.get('AZURE_DEVOPS_PAT') or '').strip()
    if not org_url or not project or not pat:
        return None, None

    bug_type = (os.environ.get('AZURE_DEVOPS_BUG_TYPE') or 'Bug').strip() or 'Bug'
    feature_type = (os.environ.get('AZURE_DEVOPS_FEATURE_TYPE') or 'Issue').strip() or 'Issue'
    wit_type = bug_type if feedback_type == 'bug' else feature_type

    # Resolve a public screenshot URL with the same reachability guard as GitHub.
    screenshot_url = None
    saved_name = saved_storage_name
    if image_base64:
        if saved_name is None and _embed_feedback_screenshots_enabled() and workspace_id is not None:
            saved_name = _save_feedback_screenshot_to_media_storage(workspace_id, image_base64)
        if saved_name and _embed_feedback_screenshots_enabled():
            candidate = _public_url_for_stored_media(request, saved_name)
            if candidate and _media_url_is_public_fetchable(candidate):
                screenshot_url = candidate

    title = f'[Feedback][{feedback_type}] {content[:60]}' + ('...' if len(content) > 60 else '')
    body_html = _build_feedback_workitem_body_html(
        feedback_type,
        content,
        source,
        page_url=page_url,
        submitter_label=submitter_label,
        screenshot_url=screenshot_url,
        screenshot_storage_name=(saved_name if (saved_name and not screenshot_url) else None),
    )

    # Agile "Bug" surfaces rich text in Repro Steps; other types use Description.
    description_field = (
        'Microsoft.VSTS.TCM.ReproSteps'
        if wit_type.strip().lower() == 'bug'
        else 'System.Description'
    )
    patch = [
        {'op': 'add', 'path': '/fields/System.Title', 'value': title[:255]},
        {'op': 'add', 'path': f'/fields/{description_field}', 'value': body_html},
        {'op': 'add', 'path': '/fields/System.Tags', 'value': f'feedback; {feedback_type}'},
    ]
    area = (os.environ.get('AZURE_DEVOPS_AREA_PATH') or '').strip()
    if area:
        patch.append({'op': 'add', 'path': '/fields/System.AreaPath', 'value': area})
    iteration = (os.environ.get('AZURE_DEVOPS_ITERATION_PATH') or '').strip()
    if iteration:
        patch.append({'op': 'add', 'path': '/fields/System.IterationPath', 'value': iteration})

    # The work item type goes in the path as `$<Type>` (e.g. /workitems/$Bug).
    url = f'{org_url}/{quote(project)}/_apis/wit/workitems/${quote(wit_type)}?api-version=7.0'
    try:
        resp = requests.post(
            url,
            headers={
                'Content-Type': 'application/json-patch+json',
                'Accept': 'application/json',
            },
            auth=('', pat),  # Azure DevOps PAT: basic auth with empty username
            json=patch,
            timeout=15,
        )
        if resp.status_code in (200, 201):
            data = resp.json()
            html_link = ((data.get('_links') or {}).get('html') or {}).get('href')
            if html_link:
                return html_link, None
            wid = data.get('id')
            if wid:
                return f'{org_url}/{quote(project)}/_workitems/edit/{wid}', None
            return None, None
        logging.warning(
            'Feedback Azure DevOps work item failed: %s %s', resp.status_code, resp.text[:200]
        )
        return None, resp.text
    except Exception as e:
        logging.warning('Feedback Azure DevOps work item error: %s', e)
        return None, str(e)


def _create_feedback_tracker_item(*args, **kwargs):
    """Dispatch feedback to the configured issue tracker backend.

    Selected by env FEEDBACK_TRACKER (github|azure, default github). Both backends
    share the same signature and return (item_url or None, error or None).
    """
    import os
    tracker = (os.environ.get('FEEDBACK_TRACKER') or 'github').strip().lower()
    if tracker == 'azure':
        return _create_azure_devops_feedback_workitem(*args, **kwargs)
    return _create_github_feedback_issue(*args, **kwargs)


def _send_feedback_admin_email(
    workspace,
    feedback_type,
    content,
    source,
    image_base64,
    page_url=None,
    submitter_label=None,
    image_public_url=None,
    image_storage_name=None,
):
    """Send feedback notification to admin email. Uses workspace default EmailConfig or FEEDBACK_ADMIN_EMAIL."""
    import os
    import logging
    import html
    from bfg.common.models import EmailConfig
    from bfg.common.services import SettingsService
    from bfg.common.email_backends import get_backend
    settings_obj = SettingsService(workspace=workspace, user=None).get_or_create_settings(workspace)
    general = (settings_obj.custom_settings or {}).get('general') or {}
    admin_email = (
        (settings_obj.support_email or '').strip() or
        (settings_obj.contact_email or '').strip() or
        general.get('contact_email') or
        os.environ.get('FEEDBACK_ADMIN_EMAIL', '').strip()
    )
    if not admin_email or '@' not in admin_email:
        return
    config = EmailConfig.objects.filter(workspace=workspace, is_default=True).first()
    if not config:
        logging.warning('Feedback: no default EmailConfig for workspace %s', workspace.id)
        return
    subject = f'[Feedback][{feedback_type}] {content[:50]}' + ('...' if len(content) > 50 else '')
    ref_url = page_url or '(not provided)'
    ref_user = submitter_label or 'anonymous'
    body_plain = (
        f'Type: {feedback_type}\n'
        f'Source: {source}\n'
        f'Page URL: {ref_url}\n'
        f'User: {ref_user}\n\n'
        f'Content:\n\n{content}'
    )
    body_html = None
    if image_public_url or image_storage_name:
        body_plain += '\n\n---\nScreenshot:\n'
        if image_public_url:
            body_plain += f'Image URL: {image_public_url}\n'
        if image_storage_name:
            body_plain += f'Storage path (relative to MEDIA_ROOT): {image_storage_name}\n'
        safe_url = html.escape(image_public_url, quote=True) if image_public_url else ''
        safe_path = html.escape(image_storage_name or '', quote=True)
        parts = [
            '<p>',
            f'Type: {html.escape(str(feedback_type))}<br/>',
            f'Source: {html.escape(str(source))}<br/>',
            f'Page URL: {html.escape(str(ref_url))}<br/>',
            f'User: {html.escape(str(ref_user))}',
            '</p>',
            '<p><strong>Content</strong></p>',
            f'<pre style="white-space:pre-wrap">{html.escape(content)}</pre>',
        ]
        if image_public_url or image_storage_name:
            parts.append('<p><strong>Screenshot</strong></p>')
            if image_public_url:
                parts.append(f'<p>Image URL: <a href="{safe_url}">{safe_url}</a></p>')
            if image_storage_name:
                parts.append(f'<p>Storage path: <code>{safe_path}</code></p>')
            if image_public_url:
                parts.append(
                    f'<p><img src="{safe_url}" alt="Feedback screenshot" style="max-width:100%;height:auto" /></p>'
                )
        body_html = ''.join(parts)
    try:
        backend_class = get_backend(config.backend_type)
        backend = backend_class()
        backend.send(
            to_list=[admin_email],
            subject=subject,
            body_plain=body_plain,
            body_html=body_html,
            from_email=config.config.get('from_email'),
            config=config.config,
        )
    except Exception as e:
        logging.warning('Feedback admin email failed: %s', e)


class FeedbackThrottle(AnonRateThrottle):
    scope = 'feedback'
    THROTTLE_RATES = {'feedback': '10/hour'}

    def get_rate(self):
        return self.THROTTLE_RATES[self.scope]


class FeedbackView(APIView):
    """
    Public endpoint to submit feedback (bug/feature). POST only, AllowAny.
    Request body: type (bug|feature), content (required), source (admin|account|storefront),
    image_base64 (optional), page_url (optional, client page URL for context).
    With Authorization: Bearer, logged-in user is attached from the token (not from body).
    Screenshots are saved with Django default file storage to media/<workspace_id>/feedbacks/
    (same backend as product Media; S3 when STORAGES/default is configured).
    Creates an issue tracker item via the backend selected by FEEDBACK_TRACKER
    (github -> GitHub issue when GITHUB_TOKEN/GITHUB_REPO set; azure -> Azure DevOps
    work item when AZURE_DEVOPS_ORG_URL/PROJECT/PAT set). Missing credentials no-op.
    Sends email to admin if configured.
    """
    permission_classes = [AllowAny]
    throttle_classes = [FeedbackThrottle]

    def post(self, request):
        workspace = get_workspace(request)
        data = request.data or {}
        feedback_type = (data.get('type') or 'bug').strip().lower()
        if feedback_type not in ('bug', 'feature'):
            feedback_type = 'bug'
        content = (data.get('content') or '').strip()
        if not content:
            return Response(
                {'detail': 'content is required'},
                status=status.HTTP_400_BAD_REQUEST
            )
        if len(content) > 5000:
            return Response(
                {'detail': 'content must be 5000 characters or fewer'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        source = (data.get('source') or 'storefront').strip().lower()
        if source not in ('admin', 'account', 'storefront'):
            source = 'storefront'
        image_base64 = data.get('image_base64') or ''
        page_url = (data.get('page_url') or '').strip()
        if len(page_url) > 2048:
            page_url = page_url[:2048]
        submitter_label = _feedback_submitter_label(request)

        saved_storage_name = None
        image_public_url = None
        if image_base64:
            saved_storage_name = _save_feedback_screenshot_to_media_storage(workspace.id, image_base64)
            if saved_storage_name:
                image_public_url = _public_url_for_stored_media(request, saved_storage_name)

        issue_url = None
        _issue_url, _err = _create_feedback_tracker_item(
            feedback_type,
            content,
            source,
            image_base64,
            page_url=page_url or None,
            submitter_label=submitter_label,
            workspace_id=workspace.id,
            request=request,
            saved_storage_name=saved_storage_name,
        )
        if _issue_url:
            issue_url = _issue_url
        _send_feedback_admin_email(
            workspace,
            feedback_type,
            content,
            source,
            image_base64,
            page_url=page_url or None,
            submitter_label=submitter_label,
            image_public_url=image_public_url,
            image_storage_name=saved_storage_name,
        )

        payload = {'ok': True}
        if issue_url:
            payload['issue_url'] = issue_url
        return Response(payload, status=status.HTTP_201_CREATED)


class BookingPagination(PageNumberPagination):
    page_size = 10
    page_size_query_param = 'page_size'
    max_page_size = 100


class BookingTimeSlotViewSet(viewsets.ModelViewSet):
    """
    Booking time slot management.

    Staff can manage all time slots; public can view available slots via the `available` action.
    """

    serializer_class = BookingTimeSlotSerializer
    permission_classes = [IsAuthenticated, IsWorkspaceStaff]
    pagination_class = BookingPagination

    def get_queryset(self):
        workspace = get_workspace(self.request)
        qs = BookingTimeSlot.objects.filter(workspace=workspace).select_related('site')

        slot_type = self.request.query_params.get('type')
        if slot_type:
            qs = qs.filter(slot_type=slot_type)

        date = self.request.query_params.get('date')
        if date:
            qs = qs.filter(date=date)

        date_from = self.request.query_params.get('date_from')
        if date_from:
            qs = qs.filter(date__gte=date_from)
        date_to = self.request.query_params.get('date_to')
        if date_to:
            qs = qs.filter(date__lte=date_to)

        is_active = self.request.query_params.get('is_active')
        if is_active is not None:
            if str(is_active).lower() in ['true', '1', 'yes']:
                qs = qs.filter(is_active=True)
            elif str(is_active).lower() in ['false', '0', 'no']:
                qs = qs.filter(is_active=False)

        return qs.order_by('date', 'start_time')

    def perform_create(self, serializer):
        workspace = get_workspace(self.request)
        serializer.save(workspace=workspace)

    @action(detail=False, methods=['post'], url_path='bulk')
    def bulk_create(self, request):
        """Create up to 100 explicitly reviewed slots in one atomic request."""
        from django.db import transaction

        rows = request.data.get('slots') if isinstance(request.data, dict) else None
        if not isinstance(rows, list) or not rows or len(rows) > 100:
            raise ValidationError({'slots': 'Provide between 1 and 100 time slots.'})
        serializer = self.get_serializer(data=rows, many=True)
        serializer.is_valid(raise_exception=True)
        with transaction.atomic():
            serializer.save(workspace=get_workspace(request))
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    @action(detail=False, methods=['get'], permission_classes=[AllowAny])
    def available(self, request):
        """
        Public endpoint to fetch available booking time slots.

        Note: availability is computed as current_bookings < max_bookings and is_active=True.
        """
        workspace = get_workspace(request)
        qs = BookingTimeSlot.objects.filter(
            workspace=workspace,
            is_active=True,
        ).select_related('site')

        slot_type = request.query_params.get('type')
        if slot_type:
            qs = qs.filter(slot_type=slot_type)

        date = request.query_params.get('date')
        if date:
            qs = qs.filter(date=date)

        qs = qs.filter(current_bookings__lt=models.F('max_bookings')).order_by('date', 'start_time')
        serializer = BookingTimeSlotSerializer(qs, many=True)
        return Response(serializer.data)


class BookingViewSet(viewsets.ModelViewSet):
    """
    Booking management.

    - create: public (guest) or authenticated user
    - list/retrieve/update: staff only by default
    """

    serializer_class = BookingSerializer
    pagination_class = BookingPagination

    def get_permissions(self):
        if self.action in ('create', 'my'):
            if self.action == 'my':
                return [IsAuthenticated()]
            return [AllowAny()]
        return [IsAuthenticated(), IsWorkspaceStaff()]

    def get_queryset(self):
        workspace = get_workspace(self.request)
        qs = Booking.objects.filter(workspace=workspace).select_related('timeslot', 'customer')

        status_filter = self.request.query_params.get('status')
        if status_filter:
            qs = qs.filter(status=status_filter)

        slot_type = self.request.query_params.get('type')
        if slot_type:
            qs = qs.filter(timeslot__slot_type=slot_type)

        customer_id = self.request.query_params.get('customer')
        if customer_id:
            qs = qs.filter(customer_id=customer_id)

        date = self.request.query_params.get('date')
        if date:
            qs = qs.filter(timeslot__date=date)
        date_from = self.request.query_params.get('date_from')
        if date_from:
            qs = qs.filter(timeslot__date__gte=date_from)
        date_to = self.request.query_params.get('date_to')
        if date_to:
            qs = qs.filter(timeslot__date__lte=date_to)
        search = (self.request.query_params.get('search') or '').strip()
        if search:
            qs = qs.filter(
                Q(name__icontains=search) | Q(email__icontains=search) |
                Q(phone__icontains=search) | Q(customer__user__email__icontains=search)
            ).distinct()

        return qs.order_by('-created_at')

    def get_serializer_context(self):
        context = super().get_serializer_context()
        if self.action == 'create' and self.request.user.is_authenticated:
            from bfg.common.models import Customer
            workspace = get_workspace(self.request)
            customer = Customer.objects.filter(workspace=workspace, user=self.request.user).first()
            context['resolved_customer'] = customer
        return context

    @action(detail=False, methods=['get'], url_path='my')
    def my(self, request):
        """
        List bookings for the current user (customer) in this workspace.
        Requires authenticated user; filters by customer linked to request.user.
        """
        from bfg.common.models import Customer

        workspace = get_workspace(request)
        customer = Customer.objects.filter(workspace=workspace, user=request.user).first()
        if not customer:
            return Response([], status=status.HTTP_200_OK)

        qs = (
            Booking.objects.filter(workspace=workspace, customer=customer)
            .select_related('timeslot')
            .order_by('-created_at')
        )
        serializer = BookingSerializer(qs, many=True)
        return Response(serializer.data)

    def perform_create(self, serializer):
        """
        Create booking and increment timeslot current_bookings safely.
        """
        from django.db import transaction
        workspace = get_workspace(self.request)
        timeslot: BookingTimeSlot = serializer.validated_data['timeslot']

        # Attach customer if authenticated and a Customer exists in this workspace
        customer = None
        if self.request.user.is_authenticated:
            from bfg.common.models import Customer
            customer = Customer.objects.filter(workspace=workspace, user=self.request.user).first()

        with transaction.atomic():
            locked = BookingTimeSlot.objects.select_for_update().get(
                pk=timeslot.pk,
                workspace=workspace,
            )
            if not locked.is_active:
                raise ValidationError("Selected time slot is not active.")
            if locked.current_bookings >= locked.max_bookings:
                raise ValidationError("Selected time slot is fully booked.")

            booking = serializer.save(workspace=workspace, customer=customer or serializer.validated_data.get('customer'))
            locked.current_bookings = models.F('current_bookings') + 1
            locked.save(update_fields=['current_bookings'])

        serializer.instance = booking
        workspace = get_workspace(self.request)
        global_dispatcher.dispatch('booking.created', {
            'workspace': workspace,
            'user': self.request.user if self.request.user.is_authenticated else None,
            'data': {'booking': booking},
        })

    def perform_update(self, serializer):
        """Emit status_changed when status changes; handlers trigger notifications."""
        booking = serializer.instance
        old_status = booking.status
        super().perform_update(serializer)
        booking.refresh_from_db()
        new_status = booking.status
        if old_status == new_status:
            return
        workspace = get_workspace(self.request)
        global_dispatcher.dispatch('booking.status_changed', {
            'workspace': workspace,
            'user': self.request.user if self.request.user.is_authenticated else None,
            'data': {'booking': booking, 'old_status': old_status, 'new_status': new_status},
        })

    def _locked_booking(self):
        candidate = self.get_object()
        return Booking.objects.select_for_update().get(pk=candidate.pk, workspace=candidate.workspace)

    @action(detail=True, methods=['post'], url_path='reschedule')
    @transaction.atomic
    def reschedule(self, request, pk=None):
        booking = self._locked_booking()
        if booking.status in ('completed', 'cancelled'):
            raise ValidationError({'status': 'This booking is closed.'})
        try:
            target_id = int(request.data.get('timeslot'))
        except (TypeError, ValueError):
            raise ValidationError({'timeslot': 'Choose an available slot.'})
        if target_id == booking.timeslot_id:
            return Response(BookingSerializer(booking).data)
        slots = {slot.pk: slot for slot in BookingTimeSlot.objects.select_for_update().filter(
            workspace=booking.workspace, pk__in=(booking.timeslot_id, target_id),
        ).order_by('pk')}
        current, target = slots.get(booking.timeslot_id), slots.get(target_id)
        if not current or not target or target.slot_type != current.slot_type or not target.is_active or target.date < timezone.localdate():
            raise ValidationError({'timeslot': 'Choose an available slot for this booking.'})
        if target.current_bookings >= target.max_bookings:
            raise ValidationError({'timeslot': 'Selected time slot is fully booked.'})
        current.current_bookings = max(0, current.current_bookings - 1)
        target.current_bookings += 1
        current.save(update_fields=['current_bookings'])
        target.save(update_fields=['current_bookings'])
        booking.timeslot = target
        booking.metadata = {k:v for k,v in (booking.metadata or {}).items() if k != 'reschedule_proposal'}
        booking.save(update_fields=['timeslot', 'metadata', 'updated_at'])
        return Response(BookingSerializer(booking).data)

    @action(detail=True, methods=['post'], url_path='confirm')
    @transaction.atomic
    def confirm(self, request, pk=None):
        booking = self._locked_booking()
        if booking.status in ('completed', 'cancelled'):
            raise ValidationError({'status': 'This booking is closed.'})
        if booking.status == 'confirmed':
            return Response(BookingSerializer(booking).data)
        old_status = booking.status
        booking.status = 'confirmed'
        booking.save(update_fields=['status', 'updated_at'])
        workspace = get_workspace(request)
        global_dispatcher.dispatch('booking.status_changed', {
            'workspace': workspace,
            'user': request.user if request.user.is_authenticated else None,
            'data': {'booking': booking, 'old_status': old_status, 'new_status': 'confirmed'},
        })
        return Response(BookingSerializer(booking).data)

    @action(detail=True, methods=['post'], url_path='propose-reschedule')
    @transaction.atomic
    def propose_reschedule(self, request, pk=None):
        """Record a staff-proposed replacement slot without silently moving the booking."""
        booking = self._locked_booking()
        if booking.status in ('completed', 'cancelled'):
            raise ValidationError({'status': 'This booking is closed.'})
        timeslot_id = request.data.get('timeslot')
        if not timeslot_id:
            raise ValidationError({'timeslot': 'This field is required.'})
        proposed = BookingTimeSlot.objects.filter(
            pk=timeslot_id,
            workspace=get_workspace(request),
            is_active=True, slot_type=booking.timeslot.slot_type, date__gte=timezone.localdate(),
        ).first()
        if not proposed:
            raise ValidationError({'timeslot': 'Available time slot not found in this workspace.'})
        if proposed.current_bookings >= proposed.max_bookings:
            raise ValidationError({'timeslot': 'Selected time slot is fully booked.'})
        metadata = dict(booking.metadata or {})
        metadata['reschedule_proposal'] = {
            'timeslot': proposed.id,
            'date': proposed.date.isoformat(),
            'start_time': proposed.start_time.isoformat(),
            'end_time': proposed.end_time.isoformat(),
            'proposed_at': timezone.now().isoformat(),
            'proposed_by': getattr(request.user, 'id', None),
        }
        booking.metadata = metadata
        booking.save(update_fields=['metadata', 'updated_at'])
        return Response(BookingSerializer(booking).data)

    @action(detail=True, methods=['post'], url_path='cancel', permission_classes=[AllowAny])
    @transaction.atomic
    def cancel(self, request, pk=None):
        """
        Cancel a booking.

        Staff can cancel any booking. For public cancel, caller must provide email or phone that matches booking.
        """
        booking = self._locked_booking()

        if request.user.is_authenticated and IsWorkspaceStaff().has_permission(request, self):
            pass  # Staff can cancel any booking
        elif request.user.is_authenticated:
            from bfg.common.models import Customer
            workspace = get_workspace(request)
            customer = Customer.objects.filter(workspace=workspace, user=request.user).first()
            if customer and booking.customer_id == customer.id:
                pass  # Own booking (same as "my" list)
            else:
                return Response({'error': 'Invalid credentials for cancelling this booking.'}, status=status.HTTP_403_FORBIDDEN)
        else:
            email = (request.data.get('email') or '').strip().lower()
            phone = (request.data.get('phone') or '').strip()
            if email and booking.email and booking.email.strip().lower() == email:
                pass
            elif phone and booking.phone and booking.phone.strip() == phone:
                pass
            else:
                return Response({'error': 'Invalid credentials for cancelling this booking.'}, status=status.HTTP_403_FORBIDDEN)

        if booking.status in ['cancelled', 'completed']:
            return Response(BookingSerializer(booking).data)

        old_status = booking.status
        from django.db import transaction
        with transaction.atomic():
            # Decrement slot count if it was not already cancelled
            slot = BookingTimeSlot.objects.select_for_update().get(pk=booking.timeslot_id)
            if slot.current_bookings > 0:
                slot.current_bookings = models.F('current_bookings') - 1
                slot.save(update_fields=['current_bookings'])

            booking.status = 'cancelled'
            booking.save(update_fields=['status', 'updated_at'])

        workspace = get_workspace(request)
        global_dispatcher.dispatch('booking.status_changed', {
            'workspace': workspace,
            'user': request.user if request.user.is_authenticated else None,
            'data': {'booking': booking, 'old_status': old_status, 'new_status': 'cancelled'},
        })
        return Response(BookingSerializer(booking).data)


class BlockTypesView(APIView):
    """Get available block types for page builder"""
    permission_classes = [IsAuthenticated, IsWorkspaceStaff]
    
    def get(self, request):
        """Get list of available block types with schemas"""
        workspace = get_workspace(request)
        service = BlockService(workspace=workspace, user=request.user)
        return Response(service.get_available_block_types())


class BlockValidateView(APIView):
    """Validate block configuration"""
    permission_classes = [IsAuthenticated, IsWorkspaceStaff]
    
    def post(self, request):
        """Validate blocks configuration"""
        workspace = get_workspace(request)
        service = BlockService(workspace=workspace, user=request.user)
        
        blocks = request.data.get('blocks', [])
        validation = service.validate_blocks(blocks)
        return Response(validation)


# --- Newsletter ---


class NewsletterSubscriptionViewSet(viewsets.ModelViewSet):
    """Newsletter subscriptions. Public create; staff list/retrieve/update/destroy/unsubscribe."""
    def get_serializer_class(self):
        if self.action == 'create':
            return NewsletterSubscriptionCreateSerializer
        if self.action in ('retrieve', 'unsubscribe'):
            return NewsletterSubscriptionDetailSerializer
        if self.action in ('update', 'partial_update'):
            return NewsletterSubscriptionUpdateSerializer
        return NewsletterSubscriptionListSerializer

    def get_permissions(self):
        if self.action == 'create':
            return [AllowAny()]
        return [IsAuthenticated(), IsWorkspaceStaff()]

    def get_queryset(self):
        workspace = get_workspace(self.request)
        qs = NewsletterSubscription.objects.filter(workspace=workspace).order_by('-created_at')
        status_filter = self.request.query_params.get('status')
        if status_filter:
            qs = qs.filter(status=status_filter)
        return qs

    def perform_create(self, serializer):
        workspace = get_workspace(self.request)
        ip_address = self.request.META.get('HTTP_X_FORWARDED_FOR', '').split(',')[0].strip() or self.request.META.get('REMOTE_ADDR')
        user_agent = self.request.META.get('HTTP_USER_AGENT', '')
        site = None
        host = self.request.META.get('HTTP_HOST', '')
        if host:
            site = Site.objects.filter(domain=host, workspace=workspace).first()
        service = NewsletterService(workspace=workspace, user=None)
        sub = service.subscribe(
            email=serializer.validated_data['email'],
            site=site,
            source_url=serializer.validated_data.get('source_url', ''),
            ip_address=ip_address,
            user_agent=user_agent or '',
        )
        serializer.instance = sub

    @action(detail=True, methods=['post'])
    def unsubscribe(self, request, pk=None):
        """Mark subscription as unsubscribed."""
        workspace = get_workspace(request)
        service = NewsletterService(workspace=workspace, user=request.user)
        sub = self.get_object()
        updated = service.unsubscribe(subscription_id=sub.id)
        return Response(NewsletterSubscriptionDetailSerializer(updated).data if updated else {})


class NewsletterUnsubscribeByTokenView(APIView):
    """Public unsubscribe by token (e.g. link in email). Token is unique, so workspace is resolved from subscription."""
    permission_classes = [AllowAny]

    def _unsubscribe(self, token):
        if not token:
            return None, Response({'detail': 'Missing token.'}, status=status.HTTP_400_BAD_REQUEST)
        sub = NewsletterSubscription.objects.filter(unsubscribe_token=token).first()
        if not sub:
            return None, Response({'detail': 'Subscription not found or already unsubscribed.'}, status=status.HTTP_404_NOT_FOUND)
        service = NewsletterService(workspace=sub.workspace, user=None)
        service.unsubscribe(token=token)
        sub.refresh_from_db()
        return sub, Response({'detail': 'Unsubscribed.', 'email': sub.email})

    def get(self, request):
        token = request.query_params.get('token')
        sub, resp = self._unsubscribe(token)
        return resp

    def post(self, request):
        token = request.data.get('token') or request.query_params.get('token')
        sub, resp = self._unsubscribe(token)
        return resp


class NewsletterTemplateViewSet(viewsets.ModelViewSet):
    """Newsletter templates CRUD (staff only)."""
    serializer_class = NewsletterTemplateSerializer
    permission_classes = [IsAuthenticated, IsWorkspaceStaff]

    def get_queryset(self):
        workspace = get_workspace(self.request)
        return NewsletterTemplate.objects.filter(workspace=workspace).order_by('name')

    def perform_create(self, serializer):
        workspace = get_workspace(self.request)
        serializer.save(workspace=workspace)


class NewsletterSendViewSet(viewsets.ModelViewSet):
    """Newsletter send jobs. CRUD + schedule + send_now."""
    serializer_class = NewsletterSendSerializer
    permission_classes = [IsAuthenticated, IsWorkspaceStaff]

    def get_queryset(self):
        workspace = get_workspace(self.request)
        qs = NewsletterSend.objects.filter(workspace=workspace).select_related('template', 'created_by').order_by('-created_at')
        status_filter = self.request.query_params.get('status')
        if status_filter:
            qs = qs.filter(status=status_filter)
        return qs

    def perform_create(self, serializer):
        workspace = get_workspace(self.request)
        template = serializer.validated_data.get('template')
        subject = serializer.validated_data.get('subject', '')
        content = serializer.validated_data.get('content', '')
        if template and (not subject or not content):
            subject = subject or template.subject_template
            content = content or template.body_html
        serializer.save(
            workspace=workspace,
            created_by=self.request.user,
            template=template,
            subject=subject,
            content=content,
        )

    @action(detail=True, methods=['post'], url_path='schedule')
    def schedule(self, request, pk=None):
        """Set scheduled_at and status=scheduled."""
        from django.utils.dateparse import parse_datetime
        send = self.get_object()
        scheduled_at = request.data.get('scheduled_at')
        if not scheduled_at:
            return Response({'detail': 'scheduled_at required.'}, status=status.HTTP_400_BAD_REQUEST)
        dt = parse_datetime(scheduled_at) if isinstance(scheduled_at, str) else scheduled_at
        if not dt:
            return Response({'detail': 'Invalid scheduled_at.'}, status=status.HTTP_400_BAD_REQUEST)
        workspace = get_workspace(request)
        service = NewsletterService(workspace=workspace, user=request.user)
        service.schedule_send(send, dt)
        return Response(NewsletterSendSerializer(send).data)

    @action(detail=True, methods=['post'], url_path='send-now')
    def send_now(self, request, pk=None):
        """Trigger immediate send (sync or async)."""
        send = self.get_object()
        if send.status not in ('draft', 'scheduled'):
            return Response({'detail': 'Send already completed or cancelled.'}, status=status.HTTP_400_BAD_REQUEST)
        workspace = get_workspace(request)
        service = NewsletterService(workspace=workspace, user=request.user)
        service.execute_send(send)
        return Response(NewsletterSendSerializer(send).data)


class NewsletterSendLogViewSet(viewsets.ReadOnlyModelViewSet):
    """Newsletter send logs (read-only, filter by newsletter_send or subscription)."""
    serializer_class = NewsletterSendLogSerializer
    permission_classes = [IsAuthenticated, IsWorkspaceStaff]

    def get_queryset(self):
        workspace = get_workspace(self.request)
        qs = NewsletterSendLog.objects.filter(workspace=workspace).select_related('newsletter_send', 'subscription').order_by('-sent_at')
        send_id = self.request.query_params.get('newsletter_send_id')
        if send_id:
            qs = qs.filter(newsletter_send_id=send_id)
        sub_id = self.request.query_params.get('subscription_id')
        if sub_id:
            qs = qs.filter(subscription_id=sub_id)
        return qs
