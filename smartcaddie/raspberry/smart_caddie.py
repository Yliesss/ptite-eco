#!/usr/bin/env python3
"""
Smart Caddie — serveur + interfaces (écran du caddie et appli téléphone)
=======================================================================

Un seul fichier, uniquement la bibliothèque standard de Python.
(QR code : `sudo apt install python3-qrcode`.)

Télécharger et lancer sur la Raspberry Pi (reliée à internet) :
    wget https://smartcaddie.ptiteeco.fr/raspberry/smart_caddie.py
    python3 smart_caddie.py
Puis ouvrir l'écran du caddie en plein écran :
    chromium --kiosk --noerrdialogs http://localhost:5000      (chromium-browser sur les anciens systèmes)

Le téléphone scanne le QR code affiché => l'espace client s'ouvre sur
https://smartcaddie.ptiteeco.fr/app (compte client, liste, tickets, scan).
Le caddie et l'appli échangent par la base en ligne Firebase : la Pi n'a pas
besoin d'être joignable depuis le téléphone. Sans internet : --local.

Gérer le catalogue (prix fixes) :
    python3 smart_caddie.py --ajouter 3017620422003 "Nutella 400 g" 3.49
    python3 smart_caddie.py --catalogue

Options :
    --port 5000      port HTTP
    --ouvert         autorise les actions « écran du caddie » depuis un autre
                     appareil (pratique pour tester depuis un PC)
    --pin 5678       change le code du mode administrateur (1234 par défaut)
    --https          HTTPS auto-signé : permet le scan en direct avec la caméra
                     du téléphone (accepter l'avertissement une fois) ;
                     écran du caddie : chromium-browser --kiosk
                     --ignore-certificate-errors https://localhost:5000

Fonctions :
  * accueil « Bonjour » + Continuer => grand QR code (connexion 100 % téléphone) ;
  * douchette USB, mode retrait (scanner un article pour l'enlever) ;
  * liste de courses cochée au scan, budget avec jauge vert/orange/rouge ;
  * comptes clients (identifiant + code à 4 chiffres) créés depuis l'appli ;
    l'appli garde le compte, les tickets et la liste dans une base IndexedDB
    du téléphone : on se connecte et on prépare sa liste sans caddie ;
  * fidélité (100 points = 1 €), paiement depuis le téléphone, tickets
    en base (panier.db) et en texte (shared_files/) ;
  * mode administrateur : appui long (2 s) sur le logo + PIN => ajouter /
    modifier des produits (la douchette remplit le code, Open Food Facts
    propose le nom), consulter les tickets, plein écran ; clavier virtuel
    intégré à l'écran.

Ce qui change par rapport à la version précédente :
  * prix fixes stockés en base (plus de random) ; Open Food Facts ne sert
    qu'à donner le nom d'un produit non référencé ;
  * jeton de session unique dans le QR code, vérifié à chaque requête ;
  * points de fidélité stockés dans la base, par client ;
  * mises à jour en temps réel (Server-Sent Events) au lieu d'un polling ;
  * interface web (Chromium plein écran) : fluide et animée ;
  * appli téléphone servie par la Pi : Android et iPhone, sans installation ;
  * PIN administrateur stocké haché, modifiable avec --pin.
"""

import argparse
import ssl
import subprocess
import time
import hashlib
import json
import os
import secrets
import socket
import sqlite3
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "panier.db")
FILES_DIR = os.path.join(BASE_DIR, "shared_files")
CART_ID = "CADDIE_01"         # changer avec --caddie CADDIE_02 pour un 2e caddie
CART_LABEL = "Caddie 01"

# Appli client en ligne + base Firebase (projet partagé avec P'tite Éco, collections sc_*).
# Ces valeurs ne sont pas secrètes : la sécurité vient des règles Firestore.
APP_URL = "https://smartcaddie.ptiteeco.fr/app/"
FIREBASE_API_KEY = "AIzaSyAORsa3y5rFFuiAHYbQw-fmovJzRt3n2YE"
FIREBASE_PROJECT = "mon-porte-monnaie-e3f0a"
EMAIL_DOMAIN = "smartcaddie.ptiteeco.fr"   # identifiant -> identifiant@smartcaddie.ptiteeco.fr
DEFAULT_BUDGET = 40.0
POINTS_PER_EURO = 10          # 1 € dépensé = 10 points
POINTS_FOR_DISCOUNT = 100     # 100 points = 1 € de remise
THANKS_SECONDS = 5            # durée de l'écran « Merci » avant remise à zéro
DEFAULT_PIN = "1234"          # PIN admin par défaut, stocké haché ; changer avec --pin
REMOVE_MODE_SECONDS = 20      # le mode retrait s'arrête tout seul
LOCAL_ADDRESSES = {"127.0.0.1", "::1", "::ffff:127.0.0.1"}

CATALOGUE_DE_DEPART = [
    ("3228021170015", "Lait demi-écrémé 1 L", 1.05, "lait"),
    ("3270190207924", "Baguette tradition", 0.95, "pain"),
    ("3038350013804", "Pâtes Panzani 500 g", 1.39, "pâtes"),
    ("3017620422003", "Nutella 400 g", 3.49, "nutella"),
    ("3256220112453", "Œufs plein air x12", 3.20, "œufs"),
    ("2000000012345", "Pommes Golden 1 kg", 2.49, "pommes"),
    ("5449000054227", "Coca-Cola 1,5 L", 2.15, "coca"),
    ("3245412718649", "Café moulu 250 g", 3.89, "café"),
]
PALETTE = ["#2f7dd1", "#c98a2b", "#1f5fbf", "#7b3f1d", "#d9a441",
           "#5aa02c", "#d92d20", "#5b3a29", "#1b4f44", "#8e44ad"]

OPEN = False  # mis à True par --ouvert


def color_for(code):
    return PALETTE[int(hashlib.md5(code.encode()).hexdigest(), 16) % len(PALETTE)]


def local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


# --------------------------------------------------------------------------
# Base de données
# --------------------------------------------------------------------------
db_lock = threading.Lock()
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row


