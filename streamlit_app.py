import hmac
import html as _html
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

import pandas as pd
import streamlit as st
from sqlalchemy import text

# =============================================================================
# 1. APP SETUP & CONSTANTS
# =============================================================================
st.set_page_config(page_title="Sports & Food Tracker", layout="wide")

# pool_pre_ping: Neon suspends idle computes, so test each pooled connection before using it
conn = st.connection("postgresql", type="sql", pool_pre_ping=True)

CURRENCY = "QAR"

# Groups are settled / displayed together. Anyone not listed is an individual.
# Guests can sit in a regular member's group so the group settlement pays their dues too.
GROUPS = {
    "Ahmed's Group": ["Ahmed", "Arsalan", "Kamran"],
    "Kashif's Group": ["Kashif", "Imran"],
}
GROUPED_USERS = {u for members in GROUPS.values() for u in members}

DEFAULT_SPORTS = ["Marvel Court Fee", "Bowling", "Cricket", "Table Tennis"]
DEFAULT_FOOD = [
    "Orange Bethak", "Food Bethak", "Tea/Snacks", "Mandi", "Others", "Lala Dabar", "Cake Castle",
    "Family Gathering", "NANA Tea", "MOM's Tea", "Nelofar Restaurant", "Matka Junction", "Hidden Flavor",
]

PAYMENT_CATEGORY = "Payment"      # category used on payment rows
ADJUST_CATEGORY = "Adjustment"    # category used on manual corrections and credit refunds
CATEGORIES = ["Sports", "Food", PAYMENT_CATEGORY, ADJUST_CATEGORY]

CENT = Decimal("0.01")


# =============================================================================
# 2. MONEY RULES
# =============================================================================
# expenses holds two kinds of rows, both with a positive amount:
#   charge  = a member's share of an expense (or an adjustment that adds to dues)
#   payment = money received from a member (or an adjustment that reduces dues)
# balance = total charges - total payments   (positive = owes, negative = advance credit)
# An advance payment simply leaves a negative balance, which later charges use up.

def money(x):
    return Decimal(str(x)).quantize(CENT, rounding=ROUND_HALF_UP)


def split_amount(total, n):
    """Split total into n shares that are whole cents and add up exactly to total."""
    cents = int(money(total) * 100)
    base, extra = divmod(cents, n)
    return [Decimal(base + (1 if i < extra else 0)) / 100 for i in range(n)]


def pin_ok(pin):
    try:
        expected = str(st.secrets["admin"]["pin"])
    except Exception:
        st.error("Admin PIN is not configured in secrets.")
        return False
    return hmac.compare_digest(pin.encode(), expected.encode())


def flash(where, msg):
    st.session_state[f"flash_{where}"] = msg


def show_flash(where):
    msg = st.session_state.pop(f"flash_{where}", None)
    if msg:
        st.success(msg)


# =============================================================================
# 3. DATABASE SCHEMA  (participants, category_activities, expenses)
# =============================================================================
SCHEMA_SQL = [
    "CREATE TABLE IF NOT EXISTS participants (name VARCHAR(100) PRIMARY KEY);",
    """
    CREATE TABLE IF NOT EXISTS category_activities (
        id SERIAL PRIMARY KEY,
        category VARCHAR(50) NOT NULL,
        activity_name VARCHAR(100) NOT NULL,
        CONSTRAINT unique_category_activity UNIQUE (category, activity_name)
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS expenses (
        id SERIAL PRIMARY KEY,
        entry_date DATE NOT NULL,
        user_name VARCHAR(100) NOT NULL REFERENCES participants(name) ON UPDATE CASCADE,
        entry_type VARCHAR(10) NOT NULL DEFAULT 'charge' CHECK (entry_type IN ('charge', 'payment')),
        category VARCHAR(50) NOT NULL,
        activity VARCHAR(100),
        amount NUMERIC(12, 2) NOT NULL CHECK (amount > 0),
        note TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    """,
    "CREATE INDEX IF NOT EXISTS idx_expenses_user_date ON expenses (user_name, entry_date, id);",
]


@st.cache_resource
def init_schema():
    with conn.session as s:
        for sql in SCHEMA_SQL:
            s.execute(text(sql))
        if s.execute(text("SELECT COUNT(*) FROM category_activities;")).scalar() == 0:
            s.execute(text("INSERT INTO category_activities (category, activity_name) VALUES (:c, :a) "
                           "ON CONFLICT DO NOTHING;"),
                      [{"c": "Sports", "a": a} for a in DEFAULT_SPORTS] +
                      [{"c": "Food", "a": a} for a in DEFAULT_FOOD])
        s.commit()
    return True


try:
    DB_OK = init_schema()
except Exception as e:
    DB_OK = False
    st.error(f"Error initializing DB schema: {e}")


# =============================================================================
# 4. DATA LOADING & WRITES
# =============================================================================
EXPENSE_COLS = ["id", "entry_date", "user_name", "entry_type", "category", "activity", "amount", "note"]
SIGNED = "CASE WHEN entry_type = 'charge' THEN amount ELSE -amount END"


def load_expense_data():
    try:
        df = conn.query(f"SELECT {', '.join(EXPENSE_COLS)} FROM expenses ORDER BY entry_date, id;", ttl=0)
    except Exception as e:
        st.error(f"Could not load expenses: {e}")
        return pd.DataFrame(columns=EXPENSE_COLS)
    if df.empty:
        return pd.DataFrame(columns=EXPENSE_COLS)
    df["id"] = df["id"].astype(int)
    df["entry_date"] = pd.to_datetime(df["entry_date"]).dt.date
    df["amount"] = df["amount"].astype(float)
    return df


def load_balances():
    """{member: charges - payments}, summed in the database so cents stay exact."""
    try:
        df = conn.query(f"SELECT user_name, SUM({SIGNED}) AS balance FROM expenses GROUP BY user_name;", ttl=0)
        return {r.user_name: round(float(r.balance), 2) for r in df.itertuples()}
    except Exception as e:
        st.error(f"Could not load balances: {e}")
        return {}


def load_participants():
    try:
        df = conn.query("SELECT name FROM participants ORDER BY name ASC;", ttl=0)
        return df["name"].tolist() if not df.empty else []
    except Exception as e:
        st.warning(f"Could not load participants: {e}")
        return []


def load_activities(category, fallback):
    try:
        df = conn.query(
            "SELECT DISTINCT TRIM(activity_name) AS activity_name FROM category_activities "
            "WHERE LOWER(TRIM(category)) = LOWER(TRIM(:cat)) ORDER BY activity_name ASC;",
            params={"cat": category}, ttl=0,
        )
        acts = [a for a in df["activity_name"].dropna().tolist() if str(a).strip()]
        return acts or fallback
    except Exception as e:
        st.warning(f"Failed to fetch activities for {category}: {e}")
        return fallback


