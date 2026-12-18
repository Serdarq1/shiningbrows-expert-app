"""Hosted checkout. Only server-verified, approved payments can create orders."""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from urllib.parse import urlparse
from uuid import uuid4

from itsdangerous import URLSafeTimedSerializer, BadData
import httpx
from flask import Blueprint, abort, current_app, jsonify, request, session

INIT = "/payment/iyzipos/checkoutform/initialize/auth/ecom"
DETAIL = "/payment/iyzipos/checkoutform/auth/ecom/detail"
TABLE = "expert_payments"
ACTIVE = ["starting", "pending", "review"]


def config():
    mode = os.getenv("IYZICO_MODE", "off")
    if mode not in ("sandbox", "live"):
        return None
    prefix = "IYZICO_" + mode.upper()
    key = os.getenv(prefix + "_API_KEY", "").strip()
    secret = os.getenv(prefix + "_SECRET_KEY", "").strip()
    if not key or not secret or (mode == "live" and os.getenv("IYZICO_LIVE_ENABLED") != "true"):
        return None
    return mode, key, secret


def digest(secret, data):
    return hmac.new(secret.encode(), data.encode(), hashlib.sha256).hexdigest()


def signed_value(field, value):
    if value is None or value == "":
        return ""
    if field in ("price", "paidPrice"):
        return format(Decimal(str(value)).normalize(), "f")
    return str(value)


NO_PAYMENT_CODES = {"5122", "5115"}


def provider(settings, path, body):
    mode, key, secret = settings
    base = "https://api.iyzipay.com" if mode == "live" else "https://sandbox-api.iyzipay.com"
    nonce = secrets.token_hex(16)
    raw = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    signature = digest(secret, nonce + path + raw)
    credentials = f"apiKey:{key}&randomKey:{nonce}&signature:{signature}"
    result = httpx.post(base + path, content=raw.encode(), headers={
        "Content-Type": "application/json", "x-iyzi-rnd": nonce,
        "Authorization": "IYZWSv2 " + base64.b64encode(credentials.encode()).decode()
    }, timeout=12, follow_redirects=False)
    result.raise_for_status()
    data = result.json(parse_float=Decimal)
    if data.get("status") != "success":
        if path == DETAIL and str(data.get("errorCode") or "") in NO_PAYMENT_CODES:
            return {
                "status": "no_payment",
                "errorCode": str(data.get("errorCode") or ""),
                "conversationId": body["conversationId"],
                "token": body.get("token"),
            }
        raise ValueError(f"provider declined request: {data.get('errorCode')} {data.get('errorMessage')}")
    fields = ["conversationId", "token"] if path == INIT else [
        "paymentStatus", "paymentId", "currency", "basketId", "conversationId", "paidPrice", "price", "token"
    ]
    incoming_sig = data.get("signature")
    if incoming_sig:
        expected = digest(secret, ":".join(signed_value(k, data.get(k)) for k in fields))
        if not hmac.compare_digest(expected, incoming_sig):
            raise ValueError("invalid checkout signature")
    elif path == INIT or data.get("paymentStatus") == "SUCCESS":
        raise ValueError("missing checkout signature")
    if data.get("conversationId") != body["conversationId"]:
        raise ValueError("conversationId mismatch")
    return data


def valid_page(url):
    u = urlparse(url)
    return (u.scheme == "https" and u.hostname and u.hostname.endswith(".iyzipay.com")
            and not u.username and not u.password and u.port in (443, None))


def payment_state(row, data):
    if row["token"] != data.get("token") or data.get("conversationId") != row["id"]:
        raise ValueError("payment mismatch")
    status = data.get("paymentStatus")
    if status in (None, "", "INIT", "INIT_THREEDS", "CALLBACK_THREEDS"):
        return "pending"
    if status == "FAILURE" or data.get("fraudStatus") == -1:
        return "failed"
    if (data.get("basketId") != row["id"] or data.get("currency") != "TRY"
            or any(data.get(k) is None or Decimal(str(data[k])) != Decimal(str(row["amount"])) for k in ("price", "paidPrice"))):
        raise ValueError("payment mismatch")
    if (status == "SUCCESS" and type(data.get("fraudStatus")) is int
            and data["fraudStatus"] == 1 and data.get("paymentId")):
        return "paid"
    return "review"


