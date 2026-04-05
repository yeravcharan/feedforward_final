from flask import Flask, render_template, redirect, request, session, g, jsonify
from flask_socketio import SocketIO, emit
from dotenv import load_dotenv
import cloudinary
import cloudinary.uploader
import mysql.connector
import hashlib
import os
import json
import math
import hmac
import threading
import time
from datetime import datetime, timedelta

load_dotenv()

app = Flask(__name__)
app.secret_key = os.getenv("APP_SECRET")
socketio = SocketIO(app, cors_allowed_origins="*", async_mode="threading")

# Cloudinary config
cloudinary.config(
    cloud_name=os.getenv("CLOUD_NAME"),
    api_key=os.getenv("API_KEY"),
    api_secret=os.getenv("API_SECRET")
)

VAPID_PRIVATE_KEY = os.getenv("VAPID_PRIVATE_KEY", "")
VAPID_PUBLIC_KEY  = os.getenv("VAPID_PUBLIC_KEY", "")
VAPID_EMAIL       = os.getenv("VAPID_EMAIL", "mailto:admin@feedforward.com")

RAZORPAY_KEY_ID     = os.getenv("RAZORPAY_KEY_ID", "")
RAZORPAY_KEY_SECRET = os.getenv("RAZORPAY_KEY_SECRET", "")

# ─── DB helpers ───────────────────────────────────────────────────────────────

def initialize_db():
    """
    All migrations are now handled by run_startup_migrations() at boot time.
    This function is kept so get_db() still has something to call on first
    request — it's a no-op at that point because startup already ran.
    """
    pass

def get_db():
    if "db" not in g:
        g.db = mysql.connector.connect(
            host=os.getenv("HOST"),
            user=os.getenv("USER"),
            password=os.getenv("PASSWORD"),
            database=os.getenv("DATABASE")
        )
        initialize_db()
    return g.db

def get_cursor():
    return get_db().cursor()

@app.teardown_appcontext
def close_db(exception):
    db = g.pop("db", None)
    if db is not None:
        db.close()

@app.before_request
def set_default_auth():
    session.setdefault("auth", False)
    session.setdefault("email", None)
    session.setdefault("service", None)

# ─── Utility ──────────────────────────────────────────────────────────────────

def haversine(lat1, lon1, lat2, lon2):
    R = 6371
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat/2)**2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon/2)**2
    return R * 2 * math.asin(math.sqrt(a))

def send_push_notification(email, title, body, url="/"):
    try:
        from pywebpush import webpush
        cursor = get_cursor()
        cursor.execute("SELECT subscription FROM push_subscriptions WHERE email = %s", (email,))
        rows = cursor.fetchall()
        for row in rows:
            sub = json.loads(row[0]) if isinstance(row[0], str) else row[0]
            webpush(
                subscription_info=sub,
                data=json.dumps({"title": title, "body": body, "url": url}),
                vapid_private_key=VAPID_PRIVATE_KEY,
                vapid_claims={"sub": VAPID_EMAIL}
            )
    except Exception as e:
        print(f"Push error: {e}")

# ─── Startup migrations (runs BEFORE background thread) ───────────────────────

