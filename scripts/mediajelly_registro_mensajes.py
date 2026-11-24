#!/usr/bin/env python3
"""Registro de los mensajes que el bot y el notificador envían a Telegram.

Una línea por mensaje en `scripts/tmp/logs/telegram_mensajes.log`, para ver qué
se manda y cuáles se repiten. Nunca interrumpe un envío: si falla, se ignora.
"""

from datetime import datetime
from pathlib import Path
from typing import Optional

from mediajelly_utils import MediaJellyPaths

ARCHIVO = "telegram_mensajes.log"
MAX_BYTES = 5 * 1024 * 1024
MAX_TEXTO = 300


def _ruta() -> Path:
    return MediaJellyPaths.get_tmp_dir() / "logs" / ARCHIVO


def linea(origen: str, accion: str, texto: str, msg_id: Optional[int] = None, ahora: Optional[datetime] = None) -> str:
    """Arma la línea del registro con el texto en una sola línea y recortado."""
    plano = " ".join(str(texto or "").split())
    if len(plano) > MAX_TEXTO:
        plano = plano[: MAX_TEXTO - 1] + "…"
    marca = (ahora or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
    ident = f" #{msg_id}" if msg_id is not None else ""
    return f"{marca} [{origen}] {accion}{ident}: {plano}\n"


def registrar(origen: str, accion: str, texto: str, msg_id: Optional[int] = None, ruta: Optional[Path] = None) -> None:
    """Agrega un mensaje al registro.

    Args:
        origen: `bot` o `notificador`.
        accion: `nuevo`, `edición` o `borrado`.
        texto: Texto del mensaje.
        msg_id: Id del mensaje en Telegram, si se conoce.
        ruta: Archivo de registro; por defecto el de `tmp/logs`.
    """
    try:
        destino = ruta or _ruta()
        destino.parent.mkdir(parents=True, exist_ok=True)
        if destino.exists() and destino.stat().st_size > MAX_BYTES:
            destino.replace(destino.with_name(destino.name + ".1"))
        with open(destino, "a", encoding="utf-8") as f:
            f.write(linea(origen, accion, texto, msg_id))
    except Exception:  # noqa: BLE001 - el registro nunca debe romper un envío
        pass
