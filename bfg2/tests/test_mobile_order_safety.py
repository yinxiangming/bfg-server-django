"""Safety contracts used by the merchant mobile order workflow."""

from decimal import Decimal
import hashlib
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import IntegrityError
from rest_framework.test import APIClient

from bfg.common.models import Address, Customer, Media, StaffMember, StaffRole, User, Workspace
from bfg.delivery.models import (
    Carrier,
    Consignment,
    FreightService,
    FreightState,
    FreightStatus,
    Package,
    ShipmentBookingRequest,
    TrackingEvent,
    Warehouse,
)
from bfg.finance.models import Currency, Payment, PaymentGateway, Refund, RefundHandling, Transaction
from bfg.finance.services import PaymentService
from bfg.finance.serializers import PaymentSerializer, RefundSerializer
from bfg.shop.models import (
    Order, OrderCancellation, OrderItem, OrderItemStockReservation, Product, ProductVariant,
    Store, VariantInventory,
)
from bfg.support.models import SupportTicket


def make_workspace(slug):
    return Workspace.objects.create(name=slug, slug=slug, is_active=True)


def make_customer(workspace, username):
    user = User.objects.create_user(username=username, password='x')
    return Customer.objects.create(workspace=workspace, user=user, is_active=True)


def make_order(workspace, customer, number):
    store = Store.objects.create(
        workspace=workspace,
        name=f'{number} store',
        code=f'{number.lower()}-store',
        is_active=True,
    )
    return Order.objects.create(
        workspace=workspace,
        customer=customer,
        store=store,
        order_number=number,
        subtotal=Decimal('68.00'),
        total=Decimal('68.00'),
        payment_status='paid',
    )


def response_rows(response):
    return response.data.get('results', response.data) if isinstance(response.data, dict) else response.data


@pytest.mark.django_db
def test_refund_route_filters_the_immutable_ledger_to_the_selected_workspace_and_order():
    workspace_a = make_workspace('mobile-refund-a')
    workspace_b = make_workspace('mobile-refund-b')
    customer_a = make_customer(workspace_a, 'mobile-refund-a')
    customer_b = make_customer(workspace_b, 'mobile-refund-b')
    order_a = make_order(workspace_a, customer_a, 'MOBILE-REFUND-A')
    order_b = make_order(workspace_b, customer_b, 'MOBILE-REFUND-B')
    currency = Currency.objects.create(code='MRA', name='Mobile refund currency', symbol='$')
    payment_a = Payment.all_objects.create(
        workspace=workspace_a,
        customer=customer_a,
        order=order_a,
        currency=currency,
        payment_number='PAY-MOBILE-A',
        amount=Decimal('68.00'),
        status='completed',
    )
    payment_b = Payment.all_objects.create(
        workspace=workspace_b,
        customer=customer_b,
        order=order_b,
        currency=currency,
        payment_number='PAY-MOBILE-B',
        amount=Decimal('68.00'),
        status='completed',
    )
    Refund.objects.create(
        payment=payment_a,
        amount=Decimal('10.00'),
        reason='A',
        idempotency_key='mobile-a',
    )
    Refund.objects.create(
        payment=payment_b,
        amount=Decimal('11.00'),
        reason='B',
        idempotency_key='mobile-b',
    )
    admin = User.objects.create_superuser(username='mobile-refund-admin', password='x')
    client = APIClient()
    client.force_authenticate(user=admin)
    client.credentials(HTTP_X_WORKSPACE_ID=str(workspace_a.id))

    response = client.get(f'/api/v1/finance/refunds/?order={order_a.id}')

    assert response.status_code == 200, response.data
    rows = response_rows(response)
    assert [row['payment'] for row in rows] == [payment_a.id]
    assert rows[0]['idempotency_key'] == 'mobile-a'
    assert rows[0]['processing_method'] == 'original_gateway'
    assert rows[0]['forwarded_to'] is None
    assert not RefundHandling.objects.filter(refund__payment=payment_a).exists()

    by_key = client.get('/api/v1/finance/refunds/?idempotency_key=mobile-a')
    assert [row['id'] for row in response_rows(by_key)] == [rows[0]['id']]


@pytest.mark.django_db
def test_staff_order_customer_filter_is_exact_and_remains_workspace_scoped():
    workspace_a = make_workspace('mobile-customer-filter-a')
    workspace_b = make_workspace('mobile-customer-filter-b')
    customer_a1 = make_customer(workspace_a, 'mobile-customer-filter-a1')
    customer_a2 = make_customer(workspace_a, 'mobile-customer-filter-a2')
    customer_b = make_customer(workspace_b, 'mobile-customer-filter-b')
    wanted = make_order(workspace_a, customer_a1, 'MOBILE-CUSTOMER-WANTED')
    make_order(workspace_a, customer_a2, 'MOBILE-CUSTOMER-OTHER')
    make_order(workspace_b, customer_b, 'MOBILE-CUSTOMER-FOREIGN')
    admin = User.objects.create_superuser(username='mobile-customer-filter-admin', password='x')
    client = APIClient()
    client.force_authenticate(user=admin)
    client.credentials(HTTP_X_WORKSPACE_ID=str(workspace_a.id))

    response = client.get(f'/api/v1/shop/orders/?customer={customer_a1.id}')

    assert response.status_code == 200, response.data
    rows = response_rows(response)
    assert [row['id'] for row in rows] == [wanted.id]

    malformed = client.get('/api/v1/shop/orders/?customer=not-an-id')
    malformed_rows = response_rows(malformed)
    assert malformed.status_code == 200
    assert {row['customer'] for row in malformed_rows} == {customer_a1.id, customer_a2.id}


