"""Hosted checkout. Only server-verified, approved payments can create orders."""
import anniversary
from billing import parse_billing
import rewards
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from urllib.parse import urlparse
from uuid import UUID, uuid4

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
    if status in ("INIT_THREEDS", "CALLBACK_THREEDS"):
        return "review"
    if status in (None, "", "INIT"):
        return "review" if data.get("paymentId") or data.get("fraudStatus") == -1 else "pending"
    if status == "FAILURE" or data.get("fraudStatus") == -1:
        return "failed"
    if (data.get("basketId") != row["id"] or data.get("currency") != "TRY"
            or any(data.get(k) is None or Decimal(str(data[k])) != Decimal(str(row["amount"])) for k in ("price", "paidPrice"))):
        raise ValueError("payment mismatch")
    if (status == "SUCCESS" and type(data.get("fraudStatus")) is int
            and data["fraudStatus"] == 1 and data.get("paymentId")):
        return "paid"
    return "review"


def verification_update(row, result, state, now):
    """Keep the active checkout until the provider confirms a final result."""
    if state == "paid":
        return {}
    review = {"state": "review", "decline_seen_at": None, "decline_payment_id": None}
    if state == "failed":
        # The callback is a timing signal only. The authenticated DETAIL response
        # must independently show the same signed decline twice after the return.
        pid = result.get("paymentId")
        if not (row.get("callback_seen_at") and result.get("signature") and pid
                and result.get("price") is not None and result.get("paidPrice") is not None
                and all(signed_value(k, result[k]) == signed_value(k, row["amount"])
                        for k in ("price", "paidPrice"))
                and result.get("basketId") == row["id"] and result.get("currency") == "TRY"
                and result.get("paymentStatus") == "FAILURE"):
            return review
        first = row.get("decline_seen_at")
        if first and row.get("decline_payment_id") == str(pid):
            if now - datetime.fromisoformat(first.replace("Z", "+00:00")) >= timedelta(seconds=90):
                return {"state": "failed", "page_url": None}
            return {"state": "review"}
        return {"state": "review", "decline_seen_at": now.isoformat(), "decline_payment_id": str(pid)}
    if state == "review" or row["state"] == "review" or row.get("callback_seen_at"):
        return review
    return {"state": state}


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


EXPO_PUSH_URL = "https://exp.host/--/api/v2/push/send"
EXPO_TOKEN_RE = re.compile(r"Expo(?:nent)?PushToken\[[A-Za-z0-9_-]{8,150}\]")
PROMO_CODE_RE = re.compile(r"[A-Z0-9_-]{3,32}")


def normalize_promo(raw):
    if raw is None:
        return ""
    if not isinstance(raw, str):
        return None
    return raw.strip().upper()


def apply_promo(db, subtotal_cents, raw_code):
    code = normalize_promo(raw_code)
    if code == "":
        return None, 0, None
    if code is None or not PROMO_CODE_RE.fullmatch(code):
        return None, 0, "Geçersiz promosyon kodu."
    try:
        rows = db.table("promo_codes").select("*").eq("code", code).eq("active", True).limit(1).execute().data
    except Exception:
        return None, 0, "Promosyon kodu şu an doğrulanamıyor."
    row = next(iter(rows), None)
    if not row:
        return None, 0, "Promosyon kodu geçersiz veya aktif değil."
    expires_at = row.get("expires_at")
    if expires_at:
        try:
            exp = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            if exp <= datetime.now(timezone.utc):
                return None, 0, "Bu promosyon kodunun süresi dolmuş."
        except ValueError:
            pass
    max_uses = row.get("max_uses")
    uses_count = int(row.get("uses_count") or 0)
    if max_uses is not None and uses_count >= int(max_uses):
        return None, 0, "Bu promosyon kodu kullanım limitine ulaşmış."
    min_cents = int(Decimal(str(row.get("min_order_amount") or 0)) * 100)
    if subtotal_cents < min_cents:
        min_tl = f"{Decimal(min_cents) / 100:,.0f}".replace(",", ".")
        return None, 0, f"Bu kod en az {min_tl} ₺ siparişlerde geçerlidir."
    dtype = row.get("discount_type")
    dval = Decimal(str(row.get("discount_value") or 0))
    if dtype == "percent":
        discount_cents = int((Decimal(subtotal_cents) * dval / Decimal(100)).to_integral_value())
    elif dtype == "fixed":
        discount_cents = int(dval * 100)
    else:
        return None, 0, "Geçersiz promosyon kodu."
    # iyzico requires paidPrice >= 1.00 TRY (100 cents) and positive line items
    min_total = max(100, len(rows))
    discount_cents = min(discount_cents, max(0, subtotal_cents - min_total))
    if discount_cents <= 0:
        return None, 0, "Bu sipariş için indirim uygulanamadı."
    return code, discount_cents, None


def best_offer(db, user, subtotal, raw_code):
    code, amount, error = apply_promo(db, subtotal, raw_code)
    if error:
        return None, 0, error
    automatic = anniversary.savings(subtotal, anniversary.rate(db, user))
    if automatic >= amount:
        return None, automatic, None
    return code, amount, None