def delivery(body):
    fields = {"name": (3, 100), "address": (10, 400), "city": (2, 60), "phone": (10, 24)}
    result = {}
    for key, (lo, hi) in fields.items():
        value = body.get(key)
        if not isinstance(value, str) or not lo <= len(value.strip()) <= hi:
            abort(400)
        result[key] = value.strip()
    phone = re.sub(r"[ ().-]", "", result["phone"])
    if not re.fullmatch(r"(?:[+]90|90|0)?5[0-9]{9}", phone) or len(result["name"].split()) < 2:
        abort(400)
    result["phone"] = "+90" + phone[-10:]
    return result


def quote(db, items):
    if not isinstance(items, list) or not 1 <= len(items) <= 100:
        abort(400)
    counts = {}
    for item in items:
        if not isinstance(item, dict):
            abort(400)
        pid, qty = item.get("product_id"), item.get("qty")
        if type(pid) is not int or pid <= 0 or pid in counts or type(qty) is not int or not 1 <= qty <= 999:
            abort(400)
        counts[pid] = qty
    products = db.table("products").select("id,name,price").in_("id", list(counts)).execute().data
    catalog = {p["id"]: p for p in products}
    lines = []
    cents = 0
    for pid, qty in counts.items():
        p = catalog.get(pid)
        if not p or not p.get("name"):
            abort(409)
        raw = str(p["price"]).replace("₺", "").replace(" ", "").strip()
        if re.fullmatch(r"[0-9]{1,3}(?:[.][0-9]{3})+,[0-9]{1,2}", raw):
            raw = raw.replace(".", "")
        if not re.fullmatch(r"[0-9]{1,8}(?:[.,][0-9]{1,2})?", raw):
            abort(409)
        unit = int(Decimal(raw.replace(",", ".")) * 100)
        if unit <= 0:
            abort(409)
        cents += unit * qty
        lines.append(dict(product_id=pid, name=p["name"], qty=qty, unit_price=unit/100, line_total=unit*qty/100))
    return lines, cents


