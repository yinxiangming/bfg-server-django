"""Small permission decisions shared by fulfillment execution endpoints."""


def can_update_consignments(request) -> bool:
    user = getattr(request, 'user', None)
    workspace = getattr(request, 'workspace', None)
    if not user or not user.is_authenticated or not workspace:
        return False
    if user.is_superuser:
        return True

    from bfg.common.models import StaffMember

    staff = StaffMember.all_objects.select_related('role').filter(
        workspace=workspace,
        user=user,
        is_active=True,
    ).first()
    if not staff:
        return False
    if staff.role.code == 'admin':
        return True
    permissions = staff.role.permissions or {}
    actions = permissions.get('delivery.consignment', permissions.get('*', []))
    if actions is True or actions == '*':
        return True
    if isinstance(actions, dict):
        return bool(actions.get('update'))
    return 'update' in actions if isinstance(actions, (list, tuple, set)) else False
