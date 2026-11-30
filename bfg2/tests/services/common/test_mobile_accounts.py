"""Merchant phone screens expose the current tenant’s staff and the caller’s own profile."""
import pytest
from allauth.account.models import EmailAddress
from rest_framework.test import APIRequestFactory, force_authenticate

from bfg.common.models import StaffMember, StaffRole, User, Workspace
from bfg.common.views import MeViewSet, WorkspaceViewSet

pytestmark = pytest.mark.django_db


def request(view, method, user, workspace, data=None, **kwargs):
    req = getattr(APIRequestFactory(), method)('/', data or {}, format='json')
    req.workspace = workspace
    force_authenticate(req, user=user)
    from bfg.common.middleware import set_current_workspace
    set_current_workspace(workspace)
    try:
        return view(req, **kwargs)
    finally:
        set_current_workspace(None)


def test_staff_directory_only_returns_active_colleagues_in_selected_workspace():
    shop = Workspace.objects.create(name='Shop', slug='shop')
    other = Workspace.objects.create(name='Other', slug='other')
    user = User.objects.create_user(username='caller', email='staff@example.test')
    inactive = User.objects.create_user(username='former')
    colleague = User.objects.create_user(username='colleague', phone='+649000000')
    outsider = User.objects.create_user(username='outside')
    for workspace, members in [(shop, [(user, True), (colleague, True), (inactive, False)]),
                               (other, [(user, True), (outsider, True)])]:
        role = StaffRole.objects.create(workspace=workspace, name='Operator', code='operator')
        for person, active in members:
            StaffMember.all_objects.create(workspace=workspace, role=role, user=person, is_active=active)
    view = WorkspaceViewSet.as_view({'get': 'staff_directory'})
    result = request(view, 'get', user, shop, pk=shop.pk)
    assert result.status_code == 200
    assert {x['name'] for x in result.data['results']} == {'caller', 'colleague'}
    assert all(set(x) == {'id', 'name', 'role', 'email', 'phone'} for x in result.data['results'])
    assert request(view, 'get', user, shop, pk=other.pk).status_code == 404


def test_email_change_requires_reauthentication_and_verified_ownership(monkeypatch):
    user = User.objects.create_user(username='merchant', password='correct', email='old@example.test')
    User.objects.create_user(username='colleague', email='taken@example.test')
    view = MeViewSet.as_view({'post': 'change_email'})
    def submit(email, password='correct'):
        return request(view, 'post', user, None, {'email': email, 'password': password})

    sent = []
    monkeypatch.setattr(EmailAddress, 'send_confirmation', lambda self, *a, **kw: sent.append(self.email))
    assert submit('new@example.test', 'wrong').status_code == 400
    assert submit('taken@example.test').status_code == 400
    assert submit('new@example.test').data['status'] == 'verification_sent'
    user.refresh_from_db()
    assert user.email == 'old@example.test' and sent == ['new@example.test']
    address = EmailAddress.objects.get(user=user, email='new@example.test')
    address.verified = True
    address.save()
    assert submit(address.email).data['status'] == 'updated'
    user.refresh_from_db()
    assert user.email == address.email and user.username == 'merchant'

def test_customer_detail_returns_only_assigned_groups_in_the_customer_workspace():
    from bfg.common.models import Customer, CustomerTag
    from bfg.common.serializers import CustomerDetailSerializer

    store = Workspace.objects.create(name='First store', slug='first-store')
    other = Workspace.objects.create(name='Second store', slug='second-store')
    user = User.objects.create_user(username='customer')
    customer = Customer.all_objects.create(workspace=store, user=user, customer_number='C1')
    same_user_elsewhere = Customer.all_objects.create(workspace=other, user=user, customer_number='C2')
    premium = CustomerTag.objects.create(workspace=store, name='Premium')
    trade = CustomerTag.objects.create(workspace=store, name='Trade customer')
    CustomerTag.objects.create(workspace=store, name='Unassigned')
    private = CustomerTag.objects.create(workspace=other, name='Other store group')
    private.customers.add(same_user_elsewhere, customer)

    assert CustomerDetailSerializer(customer).data['customer_groups'] == []
    customer.tags.add(trade, premium)
    data = CustomerDetailSerializer(customer).data
    assert data['customer_groups'] == [
        {'id': premium.pk, 'name': 'Premium'}, {'id': trade.pk, 'name': 'Trade customer'},
    ]
    assert 'tier' not in data
    assert 'experience_points' in data
