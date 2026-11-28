"""
Tari2na -- Lebanese road conditions and hazard reporting (Flask web app).

Road data comes from the Overpass API (see api_client.py). The app stores user
accounts, watchlists, hazard reports, notes and photo references (see models.py).
Authentication is email + password with Flask sessions.

Run locally:   flask run --debug    ->   http://127.0.0.1:5000

"""
import os
import uuid
from functools import wraps
import secrets
from hmac import compare_digest

import requests
from flask import (Flask, render_template, request, redirect, url_for,
                   session, flash, abort, jsonify)
from werkzeug.security import generate_password_hash, check_password_hash

import api_client
from models import db, User, Road, Watchlist, HazardReport, Note, ReportImage
from validators import (validate_signup, validate_login,
                        validate_road_search, validate_report_location,
                        validate_point)
from validators_reports import (validate_report_description, validate_note_content,
                                validate_image_file, MAX_IMAGES_PER_REPORT)

app = Flask(__name__)
def load_secret_key():
    """The session cookie is signed with this key, so it must stay secret.
    On Render (where DATABASE_URL is set) a missing key is a deployment mistake,
    so the app refuses to start instead of using a public default."""
    key = os.environ.get("SECRET_KEY")
    if key:
        return key
    if os.environ.get("DATABASE_URL"):
        raise RuntimeError("SECRET_KEY must be set in production")
    return "dev-only-change-me"   # local development only


app.secret_key = load_secret_key()
IS_PRODUCTION = bool(os.environ.get("DATABASE_URL"))
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = IS_PRODUCTION

def database_uri():
    """PostgreSQL on Render (DATABASE_URL), else a local SQLite file."""
    url = os.environ.get("DATABASE_URL")
    if url:
        if url.startswith("postgres://"):
            url = url.replace("postgres://", "postgresql://", 1)
        if url.startswith("postgresql://"):
            url = url.replace("postgresql://", "postgresql+psycopg2://", 1)
        return url
    return "sqlite:///" + os.path.abspath("app.db")


app.config["SQLALCHEMY_DATABASE_URI"] = database_uri()
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["MAX_CONTENT_LENGTH"] = 6 * 1024 * 1024  # whole request, in bytes
db.init_app(app)
with app.app_context():
    db.create_all()


@app.context_processor
def inject_globals():
    user = None
    watchlist_by_osm = {}
    if "user_id" in session:
        user = db.session.get(User, session["user_id"])
        if user:
            watchlist_by_osm = {w.road.osm_id: w.id for w in user.watchlist
                                if w.road.element_type == "way"}
    return {"current_user": user, "watchlist_by_osm": watchlist_by_osm}

def csrf_token():
    """One random token per session; every form must send it back."""
    token = session.get("_csrf_token")
    if not token:
        token = secrets.token_hex(32)
        session["_csrf_token"] = token
    return token


app.jinja_env.globals["csrf_token"] = csrf_token

def wants_json():
    """True when the caller (JavaScript) asked for a JSON answer."""
    return request.accept_mimetypes.best == "application/json"


@app.before_request
def check_csrf():
    """Refuse any request that changes data unless it carries the session's token."""
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        sent = request.form.get("csrf_token") or request.headers.get("X-CSRFToken", "")
        expected = session.get("_csrf_token", "")
        if not expected or not sent or not compare_digest(sent.encode(), expected.encode()):
            message = ("Your session expired or the form was invalid. "
                       "Please reload the page and try again.")
            if wants_json():
                return jsonify({"errors": {"csrf": message}}), 400
            abort(400, description=message)

def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if "user_id" not in session:
            flash("Please log in first.")
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapped


# ---------- content (from your API) --------------------------------
@app.route("/")
def home():
    regions = {key: r["label"] for key, r in api_client.REGIONS.items()}
    return render_template("home.html", regions=regions,
                           surfaces=api_client.SURFACES,
                           smoothness=api_client.SMOOTHNESS)


