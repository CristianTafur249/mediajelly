#!/usr/bin/env python3
"""
MediaJelly Telegram Bot - con cola de archivos pendientes, verificación de
integridad por tamaño y recuperación automática tras reinicios.
Bot interactivo (long-polling) con soporte de descarga de archivos grandes mediante Telethon.

Gestiona la descarga y organización interactiva de archivos.
Almacena archivos pendientes con su título pre-parseado para ser clasificados mediante /organize.
Navegación limpia mediante edición en vivo del mensaje de interfaz (sin mensajes residuales).
Este bot permite recibir archivos de video (documentos o videos) y clasificarlos
interactively, moviéndolos a las carpetas correspondientes del sistema de medios
( /media/Peliculas/ o /media/series/NombreSerie/ ), normalizando su nombre
(eliminación de prefijos fansub, formato SxxExx, limpieza de espacios) y
agregándolos a la cola de pendientes para que el compresor y el traductor de
subtítulos los procesen en la siguiente ejecución del cron.

Soporta cola de descargas asíncrona (FIFO), detección automática de título predeterminado
vía nombre de archivo/caption y cancelación o edición granular por archivo.

A diferencia de mediajelly_notifier.py (que sólo envía mensajes salientes),
este script escucha mensajes entrantes de Telegram mediante getUpdates y
responde con el estado real del sistema, leyendo la misma base de datos
SQLite (mediajelly_db.py) y los mismos archivos de progreso que usa el
pipeline de compresión/subtítulos.

Además, al usar Telethon (MTProto), el bot puede descargar archivos de cualquier
tamaño, superando el límite de 20 MB de la Bot API. Para ello se autentica
como bot utilizando el token existente y las credenciales API_ID/API_HASH
obtenidas en my.telegram.org.

Comandos soportados:
    /start, /ayuda     -> Lista completa de comandos y ayuda
    /status            -> Resumen global del sistema (servidor, colas y compresión)
    /organize          -> Asistente interactivo para clasificar el video subido
    /recibidos         -> Lista de archivos descargados listos para organizar (/organize)
    /pendientes        -> Archivos en cola de compresión (Base de Datos)
    /completados       -> Total y lista de archivos comprimidos con éxito
    /errores           -> Últimos fallos del proceso de compresión
    /subtitulos        -> Estado del pipeline de traducción de subtítulos
    /disco             -> Espacio disponible en las unidades de almacenamiento
    /cancel            -> Cancela la sesión interactiva actual
"""

from __future__ import annotations

import asyncio
import difflib
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import sqlite3
import time
import traceback
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Deque, Dict, List, Optional

from telethon import Button, TelegramClient, events, functions, types
from telethon.errors import QueryIdInvalidError

from mediajelly_emoji import EmojiGenerator
from mediajelly_utils import MediaJellyPaths, create_compressed_rotating_file_handler
from mediajelly_db import (
    add_pending,
    get_all_completed_files,
    get_pending_files,
    load_progress,
    save_progress,
)
from mediajelly_filename_normalizer import FilenameNormalizerMixin
from mediajelly_notifier import TelegramNotifier
from mediajelly_reemplazo import Decision, buscar_episodio, evaluar, guardar_idiomas, reemplazar_video, ruta_libre
from mediajelly_registro_mensajes import registrar

REQUEST_TIMEOUT = 35
# Archivos por página en la lista de /organize.
POR_PAGINA = 8
# Acciones de la lista de /organize; no dependen de una sesión abierta.
ACCIONES_LISTA = {"lst", "arch", "rep", "tit", "del", "delok", "org"}
# Las ediciones de progreso de descarga no van al registro de mensajes.
PREFIJO_PROGRESO = "⏳ Descargando..."
MAX_LIST_ITEMS = 15
MAX_ERROR_ITEMS = 8
TELEGRAM_MESSAGE_LIMIT = 3500

UPLOAD_DIR = Path(__file__).parent / "tmp" / "telegram_uploads"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

# Cantidad de msg_id ya descargados que se recuerdan para no descargar dos veces
# el mismo archivo (p. ej. cola persistida + catch-up de Telegram al reiniciar).
MAX_PROCESSED_MSGS = 500

# Backoff del bucle de reinicio en main() cuando se pierde la conexión.
RESTART_DELAY_MIN = 10
RESTART_DELAY_MAX = 300

logging.getLogger("telethon").setLevel(logging.WARNING)


