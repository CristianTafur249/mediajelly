#!/usr/bin/env python3
"""Decide si un episodio recibido por el bot debe reemplazar al de la biblioteca.

Compara el audio de ambos con el orden de las reglas de pistas. Solo aparta el
video viejo: sus subtítulos y su .nfo se quedan, y el nuevo toma su nombre para
seguir asociado a ellos.
"""

import json
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from mediajelly_db import get_by_path, get_stream_languages, normalize_lang, register, set_stream_language
from mediajelly_politica import LATINO, idioma_base, idioma_por_metadatos, nombre_pista
from mediajelly_utils import MediaJellyPaths

MARGEN_DURACION = 0.10
TIMEOUT_SONDEO = 60
# Whisper en CPU analiza hasta 15 muestras por pista.
TIMEOUT_WHISPER = 1800
PREFIJO_RESULTADO = "RESULTADO_IDIOMAS "
CARPETA_PAPELERA = Path(".trash") / "reemplazados"
_SIN_IDIOMA = {"", "und", "unk", "unknown"}
_NOMBRES_IDIOMA = {"spa": "español", "jpn": "japonés", "eng": "inglés"}

Detector = Callable[[Path, List[int]], Dict[int, str]]


@dataclass
class Pista:
    """Pista de audio con su índice absoluto de ffprobe."""

    indice: int
    idioma: Optional[str] = None
    titulo: Optional[str] = None


@dataclass
class Sondeo:
    """Datos de un video necesarios para compararlo."""

    duracion: float
    tiene_video: bool
    audio: List[Pista] = field(default_factory=list)


@dataclass
class Decision:
    """Resultado de comparar un video nuevo con los del mismo episodio."""

    accion: str  # reemplazar, conservar o preguntar
    motivo: str
    existente: Optional[Path] = None
    idiomas: Dict[int, str] = field(default_factory=dict)
    puede_reemplazar: bool = True
    puede_conservar_ambos: bool = True


def rango_audio(idioma: Optional[str], titulo: Optional[str], es_anime: bool) -> Optional[int]:
    """Posición de una pista en las reglas; mayor es mejor y None si no se conoce."""
    if not idioma:
        return None
    base = idioma_base(idioma)
    if base == "spa":
        return 5 if nombre_pista(idioma, titulo) == LATINO else 4
    if base == "jpn":
        return 3 if es_anime else 1
    return 2 if base == "eng" else 1


def _mejor_rango(pistas: List[Pista], es_anime: bool) -> Optional[int]:
    """Rango de la mejor pista; None si no hay audio o alguna pista sigue sin idioma."""
    rangos = [rango_audio(p.idioma, p.titulo, es_anime) for p in pistas]
    conocidos = [r for r in rangos if r is not None]
    return max(conocidos) if conocidos and len(conocidos) == len(rangos) else None


def comparar(nuevas: List[Pista], existentes: List[Pista], es_anime: bool) -> str:
    """Compara la mejor pista de cada video: mejor, peor, empate o desconocido."""
    nuevo = _mejor_rango(nuevas, es_anime)
    existente = _mejor_rango(existentes, es_anime)
    if nuevo is None or existente is None:
        return "desconocido"
    if nuevo == existente:
        return "empate"
    return "mejor" if nuevo > existente else "peor"


def buscar_episodio(carpeta: Path, temporada: int, episodio: int) -> List[Path]:
    """Videos de la carpeta con ese SxxEyy o NxYY, sin importar el resto del nombre."""
    if not carpeta.is_dir():
        return []
    patron = re.compile(
        rf"(?<![a-z0-9])(?:s0*{temporada}e0*{episodio}|0*{temporada}x0*{episodio})(?!\d)", re.IGNORECASE
    )
    return sorted(
        f
        for f in carpeta.iterdir()
        if f.is_file()
        and not f.name.startswith(".")
        and f.suffix.lower() in MediaJellyPaths.EXTENSIONS
        and patron.search(f.stem)
    )