def register(app, get_student, get_db, can_price, notify, order_number):
    api = Blueprint("checkout", __name__, url_prefix="/api/checkout")

    @api.after_request
    def private(resp):
        resp.headers["Cache-Control"] = "private, no-store"
        return resp

    def account():
        if not current_app.secret_key or current_app.secret_key == "dev-secret-key":
            abort(503)
        if session.get("guest") or not session.get("student_id"):
            abort(401)
        user = get_student()
        if not user or user.get("role") == "guest":
            abort(401)
        return user

    def body():
        data = request.get_json()
        if not isinstance(data, dict):
            abort(400)
        return data

    def find(table, **filters):
        q = get_db().table(table).select("*")
        for key, val in filters.items():
            q = q.eq(key, val)
        return next(iter(q.limit(1).execute().data), None)

    def present(row):
        state = row["state"]
        return dict(id=row["id"], state=state, mode=row["mode"], amount=row["amount"],
                    items=row["items"], delivery=row["delivery"], url=row["page_url"] if state == "pending" else None,
                    reference=(order_number(row["order_id"]) if row["mode"] == "live"
                               else row["order_id"]) if state == "paid" else None)

    @api.get("")
    def settings():
        user = account()
        saved = find("expert_delivery", student_id=user["id"])
        cfg = config()
        mode = cfg[0] if cfg and can_price(user) else "off"
        pending = get_db().table(TABLE).select("*").eq("student_id", user["id"]).eq(
            "mode", mode).in_("state", ACTIVE + ["paid"]).is_("acknowledged_at", "null").limit(1).execute().data
        return jsonify(mode=mode, pending=present(pending[0]) if pending else None,
                       delivery=saved["delivery"] if saved else {
                           "name": user.get("name") or "", "phone": user.get("phone") or "",
                           "address": user.get("address") or user.get("adres") or "",
                           "city": user.get("city") or ""})

    @api.post("/delivery")
    def save_delivery():
        user = account()
        address = delivery(body())
        get_db().table("expert_delivery").upsert({"student_id": user["id"], "delivery": address}).execute()
        return jsonify(address)

    @api.route("/preferences", methods=["GET", "POST"])
    def preferences():
        user = account()
        table = "expert_campaign_choices"
        row = find(table, student_id=user["id"]) or {}
        phone = user.get("phone") or ""
        if request.method == "POST":
            data = body()
            channel, enabled = data.get("channel"), data.get("enabled")
            if channel not in ("push", "whatsapp") or type(enabled) is not bool:
                abort(400)
            patch = {"student_id": user["id"], channel: enabled, "notice_version": "2026-12-v1",
                     "updated_at": datetime.now(timezone.utc).isoformat()}
            if channel == "push":
                token = data.get("token") or ""
                if enabled and (not isinstance(token, str) or not re.fullmatch(r"Expo(?:nent)?PushToken\[[A-Za-z0-9_-]{8,150}\]", token)):
                    abort(400)
                patch["push_token"] = token if enabled else None
            else:
                if enabled and not phone:
                    abort(400)
                patch["phone"] = phone if enabled else None
            row = get_db().table(table).upsert(patch).execute().data[0]
        return jsonify(push=bool(row.get("push")), whatsapp=bool(row.get("whatsapp") and phone == row.get("phone")))

    def quotes():
        return URLSafeTimedSerializer(current_app.secret_key, salt="expert-checkout-v1")

    def fingerprint(user, mode, lines):
        return hashlib.sha256(json.dumps([user["id"], mode, lines], sort_keys=True).encode()).hexdigest()

    @api.post("/quote")
    def get_quote():
        user = account()
        if not can_price(user):
            abort(403)
        items, cents = quote(get_db(), body().get("items"))
        cfg = config()
        attempt = quotes().dumps([str(uuid4()), fingerprint(user, cfg[0], items)]) if cfg else None
        return jsonify(items=items, cents=cents, shipping=0, currency="TRY", attempt=attempt)

    @api.post("/start")
    def start():
        user, db, cfg = account(), get_db(), config()
        if not cfg or not can_price(user):
            abort(403)
        data = body()
        address = delivery(data)
        lines, cents = quote(db, data.get("items"))
        if data.get("cents") != cents:
            abort(409)
        identity = data.get("identity") if cfg[0] == "live" else "11111111111"
        if not isinstance(identity, str) or not re.fullmatch(r"[1-9][0-9]{10}", identity):
            abort(400)
        # Keep genuine contact information out of sandbox requests.
        sandbox = cfg[0] == "sandbox"
        if sandbox:
            address = dict(name="Demo Tester", city="Istanbul", address="Test Mahallesi No 1",
                           phone="+905350000000")
        email = "test@example.com" if sandbox else (user.get("email") or "").strip()
        if not re.fullmatch(r"[^@\s]+@[^@\s]+[.][^@\s]+", email):
            abort(400)
        # A repeated request reuses the primary key even after the original order settles.
        try:
            ref, expected = quotes().loads(data.get("attempt") or "", max_age=900)
        except (BadData, TypeError, ValueError):
            abort(409)
        if expected != fingerprint(user, cfg[0], lines):
            abort(409)
        total = f"{Decimal(cents)/100:.2f}"
        name, surname = address["name"].rsplit(None, 1)
        shipping = {"address": address["address"], "city": address["city"], "country": "Turkey",
                    "contactName": address["name"]}
        callback = os.getenv("IYZICO_CALLBACK_BASE", "https://experts.shiningbrowsacademy.com").rstrip("/")
        if not callback.startswith("https://"):
            abort(503)
        payload = {
            "locale": "tr", "conversationId": ref, "basketId": ref, "currency": "TRY",
            "price": total, "paidPrice": total, "paymentGroup": "PRODUCT", "enabledInstallments": [1],
            "callbackUrl": callback + "/api/checkout/callback/" + ref,
            "shippingAddress": shipping, "billingAddress": shipping,
            "buyer": {"id": "sandbox" if sandbox else str(user["id"]), "name": name, "surname": surname, "email": email,
                      "identityNumber": identity, "registrationAddress": address["address"],
                      "city": address["city"], "country": "Turkey", "gsmNumber": address["phone"],
                      "ip": "127.0.0.1" if sandbox else request.remote_addr},
            "basketItems": [{"id": str(p["product_id"]), "name": f'{p["qty"]} × {p["name"]}',
                             "itemType": "PHYSICAL", "category1": "Kozmetik",
                             "price": f'{p["line_total"]:.2f}'} for p in lines]
        }
        try:
            db.table(TABLE).insert({"id": ref, "student_id": user["id"], "mode": cfg[0],
                                    "delivery": address, "amount": total, "items": lines}).execute()
        except Exception as exc:
            if getattr(exc, "code", None) == "23505":
                abort(409)
            abort(503)
        try:
            reply = provider(cfg, INIT, payload)
            url = reply["paymentPageUrl"]
            if not valid_page(url) or not reply["token"]:
                raise ValueError
            row = db.table(TABLE).update({"token": reply["token"], "page_url": url, "state": "pending"}).eq(
                "id", ref).eq("state", "starting").execute().data[0]
        except Exception:
            db.table(TABLE).update({"state": "failed"}).eq("id", ref).eq("state", "starting").execute()
            abort(502)
        return jsonify(present(row))

    def reconcile(row):
        if row["state"] in ("paid", "failed", "expired"):
            return row
        cfg = config()
        if not cfg or row["mode"] != cfg[0]:
            abort(503)
        db = get_db()
        age = datetime.now(timezone.utc) - datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
        if row["token"]:
            try:
                result = provider(cfg, DETAIL, {"locale": "tr", "conversationId": row["id"], "token": row["token"]})
                if result.get("status") == "no_payment":
                    # iyzico confirmed no payment exists for this token (5122/5115).
                    # Tokens expire after ~25-30 min; expire stale ones so the user isn't stuck.
                    state = "expired" if age > timedelta(minutes=25) else "pending"
                else:
                    state = payment_state(row, result)
            except (httpx.HTTPError, ValueError, KeyError, TypeError, ArithmeticError) as exc:
                app.logger.warning("Checkout reconcile unverified for %s: %s", row["id"], exc)
                # A timeout or invalid signature cannot prove that no charge took place.
                latest = find(TABLE, id=row["id"])
                if latest and latest["state"] in ACTIVE:
                    latest["unverified"] = True
                return latest or {**row, "unverified": True}
            if state == "pending" and row["state"] == "review":
                return row
            if state == "paid":
                ref = db.rpc("complete_expert_payment", {"p_id": row["id"], "p_payment": str(result["paymentId"]),
                             "p_amount": row["amount"], "p_mode": cfg[0]}).execute().data
                if ref and cfg[0] == "live":
                    try:
                        user = find("shining_brows_student_database", id=row["student_id"])
                        user.update(row["delivery"], paid_delivery=row["delivery"])
                        notify(ref, user, row["items"], float(row["amount"]), sum(x["qty"] for x in row["items"]))
                    except Exception:
                        app.logger.warning("Paid order receipt unavailable")
                return find(TABLE, id=row["id"])
        elif age > timedelta(minutes=2):
            state = "expired"
        else:
            return row
        db.table(TABLE).update({"state": state}).eq("id", row["id"]).eq("state", row["state"]).execute()
        return find(TABLE, id=row["id"])

    @api.post("/callback/<uuid:ref>")
    def callback(ref):
        row = find(TABLE, id=str(ref))
        if not row or not row["token"] or not hmac.compare_digest(row["token"].encode(), request.form.get("token","").encode()):
            abort(400)
        updated = reconcile(row)
        text = {"paid": "Ödeme onaylandı.", "failed": "Ödeme tamamlanamadı."}.get(
            updated["state"], "Ödeme kontrol ediliyor.")
        return ('<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
                '<main style="font:17px system-ui;padding:48px 24px;text-align:center"><h2>Shining Brows</h2>'
                f'<p>{text}</p>Bu pencereyi kapatıp uygulamaya dönebilirsin.</main>')

    @api.post("/status/<uuid:ref>")
    def status(ref):
        user = account()
        row = find(TABLE, id=str(ref), student_id=user["id"])
        if not row:
            abort(404)
        updated = reconcile(row)
        if updated.get("unverified"):
            abort(503)
        return jsonify(present(updated))

    @api.post("/acknowledge/<uuid:ref>")
    def acknowledge(ref):
        user = account()
        result = get_db().table(TABLE).update({"acknowledged_at": datetime.now(timezone.utc).isoformat()}).eq(
            "id", str(ref)).eq("student_id", user["id"]).eq("state", "paid").execute()
        if not result.data:
            abort(404)
        return jsonify(ok=True)

    app.register_blueprint(api)