def with_status(df):
    """Display only: each member's payments cover their oldest charges first.
    Adds status (paid / partial / open / payment) and open_amount. Nothing is stored."""
    out = df.copy()
    out["status"] = ""
    out["open_amount"] = 0.0
    for _, g in out.groupby("user_name", sort=False):
        is_pay = g["entry_type"] == "payment"
        pool = int(round(g.loc[is_pay, "amount"].sum() * 100))
        for idx in g.index[~is_pay]:                      # rows are already in date, id order
            cents = int(round(out.at[idx, "amount"] * 100))
            used = min(pool, cents)
            pool -= used
            out.at[idx, "open_amount"] = (cents - used) / 100
            out.at[idx, "status"] = "paid" if used == cents else ("partial" if used else "open")
        out.loc[g.index[is_pay], "status"] = "payment"
    return out


def run_write(sql, params=None):
    """Run one write statement in its own transaction."""
    with conn.session as s:
        s.execute(text(sql), params or {})
        s.commit()


INSERT_SQL = ("INSERT INTO expenses (entry_date, user_name, entry_type, category, activity, amount, note) "
              "VALUES (:entry_date, :user_name, :entry_type, :category, :activity, :amount, :note);")


def entry(entry_date, user, entry_type, category, activity, amount, note=None):
    return {"entry_date": entry_date, "user_name": user, "entry_type": entry_type, "category": category,
            "activity": activity or None, "amount": money(amount), "note": (note or "").strip() or None}


def add_entries(rows, new_members=()):
    """Insert rows (and any new members first) in one transaction: all saved or none."""
    if not rows:
        return
    with conn.session as s:
        for m in new_members:
            s.execute(text("INSERT INTO participants (name) VALUES (:n) ON CONFLICT DO NOTHING;"), {"n": m})
        s.execute(text(INSERT_SQL), rows)
        s.commit()


def _balance(s, user):
    return s.execute(text(f"SELECT COALESCE(SUM({SIGNED}), 0) FROM expenses WHERE user_name = :u;"),
                     {"u": user}).scalar()


def settle_members(users, on_date, activity):
    """Add a payment equal to each member's current dues, all in one transaction. Returns total paid."""
    total = Decimal("0")
    with conn.session as s:
        for u in users:
            bal = _balance(s, u)
            if bal > 0:
                s.execute(text(INSERT_SQL), entry(on_date, u, "payment", PAYMENT_CATEGORY, activity, bal))
                total += bal
        s.commit()
    return total


def refund_credit(user, on_date):
    """Credit handed back in cash: an Adjustment charge that brings the balance to zero."""
    with conn.session as s:
        bal = _balance(s, user)
        if bal >= 0:
            return Decimal("0")
        s.execute(text(INSERT_SQL), entry(on_date, user, "charge", ADJUST_CATEGORY, "Credit refund", -bal))
        s.commit()
    return -bal


def update_entry(entry_id, row):
    run_write("UPDATE expenses SET entry_date = :entry_date, user_name = :user_name, entry_type = :entry_type, "
              "category = :category, activity = :activity, amount = :amount, note = :note WHERE id = :id;",
              {**row, "id": entry_id})


def delete_entry(entry_id):
    run_write("DELETE FROM expenses WHERE id = :id;", {"id": entry_id})


def delete_entries_on(entry_date, user=None):
    """Delete every entry on one date (all members, or one member). Returns rows deleted."""
    sql = "DELETE FROM expenses WHERE entry_date = :d" + (" AND user_name = :u" if user else "") + ";"
    with conn.session as s:
        n = s.execute(text(sql), {"d": entry_date, "u": user}).rowcount
        s.commit()
    return n


if DB_OK:
    df_expenses = load_expense_data()
    balances = load_balances()
else:
    df_expenses, balances = pd.DataFrame(columns=EXPENSE_COLS), {}
saved_participants = load_participants() if DB_OK else []
all_users = sorted(saved_participants)
sports_activities = load_activities("Sports", DEFAULT_SPORTS) if DB_OK else DEFAULT_SPORTS
food_activities = load_activities("Food", DEFAULT_FOOD) if DB_OK else DEFAULT_FOOD
df_view = with_status(df_expenses)   # read-only: paid / partial / open for each charge


def entity_balances():
    """Groups first, then individuals. Each: name, members, balance."""
    ents = [{"name": g, "members": m, "balance": round(sum(balances.get(x, 0) for x in m), 2),
             "caption": ", ".join(m)} for g, m in GROUPS.items()]
    ents += [{"name": u, "members": [u], "balance": round(balances.get(u, 0), 2), "caption": "Individual"}
             for u in all_users if u not in GROUPED_USERS]
    return ents


def balance_label(bal):
    if bal > 0.005:
        return f"🔴 **{bal:.2f}** due"
    if bal < -0.005:
        return f"💳 **{abs(bal):.2f}** credit"
    return "🟢 **Settled**"


def render_in_grid(items, per_row, render):
    for start in range(0, len(items), per_row):
        cols = st.columns(per_row)
        for col, item in zip(cols, items[start:start + per_row]):
            with col:
                render(item)


