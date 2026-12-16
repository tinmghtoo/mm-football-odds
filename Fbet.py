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
    .agent-banner {
        background: linear-gradient(135deg, #065f46 0%, #047857 100%);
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
ADMIN_PAYMENT_ACCOUNTS_TEXT = "KPay / WavePay: 09955015901 (TMH)"
PBKDF2_ITERATIONS = 120_000
SESSION_TIMEOUT_SEC = 7200
BET_CUTOFF_MINUTES = 10
MIN_DEPOSIT_MMK = 5000
MIN_WITHDRAW_MMK = 10000
USER_SLIP_HISTORY_LIMIT = 200
ADMIN_SLIP_HISTORY_LIMIT = 200
MAX_ACC_LEGS = 12
SINGLE_WIN_FEE_RATE = 0.05       # Single နိုင်လျှင် 5% ဖြတ်ယူမည် (Admin သို့သာ ရောက်မည်)
ACC_WIN_FEE_RATE = 0.15          # မောင်းနိုင်လျှင် 15% ဖြတ်ယူမည် (Admin သို့သာ ရောက်မည်)
AGENT_DEPOSIT_BONUS_RATE = 0.40  # Admin ထံ Agent ငွေသွင်းလျှင် 40% ပိုရမည်
AGENT_WITHDRAW_DEDUCT_RATE = 0.40  # Admin ထံမှ Agent ငွေထုတ်လျှင် 40% နုတ်မည်
ACTION_COOLDOWN_SEC = 2.0
WEAK_SECRETS = {
    "1234", "0000", "1111", "2222", "3333", "4444", "5555",
    "6666", "7777", "8888", "9999", "12345", "123456", "1234567",
    "12345678", "password", "admin", "admin123", "qwerty", "abc123",
}
ALLOWED_ACCOUNT_STATUSES = {"active", "suspended"}
ALLOWED_TX_STATUSES = {"PENDING", "APPROVED", "REJECTED"}
ALLOWED_TX_TYPES = {"DEPOSIT", "WITHDRAW"}
ALLOWED_BET_MODES = {"SINGLE", "ACCUMULATOR"}
ALLOWED_FAVORITES = {"HOME", "AWAY", "EVEN"}
FINISHED_MATCH_STATUSES = {"FINISHED", "FT", "AWARDED"}
ARCHIVE_RETENTION_DAYS = 45

def archive_custom_match_result(store: dict, match_obj: dict, home_score: int, away_score: int) -> None:
    """Keep custom match details and final score in store so slips/results stay intact past date changes or match deletion."""
    if not isinstance(match_obj, dict) or match_obj.get("id") is None:
        return
    mid = str(match_obj["id"])
    h_val = int(home_score)
    a_val = int(away_score)

    store.setdefault("results", {})[mid] = {"home": h_val, "away": a_val}
    archived_custom = store.setdefault("archived_custom_matches", {})
    archived_custom[mid] = {
        "id": mid,
        "competition": {
            "code": (match_obj.get("competition") or {}).get("code") or "OTHER",
            "name": (match_obj.get("competition") or {}).get("name") or "Custom Match",
        },
        "utcDate": match_obj.get("utcDate"),
        "status": "FINISHED",
        "homeTeam": {
            "name": (match_obj.get("homeTeam") or {}).get("name") or "Home",
            "shortName": (match_obj.get("homeTeam") or {}).get("shortName") or (match_obj.get("homeTeam") or {}).get("name") or "Home",
        },
        "awayTeam": {
            "name": (match_obj.get("awayTeam") or {}).get("name") or "Away",
            "shortName": (match_obj.get("awayTeam") or {}).get("shortName") or (match_obj.get("awayTeam") or {}).get("name") or "Away",
        },
        "score": {"fullTime": {"home": h_val, "away": a_val}},
    }
    
def archive_api_results_for_slips(store: dict, matches: list[dict]) -> bool:
    """Persist finished API match scores and compact match info in store for slip settlement."""
    if not isinstance(matches, list) or not matches:
        return False
    if st.session_state.get("store_read_only"):
        return False

    results_map = store.setdefault("results", {})
    archived = store.setdefault("archived_api_matches", {})
    changed = False

    for m in matches:
        if not isinstance(m, dict) or m.get("id") is None:
            continue
        mid = str(m["id"])
        status_val = str(m.get("status") or "").upper()
        ft = (m.get("score") or {}).get("fullTime") or {}
        h_score = ft.get("home")
        a_score = ft.get("away")

        if status_val in FINISHED_MATCH_STATUSES and h_score is not None and a_score is not None:
            score_obj = {"home": int(h_score), "away": int(a_score)}
            if results_map.get(mid) != score_obj:
                results_map[mid] = score_obj
                changed = True

            compact_info = {
                "id": mid,
                "competition": {
                    "code": (m.get("competition") or {}).get("code"),
                    "name": (m.get("competition") or {}).get("name"),
                },
                "utcDate": m.get("utcDate"),
                "status": status_val,
                "homeTeam": {
                    "name": (m.get("homeTeam") or {}).get("name"),
                    "shortName": (m.get("homeTeam") or {}).get("shortName"),
                },
                "awayTeam": {
                    "name": (m.get("awayTeam") or {}).get("name"),
                    "shortName": (m.get("awayTeam") or {}).get("shortName"),
                },
                "score": {"fullTime": {"home": int(h_score), "away": int(a_score)}},
            }
            if archived.get(mid) != compact_info:
                archived[mid] = compact_info
                changed = True

    # ရက်အလွန်ကြာသွားသော archive မှတ်တမ်းဟောင်းများကို ရှင်းလင်းရန်
    cutoff_dt = datetime.now(timezone.utc) - timedelta(days=ARCHIVE_RETENTION_DAYS)
    stale_ids = []
    for k, item in archived.items():
        if not isinstance(item, dict):
            stale_ids.append(k)
            continue
        utc_raw = item.get("utcDate")
        if utc_raw:
            try:
                m_dt = datetime.fromisoformat(str(utc_raw).replace("Z", "+00:00"))
                if m_dt < cutoff_dt:
                    stale_ids.append(k)
            except Exception:
                pass

    for k in stale_ids:
        archived.pop(k, None)
        changed = True

    if changed:
        save_store(store)
    return changed

def sync_api_matches_to_store(store: dict, matches: list[dict]) -> bool:
    """API matches and finished scores are archived in Google Sheet store so they persist past date changes."""
    if not isinstance(matches, list) or not matches:
        return False
    if st.session_state.get("store_read_only"):
        return False

    archive = store.setdefault("api_matches_archive", {})
    results_map = store.setdefault("results", {})
    changed = False

    for m in matches:
        if not isinstance(m, dict) or m.get("id") is None:
            continue
        mid = str(m["id"])
        status_val = str(m.get("status") or "").upper()
        ft = (m.get("score") or {}).get("fullTime") or {}
        h_score = ft.get("home")
        a_score = ft.get("away")

        compact_match = {
            "id": mid,
            "competition": {
                "code": (m.get("competition") or {}).get("code"),
                "name": (m.get("competition") or {}).get("name"),
            },
            "utcDate": m.get("utcDate"),
            "status": status_val,
            "homeTeam": {
                "name": (m.get("homeTeam") or {}).get("name"),
                "shortName": (m.get("homeTeam") or {}).get("shortName"),
            },
            "awayTeam": {
                "name": (m.get("awayTeam") or {}).get("name"),
                "shortName": (m.get("awayTeam") or {}).get("shortName"),
            },
            "score": {"fullTime": {"home": h_score, "away": a_score}},
        }

        prev = archive.get(mid)
        if prev != compact_match:
            archive[mid] = compact_match
            changed = True

        # ပွဲပြီးသွားပြီး ဂိုးရလဒ်ပါလျှင် results map ထဲတွင်ပါ သိမ်းထားမည်
        if status_val in FINISHED_STATUSES and h_score is not None and a_score is not None:
            new_res = {"home": int(h_score), "away": int(a_score)}
            if results_map.get(mid) != new_res:
                results_map[mid] = new_res
                changed = True

    if changed:
        save_store(store)
    return changed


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
                loaded_slips = data.get("slips", [])
                loaded_ledger = data.get("bet_ledger", [])
                if not loaded_ledger and loaded_slips:
                    loaded_ledger = [
                        {
                            "slip_id": s.get("slip_id"),
                            "user_id": s.get("user_id"),
                            "username": s.get("username"),
                            "agent_id": s.get("agent_id"),
                            "agent_username": s.get("agent_username"),
                            "bet_mode": s.get("bet_mode", "SINGLE"),
                            "legs": list(s.get("legs") or []),
                            "stake": float(s.get("stake", 0) or 0),
                            "picked_at": s.get("picked_at"),
                        }
                        for s in loaded_slips if isinstance(s, dict) and s.get("legs")
                    ]
                loaded = sanitize_store_schema({
                    "odds": data.get("odds", {}),
                    "results": data.get("results", {}),
                    "custom_matches": data.get("custom_matches", []),
                    "slips": loaded_slips,
                    "bet_ledger": loaded_ledger,
                    "users": data.get("users", []),
                    "agents": data.get("agents", []),
                    "transactions": data.get("transactions", []),
                    "agent_transactions": data.get("agent_transactions", []),
                    "audit_logs": data.get("audit_logs", []),
                })
                if data.get("pin_salt") and data.get("pin_hash"):
                    loaded["pin_salt"] = data["pin_salt"]
                    loaded["pin_hash"] = data["pin_hash"]
                else:
                    s_val, h_val = hash_secret_pbkdf2(str(data.get("pin") or "1234"))
                    loaded["pin_salt"] = s_val
                    loaded["pin_hash"] = h_val
                st.session_state["store_read_only"] = False
                return loaded
    except Exception as e:
        print(f"[ERROR] load_store failed: {type(e).__name__}: {e}")
        st.session_state["store_read_only"] = True
        st.error("Google Sheet မှ Data ဖတ်ရာတွင် ခေတ္တအခက်အခဲ ရှိနေပါသည်။ (Read-Only Protection Active)")
        if "store" in st.session_state and isinstance(st.session_state["store"], dict):
            return st.session_state["store"]

    # Sheet လုံးဝအသစ်ဖြစ်နေမှသာ default store ကို initialize လုပ်ရန်
    default_copy = json.loads(json.dumps(DEFAULT_STORE))
    if not st.session_state.get("store_read_only"):
        save_store(default_copy)
    return default_copy


def save_store(store: dict) -> None:
    if st.session_state.get("store_read_only"):
        st.warning("⚠️ Data ဖတ်ယူမှု ခေတ္တပြတ်တောက်နေသဖြင့် အချက်အလက် ဆုံးရှုံးမှုမဖြစ်စေရန် သိမ်းဆည်းမှုကို ရပ်တန့်ထားပါသည်။")
        return
    try:
        ws = get_worksheet()
        clean_store = sanitize_store_schema(store)
        raw_json = json.dumps(clean_store, ensure_ascii=False)
        parts = [raw_json[i:i + SHEET_CHUNK_SIZE] for i in range(0, len(raw_json), SHEET_CHUNK_SIZE)] or ["{}"]
        rows = [["id", "chunk", "data"]]
        for idx, part in enumerate(parts):
            rows.append(["1", str(idx), part])
        ws.clear()
        ws.update(range_name="A1", values=rows)
    except Exception as e:
        print(f"[ERROR] save_store failed: {type(e).__name__}: {e}")
        st.error("Google Sheet သို့ Data သိမ်းဆည်းရာတွင် ခေတ္တအခက်အခဲ ရှိနေပါသည်။")

def sanitize_store_schema(data: dict) -> dict:
    if not isinstance(data, dict):
        data = {}
    clean = dict(data)
    clean["odds"] = data.get("odds") if isinstance(data.get("odds"), dict) else {}
    clean["results"] = data.get("results") if isinstance(data.get("results"), dict) else {}
    clean["custom_matches"] = [x for x in (data.get("custom_matches") or []) if isinstance(x, dict)]
    clean["slips"] = [
        x for x in (data.get("slips") or [])
        if isinstance(x, dict)
        and x.get("bet_mode", "SINGLE") in ALLOWED_BET_MODES
        and is_strict_amount(x.get("stake", 0), min_val=0.0)
        and isinstance(x.get("legs"), list)
        and len(x.get("legs")) > 0
    ]
    clean["bet_ledger"] = [
        x for x in (data.get("bet_ledger") or [])
        if isinstance(x, dict)
        and x.get("bet_mode", "SINGLE") in ALLOWED_BET_MODES
        and is_strict_amount(x.get("stake", 0), min_val=0.0)
        and isinstance(x.get("legs"), list)
        and len(x.get("legs")) > 0
    ]
    clean["users"] = [
        {**u, "status": u.get("status") if u.get("status") in ALLOWED_ACCOUNT_STATUSES else "active"}
        for u in (data.get("users") or [])
        if isinstance(u, dict) and is_valid_username(u.get("username", ""))
    ]
    clean["agents"] = [
        {**a, "status": a.get("status") if a.get("status") in ALLOWED_ACCOUNT_STATUSES else "active"}
        for a in (data.get("agents") or [])
        if isinstance(a, dict) and is_valid_username(a.get("username", ""))
    ]
    clean["transactions"] = [
        {
            **t,
            "tx_type": t.get("tx_type") if t.get("tx_type") in ALLOWED_TX_TYPES else "DEPOSIT",
            "status": t.get("status") if t.get("status") in ALLOWED_TX_STATUSES else "PENDING",
        }
        for t in (data.get("transactions") or [])
        if isinstance(t, dict) and is_strict_amount(t.get("amount", 0), min_val=0.0)
    ]
    clean["agent_transactions"] = [
        {
            **t,
            "tx_type": t.get("tx_type") if t.get("tx_type") in ALLOWED_TX_TYPES else "DEPOSIT",
            "status": t.get("status") if t.get("status") in ALLOWED_TX_STATUSES else "PENDING",
        }
        for t in (data.get("agent_transactions") or [])
        if isinstance(t, dict) and is_strict_amount(t.get("amount", 0), min_val=0.0)
    ]
    clean["admin_extra_phones"] = [
    str(p).strip() for p in (data.get("admin_extra_phones") or [])
    if str(p).strip()
    ]
    
    clean["audit_logs"] = [x for x in (data.get("audit_logs") or []) if isinstance(x, dict)][-500:]
    clean["archived_api_matches"] = (
        data.get("archived_api_matches")
        if isinstance(data.get("archived_api_matches"), dict)
        else {}
    )
    clean["archived_custom_matches"] = (
        data.get("archived_custom_matches")
        if isinstance(data.get("archived_custom_matches"), dict)
        else {}
    )
    return clean
def format_all_payment_phones(primary_text: str, extra_phones: list[str] | None) -> str:
    """Combine primary payment account text with extra deposit/withdraw phone numbers."""
    parts = []
    if primary_text and str(primary_text).strip():
        parts.append(str(primary_text).strip())
    for p in (extra_phones or []):
        clean_p = str(p).strip()
        if clean_p and clean_p not in parts:
            parts.append(clean_p)
    return " | ".join(parts) if parts else "-"

def is_strong_secret(secret_val: str, min_len: int = 8) -> tuple[bool, str]:
    s = (secret_val or "").strip()
    if len(s) < min_len:
        return False, f"အနည်းဆုံး {min_len} လုံး ရှိရပါမည်။"
    if s.lower() in WEAK_SECRETS or len(set(s)) == 1:
        return False, "အလွယ်တကူ ခန့်မှန်းနိုင်သော စကားဝှက်/PIN ဖြစ်နေပါသည်။ ပိုမိုခိုင်မာသော တစ်ခုထည့်ပါ။"
    return True, ""


def build_auth_bucket(prefix: str, identifier: str = "") -> str:
    clean_id = re.sub(r"[^a-z0-9_.-]", "", (identifier or "").strip().lower())[:32]
    return f"{prefix}:{clean_id}" if clean_id else prefix

def is_action_locked(lock_key: str, cooldown_sec: float = ACTION_COOLDOWN_SEC) -> tuple[bool, float]:
    now = time.time()
    locks = st.session_state.setdefault("action_locks", {})
    last_ts = float(locks.get(lock_key, 0.0) or 0.0)
    elapsed = now - last_ts
    if elapsed < cooldown_sec:
        return True, round(max(0.1, cooldown_sec - elapsed), 1)
    locks[lock_key] = now
    return False, 0.0


def is_strict_amount(val: object, min_val: float = 100.0, max_val: float = 500_000_000.0) -> bool:
    if isinstance(val, bool):
        return False
    try:
        num = float(val)
    except (TypeError, ValueError):
        return False
    if num != num or num in (float("inf"), float("-inf")):
        return False
    if num < min_val or num > max_val:
        return False
    # ကျပ်ငွေအတွက် decimal fraction များကို ငြင်းပယ်ရန် (ဥပမာ 100.5)
    return abs(num - round(num)) < 1e-9


def is_any_prior_deposit_ref(store: dict, method: str, ref_no: str) -> bool:
    clean_ref = re.sub(r"\s+", "", ref_no or "").lower()
    if not clean_ref or clean_ref in ("-", "admin", "agent"):
        return False
    clean_method = (method or "").strip().lower()
    for tx in store.get("transactions", []) or []:
        if (
            isinstance(tx, dict)
            and tx.get("tx_type") == "DEPOSIT"
            and (tx.get("method") or "").strip().lower() == clean_method
            and re.sub(r"\s+", "", tx.get("ref_no") or "").lower() == clean_ref
        ):
            return True
    for tx in store.get("agent_transactions", []) or []:
        if (
            isinstance(tx, dict)
            and tx.get("tx_type") == "DEPOSIT"
            and (tx.get("method") or "").strip().lower() == clean_method
            and re.sub(r"\s+", "", tx.get("ref_no") or "").lower() == clean_ref
        ):
            return True
    return False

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

def is_valid_tx_ref(ref_no: str, min_len: int = 6, max_len: int = 40) -> bool:
    clean = re.sub(r"\s+", "", ref_no or "")
    return bool(re.match(rf"^[A-Za-z0-9_-]{{{min_len},{max_len}}}$", clean))


def is_valid_amount(val: object, min_val: float = 0.0, max_val: float = 1_000_000_000.0) -> bool:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return False
    if num != num or num in (float("inf"), float("-inf")):
        return False
    return min_val <= num <= max_val


def sanitize_store_schema(data: dict) -> dict:
    if not isinstance(data, dict):
        data = {}
    clean = dict(data)
    clean["odds"] = data.get("odds") if isinstance(data.get("odds"), dict) else {}
    clean["results"] = data.get("results") if isinstance(data.get("results"), dict) else {}
    clean["custom_matches"] = [x for x in (data.get("custom_matches") or []) if isinstance(x, dict)]
    clean["slips"] = [x for x in (data.get("slips") or []) if isinstance(x, dict)]
    clean["bet_ledger"] = [x for x in (data.get("bet_ledger") or []) if isinstance(x, dict)]
    clean["users"] = [x for x in (data.get("users") or []) if isinstance(x, dict)]
    clean["agents"] = [x for x in (data.get("agents") or []) if isinstance(x, dict)]
    clean["transactions"] = [x for x in (data.get("transactions") or []) if isinstance(x, dict)]
    clean["agent_transactions"] = [x for x in (data.get("agent_transactions") or []) if isinstance(x, dict)]
    clean["audit_logs"] = [x for x in (data.get("audit_logs") or []) if isinstance(x, dict)][-500:]
    return clean


def append_audit_log(store: dict, actor: str, action: str, target: str, detail: str = "") -> None:
    logs = store.setdefault("audit_logs", [])
    if not isinstance(logs, list):
        logs = []
        store["audit_logs"] = logs

    now_mmt = datetime.now(MMT_TZ)
    day_str = now_mmt.strftime("%d")
    month_str = now_mmt.strftime("%m")
    year_str = now_mmt.strftime("%Y")

    logs.append({
        "at": now_mmt.isoformat(),
        "day": day_str,
        "month": month_str,
        "year": year_str,
        "date_dmy": f"{day_str}/{month_str}/{year_str}",
        "actor": str(actor or "system")[:60],
        "action": str(action or "")[:60],
        "target": str(target or "")[:80],
        "detail": str(detail or "")[:180],
    })
    if len(logs) > 500:
        store["audit_logs"] = logs[-500:]


def reset_session_on_role_change(target_role: str) -> None:
    st.session_state.acc_cart = []
    if target_role == "admin":
        st.session_state.current_user = None
        st.session_state.current_agent = None
    elif target_role == "agent":
        st.session_state.is_admin = False
        st.session_state.current_user = None
    elif target_role == "user":
        st.session_state.is_admin = False
        st.session_state.current_agent = None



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
            "note": "",
        }
    },
    "results": {},
    "custom_matches": [],
    "slips": [],
    "bet_ledger": [],
    "users": [],
    "agents": [],
    "transactions": [],
    "agent_transactions": [],
    "audit_logs": [],
    "archived_api_matches": {},
    "archived_custom_matches": {},
    "admin_extra_phones": [],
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
        return None, "စောင့်ဆိုင်းဆဲ"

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