def discount_lines(lines, subtotal_cents, discount_cents):
    if discount_cents <= 0 or subtotal_cents <= 0 or not lines:
        return lines
    orig = [int(round(line["line_total"] * 100)) for line in lines]
    # Keep at least 1 cent per basket item for iyzico
    max_deductible = sum(max(0, c - 1) for c in orig)
    target = min(discount_cents, max_deductible)
    shares = [min(max(0, c - 1), (target * c) // subtotal_cents) for c in orig]
    rem = target - sum(shares)
    if rem > 0:
        order = sorted(range(len(orig)), key=lambda i: orig[i] - shares[i], reverse=True)
        for idx in order:
            if rem <= 0:
                break
            headroom = (orig[idx] - 1) - shares[idx]
            if headroom > 0:
                add = min(rem, headroom)
                shares[idx] += add
                rem -= add
    out = []
    for line, c, s in zip(lines, orig, shares):
        new_cents = c - s
        out.append({**line, "line_total": new_cents / 100,
                    "unit_price": round(new_cents / 100 / line["qty"], 2)})
    return out


def send_expo_push(tokens, title, body_text, extra_data=None):
    sent = 0
    failed = 0
    invalid_tokens = []
    for i in range(0, len(tokens), 100):
        batch = tokens[i:i + 100]
        messages = [
            {
                "to": tok,
                "sound": "default",
                "title": title,
                "body": body_text,
                **({"data": extra_data} if extra_data else {}),
            }
            for tok in batch
        ]
        res = httpx.post(
            EXPO_PUSH_URL,
            json=messages,
            headers={"Accept": "application/json", "Content-Type": "application/json"},
            timeout=15,
        )
        res.raise_for_status()
        payload = res.json()
        tickets = payload.get("data") if isinstance(payload, dict) else []
        for tok, ticket in zip(batch, tickets):
            if isinstance(ticket, dict) and ticket.get("status") == "ok":
                sent += 1
            else:
                failed += 1
                err = (ticket.get("details") or {}).get("error") if isinstance(ticket, dict) else None
                if err == "DeviceNotRegistered":
                    invalid_tokens.append(tok)
    return sent, failed, invalid_tokens


def whatsapp_config():
    sid, token, sender, template = (os.getenv(k, "").strip() for k in (
        "TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_WHATSAPP_NUMBER", "TWILIO_WHATSAPP_TEMPLATE_SID"))
    if not (sid and token and sender and template):
        return None
    return sid, token, "whatsapp:" + sender.removeprefix("whatsapp:"), template


def whatsapp_phone(raw):
    """E.164 number, or None when it is not safe to message."""
    n = re.sub(r"[\s().\-–‑]", "", str(raw or ""))
    if n.startswith("00"):
        n = "+" + n[2:]
    if re.fullmatch(r"(?:\+?90|0)?5\d{9}", n):
        n = "+90" + n[-10:]
    return n if re.fullmatch(r"\+[1-9]\d{7,14}", n) else None


def whatsapp_consents(db, students):
    """{student id: number}. Same rule as the app's switch: changing the saved phone withdraws consent."""
    rows = db.table("expert_campaign_choices").select("student_id,phone").eq("whatsapp", True).execute().data or []
    current = {str(s.get("id")): s.get("phone") for s in students}
    out = {}
    for r in rows:
        sid, phone = str(r.get("student_id")), r.get("phone")
        number = whatsapp_phone(phone) if phone and phone == current.get(sid) else None
        if number:
            out[sid] = number
    return out


def send_whatsapp(cfg, recipients, message):
    """recipients: [(number, first name)]. Returns (accepted by Twilio, failed). Never retries: that could message twice."""
    sid, token, sender, template = cfg

    def one(client, number, name):
        try:
            res = client.post(
                f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json",
                data={"From": sender, "To": "whatsapp:" + number, "ContentSid": template,
                      "ContentVariables": json.dumps({"1": name, "2": message}, ensure_ascii=False)},
            )
            if res.is_success:
                return True
            try:
                code = res.json().get("code")
            except ValueError:
                code = None
            log.warning("WhatsApp send rejected: HTTP %s, Twilio code %s", res.status_code, code)
        except httpx.HTTPError as exc:
            log.warning("WhatsApp send failed: %s", type(exc).__name__)
        return False

    log = current_app.logger
    # ponytail: sent inside the request; move to a job queue if opted-in experts reach several hundred (30 s gunicorn limit)
    with httpx.Client(auth=(sid, token), timeout=10) as client, ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda r: one(client, *r), recipients))
    return sum(results), len(results) - sum(results)


def parse_requested_points(raw):
    if raw in (None, "", 0, "0"):
        return 0
    if isinstance(raw, bool):
        abort(400)
    if isinstance(raw, int):
        val = raw
    elif isinstance(raw, str) and raw.strip().isdigit():
        val = int(raw.strip())
    else:
        abort(400)
    if val < 0 or val > 10_000_000:
        abort(400)
    return val