@pytest.mark.django_db
def test_refund_serializer_rejects_a_payment_from_another_workspace():
    workspace_a = make_workspace('mobile-refund-serializer-a')
    workspace_b = make_workspace('mobile-refund-serializer-b')
    customer_b = make_customer(workspace_b, 'mobile-refund-serializer-b')
    currency = Currency.objects.create(code='MRS', name='Mobile serializer currency', symbol='$')
    payment_b = Payment.all_objects.create(
        workspace=workspace_b,
        customer=customer_b,
        currency=currency,
        payment_number='PAY-MOBILE-FOREIGN',
        amount=Decimal('68.00'),
        status='completed',
    )
    serializer = RefundSerializer(
        data={'payment': payment_b.id, 'amount': '10.00', 'reason': 'No'},
        context={'request': SimpleNamespace(workspace=workspace_a)},
    )

    assert serializer.is_valid() is False
    assert 'payment' in serializer.errors


@pytest.mark.django_db
def test_ship_order_replays_the_existing_consignment_instead_of_booking_twice():
    workspace = make_workspace('mobile-shipment')
    customer = make_customer(workspace, 'mobile-shipment-customer')
    order = make_order(workspace, customer, 'MOBILE-SHIP-1')
    address = Address.objects.create(
        workspace=workspace,
        full_name='Lin Yue',
        address_line1='24 Example Road',
        city='Auckland',
        postal_code='1024',
        country='NZ',
    )
    order.shipping_address = address
    order.save(update_fields=['shipping_address'])
    Warehouse.objects.create(
        workspace=workspace,
        name='Main warehouse',
        address_line1='1 Warehouse Road',
        city='Auckland',
        postal_code='1010',
        country='NZ',
        is_default=True,
        is_active=True,
    )
    carrier = Carrier.objects.create(
        workspace=workspace,
        name='NZ Post',
        code='mobile-nz-post',
        is_active=True,
    )
    service = FreightService.objects.create(
        workspace=workspace,
        carrier=carrier,
        name='CourierPost Urban',
        code='URBAN',
        base_price=Decimal('5.00'),
        price_per_kg=Decimal('0.00'),
        is_active=True,
    )
    package_status = FreightStatus.objects.create(
        workspace=workspace,
        code='mobile-package-pending',
        name='Pending',
        type='package',
        state=FreightState.PENDING.value,
    )
    consignment_status = FreightStatus.objects.create(
        workspace=workspace,
        code='mobile-consignment-pending',
        name='Pending',
        type='consignment',
        state=FreightState.PENDING.value,
    )
    selected_package = Package.objects.create(
        order=order,
        package_number='MOBILE-PACKAGE-1',
        weight=Decimal('1.00'),
        pieces=1,
        state=FreightState.PENDING.value,
        status=package_status,
    )
    unselected_package = Package.objects.create(
        order=order,
        package_number='MOBILE-PACKAGE-2',
        weight=Decimal('2.00'),
        pieces=1,
        state=FreightState.PENDING.value,
        status=package_status,
    )
    admin = User.objects.create_superuser(username='mobile-shipment-admin', password='x')
    client = APIClient()
    client.force_authenticate(user=admin)
    client.credentials(HTTP_X_WORKSPACE_ID=str(workspace.id))
    url = f'/api/v1/delivery/carriers/{carrier.id}/ship_order/'
    payload = {
        'order_id': order.id,
        'service_code': service.code,
        'package_ids': [selected_package.id],
        'shipping_address_id': address.id,
    }
    headers = {
        'HTTP_IDEMPOTENCY_KEY': 'mobile-ship-one',
        'HTTP_X_MOBILE_SINGLE_SHIPMENT': '1',
    }

    queue_before = client.get('/api/v1/shop/orders/?fulfillment_queue=true')
    queue_before_rows = response_rows(queue_before)
    assert [row['id'] for row in queue_before_rows] == [order.id]

    for exception in (IntegrityError('internal reservation details'), RuntimeError('internal reservation details')):
        with patch('bfg.delivery.services.DeliveryService.create_consignment', side_effect=exception):
            failed = client.post(url, payload, format='json', **headers)
        assert failed.status_code == 400
        assert 'internal reservation details' not in str(failed.data)
        assert not Consignment.objects.filter(workspace=workspace, orders=order).exists()

    def carrier_accepts_after_local_attempt(consignment, service_code):
        assert Consignment.objects.filter(pk=consignment.pk, orders=order).exists()
        assert Package.objects.filter(pk=selected_package.pk, consignment=consignment).exists()
        assert Package.objects.filter(pk=unselected_package.pk, consignment__isnull=True).exists()
        return {
            'success': True,
            'tracking_number': 'NZ-MOBILE-10482',
            'label_url': 'https://carrier.test/label.pdf',
        }

    with patch(
        'bfg.delivery.services.DeliveryService.ship_consignment',
        side_effect=carrier_accepts_after_local_attempt,
    ) as ship:
        first = client.post(url, payload, format='json', **headers)
        second = client.post(url, payload, format='json', **headers)
        other_device = client.post(
            url,
            payload,
            format='json',
            HTTP_IDEMPOTENCY_KEY='mobile-ship-other-device',
            HTTP_X_MOBILE_SINGLE_SHIPMENT='1',
        )

    assert first.status_code == 200, first.data
    assert second.status_code == 200, second.data
    assert first.data['idempotent_replay'] is False
    assert second.data['idempotent_replay'] is True
    assert other_device.status_code == 200
    assert other_device.data['idempotent_replay'] is True
    assert second.data['consignment_number'] == first.data['consignment_number']
    assert Consignment.objects.filter(workspace=workspace, orders=order).count() == 1
    ship.assert_called_once()

    queue_after = client.get('/api/v1/shop/orders/?fulfillment_queue=true')
    queue_after_rows = response_rows(queue_after)
    assert [row['id'] for row in queue_after_rows] == [order.id]

    with patch(
        'bfg.delivery.services.DeliveryService.ship_consignment',
        return_value={
            'success': True,
            'tracking_number': 'NZ-MOBILE-10482-SECOND',
            'label_url': 'https://carrier.test/label-second.pdf',
        },
    ) as split_ship:
        remaining = client.post(
            url,
            {**payload, 'package_ids': [unselected_package.id]},
            format='json',
            HTTP_IDEMPOTENCY_KEY='mobile-ship-remaining-package',
            HTTP_X_MOBILE_SINGLE_SHIPMENT='1',
        )

    assert remaining.status_code == 200, remaining.data
    assert split_ship.call_count == 1
    assert Consignment.objects.filter(workspace=workspace, orders=order).count() == 2
    unselected_package.refresh_from_db()
    assert unselected_package.consignment_id is not None
    final_queue = client.get('/api/v1/shop/orders/?fulfillment_queue=true')
    assert response_rows(final_queue) == []

    uncertain_order = make_order(workspace, customer, 'MOBILE-SHIP-UNCERTAIN')
    uncertain_order.shipping_address = address
    uncertain_order.save(update_fields=['shipping_address'])
    uncertain_package = Package.objects.create(
        order=uncertain_order,
        package_number='MOBILE-PACKAGE-UNCERTAIN',
        weight=Decimal('1.00'),
        pieces=1,
        state=FreightState.PENDING.value,
        status=package_status,
    )
    uncertain_payload = {'order_id': uncertain_order.id, 'service_code': service.code}
    uncertain_headers = {
        'HTTP_IDEMPOTENCY_KEY': 'mobile-ship-uncertain',
        'HTTP_X_MOBILE_SINGLE_SHIPMENT': '1',
    }

    with patch(
        'bfg.delivery.services.DeliveryService.ship_consignment',
        return_value={'success': False, 'error': 'carrier request timed out'},
    ) as uncertain_ship:
        uncertain_first = client.post(url, uncertain_payload, format='json', **uncertain_headers)
        uncertain_replay = client.post(url, uncertain_payload, format='json', **uncertain_headers)

    uncertain_consignment = Consignment.objects.get(workspace=workspace, orders=uncertain_order)
    uncertain_package.refresh_from_db()
    assert uncertain_first.status_code == 202, uncertain_first.data
    assert uncertain_first.data['pending'] is True
    assert uncertain_replay.status_code == 200, uncertain_replay.data
    assert uncertain_replay.data['idempotent_replay'] is True
    assert uncertain_replay.data['pending'] is True
    assert uncertain_replay.data['consignment_number'] == uncertain_consignment.consignment_number
    assert uncertain_package.consignment_id == uncertain_consignment.id
    uncertain_ship.assert_called_once()

    plain_order = make_order(workspace, customer, 'MOBILE-SHIP-PLAIN')
    plain_order.shipping_address = address
    plain_order.save(update_fields=['shipping_address'])
    Package.objects.create(
        order=plain_order,
        package_number='MOBILE-PACKAGE-PLAIN',
        weight=Decimal('1.00'),
        pieces=1,
        state=FreightState.PENDING.value,
        status=package_status,
    )
    with patch(
        'bfg.delivery.services.DeliveryService.ship_consignment',
        return_value={'success': True, 'tracking_number': 'NZ-PLAIN-1'},
    ):
        plain = client.post(
            url,
            {'order_id': plain_order.id, 'service_code': service.code},
            format='json',
        )
    plain_consignment = Consignment.objects.get(workspace=workspace, orders=plain_order)
    assert plain.status_code == 200, plain.data
    assert not ShipmentBookingRequest.all_objects.filter(
        consignment=plain_consignment,
    ).exists()

    # Simulate two workers both missing the first lookup, then the current
    # worker losing the database workspace/key unique race. It must replay the
    # committed winner rather than turn the duplicate-key exception into 400.
    race_order = make_order(workspace, customer, 'MOBILE-SHIP-RACE')
    race_order.shipping_address = address
    race_order.save(update_fields=['shipping_address'])
    race_package = Package.objects.create(
        order=race_order,
        package_number='MOBILE-PACKAGE-RACE',
        weight=Decimal('1.00'),
        pieces=1,
        state=FreightState.PENDING.value,
        status=package_status,
    )
    race_key = 'mobile-ship-race'
    race_fingerprint = hashlib.sha256(
        f'{race_order.pk}:{carrier.pk}:{service.code}:{[race_package.id]}:{address.id}'.encode('utf-8')
    ).hexdigest()
    winner = Consignment.objects.create(
        workspace=workspace,
        consignment_number='CON-MOBILE-RACE-WINNER',
        service=service,
        sender_address=address,
        recipient_address=address,
        state=FreightState.PENDING.value,
        status=consignment_status,
    )
    winner.orders.add(race_order)
    ShipmentBookingRequest.all_objects.create(
        workspace=workspace,
        consignment=winner,
        idempotency_key=race_key,
        idempotency_fingerprint=race_fingerprint,
    )
    real_filter = ShipmentBookingRequest.objects.filter
    key_lookups = 0

    def hide_winner_from_first_lookup(*args, **kwargs):
        nonlocal key_lookups
        if kwargs.get('idempotency_key') == race_key:
            key_lookups += 1
            if key_lookups == 1:
                return ShipmentBookingRequest.objects.none()
        return real_filter(*args, **kwargs)

    with patch.object(ShipmentBookingRequest.objects, 'filter', side_effect=hide_winner_from_first_lookup), patch(
        'bfg.delivery.services.DeliveryService.create_consignment',
        side_effect=IntegrityError('duplicate workspace/idempotency key'),
    ):
        raced = client.post(
            url,
            {
                'order_id': race_order.id,
                'service_code': service.code,
                'package_ids': [race_package.id],
                'shipping_address_id': address.id,
            },
            format='json',
            HTTP_IDEMPOTENCY_KEY=race_key,
        )

    assert raced.status_code == 200, raced.data
    assert raced.data['idempotent_replay'] is True
    assert raced.data['consignment_id'] == winner.id

    staff_user = User.objects.create_user(username='mobile-shipment-staff', password='x')
    role = StaffRole.objects.create(
        workspace=workspace,
        name='Fulfillment staff',
        code='fulfillment',
        permissions={'delivery.consignment': ['create']},
    )
    StaffMember.all_objects.create(
        workspace=workspace,
        user=staff_user,
        role=role,
        is_active=True,
    )
    client.force_authenticate(user=staff_user)

    forbidden = client.post(
        url,
        payload,
        format='json',
        HTTP_IDEMPOTENCY_KEY='mobile-ship-two',
    )

    forbidden_handoff = client.post(
        f"/api/v1/delivery/consignments/{first.data['consignment_number']}/handoff/",
        {},
        format='json',
    )

    assert forbidden.status_code == 403
    assert forbidden_handoff.status_code == 403