@app.route("/roads")
def roads():
    """JSON for the map and list. Example:
    /roads?region=naccache&surface=asphalt&include_service=1"""
    errors, params = validate_road_search(request.args)
    if errors:
        return jsonify({"errors": errors}), 400
    try:
        all_roads, saved_at, stale = api_client.get_roads(
            params["region"], params["include_service"])
    except api_client.OverpassError as e:
        return jsonify({"error": str(e)}), 502
    found = api_client.filter_roads(all_roads, params["surface"],
                                    params["smoothness"], params["name"])
    return jsonify({"count": len(found), "roads": found,
                    "stale": stale, "saved_at": saved_at})


@app.route("/road/<osm_type>/<int:osm_id>")
def road_detail(osm_type, osm_id):
    if osm_type != "way":
        abort(404)
    try:
        road = api_client.get_road(osm_id)
    except api_client.OverpassError as e:
        flash(str(e))
        return redirect(url_for("home"))
    return render_template("detail.html", road=road)


@app.route("/api/locate")
def api_locate():
    """Region and nearest road for a point (used by 'Use my location')."""
    errors, params = validate_point(request.args.get("lat"),
                                    request.args.get("lon"))
    if errors:
        return jsonify({"errors": errors}), 400

    lat, lon = params["latitude"], params["longitude"]
    region = api_client.find_region(lat, lon)
    found = api_client.nearest_road(region, lat, lon) if region else None

    road = None
    if found:
        road_data, distance = found
        road = {key: road_data[key]
                for key in ("osm_id", "name", "name_ar", "ref", "highway")}
        road["distance_m"] = distance

    return jsonify({
        "region": region,
        "region_label": api_client.REGIONS[region]["label"] if region else None,
        "road": road,
    })


# ---------- authentication (signup, login, logout) ----------
#
# What each route should do:
#   signup (POST): validate the form; reject an email that already exists;
#                  hash the password; create the User; store session["user_id"];
#                  redirect home.
#   login  (POST): validate; find the user by email; check_password_hash;
#                  on success store session["user_id"]; else show an error.
#   logout        : session.clear(); redirect home.


@app.route("/signup", methods=["GET", "POST"])
def signup():
    if request.method == "POST":
        errors, email = validate_signup(request.form)
        password = request.form.get("password", "")
        data = {"email": email}

        if not errors and User.query.filter_by(email=email).first():
            errors["email"] = "An account with this email already exists."

        if errors:
            return render_template("signup.html", errors=errors, data=data), 400

        user = User(email=email, password_hash=generate_password_hash(password))
        db.session.add(user)
        db.session.commit()

        session.clear()
        session["user_id"] = user.id
        flash("Welcome! Your account was created.")
        return redirect(url_for("home"))
    return render_template("signup.html", errors={}, data={})


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        errors, email = validate_login(request.form)
        password = request.form.get("password", "")
        data = {"email": email}

        if errors:
            return render_template("login.html", errors=errors, data=data), 400

        user = User.query.filter_by(email=email).first()
        if user is None or not check_password_hash(user.password_hash, password):
            flash("Invalid email or password.")
            return render_template("login.html", errors={}, data=data), 401

        session.clear()
        session["user_id"] = user.id
        flash("Logged in successfully.")
        return redirect(url_for("home"))
    return render_template("login.html", errors={}, data={})


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    flash("You have been logged out.")
    return redirect(url_for("home"))



def safe_next(default_endpoint):
    """Redirect target from a form, only if it is a path on this site."""
    target = request.form.get("next", "")
    if target.startswith("/") and not target.startswith("//"):
        return target
    return url_for(default_endpoint)


@app.route("/watchlist")
@login_required
def watchlist():
    entries = (Watchlist.query.filter_by(user_id=session["user_id"])
               .order_by(Watchlist.created_at.desc()).all())
    return render_template("watchlist.html", entries=entries)