def compute_points_plan(discounted_cents, line_count, balance, requested_points):
    """Apply whole-point Velora balance (1 Puan = 1 TRY) after offer discounts.

    Enforces iyzico's minimum 1.00 TRY / 0.01-per-line floor for partial card
    payments, while allowing ceil(total) points to pay 100% with 0.00 TRY card.
    """
    safe_balance = max(0, int(balance or 0))
    full_points = (discounted_cents + 99) // 100 if discounted_cents > 0 else 0
    min_card_cents = max(100, max(1, int(line_count)))
    max_partial_points = max(0, (discounted_cents - min_card_cents) // 100)
    can_pay_full = full_points > 0 and safe_balance >= full_points
    max_usable_points = full_points if can_pay_full else min(safe_balance, max_partial_points)

    plan = {
        "points_used": 0,
        "points_discount_cents": 0,
        "card_cents": discounted_cents,
        "full_points": full_points,
        "max_partial_points": max_partial_points,
        "max_usable_points": max_usable_points,
        "can_pay_full": can_pay_full,
        "error": None,
    }
    if requested_points <= 0:
        return plan
    if requested_points > safe_balance:
        plan["error"] = "Yeterli ödül puanın yok."
        return plan
    if full_points > 0 and requested_points >= full_points:
        if safe_balance < full_points:
            plan["error"] = "Yeterli ödül puanın yok."
            return plan
        plan["points_used"] = full_points
        plan["points_discount_cents"] = discounted_cents
        plan["card_cents"] = 0
        return plan

    pts_cents = requested_points * 100
    card_cents = discounted_cents - pts_cents
    if card_cents < min_card_cents:
        plan["error"] = (
            "Kartla ödenecek tutar en az ₺1,00 olmalıdır. "
            "Puan miktarını azaltabilir veya kalan tutarı puanla tamamlayabilirsin."
        )
        return plan
    plan["points_used"] = requested_points
    plan["points_discount_cents"] = pts_cents
    plan["card_cents"] = card_cents
    return plan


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
        if row.get("released_at") and state == "pending":
            state = "released"
        points_used = int(row.get("points_used") or 0)
        points_discount = float(row.get("points_discount") or 0)
        return dict(
            id=row["id"],
            state=state,
            mode=row["mode"],
            amount=row["amount"],
            points_used=points_used,
            points_discount=points_discount,
            points_state=row.get("points_state") or "none",
            items=row["items"],
            delivery={k: v for k, v in row["delivery"].items() if k != "billing"},
            url=row["page_url"] if state == "pending" else None,
            reference=(order_number(row["order_id"]) if row["mode"] == "live"
                       else row["order_id"]) if state == "paid" else None,
        )

    def fetch_rewards_summary(db, user):
        """Non-blocking balance lookup for checkout setup; never fails card checkout."""
        try:
            info = rewards.resolve_verified_account(db, user["id"])
        except Exception:
            app.logger.warning("Checkout rewards lookup unavailable")
            return {"available": False, "linked": False, "balance": None}
        if not info:
            return {"available": True, "linked": False, "balance": 0}
        return {"available": True, "linked": True, "balance": info["balance"]}

    def sync_row_points(db, row, target_state, order_ref=None):
        """Commit or release held Velora points for live checkouts (idempotent)."""
        points_used = int(row.get("points_used") or 0)
        if row.get("mode") != "live" or points_used <= 0:
            return
        points_state = row.get("points_state") or "none"
        client_id = row.get("reward_client_id")
        if target_state == "paid":
            if points_state == "committed" or not client_id:
                return
            try:
                res = rewards.commit_points(client_id, row["id"], points_used, order_ref)
                if res.get("ok"):
                    db.table(TABLE).update({"points_state": "committed"}).eq("id", row["id"]).execute()
                else:
                    app.logger.warning("Velora points commit rejected for %s: %s", row["id"], res.get("status"))
            except Exception:
                app.logger.warning("Velora points commit unavailable for %s", row["id"])
        elif target_state in ("failed", "expired", "released"):
            if points_state != "held":
                return
            try:
                res = rewards.release_points(row["id"])
                if res.get("ok"):
                    db.table(TABLE).update({"points_state": "released"}).eq("id", row["id"]).execute()
                else:
                    app.logger.warning("Velora points release rejected for %s: %s", row["id"], res.get("status"))
            except Exception:
                app.logger.warning("Velora points release unavailable for %s", row["id"])

    @api.get("")
    def settings():
        user = account()
        db = get_db()
        saved = find("expert_delivery", student_id=user["id"])
        cfg = config()
        mode = cfg[0] if cfg and can_price(user) else "off"
        pending = db.table(TABLE).select("*").eq("student_id", user["id"]).eq(
            "mode", mode).in_("state", ACTIVE + ["paid"]).is_("acknowledged_at", "null").is_("released_at", "null").limit(1).execute().data
        rewards_summary = fetch_rewards_summary(db, user) if mode in ("live", "sandbox") else {"available": False, "linked": False, "balance": None}
        return jsonify(
            mode=mode,
            pending=present(pending[0]) if pending else None,
            rewards=rewards_summary,
            delivery=saved["delivery"] if saved else {
                "name": user.get("name") or "", "phone": user.get("phone") or "",
                "address": user.get("address") or user.get("adres") or "",
                "city": user.get("city") or "",
            },
        )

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

    def fingerprint(user, mode, lines, promo_code=None, points_used=0):
        parts = [user["id"], mode, lines]
        if promo_code:
            parts.append(promo_code)
        if points_used:
            parts.append({"points": int(points_used)})
        return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()

    @api.post("/quote")
    def get_quote():
        user = account()
        if not can_price(user):
            abort(403)
        data = body()
        db = get_db()
        requested_points = parse_requested_points(data.get("points"))
        items, subtotal_cents = quote(db, data.get("items"))
        promo_code, discount_cents, promo_error = best_offer(db, user, subtotal_cents, data.get("promo_code"))
        if promo_error:
            return jsonify(error=promo_error), 400
        discounted_cents = subtotal_cents - discount_cents

        rewards_available = True
        balance = 0
        if requested_points > 0:
            try:
                info = rewards.resolve_verified_account(db, user["id"])
            except Exception:
                return jsonify(error="Ödül puanları şu an doğrulanamıyor. Puan kullanmadan devam edebilir veya birazdan tekrar deneyebilirsin."), 503
            if not info:
                return jsonify(error="Ödül puanı hesabın henüz doğrulanmamış."), 400
            balance = info["balance"]

        plan = compute_points_plan(discounted_cents, len(items), balance, requested_points)
        if plan["error"]:
            return jsonify(error=plan["error"]), 400

        points_used = plan["points_used"]
        points_discount_cents = plan["points_discount_cents"]
        card_cents = plan["card_cents"]

        if card_cents > 0:
            final_items = discount_lines(items, subtotal_cents, discount_cents + points_discount_cents)
        else:
            final_items = discount_lines(items, subtotal_cents, discount_cents)

        cfg = config()
        attempt = (
            quotes().dumps([str(uuid4()), fingerprint(user, cfg[0], final_items, promo_code, points_used)])
            if cfg
            else None
        )
        return jsonify(
            items=final_items,
            subtotal_cents=subtotal_cents,
            discount_cents=discount_cents,
            promo_code=promo_code,
            points_used=points_used,
            points_discount_cents=points_discount_cents,
            full_points=plan["full_points"],
            max_partial_points=plan["max_partial_points"],
            max_usable_points=plan["max_usable_points"],
            can_pay_full=plan["can_pay_full"],
            rewards_available=rewards_available,
            rewards_balance=balance if requested_points > 0 else None,
            cents=card_cents,
            shipping=0,
            currency="TRY",
            attempt=attempt,
        )

    @api.post("/start")
    def start():
        user, db, cfg = account(), get_db(), config()
        if not cfg or not can_price(user):
            abort(403)
        data = body()
        address = delivery(data)
        billing = parse_billing(data.get("billing"))
        requested_points = parse_requested_points(data.get("points"))
        raw_lines, subtotal_cents = quote(db, data.get("items"))
        promo_code, discount_cents, promo_error = best_offer(db, user, subtotal_cents, data.get("promo_code"))
        if promo_error:
            return jsonify(error=promo_error), 409
        discounted_cents = subtotal_cents - discount_cents

        reward_client_id = None
        balance = 0
        if requested_points > 0:
            try:
                info = rewards.resolve_verified_account(db, user["id"])
            except Exception:
                return jsonify(error="Ödül puanları şu an doğrulanamıyor. Puan kullanmadan devam edebilirsin."), 503
            if not info:
                return jsonify(error="Ödül puanı hesabın doğrulanamadı."), 409
            reward_client_id = info["client_id"]
            balance = info["balance"]

        plan = compute_points_plan(discounted_cents, len(raw_lines), balance, requested_points)
        if plan["error"]:
            return jsonify(error=plan["error"]), 409

        points_used = plan["points_used"]
        points_discount_cents = plan["points_discount_cents"]
        cents = plan["card_cents"]
        lines = (
            discount_lines(raw_lines, subtotal_cents, discount_cents + points_discount_cents)
            if cents > 0
            else discount_lines(raw_lines, subtotal_cents, discount_cents)
        )
        if data.get("cents") != cents:
            abort(409)

        # Keep genuine contact information out of sandbox requests.
        sandbox = cfg[0] == "sandbox"
        if sandbox:
            billing = None
            address = dict(name="Demo Tester", city="Istanbul", address="Test Mahallesi No 1",
                           phone="+905350000000")
        email = "test@example.com" if sandbox else (user.get("email") or "").strip()
        if not re.fullmatch(r"[^@\s]+@[^@\s]+[.][^@\s]+", email):
            abort(400)

        # T.C. kimlik no is only required when iyzico card payment is used in live mode.
        if cents > 0:
            identity = data.get("identity") if cfg[0] == "live" else "11111111111"
            if not isinstance(identity, str) or not re.fullmatch(r"[1-9][0-9]{10}", identity):
                abort(400)
        else:
            identity = None

        # A repeated request reuses the primary key even after the original order settles.
        try:
            ref, expected = quotes().loads(data.get("attempt") or "", max_age=900)
        except (BadData, TypeError, ValueError):
            abort(409)
        if expected != fingerprint(user, cfg[0], lines, promo_code, points_used):
            abort(409)

        total = f"{Decimal(cents)/100:.2f}"
        if billing:
            # Immutable payment snapshot. Never mix this with the saved delivery profile.
            address = dict(address, billing=billing)

        insert_row = {
            "id": ref,
            "student_id": user["id"],
            "mode": cfg[0],
            "delivery": address,
            "amount": total,
            "items": lines,
        }
        if promo_code:
            insert_row["promo_code"] = promo_code
        if discount_cents:
            insert_row["discount_amount"] = f"{Decimal(discount_cents)/100:.2f}"
        if points_used > 0:
            insert_row["points_used"] = points_used
            insert_row["points_discount"] = f"{Decimal(points_discount_cents)/100:.2f}"
            insert_row["reward_client_id"] = reward_client_id
            insert_row["points_state"] = "none"

        try:
            db.table(TABLE).insert(insert_row).execute()
        except Exception as exc:
            if getattr(exc, "code", None) == "23505":
                abort(409)
            if promo_code and "promo_code" in str(exc):
                insert_row.pop("promo_code", None)
                insert_row.pop("discount_amount", None)
                try:
                    db.table(TABLE).insert(insert_row).execute()
                except Exception as exc2:
                    if getattr(exc2, "code", None) == "23505":
                        abort(409)
                    abort(503)
            else:
                abort(503)

        # ── Path A: 100% reward-points order (₺0 card, skips iyzico) ──────────
        if cents == 0 and points_used > 0:
            if not sandbox:
                try:
                    commit_res = rewards.commit_points(reward_client_id, ref, points_used, order_number(ref))
                except Exception:
                    db.table(TABLE).update({"state": "failed"}).eq("id", ref).eq("state", "starting").execute()
                    return jsonify(error="Ödül puanı servisi şu an yanıt vermiyor. Tekrar dene."), 503
                if not commit_res.get("ok"):
                    db.table(TABLE).update({"state": "failed"}).eq("id", ref).eq("state", "starting").execute()
                    return jsonify(error="Yeterli ödül puanın yok."), 409
                db.table(TABLE).update({"points_state": "committed"}).eq("id", ref).execute()

            order_ref = db.rpc(
                "complete_expert_payment",
                {"p_id": ref, "p_payment": "POINTS-" + ref[:8], "p_amount": "0.00", "p_mode": cfg[0]},
            ).execute().data
            if not order_ref:
                abort(503)
            if promo_code:
                try:
                    promo = find("promo_codes", code=promo_code)
                    if promo:
                        db.table("promo_codes").update(
                            {"uses_count": int(promo.get("uses_count") or 0) + 1}
                        ).eq("id", promo["id"]).execute()
                except Exception:
                    app.logger.warning("Could not increment promo usage for %s", promo_code)
            if not sandbox:
                try:
                    shipping = dict(address)
                    inv = shipping.pop("billing", None)
                    notify_user = dict(
                        user,
                        **shipping,
                        paid_delivery=shipping,
                        order_billing=inv,
                        order_points_used=points_used,
                        order_points_discount=points_discount_cents / 100,
                    )
                    sent = notify(order_ref, notify_user, lines, 0.0, sum(x["qty"] for x in lines))
                    if isinstance(sent, dict):
                        receipt = {k: bool((sent.get(k) or {}).get("ok")) for k in ("customer", "admin")}
                        db.table(TABLE).update({"receipt_result": receipt}).eq("id", ref).execute()
                except Exception:
                    app.logger.warning("Points order receipt unavailable for %s", ref)
            row = find(TABLE, id=ref)
            return jsonify(present(row))

        # ── Path B: Card or Split (Points + Card via iyzico) ──────────────────
        if points_used > 0 and not sandbox:
            try:
                hold_res = rewards.hold_points(reward_client_id, ref, points_used)
            except Exception:
                db.table(TABLE).update({"state": "failed"}).eq("id", ref).eq("state", "starting").execute()
                return jsonify(error="Ödül puanları şu an rezerve edilemedi. Puan kullanmadan devam edebilirsin."), 503
            if not hold_res.get("ok"):
                db.table(TABLE).update({"state": "failed"}).eq("id", ref).eq("state", "starting").execute()
                return jsonify(error="Yeterli ödül puanın yok."), 409
            db.table(TABLE).update({"points_state": "held"}).eq("id", ref).execute()

        shipping_clean = {k: v for k, v in address.items() if k != "billing"}
        name, surname = shipping_clean["name"].rsplit(None, 1)
        shipping = {"address": shipping_clean["address"], "city": shipping_clean["city"], "country": "Turkey",
                    "contactName": shipping_clean["name"]}
        invoice_address = shipping
        if billing:
            invoice_address = {"address": billing["address"] + ", " + billing["district"],
                               "city": billing["city"], "country": "Turkey", "contactName": billing["title"]}
        callback = os.getenv("IYZICO_CALLBACK_BASE", "https://experts.shiningbrowsacademy.com").rstrip("/")
        if not callback.startswith("https://"):
            if points_used > 0 and not sandbox:
                try:
                    rewards.release_points(ref)
                    db.table(TABLE).update({"points_state": "released", "state": "failed"}).eq("id", ref).execute()
                except Exception:
                    pass
            abort(503)
        payload = {
            "locale": "tr", "conversationId": ref, "basketId": ref, "currency": "TRY",
            "price": total, "paidPrice": total, "paymentGroup": "PRODUCT", "enabledInstallments": [1],
            "callbackUrl": callback + "/api/checkout/callback/" + ref,
            "shippingAddress": shipping, "billingAddress": invoice_address,
            "buyer": {"id": "sandbox" if sandbox else str(user["id"]), "name": name, "surname": surname, "email": email,
                      "identityNumber": identity, "registrationAddress": shipping_clean["address"],
                      "city": shipping_clean["city"], "country": "Turkey", "gsmNumber": shipping_clean["phone"],
                      "ip": "127.0.0.1" if sandbox else request.remote_addr},
            "basketItems": [{"id": str(p["product_id"]), "name": f'{p["qty"]} × {p["name"]}',
                             "itemType": "PHYSICAL", "category1": "Kozmetik",
                             "price": f'{p["line_total"]:.2f}'} for p in lines]
        }
        try:
            reply = provider(cfg, INIT, payload)
            url = reply["paymentPageUrl"]
            if not valid_page(url) or not reply["token"]:
                raise ValueError
            row = db.table(TABLE).update({"token": reply["token"], "page_url": url, "state": "pending"}).eq(
                "id", ref).eq("state", "starting").execute().data[0]
        except Exception:
            db.table(TABLE).update({"state": "failed"}).eq("id", ref).eq("state", "starting").execute()
            if points_used > 0 and not sandbox:
                try:
                    res = rewards.release_points(ref)
                    if res.get("ok"):
                        db.table(TABLE).update({"points_state": "released"}).eq("id", ref).execute()
                except Exception:
                    app.logger.warning("Could not release held points after init failure for %s", ref)
            abort(502)
        return jsonify(present(row))

    def reconcile(row, *, release=False):
        db = get_db()
        closed = row["state"] in ("failed", "expired")
        if row["state"] == "paid":
            sync_row_points(db, row, "paid", order_number(row["order_id"]) if row.get("order_id") else None)
            return row
        if closed and not row.get("token"):
            sync_row_points(db, row, row["state"])
            return row
        cfg = config()
        if not cfg or row["mode"] != cfg[0]:
            abort(503)
        age = datetime.now(timezone.utc) - datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
        if row["token"]:
            try:
                result = provider(cfg, DETAIL, {"locale": "tr", "conversationId": row["id"], "token": row["token"]})
                if result.get("status") == "no_payment":
                    # iyzico confirmed no payment exists for this token (5122/5115).
                    # Tokens expire after ~25-30 min; expire stale ones so the user isn't stuck.
                    state = "expired" if not row.get("released_at") and age > timedelta(minutes=25) else "pending"
                else:
                    state = payment_state(row, result)
            except (httpx.HTTPError, ValueError, KeyError, TypeError, ArithmeticError) as exc:
                app.logger.warning("Checkout reconcile unverified for %s: %s", row["id"], exc)
                # A timeout or invalid signature cannot prove that no charge took place.
                latest = find(TABLE, id=row["id"])
                if latest and latest["state"] != "paid":
                    latest["unverified"] = True
                return latest or {**row, "unverified": True}
            if state != row["state"] or closed:
                app.logger.info("Checkout %s %s -> provider %s, status=%s fraud=%s",
                                row["id"], row["state"], state, result.get("paymentStatus"), result.get("fraudStatus"))
            # A late success may settle a closed checkout. Never reopen its payment URL.
            if closed and state != "paid":
                sync_row_points(db, row, row["state"])
                return find(TABLE, id=row["id"]) or row
            changes = verification_update(row, result, state, datetime.now(timezone.utc))
            if changes:
                state = changes["state"]
            if release and row["state"] == "pending" and state == "pending":
                # Never detach an authorization, 3DS flow, or ambiguous result.
                if (result.get("paymentId") is not None or
                        result.get("paymentStatus") not in (None, "", "INIT") or
                        result.get("status") not in ("success", "no_payment") or
                        result.get("token") != row["token"] or result.get("conversationId") != row["id"]):
                    abort(409)
                claimed = (db.table(TABLE).update({"released_at": datetime.now(timezone.utc).isoformat(),
                                                    "page_url": None})
                           .eq("id", row["id"]).eq("student_id", row["student_id"])
                           .eq("state", "pending").is_("released_at", "null").execute().data)
                released_row = claimed[0] if claimed else find(TABLE, id=row["id"], student_id=row["student_id"])
                if released_row:
                    sync_row_points(db, released_row, "released")
                return released_row
            if state == "paid":
                ref = db.rpc("complete_expert_payment", {"p_id": row["id"], "p_payment": str(result["paymentId"]),
                             "p_amount": row["amount"], "p_mode": cfg[0]}).execute().data
                sync_row_points(db, row, "paid", order_number(ref) if ref else None)
                if ref and row.get("promo_code"):
                    try:
                        promo = find("promo_codes", code=row["promo_code"])
                        if promo:
                            db.table("promo_codes").update(
                                {"uses_count": int(promo.get("uses_count") or 0) + 1}
                            ).eq("id", promo["id"]).execute()
                    except Exception:
                        app.logger.warning("Could not increment promo usage for %s", row.get("promo_code"))
                if ref and cfg[0] == "live":
                    try:
                        user = find("shining_brows_student_database", id=row["student_id"])
                        shipping = dict(row["delivery"])
                        billing = shipping.pop("billing", None)
                        user = dict(
                            user,
                            **shipping,
                            paid_delivery=shipping,
                            order_billing=billing,
                            order_points_used=int(row.get("points_used") or 0),
                            order_points_discount=float(row.get("points_discount") or 0),
                        )
                        sent = notify(ref, user, row["items"], float(row["amount"]), sum(x["qty"] for x in row["items"]))
                        if isinstance(sent, dict):
                            receipt = {k: bool((sent.get(k) or {}).get("ok")) for k in ("customer", "admin")}
                            db.table(TABLE).update({"receipt_result": receipt}).eq("id", row["id"]).execute()
                    except Exception:
                        app.logger.warning("Paid order receipt unavailable for %s", row["id"])
                return find(TABLE, id=row["id"])
        elif age > timedelta(minutes=2):
            changes = {"state": "expired"}
        else:
            return row
        write = db.table(TABLE).update(changes).eq("id", row["id"]).eq("state", row["state"])
        if changes["state"] == "failed":
            write = write.eq("decline_seen_at", row["decline_seen_at"]).eq("decline_payment_id", row["decline_payment_id"])
        write.execute()
        if changes["state"] in ("failed", "expired"):
            sync_row_points(db, row, changes["state"])
        return find(TABLE, id=row["id"])

    @api.post("/reconcile")
    def scheduled_check():
        try:
            ticket = str(UUID(request.headers.get("X-Checkout-Ticket", "")))
        except ValueError:
            abort(403)
        db = get_db()
        ref = db.rpc("consume_checkout_ticket", {"p_ticket": ticket}).execute().data
        if not ref:
            abort(403)
        row = find(TABLE, id=ref)
        if not row or row["mode"] != "live" or not row.get("token"):
            abort(404)
        updated = reconcile(row)
        result = "unverified" if updated.get("unverified") else updated["state"]
        db.table(TABLE).update({"last_check_at": datetime.now(timezone.utc).isoformat(),
                                "last_check_result": result}).eq("id", ref).execute()
        if result == "unverified":
            abort(503)
        return "", 204

    @api.post("/callback/<uuid:ref>")
    def callback(ref):
        row = find(TABLE, id=str(ref))
        if not row or not row["token"] or not hmac.compare_digest(row["token"].encode(), request.form.get("token","").encode()):
            abort(400)
        if row["state"] in ("pending", "review") and not row.get("callback_seen_at"):
            # Block resume/release even if the subsequent provider lookup times out.
            seen = datetime.now(timezone.utc).isoformat()
            get_db().table(TABLE).update({"callback_seen_at": seen, "state": "review"}).eq(
                "id", row["id"]).in_("state", ["pending", "review"]).is_("callback_seen_at", "null").execute()
            row = find(TABLE, id=row["id"])
        updated = reconcile(row)
        text = {"paid": "Ödeme onaylandı.", "failed": "Ödeme tamamlanamadı."}.get(
            updated["state"], "Ödemen kontrol ediliyor. Lütfen tekrar ödeme yapma.")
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

    @api.post("/release/<uuid:ref>")
    def release_checkout(ref):
        user = account()
        row = find(TABLE, id=str(ref), student_id=user["id"])
        if not row:
            abort(404)
        if row["state"] == "pending" and not row.get("released_at"):
            if not row.get("token"):
                abort(409)
            row = reconcile(row, release=True)
            if not row or row.get("unverified"):
                abort(503)
        return jsonify(present(row))

    @api.post("/acknowledge/<uuid:ref>")
    def acknowledge(ref):
        user = account()
        result = get_db().table(TABLE).update({"acknowledged_at": datetime.now(timezone.utc).isoformat()}).eq(
            "id", str(ref)).eq("student_id", user["id"]).eq("state", "paid").execute()
        if not result.data:
            abort(404)
        return jsonify(ok=True)

    app.register_blueprint(api)

    def require_admin():
        user = account()
        if user.get("role") not in ("admin", "master"):
            abort(403)
        return user

    @app.route("/api/promo-codes", methods=["GET", "POST"])
    def promo_codes_collection():
        require_admin()
        db = get_db()
        if request.method == "GET":
            try:
                rows = db.table("promo_codes").select("*").order("created_at", desc=True).execute().data
            except Exception:
                return jsonify([])
            return jsonify(rows or [])
        data = body()
        code = normalize_promo(data.get("code"))
        if not code or not PROMO_CODE_RE.fullmatch(code):
            return jsonify(error="Kod 3-32 karakter olmalı (harf, rakam, - veya _)."), 400
        dtype = data.get("discount_type")
        if dtype not in ("percent", "fixed"):
            return jsonify(error="İndirim türü 'percent' veya 'fixed' olmalı."), 400
        try:
            dval = Decimal(str(data.get("discount_value")))
        except Exception:
            return jsonify(error="Geçerli bir indirim değeri girin."), 400
        if dval <= 0 or (dtype == "percent" and dval > 90):
            return jsonify(error="Yüzde indirim 1-90 arasında, tutar 0'dan büyük olmalı."), 400
        try:
            min_order = Decimal(str(data.get("min_order_amount") or 0))
            if min_order < 0:
                raise ValueError
        except Exception:
            return jsonify(error="Geçerli bir minimum sipariş tutarı girin."), 400
        max_uses_raw = data.get("max_uses")
        max_uses = None
        if max_uses_raw not in (None, ""):
            try:
                max_uses = int(max_uses_raw)
                if max_uses <= 0:
                    raise ValueError
            except Exception:
                return jsonify(error="Kullanım limiti pozitif bir tam sayı olmalı."), 400
        expires_at = data.get("expires_at")
        if expires_at in (None, ""):
            expires_at = None
        elif not isinstance(expires_at, str):
            return jsonify(error="Geçersiz son kullanma tarihi."), 400
        row = {
            "code": code,
            "discount_type": dtype,
            "discount_value": float(dval),
            "min_order_amount": float(min_order),
            "max_uses": max_uses,
            "expires_at": expires_at,
            "active": bool(data.get("active", True)),
        }
        try:
            created = db.table("promo_codes").insert(row).execute().data[0]
        except Exception as exc:
            if getattr(exc, "code", None) == "23505" or "duplicate" in str(exc).lower():
                return jsonify(error="Bu promosyon kodu zaten mevcut."), 409
            return jsonify(error="Promosyon kodu kaydedilemedi."), 503
        return jsonify(created), 201

    @app.route("/api/promo-codes/<int:promo_id>", methods=["PATCH", "DELETE"])
    def promo_code_item(promo_id):
        require_admin()
        db = get_db()
        if request.method == "DELETE":
            db.table("promo_codes").delete().eq("id", promo_id).execute()
            return jsonify(ok=True)
        data = body()
        patch = {}
        if "active" in data:
            patch["active"] = bool(data["active"])
        if not patch:
            abort(400)
        res = db.table("promo_codes").update(patch).eq("id", promo_id).execute().data
        if not res:
            abort(404)
        return jsonify(res[0])

    @app.get("/api/admin/push/recipients")
    def admin_push_recipients():
        require_admin()
        db = get_db()
        try:
            students = (
                db.table("shining_brows_student_database")
                .select("id,name,email,phone,city,country,expert_status,role,avatar_url")
                .order("name", desc=False)
                .execute()
                .data
                or []
            )
        except Exception:
            students = (
                db.table("shining_brows_student_database")
                .select("id,name,email,phone,city,expert_status,role,avatar_url")
                .order("name", desc=False)
                .execute()
                .data
                or []
            )
        choices = (
            db.table("expert_campaign_choices")
            .select("student_id,push,push_token")
            .eq("push", True)
            .execute()
            .data
            or []
        )
        push_enabled_ids = {
            str(r.get("student_id"))
            for r in choices
            if isinstance(r.get("push_token"), str) and EXPO_TOKEN_RE.fullmatch(r.get("push_token"))
        }

        whatsapp_ids = whatsapp_consents(db, students)

        recipients = []
        statuses = set()
        cities = set()
        countries = set()
        for s in students:
            sid = s.get("id")
            if sid is None:
                continue
            status = str(s.get("expert_status") or "").strip()
            city = str(s.get("city") or "").strip()
            country = str(s.get("country") or "").strip().upper()
            if status:
                statuses.add(status)
            if city:
                cities.add(city)
            if country:
                countries.add(country)
            recipients.append(
                {
                    "id": sid,
                    "name": str(s.get("name") or s.get("email") or f"Uzman #{sid}").strip(),
                    "city": city,
                    "country": country,
                    "expert_status": status,
                    "role": str(s.get("role") or "student").strip(),
                    "push_enabled": str(sid) in push_enabled_ids,
                    "whatsapp_enabled": str(sid) in whatsapp_ids,
                }
            )
        push_count = sum(1 for r in recipients if r["push_enabled"])
        return jsonify(
            recipients=recipients,
            facets={
                "statuses": sorted(statuses),
                "cities": sorted(cities),
                "countries": sorted(countries),
            },
            summary={
                "total_experts": len(recipients),
                "push_enabled_count": push_count,
                "whatsapp_enabled_count": sum(1 for r in recipients if r["whatsapp_enabled"]),
                "whatsapp_ready": whatsapp_config() is not None,
            },
        )

    @app.route("/api/admin/push/audiences", methods=["GET", "POST"])
    def admin_push_audiences():
        admin_user = require_admin()
        db = get_db()
        if request.method == "GET":
            try:
                rows = (
                    db.table("push_audiences")
                    .select("id,name,student_ids,created_at")
                    .order("created_at", desc=True)
                    .execute()
                    .data
                    or []
                )
            except Exception:
                rows = []
            return jsonify(audiences=rows)

        data = body()
        name = (data.get("name") or "").strip() if isinstance(data.get("name"), str) else ""
        raw_ids = data.get("student_ids")
        if not 2 <= len(name) <= 60:
            return jsonify(error="Kitle adı 2-60 karakter olmalıdır."), 400
        if not isinstance(raw_ids, list):
            return jsonify(error="En az bir uzman seçmelisiniz."), 400
        clean_ids = []
        seen_ids = set()
        for item in raw_ids:
            sid = str(item).strip()
            if sid and sid not in seen_ids:
                seen_ids.add(sid)
                clean_ids.append(sid)
        if not clean_ids:
            return jsonify(error="En az bir uzman seçmelisiniz."), 400
        row = {
            "name": name,
            "student_ids": clean_ids,
            "created_by": admin_user.get("id") if isinstance(admin_user, dict) else None,
        }
        try:
            created = db.table("push_audiences").insert(row).execute().data[0]
        except Exception as exc:
            app.logger.warning("Push audience save failed: %s", exc)
            return jsonify(error="Kitle kaydedilemedi."), 503
        return jsonify(created), 201

    @app.delete("/api/admin/push/audiences/<int:audience_id>")
    def admin_push_audience_delete(audience_id):
        require_admin()
        db = get_db()
        try:
            db.table("push_audiences").delete().eq("id", audience_id).execute()
        except Exception as exc:
            app.logger.warning("Push audience delete failed: %s", exc)
            return jsonify(error="Kitle silinemedi."), 503
        return jsonify(ok=True)

    def targeted_ids(db, data):
        """Student ids picked by the admin, or None for everyone."""
        raw_student_ids = data.get("student_ids")
        filters = data.get("filters") if isinstance(data.get("filters"), dict) else None
        allowed_ids = None

        if isinstance(raw_student_ids, list):
            allowed_ids = {str(x).strip() for x in raw_student_ids if str(x).strip()}
        elif filters:
            country_filter = str(filters.get("country") or "").strip().upper()
            city_filter = str(filters.get("city") or "").strip().lower()
            status_filter = str(filters.get("expert_status") or "").strip().lower()
            if country_filter or city_filter or status_filter:
                try:
                    students = (
                        db.table("shining_brows_student_database")
                        .select("id,city,country,expert_status")
                        .execute()
                        .data
                        or []
                    )
                except Exception:
                    students = (
                        db.table("shining_brows_student_database")
                        .select("id,city,expert_status")
                        .execute()
                        .data
                        or []
                    )
                allowed_ids = set()
                for s in students:
                    sid = s.get("id")
                    if sid is None:
                        continue
                    s_country = str(s.get("country") or "").strip().upper()
                    s_city = str(s.get("city") or "").strip().lower()
                    s_status = str(s.get("expert_status") or "").strip().lower()
                    if country_filter == "TR" and s_country != "TR":
                        continue
                    if country_filter == "INTL" and s_country == "TR":
                        continue
                    if country_filter not in ("", "TR", "INTL") and s_country != country_filter:
                        continue
                    if city_filter and s_city != city_filter:
                        continue
                    if status_filter and s_status != status_filter:
                        continue
                    allowed_ids.add(str(sid))
        return allowed_ids

    @app.post("/api/admin/push")
    def admin_send_push():
        require_admin()
        data = body()
        title = (data.get("title") or "").strip() if isinstance(data.get("title"), str) else ""
        message = (data.get("body") or "").strip() if isinstance(data.get("body"), str) else ""
        promo_code = normalize_promo(data.get("promo_code")) or None
        if not 2 <= len(title) <= 80 or not 2 <= len(message) <= 240:
            return jsonify(error="Başlık (2-80) ve mesaj (2-240 karakter) zorunludur."), 400
        db = get_db()
        rows = db.table("expert_campaign_choices").select("student_id,push_token").eq("push", True).execute().data or []

        allowed_ids = targeted_ids(db, data)
        tokens = []
        seen = set()
        for r in rows:
            if allowed_ids is not None and str(r.get("student_id")) not in allowed_ids:
                continue
            tok = r.get("push_token")
            if isinstance(tok, str) and EXPO_TOKEN_RE.fullmatch(tok) and tok not in seen:
                seen.add(tok)
                tokens.append(tok)
        if not tokens:
            return jsonify(sent=0, failed=0, total_recipients=0)
        extra = {"promo_code": promo_code} if promo_code else None
        try:
            sent, failed, invalid_tokens = send_expo_push(tokens, title, message, extra)
        except Exception as exc:
            app.logger.warning("Expo push send failed: %s", exc)
            return jsonify(error="Bildirim servisi şu an yanıt vermiyor."), 502
        for bad_tok in invalid_tokens:
            try:
                db.table("expert_campaign_choices").update({"push": False, "push_token": None}).eq(
                    "push_token", bad_tok
                ).execute()
            except Exception:
                pass
        return jsonify(sent=sent, failed=failed, total_recipients=len(tokens))

    @app.post("/api/admin/whatsapp")
    def admin_send_whatsapp():
        require_admin()
        data = body()
        # Template variables may not contain line breaks.
        message = " ".join(data["body"].split()) if isinstance(data.get("body"), str) else ""
        promo_code = normalize_promo(data.get("promo_code")) or None
        if not 2 <= len(message) <= 240:
            return jsonify(error="Mesaj 2-240 karakter olmalıdır."), 400
        if promo_code:
            if not PROMO_CODE_RE.fullmatch(promo_code):
                return jsonify(error="Geçersiz promosyon kodu."), 400
            message += f" Promosyon kodun: {promo_code}"
        cfg = whatsapp_config()
        if not cfg:
            return jsonify(error="WhatsApp gönderimi henüz yapılandırılmadı."), 503
        db = get_db()
        students = db.table("shining_brows_student_database").select("id,name,phone").execute().data or []
        names = {str(s.get("id")): str(s.get("name") or "").split() for s in students}
        allowed_ids = targeted_ids(db, data)
        recipients = {}
        for sid, number in whatsapp_consents(db, students).items():
            if allowed_ids is None or sid in allowed_ids:
                recipients.setdefault(number, (names.get(sid) or ["değerli uzmanımız"])[0])
        sent, failed = send_whatsapp(cfg, list(recipients.items()), message) if recipients else (0, 0)
        if failed and not sent:
            return jsonify(error="WhatsApp mesajları gönderilemedi."), 502
        return jsonify(sent=sent, failed=failed, total_recipients=len(recipients))
