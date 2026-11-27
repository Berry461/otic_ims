import logging
import os
import re

import requests

from .models import ShipmentNotification

log = logging.getLogger(__name__)

# shipment status -> milestone (each milestone is sent once per shipment)
MILESTONES = {
    "picked_up": "received",
    "in_transit": "in_transit",
    "arrived_destination": "in_transit",
    "out_for_delivery": "out_for_delivery",
    "delivered": "delivered",
    "delivery_failed": "problem",
    "exception": "problem",
    "returned": "problem",
}
# milestone -> (template name, number of {{variables}} in the approved template)
TEMPLATES = {
    "received": ("WHATSAPP_TEMPLATE_RECEIVED", "otic_parcel_received", 2),
    "in_transit": ("WHATSAPP_TEMPLATE_IN_TRANSIT", "otic_parcel_in_transit", 3),
    "out_for_delivery": ("WHATSAPP_TEMPLATE_OUT_FOR_DELIVERY", "otic_parcel_out_for_delivery", 2),
    "delivered": ("WHATSAPP_TEMPLATE_DELIVERED", "otic_parcel_delivered", 2),
    "problem": ("WHATSAPP_TEMPLATE_PROBLEM", "otic_parcel_problem", 3),
}
MAX_ATTEMPTS = 3

# which milestones are actually sent (comma separated in .env, default = two updates + problems)
def _allowed():
    raw = os.environ.get("WHATSAPP_MILESTONES", "in_transit,out_for_delivery,problem")
    return {m.strip() for m in raw.split(",") if m.strip()}




def normalise_phone(raw):
    """Nigerian number -> 234XXXXXXXXXX (digits only, as WhatsApp wants), or None."""
    digits = re.sub(r"\D", "", str(raw or ""))
    if digits.startswith("234") and len(digits) == 13:
        return digits
    if digits.startswith("0") and len(digits) == 11:
        return "234" + digits[1:]
    if len(digits) == 10 and digits[0] in "789":
        return "234" + digits
    return None


def _clean(text, limit=60):
    # WhatsApp variables cannot contain new lines, tabs or long runs of spaces
    return re.sub(r"\s+", " ", str(text or "")).strip()[:limit] or "-"


def _values(milestone, shipment, event):
    name = _clean(shipment.receiver_name, 40) if shipment.receiver_name else "Customer"
    waybill = _clean(shipment.waybill, 30)
    detail = _clean((event.location or event.description) if event else "", 80).title()
    problem = _clean((event.description or "see our team") if event else "see our team", 80).capitalize()
    wanted = TEMPLATES[milestone][2]
    if milestone == "in_transit":
        return [name, waybill, detail][:wanted]
    if milestone == "problem":
        return [name, waybill, problem][:wanted]
    return [name, waybill][:wanted]


def _send_template(to, template, values):
    url = (f"https://graph.facebook.com/{os.environ.get('WHATSAPP_API_VERSION', 'v23.0')}"
           f"/{os.environ['WHATSAPP_PHONE_ID']}/messages")
    body = {
        "messaging_product": "whatsapp", "to": to, "type": "template",
        "template": {
            "name": template,
            "language": {"code": os.environ.get("WHATSAPP_LANG", "en")},
            "components": [{"type": "body", "parameters": [{"type": "text", "text": v} for v in values]}],
        },
    }
    r = requests.post(url, json=body, timeout=15,
                      headers={"Authorization": f"Bearer {os.environ['WHATSAPP_TOKEN']}"})
    data = r.json() if r.content else {}
    if r.status_code >= 400:
        raise RuntimeError((data.get("error") or {}).get("message") or f"WhatsApp error {r.status_code}")
    return ((data.get("messages") or [{}])[0]).get("id", "")


def _live():
    return (os.environ.get("WHATSAPP_ENABLED") == "1"
            and os.environ.get("WHATSAPP_TOKEN") and os.environ.get("WHATSAPP_PHONE_ID"))


def notify_for(shipment):
    """Send the milestone message for the shipment's current status, once. Dry run unless enabled."""
    if not shipment.notify_whatsapp:
        return None
    milestone = MILESTONES.get(shipment.status)
    if not milestone:
        return None
    if milestone not in _allowed():
        return None
    to = normalise_phone(shipment.receiver_phone)
    if not to:
        log.warning("No valid receiver phone for %s, no WhatsApp message sent", shipment.waybill)
        return None

    env_name, default_name, _count = TEMPLATES[milestone]
    template = os.environ.get(env_name, default_name)
    row, created = ShipmentNotification.objects.get_or_create(
        shipment=shipment, milestone=milestone, defaults={"to_phone": to, "template": template})
    live = _live()
    again = (row.status == "failed" and row.attempts < MAX_ATTEMPTS) or (row.status == "dry_run" and live)
    if not created and not again:
        return row

    event = shipment.events.first()  # newest scan
    values = _values(milestone, shipment, event)
    row.to_phone, row.template, row.attempts = to, template, row.attempts + 1
    row.payload = {"template": template, "values": values}
    try:
        if live:
            row.provider_id = _send_template(to, template, values)
            row.status = "sent"
        else:
            row.status = "dry_run"
        row.error = ""
    except Exception as exc:
        row.status = "failed"
        row.error = str(exc)[:300]
        log.warning("WhatsApp send failed for %s: %s", shipment.waybill, exc)
    row.save()
    return row