def run_startup_migrations():
    """
    Opens its own DB connection at startup to ensure all tables and columns
    exist before the expiry-checker thread queries them.
    """
    import mysql.connector as mc
    try:
        conn = mc.connect(
            host=os.getenv("HOST"), user=os.getenv("USER"),
            password=os.getenv("PASSWORD"), database=os.getenv("DATABASE")
        )
        cur = conn.cursor()

        # ── users table ──────────────────────────────────────────────────────
        cur.execute("""
            CREATE TABLE IF NOT EXISTS users(
                username   VARCHAR(64),
                email      VARCHAR(64) PRIMARY KEY,
                hash       CHAR(64),
                service    ENUM('provider','receiver')
            )
        """)
        conn.commit()
        cur.execute("SHOW COLUMNS FROM users")
        existing = {r[0] for r in cur.fetchall()}
        for col, sql in [
            ("latitude",   "ALTER TABLE users ADD COLUMN latitude   DECIMAL(10,7) DEFAULT NULL"),
            ("longitude",  "ALTER TABLE users ADD COLUMN longitude  DECIMAL(10,7) DEFAULT NULL"),
            ("address",    "ALTER TABLE users ADD COLUMN address    VARCHAR(256)  DEFAULT NULL"),
            ("phone",      "ALTER TABLE users ADD COLUMN phone      VARCHAR(20)   DEFAULT NULL"),
            ("subscribed", "ALTER TABLE users ADD COLUMN subscribed TINYINT(1)    DEFAULT 0"),
            ("sub_plan",   "ALTER TABLE users ADD COLUMN sub_plan   ENUM('weekly','monthly','yearly') DEFAULT NULL"),
            ("sub_expiry", "ALTER TABLE users ADD COLUMN sub_expiry DATETIME      DEFAULT NULL"),
        ]:
            if col not in existing:
                cur.execute(sql); conn.commit()

        # ── available_food table ─────────────────────────────────────────────
        cur.execute("""
            CREATE TABLE IF NOT EXISTS available_food(
                id         INT PRIMARY KEY AUTO_INCREMENT,
                email      VARCHAR(64),
                food_name  VARCHAR(64),
                mess_name  VARCHAR(64),
                amount     INT,
                food_type  VARCHAR(32),
                location   VARCHAR(256),
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.commit()
        cur.execute("SHOW COLUMNS FROM available_food")
        existing_f = {r[0] for r in cur.fetchall()}
        for col, sql in [
            ("latitude",    "ALTER TABLE available_food ADD COLUMN latitude    DECIMAL(10,7) DEFAULT NULL"),
            ("longitude",   "ALTER TABLE available_food ADD COLUMN longitude   DECIMAL(10,7) DEFAULT NULL"),
            ("expiry_time", "ALTER TABLE available_food ADD COLUMN expiry_time DATETIME      DEFAULT NULL"),
            ("is_expired",  "ALTER TABLE available_food ADD COLUMN is_expired  TINYINT(1)    DEFAULT 0"),
        ]:
            if col not in existing_f:
                cur.execute(sql); conn.commit()

        # ── other tables ─────────────────────────────────────────────────────
        cur.execute("""
            CREATE TABLE IF NOT EXISTS food_images(
                id      INT PRIMARY KEY,
                img_url VARCHAR(256),
                FOREIGN KEY (id) REFERENCES available_food(id) ON DELETE CASCADE
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS orders(
                id             INT PRIMARY KEY AUTO_INCREMENT,
                food_id        INT,
                receiver_email VARCHAR(64),
                provider_email VARCHAR(64),
                status         ENUM('pending','assigned','picked','delivered','cancelled') DEFAULT 'pending',
                delivery_boy   VARCHAR(64)    DEFAULT NULL,
                delivery_lat   DECIMAL(10,7)  DEFAULT NULL,
                delivery_lng   DECIMAL(10,7)  DEFAULT NULL,
                created_at     TIMESTAMP      DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (food_id) REFERENCES available_food(id) ON DELETE CASCADE
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS push_subscriptions(
                id           INT PRIMARY KEY AUTO_INCREMENT,
                email        VARCHAR(64),
                subscription JSON,
                created_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS payments(
                id                  INT PRIMARY KEY AUTO_INCREMENT,
                email               VARCHAR(64),
                razorpay_order_id   VARCHAR(64),
                razorpay_payment_id VARCHAR(64),
                plan                ENUM('weekly','monthly','yearly'),
                amount              INT,
                status              ENUM('created','paid','failed') DEFAULT 'created',
                created_at          TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.commit()
        conn.close()
        print("✅ DB migrations complete.")
    except Exception as e:
        print(f"⚠️  Startup migration error: {e}")

# ─── Background expiry checker ────────────────────────────────────────────────

def expiry_checker():
    import mysql.connector as mc
    # Wait a few seconds to let startup migrations finish first
    time.sleep(5)
    while True:
        try:
            conn = mc.connect(
                host=os.getenv("HOST"), user=os.getenv("USER"),
                password=os.getenv("PASSWORD"), database=os.getenv("DATABASE")
            )
            cur = conn.cursor()
            # Guard: only query if the column actually exists
            cur.execute("SHOW COLUMNS FROM available_food LIKE 'expiry_time'")
            if not cur.fetchone():
                conn.close()
                time.sleep(60)
                continue
            cur.execute("""
                SELECT id, email, food_name FROM available_food
                WHERE expiry_time IS NOT NULL AND expiry_time <= NOW() AND is_expired = 0
            """)
            expired = cur.fetchall()
            for fid, email, food_name in expired:
                cur.execute("UPDATE available_food SET is_expired=1 WHERE id=%s", (fid,))
                conn.commit()
                socketio.emit("food_expired", {"id": fid, "food_name": food_name})
            conn.close()
        except Exception as e:
            print(f"Expiry checker error: {e}")
        time.sleep(60)

# ─── Auth ─────────────────────────────────────────────────────────────────────

@app.route("/signup")
def signup():
    return render_template("signup.html", email_error="")

@app.route("/login")
def login():
    return render_template("login.html", pw_error="", email_error="")

@app.route("/logout")
def logout():
    session.clear()
    return redirect("/")

@app.route("/", methods=["GET", "POST"])
def index():
    cursor = get_cursor()
    if request.method == "GET":
        return render_template("index.html", auth=session["auth"], service=session["service"])
    email  = request.form["email"]
    pwHash = hashlib.sha256(request.form["password"].encode()).hexdigest()
    if "username" not in request.form:
        # ── Login ──
        cursor.execute("SELECT hash, service FROM users WHERE email=%s", (email,))
        row = cursor.fetchone()
        if row is None:
            return render_template("login.html", pw_error="", email_error="Email does not exist.")
        storedHash, service = row
        if pwHash == storedHash:
            session["auth"] = True
            session["email"] = email
            session["service"] = service
            return render_template("index.html", auth=True, service=service)
        return render_template("login.html", pw_error="Invalid Password.", email_error="")
    else:
        # ── Signup ──
        try:
            cursor.execute(
                "INSERT INTO users (username, email, hash, service) VALUES (%s,%s,%s,%s)",
                (request.form["username"], email, pwHash, request.form["service"])
            )
            get_db().commit()
            session["auth"] = True
            session["email"] = email
            session["service"] = request.form["service"]
            return render_template("index.html", auth=True, service=request.form["service"])
        except mysql.connector.errors.IntegrityError:
            return render_template("signup.html", email_error="Email Already Exists.")

# ─── Provider ─────────────────────────────────────────────────────────────────

@app.route("/provider", methods=["GET", "POST"])
def provider():
    if not (session["auth"] and session["service"] == "provider"):
        return redirect("/login")
    cursor = get_cursor()
    if request.method == "GET":
        cursor.execute("""
            SELECT af.id, af.food_name, af.mess_name, af.amount, af.food_type,
                   af.location, af.expiry_time, af.is_expired, af.created_at, fi.img_url
            FROM available_food af
            LEFT JOIN food_images fi ON af.id=fi.id
            WHERE af.email=%s ORDER BY af.created_at DESC
        """, (session["email"],))
        return render_template("provider.html", my_listings=cursor.fetchall())

    expiry_hours = request.form.get("expiry_hours","")
    expiry_time  = None
    if expiry_hours:
        expiry_time = datetime.now() + timedelta(hours=float(expiry_hours))
    lat = request.form.get("latitude") or None
    lng = request.form.get("longitude") or None

    cursor.execute("""
        INSERT INTO available_food(email,food_name,mess_name,amount,food_type,location,latitude,longitude,expiry_time)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
    """, (session["email"], request.form["food-name"], request.form["mess-name"],
          int(request.form["amount"]), request.form["food-type"],
          request.form["location"], lat, lng, expiry_time))
    get_db().commit()
    food_id = cursor.lastrowid

    foodImage = request.files.get("food-image")
    if foodImage and foodImage.filename:
        upload_result = cloudinary.uploader.upload(foodImage, public_id=str(food_id))
        cursor.execute("INSERT INTO food_images VALUES (%s,%s)", (food_id, upload_result["secure_url"]))
        get_db().commit()

    socketio.emit("new_food", {
        "id": food_id, "food_name": request.form["food-name"],
        "mess_name": request.form["mess-name"], "location": request.form["location"]
    })

    cursor.execute("""
        SELECT af.id,af.food_name,af.mess_name,af.amount,af.food_type,
               af.location,af.expiry_time,af.is_expired,af.created_at,fi.img_url
        FROM available_food af LEFT JOIN food_images fi ON af.id=fi.id
        WHERE af.email=%s ORDER BY af.created_at DESC
    """, (session["email"],))
    return render_template("provider.html", my_listings=cursor.fetchall(), success=True)

@app.route("/provider/delete/<int:food_id>", methods=["POST"])
def delete_listing(food_id):
    if not (session["auth"] and session["service"] == "provider"):
        return jsonify({"error":"Unauthorized"}), 403
    cursor = get_cursor()
    cursor.execute("DELETE FROM available_food WHERE id=%s AND email=%s", (food_id, session["email"]))
    get_db().commit()
    socketio.emit("food_removed", {"id": food_id})
    return jsonify({"ok": True})

# ─── Receiver ─────────────────────────────────────────────────────────────────

@app.route("/receiver")
def receiver():
    if not (session["auth"] and session["service"] == "receiver"):
        return redirect("/login")
    cursor = get_cursor()
    cursor.execute("""
        SELECT af.id,af.food_name,af.mess_name,af.amount,af.food_type,
               af.location,af.latitude,af.longitude,af.expiry_time,af.is_expired,fi.img_url
        FROM available_food af
        LEFT JOIN food_images fi ON af.id=fi.id
        WHERE af.is_expired=0 ORDER BY af.created_at DESC
    """)
    food_items = cursor.fetchall()
    cursor.execute("SELECT subscribed,sub_plan,sub_expiry FROM users WHERE email=%s", (session["email"],))
    sub_row = cursor.fetchone()
    subscribed = sub_row and sub_row[0] and (sub_row[2] is None or sub_row[2] > datetime.now())
    return render_template("receiver.html", food_items=food_items, subscribed=subscribed)

@app.route("/receiver/order", methods=["POST"])
def place_order():
    if not (session["auth"] and session["service"] == "receiver"):
        return jsonify({"error":"Unauthorized"}), 403
    data    = request.get_json()
    food_id = data.get("food_id")
    cursor  = get_cursor()
    cursor.execute("SELECT email,mess_name FROM available_food WHERE id=%s AND is_expired=0", (food_id,))
    food = cursor.fetchone()
    if not food:
        return jsonify({"error":"Food not available"}), 404
    provider_email, mess_name = food
    cursor.execute("INSERT INTO orders(food_id,receiver_email,provider_email) VALUES (%s,%s,%s)",
                   (food_id, session["email"], provider_email))
    get_db().commit()
    order_id = cursor.lastrowid
    socketio.emit("order_placed", {"order_id": order_id, "food_id": food_id})
    return jsonify({"ok": True, "order_id": order_id})

# ─── Delivery ─────────────────────────────────────────────────────────────────

@app.route("/delivery")
def delivery():
    if not session["auth"]:
        return redirect("/login")
    cursor = get_cursor()
    cursor.execute("""
        SELECT o.id,af.food_name,af.mess_name,af.location,af.latitude,af.longitude,
               o.status,o.delivery_lat,o.delivery_lng,o.receiver_email,o.provider_email
        FROM orders o JOIN available_food af ON o.food_id=af.id
        WHERE o.provider_email=%s OR o.receiver_email=%s
        ORDER BY o.created_at DESC
    """, (session["email"], session["email"]))
    orders = cursor.fetchall()
    return render_template("delivery.html", orders=orders,
                           email=session["email"], service=session["service"])

@app.route("/api/nearby-caterers")
def nearby_caterers():
    lat    = float(request.args.get("lat", 0))
    lng    = float(request.args.get("lng", 0))
    radius = float(request.args.get("radius", 10))
    cursor = get_cursor()
    cursor.execute("""
        SELECT u.username,u.email,u.latitude,u.longitude,u.address,COUNT(af.id)
        FROM users u
        LEFT JOIN available_food af ON u.email=af.email AND af.is_expired=0
        WHERE u.service='provider' AND u.latitude IS NOT NULL
        GROUP BY u.email
    """)
    caterers = []
    for row in cursor.fetchall():
        name,email,clat,clng,address,count = row
        if clat and clng:
            dist = haversine(lat, lng, float(clat), float(clng))
            if dist <= radius:
                caterers.append({"name":name,"email":email,"lat":float(clat),"lng":float(clng),
                                 "address":address,"distance_km":round(dist,2),"active_listings":count})
    caterers.sort(key=lambda x: x["distance_km"])
    return jsonify(caterers)

@app.route("/api/update-location", methods=["POST"])
def update_location():
    if not session["auth"]:
        return jsonify({"error":"Unauthorized"}), 403
    data = request.get_json()
    cursor = get_cursor()
    cursor.execute("UPDATE users SET latitude=%s,longitude=%s,address=%s WHERE email=%s",
                   (data.get("lat"), data.get("lng"), data.get("address",""), session["email"]))
    get_db().commit()
    return jsonify({"ok": True})

@app.route("/api/update-delivery-location", methods=["POST"])
def update_delivery_location():
    data = request.get_json()
    cursor = get_cursor()
    cursor.execute("UPDATE orders SET delivery_lat=%s,delivery_lng=%s WHERE id=%s",
                   (data.get("lat"), data.get("lng"), data.get("order_id")))
    get_db().commit()
    socketio.emit("delivery_update", {"order_id":data.get("order_id"),"lat":data.get("lat"),"lng":data.get("lng")})
    return jsonify({"ok": True})

@app.route("/api/update-order-status", methods=["POST"])
def update_order_status():
    data = request.get_json()
    cursor = get_cursor()
    cursor.execute("UPDATE orders SET status=%s WHERE id=%s", (data.get("status"), data.get("order_id")))
    get_db().commit()
    socketio.emit("order_status", {"order_id":data.get("order_id"),"status":data.get("status")})
    return jsonify({"ok": True})

# ─── Push Notifications ───────────────────────────────────────────────────────

@app.route("/api/push-subscribe", methods=["POST"])
def push_subscribe():
    if not session["auth"]:
        return jsonify({"error":"Unauthorized"}), 403
    sub = request.get_json()
    cursor = get_cursor()
    cursor.execute("DELETE FROM push_subscriptions WHERE email=%s", (session["email"],))
    cursor.execute("INSERT INTO push_subscriptions(email,subscription) VALUES (%s,%s)",
                   (session["email"], json.dumps(sub)))
    get_db().commit()
    return jsonify({"ok": True})

@app.route("/api/vapid-public-key")
def vapid_public_key():
    return jsonify({"key": VAPID_PUBLIC_KEY})

# ─── Payments (Razorpay) ──────────────────────────────────────────────────────

PLAN_PRICES = {"weekly":30000, "monthly":100000, "yearly":1000000}

@app.route("/subscribe")
def subscribe():
    sub_info = None
    if session["auth"]:
        cursor = get_cursor()
        cursor.execute("SELECT subscribed,sub_plan,sub_expiry FROM users WHERE email=%s", (session["email"],))
        sub_info = cursor.fetchone()
    return render_template("subscribe.html", auth=session["auth"],
                           sub_info=sub_info, razorpay_key=RAZORPAY_KEY_ID)

@app.route("/api/create-order", methods=["POST"])
def create_payment_order():
    if not session["auth"]:
        return jsonify({"error":"Unauthorized"}), 403
    try:
        import razorpay as rp
        client = rp.Client(auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET))
        data   = request.get_json()
        plan   = data.get("plan")
        amount = PLAN_PRICES.get(plan)
        if not amount:
            return jsonify({"error":"Invalid plan"}), 400
        order = client.order.create({"amount":amount,"currency":"INR","payment_capture":1})
        cursor = get_cursor()
        cursor.execute("INSERT INTO payments(email,razorpay_order_id,plan,amount) VALUES (%s,%s,%s,%s)",
                       (session["email"], order["id"], plan, amount))
        get_db().commit()
        return jsonify({"order_id":order["id"],"amount":amount,"currency":"INR"})
    except Exception as e:
        return jsonify({"error":str(e)}), 500

@app.route("/api/verify-payment", methods=["POST"])
def verify_payment():
    data = request.get_json()
    msg  = f"{data.get('razorpay_order_id')}|{data.get('razorpay_payment_id')}".encode()
    expected = hmac.new(RAZORPAY_KEY_SECRET.encode(), msg, "sha256").hexdigest()
    if expected != data.get("razorpay_signature"):
        return jsonify({"error":"Signature mismatch"}), 400
    cursor = get_cursor()
    cursor.execute("SELECT plan FROM payments WHERE razorpay_order_id=%s", (data.get("razorpay_order_id"),))
    row = cursor.fetchone()
    if not row:
        return jsonify({"error":"Order not found"}), 404
    plan = row[0]
    expiry = datetime.now() + {"weekly":timedelta(days=7),"monthly":timedelta(days=30),"yearly":timedelta(days=365)}[plan]
    cursor.execute("UPDATE users SET subscribed=1,sub_plan=%s,sub_expiry=%s WHERE email=%s", (plan,expiry,session["email"]))
    cursor.execute("UPDATE payments SET razorpay_payment_id=%s,status='paid' WHERE razorpay_order_id=%s",
                   (data.get("razorpay_payment_id"), data.get("razorpay_order_id")))
    get_db().commit()
    return jsonify({"ok":True,"plan":plan,"expiry":str(expiry)})

@app.route("/about")
def about():
    return render_template("about.html", auth=session["auth"])

# ─── SocketIO ─────────────────────────────────────────────────────────────────

@socketio.on("connect")
def on_connect():
    emit("connected", {"msg": "Connected to FeedForward realtime"})

if __name__ == "__main__":
    run_startup_migrations()                           # migrate DB before thread starts
    t = threading.Thread(target=expiry_checker, daemon=True)
    t.start()
    socketio.run(app, host="0.0.0.0", port=5000)