def db_init():
    with db_lock:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS products(
            barcode TEXT PRIMARY KEY, name TEXT NOT NULL,
            price REAL NOT NULL, keyword TEXT DEFAULT '');
        CREATE TABLE IF NOT EXISTS customers(
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
            ukey TEXT UNIQUE NOT NULL, points INTEGER NOT NULL DEFAULT 0,
            created TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS receipts(
            id INTEGER PRIMARY KEY AUTOINCREMENT, customer_id INTEGER,
            cart TEXT, date TEXT, total REAL, points INTEGER, text TEXT);
        CREATE TABLE IF NOT EXISTS off_cache(barcode TEXT PRIMARY KEY, name TEXT);
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS outbox(id INTEGER PRIMARY KEY AUTOINCREMENT, job TEXT NOT NULL);
        """)
        cols = [r[1] for r in db.execute("PRAGMA table_info(customers)")]
        if "username" not in cols:   # mise à niveau d'une ancienne base
            db.execute("ALTER TABLE customers ADD COLUMN username TEXT")
        if "code_hash" not in cols:
            db.execute("ALTER TABLE customers ADD COLUMN code_hash TEXT")
        if "uid" not in cols:        # compte de l'appli en ligne (copie locale)
            db.execute("ALTER TABLE customers ADD COLUMN uid TEXT")
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_customers_username ON customers(username)")
        if not db.execute("SELECT 1 FROM settings WHERE key='pin'").fetchone():
            db.execute("INSERT INTO settings VALUES('pin',?)", (hash_pin(DEFAULT_PIN),))
        if db.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 0:
            db.executemany("INSERT INTO products VALUES(?,?,?,?)", CATALOGUE_DE_DEPART)
        db.commit()


def hash_pin(pin):
    salt = secrets.token_hex(8)
    return salt + "$" + hashlib.sha256((salt + str(pin)).encode()).hexdigest()


def check_pin(pin):
    row = db_one("SELECT value FROM settings WHERE key='pin'")
    if not row or "$" not in row["value"]:
        return False
    salt, h = row["value"].split("$", 1)
    return secrets.compare_digest(h, hashlib.sha256((salt + str(pin)).encode()).hexdigest())


def db_one(sql, args=()):
    with db_lock:
        return db.execute(sql, args).fetchone()


def db_all(sql, args=()):
    with db_lock:
        return db.execute(sql, args).fetchall()


def db_run(sql, args=()):
    with db_lock:
        cur = db.execute(sql, args)
        db.commit()
        return cur.lastrowid


def openfoodfacts_name(barcode):
    """Nom d'un produit non référencé (cache local, réseau en secours)."""
    row = db_one("SELECT name FROM off_cache WHERE barcode=?", (barcode,))
    if row:
        return row["name"]
    url = f"https://world.openfoodfacts.org/api/v2/product/{barcode}.json?fields=product_name_fr,product_name"
    req = urllib.request.Request(url, headers={"User-Agent": "SmartCaddie - projet etudiant GEII"})
    try:
        with urllib.request.urlopen(req, timeout=3) as r:
            data = json.loads(r.read().decode("utf-8"))
        if data.get("status") == 1:
            p = data.get("product", {})
            name = (p.get("product_name_fr") or p.get("product_name") or "").strip()[:40]
            if name:
                db_run("INSERT OR REPLACE INTO off_cache VALUES(?,?)", (barcode, name))
                return name
    except Exception as e:  # pas de réseau, timeout…
        print(f"[OpenFoodFacts] {e}")
    return None


def find_product_live(barcode):
    """Base locale d'abord ; sinon la base en ligne (produit ajouté depuis le téléphone)."""
    p = find_product(barcode)
    if p or not CLOUD or not barcode:
        return p
    try:
        if CLOUD.fetch_product(barcode):
            print(f"[Catalogue] {barcode} récupéré depuis la base en ligne")
            return find_product(barcode)
    except Exception as e:
        print(f"[Catalogue] {barcode} : {e}"[:200])
    return None


def find_product(barcode):
    row = db_one("SELECT * FROM products WHERE barcode=?", (barcode,))
    if not row:
        return None
    return {"code": row["barcode"], "name": row["name"], "price": round(row["price"], 2),
            "kw": row["keyword"] or "", "col": color_for(row["barcode"])}


# --------------------------------------------------------------------------
# État du caddie (partagé, protégé par un verrou)
# --------------------------------------------------------------------------
class Caddie:
    def __init__(self):
        self.cond = threading.Condition()
        self.version = 0
        self.sid = 0
        self.event_id = 0
        self.reset_timer = None
        self._reset()

    # -- interne (appeler avec self.cond tenu) --
    def _reset(self):
        self.token = secrets.token_urlsafe(16)
        self.sid += 1
        self.customer = None      # {"id", "name", "ukey", "points"}
        self.items = []           # [{code,name,price,qty,kw,col}]
        self.pending = []         # scannés au téléphone, pas encore déposés
        self.budget = DEFAULT_BUDGET
        self.shopping = []        # [{"t": "lait", "d": False}]
        self.discount = 0.0
        self.screen = "wel"       # wel (Bonjour) | qr | shop | thx
        self.remove_mode = False
        self.receipt = None
        self.event = None
        self.last = None

    def _changed(self, msg=None, last=None, who="pi"):
        if msg:
            self.event_id += 1
            self.event = {"id": self.event_id, "msg": msg, "who": who}
        self.last = last
        self.version += 1
        self.cond.notify_all()

    def _subtotal(self):
        return round(sum(i["price"] * i["qty"] for i in self.items), 2)

    def _total(self):
        return round(max(0.0, self._subtotal() - self.discount), 2)

    def _add(self, p):
        for i in self.items:
            if i["code"] == p["code"]:
                i["qty"] += 1
                self.items.remove(i)
                self.items.append(i)
                break
        else:
            self.items.append({**p, "qty": 1})
        for l in self.shopping:
            if p["kw"] and l["t"].lower() == p["kw"].lower():
                l["d"] = True
        if self.screen == "wel":
            self.screen = "shop"
        msg = f"+ {p['name']} · {p['price']:.2f} €".replace(".", ",")
        if self.budget and self._total() > self.budget >= self._total() - p["price"]:
            msg = "Attention : budget dépassé"
        self._changed(msg, last=p["code"], who="both")

    # -- lecture --
    def state(self, pi=False):
        with self.cond:
            s = {
                "sid": self.sid, "cart": CART_LABEL, "screen": self.screen,
                "user": self.customer["name"] if self.customer else None,
                "points": self.customer["points"] if self.customer else 0,
                "items": self.items, "pending": self.pending,
                "budget": self.budget, "list": self.shopping,
                "sub": self._subtotal(), "disc": round(self.discount, 2),
                "total": self._total(), "count": sum(i["qty"] for i in self.items),
                "receipt": self.receipt, "event": self.event, "last": self.last,
                "remove": self.remove_mode,
                "rate": POINTS_PER_EURO, "step": POINTS_FOR_DISCOUNT,
                "cloud": CLOUD.status if CLOUD else None,
            }
            if pi:
                s["url"] = phone_url(self.token)
            return s

    def check(self, token):
        return bool(token) and secrets.compare_digest(str(token), self.token)

    # -- actions écran / douchette --
    def scan(self, barcode):
        barcode = "".join(c for c in str(barcode) if c.isdigit())[:14]
        if not barcode:
            return {"ok": False, "error": "Code-barres vide"}
        p = find_product_live(barcode)
        if not p:
            name = openfoodfacts_name(barcode)
            with self.cond:
                self._changed(f"Non référencé : {name or barcode} — voir l'accueil", who="both")
            return {"ok": False, "error": "Produit non référencé", "name": name}
        with self.cond:
            if self.screen == "thx":
                return {"ok": False, "error": "Patientez"}
            if not self.customer:
                return {"ok": False, "error": "Connectez d'abord votre téléphone"}
            if self.remove_mode:
                return self._remove(p)
            self._add(p)
        return {"ok": True}

    def _remove(self, p):
        self.remove_mode = False
        for i in self.items:
            if i["code"] == p["code"]:
                i["qty"] -= 1
                if i["qty"] <= 0:
                    self.items.remove(i)
                if self._subtotal() < self.discount:
                    self.discount = 0.0  # remise annulée si le panier devient trop petit
                self._changed(f"− {p['name']} retiré du panier", who="both")
                return {"ok": True}
        self._changed(f"{p['name']} n'est pas dans le panier")
        return {"ok": False, "error": "Article absent du panier"}

    def toggle_remove(self):
        with self.cond:
            if not self.items:
                return {"ok": False, "error": "Panier vide"}
            self.remove_mode = not self.remove_mode
            self.remove_gen = getattr(self, "remove_gen", 0) + 1
            gen = self.remove_gen
            self._changed("Scannez l'article à retirer" if self.remove_mode else None)
        if self.remove_mode:
            def stop():
                with self.cond:
                    if self.remove_mode and self.remove_gen == gen:
                        self.remove_mode = False
                        self._changed()
            t = threading.Timer(REMOVE_MODE_SECONDS, stop)
            t.daemon = True
            t.start()
        return {"ok": True}

    def drop(self):
        with self.cond:
            if not self.pending:
                return {"ok": False, "error": "Aucun article en attente"}
            self._add(self.pending.pop(0))
        return {"ok": True}

    def goto(self, screen):
        with self.cond:
            if self.screen in ("wel", "qr") and screen in ("wel", "qr"):
                self.screen = screen
                self._changed()
        return {"ok": True}

    # -- actions téléphone --
    def login(self, ukey):
        """Relie le caddie au compte client du téléphone (clé de session du compte)."""
        row = db_one("SELECT * FROM customers WHERE ukey=?", (str(ukey or ""),)) if ukey else None
        if not row:
            return {"ok": False, "error": "Connectez-vous à votre compte", "account": False}
        with self.cond:
            if self.customer and self.customer["ukey"] != ukey:
                return {"ok": False, "error": "Ce caddie est déjà utilisé"}
            self.customer = {"id": row["id"], "name": row["name"], "ukey": ukey, "points": row["points"]}
            if self.screen in ("wel", "qr"):
                self.screen = "shop"
            self._changed(f"Bonjour {row['name']} !")
        return {"ok": True, "name": row["name"]}

    def pend(self, barcode):
        barcode = "".join(c for c in str(barcode) if c.isdigit())[:14]
        p = find_product_live(barcode) if barcode else None
        if not p:
            name = openfoodfacts_name(barcode) if barcode else None
            return {"ok": False, "error": f"Non référencé : {name or barcode or '?'}"}
        with self.cond:
            self.pending.append(p)
            self._changed(f"Déposez {p['name']} dans le caddie", who="pi")
        return {"ok": True, "name": p["name"]}

    def set_budget(self, value):
        try:
            v = max(0.0, min(9999.0, float(value)))
        except (TypeError, ValueError):
            return {"ok": False, "error": "Budget invalide"}
        with self.cond:
            self.budget = round(v, 2)
            self._changed()
        return {"ok": True}

    def set_list(self, items):
        if not isinstance(items, list):
            return {"ok": False, "error": "Liste invalide"}
        clean = []
        for it in items[:40]:
            if isinstance(it, dict) and str(it.get("t", "")).strip():
                clean.append({"t": str(it["t"]).strip()[:24], "d": bool(it.get("d"))})
        with self.cond:
            self.shopping = clean
            self._changed()
        return {"ok": True}

    def use_points(self):
        with self.cond:
            c = self.customer
            if not c or c["points"] < POINTS_FOR_DISCOUNT:
                return {"ok": False, "error": "Pas assez de points"}
            if self._subtotal() - self.discount < 1:
                return {"ok": False, "error": "Panier trop petit"}
            c["points"] -= POINTS_FOR_DISCOUNT
            self.discount += 1.0
            self._save_points(c)
            self._changed("Remise fidélité −1,00 €", who="both")
        return {"ok": True}

    def checkout(self, by_phone=True):
        with self.cond:
            if not self.items:
                return {"ok": False, "error": "Panier vide"}
            if self.pending:
                return {"ok": False, "error": "Déposez d'abord les articles en attente"}
            if by_phone and not self.customer:
                return {"ok": False, "error": "Session non connectée"}
            total = self._total()
            c = self.customer if by_phone else None
            gained = int(total * POINTS_PER_EURO) if c else 0
            text = self._ticket(c["name"] if c else None, total, gained)
            rid = db_run("INSERT INTO receipts(customer_id,cart,date,total,points,text) VALUES(?,?,?,?,?,?)",
                         (c["id"] if c else None, CART_ID, datetime.now().isoformat(timespec="seconds"),
                          total, gained, text))
            os.makedirs(FILES_DIR, exist_ok=True)
            with open(os.path.join(FILES_DIR, f"ticket_{rid}.txt"), "w", encoding="utf-8") as f:
                f.write(text)
            if c:
                c["points"] += gained
                if c.get("id"):
                    db_run("UPDATE customers SET points=? WHERE id=?", (c["points"], c["id"]))
                if c.get("uid") and CLOUD:   # ticket + points dans Firebase, avant de libérer le caddie
                    CLOUD.queue(("checkout", c["uid"], c["points"], {
                        "uid": c["uid"], "cart": CART_ID, "label": CART_LABEL, "client": c["name"],
                        "items": [{"name": i["name"], "qty": i["qty"], "price": float(i["price"])} for i in self.items],
                        "discount": float(self.discount), "localId": rid, "total": total, "points": gained,
                        "text": text, "date": datetime.now().astimezone().isoformat(timespec="seconds")}))
                else:
                    self._save_points(c)
            self.receipt = {"id": rid, "total": total, "gained": gained,
                            "user": c["name"] if c else None, "text": text}
            self.screen = "thx"
            self.items, self.pending, self.discount = [], [], 0.0
            self._changed()
            self._schedule_reset()
            return {"ok": True, "receipt": self.receipt}

    def _save_points(self, c):
        if c.get("id"):
            db_run("UPDATE customers SET points=? WHERE id=?", (c["points"], c["id"]))
        if c.get("uid") and CLOUD:
            CLOUD.queue(("points", c["uid"], c["points"]))

    def login_cloud(self, uid, name, points, username=""):
        """Connexion d'un compte client de l'appli en ligne (Firebase), copié dans la base locale."""
        row = db_one("SELECT id FROM customers WHERE uid=?", (uid,))
        if row:
            db_run("UPDATE customers SET name=?, points=? WHERE id=?", (name, int(points or 0), row["id"]))
            lid = row["id"]
        else:
            lid = db_run("INSERT INTO customers(name,ukey,points,created,uid) VALUES(?,?,?,?,?)",
                         (name, "fb:" + uid, int(points or 0), datetime.now().isoformat(timespec="seconds"), uid))
        with self.cond:
            if self.customer and self.customer.get("uid") != uid:
                self._changed("Ce caddie est déjà utilisé", who="phone")
                return
            self.customer = {"id": lid, "uid": uid, "ukey": uid, "name": name, "points": int(points or 0)}
            if self.screen in ("wel", "qr"):
                self.screen = "shop"
            self._changed(f"Bonjour {name} !")

    def notify(self, msg, who="phone"):
        with self.cond:
            self._changed(msg, who=who)

    def release(self):
        """Le client libère le caddie : panier vidé, nouveau QR code."""
        with self.cond:
            self._reset()
            self._changed()
        return {"ok": True}

    def _schedule_reset(self):
        if self.reset_timer:
            self.reset_timer.cancel()

        def go():
            with self.cond:
                self._reset()
                self._changed()
        self.reset_timer = threading.Timer(THANKS_SECONDS, go)
        self.reset_timer.daemon = True
        self.reset_timer.start()

    def _ticket(self, name, total, gained):
        w = 34
        lines = [f"SMART CADDIE · {CART_LABEL.upper()}".center(w),
                 datetime.now().strftime("%d/%m/%Y %H:%M").center(w)]
        if name:
            lines.append(f"Client : {name}")
        lines.append("-" * w)
        for i in self.items:
            label = (f"{i['qty']}x " if i["qty"] > 1 else "") + i["name"]
            price = f"{i['price'] * i['qty']:.2f} €".replace(".", ",")
            lines.append(label[: w - len(price) - 1].ljust(w - len(price)) + price)
        lines.append("-" * w)
        if self.discount:
            lines.append("Remise fidélité".ljust(w - 10) + f"-{self.discount:.2f} €".replace(".", ",").rjust(10))
        lines.append("TOTAL".ljust(w - 10) + f"{total:.2f} €".replace(".", ",").rjust(10))
        if name:
            lines.append("Points gagnés".ljust(w - 10) + f"+{gained}".rjust(10))
        return "\n".join(lines)


CADDIE = None
CLOUD = None
PORT = 5000
IP = "127.0.0.1"


SCHEME = "http"


def phone_url(token):
    if CLOUD:
        return f"{APP_URL}?c={CART_ID}&t={token}"
    return f"{SCHEME}://{IP}:{PORT}/m?t={token}"


# --------------------------------------------------------------------------
# Liaison avec la base en ligne (Firebase) — uniquement la bibliothèque standard
# --------------------------------------------------------------------------
def fs_val(v):
    if isinstance(v, datetime):
        return {"timestampValue": v.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")}
    if v is None:
        return {"nullValue": None}
    if isinstance(v, bool):
        return {"booleanValue": v}
    if isinstance(v, int):
        return {"integerValue": str(v)}
    if isinstance(v, float):
        return {"doubleValue": v}
    if isinstance(v, dict):
        return {"mapValue": {"fields": {k: fs_val(x) for k, x in v.items()}}}
    if isinstance(v, (list, tuple)):
        return {"arrayValue": {"values": [fs_val(x) for x in v]}}
    return {"stringValue": str(v)}


def fs_py(v):
    if "mapValue" in v:
        return {k: fs_py(x) for k, x in v["mapValue"].get("fields", {}).items()}
    if "arrayValue" in v:
        return [fs_py(x) for x in v["arrayValue"].get("values", [])]
    if "integerValue" in v:
        return int(v["integerValue"])
    for k in ("stringValue", "doubleValue", "booleanValue", "timestampValue"):
        if k in v:
            return v[k]
    return None


class Cloud(threading.Thread):
    """Le caddie se connecte à Firebase comme un compte « caddie », pousse son état
    et lit les commandes envoyées par l'appli en ligne (smartcaddie.ptiteeco.fr/app)."""

    def __init__(self):
        super().__init__(daemon=True)
        self.status = "connexion…"
        self.wake = False
        self.uid = self.id_token = self.refresh = None
        self.expires = 0
        self.pushed = -1
        self.since = datetime.now(timezone.utc)
        self.session_uid = None
        self.last_sync = 0
        self.root = f"projects/{FIREBASE_PROJECT}/databases/(default)/documents"
        self.base = "https://firestore.googleapis.com/v1/" + self.root

    # -- HTTP --
    def http(self, method, url, body=None, auth=True, form=False):
        headers = {"Referer": "https://smartcaddie.ptiteeco.fr/"}
        data = None
        if body is not None:
            if form:
                data = "&".join(f"{k}={urllib.parse.quote(str(v))}" for k, v in body.items()).encode()
                headers["Content-Type"] = "application/x-www-form-urlencoded"
            else:
                data = json.dumps(body).encode()
                headers["Content-Type"] = "application/json"
        if auth:
            headers["Authorization"] = "Bearer " + self.token()
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                raw = r.read().decode() or "{}"
                return json.loads(raw)
        except urllib.error.HTTPError as e:
            msg = e.read().decode(errors="replace")[:300]
            if e.code == 404:
                return None
            raise RuntimeError(f"HTTP {e.code} : {msg}")

    def token(self):
        if self.id_token and time.time() < self.expires - 120:
            return self.id_token
        if self.refresh:
            r = self.http("POST", f"https://securetoken.googleapis.com/v1/token?key={FIREBASE_API_KEY}",
                          {"grant_type": "refresh_token", "refresh_token": self.refresh}, auth=False, form=True)
            self.id_token, self.refresh = r["id_token"], r["refresh_token"]
            self.expires = time.time() + int(r.get("expires_in", 3600))
            return self.id_token
        self.sign_in()
        return self.id_token

    def sign_in(self):
        """Compte Firebase du caddie : créé au premier démarrage, gardé dans panier.db."""
        email = db_one("SELECT value FROM settings WHERE key='fb_email'")
        pwd = db_one("SELECT value FROM settings WHERE key='fb_password'")
        idt = "https://identitytoolkit.googleapis.com/v1/accounts:"
        if email and pwd:
            r = self.http("POST", f"{idt}signInWithPassword?key={FIREBASE_API_KEY}",
                          {"email": email["value"], "password": pwd["value"], "returnSecureToken": True}, auth=False)
        else:
            e = f"caddie-{CART_ID.lower()}-{secrets.token_hex(4)}@{EMAIL_DOMAIN}"
            p = secrets.token_urlsafe(24)
            r = self.http("POST", f"{idt}signUp?key={FIREBASE_API_KEY}",
                          {"email": e, "password": p, "returnSecureToken": True}, auth=False)
            db_run("INSERT OR REPLACE INTO settings VALUES('fb_email',?)", (e,))
            db_run("INSERT OR REPLACE INTO settings VALUES('fb_password',?)", (p,))
        self.uid, self.id_token, self.refresh = r["localId"], r["idToken"], r["refreshToken"]
        self.expires = time.time() + int(r.get("expiresIn", 3600))

    # -- Firestore --
    def name(self, path):
        return f"{self.root}/{path}"

    def commit(self, writes):
        return self.http("POST", f"https://firestore.googleapis.com/v1/projects/{FIREBASE_PROJECT}/databases/(default)/documents:commit",
                         {"writes": writes})

    def upd(self, path, fields, exists=None):
        w = {"update": {"name": self.name(path), "fields": {k: fs_val(v) for k, v in fields.items()}},
             "updateMask": {"fieldPaths": list(fields)}}
        if exists is not None:
            w["currentDocument"] = {"exists": exists}
        return w

    def claim(self):
        """Au premier démarrage, ce Raspberry Pi revendique son caddie dans la base."""
        self.token()
        try:
            doc = self.http("GET", f"{self.base}/sc_caddies/{CART_ID}")
        except RuntimeError as e:
            if "HTTP 403" not in str(e):
                raise
            doc = None   # pas encore créé (ou pas à nous : la création échouera)
        if doc:
            owner = fs_py(doc["fields"].get("owner", {}))
            if owner != self.uid:
                raise RuntimeError(f"{CART_ID} appartient déjà à un autre Raspberry Pi : lancez avec --caddie CADDIE_02")
            return
        try:
            self._create_caddie()
        except RuntimeError as e:
            if "HTTP 403" in str(e) or "ALREADY_EXISTS" in str(e) or "HTTP 409" in str(e):
                raise RuntimeError(f"{CART_ID} appartient déjà à un autre Raspberry Pi : lancez avec --caddie CADDIE_02")
            raise

    def _create_caddie(self):
        self.commit([
            {"update": {"name": self.name(f"sc_caddies/{CART_ID}"),
                        "fields": {k: fs_val(v) for k, v in {"owner": self.uid, "token": CADDIE.token, "user": None,
                                                             "state": "", "label": CART_LABEL}.items()}},
             "currentDocument": {"exists": False}},
            {"update": {"name": self.name(f"sc_pis/{self.uid}"), "fields": {"cart": fs_val(CART_ID)}},
             "currentDocument": {"exists": False}},
        ])

    def publish_catalogue(self, codes=None):
        rows = db_all("SELECT * FROM products") if codes is None else \
            [r for c in codes for r in db_all("SELECT * FROM products WHERE barcode=?", (c,))]
        now = datetime.now(timezone.utc)
        writes = [self.upd(f"sc_products/{r['barcode']}", {"name": r["name"], "price": float(r["price"]),
                                                          "kw": r["keyword"] or "", "col": color_for(r["barcode"]),
                                                          "updated": now, "deleted": False})
                  for r in rows]
        if codes is not None:
            known = {r["barcode"] for r in rows}
            writes += [{"delete": self.name(f"sc_products/{c}")} for c in codes if c not in known]
        for i in range(0, len(writes), 400):
            self.commit(writes[i:i + 400])

    def pull_catalogue(self):
        """Copie locale complète du catalogue en ligne (dont les produits ajoutés au téléphone)."""
        q = {"structuredQuery": {"from": [{"collectionId": "sc_products"}]}}
        r = self.http("POST", f"https://firestore.googleapis.com/v1/{self.root}:runQuery", q) or []
        n = 0
        for item in r:
            d = item.get("document")
            if d:
                self.store_product(d["name"].rsplit("/", 1)[1], {k: fs_py(v) for k, v in d.get("fields", {}).items()})
                n += 1
        print(f"  Catalogue : {n} produits copiés depuis la base en ligne")

    @staticmethod
    def store_product(code, f):
        if not code.isdigit():
            return
        if f.get("deleted"):
            db_run("DELETE FROM products WHERE barcode=?", (code,))
        elif f.get("name"):
            db_run("INSERT OR REPLACE INTO products VALUES(?,?,?,?)",
                   (code, str(f["name"])[:40], round(float(f.get("price") or 0), 2), str(f.get("kw") or "")[:24]))

    def fetch_product(self, code):
        """Produit inconnu en local : on regarde tout de suite dans la base en ligne."""
        d = self.http("GET", f"{self.base}/sc_products/{code}", auth=bool(self.uid))
        if d and d.get("fields"):
            self.store_product(code, {k: fs_py(v) for k, v in d["fields"].items()})
            return True
        return False

    def sync_products(self):
        """Récupère les produits ajoutés ou modifiés depuis le mode admin du téléphone."""
        q = {"structuredQuery": {"from": [{"collectionId": "sc_products"}], "where": {"fieldFilter": {
            "field": {"fieldPath": "updated"}, "op": "GREATER_THAN", "value": fs_val(self.since)}}}}
        r = self.http("POST", f"https://firestore.googleapis.com/v1/{self.root}:runQuery", q) or []
        changed = False
        for item in r:
            d = item.get("document")
            if not d:
                continue
            f = {k: fs_py(v) for k, v in d.get("fields", {}).items()}
            code = d["name"].rsplit("/", 1)[1]
            try:
                ts = str(f.get("updated", "")).replace("Z", "")
                if "." in ts:
                    ts = ts.split(".")[0] + "." + ts.split(".")[1][:6]
                up = datetime.fromisoformat(ts).replace(tzinfo=timezone.utc)
                self.since = max(self.since, up)
            except ValueError:
                pass
            if not f.get("by"):          # écrit par un caddie : déjà dans sa base
                continue
            self.store_product(code, f)
            changed = True
        if changed:
            CADDIE.notify("Catalogue mis à jour depuis le téléphone", who="pi")

    def push_state(self):
        with CADDIE.cond:
            v = CADDIE.version
            c = CADDIE.customer
            st = CADDIE.state()
        if v == self.pushed:
            return
        st.pop("url", None)
        uid = c.get("uid") if c else None
        js = json.dumps(st, ensure_ascii=False)
        writes = [self.upd(f"sc_caddies/{CART_ID}", {
            "owner": self.uid, "token": CADDIE.token, "user": uid, "state": js, "label": CART_LABEL})]
        # Session du client : document lisible par son téléphone (sc_sessions/{uid}).
        if self.session_uid and self.session_uid != uid:
            writes.append(self.upd(f"sc_sessions/{self.session_uid}", {"cart": CART_ID, "active": False, "state": ""}))
        if uid:
            writes.append(self.upd(f"sc_sessions/{uid}", {"cart": CART_ID, "active": True, "state": js}))
        self.commit(writes)
        self.session_uid = uid
        self.pushed = v

    def queue(self, job):
        """Envoi à faire vers la base en ligne : gardé dans panier.db tant qu'il n'est pas parti
        (pas d'internet = rien n'est perdu, tout part au retour de la connexion)."""
        db_run("INSERT INTO outbox(job) VALUES(?)", (json.dumps(job, ensure_ascii=False),))
        self.wake = True
        with CADDIE.cond:
            CADDIE.cond.notify_all()

    def run_jobs(self):
        self.wake = False
        for row in db_all("SELECT id, job FROM outbox ORDER BY id"):
            job = json.loads(row["job"])
            if job[0] == "points":
                self.commit([self.upd(f"sc_profiles/{job[1]}", {"points": int(job[2])})])
            elif job[0] == "checkout":
                _, uid, pts, rec = job
                self.commit([self.upd(f"sc_profiles/{uid}", {"points": int(pts)}),
                             {"update": {"name": self.name(f"sc_receipts/{CART_ID}-{rec['localId']}-{secrets.token_hex(3)}"),
                                         "fields": {k: fs_val(v) for k, v in rec.items()}}}])
            elif job[0] == "catalogue":
                self.publish_catalogue(job[1])
            db_run("DELETE FROM outbox WHERE id=?", (row["id"],))

    def poll(self):
        r = self.http("GET", f"{self.base}/sc_caddies/{CART_ID}/commands?pageSize=20&orderBy=at")
        for d in (r or {}).get("documents", []):
            f = {k: fs_py(v) for k, v in d.get("fields", {}).items()}
            try:
                self.handle(f)
            except Exception as e:  # une commande invalide ne bloque pas les autres
                print(f"[Commande] {e}")
            self.http("DELETE", "https://firestore.googleapis.com/v1/" + d["name"])

    def handle(self, f):
        uid, typ = f.get("uid"), f.get("type")
        data = json.loads(f.get("data") or "{}")
        print(f"[Commande] {typ} de {str(uid)[:6]}…")
        if f.get("token") != CADDIE.token:
            print("[Commande] ignorée : QR code d'une ancienne session")
            return CADDIE.notify("QR code expiré : rescannez le caddie")
        if typ == "admin":
            n, last = FAILS.get("admin:" + uid, (0, 0))
            if n >= 5 and time.time() - last < 60:
                return CADDIE.notify("Trop d'essais : réessayez dans une minute")
            if not check_pin(str(data.get("pin", ""))):
                FAILS["admin:" + uid] = (n + 1, time.time())
                return CADDIE.notify("Code admin incorrect")
            FAILS.pop("admin:" + uid, None)
            self.commit([{"update": {"name": self.name(f"sc_admins/{uid}"),
                                     "fields": {"cart": fs_val(CART_ID), "at": fs_val(datetime.now())}}}])
            return CADDIE.notify("Mode admin activé sur ce téléphone")
        if typ == "login":
            prof = self.http("GET", f"{self.base}/sc_profiles/{uid}")
            if not prof:
                return CADDIE.notify("Compte introuvable")
            p = {k: fs_py(v) for k, v in prof["fields"].items()}
            CADDIE.login_cloud(uid, p.get("name") or p.get("username") or "Client", p.get("points", 0), p.get("username", ""))
            if data.get("list") is not None:
                CADDIE.set_list(data["list"])
            if data.get("budget") is not None:
                CADDIE.set_budget(data["budget"])
            return
        c = CADDIE.customer
        if not c or c.get("uid") != uid:
            return CADDIE.notify("Session non connectée")
        r = {"pending": lambda: CADDIE.pend(data.get("barcode")),
             "budget": lambda: CADDIE.set_budget(data.get("budget")),
             "list": lambda: CADDIE.set_list(data.get("items")),
             "use_points": CADDIE.use_points,
             "checkout": CADDIE.checkout,
             "release": CADDIE.release}.get(typ, lambda: {"ok": False, "error": "Commande inconnue"})()
        if r and not r.get("ok") and r.get("error"):
            CADDIE.notify(r["error"])

    def run(self):
        delay, last_poll, ready = 2, 0, False
        while True:
            try:
                if not ready:
                    self.claim()
                    self.pull_catalogue()
                    self.publish_catalogue()
                    ready = True
                    print(f"  Base en ligne : connecté ({CART_ID}, compte {self.uid[:8]}…)")
                ok = True
                for name, fn, due in (("envoi", self.run_jobs, True),
                                      ("état", self.push_state, True),
                                      ("commandes", self.poll, time.time() - last_poll > (1.0 if (CADDIE.screen != "wel" or CADDIE.customer) else 3.0)),
                                      ("catalogue", self.sync_products, time.time() - self.last_sync > 10)):
                    if not due:
                        continue
                    try:          # une étape en erreur n'empêche pas les autres
                        fn()
                        if name == "commandes":
                            last_poll = time.time()
                        if name == "catalogue":
                            self.last_sync = time.time()
                    except Exception as e:
                        ok = False
                        print(f"[Base en ligne] {name} : {str(e)[:200]}")
                        if name == "catalogue":
                            self.last_sync = time.time()
                if ok:
                    delay = 2
                    if self.status != "ok":
                        self.status = "ok"
                        with CADDIE.cond:
                            CADDIE._changed()
                else:
                    raise RuntimeError("connexion instable")
                with CADDIE.cond:
                    CADDIE.cond.wait_for(lambda: CADDIE.version != self.pushed or self.wake, timeout=0.5)
            except Exception as e:
                err = str(e)
                if "appartient déjà" in err:
                    print("[Base en ligne]", err)
                    self.status = "erreur : " + err
                    return
                if err != "connexion instable":
                    print(f"[Base en ligne] {err[:200]}")
                if self.status != "hors ligne":
                    self.status = "hors ligne"
                    with CADDIE.cond:
                        CADDIE._changed()
                time.sleep(delay)
                delay = min(delay * 2, 30)


def https_context(ip):
    """Certificat auto-signé (créé une fois avec openssl) pour activer la caméra du téléphone."""
    cert, key = os.path.join(BASE_DIR, "cert.pem"), os.path.join(BASE_DIR, "key.pem")
    if not (os.path.exists(cert) and os.path.exists(key)):
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key, "-out", cert,
                        "-days", "825", "-subj", "/CN=smartcaddie",
                        "-addext", f"subjectAltName=IP:{ip},IP:127.0.0.1,DNS:localhost"],
                       check=True, capture_output=True)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    return ctx


