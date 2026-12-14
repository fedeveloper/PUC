#!/usr/bin/env python3
"""Avvisa su Telegram dei nuovi tornei FITP e TPRA con iscrizioni aperte.

Interroga le stesse API usate da https://www.fitp.it/Tornei/Ricerca-tornei
e da https://tpra.fitp.it, filtra i tornei che corrispondono alla
configurazione (provincia, sesso, singolare/doppio, livello TPRA) con
scadenza iscrizioni futura, e invia un messaggio Telegram per ogni torneo
mai segnalato prima. Solo libreria standard.

Con --summary invia invece il riepilogo di tutti i tornei con iscrizioni
aperte, già segnalati o no, senza leggere né modificare lo stato.
"""

import argparse
import datetime as dt
import json
import os
import sys
import time
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

API_BASE = "https://dp-myfit-test-function-v2.azurewebsites.net"  # quello usato dal sito
LIST_URL = API_BASE + "/api/v3/tornei/puc/list"
DETAIL_URL = API_BASE + "/api/v3/puc/competizione/dettaglio"
PAGE_URL = "https://www.fitp.it/Tornei/Dettaglio-Competizione?competitionId="
TENNIS = 4332
PAGE_SIZE = 25
ROME_TZ = ZoneInfo("Europe/Rome")
USER_AGENT = "fitp-alert/1.0 (avvisi personali tornei)"

TPRA_API = "https://tpra-prod-frontend-function.azurewebsites.net/api"
TPRA_LIST_URL = TPRA_API + "/v1/tornei/tornei/list"
TPRA_DETAIL_URL = TPRA_API + "/v1/tornei/dettaglio/view"
TPRA_PAGE_URL = "https://tpra.fitp.it/tornei/dettaglio-torneo/"
TPRA_TENNIS = 1  # id_settore
# id_tipologia TPRA per (sesso, doppio)
TPRA_TIPOLOGIE = {("M", False): 1, ("F", False): 2, ("M", True): 3, ("F", True): 4}
TPRA_PAGE_SIZE = 50


def post_json(url, payload, retries=3):
    data = json.dumps(payload).encode()
    headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, data, headers)
            with urllib.request.urlopen(req, timeout=60) as resp:
                body = resp.read()
            # L'API risponde 200 con corpo vuoto quando non ci sono risultati.
            return json.loads(body) if body.strip() else None
        except (urllib.error.URLError, TimeoutError) as exc:
            if attempt == retries - 1:
                raise
            print(f"Errore su {url} ({exc}), riprovo...", file=sys.stderr)
            time.sleep(5 * (attempt + 1))


def list_competitions(cfg, today):
    """Tutte le competizioni FITP della zona che iniziano da oggi in poi."""
    competitions, skip = [], 0
    while True:
        payload = {
            "guid": "", "profilazione": "", "freetext": None,
            "id_regione": cfg["id_regione"], "id_provincia": cfg["id_provincia"],
            "id_stato": None, "id_disciplina": TENNIS, "sesso": None,
            "data_inizio": today.strftime("%d/%m/%Y"), "data_fine": None,
            "tipo_competizione": None, "categoria_eta": None,
            "id_classifica": None, "classifica": None,
            "massimale_montepremi": None,
            "iscrizioneStranieriNonTesseratiFitAbilitata": None,
            "id_area_regionale": None, "ambito": None,
            "rowstoskip": skip, "fetchrows": PAGE_SIZE,
            "sortcolumn": "data_inizio", "sortorder": "asc",
        }
        data = post_json(LIST_URL, payload)
        if not data or not data.get("competizioni"):
            break
        competitions += data["competizioni"]
        skip += PAGE_SIZE
        if skip >= data.get("record", 0):
            break
    # I tornei TPRA hanno un guid fittizio e nessun dettaglio consultabile.
    return [c for c in competitions if c.get("id_fonte") == "TORNEI FITP"]


def parse_utc(value):
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