@pytest.mark.django_db
def test_cancelled_labelled_order_blocks_stale_handoff_until_warehouse_confirms_stop():
    workspace = make_workspace('mobile-stop-race')
    customer = make_customer(workspace, 'mobile-stop-race-customer')
    order = make_order(workspace, customer, 'MOBILE-STOP-RACE')
    address = Address.objects.create(
        workspace=workspace,
        full_name='Lin Yue',
        address_line1='24 Example Road',
        city='Auckland',
        postal_code='1024',
        country='NZ',
    )
    order.shipping_address = address
    order.save(update_fields=['shipping_address'])
    carrier = Carrier.objects.create(
        workspace=workspace,
        name='NZ Post',
        code='mobile-stop-carrier',
        is_active=True,
    )
    service = FreightService.objects.create(
        workspace=workspace,
        carrier=carrier,
        name='Urban',
        code='STOP-URBAN',
        base_price=Decimal('5.00'),
        price_per_kg=Decimal('0.00'),
        is_active=True,
    )
    package_status = FreightStatus.objects.create(
        workspace=workspace,
        code='mobile-stop-package',
        name='Pending package',
        type='package',
        state=FreightState.PENDING.value,
    )
    consignment_status = FreightStatus.objects.create(
        workspace=workspace,
        code='mobile-stop-consignment',
        name='Pending consignment',
        type='consignment',
        state=FreightState.PENDING.value,
    )
    consignment = Consignment.objects.create(
        workspace=workspace,
        consignment_number='CON-MOBILE-STOP',
        tracking_number='TRACK-MOBILE-STOP',
        service=service,
        sender_address=address,
        recipient_address=address,
        state=FreightState.PENDING.value,
        status=consignment_status,
    )
    consignment.orders.add(order)
    package = Package.objects.create(
        order=order,
        consignment=consignment,
        package_number='PKG-MOBILE-STOP',
        weight=Decimal('1.00'),
        pieces=1,
        state=FreightState.PENDING.value,
        status=package_status,
    )
    admin = User.objects.create_superuser(username='mobile-stop-admin', password='x')
    client = APIClient()
    client.force_authenticate(user=admin)
    client.credentials(HTTP_X_WORKSPACE_ID=str(workspace.id))

    cancelled = client.post(
        f'/api/v1/shop/orders/{order.id}/cancel/',
        {'reason': 'Customer requested cancellation'},
        format='json',
    )
    stale_handoff = client.post(
        f'/api/v1/delivery/consignments/{consignment.consignment_number}/handoff/',
        {},
        format='json',
    )
    stale_label = client.post(
        f'/api/v1/delivery/consignments/{consignment.consignment_number}/generate_label/',
        {'include_document': True},
        format='json',
    )
    stale_package = client.post(
        '/api/v1/shop/order-packages/',
        {'order': order.id, 'weight': '1.00', 'length': '10', 'width': '10', 'height': '10'},
        format='json',
    )
    stopped = client.post(
        f'/api/v1/shop/orders/{order.id}/confirm-warehouse-stop/',
        {},
        format='json',
    )

    order.refresh_from_db()
    package.refresh_from_db()
    consignment.refresh_from_db()
    assert cancelled.status_code == 200, cancelled.data
    assert stale_handoff.status_code == 409, stale_handoff.data
    assert stale_label.status_code == 409, stale_label.data
    assert stale_package.status_code == 400, stale_package.data
    assert stopped.status_code == 200, stopped.data
    cancellation = OrderCancellation.all_objects.get(order=order)
    assert cancellation.state == 'warehouse_stopped'
    assert order.warehouse_stopped_at is not None
    assert consignment.handed_off_at is None
    assert package.consignment_id == consignment.id


