"""Modèle de données (SQLite via SQLModel)."""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime
from sqlmodel import Field, Session, SQLModel, create_engine, select

from .config import DB_PATH

STATUTS = [
    "Trouvée", "À valider", "En file", "Postulé", "Échec envoi", "Action requise",
    "Vu", "Entretien planifié", "Test", "Refusé", "Proposition", "Accepté",
    "Sans réponse", "Relancé", "Ignorée",
]


class Offer(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    source: str                       # france_travail, adzuna, ...
    source_id: str = Field(index=True)
    dedup_key: str = Field(index=True, unique=True)
    titre: str
    entreprise: str = ""
    lieu: str = ""
    departement: str = ""
    contrat: str = ""
    salaire: str = ""
    url: str = ""
    description: str = ""
    date_publication: Optional[datetime] = Field(default=None, sa_type=DateTime)
    teletravail: bool = False
    # Scoring
    score: Optional[int] = None
    niveau: str = ""                  # N1, N2, alternance, freelance
    justification: str = ""
    points_forts: str = ""
    red_flags: str = ""
    # Suivi
    statut: str = "Trouvée"
    canal: str = ""                   # e-mail, ATS, LinkedIn, Indeed...
    date_candidature: Optional[datetime] = Field(default=None, sa_type=DateTime)
    prochaine_action: str = ""
    notes: str = ""
    # Phase 2 : candidature
    contact_email: str = ""
    mode_candidature: str = ""        # email | site | francetravail
    url_candidature: str = ""
    email_objet: str = ""
    email_corps: str = ""
    lettre: str = ""
    lettre_courte: str = ""           # version ≤ 1 450 caractères pour les formulaires
    lettre_pdf: str = ""
    lettre_le: Optional[datetime] = Field(default=None, sa_type=DateTime)
    message_id: str = Field(default="", index=True)
    relance_le: Optional[datetime] = Field(default=None, sa_type=DateTime)
    historique: str = ""              # journal des échanges (texte)
    cree_le: datetime = Field(default_factory=datetime.now, sa_type=DateTime)
    maj_le: datetime = Field(default_factory=datetime.now, sa_type=DateTime)


class RunLog(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    debut: datetime = Field(default_factory=datetime.now, sa_type=DateTime)
    fin: Optional[datetime] = Field(default=None, sa_type=DateTime)
    trouvees: int = 0
    nouvelles: int = 0
    scorees: int = 0
    en_file: int = 0
    erreurs: str = ""


class MailLog(SQLModel, table=True):
    """Chaque e-mail envoyé (candidature ou relance) et chaque e-mail reçu traité."""
    id: Optional[int] = Field(default=None, primary_key=True)
    sens: str                          # envoye | recu
    type: str = ""                     # candidature | relance | test | reponse
    offer_id: Optional[int] = Field(default=None, index=True)
    message_id: str = Field(default="", index=True)
    destinataire: str = ""
    expediteur: str = ""
    objet: str = ""
    categorie: str = ""
    resume: str = ""
    entretien_le: str = ""             # « JJ/MM/AAAA HH:MM » si un entretien est proposé
    lien: str = ""                     # lien visio ou adresse de l'entretien
    contact: str = ""                  # nom / rôle de la personne qui écrit
    action: str = ""                   # ce que le candidat doit faire
    date: datetime = Field(default_factory=datetime.now, sa_type=DateTime)


BACKUP_DIR = DB_PATH.parent / "sauvegardes"
RESTORE_PENDING = DB_PATH.parent / "restauration_en_attente.db"


def apply_pending_restore() -> bool:
    """Au démarrage, avant d'ouvrir la base : remplace la base par la sauvegarde choisie (l'actuelle est gardée)."""
    if not RESTORE_PENDING.exists():
        return False
    BACKUP_DIR.mkdir(exist_ok=True)
    if DB_PATH.exists():
        DB_PATH.replace(BACKUP_DIR / f"avant-restauration-{datetime.now():%Y%m%d-%H%M}.db")
    for ext in ("-wal", "-shm"):
        side = DB_PATH.with_name(DB_PATH.name + ext)
        if side.exists():
            try:
                side.unlink()
            except OSError:
                pass
    RESTORE_PENDING.replace(DB_PATH)
    return True


try:
    apply_pending_restore()
except Exception:
    pass
engine = create_engine(f"sqlite:///{DB_PATH}", connect_args={"check_same_thread": False, "timeout": 60})


from sqlalchemy import event as _event  # noqa: E402


@_event.listens_for(engine, "connect")
def _sqlite_pragmas(dbapi_conn, _rec):
    """Plusieurs tâches écrivent en même temps (collecte, envois, lecture des e-mails) : mode WAL + attente
    au lieu de l'erreur « database is locked »."""
    cur = dbapi_conn.cursor()
    try:
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA busy_timeout=60000")
        cur.execute("PRAGMA synchronous=NORMAL")
    finally:
        cur.close()


def init_db() -> None:
    SQLModel.metadata.create_all(engine)
    _migrate()
    _indexes()


def _indexes() -> None:
    """Index sur les colonnes filtrées en permanence (file d'envoi, candidatures, réponses)."""
    from sqlalchemy import text
    stmts = [
        "CREATE INDEX IF NOT EXISTS ix_offer_statut_mode ON offer (statut, mode_candidature)",
        "CREATE INDEX IF NOT EXISTS ix_offer_date_candidature ON offer (date_candidature)",
        "CREATE INDEX IF NOT EXISTS ix_offer_entreprise ON offer (entreprise)",
        "CREATE INDEX IF NOT EXISTS ix_offer_source ON offer (source, source_id)",
        "CREATE INDEX IF NOT EXISTS ix_offer_dedup ON offer (dedup_key)",
        "CREATE INDEX IF NOT EXISTS ix_maillog_sens_cat ON maillog (sens, categorie)",
        "CREATE INDEX IF NOT EXISTS ix_maillog_sens_date ON maillog (sens, type, date)",
    ]
    try:
        with engine.begin() as c:
            for st in stmts:
                c.execute(text(st))
    except Exception:
        pass


def backup_now(keep: int = 7) -> str:
    """Copie de sauvegarde de la base (sûre même pendant que JobPilot écrit) ; garde les `keep` dernières."""
    import sqlite3
    BACKUP_DIR.mkdir(exist_ok=True)
    dest = BACKUP_DIR / f"jobpilot-{datetime.now():%Y%m%d-%H%M}.db"
    src = sqlite3.connect(str(DB_PATH), timeout=60)
    try:
        dst = sqlite3.connect(str(dest))
        with dst:
            src.backup(dst)
        dst.close()
    finally:
        src.close()
    olds = sorted(BACKUP_DIR.glob("jobpilot-*.db"))
    for old in olds[:-keep]:
        try:
            old.unlink()
        except OSError:
            pass
    return dest.name


def backups() -> list[dict]:
    if not BACKUP_DIR.exists():
        return []
    return [{"nom": p.name, "taille_mo": round(p.stat().st_size / 1e6, 1),
             "date": datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec="minutes")}
            for p in sorted(BACKUP_DIR.glob("jobpilot-*.db"), reverse=True)]




def _migrate() -> None:
    """Ajoute les colonnes manquantes d'une base créée par une version précédente."""
    from sqlalchemy import inspect, text

    insp = inspect(engine)
    for table in SQLModel.metadata.sorted_tables:
        if not insp.has_table(table.name):
            continue
        existing = {c["name"] for c in insp.get_columns(table.name)}
        with engine.begin() as conn:
            for column in table.columns:
                if column.name in existing:
                    continue
                ddl_type = column.type.compile(engine.dialect)
                default = "''" if ddl_type.startswith("VARCHAR") else "NULL"
                conn.execute(text(f'ALTER TABLE "{table.name}" ADD COLUMN "{column.name}" {ddl_type} DEFAULT {default}'))


def get_session() -> Session:
    return Session(engine)


__all__ = ["Offer", "RunLog", "MailLog", "STATUTS", "engine", "init_db", "get_session", "select"]
