"""One definition of the physical carrier-custody boundary.

An explicit ``staff_handoff`` tracking event is authoritative for new
workflows. Historical carrier states/events still prove carrier possession,
but are deliberately not presented as a staff-confirmed handoff.
"""

from django.db.models import Q

from bfg.delivery.models import FreightState


CARRIER_EVENT_TYPES = ('picked_up', 'in_transit', 'out_for_delivery', 'delivered')
STAFF_HANDOFF_EVENT_TYPE = 'staff_handoff'
CARRIER_STATUS_CODES = (
    'picked_up', 'picked-up', 'pickup', 'in_transit', 'in-transit',
    'out_for_delivery', 'out-for-delivery', 'delivered',
)


def carrier_custody_q(prefix=''):
    """Return a Q usable for a Consignment or a prefixed relation."""
    field = lambda name: f'{prefix}{name}'
    query = (
        Q(**{f'{field("tracking_events__event_type")}': STAFF_HANDOFF_EVENT_TYPE})
        | Q(**{f'{field("state")}__in': [FreightState.SHIPPED.value, FreightState.DELIVERED.value]})
        | Q(**{f'{field("tracking_events__event_type")}__in': CARRIER_EVENT_TYPES})
    )
    for code in CARRIER_STATUS_CODES:
        query |= Q(**{f'{field("status__code")}__iexact': code})
    return query


def event_implies_carrier_custody(event_type):
    return str(event_type or '').strip().lower() in CARRIER_EVENT_TYPES


def consignment_indicates_custody(consignment):
    if staff_handoff_event(consignment) is not None:
        return True
    if consignment.state in {FreightState.SHIPPED.value, FreightState.DELIVERED.value}:
        return True
    status_code = str(getattr(getattr(consignment, 'status', None), 'code', '') or '').lower()
    if status_code in CARRIER_STATUS_CODES:
        return True
    return consignment.tracking_events.filter(event_type__in=CARRIER_EVENT_TYPES).exists()


def staff_handoff_event(consignment):
    """Return only explicit staff-confirmed handoff evidence."""
    if hasattr(consignment, '_staff_handoff_event_cache'):
        return consignment._staff_handoff_event_cache
    prefetched = getattr(consignment, '_prefetched_objects_cache', {}).get('tracking_events')
    if prefetched is not None:
        events = [event for event in prefetched if event.event_type == STAFF_HANDOFF_EVENT_TYPE]
        event = min(events, key=lambda item: (item.event_time, item.pk)) if events else None
    else:
        event = consignment.tracking_events.filter(
            event_type=STAFF_HANDOFF_EVENT_TYPE,
        ).select_related('created_by').order_by('event_time', 'pk').first()
    if event is not None:
        consignment._staff_handoff_event_cache = event
    return event
