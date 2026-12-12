#!/usr/bin/env python3
"""
Monitoring opinii produktowych Allegro (TORATEX).
Tier 1: delta tracking przez Allegro API (darmowe).
Tier 2: targeted scraping przez Apify — tylko produkty ze zmianą ratingu.
         Zmiany trafiają do kolejki (data/pending.json), scrape raz dziennie wieczorem
         (oszczędność kredytu). Aktor: memo23/allegro-scraper (tryb productReviews).
Alerty e-mail: negatywne opinie, awarie tokenów, kredyt Apify, puste wyniki aktora,
digest poniedziałkowy.
"""
import datetime as dt
import hashlib
import json
import os
import re
import smtplib
import subprocess
import sys
import time
from email.mime.text import MIMEText
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from requests.adapters import HTTPAdapter, Retry

SESSION = requests.Session()
SESSION.mount("https://", HTTPAdapter(max_retries=Retry(
    total=4, backoff_factor=2, status_forcelist=(429, 500, 502, 503, 504),
    allowed_methods=("GET", "POST"))))

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"                # stan wewnętrzny
PUB = ROOT / "docs" / "data"        # dane publiczne dla dashboardu

ENV = os.environ.get

# login = nazwa konta na Allegro (pole sellerLogin w wynikach aktora) — po nim
# przypisujemy opinię do sklepu. Opinie z innych loginów (obcy sprzedawcy) odrzucamy.
SHOPS = [
    {"key": "tora_official", "secret_name": "ALLEGRO_REFRESH_TOKEN_TORA", "login": "Tora_official"},
    {"key": "toratex_pl", "secret_name": "ALLEGRO_REFRESH_TOKEN_TORATEX", "login": "Toratex_pl"},
    {"key": "TORATEX", "secret_name": "ALLEGRO_REFRESH_TOKEN_BIURO", "login": "Toratex"},
]
LOGIN_TO_SHOP = {s["login"].lower(): s["key"] for s in SHOPS}

PROJEKT = "OPINIE dashboard (Claude)"
NEGATIVE_THRESHOLD = 3
_RATING_DEBUGGED = False
_OFFER_DEBUGGED = False
_PRODUCT_DEBUGGED = False
ROTATION_WARN_DAYS = 75   # ostrzeżenie, gdy rotacja refresh tokena nie działa tyle dni
APIFY_CREDIT_WARN = 0.80  # alert przy 80% zużycia miesięcznego kredytu

# Tier 2 raz dziennie: pierwszy przebieg po TIER2_HOUR (czas PL) albo gdy kolejka
# czeka dłużej niż TIER2_MAX_WAIT_H (np. gdy wieczorem GitHub nie odpalił przebiegu).
TIER2_HOUR = 17
TIER2_MAX_WAIT_H = 26
REVIEWS_ACTOR = "memo23/allegro-scraper"
TOKENS = {}  # access tokeny Allegro z bieżącego przebiegu (tylko w pamięci)

# --- progi ostrożnościowe Tier 2 (po incydencie JBL 09.12.2026: 1 przebieg = 4,60 USD) ---
# Opinie na Allegro są wspólne dla PRODUKTU katalogowego. Gdy wystawimy produkt ogólnodostępny
# (np. głośnik JBL), aktor pobiera i nalicza opinie wszystkich sprzedawców.
MAX_PRODUCT_RATINGS = 200   # oferta z większą liczbą ocen = produkt "obcy", nie pobieramy opinii
FOREIGN_MIN_ROWS = 10       # min. liczba pobranych opinii, by oceniać udział obcych sprzedawców
FOREIGN_SHARE = 0.5         # > 50% opinii z obcych kont -> produkt trafia na listę blokad
COST_PER_REVIEW = 0.003     # USD za 1 pobraną opinię (plan darmowy Apify)
RUN_BUDGET_USD = 0.50       # budżet zwykłego dziennego przebiegu (nadwyżka czeka w kolejce)
BACKFILL_BUDGET_USD = 3.00  # budżet ręcznego backfillu
MIN_CREDIT_USD = 0.05       # poniżej tylu USD na koncie Apify token uznajemy za wyczerpany


# ---------------------------------------------------------------- narzędzia

def now():
    return dt.datetime.now(dt.timezone.utc)


def iso(t=None):
    return (t or now()).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path, obj):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")


def log(msg):
    print(f"[{iso()}] {msg}", flush=True)


# ---------------------------------------------------------------- e-mail

def send_email(subject, html, todo=None):
    """todo = krotka instrukcja 'co masz zrobic' (HTML). Doklejana na koncu maila."""
    subject = f"{PROJEKT} — {subject}"
    user, pwd, to = ENV("SMTP_USER"), ENV("SMTP_PASS"), ENV("ALERT_EMAIL")
    if not (user and pwd and to):
        log(f"MAIL POMINIĘTY (brak konfiguracji SMTP): {subject}")
        return False
    repo = ENV("GH_REPO") or ENV("GITHUB_REPOSITORY") or "lubemar/toratex-opinie"
    box = ("<div style=\"border:1px solid #e2e8f0;border-radius:8px;padding:12px;"
           "margin-top:16px;background:#f8fafc;font-family:system-ui,sans-serif\">"
           "<b>Co jest do zrobienia:</b><br>" + (todo or "Nic — to tylko informacja.") +
           f"<div style='margin-top:10px;color:#64748b;font-size:12px'>"
           f"Projekt: <b>{PROJEKT}</b> · monitoring opinii produktowych Allegro (3 sklepy).<br>"
           f"Repo: https://github.com/{repo} · "
           f"Uruchomienie ręczne: zakładka Actions → Monitor opinii Allegro → Run workflow."
           f"</div></div>")
    html = html + box
    msg = MIMEText(html, "html", "utf-8")
    msg["Subject"] = subject
    msg["From"] = user
    msg["To"] = to
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
            s.login(user, pwd)
            s.sendmail(user, [to], msg.as_string())
        log(f"MAIL WYSŁANY: {subject}")
        return True
    except Exception as e:
        log(f"BŁĄD WYSYŁKI MAILA ({subject}): {e}")
        return False


def dashboard_link():
    url = ENV("DASHBOARD_URL")
    if url:
        return f'<p><a href="{url}">Otwórz dashboard</a></p>'
    return ""


# ---------------------------------------------------------------- Allegro

def allegro_headers(token):
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.allegro.public.v1+json",
    }