def matching_tournaments(detail, cfg, now):
    """Tabelloni del dettaglio che corrispondono ai filtri e sono ancora aperti."""
    for t in detail.get("Tournaments") or []:
        if t.get("Gender") != cfg["gender"]:
            continue
        if bool(t.get("IsDoubleTournament")) != cfg["doubles"]:
            continue
        age = cfg.get("age_category")
        if age and age not in (t.get("CategoryAge") or "").split(","):
            continue
        end = t.get("DateEndSubscription")
        if not end or parse_utc(end) <= now:
            continue
        yield t


def list_tpra(cfg, today):
    """Tornei TPRA della zona che iniziano da oggi in poi."""
    tpra = cfg.get("tpra") or {}
    tornei, skip = [], 0
    while True:
        payload = {
            "id_settore": TPRA_TENNIS,
            "data_inizio": today.isoformat() + "T00:00:00.000Z", "data_fine": "",
            "id_regione": cfg["id_regione"], "id_provincia": cfg["id_provincia"],
            "id_societa": None,
            "id_tipologia": TPRA_TIPOLOGIE[(cfg["gender"], cfg["doubles"])],
            "id_settore_gruppo": tpra.get("id_settore_gruppo"),
            "id_power_range": tpra.get("id_power_range"),
            "id_circuito": None,
            "rowstoskip": skip, "fetchrows": TPRA_PAGE_SIZE,
            "senza_assegnazione_punti": False,
        }
        data = post_json(TPRA_LIST_URL, payload)
        if not data or not data.get("results"):
            break
        tornei += data["results"]
        skip += TPRA_PAGE_SIZE
        if skip >= (data.get("record") or 0):
            break
    return tornei


def tpra_has_room(t):
    """Iscrizioni aperte secondo la lista e posti ancora liberi."""
    if not t.get("can_subscribe"):
        return False
    try:
        return int(t["nr_iscrizioni"]) < int(t["iscrizioni_massimale"])
    except (KeyError, TypeError, ValueError):
        return True  # massimale non indicato


def parse_tpra_date(value):
    """'30/10/26 18:00' (ora italiana) -> datetime UTC."""
    local = dt.datetime.strptime(value, "%d/%m/%y %H:%M").replace(tzinfo=ROME_TZ)
    return local.astimezone(dt.timezone.utc)


def format_tpra_message(t, detail, deadline):
    lines = [
        f"🎾 <b>TPRA – {esc(t['nome_torneo']).strip()}</b>",
        f"{esc(t.get('tipologia', ''))} · {esc(t.get('power_percentuale', ''))}"
        f" · {esc(t.get('nome_circuito', ''))}",
        f"📍 {esc(t.get('societa', ''))} – {esc(detail.get('comune_e_provincia', ''))}",
        f"📅 {esc(detail.get('data_torneo') or t['data_inizio'])}",
        f"⏰ Iscrizioni entro {deadline.astimezone(ROME_TZ):%d/%m/%Y %H:%M}",
        f"👥 Iscritti {t.get('nr_iscrizioni')}/{t.get('iscrizioni_massimale')}",
    ]
    if detail.get("superficie_primaria"):
        lines.append(f"🏟 {esc(detail['superficie_primaria'])}")
    if detail.get("quota_iscrizione_singolo"):
        lines.append(f"💶 {esc(detail['quota_iscrizione_singolo'])}")
    lines.append(f'<a href="{TPRA_PAGE_URL}{t["id_torneo"]}">Apri su tpra.fitp.it</a>')
    return "\n".join(lines)


def enabled(cfg, source):
    """Ricerca attiva salvo `"enabled": false` nella sezione della fonte."""
    return (cfg.get(source) or {}).get("enabled", True)


def new_fitp_blocks(cfg, today, now, seen, summary=False):
    """Coppie (scadenza UTC, testo) dei tabelloni FITP non ancora in `seen`."""
    competitions = list_competitions(cfg, today)
    print(f"Competizioni FITP in zona da {today:%d/%m/%Y}: {len(competitions)}")
    blocks = []
    for comp in competitions:
        detail = post_json(DETAIL_URL, {"competitionUid": comp["guid"]})
        time.sleep(0.5)  # gentile con il server
        if not detail:
            continue
        for t in matching_tournaments(detail, cfg, now):
            key = str(t.get("TournamentUid") or t.get("TournamentId"))
            if key in seen:
                continue
            fmt = format_summary_line if summary else format_message
            blocks.append((parse_utc(t["DateEndSubscription"]), fmt(comp, detail, t)))
            seen[key] = {"nome": t.get("TournamentDescription"),
                         "competizione": comp["guid"],
                         "scadenza": t["DateEndSubscription"]}
    return blocks


