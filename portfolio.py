"""Opt-in public portfolios. Only the server can access the portfolio table."""
import re
import uuid
import unicodedata
from flask import jsonify, request, session

TABLE = "expert_portfolios"
CLIPS = "portfolio-clips"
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


def library(db, owner, selected=None):
    photos = db.table("photos").select("id,image_url").eq("student_id", owner)
    if selected is not None:
        ids = [key[2:] for key in selected if re.fullmatch(r"p:[0-9]+", key)]
        photos = photos.in_("id", ids) if ids else None
    rows = photos.order("created_at", desc=True).execute().data if photos is not None else []
    assets = {"p:" + str(row["id"]): row["image_url"] for row in rows if row.get("image_url")}
    if selected is None or any(key.startswith("v:") for key in selected):
        for item in db.storage.from_(CLIPS).list(str(owner), {"limit": 100}):
            if re.fullmatch(r"[a-f0-9]{32}\.mp4", item["name"]):
                assets["v:" + item["name"]] = f'{owner}/{item["name"]}'
    return assets


def register(app, get_db, current_student, image_url):
    def asset(db, key, path):
        if key.startswith("p:"):
            return {"kind": "image", "url": image_url(path)}
        signed = db.storage.from_(CLIPS).create_signed_url(path, 3600)
        return {"kind": "video", "url": signed["signedURL"]}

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
                              custom_services=names(body.get("custom_services")), published=body["published"])
                db.table(TABLE).upsert(record, on_conflict="student_id").execute()
                return jsonify(slug=record["slug"], published=record["published"])
            assets = library(db, owner)
            return jsonify(slug=record.get("slug"), published=record.get("published", False),
                           services=record.get("services", []), custom_services=record.get("custom_services", []),
                           media=[k for k in record.get("media", []) if k in assets],
                           library=[dict(id=k, **asset(db, k, v)) for k, v in assets.items()])
        except ValueError:
            return jsonify(error="Seçimleri kontrol edin."), 400
        except Exception:
            app.logger.error("Portfolio read or save failed")
            return jsonify(error="Portföy şu anda kullanılamıyor."), 503

    @app.post("/api/portfolio/clips")
    def add_clip():
        student = current_student()
        if not student or session.get("guest"):
            return jsonify(error="Oturum bulunamadı"), 401
        if not request.content_length or request.content_length > 26 * 1024 * 1024:
            return jsonify(error="En fazla 25 MB"), 413
        clip = request.files.get("clip")
        data = clip.read(25 * 1024 * 1024 + 1) if clip else b""
        if len(data) > 25 * 1024 * 1024 or data[4:8] != b"ftyp" or data[8:12] not in (
                b"isom", b"mp41", b"mp42", b"avc1", b"iso5", b"iso6", b"M4V "):
            return jsonify(error="MP4 video seçin."), 400
        db = get_db()
        owner = str(student["id"])
        name = uuid.uuid4().hex + ".mp4"
        path = owner + "/" + name
        try:
            bucket = db.storage.from_(CLIPS)
            if len(bucket.list(owner, {"limit": 100})) >= 100:
                return jsonify(error="Video sınırına ulaşıldı."), 409
            bucket.upload(path, data, {"content-type": "video/mp4"})
            return jsonify(id="v:" + name, **asset(db, "v:" + name, path)), 201
        except Exception:
            return jsonify(error="Video yüklenemedi."), 503

    @app.get("/api/public/portfolios/<slug>")
    def public_portfolio(slug):
        missing = (jsonify(error="Profil bulunamadı"), 404)
        if not re.fullmatch("[a-z0-9-]{1,80}", slug):
            return missing
        db = get_db()
        try:
            rows = db.table(TABLE).select("student_id,media,services").eq("slug", slug).eq("published", True).limit(1).execute().data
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
                             media=[asset(db, k, assets[k]) for k in record["media"] if k in assets])
            result.headers["Cache-Control"] = "no-store"
            return result
        except Exception:
            return jsonify(error="Profil yüklenemedi."), 503
