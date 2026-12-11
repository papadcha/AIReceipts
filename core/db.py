# -*- coding: utf-8 -*-
"""Τοπικό SQLite persistence (Φάση 2) -- βλ. DESKTOP_APP_PLAN.md §3.
Θυμάται εταιρείες-εκδότες, επαφές (ΑΦΜ -> επάγγελμα/διεύθυνση) και ιστορικό
εκδόσεων αποδείξεων ανά εταιρεία/σειρά, ώστε να προτείνεται ο επόμενος
αριθμός αντί να ζητείται κάθε φορά. Καμία σύνδεση με server/cloud -- ένα
αρχείο `app_data.db` δίπλα στο project."""
from __future__ import annotations

import os
import sys
import sqlite3
import uuid as _uuid
from datetime import datetime, timezone
from pathlib import Path


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

if getattr(sys, "frozen", False):
    # PyInstaller: __file__ θα έδειχνε στον προσωρινό φάκελο εξαγωγής
    # (onefile) που διαγράφεται μετά το κλείσιμο -- η βάση πρέπει να μένει
    # δίπλα στο πραγματικό .exe.
    _BASE_DIR = Path(sys.executable).resolve().parent
else:
    _BASE_DIR = Path(__file__).resolve().parent.parent
DB_PATH = _BASE_DIR / "app_data.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS companies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    subtitle TEXT,
    address_line TEXT,
    ids_line TEXT,
    email TEXT,
    receipt_prefix TEXT,
    receipt_padding INTEGER,
    default_cap REAL,
    default_round_step REAL,
    signature_path TEXT,
    output_dir TEXT,
    smtp_host TEXT,
    smtp_port INTEGER,
    smtp_email TEXT,
    smtp_password TEXT,
    updated_at TEXT,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS contacts (
    afm TEXT PRIMARY KEY,
    name TEXT,
    occupation TEXT,
    address TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS opening_breakdowns (
    contact_afm TEXT NOT NULL,
    seq INTEGER NOT NULL,
    code TEXT NOT NULL,
    date TEXT NOT NULL,
    amount REAL NOT NULL,
    updated_at TEXT,
    PRIMARY KEY (contact_afm, seq)
);

CREATE TABLE IF NOT EXISTS receipt_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    uuid TEXT UNIQUE,
    company_id INTEGER NOT NULL REFERENCES companies(id),
    contact_afm TEXT,
    seira TEXT NOT NULL DEFAULT '',
    receipt_prefix TEXT,
    receipt_padding INTEGER,
    direction TEXT NOT NULL,
    amount REAL NOT NULL,
    receipt_no_start INTEGER NOT NULL,
    receipt_no_end INTEGER NOT NULL,
    out_dir TEXT,
    created_at TEXT NOT NULL,
    source_machine TEXT,
    deleted_at TEXT
);
"""


def _migrate(conn: sqlite3.Connection) -> None:
    """Προσθέτει στήλες σε ήδη υπάρχον app_data.db από παλιότερη έκδοση του
    schema -- το CREATE TABLE IF NOT EXISTS παραπάνω δεν αγγίζει πίνακες που
    ήδη υπάρχουν."""
    companies_cols = {row["name"] for row in conn.execute("PRAGMA table_info(companies)")}
    if "signature_path" not in companies_cols:
        conn.execute("ALTER TABLE companies ADD COLUMN signature_path TEXT")
    if "output_dir" not in companies_cols:
        conn.execute("ALTER TABLE companies ADD COLUMN output_dir TEXT")
    if "updated_at" not in companies_cols:
        conn.execute("ALTER TABLE companies ADD COLUMN updated_at TEXT")
    if "smtp_host" not in companies_cols:
        conn.execute("ALTER TABLE companies ADD COLUMN smtp_host TEXT")
    if "smtp_port" not in companies_cols:
        conn.execute("ALTER TABLE companies ADD COLUMN smtp_port INTEGER")
    if "smtp_email" not in companies_cols:
        conn.execute("ALTER TABLE companies ADD COLUMN smtp_email TEXT")
    if "smtp_password" not in companies_cols:
        conn.execute("ALTER TABLE companies ADD COLUMN smtp_password TEXT")
    if "deleted_at" not in companies_cols:
        conn.execute("ALTER TABLE companies ADD COLUMN deleted_at TEXT")

    contacts_cols = {row["name"] for row in conn.execute("PRAGMA table_info(contacts)")}
    if "updated_at" not in contacts_cols:
        conn.execute("ALTER TABLE contacts ADD COLUMN updated_at TEXT")

    opening_cols = {row["name"] for row in conn.execute("PRAGMA table_info(opening_breakdowns)")}
    if "updated_at" not in opening_cols:
        conn.execute("ALTER TABLE opening_breakdowns ADD COLUMN updated_at TEXT")

    runs_cols = {row["name"] for row in conn.execute("PRAGMA table_info(receipt_runs)")}
    if "uuid" not in runs_cols:
        conn.execute("ALTER TABLE receipt_runs ADD COLUMN uuid TEXT")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS receipt_runs_uuid_idx "
            "ON receipt_runs(uuid) WHERE uuid IS NOT NULL"
        )
    if "source_machine" not in runs_cols:
        conn.execute("ALTER TABLE receipt_runs ADD COLUMN source_machine TEXT")
    if "deleted_at" not in runs_cols:
        conn.execute("ALTER TABLE receipt_runs ADD COLUMN deleted_at TEXT")
    conn.commit()


def get_connection(path: Path | str | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path or DB_PATH))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


def list_companies(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Μόνο ζωντανές εταιρείες (deleted_at IS NULL) -- για το dropdown του
    βήματος "Εταιρεία". Οι διαγραμμένες μένουν στη βάση (tombstone, βλ.
    delete_company) ώστε η διαγραφή να διαδίδεται σωστά μέσω sync αντί να
    ξαναεμφανίζεται σε κάθε φρέσκια/άλλη τοπική βάση."""
    return conn.execute(
        "SELECT * FROM companies WHERE deleted_at IS NULL ORDER BY name"
    ).fetchall()