def new_tpra_blocks(cfg, today, now, seen, summary=False):
    """Coppie (scadenza UTC, testo) dei tornei TPRA non ancora in `seen`."""
    tornei = list_tpra(cfg, today)
    print(f"Tornei TPRA in zona da {today:%d/%m/%Y}: {len(tornei)}")
    blocks = []
    for t in tornei:
        key = f"tpra-{t['id_torneo']}"
        if key in seen or not tpra_has_room(t):
            continue
        data = post_json(TPRA_DETAIL_URL, {"id": t["id_torneo"]})
        time.sleep(0.5)
        detail = ((data or {}).get("results") or [None])[0]
        if not detail or not detail.get("data_termine_iscrizioni"):
            continue
        deadline = parse_tpra_date(detail["data_termine_iscrizioni"])
        if deadline <= now:
            continue
        fmt = format_tpra_summary_line if summary else format_tpra_message
        blocks.append((deadline, fmt(t, detail, deadline)))
        seen[key] = {"nome": t["nome_torneo"].strip(), "competizione": "TPRA",
                     "scadenza": deadline.strftime("%Y-%m-%dT%H:%M:%SZ")}
    return blocks


def format_message(comp, detail, t):
    deadline = parse_utc(t["DateEndSubscription"]).astimezone(ROME_TZ)
    lines = [
        f"🎾 <b>{esc(detail.get('Description') or comp['nome_torneo']).strip()}</b>",
        f"{esc(t.get('TournamentDescription', ''))}",
        f"📍 {esc(detail.get('TennisClub', ''))} – {esc(detail.get('Municipality') or comp.get('citta', ''))}",
        f"📅 {comp['data_inizio']} → {comp['data_fine']}",
        f"⏰ Iscrizioni entro {deadline:%d/%m/%Y %H:%M}",
    ]
    if t.get("AvailableRankings"):
        lines.append(f"🏅 Classifiche: {esc(t['AvailableRankings'])}")
    if t.get("TennisCourtType"):
        lines.append(f"🏟 {esc(t['TennisCourtType'])}")
    if not detail.get("OnLineSubscriptions"):
        lines.append("⚠️ Iscrizione online non consentita")
    lines.append(f'<a href="{PAGE_URL}{comp["guid"]}">Apri su fitp.it</a>')
    return "\n".join(lines)


def format_summary_line(comp, detail, t):
    """Voce compatta di un tabellone FITP per il riepilogo."""
    deadline = parse_utc(t["DateEndSubscription"]).astimezone(ROME_TZ)
    name = esc(detail.get("Description") or comp["nome_torneo"]).strip()
    city = esc(detail.get("Municipality") or comp.get("citta", ""))
    return "\n".join([
        f"🎾 <b>{name}</b> – {esc(t.get('TournamentDescription', ''))}",
        f"📍 {esc(detail.get('TennisClub', ''))} – {city}",
        f"📅 {comp['data_inizio']} → {comp['data_fine']}",
        f"⏰ Iscrizioni entro {deadline:%d/%m/%Y %H:%M}"
        f' · <a href="{PAGE_URL}{comp["guid"]}">fitp.it</a>',
    ])


def format_tpra_summary_line(t, detail, deadline):
    """Voce compatta di un torneo TPRA per il riepilogo."""
    return "\n".join([
        f"🎾 <b>TPRA – {esc(t['nome_torneo']).strip()}</b>"
        f" – {esc(t.get('power_percentuale', ''))}",
        f"📍 {esc(t.get('societa', ''))} – {esc(detail.get('comune_e_provincia', ''))}",
        f"📅 {esc(detail.get('data_torneo') or t['data_inizio'])}",
        f"⏰ Iscrizioni entro {deadline.astimezone(ROME_TZ):%d/%m/%Y %H:%M}"
        f" · 👥 {t.get('nr_iscrizioni')}/{t.get('iscrizioni_massimale')}"
        f' · <a href="{TPRA_PAGE_URL}{t["id_torneo"]}">tpra.fitp.it</a>',
    ])


