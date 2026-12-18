"""Private balances. Never accept expert contacts or Velora IDs from the app."""
import hashlib
import hmac
import os
from uuid import UUID

import httpx
from flask import jsonify, request, session


def lookup(identity, token):
    base = os.environ["VELORA_API_URL"].rstrip("/")
    if not base.startswith("https://") or len(token) < 32:
        raise ValueError("Rewards integration is not configured")
    result = httpx.post(
        base + "/integrations/shining-brows/rewards",
        headers={"Authorization": "Bearer " + token},
        json={k: identity.get(k) for k in ("email", "phone")},
        timeout=6,
        follow_redirects=False,
    )
    result.raise_for_status()
    return result.json()["match"]


def resolve(db, student_id, viewer):
    rows = db.rpc("expert_reward_identity", {"p_id": student_id}).execute().data
    if not rows:
        return {}, 200
    identity = rows[0]
    token = os.environ["SHINING_REWARDS_TOKEN"].strip()
    match = lookup(identity, token)
    if not match or type(match["balance"]) is not int:
        return {}, 200

    client = str(UUID(match["client_id"]))
    linked = identity.get("client_id")
    if linked and linked != client:
        return {}, 200
    link = {"student_id": student_id, "client_id": client}
    if request.method == "POST" and (linked or match["email_match"] is True):
        return {}, 409
    if match["email_match"] is not True:
        phone = identity.get("phone")
        if not phone:
            return {}, 200
        if identity.get("approved_phone") != phone:
            if linked or viewer.get("role") != "admin" or not match.get("client_name"):
                return {}, 200
            # Bind confirmation to the exact contact and candidate the admin saw.
            payload = f"confirm:{viewer['id']}:{student_id}:{phone}:{client}:{match['client_name']}"
            proof = hmac.new(token.encode(), payload.encode(), hashlib.sha256).hexdigest()
            if request.method == "GET":
                return {"candidate": match["client_name"], "confirmation": proof}, 200
            if not hmac.compare_digest(request.headers.get("X-Reward-Confirmation", "").encode(), proof.encode()):
                return {}, 409
            link.update(approved_phone=phone, approved_by=viewer["id"])

    if not linked:
        # Unique constraints prevent concurrent requests or another expert claiming this client.
        db.table("expert_reward_links").upsert(
            link, on_conflict="student_id", ignore_duplicates=True
        ).execute()
        # A concurrent lookup may have linked a different candidate first.
        saved = (db.table("expert_reward_links").select("client_id,approved_phone")
                 .eq("student_id", student_id).execute().data)
        if not saved or saved[0]["client_id"] != client:
            return {}, 409
        if match["email_match"] is not True and saved[0]["approved_phone"] != phone:
            return {}, 409
    return {"balance": match["balance"]}, 200


def register(app, get_student, get_db):
    @app.route("/api/rewards/<int:student_id>", methods=["GET", "POST"])
    def rewards(student_id):
        def reply(body, code):
            response = jsonify(body)
            response.status_code = code
            response.headers["Cache-Control"] = "private, no-store"
            return response

        if session.get("guest") or not session.get("student_id"):
            return reply({}, 401)
        if not app.secret_key or app.secret_key == "dev-secret-key":
            return reply({}, 503)
        try:
            viewer = get_student()
            if not viewer or viewer.get("role") == "guest":
                return reply({}, 401)
            if viewer.get("role") != "admin" and (
                str(viewer["id"]) != str(student_id) or request.method != "GET"
            ):
                return reply({}, 403)
            if request.method == "POST" and not request.headers.get("X-Reward-Confirmation"):
                return reply({}, 400)
            return reply(*resolve(get_db(), student_id, viewer))
        except Exception:
            # Avoid logging upstream URLs, credentials or contact details.
            app.logger.warning("Rewards lookup unavailable")
            return reply({}, 503)