def rotate_secret(name, value, shop_key=""):
    """Zapisuje nowy refresh token jako sekret repo (gh CLI, wymaga GH_PAT).
    KRYTYCZNE: Allegro uniewaznia stary token natychmiast po uzyciu. Jesli zapis
    nowego zawiedzie, konto umiera przy nastepnym przebiegu. Dlatego: 3 proby,
    a przy ostatecznej porazce - natychmiastowy alert mailowy."""
    repo = ENV("GH_REPO") or ENV("GITHUB_REPOSITORY") or ""
    if not ENV("GH_TOKEN"):
        log(f"UWAGA: brak GH_PAT — nowy refresh token {name} NIE został zapisany.")
        send_email(
            f"[KRYTYCZNE] Brak GH_PAT — rotacja tokenów nie działa ({shop_key})",
            f"<p>Nowy refresh token dla konta <b>{shop_key}</b> nie mógł zostać zapisany, "
            f"bo brakuje sekretu <code>GH_PAT</code>. Bez tego konto przestanie działać.</p>",
            todo=(f"Dodaj sekret <code>GH_PAT</code> (GitHub → Settings → Secrets and variables "
                  f"→ Actions). To Personal Access Token (classic) z uprawnieniem <b>repo</b>."))
        return False
    last_err = None
    for attempt in range(1, 4):
        try:
            subprocess.run(
                ["gh", "secret", "set", name, "--repo", repo, "--body", value],
                check=True, capture_output=True, text=True, timeout=60,
            )
            log(f"Sekret zaktualizowany: {name}" + (f" (próba {attempt})" if attempt > 1 else ""))
            return True
        except Exception as e:
            last_err = e
            log(f"UWAGA: zapis sekretu {name} — próba {attempt}/3 nieudana: {e}")
            if attempt < 3:
                time.sleep(5 * attempt)
    log(f"BŁĄD KRYTYCZNY: nie udało się zapisać sekretu {name} po 3 próbach.")
    send_email(
        f"[KRYTYCZNE] Nie zapisano nowego tokenu — konto {shop_key} padnie",
        f"<p>Allegro wydało nowy refresh token dla konta <b>{shop_key}</b> i unieważniło stary, "
        f"ale zapis nowego do sekretu <code>{name}</code> nie powiódł się (3 próby).</p>"
        f"<pre>{last_err}</pre>"
        f"<p><b>Skutek:</b> przy następnym przebiegu to konto zgłosi „Invalid refresh token”.</p>",
        todo=(f"Wykonaj ponowną autoryzację tego konta:<br>"
              f"1. Zaloguj się w przeglądarce na Allegro na konto <b>{shop_key}</b>.<br>"
              f"2. W PowerShell: <code>cd C:\\Users\\lubem\\Desktop\\CLAUDIUSZ\\Kokpit_opinie</code> "
              f"potem <code>python scripts\\authorize.py</code><br>"
              f"3. Kliknij „Zezwól”, skopiuj refresh token.<br>"
              f"4. GitHub → Settings → Secrets and variables → Actions → ołówek przy "
              f"<code>{name}</code> → wklej → Update secret.<br>"
              f"5. Actions → Run workflow (sprawdź, czy konto wraca)."))
    return False


def refresh_allegro_token(shop, meta):
    """Odświeża access token; rotuje refresh token w sekretach repo."""
    cid, csec = ENV("ALLEGRO_CLIENT_ID"), ENV("ALLEGRO_CLIENT_SECRET")
    rt = ENV(shop["secret_name"])
    if not (cid and csec and rt):
        raise RuntimeError(f"Brak sekretów Allegro dla {shop['key']}")
    r = requests.post(
        "https://allegro.pl/auth/oauth/token",
        auth=(cid, csec),
        data={"grant_type": "refresh_token", "refresh_token": rt},
        timeout=30,
    )
    if r.status_code != 200:
        raise RuntimeError(f"Refresh tokena {shop['key']}: HTTP {r.status_code} {r.text[:300]}")
    tok = r.json()
    auth_meta = meta.setdefault("auth", {}).setdefault(shop["key"], {})
    new_rt = tok.get("refresh_token")
    if new_rt and new_rt != rt:
        if rotate_secret(shop["secret_name"], new_rt, shop["key"]):
            auth_meta["lastRotation"] = iso()
    else:
        auth_meta.setdefault("lastRotation", iso())
    auth_meta["lastRefreshOk"] = iso()
    return tok["access_token"]


def fetch_offers(token):
    """Wszystkie aktywne oferty konta (paginacja)."""
    out, offset, limit = [], 0, 1000
    while True:
        r = SESSION.get(
            "https://api.allegro.pl/sale/offers",
            headers=allegro_headers(token),
            params={"publication.status": "ACTIVE", "limit": limit, "offset": offset},
            timeout=60,
        )
        r.raise_for_status()
        chunk = r.json().get("offers", [])
        out.extend(chunk)
        if len(chunk) < limit:
            return out
        offset += limit


def fetch_rating(token, offer_id):
    """Rating oferty: liczba opinii, średnia, rozkład 1-5. Parsowanie defensywne."""
    r = SESSION.get(
        f"https://api.allegro.pl/sale/offers/{offer_id}/rating",
        headers=allegro_headers(token), timeout=30,
    )
    if r.status_code == 404:
        return None
    r.raise_for_status()
    j = r.json()
    global _RATING_DEBUGGED
    if not _RATING_DEBUGGED:
        _RATING_DEBUGGED = True
        log(f"RATING RAW (oferta {offer_id}): {json.dumps(j, ensure_ascii=False)[:500]}")

    # niektore API zagniezdzaja dane pod kluczem "rating"
    if isinstance(j.get("rating"), dict):
        j = {**j, **j["rating"]}

    def _num(v):
        try:
            return float(str(v).replace(",", "."))
        except (ValueError, TypeError):
            return None

    avg = None
    for k in ("averageScore", "averageRating", "average", "avg", "value", "score", "rating"):
        avg = _num(j.get(k))
        if avg is not None:
            break

    dist = {str(k): 0 for k in range(1, 6)}
    raw_dist = (j.get("scoreDistribution") or j.get("ratingCountDistribution")
                or j.get("distribution") or j.get("ratings") or j.get("stars") or [])
    if isinstance(raw_dist, dict):
        for star, cnt in raw_dist.items():
            s = str(star)
            if s in dist:
                dist[s] = int(_num(cnt) or 0)
    elif isinstance(raw_dist, list):
        for d in raw_dist:
            if not isinstance(d, dict):
                continue
            star = str(d.get("name") or d.get("rating") or d.get("value") or d.get("star") or "")
            cnt = d.get("count")
            if cnt is None:
                cnt = d.get("quantity")
            if cnt is None:
                cnt = d.get("amount")
            if star in dist:
                dist[star] = int(_num(cnt) or 0)

    total = None
    for k in ("totalResponses", "ratingCount", "ratingsCount", "totalCount", "count", "total", "opinionsCount", "reviewsCount", "size"):
        total = _num(j.get(k))
        if total is not None:
            break
    if total is None:
        total = sum(dist.values())
    return {"avg": round(avg or 0, 2), "total": int(total), "dist": dist}


def fetch_product_id(token, offer_id):
    """ID produktu katalogowego Allegro dla oferty (darmowe API). Opinie na Allegro
    są przypięte do PRODUKTU, wspólne dla wszystkich naszych ofert tego produktu —
    dzięki temu pytamy aktora raz na produkt, a nie raz na ofertę."""
    try:
        r = SESSION.get(f"https://api.allegro.pl/sale/product-offers/{offer_id}",
                        headers=allegro_headers(token), timeout=30)
        if r.status_code != 200:
            return None
        j = r.json()
        global _PRODUCT_DEBUGGED
        ps = j.get("productSet") or []
        pid = None
        if ps and isinstance(ps[0], dict):
            pid = (ps[0].get("product") or {}).get("id")
        if not _PRODUCT_DEBUGGED:
            _PRODUCT_DEBUGGED = True
            log(f"PRODUCT ID (oferta {offer_id}): {pid}")
        return str(pid) if pid else None
    except Exception as e:
        log(f"productId dla {offer_id}: blad {e}")
        return None


# ---------------------------------------------------------------- Tier 1: delta

