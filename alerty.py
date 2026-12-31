"""Dotykacka Alerts v2: read-only POS monitoring, durable SQLite outbox."""
import os
import json
import time
import threading
import logging
import sqlite3
import urllib.request
import urllib.parse
import urllib.error
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

LOG = logging.getLogger("alerts")
UTC = timezone.utc
TZ = ZoneInfo("Europe/Warsaw")
CANCEL = (1 << 1) | (1 << 2)
PAID_PART = 1 << 6
STRUCTURAL_SOURCE = (1 << 4) | (1 << 17)  # MERGED, MOVED_FROM
ORDER_FALLBACK_EXCLUSIONS = (1 << 0) | STRUCTURAL_SOURCE | (1 << 18)
PAYMENTS = {"900000001": "Gotówka", "900000002": "Karta",
            "900000009": "Przelew", "900000012": "Rozchód"}
ENTITIES = ("orders", "order-items", "money-logs")

def now():
    return datetime.now(UTC)

def stamp(d):
    return d.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")

def dt(v):
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=UTC)
    except (ValueError, TypeError):
        return None

def event_time(r):
    return dt(r.get("versionDate") or r.get("created"))

def money(v, fallback=Decimal(0)):
    try:
        d = Decimal(str(v))
        return d if d.is_finite() else fallback
    except (InvalidOperation, TypeError, ValueError):
        return fallback

def fmt(v):
    return f"{money(v):.2f} zł"

def ident(v):
    return str(v) if v is not None else ""

def flags(r):
    return int(money(r.get("flags")))

def canceled(r):
    return bool(flags(r) & CANCEL or str(r.get("status", "")).lower() == "canceled"
                and not flags(r) & ORDER_FALLBACK_EXCLUSIONS or r.get("canceledDate") and not flags(r) & ORDER_FALLBACK_EXCLUSIONS)

def structural(r):
    return bool(flags(r) & ORDER_FALLBACK_EXCLUSIONS and not flags(r) & CANCEL)

def num(r, name, fallback=None):
    v = r.get(name)
    return money(v if v is not None else fallback)

def value(r):
    return num(r, "totalValueRounded")

def item_value(r):
    return num(r, "totalPriceWithVat", num(r, "quantity") * num(r, "billedUnitPriceWithVat", r.get("unitPriceWithVat")))

def discount(r):
    return max(Decimal(0), num(r, "quantity") * (num(r, "unitPriceWithVat") -
                 num(r, "billedUnitPriceWithVat", r.get("unitPriceWithVat"))))

def local_time(v):
    d = dt(v)
    return d.astimezone(TZ).strftime("%d.%m.%Y %H:%M:%S") if d else "nieznany"

class Config:
    def __init__(self):
        self.cloud = os.getenv("DOTYPOS_CLOUD_ID", "").strip()
        self.refresh = os.getenv("DOTYPOS_REFRESH_TOKEN", "").strip()
        self.bot = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        self.chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
        self.users = {v.strip() for v in os.getenv("TELEGRAM_ALLOWED_USERS", "").split(",") if v.strip()}
        self.delete_webhook = os.getenv("TELEGRAM_DELETE_WEBHOOK", "1") == "1"
        self.name = os.getenv("RESTAURANT_NAME", "Gospoda Dzikie Fiołki")
        self.interval = max(10, int(os.getenv("INTERWAL_SEKUND", "60")))
        self.discount = money(os.getenv("PROG_RABATU_PROCENT", "5"))
        self.payout = money(os.getenv("PROG_WYPLATY_KW", "100"))
        self.daily_discount = money(os.getenv("PROG_RABATOW_DZIEN", "150"))
        self.late = int(os.getenv("STORNO_PO_MINUTACH", "30"))
        self.void_count = int(os.getenv("STORNA_NA_GODZINE", "5"))
        self.report_time = datetime.strptime(os.getenv("REPORT_TIME", "21:30"), "%H:%M").time()
        close = os.getenv("REGISTER_CLOSE_CHECK_TIME", "").strip()
        self.close_time = datetime.strptime(close, "%H:%M").time() if close else None
        self.directory = Path(os.getenv("DATA_DIR", "/data"))
        self.overlap = timedelta(minutes=10)
        self.bootstrap = timedelta(hours=int(os.getenv("INITIAL_LOOKBACK_HOURS", "48")))
        self.alert_history = os.getenv("ALERT_HISTORY", "0") == "1"

    def validate(self):
        if not all((self.cloud, self.refresh, self.bot, self.chat)):
            raise ValueError("Ustaw DOTYPOS_CLOUD_ID, DOTYPOS_REFRESH_TOKEN, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID")

class Http:
    def request(self, url, method="GET", headers=None, data=None, missing=False, retry=True):
        for attempt in range(4 if retry else 1):
            try:
                body = json.dumps(data).encode() if data is not None else None
                req = urllib.request.Request(url, data=body, method=method,
                        headers={"Content-Type": "application/json", **(headers or {})})
                with urllib.request.urlopen(req, timeout=20) as resp:
                    return json.load(resp)
            except urllib.error.HTTPError as e:
                if e.code == 404 and missing:
                    return None
                if e.code not in (429, 500, 502, 503, 504) or attempt == 3 or not retry:
                    raise
                delay = e.headers.get("Retry-After")
                time.sleep(min(60, int(delay)) if delay and delay.isdigit() else 2 ** attempt)
            except (OSError, TimeoutError):
                if attempt == 3 or not retry:
                    raise
                time.sleep(2 ** attempt)