def qr_svg(text):
    try:
        import qrcode
        import qrcode.image.svg
    except ImportError:
        return None
    img = qrcode.make(text, image_factory=qrcode.image.svg.SvgPathImage, box_size=10, border=1)
    data = img.to_string()
    return data if isinstance(data, bytes) else data.encode()


# --------------------------------------------------------------------------
# Comptes clients (identifiant + code à 4 chiffres, stockés dans panier.db)
# --------------------------------------------------------------------------
FAILS = {}  # identifiant -> (nombre d'échecs, heure du dernier échec)


def norm_user(u):
    return "".join(c for c in str(u or "").strip().lower() if c.isalnum() or c in "._-")[:20]


def code_hash(code, salt=None):
    salt = salt or secrets.token_hex(8)
    return salt + "$" + hashlib.sha256((salt + str(code)).encode()).hexdigest()


def account_public(row):
    return {"ok": True, "ukey": row["ukey"], "username": row["username"],
            "name": row["name"], "points": row["points"]}


def account_register(b):
    user, name, code = norm_user(b.get("username")), str(b.get("name", "")).strip()[:20], str(b.get("code", ""))
    if len(user) < 3:
        return {"ok": False, "error": "Identifiant : 3 caractères minimum (lettres, chiffres)"}
    if not name:
        return {"ok": False, "error": "Prénom manquant"}
    if not (code.isdigit() and len(code) == 4):
        return {"ok": False, "error": "Le code doit faire 4 chiffres"}
    if db_one("SELECT 1 FROM customers WHERE username=?", (user,)):
        return {"ok": False, "error": "Cet identifiant est déjà pris"}
    ukey = secrets.token_urlsafe(18)
    db_run("INSERT INTO customers(name,ukey,points,created,username,code_hash) VALUES(?,?,0,?,?,?)",
           (name, ukey, datetime.now().isoformat(timespec="seconds"), user, code_hash(code)))
    return account_public(db_one("SELECT * FROM customers WHERE ukey=?", (ukey,)))


