from .adzuna import Adzuna
from .apec import Apec
from .base import Connector, RawOffer, dedup_key, find_email, is_full_remote, normalize
from .france_travail import FranceTravail
from .france_travail_public import FranceTravailPublic
from .hellowork import HelloWork
from .meteojob import Meteojob


def all_connectors() -> list[Connector]:
    # L'API officielle « Offres d'emploi » n'est plus en accès libre : on lit le site public.
    from ..config import env

    conns = []
    if env("HELLOWORK_AUTO", "1") == "1":
        conns.append(HelloWork())  # en premier : beaucoup d'offres et candidature qui marche (compte connecté)
    if env("METEOJOB_AUTO", "1") == "1":
        conns.append(Meteojob())
    conns.append(FranceTravailPublic())
    if env("APEC_AUTO", "1") == "1":
        conns.append(Apec())
    return conns + [Adzuna()]
