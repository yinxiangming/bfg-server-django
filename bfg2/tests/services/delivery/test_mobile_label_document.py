import base64
from types import SimpleNamespace
from unittest.mock import Mock

from bfg.delivery.carriers.base import LabelResult
from bfg.delivery.services.delivery_service import DeliveryService


def test_binary_carrier_label_stays_on_the_authenticated_opt_in_response(monkeypatch):
    data = b"%PDF-1.7\noriginal-carrier-document"
    consignment = SimpleNamespace(tracking_number="TRACK-1", service=SimpleNamespace(carrier=object()))
    plugin = Mock()
    plugin.get_label.return_value = LabelResult(success=True, label_data=data)
    monkeypatch.setattr("bfg.delivery.carriers.get_carrier_plugin", lambda carrier: plugin)
    service = DeliveryService(workspace=Mock(), user=Mock())
    verify_scope = Mock()
    monkeypatch.setattr(service, "validate_workspace_access", verify_scope)

    assert "label_pdf_base64" not in service.get_shipping_label(consignment)
    response = service.get_shipping_label(consignment, include_document=True)
    assert base64.b64decode(response["label_pdf_base64"]) == data
    assert verify_scope.call_count == 2

    plugin.get_label.return_value = LabelResult(success=True, label_url="https://carrier.example/1.pdf", label_data=data)
    response = service.get_shipping_label(consignment, include_document=True)
    assert response["label_url"].endswith("1.pdf")
    assert "label_pdf_base64" not in response