@app.route("/watchlist/add", methods=["POST"])
@login_required
def watchlist_add():
    try:
        osm_id = int(request.form.get("osm_id", "").strip())
    except ValueError:
        osm_id = 0
    if not 0 < osm_id < 10**13:
        flash("Invalid road.")
        return redirect(safe_next("watchlist"))

    road = Road.query.filter_by(osm_id=osm_id, element_type="way").first()
    if road is None:
        try:
            data = api_client.get_road(osm_id)
        except (api_client.OverpassError, KeyError, IndexError):
            flash("Could not load this road. Please try again later.")
            return redirect(safe_next("watchlist"))
        road = Road(osm_id=osm_id, element_type="way",
                    name=data.get("name") or data.get("name_ar"))
        db.session.add(road)
        db.session.flush()  # gives road.id without committing yet

    exists = Watchlist.query.filter_by(
        user_id=session["user_id"], road_id=road.id).first()
    if exists:
        flash("Already in your watchlist.")
    else:
        db.session.add(Watchlist(user_id=session["user_id"], road_id=road.id))
        db.session.commit()
        flash("Saved to your watchlist.")
    return redirect(safe_next("watchlist"))


@app.route("/watchlist/<int:entry_id>/delete", methods=["POST"])
@login_required
def watchlist_delete(entry_id):
    entry = db.session.get(Watchlist, entry_id)
    if entry is None:
        abort(404)
    if entry.user_id != session["user_id"]:
        abort(403)
    db.session.delete(entry)
    db.session.commit()
    flash("Removed from your watchlist.")
    return redirect(safe_next("watchlist"))   

def validate_report_form(form):
    """Run both report validators. Returns (errors, params, description, data)."""
    loc_errors, params = validate_report_location(
        form.get("latitude"), form.get("longitude"),
        form.get("region"), form.get("severity"))
    desc_errors, description = validate_report_description(form)
    errors = {**loc_errors, **desc_errors}
    data = {k: form.get(k, "") for k in
            ("latitude", "longitude", "region", "severity", "description")}
    return errors, params, description, data


def get_owned_report(report_id):
    """Load a report, or stop with 404 (missing) / 403 (not the owner)."""
    report = db.session.get(HazardReport, report_id)
    if report is None:
        abort(404)
    if report.user_id != session["user_id"]:
        abort(403)
    return report 

def get_owned_note(note_id):
    """Load a note, or stop with 404 (missing) / 403 (not the author)."""
    note = db.session.get(Note, note_id)
    if note is None:
        abort(404)
    if note.user_id != session["user_id"]:
        abort(403)
    return note    

IMAGEKIT_UPLOAD_URL = "https://upload.imagekit.io/api/v1/files/upload"
IMAGEKIT_FILES_URL = "https://api.imagekit.io/v1/files/"


def upload_to_imagekit(file, ext):
    """Upload one validated photo. Returns (url, file_id). Raises RuntimeError."""
    key = os.environ.get("IMAGEKIT_PRIVATE_KEY", "")
    name = f"{uuid.uuid4().hex}.{ext}"
    try:
        r = requests.post(
            IMAGEKIT_UPLOAD_URL, auth=(key, ""), timeout=20,
            files={"file": (name, file.stream)},
            data={"fileName": name, "folder": "/tari2na/reports",
                  "useUniqueFileName": "true"})
        r.raise_for_status()
        data = r.json()
        return data["url"], data["fileId"]
    except (requests.RequestException, ValueError, KeyError) as e:
        raise RuntimeError("ImageKit upload failed") from e

def save_report_photo(report, file, ext):
    """Upload one validated photo and attach it. Flashes a message, never raises."""
    if not os.environ.get("IMAGEKIT_PRIVATE_KEY"):
        flash("The report was saved, but photo uploads are not configured on this server.")
        return False
    try:
        url, file_id = upload_to_imagekit(file, ext)
    except RuntimeError:
        app.logger.exception("ImageKit upload failed")
        flash("The report was saved, but the photo could not be uploaded. "
              "You can add it from the report page.")
        return False
    db.session.add(ReportImage(report_id=report.id, image_url=url, file_id=file_id))
    db.session.commit()
    flash("Photo added.")
    return True