def collect_current_state(meta, alerts):
    """Zbiera aktualny stan ratingów ze wszystkich kont. Zwraca dict offerId -> stan."""
    config = load_json(DATA / "config.json", {})
    exclude = set(str(x) for x in config.get("excludeOfferIds", []))
    current, ok_shops = {}, 0
    for shop in SHOPS:
        try:
            token = refresh_allegro_token(shop, meta)
            TOKENS[shop["key"]] = token
            offers = fetch_offers(token)
            log(f"{shop['key']}: {len(offers)} aktywnych ofert")
            global _OFFER_DEBUGGED
            for off in offers:
                oid = str(off.get("id"))
                if oid in exclude:
                    continue
                if not _OFFER_DEBUGGED:
                    _OFFER_DEBUGGED = True
                    log(f"OFFER KEYS: {sorted(off.keys())}")
                    log(f"OFFER external: {json.dumps(off.get('external'), ensure_ascii=False)}")
                    log(f"OFFER stock: {json.dumps(off.get('stock'), ensure_ascii=False)} "
                        f"stats: {json.dumps(off.get('stats'), ensure_ascii=False)}")
                rating = fetch_rating(token, oid)
                if rating is None:
                    continue
                ext = off.get("external") or {}
                sku = (ext.get("id") if isinstance(ext, dict) else "") or ""
                ean = (off.get("ean") or off.get("gtin") or off.get("eanCode") or "")
                stock = off.get("stock") or {}
                ostats = off.get("stats") or {}
                current[oid] = {
                    "name": off.get("name", ""),
                    "shop": shop["key"],
                    "url": f"https://allegro.pl/oferta/{oid}",
                    "sku": sku,
                    "ean": ean,
                    "sales": stock.get("sold"),
                    "stockAvailable": stock.get("available"),
                    "visits": ostats.get("visitsCount"),
                    "watchers": ostats.get("watchersCount"),
                    **rating,
                }
                time.sleep(0.05)  # grzecznościowy odstęp; limit API to 9000/min
            ok_shops += 1
        except Exception as e:
            log(f"BŁĄD konta {shop['key']}: {e}")
            alerts.append(("token", shop["key"], str(e)))
    if ok_shops == 0:
        raise RuntimeError("Żadne konto Allegro nie działa — przerywam bez nadpisania stanu.")
    failed = [a[1] for a in alerts if a[0] == "token"]
    return current, failed


def diff_state(prev, curr):
    """Porównuje stany. Zwraca listę ofert ze zmianą liczby/rozkładu opinii."""
    deltas = []
    for oid, c in curr.items():
        p = prev.get(oid)
        if p is None:
            if c["total"] > 0:
                deltas.append(_delta_entry(oid, c, {"avg": 0, "total": 0, "dist": {}}, new_offer=True))
            continue
        if c["total"] != p["total"] or c["dist"] != p.get("dist", {}):
            deltas.append(_delta_entry(oid, c, p))
    return deltas


def _delta_entry(oid, c, p, new_offer=False):
    per_star = {}
    for s in ("1", "2", "3", "4", "5"):
        d = c["dist"].get(s, 0) - p.get("dist", {}).get(s, 0)
        if d:
            per_star[s] = d
    return {
        "offerId": oid, "name": c["name"], "shop": c["shop"], "url": c["url"],
        "before": {"avg": p.get("avg", 0), "total": p.get("total", 0)},
        "after": {"avg": c["avg"], "total": c["total"]},
        "perStar": per_star, "newOffer": new_offer,
    }


# ---------------------------------------------------------------- Tier 2: Apify

class ApifyCreditError(Exception):
    pass


def apify_tokens():
    return [t for t in (ENV("APIFY_TOKEN"), ENV("APIFY_TOKEN_2")) if t]


def apify_usage(token):
    """Zwraca (zużycie USD, limit USD) albo None."""
    try:
        r = requests.get("https://api.apify.com/v2/users/me/limits",
                         params={"token": token}, timeout=30)
        if r.status_code != 200:
            return None
        d = r.json().get("data", {})
        cur = d.get("current", {}).get("monthlyUsageUsd")
        lim = d.get("limits", {}).get("maxMonthlyUsageUsd")
        if cur is None or not lim:
            return None
        return float(cur), float(lim)
    except Exception:
        return None


def run_actor(actor, token, payload, timeout_s=1500, actor_timeout=600, max_charge=None):
    """Odpala aktora Apify i zwraca itemy z datasetu.
    actor_timeout = limit czasu pojedynczego runu po stronie Apify (sekundy).
    max_charge = twardy limit kosztu runu w USD (Apify sam zatrzyma run po jego osiagnieciu)."""
    params = {"token": token, "timeout": actor_timeout}
    if max_charge:
        params["maxTotalChargeUsd"] = f"{max_charge:.2f}"
    r = requests.post(
        f"https://api.apify.com/v2/acts/{actor}/runs",
        params=params, json=payload, timeout=60,
    )
    if r.status_code == 402:
        raise ApifyCreditError(f"Brak kredytu Apify (HTTP 402): {r.text[:200]}")
    if r.status_code not in (200, 201):
        raise RuntimeError(f"Start aktora: HTTP {r.status_code} {r.text[:300]}")
    run = r.json()["data"]
    run_id = run["id"]
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        time.sleep(10)
        rr = requests.get(f"https://api.apify.com/v2/actor-runs/{run_id}",
                          params={"token": token}, timeout=30)
        rr.raise_for_status()
        rd = rr.json()["data"]
        status = rd["status"]
        if status == "SUCCEEDED":
            ds = rd["defaultDatasetId"]
            items = requests.get(
                f"https://api.apify.com/v2/datasets/{ds}/items",
                params={"token": token, "format": "json", "clean": "true"},
                timeout=120,
            )
            items.raise_for_status()
            return items.json()
        if status in ("FAILED", "ABORTED", "TIMED-OUT"):
            msg = rd.get("statusMessage", "")
            if "usage" in msg.lower() or "credit" in msg.lower() or "payment" in msg.lower():
                raise ApifyCreditError(f"Run {status}: {msg}")
            raise RuntimeError(f"Run Apify {status}: {msg}")
    raise RuntimeError("Run Apify: przekroczono limit czasu oczekiwania")


CHUNK_SIZE = 25  # ofert na jeden run aktora — Allegro blokuje masowe wejscia, wiec male paczki