def is_betting_closed(match: dict | None, mid: str, results_map: dict, cutoff_minutes: int = BET_CUTOFF_MINUTES) -> tuple[bool, str]:
    if is_match_finished(match, mid, results_map):
        return True, "ပွဲပြီးဆုံးပါပြီ"

    if not match:
        return True, "ကြေးပိတ်ထားပါသည်"

    status_val = str(match.get("status", "")).upper()
    if status_val in ("IN_PLAY", "LIVE", "PAUSED", "HALF_TIME", "EXTRA_TIME", "PENALTY_SHOOTOUT"):
        return True, "ပွဲလာနေပါသည် (ကြေးပိတ်ပြီး)"

    utc_str = match.get("utcDate")
    if utc_str:
        try:
            ko_dt = datetime.fromisoformat(utc_str.replace("Z", "+00:00"))
            now_utc = datetime.now(timezone.utc)
            if now_utc >= ko_dt:
                return True, "ပွဲစတင်နေပါသည် (ကြေးပိတ်ပြီး)"
            if now_utc >= (ko_dt - timedelta(minutes=cutoff_minutes)):
                return True, f"ပွဲမစခင် {cutoff_minutes} မိနစ်အလို ကြေးပိတ်ပြီးပါပြီ"
        except Exception:
            pass

    return False, ""


def get_win_fee_rate(bet_mode: str) -> float:
    return ACC_WIN_FEE_RATE if bet_mode == "ACCUMULATOR" else SINGLE_WIN_FEE_RATE


def evaluate_slip(slip: dict, matches_lookup: dict, results_map: dict) -> dict:
    legs = slip.get("legs") or []
    stake = float(slip.get("stake", 0) or 0)
    bet_mode = slip.get("bet_mode", "SINGLE")
    fee_rate = get_win_fee_rate(bet_mode)
    fee_pct = int(round(fee_rate * 100))

    max_possible_mult = round(2.0 ** len(legs), 4) if legs else 0.0
    max_possible_gross_payout = round(stake * max_possible_mult, 2)
    max_possible_net_payout = round(max_possible_gross_payout * (1.0 - fee_rate), 2)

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

        score_txt = f"{score_pair[0]}-{score_pair[1]}" if score_pair else "-"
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

    if final_mult is not None:
        gross_payout = round(stake * final_mult, 2)
        fee_amount = round(gross_payout * fee_rate, 2) if gross_payout > 0 else 0.0
        net_payout = round(gross_payout - fee_amount, 2)
    else:
        gross_payout = None
        fee_amount = None
        net_payout = None

    is_finished = (overall_status != "PENDING")
    return {
        "bet_mode": bet_mode,
        "stake": stake,
        "legs": leg_details,
        "final_mult": final_mult,
        "fee_rate": fee_rate,
        "fee_pct": fee_pct,
        "gross_payout": gross_payout,
        "fee_amount": fee_amount,
        "payout": net_payout,
        "max_possible_mult": max_possible_mult,
        "max_possible_payout": max_possible_net_payout,
        "overall_status": overall_status,
        "is_finished": is_finished,
    }


def record_slip_in_ledger(store: dict, slip_obj: dict) -> None:
    ledger = store.setdefault("bet_ledger", [])
    slip_id = slip_obj.get("slip_id")
    if any(isinstance(x, dict) and x.get("slip_id") == slip_id for x in ledger):
        return
    ledger.append({
        "slip_id": slip_id,
        "user_id": slip_obj.get("user_id"),
        "username": slip_obj.get("username"),
        "agent_id": slip_obj.get("agent_id"),
        "agent_username": slip_obj.get("agent_username"),
        "bet_mode": slip_obj.get("bet_mode", "SINGLE"),
        "legs": list(slip_obj.get("legs") or []),
        "stake": float(slip_obj.get("stake", 0) or 0),
        "picked_at": slip_obj.get("picked_at"),
    })


def get_all_ledger_slips(store: dict) -> list[dict]:
    by_id = {}
    for entry in store.get("bet_ledger", []) or []:
        if isinstance(entry, dict) and entry.get("legs"):
            by_id[str(entry.get("slip_id"))] = entry
    for s in store.get("slips", []) or []:
        if isinstance(s, dict) and s.get("legs"):
            sid = str(s.get("slip_id"))
            if sid not in by_id:
                by_id[sid] = s
    return list(by_id.values())


def find_user_agent(store: dict, user: dict) -> dict | None:
    aid = user.get("agent_id")
    auname = (user.get("agent_username") or "").strip().lower()
    for a in store.get("agents", []) or []:
        if not isinstance(a, dict):
            continue
        if (aid and a.get("id") == aid) or (auname and (a.get("username") or "").lower() == auname):
            return a
    return None


def get_user_payment_phone_info(store: dict, user: dict) -> str:
    ag = find_user_agent(store, user)
    if ag:
        ag_extras = ag.get("extra_phones") if isinstance(ag.get("extra_phones"), list) else []
        all_ag_phones = format_all_payment_phones((ag.get("phone") or "").strip(), ag_extras)
        if all_ag_phones != "-":
            return f"Agent (@{ag.get('username')}) ငွေသွင်း/ထုတ် နံပါတ်များ: {all_ag_phones}"
        return "သက်ဆိုင်ရာ Agent ဖုန်းနံပါတ် မသတ်မှတ်ရသေးပါ"

    adm_extras = store.get("admin_extra_phones") if isinstance(store.get("admin_extra_phones"), list) else []
    all_adm_phones = format_all_payment_phones(ADMIN_PAYMENT_ACCOUNTS_TEXT, adm_extras)
    return f"Admin ငွေသွင်း/ထုတ် နံပါတ်များ: {all_adm_phones}"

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

    u_ledger = [
        s for s in get_all_ledger_slips(store)
        if (s.get("user_id") == uid or s.get("username") == uname)
    ]
    u_evals = [evaluate_slip(s, matches_lookup, store.get("results", {})) for s in u_ledger]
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


def get_agent_code(agent: dict) -> str:
    code_val = (agent.get("agent_code") or "").strip().upper()
    if code_val:
        return code_val
    aid = str(agent.get("id") or "")
    suffix = re.sub(r"[^A-Z0-9]", "", aid.upper())[-6:]
    return f"AG{suffix}" if suffix else "AG0001"


def find_agent_by_code(store: dict, agent_code: str) -> dict | None:
    clean_code = (agent_code or "").strip().upper()
    if not clean_code:
        return None
    for a in store.get("agents", []) or []:
        if not isinstance(a, dict):
            continue
        if a.get("status", "active") != "active":
            continue
        if get_agent_code(a) == clean_code:
            return a
    return None


def generate_unique_agent_code(store: dict, prefix: str = "AG", digits: int = 5) -> str:
    existing_codes = {
        get_agent_code(a)
        for a in store.get("agents", []) or []
        if isinstance(a, dict)
    }
    upper_bound = (10 ** digits) - 1
    for _ in range(200):
        num = int.from_bytes(os.urandom(4), "big") % upper_bound + 1
        candidate = f"{prefix.upper()}{num:0{digits}d}"
        if candidate not in existing_codes:
            return candidate
    return f"{prefix.upper()}{int(datetime.now().timestamp() * 1000) % 1000000:06d}"


def get_agent_downline_summary(store: dict, agent: dict, matches_lookup: dict | None = None, results_map: dict | None = None) -> dict:
    aid = agent.get("id")
    auname = agent.get("username")

    downline_users = [
        u for u in store.get("users", [])
        if isinstance(u, dict) and (
            (aid and u.get("agent_id") == aid)
            or (auname and (u.get("agent_username") or "").strip().lower() == auname.strip().lower())
        )
    ]
    downline_uids = {u.get("id") for u in downline_users if u.get("id")}
    downline_unames = {(u.get("username") or "").lower() for u in downline_users if u.get("username")}

    u_txs = [
        t for t in store.get("transactions", [])
        if isinstance(t, dict)
        and (
            t.get("agent_id") == aid
            or (t.get("agent_username") or "").lower() == (auname or "").lower()
            or t.get("user_id") in downline_uids
            or (t.get("username") or "").lower() in downline_unames
        )
    ]
    approved_user_dep = sum(
        float(t.get("amount", 0) or 0)
        for t in u_txs if t.get("tx_type") == "DEPOSIT" and t.get("status") == "APPROVED"
    )
    pending_user_dep = sum(
        float(t.get("amount", 0) or 0)
        for t in u_txs if t.get("tx_type") == "DEPOSIT" and t.get("status") == "PENDING"
    )
    approved_user_wd = sum(
        float(t.get("amount", 0) or 0)
        for t in u_txs if t.get("tx_type") == "WITHDRAW" and t.get("status") == "APPROVED"
    )
    pending_user_wd = sum(
        float(t.get("amount", 0) or 0)
        for t in u_txs if t.get("tx_type") == "WITHDRAW" and t.get("status") == "PENDING"
    )

    user_loss_to_agent = 0.0
    if matches_lookup is not None and results_map is not None:
        u_ledger = [
            s for s in get_all_ledger_slips(store)
            if isinstance(s, dict)
            and (
                s.get("agent_id") == aid
                or (s.get("agent_username") or "").lower() == (auname or "").lower()
                or s.get("user_id") in downline_uids
                or (s.get("username") or "").lower() in downline_unames
            )
        ]
        for s in u_ledger:
            ev = evaluate_slip(s, matches_lookup, results_map)
            if ev["is_finished"]:
                stake_val = float(ev["stake"] or 0.0)
                payout_val = float(ev["payout"] or 0.0)
                if payout_val < stake_val:
                    user_loss_to_agent += round(stake_val - payout_val, 2)
    user_loss_to_agent = round(user_loss_to_agent, 2)

    return {
        "user_count": len(downline_users),
        "users": downline_users,
        "approved_user_dep": approved_user_dep,
        "pending_user_dep": pending_user_dep,
        "approved_user_wd": approved_user_wd,
        "pending_user_wd": pending_user_wd,
        "net_user_cashflow": round(approved_user_dep - approved_user_wd, 2),
        "user_loss_to_agent": user_loss_to_agent,
    }


def calc_agent_deposit_credit(base_amount: float) -> tuple[float, float]:
    base_val = round(float(base_amount or 0.0), 2)
    bonus_val = round(base_val * AGENT_DEPOSIT_BONUS_RATE, 2)
    return bonus_val, round(base_val + bonus_val, 2)


def calc_agent_withdraw_payout(wallet_amount: float) -> tuple[float, float]:
    w_val = round(float(wallet_amount or 0.0), 2)
    deduct_val = round(w_val * AGENT_WITHDRAW_DEDUCT_RATE, 2)
    return deduct_val, round(max(0.0, w_val - deduct_val), 2)


def get_agent_own_wallet_summary(store: dict, agent: dict, matches_lookup: dict | None = None, results_map: dict | None = None) -> dict:
    aid = agent.get("id")
    auname = agent.get("username")

    txs = [
        t for t in store.get("agent_transactions", [])
        if isinstance(t, dict) and (t.get("agent_id") == aid or t.get("agent_username") == auname)
    ]

    def _dep_credited(tx_obj: dict) -> float:
        if tx_obj.get("credited_amount") is not None:
            return float(tx_obj.get("credited_amount") or 0.0)
        _, total_c = calc_agent_deposit_credit(float(tx_obj.get("amount", 0) or 0))
        return total_c

    def _wd_net_payout(tx_obj: dict) -> float:
        if tx_obj.get("net_payout") is not None:
            return float(tx_obj.get("net_payout") or 0.0)
        _, net_p = calc_agent_withdraw_payout(float(tx_obj.get("amount", 0) or 0))
        return net_p

    approved_deposit_base = sum(
        float(t.get("amount", 0) or 0)
        for t in txs if t.get("tx_type") == "DEPOSIT" and t.get("status") == "APPROVED"
    )
    approved_deposit = round(sum(
        _dep_credited(t)
        for t in txs if t.get("tx_type") == "DEPOSIT" and t.get("status") == "APPROVED"
    ), 2)
    pending_deposit = round(sum(
        _dep_credited(t)
        for t in txs if t.get("tx_type") == "DEPOSIT" and t.get("status") == "PENDING"
    ), 2)
    reserved_withdraw = round(sum(
        float(t.get("amount", 0) or 0)
        for t in txs if t.get("tx_type") == "WITHDRAW" and t.get("status") in ("APPROVED", "PENDING")
    ), 2)
    approved_withdraw = round(sum(
        float(t.get("amount", 0) or 0)
        for t in txs if t.get("tx_type") == "WITHDRAW" and t.get("status") == "APPROVED"
    ), 2)
    approved_withdraw_net_paid = round(sum(
        _wd_net_payout(t)
        for t in txs if t.get("tx_type") == "WITHDRAW" and t.get("status") == "APPROVED"
    ), 2)

    downline = get_agent_downline_summary(store, agent, matches_lookup=None, results_map=None)
    approved_user_dep = float(downline.get("approved_user_dep") or 0.0)
    approved_user_wd = float(downline.get("approved_user_wd") or 0.0)
    admin_funded_net = round(approved_deposit - reserved_withdraw, 2)
    balance = round(admin_funded_net - approved_user_dep + approved_user_wd, 2)
    return {
        "balance": balance,
        "admin_funded_net": admin_funded_net,
        "approved_user_dep": approved_user_dep,
        "approved_user_wd": approved_user_wd,
        "approved_deposit_base": approved_deposit_base,
        "approved_deposit": approved_deposit,
        "pending_deposit": pending_deposit,
        "approved_withdraw": approved_withdraw,
        "approved_withdraw_net_paid": approved_withdraw_net_paid,
        "reserved_withdraw": reserved_withdraw,
    }


# ---------- User & Agent Auth Helpers ----------
def register_user(
    store: dict,
    username: str,
    password: str,
    full_name: str = "",
    phone: str = "",
    agent_obj: dict | None = None,
) -> tuple[bool, str]:
    clean_user = (username or "").strip().lower()
    if not is_valid_username(clean_user):
        return False, "Username သည် a-z, 0-9, _ ဖြင့် ၃ လုံးမှ ၂၄ လုံးအတွင်း ဖြစ်ရပါမည်။"
    if len(password or "") < 6:
        return False, "Password အနည်းဆုံး ၆ လုံး ရှိရပါမည်။"
    clean_phone = (phone or "").strip()
    if clean_phone and not is_valid_mm_phone(clean_phone):
        return False, "ဖုန်းနံပါတ် ပုံစံ မမှန်ကန်ပါ (ဥပမာ - 09xxxxxxxxx)။"

    users = store.setdefault("users", [])
    if any((u.get("username") or "").lower() == clean_user for u in users if isinstance(u, dict)):
        return False, "ဤ Username ဖြင့် အကောင့်ရှိပြီးသား ဖြစ်ပါသည်။"

    salt, pw_hash = hash_secret_pbkdf2(password)
    new_user = {
        "id": f"usr-{int(datetime.now().timestamp() * 1000)}",
        "username": clean_user,
        "full_name": (full_name or "").strip()[:50] or clean_user,
        "phone": clean_phone,
        "agent_id": agent_obj.get("id") if isinstance(agent_obj, dict) else None,
        "agent_username": agent_obj.get("username") if isinstance(agent_obj, dict) else None,
        "status": "active",
        "hash_algo": "pbkdf2_sha256",
        "salt": salt,
        "password_hash": pw_hash,
        "created_at": datetime.now(MMT_TZ).isoformat(),
    }
    users.append(new_user)
    save_store(store)
    return True, "User အကောင့် ဖန်တီးပြီးပါပြီ။"


def authenticate_user(store: dict, username: str, password: str) -> tuple[dict | None, str]:
    clean_user = (username or "").strip().lower()
    for u in store.get("users", []) or []:
        if not isinstance(u, dict):
            continue
        if (u.get("username") or "").lower() == clean_user:
            if u.get("status", "active") != "active":
                return None, "ဤ Account ကို ယာယီပိတ်ထားပါသည်။"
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


def create_agent(store: dict, username: str, password: str, full_name: str = "", phone: str = "", agent_code: str = "") -> tuple[bool, str]:
    clean_user = (username or "").strip().lower()
    if not is_valid_username(clean_user):
        return False, "Agent Username သည် a-z, 0-9, _ ဖြင့် ၃ လုံးမှ ၂၄ လုံးအတွင်း ဖြစ်ရပါမည်။"
    if len(password or "") < 6:
        return False, "Password အနည်းဆုံး ၆ လုံး ရှိရပါမည်။"
    clean_phone = (phone or "").strip()
    if not clean_phone or not is_valid_mm_phone(clean_phone):
        return False, "Agent ဖုန်းနံပါတ် ထည့်သွင်းရန် လိုအပ်ပါသည် (ဥပမာ - 09xxxxxxxxx)။"

    clean_code = re.sub(r"[^A-Z0-9_]", "", (agent_code or "").strip().upper())
    if not clean_code:
        clean_code = generate_unique_agent_code(store)

    agents = store.setdefault("agents", [])
    if any((a.get("username") or "").lower() == clean_user for a in agents if isinstance(a, dict)):
        return False, "ဤ Agent Username ရှိပြီးသား ဖြစ်ပါသည်။"
    if any(get_agent_code(a) == clean_code for a in agents if isinstance(a, dict)):
        return False, "ဤ Agent Code ရှိပြီးသား ဖြစ်ပါသည်။ အခြား Code ထည့်ပါ။"

    salt, pw_hash = hash_secret_pbkdf2(password)
    new_agent = {
        "id": f"agt-{int(datetime.now().timestamp() * 1000)}",
        "agent_code": clean_code,
        "username": clean_user,
        "full_name": (full_name or "").strip()[:50] or clean_user,
        "phone": clean_phone,
        "status": "active",
        "hash_algo": "pbkdf2_sha256",
        "salt": salt,
        "password_hash": pw_hash,
        "created_at": datetime.now(MMT_TZ).isoformat(),
        "extra_phones": [],
    }
    agents.append(new_agent)
    save_store(store)
    return True, f"Agent အကောင့် ဖန်တီးပြီးပါပြီ (Code: {clean_code})။"


def authenticate_agent(store: dict, username: str, password: str) -> tuple[dict | None, str]:
    clean_user = (username or "").strip().lower()
    for a in store.get("agents", []) or []:
        if not isinstance(a, dict):
            continue
        if (a.get("username") or "").lower() == clean_user:
            if a.get("status", "active") != "active":
                return None, "ဤ Agent Account ကို Admin မှ ပိတ်ထားပါသည်။"
            salt_val = a.get("salt") or ""
            hash_val = a.get("password_hash") or ""
            if verify_secret_pbkdf2(password, salt_val, hash_val) or verify_legacy_sha256(password, salt_val, hash_val):
                if (a.get("hash_algo") or "") != "pbkdf2_sha256":
                    new_salt, new_hash = hash_secret_pbkdf2(password)
                    a["hash_algo"] = "pbkdf2_sha256"
                    a["salt"] = new_salt
                    a["password_hash"] = new_hash
                    save_store(store)
                return a, "Agent Login အောင်မြင်ပါသည်။"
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
                loaded_slips = data.get("slips", [])
                loaded_ledger = data.get("bet_ledger", [])
                if not loaded_ledger and loaded_slips:
                    loaded_ledger = [
                        {
                            "slip_id": s.get("slip_id"),
                            "user_id": s.get("user_id"),
                            "username": s.get("username"),
                            "agent_id": s.get("agent_id"),
                            "agent_username": s.get("agent_username"),
                            "bet_mode": s.get("bet_mode", "SINGLE"),
                            "legs": list(s.get("legs") or []),
                            "stake": float(s.get("stake", 0) or 0),
                            "picked_at": s.get("picked_at"),
                        }
                        for s in loaded_slips if isinstance(s, dict) and s.get("legs")
                    ]
                loaded = sanitize_store_schema({
                    "odds": data.get("odds", {}),
                    "results": data.get("results", {}),
                    "custom_matches": data.get("custom_matches", []),
                    "slips": loaded_slips,
                    "bet_ledger": loaded_ledger,
                    "users": data.get("users", []),
                    "agents": data.get("agents", []),
                    "transactions": data.get("transactions", []),
                    "agent_transactions": data.get("agent_transactions", []),
                    "audit_logs": data.get("audit_logs", []),
                    "archived_api_matches": data.get("archived_api_matches", {}),
                    "archived_custom_matches": data.get("archived_custom_matches", {}),
                })
                if data.get("pin_salt") and data.get("pin_hash"):
                    loaded["pin_salt"] = data["pin_salt"]
                    loaded["pin_hash"] = data["pin_hash"]
                else:
                    s_val, h_val = hash_secret_pbkdf2(str(data.get("pin") or "1234"))
                    loaded["pin_salt"] = s_val
                    loaded["pin_hash"] = h_val
                return loaded
    except Exception as e:
        print(f"[ERROR] load_store failed: {type(e).__name__}: {e}")
        st.error("Google Sheet မှ Data ဖတ်ရာတွင် ခေတ္တအခက်အခဲ ရှိနေပါသည်။")

    default_copy = json.loads(json.dumps(DEFAULT_STORE))
    save_store(default_copy)
    return default_copy


