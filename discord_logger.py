#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
discord_logger — envoie chaque nouveau log vers un webhook Discord.

Rendu : un titre en gras (nom + description uniques, voir bot_config.BOT_TITLE) suivi d'un
bloc de code contenant les lignes de log.

Les logs sont regroupés par lots (quelques secondes) pour ne pas se faire
bloquer par le rate-limit de Discord, et envoyés depuis un thread dédié :
le bot n'est jamais ralenti, même si Discord est lent ou injoignable.

Utilisation (dans main.py, après logging.basicConfig) :

    import discord_logger
    discord_logger.install()          # lit DISCORD_WEBHOOK_URL dans l'env

Deux modes d'envoi (le premier trouvé est utilisé) :
  1. Compte du bot :  DISCORD_BOT_TOKEN + DISCORD_LOG_CHANNEL_ID
  2. Webhook :        DISCORD_WEBHOOK_URL

Les variables sont lues dans l'environnement, puis dans les fichiers d'env chargés par
bot_config.load_env() (chargeur unique pour tout le projet).

Variables :
    DISCORD_BOT_TOKEN       token du compte bot (mode 1)
    DISCORD_LOG_CHANNEL_ID  id du salon où poster (mode 1)
    DISCORD_WEBHOOK_URL     URL du webhook (mode 2)
    DISCORD_LOG_LEVEL     niveau minimum envoyé (défaut : INFO)
    DISCORD_LOG_USERNAME  nom d'affichage du webhook (mode 2, optionnel)
    DISCORD_LOG_BATCH     secondes d'attente pour regrouper les logs (défaut : 2)