class Dotypos:
    def __init__(self, cfg, http=None):
        self.cfg, self.http = cfg, http or Http()
        self.token, self.expires = "", 0
        self.base = "https://api.dotykacka.cz/v2/"

    def auth(self):
        if not self.token or time.monotonic() >= self.expires:
            r = self.http.request(self.base + "signin/token", "POST",
                    {"Authorization": "User " + self.cfg.refresh}, {"_cloudId": int(self.cfg.cloud)})
            self.token = r["accessToken"]
            self.expires = time.monotonic() + 240
        return self.token

    def get(self, endpoint, params=None, missing=False):
        url = self.base + "clouds/" + self.cfg.cloud + "/" + endpoint
        if params:
            url += "?" + urllib.parse.urlencode(params)
        for attempt in range(2):
            try:
                return self.http.request(url, headers={"Authorization": "Bearer " + self.auth()}, missing=missing)
            except urllib.error.HTTPError as e:
                if e.code != 401 or attempt:
                    raise
                self.token = ""

    def pages(self, endpoint, params=None, *, missing=True):
        page = 1
        while True:
            resp = self.get(endpoint, {**(params or {}), "limit": 100, "page": page}, missing=missing)
            if resp is None and missing:
                break
            if not isinstance(resp, dict) or not isinstance(resp.get("data"), list):
                raise ValueError("Nieprawidłowy format strony: " + endpoint)
            data = resp["data"]
            yield from data
            if len(data) < 100:
                break
            page += 1

    def changes(self, ep, start):
        return list(self.pages(ep, {"filter": "versionDate|gteq|" + stamp(start),
                                    "sort": "versionDate"}, missing=False))

    def open_orders(self):
        return list(self.pages("orders", {"namedFilter": "openOrders"}, missing=False))


# Supplemental catalog sync is isolated from transaction cursors and alerts.
EXTRA_ENTITIES = ("categories", "product-ingredients", "warehouses", "suppliers",
                  "discount-groups", "branches", "daily-menus", "attendances")
EXTRA_FIELDS = {
    "categories": "id name deleted display vat margin maxDiscount",
    "product-ingredients": "id _parentProductId _productId deleted quantity unit",
    "warehouses": "id name deleted enabled",
    "suppliers": "id name deleted display",
    "discount-groups": "id name deleted discountPercent display",
    "branches": "id name deleted display",
    "daily-menus": "id deleted validFrom validUntil",
    "attendances": "id _branchId _employeeId created deleted event",
    "warehouse-products": "id _warehouseId _categoryId _supplierId name deleted display unit unitMeasurement currency vat priceWithoutVat priceWithVat purchasePriceWithoutVat minimumQuantity stockQuantityStatus stockStatusVersionDate stockDeduct stockOverdraft",
}

class ExtraCatalog:
    """One additional GET every three minutes; commit only complete datasets."""
    def __init__(self, store, api):
        self.s, self.api = store, api
        self.last = None
        self.index = 0
        self.job = None

    def endpoints(self):
        warehouses = sorted({ident(r.get("id")) for r in self.s.all("warehouses")
                             if not r.get("deleted") and r.get("enabled") is not False
                             and ident(r.get("id")).isascii() and ident(r.get("id")).isdigit()})
        return list(EXTRA_ENTITIES) + [f"warehouses/{i}/products" for i in warehouses]

    def step(self, at=None):
        at = at or now()
        if self.last is not None and at-self.last < timedelta(minutes=3):
            return
        self.last = at
        if self.job is None:
            endpoints = self.endpoints()
            ep = endpoints[self.index % len(endpoints)]
            self.index += 1
            self.job = (ep, 1, {}, at)
        ep, page, rows, started = self.job
        kind = ep if ep in EXTRA_FIELDS else "warehouse-products"
        try:
            # Reuse the token from the successful main sync; never retry or reauthenticate here.
            if not self.api.token or time.monotonic() >= self.api.expires:
                return
            params = {"limit": 100, "page": page}
            if ep == "attendances":
                params["filter"] = "versionDate|gteq|" + stamp(started-timedelta(days=30))
            url = self.api.base + "clouds/" + self.api.cfg.cloud + "/" + ep
            url += "?" + urllib.parse.urlencode(params)
            resp = self.api.http.request(url, headers={"Authorization": "Bearer " + self.api.token},
                                         retry=False)
            if not isinstance(resp, dict) or not isinstance(resp.get("data"), list):
                raise ValueError("Invalid response")
            batch = resp["data"]
            if len(batch) > 100:
                raise ValueError("Unexpected page size")
            allowed = EXTRA_FIELDS[kind].split()
            for row in batch:
                key = ident(row["id"])
                if not key or key in rows:
                    raise ValueError("Duplicate or missing ID")
                clean = {k: row[k] for k in allowed if k in row}
                if kind == "warehouse-products":
                    clean["_warehouseId"] = ep.split("/")[1]
                rows[key] = clean
            if len(batch) == 100:
                if page >= 50:
                    raise ValueError("Page limit")
                self.job = (ep, page + 1, rows, started)
                return
            # A warehouse is stored in its own endpoint namespace.
            with self.s.db:
                self.s.db.execute("DELETE FROM records WHERE ep=?", (ep,))
                for key, row in rows.items():
                    self.s.put(ep, key, row)
                self.s.set("extra_synced:" + ep, stamp(at))
                self.s.set("extra_status:" + ep, "ok")
            self.job = None
            LOG.info("Dodatkowy katalog %s: %s rekordów", ep, len(rows))
        except Exception as exc:
            with self.s.db:
                self.s.set("extra_status:" + ep, "error:" + str(getattr(exc, "code", type(exc).__name__)))
            self.job = None
            LOG.warning("Dodatkowy katalog %s: %s", ep, getattr(exc, "code", type(exc).__name__))
            if getattr(exc, "code", None) == 429:
                self.last = at + timedelta(minutes=30)