def account_login(b):
    user, code = norm_user(b.get("username")), str(b.get("code", ""))
    n, last = FAILS.get(user, (0, 0))
    if n >= 5 and time.time() - last < 60:
        return {"ok": False, "error": "Trop d'essais : réessayez dans une minute"}
    row = db_one("SELECT * FROM customers WHERE username=?", (user,))
    ok = False
    if row and row["code_hash"] and "$" in row["code_hash"]:
        salt = row["code_hash"].split("$", 1)[0]
        ok = secrets.compare_digest(code_hash(code, salt), row["code_hash"])
    if not ok:
        FAILS[user] = (n + 1, time.time())
        return {"ok": False, "error": "Identifiant ou code incorrect"}
    FAILS.pop(user, None)
    return account_public(row)


# --------------------------------------------------------------------------
# Mode administrateur (écran du caddie uniquement, protégé par PIN)
# --------------------------------------------------------------------------
ADMIN_TOKENS = {}  # jeton -> expiration
ADMIN_MINUTES = 10


def admin_ok(token):
    exp = ADMIN_TOKENS.get(str(token or ""))
    if exp and exp > datetime.now().timestamp():
        ADMIN_TOKENS[token] = datetime.now().timestamp() + ADMIN_MINUTES * 60
        return True
    ADMIN_TOKENS.pop(str(token or ""), None)
    return False


def admin_action(action, b):
    if action == "login":
        if check_pin(b.get("pin", "")):
            tok = secrets.token_urlsafe(16)
            ADMIN_TOKENS[tok] = datetime.now().timestamp() + ADMIN_MINUTES * 60
            return {"ok": True, "a": tok}
        return {"ok": False, "error": "Code incorrect"}
    if not admin_ok(b.get("a")):
        return {"ok": False, "error": "Session admin expirée", "expired": True}
    if action == "data":
        prods = [dict(r) for r in db_all("SELECT * FROM products ORDER BY name")]
        recs = [dict(r) for r in db_all(
            "SELECT r.id, r.date, r.total, r.points, r.text, c.name AS client FROM receipts r "
            "LEFT JOIN customers c ON c.id = r.customer_id ORDER BY r.id DESC LIMIT 30")]
        return {"ok": True, "products": prods, "receipts": recs}
    if action == "lookup":
        code = "".join(c for c in str(b.get("barcode", "")) if c.isdigit())[:14]
        p = find_product(code)
        if p:
            return {"ok": True, "barcode": code, "name": p["name"], "price": p["price"], "keyword": p["kw"], "known": True}
        return {"ok": True, "barcode": code, "name": openfoodfacts_name(code) or "", "known": False}
    if action == "save":
        code = "".join(c for c in str(b.get("barcode", "")) if c.isdigit())[:14]
        name = str(b.get("name", "")).strip()[:40]
        try:
            price = round(float(str(b.get("price", "")).replace(",", ".")), 2)
        except ValueError:
            price = -1
        if not code or not name or not 0 <= price < 10000:
            return {"ok": False, "error": "Code, nom et prix obligatoires"}
        db_run("INSERT OR REPLACE INTO products VALUES(?,?,?,?)",
               (code, name, price, str(b.get("keyword", "")).strip().lower()[:24]))
        if CLOUD:
            CLOUD.queue(("catalogue", [code]))
        return {"ok": True}
    if action == "delete":
        db_run("DELETE FROM products WHERE barcode=?", (str(b.get("barcode", "")),))
        if CLOUD:
            CLOUD.queue(("catalogue", [str(b.get("barcode", ""))]))
        return {"ok": True}
    if action == "logout":
        ADMIN_TOKENS.pop(str(b.get("a")), None)
        return {"ok": True}
    return {"ok": False, "error": "Action inconnue"}


# --------------------------------------------------------------------------
# Serveur HTTP
# --------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "SmartCaddie/2.0"

    def log_message(self, fmt, *args):
        pass  # console silencieuse ; décommenter pour déboguer

    # -- utilitaires --
    def is_pi(self):
        return OPEN or self.client_address[0] in LOCAL_ADDRESSES

    def send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > 20000:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {}

    # -- GET --
    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path == "/":
            if not self.is_pi():
                return self.send(302, b"", extra={"Location": "/m"})
            return self.send(200, PI_HTML, "text/html; charset=utf-8")
        if u.path == "/m":
            return self.send(200, PHONE_HTML, "text/html; charset=utf-8")
        if u.path == "/icon.svg":
            return self.send(200, ICON_SVG, "image/svg+xml")
        if u.path == "/manifest.webmanifest":
            return self.send(200, MANIFEST, "application/manifest+json")
        if u.path == "/api/qr.svg":
            if not self.is_pi():
                return self.send(403, {"error": "interdit"})
            svg = qr_svg(phone_url(CADDIE.token))
            return self.send(200, svg, "image/svg+xml") if svg else self.send(404, {"error": "qrcode absent"})
        if u.path == "/api/events":
            return self.events(q)
        if u.path == "/api/receipts":
            row = db_one("SELECT id FROM customers WHERE ukey=?", (q.get("k", ""),))
            if not row:
                return self.send(200, [])
            rows = db_all("SELECT id,date,total,points,text FROM receipts WHERE customer_id=? ORDER BY id DESC LIMIT 30",
                          (row["id"],))
            return self.send(200, [dict(r) for r in rows])
        if u.path == "/api/me":
            row = db_one("SELECT name,username,points FROM customers WHERE ukey=?", (q.get("k", ""),))
            return self.send(200, dict(row) if row else {"ok": False})
        if u.path == "/api/product":
            p = find_product("".join(c for c in q.get("code", "") if c.isdigit())[:14])
            return self.send(200, {"ok": True, **p} if p else {"ok": False, "error": "Produit non référencé"})
        self.send(404, {"error": "introuvable"})

    def events(self, q):
        pi = q.get("pi") == "1"
        if pi and not self.is_pi():
            return self.send(403, {"error": "interdit"})
        token = q.get("t", "")
        if not pi and not CADDIE.check(token):
            return self.send(200, "data: {\"ended\": true}\n\n", "text/event-stream")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        last = -1
        try:
            while True:
                with CADDIE.cond:
                    CADDIE.cond.wait_for(lambda: CADDIE.version != last, timeout=15)
                    changed = CADDIE.version != last
                    last = CADDIE.version
                    alive = pi or CADDIE.check(token)
                if not alive:
                    self.wfile.write(b"data: {\"ended\": true}\n\n")
                    self.wfile.flush()
                    return
                if changed:
                    data = json.dumps(CADDIE.state(pi=pi), ensure_ascii=False)
                    self.wfile.write(f"data: {data}\n\n".encode())
                else:
                    self.wfile.write(b": ping\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    # -- POST --
    def do_POST(self):
        path = urlparse(self.path).path
        b = self.body()
        if path.startswith("/api/pi/"):
            if not self.is_pi():
                return self.send(403, {"ok": False, "error": "Réservé à l'écran du caddie"})
            action = path[8:]
            if action == "scan":
                return self.send(200, CADDIE.scan(b.get("barcode")))
            if action == "drop":
                return self.send(200, CADDIE.drop())
            if action == "continue":
                return self.send(200, CADDIE.goto("qr"))
            if action == "back":
                return self.send(200, CADDIE.goto("wel"))
            if action == "quit":
                return self.send(200, CADDIE.release())
            if action == "remove":
                return self.send(200, CADDIE.toggle_remove())
            if action.startswith("admin/"):
                return self.send(200, admin_action(action[6:], b))
            return self.send(404, {"ok": False})
        if path == "/api/account/register":
            return self.send(200, account_register(b))
        if path == "/api/account/login":
            return self.send(200, account_login(b))
        if not CADDIE.check(b.get("t")):
            return self.send(401, {"ok": False, "error": "Session expirée : rescannez le QR du caddie", "ended": True})
        routes = {
            "/api/login": lambda: CADDIE.login(b.get("ukey")),
            "/api/pending": lambda: CADDIE.pend(b.get("barcode")),
            "/api/budget": lambda: CADDIE.set_budget(b.get("budget")),
            "/api/list": lambda: CADDIE.set_list(b.get("items")),
            "/api/use_points": CADDIE.use_points,
            "/api/checkout": CADDIE.checkout,
            "/api/release": CADDIE.release,
        }
        fn = routes.get(path)
        if not fn:
            return self.send(404, {"ok": False})
        if path != "/api/login" and not CADDIE.customer:
            return self.send(401, {"ok": False, "error": "Session non connectée"})
        self.send(200, fn())


# --------------------------------------------------------------------------
# Interfaces (HTML / CSS / JS intégrés, aucun fichier externe)
# --------------------------------------------------------------------------
ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect width="32" height="32" rx="7.5" fill="#1b4f44"/><path d="M6.4 10.7h3.3l3 10h10l2.4-7.4H11" fill="none" stroke="#fff" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"/><circle cx="13.3" cy="24.2" r="1.5" fill="#fff"/><circle cx="21.3" cy="24.2" r="1.5" fill="#fff"/><circle cx="25.1" cy="8" r="1.5" fill="#9fdcc4"/></svg>"""

MANIFEST = json.dumps({
    "name": "Smart Caddie", "short_name": "Caddie", "start_url": "/m",
    "display": "standalone", "background_color": "#fbfaf7", "theme_color": "#1b4f44",
    "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"}],
})

COMMON_CSS = r"""
:root{--ink:#16130f;--mute:#6b655c;--line:#ece8e0;--soft:#f7f5f0;--co:#ff5230;--ok:#0f8a5f;--warn:#e88a00;--bad:#d92d20;--brand:#1b4f44}
*{box-sizing:border-box;margin:0;min-width:0}
body{font:16px/1.45 Inter,"Segoe UI",Roboto,system-ui,sans-serif;color:var(--ink);background:#fbfaf7;-webkit-tap-highlight-color:transparent}
h1,h2,h3{font-family:Sora,Inter,system-ui,sans-serif;line-height:1.08;letter-spacing:-.01em}
button{font:inherit;color:inherit;background:none;border:0;cursor:pointer}
button:disabled{opacity:.4;cursor:default}
.th{width:42px;height:42px;border-radius:12px;display:grid;place-items:center;color:#fff;font-weight:700;flex:none}
.row-i{display:flex;align-items:center;gap:12px;padding:9px 10px;border-radius:12px;background:#fff;border:1px solid var(--line);margin-bottom:8px}
.row-i.new{animation:in .5s cubic-bezier(.2,1.4,.4,1)}
@keyframes in{from{transform:translateX(-30px) scale(.96);opacity:0;background:#ffe3dc}}
.nm{flex:1}.nm b{display:block;font-size:15px;font-weight:600}.nm small{color:var(--mute);font-size:13px}
.pr{font-weight:700;white-space:nowrap}
.qty{font-size:12px;font-weight:600;color:var(--mute);background:#f1eee8;border-radius:8px;padding:1px 7px}
.pend{display:flex;align-items:center;gap:12px;background:#fff3e0;border:2px dashed var(--warn);border-radius:14px;padding:10px 12px;margin-bottom:10px}
.pend small{color:#8a5300;font-size:13px}
.bar{height:10px;border-radius:6px;background:var(--line);margin-top:8px;overflow:hidden}
.bar i{display:block;height:100%;border-radius:6px;transition:width .5s,background .5s}
.ck{width:18px;height:18px;border-radius:6px;border:2px solid #cfc9bd;flex:none;display:grid;place-items:center}
.ck.on{background:var(--ok);border-color:var(--ok)}
.ck.on::after{content:"";width:5px;height:9px;border:solid #fff;border-width:0 2px 2px 0;transform:rotate(45deg) translate(-1px,-1px)}
.done{text-decoration:line-through;color:#a39d94}
.toast{position:fixed;left:50%;bottom:22px;transform:translateX(-50%);background:var(--ink);color:#fff;padding:10px 18px;border-radius:999px;font-weight:600;font-size:15px;animation:tst 2.6s forwards;white-space:nowrap;z-index:50;max-width:92vw;overflow:hidden;text-overflow:ellipsis}
@keyframes tst{0%{opacity:0;transform:translate(-50%,20px)}10%,85%{opacity:1;transform:translate(-50%,0)}100%{opacity:0}}
.ring{width:90px;height:90px;border-radius:50%;background:var(--ok);display:grid;place-items:center;margin:0 auto 18px;animation:pop .6s cubic-bezier(.2,1.6,.4,1)}
@keyframes pop{from{transform:scale(.3);opacity:0}}
.tk{font:12.5px/1.5 "JetBrains Mono",Consolas,monospace;background:#fff;padding:12px;border-radius:4px;white-space:pre;overflow-x:auto;border-top:3px dashed #d9d3c8;text-align:left}
@media (prefers-reduced-motion:reduce){*,*::before,*::after{animation:none!important;transition:none!important}}
"""

COMMON_JS = r"""
const ICON=`__ICON__`;
const eur=x=>Number(x||0).toLocaleString('fr-FR',{style:'currency',currency:'EUR'});
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const ini=n=>String(n).replace(/[^A-Za-zÀ-ÿŒœ]/g,'').slice(0,2);
const now=()=>new Date().toLocaleTimeString('fr-FR',{hour:'2-digit',minute:'2-digit'});
const CHECK='<svg width="44" height="44" viewBox="0 0 24 24"><path d="M5 12.5l4.5 4.5L19 7.5" fill="none" stroke="#fff" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/></svg>';
function toast(msg){document.querySelectorAll('.toast').forEach(x=>x.remove());const t=document.createElement('div');t.className='toast';t.textContent=msg;document.body.appendChild(t);setTimeout(()=>t.remove(),2600)}
async function post(url,body){try{const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})});return await r.json()}catch(e){return{ok:false,error:'Caddie injoignable'}}}
function budBar(S){const r=S.budget?S.total/S.budget:0,c=r>=1?'var(--bad)':r>=.75?'var(--warn)':'var(--ok)';
return{w:Math.min(100,r*100),c,txt:!S.budget?'Pas de budget':r>=1?'Dépassé de '+eur(S.total-S.budget):'Reste '+eur(S.budget-S.total)}}
function itemRow(i,last){return `<div class="row-i${last===i.code?' new':''}"><div class="th" style="background:${esc(i.col)}">${esc(ini(i.name))}</div><div class="nm"><b>${esc(i.name)}</b><small>${eur(i.price)}${i.qty>1?' · <span class="qty">×'+i.qty+'</span>':''}</small></div><div class="pr">${eur(i.price*i.qty)}</div></div>`}
"""