# =============================================================================
# 4b. ARMOURY-STYLE THEME & HTML HELPERS
# =============================================================================
# <<THEME>>
THEME_CSS = r"""
@import url('https://fonts.googleapis.com/css2?family=Rajdhani:wght@500;600;700&family=Inter:wght@400;500&display=swap');
:root{--ac:#ff3b52;--bg:#0a0a0e;--pn:#14141a;--pn2:#1b1b23;--mut:#9a9aa8;--due:#ff5468;--cr:#4fc3ff;--ok:#2ee59d}
.stApp{background:var(--bg)}
header[data-testid="stHeader"]{background:transparent}
.block-container{padding-top:1.4rem;max-width:1500px}
h1,h2,h3{font-family:'Rajdhani',sans-serif!important;letter-spacing:2px;text-transform:uppercase}
.stTabs [data-baseweb="tab-list"]{gap:8px;background:#0e0e13;padding:8px 10px}
.stTabs [data-baseweb="tab"]{height:46px;padding:0 20px;background:transparent;color:var(--mut);font-family:'Rajdhani',sans-serif;font-weight:600;font-size:16px;letter-spacing:1.5px;text-transform:uppercase;transition:all .25s;clip-path:polygon(0 0,calc(100% - 10px) 0,100% 10px,100% 100%,10px 100%,0 calc(100% - 10px))}
.stTabs [data-baseweb="tab"]:hover{background:#1a1a22;color:#fff}
.stTabs [aria-selected="true"]{background:var(--ac)!important;color:#0a0a0e!important}
.stTabs [data-baseweb="tab-highlight"],.stTabs [data-baseweb="tab-border"]{display:none}
div[data-testid="stVerticalBlockBorderWrapper"]{background:var(--pn);border:0!important;border-top:3px solid var(--ac)!important;border-radius:0!important}
div[data-testid="stMetric"]{background:var(--pn);padding:14px 16px;border-top:3px solid var(--ac)}
div[data-testid="stMetricValue"]{font-family:'Rajdhani',sans-serif;font-weight:700}
.stButton>button,.stDownloadButton>button,[data-testid="stFormSubmitButton"]>button{border:0;border-radius:0;background:#262630;color:#fff;font-family:'Rajdhani',sans-serif;font-weight:600;font-size:16px;letter-spacing:2px;text-transform:uppercase;padding:.55rem 1.4rem;transition:all .25s;clip-path:polygon(0 0,calc(100% - 12px) 0,100% 12px,100% 100%,12px 100%,0 calc(100% - 12px))}
.stButton>button:hover,.stDownloadButton>button:hover,[data-testid="stFormSubmitButton"]>button:hover{background:#34343f;color:#fff;transform:translateY(-2px)}
button[kind="primary"],button[kind="primaryFormSubmit"],[data-testid="stBaseButton-primary"],[data-testid="stBaseButton-primaryFormSubmit"]{background:var(--ac)!important;color:#0a0a0e!important}
button[kind="primary"]:hover,[data-testid="stBaseButton-primary"]:hover{filter:brightness(1.15);box-shadow:0 0 24px var(--ac)}
[data-testid="stForm"]{border:0;background:transparent;padding:0}
.top{display:flex;align-items:center;justify-content:space-between;gap:16px;flex-wrap:wrap;margin-bottom:14px}
.top h2{font-size:30px;margin:0;letter-spacing:3px;color:#ececf2}
.pill{display:flex;align-items:center;gap:8px;font-size:13px;color:var(--mut);background:var(--pn);padding:8px 14px;clip-path:polygon(0 0,calc(100% - 8px) 0,100% 8px,100% 100%,8px 100%,0 calc(100% - 8px))}
.dot{width:9px;height:9px;border-radius:50%;background:var(--ok);animation:pulse 1.6s infinite}
@keyframes pulse{0%{box-shadow:0 0 0 0 rgba(46,229,157,.7)}100%{box-shadow:0 0 0 10px rgba(46,229,157,0)}}
@keyframes rise{0%{opacity:0;transform:translateY(14px)}100%{opacity:1;transform:none}}
@keyframes grow{0%{transform:scaleX(0)}100%{transform:scaleX(1)}}
@keyframes sweep{0%{left:-160px}100%{left:110%}}
.hero{position:relative;overflow:hidden;padding:28px 34px;margin-bottom:18px;background:linear-gradient(110deg,#17171f 0%,#1d0f14 60%,#2b0f17 100%);display:flex;justify-content:space-between;align-items:center;gap:20px;flex-wrap:wrap;color:#ececf2;clip-path:polygon(0 0,calc(100% - 30px) 0,100% 30px,100% 100%,30px 100%,0 calc(100% - 30px))}
.hero::after{content:"";position:absolute;top:0;bottom:0;width:140px;left:-160px;background:linear-gradient(90deg,transparent,rgba(255,255,255,.07),transparent);transform:skewX(-20deg);animation:sweep 5s linear infinite}
.hero h1{font:700 44px 'Rajdhani',sans-serif;letter-spacing:2px;margin:0;text-transform:uppercase}
.hero p{margin:6px 0 0;color:#b4b4c2;font-size:15px}
.split{position:relative;z-index:1;width:300px;font-size:12px;color:#b4b4c2}
.split .sh{display:flex;justify-content:space-between;margin-bottom:6px}
.sb{display:flex;height:26px;overflow:hidden}
.sb i{display:flex;align-items:center;justify-content:center;font:700 15px 'Rajdhani',sans-serif;font-style:normal;color:#0a0a0e;transform-origin:left;animation:grow 1.2s cubic-bezier(.2,.8,.2,1) both}
.sb .f,.sl .f{background:var(--ac)}.sb .s,.sl .s{background:var(--cr)}
.sl{display:flex;gap:18px;margin-top:8px}
.sl u{display:inline-block;width:9px;height:9px;margin-right:6px}
.bar{display:flex;align-items:center;gap:14px;flex-wrap:wrap;background:var(--pn);padding:14px 20px;margin-bottom:14px;color:#ececf2;clip-path:polygon(0 0,calc(100% - 20px) 0,100% 20px,100% 100%,20px 100%,0 calc(100% - 20px))}
.bar h1{font:700 26px 'Rajdhani',sans-serif;letter-spacing:2px;margin:0;text-transform:uppercase}
.bar span{color:var(--mut);font-size:13px}
.fh{font:700 20px 'Rajdhani',sans-serif;letter-spacing:3px;text-transform:uppercase;color:#ececf2;border-top:3px solid var(--k);padding-top:10px;margin-bottom:6px}
.fh.sp{--k:var(--cr)}.fh.fd{--k:var(--ac)}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:16px;margin-bottom:18px}
.tile{position:relative;background:var(--pn);padding:18px 20px;transition:all .3s;animation:rise .6s both;color:#ececf2;clip-path:polygon(0 0,calc(100% - 16px) 0,100% 16px,100% 100%,16px 100%,0 calc(100% - 16px))}
.tile:hover{background:var(--pn2);transform:translateY(-4px)}
.tile::before{content:"";position:absolute;top:0;left:0;height:3px;width:46%;background:var(--ac);transition:width .4s}
.tile:hover::before{width:100%}
.tile small{color:var(--mut);font-size:12px;letter-spacing:1.5px;text-transform:uppercase}
.tile b{display:block;font:700 38px 'Rajdhani',sans-serif;margin-top:4px}
.tile i{font-style:normal;font-size:13px;color:var(--mut)}
.cols{display:grid;grid-template-columns:minmax(0,2fr) minmax(0,1fr);gap:18px;margin-bottom:18px}
.panel{background:var(--pn);padding:20px 22px;margin-bottom:18px;color:#ececf2;clip-path:polygon(0 0,calc(100% - 20px) 0,100% 20px,100% 100%,20px 100%,0 calc(100% - 20px))}
.cols .panel{margin-bottom:0}
.panel h3{font:600 16px 'Rajdhani',sans-serif;letter-spacing:2.5px;text-transform:uppercase;margin:0 0 14px;color:#b4b4c2}
.members{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:12px}
.m{background:var(--pn2);padding:14px;transition:all .25s}
.m:hover{background:#242430;transform:translateY(-3px);box-shadow:0 6px 22px rgba(0,0,0,.5)}
.m b{display:block;font:600 17px 'Rajdhani',sans-serif;letter-spacing:1px}
.m span{font-size:12px;color:var(--mut)}
.m em{display:block;font:700 24px 'Rajdhani',sans-serif;font-style:normal;margin-top:8px}
.due{color:var(--due)}.cr{color:var(--cr)}.ok{color:var(--ok)}
.row{display:grid;grid-template-columns:90px 1fr 80px;align-items:center;gap:10px;font-size:13px;margin-bottom:12px}
.track{height:10px;background:#0e0e13}
.nb{height:100%;transform-origin:left;animation:grow 1.4s cubic-bezier(.2,.8,.2,1) both}
.nb.due{background:var(--due)}.nb.cr{background:var(--cr)}
.note{font-size:13px;color:var(--mut)}
.tag{font:600 11px 'Rajdhani',sans-serif;letter-spacing:1.5px;padding:3px 9px;text-transform:uppercase}
.tag.op{background:#2a141a;color:var(--due)}.tag.ok{background:#12261f;color:var(--ok)}
.tw{overflow:auto;max-height:440px}
.bt{border-collapse:collapse;width:100%;font-size:13px;white-space:nowrap;color:#ececf2}
.bt th,.bt td{padding:9px 12px;text-align:right;border-top:1px solid #23232d}
.bt thead th{position:sticky;top:0;background:var(--pn);font:600 12px 'Rajdhani',sans-serif;letter-spacing:1.5px;text-transform:uppercase;color:#b4b4c2;border-top:0;z-index:2}
.bt th:first-child{text-align:left;position:sticky;left:0;background:var(--pn);z-index:1}
.bt thead th:first-child{z-index:3}
.bt tbody th{font:600 14px 'Rajdhani',sans-serif;color:#ececf2}
.bt tbody tr{transition:background .2s}
.bt tbody tr:hover,.bt tbody tr:hover th{background:var(--pn2)}
.bt td.op{color:var(--due)}.bt td.pd{color:var(--ok)}.bt td.na{color:#7c7c8a}
.bt .sg{color:#b4b4c2}.bt .tt{color:#ececf2;font-weight:500}
.bt.lg th,.bt.lg td{text-align:left}.bt.lg .n{text-align:right}
.bt td.pt,.bt .pp{color:var(--cr)}
.bt td small{display:block;font-size:11px}
.dg{background:var(--pn);margin-bottom:12px;color:#ececf2;clip-path:polygon(0 0,calc(100% - 16px) 0,100% 16px,100% 100%,16px 100%,0 calc(100% - 16px))}
.dg summary{list-style:none;display:flex;align-items:center;gap:18px;padding:16px 22px;cursor:pointer;font-size:14px;color:#b4b4c2;transition:background .2s}
.dg summary::-webkit-details-marker{display:none}
.dg summary:hover{background:var(--pn2)}
.dg summary::before{content:"\203A";font:700 22px 'Rajdhani',sans-serif;color:var(--ac);transition:transform .25s;width:12px}
.dg[open] summary::before{transform:rotate(90deg)}
.dg summary b{font:700 19px 'Rajdhani',sans-serif;letter-spacing:1.5px;color:#ececf2;min-width:130px}
.dg summary .tot{margin-left:auto;font:600 17px 'Rajdhani',sans-serif;color:#ececf2}
.dg .tw{padding:0 22px 18px;max-height:none}
@media (max-width:900px){.cols{grid-template-columns:1fr}.hero h1{font-size:32px}.split{width:100%}}
@media (prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important}}
"""