@pytest.mark.django_db
def test_handed_off_order_enters_carrier_intercept_instead_of_claiming_warehouse_stop():
    workspace = make_workspace('mobile-carrier-intercept')
    customer = make_customer(workspace, 'mobile-carrier-intercept-customer')
    order = make_order(workspace, customer, 'MOBILE-CARRIER-INTERCEPT')
    address = Address.objects.create(
        workspace=workspace,
        full_name='Lin Yue',
        address_line1='24 Example Road',
        city='Auckland',
        postal_code='1024',
        country='NZ',
    )
    order.shipping_address = address
    order.save(update_fields=['shipping_address'])
    carrier = Carrier.objects.create(
        workspace=workspace,
        name='NZ Post',
        code='mobile-intercept-carrier',
        is_active=True,
    )
    service = FreightService.objects.create(
        workspace=workspace,
        carrier=carrier,
        name='Urban',
        code='INTERCEPT-URBAN',
        base_price=Decimal('5.00'),
        price_per_kg=Decimal('0.00'),
        is_active=True,
    )
    consignment_status = FreightStatus.objects.create(
        workspace=workspace,
        code='mobile-intercept-consignment',
        name='Pending consignment',
        type='consignment',
        state=FreightState.PENDING.value,
    )
    consignment = Consignment.objects.create(
        workspace=workspace,
        consignment_number='CON-MOBILE-INTERCEPT',
        tracking_number='TRACK-MOBILE-INTERCEPT',
        service=service,
        sender_address=address,
        recipient_address=address,
        state=FreightState.PENDING.value,
        status=consignment_status,
    )
    consignment.orders.add(order)
    admin = User.objects.create_superuser(username='mobile-intercept-admin', password='x')
    client = APIClient()
    client.force_authenticate(user=admin)
    client.credentials(HTTP_X_WORKSPACE_ID=str(workspace.id))

    handed_off = client.post(
        f'/api/v1/delivery/consignments/{consignment.consignment_number}/handoff/',
        {},
        format='json',
    )
    repeated_handoff = client.post(
        f'/api/v1/delivery/consignments/{consignment.consignment_number}/handoff/',
        {},
        format='json',
    )
    cancelled = client.post(
        f'/api/v1/shop/orders/{order.id}/cancel/',
        {'reason': 'Customer requested cancellation'},
        format='json',
    )

    order.refresh_from_db()
    assert handed_off.status_code == 200, handed_off.data
    assert repeated_handoff.status_code == 200, repeated_handoff.data
    assert handed_off.data['handed_off_at'] is not None
    assert handed_off.data['handed_off_by'] == admin.id
    assert TrackingEvent.objects.filter(
        workspace=workspace,
        object_id=consignment.id,
        event_type='staff_handoff',
    ).count() == 1
    assert cancelled.status_code == 200, cancelled.data
    cancellation = OrderCancellation.all_objects.get(order=order)
    assert cancellation.state == 'carrier_intercept_required'


