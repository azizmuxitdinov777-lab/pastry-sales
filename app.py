"""Система учёта продаж и задолженностей для цеха по производству пирожных."""
import hmac
import io
import json
import os
import secrets
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from flask import (Flask, abort, flash, redirect, render_template, request,
                   send_file, session, url_for)
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import func, or_

# ---------------------------------------------------------------- настройки
app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-secret-change-me")
db_url = os.environ.get("DATABASE_URL", "sqlite:///local.db")
for prefix in ("postgres://", "postgresql://"):
    if db_url.startswith(prefix):
        db_url = "postgresql+psycopg2://" + db_url[len(prefix):]
        break
app.config["SQLALCHEMY_DATABASE_URI"] = db_url
app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {"pool_pre_ping": True}
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=30)

TZ = ZoneInfo(os.environ.get("TZ_NAME", "Asia/Tashkent"))
CURRENCY = os.environ.get("CURRENCY", "сум")
COMPANY = os.environ.get("COMPANY_NAME", "Цех пирожных")
ADMIN_USER = os.environ.get("ADMIN_USERNAME", "admin")
ADMIN_PASS = os.environ.get("ADMIN_PASSWORD", "admin")

db = SQLAlchemy(app)
ZERO = Decimal("0")


def now():
    return datetime.now(TZ).replace(tzinfo=None, microsecond=0)


# ------------------------------------------------------------------ модели
class Product(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    price = db.Column(db.Numeric(14, 2), nullable=False, default=0)
    active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, default=now)
    price_changes = db.relationship("PriceChange", back_populates="product",
                                    order_by="PriceChange.changed_at.desc()",
                                    cascade="all, delete-orphan")