PI_HTML = r"""<!DOCTYPE html><html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=800,height=480,initial-scale=1">
<title>Smart Caddie · écran</title><link rel="icon" href="/icon.svg">
<style>__CSS__
html,body{width:100%;height:100%;overflow:hidden;user-select:none;-webkit-user-select:none}
#app{width:100vw;height:100vh;display:flex;flex-direction:column}
.pt{height:56px;flex:none;display:flex;align-items:center;gap:12px;padding:0 20px;border-bottom:1px solid var(--line);background:#fff}
.lg{display:flex;align-items:center;gap:8px;font:800 18px Sora,Inter,sans-serif}.lg svg{width:30px;height:30px}
.pill{margin-left:auto;display:flex;align-items:center;gap:6px;font-size:13px;font-weight:600;padding:6px 12px;border-radius:999px;background:#f1eee8;color:var(--mute)}
.pill.on{background:#dff3ea;color:#0b6b49}.pill .d{width:8px;height:8px;border-radius:50%;background:currentColor}
.pill.off{background:#fde4e1;color:#b42318}
.clk{font-weight:700;color:var(--mute)}
.main{flex:1;min-height:0}
.hi{height:100%;display:grid;place-items:center;text-align:center}
.hi .lgo{width:110px;height:110px;margin:0 auto 22px;display:block;border-radius:28px;touch-action:none}
.hi .lgo svg{width:110px;height:110px}
.hi h2{font-size:64px;font-weight:800}.hi p{font-size:20px;color:var(--mute);margin:10px 0 30px}
.big{height:64px;padding:0 44px;border-radius:18px;font:700 20px Sora,Inter,sans-serif;background:var(--brand);color:#fff}
.big.lt{background:#f1eee8;color:var(--ink);height:52px;padding:0 24px;font-size:16px}
.qrs{height:100%;display:grid;grid-template-columns:1fr 300px;align-items:center;padding:0 40px;gap:30px}
.qrs h2{font-size:34px;font-weight:800}
.qrs ol{padding-left:22px;margin:16px 0 26px;font-size:17px;color:var(--mute)}.qrs li{margin:6px 0}
.qr{background:#fff;border-radius:22px;padding:16px;box-shadow:0 20px 40px -20px rgba(0,0,0,.25);text-align:center;border:1px solid var(--line)}
.qr img{width:250px;height:250px;display:block;margin:0 auto;image-rendering:pixelated}
.qr small{display:block;font:11px Consolas,monospace;color:var(--mute);margin-top:6px;word-break:break-all}
.shop{height:100%;display:grid;grid-template-columns:1fr 290px;grid-template-rows:minmax(0,1fr)}
.lst{padding:16px 20px;overflow:auto;border-right:1px solid var(--line)}
.lh{display:flex;align-items:baseline;justify-content:space-between;margin-bottom:10px}.lh h3{font-size:22px}.lh span{color:var(--mute);font-size:14px}
.pend{animation:pulse 1.6s infinite}@keyframes pulse{50%{border-color:#ffd08a}}
.pend button{height:44px;padding:0 14px;border-radius:12px;background:var(--warn);color:#fff;font-weight:700}
.rm{display:flex;align-items:center;gap:12px;background:#fde4e1;border:2px solid var(--bad);color:#912018;border-radius:14px;padding:10px 12px;margin-bottom:10px;font-weight:700;animation:pulse2 1.2s infinite}
.rm span{flex:1}.rm button{height:40px;padding:0 14px;border-radius:10px;background:#fff;color:#912018;font-weight:700}
@keyframes pulse2{50%{border-color:#f7a59c}}
.empty{height:280px;display:grid;place-items:center;text-align:center;color:var(--mute)}.empty b{display:block;font:700 20px Sora,Inter,sans-serif;color:var(--ink);margin-top:10px}
.side{padding:14px;display:flex;flex-direction:column;gap:10px;background:var(--soft);min-height:0}
.tot{background:var(--ink);color:#fff;border-radius:18px;padding:12px 18px;flex:none}
.tot small{opacity:.7;font-size:13px}.tot .v{font:800 38px Sora,Inter,sans-serif;line-height:1.1}
.tot .ds{font-size:13px;color:#ffb4a3}
.bud{background:#fff;border-radius:14px;padding:10px 14px;border:1px solid var(--line);flex:none}
.bud .t{display:flex;justify-content:space-between;font-size:13px;font-weight:600}
.sl{background:#fff;border-radius:14px;padding:10px 14px;border:1px solid var(--line);flex:1;min-height:0;overflow:auto;font-size:14px}
.sl b{font-size:13px;color:var(--mute);font-weight:600}.sl div{display:flex;align-items:center;gap:8px;padding:3px 0}
.btns{display:grid;grid-template-columns:1fr;gap:8px;flex:none}
.pay{height:46px;border-radius:14px;background:var(--line);color:var(--mute);font:600 14px Inter,sans-serif}
.rmb{height:46px;border-radius:14px;background:#fff;border:2px solid var(--bad);color:var(--bad);font:700 15px Inter,sans-serif}
.rmb.on{background:var(--bad);color:#fff}
.b2{display:grid;grid-template-columns:1fr 1fr;gap:8px}
.qb{height:46px;border-radius:14px;background:var(--ink);color:#fff;font:700 15px Inter,sans-serif}
.qc{background:#fff;border-radius:22px;padding:22px 24px;width:400px;text-align:center}.qc h3{font-size:24px}.qc p{color:var(--mute);margin:8px 0 18px}
.qc .row{display:grid;grid-template-columns:1fr 1fr;gap:10px}.qc button{height:56px;border-radius:14px;font:700 17px Inter,sans-serif}
.qc .yes{background:var(--bad);color:#fff}.qc .no{background:#f1eee8}
.thx{height:100%;display:grid;place-items:center;text-align:center}
.thx h2{font-size:40px;font-weight:800}.thx p{font-size:18px;color:var(--mute);margin-top:10px}
/* overlays : PIN, administration, clavier virtuel */
.ov{position:fixed;inset:0;background:rgba(22,19,15,.55);display:grid;place-items:center;z-index:30;animation:fd .15s}
@keyframes fd{from{opacity:0}}
.pin{background:#fff;border-radius:22px;padding:20px 24px;width:320px;text-align:center}
.pin h3{font-size:20px}.dots{display:flex;justify-content:center;gap:12px;margin:14px 0}
.dots i{width:14px;height:14px;border-radius:50%;border:2px solid var(--brand)}.dots i.f{background:var(--brand)}
.pin.err{animation:shk .35s}@keyframes shk{25%{transform:translateX(-10px)}75%{transform:translateX(10px)}}
.pad{display:grid;grid-template-columns:repeat(3,1fr);gap:8px}
.pad button{height:56px;border-radius:14px;background:#f1eee8;font:700 22px Sora,Inter,sans-serif}
.pad .okk{background:var(--brand);color:#fff;font-size:16px}
.adm{position:fixed;inset:0;background:#fbfaf7;z-index:31;display:flex;flex-direction:column}
.ah{height:56px;flex:none;display:flex;align-items:center;gap:8px;padding:0 14px;background:var(--brand);color:#fff}
.ah h3{font-size:18px;margin-right:10px}
.ah button{height:40px;padding:0 14px;border-radius:10px;background:rgba(255,255,255,.12);font-weight:600;font-size:14px}
.ah button.on{background:#fff;color:var(--brand)}.ah .sp{flex:1}
.ab{flex:1;min-height:0;display:grid;grid-template-columns:340px 1fr;grid-template-rows:minmax(0,1fr)}
.af{padding:14px;border-right:1px solid var(--line);overflow:auto}
.fl{display:block;width:100%;text-align:left;background:#fff;border:2px solid var(--line);border-radius:12px;padding:5px 12px;margin-bottom:8px;min-height:50px}
.fl small{display:block;font-size:11px;font-weight:600;color:var(--mute)}.fl span{font-size:16px;min-height:22px;display:block}
.fl.on{border-color:var(--brand)}.fl.on span::after{content:"|";color:var(--brand);animation:bl 1s steps(1) infinite}
@keyframes bl{50%{opacity:0}}
.fa{display:flex;gap:8px}.fa button{flex:1;height:46px;border-radius:12px;font-weight:700}
.sv{background:var(--brand);color:#fff}.cl{background:#f1eee8}
.al{overflow:auto;padding:10px 14px}
.pr-r{display:flex;align-items:center;gap:10px;padding:8px 6px;border-bottom:1px solid var(--line);font-size:14px}
.pr-r .nm small{font-family:Consolas,monospace}
.pr-r .del{width:40px;height:40px;border-radius:10px;color:var(--bad);font-size:22px}
.pr-r .ed{height:36px;padding:0 10px;border-radius:10px;background:#f1eee8;font-size:13px;font-weight:600}
.rc{display:block;width:100%;text-align:left;padding:10px 8px;border-bottom:1px solid var(--line);font-size:14px}
.rc.on{background:#dff3ea}
.kb{position:fixed;left:340px;right:0;bottom:0;background:#d8d4cc;padding:6px;z-index:32;display:grid;gap:5px}
.kb div{display:flex;gap:5px;justify-content:center}
.kb button{flex:1;max-width:72px;height:42px;border-radius:8px;background:#fff;font:600 18px Inter,sans-serif;box-shadow:0 1px 0 rgba(0,0,0,.2)}
.kb .w{max-width:110px;background:#ece8e0;font-size:14px}.kb .sp{max-width:300px}.kb .go{background:var(--brand);color:#fff;max-width:110px;font-size:14px}
</style></head><body><div id="app"></div><div id="ovl"></div>
<script>__JS__
let S=null,lastEv=0,online=false;const app=document.getElementById('app'),ovl=document.getElementById('ovl');
/* ---------- écrans client ---------- */
function render(){if(!S){app.innerHTML='<div class="thx"><p>Démarrage…</p></div>';return}
const on=!!S.user;
let h=`<div class="pt"><div class="lg" data-admin>${ICON}Smart Caddie</div><div class="pill ${!online||(S.cloud&&S.cloud!=='ok')?'off':on?'on':''}"><span class="d"></span>${!online?'Hors ligne':S.cloud&&S.cloud!=='ok'?'Internet : '+esc(S.cloud):on?esc(S.user)+' connecté':esc(S.cart)+' · libre'}</div><div class="clk" id="clk">${now()}</div></div><div class="main">`;
if(S.screen==='wel'){h+=`<div class="hi"><div><span class="lgo" data-admin>${ICON}</span><h2>Bonjour !</h2><p>Vos courses, sans file d'attente.</p><button class="big" data-a="continue">Continuer</button></div></div>`}
else if(S.screen==='qr'){h+=`<div class="qrs"><div><h2>Connectez votre téléphone</h2><ol><li>Ouvrez l'appli Smart Caddie ou l'appareil photo.</li><li>Scannez ce QR code.</li><li>Connectez-vous à votre compte client.</li></ol><button class="big lt" data-a="back">Retour</button></div><div class="qr"><img src="/api/qr.svg?s=${S.sid}" alt="QR code de connexion" onerror="this.replaceWith(Object.assign(document.createElement('p'),{textContent:'Installez qrcode : pip install qrcode'}))"><small>${esc(S.url)}</small></div></div>`}
else if(S.screen==='thx'){const r=S.receipt||{};h+=`<div class="thx"><div><div class="ring">${CHECK}</div><h2>Merci${r.user?' '+esc(r.user):''} !</h2><p>${r.user?'Paiement de '+eur(r.total)+' accepté · +'+r.gained+' points':'Total '+eur(r.total)}</p><p style="font-size:15px">Ticket n°${esc(r.id)} · laissez le caddie au point de retour.</p></div></div>`}
else{const b=budBar(S);
h+=`<div class="shop"><div class="lst"><div class="lh"><h3>Mon panier</h3><span>${S.count} article${S.count>1?'s':''}</span></div>`;
if(S.remove)h+=`<div class="rm"><span>Mode retrait : scannez l'article à retirer</span><button data-a="remove">Annuler</button></div>`;
h+=S.pending.map((p,i)=>`<div class="pend"><div class="th" style="background:${esc(p.col)}">${esc(ini(p.name))}</div><div class="nm"><b>Déposez : ${esc(p.name)}</b><small>Scanné sur le téléphone</small></div>${i===0?'<button data-a="drop">C\'est fait</button>':''}</div>`).join('');
h+=S.items.length?S.items.slice().reverse().map(i=>itemRow(i,S.last)).join(''):(S.pending.length?'':`<div class="empty"><div>${ICON.replace('viewBox','width="64" height="64" viewBox')}<b>Panier vide</b>Scannez votre premier produit</div></div>`);
h+=`</div><div class="side"><div class="tot"><small>Total</small><div class="v">${eur(S.total)}</div>${S.disc?`<div class="ds">Remise fidélité −${eur(S.disc)}</div>`:''}</div>
<div class="bud"><div class="t"><span>Budget ${eur(S.budget)}</span><span style="color:${b.c}">${b.txt}</span></div><div class="bar"><i style="width:${b.w}%;background:${b.c}"></i></div></div>
<div class="sl"><b>Liste de courses</b>${S.list.length?S.list.map(l=>`<div class="${l.d?'done':''}"><span class="ck${l.d?' on':''}"></span>${esc(l.t)}</div>`).join(''):'<div style="color:#a39d94">Ajoutez-la depuis le téléphone</div>'}</div>
<div class="btns"><div class="b2"><button class="rmb${S.remove?' on':''}" data-a="remove"${S.items.length?'':' disabled'}>${S.remove?'Annuler':'Retirer'}</button><button class="qb" data-q>Quitter</button></div><button class="pay" disabled>${on?'Paiement sur votre téléphone':'Reconnectez votre téléphone'}</button></div></div></div>`}
app.innerHTML=h+'</div>'}
app.addEventListener('click',e=>{if(e.target.closest('[data-q]')){O={k:'quit'};drawO()}});
app.addEventListener('click',async e=>{const b=e.target.closest('[data-a]');if(!b||b.disabled)return;const r=await post('/api/pi/'+b.dataset.a);if(r&&!r.ok&&r.error)toast(r.error)});

/* ---------- accès admin discret : appui long (2 s) sur le logo ---------- */
let lp=null;
app.addEventListener('pointerdown',e=>{if(!e.target.closest('[data-admin]'))return;lp=setTimeout(()=>{lp=null;openPin()},2000)});
['pointerup','pointerleave','pointercancel'].forEach(t=>app.addEventListener(t,()=>{if(lp){clearTimeout(lp);lp=null}}));
app.addEventListener('contextmenu',e=>e.preventDefault());

let O=null; // overlay : {k:'pin',v} ou {k:'adm',...}
function openPin(){O={k:'pin',v:'',err:false};drawO()}
const FIELDS=[['barcode','Code-barres (scannez avec la douchette)'],['name','Nom du produit'],['price','Prix en €'],['keyword','Mot-clé de la liste (ex. lait)']];
const blank=()=>({barcode:'',name:'',price:'',keyword:''});
const KB=['1234567890','azertyuiop','qsdfghjklm','wxcvbn,.-'];
function drawO(){if(!O){ovl.innerHTML='';return}
if(O.k==='quit'){ovl.innerHTML=`<div class="ov"><div class="qc"><h3>Quitter le caddie ?</h3><p>${S&&S.count?'Le panier ('+S.count+' article'+(S.count>1?'s':'')+') sera vidé et le téléphone déconnecté. Pensez à remettre les articles en rayon.':'Le téléphone sera déconnecté du caddie.'}</p><div class="row"><button class="no" data-qx>Annuler</button><button class="yes" data-qy>Quitter</button></div></div></div>`;return}
if(O.k==='pin'){ovl.innerHTML=`<div class="ov"><div class="pin${O.err?' err':''}"><h3>Code administrateur</h3><div class="dots">${[0,1,2,3,4,5,6,7].slice(0,Math.max(4,O.v.length)).map(i=>`<i class="${i<O.v.length?'f':''}"></i>`).join('')}</div><div class="pad">${[1,2,3,4,5,6,7,8,9].map(n=>`<button data-p="${n}">${n}</button>`).join('')}<button data-p="del" aria-label="Effacer">⌫</button><button data-p="0">0</button><button class="okk" data-p="ok">OK</button></div><button class="big lt" style="margin-top:10px;width:100%" data-p="x">Annuler</button></div></div>`;return}
let h=`<div class="adm"><div class="ah"><h3>Administration</h3><button class="${O.tab==='p'?'on':''}" data-o="tab-p">Produits</button><button class="${O.tab==='t'?'on':''}" data-o="tab-t">Tickets</button><span class="sp"></span><button data-o="fs">${document.fullscreenElement?'Quitter le plein écran':'Plein écran'}</button><button data-o="quit">Quitter</button></div><div class="ab">`;
if(O.tab==='p'){h+=`<div class="af">${FIELDS.map(([k,l])=>`<button class="fl${O.f===k?' on':''}" data-f="${k}"><small>${l}</small><span>${esc(O.form[k])}</span></button>`).join('')}<div class="fa"><button class="cl" data-o="clear">Vider</button><button class="sv" data-o="save">Enregistrer</button></div>${O.info?`<p class="note" style="margin-top:8px;font-size:13px;color:var(--mute)">${esc(O.info)}</p>`:''}</div>
<div class="al">${O.products.map(p=>`<div class="pr-r"><div class="nm"><b>${esc(p.name)}</b><small>${esc(p.barcode)}${p.keyword?' · '+esc(p.keyword):''}</small></div><div class="pr">${eur(p.price)}</div><button class="ed" data-e="${esc(p.barcode)}">Modifier</button><button class="del" data-d="${esc(p.barcode)}" aria-label="Supprimer">×</button></div>`).join('')||'<p>Aucun produit.</p>'}</div>`}
else{const sel=O.receipts.find(r=>r.id===O.rid);h+=`<div class="al" style="border-right:1px solid var(--line)">${O.receipts.map(r=>`<button class="rc${r.id===O.rid?' on':''}" data-r="${r.id}"><b>n°${r.id} · ${eur(r.total)}</b><br><small>${esc(new Date(r.date).toLocaleString('fr-FR',{dateStyle:'short',timeStyle:'short'}))} · ${esc(r.client||'sans compte')}</small></button>`).join('')||'<p>Aucun ticket.</p>'}</div><div class="al">${sel?`<div class="tk">${esc(sel.text)}</div>`:'<p class="note">Touchez un ticket pour l\'afficher.</p>'}</div>`}
h+='</div></div>';
if(O.tab==='p'&&O.f)h+=`<div class="kb">${KB.map(r=>`<div>${[...r].map(c=>`<button data-k="${c}">${O.up?c.toUpperCase():c}</button>`).join('')}</div>`).join('')}<div><button class="w" data-k="up">${O.up?'abc':'ABC'}</button><button class="sp" data-k=" ">espace</button><button class="w" data-k="del">⌫</button><button class="go" data-k="ok">OK</button></div></div>`;
ovl.innerHTML=h}
async function adm(action,body){const r=await post('/api/pi/admin/'+action,Object.assign({a:O&&O.a},body||{}));if(r&&r.expired){O=null;drawO();toast('Session admin expirée')}return r}
async function reload(){const r=await adm('data');if(r&&r.ok){O.products=r.products;O.receipts=r.receipts;drawO()}}
async function lookup(code){O.form=blank();O.form.barcode=code;O.info='Recherche…';drawO();const r=await adm('lookup',{barcode:code});if(!r||!r.ok)return;
O.form={barcode:r.barcode,name:r.name||'',price:r.price!=null?String(r.price).replace('.',','):'',keyword:r.keyword||''};O.info=r.known?'Produit déjà au catalogue : modifiez et enregistrez.':r.name?'Nom trouvé sur Open Food Facts : ajoutez le prix.':'Produit inconnu : saisissez le nom et le prix.';O.f=r.known?null:(r.name?'price':'name');drawO()}
ovl.addEventListener('click',async e=>{const b=e.target.closest('button');if(!b||!O)return;
if(b.dataset.qx!==undefined){O=null;return drawO()}
if(b.dataset.qy!==undefined){O=null;drawO();const r=await post('/api/pi/quit');if(r&&r.ok)toast('Caddie libéré, à bientôt !');return}
if(b.dataset.p){const p=b.dataset.p;if(p==='x'){O=null;return drawO()}if(p==='del')O.v=O.v.slice(0,-1);else if(p==='ok'){const r=await post('/api/pi/admin/login',{pin:O.v});if(r&&r.ok){O={k:'adm',a:r.a,tab:'p',form:blank(),f:null,up:false,products:[],receipts:[],rid:null,info:''};await reload();return}O.v='';O.err=true;drawO();O.err=false;return}else if(O.v.length<8)O.v+=p;return drawO()}
if(b.dataset.f){O.f=b.dataset.f;return drawO()}
if(b.dataset.k){const k=b.dataset.k,f=O.f;if(k==='ok')O.f=null;else if(k==='up')O.up=!O.up;else if(k==='del')O.form[f]=O.form[f].slice(0,-1);else if(O.form[f].length<40){let c=O.up?k.toUpperCase():k;if(f==='barcode'&&!/[0-9]/.test(c))return;if(f==='price'&&!/[0-9,.]/.test(c))return;O.form[f]+=c;if(O.up&&/[a-z]/i.test(c))O.up=false}return drawO()}
if(b.dataset.e){const p=O.products.find(x=>x.barcode===b.dataset.e);O.form={barcode:p.barcode,name:p.name,price:String(p.price).replace('.',','),keyword:p.keyword||''};O.info='Modification de '+p.name;O.f=null;return drawO()}
if(b.dataset.d){if(O.confirmDel!==b.dataset.d){O.confirmDel=b.dataset.d;toast('Touchez × encore une fois pour supprimer');setTimeout(()=>{if(O)O.confirmDel=null},3000);return}const r=await adm('delete',{barcode:b.dataset.d});if(r&&r.ok){toast('Produit supprimé');reload()}return}
if(b.dataset.r){O.rid=+b.dataset.r;return drawO()}
const o=b.dataset.o;
if(o==='tab-p'||o==='tab-t'){O.tab=o.slice(-1);O.f=null;await reload()}
if(o==='clear'){O.form=blank();O.info='';O.f='barcode';drawO()}
if(o==='save'){const r=await adm('save',O.form);if(r&&r.ok){toast('Produit enregistré : '+O.form.name);O.form=blank();O.info='';O.f=null;reload()}else if(r)toast(r.error)}
if(o==='fs'){try{document.fullscreenElement?await document.exitFullscreen():await document.documentElement.requestFullscreen()}catch(err){toast('Plein écran indisponible')}drawO()}
if(o==='quit'){await adm('logout');O=null;drawO()}});

/* ---------- douchette USB : elle « tape » le code puis Entrée ---------- */
let buf='',bufT=0;
/* Douchette réglée en clavier américain (QWERTY) sur une Pi en AZERTY : la touche « 1 » arrive
   comme « & », « 2 » comme « é », etc. On lit donc la touche physique (e.code = Digit1…),
   avec en secours la table AZERTY -> chiffres. */
const AZ={'&':'1','é':'2','"':'3',"'":'4','(':'5','-':'6','è':'7','_':'8','ç':'9','à':'0','§':'6','!':'8'};
function digitOf(e){let m=/^(?:Digit|Numpad)([0-9])$/.exec(e.code||'');if(m)return m[1];if(/^[0-9]$/.test(e.key))return e.key;return AZ[e.key]||null}
document.addEventListener('keydown',async e=>{if(e.key==='Enter'||e.code==='Enter'||e.code==='NumpadEnter'||e.keyCode===13){e.preventDefault();const code=buf;buf='';if(code.length<6)return;
if(O&&O.k==='adm'){O.tab='p';return lookup(code)}if(O)return;
const r=await post('/api/pi/scan',{barcode:code});if(r&&!r.ok)toast(r.error+(r.name?' : '+r.name:''));return}
const d=digitOf(e);if(d!==null){e.preventDefault();if(Date.now()-bufT>500)buf='';buf+=d;bufT=Date.now()}});

function connect(){const es=new EventSource('/api/events?pi=1');
es.onopen=()=>{online=true;render()};
es.onmessage=e=>{const d=JSON.parse(e.data);if(d.ended)return;S=d;online=true;render();
if(S.event&&S.event.id>lastEv){if(lastEv&&S.event.who!=='phone')toast(S.event.msg);lastEv=S.event.id}};
es.onerror=()=>{online=false;render()}}
setInterval(()=>{const c=document.getElementById('clk');if(c)c.textContent=now()},20000);
render();connect();
</script></body></html>"""