@pytest.mark.django_db
def test_legacy_in_transit_state_blocks_warehouse_stop_and_holds_stock_until_carrier_intercept():
    workspace = make_workspace('mobile-legacy-intercept')
    customer = make_customer(workspace, 'mobile-legacy-intercept-customer')
    order = make_order(workspace, customer, 'MOBILE-LEGACY-INTERCEPT')
    warehouse = Warehouse.objects.create(
        workspace=workspace, name='Legacy warehouse', code='LEGACY',
        address_line1='1 Warehouse Road', city='Auckland', postal_code='1010',
        country='NZ', is_active=True,
    )
    product = Product.objects.create(
        workspace=workspace, name='Reserved mug', slug='reserved-mug',
        price=Decimal('34.00'), language='en', stock_quantity=5,
    )
    variant = ProductVariant.objects.create(
        product=product, sku='LEGACY-MUG', name='Mug', price=Decimal('34.00'),
    )
    inventory = VariantInventory.objects.create(
        variant=variant, warehouse=warehouse, quantity=5, reserved=1,
    )
    item = OrderItem.objects.create(
        order=order, product=product, variant=variant, product_name='Reserved mug',
        variant_name='Mug', sku='LEGACY-MUG', quantity=1,
        price=Decimal('34.00'), subtotal=Decimal('34.00'),
    )
    reservation = OrderItemStockReservation.objects.create(
        item=item, inventory=inventory, quantity=1,
    )
    address = Address.objects.create(
        workspace=workspace, full_name='Lin Yue', address_line1='24 Example Road',
        city='Auckland', postal_code='1024', country='NZ',
    )
    carrier = Carrier.objects.create(
        workspace=workspace, name='Legacy carrier', code='legacy-carrier', is_active=True,
    )
    service = FreightService.objects.create(
        workspace=workspace, carrier=carrier, name='Legacy service', code='LEGACY-SVC',
        base_price=Decimal('5.00'), price_per_kg=Decimal('0.00'), is_active=True,
    )
    in_transit = FreightStatus.objects.create(
        workspace=workspace, code='in_transit', name='In transit',
        type='consignment', state=FreightState.SHIPPED.value,
    )
    stopped_status = FreightStatus.objects.create(
        workspace=workspace, code='carrier-cancelled', name='Carrier cancelled',
        type='consignment', state=FreightState.CANCELLED.value,
    )
    consignment = Consignment.objects.create(
        workspace=workspace, consignment_number='CON-LEGACY-IN-TRANSIT',
        tracking_number='TRACK-LEGACY', service=service, sender_address=address,
        recipient_address=address, state=FreightState.SHIPPED.value, status=in_transit,
    )
    consignment.orders.add(order)
    assert consignment.handed_off_at is None
    admin = User.objects.create_superuser(username='mobile-legacy-admin', password='x')
    client = APIClient()
    client.force_authenticate(user=admin)
    client.credentials(HTTP_X_WORKSPACE_ID=str(workspace.id))

    cancelled = client.post(
        f'/api/v1/shop/orders/{order.id}/cancel/', {'reason': 'Customer request'}, format='json',
    )
    false_warehouse_stop = client.post(
        f'/api/v1/shop/orders/{order.id}/confirm-warehouse-stop/', {}, format='json',
    )
    continued_transit = client.post(
        f'/api/v1/delivery/consignments/{consignment.consignment_number}/update_status/',
        {'status_id': in_transit.id}, format='json',
    )

    order.refresh_from_db()
    inventory.refresh_from_db()
    reservation.refresh_from_db()
    assert cancelled.status_code == 200, cancelled.data
    cancellation = OrderCancellation.all_objects.get(order=order)
    assert cancellation.state == 'carrier_intercept_required'
    assert false_warehouse_stop.status_code == 409
    assert continued_transit.status_code == 409
    assert inventory.reserved == 1
    assert reservation.state == 'reserved'

    without_case = client.post(
        f'/api/v1/shop/orders/{order.id}/confirm-carrier-intercept/',
        {'reference': 'CARRIER-CASE-10482'}, format='json',
    )
    followup = client.post(
        f'/api/v1/shop/orders/{order.id}/carrier-intercept-followup/', {}, format='json',
    )
    repeated_followup = client.post(
        f'/api/v1/shop/orders/{order.id}/carrier-intercept-followup/', {}, format='json',
    )
    status_cannot_bypass_reference = client.post(
        f'/api/v1/delivery/consignments/{consignment.consignment_number}/update_status/',
        {'status_id': stopped_status.id}, format='json',
    )
    intercepted = client.post(
        f'/api/v1/shop/orders/{order.id}/confirm-carrier-intercept/',
        {'reference': 'CARRIER-CASE-10482'}, format='json',
    )
    order.refresh_from_db()
    inventory.refresh_from_db()
    reservation.refresh_from_db()
    assert without_case.status_code == 409
    assert followup.status_code == 201, followup.data
    assert repeated_followup.status_code == 200, repeated_followup.data
    assert repeated_followup.data['id'] == followup.data['id']
    assert SupportTicket.all_objects.filter(pk=followup.data['id'], related_order=order).exists()
    assert status_cannot_bypass_reference.status_code == 409
    assert intercepted.status_code == 200, intercepted.data
    cancellation.refresh_from_db()
    assert cancellation.state == 'carrier_intercepted'
    assert cancellation.carrier_intercept_reference == 'CARRIER-CASE-10482'
    assert order.carrier_intercepted_at is not None
    assert order.carrier_intercepted_by == admin
    assert inventory.reserved == 0
    assert reservation.state == 'released'
    ticket = SupportTicket.all_objects.get(pk=followup.data['id'])
    assert ticket.status == 'resolved'
    assert ticket.assignments.filter(assigned_to=admin).exists()
    assert ticket.messages.filter(
        is_internal=True, message__contains='CARRIER-CASE-10482',
    ).exists()


