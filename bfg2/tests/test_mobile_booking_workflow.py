"""Merchant-mobile contracts for drop-off slot and reschedule operations."""

from datetime import date, time, timedelta

import pytest
from rest_framework.test import APIClient

from bfg.common.models import User, Workspace
from bfg.web.models import Booking, BookingTimeSlot


def make_workspace(slug):
    return Workspace.objects.create(name=slug, slug=slug, is_active=True)


def staff_client(workspace):
    user = User.objects.create_superuser(username=f'{workspace.slug}-admin', password='x')
    client = APIClient()
    client.force_authenticate(user=user)
    client.credentials(HTTP_X_WORKSPACE_ID=str(workspace.id))
    return client


def make_slot(workspace, offset=0, start=time(9), end=time(10)):
    return BookingTimeSlot.objects.create(
        workspace=workspace,
        slot_type='dropoff',
        date=date.today() + timedelta(days=offset),
        start_time=start,
        end_time=end,
        max_bookings=2,
        is_active=True,
    )


@pytest.mark.django_db
def test_staff_bulk_creates_workspace_slots_and_list_is_paginated():
    workspace = make_workspace('mobile-booking-bulk')
    client = staff_client(workspace)
    first = date.today() + timedelta(days=1)
    rows = [
        {
            'slot_type': 'dropoff',
            'date': (first + timedelta(days=index)).isoformat(),
            'start_time': '09:00',
            'end_time': '10:00',
            'max_bookings': 2,
            'is_active': True,
        }
        for index in range(12)
    ]

    created = client.post('/api/v1/web/timeslots/bulk/', {'slots': rows}, format='json')

    assert created.status_code == 201, created.data
    assert len(created.data) == 12
    assert BookingTimeSlot.objects.filter(workspace=workspace).count() == 12
    page = client.get('/api/v1/web/timeslots/', {'type': 'dropoff', 'page': 1})
    assert page.status_code == 200, page.data
    assert page.data['count'] == 12
    assert len(page.data['results']) == 10
    assert page.data['next']


@pytest.mark.django_db
def test_reschedule_proposal_keeps_current_slot_and_is_workspace_scoped():
    workspace = make_workspace('mobile-booking-proposal')
    elsewhere = make_workspace('mobile-booking-elsewhere')
    client = staff_client(workspace)
    current = make_slot(workspace, offset=1)
    proposed = make_slot(workspace, offset=2, start=time(11), end=time(12))
    foreign = make_slot(elsewhere, offset=3)
    booking = Booking.objects.create(
        workspace=workspace,
        timeslot=current,
        name='Demo consignor',
        email='demo@example.test',
    )

    rejected = client.post(
        f'/api/v1/web/bookings/{booking.id}/propose-reschedule/',
        {'timeslot': foreign.id},
        format='json',
    )
    assert rejected.status_code == 400, rejected.data

    response = client.post(
        f'/api/v1/web/bookings/{booking.id}/propose-reschedule/',
        {'timeslot': proposed.id},
        format='json',
    )

    assert response.status_code == 200, response.data
    booking.refresh_from_db()
    assert booking.timeslot_id == current.id
    assert booking.metadata['reschedule_proposal']['timeslot'] == proposed.id
    assert booking.metadata['reschedule_proposal']['date'] == proposed.date.isoformat()


@pytest.mark.django_db
def test_move_booking_transfers_capacity_once_then_cancel_blocks_changes():
    workspace = make_workspace('mobile-booking-move')
    client = staff_client(workspace)
    source = make_slot(workspace, offset=2)
    target = make_slot(workspace, offset=3)
    source.current_bookings = 1
    source.save(update_fields=['current_bookings'])
    booking = Booking.objects.create(workspace=workspace, timeslot=source, name='Customer', status='confirmed')
    url = f'/api/v1/web/bookings/{booking.pk}/'
    for _ in range(2):
        moved = client.post(url + 'reschedule/', {'timeslot': target.pk}, format='json')
        assert moved.status_code == 200, moved.data
    source.refresh_from_db()
    target.refresh_from_db()
    assert (source.current_bookings, target.current_bookings) == (0, 1)
    assert client.post(url + 'cancel/').status_code == 200
    target.refresh_from_db()
    assert target.current_bookings == 0
    assert client.post(url + 'confirm/').status_code == 400
    assert client.post(url + 'reschedule/', {'timeslot': source.pk}).status_code == 400
