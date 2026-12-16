"""Opt-in public portfolios. Only the server can access the portfolio table."""
import re
import uuid
import unicodedata
from flask import jsonify, request, session

TABLE = "expert_portfolios"
STUDENTS = "shining_brows_student_database"


def slug_for(name):
    latin = unicodedata.normalize("NFKD", name.lower().replace("ı", "i"))
    stem = re.sub("[^a-z0-9]+", "-", latin.encode("ascii", "ignore").decode())[:60].strip("-")
    return (stem or "expert") + "-" + uuid.uuid4().hex[:10]


def names(values):
    if not isinstance(values, list) or len(values) > 30:
        raise ValueError
    result = {}
    for value in values:
        if not isinstance(value, str):
            raise ValueError
        label = " ".join(value.split())
        if not 1 <= len(label) <= 45:
            raise ValueError
        result[label.casefold()] = label
    return list(result.values())


def instagram_handle(value):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError
    raw = value.strip()
    if not raw:
        return ""
    raw = re.sub(r"^https?://(?:www\.)?instagram\.com/", "", raw, flags=re.IGNORECASE)
    raw = raw.split("?", 1)[0].split("#", 1)[0].strip("/").lstrip("@")
    if not re.fullmatch(r"[A-Za-z0-9._]{1,30}", raw):
        raise ValueError
    return raw


def library(db, owner, selected=None):
    photos = db.table("photos").select("id,image_url").eq("student_id", owner)
    if selected is not None:
        ids = [key[2:] for key in selected if isinstance(key, str) and re.fullmatch(r"p:[0-9]+", key)]
        photos = photos.in_("id", ids) if ids else None
    rows = photos.order("created_at", desc=True).execute().data if photos is not None else []
    return {"p:" + str(row["id"]): row["image_url"] for row in rows if row.get("image_url")}


def register(app, get_db, current_student, image_url):
    def asset(path):
        return {"kind": "image", "url": image_url(path)}

    @app.route("/api/portfolio", methods=["GET", "PUT"])
    def edit_portfolio():
        student = current_student()
        if not student or session.get("guest"):
            return jsonify(error="Oturum bulunamadı"), 401
        owner = student["id"]
        db = get_db()
        try:
            rows = db.table(TABLE).select("*").eq("student_id", owner).limit(1).execute().data
            record = rows[0] if rows else {}
            if request.method == "PUT":
                body = request.get_json(silent=True)
                if not isinstance(body, dict):
                    raise ValueError
                if len(body) == 1 and body.get("published") is False and record:
                    db.table(TABLE).update({"published": False}).eq("student_id", owner).execute()
                    return jsonify(slug=record["slug"], published=False)
                assets = library(db, owner)
                keys = body.get("media")
                # Previously selected photos can disappear from the feed in another tab.
                if isinstance(keys, list):
                    keys = [key for key in keys if key not in record.get("media", []) or key in assets]
                if (not isinstance(keys, list) or len(keys) > 24 or
                        any(not isinstance(k, str) or k not in assets for k in keys)
                        or len(set(keys)) != len(keys) or type(body.get("published")) is not bool):
                    raise ValueError
                record = dict(student_id=owner, slug=record.get("slug") or slug_for(student["name"]),
                              media=keys, services=names(body.get("services")),
                              custom_services=names(body.get("custom_services")),
                              instagram=instagram_handle(body.get("instagram")),
                              published=body["published"])
                db.table(TABLE).upsert(record, on_conflict="student_id").execute()
                return jsonify(slug=record["slug"], published=record["published"], instagram=record["instagram"])
            assets = library(db, owner)
            return jsonify(slug=record.get("slug"), published=record.get("published", False),
                           services=record.get("services", []), custom_services=record.get("custom_services", []),
                           instagram=record.get("instagram") or "",
                           media=[k for k in record.get("media", []) if k in assets],
                           library=[dict(id=k, **asset(v)) for k, v in assets.items()])
        except ValueError:
            return jsonify(error="Seçimleri kontrol edin."), 400
        except Exception:
            app.logger.error("Portfolio read or save failed")
            return jsonify(error="Portföy şu anda kullanılamıyor."), 503

    @app.get("/api/public/portfolios")
    def public_portfolio_index():
        db = get_db()
        try:
            rows = db.table(TABLE).select("student_id,slug").eq("published", True).execute().data or []
            if not rows:
                return jsonify([])
            ids = [row["student_id"] for row in rows]
            people = db.table(STUDENTS).select("id,name").in_("id", ids).execute().data or []
            names_by_id = {person["id"]: person.get("name") for person in people if person.get("name")}
            items = [
                {"name": names_by_id[row["student_id"]], "slug": row["slug"]}
                for row in rows
                if row.get("slug") and row.get("student_id") in names_by_id
            ]
            result = jsonify(items)
            result.headers["Cache-Control"] = "public, max-age=60"
            return result
        except Exception:
            return jsonify(error="Portföyler yüklenemedi."), 503

    @app.get("/api/public/portfolios/<slug>")
    def public_portfolio(slug):
        missing = (jsonify(error="Profil bulunamadı"), 404)
        if not re.fullmatch("[a-z0-9-]{1,80}", slug):
            return missing
        db = get_db()
        try:
            rows = db.table(TABLE).select("student_id,media,services,instagram").eq("slug", slug).eq("published", True).limit(1).execute().data
            if not rows:
                return missing
            record = rows[0]
            owner = record["student_id"]
            people = db.table(STUDENTS).select("name,avatar_url,expert_status").eq("id", owner).limit(1).execute().data
            if not people:
                return missing
            person = people[0]
            assets = library(db, owner, record["media"])
            result = jsonify(name=person["name"], avatar=image_url(person.get("avatar_url")),
                             status=person.get("expert_status"), services=record["services"],
                             instagram=record.get("instagram") or None,
                             media=[asset(assets[k]) for k in record["media"] if k in assets])
            result.headers["Cache-Control"] = "no-store"
            return result
        except Exception:
            return jsonify(error="Profil yüklenemedi."), 503