@pytest.mark.django_db
def test_order_patch_cannot_write_fulfillment_workflow_fields():
    workspace = make_workspace('mobile-patch-workflow')
    customer = make_customer(workspace, 'mobile-patch-workflow-customer')
    order = make_order(workspace, customer, 'MOBILE-PATCH-WORKFLOW')
    admin = User.objects.create_superuser(username='mobile-patch-workflow-admin', password='x')
    client = APIClient()
    client.force_authenticate(user=admin)
    client.credentials(HTTP_X_WORKSPACE_ID=str(workspace.id))

    response = client.patch(
        f'/api/v1/shop/orders/{order.id}/',
        {
            'status': 'cancelled',
            'payment_status': 'refunded',
            'cancellation_state': 'warehouse_stopped',
            'cancellation_reason': 'Bypass the workflow',
            'carrier_intercept_reference': 'BYPASS-1',
        },
        format='json',
    )

    order.refresh_from_db()
    assert response.status_code == 200, response.data
    assert order.status == 'pending'
    assert order.payment_status == 'paid'
    assert not OrderCancellation.all_objects.filter(order=order).exists()


@pytest.mark.django_db
def test_original_refund_capability_rejects_offline_gateway_and_reserves_manual_rows():
    workspace = make_workspace('mobile-refund-capability')
    customer = make_customer(workspace, 'mobile-refund-capability-customer')
    order = make_order(workspace, customer, 'MOBILE-REFUND-CAPABILITY')
    currency = Currency.objects.create(code='MRC', name='Capability currency', symbol='$')
    gateway = PaymentGateway.objects.create(
        workspace=workspace, name='Bank transfer', gateway_type='bank_transfer', is_active=True,
    )
    payment = Payment.all_objects.create(
        workspace=workspace, customer=customer, order=order, currency=currency,
        gateway=gateway, gateway_transaction_id='manual-reference',
        payment_number='PAY-MOBILE-CAPABILITY', amount=Decimal('68.00'), status='completed',
    )
    refund = Refund.objects.create(
        payment=payment, amount=Decimal('20.00'), reason='Pending manual transfer',
        status='processing', idempotency_key='manual-outstanding',
    )
    RefundHandling.objects.create(refund=refund, method=RefundHandling.Method.MANUAL)
    admin = User.objects.create_superuser(username='mobile-refund-capability-admin', password='x')
    request = SimpleNamespace(workspace=workspace)
    serialized = PaymentSerializer(payment, context={'request': request}).data
    assert serialized['can_refund_to_original_method'] is False
    assert Decimal(serialized['refundable_amount']) == Decimal('48.00')

    client = APIClient()
    client.force_authenticate(user=admin)
    client.credentials(HTTP_X_WORKSPACE_ID=str(workspace.id))
    rejected = client.post(
        '/api/v1/finance/refunds/',
        {
            'payment': payment.id, 'amount': '10.00', 'reason': 'Return',
            'processing_method': 'original_gateway',
        },
        format='json', HTTP_IDEMPOTENCY_KEY='unsupported-original-refund',
    )
    assert rejected.status_code == 400, rejected.data
    assert not Refund.objects.filter(idempotency_key='unsupported-original-refund').exists()


