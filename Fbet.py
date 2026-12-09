import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
import streamlit as st

st.set_page_config(
    page_title="MM Football Odds & Fixtures",
    page_icon="⚽",
    layout="wide",
)

DATA_FILE = Path("odds_data.json")
MMT_TZ = ZoneInfo("Asia/Yangon")

LEAGUES = {
    "ALL": "အားလုံး",
    "PL": "Premier League",
    "PD": "La Liga",
    "BL1": "Bundesliga",
    "SA": "Serie A",
    "CL": "Champions League",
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
            "o1": "2.35",
            "oX": "3.40",
            "o2": "2.95",
            "note": "အိမ်ကွင်း အားသာချက်ရှိ",
        }
    },
    "custom_matches": [],
}


def load_store() -> dict:
    if DATA_FILE.exists():
        try:
            data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
            return {
                "pin": data.get("pin", "1234"),
                "odds": data.get("odds", {}),
                "custom_matches": data.get("custom_matches", []),
            }
        except Exception:
            pass
    save_store(DEFAULT_STORE)
    return json.loads(json.dumps(DEFAULT_STORE))


def save_store(store: dict) -> None:
    DATA_FILE.write_text(json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")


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


def format_share_text(match: dict, odds: dict | None) -> str:
    _, date_lbl, time_lbl = to_mmt(match["utcDate"])
    home = match["homeTeam"].get("shortName") or match["homeTeam"]["name"]
    away = match["awayTeam"].get("shortName") or match["awayTeam"]["name"]
    lines = [f"⚽ {home} vs {away}", f"🕒 {date_lbl} ({time_lbl} MMT)"]
    if odds:
        fav = home if odds.get("favorite") == "HOME" else (away if odds.get("favorite") == "AWAY" else "ကြေးတူ")
        lines.append(f"🔥 အပေါ်ကြေး: {fav}")
        lines.append(f"📊 ဘော်ဒီ: {odds.get('body') or '-'} | ဂိုးပေါင်း: {odds.get('total') or '-'}")
        if odds.get("note"):
            lines.append(f"💡 {odds['note']}")
    else:
        lines.append("📊 လောင်းကြေး မထွက်သေးပါ")
    return "\n".join(lines)


if "store" not in st.session_state:
    st.session_state.store = load_store()
if "is_admin" not in st.session_state:
    st.session_state.is_admin = False
if "api_key" not in st.session_state:
    st.session_state.api_key = st.secrets.get("FOOTBALL_DATA_API_KEY", "")

store = st.session_state.store

st.title("⚽ MM Football Odds & Fixtures")
st.caption("မြန်မာစံတော်ချိန် (MMT) ပွဲစဉ်နှင့် Admin လောင်းကြေးဇယား")

# Sidebar: Admin & API Settings
with st.sidebar:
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

# Top Filters & Refresh
col_f1, col_f2, col_f3 = st.columns([2, 1.5, 1])
with col_f1:
    selected_league = st.selectbox("လိဂ်ရွေးချယ်ရန်", list(LEAGUES.keys()), format_func=lambda k: LEAGUES[k])
with col_f2:
    date_filter = st.selectbox("ရက်စွဲ", ["ALL", "TODAY", "TOMORROW"], format_func=lambda x: {"ALL": "ရက်စွဲအားလုံး", "TODAY": "ယနေ့ပွဲများ", "TOMORROW": "မနက်ဖြန်ပွဲများ"}[x])
with col_f3:
    st.write("")
    if st.button("🔄 ပြန်ခေါ်မည်", use_container_width=True):
        fetch_api_matches.clear()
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
            c_top1, c_top2 = st.columns([3, 1])
            c_top1.markdown(f"**{comp_name}**")
            c_top2.markdown(f"**{date_lbl} • {time_lbl} MMT**")

            c_h, c_vs, c_a = st.columns([2, 1, 2])
            fav_home = " *(အပေါ်)*" if odds and odds.get("favorite") == "HOME" else ""
            fav_away = " *(အပေါ်)*" if odds and odds.get("favorite") == "AWAY" else ""
            c_h.markdown(f"### {home}{fav_home}")
            status = m.get("status", "TIMED")
            if status in ("IN_PLAY", "PAUSED", "FINISHED"):
                hs = m.get("score", {}).get("fullTime", {}).get("home", "-")
                as_ = m.get("score", {}).get("fullTime", {}).get("away", "-")
                c_vs.markdown(f"### {hs} : {as_}")
            else:
                c_vs.markdown("### VS")
            c_a.markdown(f"### {away}{fav_away}")

            if odds:
                o1, o2, o3 = st.columns(3)
                o1.metric("ဘော်ဒီ", odds.get("body") or "-")
                o2.metric("ဂိုးပေါင်း", odds.get("total") or "-")
                o3.write(f"**1X2:** {odds.get('o1') or '-'} / {odds.get('oX') or '-'} / {odds.get('o2') or '-'}")
                if odds.get("note"):
                    st.caption(f"💡 {odds['note']}")
            else:
                st.caption("လောင်းကြေး မထည့်ရသေးပါ")

            with st.expander("📋 ကြေးကူးယူရန် (Viber / Telegram)"):
                st.code(format_share_text(m, odds), language="text")

            if st.session_state.is_admin:
                with st.expander("✏️ ကြေးပြင်မည်"):
                    with st.form(f"edit_odds_{mid}"):
                        fav_val = st.selectbox(
                            "အပေါ်ကြေး",
                            ["HOME", "AWAY", "EVEN"],
                            index=["HOME", "AWAY", "EVEN"].index(odds.get("favorite", "HOME")) if odds else 0,
                        )
                        b_col, t_col = st.columns(2)
                        body_val = b_col.text_input("ဘော်ဒီကြေး", value=odds.get("body", "") if odds else "")
                        total_val = t_col.text_input("ဂိုးပေါင်းကြေး", value=odds.get("total", "") if odds else "")
                        x1, x2, x3 = st.columns(3)
                        v1 = x1.text_input("1", value=odds.get("o1", "") if odds else "")
                        vx = x2.text_input("X", value=odds.get("oX", "") if odds else "")
                        v2 = x3.text_input("2", value=odds.get("o2", "") if odds else "")
                        note_val = st.text_input("သုံးသပ်ချက်", value=odds.get("note", "") if odds else "")
                        if st.form_submit_button("သိမ်းဆည်းမည်"):
                            store["odds"][mid] = {
                                "favorite": fav_val,
                                "body": body_val.strip(),
                                "total": total_val.strip(),
                                "o1": v1.strip(),
                                "oX": vx.strip(),
                                "o2": v2.strip(),
                                "note": note_val.strip(),
                            }
                            save_store(store)
                            st.rerun()

                if mid.startswith("custom-") and st.button("🗑️ ပွဲဖျက်မည်", key=f"del_{mid}"):
                    store["custom_matches"] = [x for x in store["custom_matches"] if str(x["id"]) != mid]
                    store["odds"].pop(mid, None)
                    save_store(store)
                    st.rerun()
