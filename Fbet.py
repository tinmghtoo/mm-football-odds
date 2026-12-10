import hashlib
import hmac
import json
import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import gspread
import requests
import streamlit as st
import streamlit.components.v1 as components
from google.oauth2.service_account import Credentials

st.set_page_config(
    page_title="MM Football Odds & Fixtures",
    page_icon="⚽",
    layout="wide",
    initial_sidebar_state="collapsed",
)

# ---------- Mobile & Print-friendly CSS ----------
st.markdown("""
<style>
    div[data-testid="stVerticalBlockBorderWrapper"] {
        border-radius: 14px;
        padding: 4px 8px;
        margin-bottom: 12px;
        box-shadow: 0 2px 6px rgba(0,0,0,0.08);
    }
    .team-name {
        font-size: clamp(16px, 4vw, 22px);
        font-weight: 700;
        line-height: 1.2;
        word-break: break-word;
    }
    .team-name-home { text-align: left; }
    .team-name-away { text-align: right; }
    .vs-text {
        font-size: clamp(13px, 3vw, 16px);
        color: #888;
        text-align: center;
        padding-top: 6px;
    }
    .odds-badge {
        display: inline-block;
        background: #f0f4ff;
        color: #1a3d8f;
        border-radius: 8px;
        padding: 4px 10px;
        margin: 2px 4px 2px 0;
        font-size: clamp(12px, 3vw, 15px);
        font-weight: 600;
    }
    .odds-badge-total { background: #fff4e6; color: #a35a00; }
    .odds-badge-pick { background: #e8f8ef; color: #166534; }
    .match-time { font-size: clamp(11px, 2.8vw, 14px); color: #888; }

    @media (max-width: 640px) {
        .block-container { padding: 0.8rem 0.6rem; }
        h1 { font-size: 1.3rem !important; }
        .stButton>button { width: 100%; }
    }

    @media print {
        [data-testid="stSidebar"],
        [data-testid="stHeader"],
        .stButton,
        .stDownloadButton,
        details {
            display: none !important;
        }
        .block-container {
            padding: 0 !important;
            max-width: 100% !important;
        }
    }
</style>
""", unsafe_allow_html=True)

MMT_TZ = ZoneInfo("Asia/Yangon")
SHEET_CHUNK_SIZE = 45000
DEFAULT_LEG_ODDS = 1.85


# ---------- Google Sheets Client ----------
@st.cache_resource
def get_worksheet():
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    creds_info = dict(st.secrets["gcp_service_account"])
    creds = Credentials.from_service_account_info(creds_info, scopes=scopes)
    gc = gspread.authorize(creds)
    sh = gc.open_by_key(st.secrets["SHEET_ID"].strip())
    try:
        ws = sh.worksheet("store")
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(title="store", rows=100, cols=10)
    return ws


LEAGUES = {
    "ALL": "အားလုံး",
    "PL": "Premier League",
    "PD": "La Liga",
    "BL1": "Bundesliga",
    "SA": "Serie A",
    "CL": "Champions League",
    "OTHER": "အခြားပြိုင်ပွဲ",
}