def apify_scrape(urls, alerts, budget=RUN_BUDGET_USD):
    """Scrapuje opinie partiami (CHUNK_SIZE produktow/run). Tolerancja czesciowych bledow:
    jedna paczka padnie -> reszta leci dalej, zebrane opinie sie zapisuja.
    Fallback na drugi token przy braku kredytu. Zwraca (items, lista_url_z_nieudanych_paczek).

    Zawsze komplet opinii produktu (maxReviewsPerProduct=0): aktor zwraca opinie
    w kolejnosci Allegro, nie od najnowszych — limit gubilby nowe opinie.

    budget = limit kosztu calego wywolania (USD). Kazdy run dostaje twardy limit
    maxTotalChargeUsd; po wyczerpaniu budzetu dalsze paczki zostaja w kolejce.
    Brak kredytu na wszystkich tokenach -> ApifyCreditError (to nie awaria).
    """
    # Uwaga: stara zmienna APIFY_ACTOR_ID celowo ignorowana (wskazywala na zepsutego
    # aktora e-commerce/allegro-reviews-scraper, ktory od 28.10.2026 zwraca 0 wynikow).
    actor = (ENV("APIFY_REVIEWS_ACTOR") or REVIEWS_ACTOR).replace("/", "~")
    template = load_json(ROOT / "apify_input.json", {})
    urls_key = template.pop("__urlsKey", "startUrls")
    urls_format = template.pop("__urlsFormat", "objects")
    base = dict(template)
    base.setdefault("dataType", "productReviews")
    base.setdefault("maxItemsPerQuery", 1)
    base["maxReviewsPerProduct"] = 0

    tokens = apify_tokens()
    if not tokens:
        raise RuntimeError("Brak APIFY_TOKEN w sekretach")

    urls = list(urls)
    chunks = [urls[i:i + CHUNK_SIZE] for i in range(0, len(urls), CHUNK_SIZE)]
    all_items, failed, failed_urls = [], 0, []
    credit_dead = set()  # tokeny bez kredytu — nie probujemy ich ponownie
    remaining = {}       # token -> pozostaly kredyt USD (None = nieznany)
    for ti, tok in enumerate(tokens, start=1):
        u = apify_usage(tok)
        remaining[ti] = (u[1] - u[0]) if u else None
        if remaining[ti] is not None and remaining[ti] < MIN_CREDIT_USD:
            log(f"Token Apify #{ti}: kredyt wyczerpany (zostalo ${remaining[ti]:.2f}) — pomijam")
            credit_dead.add(ti)
    if len(credit_dead) == len(tokens):
        raise ApifyCreditError("kredyt wyczerpany na wszystkich tokenach Apify")
    budget_left = float(budget)
    last = None

    for ci, chunk in enumerate(chunks, start=1):
        if budget_left < 0.03:
            log(f"Budzet przebiegu (${budget:.2f}) wyczerpany — paczki {ci}..{len(chunks)} zostaja w kolejce")
            for rest in chunks[ci - 1:]:
                failed += 1
                failed_urls.extend(rest)
            break
        payload = dict(base)
        payload[urls_key] = ([{"url": u} for u in chunk] if urls_format == "objects"
                             else list(chunk))
        ok = False
        for ti, tok in enumerate(tokens, start=1):
            if ti in credit_dead:
                continue
            cap = budget_left
            if remaining.get(ti) is not None:
                cap = min(cap, remaining[ti] - 0.01)
            cap = max(round(cap, 2), 0.03)
            try:
                items = run_actor(actor, tok, payload, max_charge=cap)
                all_items.extend(items)
                spent = len(items) * COST_PER_REVIEW + 0.01
                budget_left -= spent
                if remaining.get(ti) is not None:
                    remaining[ti] -= spent
                log(f"Apify paczka {ci}/{len(chunks)} OK (token #{ti}): "
                    f"{len(items)} itemow [{len(chunk)} ofert], limit runu ${cap:.2f}, "
                    f"szac. koszt ${spent:.2f}")
                ok = True
                break
            except ApifyCreditError as e:
                log(f"Token Apify #{ti}: brak kredytu — {e}")
                alerts.append(("apify_credit_exhausted", f"token #{ti}", str(e)))
                credit_dead.add(ti)
                last = e
            except Exception as e:
                log(f"Apify paczka {ci}/{len(chunks)} BLAD (token #{ti}): {e}")
                last = e
                break  # blad nie-kredytowy: nie probuj innego tokena dla tej paczki
        if not ok:
            failed += 1
            failed_urls.extend(chunk)
        if len(credit_dead) == len(tokens):
            log("Wszystkie tokeny Apify bez kredytu — przerywam dalsze paczki")
            for rest in chunks[ci:]:
                failed += 1
                failed_urls.extend(rest)
            break

    if not all_items and failed and len(credit_dead) == len(tokens):
        raise ApifyCreditError(f"kredyt wyczerpany na wszystkich tokenach Apify ({last})")
    if not all_items and failed:
        raise RuntimeError(f"Apify: wszystkie {failed} paczek nieudane (ostatni blad: {last})")
    if failed:
        log(f"Apify: {failed}/{len(chunks)} paczek nieudanych, "
            f"{len(all_items)} itemow zebranych mimo to")
    return all_items, failed_urls


# ----------------------------------------------------- normalizacja opinii

def _pick(item, keys):
    for k in keys:
        v = item.get(k)
        if v not in (None, "", []):
            return v
    return None


def extract_offer_id(item):
    v = _pick(item, ["offerId", "offerID", "itemId", "offer_id"])
    if v:
        return str(v)
    for key in ("url", "offerUrl", "itemUrl", "link"):
        u = item.get(key) or ""
        m = re.search(r"/oferta/(?:[\w-]*-)?(\d{8,})", str(u)) or re.search(r"(\d{10,})", str(u))
        if m:
            return m.group(1)
    return None


def _clean(v):
    """None / 'null' -> ''."""
    if v is None:
        return ""
    s = str(v).strip()
    return "" if s.lower() in ("null", "none") else s


def _norm_date(s):
    """'2025-12-03 20:28:02 UTC' -> '2025-12-03T20:28:02Z' (format czytelny dla dashboardu)."""
    s = _clean(s)
    m = re.match(r"^(\d{4}-\d\d-\d\d)[ T](\d\d:\d\d:\d\d)(?:\.\d+)?\s*(?:UTC|Z)?$", s)
    return f"{m.group(1)}T{m.group(2)}Z" if m else s


def pick_offer(queried_oid, review_shop, sku, group_offers, offer_lookup):
    """Opinia jest przypieta do produktu, a aktor podaje tylko oferte, o ktora pytalismy.
    Wybieramy nasza oferte tego produktu w sklepie, w ktorym wystawiono opinie:
    1) oferta z tej samej grupy produktu, 2) oferta z tym samym LN, 3) oferta pytana."""
    if review_shop:
        for oid in group_offers or []:
            if offer_lookup.get(oid, {}).get("shop") == review_shop:
                return oid
        if sku:
            for oid, c in offer_lookup.items():
                if c.get("shop") == review_shop and (c.get("sku") or "") == sku:
                    return oid
    return queried_oid


def normalize_review(item, offer_lookup, groups_by_offer=None):
    """Schemat aktora memo23/allegro-scraper, dataType=productReviews (zweryfikowany 04.12.2026):
    reviewId, author (np. 'r...9'), text, pros, cons, rating (1-5), createdAt, offerId
    (= oferta, o ktora pytalismy), productId, sellerLogin (konto, na ktorym wystawiono opinie).
    Parsowanie defensywne — obsluguje tez stary schemat (id, opinion, author{name}).
    Zwraca None dla opinii z obcego konta."""
    queried = extract_offer_id(item)

    rating_raw = _pick(item, ["rating", "score", "stars", "ratingValue"])
    if isinstance(rating_raw, dict):
        rating_raw = (rating_raw.get("label") or rating_raw.get("value")
                      or rating_raw.get("rating") or rating_raw.get("score"))
    rating = None
    if rating_raw is not None:
        m = re.search(r"\d+(?:[.,]\d+)?", str(rating_raw))  # obsluguje tez '5/5'
        rating = float(m.group(0).replace(",", ".")) if m else None

    author_raw = _pick(item, ["author", "user", "username", "login", "reviewer", "buyer"]) or ""
    if isinstance(author_raw, dict):
        author_raw = author_raw.get("name") or author_raw.get("login") or ""

    content = _clean(_pick(item, ["text", "opinion", "content", "comment", "review", "description"]))
    date = _norm_date(_pick(item, ["createdAt", "date", "publishedAt", "creationDate", "reviewDate"]))
    pros = _clean(_pick(item, ["pros", "advantages", "positives"]))
    cons = _clean(_pick(item, ["cons", "disadvantages", "negatives"]))

    # sklep: z konta, na ktorym wystawiono opinie (sellerLogin); obce konta odrzucamy
    seller = item.get("sellerLogin")
    if isinstance(item.get("seller"), dict):
        seller = seller or item["seller"].get("login")
    review_shop = ""
    if seller:
        review_shop = LOGIN_TO_SHOP.get(str(seller).lower(), "")
        if not review_shop:
            return None

    qinfo = offer_lookup.get(queried, {})
    oid = pick_offer(queried, review_shop, qinfo.get("sku", ""),
                     (groups_by_offer or {}).get(queried), offer_lookup)
    info = offer_lookup.get(oid, {})
    name = info.get("name") or str(item.get("productTitle") or "")[:90]

    rid = item.get("reviewId") or item.get("id")
    if not rid:
        rid = hashlib.sha1(f"{oid}|{author_raw}|{date}|{content}".encode()).hexdigest()[:16]

    return {
        "id": str(rid), "offerId": oid,
        "offerName": name, "shop": review_shop or info.get("shop", ""),
        "url": info.get("url", f"https://allegro.pl/oferta/{oid}" if oid else ""),
        "rating": rating, "content": content,
        "author": str(author_raw), "date": date,
        "pros": pros, "cons": cons,
        "sku": info.get("sku", ""), "ean": info.get("ean", ""),
    }