def esc(v):
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return ""
    return _html.escape(str(v))


def hero_html(title, subtitle, extra=""):
    return (f'<div class="hero"><div><h1>{esc(title)}</h1><p>{esc(subtitle)}</p></div>{extra}</div>')


def bar_html(title, note=""):
    n = f"<span>{esc(note)}</span>" if note else ""
    return f'<div class="bar"><h1>{esc(title)}</h1>{n}</div>'


def split_bar_html(food, sports):
    total = food + sports
    if total <= 0:
        return ""
    fp = food / total * 100
    sp = 100 - fp
    return (f'<div class="split"><div class="sh"><span>Overall spend split</span><span>{total:,.0f} {CURRENCY}</span></div>'
            f'<div class="sb"><i class="f" style="width:{fp:.1f}%">{fp:.1f}%</i>'
            f'<i class="s" style="width:{sp:.1f}%;animation-delay:.25s">{sp:.1f}%</i></div>'
            f'<div class="sl"><span><u class="f"></u>Food {food:,.0f} {CURRENCY}</span>'
            f'<span><u class="s"></u>Sports {sports:,.0f} {CURRENCY}</span></div></div>')


def tiles_html(items):
    out = "".join(
        f'<div class="tile" style="animation-delay:{0.05 + i * 0.1:.2f}s"><small>{esc(l)}</small>'
        f'<b class="{c}">{esc(v)}</b><i>{esc(u)}</i></div>' for i, (l, v, u, c) in enumerate(items))
    return f'<div class="tiles">{out}</div>'


def member_cards_html(ents):
    cards = []
    for e in ents:
        b = e["balance"]
        if b > 0.005:
            cls, txt = "due", f"{b:,.2f} due"
        elif b < -0.005:
            cls, txt = "cr", f"{abs(b):,.2f} credit"
        else:
            cls, txt = "ok", "Settled"
        cards.append(f'<div class="m"><b>{esc(e["name"])}</b><span>{esc(e["caption"])}</span><em class="{cls}">{txt}</em></div>')
    return f'<div class="panel"><h3>Quick status</h3><div class="members">{"".join(cards)}</div></div>'


def net_bars_html(ents):
    nz = [e for e in ents if abs(e["balance"]) > 0.005]
    if not nz:
        body = '<div class="note">Everyone is settled.</div>'
    else:
        mx = max(abs(e["balance"]) for e in nz)
        rows = []
        for e in nz:
            b = e["balance"]
            cls = "due" if b > 0 else "cr"
            rows.append(f'<div class="row"><span>{esc(e["name"])}</span><div class="track"><div class="nb {cls}" '
                        f'style="width:{abs(b) / mx * 100:.0f}%"></div></div><span class="{cls}">{b:,.2f}</span></div>')
        body = "".join(rows)
    return f'<div class="panel"><h3>Net balance</h3>{body}</div>'