def delete_company(conn: sqlite3.Connection, company_id: int) -> None:
    """Soft delete -- θέτει deleted_at (και updated_at, ίδιο ρολόι με το
    upsert) αντί να κάνει DELETE, ώστε core/sync.py::_merge_company να έχει
    ένα LWW-συγκρίσιμο tombstone να στείλει στα άλλα μηχανήματα. Ποτέ δεν
    πειράζει τα receipt_runs -- το ιστορικό εκδόσεων μένει."""
    now = _now()
    conn.execute(
        "UPDATE companies SET deleted_at=?, updated_at=? WHERE id=?",
        (now, now, company_id),
    )
    conn.commit()


def upsert_company(
    conn: sqlite3.Connection,
    *,
    company_id: int | None,
    name: str,
    subtitle: str,
    address_line: str,
    ids_line: str,
    email: str,
    receipt_prefix: str,
    receipt_padding: int,
    default_cap: float,
    default_round_step: float,
    signature_path: str | None = None,
    output_dir: str | None = None,
    smtp_host: str | None = None,
    smtp_port: int | None = None,
    smtp_email: str | None = None,
    smtp_password: str | None = None,
) -> int:
    """Insert ή update -- αν δοθεί company_id ενημερώνει εκείνη τη γραμμή,
    αλλιώς κάνει upsert στο μοναδικό name (νέα εταιρεία ή ίδιο όνομα με
    πριν). Τα smtp_* (όπως και signature_path/output_dir) είναι σκόπιμα
    τοπικά ανά σταθμό εργασίας -- core/sync.py::_merge_company δεν τα
    αγγίζει, και core/sync.py::export_manifest δεν τα συμπεριλαμβάνει καν
    στο ανεβασμένο manifest (κωδικός SMTP σε plaintext στο cloud θα ήταν
    πραγματικό ρίσκο)."""
    now = _now()
    if company_id is not None:
        conn.execute(
            """UPDATE companies SET name=?, subtitle=?, address_line=?, ids_line=?,
               email=?, receipt_prefix=?, receipt_padding=?, default_cap=?,
               default_round_step=?, signature_path=?, output_dir=?, smtp_host=?,
               smtp_port=?, smtp_email=?, smtp_password=?, updated_at=?, deleted_at=NULL
               WHERE id=?""",
            (name, subtitle, address_line, ids_line, email, receipt_prefix,
             receipt_padding, default_cap, default_round_step, signature_path,
             output_dir, smtp_host, smtp_port, smtp_email, smtp_password, now, company_id),
        )
        conn.commit()
        return company_id

    row = conn.execute(
        """INSERT INTO companies
               (name, subtitle, address_line, ids_line, email, receipt_prefix,
                receipt_padding, default_cap, default_round_step, signature_path,
                output_dir, smtp_host, smtp_port, smtp_email, smtp_password, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(name) DO UPDATE SET
               subtitle=excluded.subtitle, address_line=excluded.address_line,
               ids_line=excluded.ids_line, email=excluded.email,
               receipt_prefix=excluded.receipt_prefix,
               receipt_padding=excluded.receipt_padding,
               default_cap=excluded.default_cap,
               default_round_step=excluded.default_round_step,
               signature_path=excluded.signature_path,
               output_dir=excluded.output_dir,
               smtp_host=excluded.smtp_host, smtp_port=excluded.smtp_port,
               smtp_email=excluded.smtp_email, smtp_password=excluded.smtp_password,
               updated_at=excluded.updated_at, deleted_at=NULL
           RETURNING id""",
        (name, subtitle, address_line, ids_line, email, receipt_prefix,
         receipt_padding, default_cap, default_round_step, signature_path, output_dir,
         smtp_host, smtp_port, smtp_email, smtp_password, now),
    ).fetchone()
    conn.commit()
    return row["id"]