def sondear(ruta: Path) -> Optional[Sondeo]:
    """Lee duración y pistas con ffprobe; None si el archivo no se puede leer."""
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration:stream=index,codec_type:stream_disposition=attached_pic"
        ":stream_tags=language,title,handler_name",
        "-of",
        "json",
        str(ruta),
    ]
    try:
        salida = subprocess.run(
            cmd, capture_output=True, timeout=TIMEOUT_SONDEO, encoding="utf-8", errors="replace", check=True
        )
        datos = json.loads(salida.stdout or "{}")
        duracion = float((datos.get("format") or {}).get("duration") or 0)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None

    tiene_video = False
    audio = []
    for pista in datos.get("streams", []):
        if pista.get("codec_type") == "video" and not (pista.get("disposition") or {}).get("attached_pic"):
            tiene_video = True
        elif pista.get("codec_type") == "audio":
            etiquetas = {k.lower(): v for k, v in (pista.get("tags") or {}).items()}
            idioma = str(etiquetas.get("language") or "").strip()
            titulo = (etiquetas.get("title") or etiquetas.get("handler_name") or "").strip()
            audio.append(Pista(int(pista["index"]), None if idioma.lower() in _SIN_IDIOMA else idioma, titulo or None))
    return Sondeo(duracion, tiene_video, audio)