def save_store(store: dict) -> None:
    try:
        ws = get_worksheet()
        clean_store = sanitize_store_schema(store)
        raw_json = json.dumps(clean_store, ensure_ascii=False)
        parts = [raw_json[i:i + SHEET_CHUNK_SIZE] for i in range(0, len(raw_json), SHEET_CHUNK_SIZE)] or ["{}"]
        rows = [["id", "chunk", "data"]]
        for idx, part in enumerate(parts):
            rows.append(["1", str(idx), part])
        ws.clear()
        ws.update(range_name="A1", values=rows)
    except Exception as e:
        print(f"[ERROR] save_store failed: {type(e).__name__}: {e}")
        st.error("Google Sheet သို့ Data သိမ်းဆည်းရာတွင် ခေတ္တအခက်အခဲ ရှိနေပါသည်။")


@st.cache_data(ttl=120, show_spinner=False)
def fetch_api_matches(api_key: str) -> tuple[list[dict], str | None]:
    date_from = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
    date_to = (datetime.now(timezone.utc) + timedelta(days=7)).strftime("%Y-%m-%d")
    url = f"https://api.football-data.org/v4/matches?dateFrom={date_from}&dateTo={date_to}"
    headers = {"X-Auth-Token": api_key.strip()}
    try:
        resp = requests.get(url, headers=headers, timeout=15)
        if resp.status_code in (401, 403):
            return [], "API Key မှားယွင်းနေပါသည် (403)။"
        if resp.status_code == 429:
            return [], "ခဏစောင့်ပြီး ပြန်ခေါ်ပါ (429)။"
        resp.raise_for_status()
        payload = resp.json()
        return payload.get("matches", []), None
    except Exception as exc:
        return [], f"API ချိတ်ဆက်မှု မအောင်မြင်ပါ: {exc}"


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


def render_match_status_or_odds(odds: dict | None, score_pair: tuple[int, int] | None, bet_closed: bool, closed_reason: str):
    if bet_closed:
        if score_pair is not None:
            st.markdown(
                f'<span class="result-badge">🏁 ရလဒ်: {score_pair[0]} - {score_pair[1]}</span>',
                unsafe_allow_html=True,
            )
        else:
            st.markdown(
                f'<span class="result-badge">🔒 {html.escape(closed_reason)} • ရလဒ် စောင့်ဆိုင်းဆဲ</span>',
                unsafe_allow_html=True,
            )
        return

    if not odds or (not odds.get("body") and not odds.get("total")):
        st.caption("ကြေး မထွက်သေးပါ")
        return

    badges = []
    if odds.get("body"):
        badges.append(f'<span class="odds-badge">ဘော်ဒီ: {html.escape(str(odds["body"]))}</span>')
    if odds.get("total"):
        badges.append(f'<span class="odds-badge odds-badge-total">Over / Under: {html.escape(str(odds["total"]))}</span>')
    st.markdown("".join(badges), unsafe_allow_html=True)

    if odds.get("note"):
        st.caption(f"💡 {odds['note']}")