def load_config():
    api_id = os.getenv("API_ID")
    api_hash = os.getenv("API_HASH")
    if api_id and api_hash:
        return int(api_id), api_hash

    try:
        from mediajelly_config import get_config
        config = get_config()
        if config and config.telegram.api_id and config.telegram.api_hash:
            return config.telegram.api_id, config.telegram.api_hash
    except Exception:
        pass

    config_paths = [
        Path(__file__).parent / "telegram.conf",
        Path(__file__).parent.parent / "config" / "telegram.conf",
    ]

    for config_path in config_paths:
        if config_path.exists():
            with open(config_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    if "=" in line:
                        key, value = line.split("=", 1)
                        if key.strip() == "API_ID":
                            api_id = int(value.strip().strip('"').strip("'"))
                        elif key.strip() == "API_HASH":
                            api_hash = value.strip().strip('"').strip("'")
            if api_id and api_hash:
                return api_id, api_hash

    raise ValueError("API_ID y API_HASH no encontrados.")


API_ID, API_HASH = load_config()


@dataclass
class PendingItem:
    """Representa un archivo listo para ser organizado junto con su título parseado."""
    path: Path
    parsed_title: str


@dataclass
class DownloadTask:
    """Representa una tarea de descarga en la cola FIFO."""
    chat_id: int
    msg_id: int
    default_name: str
    caption: str = ""
    aviso_id: Optional[int] = None  # Mensaje "en cola"; la descarga lo edita en vez de enviar otro.


@dataclass
class UserSession:
    """Estado de la sesión interactiva por usuario."""
    file_path: Optional[Path] = None
    media_type: Optional[str] = None          # movie, series, anime_movie, anime_series
    base_type: Optional[str] = None           # movie o series (para el paso intermedio)
    raw_title: Optional[str] = None
    selected_folder: Optional[str] = None
    pending_matches: List[str] = field(default_factory=list)
    season: Optional[int] = None
    episode: Optional[int] = None
    step: str = "idle"
    msg_id: Optional[int] = None
    created_at: float = field(default_factory=time.time)
    decision: Optional[Decision] = None


# Comandos del botón "Menú" de Telegram y de /ayuda, en el orden en que se muestran.
MENU = [
    ("status", "Resumen global del sistema y procesos"),
    ("organize", "Clasificar los archivos pendientes en disco"),
    ("recibidos", "Archivos descargados listos para mover"),
    ("pendientes", "Cola de compresión en la base de datos"),
    ("completados", "Total de archivos comprimidos con éxito"),
    ("errores", "Últimos errores en el pipeline"),
    ("subtitulos", "Estado de extracción y traducción"),
    ("disco", "Espacio libre en disco"),
    ("cancel", "Cancelar la sesión interactiva actual"),
    ("ayuda", "Lista de comandos"),
]


class MediaJellyTelegramBot(FilenameNormalizerMixin):

    def __init__(self) -> None:
        self.notifier = TelegramNotifier()
        self.logger = self._setup_logging()

        self.bot_token = self.notifier.config["TELEGRAM_BOT_TOKEN"]
        self.allowed_chat_id = int(self.notifier.config["TELEGRAM_CHAT_ID"])

        self.scripts_dir = self.notifier.scripts_dir
        self.tmp_dir = self.scripts_dir / "tmp"
        self.tmp_dir.mkdir(parents=True, exist_ok=True)

        self.base_dir = MediaJellyPaths.get_base_path()
        self.media_dir = self.base_dir / "media"
        self.db_path = self.base_dir / "db" / "mediajelly.db"

        self.pending_file_db = self.tmp_dir / "pending_telegram_uploads.json"
        self.queue_file_db = self.tmp_dir / "download_queue_persist.json"
        self.processed_msgs_db = self.tmp_dir / "processed_telegram_msgs.json"
        self.processed_msgs: Deque[str] = self._load_processed_msgs()

        self.pending_uploads: Dict[str, Deque[PendingItem]] = {}
        self.processing_chats: set[str] = set()
        self.pending_lock = asyncio.Lock()
        self._cleanup_stale_partial_downloads()
        self._load_pending_uploads()

        self.download_queue: asyncio.Queue[DownloadTask] = asyncio.Queue()
        self.download_queue_list: List[DownloadTask] = []
        self.current_task: Optional[DownloadTask] = None
        self._recovered_already = False

        self.sessions: Dict[str, UserSession] = {}
        # Mensaje de la lista /organize vigente por chat; las anteriores se desactivan.
        self.listas_activas: Dict[str, int] = {}
        self._background_task: Optional[asyncio.Task] = None

        # El cliente se conecta en run_forever(), después de registrar los handlers,
        # para que las actualizaciones recuperadas por catch_up (mensajes enviados
        # mientras el bot estaba apagado, Telegram las guarda ~24 h) no se pierdan.
        # connection_retries=None: reintenta indefinidamente en vez de morir tras 5.
        self.client = TelegramClient(
            'mediajelly_bot', API_ID, API_HASH,
            catch_up=True,
            connection_retries=None,
            retry_delay=5,
            auto_reconnect=True,
            request_retries=10,
        )
        self._registrar_envios()

    def _registrar_envios(self) -> None:
        """Anota en `telegram_mensajes.log` cada mensaje que el bot envía, edita o borra.

        `event.respond`, `event.edit` y `msg.respond` pasan por estos tres métodos del cliente.
        """
        enviar, editar, borrar = self.client.send_message, self.client.edit_message, self.client.delete_messages

        async def send_message(entity, *args, **kwargs):
            msg = await enviar(entity, *args, **kwargs)
            texto = kwargs.get("message", args[0] if args else "")
            registrar("bot", "nuevo", texto, getattr(msg, "id", None))
            return msg

        async def edit_message(entity, *args, **kwargs):
            msg = await editar(entity, *args, **kwargs)
            texto = kwargs.get("text", args[1] if len(args) > 1 else "")
            if not str(texto or "").startswith(PREFIJO_PROGRESO):
                registrar("bot", "edición", texto, getattr(msg, "id", None))
            return msg

        async def delete_messages(entity, ids, *args, **kwargs):
            resultado = await borrar(entity, ids, *args, **kwargs)
            registrar("bot", "borrado", f"ids {ids}")
            return resultado

        self.client.send_message = send_message
        self.client.edit_message = edit_message
        self.client.delete_messages = delete_messages

    def _setup_logging(self) -> logging.Logger:
        logger = logging.getLogger("mediajelly_telegram_bot")
        logger.setLevel(logging.INFO)
        if not logger.handlers:
            log_dir = MediaJellyPaths.get_base_path() / "scripts" / "tmp" / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            handler = create_compressed_rotating_file_handler(
                log_dir / "telegram_bot.log", max_bytes=10 * 1024 * 1024, backup_count=5
            )
            handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
            logger.addHandler(handler)
            stream_handler = logging.StreamHandler()
            stream_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
            logger.addHandler(stream_handler)
        return logger

    # ------------------------------------------------------------------
    # Persistencia y Cola de Archivos
    # ------------------------------------------------------------------

    def _cleanup_stale_partial_downloads(self) -> None:
        """
        Elimina archivos temporales de descargas incompletas (`.<nombre>.part`)
        que hayan quedado en disco tras un cierre abrupto del bot.

        Estos archivos NUNCA deben considerarse "huérfanos listos para
        organizar": si la tarea de descarga sigue viva, `_recover_pending_queue`
        + `_process_download_task` la relanzará y regenerará el `.part` desde
        cero; si ya no existe una tarea pendiente para ese archivo, el `.part`
        es basura de una descarga que jamás terminó y debe descartarse.
        """
        try:
            stale = [f for f in UPLOAD_DIR.glob("*.part") if f.is_file() and f.name.startswith(".")]
            for f in stale:
                try:
                    f.unlink(missing_ok=True)
                    self.logger.info(f"Descarga parcial huérfana eliminada al iniciar: {f.name}")
                except OSError as e:
                    self.logger.warning(f"No se pudo eliminar el archivo parcial {f.name}: {e}")
        except Exception as e:
            self.logger.warning(f"Error limpiando descargas parciales huérfanas: {e}")

    def _load_pending_uploads(self) -> None:
        """Carga rutas y títulos parseados desde pending_telegram_uploads.json."""
        loaded_paths = set()
        if self.pending_file_db.exists():
            try:
                with open(self.pending_file_db, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    for chat_id, items in data.items():
                        pending_items = deque()
                        for item in items:
                            if isinstance(item, dict):
                                p = Path(item.get("path", ""))
                                parsed_title = item.get("parsed_title", self._clean_title_string(p.stem))
                            else:
                                p = Path(item)
                                parsed_title = self._clean_title_string(p.stem)

                            if p.exists():
                                pending_items.append(PendingItem(path=p, parsed_title=parsed_title))
                                loaded_paths.add(p.resolve())

                        if pending_items:
                            self.pending_uploads[str(chat_id)] = pending_items
            except Exception as e:
                self.logger.warning(f"Error cargando pending_uploads: {e}")

        # IMPORTANTE: los archivos en descarga se escriben con nombre oculto
        # `.<nombre>.part` (ver _process_download_task) precisamente para que
        # nunca puedan confundirse con un huérfano "listo para organizar" aquí,
        # incluso si el bot se reinicia a mitad de una descarga.
        orphans = [
            f for f in UPLOAD_DIR.iterdir()
            if f.is_file() and f.resolve() not in loaded_paths and not f.name.startswith(".")
        ]

        if orphans:
            chat_id_str = str(self.allowed_chat_id)
            current_queue = self.pending_uploads.setdefault(chat_id_str, deque())
            for orphan in orphans:
                clean_title = self._clean_title_string(orphan.stem)
                self.logger.info(f"Archivo huérfano recuperado en disco: {orphan.name}")
                current_queue.append(PendingItem(path=orphan, parsed_title=clean_title))
            self._save_pending_uploads()

    def _save_pending_uploads(self) -> None:
        """Guarda rutas y títulos parseados en el JSON."""
        try:
            data = {
                chat_id: [
                    {"path": str(item.path), "parsed_title": item.parsed_title}
                    for item in items if item.path.exists()
                ]
                for chat_id, items in self.pending_uploads.items()
                if any(item.path.exists() for item in items)
            }
            with open(self.pending_file_db, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception as e:
            self.logger.error(f"Error guardando pending_uploads: {e}")

    def _load_processed_msgs(self) -> Deque[str]:
        try:
            if self.processed_msgs_db.exists():
                with open(self.processed_msgs_db, "r", encoding="utf-8") as f:
                    return deque(json.load(f), maxlen=MAX_PROCESSED_MSGS)
        except Exception as e:
            self.logger.warning(f"Error cargando mensajes procesados: {e}")
        return deque(maxlen=MAX_PROCESSED_MSGS)

    def _mark_msg_processed(self, chat_id: int, msg_id: int) -> None:
        key = f"{chat_id}:{msg_id}"
        if key in self.processed_msgs:
            return
        self.processed_msgs.append(key)
        try:
            with open(self.processed_msgs_db, "w", encoding="utf-8") as f:
                json.dump(list(self.processed_msgs), f)
        except Exception as e:
            self.logger.error(f"Error guardando mensajes procesados: {e}")

    def _is_known_msg(self, chat_id: int, msg_id: int) -> bool:
        """True si el mensaje ya se descargó o ya está en la cola de descargas."""
        if f"{chat_id}:{msg_id}" in self.processed_msgs:
            return True
        return any(t.chat_id == chat_id and t.msg_id == msg_id for t in self.download_queue_list)

    def _save_queue_to_disk(self) -> None:
        # Se escribe siempre, incluso la lista vacía: si no, la última tarea
        # completada quedaría persistida y se re-encolaría al reiniciar.
        try:
            data = [
                {
                    "chat_id": task.chat_id,
                    "msg_id": task.msg_id,
                    "default_name": task.default_name,
                    "caption": task.caption,
                    "aviso_id": task.aviso_id,
                }
                for task in self.download_queue_list
            ]
            with open(self.queue_file_db, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception as e:
            self.logger.error(f"Error guardando cola de descargas a disco: {e}")

    async def _recover_pending_queue(self) -> None:
        if self._recovered_already or not self.queue_file_db.exists():
            return

        self._recovered_already = True
        try:
            with open(self.queue_file_db, "r", encoding="utf-8") as f:
                data = json.load(f)

            if not data:
                return

            self.logger.info(f"Cargando {len(data)} descargas pendientes...")
            for item in data:
                task = DownloadTask(
                    chat_id=item["chat_id"],
                    msg_id=item["msg_id"],
                    default_name=item["default_name"],
                    caption=item.get("caption", ""),
                    aviso_id=item.get("aviso_id"),
                )
                if not any(t.msg_id == task.msg_id and t.chat_id == task.chat_id for t in self.download_queue_list):
                    self.download_queue_list.append(task)
                    await self.download_queue.put(task)

        except Exception as e:
            self.logger.error(f"Error restaurando la cola de descargas: {e}")

    def _clean_session(self, chat_id: str) -> None:
        self.sessions.pop(chat_id, None)

    async def _release_processing(self, chat_id: str) -> None:
        async with self.pending_lock:
            self.processing_chats.discard(chat_id)

    @staticmethod
    def _cabecera(session: Optional["UserSession"]) -> str:
        """Línea con el archivo de la sesión; cada paso de /organize la repite para no perder de vista cuál es."""
        if session is None or session.file_path is None:
            return ""
        return f"📁 `{session.file_path.name}`\n\n"

    async def _pending_items_for_chat(self, chat_id: str) -> List[PendingItem]:
        async with self.pending_lock:
            return list(self.pending_uploads.get(chat_id, ()))

    # ------------------------------------------------------------------
    # Parsing de Nombres y Búsqueda
    # ------------------------------------------------------------------

    # Palabras genéricas que a veces preceden al patrón SxxExx / NxNN en el
    # nombre/caption ("Episodio 1x14 <Serie>...") y que NO deben tomarse como
    # título de la serie si aparecen solas antes del marcador.
    _EPISODE_FILLER_WORDS = {
        "episodio", "episodios", "capitulo", "capítulo", "capitulos", "capítulos",
        "cap", "ep", "episode", "chapter",
    }

    # Coletillas de sitios de streaming/descarga que suelen venir pegadas al
    # título cuando éste se toma del texto posterior al marcador SxxExx.
    _RELEASE_SITE_NOISE_PATTERN = re.compile(
        r'\b(online(?:\s+en)?|cuevana\s*\d*|repelis(?:plus)?|pelisplus|pelismart|gnula|'
        r'hdfull|tvplay|ver\s*peliculas?|ver\s*series|animeav1|sub\s*espa[nñ]ol)\b',
        flags=re.IGNORECASE,
    )

    _ORDINALES_TEMPORADA = {
        "primera": 1, "segunda": 2, "tercera": 3, "cuarta": 4, "quinta": 5,
        "sexta": 6, "septima": 7, "octava": 8, "novena": 9, "decima": 10,
        "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5,
        "sixth": 6, "seventh": 7, "eighth": 8, "ninth": 9, "tenth": 10,
    }
    _PALABRA_EPISODIO = r'(?:episodios?|episode|cap[ií]tulos?|chapter|cap|ep)'
    _TEMPORADA_CORTA_RE = re.compile(r'\bT(\d{1,2})[\s._-]*E(\d{1,4})\b', re.IGNORECASE)
    _TEMPORADA_RE = re.compile(
        r'\b(?:(?:season|temporada|temp)[\s._-]*(?P<numero>\d{1,2})\b'
        r'|(?P<ordinal>\d{1,2})\s*(?:st|nd|rd|th|era|ra|da|do|ta|to|ª|º|°)\s*(?:season|temporada)\b'
        r'|(?P<palabra>primera|segunda|tercera|cuarta|quinta|sexta|s[eé]ptima|octava|novena|d[eé]cima'
        r'|first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth)\s+(?:season|temporada)\b)',
        re.IGNORECASE,
    )
    # La parte cambia la numeración real del episodio: se confirma a mano en /organize.
    _PARTE_RE = re.compile(r'[\s._:-]*(?:parte?|cour)[\s._-]*(?:\d+|[ivx]+)\b', re.IGNORECASE)
    # Con guion se descartan años: "Season 2 - 2017" no es el episodio 2017.
    _EPISODIO_TRAS_TEMPORADA_RE = re.compile(
        r'(?:[\s._:-]*(?:' + _PALABRA_EPISODIO + r'[\s.#:_-]*|e)|\s*-\s*(?!(?:19|20)\d{2}\b))(\d{1,4})\b',
        re.IGNORECASE,
    )
    _EPISODIO_ANTES_TEMPORADA_RE = re.compile(
        r'\b' + _PALABRA_EPISODIO + r'[\s.#:_-]*(\d{1,4})[\s._:,-]*$', re.IGNORECASE
    )
    _EPISODIO_SOLO_RE = re.compile(r'\b' + _PALABRA_EPISODIO + r'[\s.#:_-]*(\d{1,4})\b', re.IGNORECASE)

    def _clean_title_string(self, text: str) -> str:
        text = self._remove_fansub_prefixes(text)
        text = text.replace('_', ' ').replace('.', ' ')

        patterns_to_remove = [
            r'\b\d{3,4}x\d{3,4}\b',
            r'\b(1080p|720p|480p|2160p|4k|hd|webrip|web-dl|hdtv|x264|x265|hevc|aac|bluray)\b',
            r'\b[a-f0-9]{20,}\b',
            r'\b\d{8,}\b',
        ]
        for pattern in patterns_to_remove:
            text = re.sub(pattern, '', text, flags=re.IGNORECASE)

        return self._clean_filename_formatting(text)

    def _is_filler_title(self, text: str) -> bool:
        """True si `text` (ya limpio) no aporta nada como título de serie:
        vacío, o sólo una palabra genérica tipo "Episodio"/"Capitulo"/"Ep"."""
        normalized = text.strip().strip('-.:').strip().lower()
        return normalized == "" or normalized in self._EPISODE_FILLER_WORDS

    def _strip_trailing_filler_word(self, text: str) -> str:
        """Quita una palabra de relleno (Episodio/Capitulo/Ep/...) pegada al
        FINAL del título cuando precede directamente al marcador SxxExx/NxNN,
        ej. "Cowboy Bebop Episodio 1x16" -> raw_title = "Cowboy Bebop Episodio".
        _is_filler_title sólo descarta el título si es ÚNICAMENTE esa palabra;
        esto cubre el caso en que queda pegada al final de un título real, que
        de lo contrario contamina el título (rompiendo el auto-organize por
        similitud) o crea carpetas nuevas con nombre incorrecto."""
        words = text.strip().split()
        if words and words[-1].strip('-.:').lower() in self._EPISODE_FILLER_WORDS:
            words = words[:-1]
        return ' '.join(words).strip(' -.:')

    def _strip_release_site_noise(self, text: str) -> str:
        """Quita coletillas de sitios de streaming (Cuevana, Repelis, etc.)
        y la palabra "Online" que suelen venir pegadas al título real cuando
        éste se toma del texto posterior al marcador SxxExx/NxNN."""
        text = self._RELEASE_SITE_NOISE_PATTERN.sub('', text)
        text = re.sub(r'\s*-\s*$', '', text)
        text = re.sub(r'^\s*-\s*', '', text)
        return text

    def _extract_series_info(self, text: str):
        pattern = r'^(.*?)[\s_\.]+(?:[sS](\d+)[\s_\.]*[eE](\d+)|\b(\d+)[xX](\d+)\b)(.*)$'
        match = re.search(pattern, text)

        if match:
            raw_title = match.group(1)
            after_marker = match.group(6) or ""
            if match.group(2) and match.group(3):
                season = int(match.group(2))
                episode = int(match.group(3))
            else:
                season = int(match.group(4))
                episode = int(match.group(5))

            clean_title = self._clean_title_string(raw_title)
            clean_title = self._strip_trailing_filler_word(clean_title)

            if self._is_filler_title(clean_title):
                # Formato tipo "Episodio 1x14 El Mentalista Online - Cuevana 3":
                # el título antes del marcador es sólo relleno genérico, así
                # que el título real está DESPUÉS del marcador.
                fallback_title = self._clean_title_string(
                    self._strip_release_site_noise(after_marker)
                )
                if fallback_title:
                    clean_title = fallback_title

            return clean_title, season, episode

        marcador = self._buscar_temporada(text)
        if marcador:
            inicio, fin, season, episode = marcador
            return self._titulo_alrededor(text, inicio, fin), season, episode

        solo_episodio = self._EPISODIO_SOLO_RE.search(text)
        if solo_episodio:
            # Puede ser numeración absoluta: sin temporada no se mueve solo.
            return self._titulo_alrededor(text, solo_episodio.start(), solo_episodio.end()), None, None

        return self._clean_title_string(text), None, None

    def _buscar_temporada(self, text: str) -> Optional[tuple]:
        """Busca temporada y episodio en formatos escritos.

        Args:
            text: Nombre o caption del archivo.

        Returns:
            `(inicio, fin, temporada, episodio)`, con episodio `None` si hay una
            parte o no aparece; `None` si no hay temporada.
        """
        corta = self._TEMPORADA_CORTA_RE.search(text)
        if corta:
            return corta.start(), corta.end(), int(corta.group(1)), int(corta.group(2))

        temporada = self._TEMPORADA_RE.search(text)
        if not temporada:
            return None

        if temporada.group("palabra"):
            clave = temporada.group("palabra").lower().replace("é", "e")
            season = self._ORDINALES_TEMPORADA[clave]
        else:
            season = int(temporada.group("numero") or temporada.group("ordinal"))

        resto = text[temporada.end():]
        parte = self._PARTE_RE.match(resto)
        if parte:
            return temporada.start(), temporada.end() + parte.end(), season, None

        despues = self._EPISODIO_TRAS_TEMPORADA_RE.match(resto)
        if despues:
            return temporada.start(), temporada.end() + despues.end(), season, int(despues.group(1))

        antes = self._EPISODIO_ANTES_TEMPORADA_RE.search(text[:temporada.start()])
        if antes:
            return antes.start(), temporada.end(), season, int(antes.group(1))

        # Subtítulo de temporada en medio: "Season 2 Arise from the Shadow Episodio 1".
        intermedio = self._EPISODIO_SOLO_RE.search(resto)
        if intermedio and not self._PARTE_RE.search(resto[:intermedio.start()]):
            return temporada.start(), temporada.end() + intermedio.end(), season, int(intermedio.group(1))

        return temporada.start(), temporada.end(), season, None

    @staticmethod
    def _leer_temporada_episodio(text: str, temporada: Optional[int]) -> Optional[tuple]:
        """Interpreta `2 1`, `S02E01`, `2x1` o, con temporada detectada, solo el episodio.

        Args:
            text: Lo que escribió el usuario.
            temporada: Temporada detectada en el nombre, si la hay.

        Returns:
            `(temporada, episodio)` o `None` si no se entiende.
        """
        limpio = text.strip()
        par = re.fullmatch(r'(?:S\s*)?(\d{1,2})(?:\s+|\s*[Ex]\s*)(?:E\s*)?(\d{1,4})', limpio, re.IGNORECASE)
        if par:
            return int(par.group(1)), int(par.group(2))
        solo = re.fullmatch(r'E?\s*(\d{1,4})', limpio, re.IGNORECASE)
        if solo and temporada is not None:
            return temporada, int(solo.group(1))
        return None

    def _titulo_alrededor(self, text: str, inicio: int, fin: int) -> str:
        """Toma el título antes del marcador o, si solo hay relleno, el que sigue."""
        titulo = self._strip_trailing_filler_word(self._clean_title_string(text[:inicio]))
        if self._is_filler_title(titulo):
            titulo = self._clean_title_string(self._strip_release_site_noise(text[fin:]))
        return titulo or self._clean_title_string(text)

    # ------------------------------------------------------------------
    # Nuevo método: obtener la raíz según el tipo
    # ------------------------------------------------------------------
    def _get_base_folder(self, media_type: str) -> Path:
        """Devuelve la carpeta raíz para el tipo de contenido."""
        if media_type == "movie":
            return self.media_dir / "Peliculas"
        elif media_type == "series":
            return self.media_dir / "series"
        elif media_type in ("anime_series", "anime_movie"):
            # Ambas comparten la misma raíz porque la carpeta anime no está subcarpetada
            return self.media_dir / "anime"
        else:
            return self.media_dir / "series"   # fallback

    # ------------------------------------------------------------------
    # Búsqueda de coincidencias usando la raíz correcta
    # ------------------------------------------------------------------
    def _find_matching_folders(self, media_type: str, query_title: str) -> List[str]:
        base_folder = self._get_base_folder(media_type)
        if not base_folder.exists():
            return []

        existing_folders = [f.name for f in base_folder.iterdir() if f.is_dir()]
        if not existing_folders:
            return []

        clean_query = self._clean_title_string(query_title)
        matches = difflib.get_close_matches(clean_query, existing_folders, n=3, cutoff=0.3)
        return matches

    # ------------------------------------------------------------------
    # Consultas a Base de Datos (SQLite) - AHORA USAN mediajelly_db
    # ------------------------------------------------------------------
    # NOTA: _query_db ha sido eliminada. Se usa load_progress() en su lugar.

    def _get_error_records(self) -> List[dict]:
        records = []
        error_files = (
            (self.tmp_dir / "failed-compression.txt", "compression"),
            (self.tmp_dir / "failed_verification.txt", "verification"),
        )

        for error_file, error_type in error_files:
            if not error_file.exists():
                continue
            try:
                lines = error_file.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError as exc:
                self.logger.warning(f"No se pudo leer {error_file}: {exc}")
                continue

            for line in lines:
                line = line.strip()
                if not line:
                    continue
                if error_type == "verification":
                    parts = line.split("\t", 2)
                    path = parts[1] if len(parts) > 1 else line
                    reason = parts[2] if len(parts) > 2 else "Error de verificación"
                else:
                    parts = line.split(" | ", 2)
                    path = parts[0]
                    reason = parts[2] if len(parts) > 2 else "Error de compresión"
                records.append({"path": path, "reason": reason})

        return records

    # ------------------------------------------------------------------
    # Helper para Edición Limpia de Mensajes de Interfaz
    # ------------------------------------------------------------------

    async def _update_session_message(self, chat_id: int, text: str, buttons=None) -> None:
        """Edita el mensaje activo de la sesión interactiva para no dejar mensajes duplicados."""
        chat_id_str = str(chat_id)
        session = self.sessions.get(chat_id_str)
        if session and session.msg_id:
            try:
                await self.client.edit_message(chat_id, session.msg_id, text, buttons=buttons)
                return
            except Exception as e:
                self.logger.warning(f"No se pudo editar el mensaje {session.msg_id}: {e}")

        new_msg = await self.client.send_message(chat_id, text, buttons=buttons)
        if session:
            session.msg_id = new_msg.id

    # ------------------------------------------------------------------
    # Eventos e Intérprete de Comandos
    # ------------------------------------------------------------------

    def run_forever(self) -> None:
        self.logger.info("MediaJelly Bot iniciado correctamente.")

        @self.client.on(events.NewMessage)
        async def on_message(event):
            await self._handle_message(event)

        @self.client.on(events.CallbackQuery)
        async def on_callback(event):
            await self._handle_callback(event)

        self.client.start(bot_token=self.bot_token)

        loop = asyncio.get_event_loop()
        # Desconexión limpia ante `stop`/`restart` (telegram_bot_ctl.sh): Telethon
        # guarda así el estado de actualizaciones y no se pierden mensajes.
        try:
            loop.add_signal_handler(signal.SIGTERM, lambda: loop.create_task(self.client.disconnect()))
        except (NotImplementedError, RuntimeError):
            pass
        self._background_task = loop.create_task(self._init_bot_background())

        try:
            self.client.run_until_disconnected()
        finally:
            self._background_task.cancel()
            try:
                loop.run_until_complete(self._background_task)
            except BaseException:
                pass

    async def _registrar_menu(self) -> None:
        """Registra los comandos y el botón «Menú» de Telegram. Si falla, el bot sigue igual."""
        try:
            comandos = [types.BotCommand(command=c, description=d) for c, d in MENU]
            await self.client(functions.bots.SetBotCommandsRequest(
                scope=types.BotCommandScopeDefault(), lang_code="", commands=comandos))
            # También para el chat permitido: la app solo refresca el menú de un chat ya abierto
            # cuando cambian los comandos de ese chat.
            await self.client(functions.bots.SetBotCommandsRequest(
                scope=types.BotCommandScopePeer(peer=await self.client.get_input_entity(self.allowed_chat_id)),
                lang_code="", commands=comandos))
            # Botón «Menú» junto al campo de texto, con la lista de comandos.
            await self.client(functions.bots.SetBotMenuButtonRequest(
                user_id=types.InputUserEmpty(), button=types.BotMenuButtonCommands()))
        except Exception as e:
            self.logger.warning(f"No se pudo registrar el menú de comandos: {e}")

    async def _init_bot_background(self) -> None:
        await self._registrar_menu()
        await self._recover_pending_queue()
        await self._start_queue_worker()

    async def _start_queue_worker(self) -> None:
        while True:
            task = await self.download_queue.get()
            self.current_task = task
            try:
                await self._process_download_task(task)
            except Exception as e:
                self.logger.error(f"Error procesando cola de descargas: {e}\n{traceback.format_exc()}")
            finally:
                if task in self.download_queue_list:
                    self.download_queue_list.remove(task)
                self._save_queue_to_disk()
                self.download_queue.task_done()
                self.current_task = None

    # ============================================================
    # MODIFICACIÓN: _process_download_task (guardar cola ANTES de procesar)
    # ============================================================
    def _nombre_local(self, nombre_telegram: Optional[str], task: DownloadTask) -> str:
        """Nombre en disco; usa el caption si el del archivo perdió el episodio.

        Telegram puede entregar el nombre recortado (`…_Episodio.mp4`), igual en todos
        los capítulos, mientras el caption conserva el número.

        Args:
            nombre_telegram: `msg.file.name`, puede ser `None`.
            task: Tarea con el caption y su título limpio.

        Returns:
            Nombre de archivo, con extensión.
        """
        if not nombre_telegram:
            return f"{task.default_name}.mp4"
        original = Path(nombre_telegram)
        if task.caption and task.default_name and self._extract_series_info(original.stem)[2] is None:
            if self._extract_series_info(task.caption)[2] is not None:
                return f"{task.default_name.replace('/', '-')}{original.suffix or '.mp4'}"
        return nombre_telegram

    def _destino_descarga(self, nombre: str) -> Path:
        """Ruta en `UPLOAD_DIR` que no pisa un archivo que espera en `/organize`."""
        destino = UPLOAD_DIR / nombre
        pendientes = {item.path.resolve() for items in self.pending_uploads.values() for item in items}
        return ruta_libre(destino) if destino.resolve() in pendientes else destino

    async def _mensaje_estado(self, task: DownloadTask, msg, texto: str):
        """Mensaje de estado de la descarga: edita el aviso de cola o, si no se puede, responde.

        Así cada archivo deja un solo mensaje en el chat.
        """
        if task.aviso_id:
            try:
                editado = await self.client.edit_message(task.chat_id, task.aviso_id, texto)
                if editado:
                    return editado
            except Exception as e:
                self.logger.warning(f"No se pudo editar el aviso {task.aviso_id}: {e}")
        return await msg.respond(texto)

    async def _process_download_task(self, task: DownloadTask) -> bool:
        try:
            msg = await self.client.get_messages(task.chat_id, ids=task.msg_id)
            if not msg or not msg.file:
                self.logger.error(f"No se pudo recuperar el mensaje {task.msg_id}.")
                return False
        except Exception as e:
            self.logger.error(f"Error buscando mensaje {task.msg_id}: {e}")
            return False

        chat_id_str = str(task.chat_id)
        expected_size = msg.file.size
        nombre = self._nombre_local(msg.file.name, task)
        final_file = self._destino_descarga(nombre)
        # Si el nombre cambió, el archivo existente es de otro mensaje y no se reutiliza.
        ajeno = final_file.name != nombre
        tmp_file = UPLOAD_DIR / f".{final_file.name}.part"

        local_path: Optional[Path] = None

        if not ajeno and final_file.exists() and final_file.stat().st_size == expected_size:
            local_path = final_file
            status_msg = await self._mensaje_estado(
                task, msg, f"ℹ️ El archivo `{final_file.name}` ya se encuentra completo en disco."
            )
        else:
            final_file.unlink(missing_ok=True)
            tmp_file.unlink(missing_ok=True)

            status_msg = await self._mensaje_estado(
                task, msg, f"{EmojiGenerator.gear()} Descargando archivo a disco: `{task.default_name}`..."
            )
            downloaded_tmp = await self._download_file(msg, status_msg, tmp_file, task.default_name)

            if downloaded_tmp and downloaded_tmp.exists() and downloaded_tmp.stat().st_size == expected_size:
                try:
                    downloaded_tmp.rename(final_file)
                    local_path = final_file
                except OSError as e:
                    self.logger.error(f"Error renombrando descarga completa a destino final: {e}")
                    downloaded_tmp.unlink(missing_ok=True)
            else:
                if downloaded_tmp and downloaded_tmp.exists():
                    downloaded_tmp.unlink(missing_ok=True)

        if not (local_path and local_path.exists() and local_path.stat().st_size == expected_size):
            if status_msg:
                await status_msg.edit(f"{EmojiGenerator.error()} Error: El archivo en disco no coincide con el tamaño esperado.")
            return False

        # ========== GUARDAR COLA ANTES DE PROCESAR ==========
        # Descarga verificada: eliminar de la lista y guardar persistencia
        self._mark_msg_processed(task.chat_id, task.msg_id)
        if task in self.download_queue_list:
            self.download_queue_list.remove(task)
        self._save_queue_to_disk()  # Guarda el estado (si queda vacía, solo toca el archivo)
        # ==================================================

        # Intentar auto-organizar (busca en series y anime)
        avisos: List[str] = []
        auto_result = await self._try_auto_organize_series(local_path, task.default_name, avisos, status_msg)
        if auto_result is not None:
            dest_file, matched_folder, season, episode, media_type, papelera = auto_result
            type_label = "Serie" if media_type == "series" else "Anime (serie)"
            reemplazo = f"♻️ **Reemplazó al anterior.** Copia en: `{papelera}`\n" if papelera else ""
            await status_msg.edit(
                f"{EmojiGenerator.check_mark()} **Auto-organizado automáticamente**\n\n"
                f"📺 **Serie detectada:** `{matched_folder}` ({type_label}, coincidencia de nombre)\n"
                f"🔢 **Episodio:** `S{season:02d}E{episode:02d}`\n"
                f"📂 **Destino:** `{dest_file}`\n"
                f"{reemplazo}"
                f"📌 Agregado a la cola de compresión y subtítulos."
            )
            return True

        async with self.pending_lock:
            current_queue = self.pending_uploads.setdefault(chat_id_str, deque())
            if not any(item.path == local_path for item in current_queue):
                current_queue.append(PendingItem(path=local_path, parsed_title=task.default_name))
            self._save_pending_uploads()

        await status_msg.edit(
            f"{EmojiGenerator.check_mark()} **Guardado en disco:** `{local_path.name}`\n"
            f"📌 **Nombre parseado:** `{task.default_name}`\n"
            + "".join(f"⚠️ {aviso}\n" for aviso in avisos)
            + "\nUsa el comando /organize para clasificarlo."
        )
        return True

    async def _auto_reemplazar(
        self, local_path: Path, existentes: List[Path], datos: tuple, avisos: Optional[List[str]], status_msg
    ) -> Optional[tuple]:
        """Reemplaza el episodio existente solo si el nuevo cumple mejor las reglas.

        Args:
            local_path: Video recibido.
            existentes: Videos del mismo episodio.
            datos: `(carpeta, temporada, episodio, tipo)`.
            avisos: Recibe el motivo si el archivo debe pasar por `/organize`.
            status_msg: Mensaje de estado de Telegram, si hay.

        Returns:
            El resultado de `_try_auto_organize_series` o `None` si no se reemplazó.
        """
        matched_folder, season, episode, media_type = datos
        if status_msg:
            try:
                await status_msg.edit(f"📁 `{local_path.name}`\n\n🔎 El episodio ya existe. Detectando idioma del audio...")
            except Exception as e:
                self.logger.warning(f"No se pudo actualizar el estado: {e}")

        decision = await asyncio.to_thread(evaluar, local_path, existentes, media_type == "anime_series")
        if decision.accion != "reemplazar":
            if avisos is not None:
                avisos.append(decision.motivo)
            self.logger.info(f"No se reemplaza '{local_path.name}': {decision.motivo}")
            return None

        dest_file, papelera = await asyncio.to_thread(
            reemplazar_video, local_path, decision.existente, self.media_dir
        )
        add_pending(str(dest_file))
        guardar_idiomas(dest_file, decision.idiomas)
        self.logger.info(f"Reemplazado '{dest_file}'; anterior en '{papelera}'. {decision.motivo}")
        return dest_file, matched_folder, season, episode, media_type, papelera

    async def _try_auto_organize_series(
        self, local_path: Path, default_name: str, avisos: Optional[List[str]] = None, status_msg=None
    ) -> Optional[tuple]:
        """
        Evalúa si el archivo recién descargado corresponde inequívocamente a
        un episodio de una serie ya existente en `media/series/` o `media/anime/`,
        y de ser así lo mueve automáticamente sin pasar por el flujo interactivo.

        Devuelve `(dest_file, matched_folder, season, episode, media_type, papelera)`
        si se movió automáticamente (`papelera` es el video reemplazado, si hubo
        uno), o `None` si el archivo debe dejarse en la cola de
        `/organize` para clasificación manual.
        """
        try:
            clean_title, season, episode = self._extract_series_info(default_name)
            if season is None or episode is None:
                return None  # No coincide con un patrón reconocible de serie

            # Buscar en ambas raíces: series y anime
            possible_roots = [
                (self.media_dir / "series", "series"),
                (self.media_dir / "anime", "anime_series"),
            ]

            for root, media_type in possible_roots:
                if not root.exists():
                    continue
                existing_folders = [f.name for f in root.iterdir() if f.is_dir()]
                if not existing_folders:
                    continue

                query = clean_title.strip().lower()
                scored = [
                    (folder, difflib.SequenceMatcher(None, query, folder.strip().lower()).ratio())
                    for folder in existing_folders
                ]
                strong_matches = [(folder, ratio) for folder, ratio in scored if ratio >= 0.80]

                if len(strong_matches) == 1:
                    matched_folder, ratio = strong_matches[0]
                    # Determinar la raíz correcta para este tipo
                    dest_base = self._get_base_folder(media_type)
                    dest_dir = dest_base / matched_folder / f"Season {season}"
                    existentes = buscar_episodio(dest_dir, season, episode)
                    if existentes:
                        return await self._auto_reemplazar(
                            local_path, existentes, (matched_folder, season, episode, media_type), avisos, status_msg
                        )

                    ext = local_path.suffix if local_path.suffix else ".mkv"
                    clean_name = f"{matched_folder} - S{season:02d}E{episode:02d}{ext}"
                    dest_dir.mkdir(parents=True, exist_ok=True)
                    dest_file = dest_dir / clean_name

                    if dest_file.exists():
                        self.logger.warning(
                            f"Auto-organización cancelada, ya existe '{dest_file}'; se deja para clasificación manual."
                        )
                        return None

                    shutil.move(str(local_path), str(dest_file))
                    add_pending(str(dest_file))

                    self.logger.info(
                        f"Auto-organizado '{local_path.name}' -> '{dest_file}' "
                        f"(similitud {ratio:.0%} con carpeta existente '{matched_folder}' en {root})."
                    )
                    return dest_file, matched_folder, season, episode, media_type, None

            # Si hay más de una coincidencia fuerte en diferentes raíces, no se auto-organiza
            # (sería ambiguo) - se deja para clasificación manual.
            self.logger.info(f"Auto-organización no concluyente para '{clean_title}', se deja para manual.")
            return None

        except PermissionError as e:
            self.logger.warning(
                f"Auto-organización sin permisos ({e}); se deja para /organize. "
                f"Revisa el propietario de la carpeta destino (debe ser uid {os.getuid()})."
            )
            return None
        except Exception as e:
            self.logger.error(f"Error en auto-organización de serie: {e}\n{traceback.format_exc()}")
            return None

    async def _handle_message(self, event):
        chat_id = event.chat_id
        chat_id_str = str(chat_id)

        if chat_id != self.allowed_chat_id:
            return

        text = event.message.text.strip() if event.message.text else ""

        # Enrutador de comandos
        if text.startswith('/'):
            cmd = text.split()[0].lower()
            if cmd in ["/start", "/ayuda", "/help"]:
                await self._cmd_help(event)
            elif cmd == "/status":
                await self._cmd_status(event)
            elif cmd in ["/organize", "/pending_files", "/recibidos", "/retry_organize"]:
                await self._cmd_organize(event, chat_id_str)
            elif cmd in ["/pendientes", "/cola"]:
                await self._cmd_pendientes(event)
            elif cmd == "/completados":
                await self._cmd_completados(event)
            elif cmd == "/errores":
                await self._cmd_errores(event)
            elif cmd == "/subtitulos":
                await self._cmd_subtitulos(event)
            elif cmd in ["/disco", "/espacio"]:
                await self._cmd_disco(event)
            elif cmd == "/cancel":
                self._clean_session(chat_id_str)
                await self._release_processing(chat_id_str)
                await event.respond(f"{EmojiGenerator.check_mark()} Sesión o tarea actual cancelada.")
            else:
                await event.respond(f"{EmojiGenerator.warning()} Comando no reconocido. Usa /ayuda para ver los comandos válidos.")
            return

        # Recepción de archivos multimedia
        if event.message.media:
            if self._is_known_msg(chat_id, event.message.id):
                self.logger.info(f"Mensaje {event.message.id} ya descargado o en cola; se ignora.")
                return

            caption_text = event.message.message.strip() if event.message.message else ""
            file_name = event.message.file.name if event.message.file and event.message.file.name else ""

            if caption_text:
                raw_default = caption_text
            elif file_name and not file_name.startswith("document_"):
                raw_default = Path(file_name).stem
            else:
                raw_default = "video_sin_nombre"

            default_title = self._clean_title_string(raw_default)

            task = DownloadTask(
                chat_id=chat_id,
                msg_id=event.message.id,
                default_name=default_title,
                caption=caption_text
            )

            self.download_queue_list.append(task)
            self._save_queue_to_disk()
            await self.download_queue.put(task)

            queue_pos = self.download_queue.qsize()

            if queue_pos > 1 or self.current_task is not None:
                aviso = await event.respond(
                    f"📥 **Archivo en cola de descarga:** `{default_title}`\n"
                    f"📌 Posición en la fila: #{queue_pos + (1 if self.current_task else 0)}"
                )
            else:
                aviso = await event.respond(f"⏳ Archivo recibido: `{default_title}`. Preparando descarga...")
            # Si el worker ya tomó la tarea, responde con un mensaje propio; no pasa nada.
            task.aviso_id = getattr(aviso, "id", None)
            self._save_queue_to_disk()
            return

        # Entrada de texto en flujos interactivos
        if chat_id_str in self.sessions:
            session = self.sessions[chat_id_str]

            if session.step == "editando_titulo":
                await self._titulo_manual(event, chat_id_str, session, text)

            elif session.step == "waiting_title":
                session.raw_title = self._clean_title_string(text.strip())
                try:
                    await event.delete()
                except Exception:
                    pass
                await self._show_folder_confirmation(chat_id, session)

            elif session.step == "waiting_season_episode":
                leido = self._leer_temporada_episodio(text, session.season)
                if leido:
                    session.season, session.episode = leido
                    try:
                        await event.delete()
                    except Exception:
                        pass
                    await self._show_final_summary(chat_id, session)
                else:
                    await event.respond(f"{EmojiGenerator.warning()} Ingrese temporada y episodio (ejemplo: `1 5` o `S01E05`):")

    # ------------------------------------------------------------------
    # Comandos Informativos
    # ------------------------------------------------------------------

    async def _cmd_help(self, event):
        dl_queue_size = self.download_queue.qsize()
        rec_files = len(await self._pending_items_for_chat(str(event.chat_id)))

        msg = (
            f"{EmojiGenerator.rocket()} **MediaJelly Telegram Bot**\n\n"
            + "".join(f"• /{c} - {d}\n" for c, d in MENU if c != "ayuda") + "\n"
            f"📥 **Cola de descargas (Telegram):** {dl_queue_size}\n"
            f"📂 **Archivos recibidos por organizar:** {rec_files}"
        )
        await event.respond(msg)

    async def _cmd_status(self, event):
        dl_queue_size = self.download_queue.qsize() + (1 if self.current_task else 0)
        rec_files = len(await self._pending_items_for_chat(str(event.chat_id)))

        num_pending = len(get_pending_files())
        num_completed = len(get_all_completed_files())
        num_errors = len(self._get_error_records())

        media_usage = shutil.disk_usage(self.media_dir)
        free_media_gb = media_usage.free / (1024 ** 3)

        msg = (
            f"📊 **Estado Actual del Sistema MediaJelly**\n\n"
            f"📥 **Descargas de Telegram:** {dl_queue_size} en cola\n"
            f"📂 **Archivos por clasificar (/organize):** {rec_files}\n"
            f"⚙️ **Compresión pendiente (DB):** {num_pending} archivos\n"
            f"✅ **Compresión completada:** {num_completed} archivos\n"
            f"❌ **Archivos con error:** {num_errors}\n\n"
            f"💾 **Espacio disponible en `/media`:** {free_media_gb:.2f} GB"
        )
        await event.respond(msg)

    async def _cmd_pendientes(self, event):
        pending_files = get_pending_files()
        if not pending_files:
            await event.respond(f"{EmojiGenerator.check_mark()} No hay archivos pendientes en la cola de compresión de la Base de Datos.")
            return

        lines = [f"⚙️ **Archivos pendientes de compresión ({len(pending_files)}):**\n"]
        for idx, file_path in enumerate(pending_files[:MAX_LIST_ITEMS], 1):
            name = file_path.name
            lines.append(f"{idx}. `{name}`")

        await event.respond("\n".join(lines))

    async def _cmd_completados(self, event):
        completed_files = get_all_completed_files()
        total = len(completed_files)
        recent_files = completed_files[-5:]

        lines = [f"✅ **Total de archivos comprimidos:** {total}\n"]
        if recent_files:
            lines.append("**Últimos procesados:**")
            for file_path in reversed(recent_files):
                name = file_path.name
                lines.append(f"• `{name}`")

        await event.respond("\n".join(lines))

    async def _cmd_errores(self, event):
        error_records = self._get_error_records()
        if not error_records:
            await event.respond(f"{EmojiGenerator.check_mark()} No se registraron errores de compresión en la Base de Datos.")
            return

        lines = [f"❌ **Errores registrados ({len(error_records)}):**\n"]
        for record in reversed(error_records[-MAX_ERROR_ITEMS:]):
            name = Path(record["path"]).name
            err = record["reason"][:300]
            lines.append(f"• `{name}`\n  ⚠️ _{err}_")

        await event.respond("\n".join(lines))

    # ============================================================
    # MODIFICACIÓN: _cmd_subtitulos (usa load_progress)
    # ============================================================
    async def _cmd_subtitulos(self, event):
        progress = load_progress()
        subtitle_status = progress.get("subtitle_translation", {})
        if not subtitle_status:
            await event.respond(f"{EmojiGenerator.check_mark()} Todos los subtítulos están procesados o al día.")
            return

        lines = ["🗣️ **Estado de Subtítulos:**\n"]
        items = subtitle_status.get("files", {})
        if not items:
            await event.respond(f"{EmojiGenerator.check_mark()} Todos los subtítulos están procesados o al día.")
            return

        for file_path, status in list(items.items())[:10]:
            name = Path(file_path).name
            lines.append(f"• `{name}` ➔ `{status}`")

        await event.respond("\n".join(lines))

    async def _cmd_disco(self, event):
        await event.respond(self._texto_disco())

    def _texto_disco(self) -> str:
        """Espacio de `/media` y `/tmp`; si están en el mismo disco se muestran una sola vez."""
        media_u = shutil.disk_usage(self.media_dir)
        texto = "💾 **Espacio en Disco Servidor**\n\n"
        if os.stat(self.media_dir).st_dev == os.stat(self.tmp_dir).st_dev:
            return texto + (
                "📁 **`/media` y `/tmp` (mismo disco):**\n"
                f"• Libre: {media_u.free / (1024**3):.2f} GB\n"
                f"• Total: {media_u.total / (1024**3):.2f} GB"
            )
        tmp_u = shutil.disk_usage(self.tmp_dir)
        return texto + (
            f"📁 **`/media` (Biblioteca final):**\n"
            f"• Libre: {media_u.free / (1024**3):.2f} GB\n"
            f"• Total: {media_u.total / (1024**3):.2f} GB\n\n"
            f"📂 **`/tmp` (Descargas temporales):**\n"
            f"• Libre: {tmp_u.free / (1024**3):.2f} GB\n"
            f"• Total: {tmp_u.total / (1024**3):.2f} GB"
        )

    # ------------------------------------------------------------------
    # Flujo Interactivo (/organize)
    # ------------------------------------------------------------------

    @staticmethod
    def _id_archivo(ruta: Path) -> str:
        """Id corto y estable de un archivo pendiente: Telegram limita los botones a 64 bytes."""
        return hashlib.sha1(str(ruta).encode("utf-8")).hexdigest()[:8]

    @staticmethod
    def _recortar(texto: str, largo: int) -> str:
        return texto if len(texto) <= largo else texto[: largo - 1] + "…"

    async def _buscar_pendiente(self, chat_id: str, ident: str) -> Optional[PendingItem]:
        async with self.pending_lock:
            for item in self.pending_uploads.get(chat_id, ()):
                if self._id_archivo(item.path) == ident:
                    return item
        return None

    def _quitar_de_cola(self, chat_id: str, ruta: Path) -> bool:
        """Quita `ruta` de la cola y guarda el JSON. Se llama con `pending_lock` tomado.

        Returns:
            True si estaba en la cola.
        """
        items = self.pending_uploads.get(chat_id)
        if not items:
            return False
        restantes = deque(item for item in items if item.path != ruta)
        if len(restantes) == len(items):
            return False
        if restantes:
            self.pending_uploads[chat_id] = restantes
        else:
            self.pending_uploads.pop(chat_id, None)
        self._save_pending_uploads()
        return True

    async def _vista_lista(self, chat_id: str, pagina: int = 0, aviso: str = "") -> tuple:
        """Texto y botones de la lista de archivos por organizar.

        Args:
            chat_id: Chat de la cola.
            pagina: Página a mostrar; se ajusta si queda fuera de rango.
            aviso: Resultado de la acción anterior, va arriba de la lista.

        Returns:
            `(texto, botones)`; `botones` es None si la lista está vacía.
        """
        items = await self._pending_items_for_chat(chat_id)
        encabezado = f"{aviso}\n\n" if aviso else ""
        if not items:
            return f"{encabezado}{EmojiGenerator.check_mark()} No hay archivos por organizar.", None

        paginas = (len(items) - 1) // POR_PAGINA + 1
        pagina = min(max(pagina, 0), paginas - 1)
        inicio = pagina * POR_PAGINA
        titulo = f"📋 **Archivos por organizar ({len(items)})**"
        if paginas > 1:
            titulo += f" · página {pagina + 1}/{paginas}"
        lineas = [encabezado + titulo]
        botones = []
        for numero, item in enumerate(items[inicio:inicio + POR_PAGINA], inicio + 1):
            lineas.append(f"{numero}. `{item.path.name}`\n   🏷️ {item.parsed_title}")
            etiqueta = self._recortar(f"{numero}. {item.parsed_title or item.path.stem}", 60)
            botones.append([Button.inline(etiqueta, f"arch:{self._id_archivo(item.path)}".encode())])
        navegacion = []
        if pagina > 0:
            navegacion.append(Button.inline("◀️ Anterior", f"lst:{pagina - 1}".encode()))
        if pagina < paginas - 1:
            navegacion.append(Button.inline("Siguiente ▶️", f"lst:{pagina + 1}".encode()))
        if navegacion:
            botones.append(navegacion)
        lineas.append("\nElige un archivo para organizarlo, cambiar su título o eliminarlo.")
        return "\n".join(lineas), botones

    def _vista_ficha(self, item: PendingItem, aviso: str = "") -> tuple:
        """Texto y botones de un archivo de la lista."""
        ident = self._id_archivo(item.path)
        try:
            tamano = f"{item.path.stat().st_size / 1048576:.0f} MB"
        except OSError:
            tamano = "no está en disco"
        texto = (
            (f"{aviso}\n\n" if aviso else "")
            + f"📁 **Archivo:** `{item.path.name}`\n"
            + f"💾 **Tamaño:** {tamano}\n"
            + f"🏷️ **Título sugerido:** `{item.parsed_title}`"
        )
        botones = [
            [Button.inline("▶️ Organizar", f"org:{ident}".encode())],
            [
                Button.inline("🔄 Volver a parsear", f"rep:{ident}".encode()),
                Button.inline("✏️ Escribir título", f"tit:{ident}".encode()),
            ],
            [Button.inline("🗑️ Eliminar", f"del:{ident}".encode())],
            [Button.inline("↩️ Lista", b"lst:0")],
        ]
        return texto, botones

    async def _cmd_organize(self, event, chat_id: str) -> None:
        """Abre la lista de /organize y desactiva la anterior.

        Dos listas con botones vivos mezclaban la misma sesión en mensajes distintos.
        """
        if self._moviendo(chat_id):
            await event.respond("⏳ Hay un archivo moviéndose en la lista anterior; espera a que termine.")
            return
        anterior = self.listas_activas.pop(chat_id, None)
        if anterior:
            self._clean_session(chat_id)
            await self._release_processing(chat_id)
            try:
                await self.client.edit_message(
                    int(chat_id), anterior, "📋 Lista reemplazada por una más reciente.", buttons=None
                )
            except Exception as e:
                self.logger.info(f"No se pudo desactivar la lista {anterior}: {e}")
        texto, botones = await self._vista_lista(chat_id)
        nuevo = await event.respond(texto, buttons=botones)
        if botones and getattr(nuevo, "id", None):
            self.listas_activas[chat_id] = nuevo.id

    def _lista_vieja(self, chat_id: str, message_id: Optional[int]) -> bool:
        """True si el botón pulsado es de una lista /organize ya reemplazada."""
        activa = self.listas_activas.get(chat_id)
        return bool(activa and message_id and message_id != activa)

    def _moviendo(self, chat_id: str) -> bool:
        sesion = self.sessions.get(chat_id)
        return bool(sesion and sesion.step == "moviendo")

    async def _callback_lista(self, event, chat_id: str, data: str) -> None:
        """Acciones de la lista de /organize: ver, volver a parsear, renombrar, eliminar u organizar."""
        accion, _, valor = data.partition(":")
        sesion = self.sessions.get(chat_id)
        if sesion and sesion.step == "editando_titulo":
            self._clean_session(chat_id)

        if accion == "lst":
            texto, botones = await self._vista_lista(chat_id, int(valor) if valor.isdigit() else 0)
            await event.edit(texto, buttons=botones)
            return

        item = await self._buscar_pendiente(chat_id, valor)
        if item is None:
            texto, botones = await self._vista_lista(chat_id, aviso="⚠️ Ese archivo ya no está en la lista.")
            await event.edit(texto, buttons=botones)
            return

        if accion == "org":
            await self._start_organize(event, chat_id, item)
            return
        if accion == "tit":
            self.sessions[chat_id] = UserSession(
                file_path=item.path, step="editando_titulo", msg_id=event.message_id
            )
            await event.edit(
                f"✏️ Escribe el título de `{item.path.name}`.\n"
                "Si es un episodio, incluye la temporada y el episodio (`S02E10`) y se organiza solo.",
                buttons=[[Button.inline("↩️ Volver", f"arch:{valor}".encode())]],
            )
            return

        texto, botones = self._vista_ficha(item)
        if accion == "rep":
            async with self.pending_lock:
                item.parsed_title = self._clean_title_string(item.path.stem)
                self._save_pending_uploads()
            texto, botones = self._vista_ficha(item, "🔄 Título recalculado desde el nombre del archivo.")
        elif accion == "del":
            texto = (
                f"🗑️ ¿Borrar `{item.path.name}` del disco?\n"
                "El mensaje sigue en Telegram por si lo quieres reenviar."
            )
            botones = [
                [Button.inline("⚠️ Sí, borrar", f"delok:{valor}".encode())],
                [Button.inline("↩️ Volver", f"arch:{valor}".encode())],
            ]
        elif accion == "delok":
            if self._moviendo(chat_id) and sesion and sesion.file_path == item.path:
                texto, botones = self._vista_ficha(item, "⏳ Ese archivo se está moviendo; no se puede borrar ahora.")
            else:
                async with self.pending_lock:
                    self._quitar_de_cola(chat_id, item.path)
                item.path.unlink(missing_ok=True)
                self.logger.info(f"Archivo recibido eliminado desde /organize: {item.path.name}")
                texto, botones = await self._vista_lista(chat_id, aviso=f"🗑️ Eliminado `{item.path.name}`.")
        await event.edit(texto, buttons=botones)

    async def _titulo_manual(self, event, chat_id: str, session: UserSession, texto: str) -> None:
        """Guarda el título escrito; si trae temporada y episodio, intenta organizarlo solo."""
        try:
            await event.delete()
        except Exception:
            pass
        titulo = self._clean_title_string(texto.strip())
        async with self.pending_lock:
            item = next((i for i in self.pending_uploads.get(chat_id, ()) if i.path == session.file_path), None)
            if item:
                item.parsed_title = titulo
                self._save_pending_uploads()
        chat = int(chat_id)
        if item is None:
            texto_lista, botones = await self._vista_lista(chat_id, aviso="⚠️ Ese archivo ya no está en la lista.")
            await self._update_session_message(chat, texto_lista, botones)
            self._clean_session(chat_id)
            return

        aviso = "✏️ Título guardado."
        _, temporada, episodio = self._extract_series_info(titulo)
        if temporada is not None and episodio is not None:
            session.step = "moviendo"
            await self._update_session_message(chat, f"🔎 Buscando la serie de `{titulo}`...")
            avisos: List[str] = []
            resultado = await self._try_auto_organize_series(item.path, titulo, avisos)
            if resultado:
                async with self.pending_lock:
                    self._quitar_de_cola(chat_id, item.path)
                texto_lista, botones = await self._vista_lista(
                    chat_id, aviso=f"{EmojiGenerator.success()} Organizado en `{resultado[0]}`."
                )
                await self._update_session_message(chat, texto_lista, botones)
                self._clean_session(chat_id)
                return
            motivo = avisos[-1] if avisos else "no hay una carpeta de serie que coincida"
            aviso = f"✏️ Título guardado, pero no se organizó solo: {motivo}. Usa ▶️ Organizar."
        texto_ficha, botones = self._vista_ficha(item, aviso)
        await self._update_session_message(chat, texto_ficha, botones)
        self._clean_session(chat_id)

    async def _start_organize(self, event, chat_id_str: str, item: PendingItem) -> None:
        """Empieza a clasificar `item` en el mismo mensaje de la lista."""
        if self._moviendo(chat_id_str):
            texto, botones = self._vista_ficha(item, "⏳ Hay un archivo moviéndose; espera a que termine.")
            await event.edit(texto, buttons=botones)
            return
        if not item.path.exists():
            async with self.pending_lock:
                self._quitar_de_cola(chat_id_str, item.path)
            texto, botones = await self._vista_lista(
                chat_id_str, aviso=f"{EmojiGenerator.error()} `{item.path.name}` ya no está en disco; lo quité."
            )
            await event.edit(texto, buttons=botones)
            return

        async with self.pending_lock:
            self.processing_chats.add(chat_id_str)
        self.sessions[chat_id_str] = UserSession(
            file_path=item.path, raw_title=item.parsed_title, step="waiting_type", msg_id=event.message_id
        )
        await event.edit(
            f"📁 **Archivo:** `{item.path.name}`\n"
            f"📌 **Título sugerido:** `{item.parsed_title}`\n\n"
            "¿Qué tipo de contenido es?",
            buttons=[
                [Button.inline("🎬 Película", b"type_movie")],
                [Button.inline("📺 Serie", b"type_series")],
                [Button.inline("❌ Cancelar", b"cancel")],
            ],
        )

    async def _show_folder_confirmation(self, chat_id: int, session: UserSession):
        matches = self._find_matching_folders(session.media_type, session.raw_title)
        buttons = []

        # Obtener la ruta base para mostrar en el mensaje
        base_path = self._get_base_folder(session.media_type)

        session.pending_matches = matches

        if matches:
            text = (
                f"{self._cabecera(session)}"
                f"🔎 **Confirmación de Carpeta**\n\n"
                f"Tipo: `{session.media_type}`\n"
                f"Nombre sugerido: `{session.raw_title}`\n"
                f"Encontramos coincidencias en `{base_path}`. ¿A cuál corresponde?"
            )
            for index, match_name in enumerate(matches):
                cb_data = f"use_exist_{index}".encode('utf-8')
                buttons.append([Button.inline(f"📂 Usar: {match_name}", cb_data)])

            buttons.append([Button.inline(f"🆕 Crear nueva carpeta: \"{session.raw_title}\"", b"use_new")])
        else:
            text = (
                f"{self._cabecera(session)}"
                f"📁 **Confirmación de Carpeta**\n\n"
                f"Tipo: `{session.media_type}`\n"
                f"Se creará la siguiente carpeta:\n"
                f"📂 `{base_path / session.raw_title}/`\n\n"
                f"¿Es correcto o deseas cambiar el nombre?"
            )
            buttons.append([Button.inline(f"✅ Sí, crear/usar \"{session.raw_title}\"", b"use_new")])

        buttons.append([Button.inline("✏️ Corregir / Cambiar nombre", b"edit_title")])
        buttons.append([Button.inline("❌ Cancelar este archivo", b"cancel")])

        session.step = "confirming_folder"
        await self._update_session_message(chat_id, text, buttons=buttons)

    async def _show_final_summary(self, chat_id: int, session: UserSession):
        session.step = "final_confirm"

        base_path = self._get_base_folder(session.media_type)
        folder_path = base_path / session.selected_folder

        if session.media_type in ("series", "anime_series") and session.season:
            folder_path = folder_path / f"Season {session.season}"

        file_info = f"📂 **Destino:** `{folder_path}`\n"

        if session.media_type in ("series", "anime_series"):
            file_info += f"🔢 **Episodio:** Temporada {session.season}, Episodio {session.episode} (`S{session.season:02d}E{session.episode:02d}`)\n"

        file_info += f"📄 **Archivo original:** `{session.file_path.name}`\n"

        text = f"📋 **Resumen Final de Organización:**\n\n{file_info}\n¿Mover y agregar a la cola de compresión?"

        buttons = [
            [Button.inline("🚀 Confirmar y Mover", b"confirm_move")],
            [Button.inline("✏️ Cambiar Nombre/Carpeta", b"edit_title")],
            [Button.inline("❌ Cancelar este archivo", b"cancel")]
        ]
        await self._update_session_message(chat_id, text, buttons=buttons)

    async def _safe_answer(self, event, *args, **kwargs) -> None:
        # Si el usuario pulsa un botón y el bot tarda (o estaba caído), Telegram
        # invalida el query_id; no es un error real.
        try:
            await event.answer(*args, **kwargs)
        except QueryIdInvalidError:
            pass
        except Exception as e:
            self.logger.warning(f"No se pudo responder al callback: {e}")

    async def _handle_callback(self, event):
        chat_id_str = str(event.chat_id)
        data = event.data.decode('utf-8')

        if self._lista_vieja(chat_id_str, getattr(event, "message_id", None)):
            await self._safe_answer(event, "Esta lista ya no está activa; usa la más reciente.", alert=True)
            return

        if data.partition(":")[0] in ACCIONES_LISTA:
            await self._safe_answer(event)
            await self._callback_lista(event, chat_id_str, data)
            return

        session = self.sessions.get(chat_id_str)
        if not session and data != "cancel":
            await self._safe_answer(event, "Sesión expirada o no encontrada.", alert=True)
            return
        # Responder de inmediato: así event.edit() no lanza su propio answer()
        # en segundo plano (origen de los "Task exception was never retrieved").
        await self._safe_answer(event)

        if data == "cancel":
            self._clean_session(chat_id_str)
            await self._release_processing(chat_id_str)
            texto, botones = await self._vista_lista(chat_id_str, aviso="↩️ Archivo omitido; sigue en la lista.")
            await event.edit(texto, buttons=botones)
            return

        # Paso 1: elección de tipo base (película o serie)
        if data in ("type_movie", "type_series"):
            session.base_type = "movie" if data == "type_movie" else "series"
            session.step = "waiting_subtype"

            # Mostrar botones para elegir normal o anime
            if session.base_type == "movie":
                buttons = [
                    [Button.inline("🎞️ Película normal", b"sub_movie_normal")],
                    [Button.inline("🌸 Anime (película)", b"sub_movie_anime")],
                    [Button.inline("❌ Cancelar", b"cancel")]
                ]
                await event.edit(f"{self._cabecera(session)}¿Es una película normal o de anime?", buttons=buttons)
            else:  # series
                buttons = [
                    [Button.inline("📺 Serie normal", b"sub_series_normal")],
                    [Button.inline("🌸 Anime (serie)", b"sub_series_anime")],
                    [Button.inline("❌ Cancelar", b"cancel")]
                ]
                await event.edit(f"{self._cabecera(session)}¿Es una serie normal o de anime?", buttons=buttons)

        # Paso 2: elección de subtipo (normal o anime)
        elif data in ("sub_movie_normal", "sub_movie_anime", "sub_series_normal", "sub_series_anime"):
            if data == "sub_movie_normal":
                session.media_type = "movie"
            elif data == "sub_movie_anime":
                session.media_type = "anime_movie"
            elif data == "sub_series_normal":
                session.media_type = "series"
            elif data == "sub_series_anime":
                session.media_type = "anime_series"

            # Si ya tenemos título, parsear información de serie si corresponde
            if session.raw_title:
                if session.media_type in ("series", "anime_series"):
                    clean_title, season, episode = self._extract_series_info(session.raw_title)
                    session.raw_title = clean_title
                    if season is not None:
                        session.season = season
                    if season is not None and episode is not None:
                        session.episode = episode

                await self._show_folder_confirmation(event.chat_id, session)
            else:
                session.step = "waiting_title"
                prompt = "🎬 Escribe el TÍTULO de la película:" if session.media_type in ("movie", "anime_movie") else "📺 Escribe el NOMBRE de la serie:"
                await event.edit(self._cabecera(session) + prompt)

        # Selección de carpeta existente o nueva
        elif data.startswith("use_exist_") or data == "use_new":
            if data == "use_new":
                selected_folder = session.raw_title
            else:
                index = int(data[len("use_exist_"):])
                selected_folder = session.pending_matches[index]
            session.selected_folder = selected_folder

            if session.media_type in ("movie", "anime_movie"):
                await self._show_final_summary(event.chat_id, session)
            else:  # series o anime_series
                if session.season is not None and session.episode is not None:
                    await self._show_final_summary(event.chat_id, session)
                else:
                    session.step = "waiting_season_episode"
                    sugerencia = f"🔢 **Temporada detectada:** `{session.season}`\n" if session.season else ""
                    await event.edit(
                        f"{self._cabecera(session)}"
                        f"📂 **Carpeta seleccionada:** `{selected_folder}`\n{sugerencia}\n"
                        f"Por favor ingresa la **Temporada y Episodio** (ej. `1 5` o `S01E05`):"
                    )

        elif data == "edit_title":
            session.step = "waiting_title"
            prompt = "✏️ Escribe nuevamente el nombre o título correcto:"
            await event.edit(self._cabecera(session) + prompt)

        elif data == "confirm_move" and session.step == "final_confirm":
            session.step = "moviendo"  # un doble toque no repite el movimiento
            await self._finalize_move(event, session, chat_id_str)

        elif data in ("reemp_si", "reemp_ambos") and session.step == "confirmando_reemplazo":
            decision = session.decision
            permitido = decision and (
                decision.puede_reemplazar if data == "reemp_si" else decision.puede_conservar_ambos
            )
            if permitido:
                session.step = "moviendo"  # un doble toque no repite el movimiento
                await self._finalize_move(
                    event, session, chat_id_str, "reemplazar" if data == "reemp_si" else "ambos"
                )

    async def _preguntar_reemplazo(self, event, session: UserSession, decision: Decision) -> None:
        """Muestra por qué no se reemplazó solo y las opciones que son seguras."""
        session.decision = decision
        session.step = "confirmando_reemplazo"
        buttons = []
        if decision.puede_reemplazar:
            buttons.append([Button.inline("♻️ Reemplazar", b"reemp_si")])
        if decision.puede_conservar_ambos:
            buttons.append([Button.inline("📂 Conservar ambos", b"reemp_ambos")])
        buttons.append([Button.inline("❌ Cancelar", b"cancel")])
        nuevo = f"\n📥 **Nuevo:** `{session.file_path.name}`" if session.file_path else ""
        existente = f"\n📄 **Existente:** `{decision.existente.name}`" if decision.existente else ""
        await event.edit(
            f"{EmojiGenerator.warning()} **Este episodio ya existe**{nuevo}{existente}\n\n{decision.motivo}",
            buttons=buttons,
        )

    async def _finalize_move(
        self, event, session: UserSession, chat_id_str: str, opcion: Optional[str] = None
    ):
        """Mueve el archivo a la biblioteca.

        Args:
            event: Callback de Telegram.
            session: Sesión de `/organize`.
            chat_id_str: Chat de la sesión.
            opcion: `reemplazar` o `ambos` cuando el usuario ya respondió la pregunta.
        """
        src = session.file_path
        if not src or not src.exists():
            self._clean_session(chat_id_str)
            await self._release_processing(chat_id_str)
            if src:
                async with self.pending_lock:
                    self._quitar_de_cola(chat_id_str, src)
            texto, botones = await self._vista_lista(
                chat_id_str, aviso=f"{EmojiGenerator.error()} El archivo origen ya no existe."
            )
            await event.edit(texto, buttons=botones)
            return

        try:
            dest_base = self._get_base_folder(session.media_type)
            dest_dir = dest_base / session.selected_folder
            ext = src.suffix if src.suffix else ".mkv"

            # Construir nombre según el tipo
            if session.media_type in ("series", "anime_series"):
                if session.season:
                    dest_dir = dest_dir / f"Season {session.season}"
                clean_name = f"{session.selected_folder} - S{session.season:02d}E{session.episode:02d}{ext}"
            else:  # movie o anime_movie
                clean_name = f"{session.selected_folder}{ext}"

            dest_dir.mkdir(parents=True, exist_ok=True)
            dest_file = dest_dir / clean_name

            decision = session.decision if opcion else None
            if opcion is None and session.media_type in ("series", "anime_series"):
                existentes = buscar_episodio(dest_dir, session.season, session.episode)
                if existentes:
                    await event.edit(f"{self._cabecera(session)}🔎 El episodio ya existe. Detectando idioma del audio...")
                    decision = await asyncio.to_thread(
                        evaluar, src, existentes, session.media_type == "anime_series"
                    )
                    if decision.accion != "reemplazar":
                        await self._preguntar_reemplazo(event, session, decision)
                        return
            reemplazar = opcion == "reemplazar" or (decision is not None and decision.accion == "reemplazar")
            if opcion == "ambos":
                dest_file = ruta_libre(dest_file)

            if not reemplazar and dest_file.exists():
                self._clean_session(chat_id_str)
                await self._release_processing(chat_id_str)
                texto, botones = await self._vista_lista(
                    chat_id_str,
                    aviso=f"{EmojiGenerator.warning()} Ya existe `{dest_file.name}` en el destino; no se movió.",
                )
                await event.edit(texto, buttons=botones)
                return

            papelera = None
            async with self.pending_lock:
                if not any(item.path == src for item in self.pending_uploads.get(chat_id_str, ())):
                    raise RuntimeError("El archivo ya no está en la lista de pendientes")

                if reemplazar:
                    dest_file, papelera = await asyncio.to_thread(
                        reemplazar_video, src, decision.existente, self.media_dir
                    )
                else:
                    shutil.move(str(src), str(dest_file))
                self._quitar_de_cola(chat_id_str, src)

            add_pending(str(dest_file))
            if decision:
                guardar_idiomas(dest_file, decision.idiomas)
            self._clean_session(chat_id_str)
            await self._release_processing(chat_id_str)

            copia = f"\n♻️ Reemplazó al anterior. Copia en: `{papelera}`" if papelera else ""
            texto, botones = await self._vista_lista(
                chat_id_str, aviso=f"{EmojiGenerator.success()} Organizado en `{dest_file}`.{copia}"
            )
            await event.edit(texto, buttons=botones)
        except PermissionError as e:
            blocked = Path(e.filename) if e.filename else None
            self.logger.error(f"Sin permisos moviendo archivo: {e}")
            self._clean_session(chat_id_str)
            await self._release_processing(chat_id_str)
            await event.edit(
                f"{EmojiGenerator.error()} **Sin permisos de escritura**\n\n"
                f"`{blocked or e}` pertenece a otro usuario (probablemente se creó como root "
                f"desde Samba u otro servicio).\n\n"
                f"Se corrige automáticamente en ≤15 min, o ejecuta en el servidor:\n"
                f"`sudo chown -R {os.getuid()}:{os.getgid()} \"{blocked.parent if blocked else ''}\"`\n\n"
                f"Luego usa /organize."
            )
        except Exception as e:
            self.logger.error(f"Error moviendo archivo: {e}\n{traceback.format_exc()}")
            self._clean_session(chat_id_str)
            await self._release_processing(chat_id_str)
            await event.edit(f"{self._cabecera(session)}{EmojiGenerator.error()} Error al mover el archivo: {e}")

    async def _download_file(self, msg, status_msg, target_path: Path, nombre: str = "") -> Optional[Path]:
        last_update = [0.0]
        sufijo = f"\n`{nombre}`" if nombre else ""

        async def callback(current, total):
            now = time.time()
            if now - last_update[0] >= 3.5 or current == total:
                last_update[0] = now
                pct = (current / total) * 100 if total else 0
                mb_done, mb_total = current / 1048576, total / 1048576
                try:
                    await status_msg.edit(
                        f"{PREFIJO_PROGRESO} {pct:.1f}% ({mb_done:.1f} MB / {mb_total:.1f} MB){sufijo}"
                    )
                except Exception:
                    pass

        try:
            path = await msg.download_media(file=str(target_path), progress_callback=callback)
            return Path(path) if path else None
        except Exception as e:
            self.logger.error(f"Error descargando archivo: {e}")
            if target_path.exists():
                target_path.unlink(missing_ok=True)
            return None


def main():
    # Si la red cae más allá de lo que Telethon reintenta por su cuenta, se
    # recrea el bot con backoff en lugar de terminar el proceso.
    delay = RESTART_DELAY_MIN
    while True:
        bot = None
        started = time.time()
        try:
            bot = MediaJellyTelegramBot()
            bot.run_forever()
            # Retorno limpio: desconexión pedida (SIGTERM desde telegram_bot_ctl.sh).
            logging.getLogger("mediajelly_telegram_bot").info("Bot detenido.")
            return
        except KeyboardInterrupt:
            return
        except (ConnectionError, OSError, asyncio.TimeoutError) as e:
            logger = logging.getLogger("mediajelly_telegram_bot")
            if time.time() - started > 600:
                delay = RESTART_DELAY_MIN
            logger.error(f"Conexión con Telegram perdida ({e}); reintentando en {delay}s...")
            if bot is not None:
                try:
                    bot.client.loop.run_until_complete(bot.client.disconnect())
                except Exception:
                    pass
            time.sleep(delay)
            delay = min(delay * 2, RESTART_DELAY_MAX)


if __name__ == "__main__":
    main()