PHONE_HTML = r"""<!DOCTYPE html><html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#1b4f44"><title>Smart Caddie</title>
<link rel="icon" href="/icon.svg"><link rel="manifest" href="/manifest.webmanifest">
<style>__CSS__
html,body{height:100%}
#app{height:100%;display:flex;flex-direction:column;max-width:520px;margin:0 auto}
.top{flex:none;display:flex;align-items:center;gap:8px;padding:max(10px,env(safe-area-inset-top)) 18px 8px;font:800 16px Sora,Inter,sans-serif}
.top svg{width:26px;height:26px}.st{margin-left:auto;font:600 12px Inter,sans-serif;padding:5px 10px;border-radius:999px;background:#f1eee8;color:var(--mute)}
.st.on{background:#dff3ea;color:#0b6b49}.st.off{background:#fde4e1;color:#b42318}
.pc{flex:1;overflow:auto;padding:4px 18px 18px}
.pc h3{font-size:24px;font-weight:800}
.nav{flex:none;display:grid;grid-template-columns:repeat(4,1fr);border-top:1px solid var(--line);background:#fff;padding:6px 6px max(10px,env(safe-area-inset-bottom))}
.nav button{display:flex;flex-direction:column;align-items:center;gap:2px;font-size:11px;font-weight:600;color:#8a847a;min-height:50px;justify-content:center;border-radius:12px;transition:transform .15s}
.nav button.on{color:var(--brand)}.nav svg{width:22px;height:22px}.nav button:active{transform:scale(.9)}
.hello small{display:block;color:var(--mute);font-size:13px}.hello{margin:4px 0 14px}
.mt{background:var(--brand);color:#fff;border-radius:20px;padding:16px 18px;margin-bottom:12px}
.mt .v{font:800 36px Sora,Inter,sans-serif;line-height:1.1}.mt small{opacity:.8;font-size:13px}.mt .bar{background:rgba(255,255,255,.2)}
.card{background:#fff;border:1px solid var(--line);border-radius:18px;padding:16px;margin:10px 0}
.pts{display:flex;align-items:center;gap:10px;background:#fff;border:1px solid var(--line);border-radius:16px;padding:10px 12px;margin:10px 0}
.pts b{font:700 18px Sora,Inter,sans-serif;color:var(--brand)}.pts span{flex:1;font-size:13px;color:var(--mute);line-height:1.3}
.sm{height:40px;padding:0 12px;border-radius:10px;background:#dff3ea;color:#0b6b49;font-weight:600;font-size:13px}
.cta{width:100%;height:54px;border-radius:16px;background:var(--co);color:#fff;font:700 17px Sora,Inter,sans-serif;margin-top:10px}
.cta.dark{background:var(--ink)}.cta.green{background:var(--brand)}.cta.flat{background:none;color:var(--mute);height:44px;font:600 14px Inter,sans-serif}
.cta:disabled{background:var(--line);color:#a39d94}
.seg{display:grid;grid-template-columns:1fr 1fr;background:#f1eee8;border-radius:14px;padding:4px;margin:16px 0 8px}
.seg button{height:42px;border-radius:10px;font-weight:600;color:var(--mute)}.seg button.on{background:#fff;color:var(--ink);box-shadow:0 1px 3px rgba(0,0,0,.08)}
label.f{display:block;font-size:13px;font-weight:600;color:var(--mute);margin-top:10px}
label.f input{display:block;width:100%;margin-top:4px}
input.in,.fld input,label.f input{height:48px;border-radius:12px;border:1px solid #d9d3c8;padding:0 12px;font:16px Inter,sans-serif;background:#fff;color:var(--ink)}
.fld{display:flex;gap:8px;margin:10px 0}.fld input{flex:1}
.step{display:flex;align-items:center;justify-content:space-between;background:#fff;border:1px solid var(--line);border-radius:16px;padding:10px 12px;margin:10px 0}
.step b{font:800 26px Sora,Inter,sans-serif}.step button{width:46px;height:46px;border-radius:12px;background:#f1eee8;font:700 22px Sora,Inter,sans-serif}
.li{display:flex;align-items:center;gap:6px;border-bottom:1px solid var(--line)}
.li>button:first-child{display:flex;gap:10px;align-items:center;flex:1;text-align:left;padding:12px 4px;font-size:15px}
.li .x{color:#a39d94;font-size:22px;width:44px;height:44px}
.rc{background:#fff;border:1px solid var(--line);border-radius:14px;padding:12px;margin:8px 0;width:100%;text-align:left;display:block}
.rc b{font:700 16px Sora,Inter,sans-serif}.rc small{color:var(--mute);font-size:13px}.rc .tk{margin-top:8px}
.cam{position:relative;height:230px;border-radius:20px;overflow:hidden;background:radial-gradient(circle at 50% 40%,#2c4f46,#0f1f1b);margin:10px 0;display:grid;place-items:center;color:#fff;font-weight:600;text-align:center;width:100%}
.cam video{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}
.cam::after{content:"";position:absolute;left:40px;right:40px;height:2px;background:#9fdcc4;box-shadow:0 0 12px #9fdcc4;animation:las 1.6s ease-in-out infinite alternate;top:40px;z-index:2}
.cam span{position:relative;z-index:3;padding:0 20px}
@keyframes las{to{top:190px}}
.found{display:flex;align-items:center;gap:12px}
.note{font-size:13px;color:var(--mute)}
.sheet{position:fixed;inset:0;background:rgba(22,19,15,.45);display:flex;align-items:flex-end;justify-content:center;z-index:40;animation:fade .2s}
.sheet>div{background:#fbfaf7;width:100%;max-width:520px;border-radius:26px 26px 0 0;padding:22px 20px max(26px,env(safe-area-inset-bottom));animation:up .35s cubic-bezier(.2,1.2,.4,1);max-height:90vh;overflow:auto}
@keyframes up{from{transform:translateY(100%)}}@keyframes fade{from{opacity:0}}
.spin{width:44px;height:44px;border-radius:50%;border:4px solid var(--line);border-top-color:var(--brand);animation:sp 1s linear infinite;margin:20px auto}
@keyframes sp{to{transform:rotate(360deg)}}
.toast{bottom:calc(84px + env(safe-area-inset-bottom))}
</style></head><body><div id="app"></div>
<script>__JS__
/* ---------- base de données du téléphone (IndexedDB, repli localStorage) ---------- */
const DB=(()=>{let dbp=null;const open=()=>dbp||(dbp=new Promise((ok,ko)=>{try{const r=indexedDB.open('smartcaddie',1);r.onupgradeneeded=()=>r.result.createObjectStore('kv');r.onsuccess=()=>ok(r.result);r.onerror=()=>ko(r.error)}catch(e){ko(e)}}));
const ls={get:k=>{try{const v=localStorage.getItem('sc_'+k);return v?JSON.parse(v):undefined}catch(e){}},set:(k,v)=>{try{v===undefined?localStorage.removeItem('sc_'+k):localStorage.setItem('sc_'+k,JSON.stringify(v))}catch(e){}}};
const tx=(mode,fn)=>open().then(db=>new Promise((ok,ko)=>{const t=db.transaction('kv',mode),st=t.objectStore('kv'),r=fn(st);t.oncomplete=()=>ok(r&&r.result);t.onerror=()=>ko(t.error)}));
return{get:k=>tx('readonly',st=>st.get(k)).catch(()=>ls.get(k)),set:(k,v)=>tx('readwrite',st=>v===undefined?st.delete(k):st.put(v,k)).catch(()=>ls.set(k,v))}})();

const app=document.getElementById('app');
let A=null,T=null,S=null,tab='cart',sheet=null,lastEv=0,es=null,online=true,authMode='login',openRc=null,found=null,linking=false;
let L={list:[],budget:40,tickets:[]};
const IC={cart:'<path d="M3 4h2.5l2.2 10.5h10.6L20.5 7H7" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/><circle cx="9" cy="19" r="1.6" fill="currentColor"/><circle cx="17" cy="19" r="1.6" fill="currentColor"/>',
scan:'<path d="M4 8V5a1 1 0 011-1h3M16 4h3a1 1 0 011 1v3M20 16v3a1 1 0 01-1 1h-3M8 20H5a1 1 0 01-1-1v-3M7 12h10" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>',
list:'<path d="M9 6h11M9 12h11M9 18h11M4 6h.01M4 12h.01M4 18h.01" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"/>',
me:'<circle cx="12" cy="8" r="4" fill="none" stroke="currentColor" stroke-width="2"/><path d="M4 21c1.5-4 4.5-6 8-6s6.5 2 8 6" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>'};
const vib=()=>{try{navigator.vibrate&&navigator.vibrate(15)}catch(e){}};
async function getJSON(u){try{const r=await fetch(u);online=true;return await r.json()}catch(e){online=false;return null}}
const api=(p,b)=>post(p,Object.assign({t:T},b||{})).then(r=>{if(r&&r.error==='Caddie injoignable')online=false;if(r&&r.ended)endCart();else if(r&&!r.ok&&r.error)toast(r.error);return r});
const saveL=()=>{DB.set('list',L.list);DB.set('budget',L.budget)};

/* ---------- compte ---------- */
async function refreshMe(){if(!A)return;const me=await getJSON('/api/me?k='+encodeURIComponent(A.ukey));
if(me&&me.ok===false){toast('Compte introuvable sur ce caddie : reconnectez-vous');return logout()}
if(me&&me.name){A=Object.assign(A,me);DB.set('account',A)}
const rec=await getJSON('/api/receipts?k='+encodeURIComponent(A.ukey));if(Array.isArray(rec)){L.tickets=rec;DB.set('tickets',rec)}}
async function logout(){if(T)await api('/api/release').catch(()=>{});endCart();A=null;authMode='login';L={list:[],budget:40,tickets:[]};for(const k of['account','tickets','list','budget','token'])await DB.set(k,undefined);render()}

/* ---------- caddie ---------- */
function setToken(t){if(!t||t===T)return;T=t;DB.set('token',T);toast('Caddie trouvé');tab='cart';connect()}
function endCart(){T=null;DB.set('token',undefined);if(es){es.close();es=null}S=null;render()}
function connect(){if(!T||!A)return render();if(es)es.close();
es=new EventSource('/api/events?t='+encodeURIComponent(T));
es.onopen=()=>{online=true};
es.onmessage=async e=>{const d=JSON.parse(e.data);if(d.ended){endCart();refreshMe().then(render);return}
const first=!S;S=d;online=true;
if(first&&S.user&&S.user!==A.name){toast('Ce caddie est déjà utilisé');return endCart()}
if(!S.user&&!linking){linking=true;const r=await api('/api/login',{ukey:A.ukey});linking=false;
 if(r&&r.ok&&first){if(L.list.length&&!S.list.length)api('/api/list',{items:L.list});api('/api/budget',{budget:L.budget})}
 if(r&&r.account===false)logout();if(!r||!r.ok)return endCart()}
if(S.user){L.list=S.list;L.budget=S.budget;saveL();A.points=S.points}
if(S.event&&S.event.id>lastEv){if(lastEv&&S.event.who!=='pi')toast(S.event.msg);lastEv=S.event.id}
render()};
es.onerror=()=>{online=false;render()}}

/* ---------- scanner (caméra en direct si HTTPS, sinon photo ou saisie) ---------- */
const canLive=()=>window.isSecureContext&&navigator.mediaDevices&&navigator.mediaDevices.getUserMedia&&('BarcodeDetector' in window);
let cam=null;
async function startCam(){if(cam||!canLive())return;const v=document.createElement('video');v.setAttribute('playsinline','');v.muted=true;
try{const stream=await navigator.mediaDevices.getUserMedia({video:{facingMode:'environment'}});v.srcObject=stream;await v.play();
const det=new BarcodeDetector({formats:['ean_13','ean_8','upc_a','upc_e','qr_code']});let last='',lastT=0;
cam={v,stream,timer:setInterval(async()=>{try{const c=await det.detect(v);if(!c.length)return;const raw=c[0].rawValue;if(raw===last&&Date.now()-lastT<2500)return;last=raw;lastT=Date.now();vib();onCode(c[0].format,raw)}catch(e){}},350)};placeCam()}
catch(e){toast('Caméra indisponible : utilisez la saisie');cam=null}}
function stopCam(){if(!cam)return;clearInterval(cam.timer);cam.stream.getTracks().forEach(t=>t.stop());cam.v.remove();cam=null}
function placeCam(){const slot=document.getElementById('camslot');if(slot&&cam){slot.appendChild(cam.v);cam.v.play().catch(()=>{})}}
function onCode(format,raw){if(format==='qr_code'){try{const u=new URL(raw);const t=u.searchParams.get('t');if(t){stopCam();return setToken(t)}}catch(e){}return toast('QR code non reconnu')}onBarcode(raw)}
async function onBarcode(code){code=String(code).replace(/\D/g,'');if(!code)return;
if(T&&S){const r=await api('/api/pending',{barcode:code});if(r&&r.ok){toast('Ajouté : '+r.name+' · déposez-le dans le caddie')}return}
const p=await getJSON('/api/product?code='+code);if(!p){toast('Hors ligne');return}if(!p.ok){toast('Produit non référencé');return}found=p;render()}

/* ---------- affichage ---------- */
function render(){const keep={};app.querySelectorAll('input[id]').forEach(i=>keep[i.id]=i.value);const foc=document.activeElement&&document.activeElement.id;
const sc=app.querySelector('.pc'),top=sc?sc.scrollTop:0,on=!!(T&&S&&S.user);
let h=`<div class="top">${ICON}Smart Caddie<span class="st ${!online?'off':on?'on':''}">${!online?'Hors ligne':on?esc(S.cart)+' connecté':'Pas de caddie'}</span></div><div class="pc">`;
if(!A){h+=`<div style="text-align:center;padding-top:10px">${ICON.replace('viewBox','width="64" height="64" viewBox')}<h3 style="margin-top:10px">Bienvenue</h3><p class="note">Votre compte garde vos points, vos tickets et votre liste. Il est enregistré sur le caddie et dans ce téléphone.</p></div>
<div class="seg"><button class="${authMode==='login'?'on':''}" data-m="login">Se connecter</button><button class="${authMode==='reg'?'on':''}" data-m="reg">Créer un compte</button></div><form id="auth">
<label class="f">Identifiant<input id="au" autocomplete="username" autocapitalize="none" maxlength="20" placeholder="ex. ylies35"></label>
${authMode==='reg'?'<label class="f">Prénom<input id="an" autocomplete="given-name" maxlength="20" placeholder="Votre prénom"></label>':''}
<label class="f">Code à 4 chiffres<input id="ac" type="password" inputmode="numeric" pattern="[0-9]*" maxlength="4" autocomplete="${authMode==='reg'?'new-password':'current-password'}"></label>
${authMode==='reg'?'<label class="f">Confirmer le code<input id="ac2" type="password" inputmode="numeric" pattern="[0-9]*" maxlength="4" autocomplete="new-password"></label>':''}
<button class="cta green">${authMode==='reg'?'Créer mon compte':'Me connecter'}</button></form>`}
else if(tab==='cart'&&!on){h+=`<div class="hello"><small>${esc(A.username)}</small><h3>Bonjour ${esc(A.name)}</h3></div><div class="pts"><b>${A.points||0} pts</b><span>100 points = 1 € de remise<br>1 € dépensé = 10 points</span></div>
<div class="card" style="text-align:center">${T?'<div class="spin"></div><b>Connexion au caddie…</b>':`<b style="font:700 18px Sora,Inter,sans-serif">Aucun caddie connecté</b><p class="note" style="margin:6px 0 4px">Sur l'écran du caddie, touchez « Continuer », puis scannez le QR code${canLive()?' avec le scanner de l\'appli':' avec l\'appareil photo du téléphone'}.</p>${canLive()?'<button class="cta green" data-a="scanqr">Scanner le QR du caddie</button>':''}`}</div>
<p class="note">En attendant, préparez votre liste et votre budget, ou vérifiez un prix avec le scanner.</p>`}
else if(tab==='cart'){const b=budBar(S);
h+=`<div class="hello"><small>${esc(S.cart)} · en direct</small><h3>Bonjour ${esc(S.user)}</h3></div><div class="mt"><small>Total du panier · ${S.count} article${S.count>1?'s':''}</small><div class="v">${eur(S.total)}</div>${S.disc?`<small>Remise fidélité −${eur(S.disc)}</small>`:''}<div class="bar"><i style="width:${b.w}%;background:${b.c==='var(--ok)'?'#9fdcc4':b.c}"></i></div><small style="display:block;margin-top:6px">${b.txt} · budget ${eur(S.budget)}</small></div>`;
h+=`<div class="pts"><b>${S.points} pts</b><span>${S.step} points = 1 € de remise<br>1 € dépensé = ${S.rate} points</span><button class="sm" data-a="use"${S.points>=S.step&&S.sub-S.disc>=1?'':' disabled'}>Utiliser ${S.step}</button></div>`;
h+=S.pending.map(p=>`<div class="pend"><div class="th" style="background:${esc(p.col)}">${esc(ini(p.name))}</div><div class="nm"><b style="font-size:14px">${esc(p.name)}</b><small>À déposer dans le caddie</small></div></div>`).join('');
h+=S.items.slice().reverse().map(i=>itemRow(i,S.last)).join('')||'<p class="note" style="text-align:center;margin:24px 0">Panier vide. Scannez un produit avec le téléphone ou la douchette du caddie.</p>';
h+=`<button class="cta" data-a="pay"${S.items.length&&!S.pending.length?'':' disabled'}>${S.pending.length?'Déposez les articles en attente':'Payer '+eur(S.total)}</button><button class="cta flat" data-a="quit">Libérer le caddie</button>`}
else if(tab==='scan'){h+=`<h3>Scanner</h3><p class="note">${on?'Le produit scanné s\'ajoute au caddie.':'Sans caddie : vérifiez un prix, ou scannez le QR code d\'un caddie.'}</p>`;
h+=canLive()?(cam?'<div class="cam" id="camslot"></div>':'<button class="cam" data-a="cam"><span>Activer la caméra</span></button>'):`<label class="cam" for="ph"><span>Prendre en photo le code-barres</span></label><input type="file" id="ph" accept="image/*" capture="environment" hidden>`;
if(found)h+=`<div class="card found"><div class="th" style="background:${esc(found.col)}">${esc(ini(found.name))}</div><div class="nm"><b>${esc(found.name)}</b><small>${esc(found.code)}</small></div><div class="pr" style="font-size:20px">${eur(found.price)}</div></div><button class="cta green" data-a="addlist">Ajouter à ma liste</button>`;
h+=`<p class="note" style="margin-top:12px">Ou tapez le code (les chiffres sous le code-barres) :</p><form class="fld" id="fc"><input id="code" inputmode="numeric" placeholder="3017620422003" maxlength="14"><button class="sm" style="height:48px;background:var(--ink);color:#fff">OK</button></form>`;
if(!canLive())h+='<p class="note">Scan en direct : lancez le caddie avec --https.</p>'}
else if(tab==='list'){h+=`<h3>Budget et liste</h3><div class="step"><button data-a="b-" aria-label="Baisser le budget">−</button><div style="text-align:center"><small class="note">Budget maximum</small><br><b>${eur(L.budget)}</b></div><button data-a="b+" aria-label="Augmenter le budget">+</button></div><form class="fld" id="fl"><input id="li" placeholder="Ajouter à la liste (ex. lait)" maxlength="24"><button class="sm" style="height:48px;background:var(--ink);color:#fff">Ajouter</button></form>${L.list.map((l,i)=>`<div class="li"><button data-l="${i}"><span class="ck${l.d?' on':''}"></span><span class="${l.d?'done':''}">${esc(l.t)}</span></button><button class="x" data-del="${i}" aria-label="Supprimer">×</button></div>`).join('')}<p class="note" style="margin-top:10px">${on?'La liste s\'affiche sur l\'écran du caddie et se coche toute seule au scan.':'Enregistrée dans ce téléphone : elle sera envoyée au prochain caddie.'}</p>`}
else{h+=`<h3>Mon compte</h3><div class="card"><b style="font:700 18px Sora,Inter,sans-serif">${esc(A.name)}</b><p class="note">Identifiant : ${esc(A.username)}</p><div class="pts" style="margin:10px 0 0"><b>${A.points||0} pts</b><span>soit ${eur(Math.floor((A.points||0)/100))} de remise disponible</span></div></div>
<h3 style="font-size:19px;margin-top:18px">Mes tickets</h3>`+(L.tickets.length?L.tickets.map((r,i)=>`<button class="rc" data-r="${i}"><b>${eur(r.total)}</b> <small>· ${esc(new Date(r.date).toLocaleString('fr-FR',{dateStyle:'short',timeStyle:'short'}))} · +${r.points} pts</small>${openRc===i?`<div class="tk">${esc(r.text)}</div>`:''}</button>`).join(''):'<p class="note">Aucun ticket pour l\'instant.</p>')+`<button class="cta flat" data-a="logout">Se déconnecter de ce téléphone</button>`}
h+='</div>';
if(A)h+=`<div class="nav">${[['cart','Caddie'],['scan','Scanner'],['list','Liste'],['me','Compte']].map(([k,l])=>`<button class="${tab===k?'on':''}" data-t="${k}"><svg viewBox="0 0 24 24">${IC[k]}</svg>${l}</button>`).join('')}</div>`;
if(sheet==='pay'&&S)h+=`<div class="sheet"><div><h3 style="font-size:22px">Confirmer le paiement</h3><p class="note">${S.count} articles · ${esc(S.cart)}</p><div style="font:800 40px Sora,Inter,sans-serif;margin:10px 0">${eur(S.total)}</div><p style="font-size:14px;color:#0b6b49">+${Math.floor(S.total*S.rate)} points de fidélité</p><button class="cta" data-a="confirm">Payer</button><button class="cta flat" data-a="close">Annuler</button><p class="note" style="text-align:center">Démo : aucun vrai paiement n'est effectué.</p></div></div>`;
if(sheet==='quit'&&S)h+=`<div class="sheet"><div><h3 style="font-size:22px">Libérer le caddie ?</h3><p class="note" style="margin:8px 0 4px">Le panier (${S.count} article${S.count>1?'s':''}) sera vidé. Remettez les articles en rayon.</p><button class="cta" data-a="quit">Libérer et vider</button><button class="cta flat" data-a="close">Annuler</button></div></div>`;
if(sheet==='wait')h+=`<div class="sheet"><div style="text-align:center"><div class="spin"></div><b>Paiement en cours…</b></div></div>`;
if(sheet&&sheet.text)h+=`<div class="sheet"><div style="text-align:center"><div class="ring" style="width:70px;height:70px">${CHECK}</div><h3 style="font-size:22px">Paiement accepté</h3><p class="note" style="margin:6px 0 10px">${eur(sheet.total)} · +${sheet.gained} points</p><div class="tk">${esc(sheet.text)}</div><button class="cta dark" data-a="close">Terminé</button></div></div>`;
app.innerHTML=h;for(const k in keep){const i=document.getElementById(k);if(i)i.value=keep[k]}if(foc){const f=document.getElementById(foc);if(f)f.focus()}
const n=app.querySelector('.pc');if(n)n.scrollTop=top;placeCam()}

/* ---------- actions ---------- */
app.addEventListener('click',async e=>{const b=e.target.closest('button');if(!b||b.disabled)return;vib();
if(b.dataset.m){authMode=b.dataset.m;return render()}
if(b.dataset.t){if(b.dataset.t!=='scan')stopCam();tab=b.dataset.t;found=null;if(tab==='me')refreshMe().then(render);return render()}
if(b.dataset.r){openRc=openRc===+b.dataset.r?null:+b.dataset.r;return render()}
if(b.dataset.l){L.list[+b.dataset.l].d=!L.list[+b.dataset.l].d;saveL();if(S&&T)api('/api/list',{items:L.list});return render()}
if(b.dataset.del){L.list.splice(+b.dataset.del,1);saveL();if(S&&T)api('/api/list',{items:L.list});return render()}
const a=b.dataset.a;
if(a==='cam')return startCam().then(render);
if(a==='scanqr'){tab='scan';render();return startCam().then(render)}
if(a==='addlist'&&found){const t=found.kw||found.name;if(!L.list.some(l=>l.t.toLowerCase()===t.toLowerCase()))L.list.push({t,d:false});saveL();if(S&&T)api('/api/list',{items:L.list});toast('Ajouté à la liste : '+t);found=null;return render()}
if(a==='use')api('/api/use_points');
if(a==='pay'){sheet='pay';render()}
if(a==='confirm'){sheet='wait';render();const r=await api('/api/checkout');if(r&&r.ok){sheet=r.receipt;L.tickets.unshift({id:r.receipt.id,date:new Date().toISOString(),total:r.receipt.total,points:r.receipt.gained,text:r.receipt.text});DB.set('tickets',L.tickets);A.points=(A.points||0)+r.receipt.gained;DB.set('account',A);L.list=L.list.filter(l=>!l.d);saveL();endCart()}else sheet=null;render()}
if(a==='close'){sheet=null;render()}
if(a==='quit'){if(S&&S.count&&sheet!=='quit'){sheet='quit';return render()}sheet=null;await api('/api/release');endCart()}
if(a==='b-'){L.budget=Math.max(0,L.budget-5);saveL();if(S&&T)api('/api/budget',{budget:L.budget});render()}
if(a==='b+'){L.budget+=5;saveL();if(S&&T)api('/api/budget',{budget:L.budget});render()}
if(a==='logout')logout()});
app.addEventListener('submit',async e=>{e.preventDefault();const v=id=>(document.getElementById(id)||{}).value||'';
if(e.target.id==='auth'){const u=v('au').trim(),c=v('ac');
 if(authMode==='reg'&&c!==v('ac2'))return toast('Les deux codes sont différents');
 const r=await post(authMode==='reg'?'/api/account/register':'/api/account/login',{username:u,code:c,name:v('an').trim()});
 if(!r||!r.ok)return toast(r?r.error:'Caddie injoignable');
 A={ukey:r.ukey,username:r.username,name:r.name,points:r.points};await DB.set('account',A);toast(authMode==='reg'?'Compte créé':'Bonjour '+r.name+' !');tab='cart';await refreshMe();connect();return render()}
if(e.target.id==='fl'){const t=v('li').trim();if(!t)return;L.list.push({t,d:false});saveL();if(S&&T)api('/api/list',{items:L.list});document.getElementById('li').value='';render()}
if(e.target.id==='fc'){const c=v('code');document.getElementById('code').value='';onBarcode(c)}});
app.addEventListener('change',async e=>{if(e.target.id!=='ph'||!e.target.files[0])return;
if(!('BarcodeDetector' in window))return toast('Lecture photo non gérée ici : tapez le code');
try{const bmp=await createImageBitmap(e.target.files[0]);const c=await new BarcodeDetector({formats:['ean_13','ean_8','upc_a','upc_e','qr_code']}).detect(bmp);
if(!c.length)return toast('Code non lu, réessayez');onCode(c[0].format,c[0].rawValue)}catch(err){toast('Lecture impossible : tapez le code')}});

/* ---------- démarrage : on lit d'abord la base du téléphone ---------- */
(async()=>{const q=new URLSearchParams(location.search);const qt=q.get('t');if(qt)history.replaceState(null,'','/m');
A=await DB.get('account')||null;L.list=await DB.get('list')||[];L.budget=(await DB.get('budget'))??40;L.tickets=await DB.get('tickets')||[];
T=qt||await DB.get('token')||null;if(T)DB.set('token',T);
render();if(A){await refreshMe();connect()}else if(T)toast('Connectez-vous pour utiliser ce caddie');render()})();
</script></body></html>"""