def breakup_table_html(df):
    """df = with_status(...) output (rows with status / open_amount columns)."""
    ch = df[df["entry_type"] == "charge"]
    pay = df[df["entry_type"] == "payment"]
    per = ch.groupby(["entry_date", "user_name"]).agg(amount=("amount", "sum"), left=("open_amount", "sum")).reset_index()
    users = sorted(df["user_name"].unique())
    cell = {(r.entry_date, r.user_name): (r.amount, r.left) for r in per.itertuples()}
    paid_in = pay.groupby(["entry_date", "user_name"])["amount"].sum().to_dict()   # payments per member per day
    cat = ch.groupby(["entry_date", "category"])["amount"].sum().unstack(fill_value=0)
    received = pay.groupby("entry_date")["amount"].sum()
    day_total = ch.groupby("entry_date")["amount"].sum()
    head = ("<tr><th>Date</th>" + "".join(f"<th>{esc(u)}</th>" for u in users) +
            '<th class="sg">Σ Sports</th><th class="sg">Σ Food</th><th class="sg">Σ Payments</th><th class="sg">Total day</th></tr>')
    rows = []
    for d in sorted(set(df["entry_date"]), reverse=True):
        tds = []
        for u in users:
            parts, cls = [], "na"
            if (d, u) in cell:                        # charge: ✅ paid, 🟡 partly paid, ❌ open
                a, left = cell[(d, u)]
                mark, cls = ("✅", "") if left < 0.005 else (("🟡", "op") if left < a - 0.005 else ("❌", "op"))
                parts.append(f"{a:.1f}{mark}")
            if (d, u) in paid_in:                     # payment received from this member on this day
                parts.append(f'<span class="pp">💳 +{paid_in[(d, u)]:.2f}</span>')
                cls = cls if (d, u) in cell else "pt"
            tds.append(f'<td class="{cls}">{"<br>".join(parts) if parts else "-"}</td>')
        sums = "".join(f'<td class="sg">{(cat[c][d] if (c in cat.columns and d in cat.index) else 0):.1f}</td>'
                       for c in ("Sports", "Food"))
        sums += f'<td class="sg">{float(received.get(d, 0)):.1f}</td>'
        rows.append(f'<tr><th scope="row">{d.strftime("%d %b %Y")}</th>{"".join(tds)}{sums}'
                    f'<td class="sg tt">{float(day_total.get(d, 0)):.1f}</td></tr>')
    return (f'<div class="panel"><h3>🗓️ Individual Breakup Table</h3><div class="tw"><table class="bt">'
            f'<thead>{head}</thead><tbody>{"".join(rows)}</tbody></table></div></div>')


def _status_cell(r):
    if r.entry_type == "payment":
        return '<td class="pt">💳 Payment</td>'
    if r.status == "paid":
        return '<td class="pd">✅ Paid</td>'
    if r.status == "partial":
        return f'<td class="op">🟡 Partial · {r.open_amount:,.2f} left</td>'
    return '<td class="op">❌ Open</td>'


def ledger_html(view):
    groups = []
    for i, d in enumerate(sorted(view["entry_date"].unique(), reverse=True)):
        g = view[view["entry_date"] == d]
        ch = g[g["entry_type"] == "charge"]
        pay = g[g["entry_type"] == "payment"]
        n_open = int((ch["status"] != "paid").sum())
        tag = ""
        if len(ch):
            tag = f'<span class="tag op">{n_open} open</span>' if n_open else '<span class="tag ok">All paid</span>'
        parts = []
        if len(ch):
            parts.append(f'{ch["amount"].sum():,.2f} {CURRENCY} charged')
        if len(pay):
            parts.append(f'{pay["amount"].sum():,.2f} {CURRENCY} received')
        rows = "".join(
            f'<tr><th scope="row">{esc(r.user_name)}</th><td>{esc(r.entry_type.title())}</td><td>{esc(r.category)}</td>'
            f'<td>{esc(r.activity)}</td><td class="n{" pt" if r.entry_type == "payment" else ""}">'
            f'{"+" if r.entry_type == "payment" else ""}{r.amount:,.2f}</td>{_status_cell(r)}</tr>'
            for r in g.itertuples())
        table = ('<div class="tw"><table class="bt lg"><thead><tr><th>Member</th><th>Type</th><th>Category</th>'
                 f'<th>Activity</th><th class="n">Amount</th><th>Status</th></tr></thead><tbody>{rows}</tbody></table></div>')
        groups.append(f'<details class="dg"{" open" if i == 0 else ""}><summary><b>{d.strftime("%d %b %Y")}</b>'
                      f'<span>{len(g)} entries</span><span class="tot">{" · ".join(parts)}</span>{tag}</summary>{table}</details>')
    return "".join(groups)

# <<END THEME>>

# =============================================================================
# 5. TABS
# =============================================================================
st.markdown("<style>" + THEME_CSS + "</style>", unsafe_allow_html=True)
st.markdown('<div class="top"><h2>Sports and Food Tracker</h2><div class="pill"><span class="dot"></span>Live data</div></div>',
            unsafe_allow_html=True)
if not DB_OK:
    st.markdown(bar_html("Database setup failed", "See the error above"), unsafe_allow_html=True)
    st.stop()

tabs = st.tabs(["📊 Group Summary", "📋 Daily Ledger", "📥 New Entry", "🛠️ Admin Control", "🔌 System Health"])

# --- TAB 1: GROUP SUMMARY ----------------------------------------------------
with tabs[0]:
    if df_expenses.empty:
        st.markdown(hero_html("Group Summary", "No records yet. Add one from the New Entry tab."), unsafe_allow_html=True)
    else:
        charges = df_expenses[df_expenses["entry_type"] == "charge"]
        spend = charges.groupby("category")["amount"].sum()
        st.markdown(hero_html("Group Summary",
                              f"Dues, credits and payments across {len(all_users)} members, live from your database.",
                              split_bar_html(float(spend.get("Food", 0)), float(spend.get("Sports", 0)))),
                    unsafe_allow_html=True)
        due_total = sum(b for b in balances.values() if b > 0)
        credit_total = sum(-b for b in balances.values() if b < 0)
        received = df_expenses.loc[df_expenses["entry_type"] == "payment", "amount"].sum()
        st.markdown(tiles_html([
            ("Outstanding dues", f"{due_total:,.2f}", CURRENCY, "due"),
            ("Credit held", f"{credit_total:,.2f}", CURRENCY, "cr"),
            ("Total received", f"{received:,.2f}", CURRENCY, ""),
            ("Records", f"{len(df_expenses):,}", "All time", ""),
        ]), unsafe_allow_html=True)
        ents = entity_balances()
        st.markdown('<div class="cols">' + member_cards_html(ents) + net_bars_html(ents) + "</div>",
                    unsafe_allow_html=True)
        st.markdown(breakup_table_html(df_view), unsafe_allow_html=True)

# --- TAB 2: DAILY LEDGER -----------------------------------------------------
with tabs[1]:
    st.markdown(bar_html("Daily Ledger", "Charges and payments, newest date first"), unsafe_allow_html=True)
    if df_expenses.empty:
        st.info("Nothing to show yet.")
    else:
        lf1, lf2 = st.columns([2, 2])
        sel_user = lf1.selectbox("Filter by member", ["All"] + all_users, key="ledger_user")
        sel_status = lf2.radio("Show", ["All", "Open only", "Paid only"], horizontal=True, key="ledger_status")
        ledger_df = df_view if sel_user == "All" else df_view[df_view["user_name"] == sel_user]
        if sel_status == "Open only":
            ledger_df = ledger_df[(ledger_df["entry_type"] == "charge") & (ledger_df["status"] != "paid")]
        elif sel_status == "Paid only":
            ledger_df = ledger_df[(ledger_df["entry_type"] == "charge") & (ledger_df["status"] == "paid")]
        if ledger_df.empty:
            st.info("No entries match these filters.")
        else:
            st.markdown(ledger_html(ledger_df), unsafe_allow_html=True)

