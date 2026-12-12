import hashlib
import hmac
import html
import json
import os
import re
import time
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
    * { box-sizing: border-box; }
    div[data-testid="stVerticalBlockBorderWrapper"] {
        border-radius: 14px;
        padding: 4px 8px;
        margin-bottom: 12px;
        box-shadow: 0 2px 6px rgba(0,0,0,0.08);
    }
    .team-name {
        font-size: clamp(15px, 4vw, 22px);
        font-weight: 700;
        line-height: 1.2;
        word-break: break-word;
    }
    .team-name-home { text-align: left; }
    .team-name-away { text-align: right; }
    .vs-text {
        font-size: clamp(12px, 3vw, 16px);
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
        font-size: clamp(12px, 3vw, 14px);
        font-weight: 600;
    }
    .odds-badge-total { background: #fff4e6; color: #a35a00; }
    .odds-badge-pick { background: #e8f8ef; color: #166534; }
    .odds-badge-win { background: #dcfce7; color: #15803d; }
    .odds-badge-lose { background: #fee2e2; color: #b91c1c; }
    .result-badge {
        display: inline-block;
        background: #eef2ff;
        color: #1e293b;
        border: 1px solid #cbd5e1;
        border-radius: 8px;
        padding: 5px 12px;
        margin: 2px 4px 2px 0;
        font-size: clamp(13px, 3.2vw, 15px);
        font-weight: 700;
    }
    .wallet-banner {
        background: linear-gradient(135deg, #1e3a8a 0%, #1d4ed8 100%);
        color: #ffffff;
        padding: 12px 16px;
        border-radius: 12px;
        margin-bottom: 12px;
        display: flex;
        justify-content: space-between;
        align-items: center;
        flex-wrap: wrap;
        gap: 8px;
    }
    .match-time { font-size: clamp(11px, 2.8vw, 14px); color: #888; }

    @media (max-width: 640px) {
        .block-container { padding: 0.8rem 0.6rem; }
        h1 { font-size: 1.3rem !important; }
        .stButton>button { width: 100%; }
    }

    @media print {
        @page { margin: 6mm; }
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
PAYMENT_ACCOUNTS_TEXT = "KPay / WavePay: 09955015901 (TMH)"
PBKDF2_ITERATIONS = 120_000
SESSION_TIMEOUT_SEC = 7200
BET_CUTOFF_MINUTES = 10
MIN_DEPOSIT_MMK = 5000
MIN_WITHDRAW_MMK = 10000


# ---------- Security: Hashing, Rate Limiting & Validation ----------
def hash_secret_pbkdf2(secret_val: str, salt: str | None = None) -> tuple[str, str]:
    if salt is None:
        salt = os.urandom(16).hex()
    dk = hashlib.pbkdf2_hmac(
        "sha256",
        secret_val.encode("utf-8"),
        salt.encode("utf-8"),
        PBKDF2_ITERATIONS,
    )
    return salt, dk.hex()


def verify_secret_pbkdf2(secret_val: str, salt: str, expected_hash: str) -> bool:
    if not isinstance(secret_val, str) or not isinstance(salt, str) or not isinstance(expected_hash, str):
        return False
    if not secret_val or not salt or not expected_hash:
        return False
    _, actual_hash = hash_secret_pbkdf2(secret_val, salt)
    return hmac.compare_digest(actual_hash, expected_hash)


def verify_legacy_sha256(password: str, salt: str, expected_hash: str) -> bool:
    if not password or not salt or not expected_hash:
        return False
    digest = hashlib.sha256(f"{salt}:{password}".encode("utf-8")).hexdigest()
    return hmac.compare_digest(digest, expected_hash)


def is_rate_limited(bucket_key: str, max_attempts: int = 5, window_sec: int = 120) -> tuple[bool, int]:
    now = time.time()
    attempts = st.session_state.setdefault("rate_limits", {}).setdefault(bucket_key, [])
    recent = [ts for ts in attempts if now - ts < window_sec]
    st.session_state["rate_limits"][bucket_key] = recent
    if len(recent) >= max_attempts:
        retry_after = max(1, int(window_sec - (now - recent[0])))
        return True, retry_after
    return False, 0


def record_failed_attempt(bucket_key: str) -> None:
    st.session_state.setdefault("rate_limits", {}).setdefault(bucket_key, []).append(time.time())


def clear_failed_attempts(bucket_key: str) -> None:
    st.session_state.setdefault("rate_limits", {}).pop(bucket_key, None)


def is_valid_username(username: str) -> bool:
    return bool(re.match(r"^[a-z0-9_]{3,24}$", username or ""))


def is_valid_mm_phone(phone: str) -> bool:
    clean = re.sub(r"[\s\-]", "", phone or "")
    return bool(re.match(r"^(09|\+?959)\d{7,9}$", clean))


def verify_and_upgrade_admin_pin(store: dict, pin_input: str) -> bool:
    if not isinstance(pin_input, str) or not pin_input:
        return False

    pin_salt = store.get("pin_salt") or ""
    pin_hash = store.get("pin_hash") or ""
    if pin_salt and pin_hash:
        return verify_secret_pbkdf2(pin_input, pin_salt, pin_hash)

    legacy_pin = str(store.get("pin") or "1234")
    if hmac.compare_digest(pin_input, legacy_pin):
        new_salt, new_hash = hash_secret_pbkdf2(pin_input)
        store["pin_salt"] = new_salt
        store["pin_hash"] = new_hash
        store.pop("pin", None)
        save_store(store)
        return True
    return False


def set_new_admin_pin(store: dict, new_pin: str) -> None:
    new_salt, new_hash = hash_secret_pbkdf2(new_pin)
    store["pin_salt"] = new_salt
    store["pin_hash"] = new_hash
    store.pop("pin", None)
    save_store(store)


def is_duplicate_deposit_ref(store: dict, method: str, ref_no: str) -> bool:
    clean_ref = re.sub(r"\s+", "", ref_no or "").lower()
    if not clean_ref or clean_ref == "-":
        return False
    for tx in store.get("transactions", []):
        if (
            isinstance(tx, dict)
            and tx.get("tx_type") == "DEPOSIT"
            and (tx.get("method") or "").strip().lower() == (method or "").strip().lower()
            and re.sub(r"\s+", "", tx.get("ref_no") or "").lower() == clean_ref
            and tx.get("status") in ("PENDING", "APPROVED")
        ):
            return True
    return False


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
    "WC": "FIFA World Cup",
    "CL": "UEFA Champions League",
    "BL1": "Bundesliga",
    "DED": "Eredivisie",
    "BSA": "Campeonato Brasileiro Série A",
    "PD": "Primera Division",
    "FL1": "Ligue 1",
    "ELC": "Championship",
    "PPL": "Primeira Liga",
    "EC": "European Championship",
    "SA": "Serie A",
    "PL": "Premier League",
    "OTHER": "အခြားပြိုင်ပွဲ",
}

CUSTOM_LEAGUE_CODES = [k for k in LEAGUES.keys() if k != "ALL"]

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
        "competition": {"code": "PD", "name": "Primera Division"},
        "utcDate": (datetime.now(timezone.utc) + timedelta(hours=26)).isoformat(),
        "status": "TIMED",
        "homeTeam": {"name": "Real Madrid CF", "shortName": "Real Madrid"},
        "awayTeam": {"name": "FC Barcelona", "shortName": "Barcelona"},
        "score": {"fullTime": {"home": None, "away": None}},
    },
]

_INIT_PIN_SALT, _INIT_PIN_HASH = hash_secret_pbkdf2("1234")

DEFAULT_STORE = {
    "pin_salt": _INIT_PIN_SALT,
    "pin_hash": _INIT_PIN_HASH,
    "odds": {
        "demo-1": {
            "favorite": "HOME",
            "body": "1+80",
            "total": "3-20",
            "note": "အိမ်ကွင်း အားသာချက်ရှိ",
        }
    },
    "results": {},
    "custom_matches": [],
    "slips": [],
    "users": [],
    "transactions": [],
}


# ---------- Myanmar Handicap & Over/Under Settlement Engine ----------
def parse_mm_line(line_str: str) -> tuple[int, str, int]:
    s = (line_str or "").strip().replace(" ", "")
    if not s:
        return 0, "=", 0

    m = re.match(r"^(\d+)([+-])(\d+)$", s)
    if m:
        return int(m.group(1)), m.group(2), int(m.group(3))

    m_eq = re.match(r"^=([+-]?)(\d+)$", s)
    if m_eq:
        sign = m_eq.group(1) if m_eq.group(1) in ("+", "-") else "+"
        return 0, sign, int(m_eq.group(2))

    if s.isdigit():
        return int(s), "=", 0

    return 0, "=", 0


def settle_mm_leg(leg: dict, score_pair: tuple[int, int] | None) -> tuple[float | None, str]:
    if score_pair is None:
        return None, "ပွဲရလဒ် စောင့်ဆိုင်းဆဲ"

    hg, ag = score_pair
    pick_type = leg.get("pick_type", "BODY")
    pick_side = leg.get("pick_side", "HOME")
    line_str = leg.get("line_value", "")
    fav = leg.get("favorite", "HOME")

    goal_line, sign, pct = parse_mm_line(line_str)
    pct_dec = pct / 100.0

    if pick_type == "OVER_UNDER":
        total_goals = hg + ag
        diff = total_goals - goal_line
        if diff > 0:
            mult = 2.0 if pick_side == "OVER" else 0.0
        elif diff < 0:
            mult = 0.0 if pick_side == "OVER" else 2.0
        else:
            if sign == "+":
                mult = (1.0 + pct_dec) if pick_side == "OVER" else max(0.0, 1.0 - pct_dec)
            elif sign == "-":
                mult = max(0.0, 1.0 - pct_dec) if pick_side == "OVER" else (1.0 + pct_dec)
            else:
                mult = 1.0
    else:
        if fav == "AWAY":
            fav_margin = ag - hg
            picked_is_fav = (pick_side == "AWAY")
        elif fav == "HOME":
            fav_margin = hg - ag
            picked_is_fav = (pick_side == "HOME")
        else:
            fav_margin = (hg - ag) if pick_side == "HOME" else (ag - hg)
            picked_is_fav = True

        diff = fav_margin - goal_line
        if diff > 0:
            mult = 2.0 if picked_is_fav else 0.0
        elif diff < 0:
            mult = 0.0 if picked_is_fav else 2.0
        else:
            if sign == "+":
                mult = (1.0 + pct_dec) if picked_is_fav else max(0.0, 1.0 - pct_dec)
            elif sign == "-":
                mult = max(0.0, 1.0 - pct_dec) if picked_is_fav else (1.0 + pct_dec)
            else:
                mult = 1.0

    mult = round(mult, 4)
    if mult == 0.0:
        lbl = "ရှုံး (0x)"
    elif mult == 2.0:
        lbl = "အပြည့်နိုင် (2x)"
    elif mult == 1.0:
        lbl = "သရေ (1x)"
    else:
        lbl = f"{mult:g}x"
    return mult, lbl


def get_match_score(match: dict | None, mid: str, results_map: dict) -> tuple[int, int] | None:
    res = results_map.get(str(mid))
    if isinstance(res, dict) and res.get("home") is not None and res.get("away") is not None:
        return int(res["home"]), int(res["away"])

    if match and str(match.get("status", "")).upper() in ("FINISHED", "FT", "AWARDED"):
        ft = match.get("score", {}).get("fullTime", {})
        if ft.get("home") is not None and ft.get("away") is not None:
            return int(ft["home"]), int(ft["away"])
    return None


def is_match_finished(match: dict | None, mid: str, results_map: dict) -> bool:
    if get_match_score(match, mid, results_map) is not None:
        return True
    if match and str(match.get("status", "")).upper() in ("FINISHED", "FT", "AWARDED"):
        return True
    return False


def is_match_live_or_started(match: dict | None) -> bool:
    if not match:
        return False
    status_val = str(match.get("status", "")).upper()
    if status_val in ("IN_PLAY", "LIVE", "PAUSED", "HALF_TIME", "EXTRA_TIME", "PENALTY_SHOOTOUT", "FINISHED", "FT", "AWARDED"):
        return True
    utc_str = match.get("utcDate")
    if utc_str:
        try:
            ko_dt = datetime.fromisoformat(utc_str.replace("Z", "+00:00"))
            if datetime.now(timezone.utc) >= ko_dt:
                return True
        except Exception:
            pass
    return False


def is_betting_closed(match: dict | None, mid: str, results_map: dict, cutoff_minutes: int = BET_CUTOFF_MINUTES) -> tuple[bool, str]:
    """ပွဲပြီးဆုံးခြင်း၊ ပွဲလာနေခြင်း၊ သို့မဟုတ် ပွဲမစခင် ၁၀ မိနစ်အလိုရောက်ပါက လောင်းခွင့်ပိတ်သည်"""
    if is_match_finished(match, mid, results_map):
        return True, "🏁 ပြီးဆုံးသွားသော ပွဲဖြစ်၍ လောင်းကြေး ထည့်သွင်း၍ မရပါ။"

    if not match:
        return True, "⏳ ပွဲအချက်အလက် မပြည့်စုံသေးသဖြင့် ယာယီပိတ်ထားပါသည်။"

    status_val = str(match.get("status", "")).upper()
    if status_val in ("IN_PLAY", "LIVE", "PAUSED", "HALF_TIME", "EXTRA_TIME", "PENALTY_SHOOTOUT"):
        return True, "🔴 ပွဲလာနေစဉ်အတွင်း လောင်း၍ မရပါ (ကြေးပိတ်ထားပါသည်)။"

    utc_str = match.get("utcDate")
    if utc_str:
        try:
            ko_dt = datetime.fromisoformat(utc_str.replace("Z", "+00:00"))
            now_utc = datetime.now(timezone.utc)
            cutoff_dt = ko_dt - timedelta(minutes=cutoff_minutes)
            if now_utc >= ko_dt:
                return True, "🔴 ပွဲစတင်နေပြီဖြစ်၍ လောင်း၍ မရပါ။"
            if now_utc >= cutoff_dt:
                return True, f"🔒 ပွဲမစခင် {cutoff_minutes} မိနစ်အလို ကြေးပိတ်ပြီးဖြစ်၍ လောင်း၍ မရတော့ပါ။"
        except Exception:
            pass

    return False, ""


def evaluate_slip(slip: dict, matches_lookup: dict, results_map: dict) -> dict:
    legs = slip.get("legs") or []
    stake = float(slip.get("stake", 0) or 0)
    bet_mode = slip.get("bet_mode", "SINGLE")

    max_possible_mult = round(2.0 ** len(legs), 4) if legs else 0.0
    max_possible_payout = round(stake * max_possible_mult, 2)

    leg_details = []
    combined_mult = 1.0
    any_pending = False
    any_lost = False

    for leg in legs:
        mid = str(leg.get("match_id", ""))
        m_obj = matches_lookup.get(mid)
        score_pair = get_match_score(m_obj, mid, results_map)

        mult, status_lbl = settle_mm_leg(leg, score_pair)
        if mult is None:
            any_pending = True
        else:
            combined_mult *= mult
            if mult == 0.0:
                any_lost = True

        score_txt = f"{score_pair[0]}-{score_pair[1]}" if score_pair else "မပြီးသေး"
        leg_details.append({
            **leg,
            "score_txt": score_txt,
            "mult": mult,
            "status_lbl": status_lbl,
        })

    if any_lost:
        final_mult = 0.0
        overall_status = "LOSE"
    elif any_pending:
        final_mult = None
        overall_status = "PENDING"
    else:
        final_mult = round(combined_mult, 4)
        overall_status = "WIN" if final_mult > 0 else "LOSE"

    payout = round(stake * final_mult, 2) if final_mult is not None else None
    is_finished = (overall_status != "PENDING")
    return {
        "bet_mode": bet_mode,
        "stake": stake,
        "legs": leg_details,
        "final_mult": final_mult,
        "payout": payout,
        "max_possible_mult": max_possible_mult,
        "max_possible_payout": max_possible_payout,
        "overall_status": overall_status,
        "is_finished": is_finished,
    }


# ---------- User Wallet & KPay/Wave Transaction Calculator ----------
def get_user_wallet_summary(store: dict, user: dict, matches_lookup: dict) -> dict:
    uid = user.get("id")
    uname = user.get("username")

    txs = [
        t for t in store.get("transactions", [])
        if isinstance(t, dict) and (t.get("user_id") == uid or t.get("username") == uname)
    ]
    approved_deposit = sum(
        float(t.get("amount", 0) or 0)
        for t in txs if t.get("tx_type") == "DEPOSIT" and t.get("status") == "APPROVED"
    )
    pending_deposit = sum(
        float(t.get("amount", 0) or 0)
        for t in txs if t.get("tx_type") == "DEPOSIT" and t.get("status") == "PENDING"
    )
    reserved_withdraw = sum(
        float(t.get("amount", 0) or 0)
        for t in txs if t.get("tx_type") == "WITHDRAW" and t.get("status") in ("APPROVED", "PENDING")
    )
    approved_withdraw = sum(
        float(t.get("amount", 0) or 0)
        for t in txs if t.get("tx_type") == "WITHDRAW" and t.get("status") == "APPROVED"
    )

    u_slips = [
        s for s in store.get("slips", [])
        if (s.get("user_id") == uid or s.get("username") == uname) and s.get("legs")
    ]
    u_evals = [evaluate_slip(s, matches_lookup, store.get("results", {})) for s in u_slips]
    total_staked = sum(e["stake"] for e in u_evals)
    total_payout = sum((e["payout"] or 0.0) for e in u_evals if e["is_finished"])

    balance = round(approved_deposit + total_payout - total_staked - reserved_withdraw, 2)
    return {
        "balance": balance,
        "approved_deposit": approved_deposit,
        "pending_deposit": pending_deposit,
        "approved_withdraw": approved_withdraw,
        "reserved_withdraw": reserved_withdraw,
        "total_staked": total_staked,
        "total_payout": total_payout,
    }


# ---------- User Auth Helpers (PBKDF2 + Legacy Auto-Upgrade) ----------
def register_user(store: dict, username: str, password: str, full_name: str = "", phone: str = "") -> tuple[bool, str]:
    clean_user = (username or "").strip().lower()
    if not is_valid_username(clean_user):
        return False, "Username သည် အင်္ဂလိပ်စာလုံးအသေး၊ ဂဏန်း သို့မဟုတ် _ ဖြင့် ၃ လုံးမှ ၂၄ လုံးအတွင်း ဖြစ်ရပါမည်။"
    if len(password or "") < 6:
        return False, "Password အနည်းဆုံး ၆ လုံး ရှိရပါမည်။"
    clean_phone = (phone or "").strip()
    if clean_phone and not is_valid_mm_phone(clean_phone):
        return False, "ဖုန်းနံပါတ် ပုံစံ မမှန်ကန်ပါ (ဥပမာ - 09xxxxxxxxx)။"

    users = store.setdefault("users", [])
    if any((u.get("username") or "").lower() == clean_user for u in users if isinstance(u, dict)):
        return False, "ဤ Username ဖြင့် Register လုပ်ထားပြီးသား ဖြစ်ပါသည်။"

    salt, pw_hash = hash_secret_pbkdf2(password)
    new_user = {
        "id": f"usr-{int(datetime.now().timestamp() * 1000)}",
        "username": clean_user,
        "full_name": (full_name or "").strip()[:50] or clean_user,
        "phone": clean_phone,
        "status": "active",
        "hash_algo": "pbkdf2_sha256",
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
            algo = u.get("hash_algo") or "legacy_sha256"

            if algo == "pbkdf2_sha256":
                if verify_secret_pbkdf2(password, salt_val, hash_val):
                    return u, "Login အောင်မြင်ပါသည်။"
            else:
                if verify_legacy_sha256(password, salt_val, hash_val):
                    new_salt, new_hash = hash_secret_pbkdf2(password)
                    u["hash_algo"] = "pbkdf2_sha256"
                    u["salt"] = new_salt
                    u["password_hash"] = new_hash
                    save_store(store)
                    return u, "Login အောင်မြင်ပါသည်။"
            return None, "Username သို့မဟုတ် Password မှားယွင်းနေပါသည်။"
    return None, "Username သို့မဟုတ် Password မှားယွင်းနေပါသည်။"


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
                loaded = {
                    "odds": data.get("odds", {}),
                    "results": data.get("results", {}),
                    "custom_matches": data.get("custom_matches", []),
                    "slips": data.get("slips", []),
                    "users": data.get("users", []),
                    "transactions": data.get("transactions", []),
                }
                if data.get("pin_salt") and data.get("pin_hash"):
                    loaded["pin_salt"] = data["pin_salt"]
                    loaded["pin_hash"] = data["pin_hash"]
                else:
                    s_val, h_val = hash_secret_pbkdf2(str(data.get("pin") or "1234"))
                    loaded["pin_salt"] = s_val
                    loaded["pin_hash"] = h_val
                return loaded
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


def format_matchup_plain(leg: dict) -> str:
    home = leg.get("home", "Home")
    away = leg.get("away", "Away")
    fav = leg.get("favorite", "HOME")

    if fav == "HOME":
        return f"{home} ⭐ vs {away}"
    if fav == "AWAY":
        return f"{home} vs {away} ⭐"
    return f"{home} ⭐ vs {away} ⭐"


def format_leg_summary(leg: dict) -> str:
    pick_type = leg.get("pick_type", "BODY")
    pick_side = leg.get("pick_side", "HOME")
    line_val = leg.get("line_value") or "-"
    if pick_type == "OVER_UNDER":
        ou_mm = "ဂိုးပေါ် (Over)" if pick_side == "OVER" else "ဂိုးအောက် (Under)"
        return f"Over/Under • {ou_mm} ({line_val})"
    team_name = leg.get("home", "Home") if pick_side == "HOME" else leg.get("away", "Away")
    return f"ဘော်ဒီ • {team_name} ({line_val})"


def format_share_text(match: dict, odds: dict | None, score_pair: tuple[int, int] | None = None) -> str:
    _, date_lbl, time_lbl = to_mmt(match["utcDate"])
    home = match["homeTeam"].get("shortName") or match["homeTeam"]["name"]
    away = match["awayTeam"].get("shortName") or match["awayTeam"]["name"]
    lines = [f"⚽ {home} vs {away}", f"🕒 {date_lbl} ({time_lbl} MMT)"]
    if score_pair is not None:
        lines.append(f"🏁 ရလဒ်: {score_pair[0]} - {score_pair[1]}")
    elif odds:
        fav = home if odds.get("favorite") == "HOME" else (away if odds.get("favorite") == "AWAY" else "ကြေးတူ")
        lines.append(f"🔥 အပေါ်ကြေး: {fav}")
        lines.append(f"📊 ဘော်ဒီ: {odds.get('body') or '-'} | Over/Under: {odds.get('total') or '-'}")
        if odds.get("note"):
            lines.append(f"💡 {odds['note']}")
    else:
        lines.append("📊 လောင်းကြေး မထွက်သေးပါ")
    return "\n".join(lines)


def render_match_status_or_odds(odds: dict | None, score_pair: tuple[int, int] | None, finished: bool, live_or_started: bool):
    if finished:
        if score_pair is not None:
            st.markdown(
                f'<span class="result-badge">🏁 ရလဒ်: {score_pair[0]} - {score_pair[1]}</span>',
                unsafe_allow_html=True,
            )
        else:
            st.markdown(
                '<span class="result-badge">🏁 ပွဲပြီးဆုံးပါပြီ</span>',
                unsafe_allow_html=True,
            )
        return

    if not odds:
        st.caption("လောင်းကြေး မထည့်ရသေးပါ")
        return
    body = html.escape(str(odds.get("body") or "-"))
    total = html.escape(str(odds.get("total") or "-"))
    st.markdown(
        f'<span class="odds-badge">ဘော်ဒီ: {body}</span>'
        f'<span class="odds-badge odds-badge-total">Over / Under: {total}</span>',
        unsafe_allow_html=True,
    )
    if live_or_started:
        st.caption("🔴 ပွဲစတင်နေပြီ / လာနေပါသည်")
    elif odds.get("note"):
        st.caption(f"💡 {odds['note']}")


def build_individual_slip_html(user: dict, raw_slip: dict, ev: dict, slip_title: str) -> str:
    picked_str = html.escape(
        datetime.fromisoformat(raw_slip["picked_at"]).astimezone(MMT_TZ).strftime("%Y-%m-%d %I:%M %p MMT")
    )
    slip_code = html.escape(str(raw_slip.get("slip_id", "-")))
    safe_title = html.escape(slip_title)
    safe_full_name = html.escape(str(user.get("full_name") or user.get("username") or ""))
    safe_username = html.escape(str(user.get("username") or ""))

    legs_rows = ""
    for l_idx, lg in enumerate(ev["legs"], start=1):
        legs_rows += f"""
        <tr>
            <td class="col-num">{l_idx}</td>
            <td class="matchup-plain">{html.escape(format_matchup_plain(lg))}</td>
            <td>{html.escape(format_leg_summary(lg))}</td>
            <td class="col-score">{html.escape(str(lg['score_txt']))}</td>
            <td class="col-status">{html.escape(str(lg['status_lbl']))}</td>
        </tr>
        """

    if ev["is_finished"]:
        mult_txt = f"{ev['final_mult']:g} ဆ" if ev["final_mult"] is not None else "-"
        pay_txt = f"{ev['payout']:,.0f}" if ev["payout"] is not None else "0"
        amount_summary_html = (
            f"ထည့်ငွေ: <strong>{ev['stake']:,.0f}</strong> | "
            f"ရလဒ်ဆ: <strong>{mult_txt}</strong> | "
            f"ပြန်ရငွေ: <strong>{pay_txt}</strong>"
        )
    else:
        amount_summary_html = (
            f"ထည့်ငွေ: <strong>{ev['stake']:,.0f}</strong> | "
            f"အပြည့်နိုင်လျှင်ရမည်: <strong>{ev['max_possible_payout']:,.0f}</strong> ({ev['max_possible_mult']:g}ဆ)"
        )

    return f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <style>
            * {{ box-sizing: border-box; }}
            html, body {{
                background-color: #ffffff !important;
                color: #111111 !important;
                font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Arial, sans-serif;
                margin: 0;
                padding: 6px;
                width: 100%;
                overflow-x: hidden;
            }}
            .slip-box {{
                background-color: #ffffff !important;
                color: #111111 !important;
                border: 1.5px dashed #222222;
                border-radius: 8px;
                padding: 10px;
                width: 100%;
                max-width: 780px;
                margin: 0 auto;
            }}
            .top-bar {{
                display: flex;
                flex-direction: column;
                gap: 8px;
                margin-bottom: 8px;
            }}
            .contact-note {{
                background-color: #fef3c7 !important;
                border: 1px solid #f59e0b;
                color: #78350f !important;
                padding: 7px 10px;
                border-radius: 6px;
                font-size: 11px;
                font-weight: 600;
                line-height: 1.4;
                width: 100%;
            }}
            h3 {{
                margin: 0 0 4px 0;
                color: #111111 !important;
                font-size: 14px;
                line-height: 1.3;
                word-break: break-word;
            }}
            .meta {{
                font-size: 11.5px;
                color: #333333 !important;
                line-height: 1.45;
                word-break: break-word;
            }}
            .matchup-plain {{
                font-weight: 400 !important;
                color: #111111 !important;
                word-break: break-word;
            }}
            table {{
                width: 100%;
                border-collapse: collapse;
                margin-top: 6px;
                table-layout: fixed;
            }}
            th, td {{
                border-bottom: 1px solid #e5e7eb;
                padding: 5px 4px;
                font-size: 11px;
                line-height: 1.35;
                text-align: left;
                color: #111111 !important;
                vertical-align: top;
                word-break: break-word;
            }}
            th {{
                font-weight: 700;
                background-color: #f8fafc !important;
            }}
            .col-num {{ width: 24px; }}
            .col-score {{ width: 52px; text-align: center; }}
            .col-status {{ width: 72px; text-align: right; }}
            .print-btn {{
                background-color: #1a3d8f;
                color: #ffffff !important;
                border: none;
                padding: 8px 14px;
                border-radius: 7px;
                cursor: pointer;
                font-size: 12px;
                font-weight: 600;
                width: 100%;
            }}
            @media (min-width: 600px) {{
                html, body {{ padding: 10px; }}
                .slip-box {{ padding: 14px; }}
                .top-bar {{ flex-direction: row; justify-content: space-between; align-items: flex-start; }}
                .contact-note {{ max-width: 340px; width: auto; font-size: 12px; }}
                h3 {{ font-size: 15px; }}
                .meta {{ font-size: 12.5px; }}
                th, td {{ padding: 6px 5px; font-size: 12px; }}
                .col-num {{ width: 30px; }}
                .col-score {{ width: 64px; }}
                .col-status {{ width: 88px; }}
                .print-btn {{ width: auto; }}
            }}
            @media print {{
                html, body {{ padding: 0 !important; }}
                .slip-box {{ border: 1px solid #000 !important; padding: 8px !important; }}
                .no-print {{ display: none !important; }}
            }}
        </style>
    </head>
    <body>
        <div class="slip-box">
            <div class="top-bar">
                <div>
                    <h3>🎫 {safe_title}</h3>
                    <div class="meta">
                        Slip ID: <strong>{slip_code}</strong><br>
                        User: <strong>{safe_full_name}</strong> (@{safe_username})<br>
                        တင်ချိန်: {picked_str}<br>
                        {amount_summary_html}
                    </div>
                </div>
                <div class="contact-note">
                    {html.escape(PAYMENT_ACCOUNTS_TEXT)} | Telegram/Viber - 09666809166 သို့ ဆက်သွယ်နိုင်ပါသည်
                </div>
            </div>
            <table>
                <thead>
                    <tr>
                        <th class="col-num">#</th>
                        <th>ပွဲစဉ်</th>
                        <th>ရွေးချယ်မှု</th>
                        <th class="col-score">ရလဒ်</th>
                        <th class="col-status">အခြေအနေ</th>
                    </tr>
                </thead>
                <tbody>{legs_rows}</tbody>
            </table>
            <div class="no-print" style="margin-top: 10px;">
                <button class="print-btn" onclick="window.print()">🖨️ ဤ Slip ကို Print ထုတ်မည်</button>
            </div>
        </div>
    </body>
    </html>
    """


# ---------- Session Init & Activity Timeout ----------
if "store" not in st.session_state:
    st.session_state.store = load_store()
if "is_admin" not in st.session_state:
    st.session_state.is_admin = False
if "current_user" not in st.session_state:
    st.session_state.current_user = None
if "acc_cart" not in st.session_state:
    st.session_state.acc_cart = []
if "last_activity" not in st.session_state:
    st.session_state.last_activity = time.time()
if "api_key" not in st.session_state:
    try:
        st.session_state.api_key = st.secrets.get("FOOTBALL_DATA_API_KEY", "")
    except Exception:
        st.session_state.api_key = ""

now_ts = time.time()
if (st.session_state.is_admin or st.session_state.current_user) and (now_ts - st.session_state.last_activity > SESSION_TIMEOUT_SEC):
    st.session_state.is_admin = False
    st.session_state.current_user = None
    st.session_state.acc_cart = []
    st.warning("⏱️ လုံခြုံရေးအရ အချိန်ကြာမြင့်စွာ အသုံးမပြုသဖြင့် Session အလိုအလျောက် ထွက်လိုက်ပါသည်။ ပြန်လည် Login ဝင်ပါ။")
st.session_state.last_activity = now_ts

store = st.session_state.store
store.setdefault("transactions", [])

qp = st.query_params
try:
    configured_admin_key = str(st.secrets.get("ADMIN_QUERY_KEY", "")).strip()
except Exception:
    configured_admin_key = ""

if configured_admin_key:
    provided_k = str(qp.get("k") or "")
    show_admin_portal = st.session_state.is_admin or (bool(provided_k) and hmac.compare_digest(provided_k, configured_admin_key))
else:
    show_admin_portal = st.session_state.is_admin or (qp.get("admin") == "1") or (qp.get("mode") == "staff")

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

# ---------- Load Matches Early ----------
if st.session_state.api_key:
    api_matches, api_err = fetch_api_matches(st.session_state.api_key)
    matches_source = DEMO_MATCHES if api_err else api_matches
else:
    api_err = None
    matches_source = DEMO_MATCHES

all_matches = store["custom_matches"] + matches_source
matches_lookup = {str(m["id"]): m for m in all_matches}

# Clean any closed/finished matches out of accumulator cart
st.session_state.acc_cart = [
    leg for leg in st.session_state.acc_cart
    if not is_betting_closed(matches_lookup.get(str(leg.get("match_id", ""))), str(leg.get("match_id", "")), store.get("results", {}))[0]
]

user_wallet = get_user_wallet_summary(store, current_user, matches_lookup) if current_user else None

st.title("⚽ MM Football Odds & Fixtures")
st.caption("မြန်မာစံတော်ချိန် (MMT) ပွဲစဉ်၊ ဘော်ဒီ / Over-Under နှင့် မောင်း (Accumulator)")

if current_user and user_wallet and not st.session_state.is_admin:
    safe_disp_name = html.escape(str(current_user.get("full_name") or current_user["username"]))
    safe_disp_user = html.escape(str(current_user["username"]))
    st.markdown(
        f"""
        <div class="wallet-banner">
            <div>👤 <strong>{safe_disp_name}</strong> (@{safe_disp_user})</div>
            <div>💰 လက်ကျန်ငွေ: <strong>{user_wallet['balance']:,.0f} ကျပ်</strong> (စစ်ဆေးဆဲ ငွေသွင်း: {user_wallet['pending_deposit']:,.0f} ကျပ်)</div>
        </div>
        """,
        unsafe_allow_html=True,
    )

# ---------- Sidebar: User Auth & Protected Admin Portal ----------
with st.sidebar:
    st.header("👤 User Account")
    if current_user and user_wallet:
        st.success(f"ဝင်ရောက်ထားသူ: **{current_user.get('full_name') or current_user['username']}** (@{current_user['username']})")
        st.info(f"💰 လက်ကျန်ငွေ: **{user_wallet['balance']:,.0f} ကျပ်**")
        if st.button("User Logout ထွက်မည်", use_container_width=True):
            st.session_state.current_user = None
            st.session_state.acc_cart = []
            st.rerun()
    else:
        auth_tab1, auth_tab2 = st.tabs(["Login", "Register"])
        with auth_tab1:
            with st.form("user_login_form"):
                l_user = st.text_input("Username")
                l_pass = st.text_input("Password", type="password")
                if st.form_submit_button("Login ဝင်မည်", use_container_width=True):
                    blocked, wait_sec = is_rate_limited("user_login", max_attempts=5, window_sec=120)
                    if blocked:
                        st.error(f"⛔ Login မှားယွင်းမှု များနေပါသည်။ {wait_sec} စက္ကန့် စောင့်ပြီးမှ ပြန်ကြိုးစားပါ။")
                    else:
                        user_obj, msg = authenticate_user(store, l_user, l_pass)
                        if user_obj:
                            clear_failed_attempts("user_login")
                            st.session_state.current_user = user_obj
                            st.success(msg)
                            st.rerun()
                        else:
                            record_failed_attempt("user_login")
                            st.error(msg)

        with auth_tab2:
            with st.form("user_register_form", clear_on_submit=True):
                r_name = st.text_input("အမည် (Full Name)")
                r_user = st.text_input("Username (a-z, 0-9, _ အနည်းဆုံး ၃ လုံး)")
                r_phone = st.text_input("ဖုန်းနံပါတ် (Optional)")
                r_pass = st.text_input("Password (အနည်းဆုံး ၆ လုံး)", type="password")
                if st.form_submit_button("Register လုပ်မည်", use_container_width=True):
                    blocked_reg, wait_reg = is_rate_limited("user_register", max_attempts=5, window_sec=300)
                    if blocked_reg:
                        st.error(f"⛔ ခဏစောင့်ပြီးမှ ({wait_reg}s) ထပ်မံ Register ပြုလုပ်ပါ။")
                    else:
                        ok, msg = register_user(store, r_user, r_pass, r_name, r_phone)
                        if ok:
                            st.success(msg)
                        else:
                            record_failed_attempt("user_register")
                            st.error(msg)

    if show_admin_portal:
        st.divider()
        st.header("Staff / Admin")
        if not st.session_state.is_admin:
            pin_input = st.text_input("Access PIN", type="password", placeholder="PIN ရိုက်ထည့်ပါ")
            if st.button("ဝင်မည်", use_container_width=True):
                blocked_pin, wait_pin = is_rate_limited("admin_pin", max_attempts=5, window_sec=180)
                if blocked_pin:
                    st.error(f"⛔ PIN မှားယွင်းမှု များနေပါသည်။ {wait_pin} စက္ကန့် စောင့်ပါ။")
                elif verify_and_upgrade_admin_pin(store, pin_input):
                    clear_failed_attempts("admin_pin")
                    st.session_state.is_admin = True
                    st.rerun()
                else:
                    record_failed_attempt("admin_pin")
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

            new_pin = st.text_input("Admin PIN အသစ် (အနည်းဆုံး ၆ လုံး)", placeholder="6 လုံးအထက်", type="password")
            if st.button("PIN ပြောင်းမည်", use_container_width=True):
                if len(new_pin.strip()) >= 6:
                    set_new_admin_pin(store, new_pin.strip())
                    st.toast("Admin PIN အသစ် (PBKDF2 Encrypted) ပြောင်းပြီးပါပြီ")
                else:
                    st.error("လုံခြုံရေးအရ PIN အနည်းဆုံး ၆ လုံး ထားရှိပါ။")

            st.divider()
            st.subheader("+ ပွဲသစ်ထည့်")
            with st.form("add_custom_match_form", clear_on_submit=True):
                c_league = st.selectbox(
                    "ပြိုင်ပွဲ",
                    CUSTOM_LEAGUE_CODES,
                    format_func=lambda k: f"{k} — {LEAGUES.get(k, k)}",
                )
                c_home = st.text_input("အိမ်ရှင်အသင်း")
                c_away = st.text_input("ဧည့်သည်အသင်း")
                c_date = st.date_input("ရက်စွဲ (MMT)", value=datetime.now(MMT_TZ).date())
                c_time = st.time_input("အချိန် (MMT)", value=datetime.now(MMT_TZ).time().replace(microsecond=0))
                if st.form_submit_button("ပွဲထည့်မည်", use_container_width=True):
                    if c_home.strip() and c_away.strip():
                        mmt_dt = datetime(
                            year=c_date.year,
                            month=c_date.month,
                            day=c_date.day,
                            hour=c_time.hour,
                            minute=c_time.minute,
                            second=c_time.second,
                            tzinfo=MMT_TZ,
                        )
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
pending_tx_count = sum(1 for t in store.get("transactions", []) if t.get("status") == "PENDING")

if st.session_state.is_admin:
    tx_tab_label = f"💳 KPay / Wave ({pending_tx_count})" if pending_tx_count else "💳 KPay / Wave ငွေစာရင်း"
    tab1, tab2, tab3, tab4 = st.tabs([
        "📅 ပွဲစဉ်နှင့် ရလဒ်များ",
        "📋 အားလုံး၏ စလစ်များ",
        tx_tab_label,
        "👥 User Data စီမံရန်",
    ])
else:
    tab1, tab2, tab3 = st.tabs([
        "📅 ပွဲစဉ်များ",
        "🎫 ကျွန်ုပ်၏ Bet Slip & Print",
        "💳 KPay / Wave ငွေသွင်း-ငွေထုတ်",
    ])
    tab4 = None

# ---------- Tab 1: Matches, Single Bet & Accumulator Builder ----------
with tab1:
    if api_err:
        st.warning(f"{api_err} — Demo ပွဲစဉ်များကို ပြသထားပါသည်။")
    elif not st.session_state.api_key:
        st.info("API Key မထည့်ရသေးသဖြင့် Demo ပွဲစဉ်များကို ပြသထားပါသည်။")

    if not st.session_state.is_admin and current_user and st.session_state.acc_cart:
        cart_full_win_mult = 2.0 ** len(st.session_state.acc_cart)
        with st.container(border=True):
            st.subheader(f"🎲 မောင်းစလစ် ပေါင်းထားသော ပွဲများ ({len(st.session_state.acc_cart)} ပွဲ)")
            for idx, leg in enumerate(st.session_state.acc_cart):
                c_l1, c_l2 = st.columns([4, 1])
                c_l1.markdown(f"{idx + 1}. {format_matchup_plain(leg)} — `{format_leg_summary(leg)}`")
                if c_l2.button("ဖယ်မည်", key=f"rm_cart_{leg['match_id']}"):
                    st.session_state.acc_cart = [x for x in st.session_state.acc_cart if x["match_id"] != leg["match_id"]]
                    st.rerun()

            if len(st.session_state.acc_cart) < 2:
                st.warning("⚠️ မောင်း (Accumulator) လောင်းရန် အနည်းဆုံး ၂ သင်း (၂ ပွဲ) ရွေးချယ်ရပါမည်။")
            else:
                with st.form("submit_acc_slip_form"):
                    acc_stake = st.number_input("မောင်း ထည့်ငွေ (Accumulator Stake)", min_value=100, step=100, value=1000)
                    st.info(
                        f"အပြည့်နိုင်လျှင် ရမည့်ငွေ: **{acc_stake * cart_full_win_mult:,.0f}** ({cart_full_win_mult:g} ဆ) | "
                        f"လက်ရှိ လက်ကျန်ငွေ: **{user_wallet['balance']:,.0f} ကျပ်**"
                    )
                    col_a1, col_a2 = st.columns(2)
                    if col_a1.form_submit_button("✅ မောင်းစလစ် အတည်ပြုမည်", use_container_width=True):
                        fresh_wallet = get_user_wallet_summary(store, current_user, matches_lookup)
                        closed_legs = [
                            x for x in st.session_state.acc_cart
                            if is_betting_closed(matches_lookup.get(str(x["match_id"])), str(x["match_id"]), store.get("results", {}))[0]
                        ]
                        if closed_legs:
                            st.error("⚠️ မောင်းထဲမှ ပွဲတစ်ပွဲသည် ကြေးပိတ်ပြီး / ပွဲစနေပြီ ဖြစ်ပါသည်။ ဖယ်ရှားပြီး ပြန်တင်ပါ။")
                        elif float(acc_stake) <= 0 or float(acc_stake) > fresh_wallet["balance"]:
                            st.error("⚠️ လက်ကျန်ငွေ မလုံလောက်ပါ။ KPay / Wave မှ ငွေအရင်ဖြည့်ပါ။")
                        else:
                            store["slips"].append({
                                "slip_id": f"ACC-{int(datetime.now().timestamp() * 1000)}",
                                "user_id": current_user["id"],
                                "username": current_user["username"],
                                "user_name": current_user.get("full_name") or current_user["username"],
                                "bet_mode": "ACCUMULATOR",
                                "legs": list(st.session_state.acc_cart),
                                "stake": float(acc_stake),
                                "picked_at": datetime.now(MMT_TZ).isoformat(),
                            })
                            save_store(store)
                            st.session_state.acc_cart = []
                            st.success("မောင်းစလစ် (Accumulator Slip) သိမ်းဆည်းပြီးပါပြီ။")
                            st.rerun()
                    if col_a2.form_submit_button("🗑️ မောင်းခြင်းတောင်း ရှင်းမည်", use_container_width=True):
                        st.session_state.acc_cart = []
                        st.rerun()

    col_f1, col_f2, col_f3 = st.columns([2, 1.5, 1])
    with col_f1:
        selected_league = st.selectbox(
            "လိဂ်ရွေးချယ်ရန်",
            list(LEAGUES.keys()),
            format_func=lambda k: LEAGUES[k] if k in ("ALL", "OTHER") else f"{k} — {LEAGUES[k]}",
        )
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

    now_mmt = datetime.now(MMT_TZ)
    today_key = now_mmt.strftime("%Y-%m-%d")
    tomorrow_key = (now_mmt + timedelta(days=1)).strftime("%Y-%m-%d")

    filtered = []
    for m in all_matches:
        code = (m.get("competition", {}).get("code") or "OTHER").upper()
        if code not in LEAGUES:
            code = "OTHER"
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
            is_custom_match = mid.startswith("custom-")
            odds = store["odds"].get(mid)
            _, date_lbl, time_lbl = to_mmt(m["utcDate"])
            home = m["homeTeam"].get("shortName") or m["homeTeam"]["name"]
            away = m["awayTeam"].get("shortName") or m["awayTeam"]["name"]
            comp_name = m.get("competition", {}).get("name", "Football")
            score_pair = get_match_score(m, mid, store.get("results", {}))
            finished = is_match_finished(m, mid, store.get("results", {}))
            live_started = is_match_live_or_started(m)
            bet_closed, closed_reason = is_betting_closed(m, mid, store.get("results", {}), BET_CUTOFF_MINUTES)

            with st.container(border=True):
                c_top1, c_top2 = st.columns([3, 2])
                c_top1.markdown(f"**{comp_name}**")
                c_top2.markdown(
                    f'<div class="match-time" style="text-align:right;">{date_lbl} • {time_lbl} MMT</div>',
                    unsafe_allow_html=True,
                )

                c_h, c_vs, c_a = st.columns([5, 1, 5])
                fav_home = " ⭐" if (not bet_closed and odds and odds.get("favorite") == "HOME") else ""
                fav_away = " ⭐" if (not bet_closed and odds and odds.get("favorite") == "AWAY") else ""
                c_h.markdown(f'<div class="team-name team-name-home">{html.escape(home)}{fav_home}</div>', unsafe_allow_html=True)
                if score_pair is not None:
                    c_vs.markdown(f'<div class="vs-text"><b>{score_pair[0]} : {score_pair[1]}</b></div>', unsafe_allow_html=True)
                else:
                    c_vs.markdown('<div class="vs-text">VS</div>', unsafe_allow_html=True)
                c_a.markdown(f'<div class="team-name team-name-away">{html.escape(away)}{fav_away}</div>', unsafe_allow_html=True)

                render_match_status_or_odds(odds, score_pair, finished, live_started)

                if not st.session_state.is_admin:
                    if bet_closed:
                        st.caption(closed_reason)
                    elif not current_user:
                        st.caption("🔐 လောင်းရန် Sidebar မှ User Login / Register အရင်ဝင်ပါ။")
                    elif not odds or (not odds.get("body") and not odds.get("total")):
                        st.caption("⏳ Admin မှ ကြေးမထည့်ရသေးပါ။")
                    else:
                        with st.expander("🎯 Single Bet / မောင်း (Accumulator) ရွေးချယ်ရန်"):
                            available_markets = []
                            if odds.get("body"):
                                available_markets.append("BODY")
                            if odds.get("total"):
                                available_markets.append("OVER_UNDER")

                            pick_type = st.radio(
                                "ဘော်ဒီ သို့မဟုတ် Over/Under (တစ်ပွဲလျှင် တစ်ခုသာ ရွေးခွင့်ရှိသည်)",
                                available_markets,
                                key=f"ptype_{mid}",
                                format_func=lambda x: f"ဘော်ဒီ ({odds.get('body')})" if x == "BODY" else f"Over / Under ({odds.get('total')})",
                                horizontal=True,
                            )

                            if pick_type == "BODY":
                                p_col1, p_col2 = st.columns([3, 2])
                                with p_col1:
                                    pick_side = st.radio(
                                        "အသင်းရွေးချယ်ရန်",
                                        ["HOME", "AWAY"],
                                        key=f"pside_{mid}",
                                        format_func=lambda x: f"🏠 {home}{fav_home}" if x == "HOME" else f"✈️ {away}{fav_away}",
                                        horizontal=True,
                                    )
                                with p_col2:
                                    st.write("")
                                    st.caption("⭐ စတားပြထားသော အသင်းသည် အပေါ်ကြေးဖြစ်သည်")
                                fixed_line = odds.get("body", "")
                            else:
                                pick_side = st.radio(
                                    "Over / Under ရွေးချယ်ရန်",
                                    ["OVER", "UNDER"],
                                    key=f"pside_{mid}",
                                    format_func=lambda x: "⬆️ ဂိုးပေါ် (OVER)" if x == "OVER" else "⬇️ ဂိုးအောက် (UNDER)",
                                    horizontal=True,
                                )
                                fixed_line = odds.get("total", "")

                            leg_payload = {
                                "match_id": mid,
                                "home": home,
                                "away": away,
                                "utcDate": m["utcDate"],
                                "competition": comp_name,
                                "favorite": odds.get("favorite", "HOME"),
                                "pick_type": pick_type,
                                "pick_side": pick_side,
                                "line_value": fixed_line,
                            }

                            b_col1, b_col2 = st.columns(2)
                            with b_col1:
                                single_stake = st.number_input(
                                    "Single Bet ထည့်ငွေ",
                                    min_value=100,
                                    step=100,
                                    value=1000,
                                    key=f"sstake_{mid}",
                                )
                                st.caption(f"အပြည့်နိုင်လျှင် ရမည့်ငွေ: **{single_stake * 2:,.0f}**")
                                if st.button("1️⃣ Single Bet တင်မည်", key=f"btn_single_{mid}", use_container_width=True):
                                    now_closed, now_reason = is_betting_closed(m, mid, store.get("results", {}), BET_CUTOFF_MINUTES)
                                    fresh_wallet = get_user_wallet_summary(store, current_user, matches_lookup)
                                    if now_closed:
                                        st.error(now_reason)
                                    elif float(single_stake) <= 0 or float(single_stake) > fresh_wallet["balance"]:
                                        st.error("⚠️ လက်ကျန်ငွေ မလုံလောက်ပါ။ KPay / Wave မှ ငွေအရင်ဖြည့်ပါ။")
                                    else:
                                        store["slips"].append({
                                            "slip_id": f"SGL-{int(datetime.now().timestamp() * 1000)}",
                                            "user_id": current_user["id"],
                                            "username": current_user["username"],
                                            "user_name": current_user.get("full_name") or current_user["username"],
                                            "bet_mode": "SINGLE",
                                            "legs": [leg_payload],
                                            "stake": float(single_stake),
                                            "picked_at": datetime.now(MMT_TZ).isoformat(),
                                        })
                                        save_store(store)
                                        st.success("Single Bet စလစ် ထည့်ပြီးပါပြီ။")
                                        st.rerun()

                            with b_col2:
                                in_cart = any(x["match_id"] == mid for x in st.session_state.acc_cart)
                                acc_btn_lbl = "🔄 မောင်းထဲ ပြင်ထည့်မည်" if in_cart else "➕ မောင်းစလစ်ထဲ ပေါင်းမည်"
                                st.write("")
                                st.write("")
                                if st.button(acc_btn_lbl, key=f"btn_acc_{mid}", use_container_width=True):
                                    now_closed, now_reason = is_betting_closed(m, mid, store.get("results", {}), BET_CUTOFF_MINUTES)
                                    if now_closed:
                                        st.error(now_reason)
                                    else:
                                        st.session_state.acc_cart = [
                                            x for x in st.session_state.acc_cart if x["match_id"] != mid
                                        ] + [leg_payload]
                                        st.toast(f"{home} vs {away} ကို မောင်းစလစ်ထဲ ထည့်ပြီးပါပြီ။")
                                        st.rerun()

                with st.expander("📋 ကြေး / ရလဒ် ကူးယူရန် (Viber / Telegram)"):
                    st.code(format_share_text(m, odds, score_pair), language="text")

                if st.session_state.is_admin:
                    exp_title = "✏️ ကြေးပြင်မည် & ပွဲရလဒ် (Score) ထည့်မည်" if is_custom_match else "✏️ ကြေးပြင်မည်"
                    with st.expander(exp_title):
                        with st.form(f"edit_odds_{mid}"):
                            fav_val = st.selectbox(
                                "အပေါ်ကြေး",
                                ["HOME", "AWAY", "EVEN"],
                                index=["HOME", "AWAY", "EVEN"].index(odds.get("favorite", "HOME")) if odds else 0,
                            )
                            b_col, t_col = st.columns(2)
                            body_val = b_col.text_input("ဘော်ဒီကြေး (ဥပမာ 1+80, =30)", value=odds.get("body", "") if odds else "")
                            total_val = t_col.text_input("Over / Under ကြေး (ဥပမာ 3-20)", value=odds.get("total", "") if odds else "")
                            note_val = st.text_input("သုံးသပ်ချက်", value=odds.get("note", "") if odds else "")

                            r_chk = False
                            h_score_val = 0
                            a_score_val = 0
                            if is_custom_match:
                                st.markdown("**⚽ ပွဲရလဒ် (Score) ထည့်သွင်းရန် (အသစ်ထည့်သော ပွဲအတွက်သာ)**")
                                r_chk = st.checkbox(
                                    "ပွဲပြီးဆုံးပါပြီ (ရလဒ် အတည်ပြုမည်)",
                                    value=(score_pair is not None),
                                )
                                sc1, sc2 = st.columns(2)
                                h_score_val = sc1.number_input(
                                    f"{home} ဂိုး",
                                    min_value=0,
                                    step=1,
                                    value=score_pair[0] if score_pair else 0,
                                )
                                a_score_val = sc2.number_input(
                                    f"{away} ဂိုး",
                                    min_value=0,
                                    step=1,
                                    value=score_pair[1] if score_pair else 0,
                                )

                            if st.form_submit_button("သိမ်းဆည်းမည်", use_container_width=True):
                                store["odds"][mid] = {
                                    "favorite": fav_val,
                                    "body": body_val.strip(),
                                    "total": total_val.strip(),
                                    "note": note_val.strip(),
                                }
                                if is_custom_match:
                                    store.setdefault("results", {})
                                    if r_chk:
                                        store["results"][mid] = {
                                            "home": int(h_score_val),
                                            "away": int(a_score_val),
                                        }
                                    else:
                                        store["results"].pop(mid, None)
                                save_store(store)
                                st.rerun()

                    if is_custom_match and st.button("🗑️ ပွဲဖျက်မည်", key=f"del_{mid}"):
                        store["custom_matches"] = [x for x in store["custom_matches"] if str(x["id"]) != mid]
                        store["odds"].pop(mid, None)
                        store.get("results", {}).pop(mid, None)
                        save_store(store)
                        st.rerun()

# ---------- Tab 2: Bet Slips ----------
if not st.session_state.is_admin:
    with tab2:
        st.subheader("🎫 ကျွန်ုပ်၏ Bet Slip & Print")
        if not current_user:
            st.info("ကိုယ်ပိုင် Bet Slip ကြည့်ရန်နှင့် Print ထုတ်ရန် Sidebar မှ User Login / Register ဝင်ပါ။")
        else:
            my_slips = [
                s for s in store.get("slips", [])
                if (s.get("user_id") == current_user["id"] or s.get("username") == current_user["username"])
                and s.get("legs")
            ]
            my_slips.sort(key=lambda x: x["picked_at"], reverse=True)

            single_evaluated = [
                (s, evaluate_slip(s, matches_lookup, store.get("results", {})))
                for s in my_slips if s.get("bet_mode") != "ACCUMULATOR"
            ]
            acc_evaluated = [
                (s, evaluate_slip(s, matches_lookup, store.get("results", {})))
                for s in my_slips if s.get("bet_mode") == "ACCUMULATOR"
            ]

            if not single_evaluated and not acc_evaluated:
                st.info("သင့်တွင် ရွေးချယ်ထားသော Bet Slip မရှိသေးပါ။")
            else:
                st.markdown("### 1️⃣ Single Bet Slip Print (တစ်ပွဲချင်းစီ)")
                if not single_evaluated:
                    st.caption("Single Bet စလစ် မရှိသေးပါ။")
                else:
                    for idx, (raw_s, ev) in enumerate(single_evaluated, start=1):
                        lg = ev["legs"][0]
                        title_txt = f"Single Bet #{idx} — {format_matchup_plain(lg)}"
                        components.html(
                            build_individual_slip_html(current_user, raw_s, ev, title_txt),
                            height=300,
                            scrolling=True,
                        )
                        if not ev["is_finished"] and st.button(
                            f"🗑️ Single Bet #{idx} ဖျက်မည်",
                            key=f"u_del_sgl_{raw_s.get('slip_id', '')}_{raw_s['picked_at']}",
                        ):
                            store["slips"] = [
                                x for x in store["slips"]
                                if not (x.get("slip_id") == raw_s.get("slip_id") and x["picked_at"] == raw_s["picked_at"])
                            ]
                            save_store(store)
                            st.rerun()

                st.divider()

                st.markdown("### 2️⃣ မောင်း (Accumulator) Slip Print (တစ်တွဲချင်းစီ)")
                if not acc_evaluated:
                    st.caption("မောင်း (Accumulator) စလစ် မရှိသေးပါ။")
                else:
                    for idx, (raw_s, ev) in enumerate(acc_evaluated, start=1):
                        title_txt = f"မောင်း (Accumulator) #{idx} — {len(ev['legs'])} ပွဲမောင်း"
                        box_height = min(560, 265 + len(ev["legs"]) * 44)
                        components.html(
                            build_individual_slip_html(current_user, raw_s, ev, title_txt),
                            height=box_height,
                            scrolling=True,
                        )
                        if not ev["is_finished"] and st.button(
                            f"🗑️ မောင်း #{idx} ဖျက်မည်",
                            key=f"u_del_acc_{raw_s.get('slip_id', '')}_{raw_s['picked_at']}",
                        ):
                            store["slips"] = [
                                x for x in store["slips"]
                                if not (x.get("slip_id") == raw_s.get("slip_id") and x["picked_at"] == raw_s["picked_at"])
                            ]
                            save_store(store)
                            st.rerun()
else:
    with tab2:
        st.subheader("📋 အသုံးပြုသူများ၏ Single Bet & မောင်း စလစ်များ")
        slips = [s for s in store.get("slips", []) if s.get("legs")]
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
            for raw_s in sorted(shown_slips, key=lambda x: x["picked_at"], reverse=True):
                ev = evaluate_slip(raw_s, matches_lookup, store.get("results", {}))
                mode_lbl = "🎲 မောင်း (Accumulator)" if ev["bet_mode"] == "ACCUMULATOR" else "1️⃣ Single Bet"
                with st.container(border=True):
                    if ev["is_finished"]:
                        mult_str = f"{ev['final_mult']:g} ဆ" if ev["final_mult"] is not None else "-"
                        pay_str = f"{ev['payout']:,.0f}" if ev["payout"] is not None else "0"
                        st.markdown(
                            f"**{mode_lbl}** — `User: @{raw_s.get('username') or 'guest'}` | "
                            f"Stake: `{ev['stake']:,.0f}` | ရလဒ်ဆ: `{mult_str}` | ပြန်ရငွေ: `{pay_str}`"
                        )
                    else:
                        st.markdown(
                            f"**{mode_lbl}** — `User: @{raw_s.get('username') or 'guest'}` | "
                            f"Stake: `{ev['stake']:,.0f}` | အပြည့်နိုင်လျှင်ရမည်: `{ev['max_possible_payout']:,.0f}`"
                        )
                    for lg in ev["legs"]:
                        st.markdown(
                            f"- {format_matchup_plain(lg)} ({lg['score_txt']}) "
                            f"→ `{format_leg_summary(lg)}` ({lg['status_lbl']})"
                        )
                    picked = datetime.fromisoformat(raw_s["picked_at"]).astimezone(MMT_TZ).strftime("%Y-%m-%d %I:%M %p")
                    st.caption(f"တင်ချိန်: {picked}")
                    if st.button("🗑️ ဖျက်မည်", key=f"del_slip_{raw_s.get('slip_id', '')}_{raw_s['picked_at']}"):
                        store["slips"] = [
                            x for x in store["slips"]
                            if not (x.get("slip_id") == raw_s.get("slip_id") and x["picked_at"] == raw_s["picked_at"])
                        ]
                        save_store(store)
                        st.rerun()

# ---------- Tab 3: KPay / Wave Transactions (User & Admin) ----------
if not st.session_state.is_admin:
    with tab3:
        st.subheader("💳 KPay / Wave ငွေသွင်း - ငွေထုတ်")
        if not current_user:
            st.info("KPay / Wave ငွေသွင်း-ငွေထုတ် ပြုလုပ်ရန် Sidebar မှ User Login / Register ဝင်ပါ။")
        else:
            m1, m2, m3, m4 = st.columns(4)
            m1.metric("💰 လက်ကျန်ငွေ", f"{user_wallet['balance']:,.0f} ကျပ်")
            m2.metric("📥 အတည်ပြုပြီး ငွေသွင်း", f"{user_wallet['approved_deposit']:,.0f} ကျပ်")
            m3.metric("🏆 စုစုပေါင်း အနိုင်ရငွေ", f"{user_wallet['total_payout']:,.0f} ကျပ်")
            m4.metric("📤 ထုတ်ယူပြီးငွေ", f"{user_wallet['approved_withdraw']:,.0f} ကျပ်")

            st.info(
                f"📌 ငွေလွှဲရန် အကောင့် — **{PAYMENT_ACCOUNTS_TEXT}** | "
                f"အနည်းဆုံး ငွေသွင်း: **{MIN_DEPOSIT_MMK:,} ကျပ်** • အနည်းဆုံး ငွေထုတ်: **{MIN_WITHDRAW_MMK:,} ကျပ်**"
            )

            tx_col1, tx_col2 = st.columns(2)

            with tx_col1:
                with st.container(border=True):
                    st.markdown(f"### 📥 ငွေသွင်းရန် (အနည်းဆုံး {MIN_DEPOSIT_MMK:,} ကျပ်)")
                    with st.form("user_deposit_form", clear_on_submit=True):
                        dep_method = st.selectbox("ငွေပေးချေမှု စနစ်", ["KBZPay (KPay)", "WavePay"], key="dep_m")
                        dep_amount = st.number_input(
                            "ငွေသွင်းပမာဏ (ကျပ်)",
                            min_value=MIN_DEPOSIT_MMK,
                            step=1000,
                            value=MIN_DEPOSIT_MMK,
                            key="dep_a",
                        )
                        dep_sender_name = st.text_input("ငွေလွှဲသူ အကောင့်အမည်", placeholder="ဥပမာ - U Kyaw Kyaw")
                        dep_sender_phone = st.text_input("ငွေလွှဲသူ ဖုန်းနံပါတ်", value=current_user.get("phone", ""), placeholder="09xxxxxxxxx")
                        dep_ref = st.text_input("Transaction ID / ပြေစာနံပါတ် (နောက်ဆုံး ၆ လုံး)", placeholder="ဥပမာ - 123456")
                        dep_note = st.text_input("မှတ်ချက် (Optional)")
                        if st.form_submit_button("✅ ငွေသွင်းစာရင်း တင်မည်", use_container_width=True):
                            clean_ref = re.sub(r"\s+", "", dep_ref or "")
                            if float(dep_amount) < MIN_DEPOSIT_MMK:
                                st.error(f"⚠️ ငွေသွင်းပမာဏသည် အနည်းဆုံး {MIN_DEPOSIT_MMK:,} ကျပ် ရှိရပါမည်။")
                            elif not dep_sender_name.strip() or len(clean_ref) < 4:
                                st.error("ငွေလွှဲသူ အမည် နှင့် Transaction ID နံပါတ် (အနည်းဆုံး ၄ လုံး) မှန်ကန်စွာ ထည့်သွင်းပါ။")
                            elif dep_sender_phone.strip() and not is_valid_mm_phone(dep_sender_phone):
                                st.error("ဖုန်းနံပါတ် ပုံစံ မမှန်ကန်ပါ။")
                            elif is_duplicate_deposit_ref(store, dep_method, clean_ref):
                                st.error("⚠️ ဤ Transaction ID (Ref No.) ဖြင့် ငွေသွင်းစာရင်း တင်ထားပြီးသား ဖြစ်ပါသည်။")
                            else:
                                store.setdefault("transactions", []).append({
                                    "tx_id": f"DEP-{int(datetime.now().timestamp() * 1000)}",
                                    "user_id": current_user["id"],
                                    "username": current_user["username"],
                                    "user_name": current_user.get("full_name") or current_user["username"],
                                    "tx_type": "DEPOSIT",
                                    "method": dep_method,
                                    "amount": float(dep_amount),
                                    "account_name": dep_sender_name.strip()[:60],
                                    "account_phone": dep_sender_phone.strip()[:20],
                                    "ref_no": clean_ref[:40],
                                    "note": dep_note.strip()[:120],
                                    "status": "PENDING",
                                    "created_at": datetime.now(MMT_TZ).isoformat(),
                                    "updated_at": None,
                                })
                                save_store(store)
                                st.success("ငွေသွင်းစာရင်း တင်ပြီးပါပြီ။ Admin စစ်ဆေးအတည်ပြုပြီးပါက လက်ကျန်ငွေထဲ ရောက်ရှိပါမည်။")
                                st.rerun()

            with tx_col2:
                with st.container(border=True):
                    st.markdown(f"### 📤 ငွေထုတ်ရန် (အနည်းဆုံး {MIN_WITHDRAW_MMK:,} ကျပ်)")
                    with st.form("user_withdraw_form", clear_on_submit=True):
                        wd_method = st.selectbox("လက်ခံမည့် အကောင့်အမျိုးအစား", ["KBZPay (KPay)", "WavePay"], key="wd_m")
                        wd_amount = st.number_input(
                            "ငွေထုတ်ပမာဏ (ကျပ်)",
                            min_value=MIN_WITHDRAW_MMK,
                            step=1000,
                            value=MIN_WITHDRAW_MMK,
                            key="wd_a",
                        )
                        wd_acc_name = st.text_input("လက်ခံမည့် အကောင့်အမည်", value=current_user.get("full_name", ""))
                        wd_acc_phone = st.text_input("လက်ခံမည့် ဖုန်းနံပါတ်", value=current_user.get("phone", ""), placeholder="09xxxxxxxxx")
                        wd_note = st.text_input("မှတ်ချက် (Optional)", key="wd_n")
                        if st.form_submit_button("💸 ငွေထုတ်ရန် တောင်းဆိုမည်", use_container_width=True):
                            fresh_w = get_user_wallet_summary(store, current_user, matches_lookup)
                            if float(wd_amount) < MIN_WITHDRAW_MMK:
                                st.error(f"⚠️ ငွေထုတ်ပမာဏသည် အနည်းဆုံး {MIN_WITHDRAW_MMK:,} ကျပ် ရှိရပါမည်။")
                            elif float(wd_amount) > fresh_w["balance"]:
                                st.error(f"⚠️ လက်ကျန်ငွေ ({fresh_w['balance']:,.0f} ကျပ်) ထက် ပိုထုတ်၍ မရပါ။")
                            elif not wd_acc_name.strip() or not is_valid_mm_phone(wd_acc_phone):
                                st.error("လက်ခံမည့် အကောင့်အမည် နှင့် မှန်ကန်သော ဖုန်းနံပါတ် ထည့်သွင်းပါ။")
                            else:
                                store.setdefault("transactions", []).append({
                                    "tx_id": f"WDR-{int(datetime.now().timestamp() * 1000)}",
                                    "user_id": current_user["id"],
                                    "username": current_user["username"],
                                    "user_name": current_user.get("full_name") or current_user["username"],
                                    "tx_type": "WITHDRAW",
                                    "method": wd_method,
                                    "amount": float(wd_amount),
                                    "account_name": wd_acc_name.strip()[:60],
                                    "account_phone": wd_acc_phone.strip()[:20],
                                    "ref_no": "-",
                                    "note": wd_note.strip()[:120],
                                    "status": "PENDING",
                                    "created_at": datetime.now(MMT_TZ).isoformat(),
                                    "updated_at": None,
                                })
                                save_store(store)
                                st.success("ငွေထုတ်တောင်းဆိုမှု တင်ပြီးပါပြီ။ Admin မှ အမြန်ဆုံး လွှဲပေးပါမည်။")
                                st.rerun()

            st.divider()
            st.markdown("### 📜 ကျွန်ုပ်၏ KPay / Wave ငွေစာရင်း မှတ်တမ်း")
            my_txs = [
                t for t in store.get("transactions", [])
                if isinstance(t, dict) and (t.get("user_id") == current_user["id"] or t.get("username") == current_user["username"])
            ]
            my_txs.sort(key=lambda x: x.get("created_at", ""), reverse=True)

            if not my_txs:
                st.info("ငွေသွင်း / ငွေထုတ် မှတ်တမ်း မရှိသေးပါ။")
            else:
                for tx in my_txs:
                    t_type_lbl = "📥 ငွေသွင်း (Deposit)" if tx.get("tx_type") == "DEPOSIT" else "📤 ငွေထုတ် (Withdraw)"
                    st_val = tx.get("status", "PENDING")
                    status_badge = {
                        "PENDING": "⏳ စောင့်ဆိုင်းဆဲ (Pending)",
                        "APPROVED": "✅ အတည်ပြုပြီး (Approved)",
                        "REJECTED": "❌ ငြင်းပယ်ခံရ (Rejected)",
                    }.get(st_val, st_val)
                    created_str = datetime.fromisoformat(tx["created_at"]).astimezone(MMT_TZ).strftime("%Y-%m-%d %I:%M %p")

                    with st.container(border=True):
                        c_t1, c_t2 = st.columns([3, 2])
                        c_t1.markdown(f"**{t_type_lbl}** — `{tx.get('method')}` • **{tx.get('amount', 0):,.0f} ကျပ်**")
                        c_t2.markdown(f"<div style='text-align:right;'><strong>{status_badge}</strong></div>", unsafe_allow_html=True)
                        st.caption(
                            f"ID: `{tx.get('tx_id')}` | အကောင့်: {tx.get('account_name')} ({tx.get('account_phone')}) | "
                            f"Ref: `{tx.get('ref_no')}` | အချိန်: {created_str}"
                        )
                        if tx.get("note"):
                            st.caption(f"📝 မှတ်ချက်: {tx['note']}")
else:
    with tab3:
        st.subheader("💳 User KPay / Wave Transaction များ စီမံရန်")
        all_txs = [t for t in store.get("transactions", []) if isinstance(t, dict)]

        with st.expander("➕ Admin မှ User ထံ ငွေတိုက်ရိုက် ထည့်ပေးရန် / နုတ်ယူရန်"):
            users_list = store.get("users", [])
            if not users_list:
                st.caption("User မရှိသေးပါ။")
            else:
                with st.form("admin_manual_tx_form", clear_on_submit=True):
                    target_uname = st.selectbox("User ရွေးချယ်ရန်", [u["username"] for u in users_list])
                    adj_type = st.selectbox("အမျိုးအစား", ["DEPOSIT", "WITHDRAW"], format_func=lambda x: "📥 ငွေထည့်ပေးမည် (Deposit)" if x == "DEPOSIT" else "📤 ငွေနုတ်ယူမည် (Withdraw)")
                    adj_method = st.selectbox("စနစ်", ["KBZPay (KPay)", "WavePay", "Admin Bonus/Adjust"])
                    adj_amount = st.number_input("ပမာဏ (ကျပ်)", min_value=100, step=500, value=5000)
                    adj_note = st.text_input("အကြောင်းအရာ / မှတ်ချက်", value="Admin မှ တိုက်ရိုက်ထည့်ပေးသည်")
                    if st.form_submit_button("အတည်ပြု ထည့်သွင်းမည်", use_container_width=True):
                        target_u = next((u for u in users_list if u["username"] == target_uname), None)
                        if target_u:
                            now_iso = datetime.now(MMT_TZ).isoformat()
                            store.setdefault("transactions", []).append({
                                "tx_id": f"ADM-{int(datetime.now().timestamp() * 1000)}",
                                "user_id": target_u["id"],
                                "username": target_u["username"],
                                "user_name": target_u.get("full_name") or target_u["username"],
                                "tx_type": adj_type,
                                "method": adj_method,
                                "amount": float(adj_amount),
                                "account_name": "Admin",
                                "account_phone": "-",
                                "ref_no": "ADMIN-DIRECT",
                                "note": adj_note.strip()[:120],
                                "status": "APPROVED",
                                "created_at": now_iso,
                                "updated_at": now_iso,
                            })
                            save_store(store)
                            st.success(f"@{target_uname} အတွက် စာရင်းထည့်သွင်းပြီးပါပြီ။")
                            st.rerun()

        if not all_txs:
            st.info("KPay / Wave Transaction မရှိသေးပါ။")
        else:
            f_col1, f_col2 = st.columns(2)
            status_filter = f_col1.selectbox(
                "အခြေအနေ စစ်ထုတ်ရန်",
                ["PENDING", "ALL", "APPROVED", "REJECTED"],
                format_func=lambda x: {
                    "PENDING": "⏳ စောင့်ဆိုင်းဆဲ (Pending)",
                    "ALL": "အားလုံး",
                    "APPROVED": "✅ အတည်ပြုပြီး",
                    "REJECTED": "❌ ငြင်းပယ်ပြီး",
                }[x],
            )
            type_filter = f_col2.selectbox(
                "အမျိုးအစား စစ်ထုတ်ရန်",
                ["ALL", "DEPOSIT", "WITHDRAW"],
                format_func=lambda x: {"ALL": "ငွေသွင်း + ငွေထုတ်", "DEPOSIT": "📥 ငွေသွင်းသာ", "WITHDRAW": "📤 ငွေထုတ်သာ"}[x],
            )

            filtered_txs = [
                t for t in all_txs
                if (status_filter == "ALL" or t.get("status") == status_filter)
                and (type_filter == "ALL" or t.get("tx_type") == type_filter)
            ]
            filtered_txs.sort(key=lambda x: x.get("created_at", ""), reverse=True)

            if not filtered_txs:
                st.caption("ရွေးချယ်ထားသော စစ်ထုတ်မှုအတွက် စာရင်းမရှိပါ။")
            else:
                for tx in filtered_txs:
                    tx_id = tx.get("tx_id")
                    t_type_lbl = "📥 ငွေသွင်း (DEPOSIT)" if tx.get("tx_type") == "DEPOSIT" else "📤 ငွေထုတ် (WITHDRAW)"
                    st_val = tx.get("status", "PENDING")
                    created_str = datetime.fromisoformat(tx["created_at"]).astimezone(MMT_TZ).strftime("%Y-%m-%d %I:%M %p")

                    with st.container(border=True):
                        c1, c2 = st.columns([3, 2])
                        c1.markdown(
                            f"**{t_type_lbl}** — `@{tx.get('username')}` | "
                            f"`{tx.get('method')}` | **{tx.get('amount', 0):,.0f} ကျပ်**"
                        )
                        c2.markdown(f"<div style='text-align:right;'>Status: <code>{st_val}</code></div>", unsafe_allow_html=True)
                        st.caption(
                            f"Tx ID: `{tx_id}` | အကောင့်: {tx.get('account_name')} ({tx.get('account_phone')}) | "
                            f"Ref/ပြေစာ: `{tx.get('ref_no')}` | အချိန်: {created_str}"
                        )
                        if tx.get("note"):
                            st.caption(f"📝 မှတ်ချက်: {tx['note']}")

                        if st_val == "PENDING":
                            b1, b2 = st.columns(2)
                            if b1.button("✅ အတည်ပြုမည် (Approve)", key=f"app_tx_{tx_id}", use_container_width=True):
                                for item in store["transactions"]:
                                    if item.get("tx_id") == tx_id and item.get("status") == "PENDING":
                                        item["status"] = "APPROVED"
                                        item["updated_at"] = datetime.now(MMT_TZ).isoformat()
                                save_store(store)
                                st.rerun()
                            if b2.button("❌ ငြင်းပယ်မည် (Reject)", key=f"rej_tx_{tx_id}", use_container_width=True):
                                for item in store["transactions"]:
                                    if item.get("tx_id") == tx_id and item.get("status") == "PENDING":
                                        item["status"] = "REJECTED"
                                        item["updated_at"] = datetime.now(MMT_TZ).isoformat()
                                save_store(store)
                                st.rerun()
                        else:
                            st.caption(f"🔒 အခြေအနေ အတည်ပြုပြီးဖြစ်၍ ပြင်ဆင်၍ မရပါ ({tx.get('updated_at') or '-'})")

# ---------- Tab 4: Admin User Data Management ----------
if st.session_state.is_admin and tab4 is not None:
    with tab4:
        st.subheader("👥 User Data စီမံခန့်ခွဲခြင်း")
        users = store.get("users", [])

        with st.expander("➕ Admin မှ User အသစ် တိုက်ရိုက်ထည့်ရန်"):
            with st.form("admin_add_user_form", clear_on_submit=True):
                au_name = st.text_input("အမည်")
                au_user = st.text_input("Username")
                au_phone = st.text_input("ဖုန်းနံပါတ်")
                au_pass = st.text_input("Password (အနည်းဆုံး ၆ လုံး)", type="password")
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
                w_info = get_user_wallet_summary(store, u, matches_lookup)
                u_slips = [
                    s for s in store.get("slips", [])
                    if (s.get("user_id") == uid or s.get("username") == uname) and s.get("legs")
                ]
                status = u.get("status", "active")

                with st.container(border=True):
                    c1, c2 = st.columns([3, 2])
                    c1.markdown(f"**{u.get('full_name') or uname}** (`@{uname}`)")
                    c1.caption(
                        f"📞 {u.get('phone') or '-'} • စလစ်: {len(u_slips)} စောင် • "
                        f"ငွေသွင်း: {w_info['approved_deposit']:,.0f} • လက်ကျန်ငွေ: {w_info['balance']:,.0f} ကျပ်"
                    )
                    c2.markdown(f"**Status:** `{'ACTIVE' if status == 'active' else 'SUSPENDED'}`")

                    act1, act2, act3 = st.columns(3)
                    toggle_label = "⛔ ပိတ်မည်" if status == "active" else "✅ ပြန်ဖွင့်မည်"
                    if act1.button(toggle_label, key=f"tog_usr_{uid}", use_container_width=True):
                        store["users"][idx]["status"] = "suspended" if status == "active" else "active"
                        save_store(store)
                        st.rerun()

                    with act2.popover("🔑 Reset Pass"):
                        new_pw = st.text_input("Password အသစ် (၆ လုံးအထက်)", key=f"npw_{uid}", type="password")
                        if st.button("ပြောင်းမည်", key=f"save_pw_{uid}"):
                            if len(new_pw.strip()) >= 6:
                                salt, pwhash = hash_secret_pbkdf2(new_pw.strip())
                                store["users"][idx]["hash_algo"] = "pbkdf2_sha256"
                                store["users"][idx]["salt"] = salt
                                store["users"][idx]["password_hash"] = pwhash
                                save_store(store)
                                st.success("Password ပြောင်းပြီးပါပြီ။")
                            else:
                                st.error("အနည်းဆုံး ၆ လုံး ထည့်ပါ။")

                    if act3.button("🗑️ User ဖျက်မည်", key=f"del_usr_{uid}", use_container_width=True):
                        store["users"] = [x for x in store["users"] if x["id"] != uid]
                        store["slips"] = [s for s in store["slips"] if s.get("user_id") != uid and s.get("username") != uname]
                        store["transactions"] = [t for t in store["transactions"] if t.get("user_id") != uid and t.get("username") != uname]
                        save_store(store)
                        st.rerun()