DEMO_MATCHES = [
    {
        "id": "demo-1",
        "competition": {"code": "PL", "name": "Premier League"},
        "utcDate": (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat(),
        "status": "TIMED",
        "homeTeam": {"name": "Arsenal FC", "shortName": "Arsenal"},
        "awayTeam": {"name": "Liverpool FC", "shortName": "Liverpool"},
        "score": {"fullTime": {"home": None, "away": None}},
    },
    {
        "id": "demo-2",
        "competition": {"code": "PL", "name": "Premier League"},
        "utcDate": (datetime.now(timezone.utc) + timedelta(hours=5)).isoformat(),
        "status": "TIMED",
        "homeTeam": {"name": "Manchester City FC", "shortName": "Man City"},
        "awayTeam": {"name": "Chelsea FC", "shortName": "Chelsea"},
        "score": {"fullTime": {"home": None, "away": None}},
    },
    {
        "id": "demo-3",
        "competition": {"code": "PD", "name": "La Liga"},
        "utcDate": (datetime.now(timezone.utc) + timedelta(hours=26)).isoformat(),
        "status": "TIMED",
        "homeTeam": {"name": "Real Madrid CF", "shortName": "Real Madrid"},
        "awayTeam": {"name": "FC Barcelona", "shortName": "Barcelona"},
        "score": {"fullTime": {"home": None, "away": None}},
    },
]

DEFAULT_STORE = {
    "pin": "1234",
    "odds": {
        "demo-1": {
            "favorite": "HOME",
            "body": "=30",
            "total": "3-20",
            "note": "အိမ်ကွင်း အားသာချက်ရှိ",
        }
    },
    "custom_matches": [],
    "slips": [],
    "users": [],
}


# ---------- Auth & Password Helpers ----------
def hash_password(password: str, salt: str | None = None) -> tuple[str, str]:
    if salt is None:
        salt = os.urandom(16).hex()
    digest = hashlib.sha256(f"{salt}:{password}".encode("utf-8")).hexdigest()
    return salt, digest


def verify_password(password: str, salt: str, expected_hash: str) -> bool:
    if not isinstance(password, str) or not isinstance(salt, str) or not isinstance(expected_hash, str):
        return False
    if not salt or not expected_hash:
        return False
    _, digest = hash_password(password, salt)
    return hmac.compare_digest(digest, expected_hash)


def register_user(store: dict, username: str, password: str, full_name: str = "", phone: str = "") -> tuple[bool, str]:
    clean_user = (username or "").strip().lower()
    if len(clean_user) < 3:
        return False, "Username အနည်းဆုံး ၃ လုံး ရှိရပါမည်။"
    if len(password or "") < 4:
        return False, "Password အနည်းဆုံး ၄ လုံး ရှိရပါမည်။"

    users = store.setdefault("users", [])
    if any((u.get("username") or "").lower() == clean_user for u in users if isinstance(u, dict)):
        return False, "ဤ Username ဖြင့် Register လုပ်ထားပြီးသား ဖြစ်ပါသည်။"

    salt, pw_hash = hash_password(password)
    new_user = {
        "id": f"usr-{int(datetime.now().timestamp() * 1000)}",
        "username": clean_user,
        "full_name": (full_name or "").strip() or clean_user,
        "phone": (phone or "").strip(),
        "status": "active",
        "salt": salt,
        "password_hash": pw_hash,
        "created_at": datetime.now(MMT_TZ).isoformat(),
    }
    users.append(new_user)
    save_store(store)
    return True, "Register အောင်မြင်ပါသည်။ ယခု Login ဝင်နိုင်ပါပြီ။"


def authenticate_user(store: dict, username: str, password: str) -> tuple[dict | None, str]:
    clean_user = (username or "").strip().lower()
    for u in store.get("users", []) or []:
        if not isinstance(u, dict):
            continue
        if (u.get("username") or "").lower() == clean_user:
            if u.get("status", "active") != "active":
                return None, "ဤ Account ကို Admin မှ ယာယီပိတ်ထားပါသည်။"
            salt_val = u.get("salt") or ""
            hash_val = u.get("password_hash") or ""
            if verify_password(password, salt_val, hash_val):
                return u, "Login အောင်မြင်ပါသည်။"
            return None, "Password မှားယွင်းနေပါသည်။"
    return None, "User မရှိသေးပါ။ Register အရင်သွင်းပါ။"


# ---------- Google Sheets Store Helpers ----------
def load_store() -> dict:
    try:
        ws = get_worksheet()
        rows = ws.get_all_values()
        if len(rows) >= 2:
            chunks = []
            for r in rows[1:]:
                if len(r) >= 3 and r[0] == "1":
                    chunks.append((int(r[1] or 0), r[2]))
            if chunks:
                chunks.sort(key=lambda x: x[0])
                raw_json = "".join(c[1] for c in chunks)
                data = json.loads(raw_json)
                return {
                    "pin": data.get("pin", "1234"),
                    "odds": data.get("odds", {}),
                    "custom_matches": data.get("custom_matches", []),
                    "slips": data.get("slips", []),
                    "users": data.get("users", []),
                }
    except Exception as e:
        st.error(f"Google Sheet ဖတ်မရပါ: {e}")

    default_copy = json.loads(json.dumps(DEFAULT_STORE))
    save_store(default_copy)
    return default_copy


def save_store(store: dict) -> None:
    try:
        ws = get_worksheet()
        raw_json = json.dumps(store, ensure_ascii=False)
        parts = [raw_json[i:i + SHEET_CHUNK_SIZE] for i in range(0, len(raw_json), SHEET_CHUNK_SIZE)] or ["{}"]
        rows = [["id", "chunk", "data"]]
        for idx, part in enumerate(parts):
            rows.append(["1", str(idx), part])
        ws.clear()
        ws.update(range_name="A1", values=rows)
    except Exception as e:
        st.error(f"Google Sheet သိမ်းမရပါ: {e}")


@st.cache_data(ttl=120, show_spinner=False)
def fetch_api_matches(api_key: str) -> tuple[list[dict], str | None]:
    date_from = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
    date_to = (datetime.now(timezone.utc) + timedelta(days=7)).strftime("%Y-%m-%d")
    url = f"https://api.football-data.org/v4/matches?dateFrom={date_from}&dateTo={date_to}"
    headers = {"X-Auth-Token": api_key.strip()}
    try:
        resp = requests.get(url, headers=headers, timeout=15)
        if resp.status_code in (401, 403):
            return [], "API Key မှားယွင်းနေပါသည် သို့မဟုတ် ခွင့်ပြုချက်မရှိပါ (403)။"
        if resp.status_code == 429:
            return [], "1 မိနစ်လျှင် 10 ကြိမ် Limit ပြည့်သွားပါသည် (429)။ ခဏစောင့်ပြီး ပြန်ခေါ်ပါ။"
        resp.raise_for_status()
        payload = resp.json()
        return payload.get("matches", []), None
    except Exception as exc:
        return [], f"API ချိတ်ဆက်မှု အဆင်မပြေပါ: {exc}"


def to_mmt(utc_str: str) -> tuple[str, str, str]:
    dt = datetime.fromisoformat(utc_str.replace("Z", "+00:00")).astimezone(MMT_TZ)
    return dt.strftime("%Y-%m-%d"), dt.strftime("%a, %b %d"), dt.strftime("%I:%M %p")


def format_pick_label(slip: dict) -> str:
    pick_type = slip.get("pick_type", "BODY")
    pick_side = slip.get("pick_side", "")
    line_val = slip.get("line_value") or "-"
    rate_val = float(slip.get("rate", DEFAULT_LEG_ODDS) or DEFAULT_LEG_ODDS)
    if pick_type == "OVER_UNDER":
        ou_mm = "ဂိုးပေါ် (Over)" if pick_side == "OVER" else "ဂိုးအောက် (Under)"
        return f"Over/Under • {ou_mm} [{line_val}] @ {rate_val:.2f}"
    side_mm = slip.get("home", "Home") if pick_side == "HOME" else slip.get("away", "Away")
    return f"မောင်း (Body) • {side_mm} [{line_val}] @ {rate_val:.2f}"


def calculate_accumulator(slips: list[dict]) -> dict:
    """မောင်း (Accumulator) စုစုပေါင်းကြေးနှင့် ခန့်မှန်းရနိုင်ငွေကို သီးသန့်တွက်ချက်သည်။"""
    leg_count = len(slips)
    total_stake = sum(float(s.get("stake", 0) or 0) for s in slips)
    combined_odds = 1.0
    for s in slips:
        leg_rate = float(s.get("rate", DEFAULT_LEG_ODDS) or DEFAULT_LEG_ODDS)
        if leg_rate > 0:
            combined_odds *= leg_rate
    if leg_count == 0:
        combined_odds = 0.0
    est_payout = total_stake * combined_odds
    est_profit = max(0.0, est_payout - total_stake)
    return {
        "leg_count": leg_count,
        "total_stake": total_stake,
        "combined_odds": combined_odds,
        "est_payout": est_payout,
        "est_profit": est_profit,
    }


def format_share_text(match: dict, odds: dict | None) -> str:
    _, date_lbl, time_lbl = to_mmt(match["utcDate"])
    home = match["homeTeam"].get("shortName") or match["homeTeam"]["name"]
    away = match["awayTeam"].get("shortName") or match["awayTeam"]["name"]
    lines = [f"⚽ {home} vs {away}", f"🕒 {date_lbl} ({time_lbl} MMT)"]
    if odds:
        fav = home if odds.get("favorite") == "HOME" else (away if odds.get("favorite") == "AWAY" else "ကြေးတူ")
        lines.append(f"🔥 အပေါ်ကြေး: {fav}")
        lines.append(f"📊 မောင်း (Body): {odds.get('body') or '-'} | Over/Under: {odds.get('total') or '-'}")
        if odds.get("note"):
            lines.append(f"💡 {odds['note']}")
    else:
        lines.append("📊 လောင်းကြေး မထွက်သေးပါ")
    return "\n".join(lines)


def render_odds_badges(odds: dict | None):
    if not odds:
        st.caption("လောင်းကြေး မထည့်ရသေးပါ")
        return
    body = odds.get("body") or "-"
    total = odds.get("total") or "-"
    st.markdown(
        f'<span class="odds-badge">မောင်း (Body): {body}</span>'
        f'<span class="odds-badge odds-badge-total">Over / Under: {total}</span>',
        unsafe_allow_html=True,
    )
    if odds.get("note"):
        st.caption(f"💡 {odds['note']}")


def build_printable_slip_html(user: dict, slips: list[dict]) -> str:
    now_str = datetime.now(MMT_TZ).strftime("%Y-%m-%d %I:%M %p MMT")
    acc = calculate_accumulator(slips)
    rows_html = ""
    for idx, s in enumerate(slips, start=1):
        _, date_lbl, time_lbl = to_mmt(s["utcDate"])
        pick_txt = format_pick_label(s)
        stake_val = float(s.get("stake", 0) or 0)
        rows_html += f"""
        <tr>
            <td>{idx}</td>
            <td><strong>{s['home']} vs {s['away']}</strong><br><small>{s.get('competition', '')} • {date_lbl} {time_lbl}</small></td>
            <td>{pick_txt}</td>
            <td style="text-align:right;">{stake_val:,.0f}</td>
        </tr>
        """

    return f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="utf-8">
        <style>
            html, body {{
                background-color: #ffffff !important;
                color: #111111 !important;
                font-family: Arial, sans-serif;
                margin: 0;
                padding: 12px;
            }}
            .slip-box {{
                background-color: #ffffff !important;
                color: #111111 !important;
                border: 2px dashed #222222;
                border-radius: 10px;
                padding: 16px;
                max-width: 760px;
                margin: auto;
            }}
            h3 {{ margin: 0 0 6px 0; color: #111111 !important; }}
            .meta {{ font-size: 13px; color: #333333 !important; margin-bottom: 12px; }}
            table {{ width: 100%; border-collapse: collapse; margin-bottom: 12px; }}
            th, td {{
                border-bottom: 1px solid #cccccc;
                padding: 8px 6px;
                font-size: 13px;
                text-align: left;
                color: #111111 !important;
            }}
            .summary-box {{
                background-color: #f8fafc !important;
                border: 1px solid #cbd5e1;
                border-radius: 8px;
                padding: 10px 12px;
                font-size: 14px;
                color: #111111 !important;
            }}
            .print-btn {{
                background-color: #1a3d8f;
                color: #ffffff !important;
                border: none;
                padding: 10px 18px;
                border-radius: 8px;
                cursor: pointer;
                font-size: 14px;
                font-weight: 600;
            }}
            @media print {{ .no-print {{ display: none !important; }} }}
        </style>
    </head>
    <body>
        <div class="slip-box">
            <h3>🎫 MM Football Bet Slip (Accumulator)</h3>
            <div class="meta">
                User: <strong>{user.get('full_name') or user.get('username')}</strong> (@{user.get('username')})<br>
                ထုတ်ယူချိန်: {now_str} | ပွဲအရေအတွက်: {acc['leg_count']} ပွဲ
            </div>
            <table>
                <thead>
                    <tr>
                        <th>#</th>
                        <th>ပွဲစဉ်</th>
                        <th>ရွေးချယ်မှု</th>
                        <th style="text-align:right;">ထည့်ငွေ</th>
                    </tr>
                </thead>
                <tbody>
                    {rows_html}
                </tbody>
            </table>
            <div class="summary-box">
                <div>စုစုပေါင်း ထည့်ငွေ (Total Stake): <strong>{acc['total_stake']:,.0f}</strong></div>
                <div>မောင်းကြေးပေါင်း (Combined Odds): <strong>{acc['combined_odds']:.2f}</strong></div>
                <div>ခန့်မှန်းရနိုင်ငွေ (Est. Payout): <strong>{acc['est_payout']:,.0f}</strong></div>
            </div>
            <div class="no-print" style="margin-top: 14px;">
                <button class="print-btn" onclick="window.print()">🖨️ Bet Slip Print ထုတ်မည်</button>
            </div>
        </div>
    </body>
    </html>
    """


# ---------- Session Init ----------
if "store" not in st.session_state:
    st.session_state.store = load_store()
if "is_admin" not in st.session_state:
    st.session_state.is_admin = False
if "current_user" not in st.session_state:
    st.session_state.current_user = None
if "api_key" not in st.session_state:
    try:
        st.session_state.api_key = st.secrets.get("FOOTBALL_DATA_API_KEY", "")
    except Exception:
        st.session_state.api_key = ""

store = st.session_state.store

if st.session_state.current_user:
    matched_u = next(
        (u for u in store.get("users", []) if isinstance(u, dict) and u.get("id") == st.session_state.current_user.get("id")),
        None,
    )
    if not matched_u or matched_u.get("status", "active") != "active":
        st.session_state.current_user = None
    else:
        st.session_state.current_user = matched_u

current_user = st.session_state.current_user

st.title("⚽ MM Football Odds & Fixtures")
st.caption("မြန်မာစံတော်ချိန် (MMT) ပွဲစဉ်၊ မောင်း (Body) / Over-Under နှင့် Accumulator Bet Slip")

# ---------- Sidebar: User Auth & Admin ----------
with st.sidebar:
    st.header("👤 User Account")
    if current_user:
        st.success(f"ဝင်ရောက်ထားသူ: **{current_user.get('full_name') or current_user['username']}** (@{current_user['username']})")
        if st.button("User Logout ထွက်မည်", use_container_width=True):
            st.session_state.current_user = None
            st.rerun()
    else:
        auth_tab1, auth_tab2 = st.tabs(["Login", "Register"])
        with auth_tab1:
            with st.form("user_login_form"):
                l_user = st.text_input("Username")
                l_pass = st.text_input("Password", type="password")
                if st.form_submit_button("Login ဝင်မည်", use_container_width=True):
                    user_obj, msg = authenticate_user(store, l_user, l_pass)
                    if user_obj:
                        st.session_state.current_user = user_obj
                        st.success(msg)
                        st.rerun()
                    else:
                        st.error(msg)

        with auth_tab2:
            with st.form("user_register_form", clear_on_submit=True):
                r_name = st.text_input("အမည် (Full Name)")
                r_user = st.text_input("Username (အနည်းဆုံး ၃ လုံး)")
                r_phone = st.text_input("ဖုန်းနံပါတ် (Optional)")
                r_pass = st.text_input("Password (အနည်းဆုံး ၄ လုံး)", type="password")
                if st.form_submit_button("Register လုပ်မည်", use_container_width=True):
                    ok, msg = register_user(store, r_user, r_pass, r_name, r_phone)
                    if ok:
                        st.success(msg)
                    else:
                        st.error(msg)

    st.divider()
    st.header("Admin & API")
    if not st.session_state.is_admin:
        pin_input = st.text_input("Admin PIN", type="password", placeholder="Default: 1234")
        if st.button("Admin ဝင်မည်", use_container_width=True):
            if pin_input == store["pin"]:
                st.session_state.is_admin = True
                st.rerun()
            else:
                st.error("PIN မှားယွင်းနေပါသည်။")
    else:
        st.success("⚡ Admin Mode ဖွင့်ထားပါသည်")
        if st.button("Admin ထွက်မည်", use_container_width=True):
            st.session_state.is_admin = False
            st.rerun()

        st.divider()
        if st.button("🔄 Google Sheet မှ Data ပြန်ဖတ်မည်", use_container_width=True):
            st.session_state.store = load_store()
            st.rerun()

        key_val = st.text_input("football-data.org API Token", value=st.session_state.api_key, type="password")
        if st.button("API Key သိမ်းမည်", use_container_width=True):
            st.session_state.api_key = key_val.strip()
            fetch_api_matches.clear()
            st.rerun()

        new_pin = st.text_input("Admin PIN အသစ်", placeholder="4 လုံးအထက်")
        if st.button("PIN ပြောင်းမည်", use_container_width=True) and len(new_pin.strip()) >= 4:
            store["pin"] = new_pin.strip()
            save_store(store)
            st.toast("PIN ပြောင်းပြီးပါပြီ")

        st.divider()
        st.subheader("+ ပွဲသစ်ထည့်")
        with st.form("add_custom_match_form", clear_on_submit=True):
            c_league = st.selectbox("ပြိုင်ပွဲ", ["PL", "PD", "BL1", "SA", "CL", "OTHER"])
            c_home = st.text_input("အိမ်ရှင်အသင်း")
            c_away = st.text_input("ဧည့်သည်အသင်း")
            c_date = st.date_input("ရက်စွဲ (MMT)", value=datetime.now(MMT_TZ).date())
            c_time = st.time_input("အချိန် (MMT)", value=datetime.now(MMT_TZ).time().replace(microsecond=0))
            if st.form_submit_button("ပွဲထည့်မည်", use_container_width=True):
                if c_home.strip() and c_away.strip():
                    mmt_dt = datetime.combine(c_date, c_time, tzinfo=MMT_TZ)
                    utc_iso = mmt_dt.astimezone(timezone.utc).isoformat()
                    store["custom_matches"].insert(0, {
                        "id": f"custom-{int(datetime.now().timestamp() * 1000)}",
                        "competition": {"code": c_league, "name": LEAGUES.get(c_league, c_league)},
                        "utcDate": utc_iso,
                        "status": "TIMED",
                        "homeTeam": {"name": c_home.strip(), "shortName": c_home.strip()},
                        "awayTeam": {"name": c_away.strip(), "shortName": c_away.strip()},
                        "score": {"fullTime": {"home": None, "away": None}},
                    })
                    save_store(store)
                    st.rerun()

# ---------- Tabs ----------
if st.session_state.is_admin:
    tab1, tab2, tab3 = st.tabs(["📅 ပွဲစဉ်များ", "📋 အားလုံး၏ စလစ်များ", "👥 User Data စီမံရန်"])
else:
    tab1, tab2 = st.tabs(["📅 ပွဲစဉ်များ", "🎫 ကျွန်ုပ်၏ Bet Slip & Print"])
    tab3 = None

# ---------- Tab 1: Matches & Betting ----------
with tab1:
    col_f1, col_f2, col_f3 = st.columns([2, 1.5, 1])
    with col_f1:
        selected_league = st.selectbox("လိဂ်ရွေးချယ်ရန်", list(LEAGUES.keys()), format_func=lambda k: LEAGUES[k])
    with col_f2:
        date_filter = st.selectbox(
            "ရက်စွဲ",
            ["ALL", "TODAY", "TOMORROW"],
            format_func=lambda x: {"ALL": "ရက်စွဲအားလုံး", "TODAY": "ယနေ့ပွဲများ", "TOMORROW": "မနက်ဖြန်ပွဲများ"}[x],
        )
    with col_f3:
        st.write("")
        if st.button("🔄 ပြန်ခေါ်မည်", use_container_width=True):
            fetch_api_matches.clear()
            st.session_state.store = load_store()
            st.rerun()

    if st.session_state.api_key:
        api_matches, api_err = fetch_api_matches(st.session_state.api_key)
        if api_err:
            st.warning(f"{api_err} — Demo ပွဲစဉ်များကို ပြသထားပါသည်။")
            matches_source = DEMO_MATCHES
        else:
            matches_source = api_matches
    else:
        st.info("API Key မထည့်ရသေးသဖြင့် Demo ပွဲစဉ်များကို ပြသထားပါသည်။ Sidebar > Admin မှ API Token ထည့်နိုင်ပါသည်။")
        matches_source = DEMO_MATCHES

    all_matches = store["custom_matches"] + matches_source
    now_mmt = datetime.now(MMT_TZ)
    today_key = now_mmt.strftime("%Y-%m-%d")
    tomorrow_key = (now_mmt + timedelta(days=1)).strftime("%Y-%m-%d")

    filtered = []
    for m in all_matches:
        code = m.get("competition", {}).get("code", "OTHER")
        if selected_league != "ALL" and code != selected_league:
            continue
        m_date_key, _, _ = to_mmt(m["utcDate"])
        if date_filter == "TODAY" and m_date_key != today_key:
            continue
        if date_filter == "TOMORROW" and m_date_key != tomorrow_key:
            continue
        filtered.append(m)

    filtered.sort(key=lambda x: x["utcDate"])

    if not filtered:
        st.warning("ရွေးချယ်ထားသော လိဂ်/ရက်စွဲအတွက် ပွဲစဉ်များ မရှိပါ။")
    else:
        for m in filtered:
            mid = str(m["id"])
            odds = store["odds"].get(mid)
            _, date_lbl, time_lbl = to_mmt(m["utcDate"])
            home = m["homeTeam"].get("shortName") or m["homeTeam"]["name"]
            away = m["awayTeam"].get("shortName") or m["awayTeam"]["name"]
            comp_name = m.get("competition", {}).get("name", "Football")

            with st.container(border=True):
                c_top1, c_top2 = st.columns([3, 2])
                c_top1.markdown(f"**{comp_name}**")
                c_top2.markdown(
                    f'<div class="match-time" style="text-align:right;">{date_lbl} • {time_lbl} MMT</div>',
                    unsafe_allow_html=True,
                )

                c_h, c_vs, c_a = st.columns([5, 1, 5])
                fav_home = " ⭐" if odds and odds.get("favorite") == "HOME" else ""
                fav_away = " ⭐" if odds and odds.get("favorite") == "AWAY" else ""
                c_h.markdown(f'<div class="team-name team-name-home">{home}{fav_home}</div>', unsafe_allow_html=True)
                status = m.get("status", "TIMED")
                if status in ("IN_PLAY", "PAUSED", "FINISHED"):
                    hs = m.get("score", {}).get("fullTime", {}).get("home", "-")
                    as_ = m.get("score", {}).get("fullTime", {}).get("away", "-")
                    c_vs.markdown(f'<div class="vs-text"><b>{hs} : {as_}</b></div>', unsafe_allow_html=True)
                else:
                    c_vs.markdown('<div class="vs-text">VS</div>', unsafe_allow_html=True)
                c_a.markdown(f'<div class="team-name team-name-away">{away}{fav_away}</div>', unsafe_allow_html=True)

                render_odds_badges(odds)

                # User Bet Selection (Body or Over/Under)
                if not st.session_state.is_admin:
                    if not current_user:
                        st.caption("🔐 Slip ထည့်ရန် Sidebar မှ User Login / Register အရင်ဝင်ပါ။")
                    else:
                        with st.expander("🎯 မောင်း (Body) / Over-Under ရွေးပြီး Slip ထည့်ရန်"):
                            market_mode = st.radio(
                                "ဈေးကွက်အမျိုးအစား",
                                ["BODY", "OVER_UNDER"],
                                key=f"mode_{mid}",
                                format_func=lambda x: "မောင်း (Body)" if x == "BODY" else "ဂိုးပေါ် / ဂိုးအောက် (Over / Under)",
                                horizontal=True,
                            )
                            with st.form(f"bet_form_{mid}_{market_mode}"):
                                if market_mode == "BODY":
                                    ou_choice = st.selectbox(
                                        "အသင်းရွေးချယ်ပါ",
                                        ["HOME", "AWAY"],
                                        format_func=lambda x: f"🏠 {home} (Home)" if x == "HOME" else f"✈️ {away} (Away)",
                                    )
                                    default_line = (odds or {}).get("body") or "=30"
                                    line_input = st.text_input("ဘော်ဒီကြေး (Body Line)", value=default_line)
                                else:
                                    ou_choice = st.selectbox(
                                        "Over / Under ရွေးချယ်ပါ",
                                        ["OVER", "UNDER"],
                                        format_func=lambda x: "⬆️ ဂိုးပေါ် (OVER)" if x == "OVER" else "⬇️ ဂိုးအောက် (UNDER)",
                                    )
                                    default_line = (odds or {}).get("total") or "2.5"
                                    line_input = st.text_input("ဂိုးပေါင်းကြေး (Over/Under Line)", value=default_line)

                                c_rate, c_stake = st.columns(2)
                                rate_val = c_rate.number_input("ကြေးနှုန်း (Odds)", min_value=1.01, max_value=50.0, step=0.05, value=DEFAULT_LEG_ODDS)
                                stake_amt = c_stake.number_input("ထည့်ငွေ (Stake)", min_value=100, step=100, value=1000)

                                if st.form_submit_button("➕ စလစ်ထဲ ထည့်မည်", use_container_width=True):
                                    store["slips"].append({
                                        "slip_id": f"slip-{int(datetime.now().timestamp() * 1000)}",
                                        "user_id": current_user["id"],
                                        "username": current_user["username"],
                                        "user_name": current_user.get("full_name") or current_user["username"],
                                        "match_id": mid,
                                        "home": home,
                                        "away": away,
                                        "utcDate": m["utcDate"],
                                        "competition": comp_name,
                                        "pick_type": market_mode,
                                        "pick_side": ou_choice,
                                        "line_value": line_input.strip() or "-",
                                        "rate": float(rate_val),
                                        "stake": float(stake_amt),
                                        "odds": odds,
                                        "picked_at": datetime.now(MMT_TZ).isoformat(),
                                    })
                                    save_store(store)
                                    st.success("Bet Slip ထဲသို့ ထည့်ပြီးပါပြီ။")
                                    st.rerun()

                with st.expander("📋 ကြေးကူးယူရန် (Viber / Telegram)"):
                    st.code(format_share_text(m, odds), language="text")

                # Admin: Edit odds
                if st.session_state.is_admin:
                    with st.expander("✏️ ကြေးပြင်မည်"):
                        with st.form(f"edit_odds_{mid}"):
                            fav_val = st.selectbox(
                                "အပေါ်ကြေး",
                                ["HOME", "AWAY", "EVEN"],
                                index=["HOME", "AWAY", "EVEN"].index(odds.get("favorite", "HOME")) if odds else 0,
                            )
                            b_col, t_col = st.columns(2)
                            body_val = b_col.text_input("မောင်း (Body) ကြေး", value=odds.get("body", "") if odds else "")
                            total_val = t_col.text_input("Over / Under ကြေး", value=odds.get("total", "") if odds else "")
                            note_val = st.text_input("သုံးသပ်ချက်", value=odds.get("note", "") if odds else "")
                            if st.form_submit_button("သိမ်းဆည်းမည်"):
                                store["odds"][mid] = {
                                    "favorite": fav_val,
                                    "body": body_val.strip(),
                                    "total": total_val.strip(),
                                    "note": note_val.strip(),
                                }
                                save_store(store)
                                st.rerun()

                    if mid.startswith("custom-") and st.button("🗑️ ပွဲဖျက်မည်", key=f"del_{mid}"):
                        store["custom_matches"] = [x for x in store["custom_matches"] if str(x["id"]) != mid]
                        store["odds"].pop(mid, None)
                        store["slips"] = [s for s in store["slips"] if s["match_id"] != mid]
                        save_store(store)
                        st.rerun()

# ---------- Tab 2: Slips & Print ----------
if not st.session_state.is_admin:
    with tab2:
        st.subheader("🎫 ကျွန်ုပ်၏ Bet Slip & Print")
        if not current_user:
            st.info("ကိုယ်ပိုင် Bet Slip ကြည့်ရန်နှင့် Print ထုတ်ရန် Sidebar မှ User Login / Register ဝင်ပါ။")
        else:
            my_slips = [
                s for s in store.get("slips", [])
                if s.get("user_id") == current_user["id"] or s.get("username") == current_user["username"]
            ]
            my_slips.sort(key=lambda x: x["picked_at"], reverse=True)

            if not my_slips:
                st.info("သင့်တွင် ရွေးချယ်ထားသော Bet Slip မရှိသေးပါ။")
            else:
                acc = calculate_accumulator(my_slips)
                m1, m2, m3, m4 = st.columns(4)
                m1.metric("ပွဲအရေအတွက် (Legs)", f"{acc['leg_count']} ပွဲ")
                m2.metric("စုစုပေါင်း ထည့်ငွေ", f"{acc['total_stake']:,.0f}")
                m3.metric("မောင်းကြေးပေါင်း (Odds)", f"{acc['combined_odds']:.2f}")
                m4.metric("ခန့်မှန်းရနိုင်ငွေ", f"{acc['est_payout']:,.0f}")

                slip_html = build_printable_slip_html(current_user, my_slips)
                components.html(slip_html, height=380, scrolling=True)

                plain_lines = [
                    f"MM Football Bet Slip (Accumulator) - {current_user.get('full_name') or current_user['username']}",
                    "=" * 48,
                ]
                for i, s in enumerate(my_slips, 1):
                    plain_lines.append(
                        f"{i}. {s['home']} vs {s['away']} | {format_pick_label(s)} | Stake: {float(s.get('stake', 0)):,.0f}"
                    )
                plain_lines.append("=" * 48)
                plain_lines.append(f"Total Stake: {acc['total_stake']:,.0f}")
                plain_lines.append(f"Combined Odds: {acc['combined_odds']:.2f}")
                plain_lines.append(f"Estimated Payout: {acc['est_payout']:,.0f}")

                st.download_button(
                    "📥 Slip ကို Text File (.txt) ဖြင့် Download ဆွဲမည်",
                    data="\n".join(plain_lines),
                    file_name=f"betslip_{current_user['username']}.txt",
                    mime="text/plain",
                    use_container_width=True,
                )

                st.divider()
                for s in my_slips:
                    _, date_lbl, time_lbl = to_mmt(s["utcDate"])
                    with st.container(border=True):
                        st.markdown(f"**{s['home']} vs {s['away']}**")
                        st.caption(f"{s['competition']} • {date_lbl} {time_lbl} MMT")
                        st.markdown(
                            f'<span class="odds-badge odds-badge-pick">{format_pick_label(s)}</span>'
                            f'<span class="odds-badge">ထည့်ငွေ: {float(s.get("stake", 0)):,.0f}</span>',
                            unsafe_allow_html=True,
                        )
                        if st.button("🗑️ Slip ဖျက်မည်", key=f"u_del_{s.get('slip_id', '')}_{s['picked_at']}"):
                            store["slips"] = [
                                x for x in store["slips"]
                                if not (x.get("slip_id") == s.get("slip_id") and x["picked_at"] == s["picked_at"])
                            ]
                            save_store(store)
                            st.rerun()
else:
    with tab2:
        st.subheader("📋 အသုံးပြုသူများ ရွေးချယ်ထားသော စလစ်များ")
        slips = store.get("slips", [])
        if not slips:
            st.info("စလစ် မရှိသေးပါ။")
        else:
            user_filter = st.selectbox(
                "User အလိုက် စစ်ထုတ်ရန်",
                ["ALL"] + sorted({s.get("username") or "unknown" for s in slips}),
            )
            shown_slips = [
                s for s in slips
                if user_filter == "ALL" or (s.get("username") or "unknown") == user_filter
            ]
            if user_filter != "ALL":
                u_acc = calculate_accumulator(shown_slips)
                st.info(
                    f"@{user_filter} — Legs: {u_acc['leg_count']} | "
                    f"Total Stake: {u_acc['total_stake']:,.0f} | "
                    f"Combined Odds: {u_acc['combined_odds']:.2f} | "
                    f"Est. Payout: {u_acc['est_payout']:,.0f}"
                )
            for s in sorted(shown_slips, key=lambda x: x["picked_at"], reverse=True):
                _, date_lbl, time_lbl = to_mmt(s["utcDate"])
                with st.container(border=True):
                    st.markdown(f"**{s['home']} vs {s['away']}** — `User: @{s.get('username') or 'guest'}`")
                    st.caption(f"{s['competition']} • {date_lbl} {time_lbl} MMT")
                    st.markdown(
                        f'<span class="odds-badge odds-badge-pick">{format_pick_label(s)}</span>'
                        f'<span class="odds-badge">ထည့်ငွေ: {float(s.get("stake", 0)):,.0f}</span>',
                        unsafe_allow_html=True,
                    )
                    picked = datetime.fromisoformat(s["picked_at"]).astimezone(MMT_TZ).strftime("%Y-%m-%d %I:%M %p")
                    st.caption(f"ရွေးချယ်ချိန်: {picked}")
                    if st.button("🗑️ ဖျက်မည်", key=f"del_slip_{s.get('slip_id', s['match_id'])}_{s['picked_at']}"):
                        store["slips"] = [
                            x for x in store["slips"]
                            if not (x["match_id"] == s["match_id"] and x["picked_at"] == s["picked_at"])
                        ]
                        save_store(store)
                        st.rerun()

            if st.button("🗑️ စလစ်အားလုံး ရှင်းမည်", use_container_width=True):
                store["slips"] = []
                save_store(store)
                st.rerun()

# ---------- Tab 3: Admin User Data Management ----------
if st.session_state.is_admin and tab3 is not None:
    with tab3:
        st.subheader("👥 User Data စီမံခန့်ခွဲခြင်း")
        users = store.get("users", [])

        with st.expander("➕ Admin မှ User အသစ် တိုက်ရိုက်ထည့်ရန်"):
            with st.form("admin_add_user_form", clear_on_submit=True):
                au_name = st.text_input("အမည်")
                au_user = st.text_input("Username")
                au_phone = st.text_input("ဖုန်းနံပါတ်")
                au_pass = st.text_input("Password", type="password")
                if st.form_submit_button("User ထည့်မည်", use_container_width=True):
                    ok, msg = register_user(store, au_user, au_pass, au_name, au_phone)
                    if ok:
                        st.success(msg)
                        st.rerun()
                    else:
                        st.error(msg)

        if not users:
            st.info("Register လုပ်ထားသော User မရှိသေးပါ။")
        else:
            for idx, u in enumerate(users):
                uid = u["id"]
                uname = u["username"]
                u_slips = [s for s in store.get("slips", []) if s.get("user_id") == uid or s.get("username") == uname]
                u_acc = calculate_accumulator(u_slips)
                status = u.get("status", "active")

                with st.container(border=True):
                    c1, c2 = st.columns([3, 2])
                    c1.markdown(f"**{u.get('full_name') or uname}** (`@{uname}`)")
                    c1.caption(
                        f"📞 {u.get('phone') or '-'} • Slip: {u_acc['leg_count']} ပွဲ • "
                        f"Stake: {u_acc['total_stake']:,.0f} • Est. Payout: {u_acc['est_payout']:,.0f}"
                    )
                    c2.markdown(f"**Status:** `{'ACTIVE' if status == 'active' else 'SUSPENDED'}`")

                    act1, act2, act3 = st.columns(3)
                    toggle_label = "⛔ ပိတ်မည်" if status == "active" else "✅ ပြန်ဖွင့်မည်"
                    if act1.button(toggle_label, key=f"tog_usr_{uid}", use_container_width=True):
                        store["users"][idx]["status"] = "suspended" if status == "active" else "active"
                        save_store(store)
                        st.rerun()

                    with act2.popover("🔑 Reset Pass"):
                        new_pw = st.text_input("Password အသစ်", key=f"npw_{uid}", type="password")
                        if st.button("ပြောင်းမည်", key=f"save_pw_{uid}"):
                            if len(new_pw.strip()) >= 4:
                                salt, pwhash = hash_password(new_pw.strip())
                                store["users"][idx]["salt"] = salt
                                store["users"][idx]["password_hash"] = pwhash
                                save_store(store)
                                st.success("Password ပြောင်းပြီးပါပြီ။")
                            else:
                                st.error("အနည်းဆုံး ၄ လုံး ထည့်ပါ။")

                    if act3.button("🗑️ User ဖျက်မည်", key=f"del_usr_{uid}", use_container_width=True):
                        store["users"] = [x for x in store["users"] if x["id"] != uid]
                        store["slips"] = [s for s in store["slips"] if s.get("user_id") != uid and s.get("username") != uname]
                        save_store(store)
                        st.rerun()