# --- TAB 3: NEW ENTRY --------------------------------------------------------
with tabs[2]:
    st.markdown(bar_html("Add New Record", "Shares are rounded to cents and always add up to the total"), unsafe_allow_html=True)
    show_flash("entry")
    if not all_users:
        st.info("Add members first from Admin Control → User Management.")
    with st.form("expense_form", clear_on_submit=True):
        event_date = st.date_input("Event Date", value=date.today())
        c1, c2 = st.columns(2)
        with c1:
            st.markdown('<div class="fh sp">Sports</div>', unsafe_allow_html=True)
            sports_act = st.selectbox("Activity", options=sports_activities, key="sports_activity")
            sports_total = st.number_input(f"Total Amount ({CURRENCY})", min_value=0.0, step=5.0, key="sports_total")
            sports_sel = st.multiselect("Select Players", options=all_users, key="sports_players")
        with c2:
            st.markdown('<div class="fh fd">Food</div>', unsafe_allow_html=True)
            food_act = st.selectbox("Activity", options=food_activities, key="food_activity")
            food_total = st.number_input(f"Total Amount ({CURRENCY})", min_value=0.0, step=5.0, key="food_total")
            food_sel = st.multiselect("Select Consumers", options=all_users, key="food_players")

        if st.form_submit_button("Submit"):
            problems = []
            if sports_total > 0 and not sports_sel:
                problems.append("Sports amount entered but no players selected.")
            if food_total > 0 and not food_sel:
                problems.append("Food amount entered but no consumers selected.")

            rows = []
            for cat, act, total, people in (("Sports", sports_act, sports_total, sports_sel),
                                            ("Food", food_act, food_total, food_sel)):
                if people and total > 0:
                    for person, share in zip(people, split_amount(total, len(people))):
                        rows.append(entry(event_date, person, "charge", cat, act, share))
            if problems:
                for msg in problems:
                    st.error(msg)
            elif not rows:
                st.warning("Nothing to record.")
            else:
                try:
                    add_entries(rows)
                    flash("entry", f"✅ Recorded {len(rows)} shares for {event_date:%d %b %Y}.")
                    st.rerun()
                except Exception as e:
                    st.error(f"Could not save: {e}")