def esc(text):
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def send_telegram(text):
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    chat_id = os.environ["TELEGRAM_CHAT_ID"]
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
               "disable_web_page_preview": True}
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json.dumps(payload).encode(), {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp.read()
    except urllib.error.HTTPError as exc:
        # Non stampare l'URL: contiene il token.
        raise RuntimeError(f"Telegram ha risposto {exc.code}: {exc.read()[:200]!r}") from None


def send_digest(blocks, dry_run, header=None):
    """Invia i tornei raggruppati, restando sotto il limite di 4096 caratteri."""
    if header is None:
        header = f"Nuovi tornei con iscrizioni aperte: {len(blocks)}"
    messages, current = [], header
    for block in blocks:
        if len(current) + len(block) + 2 > 4000:
            messages.append(current)
            current = block
        else:
            current += "\n\n" + block
    messages.append(current)
    for text in messages:
        if dry_run:
            print("=" * 40 + "\n" + text)
        else:
            send_telegram(text)
            time.sleep(1)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="config.json")
    parser.add_argument("--state", default="state.json")
    parser.add_argument("--dry-run", action="store_true",
                        help="stampa i messaggi invece di inviarli e non salva lo stato")
    parser.add_argument("--summary", action="store_true",
                        help="invia il riepilogo di tutti i tornei aperti; non usa lo stato")
    args = parser.parse_args()

    with open(args.config) as f:
        cfg = json.load(f)
    if args.summary:
        run_summary(cfg, args.dry_run)
        return
    try:
        with open(args.state) as f:
            state = json.load(f)
    except FileNotFoundError:
        state = {"seen": {}}
    seen = state["seen"]

    now = dt.datetime.now(dt.timezone.utc)
    today = now.astimezone(ROME_TZ).date()
    if not (enabled(cfg, "fitp") or enabled(cfg, "tpra")):
        print("Ricerche FITP e TPRA entrambe disattivate in config.json: nulla da fare.")
    items = []
    if enabled(cfg, "fitp"):
        items += new_fitp_blocks(cfg, today, now, seen)
    if enabled(cfg, "tpra"):
        items += new_tpra_blocks(cfg, today, now, seen)
    blocks = [text for _, text in items]

    # Dimentica i tornei la cui scadenza è passata da più di 60 giorni.
    cutoff = now - dt.timedelta(days=60)
    state["seen"] = {k: v for k, v in seen.items() if parse_utc(v["scadenza"]) > cutoff}
    if blocks:
        send_digest(blocks, args.dry_run)
    print(f"Nuovi tornei segnalati: {len(blocks)}")
    if not args.dry_run:
        with open(args.state, "w") as f:
            json.dump(state, f, ensure_ascii=False, indent=1, sort_keys=True)
            f.write("\n")


def run_summary(cfg, dry_run):
    """Riepilogo di tutti i tornei con iscrizioni aperte, ordinati per scadenza.

    Usa gli stessi filtri degli avvisi ma un elenco `seen` vuoto: include
    anche i tornei già segnalati e non tocca state.json.
    """
    if not enabled(cfg, "riepilogo"):
        print("Riepilogo disattivato in config.json (riepilogo.enabled = false).")
        return
    now = dt.datetime.now(dt.timezone.utc)
    today = now.astimezone(ROME_TZ).date()
    items = []
    if enabled(cfg, "fitp"):
        items += new_fitp_blocks(cfg, today, now, {}, summary=True)
    if enabled(cfg, "tpra"):
        items += new_tpra_blocks(cfg, today, now, {}, summary=True)
    items.sort(key=lambda item: item[0])
    blocks = [text for _, text in items]
    if blocks:
        header = (f"📋 <b>Riepilogo del {today:%d/%m/%Y}</b>\n"
                  f"Tornei con iscrizioni aperte: {len(blocks)}")
    else:
        header = (f"📋 <b>Riepilogo del {today:%d/%m/%Y}</b>\n"
                  "Nessun torneo con iscrizioni aperte.")
    send_digest(blocks, dry_run, header=header)
    print(f"Tornei nel riepilogo: {len(blocks)}")


if __name__ == "__main__":
    main()
