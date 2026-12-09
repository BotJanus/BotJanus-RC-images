#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
autopatrol — l'utilisateur a-t-il le droit « autopatrol » ?

Un utilisateur autopatrol (groupe autopatrolled, mais aussi administrateurs, bots… : on teste le
DROIT, pas le groupe) est de confiance : pour ses ajouts d'images le bot saute les contrôles qui
coûtent le plus cher : SightEngine (score IA + contenu sensible). Il garde la licence ({{LI}}),
la lecture des métadonnées (EXIF / PNG / C2PA) et l'étape OpenAI (C2PA + SynthID).

Le résultat est mémorisé 2 jours (AUTOPATROL_CACHE_DAYS) dans `/data/rc-images/autopatrol_users.txt`
(une ligne par utilisateur : nom <TAB> 0|1 <TAB> date de vérification), donc il survit aux
redémarrages. Si l'API ne répond pas, l'utilisateur est considéré NON autopatrol (analyse complète)
et rien n'est mémorisé.

.env : AUTOPATROL_LIGHT=0 désactive toute la fonction (tout le monde est analysé).
"""

import logging
import os
import threading

import bot_clock
import bot_config

log = logging.getLogger("autopatrol")

RIGHT = "autopatrol"
CACHE_FILE = os.path.join(bot_config.DATA_DIR, "autopatrol_users.txt")
MAX_ENTRIES = 2000

_lock = threading.RLock()
_data = None          # {nom: (bool, date ISO)}


def enabled():
    return bot_config.env_bool("AUTOPATROL_LIGHT", True)


def ttl_seconds():
    return int(bot_config.env_float("AUTOPATROL_CACHE_DAYS", 2) * 86400)


def _norm(name):
    name = " ".join(str(name).replace("_", " ").split())
    return name[:1].upper() + name[1:]


def _load():
    global _data
    if _data is None:
        _data = {}
        try:
            with open(CACHE_FILE, "r", encoding="utf-8") as f:
                for line in f:
                    parts = line.rstrip("\n").split("\t")
                    if len(parts) == 3 and parts[1] in ("0", "1"):
                        _data[parts[0]] = (parts[1] == "1", parts[2])
        except OSError:
            pass
    return _data


def _write():
    tmp = CACHE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for name, (value, at) in _data.items():
            f.write("%s\t%d\t%s\n" % (name, 1 if value else 0, at))
    os.replace(tmp, CACHE_FILE)


def _fresh(entry):
    at = bot_clock.parse(entry[1])
    return at is not None and bot_clock.elapsed(at) < ttl_seconds()


def _prune():
    for k in [k for k, v in _data.items() if not _fresh(v)]:
        del _data[k]
    if len(_data) > MAX_ENTRIES:
        for k in sorted(_data, key=lambda k: _data[k][1])[:len(_data) - MAX_ENTRIES]:
            del _data[k]


def _is_ip(name):
    return ":" in name or (name.replace(".", "").isdigit() and name.count(".") == 3)


def _query_rights(site, name):
    data = site.simple_request(action="query", list="users", ususers=name, usprop="rights").submit()
    users = (data.get("query") or {}).get("users") or []
    if not users or "missing" in users[0] or "invalid" in users[0]:
        return []
    return users[0].get("rights") or []


def is_autopatrol(site, username):
    """True si `username` a le droit autopatrol. Ne lève jamais (erreur API → False, non mémorisé)."""
    if not enabled() or not username:
        return False
    name = _norm(username)
    if _is_ip(name):
        return False
    with _lock:
        entry = _load().get(name)
        if entry and _fresh(entry):
            return entry[0]
    try:
        value = RIGHT in _query_rights(site, name)
    except Exception as e:                                       # noqa: BLE001
        log.warning("Droits de %s illisibles (%s) : analyse complète par prudence.", name, e)
        return False
    with _lock:
        try:
            _load()[name] = (value, bot_clock.iso())
            _prune()
            _write()
        except Exception as e:                                   # noqa: BLE001
            log.warning("Cache autopatrol non écrit (%s) : %s", CACHE_FILE, e)
    log.info("%s : %s.", name, "autopatrol" if value else "pas autopatrol")
    return value