def build_individual_slip_html(user: dict, raw_slip: dict, ev: dict, slip_title: str, contact_line: str) -> str:
    picked_str = html.escape(
        datetime.fromisoformat(raw_slip["picked_at"]).astimezone(MMT_TZ).strftime("%Y-%m-%d %I:%M %p MMT")
    )
    slip_code = html.escape(str(raw_slip.get("slip_id", "-")))
    safe_title = html.escape(slip_title)
    safe_full_name = html.escape(str(user.get("full_name") or user.get("username") or ""))
    safe_username = html.escape(str(user.get("username") or ""))
    fee_pct = ev["fee_pct"]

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
        fee_txt = f" ({fee_pct}% ဖြတ်ပြီး)" if (ev["payout"] or 0) > 0 else ""
        amount_summary_html = (
            f"ထည့်ငွေ: <strong>{ev['stake']:,.0f}</strong> | "
            f"ရလဒ်ဆ: <strong>{mult_txt}</strong> | "
            f"ပြန်ရငွေ: <strong>{pay_txt}</strong>{fee_txt}"
        )
    else:
        amount_summary_html = (
            f"ထည့်ငွေ: <strong>{ev['stake']:,.0f}</strong> | "
            f"အပြည့်နိုင်လျှင်ရမည် ({fee_pct}% ဖြတ်ပြီး): <strong>{ev['max_possible_payout']:,.0f}</strong>"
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
                page-break-inside: avoid;
                break-inside: avoid;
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
                @page {{ margin: 6mm; }}
                html, body {{ padding: 0 !important; background: #fff !important; }}
                .slip-box {{
                    border: 1.5px dashed #000 !important;
                    padding: 10px !important;
                    max-width: 100% !important;
                }}
                .no-print {{ display: none !important; }}
            }}
        </style>
    </head>
    <body>
        <div id="printable-slip" class="slip-box">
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
                    {html.escape(contact_line)}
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
                <button class="print-btn" onclick="printSingleSlip()">🖨️ Print ထုတ်မည်</button>
            </div>
        </div>
        <script>
            function printSingleSlip() {{
                var slipEl = document.getElementById("printable-slip");
                var win = window.open("", "_blank", "width=600,height=750");
                if (win) {{
                    win.document.open();
                    win.document.write(
                        "<!DOCTYPE html><html><head><meta charset='utf-8'>" +
                        "<meta name='viewport' content='width=device-width, initial-scale=1.0'>" +
                        "<title>" + {json.dumps(slip_title)} + "</title>" +
                        "<style>" +
                        "* {{ box-sizing: border-box; }}" +
                        "body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Arial, sans-serif; margin: 10px; color: #111; background: #fff; }}" +
                        ".slip-box {{ border: 1.5px dashed #222; border-radius: 8px; padding: 12px; max-width: 760px; margin: 0 auto; }}" +
                        ".top-bar {{ display: flex; flex-direction: column; gap: 8px; margin-bottom: 10px; }}" +
                        ".contact-note {{ background: #fef3c7; border: 1px solid #f59e0b; color: #78350f; padding: 8px 10px; border-radius: 6px; font-size: 11.5px; font-weight: 600; }}" +
                        "h3 {{ margin: 0 0 4px 0; font-size: 15px; }}" +
                        ".meta {{ font-size: 12px; line-height: 1.5; color: #333; }}" +
                        "table {{ width: 100%; border-collapse: collapse; margin-top: 8px; table-layout: fixed; }}" +
                        "th, td {{ border-bottom: 1px solid #e5e7eb; padding: 6px 4px; font-size: 11.5px; text-align: left; word-break: break-word; }}" +
                        "th {{ background: #f8fafc; font-weight: 700; }}" +
                        ".col-num {{ width: 26px; }}" +
                        ".col-score {{ width: 56px; text-align: center; }}" +
                        ".col-status {{ width: 78px; text-align: right; }}" +
                        "@media print {{ @page {{ margin: 6mm; }} }}" +
                        "</style></head><body>" +
                        slipEl.outerHTML.replace(/<div class="no-print"[\s\S]*?<\/div>/i, "") +
                        "<script>window.onload = function() {{ setTimeout(function() {{ window.print(); }}, 150); }};<\/script>" +
                        "</body></html>"
                    );
                    win.document.close();
                }} else {{
                    window.print();
                }}
            }}
        </script>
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
if "current_agent" not in st.session_state:
    st.session_state.current_agent = None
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
if (st.session_state.is_admin or st.session_state.current_user or st.session_state.current_agent) and (
    now_ts - st.session_state.last_activity > SESSION_TIMEOUT_SEC
):
    st.session_state.is_admin = False
    st.session_state.current_user = None
    st.session_state.current_agent = None
    st.session_state.acc_cart = []
    st.warning("⏱️ Session သက်တမ်းကုန်သွားပါသည်။ ပြန်လည် Login ဝင်ပါ။")
st.session_state.last_activity = now_ts

store = st.session_state.store
store.setdefault("transactions", [])
store.setdefault("agent_transactions", [])
store.setdefault("bet_ledger", [])
store.setdefault("agents", [])

qp = st.query_params
try:
    configured_admin_key = str(st.secrets.get("ADMIN_QUERY_KEY", "")).strip()
except Exception:
    configured_admin_key = ""

try:
    configured_agent_key = str(st.secrets.get("AGENT_QUERY_KEY", "")).strip()
except Exception:
    configured_agent_key = ""

if configured_admin_key:
    provided_k = str(qp.get("k") or "")
    show_admin_portal = st.session_state.is_admin or (bool(provided_k) and hmac.compare_digest(provided_k, configured_admin_key))
else:
    show_admin_portal = st.session_state.is_admin or (qp.get("admin") == "1") or (qp.get("mode") == "staff")

if configured_agent_key:
    provided_ak = str(qp.get("ak") or "")
    show_agent_portal = bool(st.session_state.current_agent) or (
        bool(provided_ak) and hmac.compare_digest(provided_ak, configured_agent_key)
    )
else:
    show_agent_portal = bool(st.session_state.current_agent) or (qp.get("agent") == "1") or (qp.get("mode") == "agent")

if st.session_state.current_user:
    matched_u = next(
        (u for u in store.get("users", []) if isinstance(u, dict) and u.get("id") == st.session_state.current_user.get("id")),
        None,
    )
    if not matched_u or matched_u.get("status", "active") != "active":
        st.session_state.current_user = None
        st.session_state.acc_cart = []
    else:
        st.session_state.current_user = matched_u

if st.session_state.current_agent:
    st.session_state.current_user = None
    matched_a = next(
        (a for a in store.get("agents", []) if isinstance(a, dict) and a.get("id") == st.session_state.current_agent.get("id")),
        None,
    )
    if not matched_a or matched_a.get("status", "active") != "active":
        st.session_state.current_agent = None
        st.session_state.acc_cart = []
    else:
        st.session_state.current_agent = matched_a

if st.session_state.is_admin:
    st.session_state.current_user = None
    st.session_state.current_agent = None
    st.session_state.acc_cart = []

current_user = st.session_state.current_user
current_agent = st.session_state.current_agent

# ---------- Load Matches Early ----------
if st.session_state.api_key:
    api_matches, api_err = fetch_api_matches(st.session_state.api_key)
    if not api_err and api_matches:
        archive_api_results_for_slips(store, api_matches)
    matches_source = DEMO_MATCHES if api_err else api_matches
else:
    api_err = None
    matches_source = DEMO_MATCHES

# ပင်မ ပွဲစဉ်စာရင်း (Fixtures) တွင် ရက်ကျော်ပွဲဟောင်းများ မပါဝင်စေရန် သီးသန့်ထားသည်
all_matches = store["custom_matches"] + matches_source

# စလစ်နှင့် ရလဒ်စစ်ဆေးရာတွင် ရက်ကျော်သွားသော archived ပွဲများကိုပါ ပြန်သုံးနိုင်ရန်
archived_api_list = [
    v for v in (store.get("archived_api_matches") or {}).values()
    if isinstance(v, dict) and v.get("id") is not None
]
archived_custom_list = [
    v for v in (store.get("archived_custom_matches") or {}).values()
    if isinstance(v, dict) and v.get("id") is not None
]

# စလစ်နှင့် ရလဒ်စစ်ဆေးရာတွင် API ရော Admin ပွဲဟောင်း/ဖျက်ပြီး ပွဲများ၏ ရလဒ်ပါ ပါဝင်စေရန်
matches_lookup = {
    str(m["id"]): m
    for m in (archived_api_list + archived_custom_list + all_matches)
}
st.session_state.acc_cart = [
    leg for leg in st.session_state.acc_cart
    if not is_betting_closed(matches_lookup.get(str(leg.get("match_id", ""))), str(leg.get("match_id", "")), store.get("results", {}))[0]
][:MAX_ACC_LEGS]

user_wallet = get_user_wallet_summary(store, current_user, matches_lookup) if current_user else None
agent_own_wallet = get_agent_own_wallet_summary(store, current_agent, matches_lookup, store.get("results", {})) if current_agent else None
agent_downline = get_agent_downline_summary(store, current_agent, matches_lookup, store.get("results", {})) if current_agent else None

st.title("⚽ MM Football Odds & Fixtures")

if current_agent and agent_own_wallet and agent_downline:
    safe_ag_name = html.escape(str(current_agent.get("full_name") or current_agent["username"]))
    safe_ag_user = html.escape(str(current_agent["username"]))
    safe_ag_phone = html.escape(str(current_agent.get("phone") or "-"))
    st.markdown(
        f"""
        <div class="agent-banner">
            <div>🤝 Agent: <strong>{safe_ag_name}</strong> (@{safe_ag_user}) • 📞 {safe_ag_phone}</div>
            <div>👥 User: <strong>{agent_downline['user_count']}</strong> | 💰 Agent ငွေ: <strong>{agent_own_wallet['balance']:,.0f} ကျပ်</strong></div>
        </div>
        """,
        unsafe_allow_html=True,
    )
elif current_user and user_wallet:
    safe_disp_name = html.escape(str(current_user.get("full_name") or current_user["username"]))
    safe_disp_user = html.escape(str(current_user["username"]))
    st.markdown(
        f"""
        <div class="wallet-banner">
            <div>👤 <strong>{safe_disp_name}</strong> (@{safe_disp_user})</div>
            <div>💰 လက်ကျန်ငွေ: <strong>{user_wallet['balance']:,.0f} ကျပ်</strong></div>
        </div>
        """,
        unsafe_allow_html=True,
    )

# ---------- Sidebar: User Auth, Agent Portal & Admin Portal ----------
with st.sidebar:
    if not current_agent and not st.session_state.is_admin:
        st.header("👤 User Account")
        if current_user and user_wallet:
            st.success(f"**{current_user.get('full_name') or current_user['username']}** (@{current_user['username']})")
            st.info(f"💰 လက်ကျန်ငွေ: **{user_wallet['balance']:,.0f} ကျပ်**")
            if st.button("Logout ထွက်မည်", use_container_width=True):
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
                            st.error(f"⛔ {wait_sec} စက္ကန့် စောင့်ပြီးမှ ပြန်ကြိုးစားပါ။")
                        else:
                            store = load_store()
                            st.session_state.store = store
                            user_obj, msg = authenticate_user(store, l_user, l_pass)
                            if user_obj:
                                clear_failed_attempts("user_login")
                                reset_session_on_role_change("user")
                                st.session_state.current_user = user_obj
                                st.rerun()
                            else:
                                record_failed_attempt("user_login")
                                st.error(msg)

            with auth_tab2:
                with st.form("user_register_form", clear_on_submit=True):
                    r_name = st.text_input("အမည်")
                    r_user = st.text_input("Username")
                    r_phone = st.text_input("ဖုန်းနံပါတ်")
                    r_pass = st.text_input("Password (၆ လုံးအထက်)", type="password")
                    r_ag_code = st.text_input("Agent Code (မရှိပါက အလွတ်ထားပါ)", placeholder="ဥပမာ - AG00001 (သို့) အလွတ်ထားရန်")
                    if st.form_submit_button("Register လုပ်မည်", use_container_width=True):
                        blocked_reg, wait_reg = is_rate_limited("user_register", max_attempts=5, window_sec=300)
                        clean_ag_code = (r_ag_code or "").strip()
                        chosen_ag = find_agent_by_code(store, clean_ag_code) if clean_ag_code else None
                        if blocked_reg:
                            st.error(f"⛔ {wait_reg} စက္ကန့် စောင့်ပါ။")
                        elif clean_ag_code and not chosen_ag:
                            st.error("Agent Code မှားယွင်းနေပါသည်။ မှန်ကန်စွာထည့်ပါ (သို့) မရှိပါက အလွတ်ထားပါ။")
                        else:
                            store = load_store()
                            st.session_state.store = store
                            chosen_ag = find_agent_by_code(store, clean_ag_code) if clean_ag_code else None
                            ok, msg = register_user(store, r_user, r_pass, r_name, r_phone, agent_obj=chosen_ag)
                            if ok:
                                st.success(msg)
                            else:
                                record_failed_attempt("user_register")
                                st.error(msg)

    if show_agent_portal and not st.session_state.is_admin:
        st.divider()
        st.header("🤝 Agent Portal")
        if current_agent and agent_own_wallet:
            st.success(f"**{current_agent.get('full_name') or current_agent['username']}** (@{current_agent['username']})")
            st.caption(f"📞 ငွေသွင်း/ထုတ် နံပါတ်: `{current_agent.get('phone') or '-'}`")
            st.info(f"💰 Agent လက်ကျန်: **{agent_own_wallet['balance']:,.0f} ကျပ်**")
            if st.button("Agent Logout ထွက်မည်", use_container_width=True):
                st.session_state.current_agent = None
                st.rerun()
        else:
            with st.form("agent_login_form"):
                ag_user = st.text_input("Agent Username")
                ag_pass = st.text_input("Agent Password", type="password")
                if st.form_submit_button("Agent Login ဝင်မည်", use_container_width=True):
                    blocked_ag, wait_ag = is_rate_limited("agent_login", max_attempts=5, window_sec=120)
                    if blocked_ag:
                        st.error(f"⛔ {wait_ag} စက္ကန့် စောင့်ပြီးမှ ပြန်ကြိုးစားပါ။")
                    else:
                        store = load_store()
                        st.session_state.store = store
                        ag_obj, ag_msg = authenticate_agent(store, ag_user, ag_pass)
                        if ag_obj:
                            clear_failed_attempts("agent_login")
                            reset_session_on_role_change("agent")
                            st.session_state.current_agent = ag_obj
                            st.rerun()
                        else:
                            record_failed_attempt("agent_login")
                            st.error(ag_msg)

    if show_admin_portal:
        st.divider()
        st.header("Admin")
        if not st.session_state.is_admin:
            pin_input = st.text_input("Access PIN", type="password")
            if st.button("ဝင်မည်", use_container_width=True):
                blocked_pin, wait_pin = is_rate_limited("admin_pin", max_attempts=5, window_sec=180)
                if blocked_pin:
                    st.error(f"⛔ {wait_pin} စက္ကန့် စောင့်ပါ။")
                elif verify_and_upgrade_admin_pin(store, pin_input):
                    clear_failed_attempts("admin_pin")
                    reset_session_on_role_change("admin")
                    st.session_state.is_admin = True
                    append_audit_log(store, "admin", "ADMIN_LOGIN", "portal", "Admin PIN verified")
                    save_store(store)
                    st.rerun()
                else:
                    record_failed_attempt("admin_pin")
                    st.error("PIN မှားယွင်းနေပါသည်။")
        else:
            st.success("⚡ Admin Mode")
            if st.button("Admin ထွက်မည်", use_container_width=True):
                st.session_state.is_admin = False
                st.rerun()

            if st.button("🔄 Data ပြန်ဖတ်မည်", use_container_width=True):
                st.session_state.store = load_store()
                st.rerun()

            new_pin = st.text_input("Admin PIN အသစ်", placeholder="၆ လုံးအထက်", type="password")
            if st.button("PIN ပြောင်းမည်", use_container_width=True):
                if len(new_pin.strip()) >= 6:
                    set_new_admin_pin(store, new_pin.strip())
                    st.toast("PIN ပြောင်းပြီးပါပြီ")
                else:
                    st.error("အနည်းဆုံး ၆ လုံး ထားရှိပါ။")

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
                t_c1, t_c2, t_c3 = st.columns([1, 1, 1.1])
                c_hour = t_c1.selectbox("နာရီ", list(range(1, 13)), index=7)
                c_min = t_c2.selectbox("မိနစ်", [f"{m:02d}" for m in range(0, 60, 5)], index=0)
                c_ampm = t_c3.selectbox("AM/PM", ["PM", "AM"], index=0)
                if st.form_submit_button("ပွဲထည့်မည်", use_container_width=True):
                    if not c_home.strip() or not c_away.strip():
                        st.error("အိမ်ရှင်နှင့် ဧည့်သည်အသင်း အမည်ထည့်ပါ။")
                    else:
                        hr_24 = int(c_hour) % 12
                        if c_ampm == "PM":
                            hr_24 += 12
                        mmt_dt = datetime(
                            year=c_date.year,
                            month=c_date.month,
                            day=c_date.day,
                            hour=hr_24,
                            minute=int(c_min),
                            second=0,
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

# ---------- Mode Routing: Admin vs Agent vs User ----------
if st.session_state.is_admin:
    pending_ag_tx_count = sum(1 for t in store.get("agent_transactions", []) if t.get("status") == "PENDING")
    _ag_bound_uids = {
        u.get("id") for u in store.get("users", [])
        if isinstance(u, dict) and (u.get("agent_id") or u.get("agent_username")) and u.get("id")
    }
    _ag_bound_unames = {
        (u.get("username") or "").lower() for u in store.get("users", [])
        if isinstance(u, dict) and (u.get("agent_id") or u.get("agent_username")) and u.get("username")
    }
    pending_direct_u_tx_count = sum(
        1 for t in store.get("transactions", [])
        if isinstance(t, dict)
        and t.get("status") == "PENDING"
        and not t.get("agent_id")
        and not t.get("agent_username")
        and t.get("user_id") not in _ag_bound_uids
        and (t.get("username") or "").lower() not in _ag_bound_unames
    )
    all_users_count = len([u for u in store.get("users", []) if isinstance(u, dict)])
    ag_tx_label = f"💳 Agent ငွေစာရင်း ({pending_ag_tx_count})" if pending_ag_tx_count else "💳 Agent ငွေစာရင်း"
    direct_u_tx_label = f"💰 User ငွေစာရင်း ({pending_direct_u_tx_count})" if pending_direct_u_tx_count else "💰 User ငွေစာရင်း"
    users_tab_label = f"👥 User များ ({all_users_count})" if all_users_count else "👥 User များ"

    tab1, tab2, tab3, tab4, tab5, tab6 = st.tabs([
        "📅 ပွဲစဉ်များ",
        "📋 စလစ်များ",
        ag_tx_label,
        direct_u_tx_label,
        "🤝 Agent များ",
        users_tab_label,
    ])

    with tab1:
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
                format_func=lambda x: {"ALL": "အားလုံး", "TODAY": "ယနေ့", "TOMORROW": "မနက်ဖြန်"}[x],
            )
        with col_f3:
            st.write("")
            if st.button("🔄 Refresh", use_container_width=True):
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
            st.info("ပွဲစဉ် မရှိပါ။")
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
                bet_closed, closed_reason = is_betting_closed(m, mid, store.get("results", {}), BET_CUTOFF_MINUTES)

                with st.container(border=True):
                    c_top1, c_top2 = st.columns([3, 2])
                    c_top1.markdown(f"**{comp_name}**")
                    c_top2.markdown(
                        f'<div class="match-time" style="text-align:right;">{date_lbl} • {time_lbl} MMT</div>',
                        unsafe_allow_html=True,
                    )

                    c_h, c_vs, c_a = st.columns([5, 1, 5])
                    c_h.markdown(f'<div class="team-name team-name-home">{html.escape(home)}</div>', unsafe_allow_html=True)
                    if score_pair is not None:
                        c_vs.markdown(f'<div class="vs-text"><b>{score_pair[0]} : {score_pair[1]}</b></div>', unsafe_allow_html=True)
                    else:
                        c_vs.markdown('<div class="vs-text">VS</div>', unsafe_allow_html=True)
                    c_a.markdown(f'<div class="team-name team-name-away">{html.escape(away)}</div>', unsafe_allow_html=True)

                    render_match_status_or_odds(odds, score_pair, bet_closed, closed_reason)

                    if not bet_closed:
                        exp_title = "✏️ ကြေးပြင်မည် & ရလဒ်ထည့်မည်" if is_custom_match else "✏️ ကြေးပြင်မည်"
                        with st.expander(exp_title):
                            with st.form(f"edit_odds_{mid}"):
                                fav_val = st.selectbox(
                                    "အပေါ်ကြေး",
                                    ["HOME", "AWAY", "EVEN"],
                                    index=["HOME", "AWAY", "EVEN"].index(odds.get("favorite", "HOME")) if odds else 0,
                                )
                                b_col, t_col = st.columns(2)
                                body_val = b_col.text_input("ဘော်ဒီကြေး", value=odds.get("body", "") if odds else "")
                                total_val = t_col.text_input("Over / Under ကြေး", value=odds.get("total", "") if odds else "")
                                note_val = st.text_input("မှတ်ချက်", value=odds.get("note", "") if odds else "")

                                r_chk = False
                                h_score_val = 0
                                a_score_val = 0
                                if is_custom_match:
                                    cur_ko_mmt = datetime.fromisoformat(m["utcDate"].replace("Z", "+00:00")).astimezone(MMT_TZ)
                                    cur_h12 = cur_ko_mmt.hour % 12 or 12
                                    cur_ampm = "PM" if cur_ko_mmt.hour >= 12 else "AM"
                                    cur_min_idx = min(11, cur_ko_mmt.minute // 5)
                                    st.caption("⏰ ပွဲစတင်ချိန် (MMT) ပြင်ရန်")
                                    ed_d = st.date_input("ရက်စွဲ", value=cur_ko_mmt.date(), key=f"ed_d_{mid}")
                                    et1, et2, et3 = st.columns([1, 1, 1.1])
                                    ed_h = et1.selectbox("နာရီ", list(range(1, 13)), index=cur_h12 - 1, key=f"ed_h_{mid}")
                                    ed_m = et2.selectbox("မိနစ်", [f"{x:02d}" for x in range(0, 60, 5)], index=cur_min_idx, key=f"ed_m_{mid}")
                                    ed_ap = et3.selectbox("AM/PM", ["PM", "AM"], index=0 if cur_ampm == "PM" else 1, key=f"ed_ap_{mid}")
                                    r_chk = st.checkbox("ပွဲပြီးဆုံးပြီ (ရလဒ် အတည်ပြုမည်)", value=(score_pair is not None))
                                    sc1, sc2 = st.columns(2)
                                    h_score_val = sc1.number_input(f"{home} ဂိုး", min_value=0, step=1, value=score_pair[0] if score_pair else 0)
                                    a_score_val = sc2.number_input(f"{away} ဂိုး", min_value=0, step=1, value=score_pair[1] if score_pair else 0)

                                if st.form_submit_button("သိမ်းဆည်းမည်", use_container_width=True):
                                    now_closed_adm, _ = is_betting_closed(m, mid, store.get("results", {}), BET_CUTOFF_MINUTES)
                                    if now_closed_adm:
                                        st.error("ကြေးပိတ်ချိန် ရောက်ရှိသွားပြီဖြစ်၍ ကြေးပြင်၍ မရတော့ပါ။")
                                    else:
                                        store["odds"][mid] = {
                                            "favorite": fav_val,
                                            "body": body_val.strip(),
                                            "total": total_val.strip(),
                                            "note": note_val.strip(),
                                        }
                                        if is_custom_match:
                                            new_hr24 = int(ed_h) % 12 + (12 if ed_ap == "PM" else 0)
                                            new_ko_dt = datetime(ed_d.year, ed_d.month, ed_d.day, new_hr24, int(ed_m), 0, tzinfo=MMT_TZ)
                                            new_ko_iso = new_ko_dt.astimezone(timezone.utc).isoformat()
                                            for cm in store["custom_matches"]:
                                                if str(cm.get("id")) == mid:
                                                    cm["utcDate"] = new_ko_iso
                                            store.setdefault("results", {})
                                            if r_chk:
                                                archive_custom_match_result(store, m, int(h_score_val), int(a_score_val))
                                            else:
                                                store["results"].pop(mid, None)
                                                store.get("archived_custom_matches", {}).pop(mid, None)
                                        save_store(store)
                                        st.rerun()
                    elif is_custom_match:
                        with st.expander("⚽ ရလဒ် (Score) ထည့်မည်"):
                            with st.form(f"edit_res_only_{mid}"):
                                r_chk = st.checkbox("ပွဲပြီးဆုံးပြီ (ရလဒ် အတည်ပြုမည်)", value=(score_pair is not None))
                                sc1, sc2 = st.columns(2)
                                h_score_val = sc1.number_input(f"{home} ဂိုး", min_value=0, step=1, value=score_pair[0] if score_pair else 0)
                                a_score_val = sc2.number_input(f"{away} ဂိုး", min_value=0, step=1, value=score_pair[1] if score_pair else 0)
                                if st.form_submit_button("ရလဒ် သိမ်းမည်", use_container_width=True):
                                    store.setdefault("results", {})
                                    if r_chk:
                                        archive_custom_match_result(store, m, int(h_score_val), int(a_score_val))
                                    else:
                                        store["results"].pop(mid, None)
                                        store.get("archived_custom_matches", {}).pop(mid, None)
                                    save_store(store)
                                    st.rerun()

                    if is_custom_match and st.button("🗑️ ပွဲဖျက်မည်", key=f"del_{mid}"):
                        store["custom_matches"] = [x for x in store["custom_matches"] if str(x["id"]) != mid]
                        store["odds"].pop(mid, None)
                        save_store(store)
                        st.rerun()

    with tab2:
        st.subheader(f"📋 Admin တိုက်ရိုက် User စလစ်များ (အများဆုံး {ADMIN_SLIP_HISTORY_LIMIT} စောင်)")
        slips = [
            s for s in store.get("slips", [])
            if isinstance(s, dict)
            and s.get("legs")
            and not s.get("agent_id")
            and not s.get("agent_username")
            and s.get("user_id") not in _ag_bound_uids
            and (s.get("username") or "").lower() not in _ag_bound_unames
        ]
        if not slips:
            st.info("စလစ် မရှိသေးပါ။")
        else:
            user_filter = st.selectbox(
                "User ရွေးရန်",
                ["ALL"] + sorted({s.get("username") or "unknown" for s in slips}),
            )
            shown_slips = [
                s for s in slips
                if user_filter == "ALL" or (s.get("username") or "unknown") == user_filter
            ]
            shown_slips.sort(key=lambda x: x["picked_at"], reverse=True)
            shown_slips = shown_slips[:ADMIN_SLIP_HISTORY_LIMIT]

            for raw_s in shown_slips:
                ev = evaluate_slip(raw_s, matches_lookup, store.get("results", {}))
                mode_lbl = "🎲 မောင်း" if ev["bet_mode"] == "ACCUMULATOR" else "1️⃣ Single"
                fee_pct = ev["fee_pct"]
                ag_tag = f" • Agent: @{raw_s.get('agent_username')}" if raw_s.get("agent_username") else ""
                with st.container(border=True):
                    if ev["is_finished"]:
                        mult_str = f"{ev['final_mult']:g} ဆ" if ev["final_mult"] is not None else "-"
                        pay_str = f"{ev['payout']:,.0f}" if ev["payout"] is not None else "0"
                        st.markdown(
                            f"**{mode_lbl}** — `@{raw_s.get('username') or 'guest'}`{ag_tag} | "
                            f"Stake: `{ev['stake']:,.0f}` | ရလဒ်ဆ: `{mult_str}` | ပြန်ရငွေ ({fee_pct}% ဖြတ်ပြီး): `{pay_str}`"
                        )
                    else:
                        st.markdown(
                            f"**{mode_lbl}** — `@{raw_s.get('username') or 'guest'}`{ag_tag} | "
                            f"Stake: `{ev['stake']:,.0f}` | နိုင်လျှင်ရမည် ({fee_pct}% ဖြတ်ပြီး): `{ev['max_possible_payout']:,.0f}`"
                        )
                    for lg in ev["legs"]:
                        st.markdown(
                            f"- {format_matchup_plain(lg)} ({lg['score_txt']}) "
                            f"→ `{format_leg_summary(lg)}` ({lg['status_lbl']})"
                        )
                    picked = datetime.fromisoformat(raw_s["picked_at"]).astimezone(MMT_TZ).strftime("%Y-%m-%d %I:%M %p")
                    st.caption(f"{picked}")
                    if st.button("🗑️ ဖျက်မည်", key=f"del_slip_{raw_s.get('slip_id', '')}_{raw_s['picked_at']}"):
                        record_slip_in_ledger(store, raw_s)
                        store["slips"] = [
                            x for x in store["slips"]
                            if not (x.get("slip_id") == raw_s.get("slip_id") and x["picked_at"] == raw_s["picked_at"])
                        ]
                        save_store(store)
                        st.rerun()

    with tab3:
        st.subheader("💳 Agent နှင့် Admin ကြား ငွေစာရင်း (သီးသန့်)")
        st.caption("💡 စည်းမျဉ်း: Agent ငွေသွင်းလျှင် **+40%** အပိုထည့်ပေးမည်ဖြစ်ပြီး၊ Agent ငွေထုတ်လျှင် **-40%** နုတ်ယူ၍ ရှင်းပေးပါမည်။")
        all_ag_txs = [t for t in store.get("agent_transactions", []) if isinstance(t, dict)]
        agents_list = store.get("agents", [])

        with st.expander("➕ Agent နှင့် ငွေတိုက်ရိုက် ထည့်ရန် / နုတ်ရန်"):
            if not agents_list:
                st.caption("Agent မရှိသေးပါ။")
            else:
                with st.form("admin_manual_agent_tx_form", clear_on_submit=True):
                    target_ag_uname = st.selectbox("Agent", [a["username"] for a in agents_list])
                    ag_adj_type = st.selectbox("အမျိုးအစား", ["DEPOSIT", "WITHDRAW"], key="a_adj_t", format_func=lambda x: "📥 Agent သို့ ငွေထည့် (+40% ပိုရမည်)" if x == "DEPOSIT" else "📤 Agent ထံမှ ငွေနုတ် (-40% နုတ်မည်)")
                    ag_adj_method = st.selectbox("စနစ်", ["KBZPay (KPay)", "WavePay", "Admin Adjust"], key="a_adj_m")
                    ag_adj_amount = st.number_input("ပမာဏ (ကျပ်)", min_value=100, step=500, value=10000, key="a_adj_a")
                    ag_adj_note = st.text_input("မှတ်ချက်", value="Admin Agent Adjust", key="a_adj_n")
                    if st.form_submit_button("အတည်ပြုမည်", use_container_width=True):
                        target_ag = next((a for a in agents_list if a["username"] == target_ag_uname), None)
                        if target_ag:
                            now_iso = datetime.now(MMT_TZ).isoformat()
                            base_a = float(ag_adj_amount)
                            if ag_adj_type == "DEPOSIT":
                                bonus_a, credited_a = calc_agent_deposit_credit(base_a)
                                deduct_a, net_pay_a = 0.0, 0.0
                            else:
                                bonus_a, credited_a = 0.0, 0.0
                                deduct_a, net_pay_a = calc_agent_withdraw_payout(base_a)
                            store.setdefault("agent_transactions", []).append({
                                "tx_id": f"AGT-ADM-{int(datetime.now().timestamp() * 1000)}",
                                "agent_id": target_ag["id"],
                                "agent_username": target_ag["username"],
                                "agent_name": target_ag.get("full_name") or target_ag["username"],
                                "tx_type": ag_adj_type,
                                "method": ag_adj_method,
                                "amount": base_a,
                                "bonus_amount": bonus_a,
                                "credited_amount": credited_a,
                                "deduct_amount": deduct_a,
                                "net_payout": net_pay_a,
                                "account_name": "Admin",
                                "account_phone": "-",
                                "ref_no": "ADMIN",
                                "note": ag_adj_note.strip()[:120],
                                "status": "APPROVED",
                                "created_at": now_iso,
                                "updated_at": now_iso,
                            })
                            save_store(store)
                            st.rerun()

        if not all_ag_txs:
            st.info("Agent ငွေစာရင်း မရှိသေးပါ။")
        else:
            af1, af2 = st.columns(2)
            ag_st_filter = af1.selectbox(
                "အခြေအနေ",
                ["PENDING", "ALL", "APPROVED", "REJECTED"],
                key="atx_st",
                format_func=lambda x: {"PENDING": "⏳ စောင့်ဆိုင်းဆဲ", "ALL": "အားလုံး", "APPROVED": "✅ အတည်ပြုပြီး", "REJECTED": "❌ ငြင်းပယ်ပြီး"}[x],
            )
            ag_tp_filter = af2.selectbox(
                "အမျိုးအစား",
                ["ALL", "DEPOSIT", "WITHDRAW"],
                key="atx_tp",
                format_func=lambda x: {"ALL": "အားလုံး", "DEPOSIT": "📥 ငွေသွင်း", "WITHDRAW": "📤 ငွေထုတ်"}[x],
            )
            filtered_ag_txs = [
                t for t in all_ag_txs
                if (ag_st_filter == "ALL" or t.get("status") == ag_st_filter)
                and (ag_tp_filter == "ALL" or t.get("tx_type") == ag_tp_filter)
            ]
            filtered_ag_txs.sort(key=lambda x: x.get("created_at", ""), reverse=True)

            for tx in filtered_ag_txs:
                tx_id = tx.get("tx_id")
                is_dep = (tx.get("tx_type") == "DEPOSIT")
                t_type_lbl = "📥 Agent ငွေသွင်း" if is_dep else "📤 Agent ငွေထုတ်"
                st_val = tx.get("status", "PENDING")
                created_str = datetime.fromisoformat(tx["created_at"]).astimezone(MMT_TZ).strftime("%Y-%m-%d %I:%M %p")
                amt_val = float(tx.get("amount", 0) or 0)
                if is_dep:
                    b_val, c_val = calc_agent_deposit_credit(amt_val)
                    if tx.get("credited_amount") is not None:
                        c_val = float(tx.get("credited_amount"))
                        b_val = round(c_val - amt_val, 2)
                    calc_line = f"သွင်းငွေ: **{amt_val:,.0f}** + 40% အပို (**{b_val:,.0f}**) = Agent ရရှိငွေ: **{c_val:,.0f} ကျပ်**"
                else:
                    d_val, p_val = calc_agent_withdraw_payout(amt_val)
                    if tx.get("net_payout") is not None:
                        p_val = float(tx.get("net_payout"))
                        d_val = round(amt_val - p_val, 2)
                    calc_line = f"ထုတ်ငွေ: **{amt_val:,.0f}** - 40% နုတ် (**{d_val:,.0f}**) = Admin လွှဲပေးရမည့်ငွေ: **{p_val:,.0f} ကျပ်**"

                with st.container(border=True):
                    c1, c2 = st.columns([3, 2])
                    c1.markdown(
                        f"**{t_type_lbl}** — Agent `@{tx.get('agent_username')}` | "
                        f"`{tx.get('method')}`"
                    )
                    c1.markdown(calc_line)
                    c2.markdown(f"<div style='text-align:right;'><code>{st_val}</code></div>", unsafe_allow_html=True)
                    st.caption(
                        f"{tx.get('account_name')} ({tx.get('account_phone')}) | "
                        f"Ref: `{tx.get('ref_no')}` | {created_str}"
                    )

                    if st_val == "PENDING":
                        b1, b2 = st.columns(2)
                        if b1.button("✅ အတည်ပြုမည်", key=f"app_atx_{tx_id}", use_container_width=True):
                            latest = load_store()
                            updated = False
                            for item in latest.get("agent_transactions", []):
                                if item.get("tx_id") == tx_id and item.get("status") == "PENDING":
                                    item["status"] = "APPROVED"
                                    item["updated_at"] = datetime.now(MMT_TZ).isoformat()
                                    updated = True
                            if updated:
                                append_audit_log(latest, "admin", "APPROVE_AGENT_TX", tx_id, f"@{tx.get('agent_username')} {tx.get('tx_type')} {amt_val:,.0f}")
                                save_store(latest)
                                st.session_state.store = latest
                            st.rerun()
                        if b2.button("❌ ငြင်းပယ်မည်", key=f"rej_atx_{tx_id}", use_container_width=True):
                            latest = load_store()
                            updated = False
                            for item in latest.get("agent_transactions", []):
                                if item.get("tx_id") == tx_id and item.get("status") == "PENDING":
                                    item["status"] = "REJECTED"
                                    item["updated_at"] = datetime.now(MMT_TZ).isoformat()
                                    updated = True
                            if updated:
                                append_audit_log(latest, "admin", "REJECT_AGENT_TX", tx_id, f"@{tx.get('agent_username')} {tx.get('tx_type')} {amt_val:,.0f}")
                                save_store(latest)
                                st.session_state.store = latest
                            st.rerun()

    with tab4:
        st.subheader("💰 Agent မရှိသော User များ၏ ငွေသွင်း / ငွေထုတ် (Admin တိုက်ရိုက်)")
        direct_users = [
            u for u in store.get("users", [])
            if isinstance(u, dict) and not u.get("agent_id") and not u.get("agent_username")
        ]

        with st.expander("➕ Agent မရှိသော User ထံ ငွေတိုက်ရိုက် ထည့်ရန် / နုတ်ရန်"):
            if not direct_users:
                st.caption("Agent မရှိသော User မရှိသေးပါ။")
            else:
                with st.form("admin_manual_direct_user_tx_form", clear_on_submit=True):
                    du_target = st.selectbox("User", [u["username"] for u in direct_users], key="du_t")
                    du_type = st.selectbox("အမျိုးအစား", ["DEPOSIT", "WITHDRAW"], key="du_tp", format_func=lambda x: "📥 ငွေထည့်" if x == "DEPOSIT" else "📤 ငွေနုတ်")
                    du_method = st.selectbox("စနစ်", ["KBZPay (KPay)", "WavePay", "Admin Adjust"], key="du_m")
                    du_amt = st.number_input("ပမာဏ (ကျပ်)", min_value=100, step=500, value=5000, key="du_a")
                    du_note = st.text_input("မှတ်ချက်", value="Admin Direct User Adjust", key="du_n")
                    if st.form_submit_button("အတည်ပြုမည်", use_container_width=True):
                        t_du = next((u for u in direct_users if u["username"] == du_target), None)
                        if t_du:
                            now_iso = datetime.now(MMT_TZ).isoformat()
                            store.setdefault("transactions", []).append({
                                "tx_id": f"ADM-DU-{int(datetime.now().timestamp() * 1000)}",
                                "user_id": t_du["id"],
                                "username": t_du["username"],
                                "user_name": t_du.get("full_name") or t_du["username"],
                                "agent_id": None,
                                "agent_username": None,
                                "tx_type": du_type,
                                "method": du_method,
                                "amount": float(du_amt),
                                "account_name": "Admin",
                                "account_phone": "-",
                                "ref_no": "ADMIN",
                                "note": du_note.strip()[:120],
                                "status": "APPROVED",
                                "created_at": now_iso,
                                "updated_at": now_iso,
                            })
                            save_store(store)
                            st.rerun()

        agent_bound_uids = {
            u.get("id") for u in store.get("users", [])
            if isinstance(u, dict) and (u.get("agent_id") or u.get("agent_username")) and u.get("id")
        }
        agent_bound_unames = {
            (u.get("username") or "").lower() for u in store.get("users", [])
            if isinstance(u, dict) and (u.get("agent_id") or u.get("agent_username")) and u.get("username")
        }
        direct_u_txs = [
            t for t in store.get("transactions", [])
            if isinstance(t, dict)
            and not t.get("agent_id")
            and not t.get("agent_username")
            and t.get("user_id") not in agent_bound_uids
            and (t.get("username") or "").lower() not in agent_bound_unames
        ]
        direct_u_txs.sort(key=lambda x: x.get("created_at", ""), reverse=True)

        if not direct_u_txs:
            st.info("Agent မရှိသော User ငွေသွင်း/ငွေထုတ် မှတ်တမ်း မရှိသေးပါ။")
        else:
            for tx in direct_u_txs:
                tx_id = tx.get("tx_id")
                t_lbl = "📥 ငွေသွင်း" if tx.get("tx_type") == "DEPOSIT" else "📤 ငွေထုတ်"
                st_val = tx.get("status", "PENDING")
                created_str = datetime.fromisoformat(tx["created_at"]).astimezone(MMT_TZ).strftime("%Y-%m-%d %I:%M %p")
                with st.container(border=True):
                    c1, c2 = st.columns([3, 2])
                    c1.markdown(f"**{t_lbl}** — User `@{tx.get('username')}` | `{tx.get('method')}` | **{tx.get('amount', 0):,.0f} ကျပ်**")
                    c2.markdown(f"<div style='text-align:right;'><code>{st_val}</code></div>", unsafe_allow_html=True)
                    st.caption(f"{tx.get('account_name')} ({tx.get('account_phone')}) | Ref: `{tx.get('ref_no')}` | {created_str}")
                    if st_val == "PENDING":
                        b1, b2 = st.columns(2)
                        if b1.button("✅ အတည်ပြုမည်", key=f"adm_app_dutx_{tx_id}", use_container_width=True):
                            latest = load_store()
                            updated = False
                            for item in latest.get("transactions", []):
                                if item.get("tx_id") == tx_id and item.get("status") == "PENDING":
                                    if item.get("tx_type") == "WITHDRAW":
                                        u_ref = next(
                                            (u for u in latest.get("users", []) if u.get("id") == item.get("user_id") or u.get("username") == item.get("username")),
                                            {"id": item.get("user_id"), "username": item.get("username")},
                                        )
                                        cur_bal = float(get_user_wallet_summary(latest, u_ref, matches_lookup)["balance"])
                                        if cur_bal < float(item.get("amount", 0) or 0):
                                            st.error("User လက်ကျန်ငွေ မလုံလောက်ပါ။")
                                            st.stop()
                                    item["status"] = "APPROVED"
                                    item["updated_at"] = datetime.now(MMT_TZ).isoformat()
                                    updated = True
                            if updated:
                                append_audit_log(latest, "admin", "APPROVE_USER_TX", tx_id, f"@{tx.get('username')} {tx.get('tx_type')} {float(tx.get('amount', 0)):,.0f}")
                                save_store(latest)
                                st.session_state.store = latest
                            st.rerun()
                        if b2.button("❌ ငြင်းပယ်မည်", key=f"adm_rej_dutx_{tx_id}", use_container_width=True):
                            latest = load_store()
                            updated = False
                            for item in latest.get("transactions", []):
                                if item.get("tx_id") == tx_id and item.get("status") == "PENDING":
                                    item["status"] = "REJECTED"
                                    item["updated_at"] = datetime.now(MMT_TZ).isoformat()
                                    updated = True
                            if updated:
                                append_audit_log(latest, "admin", "REJECT_USER_TX", tx_id, f"@{tx.get('username')} {tx.get('tx_type')} {float(tx.get('amount', 0)):,.0f}")
                                save_store(latest)
                                st.session_state.store = latest
                            st.rerun()

    with tab5:
        st.subheader("🤝 Agent များ ထိန်းချုပ်ရန်")
        st.caption("Agent လင့်ခ်: `?agent=1` သို့မဟုတ် `?mode=agent` (သို့မဟုတ် `AGENT_QUERY_KEY` သတ်မှတ်ထားပါက `?ak=...`)")

        with st.expander("➕ Agent အသစ်ဖန်တီးရန်"):
            if "new_agent_code_draft" not in st.session_state:
                st.session_state.new_agent_code_draft = generate_unique_agent_code(store)

            g_col1, g_col2 = st.columns([3, 1.3])
            g_col1.caption(f"လက်ရှိ Auto Code: `{st.session_state.new_agent_code_draft}`")
            if g_col2.button("🎲 Code အသစ်ထုတ်မည်", key="btn_gen_ag_code", use_container_width=True):
                st.session_state.new_agent_code_draft = generate_unique_agent_code(store)
                st.rerun()

            with st.form("admin_create_agent_form", clear_on_submit=True):
                ag_n = st.text_input("Agent အမည်")
                ag_u = st.text_input("Agent Username")
                ag_code_in = st.text_input(
                    "Agent Code (User များ ထည့်သွင်းရမည့် ကုဒ်)",
                    value=st.session_state.new_agent_code_draft,
                    placeholder="ဥပမာ - AG00001",
                )
                ag_p = st.text_input("Agent ဖုန်းနံပါတ် (User များ ငွေသွင်း/ထုတ်ရမည့် နံပါတ်)")
                ag_pw = st.text_input("Password (၆ လုံးအထက်)", type="password")
                if st.form_submit_button("Agent ဖန်တီးမည်", use_container_width=True):
                    ok, msg = create_agent(store, ag_u, ag_pw, ag_n, ag_p, agent_code=ag_code_in)
                    if ok:
                        st.session_state.new_agent_code_draft = generate_unique_agent_code(store)
                        st.success(msg)
                        st.rerun()
                    else:
                        st.error(msg)
        with st.expander("📞 Admin ငွေသွင်း/ထုတ် အပိုဖုန်းနံပါတ်များ စီမံရန်"):
            adm_extras = store.setdefault("admin_extra_phones", [])
            st.markdown(f"**လက်ရှိ အသုံးပြုနေသော နံပါတ်များ:** `{format_all_payment_phones(ADMIN_PAYMENT_ACCOUNTS_TEXT, adm_extras)}`")

            with st.form("add_admin_extra_phone_form", clear_on_submit=True):
                new_adm_phone = st.text_input("အပို ဖုန်းနံပါတ် / Payment အချက်အလက် ထည့်ရန်", placeholder="ဥပမာ - 09xxxxxxxxx (KPay / WavePay)")
                if st.form_submit_button("➕ အပိုနံပါတ် ထည့်မည်", use_container_width=True):
                    clean_ap = (new_adm_phone or "").strip()
                    if not clean_ap:
                        st.error("ဖုန်းနံပါတ် သို့မဟုတ် အချက်အလက် ထည့်ပါ။")
                    elif clean_ap in adm_extras:
                        st.warning("ဤနံပါတ် ထည့်ပြီးသား ဖြစ်ပါသည်။")
                    else:
                        adm_extras.append(clean_ap)
                        append_audit_log(store, "admin", "ADD_ADMIN_EXTRA_PHONE", clean_ap, "Added extra deposit/withdraw phone")
                        save_store(store)
                        st.success("Admin အပိုဖုန်းနံပါတ် ထည့်ပြီးပါပြီ။")
                        st.rerun()

        if adm_extras:
            for idx_p, p_item in enumerate(list(adm_extras)):
                pc1, pc2 = st.columns([4, 1])
                pc1.markdown(f"- `{p_item}`")
                if pc2.button("🗑️", key=f"del_adm_ep_{idx_p}", use_container_width=True):
                    adm_extras.pop(idx_p)
                    save_store(store)
                    st.rerun()         

        agents = store.get("agents", [])
        if not agents:
            st.info("Agent မရှိသေးပါ။")
        else:
            for idx, ag in enumerate(agents):
                aid = ag["id"]
                auname = ag["username"]
                acode = get_agent_code(ag)
                aw = get_agent_own_wallet_summary(store, ag, matches_lookup, store.get("results", {}))
                ad = get_agent_downline_summary(store, ag, matches_lookup, store.get("results", {}))
                astatus = ag.get("status", "active")

                with st.container(border=True):
                    c1, c2 = st.columns([3, 2])
                    c1.markdown(f"**{ag.get('full_name') or auname}** (`@{auname}`) • Code: `{acode}`")
                    c1.caption(
                        f"📞 နံပါတ်: `{ag.get('phone') or '-'}` • 👥 User: {ad['user_count']} • "
                        f"Agent လက်ကျန်ငွေ: **{aw['balance']:,.0f} ကျပ်**"
                    )
                    c2.markdown(f"`{'ACTIVE' if astatus == 'active' else 'SUSPENDED'}`")

                    act1, act2, act3 = st.columns(3)
                    t_lbl = "⛔ ပိတ်မည်" if astatus == "active" else "✅ ပြန်ဖွင့်မည်"
                    if act1.button(t_lbl, key=f"tog_ag_{aid}", use_container_width=True):
                        store["agents"][idx]["status"] = "suspended" if astatus == "active" else "active"
                        save_store(store)
                        st.rerun()

                    with act2.popover("🔑 Reset Pass"):
                        n_ag_pw = st.text_input("Password အသစ်", key=f"nagpw_{aid}", type="password")
                        if st.button("ပြောင်းမည်", key=f"save_agpw_{aid}"):
                            if len(n_ag_pw.strip()) >= 6:
                                s_val, h_val = hash_secret_pbkdf2(n_ag_pw.strip())
                                store["agents"][idx]["hash_algo"] = "pbkdf2_sha256"
                                store["agents"][idx]["salt"] = s_val
                                store["agents"][idx]["password_hash"] = h_val
                                save_store(store)
                                st.success("ပြောင်းပြီးပါပြီ")
                            else:
                                st.error("၆ လုံးအထက် ထည့်ပါ။")

                    if act3.button("🗑️ ဖျက်မည်", key=f"del_ag_{aid}", use_container_width=True):
                        store["agents"] = [x for x in store["agents"] if x["id"] != aid]
                        store["agent_transactions"] = [
                            t for t in store.get("agent_transactions", [])
                            if t.get("agent_id") != aid and t.get("agent_username") != auname
                        ]
                        save_store(store)
                        st.rerun()

    with tab6:
        st.subheader("👥 User များ စီမံရန် (ပြင်ဆင် / ဖျက်ပစ်)")

        users_list = [u for u in store.get("users", []) if isinstance(u, dict)]
        if not users_list:
            st.info("User အကောင့် မရှိသေးပါ။")
        else:
            agent_by_id = {a.get("id"): a for a in store.get("agents", []) if isinstance(a, dict)}
            agent_options = ["NONE"] + [a.get("id") for a in store.get("agents", []) if isinstance(a, dict) and a.get("id")]

            def _fmt_agent_opt(aid_val: str) -> str:
                if aid_val == "NONE":
                    return "Admin တိုက်ရိုက် (Agent မရှိ)"
                ag_obj = agent_by_id.get(aid_val) or {}
                return f"@{ag_obj.get('username', aid_val)} ({get_agent_code(ag_obj)})"

            u_col1, u_col2 = st.columns([2, 1.5])
            u_search = u_col1.text_input("🔍 Username / အမည် / ဖုန်း ရှာရန်", placeholder="ရှာလိုသည့်စာသား ရိုက်ထည့်ပါ").strip().lower()
            u_scope = u_col2.selectbox(
                "အမျိုးအစား",
                ["ALL", "DIRECT", "AGENT"],
                format_func=lambda x: {"ALL": "အားလုံး", "DIRECT": "Admin တိုက်ရိုက် User", "AGENT": "Agent အောက် User"}[x],
            )

            matched_users = []
            for u in users_list:
                has_ag = bool(u.get("agent_id") or u.get("agent_username"))
                if u_scope == "DIRECT" and has_ag:
                    continue
                if u_scope == "AGENT" and not has_ag:
                    continue
                haystack = f"{u.get('username', '')} {u.get('full_name', '')} {u.get('phone', '')}".lower()
                if u_search and u_search not in haystack:
                    continue
                matched_users.append(u)

            if not matched_users:
                st.info("ကိုက်ညီသော User မရှိပါ။")
            else:
                for u in matched_users:
                    uid = u.get("id")
                    uname = u.get("username", "")
                    u_idx = next((i for i, item in enumerate(store.get("users", [])) if isinstance(item, dict) and item.get("id") == uid), None)
                    if u_idx is None:
                        continue

                    uw = get_user_wallet_summary(store, u, matches_lookup)
                    ustatus = u.get("status", "active")
                    ag_label = f"Agent: `@{u.get('agent_username')}`" if u.get("agent_username") else "Admin တိုက်ရိုက်"

                    with st.container(border=True):
                        c1, c2 = st.columns([3, 2])
                        c1.markdown(f"**{html.escape(str(u.get('full_name') or uname))}** (`@{html.escape(str(uname))}`) • {ag_label}")
                        c1.caption(
                            f"📞 `{u.get('phone') or '-'}` • 💰 လက်ကျန်ငွေ: **{uw['balance']:,.0f} ကျပ်** • "
                            f"📥 သွင်းပြီး: {uw['approved_deposit']:,.0f} • 📤 ထုတ်ပြီး: {uw['approved_withdraw']:,.0f}"
                        )
                        c2.markdown(f"<div style='text-align:right;'><code>{'ACTIVE' if ustatus == 'active' else 'SUSPENDED'}</code></div>", unsafe_allow_html=True)

                        with st.expander("✏️ အချက်အလက် ပြင်မည်"):
                            with st.form(f"adm_edit_user_{uid}"):
                                e_name = st.text_input("အမည်", value=u.get("full_name") or "")
                                e_phone = st.text_input("ဖုန်းနံပါတ်", value=u.get("phone") or "")
                                e_status = st.selectbox(
                                    "Status",
                                    ["active", "suspended"],
                                    index=0 if ustatus == "active" else 1,
                                    format_func=lambda s: "ACTIVE (အသုံးပြုနိုင်)" if s == "active" else "SUSPENDED (ပိတ်ထား)",
                                )
                                cur_ag_id = u.get("agent_id") if u.get("agent_id") in agent_by_id else "NONE"
                                e_ag_id = st.selectbox(
                                    "ချိတ်ဆက်ထားသော Agent",
                                    agent_options,
                                    index=agent_options.index(cur_ag_id),
                                    format_func=_fmt_agent_opt,
                                )

                                if st.form_submit_button("💾 ပြင်ဆင်ချက် သိမ်းမည်", use_container_width=True):
                                    clean_p = (e_phone or "").strip()
                                    if clean_p and not is_valid_mm_phone(clean_p):
                                        st.error("ဖုန်းနံပါတ် ပုံစံ မမှန်ကန်ပါ (ဥပမာ - 09xxxxxxxxx)။")
                                    else:
                                        chosen_ag = agent_by_id.get(e_ag_id) if e_ag_id != "NONE" else None
                                        new_ag_id = chosen_ag.get("id") if chosen_ag else None
                                        new_ag_uname = chosen_ag.get("username") if chosen_ag else None

                                        store["users"][u_idx]["full_name"] = (e_name or "").strip()[:50] or uname
                                        store["users"][u_idx]["phone"] = clean_p
                                        store["users"][u_idx]["status"] = e_status
                                        store["users"][u_idx]["agent_id"] = new_ag_id
                                        store["users"][u_idx]["agent_username"] = new_ag_uname

                                        u_lower = uname.lower()
                                        for tx_item in store.get("transactions", []):
                                            if isinstance(tx_item, dict) and (
                                                tx_item.get("user_id") == uid or (tx_item.get("username") or "").lower() == u_lower
                                            ):
                                                tx_item["agent_id"] = new_ag_id
                                                tx_item["agent_username"] = new_ag_uname
                                        for slip_item in store.get("slips", []):
                                            if isinstance(slip_item, dict) and (
                                                slip_item.get("user_id") == uid or (slip_item.get("username") or "").lower() == u_lower
                                            ):
                                                slip_item["agent_id"] = new_ag_id
                                                slip_item["agent_username"] = new_ag_uname
                                        for led_item in store.get("bet_ledger", []):
                                            if isinstance(led_item, dict) and (
                                                led_item.get("user_id") == uid or (led_item.get("username") or "").lower() == u_lower
                                            ):
                                                led_item["agent_id"] = new_ag_id
                                                led_item["agent_username"] = new_ag_uname

                                        if st.session_state.get("current_user") and st.session_state["current_user"].get("id") == uid:
                                            st.session_state["current_user"] = store["users"][u_idx]

                                        save_store(store)
                                        st.success(f"@{uname} ၏ အချက်အလက် ပြင်ဆင်ပြီးပါပြီ။")
                                        st.rerun()

                        b1, b2, b3 = st.columns(3)
                        t_lbl = "⛔ ပိတ်မည်" if ustatus == "active" else "✅ ပြန်ဖွင့်မည်"
                        if b1.button(t_lbl, key=f"adm_tog_u_{uid}", use_container_width=True):
                            store["users"][u_idx]["status"] = "suspended" if ustatus == "active" else "active"
                            save_store(store)
                            st.rerun()

                        with b2.popover("🔑 Reset Pass"):
                            new_upw = st.text_input("Password အသစ်", key=f"adm_npw_{uid}", type="password")
                            if st.button("ပြောင်းမည်", key=f"adm_spw_{uid}"):
                                if len(new_upw.strip()) >= 6:
                                    s_v, h_v = hash_secret_pbkdf2(new_upw.strip())
                                    store["users"][u_idx]["hash_algo"] = "pbkdf2_sha256"
                                    store["users"][u_idx]["salt"] = s_v
                                    store["users"][u_idx]["password_hash"] = h_v
                                    save_store(store)
                                    st.success("Password ပြောင်းပြီးပါပြီ။")
                                else:
                                    st.error("အနည်းဆုံး ၆ လုံး ထည့်ပါ။")

                        if b3.button("🗑️ ဖျက်မည်", key=f"adm_del_u_{uid}", use_container_width=True):
                            u_lower = uname.lower()
                            store["users"] = [x for x in store.get("users", []) if isinstance(x, dict) and x.get("id") != uid]
                            store["slips"] = [
                                s for s in store.get("slips", [])
                                if isinstance(s, dict) and s.get("user_id") != uid and (s.get("username") or "").lower() != u_lower
                            ]
                            store["bet_ledger"] = [
                                b for b in store.get("bet_ledger", [])
                                if isinstance(b, dict) and b.get("user_id") != uid and (b.get("username") or "").lower() != u_lower
                            ]
                            store["transactions"] = [
                                t for t in store.get("transactions", [])
                                if isinstance(t, dict) and t.get("user_id") != uid and (t.get("username") or "").lower() != u_lower
                            ]
                            if st.session_state.get("current_user") and st.session_state["current_user"].get("id") == uid:
                                st.session_state["current_user"] = None
                            append_audit_log(store, "admin", "DELETE_USER", f"@{uname}", f"id={uid}")
                            save_store(store)
                            st.rerun()

        st.divider()
        st.subheader("🛡️ Security Audit Log")
        audit_entries = [x for x in store.get("audit_logs", []) if isinstance(x, dict)]

        if not audit_entries:
            st.caption("Audit log မှတ်တမ်း မရှိသေးပါ။")
        else:
            def _extract_dmy(entry: dict) -> tuple[str, str, str, str]:
                d_val = str(entry.get("day") or "").zfill(2) if entry.get("day") else ""
                m_val = str(entry.get("month") or "").zfill(2) if entry.get("month") else ""
                y_val = str(entry.get("year") or "")
                if not (d_val and m_val and y_val):
                    raw_at = entry.get("at") or ""
                    try:
                        dt_obj = datetime.fromisoformat(str(raw_at)).astimezone(MMT_TZ)
                        d_val = dt_obj.strftime("%d")
                        m_val = dt_obj.strftime("%m")
                        y_val = dt_obj.strftime("%Y")
                    except Exception:
                        d_val, m_val, y_val = "--", "--", "----"
                return d_val, m_val, y_val, f"{d_val}/{m_val}/{y_val}"

            enriched_logs = []
            for item in reversed(audit_entries):
                d_v, m_v, y_v, dmy_v = _extract_dmy(item)
                enriched_logs.append((item, d_v, m_v, y_v, dmy_v))

            available_dates = []
            seen_dates = set()
            for _, _, _, _, dmy_v in enriched_logs:
                if dmy_v != "--/--/----" and dmy_v not in seen_dates:
                    seen_dates.add(dmy_v)
                    available_dates.append(dmy_v)

            selected_log_date = st.selectbox(
                "📅 နေ့ / လ / နှစ် ရွေးချယ်ရန်",
                ["ALL"] + available_dates,
                format_func=lambda x: "ရက်စွဲအားလုံး" if x == "ALL" else x,
                key="audit_log_date_filter",
                )

            shown_logs = [
                row for row in enriched_logs
                if selected_log_date == "ALL" or row[4] == selected_log_date
            ][:50]

            if not shown_logs:
                st.caption("ရွေးချယ်ထားသော ရက်စွဲအတွက် Audit log မရှိပါ။")
            else:
                for log_item, d_v, m_v, y_v, _ in shown_logs:
                    time_part = str(log_item.get("at", ""))[11:19]
                    st.caption(
                        f"`နေ့:{d_v} / လ:{m_v} / နှစ်:{y_v}` `{time_part}` • "
                        f"**{html.escape(str(log_item.get('actor', '')))}** "
                        f"→ `{html.escape(str(log_item.get('action', '')))}` • "
                        f"`{html.escape(str(log_item.get('target', '')))}` "
                        f"{html.escape(str(log_item.get('detail', '')))}"
                    )

elif current_agent:
    ag_top_c1, ag_top_c2 = st.columns([4, 1.2])
    ag_top_c1.caption("🔄 User ငွေသွင်း/ထုတ် နှင့် စလစ်အသစ်များ စစ်ဆေးရန် Refresh နှိပ်ပါ။")
    if ag_top_c2.button("🔄 Refresh", key="agent_page_refresh", use_container_width=True):
        st.session_state.store = load_store()
        st.rerun()

    pending_my_user_tx = sum(
        1 for t in store.get("transactions", [])
        if isinstance(t, dict)
        and t.get("status") == "PENDING"
        and (
            t.get("agent_id") == current_agent["id"]
            or (t.get("agent_username") or "").lower() == (current_agent["username"] or "").lower()
            or (t.get("username") or "").lower() in {
                (u.get("username") or "").lower() for u in agent_downline["users"]
            }
        )
    )
    utx_tab_lbl = f"💳 User ငွေသွင်း/ထုတ် ({pending_my_user_tx})" if pending_my_user_tx else "💳 User ငွေသွင်း/ထုတ်"

    ag_tab1, ag_tab2, ag_tab3, ag_tab4 = st.tabs([
        "👥 ကျွန်ုပ်၏ User များ",
        "📋 User စလစ်များ",
        utx_tab_lbl,
        "🏦 Agent ငွေစာရင်း (Admin နှင့်)",
    ])

    with ag_tab1:
        st.subheader(f"👥 Agent (@{current_agent['username']}) အောက်ရှိ User များ")
        st.caption(
            f"🔑 Agent Code: `{get_agent_code(current_agent)}` • "
            f"📞 ငွေသွင်း/ငွေထုတ် နံပါတ်: `{current_agent.get('phone') or '-'}`"
        )

        with st.expander("➕ User အသစ် ထည့်မည်"):
            with st.form("agent_add_user_form", clear_on_submit=True):
                au_name = st.text_input("အမည်")
                au_user = st.text_input("Username")
                au_phone = st.text_input("ဖုန်းနံပါတ်")
                au_pass = st.text_input("Password (၆ လုံးအထက်)", type="password")
                au_ag_code = st.text_input("Agent Code အတည်ပြုရန်", value=get_agent_code(current_agent))
                if st.form_submit_button("✅ User ထည့်မည်", use_container_width=True):
                    matched_code_ag = find_agent_by_code(store, au_ag_code)
                    if not matched_code_ag or matched_code_ag.get("id") != current_agent.get("id"):
                        st.error("သင့် Agent Code ကို မှန်ကန်စွာ ထည့်သွင်းပါ။")
                    else:
                        ok, msg = register_user(store, au_user, au_pass, au_name, au_phone, agent_obj=current_agent)
                        if ok:
                            st.success(msg)
                            st.rerun()
                        else:
                            st.error(msg)

        my_users = agent_downline["users"]
        if not my_users:
            st.info("သင့်အောက်တွင် User မရှိသေးပါ။")
        else:
            for u in my_users:
                uid = u["id"]
                uname = u["username"]
                u_idx = next((i for i, item in enumerate(store.get("users", [])) if item.get("id") == uid), None)
                uw = get_user_wallet_summary(store, u, matches_lookup)
                ustatus = u.get("status", "active")

                with st.container(border=True):
                    c1, c2 = st.columns([3, 2])
                    c1.markdown(f"**{u.get('full_name') or uname}** (`@{uname}`)")
                    c1.caption(f"📞 {u.get('phone') or '-'} • လက်ကျန်ငွေ: **{uw['balance']:,.0f} ကျပ်**")
                    c2.markdown(f"`{'ACTIVE' if ustatus == 'active' else 'SUSPENDED'}`")

                    if u_idx is not None:
                        b1, b2, b3 = st.columns(3)
                        t_lbl = "⛔ ပိတ်မည်" if ustatus == "active" else "✅ ပြန်ဖွင့်မည်"
                        if b1.button(t_lbl, key=f"ag_tog_u_{uid}", use_container_width=True):
                            store["users"][u_idx]["status"] = "suspended" if ustatus == "active" else "active"
                            save_store(store)
                            st.rerun()

                        with b2.popover("🔑 Reset Pass"):
                            new_upw = st.text_input("Password အသစ်", key=f"ag_npw_{uid}", type="password")
                            if st.button("ပြောင်းမည်", key=f"ag_spw_{uid}"):
                                if len(new_upw.strip()) >= 6:
                                    s_v, h_v = hash_secret_pbkdf2(new_upw.strip())
                                    store["users"][u_idx]["hash_algo"] = "pbkdf2_sha256"
                                    store["users"][u_idx]["salt"] = s_v
                                    store["users"][u_idx]["password_hash"] = h_v
                                    save_store(store)
                                    st.success("ပြောင်းပြီးပါပြီ")
                                else:
                                    st.error("၆ လုံးအထက် ထည့်ပါ။")

                        if b3.button("🗑️ ဖျက်မည်", key=f"ag_del_u_{uid}", use_container_width=True):
                            store["users"] = [x for x in store["users"] if x.get("id") != uid]
                            store["slips"] = [s for s in store.get("slips", []) if s.get("user_id") != uid and s.get("username") != uname]
                            store["bet_ledger"] = [b for b in store.get("bet_ledger", []) if b.get("user_id") != uid and b.get("username") != uname]
                            store["transactions"] = [t for t in store.get("transactions", []) if t.get("user_id") != uid and t.get("username") != uname]
                            save_store(store)
                            st.rerun()

    with ag_tab2:
        st.subheader(f"📋 ကျွန်ုပ်၏ User များ တင်ထားသော စလစ်များ (အများဆုံး {ADMIN_SLIP_HISTORY_LIMIT} စောင်)")
        my_u_ids_slip = {u.get("id") for u in agent_downline["users"] if u.get("id")}
        my_u_names_slip = {(u.get("username") or "").lower() for u in agent_downline["users"] if u.get("username")}
        ag_user_slips = [
            s for s in store.get("slips", [])
            if isinstance(s, dict)
            and s.get("legs")
            and (
                s.get("agent_id") == current_agent["id"]
                or (s.get("agent_username") or "").lower() == (current_agent["username"] or "").lower()
                or s.get("user_id") in my_u_ids_slip
                or (s.get("username") or "").lower() in my_u_names_slip
            )
        ]
        ag_user_slips.sort(key=lambda x: x.get("picked_at", ""), reverse=True)

        if not ag_user_slips:
            st.info("သင့် User များ၏ စလစ် မရှိသေးပါ။")
        else:
            f_col1, f_col2 = st.columns(2)
            ag_u_filter = f_col1.selectbox(
                "User ရွေးရန်",
                ["ALL"] + sorted({s.get("username") or "unknown" for s in ag_user_slips}),
                key="ag_slip_u_filter",
            )
            ag_st_slip_filter = f_col2.selectbox(
                "အခြေအနေ",
                ["ALL", "PENDING", "WIN", "LOSE"],
                key="ag_slip_st_filter",
                format_func=lambda x: {"ALL": "အားလုံး", "PENDING": "⏳ စောင့်ဆိုင်းဆဲ", "WIN": "🏆 အနိုင်", "LOSE": "❌ အရှုံး"}[x],
            )

            shown_ag_slips = []
            for raw_s in ag_user_slips:
                if ag_u_filter != "ALL" and (raw_s.get("username") or "unknown") != ag_u_filter:
                    continue
                ev = evaluate_slip(raw_s, matches_lookup, store.get("results", {}))
                if ag_st_slip_filter != "ALL" and ev["overall_status"] != ag_st_slip_filter:
                    continue
                shown_ag_slips.append((raw_s, ev))

            if not shown_ag_slips:
                st.info("ရွေးချယ်ထားသော စလစ် မရှိပါ။")
            else:
                for raw_s, ev in shown_ag_slips[:ADMIN_SLIP_HISTORY_LIMIT]:
                    mode_lbl = "🎲 မောင်း" if ev["bet_mode"] == "ACCUMULATOR" else "1️⃣ Single"
                    fee_pct = ev["fee_pct"]
                    st_badge = {"PENDING": "⏳ စောင့်ဆိုင်းဆဲ", "WIN": "🏆 အနိုင်", "LOSE": "❌ အရှုံး"}.get(ev["overall_status"], ev["overall_status"])
                    with st.container(border=True):
                        if ev["is_finished"]:
                            mult_str = f"{ev['final_mult']:g} ဆ" if ev["final_mult"] is not None else "-"
                            pay_str = f"{ev['payout']:,.0f}" if ev["payout"] is not None else "0"
                            st.markdown(
                                f"**{mode_lbl}** — User `@{raw_s.get('username') or 'guest'}` | **{st_badge}** | "
                                f"Stake: `{ev['stake']:,.0f}` | ရလဒ်ဆ: `{mult_str}` | ပြန်ရငွေ ({fee_pct}% ဖြတ်ပြီး): `{pay_str}`"
                            )
                        else:
                            st.markdown(
                                f"**{mode_lbl}** — User `@{raw_s.get('username') or 'guest'}` | **{st_badge}** | "
                                f"Stake: `{ev['stake']:,.0f}` | နိုင်လျှင်ရမည် ({fee_pct}% ဖြတ်ပြီး): `{ev['max_possible_payout']:,.0f}`"
                            )
                        for lg in ev["legs"]:
                            st.markdown(
                                f"- {format_matchup_plain(lg)} ({lg['score_txt']}) "
                                f"→ `{format_leg_summary(lg)}` ({lg['status_lbl']})"
                            )
                        picked = datetime.fromisoformat(raw_s["picked_at"]).astimezone(MMT_TZ).strftime("%Y-%m-%d %I:%M %p")
                        st.caption(f"Slip ID: `{raw_s.get('slip_id', '-')}` • {picked}")

                        if st.button("🗑️ ဖျက်မည်", key=f"ag_del_slip_{raw_s.get('slip_id', '')}_{raw_s['picked_at']}"):
                            latest = load_store()
                            record_slip_in_ledger(latest, raw_s)
                            latest["slips"] = [
                                x for x in latest.get("slips", [])
                                if not (x.get("slip_id") == raw_s.get("slip_id") and x.get("picked_at") == raw_s["picked_at"])
                            ]
                            append_audit_log(
                                latest,
                                f"agent:{current_agent['username']}",
                                "DELETE_USER_SLIP",
                                str(raw_s.get("slip_id", "-")),
                                f"user=@{raw_s.get('username')}",
                            )
                            save_store(latest)
                            st.session_state.store = latest
                            st.rerun()

    with ag_tab3:
        st.subheader("💳 သင့် User များ၏ ငွေသွင်း / ငွေထုတ်")
        st.caption(
            "💡 User ထံ ငွေထည့်ပေးလျှင် (Deposit) သင့် Agent လက်ကျန်ငွေ လျော့သွားမည်ဖြစ်ပြီး၊ "
            "User ထံမှ ငွေပြန်နုတ်/ထုတ်ပေးလျှင် (Withdraw) သင့် Agent လက်ကျန်ငွေ ပြန်တိုးလာပါမည်။"
        )
        m1, m2, m3 = st.columns(3)
        m1.metric("💰 Agent လက်ကျန်ငွေ", f"{agent_own_wallet['balance']:,.0f}")
        m2.metric("📥 User ထံထည့်ပေးငွေ (-)", f"{agent_downline['approved_user_dep']:,.0f}")
        m3.metric("📤 User ထံမှပြန်နုတ်ငွေ (+)", f"{agent_downline['approved_user_wd']:,.0f}")

        if float(agent_own_wallet["balance"]) <= 0:
            st.warning("⚠️ သင့် Agent လက်ကျန်ငွေ မရှိသေးပါ။ User ထံ ငွေထည့်ပေးနိုင်ရန် Admin ထံမှ ငွေအရင်သွင်းပါ။")

        if agent_downline["users"]:
            with st.expander("➕ သင့် User ထံ ငွေတိုက်ရိုက် ထည့်ရန် / နုတ်ရန်"):
                with st.form("agent_manual_user_tx_form", clear_on_submit=True):
                    target_u_name = st.selectbox("User", [u["username"] for u in agent_downline["users"]])
                    u_adj_type = st.selectbox("အမျိုးအစား", ["DEPOSIT", "WITHDRAW"], format_func=lambda x: "📥 User ထံ ငွေထည့် (Agent ငွေလျော့မည်)" if x == "DEPOSIT" else "📤 User ထံမှ ငွေနုတ် (Agent ငွေတိုးမည်)")
                    u_adj_method = st.selectbox("စနစ်", ["KBZPay (KPay)", "WavePay", "Agent Adjust"])
                    u_adj_amt = st.number_input("ပမာဏ (ကျပ်)", min_value=100, step=500, value=5000)
                    u_adj_note = st.text_input("မှတ်ချက်", value=f"Agent @{current_agent['username']}")
                    if st.form_submit_button("အတည်ပြုမည်", use_container_width=True):
                        fresh_ag_w = get_agent_own_wallet_summary(store, current_agent)
                        t_user = next((u for u in agent_downline["users"] if u["username"] == target_u_name), None)
                        if not t_user:
                            st.error("User ရှာမတွေ့ပါ။")
                        elif u_adj_type == "DEPOSIT" and float(fresh_ag_w["balance"]) < float(u_adj_amt):
                            st.error("Agent လက်ကျန်ငွေ မလုံလောက်ပါ။ Admin ထံမှ ငွေအရင်သွင်းပါ။")
                        elif u_adj_type == "WITHDRAW" and float(get_user_wallet_summary(store, t_user, matches_lookup)["balance"]) < float(u_adj_amt):
                            st.error("User လက်ကျန်ငွေ မလုံလောက်ပါ။")
                        else:
                            now_iso = datetime.now(MMT_TZ).isoformat()
                            store.setdefault("transactions", []).append({
                                "tx_id": f"AGT-U-{int(datetime.now().timestamp() * 1000)}",
                                "user_id": t_user["id"],
                                "username": t_user["username"],
                                "user_name": t_user.get("full_name") or t_user["username"],
                                "agent_id": current_agent["id"],
                                "agent_username": current_agent["username"],
                                "tx_type": u_adj_type,
                                "method": u_adj_method,
                                "amount": float(u_adj_amt),
                                "account_name": current_agent.get("full_name") or current_agent["username"],
                                "account_phone": current_agent.get("phone") or "-",
                                "ref_no": "AGENT",
                                "note": u_adj_note.strip()[:120],
                                "status": "APPROVED",
                                "created_at": now_iso,
                                "updated_at": now_iso,
                            })
                            save_store(store)
                            st.rerun()

        my_u_ids = {u.get("id") for u in agent_downline["users"] if u.get("id")}
        my_u_names = {(u.get("username") or "").lower() for u in agent_downline["users"] if u.get("username")}
        my_u_txs = [
            t for t in store.get("transactions", [])
            if isinstance(t, dict)
            and (
                t.get("agent_id") == current_agent["id"]
                or (t.get("agent_username") or "").lower() == (current_agent["username"] or "").lower()
                or t.get("user_id") in my_u_ids
                or (t.get("username") or "").lower() in my_u_names
            )
        ]
        my_u_txs.sort(key=lambda x: x.get("created_at", ""), reverse=True)

        if not my_u_txs:
            st.info("User ငွေသွင်း/ငွေထုတ် မှတ်တမ်း မရှိသေးပါ။")
        else:
            for tx in my_u_txs:
                tx_id = tx.get("tx_id")
                t_lbl = "📥 ငွေသွင်း" if tx.get("tx_type") == "DEPOSIT" else "📤 ငွေထုတ်"
                st_val = tx.get("status", "PENDING")
                created_str = datetime.fromisoformat(tx["created_at"]).astimezone(MMT_TZ).strftime("%Y-%m-%d %I:%M %p")
                with st.container(border=True):
                    c1, c2 = st.columns([3, 2])
                    c1.markdown(f"**{t_lbl}** — User `@{tx.get('username')}` | `{tx.get('method')}` | **{tx.get('amount', 0):,.0f} ကျပ်**")
                    c2.markdown(f"<div style='text-align:right;'><code>{st_val}</code></div>", unsafe_allow_html=True)
                    st.caption(f"{tx.get('account_name')} ({tx.get('account_phone')}) | Ref: `{tx.get('ref_no')}` | {created_str}")
                    if st_val == "PENDING":
                        b1, b2 = st.columns(2)
                        if b1.button("✅ အတည်ပြုမည်", key=f"ag_app_utx_{tx_id}", use_container_width=True):
                            latest = load_store()
                            fresh_ag_w = get_agent_own_wallet_summary(latest, current_agent, matches_lookup, latest.get("results", {}))
                            tx_amt = float(tx.get("amount", 0) or 0)
                            if tx.get("tx_type") == "DEPOSIT" and float(fresh_ag_w["balance"]) < tx_amt:
                                st.error("Agent လက်ကျန်ငွေ မလုံလောက်ပါ။ Admin ထံမှ ငွေအရင်သွင်းပါ။")
                            else:
                                updated = False
                                for item in latest.get("transactions", []):
                                    if item.get("tx_id") == tx_id and item.get("status") == "PENDING":
                                        if item.get("tx_type") == "WITHDRAW":
                                            u_ref = next(
                                                (u for u in latest.get("users", []) if u.get("id") == item.get("user_id") or u.get("username") == item.get("username")),
                                                {"id": item.get("user_id"), "username": item.get("username")},
                                            )
                                            if float(get_user_wallet_summary(latest, u_ref, matches_lookup)["balance"]) < float(item.get("amount", 0) or 0):
                                                st.error("User လက်ကျန်ငွေ မလုံလောက်ပါ။")
                                                st.stop()
                                        item["status"] = "APPROVED"
                                        item["agent_id"] = current_agent["id"]
                                        item["agent_username"] = current_agent["username"]
                                        item["updated_at"] = datetime.now(MMT_TZ).isoformat()
                                        updated = True
                                if updated:
                                    append_audit_log(latest, f"agent:{current_agent['username']}", "APPROVE_USER_TX", tx_id, f"@{tx.get('username')} {tx.get('tx_type')} {tx_amt:,.0f}")
                                    save_store(latest)
                                    st.session_state.store = latest
                                st.rerun()
                        if b2.button("❌ ငြင်းပယ်မည်", key=f"ag_rej_utx_{tx_id}", use_container_width=True):
                            latest = load_store()
                            updated = False
                            for item in latest.get("transactions", []):
                                if item.get("tx_id") == tx_id and item.get("status") == "PENDING":
                                    item["status"] = "REJECTED"
                                    item["agent_id"] = current_agent["id"]
                                    item["agent_username"] = current_agent["username"]
                                    item["updated_at"] = datetime.now(MMT_TZ).isoformat()
                                    updated = True
                            if updated:
                                append_audit_log(latest, f"agent:{current_agent['username']}", "REJECT_USER_TX", tx_id, f"@{tx.get('username')} {tx.get('tx_type')} {float(tx.get('amount', 0) or 0):,.0f}")
                                save_store(latest)
                                st.session_state.store = latest
                            st.rerun()

    with ag_tab4:
        st.subheader("🏦 Agent နှင့် Admin ကြား ငွေသွင်း / ငွေထုတ်")
        m1, m2, m3, m4 = st.columns(4)
        m1.metric("💰 Agent လက်ကျန်", f"{agent_own_wallet['balance']:,.0f}")
        m2.metric("📥 ငွေသွင်းရငွေ (+40%)", f"{agent_own_wallet['approved_deposit']:,.0f}")
        m3.metric("⏳ စောင့်ဆိုင်းဆဲ", f"{agent_own_wallet['pending_deposit']:,.0f}")
        m4.metric("📤 ငွေထုတ်ပြီး (လက်ကျန်မှ)", f"{agent_own_wallet['approved_withdraw']:,.0f}")

        st.info(
            f"📌 **{ADMIN_PAYMENT_ACCOUNTS_TEXT}**\n\n"
            f"🎁 Admin ထံ ငွေသွင်းလျှင် **+40%** အပိုရရှိမည်ဖြစ်ပြီး၊ Admin ထံမှ ငွေထုတ်လျှင် **-40%** နုတ်ယူ၍ လွှဲပေးပါမည်။"
        )

        ag_c1, ag_c2 = st.columns(2)
        with ag_c1:
            with st.container(border=True):
                st.markdown(f"### 📥 Admin ထံ ငွေသွင်း (+40% ပိုရမည်)")
                ad_method = st.selectbox("စနစ်", ["KBZPay (KPay)", "WavePay"], key="ad_m")
                ad_amount = st.number_input("သွင်းမည့်ပမာဏ (ကျပ်)", min_value=MIN_DEPOSIT_MMK, step=1000, value=MIN_DEPOSIT_MMK, key="ad_a")
                ad_bonus, ad_credited = calc_agent_deposit_credit(float(ad_amount))
                st.success(f"🎁 တွက်ချက်မှု: သွင်းငွေ **{ad_amount:,.0f}** + 40% အပို (**{ad_bonus:,.0f}**) = **ရရှိမည့်ငွေ {ad_credited:,.0f} ကျပ်**")
                with st.form("agent_deposit_form", clear_on_submit=True):
                    ad_name = st.text_input("ငွေလွှဲသူ အမည်", value=current_agent.get("full_name", ""))
                    ad_phone = st.text_input("ဖုန်းနံပါတ်", value=current_agent.get("phone", ""))
                    ad_ref = st.text_input("Transaction ID (အပြည့်ထည့်ရမည်)", placeholder="Transaction ID အပြည့်အစုံ ထည့်ပါ")
                    ad_note = st.text_input("မှတ်ချက်")
                    if st.form_submit_button("✅ ငွေသွင်းတင်မည်", use_container_width=True):
                        clean_ref = re.sub(r"\s+", "", ad_ref or "")
                        if float(ad_amount) < MIN_DEPOSIT_MMK:
                            st.error(f"အနည်းဆုံး {MIN_DEPOSIT_MMK:,} ကျပ် သွင်းရပါမည်။")
                        elif not ad_name.strip():
                            st.error("ငွေလွှဲသူ အမည် ထည့်ပါ။")
                        elif not clean_ref or not is_valid_tx_ref(clean_ref):
                            st.error("Transaction ID ပုံစံ မမှန်ကန်ပါ (အက္ခရာ/ဂဏန်း ၆ လုံးမှ ၄၀ လုံးအတွင်း ထည့်ပါ)။")
                        elif ad_phone.strip() and not is_valid_mm_phone(ad_phone):
                            st.error("ဖုန်းနံပါတ် မမှန်ကန်ပါ။")
                        else:
                            b_amt, c_amt = calc_agent_deposit_credit(float(ad_amount))
                            store.setdefault("agent_transactions", []).append({
                                "tx_id": f"ADEP-{int(datetime.now().timestamp() * 1000)}",
                                "agent_id": current_agent["id"],
                                "agent_username": current_agent["username"],
                                "agent_name": current_agent.get("full_name") or current_agent["username"],
                                "tx_type": "DEPOSIT",
                                "method": ad_method,
                                "amount": float(ad_amount),
                                "bonus_amount": b_amt,
                                "credited_amount": c_amt,
                                "account_name": ad_name.strip()[:60],
                                "account_phone": ad_phone.strip()[:20],
                                "ref_no": clean_ref,
                                "note": ad_note.strip()[:120],
                                "status": "PENDING",
                                "created_at": datetime.now(MMT_TZ).isoformat(),
                                "updated_at": None,
                            })
                            save_store(store)
                            st.success("Agent ငွေသွင်းတောင်းဆိုမှု တင်ပြီးပါပြီ။")
                            st.rerun()
        ag_obj_in_store = next(
            (a for a in store.get("agents", []) if isinstance(a, dict) and a.get("id") == current_agent.get("id")),
            current_agent,
        )
        ag_extras = ag_obj_in_store.setdefault("extra_phones", [])
        ag_all_phones_str = format_all_payment_phones((ag_obj_in_store.get("phone") or "").strip(), ag_extras)

        st.info(
            f"📌 **{ADMIN_PAYMENT_ACCOUNTS_TEXT}**\n\n"
            f"📞 **သင့် User များသို့ ပြသမည့် ငွေသွင်း/ထုတ် နံပါတ်များ:** `{ag_all_phones_str}`\n\n"
            f"🎁 Admin ထံ ငွေသွင်းလျှင် **+40%** အပိုရရှိမည်ဖြစ်ပြီး၊ Admin ထံမှ ငွေထုတ်လျှင် **-40%** နုတ်ယူ၍ လွှဲပေးပါမည်။"
        )

        with st.expander("📞 ငွေသွင်း/ထုတ် အပိုဖုန်းနံပါတ်များ ထည့်ရန် / စီမံရန်"):
            with st.form("agent_add_extra_phone_form", clear_on_submit=True):
                new_ag_p = st.text_input("အပို ဖုန်းနံပါတ် ထည့်ရန်", placeholder="ဥပမာ - 09xxxxxxxxx (WavePay)")
                if st.form_submit_button("➕ နံပါတ် ထည့်မည်", use_container_width=True):
                    clean_agp = (new_ag_p or "").strip()
                    if not clean_agp:
                        st.error("ဖုန်းနံပါတ် ထည့်ပါ။")
                    elif not is_valid_mm_phone(clean_agp):
                        st.error("ဖုန်းနံပါတ် ပုံစံ မမှန်ကန်ပါ (ဥပမာ - 09xxxxxxxxx)။")
                    elif clean_agp in ag_extras or clean_agp == (ag_obj_in_store.get("phone") or "").strip():
                        st.warning("ဤနံပါတ် ရှိပြီးသား ဖြစ်ပါသည်။")
                    else:
                        ag_extras.append(clean_agp)
                        st.session_state.current_agent = ag_obj_in_store
                        save_store(store)
                        st.success("အပိုဖုန်းနံပါတ် ထည့်ပြီးပါပြီ။")
                        st.rerun()

            if ag_extras:
                for idx_ap, ap_item in enumerate(list(ag_extras)):
                    ac1, ac2 = st.columns([4, 1])
                    ac1.markdown(f"- `{ap_item}`")
                    if ac2.button("🗑️", key=f"del_ag_ep_{current_agent['id']}_{idx_ap}", use_container_width=True):
                        ag_extras.pop(idx_ap)
                        st.session_state.current_agent = ag_obj_in_store
                        save_store(store)
                        st.rerun()

        with ag_c2:
            with st.container(border=True):
                st.markdown(f"### 📤 Admin ထံမှ ငွေထုတ် (-40% နုတ်မည်)")
                aw_method = st.selectbox("စနစ်", ["KBZPay (KPay)", "WavePay"], key="aw_m")
                aw_amount = st.number_input("ထုတ်ယူမည့်ပမာဏ (ကျပ်)", min_value=MIN_WITHDRAW_MMK, step=1000, value=MIN_WITHDRAW_MMK, key="aw_a")
                aw_deduct, aw_net_payout = calc_agent_withdraw_payout(float(aw_amount))
                st.warning(f"💸 တွက်ချက်မှု: ထုတ်ငွေ **{aw_amount:,.0f}** - 40% နုတ် (**{aw_deduct:,.0f}**) = **လက်ခံရရှိမည့်ငွေ {aw_net_payout:,.0f} ကျပ်**")
                with st.form("agent_withdraw_form", clear_on_submit=True):
                    aw_name = st.text_input("လက်ခံမည့် အမည်", value=current_agent.get("full_name", ""))
                    aw_phone = st.text_input("လက်ခံမည့် ဖုန်းနံပါတ်", value=current_agent.get("phone", ""))
                    aw_note = st.text_input("မှတ်ချက်", key="aw_n")
                    if st.form_submit_button("💸 ငွေထုတ်တင်မည်", use_container_width=True):
                        fresh_aw = get_agent_own_wallet_summary(store, current_agent)
                        if float(aw_amount) < MIN_WITHDRAW_MMK:
                            st.error(f"အနည်းဆုံး {MIN_WITHDRAW_MMK:,} ကျပ် ထုတ်ရပါမည်။")
                        elif float(aw_amount) > fresh_aw["balance"]:
                            st.error("Agent လက်ကျန်ငွေ မလုံလောက်ပါ။")
                        elif not aw_name.strip() or not is_valid_mm_phone(aw_phone):
                            st.error("အမည် နှင့် ဖုန်းနံပါတ် မှန်ကန်စွာ ထည့်ပါ။")
                        else:
                            d_amt, p_amt = calc_agent_withdraw_payout(float(aw_amount))
                            store.setdefault("agent_transactions", []).append({
                                "tx_id": f"AWDR-{int(datetime.now().timestamp() * 1000)}",
                                "agent_id": current_agent["id"],
                                "agent_username": current_agent["username"],
                                "agent_name": current_agent.get("full_name") or current_agent["username"],
                                "tx_type": "WITHDRAW",
                                "method": aw_method,
                                "amount": float(aw_amount),
                                "deduct_amount": d_amt,
                                "net_payout": p_amt,
                                "account_name": aw_name.strip()[:60],
                                "account_phone": aw_phone.strip()[:20],
                                "ref_no": "-",
                                "note": aw_note.strip()[:120],
                                "status": "PENDING",
                                "created_at": datetime.now(MMT_TZ).isoformat(),
                                "updated_at": None,
                            })
                            save_store(store)
                            st.success("Agent ငွေထုတ်တောင်းဆိုမှု တင်ပြီးပါပြီ။")
                            st.rerun()

        st.divider()
        st.markdown("### 📜 Agent ငွေစာရင်း မှတ်တမ်း")
        my_ag_txs = [
            t for t in store.get("agent_transactions", [])
            if isinstance(t, dict) and (t.get("agent_id") == current_agent["id"] or t.get("agent_username") == current_agent["username"])
        ]
        my_ag_txs.sort(key=lambda x: x.get("created_at", ""), reverse=True)

        if not my_ag_txs:
            st.info("မှတ်တမ်း မရှိသေးပါ။")
        else:
            for tx in my_ag_txs:
                is_dep = (tx.get("tx_type") == "DEPOSIT")
                t_type_lbl = "📥 ငွေသွင်း" if is_dep else "📤 ငွေထုတ်"
                st_val = tx.get("status", "PENDING")
                status_badge = {
                    "PENDING": "⏳ စစ်ဆေးဆဲ",
                    "APPROVED": "✅ အတည်ပြုပြီး",
                    "REJECTED": "❌ ငြင်းပယ်ခံရ",
                }.get(st_val, st_val)
                created_str = datetime.fromisoformat(tx["created_at"]).astimezone(MMT_TZ).strftime("%Y-%m-%d %I:%M %p")
                amt_val = float(tx.get("amount", 0) or 0)
                if is_dep:
                    b_val, c_val = calc_agent_deposit_credit(amt_val)
                    if tx.get("credited_amount") is not None:
                        c_val = float(tx.get("credited_amount"))
                        b_val = round(c_val - amt_val, 2)
                    detail_txt = f"သွင်းငွေ **{amt_val:,.0f}** + 40% (**{b_val:,.0f}**) = **ရရှိငွေ {c_val:,.0f} ကျပ်**"
                else:
                    d_val, p_val = calc_agent_withdraw_payout(amt_val)
                    if tx.get("net_payout") is not None:
                        p_val = float(tx.get("net_payout"))
                        d_val = round(amt_val - p_val, 2)
                    detail_txt = f"ထုတ်ငွေ **{amt_val:,.0f}** - 40% (**{d_val:,.0f}**) = **လက်ခံရငွေ {p_val:,.0f} ကျပ်**"
                with st.container(border=True):
                    c_t1, c_t2 = st.columns([3, 2])
                    c_t1.markdown(f"**{t_type_lbl}** — `{tx.get('method')}`")
                    c_t1.markdown(detail_txt)
                    c_t2.markdown(f"<div style='text-align:right;'><strong>{status_badge}</strong></div>", unsafe_allow_html=True)
                    st.caption(f"{tx.get('account_name')} ({tx.get('account_phone')}) | Ref: `{tx.get('ref_no')}` | {created_str}")

else:
    tab1, tab2, tab3 = st.tabs([
        "📅 ပွဲစဉ်များ",
        "🎫 ကျွန်ုပ်၏ စလစ်",
        "💳 ငွေသွင်း / ငွေထုတ်",
    ])

    with tab1:
        if current_user and st.session_state.acc_cart:
            cart_full_win_mult = 2.0 ** len(st.session_state.acc_cart)
            acc_fee_pct = int(round(ACC_WIN_FEE_RATE * 100))
            with st.container(border=True):
                st.subheader(f"🎲 မောင်းစလစ် ({len(st.session_state.acc_cart)}/{MAX_ACC_LEGS} ပွဲ)")
                for idx, leg in enumerate(st.session_state.acc_cart):
                    c_l1, c_l2 = st.columns([4, 1])
                    c_l1.markdown(f"{idx + 1}. {format_matchup_plain(leg)} — `{format_leg_summary(leg)}`")
                    if c_l2.button("ဖယ်မည်", key=f"rm_cart_{leg['match_id']}"):
                        st.session_state.acc_cart = [x for x in st.session_state.acc_cart if x["match_id"] != leg["match_id"]]
                        st.rerun()

                if len(st.session_state.acc_cart) < 2:
                    st.warning("မောင်းလောင်းရန် အနည်းဆုံး ၂ ပွဲ ရွေးပါ။")
                else:
                    acc_stake = st.number_input("ထည့်ငွေ (ကျပ်)", min_value=100, step=100, value=1000, key="acc_stake_live")
                    est_net = round(float(acc_stake) * cart_full_win_mult * (1.0 - ACC_WIN_FEE_RATE), 2)
                    st.info(f"💰 အပြည့်နိုင်လျှင်ရမည် ({acc_fee_pct}% ဖြတ်ပြီး): **{est_net:,.0f} ကျပ်**")
                    col_a1, col_a2 = st.columns(2)
                    if col_a1.button("✅ မောင်းတင်မည်", key="btn_submit_acc_live", use_container_width=True):
                        latest = load_store()
                        fresh_u_obj = next(
                            (x for x in latest.get("users", []) if x.get("id") == current_user.get("id")),
                            current_user,
                        )
                        fresh_wallet = get_user_wallet_summary(latest, fresh_u_obj, matches_lookup)
                        closed_legs = [
                            x for x in st.session_state.acc_cart
                            if is_betting_closed(matches_lookup.get(str(x["match_id"])), str(x["match_id"]), latest.get("results", {}))[0]
                        ]
                        if len(st.session_state.acc_cart) > MAX_ACC_LEGS:
                            st.error(f"မောင်းကို အများဆုံး {MAX_ACC_LEGS} သင်းသာ ထည့်နိုင်ပါသည်။")
                        elif closed_legs:
                            st.error("ကြေးပိတ်ပြီးသော ပွဲပါဝင်နေပါသည်။ ဖယ်ရှားပြီး ပြန်တင်ပါ။")
                        elif not is_valid_amount(acc_stake, 100.0) or float(acc_stake) > fresh_wallet["balance"]:
                            st.error("လက်ကျန်ငွေ မလုံလောက်ပါ။")
                        else:
                            acc_slip = {
                                "slip_id": f"ACC-{int(datetime.now().timestamp() * 1000)}",
                                "user_id": fresh_u_obj["id"],
                                "username": fresh_u_obj["username"],
                                "user_name": fresh_u_obj.get("full_name") or fresh_u_obj["username"],
                                "agent_id": fresh_u_obj.get("agent_id"),
                                "agent_username": fresh_u_obj.get("agent_username"),
                                "bet_mode": "ACCUMULATOR",
                                "legs": list(st.session_state.acc_cart),
                                "stake": float(acc_stake),
                                "picked_at": datetime.now(MMT_TZ).isoformat(),
                            }
                            latest["slips"].append(acc_slip)
                            record_slip_in_ledger(latest, acc_slip)
                            save_store(latest)
                            st.session_state.store = latest
                            st.session_state.acc_cart = []
                            st.success("မောင်းစလစ် တင်ပြီးပါပြီ။")
                            st.rerun()
                    if col_a2.button("🗑️ ရှင်းမည်", key="btn_clear_acc_live", use_container_width=True):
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
                format_func=lambda x: {"ALL": "အားလုံး", "TODAY": "ယနေ့", "TOMORROW": "မနက်ဖြန်"}[x],
            )
        with col_f3:
            st.write("")
            if st.button("🔄 Refresh", use_container_width=True):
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
            st.info("ပွဲစဉ် မရှိပါ။")
        else:
            for m in filtered:
                mid = str(m["id"])
                odds = store["odds"].get(mid)
                _, date_lbl, time_lbl = to_mmt(m["utcDate"])
                home = m["homeTeam"].get("shortName") or m["homeTeam"]["name"]
                away = m["awayTeam"].get("shortName") or m["awayTeam"]["name"]
                comp_name = m.get("competition", {}).get("name", "Football")
                score_pair = get_match_score(m, mid, store.get("results", {}))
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

                    render_match_status_or_odds(odds, score_pair, bet_closed, closed_reason)

                    if not bet_closed:
                        if not current_user:
                            st.caption("🔐 လောင်းရန် Sidebar မှ Login ဝင်ပါ။")
                        elif odds and (odds.get("body") or odds.get("total")):
                            with st.expander("🎯 လောင်းကြေး ရွေးချယ်ရန် (⭐ စတားပြထားသော အသင်းသည် အပေါ်ကြေးဖြစ်သည်)"):
                                available_markets = []
                                if odds.get("body"):
                                    available_markets.append("BODY")
                                if odds.get("total"):
                                    available_markets.append("OVER_UNDER")

                                pick_type = st.radio(
                                    "အမျိုးအစား",
                                    available_markets,
                                    key=f"ptype_{mid}",
                                    format_func=lambda x: f"ဘော်ဒီ ({odds.get('body')})" if x == "BODY" else f"Over / Under ({odds.get('total')})",
                                    horizontal=True,
                                )

                                if pick_type == "BODY":
                                    pick_side = st.radio(
                                        "အသင်းရွေးရန်",
                                        ["HOME", "AWAY"],
                                        key=f"pside_{mid}",
                                        format_func=lambda x: f"{home}{fav_home}" if x == "HOME" else f"{away}{fav_away}",
                                        horizontal=True,
                                    )
                                    fixed_line = odds.get("body", "")
                                else:
                                    pick_side = st.radio(
                                        "ဂိုးပေါ် / ဂိုးအောက်",
                                        ["OVER", "UNDER"],
                                        key=f"pside_{mid}",
                                        format_func=lambda x: "ဂိုးပေါ် (OVER)" if x == "OVER" else "ဂိုးအောက် (UNDER)",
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
                                        "ထည့်ငွေ (ကျပ်)",
                                        min_value=100,
                                        step=100,
                                        value=1000,
                                        key=f"sstake_{mid}",
                                    )
                                    if st.button("1️⃣ Single တင်မည်", key=f"btn_single_{mid}", use_container_width=True):
                                        latest = load_store()
                                        now_closed, now_reason = is_betting_closed(m, mid, latest.get("results", {}), BET_CUTOFF_MINUTES)
                                        fresh_u_obj = next(
                                            (x for x in latest.get("users", []) if x.get("id") == current_user.get("id")),
                                            current_user,
                                        )
                                        fresh_wallet = get_user_wallet_summary(latest, fresh_u_obj, matches_lookup)
                                        if now_closed:
                                            st.error(now_reason)
                                        elif not is_valid_amount(single_stake, 100.0) or float(single_stake) > fresh_wallet["balance"]:
                                            st.error("လက်ကျန်ငွေ မလုံလောက်ပါ။")
                                        else:
                                            sgl_slip = {
                                                "slip_id": f"SGL-{int(datetime.now().timestamp() * 1000)}",
                                                "user_id": fresh_u_obj["id"],
                                                "username": fresh_u_obj["username"],
                                                "user_name": fresh_u_obj.get("full_name") or fresh_u_obj["username"],
                                                "agent_id": fresh_u_obj.get("agent_id"),
                                                "agent_username": fresh_u_obj.get("agent_username"),
                                                "bet_mode": "SINGLE",
                                                "legs": [leg_payload],
                                                "stake": float(single_stake),
                                                "picked_at": datetime.now(MMT_TZ).isoformat(),
                                            }
                                            latest["slips"].append(sgl_slip)
                                            record_slip_in_ledger(latest, sgl_slip)
                                            save_store(latest)
                                            st.session_state.store = latest
                                            st.success("Single Bet တင်ပြီးပါပြီ။")
                                            st.rerun()

                                with b_col2:
                                    in_cart = any(x["match_id"] == mid for x in st.session_state.acc_cart)
                                    acc_btn_lbl = "🔄 မောင်းပြင်မည်" if in_cart else "➕ မောင်းထဲထည့်မည်"
                                    st.write("")
                                    if st.button(acc_btn_lbl, key=f"btn_acc_{mid}", use_container_width=True):
                                        now_closed, now_reason = is_betting_closed(m, mid, store.get("results", {}), BET_CUTOFF_MINUTES)
                                        if now_closed:
                                            st.error(now_reason)
                                        else:
                                            updated_cart = [x for x in st.session_state.acc_cart if x["match_id"] != mid]
                                            if len(updated_cart) >= MAX_ACC_LEGS:
                                                st.error(f"မောင်းကို အများဆုံး {MAX_ACC_LEGS} သင်းသာ ထည့်နိုင်ပါသည်။")
                                            else:
                                                st.session_state.acc_cart = updated_cart + [leg_payload]
                                                st.toast(f"{home} vs {away} မောင်းထဲ ထည့်ပြီးပါပြီ")
                                                st.rerun()

    with tab2:
        st.subheader(f"🎫 ကျွန်ုပ်၏ စလစ်များ (နောက်ဆုံး {USER_SLIP_HISTORY_LIMIT} စောင်)")
        if not current_user:
            st.info("စလစ်ကြည့်ရန် Login ဝင်ပါ။")
        else:
            contact_info = get_user_payment_phone_info(store, current_user)
            my_slips = [
                s for s in store.get("slips", [])
                if (s.get("user_id") == current_user["id"] or s.get("username") == current_user["username"])
                and s.get("legs")
            ]
            my_slips.sort(key=lambda x: x["picked_at"], reverse=True)
            my_slips = my_slips[:USER_SLIP_HISTORY_LIMIT]

            single_evaluated = [
                (s, evaluate_slip(s, matches_lookup, store.get("results", {})))
                for s in my_slips if s.get("bet_mode") != "ACCUMULATOR"
            ]
            acc_evaluated = [
                (s, evaluate_slip(s, matches_lookup, store.get("results", {})))
                for s in my_slips if s.get("bet_mode") == "ACCUMULATOR"
            ]

            if not single_evaluated and not acc_evaluated:
                st.info("စလစ် မရှိသေးပါ။")
            else:
                st.markdown("### 1️⃣ Single Bet")
                if not single_evaluated:
                    st.caption("မရှိသေးပါ။")
                else:
                    for idx, (raw_s, ev) in enumerate(single_evaluated, start=1):
                        lg = ev["legs"][0]
                        title_txt = f"Single Bet #{idx} — {format_matchup_plain(lg)}"
                        components.html(
                            build_individual_slip_html(current_user, raw_s, ev, title_txt, contact_info),
                            height=280,
                            scrolling=True,
                        )

                st.divider()

                st.markdown("### 2️⃣ မောင်း (Accumulator)")
                if not acc_evaluated:
                    st.caption("မရှိသေးပါ။")
                else:
                    for idx, (raw_s, ev) in enumerate(acc_evaluated, start=1):
                        title_txt = f"မောင်း #{idx} — {len(ev['legs'])} ပွဲ"
                        box_height = min(560, 250 + len(ev["legs"]) * 44)
                        components.html(
                            build_individual_slip_html(current_user, raw_s, ev, title_txt, contact_info),
                            height=box_height,
                            scrolling=True,
                        )

    with tab3:
        st.subheader("💳 ငွေသွင်း / ငွေထုတ်")
        if not current_user:
            st.info("ငွေသွင်း-ငွေထုတ် ပြုလုပ်ရန် Login ဝင်ပါ။")
        else:
            u_agent = find_user_agent(store, current_user)
            u_agent_phone = (u_agent.get("phone") or "").strip() if u_agent else ""

            if not u_agent:
                with st.expander("🤝 Agent Code နောက်မှ ထည့်သွင်းရန် (လက်ရှိ Admin တိုက်ရိုက် User ဖြစ်သည်)"):
                    with st.form("bind_agent_code_later_form", clear_on_submit=True):
                        later_ag_code = st.text_input("Agent Code ထည့်ပါ", placeholder="ဥပမာ - AG00001")
                        if st.form_submit_button("✅ Agent ချိတ်ဆက်မည်", use_container_width=True):
                            found_ag = find_agent_by_code(store, later_ag_code)
                            if not found_ag:
                                st.error("Agent Code မှားယွင်းနေပါသည်။ မှန်ကန်စွာ ပြန်လည်ထည့်သွင်းပါ။")
                            else:
                                for u_item in store.get("users", []):
                                    if isinstance(u_item, dict) and u_item.get("id") == current_user.get("id"):
                                        u_item["agent_id"] = found_ag["id"]
                                        u_item["agent_username"] = found_ag["username"]
                                        st.session_state.current_user = u_item
                                        break
                                target_uid = current_user.get("id")
                                target_uname = (current_user.get("username") or "").lower()
                                for tx_item in store.get("transactions", []):
                                    if (
                                        isinstance(tx_item, dict)
                                        and (
                                            tx_item.get("user_id") == target_uid
                                            or (tx_item.get("username") or "").lower() == target_uname
                                        )
                                    ):
                                        tx_item["agent_id"] = found_ag["id"]
                                        tx_item["agent_username"] = found_ag["username"]
                                for slip_item in store.get("slips", []):
                                    if (
                                        isinstance(slip_item, dict)
                                        and (
                                            slip_item.get("user_id") == target_uid
                                            or (slip_item.get("username") or "").lower() == target_uname
                                        )
                                    ):
                                        slip_item["agent_id"] = found_ag["id"]
                                        slip_item["agent_username"] = found_ag["username"]
                                for led_item in store.get("bet_ledger", []):
                                    if (
                                        isinstance(led_item, dict)
                                        and (
                                            led_item.get("user_id") == target_uid
                                            or (led_item.get("username") or "").lower() == target_uname
                                        )
                                    ):
                                        led_item["agent_id"] = found_ag["id"]
                                        led_item["agent_username"] = found_ag["username"]
                                save_store(store)
                                st.success(f"Agent (@{found_ag['username']}) နှင့် ချိတ်ဆက်ပြီးပါပြီ။")
                                st.rerun()

            m1, m2, m3, m4 = st.columns(4)
            m1.metric("💰 လက်ကျန်ငွေ", f"{user_wallet['balance']:,.0f}")
            m2.metric("📥 ငွေသွင်းပြီး", f"{user_wallet['approved_deposit']:,.0f}")
            m3.metric("🏆 အနိုင်ရငွေ", f"{user_wallet['total_payout']:,.0f}")
            m4.metric("📤 ငွေထုတ်ပြီး", f"{user_wallet['approved_withdraw']:,.0f}")

            st.info(f"📌 **{get_user_payment_phone_info(store, current_user)}**")

            tx_col1, tx_col2 = st.columns(2)

            with tx_col1:
                with st.container(border=True):
                    st.markdown(f"### 📥 ငွေသွင်း (အနည်းဆုံး {MIN_DEPOSIT_MMK:,})")
                    with st.form("user_deposit_form", clear_on_submit=True):
                        dep_method = st.selectbox("စနစ်", ["KBZPay (KPay)", "WavePay"], key="dep_m")
                        dep_amount = st.number_input(
                            "ပမာဏ (ကျပ်)",
                            min_value=MIN_DEPOSIT_MMK,
                            step=1000,
                            value=MIN_DEPOSIT_MMK,
                            key="dep_a",
                        )
                        dep_sender_name = st.text_input("ငွေလွှဲသူ အမည်")
                        dep_sender_phone = st.text_input("ဖုန်းနံပါတ်", value=current_user.get("phone", ""))
                        dep_ref = st.text_input("Transaction ID (အပြည့်ထည့်ရမည်)", placeholder="Transaction ID အပြည့်အစုံ ထည့်ပါ")
                        dep_note = st.text_input("မှတ်ချက်")
                        if st.form_submit_button("✅ ငွေသွင်းမည်", use_container_width=True):
                            clean_ref = re.sub(r"\s+", "", dep_ref or "")
                            if u_agent and not u_agent_phone:
                                st.error("သင့် Agent ၏ ငွေသွင်း/ငွေထုတ် ဖုန်းနံပါတ် မသတ်မှတ်ရသေးပါ။")
                            elif float(dep_amount) < MIN_DEPOSIT_MMK:
                                st.error(f"အနည်းဆုံး {MIN_DEPOSIT_MMK:,} ကျပ် သွင်းရပါမည်။")
                            elif not dep_sender_name.strip():
                                st.error("ငွေလွှဲသူ အမည် ထည့်ပါ။")
                            elif not clean_ref or not is_valid_tx_ref(clean_ref):
                                st.error("Transaction ID ပုံစံ မမှန်ကန်ပါ (အက္ခရာ/ဂဏန်း ၆ လုံးမှ ၄၀ လုံးအတွင်း ထည့်ပါ)။")
                            elif dep_sender_phone.strip() and not is_valid_mm_phone(dep_sender_phone):
                                st.error("ဖုန်းနံပါတ် မမှန်ကန်ပါ။")
                            elif is_duplicate_deposit_ref(store, dep_method, clean_ref):
                                st.error("ဤ Transaction ID တင်ထားပြီးသား ဖြစ်ပါသည်။")
                            else:
                                latest_store = load_store()
                                fresh_u = next(
                                    (x for x in latest_store.get("users", []) if isinstance(x, dict) and x.get("id") == current_user.get("id")),
                                    current_user,
                                )
                                fresh_ag = find_user_agent(latest_store, fresh_u) or u_agent
                                fresh_ag_phone = (fresh_ag.get("phone") or "").strip() if fresh_ag else ""
                                latest_store.setdefault("transactions", []).append({
                                    "tx_id": f"DEP-{int(datetime.now().timestamp() * 1000)}",
                                    "user_id": fresh_u["id"],
                                    "username": fresh_u["username"],
                                    "user_name": fresh_u.get("full_name") or fresh_u["username"],
                                    "agent_id": fresh_ag["id"] if fresh_ag else None,
                                    "agent_username": fresh_ag["username"] if fresh_ag else None,
                                    "agent_phone": fresh_ag_phone if fresh_ag else ADMIN_PAYMENT_ACCOUNTS_TEXT,
                                    "tx_type": "DEPOSIT",
                                    "method": dep_method,
                                    "amount": float(dep_amount),
                                    "account_name": dep_sender_name.strip()[:60],
                                    "account_phone": dep_sender_phone.strip()[:20],
                                    "ref_no": clean_ref,
                                    "note": dep_note.strip()[:120],
                                    "status": "PENDING",
                                    "created_at": datetime.now(MMT_TZ).isoformat(),
                                    "updated_at": None,
                                })
                                save_store(latest_store)
                                st.session_state.store = latest_store
                                dest_lbl = f"သင့် Agent (@{fresh_ag['username']})" if fresh_ag else "Admin"
                                st.success(f"ငွေသွင်းစာရင်း တင်ပြီးပါပြီ ({dest_lbl} ထံ ပို့ပြီးပါပြီ)။")
                                st.rerun()

            with tx_col2:
                with st.container(border=True):
                    st.markdown(f"### 📤 ငွေထုတ် (အနည်းဆုံး {MIN_WITHDRAW_MMK:,})")
                    with st.form("user_withdraw_form", clear_on_submit=True):
                        wd_method = st.selectbox("စနစ်", ["KBZPay (KPay)", "WavePay"], key="wd_m")
                        wd_amount = st.number_input(
                            "ပမာဏ (ကျပ်)",
                            min_value=MIN_WITHDRAW_MMK,
                            step=1000,
                            value=MIN_WITHDRAW_MMK,
                            key="wd_a",
                        )
                        wd_acc_name = st.text_input("လက်ခံမည့် အမည်", value=current_user.get("full_name", ""))
                        wd_acc_phone = st.text_input("လက်ခံမည့် ဖုန်းနံပါတ်", value=current_user.get("phone", ""))
                        wd_note = st.text_input("မှတ်ချက်", key="wd_n")
                        if st.form_submit_button("💸 ငွေထုတ်မည်", use_container_width=True):
                            fresh_w = get_user_wallet_summary(store, current_user, matches_lookup)
                            if u_agent and not u_agent_phone:
                                st.error("သင့် Agent ၏ ငွေသွင်း/ငွေထုတ် ဖုန်းနံပါတ် မသတ်မှတ်ရသေးပါ။")
                            elif float(wd_amount) < MIN_WITHDRAW_MMK:
                                st.error(f"အနည်းဆုံး {MIN_WITHDRAW_MMK:,} ကျပ် ထုတ်ရပါမည်။")
                            elif float(wd_amount) > fresh_w["balance"]:
                                st.error("လက်ကျန်ငွေ မလုံလောက်ပါ။")
                            elif not wd_acc_name.strip() or not is_valid_mm_phone(wd_acc_phone):
                                st.error("အမည် နှင့် ဖုန်းနံပါတ် မှန်ကန်စွာ ထည့်ပါ။")
                            else:
                                latest_store = load_store()
                                fresh_u = next(
                                    (x for x in latest_store.get("users", []) if isinstance(x, dict) and x.get("id") == current_user.get("id")),
                                    current_user,
                                )
                                fresh_ag = find_user_agent(latest_store, fresh_u) or u_agent
                                fresh_ag_phone = (fresh_ag.get("phone") or "").strip() if fresh_ag else ""
                                latest_store.setdefault("transactions", []).append({
                                    "tx_id": f"WDR-{int(datetime.now().timestamp() * 1000)}",
                                    "user_id": fresh_u["id"],
                                    "username": fresh_u["username"],
                                    "user_name": fresh_u.get("full_name") or fresh_u["username"],
                                    "agent_id": fresh_ag["id"] if fresh_ag else None,
                                    "agent_username": fresh_ag["username"] if fresh_ag else None,
                                    "agent_phone": fresh_ag_phone if fresh_ag else ADMIN_PAYMENT_ACCOUNTS_TEXT,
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
                                save_store(latest_store)
                                st.session_state.store = latest_store
                                dest_lbl = f"သင့် Agent (@{fresh_ag['username']})" if fresh_ag else "Admin"
                                st.success(f"ငွေထုတ်တောင်းဆိုမှု တင်ပြီးပါပြီ ({dest_lbl} ထံ ပို့ပြီးပါပြီ)။")
                                st.rerun()

            st.divider()
            st.markdown("### 📜 ငွေစာရင်း မှတ်တမ်း")
            my_txs = [
                t for t in store.get("transactions", [])
                if isinstance(t, dict) and (t.get("user_id") == current_user["id"] or t.get("username") == current_user["username"])
            ]
            my_txs.sort(key=lambda x: x.get("created_at", ""), reverse=True)

            if not my_txs:
                st.info("မှတ်တမ်း မရှိသေးပါ။")
            else:
                for tx in my_txs:
                    t_type_lbl = "📥 ငွေသွင်း" if tx.get("tx_type") == "DEPOSIT" else "📤 ငွေထုတ်"
                    st_val = tx.get("status", "PENDING")
                    status_badge = {
                        "PENDING": "⏳ စစ်ဆေးဆဲ",
                        "APPROVED": "✅ အတည်ပြုပြီး",
                        "REJECTED": "❌ ငြင်းပယ်ခံရ",
                    }.get(st_val, st_val)
                    created_str = datetime.fromisoformat(tx["created_at"]).astimezone(MMT_TZ).strftime("%Y-%m-%d %I:%M %p")

                    with st.container(border=True):
                        c_t1, c_t2 = st.columns([3, 2])
                        c_t1.markdown(f"**{t_type_lbl}** — `{tx.get('method')}` • **{tx.get('amount', 0):,.0f} ကျပ်**")
                        c_t2.markdown(f"<div style='text-align:right;'><strong>{status_badge}</strong></div>", unsafe_allow_html=True)
                        st.caption(
                            f"{tx.get('account_name')} ({tx.get('account_phone')}) | "
                            f"Ref: `{tx.get('ref_no')}` | {created_str}"
                        )