class Telegram:
    def __init__(self, cfg, http=None):
        self.cfg, self.http = cfg, http or Http()

    def call(self, method, data):
        result = self.http.request("https://api.telegram.org/bot" + self.cfg.bot + "/" + method,
                                   "POST", data=data, retry=method != "sendMessage")
        if not result.get("ok"):
            raise RuntimeError("Telegram odrzucił żądanie")
        return result["result"]

    def send(self, text, thread_id=None):
        # Plain text: no HTML injection from POS notes or names.
        while text:
            part = text[:3900]
            payload = {"chat_id": self.cfg.chat, "text": part}
            if thread_id is not None:
                payload["message_thread_id"] = thread_id
            self.call("sendMessage", payload)
            text = text[len(part):]

class Store:
    def __init__(self, directory):
        directory.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(directory / "alerts.sqlite3", timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY,v TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS records(ep TEXT,id TEXT, data TEXT NOT NULL,
            PRIMARY KEY(ep,id));
        CREATE TABLE IF NOT EXISTS events(k TEXT PRIMARY KEY, kind TEXT NOT NULL,
            occurred TEXT NOT NULL, amount TEXT NOT NULL, employee TEXT NOT NULL, message TEXT NOT NULL,
            sent INTEGER NOT NULL DEFAULT 0);
        """)
        self.migrate(directory)

    def migrate(self, directory):
        if self.meta("legacy_migrated"):
            return
        with self.db:
            history = directory / "wyslane_alerty.json"
            if history.exists():
                # Only use exact known legacy keys to avoid old duplicate alerts.
                for k in json.loads(history.read_text(encoding="utf-8")):
                    self.queue("legacy:" + k, "legacy", now(), 0, "", "", sent=1)
            cache = directory / "pozycje_cache.json"
            if cache.exists():
                for k,v in json.loads(cache.read_text(encoding="utf-8")).items():
                    self.put("legacy-quantity", k, v)
            self.set("legacy_migrated", "1")

    def meta(self,k,default=None):
        r = self.db.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return r[0] if r else default

    def set(self,k,v):
        self.db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (k,str(v)))

    def put(self,ep,k,r):
        self.db.execute("INSERT OR REPLACE INTO records VALUES (?,?,?)", (ep,str(k),json.dumps(r,ensure_ascii=False)))

    def get(self,ep,k):
        r = self.db.execute("SELECT data FROM records WHERE ep=? AND id=?", (ep,str(k))).fetchone()
        return json.loads(r[0]) if r else {}

    def all(self,ep):
        return [json.loads(r[0]) for r in self.db.execute("SELECT data FROM records WHERE ep=?", (ep,))]

    def forget(self, ep, key):
        self.db.execute("DELETE FROM records WHERE ep=? AND id=?", (ep, str(key)))

    def queue(self,key,kind,when,amount,employee,message,sent=0):
        self.db.execute("INSERT OR IGNORE INTO events VALUES (?,?,?,?,?,?,?)",
                        (key,kind,stamp(when),str(amount),employee,message,sent))

    def outbox(self, telegram):
        for r in self.db.execute("SELECT k,message FROM events WHERE sent=0 ORDER BY rowid").fetchall():
            telegram.send(r["message"])
            with self.db:
                self.db.execute("UPDATE events SET sent=1 WHERE k=?", (r["k"],))

    def events(self,start,end):
        return self.db.execute("SELECT * FROM events WHERE occurred>=? AND occurred<? ORDER BY occurred",
                               (stamp(start),stamp(end))).fetchall()

class Engine:
    def __init__(self,cfg,store,api,telegram):
        self.c,self.s,self.api,self.t=cfg,store,api,telegram

    def name(self,ep,k):
        r=self.s.get(ep,ident(k))
        return r.get("name") or r.get("fullName") or (str(k) if k else "nieznany")

    def order(self,r):
        return self.s.get("orders",r.get("_orderId"))

    def payment_names(self,oid):
        return ", ".join(sorted({PAYMENTS.get(ident(l.get("paymentTypeId")), "Inna metoda")
            for l in self.s.all("money-logs") if ident(l.get("_orderId"))==ident(oid)
            and l.get("transactionType") in ("SALE","REFUND")})) or "nieznana"

    def emit(self,kind,r,title,amount=0,extra="",order=None,key=None,when=None,legacy=None,quiet=False):
        when=when or event_time(r) or now()
        eid=ident(r.get("_employeeId"))
        o=order if order is not None else r
        oid=ident(o.get("id") or r.get("_orderId"))
        msg=(f"{title}\n📍 {self.c.name}\n🕒 {local_time(stamp(when))}\n"
             f"👤 Pracownik przypisany: {self.name('employees',eid)}\n")
        if oid:
            number = o.get("documentNumber")
            msg+=f"🧾 Rachunek: {number if number and ident(number) != '0' else oid}\n"
        if o.get("_tableId"):
            msg+=f"🪑 Stolik: {self.name('tables',o['_tableId'])}\n"
        if extra:
            msg+=extra+"\n"
        if r.get("note"):
            msg+="Powód/notatka: "+str(r["note"])
        if legacy and self.s.db.execute("SELECT 1 FROM events WHERE k=?",("legacy:"+legacy,)).fetchone():
            quiet=True
        self.s.queue(key or f"{kind}:{r['id']}:{stamp(when)}",kind,when,amount,eid,msg,sent=int(quiet))

    def apply(self, batches, quiet=False):
        observed = now()
        changes = {}
        for ep, records in batches.items():
            for record in records:
                key = (ep, ident(record.get("id")))
                if not key[1]:
                    raise ValueError("Brak ID rekordu")
                previous = self.s.get(*key)
                before, after = event_time(previous), event_time(record)
                if previous == record or (before and after and after < before):
                    continue
                changes[key] = (changes.get(key, (previous, None))[0], record)
                self.s.put(*key, record)

        for (ep, iid), (old, record) in changes.items():
            if ep == "orders":
                self.check_order(record, old, quiet)
            elif ep == "order-items":
                if not old and not record.get("canceledDate") and num(record, "quantity") > 0:
                    self.s.put("split-candidate", iid, {
                        "id": iid, "observed": stamp(observed), "item": record,
                    })
                self.check_item(record, old, quiet, observed)
            else:
                self.check_log(record, old, quiet)
        self.resolve_item_losses(observed)

    def check_order(self,r,old,q):
        oid=ident(r["id"])
        if r.get("documentType") in ("CASH_IN","CASH_OUT","EXTERNAL_INVOICE_PAYMENT","INVOICE_FROM_RECEIPTS"):
            return
        if canceled(r) and not canceled(old):
            when=dt(r.get("canceledDate")) or event_time(r) or now()
            paid=old.get("paid") is True or any(ident(l.get("_orderId"))==oid and l.get("transactionType")=="SALE"
                     and dt(l.get("created")) and dt(l["created"])<=when for l in self.s.all("money-logs"))
            items=[i for i in self.s.all("order-items") if ident(i.get("_orderId"))==oid]
            detail="\n".join("• "+str(i.get("name","?")) for i in items[:12])
            amount=abs(value(old)) if old else abs(value(r))
            self.emit("order_cancel",r,"🚨 STORNO OPŁACONEGO RACHUNKU" if paid else "🚨 STORNO RACHUNKU",amount,
                      f"Wartość znana: {fmt(amount)}\nPłatność: {self.payment_names(oid)}\n{detail}",
                      when=when,legacy="order_cancel_"+oid,quiet=q)
        elif value(r)<0 and (not old or value(old)!=value(r)) and not any(ident(l.get("_orderId"))==oid and l.get("transactionType")=="REFUND" for l in self.s.all("money-logs")):
            self.emit("order_refund",r,"💸 UJEMNY RACHUNEK / KOREKTA",abs(value(r)),f"Wartość: {fmt(value(r))} • metoda niepotwierdzona",legacy="order_refund_"+oid,quiet=q)
        elif flags(r)&(1<<11) and not flags(old)&(1<<11):
            self.emit("writeoff",r,"⚠️ ROZCHÓD WEWNĘTRZNY",abs(value(r)),f"Wartość: {fmt(value(r))}",quiet=q)

    def item_loss_order(self, item, old):
        source_id = ident(item.get("_orderId"))
        if source_id in ("", "0"):
            source_id = ident(old.get("_orderId"))
        return self.s.get("orders", source_id) or {"id": source_id}

    def split_candidate_matches(self, loss, candidate):
        item, old = loss["item"], loss["old"]
        original = candidate["item"]
        current = self.s.get("order-items", candidate["id"])
        source, target = self.item_loss_order(item, old), self.order(current)
        source_id, target_id = ident(source.get("id")), ident(target.get("id"))
        product = ident(old.get("_productId"))
        if (not source_id or not target_id or source_id == target_id or
                current.get("canceledDate") or canceled(target) or flags(target) & STRUCTURAL_SOURCE or
                ident(current.get("_orderId")) != ident(original.get("_orderId")) or
                not product or ident(current.get("_productId")) != product or
                ident(original.get("_productId")) != product or
                num(current, "quantity") != num(original, "quantity")):
            return False
        observed_gap = abs(dt(candidate["observed"]) - dt(loss["observed"]))
        when = dt(item.get("canceledDate")) or event_time(item)
        target_when = event_time(original)
        if observed_gap > self.c.overlap or not target_when or not when or abs(target_when - when) > self.c.overlap:
            return False
        order_link, item_link = ident(target.get("_sourceOrderId")), ident(current.get("_relatedOrderItemId"))
        if order_link == "0":
            order_link = ""
        if item_link == "0":
            item_link = ""
        if (order_link and order_link != source_id) or (item_link and item_link != ident(item["id"])):
            return False
        if order_link and item_link:
            return True

        # A paid sibling must preserve both creation times, table, location and unit price.
        created_order, created_item = dt(source.get("created")), dt(old.get("created"))
        table, branch = ident(source.get("_tableId")), ident(source.get("_branchId"))
        price = old.get("billedUnitPriceWithVat", old.get("unitPriceWithVat"))
        target_price = original.get("billedUnitPriceWithVat", original.get("unitPriceWithVat"))
        return bool(
            target.get("paid") is True
            and source.get("documentType") == target.get("documentType") == "RECEIPT"
            and created_order and created_order == dt(target.get("created"))
            and created_item and created_item == dt(original.get("created")) == dt(current.get("created"))
            and table not in ("", "0") and table == ident(target.get("_tableId"))
            and branch == ident(target.get("_branchId"))
            and price is not None and target_price is not None and money(price) > 0
            and money(price) == money(target_price) == num(current, "billedUnitPriceWithVat",
                                                           current.get("unitPriceWithVat"))
        )

    def resolve_item_losses(self, observed):
        losses = self.s.all("item-loss")
        candidates = self.s.all("split-candidate")
        due = [loss for loss in losses if observed - dt(loss["observed"]) >= self.c.overlap]
        matches = {}
        claims = Counter()
        if due:
            by_product = defaultdict(list)
            for candidate in candidates:
                by_product[ident(candidate["item"].get("_productId"))].append(candidate)
            for loss in losses:
                product = ident(loss["old"].get("_productId"))
                matches[loss["id"]] = [candidate for candidate in by_product[product]
                                        if self.split_candidate_matches(loss, candidate)]
                claims.update(candidate["id"] for candidate in matches[loss["id"]])

        for loss in due:
            replacements = matches[loss["id"]]
            item, old = loss["item"], loss["old"]
            retained = Decimal(0) if item.get("canceledDate") else num(item, "quantity")
            moved = sum((num(candidate["item"], "quantity") for candidate in replacements), Decimal(0))
            if replacements and moved == num(old, "quantity") - retained and all(
                    claims[candidate["id"]] == 1 for candidate in replacements):
                for candidate in replacements:
                    self.s.forget("split-candidate", candidate["id"])
            else:
                self.emit_item_loss(item, old, loss["quiet"])
            self.s.forget("item-loss", loss["id"])

        # Keep a destination available for a source observed one overlap later, plus its wait.
        for candidate in candidates:
            if observed - dt(candidate["observed"]) > 2 * self.c.overlap:
                self.s.forget("split-candidate", candidate["id"])

    def emit_item_loss(self, r, old, quiet):
        order = self.item_loss_order(r, old)
        if canceled(order) or flags(order) & STRUCTURAL_SOURCE:
            return
        iid = ident(r["id"])
        if r.get("canceledDate"):
            amount = abs(item_value(old)) if old else None
            known_qty = num(old, "quantity") if old else money(self.s.get("legacy-quantity", iid).get("q"))
            when = dt(r["canceledDate"]) or event_time(r) or now()
            created = dt(r.get("created"))
            late = created and (when - created) >= timedelta(minutes=self.c.late)
            self.emit("item_void", r, "🚨 PÓŹNE STORNO POZYCJI" if late else "⚠️ STORNO POZYCJI",
                      amount or 0, f"Pozycja: {r.get('name','?')}\nIlość przed: {known_qty or 'nieznana'}\n"
                      + (f"Wartość przed: {fmt(amount)}" if amount is not None else "Wartość przed: nieznana"),
                      order=order, when=when, legacy="item_void_"+iid, quiet=quiet)
        else:
            qty, was = num(r, "quantity"), num(old, "quantity")
            self.emit("quantity_down", r, "⚠️ ZMNIEJSZENIE ILOŚCI", max(0, item_value(old) - item_value(r)),
                      f"Pozycja: {r.get('name','?')} × {qty:g}\nIlość: {was:g} → {qty:g}\n"
                      f"Wartość: {fmt(item_value(r))}", order=order, quiet=quiet)

    def check_item(self, r, old, q, observed):
        o = self.item_loss_order(r, old)
        oid = ident(o.get("id"))
        qty = num(r, "quantity")
        was = num(old, "quantity")
        current = item_value(r)
        desc = f"Pozycja: {r.get('name','?')} × {qty:g}\nWartość: {fmt(current)}"
        def emit(kind,title,amount,detail,**kw):
            self.emit(kind,r,title,amount,detail,order=o,quiet=q,**kw)
        if canceled(o) or flags(o) & STRUCTURAL_SOURCE:
            return
        voided = r.get("canceledDate") and not old.get("canceledDate")
        known_qty = money(r.get("quantity"), fallback=None)
        reduced = (not r.get("canceledDate") and not old.get("canceledDate")
                   and known_qty is not None and 0 <= known_qty < was)
        if voided or reduced:
            product = ident(old.get("_productId"))
            if oid not in ("", "0") and was > 0 and product not in ("", "0") and event_time(r):
                kind = "void" if voided else "quantity"
                when = (dt(r.get("canceledDate")) if voided else None) or event_time(r)
                key = f"{kind}:{r['id']}:{stamp(when)}"
                if not self.s.get("item-loss", key):
                    self.s.put("item-loss", key, {"id": key, "item": r, "old": old,
                                                  "quiet": q, "observed": stamp(observed)})
            else:
                self.emit_item_loss(r, old, q)
        if r.get("canceledDate") or structural(o):
            return
        if qty < 0 and (not old or was != qty):
            emit("item_refund", "💸 ZWROT POZYCJI", abs(current), desc, legacy="item_void_" + ident(r["id"]))
            return
        if qty <= 0:
            return
        rate=num(r,"discountPercent")
        if rate>self.c.discount and (not old or rate!=num(old,"discountPercent") or qty!=was):
            emit("discount",f"🏷️ RABAT {rate:g}%",discount(r),desc+f"\nKwota rabatu: {fmt(discount(r))}",
                 legacy="item_disc_"+iid if not old else None)
        if current==0 and r.get("totalPriceWithVat") is not None and (not old or item_value(old)!=0):
            emit("free","🚨 POZYCJA ZA 0 ZŁ",0,desc)
        p=self.s.get("products",r.get("_productId"))
        price=num(r,"unitPriceWithVat")
        prices=[num(p,k) for k in ("priceWithVat","priceWithVatB","priceWithVatC","priceWithVatD","priceWithVatE")
                if p.get(k) is not None and num(p,k)>0]
        if prices and not p.get("requiresPriceEntry") and not r.get("onSale") and price<min(prices)-Decimal("0.01") \
                and (not old or price!=num(old,"unitPriceWithVat")):
            emit("price","⚠️ CENA PONIŻEJ CENNIKA (do weryfikacji)",(min(prices)-price)*qty,
                 desc+f"\nCena jednostkowa: {fmt(price)} / najniższa cena katalogowa: {fmt(min(prices))}")

    def check_log(self,r,old,q):
        typ=r.get("transactionType")
        amount=num(r,"amount")
        lid=ident(r["id"])
        if old:
            return
        o=self.order(r) or {"id":ident(r.get("_orderId"))}
        if typ=="REFUND":
            self.emit("refund",r,"💸 ZWROT PŁATNOŚCI",abs(amount),
                      f"Kwota: {fmt(abs(amount))}\nMetoda: {PAYMENTS.get(ident(r.get('paymentTypeId')),'inna/nieznana')}",
                      order=o,quiet=q)
        elif typ=="CASH_IN_OUT" and amount<0:
            if abs(amount)>self.c.payout or not str(r.get("note") or "").strip():
                self.emit("cash_out",r,"💰 WYPŁATA Z KASY (KW)",abs(amount),
                          f"Kwota: {fmt(abs(amount))}\nOpis: {r.get('note') or 'BRAK'}",
                          order=o,legacy="cash_out_"+lid,quiet=q)
        elif typ=="CASH_IN_OUT" and amount>0:
            self.emit("cash_in",r,"💵 WPŁATA DO KASY (KP)",amount,f"Kwota: {fmt(amount)}",order=o,quiet=q)

    def open_balance(self, orders, logs, day, coverage_start):
        active = {}
        seen = set()
        for order in orders:
            key = ident(order.get("id")) if isinstance(order, dict) else ""
            if not key or key in seen:
                return None
            seen.add(key)
            cached = self.s.get("orders", key)
            cached_at, snapshot_at = event_time(cached), event_time(order)
            if cached_at and snapshot_at and cached_at > snapshot_at:
                order = cached
            if (order.get("paid") is True or order.get("completed")
                    or str(order.get("status", "")).lower() in ("closed", "canceled")
                    or canceled(order) or flags(order) & STRUCTURAL_SOURCE
                    or order.get("documentType") in ("CASH_IN", "CASH_OUT", "EXTERNAL_INVOICE_PAYMENT",
                                                     "INVOICE_FROM_RECEIPTS", "CORRECTIVE_INVOICE")):
                continue
            active[key] = order

        paid = defaultdict(Decimal)
        sales = set()
        compatible_total = True
        for log in logs:
            kind = log.get("transactionType")
            if kind not in ("SALE", "REFUND"):
                continue
            key = ident(log.get("_orderId"))
            created = dt(log.get("created"))
            today = bool(created and created.astimezone(TZ).date() == day)
            amount = money(log.get("amount"), None)
            pln = log.get("currency") in (None, "", "PLN")
            if today and (not pln or amount is None):
                compatible_total = False
            if (not key or key == "0") and active and (not created or today):
                return None
            if key not in active:
                continue
            if (amount is None or not pln
                    or ident(log.get("_branchId")) != ident(active[key].get("_branchId"))):
                return None
            paid[key] += -abs(amount) if kind == "REFUND" else amount
            if kind == "SALE" and amount > 0:
                sales.add(key)

        balance = Decimal(0)
        for key, order in active.items():
            gross = money(order.get("totalValueRounded"), None)
            if gross is None or gross < 0 or order.get("currency") not in (None, "", "PLN"):
                return None
            if flags(order) & PAID_PART or key in paid:
                created = dt(order.get("created"))
                if not created or created < coverage_start or key not in sales or paid[key] < 0:
                    return None
            balance += max(Decimal(0), gross - paid[key])
        return balance, compatible_total

    def sync(self):
        started=now()
        last=dt(self.s.meta("checkpoint"))
        start=(last-self.c.overlap) if last else started-self.c.bootstrap
        # Read all three entities before advancing the cursor; failure cannot silently drop a page.
        batches={ep:self.api.changes(ep,start) for ep in ENTITIES}
        try:
            open_orders = self.api.open_orders()
        except (OSError, ValueError):
            LOG.warning("Nie udało się odczytać otwartych rachunków")
            open_orders = None
        refresh=dt(self.s.meta("catalog_updated"))
        catalog={}
        if not refresh or started-refresh>timedelta(minutes=15):
            for ep in ("employees","products","tables"):
                try:
                    catalog[ep]=list(self.api.pages(ep))
                except urllib.error.HTTPError as e:
                    if e.code!=403:
                        raise
                    LOG.warning("Brak uprawnień do %s",ep)
        with self.s.db:
            for ep,rows in catalog.items():
                for r in rows:
                    self.s.put(ep,r["id"],r)
            if catalog:
                self.s.set("catalog_updated",stamp(started))
            self.apply(batches,quiet=not last and not self.c.alert_history)
            coverage_start = dt(self.s.meta("payments_coverage_start")) or start
            self.s.set("payments_coverage_start", stamp(coverage_start))
            day = started.astimezone(TZ).date()
            balance = (self.open_balance(open_orders, self.s.all("money-logs"), day, coverage_start)
                       if open_orders is not None else None)
            self.s.set("open_balance", "" if balance is None else balance[0])
            self.s.set("open_balance_can_combine", int(balance is not None and balance[1]))
            self.s.set("checkpoint",stamp(started))
            self.aggregate(started)
            if self.s.meta("failed")=="1":
                self.s.queue("recovered:"+stamp(started),"system",started,0,"","✅ Synchronizacja Dotykačka przywrócona")
            self.s.set("failed","0")

    def aggregate(self,t):
        local=t.astimezone(TZ)
        day=local.date()
        start=datetime.combine(day,datetime.min.time(),TZ)
        rows=self.s.events(start,t+timedelta(seconds=1))
        total=sum((discount(r) for r in self.s.all("order-items") if dt(r.get("created")) and start<=dt(r["created"])<=t and num(r,"quantity")>0 and not r.get("canceledDate") and not canceled(self.order(r)) and not structural(self.order(r))),Decimal(0))
        if total>self.c.daily_discount:
            self.s.queue("daily-discount:"+str(day),"aggregate",t,total,"",f"⚠️ Suma zarejestrowanych rabatów przekroczyła {fmt(self.c.daily_discount)}: {fmt(total)}")
        hour=self.s.events(t-timedelta(hours=1),t+timedelta(seconds=1))
        counts=Counter(r["employee"] for r in hour if r["kind"] in ("item_void","order_cancel"))
        for e,n in counts.items():
            if e and n>=self.c.void_count:
                self.s.queue(f"void-series:{e}:{local:%Y%m%d%H}","aggregate",t,0,e,
                             f"⚠️ Seria storn: {n} w ostatniej godzinie\nPracownik: {self.name('employees',e)}")
        logs=[r for r in self.s.all("money-logs") if r.get("transactionType")=="CASH_IN_OUT"
              and num(r,"amount")<0 and dt(r.get("created")) and start<=dt(r["created"])<=t]
        small=[r for r in logs if abs(num(r,"amount"))<=self.c.payout]
        payout=sum((abs(num(r,"amount")) for r in small),Decimal(0))
        if len(small)>1 and payout>self.c.payout:
            self.s.queue("payout-series:"+str(day),"aggregate",t,payout,"",f"⚠️ Seria małych wypłat: {len(small)} operacji, łącznie {fmt(payout)}")

    def report(self,day,section="all"):
        # The command worker has a separate connection. Read logs and open
        # balance from the same commit, even if a sync completes mid-report.
        self.s.db.execute("SAVEPOINT report_snapshot")
        try:
            return self._report(day, section)
        finally:
            self.s.db.execute("RELEASE report_snapshot")

    def _report(self, day, section):
        start=datetime.combine(day,datetime.min.time(),TZ)
        end=start+timedelta(days=1)
        def in_day(r,field="created"):
            d=dt(r.get(field))
            return bool(d and start<=d<end)
        logs=[r for r in self.s.all("money-logs") if in_day(r)]
        orders=[r for r in self.s.all("orders") if in_day(r,"completed") and r.get("paid") is True
                and not canceled(r) and not structural(r) and r.get("documentType")=="RECEIPT" and value(r)>0]
        ids={ident(r["id"]) for r in orders}
        payments=defaultdict(Decimal)
        for l in logs:
            if l.get("transactionType") in ("SALE","REFUND"):
                name=PAYMENTS.get(ident(l.get("paymentTypeId")), "Inna metoda "+ident(l.get("paymentTypeId")))
                payments[name]+=(-abs(num(l,"amount")) if l.get("transactionType")=="REFUND" else num(l,"amount"))
        total=sum(payments.values(),Decimal(0))
        events=self.s.events(start,end)
        counts=Counter(r["kind"] for r in events)
        dsc=sum((discount(r) for r in self.s.all("order-items") if ident(r.get("_orderId")) in ids and not r.get("canceledDate")),Decimal(0))
        products=Counter()
        for r in self.s.all("order-items"):
            if ident(r.get("_orderId")) in ids and not r.get("canceledDate") and num(r,"quantity")>0:
                products[str(r.get("name","?"))]+=num(r,"quantity")
        kp=sum((num(l,"amount") for l in logs if l.get("transactionType")=="CASH_IN_OUT" and num(l,"amount")>0),Decimal(0))
        kw=sum((abs(num(l,"amount")) for l in logs if l.get("transactionType")=="CASH_IN_OUT" and num(l,"amount")<0),Decimal(0))
        title=f"📊 {self.c.name} • {day:%d.%m.%Y}\nStan synchronizacji: {local_time(self.s.meta('checkpoint'))}\n"
        if section=="storna":
            return title+"\n".join(r["message"] for r in events if r["kind"] in ("order_cancel","item_void","item_refund")) or title
        if section=="rabaty":
            return title+f"Rabaty opłaconych paragonów: {fmt(dsc)}\n"+"\n".join(r["message"] for r in events if r["kind"]=="discount")
        if section=="kasa":
            return title+f"KP: {fmt(kp)}\nKW: {fmt(kw)}\n"+"\n".join(f"{local_time(l.get('created'))}: {fmt(l.get('amount'))} • {l.get('note') or 'brak opisu'}" for l in logs if l.get("transactionType")=="CASH_IN_OUT")
        open_lines = ""
        at = now()
        if day == at.astimezone(TZ).date():
            synced = dt(self.s.meta("checkpoint"))
            balance = money(self.s.meta("open_balance"), None)
            max_age = max(self.c.overlap, timedelta(seconds=2 * self.c.interval))
            if (self.s.meta("failed") == "1" or not synced
                    or synced.astimezone(TZ).date() != day or not timedelta(0) <= at - synced <= max_age):
                balance = None
            open_text = fmt(balance) if balance is not None else "dane niedostępne"
            can_combine = balance is not None and self.s.meta("open_balance_can_combine") == "1"
            combined = fmt(total + balance) if can_combine else "dane niedostępne"
            open_lines = f"Otwarte rachunki: {open_text}\nRazem z otwartymi: {combined}\n"
        return title+f"\nPłatności netto wg logów: {fmt(total)}\n"+open_lines+"\n".join(f"• {k}: {fmt(v)}" for k,v in payments.items())+f"\nOpłacone paragony: {len(orders)}\nŚredni paragon: {fmt(sum((value(r) for r in orders),Decimal(0))/len(orders) if orders else 0)}\nStorna rachunków: {counts['order_cancel']}\nStorna pozycji: {counts['item_void']}\nZwroty płatności: {counts['refund']}\nRabaty opłaconych paragonów: {fmt(dsc)}\nKP: {fmt(kp)} • KW: {fmt(kw)}\n\nNajczęściej sprzedawane:\n"+"\n".join(f"• {n}: {q:g}" for n,q in products.most_common(5))

    def scheduled(self):
        t=now().astimezone(TZ)
        with self.s.db:
            if t.time()>=self.c.report_time:
                self.s.queue("report:"+str(t.date()),"report",now(),0,"",self.report(t.date()))
            if self.c.close_time and t.time()>=self.c.close_time:
                start=datetime.combine(t.date(),datetime.min.time(),TZ)
                logs=[r for r in self.s.all("money-logs") if dt(r.get("created")) and start<=dt(r["created"])<=t]
                branches={ident(r.get("_branchId")) for r in logs if r.get("transactionType") in ("SALE","REGISTER_OPEN")}
                for branch in branches:
                    ops=[r for r in logs if ident(r.get("_branchId"))==branch and r.get("transactionType") in ("REGISTER_OPEN","REGISTER_CLOSE")]
                    latest=max(ops,key=lambda r:dt(r["created"]),default={})
                    if latest.get("transactionType")!="REGISTER_CLOSE":
                        self.s.queue(f"register-close:{t.date()}:{branch}","register_close",now(),0,"",
                                     f"⚠️ Brak potwierdzonego zamknięcia kasy • lokalizacja {branch or 'nieznana'}")

    def commands(self, username):
        offset=int(self.s.meta("telegram_offset","0"))
        updates=self.t.call("getUpdates",{"offset":offset,"timeout":10,"allowed_updates":["message"]})
        for u in updates:
            m=u.get("message",{})
            chat=ident(m.get("chat",{}).get("id"))
            user=ident(m.get("from",{}).get("id"))
            text=str(m.get("text","")).strip().split()
            cmd, _, target=(text[0] if text else "").lower().partition("@")
            if cmd.startswith("/") and chat==self.c.chat and (not target or target==username.lower()):
                if self.c.users and user not in self.c.users:
                    LOG.warning("Telegram: komenda od użytkownika spoza TELEGRAM_ALLOWED_USERS")
                else:
                    day=now().astimezone(TZ).date()
                    response=None
                    if cmd in ("/dzisiaj","/wczoraj","/storna","/rabaty","/kasa"):
                        response=self.report(day-timedelta(days=1) if cmd=="/wczoraj" else day,
                                             cmd[1:] if cmd in ("/storna","/rabaty","/kasa") else "all")
                    elif cmd=="/status":
                        response=f"Dotykačka: {'błąd synchronizacji' if self.s.meta('failed')=='1' else 'ostatni odczyt'}\n{local_time(self.s.meta('checkpoint'))}"
                    elif cmd in ("/start","/help"):
                        response="/dzisiaj /wczoraj /storna /rabaty /kasa /status"
                    if response is not None:
                        self.t.send(response, thread_id=m.get("message_thread_id") if m.get("is_topic_message") else None)
                        LOG.info("Telegram: obsłużono komendę %s",cmd)
            elif cmd.startswith("/") and chat!=self.c.chat:
                LOG.warning("Telegram: komenda z innego czatu niż TELEGRAM_CHAT_ID")
            with self.s.db:
                self.s.set("telegram_offset",u["update_id"]+1)

COMMAND_MENU=[
    {"command":"dzisiaj","description":"Raport dzisiejszy"},
    {"command":"wczoraj","description":"Raport wczorajszy"},
    {"command":"storna","description":"Dzisiejsze storna"},
    {"command":"rabaty","description":"Dzisiejsze rabaty"},
    {"command":"kasa","description":"Operacje kasowe"},
    {"command":"status","description":"Stan synchronizacji"},
    {"command":"help","description":"Lista komend"},
]

def ensure_polling(telegram, delete_webhook):
    info=telegram.call("getWebhookInfo",{})
    if not info.get("url"):
        return True
    if not delete_webhook:
        LOG.error("Telegram: aktywny webhook blokuje getUpdates; automatyczne usuwanie jest wyłączone.")
        return False
    telegram.call("deleteWebhook",{"drop_pending_updates":False})
    if telegram.call("getWebhookInfo",{}).get("url"):
        raise RuntimeError("Webhook nadal aktywny")
    LOG.info("Telegram: stary webhook usunięty; oczekujące wiadomości zachowane")
    return True

def command_worker(c):
    # A separate SQLite connection and polling loop keep commands available
    # even while POS synchronization or alert delivery is busy.
    s=Store(c.directory)
    e=Engine(c,s,None,Telegram(c))
    username=None
    polling_ready=False
    while True:
        try:
            if username is None:
                info=e.t.call("getMe",{})
                username=info["username"]
                LOG.info("Telegram: bot @%s, tryb prywatności grupy: %s",
                         username,not info.get("can_read_all_group_messages",False))
                try:
                    e.t.call("setMyCommands",{"commands":COMMAND_MENU,
                             "scope":{"type":"chat","chat_id":int(c.chat)}})
                    LOG.info("Telegram: menu komend zarejestrowane")
                except Exception as exc:
                    LOG.warning("Telegram: nie udało się zarejestrować menu: %s",getattr(exc,"code",type(exc).__name__))
            if not polling_ready:
                polling_ready=ensure_polling(e.t,c.delete_webhook)
                if not polling_ready:
                    time.sleep(30)
                    continue
            e.commands(username)
        except urllib.error.HTTPError as exc:
            if exc.code==409:
                polling_ready=False
                LOG.error("Telegram 409: aktywny webhook lub inna instancja bota pobiera getUpdates. Używaj jednej repliki.")
            else:
                LOG.error("Telegram HTTP %s podczas obsługi komend",exc.code)
            time.sleep(10)
        except Exception as exc:
            LOG.error("Telegram: błąd obsługi komend: %s",type(exc).__name__)
            time.sleep(5)


def main():
    logging.basicConfig(level=logging.INFO,format="%(asctime)s %(levelname)s %(message)s")
    c=Config()
    c.validate()
    s=Store(c.directory)
    e=Engine(c,s,Dotypos(c),Telegram(c))
    extra=ExtraCatalog(s,e.api) if os.getenv("EXTRA_CATALOG_SYNC", "0") == "1" else None
    threading.Thread(target=command_worker,args=(c,),daemon=True,name="telegram-commands").start()
    while True:
        synced=False
        try:
            e.sync()
            e.scheduled()
            synced=True
        except Exception as exc:
            LOG.error("Synchronizacja nieudana: %s",type(exc).__name__)
            with s.db:
                if s.meta("failed")!="1":
                    s.queue("failure:"+stamp(now()),"system",now(),0,"","🚨 Błąd synchronizacji Dotykačka; dane mogą być nieaktualne.")
                s.set("failed","1")
        try:
            s.outbox(e.t)
        except Exception as exc:
            LOG.error("Telegram niedostępny: %s",type(exc).__name__)
        if synced and extra is not None:
            try:
                extra.step()
            except Exception as exc:
                LOG.warning("Dodatkowy katalog: %s", type(exc).__name__)
        # Heartbeat tracks loop health separately from upstream availability.
        (c.directory/"heartbeat").write_text(stamp(now()),encoding="utf-8")
        time.sleep(c.interval)

if __name__=="__main__":
    main()