def merge_reviews(stored, scraped_items, offer_lookup, groups_by_offer=None):
    """
    Dopisuje nowe opinie ORAZ aktualizuje edytowane (ta sama id, zmieniona ocena/tresc).
    Poprawia tez sklep istniejacych opinii (stary aktor przypisywal sklep pytanej oferty,
    nowy podaje konto, na ktorym opinie wystawiono). Nie usuwa starych opinii.
    Zwraca (nowa_lista, nowe_opinie, spadly_do_negatywnej, liczba_odrzuconych_obcych).
    """
    normalized, foreign = [], 0
    for it in scraped_items:
        n = normalize_review(it, offer_lookup, groups_by_offer)
        if n is None:
            foreign += 1
            continue
        if n["offerId"]:
            normalized.append(n)

    by_id = {rv["id"]: rv for rv in stored}
    ts = iso()
    new_reviews, updated, newly_negative, shop_fixed = [], 0, [], 0
    for n in normalized:
        old = by_id.get(n["id"])
        if old is None:
            n["firstSeen"] = ts
            by_id[n["id"]] = n
            new_reviews.append(n)
            continue
        if n["shop"] and old.get("shop") != n["shop"]:
            # korekta sklepu: przepinamy na nasza oferte w wlasciwym sklepie
            old["shop"] = n["shop"]
            if offer_lookup.get(n["offerId"], {}).get("shop") == n["shop"]:
                old["offerId"], old["url"] = n["offerId"], n["url"]
                old["offerName"], old["sku"] = n["offerName"], n["sku"] or old.get("sku", "")
            shop_fixed += 1
        def _ws(s):  # porownanie odporne na roznice w bialych znakach miedzy aktorami
            return re.sub(r"\s+", " ", s or "").strip()
        if (old.get("rating") != n["rating"] or _ws(old.get("content")) != _ws(n["content"])
                or _ws(old.get("pros")) != _ws(n["pros"]) or _ws(old.get("cons")) != _ws(n["cons"])):
            orat, nrat = old.get("rating"), n.get("rating")
            old.update({"rating": nrat, "content": n["content"], "pros": n["pros"],
                        "cons": n["cons"], "updatedAt": ts})
            if nrat is not None and nrat <= NEGATIVE_THRESHOLD and (orat is None or orat > NEGATIVE_THRESHOLD):
                newly_negative.append(old)
            updated += 1

    if foreign:
        log(f"Odrzucono {foreign} opinii z obcych kont (nie nasze loginy)")
    if updated:
        log(f"Zaktualizowano {updated} edytowanych opinii")
    if shop_fixed:
        log(f"Poprawiono sklep w {shop_fixed} opiniach (wg konta, na ktorym je wystawiono)")

    result = list(by_id.values())
    result.sort(key=lambda r: (r.get("date") or "", r.get("firstSeen") or ""), reverse=True)
    return result, new_reviews, newly_negative, foreign


# ---------------------------------------------------------------- alerty

def alert_negative_reviews(new_reviews):
    neg = [r for r in new_reviews if r.get("rating") is not None and r["rating"] <= NEGATIVE_THRESHOLD]
    if not neg:
        return
    rows = ""
    for r in neg:
        rows += (
            f'<li><b>{r["offerName"] or r["offerId"]}</b> ({r["shop"]}) — '
            f'<b>{r["rating"]:.0f}★</b><br>'
            f'„{r["content"] or "(bez treści)"}”<br>'
            f'{("Wady: " + r["cons"] + "<br>") if r["cons"] else ""}'
            f'<a href="{r["url"]}">Otwórz ofertę</a></li>'
        )
    send_email(
        f"[ALERT] Negatywna opinia na Allegro ({len(neg)})",
        f"<p>Nowe opinie z oceną ≤ {NEGATIVE_THRESHOLD}★:</p><ul>{rows}</ul>{dashboard_link()}",
        todo=("Przeczytaj opinię i zdecyduj o reakcji (kontakt z klientem, poprawa opisu/produktu). "
              "System nic więcej nie wymaga — to alert operacyjny, nie awaria."))


def check_empty_results(meta, products_asked, rows):
    """Wykrywa cicha awarie aktora: run 'udany', ale 0 opinii (tak padl stary aktor 28.10.2026
    i przez 5 tygodni nikt nie wiedzial). Zwraca True, gdy to awaria (przebieg ma byc czerwony)."""
    if rows > 0:
        meta["emptyStreak"] = 0
        return False
    meta["emptyStreak"] = meta.get("emptyStreak", 0) + 1
    streak = meta["emptyStreak"]
    log(f"UWAGA: aktor zwrocil 0 opinii dla {products_asked} produktow (seria pustych: {streak})")
    if streak >= 3 or (streak >= 2 and products_asked >= 3):
        today = now().strftime("%Y-%m-%d")
        if meta.get("emptyAlertSent") != today:
            send_email(
                "[AWARIA] Aktor Apify zwraca puste wyniki",
                f"<p>Kolejny raz z rzędu (seria: <b>{streak}</b>) aktor opinii skończył się "
                f"„sukcesem”, ale nie zwrócił ani jednej opinii (pytane produkty: {products_asked}).</p>"
                f"<p>Tak wyglądała awaria z 28.10.2026: aktor przestał działać, a system milczał. "
                f"Produkty czekają w kolejce — nic nie przepada, ale nowych opinii nie ma.</p>",
                todo=("1. apify.com → Runs → ostatni run aktora <code>memo23/allegro-scraper</code> → "
                      "zakładka Log: szukaj „403”, „blocked”, „0 rows”.<br>"
                      "2. Prześlij log do analizy (wątek OPINIE dashboard w Claude) — "
                      "może trzeba zmienić aktora."))
            meta["emptyAlertSent"] = today
        return True
    return False


def alert_token_failures(alerts):
    fails = [a for a in alerts if a[0] == "token"]
    for _, shop, err in fails:
        send_email(
            f"[AWARIA] Konto Allegro: {shop}",
            f"<p>Pobieranie danych konta <b>{shop}</b> nie powiodło się:</p>"
            f"<pre>{str(err)[:300]}</pre>"
            f"<p>Pozostałe konta działają dalej; dane tego konta są zamrożone do naprawy.</p>",
            todo=("Jeśli w błędzie jest <b>Invalid refresh token</b> — wykonaj ponowną autoryzację:<br>"
                  f"1. Zaloguj się w przeglądarce na Allegro na konto <b>{shop}</b>.<br>"
                  "2. PowerShell: <code>cd C:\\Users\\lubem\\Desktop\\CLAUDIUSZ\\Kokpit_opinie</code>, "
                  "potem <code>python scripts\\authorize.py</code><br>"
                  "3. Kliknij „Zezwól”, skopiuj refresh token.<br>"
                  "4. GitHub → Settings → Secrets and variables → Actions → ołówek przy właściwym "
                  "<code>ALLEGRO_REFRESH_TOKEN_...</code> → wklej → Update secret.<br>"
                  "5. Actions → Run workflow.<br><br>"
                  "Jeśli to błąd sieci (Connection reset / timeout) — <b>nic nie rób</b>, "
                  "system spróbuje ponownie przy kolejnym przebiegu."))