"""

import atexit
import json
import logging
import os
import queue
import threading

import requests

import bot_clock
import bot_config

DEFAULT_TITLE = bot_config.BOT_TITLE
DISCORD_MAX = 2000          # limite de caractères d'un message Discord
FENCE_OVERHEAD = 8          # "```\n" + "\n```"
_STOP = object()


class DiscordWebhookHandler(logging.Handler):
    def __init__(self, url, title=DEFAULT_TITLE, username=None,
                 batch_seconds=2.0, level=logging.INFO, headers=None):
        super().__init__(level)
        self.url = url
        self.title = title
        self.username = username
        self.batch_seconds = batch_seconds
        self._queue = queue.Queue(maxsize=5000)
        self._session = requests.Session()
        if headers:
            self._session.headers.update(headers)
        self._dropped = 0
        self._thread = threading.Thread(
            target=self._worker, name="discord_logger", daemon=True)
        self._thread.start()
        atexit.register(self.close)

    # --- côté logging : ne fait que mettre en file, jamais de réseau ------
    def emit(self, record):
        # Ne jamais renvoyer vers Discord les logs de la couche réseau
        # (évite toute boucle infinie).
        if record.name.startswith(("urllib3", "requests", "discord_logger")):
            return
        try:
            self._queue.put_nowait(self.format(record))
        except queue.Full:
            self._dropped += 1
        except Exception:
            self.handleError(record)

    def close(self):
        if self._thread.is_alive():
            self._queue.put(_STOP)
            self._thread.join(timeout=10)
        super().close()

    # --- thread d'envoi ---------------------------------------------------
    def _worker(self):
        stop = False
        while not stop:
            item = self._queue.get()
            if item is _STOP:
                break
            if isinstance(item, dict):               # embed : envoi immédiat
                self._post_payload({"embeds": [item], "allowed_mentions": {"parse": []}})
                continue
            pending_embed = None
            lines = [item]
            deadline = bot_clock.monotonic() + self.batch_seconds
            while True:  # regroupe les logs arrivant dans la fenêtre
                remaining = deadline - bot_clock.monotonic()
                if remaining <= 0:
                    break
                try:
                    nxt = self._queue.get(timeout=remaining)
                except queue.Empty:
                    break
                if nxt is _STOP:
                    stop = True
                    break
                if isinstance(nxt, dict):            # embed : on poste d'abord les logs, puis lui
                    pending_embed = nxt
                    break
                lines.append(nxt)
            if self._dropped:
                lines.append(f"[discord_logger] {self._dropped} log(s) ignoré(s) (file pleine)")
                self._dropped = 0
            for message in self._build_messages(lines):
                self._post(message)
            if pending_embed is not None:
                self._post_payload({"embeds": [pending_embed], "allowed_mentions": {"parse": []}})

    def _build_messages(self, lines):
        """Découpe en messages <= 2000 caractères : titre + bloc de code."""
        room = DISCORD_MAX - len(self.title) - 1 - FENCE_OVERHEAD
        chunks, current, size = [], [], 0
        for line in lines:
            line = line.replace("```", "'''")
            while len(line) > room:               # ligne géante : on coupe
                head, line = line[:room], line[room:]
                if current:
                    chunks.append(current)
                    current, size = [], 0
                chunks.append([head])
            extra = len(line) + (1 if current else 0)
            if size + extra > room:
                chunks.append(current)
                current, size, extra = [], 0, len(line)
            current.append(line)
            size += extra
        if current:
            chunks.append(current)
        return [f"{self.title}\n```\n" + "\n".join(c) + "\n```" for c in chunks]

    def send_embed(self, embed):
        """Met un embed en file (partira après les logs déjà en attente)."""
        try:
            self._queue.put_nowait(embed)
        except queue.Full:
            pass

    def _post(self, content):
        self._post_payload({"content": content, "allowed_mentions": {"parse": []}})

    def _post_payload(self, payload):
        if self.username:
            payload["username"] = self.username
        for _ in range(5):
            try:
                r = self._session.post(self.url, json=payload, timeout=10)
            except requests.RequestException:
                bot_clock.sleep(5)
                continue
            if r.status_code == 429:               # rate-limit : on attend
                try:
                    wait = float(r.json().get("retry_after", 1))
                except Exception:
                    wait = float(r.headers.get("Retry-After", 1))
                bot_clock.sleep(min(wait, 30) + 0.1)
                continue
            if r.status_code >= 500:
                bot_clock.sleep(3)
                continue
            return                                  # succès ou erreur 4xx définitive
        # abandon silencieux : on ne logge pas ici pour éviter une boucle


# --- Annonces démarrage / arrêt / redémarrage (comme l'embed du dashboard) ---------------
# L'agent écrit BOTJANUS_ACTION_FILE ({"action","who","at"}) avant chaque ordre du dashboard.
_STYLE = {  # action -> (couleur, titre, texte)
    "start":   (0x2ECC71, "🟢 Script démarré",   "démarré"),
    "restart": (0x3498DB, "🔄 Script redémarré", "relancé"),
    "stop":    (0xE74C3C, "🔴 Script arrêté",    "arrêté"),
}
_handler = None


def _read_action(consume=True):
    path = os.environ.get("BOTJANUS_ACTION_FILE")
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None
    if consume and data.get("action") != "restart":    # le redémarrage est annoncé au démarrage
        try:
            os.remove(path)
        except OSError:
            pass
    return data


def build_embed(title, description="", color=0x95A5A6, fields=None, thumbnail_url=None, footer=None):
    """Construit un embed au format commun à tous les scripts (heure via bot_clock).
    `fields` : liste de (nom, valeur, inline)."""
    embed = {
        "title": title[:256],
        "description": description[:4000],
        "color": color,
        "timestamp": bot_clock.iso(),
        "footer": {"text": footer or bot_config.BOT_NAME},
    }
    if fields:
        embed["fields"] = [{"name": str(n)[:256], "value": str(v)[:1000] or "—", "inline": bool(i)}
                           for n, v, i in fields][:25]
    if thumbnail_url:
        embed["thumbnail"] = {"url": thumbnail_url}
    return embed


def _announce(data):
    if not _handler or not data or data.get("action") not in _STYLE:
        return
    color, title, result = _STYLE[data["action"]]
    at = float(data.get("at") or bot_clock.epoch())
    _handler.send_embed(build_embed(
        title, "**%s**\n> %s" % (bot_config.BOT_NAME, result), color,
        fields=[("Script", "`agent-%s`" % bot_config.SERVICE_ID, True),
                ("Demandé par", str(data.get("who") or "—"), True),
                ("Traité en", "%ds" % max(0, round(bot_clock.epoch() - at)), True)]))


def send_embed(embed):
    """Envoie un embed via le logger Discord (compte bot ou webhook déjà configuré).
    Retourne False si le logger n'est pas installé. Ne lève jamais."""
    if _handler is None:
        return False
    _handler.send_embed(embed)
    return True