def get_contact(conn: sqlite3.Connection, afm: str) -> sqlite3.Row | None:
    if not afm:
        return None
    return conn.execute("SELECT * FROM contacts WHERE afm=?", (afm,)).fetchone()


def upsert_contact(conn: sqlite3.Connection, *, afm: str, name: str, occupation: str, address: str) -> None:
    if not afm or afm == "-":
        return
    conn.execute(
        """INSERT INTO contacts (afm, name, occupation, address, updated_at) VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(afm) DO UPDATE SET
               name=excluded.name, occupation=excluded.occupation, address=excluded.address,
               updated_at=excluded.updated_at""",
        (afm, name, occupation, address, _now()),
    )
    conn.commit()


def list_receipt_runs(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Ιστορικό εκδόσεων, πιο πρόσφατο πρώτα, με το όνομα εταιρείας/επαφής
    ήδη joined -- για την οθόνη Ιστορικού. Οι διαγραμμένες (deleted_at,
    βλ. delete_receipt_run) δεν εμφανίζονται -- μένουν σαν tombstone μόνο
    για να μη ξαναδιαβαστούν από άλλο μηχάνημα κατά το sync."""
    return conn.execute(
        """SELECT rr.*, c.name AS company_name, ct.name AS contact_name
           FROM receipt_runs rr
           JOIN companies c ON c.id = rr.company_id
           LEFT JOIN contacts ct ON ct.afm = rr.contact_afm
           WHERE rr.deleted_at IS NULL
           ORDER BY rr.id DESC"""
    ).fetchall()


def delete_receipt_run(conn: sqlite3.Connection, run_id: int) -> list[str]:
    """Soft delete -- ίδιο σχήμα με delete_company: tombstone αντί για
    DELETE, ώστε η διαγραφή να διαδοθεί σωστά μέσω sync (core/sync.py::
    _merge_receipt_run) αντί να ξαναδιαβαστεί το ίδιο uuid από άλλο
    μηχάνημα. Διαγράφει επίσης τα PDF αυτής της συγκεκριμένης εκτέλεσης
    από το out_dir (εντοπίζονται από τον 6ψήφιο αριθμό απόδειξης στο
    όνομα αρχείου -- βλ. gui/wizard.py::GeneratePage._generate) -- ΔΕΝ
    αγγίζει το summary.csv (θα μείνουν εκεί ξεπερασμένες γραμμές, μικρό
    κόστος έναντι του να ξαναγράφεται/παρσάρεται ένα CSV log αρχείο).
    Επιστρέφει τα paths των PDF που διαγράφηκαν."""
    row = conn.execute("SELECT * FROM receipt_runs WHERE id=?", (run_id,)).fetchone()
    if not row:
        return []
    deleted_paths = []
    out_dir = row["out_dir"]
    if out_dir and os.path.isdir(out_dir):
        for no in range(row["receipt_no_start"], row["receipt_no_end"] + 1):
            suffix = f"{str(no).zfill(6)}.pdf"
            for fname in os.listdir(out_dir):
                if fname.endswith(suffix):
                    path = os.path.join(out_dir, fname)
                    try:
                        os.remove(path)
                        deleted_paths.append(path)
                    except OSError:
                        pass
    conn.execute(
        "UPDATE receipt_runs SET deleted_at=? WHERE id=?", (_now(), run_id),
    )
    conn.commit()
    return deleted_paths


def get_opening_breakdown(conn: sqlite3.Connection, afm: str) -> list[sqlite3.Row]:
    if not afm:
        return []
    return conn.execute(
        "SELECT * FROM opening_breakdowns WHERE contact_afm=? ORDER BY seq", (afm,),
    ).fetchall()


def save_opening_breakdown(
    conn: sqlite3.Connection, *, afm: str, rows: list[tuple[str, str, float]],
) -> None:
    """Αντικαθιστά ολόκληρη την αποθηκευμένη ανάλυση αρχικού υπολοίπου του
    ΑΦΜ με τη νέα -- δεν καλείται όταν ο πίνακας στο GUI είναι κενός (βλ.
    AmountPage.validatePage), ώστε μια κενή σελίδα να μη σβήνει κατά λάθος
    προηγούμενη αποθηκευμένη ανάλυση."""
    if not afm or afm == "-":
        return
    now = _now()
    conn.execute("DELETE FROM opening_breakdowns WHERE contact_afm=?", (afm,))
    conn.executemany(
        """INSERT INTO opening_breakdowns (contact_afm, seq, code, date, amount, updated_at)
           VALUES (?, ?, ?, ?, ?, ?)""",
        [(afm, i, code, date, amount, now) for i, (code, date, amount) in enumerate(rows)],
    )
    conn.commit()


def suggest_next_receipt_no(
    conn: sqlite3.Connection, *, company_id: int | None, seira: str, receipt_prefix: str,
) -> int | None:
    """MAX(receipt_no_end), όχι "τελευταία γραμμή" -- μετά από merge
    (core/sync.py) οι γραμμές άλλων μηχανημάτων μπαίνουν με τοπικό id που
    δεν αντιστοιχεί σε χρονική σειρά, οπότε το ORDER BY id θα έδινε λάθος
    πρόταση. Αγνοεί διαγραμμένες (deleted_at, βλ. delete_receipt_run) --
    σκόπιμο, ώστε η διαγραφή μιας δοκιμαστικής/λανθασμένης εκτέλεσης να
    ελευθερώνει ξανά τους αριθμούς της. Αν διαγραφεί μια ΕΝΔΙΑΜΕΣΗ (όχι η
    πιο πρόσφατη) εκτέλεση, η πρόταση μπορεί να ξαναδώσει αριθμούς που
    ήδη χρησιμοποιεί μια μεταγενέστερη -- αποδεκτό εδώ αφού ο χρήστης
    κρατάει το πραγματικό φορολογικό ιστορικό στο λογιστικό πρόγραμμα,
    όχι εδώ."""
    if company_id is None:
        return None
    row = conn.execute(
        """SELECT MAX(receipt_no_end) AS max_no FROM receipt_runs
           WHERE company_id=? AND seira=? AND receipt_prefix=? AND deleted_at IS NULL""",
        (company_id, seira, receipt_prefix),
    ).fetchone()
    return (row["max_no"] + 1) if row and row["max_no"] is not None else None


def suggest_seira(
    conn: sqlite3.Connection, *, company_id: int | None, contact_afm: str,
) -> str:
    """Αριθμητική σειρά ανά πελάτη: αν ο ΑΦΜ έχει ήδη εκδόσεις για την
    εταιρεία, ξαναχρησιμοποιείται η σειρά του· αλλιώς παίρνει την επόμενη
    ελεύθερη (max αριθμητικής σειράς + 1, ξεκινώντας από 1). Βγαίνει από τα
    receipt_runs (όχι ξεχωριστός πίνακας), ώστε να συγχρονίζεται μαζί τους
    μεταξύ μηχανημάτων. Σειρές που δεν είναι αριθμός (παλιές εκδόσεις)
    αγνοούνται στον υπολογισμό του επόμενου."""
    if company_id is None:
        return "1"
    row = conn.execute(
        """SELECT seira FROM receipt_runs
           WHERE company_id=? AND contact_afm=? AND deleted_at IS NULL
                 AND TRIM(seira) GLOB '[0-9]*' AND TRIM(seira) NOT GLOB '*[^0-9]*'
           ORDER BY id DESC LIMIT 1""",
        (company_id, contact_afm),
    ).fetchone()
    if row:
        return row["seira"].strip()
    row = conn.execute(
        """SELECT MAX(CAST(TRIM(seira) AS INTEGER)) AS m FROM receipt_runs
           WHERE company_id=? AND deleted_at IS NULL
                 AND TRIM(seira) GLOB '[0-9]*' AND TRIM(seira) NOT GLOB '*[^0-9]*'""",
        (company_id,),
    ).fetchone()
    return str((row["m"] or 0) + 1)


def record_receipt_run(
    conn: sqlite3.Connection,
    *,
    company_id: int,
    contact_afm: str,
    seira: str,
    receipt_prefix: str,
    receipt_padding: int,
    direction: str,
    amount: float,
    receipt_no_start: int,
    receipt_no_end: int,
    out_dir: str,
    created_at: str,
    source_machine: str | None = None,
) -> None:
    conn.execute(
        """INSERT INTO receipt_runs
               (uuid, company_id, contact_afm, seira, receipt_prefix, receipt_padding,
                direction, amount, receipt_no_start, receipt_no_end, out_dir, created_at,
                source_machine)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (_uuid.uuid4().hex, company_id, contact_afm, seira, receipt_prefix, receipt_padding,
         direction, amount, receipt_no_start, receipt_no_end, out_dir, created_at,
         source_machine),
    )
    conn.commit()