# --- TAB 4: ADMIN ------------------------------------------------------------
with tabs[3]:
    st.markdown(bar_html("Admin Control Center", "Payments, settlements, adjustments, records and members"),
                unsafe_allow_html=True)

    if not st.session_state.get("authenticated"):
        with st.form("admin_login"):
            pin = st.text_input("Enter Admin PIN", type="password")
            if st.form_submit_button("Login"):
                if pin_ok(pin):
                    st.session_state.authenticated = True
                    st.rerun()
                else:
                    st.error("Incorrect PIN")
    else:
        h1, h2 = st.columns([3, 1])
        with h1:
            admin_task = st.selectbox("Select Administrative Task", [
                "Credit / Payments", "Member Settlement", "Group Payments", "Adjustments",
                "Edit / Delete Entries", "Categories Management", "User Management", "Bulk Operations"])
        with h2:
            st.write(" ")
            if st.button("Logout", width="stretch"):
                st.session_state.authenticated = False
                st.rerun()
        st.divider()
        show_flash("admin")

        # ---- Credit / Payments ----
        if admin_task == "Credit / Payments":
            st.subheader("💳 Payment / Advance Credit")
            st.caption("A payment is saved as its own row. It clears the member's dues, and anything above "
                       "their dues stays as advance credit that later charges use up automatically.")
            if not all_users:
                st.info("Add members first.")
            else:
                cc1, cc2, cc3 = st.columns([2, 2, 2])
                c_user = cc1.selectbox("Member", all_users, key="cr_user")
                c_amt = cc2.number_input(f"Amount ({CURRENCY})", min_value=0.0, step=5.0, key="cr_amt")
                c_date = cc3.date_input("Payment Date", value=date.today(), key="cr_date")
                c_note = st.text_input("Note (optional)", key="cr_note",
                                       placeholder="e.g. paid by Ahmed for his guest")

                bal = money(balances.get(c_user, 0.0))
                p1, p2, p3 = st.columns(3)
                p1.metric("Current Dues" if bal >= 0 else "Current Credit", f"{abs(bal):.2f} {CURRENCY}")
                if c_amt > 0:
                    after = bal - money(c_amt)
                    p2.metric("Dues Cleared", f"{min(max(bal, Decimal('0')), money(c_amt)):.2f} {CURRENCY}")
                    p3.metric("Credit After" if after <= 0 else "Still Due After", f"{abs(after):.2f} {CURRENCY}")

                if st.button("Apply Payment", type="primary", disabled=c_amt <= 0, key="cr_apply"):
                    try:
                        amt = money(c_amt)
                        add_entries([entry(c_date, c_user, "payment", PAYMENT_CATEGORY,
                                           "Advance Payment", amt, c_note)])
                        after = bal - amt
                        cleared = min(max(bal, Decimal("0")), amt)
                        msg = f"Recorded {amt:.2f} {CURRENCY} from {c_user}; cleared {cleared:.2f} of dues. "
                        msg += (f"Credit remaining: {-after:.2f} {CURRENCY}." if after < 0
                                else f"Still due: {after:.2f} {CURRENCY}." if after > 0 else "Fully settled.")
                        flash("admin", msg)
                        st.rerun()
                    except Exception as e:
                        st.error(f"Could not record payment: {e}")

        # ---- Member Settlement ----
        elif admin_task == "Member Settlement":
            st.subheader("💰 Member Settlement")
            active = [(u, balances[u]) for u in all_users if abs(balances.get(u, 0)) > 0.005]
            if not active:
                st.success("Everyone is settled 🎉")

            def _member_card(item):
                user, net = item
                with st.container(border=True):
                    st.subheader(f"👤 {user}")
                    if net > 0:
                        st.metric("Dues", f"{net:.2f} {CURRENCY}")
                        if st.button(f"Record full payment from {user}", key=f"adm_set_{user}"):
                            try:
                                paid = settle_members([user], date.today(), "Settlement Payment")
                                flash("admin", f"Recorded {paid:.2f} {CURRENCY} from {user}. Fully settled.")
                                st.rerun()
                            except Exception as e:
                                st.error(f"Could not settle: {e}")
                    else:
                        st.metric("Credit Held", f"{abs(net):.2f} {CURRENCY}")
                        if st.button(f"Refund credit to {user}", key=f"adm_ref_{user}"):
                            try:
                                refunded = refund_credit(user, date.today())
                                flash("admin", f"Refunded {refunded:.2f} {CURRENCY} credit to {user}.")
                                st.rerun()
                            except Exception as e:
                                st.error(f"Could not refund: {e}")
            render_in_grid(active, 2, _member_card)

        # ---- Group Payments ----
        elif admin_task == "Group Payments":
            st.subheader("🤝 Consolidated Group Liabilities")
            st.caption("Settling a group records a payment for each member with dues (guests included), "
                       "all in one step: either every payment is saved or none is.")
            ents = [e for e in entity_balances() if abs(e["balance"]) > 0.005]
            if not ents:
                st.success("Everyone is settled 🎉")

            def _group_card(e):
                with st.container(border=True):
                    st.markdown(f"**{e['name']}**")
                    st.metric("Balance", f"{e['balance']:.2f} {CURRENCY}")
                    payers = [m for m in e["members"] if balances.get(m, 0) > 0.005]
                    if payers and st.button("Settle members' dues", key=f"adm_grp_{e['name']}",
                                            width="stretch"):
                        try:
                            paid = settle_members(payers, date.today(), "Group Settlement")
                            flash("admin", f"{e['name']}: recorded {paid:.2f} {CURRENCY} for {', '.join(payers)}.")
                            st.rerun()
                        except Exception as ex:
                            st.error(f"Could not settle group: {ex}")
                    elif not payers:
                        st.caption("Only credit held, nothing to collect.")
            render_in_grid(ents, 3, _group_card)

        # ---- Adjustments ----
        elif admin_task == "Adjustments":
            st.subheader("⚖️ Balance Adjustment")
            st.caption("For corrections that aren't a real expense or payment, e.g. an overcharge or a waived amount. "
                       "Saved as an Adjustment row so it shows in the ledger.")
            if not all_users:
                st.info("Add members first.")
            else:
                with st.form("adjust_form", clear_on_submit=True):
                    a1, a2, a3 = st.columns(3)
                    a_user = a1.selectbox("Member", all_users)
                    a_amt = a2.number_input(f"Amount ({CURRENCY})", min_value=0.0, step=1.0)
                    a_date = a3.date_input("Date", value=date.today())
                    a_dir = st.radio("Adjustment", ["Reduce dues / add credit", "Add to dues"], horizontal=True)
                    a_note = st.text_input("Reason (required)")
                    if st.form_submit_button("Save adjustment", type="primary"):
                        if a_amt <= 0 or not a_note.strip():
                            st.error("Enter an amount above zero and a reason.")
                        else:
                            etype = "payment" if a_dir.startswith("Reduce") else "charge"
                            try:
                                add_entries([entry(a_date, a_user, etype, ADJUST_CATEGORY,
                                                   "Manual adjustment", a_amt, a_note)])
                                flash("admin", f"Adjustment of {money(a_amt):.2f} {CURRENCY} saved for {a_user}.")
                                st.rerun()
                            except Exception as e:
                                st.error(f"Could not save adjustment: {e}")

        # ---- Edit / Delete Entries ----
        elif admin_task == "Edit / Delete Entries":
            st.subheader("✏️ Edit or Delete an Entry")
            if df_expenses.empty:
                st.info("No records.")
            else:
                ef1, ef2 = st.columns(2)
                e_user = ef1.selectbox("Member", ["All"] + all_users, key="edit_user")
                e_df = df_view if e_user == "All" else df_view[df_view["user_name"] == e_user]
                e_df = e_df.sort_values(["entry_date", "id"], ascending=False)
                e_date = ef2.selectbox("Date", ["All"] + sorted(e_df["entry_date"].unique(), reverse=True),
                                       key="edit_date")
                if e_date != "All":
                    e_df = e_df[e_df["entry_date"] == e_date]
                st.dataframe(e_df[["id", "entry_date", "user_name", "entry_type", "category", "activity",
                                   "amount", "note", "status"]], hide_index=True, width="stretch")
                labels = {int(r.id): f"#{int(r.id)} · {r.entry_date} · {r.user_name} · {r.entry_type} · "
                                     f"{r.category} · {r.amount:.2f}" for r in e_df.itertuples()}
                if labels:
                    e_id = st.selectbox("Entry", list(labels), format_func=labels.get, key="edit_id")
                    row = df_expenses[df_expenses["id"] == e_id].iloc[0]
                    cats = CATEGORIES if row["category"] in CATEGORIES else CATEGORIES + [row["category"]]
                    users = all_users if row["user_name"] in all_users else all_users + [row["user_name"]]
                    with st.form(f"edit_form_{e_id}"):
                        f1, f2, f3 = st.columns(3)
                        n_date = f1.date_input("Date", value=row["entry_date"])
                        n_user = f2.selectbox("Member", users, index=users.index(row["user_name"]))
                        n_type = f3.selectbox("Type", ["charge", "payment"],
                                              index=0 if row["entry_type"] == "charge" else 1)
                        f4, f5, f6 = st.columns(3)
                        n_cat = f4.selectbox("Category", cats, index=cats.index(row["category"]))
                        n_act = f5.text_input("Activity", value="" if pd.isna(row["activity"]) else row["activity"])
                        n_amt = f6.number_input(f"Amount ({CURRENCY})", min_value=0.01, step=1.0,
                                                value=float(row["amount"]))
                        n_note = st.text_input("Note", value="" if pd.isna(row["note"]) else row["note"])
                        b1, b2, b3 = st.columns([1, 1, 2])
                        save = b1.form_submit_button("Save changes", type="primary")
                        confirm = b3.checkbox("Yes, delete this entry permanently")
                        remove = b2.form_submit_button("Delete entry")
                    if save:
                        try:
                            update_entry(e_id, entry(n_date, n_user, n_type, n_cat, n_act, n_amt, n_note))
                            flash("admin", f"Entry #{e_id} updated.")
                            st.rerun()
                        except Exception as e:
                            st.error(f"Could not update entry: {e}")
                    if remove:
                        if not confirm:
                            st.warning("Tick the confirmation box to delete.")
                        else:
                            try:
                                delete_entry(e_id)
                                flash("admin", f"Entry #{e_id} deleted.")
                                st.rerun()
                            except Exception as e:
                                st.error(f"Could not delete entry: {e}")

                # -- Delete every record on the selected date --
                if e_date != "All":
                    st.divider()
                    st.markdown(f"#### 🗑️ Delete all records on {e_date:%d %b %Y}")
                    scope_opts = ["All members"] + ([e_user] if e_user != "All" else [])
                    scope = st.radio("Delete for", scope_opts, horizontal=True, key=f"day_scope_{e_date}")
                    day = df_expenses[df_expenses["entry_date"] == e_date]
                    if scope != "All members":
                        day = day[day["user_name"] == scope]
                    ch = day.loc[day["entry_type"] == "charge", "amount"].sum()
                    pay = day.loc[day["entry_type"] == "payment", "amount"].sum()
                    st.caption(f"{len(day)} entries ({', '.join(sorted(day['user_name'].unique()))}): "
                               f"{ch:,.2f} {CURRENCY} charged, {pay:,.2f} {CURRENCY} received. "
                               "Balances change by these amounts. This cannot be undone, so download a backup first "
                               "(Bulk Operations) if unsure.")
                    with st.form(f"del_day_form_{e_date}_{scope}"):
                        typed = st.text_input("Type DELETE to confirm")
                        if st.form_submit_button(f"Delete all {len(day)} entries", type="primary"):
                            if typed.strip().upper() != "DELETE":
                                st.warning("Type DELETE in the box to confirm.")
                            else:
                                try:
                                    n = delete_entries_on(e_date, None if scope == "All members" else scope)
                                    st.session_state.pop("edit_date", None)
                                    flash("admin", f"Deleted {n} entries on {e_date:%d %b %Y}"
                                                   f"{'' if scope == 'All members' else ' for ' + scope}.")
                                    st.rerun()
                                except Exception as e:
                                    st.error(f"Could not delete entries: {e}")

        # ---- Categories ----
        elif admin_task == "Categories Management":
            st.subheader("📁 Categories & Activities Management")
            col_a, col_b = st.columns(2)
            for col, cat, icon, acts in ((col_a, "Sports", "⚽", sports_activities),
                                         (col_b, "Food", "🍲", food_activities)):
                with col, st.container(border=True):
                    st.markdown(f"### {icon} {cat} Activities")
                    with st.form(f"add_{cat.lower()}_act", clear_on_submit=True):
                        new_act = st.text_input(f"New {cat} Activity")
                        if st.form_submit_button("Add Activity") and new_act.strip():
                            try:
                                run_write("INSERT INTO category_activities (category, activity_name) "
                                          "VALUES (:c, :a) ON CONFLICT (category, activity_name) DO NOTHING;",
                                          {"c": cat, "a": new_act.strip()})
                                st.rerun()
                            except Exception as e:
                                st.error(f"Error adding activity: {e}")
                    st.write("---")
                    for idx, act in enumerate(acts):
                        r1, r2 = st.columns([3, 1])
                        r1.write(f"• {act}")
                        if r2.button("🗑️", key=f"del_{cat}_{idx}"):
                            try:
                                run_write("DELETE FROM category_activities WHERE LOWER(TRIM(category)) = LOWER(:c) "
                                          "AND LOWER(TRIM(activity_name)) = LOWER(TRIM(:a));", {"c": cat, "a": act})
                                st.rerun()
                            except Exception as e:
                                st.error(f"Error: {e}")

        # ---- Users ----
        elif admin_task == "User Management":
            used_names = set(df_expenses["user_name"])
            u1, u2 = st.columns([1, 2])
            with u1:
                nu = st.text_input("New Member Name")
                if st.button("Add Member") and nu.strip():
                    try:
                        run_write("INSERT INTO participants (name) VALUES (:n) ON CONFLICT DO NOTHING",
                                  {"n": nu.strip()})
                        st.rerun()
                    except Exception as e:
                        st.error(f"Could not add member: {e}")
            with u2:
                for p in saved_participants:
                    r1, r2 = st.columns([3, 1])
                    bal = balances.get(p, 0)
                    r1.write(f"👤 {p}  ·  {balance_label(bal).replace('**', '')}")
                    if r2.button("🗑️", key=f"adm_du_{p}", disabled=p in used_names,
                                 help="Members with entries can't be removed. Delete their entries first."):
                        try:
                            run_write("DELETE FROM participants WHERE name = :n", {"n": p})
                            st.rerun()
                        except Exception as e:
                            st.error(f"Could not remove member: {e}")

        # ---- Bulk ----
        elif admin_task == "Bulk Operations":
            st.caption("CSV columns: entry_date, user_name, category, amount (always positive). "
                       "Optional: activity, note, entry_type ('charge' or 'payment', default charge).")
            csv_file = st.file_uploader("Upload entries CSV", type="csv")
            if csv_file:
                up_df = pd.read_csv(csv_file)
                up_df.columns = [c.strip().lower() for c in up_df.columns]
                missing = {"entry_date", "user_name", "category", "amount"} - set(up_df.columns)
                if missing:
                    st.error(f"Missing columns: {', '.join(sorted(missing))}")
                else:
                    up_df["entry_date"] = pd.to_datetime(up_df["entry_date"], errors="coerce").dt.date
                    up_df["amount"] = pd.to_numeric(up_df["amount"], errors="coerce")
                    up_df["user_name"] = up_df["user_name"].astype(str).str.strip()
                    for opt in ("activity", "note"):
                        if opt not in up_df.columns:
                            up_df[opt] = None
                    if "entry_type" not in up_df.columns:
                        up_df["entry_type"] = "charge"
                    up_df["entry_type"] = up_df["entry_type"].astype(str).str.strip().str.lower()
                    problems = []
                    if up_df["entry_date"].isna().any():
                        problems.append("Some entry_date values could not be read as dates.")
                    if up_df["amount"].isna().any() or (up_df["amount"] <= 0).any():
                        problems.append("Every amount must be a number greater than zero.")
                    if (~up_df["entry_type"].isin(["charge", "payment"])).any():
                        problems.append("entry_type must be 'charge' or 'payment'.")
                    for msg in problems:
                        st.error(msg)
                    if not problems:
                        new_names = sorted(set(up_df["user_name"]) - set(saved_participants))
                        add_new = True
                        if new_names:
                            st.warning(f"Not members yet: {', '.join(new_names)}")
                            add_new = st.checkbox("Add them as members during the import", value=True)
                        st.dataframe(up_df.head(20), width="stretch")
                        st.caption(f"{len(up_df)} rows · charges {up_df.loc[up_df.entry_type == 'charge', 'amount'].sum():,.2f}"
                                   f" · payments {up_df.loc[up_df.entry_type == 'payment', 'amount'].sum():,.2f} {CURRENCY}")
                        if st.button("Confirm Bulk Upload", disabled=bool(new_names) and not add_new):
                            try:
                                add_entries([entry(r.entry_date, r.user_name, r.entry_type, r.category,
                                                   None if pd.isna(r.activity) else r.activity, r.amount,
                                                   None if pd.isna(r.note) else str(r.note))
                                             for r in up_df.itertuples()], new_names)
                                flash("admin", f"Imported {len(up_df)} rows.")
                                st.rerun()
                            except Exception as e:
                                st.error(f"Import failed, nothing was saved: {e}")
            if not df_expenses.empty:
                st.download_button("📥 Download Backup (CSV)", df_expenses.to_csv(index=False),
                                   "expense_backup.csv", width="stretch")

# --- TAB 5: HEALTH -----------------------------------------------------------
with tabs[4]:
    st.markdown(bar_html("System Health"), unsafe_allow_html=True)
    try:
        conn.query("SELECT 1", ttl=0)
        st.success("✅ Database: Connected")
    except Exception as e:
        st.error(f"❌ Disconnected: {e}")
