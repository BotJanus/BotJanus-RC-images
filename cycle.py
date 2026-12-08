#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
cycle — la boucle commune aux 4 scripts (main.py ET les modes autonomes).

Avant, la boucle « sonder / avancer la fenêtre / dormir » existait en 4 exemplaires
(main.py + un par script). Elle n'existe plus qu'ici : chaque script expose
run_cycle(site, since) -> bool et ne s'occupe que de son métier.
"""

import logging

import bot_clock
import bot_config
import bot_state
import discord_logger

log = logging.getLogger("cycle")

# Un seul appel API pour le journal des téléversements, partagé par license_bot et ai_detector.
_upload_cache = {"key": None, "at": 0.0, "events": []}
_UPLOAD_CACHE_TTL = 120      # secondes


def upload_events(site, since):
    """Événements du journal des téléversements depuis `since`, du plus ancien au plus récent.
    Les deux scripts qui lisent ce journal dans le même cycle ne font qu'UN appel API."""
    key = bot_clock.iso(since)
    if _upload_cache["key"] == key and bot_clock.monotonic() - _upload_cache["at"] < _UPLOAD_CACHE_TTL:
        return list(_upload_cache["events"])
    events = list(site.logevents(logtype="upload", start=since, reverse=True))
    _upload_cache.update(key=key, at=bot_clock.monotonic(), events=events)
    return list(events)


# Compteurs du cycle en cours, remplis par chaque script (count) et résumés en un embed (recap).
_stats = {}
EMBED_COLOR_OK = 0x2ECC71
EMBED_COLOR_WARN = 0xE67E22
EMBED_COLOR_ERR = 0xE74C3C


def count(script, label, n=1):
    """Compte « n × label » pour `script` dans le cycle en cours (récapitulatif de fin de cycle)."""
    _stats.setdefault(script, {})
    _stats[script][label] = _stats[script].get(label, 0) + n


def _recap(duration, results):
    """Un embed de fin de cycle, seulement s'il s'est passé quelque chose ou si une étape a échoué."""
    stats = dict(_stats)
    _stats.clear()
    failed = [n for n, ok in results.items() if not ok]
    if not stats and not failed:
        return
    fields = [(script, "\n".join("%d × %s" % (n, label) for label, n in labels.items()), True)
              for script, labels in stats.items()]
    if failed:
        fields.append(("Étapes en échec", ", ".join(failed), False))
    discord_logger.notify("📋 Récapitulatif du cycle", "Durée : %d s." % duration,
                          EMBED_COLOR_WARN if failed else EMBED_COLOR_OK, fields=fields,
                          footer=bot_config.BOT_NAME)


def run_step(name, fn):
    """Exécute une étape ; une erreur n'arrête ni les autres étapes ni la boucle.
    Renvoie True si l'étape a réussi."""
    try:
        return bool(fn())
    except Exception:
        log.exception("L'étape '%s' a échoué (le cycle continue).", name)
        discord_logger.notify("❌ Étape en erreur : %s" % name, "L'étape a levé une exception ; "
                              "le cycle continue (détails dans les logs).", EMBED_COLOR_ERR,
                              key="step:" + name, min_interval=3600)
        return False


def run_loop(site, steps):
    """Boucle infinie. `steps` : liste de (nom, fonction(site, since) -> bool).

    La fenêtre n'avance que si TOUTES les étapes ont pu lire leur journal : sinon on
    réessaie la même fenêtre au cycle suivant (les doublons sont filtrés par logid)."""
    bot_state.start_heartbeat()
    since = bot_state.load_last_check() or bot_clock.now()
    log.info("Cycle commun toutes les %d s, première fenêtre depuis %s.",
             bot_state.POLL_INTERVAL, bot_clock.iso(since))

    while True:
        start = bot_clock.now()
        bot_state.cycle_started()
        results = [run_step(name, lambda fn=fn: fn(site, since)) for name, fn in steps]
        bot_state.cycle_finished()
        _recap(bot_clock.elapsed(start), dict(zip((n for n, _ in steps), results)))

        if all(results):
            since = bot_state.next_since(start)
            bot_state.update_last_check(since)
        else:
            log.warning("Cycle incomplet %s : fenêtre conservée.",
                        dict(zip((n for n, _ in steps), results)))
            discord_logger.notify("⚠️ Cycle incomplet", "Étape(s) en échec : %s. La fenêtre de lecture est "
                                  "conservée, nouvel essai au prochain cycle." % ", ".join(
                                      n for (n, _), ok in zip(steps, results) if not ok),
                                  EMBED_COLOR_WARN, key="incomplete", min_interval=3600)

        # Un cycle toutes les 10 minutes, durée d'exécution comprise.
        bot_clock.sleep(max(1, bot_state.POLL_INTERVAL - bot_clock.elapsed(start)))
