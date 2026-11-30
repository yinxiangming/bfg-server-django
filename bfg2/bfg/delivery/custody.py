"""One definition of the physical carrier-custody boundary.

``handed_off_at`` is authoritative for new workflows.  Historical imports did
not have that field, so carrier states and tracking events must also prevent a
warehouse stop from being recorded after the parcel has left the building.
"""

from django.db.models import Q

from bfg.delivery.models import FreightState


CARRIER_EVENT_TYPES = ('picked_up', 'in_transit', 'out_for_delivery', 'delivered')
CARRIER_STATUS_CODES = (
    'picked_up', 'picked-up', 'pickup', 'in_transit', 'in-transit',
    'out_for_delivery', 'out-for-delivery', 'delivered',
)


def carrier_custody_q(prefix=''):
    """Return a Q usable for a Consignment or a prefixed relation."""
    field = lambda name: f'{prefix}{name}'
    query = (
        Q(**{f'{field("handed_off_at")}__isnull': False})
        | Q(**{f'{field("state")}__in': [FreightState.SHIPPED.value, FreightState.DELIVERED.value]})
        | Q(**{f'{field("tracking_events__event_type")}__in': CARRIER_EVENT_TYPES})
    )
    for code in CARRIER_STATUS_CODES:
        query |= Q(**{f'{field("status__code")}__iexact': code})
    return query


def event_implies_carrier_custody(event_type):
    return str(event_type or '').strip().lower() in CARRIER_EVENT_TYPES


def consignment_indicates_custody(consignment):
    if consignment.handed_off_at:
        return True
    if consignment.state in {FreightState.SHIPPED.value, FreightState.DELIVERED.value}:
        return True
    status_code = str(getattr(getattr(consignment, 'status', None), 'code', '') or '').lower()
    if status_code in CARRIER_STATUS_CODES:
        return True
    return consignment.tracking_events.filter(event_type__in=CARRIER_EVENT_TYPES).exists()
