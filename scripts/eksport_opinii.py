#!/usr/bin/env python3
"""
Cykliczny eksport NOWYCH opinii Allegro do Excela + wysylka mailem (co 2 tygodnie).

Co robi:
  1. Sprawdza, czy od ostatniej wysylki minelo ~14 dni (data/export_state.json).
     Workflow odpala skrypt codziennie rano; wysylka idzie w poniedzialek po 14 dniach,
     a gdyby GitHub pominal poniedzialkowy przebieg - w pierwszy kolejny dzien (nadrabianie).
  2. Bierze z docs/data/reviews.json opinie, ktore pojawily sie w systemie (firstSeen)
     po ostatniej wysylce, i buduje Excela: arkusze "Podsumowanie" i "Opinie".
  3. Wysyla maila z zalacznikiem: DO = sekret EXPORT_TO, DW = sekret EXPORT_CC
     (adresy sa w sekretach, bo repo jest publiczne). Brak nowych opinii = krotki mail
     bez zalacznika (cisza nie moze oznaczac awarii).
  4. Dopiero po udanej wysylce zapisuje nowa date w data/export_state.json.
     Nieudana wysylka = stan bez zmian, przebieg czerwony, ponowienie nastepnego dnia.

Reczne uruchomienie: Actions -> "Eksport opinii (co 2 tygodnie)" -> Run workflow
  - wymus = wyslij teraz, niezaleznie od kalendarza
  - tylko_dw = wyslij tylko na adres DW (test), bez zmiany daty ostatniej wysylki

Lokalny test bez wysylki:  EXPORT_DRY=1 python scripts/eksport_opinii.py
"""
import datetime as dt
import io
import json
import os
import smtplib
import sys
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

ROOT = Path(__file__).resolve().parent.parent
REVIEWS = ROOT / "docs" / "data" / "reviews.json"
STATE = ROOT / "data" / "export_state.json"
ENV = os.environ.get

PROJEKT = "OPINIE dashboard (Claude)"
OKRES_DNI = 14
PROG_PONIEDZIALEK = 13.5   # w poniedzialek wystarczy 13,5 doby (przebieg bywa o innej godzinie)
PROG_NADRABIANIE = 14.5    # w inny dzien: tylko gdy poniedzialkowy przebieg nie doszedl do skutku
NEGATYWNA = 3
SHOPS = ["toratex_pl", "tora_official", "TORATEX"]


def now():
    return dt.datetime.now(dt.timezone.utc)


def iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse(s):
    return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))


def flaga(nazwa):
    return str(ENV(nazwa) or "").strip().lower() in ("1", "true", "tak", "yes")


def log(msg):
    print(f"[{iso(now())}] {msg}", flush=True)


def czysc(s):
    """Usuwa znaki sterujace, ktorych Excel nie przyjmuje."""
    return "".join(c for c in (s or "") if c in "\n\t" or ord(c) >= 32)


def dzien(s):
    try:
        return dt.datetime.strptime(str(s)[:10], "%Y-%m-%d")
    except Exception:
        return None


def statystyki(opinie):
    """Liczby per sklep - te same trafiaja do arkusza Podsumowanie i do tresci maila."""
    out = []
    sklepy = SHOPS + sorted({r.get("shop") or "" for r in opinie} - set(SHOPS) - {""})
    for sh in sklepy + ["RAZEM"]:
        rs = [r for r in opinie if sh == "RAZEM" or r.get("shop") == sh]
        oc = [r["rating"] for r in rs if isinstance(r.get("rating"), (int, float))]
        gw = {g: sum(1 for x in oc if round(x) == g) for g in (5, 4, 3, 2, 1)}
        out.append({"sklep": sh, "n": len(rs), **{f"g{g}": gw[g] for g in gw},
                    "srednia": round(sum(oc) / len(oc), 2) if oc else None,
                    "neg": sum(1 for x in oc if x <= NEGATYWNA)})
    return out


