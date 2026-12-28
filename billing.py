"""Business invoice details supplied separately from the payment identity."""
import re
from flask import abort

FIELDS = {"title": (2, 150), "tax_office": (2, 80), "tax_number": (10, 11),
          "city": (2, 60), "district": (2, 60), "address": (10, 300), "email": (5, 150)}


def parse_billing(raw):
    if raw is None:
        return None
    if not isinstance(raw, dict):
        abort(400)
    result = {}
    for field, (minimum, maximum) in FIELDS.items():
        value = raw.get(field)
        if not isinstance(value, str) or not minimum <= len(value.strip()) <= maximum:
            abort(400)
        result[field] = " ".join(value.split())
        if len(result[field]) < minimum or not result[field].isprintable():
            abort(400)
    if not re.fullmatch(r"[0-9]{10}|[1-9][0-9]{10}", result["tax_number"]):
        abort(400)
    if not re.fullmatch(r"[^@\s]+@[^@\s]+[.][^@\s]+", result["email"]):
        abort(400)
    return result


def invoice_lines(b):
    return [
        ("Ünvan / Ad soyad", b["title"]),
        ("Vergi dairesi", b["tax_office"]),
        ("VKN" if len(b["tax_number"]) == 10 else "TCKN", b["tax_number"]),
        ("Fatura adresi", f'{b["address"]}, {b["district"]} / {b["city"]}'),
        ("Fatura e-postası", b["email"]),
    ]