def delete_remote_image(file_id):
    """Best effort: the database stays the source of truth if this fails."""
    key = os.environ.get("IMAGEKIT_PRIVATE_KEY", "")
    try:
        requests.delete(IMAGEKIT_FILES_URL + file_id, auth=(key, ""), timeout=10)
    except requests.RequestException:
        app.logger.exception("Could not delete %s from ImageKit", file_id)

@app.route("/api/reports")
def api_reports():
    """JSON feed of a region's reports, for the map."""
    region = request.args.get("region", "").strip()
    if region not in api_client.REGIONS:
        return jsonify({"errors": {"region": "Please choose a valid region."}}), 400
    rows = (HazardReport.query.filter_by(region=region)
            .order_by(HazardReport.created_at.desc()).limit(500).all())
    return jsonify({"count": len(rows), "reports": [
        {"id": r.id, "latitude": r.latitude, "longitude": r.longitude,
         "severity": r.severity, "status": r.status, "type": r.type,
         "description": r.description,
         "created_at": r.created_at.isoformat()} for r in rows]})



@app.route("/reports/new", methods=["GET", "POST"])
@login_required
def report_new():
    regions = {key: r["label"] for key, r in api_client.REGIONS.items()}
    if request.method == "POST":
        errors, params, description, data = validate_report_form(request.form)
        photo = request.files.get("photo")
        photo_ext = None
        if photo is not None and photo.filename:
            photo_error, photo_ext = validate_image_file(photo)
            if photo_error:
                errors["photo"] = photo_error
        if errors:
            if wants_json():
                return jsonify({"errors": errors}), 400
            return render_template("report_form.html", errors=errors,
                                   data=data, regions=regions), 400
        report = HazardReport(user_id=session["user_id"],
                              description=description, **params)
        db.session.add(report)
        db.session.commit()
        flash("Report posted. It is marked as unverified.")
        if photo_ext:
            save_report_photo(report, photo, photo_ext)
        return redirect(url_for("report_detail", report_id=report.id))
    return render_template("report_form.html", errors={}, data={}, regions=regions)
    
@app.route("/reports")
def reports():
    regions = {key: r["label"] for key, r in api_client.REGIONS.items()}
    region = request.args.get("region", "").strip()
    if region and region not in regions:
        flash("Unknown region.")
        region = ""
    query = HazardReport.query
    if region:
        query = query.filter_by(region=region)
    rows = query.order_by(HazardReport.created_at.desc()).limit(100).all()
    return render_template("reports.html", reports=rows,
                           regions=regions, selected=region)


@app.route("/reports/<int:report_id>")
def report_detail(report_id):
    report = db.session.get(HazardReport, report_id)
    if report is None:
        abort(404)
    regions = {key: r["label"] for key, r in api_client.REGIONS.items()}
    is_owner = "user_id" in session and report.user_id == session["user_id"]
    notes = (Note.query.filter_by(report_id=report.id)
             .order_by(Note.created_at.asc()).all())
    return render_template("report_detail.html", report=report,
                           regions=regions, is_owner=is_owner, notes=notes)

@app.route("/reports/<int:report_id>/edit", methods=["GET", "POST"])
@login_required
def report_edit(report_id):
    report = get_owned_report(report_id)
    regions = {key: r["label"] for key, r in api_client.REGIONS.items()}
    action = url_for("report_edit", report_id=report.id)
    if request.method == "POST":
        errors, params, description, data = validate_report_form(request.form)
        if errors:
            return render_template("report_form.html", errors=errors, data=data,
                                   regions=regions, form_action=action,
                                   title="Edit report",
                                   submit_label="Save changes"), 400
        report.latitude = params["latitude"]
        report.longitude = params["longitude"]
        report.region = params["region"]
        report.severity = params["severity"]
        report.description = description
        db.session.commit()
        flash("Report updated.")
        return redirect(url_for("report_detail", report_id=report.id))
    data = {"latitude": str(report.latitude), "longitude": str(report.longitude),
            "region": report.region, "severity": report.severity,
            "description": report.description}
    return render_template("report_form.html", errors={}, data=data,
                           regions=regions, form_action=action,
                           title="Edit report", submit_label="Save changes")