@pytest.mark.django_db
def test_manual_refund_reserves_balance_and_is_not_completed_until_explicit_confirmation():
    workspace = make_workspace('mobile-manual-refund')
    customer = make_customer(workspace, 'mobile-manual-refund-customer')
    order = make_order(workspace, customer, 'MOBILE-MANUAL-REFUND')
    currency = Currency.objects.create(code='MMR', name='Manual refund currency', symbol='$')
    payment = Payment.all_objects.create(
        workspace=workspace,
        customer=customer,
        order=order,
        currency=currency,
        payment_number='PAY-MOBILE-MANUAL',
        amount=Decimal('68.00'),
        status='completed',
    )
    admin = User.objects.create_superuser(username='mobile-manual-refund-admin', password='x')
    role = StaffRole.objects.create(workspace=workspace, name='Finance', code='finance')
    handler_user = User.objects.create_user(
        username='mobile-manual-handler', first_name='Mina', last_name='Ledger', password='x',
    )
    handler = StaffMember.all_objects.create(
        workspace=workspace, user=handler_user, role=role, is_active=True,
    )
    client = APIClient()
    client.force_authenticate(user=admin)
    client.credentials(HTTP_X_WORKSPACE_ID=str(workspace.id))
    payload = {
        'payment': payment.id,
        'amount': '20.00',
        'reason': 'Damaged item',
        'processing_method': 'manual',
        'forwarded_to': handler.id,
    }
    headers = {'HTTP_IDEMPOTENCY_KEY': 'mobile-manual-refund-one'}

    first = client.post('/api/v1/finance/refunds/', payload, format='json', **headers)
    handler.is_active = False
    handler.save(update_fields=['is_active'])
    replay = client.post('/api/v1/finance/refunds/', payload, format='json', **headers)
    excessive = client.post(
        '/api/v1/finance/refunds/',
        {**payload, 'amount': '49.00'},
        format='json',
        HTTP_IDEMPOTENCY_KEY='mobile-manual-refund-two',
    )

    reused_as_gateway = client.post(
        '/api/v1/finance/refunds/', {**payload, 'processing_method': 'original_gateway'},
        format='json', **headers,
    )
    assert reused_as_gateway.status_code == 400
    assert 'already used with different refund details' in str(reused_as_gateway.data)
    refund = Refund.objects.get(pk=first.data['id'])
    assert first.status_code == 201, first.data
    assert replay.status_code == 200, replay.data
    assert excessive.status_code == 400, excessive.data
    assert first.data['processing_method'] == 'manual'
    assert refund.handling.method == RefundHandling.Method.MANUAL
    assert refund.status == 'processing'
    assert refund.handling.forwarded_to_id == handler.id
    assert first.data['forwarded_to'] == handler.id
    assert first.data['forwarded_to_user_id'] == handler_user.id
    assert first.data['forwarded_to_display'] == 'Mina Ledger'
    assert first.data['forwarded_at'] == first.data['created_at']
    assert refund.completed_at is None

    completed = client.post(f'/api/v1/finance/refunds/{refund.id}/complete-manual/', {}, format='json')
    refund.refresh_from_db()
    assert completed.status_code == 200, completed.data
    assert refund.status == 'completed'
    assert refund.completed_at is not None
    from bfg.finance.serializers import RefundSerializer
    assert RefundSerializer(refund).data["manual_completed_by"] == admin.id
    ledger = Transaction.objects.get(
        payment=payment, transaction_type='refund', source_type='refund', source_id=refund.id,
    )
    assert ledger.created_by_id == admin.id
    assert ledger.amount == Decimal('-20.00')

    other_admin = User.objects.create_superuser(username='mobile-manual-refund-other-admin', password='x')
    client.force_authenticate(user=other_admin)
    completed_replay = client.post(
        f'/api/v1/finance/refunds/{refund.id}/complete-manual/', {}, format='json',
    )
    refund.refresh_from_db()
    ledger.refresh_from_db()
    assert completed_replay.status_code == 200
    assert RefundSerializer(refund).data["manual_completed_by"] == admin.id
    assert ledger.created_by_id == admin.id
    assert Transaction.objects.filter(
        payment=payment, transaction_type='refund', source_type='refund', source_id=refund.id,
    ).count() == 1


@pytest.mark.django_db
def test_manual_refund_handler_is_active_and_workspace_scoped_and_completion_is_atomic(monkeypatch):
    workspace = make_workspace('mobile-manual-refund-scope')
    other_workspace = make_workspace('mobile-manual-refund-other')
    customer = make_customer(workspace, 'mobile-manual-refund-scope-customer')
    order = make_order(workspace, customer, 'MOBILE-MANUAL-REFUND-SCOPE')
    currency = Currency.objects.create(code='MMS', name='Manual scope currency', symbol='$')
    payment = Payment.all_objects.create(
        workspace=workspace,
        customer=customer,
        order=order,
        currency=currency,
        payment_number='PAY-MOBILE-MANUAL-SCOPE',
        amount=Decimal('68.00'),
        status='completed',
    )
    role = StaffRole.objects.create(workspace=workspace, name='Finance', code='finance')
    other_role = StaffRole.objects.create(
        workspace=other_workspace, name='Finance', code='finance',
    )
    active_user = User.objects.create_user(
        username='active-refund-handler', first_name='Active', last_name='Handler', password='x',
    )
    inactive_user = User.objects.create_user(username='inactive-refund-handler', password='x')
    foreign_user = User.objects.create_user(username='foreign-refund-handler', password='x')
    active = StaffMember.all_objects.create(
        workspace=workspace, user=active_user, role=role, is_active=True,
    )
    inactive = StaffMember.all_objects.create(
        workspace=workspace, user=inactive_user, role=role, is_active=False,
    )
    foreign = StaffMember.all_objects.create(
        workspace=other_workspace, user=foreign_user, role=other_role, is_active=True,
    )
    admin = User.objects.create_superuser(username='mobile-manual-refund-scope-admin', password='x')
    client = APIClient()
    client.force_authenticate(user=admin)
    client.credentials(HTTP_X_WORKSPACE_ID=str(workspace.id))

    handlers = client.get('/api/v1/finance/refunds/handlers/?search=Active&page_size=10')
    handler_rows = response_rows(handlers)
    assert handlers.status_code == 200
    assert [row['id'] for row in handler_rows] == [active.id]

    base_payload = {
        'payment': payment.id,
        'amount': '10.00',
        'reason': 'Manual scope check',
        'processing_method': 'manual',
    }
    inactive_response = client.post(
        '/api/v1/finance/refunds/',
        {**base_payload, 'forwarded_to': inactive.id},
        format='json',
        HTTP_IDEMPOTENCY_KEY='inactive-manual-refund-handler',
    )
    foreign_response = client.post(
        '/api/v1/finance/refunds/',
        {**base_payload, 'forwarded_to': foreign.id},
        format='json',
        HTTP_IDEMPOTENCY_KEY='foreign-manual-refund-handler',
    )
    assert inactive_response.status_code == 400
    assert foreign_response.status_code == 400
    assert not Refund.objects.filter(
        idempotency_key__in=['inactive-manual-refund-handler', 'foreign-manual-refund-handler'],
    ).exists()

    prepared = client.post(
        '/api/v1/finance/refunds/',
        {**base_payload, 'forwarded_to': active.id},
        format='json',
        HTTP_IDEMPOTENCY_KEY='atomic-manual-refund-handler',
    )
    assert prepared.status_code == 201, prepared.data
    refund = Refund.objects.get(pk=prepared.data['id'])

    def fail_ledger(*_args, **_kwargs):
        raise RuntimeError('ledger insert failed')

    monkeypatch.setattr(PaymentService, '_create_transaction', fail_ledger)
    with pytest.raises(RuntimeError, match='ledger insert failed'):
        client.post(f'/api/v1/finance/refunds/{refund.id}/complete-manual/', {}, format='json')
    refund.refresh_from_db()
    assert refund.status == 'processing'
    assert refund.completed_at is None
    from bfg.finance.serializers import RefundSerializer
    assert RefundSerializer(refund).data["manual_completed_by"] is None
    assert not Transaction.objects.filter(source_type='refund', source_id=refund.id).exists()