def check_rotation_age(meta):
    """Ostrzega, gdy rotacja refresh tokena nie zadziałała od ROTATION_WARN_DAYS dni."""
    for shop in SHOPS:
        a = meta.get("auth", {}).get(shop["key"], {})
        last = a.get("lastRotation")
        if not last:
            continue
        age = (now() - dt.datetime.fromisoformat(last.replace("Z", "+00:00"))).days
        if age >= ROTATION_WARN_DAYS:
            warned = a.get("rotationWarnedAt")
            if warned and (now() - dt.datetime.fromisoformat(warned.replace("Z", "+00:00"))).days < 7:
                continue
            send_email(
                f"[UWAGA] Token Allegro ({shop['key']}): rotacja nie działa od {age} dni",
                f"<p>Refresh token konta <b>{shop['key']}</b> nie został zrotowany od <b>{age} dni</b>. "
                f"Tokeny Allegro żyją ~3 miesiące — jeśli rotacja nie ruszy, system straci dostęp.</p>"
                f"</p>",
                todo=("1. Sprawdź sekret <code>GH_PAT</code> (GitHub → Settings → Developer settings "
                      "→ Personal access tokens (classic)) — czy nie wygasł.<br>"
                      f"2. Dla pewności wykonaj ponowną autoryzację konta <b>{shop['key']}</b> "
                      "(<code>python scripts\\authorize.py</code>) i podmień sekret."))
            a["rotationWarnedAt"] = iso()


def check_apify_credit(meta):
    """Alert przy >= 80% zużycia kredytu (raz na miesiąc kalendarzowy, per token)."""
    month = now().strftime("%Y-%m")
    usage_summary = []
    for i, tok in enumerate(apify_tokens(), start=1):
        u = apify_usage(tok)
        if not u:
            continue
        cur, lim = u
        pct = cur / lim if lim else 0
        usage_summary.append({"token": i, "usedUsd": round(cur, 2), "limitUsd": lim,
                              "pct": round(pct * 100, 1)})
        key = f"apifyWarn_{i}"
        if pct >= APIFY_CREDIT_WARN and meta.get(key) != month:
            send_email(
                f"[UWAGA] Apify token #{i}: zużyto {pct * 100:.0f}% miesięcznego kredytu",
                f"<p>Zużycie: <b>${cur:.2f} / ${lim:.2f}</b>. Po wyczerpaniu kredytu "
                f"system przełączy się na drugi token (jeśli ustawiony) albo Tier 2 stanie. "
                f"Tier 1 (wykrywanie zmian) działa dalej niezależnie.</p>",
                todo=("Nic pilnego. Kredyt resetuje się z początkiem miesiąca. "
                      "Jeśli chcesz zapas: dodaj sekret <code>APIFY_TOKEN_2</code> "
                      "(token z drugiego konta Apify) — system przełączy się automatycznie."))
            meta[key] = month
    meta["apifyUsage"] = usage_summary


def monday_digest(meta, history):
    """Poniedziałkowy dowód życia + statystyki tygodnia. Wysyłany ZAWSZE w poniedziałek."""
    if now().weekday() != 0:
        return
    if meta.get("digestSent") == now().strftime("%Y-%m-%d"):
        return
    week = history[-7:]
    new_total = sum(h.get("newReviews", 0) for h in week)
    neg_total = sum(h.get("negativeNew", 0) for h in week)
    runs = len(week)
    rows = "".join(
        f"<tr><td>{h['date']}</td><td>{h.get('offersChecked', '-')}</td>"
        f"<td>{h.get('deltas', 0)}</td><td>{h.get('newReviews', 0)}</td>"
        f"<td>{h.get('negativeNew', 0)}</td></tr>"
        for h in week
    )
    if meta.get("emptyStreak", 0) >= 2:
        status = "[UWAGA] Tygodniowy digest — aktor opinii zwraca puste wyniki"
    else:
        status = "[OK] Tygodniowy digest opinii — system działa"
    send_email(
        f"{status} ({new_total} nowych, {neg_total} negatywnych)",
        f"<p>System monitoringu opinii <b>działa</b>. Ostatni udany przebieg: {iso()}.</p>"
        f"<p>Ostatnie {runs} przebiegów:</p>"
        f"<table border='1' cellpadding='4' cellspacing='0'>"
        f"<tr><th>Data</th><th>Ofert</th><th>Delty</th><th>Nowe opinie</th><th>Negatywne</th></tr>"
        f"{rows}</table>{dashboard_link()}"
        f"<p style='color:#888'>Ten mail przychodzi w każdy poniedziałek — również przy zerze zmian. "
        f"Jego brak oznacza, że system nie działa.</p>",
        todo="Nic. To cotygodniowe potwierdzenie, że monitoring żyje.")
    meta["digestSent"] = now().strftime("%Y-%m-%d")


def sales_band(n):
    """Anonimizacja sprzedazy do przedzialow (na publiczny dashboard)."""
    n = n or 0
    if n <= 0:
        return "0"
    if n < 10:
        return "1-9"
    if n < 50:
        return "10-49"
    if n < 100:
        return "50-99"
    return "100+"


def weekly_call_list(meta, current):
    """Poniedzialkowa lista do obdzwonki. DANE WRAZLIWE (sprzedaz, LN) — tylko mailem, nie na public."""
    if now().weekday() != 0:
        return
    if meta.get("callListSent") == now().strftime("%Y-%m-%d"):
        return
    opps = [c for c in current.values() if (c.get("sales") or 0) > 0 and c.get("total", 0) <= 2]
    opps.sort(key=lambda c: -(c.get("sales") or 0))
    low = [c for c in current.values()
           if c.get("total", 0) >= 3 and c.get("avg") and c["avg"] < 4.7]
    low.sort(key=lambda c: c.get("avg") or 0)
    if not opps and not low:
        return
    head = ("<tr><th>LN</th><th>Produkt</th><th>Sklep</th><th>Sprzedaz</th>"
            "<th>Opinie</th><th>Ocena</th><th></th></tr>")

    def rows(items):
        out = ""
        for c in items[:30]:
            out += (f"<tr><td>{c.get('sku') or '-'}</td>"
                    f"<td>{(c.get('name') or '')[:60]}</td>"
                    f"<td>{c.get('shop', '')}</td>"
                    f"<td align='right'>{c.get('sales') or 0}</td>"
                    f"<td align='right'>{c.get('total', 0)}</td>"
                    f"<td align='right'>{c.get('avg') or '-'}</td>"
                    f"<td><a href=\"{c.get('url', '')}\">oferta</a></td></tr>")
        return out

    html = "<p>Lista do obdzwonki (dane wrazliwe — wysylane tylko mailem, nie na dashboard).</p>"
    if opps:
        html += (f"<h3>Okazje: sprzedaje sie, ale &le;2 opinie ({len(opps)})</h3>"
                 f"<table border='1' cellpadding='4' cellspacing='0'>{head}{rows(opps)}</table>")
    if low:
        html += (f"<h3>Niska ocena (&lt;4,7 przy &ge;3 opiniach) ({len(low)})</h3>"
                 f"<table border='1' cellpadding='4' cellspacing='0'>{head}{rows(low)}</table>")
    send_email(f"[LISTA] Produkty do obdzwonki — {len(opps)} okazji, {len(low)} niskich ocen", html)
    meta["callListSent"] = now().strftime("%Y-%m-%d")


# ---------------------------------------------------------------- main