def buduj_xlsx(opinie, od, do, stan_danych):
    opinie = sorted(opinie, key=lambda r: r.get("date") or "", reverse=True)
    F = Font(name="Arial", size=10)
    B = Font(name="Arial", size=10, bold=True)
    HB = Font(name="Arial", size=10, bold=True, color="FFFFFF")
    fill = PatternFill("solid", start_color="1F4E78")
    red = PatternFill("solid", start_color="F8CBAD")

    wb = Workbook()
    s = wb.active
    s.title = "Podsumowanie"
    s["A1"] = "OPINIE dashboard — NOWE opinie produktowe Allegro"
    s["A1"].font = Font(name="Arial", size=13, bold=True)
    s["A2"] = (f"Opinie, które pojawiły się w systemie od {od:%d.%m.%Y %H:%M} do {do:%d.%m.%Y %H:%M} UTC · "
               f"stan danych: {stan_danych} · źródło: kokpit opinii (repo toratex-opinie)")
    s["A2"].font = F
    hdr = ["Sklep", "Opinii", "5★", "4★", "3★", "2★", "1★", "Średnia", f"Negatywne (≤{NEGATYWNA}★)"]
    for i, h in enumerate(hdr, 1):
        c = s.cell(4, i, h)
        c.font = HB
        c.fill = fill
    # Wartosci policzone w skrypcie (nie formuly): plik otwierany jest tez w podgladzie
    # poczty i na telefonie, gdzie formuly bez przeliczenia pokazalyby puste komorki.
    for k, st in enumerate(statystyki(opinie), 5):
        wiersz = [st["sklep"], st["n"], st["g5"], st["g4"], st["g3"], st["g2"], st["g1"], st["srednia"], st["neg"]]
        for j, v in enumerate(wiersz, 1):
            c = s.cell(k, j, v)
            c.font = B if st["sklep"] == "RAZEM" else F
            if j == 8:
                c.number_format = "0.00"
    ost = 5 + len(statystyki(opinie))
    s.cell(ost + 1, 1, (f"Wiersze z oceną ≤{NEGATYWNA}★ są podświetlone na czerwono w arkuszu „Opinie”. "
                        "Autor = zanonimizowany login Allegro. LN = sygnatura produktu. "
                        "Liczby w tabeli policzone przy generowaniu pliku.")).font = F
    s.column_dimensions["A"].width = 18
    for j in range(2, 10):
        s.column_dimensions[get_column_letter(j)].width = 14 if j < 9 else 18

    ws = wb.create_sheet("Opinie")
    cols = [("Data opinii", 12), ("Sklep", 14), ("LN", 11), ("Produkt", 55), ("Ocena", 7), ("Autor", 9),
            ("Treść", 70), ("Zalety", 30), ("Wady", 30), ("Link do oferty", 36), ("ID oferty", 13),
            ("Pierwszy raz w systemie", 14), ("Edytowana", 12)]
    for i, (h, w) in enumerate(cols, 1):
        c = ws.cell(1, i, h)
        c.font = HB
        c.fill = fill
        c.alignment = Alignment(vertical="center", wrap_text=True)
        ws.column_dimensions[get_column_letter(i)].width = w
    for n, x in enumerate(opinie, 2):
        row = [dzien(x.get("date")), x.get("shop"), x.get("sku") or "", czysc(x.get("offerName")),
               x.get("rating"), x.get("author"), czysc(x.get("content")), czysc(x.get("pros")),
               czysc(x.get("cons")), x.get("url"), x.get("offerId"), dzien(x.get("firstSeen")),
               dzien(x.get("updatedAt")) if x.get("updatedAt") else None]
        for i, v in enumerate(row, 1):
            c = ws.cell(n, i, v)
            c.font = F
            c.alignment = Alignment(vertical="top", wrap_text=i in (4, 7, 8, 9))
            if i in (1, 12, 13):
                c.number_format = "yyyy-mm-dd"
        if x.get("url"):
            ws.cell(n, 10).hyperlink = x["url"]
            ws.cell(n, 10).font = Font(name="Arial", size=10, color="0563C1", underline="single")
        if isinstance(x.get("rating"), (int, float)) and x["rating"] <= NEGATYWNA:
            for i in range(1, len(cols) + 1):
                ws.cell(n, i).fill = red
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(cols))}{max(len(opinie) + 1, 2)}"
    ws.row_dimensions[1].height = 30

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def esc(s):
    return str(s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def tresc_maila(opinie, od, do, stan_danych, plik):
    okres = f"{od:%d.%m.%Y} – {do:%d.%m.%Y}"
    if not opinie:
        return (f"<p>W okresie <b>{okres}</b> w kokpicie opinii nie pojawiła się żadna nowa opinia "
                f"z treścią.</p><p>To automatyczna wiadomość wysyłana co {OKRES_DNI} dni — brak załącznika "
                f"oznacza brak nowych opinii, nie awarię. Stan danych: {stan_danych}.</p>")
    st = statystyki(opinie)
    wiersze = "".join(
        f"<tr><td>{'<b>' if x['sklep'] == 'RAZEM' else ''}{esc(x['sklep'])}{'</b>' if x['sklep'] == 'RAZEM' else ''}</td>"
        f"<td align='right'>{x['n']}</td>"
        f"<td align='right'>{('%.2f' % x['srednia']).replace('.', ',') if x['srednia'] is not None else '—'}</td>"
        f"<td align='right'>{x['neg']}</td></tr>" for x in st if x["n"] or x["sklep"] == "RAZEM")
    neg = [r for r in opinie if isinstance(r.get("rating"), (int, float)) and r["rating"] <= NEGATYWNA]
    neg_html = ""
    if neg:
        neg_html = (f"<p><b>Opinie z oceną ≤{NEGATYWNA}★ ({len(neg)}):</b></p><ul>" + "".join(
            f"<li>{esc(r.get('sku') or '')} · {esc(r.get('offerName'))} ({esc(r.get('shop'))}) — "
            f"<b>{r['rating']:.0f}★</b>, {esc(str(r.get('date'))[:10])}<br>„{esc((r.get('content') or '(bez treści)')[:400])}”</li>"
            for r in sorted(neg, key=lambda r: r.get("date") or "", reverse=True)) + "</ul>")
    dash = ENV("DASHBOARD_URL")
    return (f"<p>W załączniku nowe opinie produktowe z Allegro za okres <b>{okres}</b> "
            f"(<b>{len(opinie)}</b> szt.) — plik <code>{esc(plik)}</code>.</p>"
            f"<table border='1' cellpadding='5' cellspacing='0' style='border-collapse:collapse'>"
            f"<tr><th>Sklep</th><th>Nowych opinii</th><th>Średnia</th><th>Negatywne (≤{NEGATYWNA}★)</th></tr>"
            f"{wiersze}</table>{neg_html}"
            f"<p style='color:#64748b;font-size:12px'>Plik zawiera opinie, które pojawiły się w systemie "
            f"w tym okresie — także starsze, jeśli system pobrał je dopiero teraz (kolumna „Data opinii”). "
            f"Stan danych: {stan_danych}. Wiadomość automatyczna, wysyłana co {OKRES_DNI} dni."
            + (f" <a href='{dash}'>Kokpit opinii</a>." if dash else "") + "</p>")


def wyslij(temat, html, zalacznik, nazwa_pliku, do, dw):
    user, pwd = ENV("SMTP_USER"), ENV("SMTP_PASS")
    if not (user and pwd):
        raise RuntimeError("Brak SMTP_USER / SMTP_PASS w sekretach")
    msg = MIMEMultipart()
    msg["Subject"] = temat
    msg["From"] = user
    msg["To"] = ", ".join(do)
    if dw:
        msg["Cc"] = ", ".join(dw)
    msg.attach(MIMEText(html, "html", "utf-8"))
    if zalacznik:
        part = MIMEApplication(zalacznik, _subtype="vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        part.add_header("Content-Disposition", "attachment", filename=nazwa_pliku)
        msg.attach(part)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=60) as s:
        s.login(user, pwd)
        s.sendmail(user, do + dw, msg.as_string())


def adresy(nazwa):
    return [a.strip() for a in str(ENV(nazwa) or "").replace(";", ",").split(",") if a.strip()]


def main():
    wymus, tylko_dw, sucho = flaga("EXPORT_FORCE"), flaga("EXPORT_ONLY_CC"), flaga("EXPORT_DRY")
    stan = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {}
    teraz = now()
    ostatni = parse(stan["lastExportAt"]) if stan.get("lastExportAt") else None

    if ostatni and not (wymus or tylko_dw or sucho):
        dni = (teraz - ostatni).total_seconds() / 86400
        prog = PROG_PONIEDZIALEK if teraz.weekday() == 0 else PROG_NADRABIANIE
        if dni < prog:
            log(f"Od ostatniego eksportu ({stan['lastExportAt']}) minęło {dni:.1f} dnia — "
                f"próg na dziś: {prog}. Nic nie wysyłam.")
            return 0

    dane = json.loads(REVIEWS.read_text(encoding="utf-8"))
    wszystkie = dane.get("reviews", [])
    stan_danych = str(dane.get("updated") or "?").replace("T", " ").replace("Z", " UTC")
    if not wszystkie:
        raise RuntimeError("reviews.json jest pusty — nie wysyłam eksportu z pustej bazy")
    od = ostatni or (teraz - dt.timedelta(days=OKRES_DNI))
    nowe = [r for r in wszystkie if r.get("firstSeen") and parse(r["firstSeen"]) > od]
    log(f"Okres {iso(od)} → {iso(teraz)}: {len(nowe)} nowych opinii (baza: {len(wszystkie)})")

    plik = f"Opinie_Allegro_NOWE_od_{od:%Y-%m-%d}_do_{teraz:%Y-%m-%d}.xlsx"
    xlsx = buduj_xlsx(nowe, od, teraz, stan_danych) if nowe else None
    html = tresc_maila(nowe, od, teraz, stan_danych, plik)
    temat = (f"{PROJEKT} — nowe opinie Allegro {od:%d.%m}–{teraz:%d.%m.%Y}: {len(nowe)} szt."
             if nowe else f"{PROJEKT} — brak nowych opinii Allegro {od:%d.%m}–{teraz:%d.%m.%Y}")
    if tylko_dw:
        temat = "[TEST] " + temat

    if sucho:
        out = ROOT / "eksport_test"
        out.mkdir(exist_ok=True)
        if xlsx:
            (out / plik).write_bytes(xlsx)
        (out / "mail.html").write_text(f"<h3>{esc(temat)}</h3>{html}", encoding="utf-8")
        log(f"PRÓBA NA SUCHO: nic nie wysłano, stan bez zmian. Podgląd w {out}")
        return 0

    do, dw = adresy("EXPORT_TO"), adresy("EXPORT_CC")
    if tylko_dw:
        if not dw:
            raise RuntimeError("Tryb testowy wymaga sekretu EXPORT_CC")
        do, dw = dw, []
    if not do:
        raise RuntimeError("Brak sekretu EXPORT_TO (adres odbiorcy eksportu)")
    wyslij(temat, html, xlsx, plik, do, dw)
    log(f"MAIL WYSŁANY: {temat} (odbiorców: {len(do) + len(dw)}, załącznik: {'tak' if xlsx else 'nie'})")

    if tylko_dw:
        log("Tryb testowy: data ostatniego eksportu bez zmian.")
        return 0
    hist = (stan.get("history") or [])[-25:]
    hist.append({"at": iso(teraz), "from": iso(od), "reviews": len(nowe)})
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps({"lastExportAt": iso(teraz), "history": hist}, ensure_ascii=False, indent=1),
                     encoding="utf-8")
    log(f"Zapisano stan: lastExportAt = {iso(teraz)}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        log(f"BŁĄD eksportu: {e}")
        sys.exit(1)