@pytest.mark.django_db
def test_store_cancellation_reason_templates_are_workspace_scoped():
    workspace_a = make_workspace('mobile-reasons-a')
    workspace_b = make_workspace('mobile-reasons-b')
    customer_a = make_customer(workspace_a, 'mobile-reasons-customer-a')
    customer_b = make_customer(workspace_b, 'mobile-reasons-customer-b')
    order_a = make_order(workspace_a, customer_a, 'MOBILE-REASONS-A')
    order_b = make_order(workspace_b, customer_b, 'MOBILE-REASONS-B')
    admin = User.objects.create_superuser(username='mobile-reasons-admin', password='x')
    client = APIClient()
    client.force_authenticate(user=admin)
    client.credentials(HTTP_X_WORKSPACE_ID=str(workspace_a.id))

    created = client.post(
        '/api/v1/shop/orders/cancellation-reasons/',
        {'store': order_a.store_id, 'reason': 'Weather closure'},
        format='json',
    )
    foreign = client.get(f'/api/v1/shop/orders/cancellation-reasons/?store={order_b.store_id}')
    configured = client.patch(
        f'/api/v1/shop/stores/{order_a.store_id}/',
        {'cancellation_reasons': ['Weather closure', 'Supplier recall']},
        format='json',
    )

    order_a.store.refresh_from_db()
    assert created.status_code == 200, created.data
    assert 'Weather closure' in created.data['reasons']
    assert configured.status_code == 200, configured.data
    assert configured.data['cancellation_reasons'] == ['Weather closure', 'Supplier recall']
    assert 'settings' not in configured.data
    assert order_a.store.settings['cancellation_reasons'] == ['Weather closure', 'Supplier recall']
    assert foreign.status_code == 404

    staff_user = User.objects.create_user(username='mobile-reasons-staff', password='x')
    staff_role = StaffRole.objects.create(
        workspace=workspace_a, name='Customer service', code='customer-service', permissions={},
    )
    StaffMember.all_objects.create(
        workspace=workspace_a, user=staff_user, role=staff_role, is_active=True,
    )
    client.force_authenticate(user=staff_user)
    forbidden_setting_change = client.post(
        '/api/v1/shop/orders/cancellation-reasons/',
        {'store': order_a.store_id, 'reason': 'Unapproved template'},
        format='json',
    )
    assert forbidden_setting_change.status_code == 403


@pytest.mark.django_db
def test_package_photo_link_is_workspace_scoped_and_read_back_with_the_package():
    workspace = make_workspace('mobile-package-photo')
    customer = make_customer(workspace, 'mobile-package-photo-customer')
    order = make_order(workspace, customer, 'MOBILE-PACKAGE-PHOTO')
    package_status = FreightStatus.objects.create(
        workspace=workspace,
        code='mobile-photo-package',
        name='Pending package',
        type='package',
        state=FreightState.PENDING.value,
    )
    package = Package.objects.create(
        order=order,
        package_number='PKG-MOBILE-PHOTO',
        weight=Decimal('1.00'),
        pieces=1,
        state=FreightState.PENDING.value,
        status=package_status,
    )
    media = Media.objects.create(
        workspace=workspace,
        media_type='image',
        external_url='https://media.example.test/package.jpg',
    )
    other_workspace = make_workspace('mobile-package-photo-other')
    other_media = Media.objects.create(
        workspace=other_workspace,
        media_type='image',
        external_url='https://media.example.test/foreign.jpg',
    )
    admin = User.objects.create_superuser(username='mobile-package-photo-admin', password='x')
    client = APIClient()
    client.force_authenticate(user=admin)
    client.credentials(HTTP_X_WORKSPACE_ID=str(workspace.id))

    attached = client.post(
        f'/api/v1/shop/order-packages/{package.id}/photos/',
        {'media_id': media.id},
        format='json',
    )
    foreign = client.post(
        f'/api/v1/shop/order-packages/{package.id}/photos/',
        {'media_id': other_media.id},
        format='json',
    )
    listed = client.get(f'/api/v1/shop/order-packages/?order={order.id}')

    assert attached.status_code == 201, attached.data
    assert foreign.status_code == 404
    rows = response_rows(listed)
    assert rows[0]['photos'] == [{'id': media.id, 'url': media.external_url}]
    media.refresh_from_db()
    assert media.is_sensitive is True