def detectar_con_whisper(ruta: Path, indices: List[int]) -> Dict[int, str]:
    """Detecta idiomas en un subproceso, que libera la memoria del modelo al terminar.

    Args:
        ruta: Video a analizar.
        indices: Índices absolutos de las pistas de audio.

    Returns:
        Idioma por índice; sin las pistas que no se pudieron analizar.
    """
    cmd = [sys.executable, str(Path(__file__).resolve()), "--detectar", str(ruta), *map(str, indices)]
    try:
        salida = subprocess.run(
            cmd, capture_output=True, timeout=TIMEOUT_WHISPER, encoding="utf-8", errors="replace", check=False
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    for linea in reversed(salida.stdout.splitlines()):
        if linea.startswith(PREFIJO_RESULTADO):
            try:
                return {int(k): v for k, v in json.loads(linea[len(PREFIJO_RESULTADO) :]).items() if v}
            except ValueError:
                return {}
    return {}


def resolver_idiomas(ruta: Path, sondeo: Sondeo, detector: Detector = detectar_con_whisper) -> Dict[int, str]:
    """Completa el idioma de las pistas: etiqueta, BD, título y por último Whisper.

    `get_by_path` no registra nada, así la ruta temporal de una subida no entra a la BD.

    Returns:
        Solo los idiomas que salieron de Whisper, para guardarlos después.
    """
    registro = get_by_path(ruta)
    guardados = get_stream_languages(registro.fingerprint) if registro else {}
    faltan = []
    for pista in sondeo.audio:
        if pista.idioma:
            continue
        guardado = guardados.get(pista.indice)
        pista.idioma = guardado if guardado and guardado.lower() not in _SIN_IDIOMA else None
        pista.idioma = pista.idioma or idioma_por_metadatos(pista.titulo)
        if not pista.idioma:
            faltan.append(pista)
    if not faltan:
        return {}

    detectados = detector(ruta, [p.indice for p in faltan])
    resultado = {}
    for pista in faltan:
        idioma = detectados.get(pista.indice)
        if idioma and idioma.lower() not in _SIN_IDIOMA:
            pista.idioma = resultado[pista.indice] = idioma
    return resultado


def guardar_idiomas(ruta: Path, idiomas: Dict[int, str]) -> None:
    """Guarda en la BD lo detectado por Whisper para que no se repita al comprimir."""
    if not idiomas:
        return
    registro, _ = register(ruta, require_settled=False)
    if registro is None:
        return
    for indice, idioma in idiomas.items():
        set_stream_language(registro.fingerprint, indice, normalize_lang(idioma), "whisper")


def _describir(pistas: List[Pista]) -> str:
    nombres = [_NOMBRES_IDIOMA.get(idioma_base(p.idioma) or "", p.idioma or "desconocido") for p in pistas]
    return ", ".join(dict.fromkeys(nombres)) or "sin audio"


def _misma_duracion(nuevo: Sondeo, existente: Sondeo) -> bool:
    if nuevo.duracion <= 0 or existente.duracion <= 0:
        return False
    return abs(nuevo.duracion - existente.duracion) <= existente.duracion * MARGEN_DURACION


def evaluar(nuevo: Path, existentes: List[Path], es_anime: bool, detector: Detector = detectar_con_whisper) -> Decision:
    """Decide qué hacer con un video cuyo episodio ya está en la biblioteca.

    Args:
        nuevo: Video recibido.
        existentes: Videos del mismo episodio (`buscar_episodio`).
        es_anime: Si aplica el orden de anime.
        detector: Detección de idioma para pistas sin dato.

    Returns:
        La decisión; solo `reemplazar` autoriza a mover sin preguntar.
    """
    datos_nuevo = sondear(nuevo)
    if datos_nuevo is None or not datos_nuevo.tiene_video:
        return Decision(
            "preguntar",
            "El archivo recibido no se puede leer como video.",
            puede_reemplazar=False,
            puede_conservar_ambos=False,
        )
    if len(existentes) != 1:
        return Decision(
            "preguntar", f"Hay {len(existentes)} videos de este episodio en la carpeta.", puede_reemplazar=False
        )

    existente = existentes[0]
    idiomas = resolver_idiomas(nuevo, datos_nuevo, detector)
    datos_existente = sondear(existente)
    if datos_existente is None:
        return Decision("preguntar", "El video existente no se puede leer.", existente, idiomas)
    guardar_idiomas(existente, resolver_idiomas(existente, datos_existente, detector))

    resumen = f"nuevo: {_describir(datos_nuevo.audio)}; existente: {_describir(datos_existente.audio)}"
    resultado = comparar(datos_nuevo.audio, datos_existente.audio, es_anime)
    if resultado == "peor":
        return Decision(
            "conservar",
            f"El existente cumple mejor las reglas ({resumen}).",
            existente,
            idiomas,
            puede_reemplazar=False,
        )
    if resultado == "empate":
        return Decision("preguntar", f"Ambos cumplen igual las reglas ({resumen}).", existente, idiomas)
    if resultado == "desconocido":
        return Decision("preguntar", f"No se pudo reconocer el idioma ({resumen}).", existente, idiomas)
    if not _misma_duracion(datos_nuevo, datos_existente):
        return Decision(
            "preguntar", f"El nuevo es mejor, pero la duración no coincide ({resumen}).", existente, idiomas
        )
    return Decision("reemplazar", f"El nuevo cumple mejor las reglas ({resumen}).", existente, idiomas)


def ruta_libre(ruta: Path) -> Path:
    """Devuelve `ruta` o, si ya existe, la misma con « (2)», « (3)»…"""
    candidata = ruta
    numero = 2
    while candidata.exists():
        candidata = ruta.with_name(f"{ruta.stem} ({numero}){ruta.suffix}")
        numero += 1
    return candidata


def mover_a_papelera(video: Path, raiz_media: Path) -> Path:
    """Mueve solo el video a `.trash/reemplazados`, conservando serie y temporada."""
    relativa = video.relative_to(raiz_media)
    # El primer nivel es la biblioteca (anime, series).
    carpeta = raiz_media / CARPETA_PAPELERA / Path(*relativa.parent.parts[1:])
    carpeta.mkdir(parents=True, exist_ok=True)
    destino = ruta_libre(carpeta / video.name)
    shutil.move(str(video), str(destino))
    return destino


def reemplazar_video(nuevo: Path, existente: Path, raiz_media: Path) -> Tuple[Path, Path]:
    """Pone `nuevo` con el nombre de `existente` y aparta el viejo.

    Returns:
        (ruta final del nuevo, ruta del viejo en la papelera).

    Raises:
        FileExistsError: Si otro archivo ya ocupa el nombre final.
        OSError: Si falla el movimiento; el video viejo vuelve a su lugar.
    """
    destino = existente.with_name(existente.stem + (nuevo.suffix or existente.suffix))
    if destino != existente and destino.exists():
        raise FileExistsError(f"Ya existe {destino}")

    papelera = mover_a_papelera(existente, raiz_media)
    try:
        shutil.move(str(nuevo), str(destino))
    except Exception:
        # Entre discos, un fallo puede dejar una copia parcial en el destino.
        if nuevo.exists():
            destino.unlink(missing_ok=True)
        shutil.move(str(papelera), str(existente))
        raise
    return destino, papelera


def _main(argumentos: List[str]) -> int:
    """Punto de entrada del subproceso de Whisper: `--detectar <ruta> <índices…>`."""
    if len(argumentos) < 3 or argumentos[0] != "--detectar":
        return 2
    from mediajelly_language_detector import (
        detect_language_with_multiple_samples,
        get_file_duration,
        load_whisper_model,
    )

    ruta = Path(argumentos[1])
    duracion = get_file_duration(ruta)
    modelo = load_whisper_model() if duracion >= 10 else None
    resultado = {}
    if modelo:
        for indice in map(int, argumentos[2:]):
            resultado[indice] = detect_language_with_multiple_samples(modelo, ruta, indice, duracion)
    print(PREFIJO_RESULTADO + json.dumps(resultado), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