_last_notify = {}


def notify(title, description="", color=0x95A5A6, fields=None, footer=None, key=None, min_interval=0):
    """Construit ET envoie un embed. `key` + `min_interval` (secondes) : la même alerte n'est pas
    renvoyée plus d'une fois par intervalle (une panne d'API ne doit pas inonder le salon).
    Ne lève jamais. Renvoie True si l'embed est parti."""
    try:
        if key and min_interval:
            last = _last_notify.get(key)
            if last is not None and bot_clock.monotonic() - last < min_interval:
                return False
            _last_notify[key] = bot_clock.monotonic()
        return send_embed(build_embed(title, description, color, fields=fields, footer=footer))
    except Exception:                                            # noqa: BLE001
        return False


def announce_started():
    """À appeler quand les bots sont lancés : annonce « démarré » ou « redémarré »
    si l'ordre vient du dashboard (rien si l'agent a relancé tout seul)."""
    data = _read_action()
    if data and data.get("action") in ("start", "restart"):
        _announce(data)
        if data.get("action") == "restart":
            try:
                os.remove(os.environ["BOTJANUS_ACTION_FILE"])
            except Exception:
                pass


def announce_stopping():
    """À appeler à la réception de SIGTERM : annonce « arrêté » (pas pour un redémarrage)."""
    data = _read_action()
    if data and data.get("action") == "stop":
        _announce(data)


def install(url=None, logger=None):
    """Branche le handler sur le logger racine (tous les bots) et le renvoie.
    Ne fait rien si ni compte bot ni webhook ne sont configurés."""
    bot_config.load_env()
    token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
    channel_id = os.environ.get("DISCORD_LOG_CHANNEL_ID", "").strip()
    headers = None
    if token and channel_id and not url:
        url = f"https://discord.com/api/v10/channels/{channel_id}/messages"
        headers = {"Authorization": f"Bot {token}",
                   "User-Agent": "DiscordBot (BotJanus-RC-images, 1.0)"}
    url = url or os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not url:
        logging.getLogger("discord_logger").warning(
            "Ni DISCORD_BOT_TOKEN+DISCORD_LOG_CHANNEL_ID ni DISCORD_WEBHOOK_URL : logs Discord désactivés.")
        return None
    level = getattr(logging, os.environ.get("DISCORD_LOG_LEVEL", "INFO").upper(), logging.INFO)
    handler = DiscordWebhookHandler(
        url,
        title=DEFAULT_TITLE,
        username=None if headers else (os.environ.get("DISCORD_LOG_USERNAME") or None),
        batch_seconds=float(os.environ.get("DISCORD_LOG_BATCH", "2")),
        level=level,
        headers=headers,
    )
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    (logger or logging.getLogger()).addHandler(handler)
    global _handler
    _handler = handler
    return handler


def is_installed():
    return _handler is not None


def mode():
    """« bot » (compte bot), « webhook » ou None — pour le contrôle de configuration."""
    if _handler is None:
        return None
    return "bot" if "Authorization" in _handler._session.headers else "webhook"