def build_pages():
    global PI_HTML, PHONE_HTML
    js = COMMON_JS.replace("__ICON__", ICON_SVG)
    PI_HTML = PI_HTML.replace("__CSS__", COMMON_CSS).replace("__JS__", js)
    PHONE_HTML = PHONE_HTML.replace("__CSS__", COMMON_CSS).replace("__JS__", js)


# --------------------------------------------------------------------------
# Lancement
# --------------------------------------------------------------------------
def main():
    global CADDIE, PORT, IP, OPEN
    ap = argparse.ArgumentParser(description="Smart Caddie — serveur du caddie connecté")
    ap.add_argument("--port", type=int, default=5000)
    ap.add_argument("--ouvert", action="store_true", help="autorise l'écran du caddie depuis un autre appareil")
    ap.add_argument("--https", action="store_true", help="HTTPS auto-signé (mode --local) : caméra du téléphone")
    ap.add_argument("--local", action="store_true", help="sans internet : l'appli téléphone est servie par la Pi")
    ap.add_argument("--caddie", default="CADDIE_01", help="identifiant du caddie (un par Raspberry Pi)")
    ap.add_argument("--ajouter", nargs=3, metavar=("CODE", "NOM", "PRIX"), help="ajoute ou modifie un produit")
    ap.add_argument("--mot-cle", default="", help="mot de la liste de courses coché par ce produit (avec --ajouter)")
    ap.add_argument("--catalogue", action="store_true", help="affiche le catalogue")
    ap.add_argument("--pin", help="change le code PIN du mode administrateur")
    a = ap.parse_args()

    db_init()
    if a.ajouter:
        code, name, price = a.ajouter
        db_run("INSERT OR REPLACE INTO products VALUES(?,?,?,?)",
               (code, name, round(float(price.replace(",", ".")), 2), a.mot_cle))
        print(f"OK : {code}  {name}  {float(price.replace(',', '.')):.2f} €")
        return
    if a.pin:
        if not (a.pin.isdigit() and 4 <= len(a.pin) <= 8):
            print("Le PIN doit faire 4 à 8 chiffres.")
            return
        db_run("INSERT OR REPLACE INTO settings VALUES('pin',?)", (hash_pin(a.pin),))
        print("PIN administrateur modifié.")
        return
    if a.catalogue:
        for r in db_all("SELECT * FROM products ORDER BY name"):
            print(f"{r['barcode']:>14}  {r['price']:6.2f} €  {r['name']}")
        return

    global SCHEME, CLOUD, CART_ID, CART_LABEL
    CART_ID = "".join(c for c in a.caddie.upper() if c.isalnum() or c == "_")[:20] or "CADDIE_01"
    CART_LABEL = "Caddie " + (CART_ID.split("_")[-1].lstrip("0") or "1")
    PORT, OPEN, IP = a.port, a.ouvert, local_ip()
    SCHEME = "https" if a.https else "http"
    build_pages()
    CADDIE = Caddie()
    if not a.local:
        CLOUD = Cloud()
        CLOUD.start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    srv.daemon_threads = True
    if a.https:
        srv.socket = https_context(IP).wrap_socket(srv.socket, server_side=True)
    print("Smart Caddie démarré")
    print(f"  Écran du caddie : {SCHEME}://localhost:{PORT}"
          + ("   (Chromium : ajouter --ignore-certificate-errors)" if a.https else ""))
    print(f"  Appli téléphone : {SCHEME}://{IP}:{PORT}/m  (ou scanner le QR code d'un caddie)")
    try:
        import qrcode  # noqa: F401
    except ImportError:
        print("  (Astuce : pip install qrcode pour afficher le QR code)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nArrêt.")


if __name__ == "__main__":
    main()