def main():
    alerts = []
    meta = load_json(DATA / "meta.json", {})
    prev_state = load_json(DATA / "state.json", {})
    stored = load_json(PUB / "reviews.json", {"reviews": []}).get("reviews", [])
    history = [json.loads(l) for l in
               (DATA / "history.jsonl").read_text(encoding="utf-8").splitlines()
               ] if (DATA / "history.jsonl").exists() else []
    backfill = (ENV("BACKFILL") or "").lower() == "true"
    force_lns = set(x.strip().upper() for x in (ENV("FORCE_LNS") or "").split(",") if x.strip())
    baseline = not prev_state

    meta["lastRun"] = iso()

    # --- Tier 1
    current, failed_shops = collect_current_state(meta, alerts)
    if failed_shops:
        kept = 0
        for oid, s in prev_state.items():
            if s.get("shop") in failed_shops and oid not in current:
                current[oid] = s
                kept += 1
        log(f"Awaria sklepow {failed_shops}: zachowano {kept} ofert z poprzedniego stanu "
            f"(unikamy falszywych delt i utraty danych)")
    deltas = diff_state(prev_state, current)
    log(f"Tier 1: {len(current)} ofert, {len(deltas)} z deltą"
        + (" (baseline — pierwszy przebieg)" if baseline else ""))

    # --- kolejka: oferty ze zmiana czekaja na wieczorny scrape (data/pending.json)
    pending = load_json(DATA / "pending.json", {})
    if not baseline:
        for d in deltas:
            pending.setdefault(d["offerId"], iso())
    if baseline:
        log("Baseline: zapisuję stan początkowy, bez scrape'u (użyj backfill, by pobrać historię)")

    forced = {}
    if force_lns:
        forced = {oid: c for oid, c in current.items()
                  if ((c.get("sku") or "").upper() in force_lns) or (oid in force_lns)}
        log(f"FORCE: {len(forced)} ofert do natychmiastowego scrape wg LN/ID {sorted(force_lns)}")

    # --- czy Tier 2 ma ruszyc w tym przebiegu
    local = now().astimezone(ZoneInfo("Europe/Warsaw"))
    today_pl = local.strftime("%Y-%m-%d")
    oldest_h = max([(now() - dt.datetime.fromisoformat(t.replace("Z", "+00:00"))).total_seconds() / 3600
                    for t in pending.values()] or [0])
    if backfill:
        to_scrape_ids = [oid for oid, c in current.items() if c["total"] > 0]
        reason = "BACKFILL (wszystkie produkty z opiniami)"
    elif forced:
        to_scrape_ids = list(forced.keys())
        reason = "FORCE"
    elif pending and meta.get("tier2Date") != today_pl and (
            local.hour >= TIER2_HOUR or oldest_h >= TIER2_MAX_WAIT_H):
        to_scrape_ids = list(pending.keys())
        reason = (f"wieczorny scrape kolejki" if local.hour >= TIER2_HOUR
                  else f"kolejka czeka {oldest_h:.0f} h")
    else:
        to_scrape_ids = []
        reason = ""
        if pending:
            log(f"Tier 2: {len(pending)} ofert w kolejce — scrape po {TIER2_HOUR}:00 (czas PL)")

    # --- progi ostroznosciowe: produkty "obce" (ogolnodostepne) nie ida do Apify
    pcache = load_json(DATA / "products.json", {})
    config = load_json(DATA / "config.json", {})
    allow = set(str(x) for x in config.get("alwaysScrapeOfferIds", []))
    max_ratings = int(config.get("maxProductRatings", MAX_PRODUCT_RATINGS))
    blocked_offers = meta.setdefault("blockedOffers", {})
    blocked_products = meta.setdefault("blockedProducts", {})
    newly_blocked = []

    def _block(oid, reason):
        c = current.get(oid, {})
        if oid not in blocked_offers:
            blocked_offers[oid] = {"reason": reason, "since": iso(), "name": c.get("name", ""),
                                   "shop": c.get("shop", ""), "ratings": c.get("total", 0)}
            newly_blocked.append(oid)
        pending.pop(oid, None)

    for oid in list(pending.keys()) + list(to_scrape_ids):
        if oid in allow:
            continue
        c = current.get(oid, {})
        if c.get("total", 0) > max_ratings:
            _block(oid, f"ponad {max_ratings} ocen ({c.get('total')}) — produkt ogolnodostepny")
        elif oid in blocked_offers or pcache.get(oid) in blocked_products:
            _block(oid, "produkt na liscie blokad")
    skipped = [o for o in to_scrape_ids if o in blocked_offers and o not in allow]
    if skipped:
        log(f"PROG: pominieto {len(skipped)} ofert produktow ogolnodostepnych/zablokowanych: {skipped[:10]}")
    to_scrape_ids = [o for o in to_scrape_ids if o not in set(skipped)]

    # --- grupowanie po produkcie: jedna oferta na produkt (opinie sa wspolne dla produktu)
    groups = {}
    for oid in to_scrape_ids:
        pid = pcache.get(oid)
        if not pid:
            tok = TOKENS.get(current.get(oid, {}).get("shop", ""))
            pid = fetch_product_id(tok, oid) if tok else None
            if pid:
                pcache[oid] = pid
            time.sleep(0.05)
        groups.setdefault(pid or f"offer:{oid}", []).append(oid)
    rep_of = {}             # oferta reprezentujaca produkt -> wszystkie oferty produktu
    for key, oids in groups.items():
        if key in blocked_products:
            for o in oids:
                _block(o, "produkt na liscie blokad")
            continue
        rep = next((o for o in oids if o in current), oids[0])
        rep_of[rep] = oids

    # --- budzet przebiegu: najpierw najmniejsze produkty, nadwyzka czeka w kolejce do jutra
    budget = BACKFILL_BUDGET_USD if backfill else float(config.get("runBudgetUsd", RUN_BUDGET_USD))
    def _est(rep):   # szacowany koszt: liczba ocen produktu x cena opinii (z zapasem — nie kazda ocena ma tresc)
        return max(current.get(o, {}).get("total", 0) for o in rep_of[rep]) * COST_PER_REVIEW + 0.005
    deferred, est_total = 0, 0.0
    if rep_of:
        picked = {}
        for rep in sorted(rep_of, key=_est):
            if picked and est_total + _est(rep) > budget:
                deferred += 1
                continue
            picked[rep] = rep_of[rep]
            est_total += _est(rep)
        if deferred:
            log(f"PROG: budzet ${budget:.2f} — {deferred} produktow odlozonych na kolejny dzien "
                f"(szac. koszt wybranych ${est_total:.2f})")
        rep_of = picked

    new_reviews, newly_negative = [], []
    scrape_failed = empty_failure = credit_out = False
    rows = 0
    if rep_of:
        log(f"Tier 2 ({reason}): {len(to_scrape_ids)} ofert -> {len(rep_of)} produktow, "
            f"szac. koszt ${est_total:.2f}, budzet ${budget:.2f}")
        urls = [current.get(o, {}).get("url") or f"https://allegro.pl/oferta/{o}" for o in rep_of]
        try:
            items, failed_urls = apify_scrape(urls, alerts, budget=max(budget, est_total) * 1.2)
            rows = len(items)
            # prog 3: produkt, ktorego opinie pochodza glownie z obcych kont -> blokada na przyszlosc
            per_q = {}
            for it in items:
                q = extract_offer_id(it)
                seller = str(it.get("sellerLogin") or "").lower()
                a = per_q.setdefault(q, [0, 0, it.get("productId")])
                a[0] += 1
                if seller and seller not in LOGIN_TO_SHOP:
                    a[1] += 1
            for q, (n, foreign_n, pid) in per_q.items():
                if q not in allow and n >= FOREIGN_MIN_ROWS and foreign_n / n > FOREIGN_SHARE:
                    if pid:
                        blocked_products[str(pid)] = {"since": iso(), "foreignShare": round(foreign_n / n, 2)}
                    for o in rep_of.get(q, [q]):
                        _block(o, f"{foreign_n}/{n} pobranych opinii pochodzi od obcych sprzedawcow")
                    log(f"PROG: produkt oferty {q} zablokowany — {foreign_n}/{n} opinii z obcych kont")
            for it in items:   # aktor podaje productId — uzupelniamy cache
                q, pid = extract_offer_id(it), it.get("productId")
                if q and pid:
                    for o in rep_of.get(q, [q]):
                        pcache.setdefault(o, str(pid))
            groups_by_offer = {rep: oids for rep, oids in rep_of.items()}
            stored, new_reviews, newly_negative, _ = merge_reviews(stored, items, current, groups_by_offer)
            failed_ids = {extract_offer_id({"url": u}) for u in failed_urls}
            done = [o for rep, oids in rep_of.items() if rep not in failed_ids for o in oids]
            if rows > 0:      # pusty wynik = podejrzenie awarii aktora -> kolejka zostaje
                for o in done:
                    pending.pop(o, None)
            if not forced:   # reczny FORCE nie blokuje wieczornego scrape'u kolejki
                meta["tier2Date"] = today_pl
            log(f"Tier 2: {rows} opinii pobranych, {len(new_reviews)} nowych, "
                f"{len(newly_negative)} spadlo do negatywnej"
                + (f"; {len(failed_ids)} produktow zostaje w kolejce (nieudane paczki)" if failed_ids else ""))
            empty_failure = check_empty_results(meta, len(rep_of) - len(failed_ids), rows) \
                if len(rep_of) > len(failed_ids) else False
        except ApifyCreditError as e:
            credit_out = True
            log(f"Tier 2 wstrzymany: {e}. Kolejka ({len(pending)} ofert) czeka — to nie awaria.")
            last_mail = meta.get("creditMailAt")
            if not last_mail or (now() - dt.datetime.fromisoformat(
                    last_mail.replace("Z", "+00:00"))).days >= 25:
                send_email(
                    "[INFO] Kredyt Apify wyczerpany — pobieranie opinii wstrzymane",
                    f"<p>Darmowy kredyt Apify na ten okres rozliczeniowy się skończył. "
                    f"Wykrywanie zmian ocen (Tier 1) i kokpit działają normalnie; treści nowych opinii "
                    f"({len(pending)} ofert w kolejce) zostaną pobrane automatycznie, gdy kredyt się odnowi "
                    f"lub gdy dodasz drugi token.</p><p>Ten mail przychodzi raz na okres rozliczeniowy.</p>",
                    todo=("Nic pilnego. Opcjonalnie: dodaj sekret <code>APIFY_TOKEN_2</code> "
                          "(token z drugiego konta Apify) — system przełączy się sam przy następnym przebiegu."))
                meta["creditMailAt"] = iso()
        except Exception as e:
            scrape_failed = True
            log(f"BŁĄD Tier 2: {e}")
            send_email(
                "[AWARIA] Scraping opinii (Apify) nie powiódł się",
                f"<p>W kolejce jest {len(rep_of)} produktów do pobrania opinii, ale scrape nie zadziałał:</p>"
                f"<pre>{e}</pre><p>Kolejka zostaje — następny przebieg spróbuje ponownie. "
                f"Nic nie przepada.</p>",
                todo=("Zwykle <b>nic nie trzeba robić</b> — następny przebieg spróbuje ponownie. "
                      "Jeśli błąd powtarza się przez kilka dni: sprawdź kredyt na apify.com "
                      "(Usage) oraz czy aktor <code>memo23/allegro-scraper</code> "
                      "nadal działa (Runs → ostatni run → Log)."))

    if newly_blocked:
        lis = "".join(
            f"<li><b>{blocked_offers[o].get('name') or o}</b> ({blocked_offers[o].get('shop')}, "
            f"oferta {o}, ocen: {blocked_offers[o].get('ratings')}) — {blocked_offers[o].get('reason')}</li>"
            for o in newly_blocked)
        send_email(
            f"[INFO] Pominięto pobieranie opinii dla {len(newly_blocked)} ofert (próg ostrożnościowy)",
            f"<p>Te oferty wyglądają na produkty ogólnodostępne (opinie wielu sprzedawców). "
            f"Pobieranie ich opinii kosztowałoby dużo i nie dotyczy naszych produktów, więc system "
            f"je pomija. Oceny (gwiazdki) nadal są śledzone w widoku Produkty.</p><ul>{lis}</ul>",
            todo=("Zwykle nic. Jeśli któraś oferta to jednak NASZ produkt i chcesz jej opinie: "
                  "dopisz jej numer do <code>data/config.json</code> → <code>alwaysScrapeOfferIds</code> "
                  "(albo napisz w wątku OPINIE dashboard)."))

    # --- zapis stanu: zawsze (zmiany czekaja w kolejce, wiec nic nie ginie)
    slim_state = {oid: {"avg": c.get("avg", 0), "total": c.get("total", 0),
                        "dist": c.get("dist", {}), "shop": c.get("shop", "")}
                  for oid, c in current.items()}
    save_json(DATA / "state.json", slim_state)
    save_json(DATA / "pending.json", pending)
    save_json(DATA / "products.json", pcache)
    # LN zostaje (niskoryzykowne); wzbogacamy istniejace opinie o LN z aktualnych ofert (za darmo)
    for rv in stored:
        info = current.get(rv.get("offerId"))
        if info and not rv.get("sku"):
            rv["sku"] = info.get("sku", "")
    save_json(PUB / "reviews.json", {"updated": iso(), "reviews": stored})

    # --- alerty
    alert_negative_reviews(new_reviews + newly_negative)
    alert_token_failures(alerts)
    check_rotation_age(meta)
    check_apify_credit(meta)

    # --- historia + digest
    neg_new = len([r for r in new_reviews
                   if r.get("rating") is not None and r["rating"] <= NEGATIVE_THRESHOLD])
    entry = {"date": now().strftime("%Y-%m-%d"), "offersChecked": len(current),
             "deltas": len(deltas), "newReviews": len(new_reviews), "negativeNew": neg_new,
             "scrapeFailed": scrape_failed or empty_failure,
             "products": len(rep_of), "rows": rows, "pending": len(pending),
             "skipped": len(skipped), "deferred": deferred, "creditOut": credit_out}
    history.append(entry)
    (DATA / "history.jsonl").parent.mkdir(parents=True, exist_ok=True)
    (DATA / "history.jsonl").write_text(
        "\n".join(json.dumps(h, ensure_ascii=False) for h in history[-400:]) + "\n",
        encoding="utf-8")
    monday_digest(meta, history)

    # --- meta dla dashboardu
    if not (scrape_failed or empty_failure):
        meta["lastSuccess"] = iso()
    meta["pendingOffers"] = len(pending)
    meta["offersChecked"] = len(current)
    meta["lastDeltas"] = len(deltas)
    meta["lastNewReviews"] = len(new_reviews)
    save_json(DATA / "meta.json", meta)

    # --- publiczna lista ofert (widok Produkty): ocena + liczba opinii + SKU/EAN per oferta
    offers_pub = []
    for oid, c in current.items():
        offers_pub.append({
            "offerId": oid, "name": c.get("name", ""), "shop": c.get("shop", ""),
            "url": c.get("url", ""), "sku": c.get("sku", ""),
            "avg": c.get("avg", 0), "reviews": c.get("total", 0), "dist": c.get("dist", {}),
            "salesBand": sales_band(c.get("sales")),
        })
    offers_pub.sort(key=lambda o: (o["reviews"], o["avg"]))  # najpierw braki opinii / niskie oceny
    save_json(PUB / "offers.json", {"updated": iso(), "offers": offers_pub})

    save_json(PUB / "meta.json", {
        "lastSuccess": meta.get("lastSuccess"), "lastRun": meta["lastRun"],
        "offersChecked": len(current), "lastDeltas": len(deltas),
        "lastNewReviews": len(new_reviews), "apifyUsage": meta.get("apifyUsage", []),
        "pendingOffers": len(pending), "lastTier2": meta.get("tier2Date"),
        "tier2Paused": credit_out, "blockedOffers": len(meta.get("blockedOffers", {})),
    })

    if scrape_failed or empty_failure:
        sys.exit(1)
    log("OK — przebieg zakończony")


if __name__ == "__main__":
    main()