@app.route("/reports/<int:report_id>/delete", methods=["POST"])
@login_required
def report_delete(report_id):
    report = get_owned_report(report_id)
    file_ids = [img.file_id for img in report.images]
    db.session.delete(report)
    db.session.commit()
    for file_id in file_ids:
        delete_remote_image(file_id)
    flash("Report deleted.")
    return redirect(url_for("reports"))

@app.route("/reports/<int:report_id>/notes", methods=["POST"])
@login_required
def note_add(report_id):
    report = db.session.get(HazardReport, report_id)
    if report is None:
        abort(404)
    errors, content = validate_note_content(request.form)
    if errors:
        flash(errors["content"])
    else:
        db.session.add(Note(report_id=report.id, user_id=session["user_id"],
                            content=content))
        db.session.commit()
        flash("Note added.")
    return redirect(url_for("report_detail", report_id=report.id))


@app.route("/notes/<int:note_id>/edit", methods=["GET", "POST"])
@login_required
def note_edit(note_id):
    note = get_owned_note(note_id)
    if request.method == "POST":
        errors, content = validate_note_content(request.form)
        if errors:
            data = {"content": request.form.get("content", "")}
            return render_template("note_form.html", note=note,
                                   errors=errors, data=data), 400
        note.content = content
        db.session.commit()
        flash("Note updated.")
        return redirect(url_for("report_detail", report_id=note.report_id))
    return render_template("note_form.html", note=note, errors={},
                           data={"content": note.content})


@app.route("/notes/<int:note_id>/delete", methods=["POST"])
@login_required
def note_delete(note_id):
    note = get_owned_note(note_id)
    report_id = note.report_id
    db.session.delete(note)
    db.session.commit()
    flash("Note deleted.")
    return redirect(url_for("report_detail", report_id=report_id))   

@app.errorhandler(413)
def too_large(e):
    if wants_json():
        return jsonify({"errors": {"photo": "That upload is too large."}}), 413
    flash("That upload is too large.")
    return redirect(url_for("reports"))

@app.route("/reports/<int:report_id>/images", methods=["POST"])
@login_required
def report_image_add(report_id):
    report = get_owned_report(report_id)
    back = redirect(url_for("report_detail", report_id=report.id))
    if not os.environ.get("IMAGEKIT_PRIVATE_KEY"):
        flash("Photo uploads are not configured on this server.")
        return back
    if len(report.images) >= MAX_IMAGES_PER_REPORT:
        flash(f"A report can have at most {MAX_IMAGES_PER_REPORT} photos.")
        return back
    file = request.files.get("photo")
    error, ext = validate_image_file(file)
    if error:
        flash(error)
        return back
    try:
        url, file_id = upload_to_imagekit(file, ext)
    except RuntimeError:
        app.logger.exception("ImageKit upload failed")
        flash("The photo could not be uploaded. Please try again later.")
        return back
    db.session.add(ReportImage(report_id=report.id, image_url=url,
                               file_id=file_id))
    db.session.commit()
    flash("Photo added.")
    return back


@app.route("/reports/<int:report_id>/images/<int:image_id>/delete", methods=["POST"])
@login_required
def report_image_delete(report_id, image_id):
    report = get_owned_report(report_id)
    image = db.session.get(ReportImage, image_id)
    if image is None or image.report_id != report.id:
        abort(404)
    file_id = image.file_id
    db.session.delete(image)
    db.session.commit()
    delete_remote_image(file_id)
    flash("Photo removed.")
    return redirect(url_for("report_detail", report_id=report.id))       

if __name__ == "__main__":
    app.run(debug=True)