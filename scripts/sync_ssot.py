#!/usr/bin/env python3
"""
sync_ssot.py — Pipeline de synchronisation SSOT (Drive + Google Calendar -> JSON)
Projet : Box Pédagogique Tangible — STRATNUMP13 (École Polytechnique)
Auteur : Martial Zinsou

Sources de vérité uniques (SSOT) :
- Dossier Google Drive des comptes rendus (CR Markdown / Google Docs)
- Agenda Google du projet (événements, sprints, entretiens, jalons)
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from google.oauth2 import service_account
from googleapiclient.discovery import build

SCOPES = [
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/calendar.readonly",
]

DRIVE_FOLDER_ID = os.environ.get(
    "DRIVE_FOLDER_ID", "1wKU6qoJUuTvQfbd4YBwjr8Tg4z0ohOFp"
)
CALENDAR_ID = os.environ.get(
    "CALENDAR_ID",
    "a77bfef7078a2f0a6b1149fc672af1aa61537340ef93cfd972f715f68040f71e@group.calendar.google.com",
)
OUTPUT_DIR = Path(os.environ.get("OUTPUT_DIR", "docs/data"))

# Filtre officiel des événements Agenda (zéro omission silencieuse)
EVENT_FILTER_RE = re.compile(
    r"(\[Réunion\]|\[REUNION\]|\[Jalon\]|\[Terrain\]|\[Dev/Proto\]|\[Echeance\]"
    r"|Point hebdomadaire Équipe|debrief|Sprint|SPRINT"
    r"|Soutenances finales — STRATNUMP13|Remise du dossier final)",
    re.IGNORECASE,
)

# Regex pour parser une ligne de tableau Markdown à 8 colonnes
MD_ROW_RE = re.compile(r"^\s*\|(.+)\|\s*$")


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def clean_markdown_noise(text: str) -> str:
    """Nettoie les échappements Markdown bruts (\://, \\+, astérisques autour des dates)."""
    text = text.strip()
    text = text.replace(r"\://", "://").replace(r"\\+", "+").replace(r"\+", "+")
    text = text.replace(r"\_", "_")
    text = re.sub(r"^\*(.+)\*$", r"\1", text)
    return text.strip()


def normalize_date(raw: str) -> str:
    """Convertit JJ/MM/AAAA vers ISO AAAA-MM-JJ si possible."""
    cleaned = clean_markdown_noise(raw)
    m = re.match(r"^(\d{2})/(\d{2})/(\d{4})$", cleaned)
    if m:
        return f"{m.group(3)}-{m.group(2)}-{m.group(1)}"
    return cleaned


def load_credentials() -> service_account.Credentials:
    raw_json = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    if not raw_json:
        raise RuntimeError(
            "Variable d'environnement GOOGLE_SERVICE_ACCOUNT_JSON manquante."
        )
    info = json.loads(raw_json)
    return service_account.Credentials.from_service_account_info(info, scopes=SCOPES)


def list_drive_files(drive_service: Any, folder_id: str) -> list[dict[str, str]]:
    """Liste récursivement les fichiers Markdown et Google Docs dans le dossier SSOT."""
    files: list[dict[str, str]] = []
    stack = [folder_id]
    while stack:
        current = stack.pop()
        page_token = None
        while True:
            resp = (
                drive_service.files()
                .list(
                    q=f"'{current}' in parents and trashed = false",
                    fields="nextPageToken, files(id, name, mimeType)",
                    pageToken=page_token,
                )
                .execute()
            )
            for item in resp.get("files", []):
                mime = item.get("mimeType", "")
                if mime == "application/vnd.google-apps.folder":
                    stack.append(item["id"])
                elif mime in (
                    "text/markdown",
                    "text/plain",
                    "application/vnd.google-apps.document",
                ):
                    files.append(item)
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
    return files


def download_text(drive_service: Any, file_meta: dict[str, str]) -> str:
    """Télécharge le contenu texte d'un fichier Markdown/texte ou exporte un Google Doc."""
    file_id = file_meta["id"]
    mime = file_meta["mimeType"]
    if mime == "application/vnd.google-apps.document":
        data = (
            drive_service.files()
            .export(fileId=file_id, mimeType="text/plain")
            .execute()
        )
        return data.decode("utf-8", errors="replace")
    data = drive_service.files().get_media(fileId=file_id).execute()
    return data.decode("utf-8", errors="replace")


def parse_actions_from_markdown(text: str, source_name: str) -> tuple[list[dict[str, str]], list[str]]:
    """Extrait les actions depuis les tableaux Markdown à 8 colonnes."""
    actions: list[dict[str, str]] = []
    warnings: list[str] = []

    cr_match = re.search(r"CR\s*\d{1,2}", source_name, re.IGNORECASE)
    source_cr = cr_match.group(0).upper() if cr_match else source_name

    for line in text.splitlines():
        m = MD_ROW_RE.match(line)
        if not m:
            continue
        cells = [clean_markdown_noise(c) for c in m.group(1).split("|")]
        if len(cells) != 8:
            continue
        # Ignorer l'en-tête et le séparateur Markdown
        if cells[0].lower() in ("code", "id") or set(cells[0]) <= {"-", ":", " "}:
            continue
        code, cat, action, details, resp, due, status, prio = cells
        if not code:
            continue
        actions.append(
            {
                "code": code,
                "code_parent": code.split(".")[0] if "." in code else "",
                "categorie": cat,
                "source": source_cr,
                "action": action,
                "details": details,
                "responsable": resp,
                "echeance": normalize_date(due),
                "statut": status,
                "priorite": prio,
                "date_maj": now_iso(),
            }
        )
    return actions, warnings


def fetch_calendar_events(
    calendar_service: Any, calendar_id: str
) -> tuple[list[dict[str, str]], list[str]]:
    """Récupère les événements de l'agenda projet et journalise tout rejet hors filtre."""
    jalons: list[dict[str, str]] = []
    warn_details: list[str] = []

    events_result = (
        calendar_service.events()
        .list(
            calendarId=calendar_id,
            timeMin="2026-10-01T00:00:00Z",
            timeMax="2027-06-30T23:59:59Z",
            singleEvents=True,
            orderBy="startTime",
        )
        .execute()
    )
    for ev in events_result.get("items", []):
        title = (ev.get("summary") or "").strip()
        start = ev.get("start", {}).get("dateTime") or ev.get("start", {}).get("date", "")
        date_iso = start[:10] if start else ""
        if EVENT_FILTER_RE.search(title):
            jalons.append(
                {
                    "intitule": title,
                    "date_cible": date_iso,
                    "description": (ev.get("description") or "").strip(),
                    "source": "Agenda Google",
                }
            )
        else:
            warn_details.append(
                f'Agenda ignoré (hors filtre): "{title}" ({date_iso})'
            )
    return jalons, warn_details


def main() -> None:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    sync_logs: list[dict[str, str]] = []

    creds = load_credentials()
    drive_service = build("drive", "v3", credentials=creds)
    calendar_service = build("calendar", "v3", credentials=creds)

    # 1. Lecture des CR Drive
    drive_files = list_drive_files(drive_service, DRIVE_FOLDER_ID)
    all_actions: list[dict[str, str]] = []
    for f in drive_files:
        content = download_text(drive_service, f)
        parsed, warns = parse_actions_from_markdown(content, f["name"])
        all_actions.extend(parsed)
        for w in warns:
            sync_logs.append({"timestamp": now_iso(), "statut": "WARN", "details": w})

    # 2. Lecture de l'agenda Google projet
    jalons, warn_details = fetch_calendar_events(calendar_service, CALENDAR_ID)
    for wd in warn_details:
        sync_logs.append({"timestamp": now_iso(), "statut": "WARN_DETAIL", "details": wd})

    # 3. Statut global de la synchronisation
    status = "WARN" if warn_details else "OK"
    sync_logs.append(
        {
            "timestamp": now_iso(),
            "statut": status,
            "details": f"Actions sync: {len(all_actions)} | Jalons agenda: {len(jalons)} | Rejets filtre: {len(warn_details)}",
        }
    )

    # 4. Export JSON normalisés (1 fichier = 1 schéma strict)
    (OUTPUT_DIR / "actions.json").write_text(
        json.dumps(all_actions, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (OUTPUT_DIR / "jalons.json").write_text(
        json.dumps(jalons, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (OUTPUT_DIR / "sync_log.json").write_text(
        json.dumps(sync_logs, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print(f"[{status}] Sync terminée : {len(all_actions)} actions, {len(jalons)} jalons.")


if __name__ == "__main__":
    main()