class PriceChange(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    product_id = db.Column(db.Integer, db.ForeignKey("product.id"), nullable=False)
    old_price = db.Column(db.Numeric(14, 2), nullable=False)
    new_price = db.Column(db.Numeric(14, 2), nullable=False)
    changed_at = db.Column(db.DateTime, default=now)
    product = db.relationship("Product", back_populates="price_changes")


class Store(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    contact_person = db.Column(db.String(200), default="")
    phone = db.Column(db.String(50), default="")
    address = db.Column(db.String(300), default="")
    notes = db.Column(db.Text, default="")
    created_at = db.Column(db.DateTime, default=now)
    sales = db.relationship("Sale", back_populates="store")


class Sale(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    store_id = db.Column(db.Integer, db.ForeignKey("store.id"), nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=now, index=True)
    total = db.Column(db.Numeric(14, 2), nullable=False, default=0)
    paid = db.Column(db.Numeric(14, 2), nullable=False, default=0)
    note = db.Column(db.Text, default="")
    store = db.relationship("Store", back_populates="sales")
    items = db.relationship("SaleItem", back_populates="sale", cascade="all, delete-orphan",
                            order_by="SaleItem.id")
    payments = db.relationship("Payment", back_populates="sale", cascade="all, delete-orphan",
                               order_by="Payment.paid_at")

    @property
    def debt(self):
        return (self.total or ZERO) - (self.paid or ZERO)

    @property
    def status(self):
        if self.debt <= 0:
            return "paid"
        return "partial" if (self.paid or ZERO) > 0 else "unpaid"


class SaleItem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    sale_id = db.Column(db.Integer, db.ForeignKey("sale.id"), nullable=False, index=True)
    product_id = db.Column(db.Integer, db.ForeignKey("product.id"), nullable=True)
    product_name = db.Column(db.String(200), nullable=False)  # название на момент продажи
    quantity = db.Column(db.Integer, nullable=False)
    price = db.Column(db.Numeric(14, 2), nullable=False)       # цена на момент продажи
    amount = db.Column(db.Numeric(14, 2), nullable=False)
    sale = db.relationship("Sale", back_populates="items")


class Payment(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    sale_id = db.Column(db.Integer, db.ForeignKey("sale.id"), nullable=False, index=True)
    store_id = db.Column(db.Integer, db.ForeignKey("store.id"), nullable=False, index=True)
    amount = db.Column(db.Numeric(14, 2), nullable=False)
    paid_at = db.Column(db.DateTime, default=now, index=True)
    note = db.Column(db.String(300), default="")
    sale = db.relationship("Sale", back_populates="payments")
    store = db.relationship("Store")


with app.app_context():
    db.create_all()


# ------------------------------------------------------------- помощники
def D(v):
    if v is None:
        return ZERO
    if isinstance(v, Decimal):
        return v
    return Decimal(str(v))


def parse_money(s):
    s = (s or "").replace(" ", "").replace(" ", "").replace(",", ".")
    if not s:
        return None
    try:
        v = Decimal(s)
    except InvalidOperation:
        return None
    if v < 0:
        return None
    return v.quantize(Decimal("0.01"))


def parse_date(s):
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def parse_dt(s):
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(s, fmt)
        except (TypeError, ValueError):
            pass
    return None


def period_from_args(default="month"):
    today = now().date()
    d_from = parse_date(request.args.get("from"))
    d_to = parse_date(request.args.get("to"))
    if not d_from and not d_to:
        if default == "month":
            d_from, d_to = today.replace(day=1), today
        elif default == "all":
            return None, None, None, None
    d_from = d_from or date(2000, 1, 1)
    d_to = d_to or today
    return d_from, d_to, datetime.combine(d_from, time.min), datetime.combine(d_to + timedelta(days=1), time.min)


def add_payment(sale, amount, when=None, note=""):
    """Регистрирует оплату по продаже (не больше остатка долга). Возвращает внесённую сумму."""
    amount = min(D(amount), sale.debt)
    if amount <= 0:
        return ZERO
    db.session.add(Payment(sale=sale, store_id=sale.store_id, amount=amount,
                           paid_at=when or now(), note=note))
    sale.paid = D(sale.paid) + amount
    return amount


def recalc_paid(sale):
    sale.paid = sum((D(p.amount) for p in sale.payments), ZERO)


def debtors():
    debt = func.sum(Sale.total - Sale.paid)
    return (db.session.query(Store, debt.label("debt"), func.count(Sale.id).label("cnt"))
            .join(Sale, Sale.store_id == Store.id)
            .filter(Sale.total > Sale.paid)
            .group_by(Store.id).order_by(debt.desc()).all())


def store_totals():
    rows = (db.session.query(Sale.store_id, func.sum(Sale.total), func.sum(Sale.paid), func.count(Sale.id))
            .group_by(Sale.store_id).all())
    return {sid: {"total": D(t), "paid": D(p), "debt": D(t) - D(p), "count": c} for sid, t, p, c in rows}


def apply_status_filter(q, status):
    if status == "debt":
        return q.filter(Sale.total > Sale.paid)
    if status == "unpaid":
        return q.filter(Sale.paid <= 0, Sale.total > 0)
    if status == "partial":
        return q.filter(Sale.paid > 0, Sale.total > Sale.paid)
    if status == "paid":
        return q.filter(Sale.paid >= Sale.total)
    return q


# ------------------------------------------------------- шаблоны, защита
@app.template_filter("money")
def money_filter(v, cur=True):
    s = f"{D(v):,.2f}".replace(",", " ")
    if s.endswith(".00"):
        s = s[:-3]
    return f"{s} {CURRENCY}" if cur else s


@app.template_filter("num")
def num_filter(v):
    s = f"{D(v):.2f}"
    return s[:-3] if s.endswith(".00") else s


@app.template_filter("dt")
def dt_filter(v, fmt="%d.%m.%Y %H:%M"):
    return v.strftime(fmt) if v else ""


def csrf_token():
    if "_csrf" not in session:
        session["_csrf"] = secrets.token_hex(16)
    return session["_csrf"]


@app.context_processor
def inject():
    return {"csrf_token": csrf_token, "CURRENCY": CURRENCY, "COMPANY": COMPANY,
            "STATUS": {"paid": "Оплачено", "partial": "Частично", "unpaid": "Не оплачено"}}


@app.before_request
def guard():
    if request.endpoint in ("login", "static", "health"):
        return None
    if not session.get("admin"):
        return redirect(url_for("login", next=request.path))
    if request.method == "POST":
        token = request.form.get("_csrf", "")
        if not token or not hmac.compare_digest(token, session.get("_csrf", "")):
            abort(400, "Неверный токен формы. Обновите страницу и попробуйте снова.")
    return None


@app.route("/health")
def health():
    return "ok"


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        u = request.form.get("username", "")
        p = request.form.get("password", "")
        if hmac.compare_digest(u, ADMIN_USER) and hmac.compare_digest(p, ADMIN_PASS):
            session.clear()
            session.permanent = True
            session["admin"] = True
            nxt = request.args.get("next") or "/"
            return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else "/")
        flash("Неверный логин или пароль", "error")
    return render_template("login.html")


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))


# ---------------------------------------------------------------- главная
@app.route("/")
def dashboard():
    total_sales = D(db.session.query(func.sum(Sale.total)).scalar())
    total_paid = D(db.session.query(func.sum(Payment.amount)).scalar())
    total_debt = D(db.session.query(func.sum(Sale.total - Sale.paid)).scalar())
    today_start = datetime.combine(now().date(), time.min)
    month_start = today_start.replace(day=1)

    def since(start):
        c, s = db.session.query(func.count(Sale.id), func.sum(Sale.total)).filter(Sale.created_at >= start).one()
        return {"count": c, "sum": D(s)}

    return render_template(
        "dashboard.html",
        total_sales=total_sales, total_paid=total_paid, total_debt=total_debt,
        stores_count=Store.query.count(),
        products_count=Product.query.filter_by(active=True).count(),
        today=since(today_start), month=since(month_start),
        top_debtors=debtors()[:5],
        recent=Sale.query.order_by(Sale.created_at.desc()).limit(8).all(),
    )


# ----------------------------------------------------------------- товары
@app.route("/products", methods=["GET", "POST"])
def products():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        price = parse_money(request.form.get("price"))
        if not name or price is None:
            flash("Укажите название и цену", "error")
        else:
            db.session.add(Product(name=name, price=price))
            db.session.commit()
            flash(f"Товар «{name}» добавлен", "ok")
        return redirect(url_for("products"))
    q = request.args.get("q", "").strip()
    query = Product.query
    if q:
        query = query.filter(Product.name.ilike(f"%{q}%"))
    items = query.order_by(Product.active.desc(), Product.name).all()
    return render_template("products.html", items=items, q=q)


@app.route("/products/<int:pid>", methods=["GET", "POST"])
def product_edit(pid):
    p = db.get_or_404(Product, pid)
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        price = parse_money(request.form.get("price"))
        if not name or price is None:
            flash("Укажите название и цену", "error")
            return redirect(url_for("product_edit", pid=pid))
        if price != D(p.price):
            db.session.add(PriceChange(product=p, old_price=p.price, new_price=price))
            p.price = price
        p.name = name
        p.active = request.form.get("active") == "1"
        db.session.commit()
        flash("Товар сохранён. Цены в уже оформленных продажах не изменились.", "ok")
        return redirect(url_for("products"))
    sold = db.session.query(func.sum(SaleItem.quantity), func.sum(SaleItem.amount)).filter(SaleItem.product_id == pid).one()
    return render_template("product_edit.html", p=p, sold_qty=sold[0] or 0, sold_sum=D(sold[1]))


@app.route("/products/<int:pid>/delete", methods=["POST"])
def product_delete(pid):
    p = db.get_or_404(Product, pid)
    if SaleItem.query.filter_by(product_id=pid).first():
        p.active = False
        flash("Товар уже есть в продажах — он скрыт из списка продаж, история сохранена.", "ok")
    else:
        db.session.delete(p)
        flash("Товар удалён", "ok")
    db.session.commit()
    return redirect(url_for("products"))


# --------------------------------------------------------------- магазины
def store_from_form(s=None, prefix=""):
    s = s or Store()
    s.name = request.form.get(prefix + "name", "").strip()
    s.contact_person = request.form.get(prefix + "contact_person", "").strip()
    s.phone = request.form.get(prefix + "phone", "").strip()
    s.address = request.form.get(prefix + "address", "").strip()
    s.notes = request.form.get(prefix + "notes", "").strip()
    return s


@app.route("/stores")
def stores():
    q = request.args.get("q", "").strip()
    query = Store.query
    if q:
        like = f"%{q}%"
        query = query.filter(or_(Store.name.ilike(like), Store.contact_person.ilike(like),
                                 Store.phone.ilike(like), Store.address.ilike(like)))
    return render_template("stores.html", items=query.order_by(Store.name).all(),
                           totals=store_totals(), q=q)


@app.route("/stores/new", methods=["GET", "POST"])
def store_new():
    if request.method == "POST":
        s = store_from_form()
        if not s.name:
            flash("Укажите название магазина", "error")
            return render_template("store_form.html", s=s)
        db.session.add(s)
        db.session.commit()
        flash("Магазин добавлен", "ok")
        return redirect(url_for("store_view", sid=s.id))
    return render_template("store_form.html", s=None)


@app.route("/stores/<int:sid>/edit", methods=["GET", "POST"])
def store_edit(sid):
    s = db.get_or_404(Store, sid)
    if request.method == "POST":
        store_from_form(s)
        if not s.name:
            flash("Укажите название магазина", "error")
            return render_template("store_form.html", s=s)
        db.session.commit()
        flash("Данные магазина сохранены", "ok")
        return redirect(url_for("store_view", sid=sid))
    return render_template("store_form.html", s=s)


@app.route("/stores/<int:sid>")
def store_view(sid):
    s = db.get_or_404(Store, sid)
    t = store_totals().get(sid, {"total": ZERO, "paid": ZERO, "debt": ZERO, "count": 0})
    unpaid = (Sale.query.filter(Sale.store_id == sid, Sale.total > Sale.paid)
              .order_by(Sale.created_at).all())
    sales = Sale.query.filter_by(store_id=sid).order_by(Sale.created_at.desc()).limit(50).all()
    payments = Payment.query.filter_by(store_id=sid).order_by(Payment.paid_at.desc()).limit(50).all()
    return render_template("store_view.html", s=s, t=t, unpaid=unpaid, sales=sales,
                           payments=payments, now=now())


@app.route("/stores/<int:sid>/pay", methods=["POST"])
def store_pay(sid):
    s = db.get_or_404(Store, sid)
    unpaid = (Sale.query.filter(Sale.store_id == sid, Sale.total > Sale.paid)
              .order_by(Sale.created_at, Sale.id).all())
    debt = sum((x.debt for x in unpaid), ZERO)
    if request.form.get("full") == "1":
        amount = debt
    else:
        amount = parse_money(request.form.get("amount"))
    if not amount or amount <= 0:
        flash("Укажите сумму оплаты", "error")
        return redirect(url_for("store_view", sid=sid))
    when = parse_dt(request.form.get("paid_at")) or now()
    note = request.form.get("note", "").strip()
    left = min(amount, debt)
    for sale in unpaid:  # гасим сначала самые старые продажи
        if left <= 0:
            break
        left -= add_payment(sale, left, when, note)
    db.session.commit()
    applied = min(amount, debt)
    msg = f"Оплата {money_filter(applied)} принята от «{s.name}»."
    if amount > debt:
        msg += f" Сумма больше долга — лишние {money_filter(amount - debt)} не учтены."
    flash(msg, "ok")
    return redirect(url_for("store_view", sid=sid))


@app.route("/stores/<int:sid>/delete", methods=["POST"])
def store_delete(sid):
    s = db.get_or_404(Store, sid)
    if Sale.query.filter_by(store_id=sid).first():
        flash("У магазина есть продажи — удалить нельзя.", "error")
        return redirect(url_for("store_view", sid=sid))
    db.session.delete(s)
    db.session.commit()
    flash("Магазин удалён", "ok")
    return redirect(url_for("stores"))


# ---------------------------------------------------------------- продажи
@app.route("/sales")
def sales():
    d_from, d_to, start, end = period_from_args(default="all")
    q = Sale.query
    if start:
        q = q.filter(Sale.created_at >= start, Sale.created_at < end)
    store_id = request.args.get("store", type=int)
    if store_id:
        q = q.filter(Sale.store_id == store_id)
    status = request.args.get("status", "")
    q = apply_status_filter(q, status)
    total, paid, count = q.with_entities(func.sum(Sale.total), func.sum(Sale.paid), func.count(Sale.id)).one()
    items = q.order_by(Sale.created_at.desc(), Sale.id.desc()).limit(500).all()
    return render_template("sales.html", items=items, stores=Store.query.order_by(Store.name).all(),
                           f={"from": d_from, "to": d_to, "store": store_id, "status": status},
                           sum_total=D(total), sum_paid=D(paid), count=count)


@app.route("/sales/new", methods=["GET", "POST"])
def sale_new():
    products_list = Product.query.filter_by(active=True).order_by(Product.name).all()
    if request.method == "POST":
        lines = []
        for p in products_list:
            try:
                qty = int(request.form.get(f"qty_{p.id}") or 0)
            except ValueError:
                qty = 0
            if qty > 0:
                lines.append((p, qty))
        if not lines:
            flash("Добавьте хотя бы один товар", "error")
            return redirect(url_for("sale_new", store=request.form.get("store_id")))

        sid = request.form.get("store_id", "")
        if sid == "new":
            store = store_from_form(prefix="new_")
            if not store.name:
                flash("Укажите название нового магазина", "error")
                return redirect(url_for("sale_new"))
            db.session.add(store)
        else:
            store = db.session.get(Store, int(sid)) if sid.isdigit() else None
            if not store:
                flash("Выберите магазин", "error")
                return redirect(url_for("sale_new"))

        when = parse_dt(request.form.get("created_at")) or now()
        sale = Sale(store=store, created_at=when, note=request.form.get("note", "").strip(),
                    total=ZERO, paid=ZERO)
        total = ZERO
        for p, qty in lines:
            amount = D(p.price) * qty
            sale.items.append(SaleItem(product_id=p.id, product_name=p.name, quantity=qty,
                                       price=p.price, amount=amount))
            total += amount
        sale.total = total
        db.session.add(sale)
        db.session.flush()

        mode = request.form.get("pay_mode", "none")
        if mode == "full":
            add_payment(sale, total, when, "при продаже")
        elif mode == "partial":
            amt = parse_money(request.form.get("pay_amount")) or ZERO
            add_payment(sale, amt, when, "при продаже")
        db.session.commit()
        flash(f"Продажа №{sale.id} сохранена на {money_filter(total)}", "ok")
        return redirect(url_for("sale_view", sale_id=sale.id))

    stores_list = Store.query.order_by(Store.name).all()
    return render_template("sale_new.html", products=products_list, stores=stores_list,
                           selected=request.args.get("store", type=int),
                           now=now().strftime("%Y-%m-%dT%H:%M"))


@app.route("/sales/<int:sale_id>")
def sale_view(sale_id):
    sale = db.get_or_404(Sale, sale_id)
    return render_template("sale_view.html", sale=sale, now=now().strftime("%Y-%m-%dT%H:%M"))


@app.route("/sales/<int:sale_id>/pay", methods=["POST"])
def sale_pay(sale_id):
    sale = db.get_or_404(Sale, sale_id)
    amount = sale.debt if request.form.get("full") == "1" else parse_money(request.form.get("amount"))
    if not amount or amount <= 0:
        flash("Укажите сумму оплаты", "error")
    elif sale.debt <= 0:
        flash("Продажа уже оплачена полностью", "error")
    else:
        when = parse_dt(request.form.get("paid_at")) or now()
        applied = add_payment(sale, amount, when, request.form.get("note", "").strip())
        db.session.commit()
        msg = f"Оплата {money_filter(applied)} зарегистрирована."
        if amount > applied:
            msg += f" Лишние {money_filter(amount - applied)} не учтены (больше долга)."
        flash(msg, "ok")
    return redirect(request.form.get("back") or url_for("sale_view", sale_id=sale_id))


@app.route("/sales/<int:sale_id>/delete", methods=["POST"])
def sale_delete(sale_id):
    sale = db.get_or_404(Sale, sale_id)
    db.session.delete(sale)
    db.session.commit()
    flash(f"Продажа №{sale_id} и её оплаты удалены", "ok")
    return redirect(url_for("sales"))


@app.route("/sales/<int:sale_id>/invoice")
def sale_invoice(sale_id):
    sale = db.get_or_404(Sale, sale_id)
    return render_template("invoice.html", sale=sale)


# ----------------------------------------------------------------- оплаты
@app.route("/payments")
def payments():
    d_from, d_to, start, end = period_from_args(default="all")
    q = Payment.query
    if start:
        q = q.filter(Payment.paid_at >= start, Payment.paid_at < end)
    store_id = request.args.get("store", type=int)
    if store_id:
        q = q.filter(Payment.store_id == store_id)
    total = D(q.with_entities(func.sum(Payment.amount)).scalar())
    items = q.order_by(Payment.paid_at.desc(), Payment.id.desc()).limit(500).all()
    return render_template("payments.html", items=items, total=total,
                           stores=Store.query.order_by(Store.name).all(),
                           f={"from": d_from, "to": d_to, "store": store_id})


@app.route("/payments/<int:pay_id>/delete", methods=["POST"])
def payment_delete(pay_id):
    p = db.get_or_404(Payment, pay_id)
    sale = p.sale
    db.session.delete(p)
    db.session.flush()
    db.session.refresh(sale)
    recalc_paid(sale)
    db.session.commit()
    flash("Оплата удалена, долг пересчитан", "ok")
    return redirect(request.form.get("back") or url_for("payments"))


# ------------------------------------------------------------------ долги
@app.route("/debts")
def debts():
    rows = debtors()
    return render_template("debts.html", rows=rows, total=sum((D(r.debt) for r in rows), ZERO))


# ----------------------------------------------------------------- отчёты
def build_report(start, end):
    sales_q = Sale.query.filter(Sale.created_at >= start, Sale.created_at < end)
    s_count, s_total, s_paid = sales_q.with_entities(func.count(Sale.id), func.sum(Sale.total), func.sum(Sale.paid)).one()
    payments_in = D(db.session.query(func.sum(Payment.amount))
                    .filter(Payment.paid_at >= start, Payment.paid_at < end).scalar())
    by_store = (db.session.query(Store.id, Store.name, func.count(Sale.id), func.sum(Sale.total), func.sum(Sale.paid))
                .join(Sale, Sale.store_id == Store.id)
                .filter(Sale.created_at >= start, Sale.created_at < end)
                .group_by(Store.id, Store.name).order_by(func.sum(Sale.total).desc()).all())
    by_product = (db.session.query(SaleItem.product_id, func.max(SaleItem.product_name),
                                   func.sum(SaleItem.quantity), func.sum(SaleItem.amount))
                  .join(Sale, Sale.id == SaleItem.sale_id)
                  .filter(Sale.created_at >= start, Sale.created_at < end)
                  .group_by(SaleItem.product_id).order_by(func.sum(SaleItem.amount).desc()).all())
    names = {p.id: p.name for p in Product.query.all()}
    by_day = (db.session.query(func.date(Sale.created_at), func.count(Sale.id), func.sum(Sale.total))
              .filter(Sale.created_at >= start, Sale.created_at < end)
              .group_by(func.date(Sale.created_at)).order_by(func.date(Sale.created_at)).all())
    deb = debtors()
    return {
        "count": s_count, "total": D(s_total), "paid": D(s_paid), "debt": D(s_total) - D(s_paid),
        "payments_in": payments_in,
        "by_store": [{"id": i, "name": n, "count": c, "total": D(t), "paid": D(p), "debt": D(t) - D(p)}
                     for i, n, c, t, p in by_store],
        "by_product": [{"name": names.get(pid, nm), "qty": int(q or 0), "total": D(t)}
                       for pid, nm, q, t in by_product],
        "by_day": [{"day": str(d), "count": c, "total": D(t)} for d, c, t in by_day],
        "debtors": [{"id": r.Store.id, "name": r.Store.name, "phone": r.Store.phone,
                     "debt": D(r.debt), "cnt": r.cnt} for r in deb],
        "debt_total": sum((D(r.debt) for r in deb), ZERO),
    }


@app.route("/reports")
def reports():
    d_from, d_to, start, end = period_from_args(default="month")
    return render_template("reports.html", r=build_report(start, end), d_from=d_from, d_to=d_to)


@app.route("/reports/export.xlsx")
def reports_export():
    from openpyxl import Workbook
    from openpyxl.styles import Font
    d_from, d_to, start, end = period_from_args(default="month")
    r = build_report(start, end)
    wb = Workbook()
    bold = Font(bold=True)

    def sheet(ws, title, header, rows, widths):
        ws.title = title
        ws.append(header)
        for c in ws[1]:
            c.font = bold
        for row in rows:
            ws.append(row)
        for i, w in enumerate(widths):
            ws.column_dimensions[chr(65 + i)].width = w

    period = f"{d_from:%d.%m.%Y} — {d_to:%d.%m.%Y}"
    ws = wb.active
    sheet(ws, "Сводка", ["Показатель", "Значение"], [
        ["Период", period], ["Количество продаж", r["count"]],
        ["Сумма продаж", float(r["total"])], ["Оплачено по этим продажам", float(r["paid"])],
        ["Долг по этим продажам", float(r["debt"])], ["Получено оплат за период", float(r["payments_in"])],
        ["Общий текущий долг", float(r["debt_total"])]], [32, 24])
    sheet(wb.create_sheet(), "По магазинам", ["Магазин", "Продаж", "Сумма", "Оплачено", "Долг"],
          [[x["name"], x["count"], float(x["total"]), float(x["paid"]), float(x["debt"])] for x in r["by_store"]],
          [32, 10, 16, 16, 16])
    sheet(wb.create_sheet(), "По товарам", ["Товар", "Продано, шт", "Сумма"],
          [[x["name"], x["qty"], float(x["total"])] for x in r["by_product"]], [32, 14, 16])
    sheet(wb.create_sheet(), "По дням", ["Дата", "Продаж", "Сумма"],
          [[x["day"], x["count"], float(x["total"])] for x in r["by_day"]], [14, 10, 16])
    sheet(wb.create_sheet(), "Задолженности", ["Магазин", "Телефон", "Неоплаченных продаж", "Долг"],
          [[x["name"], x["phone"], x["cnt"], float(x["debt"])] for x in r["debtors"]], [32, 18, 20, 16])
    sales_rows = []
    for s in (Sale.query.filter(Sale.created_at >= start, Sale.created_at < end)
              .order_by(Sale.created_at).all()):
        for it in s.items:
            sales_rows.append([s.id, s.created_at.strftime("%d.%m.%Y %H:%M"), s.store.name, it.product_name,
                               it.quantity, float(it.price), float(it.amount), float(s.total), float(s.paid), float(s.debt)])
    sheet(wb.create_sheet(), "Продажи", ["№", "Дата", "Магазин", "Товар", "Кол-во", "Цена", "Сумма позиции",
                                         "Итого продажа", "Оплачено", "Долг"], sales_rows,
          [8, 18, 28, 28, 10, 12, 16, 16, 14, 14])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name=f"otchet_{d_from}_{d_to}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


# ------------------------------------------------------ резервная копия
@app.route("/backup.json")
def backup():
    def row(o):
        out = {}
        for c in o.__table__.columns:
            v = getattr(o, c.name)
            if isinstance(v, Decimal):
                v = str(v)
            elif isinstance(v, datetime):
                v = v.isoformat()
            out[c.name] = v
        return out
    data = {"created_at": now().isoformat()}
    for model in (Product, PriceChange, Store, Sale, SaleItem, Payment):
        data[model.__tablename__] = [row(o) for o in model.query.order_by(model.id).all()]
    buf = io.BytesIO(json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8"))
    return send_file(buf, as_attachment=True, download_name=f"backup_{now():%Y-%m-%d_%H-%M}.json",
                     mimetype="application/json")


if __name__ == "__main__":
    app.run(debug=True)
