#!/usr/bin/env python3
"""
MediaJelly Python - Sistema de procesamiento multimedia optimizado
"""

import os
import sys
import time
import json
import re
import logging
import resource
import shutil
import subprocess
from pathlib import Path
from datetime import datetime
from concurrent.futures import ProcessPoolExecutor, as_completed  # Volviendo a ProcessPool
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, asdict
from typing import List, Dict, Optional, Tuple, Union, Any
import signal
import atexit

# Importar psutil para gestión dinámica de recursos
try:
    import psutil
    PSUTIL_AVAILABLE = True
except ImportError:
    psutil = None
    PSUTIL_AVAILABLE = False

# Importar whisper solo si está disponible
try:
    import whisper

    WHISPER_AVAILABLE = True
except ImportError:
    WHISPER_AVAILABLE = False

# Importar módulo de emojis
from mediajelly_emoji import EmojiGenerator
from mediajelly_exceptions import (
    MediaJellyError,
    CompressionError,
    ValidationError,
    ConfigurationError,
    LanguageDetectionError,
)
from mediajelly_utils import MediaJellyPaths, create_compressed_rotating_file_handler
import mediajelly_progreso as progreso
from mediajelly_politica import (
    UHD_HEIGHT_THRESHOLD,  # noqa: F401 (se reexportan con el nombre de siempre)
    UHD_WIDTH_THRESHOLD,  # noqa: F401
    elegir_subtitulos,
    es_anime,
    es_uhd,
    omitir_subtitulos,
    planificar_pistas,
)
from mediajelly_filename_normalizer import FilenameNormalizerMixin
from mediajelly_pending_files import PendingFilesMixin
from mediajelly_language_detection import LanguageDetectionMixin
from mediajelly_db import (
    add_pending,
    remove_pending,
    get_pending_files,
    mark_completed,
    is_completed,
    save_progress,
    load_progress,
    get_all_completed_files,
    register,
    get_by_path,
    set_status,
    record_failure,
    record_rewrite,
    recover_processing,
    migration_pending,
    MIGRATION_PENDING_MESSAGE,
)
try:
    from mediajelly_language_detector import set_cached_language, detect_language_with_whisper_for_processor
    LANGUAGE_DETECTOR_AVAILABLE = True
except Exception:
    LANGUAGE_DETECTOR_AVAILABLE = False
    set_cached_language = None
    detect_language_with_whisper_for_processor = None

try:
    from mediajelly_config import get_config
except Exception:
    get_config = None

# Configuración optimizada de constantes
MAX_MEMORY_GB = 4
# Contenido 4K/UHD necesita mucho más espacio de direcciones para libx264
# (lookahead + buffers de frame escalan con la resolución); con 4GB el
# fallback CPU falla con "malloc failed" en archivos 2160p.
MAX_MEMORY_GB_UHD = 10
# UHD_WIDTH_THRESHOLD y UHD_HEIGHT_THRESHOLD viven en mediajelly_politica.
# El contenido 4K/UHD se reduce a 1080p al comprimir: el Roku Express no
# decodifica 2160p y Jellyfin no reescala al transcodificar, así que un
# archivo 4K simplemente no reproduce.
DOWNSCALE_MAX_WIDTH = 1920
DOWNSCALE_MAX_HEIGHT = 1080
# Transferencias HDR (PQ / HLG). Al bajar a 1080p SDR hay que hacer
# tonemapping o la imagen queda apagada y desaturada.
HDR_COLOR_TRANSFERS = {"smpte2084", "arib-std-b67"}
FFMPEG_TIMEOUT = 18000 # 5 horas por archivo
COMPRESSED_FILE_SUFFIX = ".compressed.mp4"
STREAM_LANGUAGE_QUERY = "stream=index:stream_tags=language"
CSV_FORMAT_PARAM = "csv=p=0"
FIRST_AUDIO_STREAM = "0:a:0"
PROGRESS_FILE_NAME = "progress.json"
FAILED_COMPRESSION_FILE = "failed-compression.txt"
VAAPI_DEVICE_PATH = "/dev/dri/renderD128"
LOG_RETENTION_DAYS = 7  # Reducido para ahorrar espacio
SHORT_TIMEOUT = 10
MEDIUM_TIMEOUT = 300  # Aumentado para probes más largos
LONG_TIMEOUT = 60     # Para remux/etiquetado rápido
PROCESSING_COMPLETED_MESSAGE = "Procesamiento completado"
EXCLUDED_FOLDERS = MediaJellyPaths.EXCLUDED_FOLDERS
MOVFLAGS_FASTSTART = "+faststart"
# Marca que el procesador deja en cada .mp4 que produce. "Ya cumple" la exige: un
# .mp4 recién descargado no la tiene y siempre pasa por ffmpeg (reglas de audio, compresión).
MARCA_PROCESADO = "MediaJelly"
MARCA_ARGS = ["-metadata", f"comment={MARCA_PROCESADO}"]

# Piso de memoria libre exigido antes de lanzar ffmpeg. Si no se cumple, el
# archivo se pospone (no se marca como fallido) para el siguiente ciclo de
# cron en vez de arriesgarse a que el kernel lo mate por OOM.
MIN_FREE_MEMORY_GB_HOST = 2.0
MIN_FREE_MEMORY_GB_CGROUP = 1.0

# Mensajes que identifican un fallo por falta de recursos (OOM/timeout) en vez
# de un problema real del archivo (códec corrupto, validación, etc.). Estos
# fallos no consumen intentos de la cuarentena (record_failure con resource=True).
RESOURCE_FAILURE_MARKERS = (
    "SIGKILL - posible OOM",
    "terminado por señal",
    "Timeout alcanzado",
)


def _read_cgroup_memory_status() -> Optional[Tuple[int, int]]:
    """Lee el límite y uso actual de memoria del cgroup (v2) del contenedor.

    Returns:
        Tupla (limit_bytes, available_bytes) o None si no se puede leer
        (entorno sin cgroup v2, ejecución fuera de Docker, o sin límite fijado).
    """
    try:
        limit_raw = Path("/sys/fs/cgroup/memory.max").read_text().strip()
        if limit_raw == "max":
            return None
        limit_bytes = int(limit_raw)
        current_bytes = int(Path("/sys/fs/cgroup/memory.current").read_text().strip())
        return limit_bytes, max(0, limit_bytes - current_bytes)
    except Exception:
        return None


def _read_cgroup_cpu_quota() -> Optional[float]:
    """Lee la cuota de CPU (en núcleos) asignada al contenedor vía cgroup v2.

    Returns:
        Núcleos disponibles (puede ser fraccional) o None si no hay cuota
        fijada o el archivo no existe (entorno sin cgroup v2 / fuera de Docker).
    """
    try:
        quota_raw = Path("/sys/fs/cgroup/cpu.max").read_text().strip()
        quota_str, period_str = quota_raw.split()
        if quota_str == "max":
            return None
        return int(quota_str) / int(period_str)
    except Exception:
        return None


def get_optimal_workers() -> int:
    """
    Calcula el número óptimo de workers basado en recursos disponibles.

    Considera tanto los recursos del host (vía psutil) como el cupo real del
    cgroup del contenedor (si existe), para no proponer más workers de los
    que el contenedor puede sostener sin que el kernel lo mate por OOM.

    Returns:
        Número óptimo de workers para procesamiento concurrente
    """
    if not PSUTIL_AVAILABLE or psutil is None:
        # Fallback a configuración conservadora si psutil no está disponible
        return 1

    try:
        # Obtener información del sistema (host completo)
        available_ram_gb = psutil.virtual_memory().available / (1024**3)
        cpu_physical = psutil.cpu_count(logical=False) or 1  # Physical cores

        # Calcular límites basados en RAM (4GB por worker), reservando 2GB para sistema
        max_by_ram = int((available_ram_gb - 2) / 4)

        # Calcular límites basados en CPU (dejar 1 core libre para sistema)
        max_by_cpu = max(1, cpu_physical - 1)

        # Ajustar por el cupo real del contenedor (cgroup v2), si está disponible:
        # el host puede reportar mucha más RAM/CPU de la que el propio
        # contenedor tiene permitido usar.
        cgroup_mem = _read_cgroup_memory_status()
        if cgroup_mem is not None:
            limit_bytes, _available_bytes = cgroup_mem
            cgroup_limit_gb = limit_bytes / (1024**3)
            max_by_cgroup_mem = max(1, int((cgroup_limit_gb - 1) / 4))
            max_by_ram = min(max_by_ram, max_by_cgroup_mem)

        cgroup_cpu = _read_cgroup_cpu_quota()
        if cgroup_cpu is not None:
            max_by_cpu = min(max_by_cpu, max(1, int(cgroup_cpu)))

        # Tomar el mínimo de ambos límites
        optimal_workers = max(1, min(max_by_ram, max_by_cpu))

        # Limitar a un máximo razonable para evitar sobrecarga
        optimal_workers = min(optimal_workers, 4)

        return optimal_workers

    except Exception:
        # En caso de error, usar configuración conservadora
        return 1


def get_ffmpeg_thread_count(workers: int) -> Optional[int]:
    """Calcula cuántos threads debe usar cada proceso ffmpeg para no pelear
    por más CPU de la que el contenedor tiene realmente asignada.

    Args:
        workers: Número de workers de compresión activos en paralelo.

    Returns:
        Número de threads a pasar con `-threads`, o None si no se pudo
        determinar la cuota disponible (en ese caso ffmpeg usa su default).
    """
    cores = _read_cgroup_cpu_quota()
    if cores is None and PSUTIL_AVAILABLE and psutil is not None:
        try:
            cores = psutil.cpu_count(logical=True)
        except Exception:
            cores = None
    if cores is None:
        return None
    return max(1, int(cores / max(1, workers)))


@dataclass
class ProcessingStats:
    """Estadísticas de procesamiento"""

    files_found: int = 0
    files_new: int = 0
    files_processed: int = 0
    files_compressed: int = 0
    files_renamed: int = 0
    files_skipped: int = 0
    files_postponed: int = 0
    total_original_size: int = 0
    total_compressed_size: int = 0
    errors: Optional[List[str]] = None
    no_spanish: Optional[List[str]] = None
    # Nombres de la corrida para el resumen de Telegram.
    archivos_comprimidos: Optional[List[str]] = None
    archivos_omitidos: Optional[List[str]] = None

    def __post_init__(self):
        if self.errors is None:
            self.errors = []
        if self.no_spanish is None:
            self.no_spanish = []
        if self.archivos_comprimidos is None:
            self.archivos_comprimidos = []
        if self.archivos_omitidos is None:
            self.archivos_omitidos = []


class MediaJellyProcessor(FilenameNormalizerMixin, PendingFilesMixin, LanguageDetectionMixin):
    """Procesador principal de MediaJelly"""

    def __init__(self):
        # Detecta el entorno
        self.is_container = MediaJellyPaths.is_container()
        self.base_dir = MediaJellyPaths.get_base_path()
        self.media_dir = self.base_dir / "media"
        self.scripts_dir = self.base_dir / "scripts"
        self.logs_dir = self.scripts_dir / "tmp" / "logs"
        self.tmp_dir = self.scripts_dir / "tmp"

        # Archivos
        self.pending_file = self.tmp_dir / "pending-compression.txt"
        self.completed_file = self.tmp_dir / "completed.txt"
        self.failed_file = self.tmp_dir / FAILED_COMPRESSION_FILE

        # Logs
        self.setup_logging()

        # Crea los directorios
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self.completed_file.touch()

        # Estadísticas
        self.stats = ProcessingStats()

        # Archivos procesados con estado. Cada entrada guarda al menos
        # {'status': 'success', 'timestamp': ..., 'label': '.mp4'}.
        # La etiqueta se usa para detectar cambios en el tipo de archivo.
        self.processed_files = {}

        # Cargar configuración general si está disponible; guardarla para
        # usos posteriores.
        self.config = None
        if get_config:
            try:
                self.config = get_config()
            except Exception:
                self.config = None

        # Mejorador de calidad
        self.quality_improver = VideoQualityImprover(self.logger)

        # Modelo Whisper deshabilitado (se usa pre-análisis)
        self.whisper_model = None
        self.whisper_enabled = False
        self.logger.info("🎙️ Detección de idioma: usando idiomas guardados en la BD")

    def setup_logging(self):
        """Configura logging estructurado con rotación automática"""
        # NOTA: no tocar logging.root aquí. Este método antes limpiaba
        # logging.root.handlers, lo que borraba (entre otros) el FileHandler
        # que mediajelly_cron_runner.py configura hacia cron_runner.log —
        # como MediaJellyProcessor se instancia en el MISMO proceso que el
        # cron runner (no en un subproceso aparte), eso dejaba sin handlers
        # al logger del cron runner para el resto del ciclo. Esta clase solo
        # debe gestionar SU PROPIO logger ("mediajelly"), no el raíz global.

        # Configuración del logger principal
        self.logger = logging.getLogger("mediajelly")
        self.logger.setLevel(logging.INFO)
        self.logger.handlers.clear()

        # Configura rotación de logs (máximo 10MB por archivo, mantiene 5 archivos)
        max_bytes = 10 * 1024 * 1024  # Define 10MB como límite
        backup_count = 5

        # Configuración del handler para compression-success.log con rotación
        success_handler = create_compressed_rotating_file_handler(
            self.logs_dir / "compression-success.log", max_bytes=max_bytes, backup_count=backup_count
        )
        success_handler.setLevel(logging.INFO)
        success_formatter = logging.Formatter("[%(asctime)s] %(message)s", "%Y-%m-%d %H:%M:%S")
        success_handler.setFormatter(success_formatter)

        # Configuración del handler para compression-errors.log con rotación
        error_handler = create_compressed_rotating_file_handler(
            self.logs_dir / "compression-errors.log", max_bytes=max_bytes, backup_count=backup_count
        )
        error_handler.setLevel(logging.ERROR)
        error_formatter = logging.Formatter("[%(asctime)s] ERROR: %(message)s", "%Y-%m-%d %H:%M:%S")
        error_handler.setFormatter(error_formatter)

        # Configuración del handler para no-spanish.log con rotación
        self.no_spanish_logger = logging.getLogger("mediajelly.no_spanish")
        self.no_spanish_logger.setLevel(logging.INFO)
        self.no_spanish_logger.handlers.clear()
        self.no_spanish_logger.propagate = False  # No heredar handlers del padre
        no_spanish_handler = create_compressed_rotating_file_handler(
            self.logs_dir / "no-spanish.log", max_bytes=max_bytes, backup_count=backup_count
        )
        no_spanish_formatter = logging.Formatter("[%(asctime)s] SIN ESPAÑOL: %(message)s", "%Y-%m-%d %H:%M:%S")
        no_spanish_handler.setFormatter(no_spanish_formatter)

        # Adición de los handlers
        self.logger.addHandler(success_handler)
        self.logger.addHandler(error_handler)
        self.no_spanish_logger.addHandler(no_spanish_handler)

        # Limpieza de logs antiguos al inicio (más de 30 días)
        self.cleanup_old_logs()

    def cleanup_old_logs(self):
        """Limpia archivos de log antiguos (más de 30 días)"""
        try:
            import time

            current_time = time.time()
            cutoff_time = current_time - (LOG_RETENTION_DAYS * 24 * 60 * 60)  # Calcula LOG_RETENTION_DAYS días atrás

            # Busca y elimina logs antiguos
            for log_file in self.logs_dir.glob("*.log*"):
                try:
                    if log_file.stat().st_mtime < cutoff_time:
                        self.logger.info(f"Eliminando log antiguo: {log_file.name}")
                        log_file.unlink()
                except Exception as e:
                    # Evitar logging aquí para prevenir recursión
                    print(f"Error eliminando log {log_file}: {e}")

        except Exception as e:
            print(f"Error en limpieza de logs: {e}")

    def _is_file_in_excluded_folder(self, file_path: Path) -> bool:
        """Verifica si un archivo está en una carpeta excluida"""
        return any(part.lower() in EXCLUDED_FOLDERS for part in file_path.parts)

    def set_resource_limits(self, memory_gb: Optional[int] = None):
        """Establecimiento de límites de recursos del proceso.
        """
        try:
            effective_gb = memory_gb if memory_gb else MAX_MEMORY_GB
            soft_limit = effective_gb * 1024 * 1024 * 1024
            hard_ceiling = MAX_MEMORY_GB_UHD * 1024 * 1024 * 1024

            _, current_hard = resource.getrlimit(resource.RLIMIT_AS)
            if current_hard == resource.RLIM_INFINITY:
                target_hard = hard_ceiling
            else:
                target_hard = min(current_hard, hard_ceiling)
            # El hard limit nunca puede quedar por debajo del soft que vamos a pedir
            target_hard = max(target_hard, soft_limit)

            resource.setrlimit(resource.RLIMIT_AS, (soft_limit, target_hard))

            # Sin RLIMIT_CPU: cuenta segundos de CPU sumados entre hilos, no tiempo real, y
            # mataba con SIGKILL las compresiones por CPU de películas largas (18000 s de
            # CPU se agotan en ~1 h con 5 núcleos). El tope real es el timeout de ffmpeg.
            self.logger.info(
                f"Límites de recursos establecidos: {effective_gb}GB RAM (soft, techo {target_hard // (1024 ** 3)}GB), timeout ffmpeg {FFMPEG_TIMEOUT}s"
            )
        except Exception as e:
            self.logger.warning(f"No se pudieron establecer límites de recursos: {e}")

    def _check_sufficient_resources(self, file_path: Path) -> Tuple[bool, str]:
        """Verifica que haya memoria y espacio en disco suficientes antes de
        lanzar ffmpeg.

        No es una garantía absoluta (el uso real puede variar durante la
        compresión), pero evita lanzar procesos que muy probablemente van a
        terminar en SIGKILL por OOM o en un temporal truncado por falta de
        espacio, en vez de intentarlo y fallar.

        Returns:
            (True, "") si hay recursos suficientes; (False, motivo) si no.
        """
        if PSUTIL_AVAILABLE and psutil is not None:
            try:
                available_host_gb = psutil.virtual_memory().available / (1024**3)
            except Exception:
                available_host_gb = None
            if available_host_gb is not None and available_host_gb < MIN_FREE_MEMORY_GB_HOST:
                return False, (
                    f"memoria insuficiente en el host: {available_host_gb:.2f}GB disponibles, "
                    f"se requieren {MIN_FREE_MEMORY_GB_HOST}GB"
                )

        cgroup_mem = _read_cgroup_memory_status()
        if cgroup_mem is not None:
            _limit_bytes, available_bytes = cgroup_mem
            available_cgroup_gb = available_bytes / (1024**3)
            if available_cgroup_gb < MIN_FREE_MEMORY_GB_CGROUP:
                return False, (
                    f"memoria insuficiente en el contenedor: {available_cgroup_gb:.2f}GB disponibles, "
                    f"se requieren {MIN_FREE_MEMORY_GB_CGROUP}GB"
                )

        try:
            original_size_gb = file_path.stat().st_size / (1024**3)
            free_disk_gb = shutil.disk_usage(file_path.parent).free / (1024**3)
            # El temporal puede llegar a pesar similar al original en el peor
            # caso; exigimos ese margen más un colchón fijo.
            required_disk_gb = original_size_gb + 1.0
            if free_disk_gb < required_disk_gb:
                return False, (
                    f"espacio en disco insuficiente: {free_disk_gb:.2f}GB libres, "
                    f"se requieren ~{required_disk_gb:.2f}GB"
                )
        except Exception:
            pass

        return True, ""

    def _save_progress_state(
        self, current_file: int, total_files: int, current_file_name: str, status: str = "processing"
    ) -> None:
        """Guarda el estado actual del progreso

        Args:
            current_file: Número de archivos procesados actualmente
            total_files: Total de archivos válidos para procesar (filtrados)
            current_file_name: Nombre del archivo actual o mensaje de estado
            status: Estado del procesamiento (scanning, processing, completed, error)
        """
        # Leer progreso existente desde la DB para preservar otras secciones
        try:
            existing_progress = load_progress()
        except Exception:
            existing_progress = {}

        # Resetear progreso si está corrupto (porcentaje > 100%)
        if self._reset_progress_if_corrupted(existing_progress.get("processing", {})):
            # Recargar progreso después del reset
            try:
                with open(progress_file, "r") as f:
                    existing_progress = json.load(f)
            except Exception:
                existing_progress = {}

        # Calcular archivos ya procesados (de processed_files)
        num_processed_files = len(existing_progress.get("processing", {}).get("processed_files", {}))

        # Calcular archivos nuevos: archivos escaneados que NO están en processed_files
        files_new = total_files - num_processed_files if total_files > num_processed_files else 0

        # Calcula porcentaje basado en archivos procesados vs total escaneados
        raw_percentage = round((current_file / total_files) * 100, 1) if total_files > 0 else 0
        percentage = min(100.0, raw_percentage)

        # Verificar si el progreso excede 100% y enviar notificación si no se ha enviado
        if raw_percentage > 100 and not existing_progress.get("processing", {}).get("over_100_notified", False):
            self._send_over_100_notification(raw_percentage, current_file, total_files, files_new)
            existing_progress["processing"]["over_100_notified"] = True

        # Asegurar que existe la sección processing con estructura completa
        if "processing" not in existing_progress:
            existing_progress["processing"] = {
                "current_file": 0,
                "total_files": 0,
                "current_file_name": "",
                "percentage": 0.0,
                "last_updated": datetime.now().isoformat(),
                "status": "idle",
                "notified": False,
                "over_100_notified": False,
                "stats": {
                    "files_found": 0,
                    "files_new": 0,
                    "files_processed": 0,
                    "files_compressed": 0,
                    "files_renamed": 0,
                    "files_skipped": 0,
                    "total_original_size": 0,
                    "total_compressed_size": 0,
                    "errors": [],
                    "no_spanish": [],
                },
                "processed_files": {},
                "last_notification": None,
                "last_cleanup_notification": None,
            }

        # Asegurar que existen los campos last_notification si no están
        if "last_notification" not in existing_progress["processing"]:
            existing_progress["processing"]["last_notification"] = None
        if "last_cleanup_notification" not in existing_progress["processing"]:
            existing_progress["processing"]["last_cleanup_notification"] = None

        # Actualizar la sección processing
        existing_progress["processing"].update(
            {
                "current_file": current_file,
                "total_files": total_files,  # Total de archivos escaneados
                "current_file_name": current_file_name,
                "percentage": percentage,
                "last_updated": datetime.now().isoformat(),
                "status": status,  # scanning, processing, completed, error
                "notified": False,  # Indica si ya se envió notificación para esta ejecución
                "over_100_notified": existing_progress["processing"].get("over_100_notified", False),
            }
        )

        # Actualizar files_new y files_found en las estadísticas
        self.stats.files_new = files_new
        self.stats.files_found = total_files

        # Actualizar estadísticas en la sección processing
        existing_progress["processing"]["stats"] = asdict(self.stats)
        existing_progress["processing"]["processed_files"] = self.processed_files

        try:
            save_progress(existing_progress)
        except Exception as e:
            self.logger.warning(f"Error guardando progreso en DB: {e}")

    def get_progress_info(self) -> Dict:
        """Obtiene información del progreso actual desde la DB"""
        try:
            data = load_progress()
            if not data:
                raise ValueError("No progress in DB")

            if "processing" in data:
                processing_data = data["processing"].copy()
                if "status" not in processing_data:
                    processing_data["status"] = "unknown"
                return processing_data
            else:
                if "status" not in data:
                    data["status"] = "unknown"
                return data
        except Exception:
            # Retornar estructura por defecto para la sección processing
            return {
                "current_file": 0,
                "total_files": 0,
                "current_file_name": "N/A",
                "percentage": 0,
                "last_updated": None,
                "status": "idle",
                "notified": False,
                "stats": asdict(self.stats),
                "processed_files": {},
            }

    def _check_hardware_acceleration_available(self) -> bool:
        """Verifica si la aceleración por hardware está disponible"""
        try:
            # Verifica dispositivo VAAPI
            if not Path(VAAPI_DEVICE_PATH).exists():
                self.logger.warning("Dispositivo VAAPI no encontrado")
                return False

            # Test simplificado: verificación de que ffmpeg pueda abrir el dispositivo VAAPI
            test_cmd = ["ffmpeg", "-hide_banner", "-hwaccels"]

            result = subprocess.run(
                test_cmd, capture_output=True, timeout=SHORT_TIMEOUT, encoding="utf-8", errors="replace"
            )

            if result.returncode == 0 and "vaapi" in result.stdout:
                self.logger.info("Aceleración VAAPI disponible en FFmpeg")
                return True
            else:
                self.logger.warning("VAAPI no disponible en FFmpeg")
                return False

        except Exception as e:
            self.logger.warning(f"Error verificando aceleración de hardware: {e}")
            return False

    def _remove_orphaned_compressed_files(self) -> int:
        """Elimina TODOS los archivos .compressed.mp4 al inicio del procesamiento.
        Estos archivos indican procesos interrumpidos/corruptos del procesamiento anterior.
        Retorna el número de archivos eliminados.
        """
        compressed_files = list(self.media_dir.rglob(f"*{COMPRESSED_FILE_SUFFIX}"))
        files_removed = 0

        for compressed_file in compressed_files:
            try:
                # Excluir archivos en carpetas de backup/eliminación
                if any(exclude in str(compressed_file) for exclude in ["/Bittorrent/", "/.Trash/", "/backup/"]):
                    continue

                file_size_mb = compressed_file.stat().st_size / (1024 * 1024)
                self.logger.warning(
                    f"Eliminando archivo .compressed.mp4 huérfano de proceso anterior: "
                    f"{compressed_file.name} ({file_size_mb:.1f}MB)"
                )
                compressed_file.unlink()
                files_removed += 1

            except Exception as e:
                self.logger.error(f"Error eliminando {compressed_file}: {e}")

        if files_removed > 0:
            self.logger.info(f"Total de archivos .compressed.mp4 huérfanos eliminados: {files_removed}")

        return files_removed


    def _clean_incomplete_compressed_files(self) -> Tuple[int, int]:
        """Limpia archivos .compressed.mp4 incompletos/corruptos y retorna (files_cleaned, files_added_to_pending)
        Se ejecuta siempre para mantener el sistema limpio.
        Detecta archivos corruptos mediante: tamaño < 10MB o validación con ffprobe
        """
        # Excluir archivos en carpetas temporales o de eliminación
        compressed_files_found = [
            f for f in self.media_dir.rglob(f"*{COMPRESSED_FILE_SUFFIX}") if not self._is_file_in_excluded_folder(f)
        ]

        if len(compressed_files_found) == 0:
            return 0, 0

        self.logger.info(
            f"{EmojiGenerator.magnifying_glass()} Buscando archivos {COMPRESSED_FILE_SUFFIX} incompletos/corruptos... Encontrados: {len(compressed_files_found)}"
        )

        files_cleaned = 0
        files_added_to_pending = 0

        for compressed_file in compressed_files_found:
            try:
                # Verifica si el archivo está corrupto
                is_corrupt = False
                corrupt_reason = ""

                # Verificación 1: Tamaño muy pequeño (< 10MB es sospechoso para archivos de video)
                file_size = compressed_file.stat().st_size
                if file_size < 10 * 1024 * 1024:  # 10MB
                    is_corrupt = True
                    corrupt_reason = f"muy pequeño ({file_size / (1024*1024):.1f}MB)"

                # Verificación 2: Validación con ffprobe si no es obviamente pequeño
                if not is_corrupt:
                    try:
                        probe_cmd = [
                            "ffprobe",
                            "-v",
                            "error",
                            "-show_entries",
                            "format=duration",
                            "-of",
                            "default=noprint_wrappers=1:nokey=1",
                            str(compressed_file),
                        ]
                        probe_result = subprocess.run(
                            probe_cmd, capture_output=True, timeout=10, encoding="utf-8", errors="replace"
                        )

                        # Si ffprobe falla o no retorna duración válida, está corrupto
                        if probe_result.returncode != 0:
                            is_corrupt = True
                            corrupt_reason = "no válido para ffprobe"
                        else:
                            duration_str = probe_result.stdout.strip()
                            if not duration_str or duration_str == "N/A":
                                is_corrupt = True
                                corrupt_reason = "sin duración válida"
                    except subprocess.TimeoutExpired:
                        is_corrupt = True
                        corrupt_reason = "timeout en validación"
                    except Exception as e:
                        is_corrupt = True
                        corrupt_reason = f"error de validación: {str(e)}"

                # Si el archivo NO está corrupto, saltarlo
                if not is_corrupt:
                    continue

                # ARCHIVO CORRUPTO DETECTADO - Buscar el original
                self.logger.warning(
                    f"{EmojiGenerator.wastebasket()}  Archivo corrupto detectado ({corrupt_reason}): {compressed_file.name}"
                )

                base_name = compressed_file.name.replace(COMPRESSED_FILE_SUFFIX, "")
                parent_dir = compressed_file.parent

                # Busca archivos con el mismo nombre base pero diferente extensión
                pattern = f"{base_name}.*"
                original_candidates = list(parent_dir.glob(pattern))

                # Filtrado para encontrar el archivo original (no .compressed.mp4)
                original_files = [f for f in original_candidates if not f.name.endswith(COMPRESSED_FILE_SUFFIX)]

                if original_files:
                    original_file = original_files[0]  # Toma el primero encontrado

                    # El estado vive en la BD por huella (no en failed-compression.txt)
                    original_rec = get_by_path(original_file)
                    if original_rec is not None and original_rec.status == "failed":
                        self.logger.warning(f"Archivo ya marcado como fallido, omitiendo: {original_file.name}")
                        compressed_file.unlink()  # Elimina el .compressed.mp4 pero NO lo reagrega a pendientes
                        files_cleaned += 1
                        continue

                    self.logger.info(f"{EmojiGenerator.refresh()} Archivo original encontrado: {original_file.name}")

                    # Elimina el archivo corrupto
                    compressed_file.unlink()
                    files_cleaned += 1

                    # Devolver el original a pendientes para reprocesarlo
                    # (add_pending conserva done/skipped/failed)
                    self._add_to_pending(original_file)
                    after = get_by_path(original_file)
                    if after is not None and after.status == "pending":
                        files_added_to_pending += 1
                        self.logger.info(
                            f"{EmojiGenerator.success()} Archivo agregado de vuelta a pendientes: {original_file.name}"
                        )

                else:
                    # No encuentra archivo original, elimina el temporal huérfano
                    self.logger.warning(
                        f"{EmojiGenerator.wastebasket()}  Archivo corrupto huérfano eliminado: {compressed_file.name}"
                    )
                    compressed_file.unlink()
                    files_cleaned += 1

            except Exception as e:
                self.logger.error(f"Error procesando archivo {compressed_file}: {e}")

        if files_cleaned > 0:
            self.logger.info(
                f"{EmojiGenerator.cleanup()} Limpieza completada: {files_cleaned} archivos corruptos eliminados, {files_added_to_pending} agregados a pendientes"
            )

        return files_cleaned, files_added_to_pending


    def scan_media_files(self) -> List[Path]:
        """Escanea archivos multimedia con pathlib optimizado"""
        self.logger.info("Iniciando escaneo de archivos multimedia...")

        # Verifica si hay progreso anterior incompleto
        existing_progress = self.get_progress_info()
        has_incomplete_progress = self._has_incomplete_progress(existing_progress)

        if has_incomplete_progress:
            self._handle_incomplete_progress(existing_progress)
        else:
            # Actualiza estado de progreso como escaneando
            self._save_progress_state(0, 1, "Escaneando archivos multimedia...", status="scanning")

        # Limpia archivos .compressed.mp4 incompletos
        self._clean_incomplete_compressed_files()

        # Carga de archivos completados para evitar reprocesamiento
        completed_files = self._load_completed_files()
        self.logger.info(f"Archivos completados cargados: {len(completed_files)}")

        # Carga archivos pendientes
        pending_files = self._get_pending_files()

        # Filtra archivos ya completados
        filtered_files = self._filter_completed_files(pending_files, completed_files)

        # Actualizar files_found con los archivos válidos filtrados
        self.stats.files_found = len(filtered_files)

        self.logger.info(f"Escaneo completado: {len(filtered_files)} archivos pendientes para procesar")

        # Actualiza files_found en el progreso
        self._update_progress_files_found(filtered_files, has_incomplete_progress)

        return filtered_files

    def _has_incomplete_progress(self, existing_progress: dict) -> bool:
        """Verifica si hay progreso anterior incompleto"""
        return (
            existing_progress.get("status") in ["processing", "scanning", "interrupted"]
            and existing_progress.get("percentage", 0) < 90
        )

    def _handle_incomplete_progress(self, existing_progress: dict):
        """Maneja el caso de progreso anterior incompleto"""
        self.logger.info(
            f"Detectado progreso anterior incompleto ({existing_progress.get('percentage', 0):.1f}%), preservando estado"
        )
        # No actualizar estado de progreso para no sobrescribir el anterior

    def _filter_completed_files(self, pending_files: List[Path], completed_files: set) -> List[Path]:
        """Filtra archivos que ya han sido completados"""
        filtered_files = []
        for file_path in pending_files:
            if str(file_path) not in completed_files:
                filtered_files.append(file_path)
            else:
                self.logger.info(f"Archivo ya procesado, omito: {file_path.name}")
        return filtered_files

    def _update_progress_files_found(self, filtered_files: List[Path], has_incomplete_progress: bool):
        """Actualiza la cantidad de archivos encontrados en el progreso"""
        if has_incomplete_progress:
            self._update_files_found_in_existing_progress(len(filtered_files))
        else:
            self._set_normal_progress_state(filtered_files)

    def _update_files_found_in_existing_progress(self, files_count: int):
        """Actualiza files_found en progreso existente sin cambiar el estado"""
        try:
            existing_full_progress = load_progress() or {}
            if "processing" not in existing_full_progress:
                existing_full_progress["processing"] = self._create_default_progress_structure()

            existing_full_progress["processing"]["stats"]["files_found"] = files_count

            save_progress(existing_full_progress)
        except Exception as e:
            self.logger.warning(f"Error actualizando files_found en progreso (DB): {e}")

    def _set_normal_progress_state(self, filtered_files: List[Path]):
        """Establece el estado de progreso normal para ejecuciones nuevas"""
        # Usar solo los archivos filtrados válidos
        total_files = len(filtered_files)

        if len(filtered_files) > 0:
            self._save_progress_state(0, total_files, f"{len(filtered_files)} archivos encontrados", status="scanned")
        else:
            # Incluso si no hay archivos filtrados, usar total_files para mantener consistencia
            self._save_progress_state(0, total_files, "Escaneo completado", status="scanned")

    def _create_default_progress_structure(self) -> dict:
        """Crea la estructura de progreso por defecto"""
        return {
            "current_file": 0,
            "total_files": 0,
            "current_file_name": "",
            "percentage": 0.0,
            "last_updated": datetime.now().isoformat(),
            "status": "idle",
            "notified": False,
            "stats": {
                "files_found": 0,
                "files_new": 0,
                "files_processed": 0,
                "files_compressed": 0,
                "files_renamed": 0,
                "files_skipped": 0,
                "total_original_size": 0,
                "total_compressed_size": 0,
                "errors": [],
                "no_spanish": [],
            },
            "processed_files": {},
        }

    def _validate_file_for_compression(self, file_path: Path) -> None:
        """
        Valida si el archivo necesita compresión con validaciones rápidas primero.

        Args:
            file_path: Ruta al archivo a validar.

        Raises:
            ValidationError: Si el archivo no es válido para compresión.
            FileNotFoundError: Si el archivo no existe.
        """
        # Validaciones rápidas primero
        if not file_path.exists():
            raise FileNotFoundError(f"Archivo no encontrado: {file_path}")

        try:
            stat = file_path.stat()
            file_size = stat.st_size

            # Verifica tamaño mínimo para compresión (archivos muy pequeños no necesitan compresión)
            if file_path.suffix.lower() == ".mp4" and file_size < 50 * 1024 * 1024:  # Menos de 50MB
                raise ValidationError("archivo_pequeno")

            # Verifica que no sea un archivo vacío o corrupto básicamente
            if file_size == 0:
                raise ValidationError(f"Archivo vacío: {file_path}")

        except OSError as e:
            raise ValidationError(f"Error accediendo al archivo: {file_path} - {str(e)}")

        # Validación con ffprobe (más costosa, pero necesaria)
        try:
            probe_cmd = [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                CSV_FORMAT_PARAM,
                str(file_path),
            ]
            probe_result = subprocess.run(
                probe_cmd, capture_output=True, timeout=MEDIUM_TIMEOUT, encoding="utf-8", errors="replace"
            )

            if probe_result.returncode != 0:
                raise ValidationError(f"Archivo corrupto o no válido: {file_path}")

            # Verifica que tenga duración
            duration_str = probe_result.stdout.strip()
            if not duration_str or duration_str == "N/A":
                raise ValidationError(f"Archivo sin duración válida: {file_path}")

            # Verifica que la duración sea razonable (más de 10 segundos)
            try:
                duration = float(duration_str)
                if duration < 10.0:
                    raise ValidationError(f"Archivo demasiado corto ({duration:.1f}s): {file_path}")
            except ValueError:
                raise ValidationError(f"Duración no válida: {file_path}")

        except subprocess.TimeoutExpired:
            raise ValidationError(f"Timeout validando archivo: {file_path}")
        except Exception as e:
            if isinstance(e, ValidationError):
                raise
            raise ValidationError(f"Error validando archivo: {file_path} - {str(e)}")

    def _get_video_codec(self, file_path: Path) -> str:
        """Detecta el codec de video del archivo"""
        try:
            probe_cmd = [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=codec_name",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(file_path),
            ]
            result = subprocess.run(
                probe_cmd, capture_output=True, timeout=SHORT_TIMEOUT, encoding="utf-8", errors="replace"
            )

            if result.returncode == 0:
                return result.stdout.strip().lower()
        except Exception as e:
            self.logger.warning(f"Error detectando codec: {e}")

        return ""

    def _get_video_bitrate(self, file_path: Path) -> Optional[Dict[str, int]]:
        """Obtiene información de bitrate del video"""
        try:
            probe_cmd = [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=bit_rate",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(file_path),
            ]
            result = subprocess.run(
                probe_cmd, capture_output=True, timeout=SHORT_TIMEOUT, encoding="utf-8", errors="replace"
            )

            if result.returncode == 0:
                bitrate_str = result.stdout.strip()
                if bitrate_str and bitrate_str != "N/A":
                    try:
                        bitrate_bps = int(bitrate_str)
                        return {"bitrate_kbps": bitrate_bps // 1000}
                    except ValueError:
                        pass
        except Exception as e:
            self.logger.warning(f"Error obteniendo bitrate: {e}")

        return None

    def _get_video_resolution(self, file_path: Path) -> Optional[Dict[str, Any]]:
        """Obtiene ancho/alto y pix_fmt del stream de video principal (para
        decisiones de GPU vs CPU y límites de memoria dinámicos en contenido
        4K/UHD o 10-bit, que VAAPI no puede manejar en todo el hardware)."""
        try:
            probe_cmd = [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height,pix_fmt,color_transfer",
                "-of",
                "csv=s=x:p=0",
                str(file_path),
            ]
            result = subprocess.run(
                probe_cmd, capture_output=True, timeout=SHORT_TIMEOUT, encoding="utf-8", errors="replace"
            )
            if result.returncode == 0 and result.stdout.strip():
                parts = result.stdout.strip().split("x")
                if len(parts) >= 4:
                    return {
                        "width": int(parts[0]),
                        "height": int(parts[1]),
                        "pix_fmt": parts[2],
                        "color_transfer": parts[3],
                    }
                if len(parts) == 3:
                    width, height, pix_fmt = parts
                    return {"width": int(width), "height": int(height), "pix_fmt": pix_fmt}
                if len(parts) == 2:
                    # Fallback por si algún build de ffprobe no reporta pix_fmt
                    return {"width": int(parts[0]), "height": int(parts[1]), "pix_fmt": ""}
        except Exception as e:
            self.logger.warning(f"Error obteniendo resolución de video: {e}")

        return None

    def _is_uhd_resolution(self, resolution: Optional[Dict[str, Any]]) -> bool:
        """True si la resolución detectada corresponde a 4K/UHD (2160p+)."""
        if not resolution:
            return False
        return es_uhd(resolution.get("width", 0), resolution.get("height", 0))

    def _is_10bit_pix_fmt(self, resolution: Optional[Dict[str, Any]]) -> bool:
        """True si el pix_fmt detectado es de 10 bits (yuv420p10le, p010le,
        etc)."""
        if not resolution:
            return False
        pix_fmt = (resolution.get("pix_fmt") or "").lower()
        return "10" in pix_fmt

    def _is_hdr_transfer(self, resolution: Optional[Dict[str, Any]]) -> bool:
        """True si el video usa una transferencia HDR (PQ o HLG)."""
        if not resolution:
            return False
        return (resolution.get("color_transfer") or "").lower() in HDR_COLOR_TRANSFERS

    def _downscale_size(self, resolution: Optional[Dict[str, Any]]) -> Optional[Tuple[int, int]]:
        """Tamaño de salida (ancho, alto) para contenido 4K/UHD, conservando
        la proporción dentro de 1920x1080. None si no hay que reescalar."""
        if not resolution or not self._is_uhd_resolution(resolution):
            return None
        width, height = resolution.get("width", 0), resolution.get("height", 0)
        if width <= 0 or height <= 0:
            return None
        factor = min(DOWNSCALE_MAX_WIDTH / width, DOWNSCALE_MAX_HEIGHT / height)
        # Dimensiones pares: requisito de yuv420p / nv12
        return int(width * factor) // 2 * 2, int(height * factor) // 2 * 2

    def _tonemap_filter(self, resolution: Optional[Dict[str, Any]]) -> str:
        """Cadena zscale+tonemap (software) de HDR a SDR bt709. Se usa la
        versión por software porque tonemap_vaapi exige metadatos de mastering
        display que no todos los archivos traen."""
        transfer = (resolution or {}).get("color_transfer", "smpte2084").lower()
        return (
            f"zscale=tin={transfer}:min=bt2020nc:pin=bt2020:rin=tv:t=linear:npl=100,"
            "format=gbrpf32le,zscale=p=bt709,tonemap=tonemap=mobius:desat=0,"
            "zscale=t=bt709:m=bt709:r=tv"
        )

    def _build_cpu_video_filter(self, resolution: Optional[Dict[str, Any]]) -> Optional[str]:
        """Filtro de video para el path CPU: reescala 4K/UHD a 1080p y aplica
        tonemapping si es HDR. None si el archivo no necesita filtro."""
        size = self._downscale_size(resolution)
        if not size:
            return None
        filters = [f"scale={size[0]}:{size[1]}"]
        if self._is_hdr_transfer(resolution):
            filters.append(self._tonemap_filter(resolution))
        filters.append("format=yuv420p")
        return ",".join(filters)

    def _map_text_subtitles(
        self,
        ffmpeg_cmd: List[str],
        sub_indices: List[int],
        subtitle_codecs: List[str],
        omitir_subtitulos: bool = False,
    ) -> int:
        """Agrega a ffmpeg_cmd los -map de los subtítulos de texto elegidos y devuelve cuántos son.

        La elección la hace mediajelly_politica.elegir_subtitulos: ninguno si el
        plan omite los subtítulos (archivo grande o UHD); si no, los de español
        que sean de texto o, si no hay ninguno en español, el primer subtítulo
        de texto disponible. PGS y demás subtítulos de imagen no se pueden
        convertir a mov_text.
        """
        elegidos = elegir_subtitulos(sub_indices, subtitle_codecs, omitir=omitir_subtitulos)
        if omitir_subtitulos:
            # Ninguno incrustado; el .srt externo no cambia.
            self.logger.debug("Archivo grande/UHD: no se mapea ningún subtítulo incrustado")
        elif sub_indices:
            for idx in sub_indices:
                if idx in elegidos:
                    continue
                codec = subtitle_codecs[idx] if idx < len(subtitle_codecs) else None
                self.logger.warning(f"Omitiendo subtítulo 0:s:{idx} (codec={codec}) - no apto para remux a mov_text")
        elif not elegidos:
            self.logger.debug("No se encontraron subtítulos textuales a mapear; omitiendo subtítulos")
        for idx in elegidos:
            ffmpeg_cmd.extend(["-map", f"0:s:{idx}?"])
        return len(elegidos)

    def _codec_subtitulos_args(
        self, sub_indices: List[int], subtitle_codecs: List[str], omitir_subtitulos: bool = False
    ) -> List[str]:
        """-c:s:K de cada subtítulo mapeado: copy si ya es mov_text, si no mov_text.

        Recodificar un mov_text lo pasa a microsegundos y un subtítulo de más
        de ~35 min (p. ej. el hueco entre subtítulos forzados) supera el máximo
        del MP4: "Application provided duration ... is invalid" y la compresión
        falla al final (Jason Bourne). Copiarlo conserva sus tiempos originales.
        """
        elegidos = elegir_subtitulos(sub_indices, subtitle_codecs, omitir=omitir_subtitulos)
        args = []
        for salida, idx in enumerate(elegidos):
            codec = (subtitle_codecs[idx] if idx < len(subtitle_codecs) else "") or ""
            args.extend([f"-c:s:{salida}", "copy" if codec.lower() == "mov_text" else "mov_text"])
        return args

    @staticmethod
    def _es_error_de_subtitulos(stderr: Optional[str]) -> bool:
        """True si ffmpeg falló por un subtítulo: se reintenta sin subtítulos incrustados."""
        if not stderr:
            return False
        return ("Could not find codec parameters" in stderr
                or "Application provided duration" in stderr)

    def _nombre_audio_args(self, salida: int, idx: int, nombres_audio: Optional[Dict[int, str]]) -> List[str]:
        """Nombre de la pista de salida (variante regional o título original).

        El MP4 descarta el título de una pista y solo guarda el idioma como
        ISO 639-2; el nombre va en handler_name, que es lo que conserva y lo que
        muestran Jellyfin y el Roku ("Español (Latinoamérica)").
        """
        nombre = (nombres_audio or {}).get(idx)
        if not nombre:
            return []
        return [f"-metadata:s:a:{salida}", f"handler_name={nombre}", f"-metadata:s:a:{salida}", f"title={nombre}"]

    def _build_remux_command(
        self,
        file_path: Path,
        temp_output: Path,
        audio_indices: List[int],
        sub_indices: List[int],
        audio_languages: Optional[Dict[int, str]] = None,
        omitir_subtitulos: bool = False,
        nombres_audio: Optional[Dict[int, str]] = None,
    ) -> List[str]:
        """Construye comando ffmpeg para remux (sin recodificación) - Para archivos AV1"""
        if audio_languages is None:
            audio_languages = {}

        # Asegurarnos de que los códigos de idioma sean ISO 639-2 (tres letras) para MP4
        audio_languages = self._ensure_three_letter_codes(audio_languages)

        ffmpeg_cmd = [
            "ffmpeg",
            "-hide_banner",
            "-y",
            "-probesize",
            "100M",
            "-analyzeduration",
            "100M",
            "-i",
            str(file_path),
            "-c:v",
            "copy",  # Copiar video sin recodificar
            "-max_muxing_queue_size",
            "1024",
        ]

        # Mapeo de streams de video
        ffmpeg_cmd.extend(["-map", "0:v:0"])

        # Audio: mapear español si existe, sino el primero
        audio_map_count = 0
        # Logging de idiomas que se aplicarán a metadatos
        if audio_languages:
            self.logger.debug(f"{EmojiGenerator.clipboard()} Remux: idiomas de audio para metadata: {audio_languages}")

        # Detectar el códec de las pistas de audio que se mapean (un solo
        # ffprobe para todas). El -c:a vale para todas: se copia solo si TODAS
        # son AAC. Se pide también el index para que cada línea sea una pista
        # aunque el códec venga vacío (la posición es el índice relativo).
        detected_codec = ""
        try:
            probe_cmd = [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "a",
                "-show_entries",
                "stream=index,codec_name",
                "-of",
                "csv=p=0",
                str(file_path),
            ]
            probe_res = subprocess.run(probe_cmd, capture_output=True, text=True, timeout=SHORT_TIMEOUT)
            codecs_audio = []
            for linea in probe_res.stdout.splitlines():
                if not linea.strip():
                    continue
                partes = [p.strip() for p in linea.split(",")]
                codecs_audio.append(partes[1].lower() if len(partes) > 1 else "")
            elegidos = [codecs_audio[i] for i in (audio_indices or [0]) if i < len(codecs_audio)]
            if elegidos:
                otros = [codec for codec in elegidos if codec != "aac"]
                detected_codec = otros[0] if otros else "aac"
            self.logger.debug(f"Detected audio codec={detected_codec} for {file_path.name}")
        except Exception:
            detected_codec = ""

        for idx in audio_indices:
            ffmpeg_cmd.extend(["-map", f"0:a:{idx}"])
            # Aplicar etiqueta de idioma si está disponible
            if idx in audio_languages:
                ffmpeg_cmd.extend([f"-metadata:s:a:{audio_map_count}", f"language={audio_languages[idx]}"])
            ffmpeg_cmd.extend(self._nombre_audio_args(audio_map_count, idx, nombres_audio))
            audio_map_count += 1

        if not audio_indices:
            ffmpeg_cmd.extend(["-map", "0:a:0"])
            ffmpeg_cmd.extend(self._nombre_audio_args(0, 0, nombres_audio))
            if 0 in audio_languages:
                lang_code = audio_languages[0]
                self.logger.info(f"  Aplicando metadata language={lang_code} al audio stream 0")
                ffmpeg_cmd.extend(["-metadata:s:a:0", f"language={lang_code}"])
            else:
                self.logger.warning(f"  No hay idioma disponible para audio stream 0")

        # Copiar el audio solo si todas las pistas ya son AAC; si no, AAC
        # estéreo para todas, igual que los constructores GPU y CPU.
        if detected_codec == "aac":
            ffmpeg_cmd.extend(["-c:a", "copy"])
        else:
            ffmpeg_cmd.extend(["-c:a", "aac", "-b:a", "256k", "-ac", "2", "-ar", "48000"])

        # Subtítulos: mapear SOLO subtítulos textuales (subrip/ass/etc.).
        # Evitar PGS (hdmv_pgs_subtitle) ya que no se pueden convertir a mov_text.
        mapped_subs = 0
        try:
            probe_subs_cmd = [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "s",
                "-show_entries",
                "stream=codec_name",
                "-of",
                "csv=p=0",
                str(file_path),
            ]
            probe_subs = subprocess.run(probe_subs_cmd, capture_output=True, text=True, timeout=SHORT_TIMEOUT)
            subtitle_codecs = [l.strip() for l in probe_subs.stdout.splitlines() if l.strip()]
        except Exception:
            subtitle_codecs = []

        mapped_subs += self._map_text_subtitles(ffmpeg_cmd, sub_indices, subtitle_codecs, omitir_subtitulos)

        # Subtítulos: mov_text se copia; el resto se convierte a mov_text
        if mapped_subs > 0:
            ffmpeg_cmd.extend(self._codec_subtitulos_args(sub_indices, subtitle_codecs, omitir_subtitulos))

        # Copiar metadatos
        ffmpeg_cmd.extend(["-map_metadata", "0"])

        # Configuración final
        ffmpeg_cmd.extend(MARCA_ARGS)
        ffmpeg_cmd.extend(["-movflags", MOVFLAGS_FASTSTART, str(temp_output)])

        return ffmpeg_cmd

    def _build_ffmpeg_command(
        self,
        file_path: Path,
        temp_output: Path,
        audio_indices: List[int],
        sub_indices: List[int],
        audio_languages: Optional[Dict[int, str]] = None,
        resolution: Optional[Dict[str, Any]] = None,
        threads: Optional[int] = None,
        omitir_subtitulos: bool = False,
        nombres_audio: Optional[Dict[int, str]] = None,
    ) -> List[str]:
        """Construye comando ffmpeg optimizado"""
        if audio_languages is None:
            audio_languages = {}

        # Asegurarnos de que los códigos de idioma sean ISO 639-2 (tres letras) para MP4
        audio_languages = self._ensure_three_letter_codes(audio_languages)

        downscale_size = self._downscale_size(resolution)
        needs_tonemap = bool(downscale_size) and self._is_hdr_transfer(resolution)

        ffmpeg_cmd = ["ffmpeg", "-hide_banner", "-y", "-probesize", "100M", "-analyzeduration", "100M"]
        if needs_tonemap:
            # El tonemapping baja los frames a memoria (hwdownload) y los
            # vuelve a subir (hwupload), y hwupload necesita un dispositivo
            # con nombre declarado para los filtros.
            ffmpeg_cmd.extend(
                [
                    "-init_hw_device",
                    f"vaapi=va:{VAAPI_DEVICE_PATH}",
                    "-filter_hw_device",
                    "va",
                    "-hwaccel",
                    "vaapi",
                    "-hwaccel_device",
                    "va",
                ]
            )
        else:
            ffmpeg_cmd.extend(["-hwaccel", "vaapi", "-hwaccel_device", VAAPI_DEVICE_PATH])
        ffmpeg_cmd.extend(["-hwaccel_output_format", "vaapi", "-i", str(file_path)])

        if downscale_size:
            # 4K/UHD: decodificar y reescalar a 1080p en GPU. Si además es HDR,
            # el tonemapping se hace por software sobre el frame ya reducido.
            width, height = downscale_size
            if needs_tonemap:
                hw_fmt, sw_fmt = ("p010", "p010le") if self._is_10bit_pix_fmt(resolution) else ("nv12", "nv12")
                video_filter = (
                    f"scale_vaapi=w={width}:h={height}:format={hw_fmt},hwdownload,format={sw_fmt},"
                    f"{self._tonemap_filter(resolution)},format=nv12,hwupload"
                )
            else:
                video_filter = f"scale_vaapi=w={width}:h={height}:format=nv12"
            ffmpeg_cmd.extend(["-vf", video_filter])
        # Contenido 10-bit (yuv420p10le, p010le, etc.): h264_vaapi sólo puede
        # codificar superficies de 8-bit. Confirmado en este hardware que hay
        # que convertir explícitamente vía VPP (scale_vaapi=format=nv12)
        # antes de encodear, o falla con "No usable encoding profile found".
        # No depende de la resolución: se aplica igual a 1080p que a 4K.
        elif self._is_10bit_pix_fmt(resolution):
            ffmpeg_cmd.extend(["-vf", "scale_vaapi=format=nv12"])

        ffmpeg_cmd.extend(
            [
                "-c:v",
                "h264_vaapi",
                "-qp",
                "28",
                "-low_power",
                "1",
                "-max_muxing_queue_size",
                "1024",
            ]
        )
        if threads:
            ffmpeg_cmd.extend(["-threads", str(threads)])

        # Mapeo de streams
        # Logging de idiomas que se aplicarán a metadatos
        if audio_languages:
            self.logger.debug(f"{EmojiGenerator.clipboard()} FFmpeg: idiomas de audio para metadata: {audio_languages}")
        ffmpeg_cmd.extend(["-map", "0:v:0"])  # Video

        # Audio: mapear español si existe, sino el primero
        audio_map_count = 0
        if audio_indices:
            for idx in audio_indices:
                ffmpeg_cmd.extend(["-map", f"0:a:{idx}"])
                # Aplicar etiqueta de idioma si está disponible
                if idx in audio_languages:
                    ffmpeg_cmd.extend([f"-metadata:s:a:{audio_map_count}", f"language={audio_languages[idx]}"])
                ffmpeg_cmd.extend(self._nombre_audio_args(audio_map_count, idx, nombres_audio))
                audio_map_count += 1
        else:
            ffmpeg_cmd.extend(["-map", "0:a:0"])  # Primer audio
            ffmpeg_cmd.extend(self._nombre_audio_args(0, 0, nombres_audio))
            # Aplicar etiqueta de idioma al primer audio si está disponible
            if 0 in audio_languages:
                lang_code = audio_languages[0]
                self.logger.info(f"  Aplicando metadata language={lang_code} al audio stream 0")
                ffmpeg_cmd.extend(["-metadata:s:a:0", f"language={lang_code}"])
            else:
                self.logger.warning(f"  No hay idioma disponible para audio stream 0")

        # Subtítulos: mapear SOLO subtítulos textuales (subrip/ass/etc.). Evitar PGS.
        mapped_subs = 0
        try:
            probe_subs_cmd = [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "s",
                "-show_entries",
                "stream=codec_name",
                "-of",
                "csv=p=0",
                str(file_path),
            ]
            probe_subs = subprocess.run(probe_subs_cmd, capture_output=True, text=True, timeout=SHORT_TIMEOUT)
            subtitle_codecs = [l.strip() for l in probe_subs.stdout.splitlines() if l.strip()]
        except Exception:
            subtitle_codecs = []

        mapped_subs += self._map_text_subtitles(ffmpeg_cmd, sub_indices, subtitle_codecs, omitir_subtitulos)

        # Audio config
        ffmpeg_cmd.extend(["-c:a", "aac", "-b:a", "256k", "-ac", "2", "-ar", "48000"])

        # Subtítulos: mov_text se copia; el resto se convierte a mov_text
        if mapped_subs > 0:
            ffmpeg_cmd.extend(self._codec_subtitulos_args(sub_indices, subtitle_codecs, omitir_subtitulos))

        # Copiar metadatos principales
        ffmpeg_cmd.extend(["-map_metadata", "0"])

        # Configuración final
        ffmpeg_cmd.extend(MARCA_ARGS)
        ffmpeg_cmd.extend(["-movflags", MOVFLAGS_FASTSTART, "-avoid_negative_ts", "make_zero", str(temp_output)])

        return ffmpeg_cmd

    def _build_fallback_ffmpeg_command(
        self,
        file_path: Path,
        temp_output: Path,
        audio_indices: List[int],
        sub_indices: List[int],
        audio_languages: Optional[Dict[int, str]] = None,
        threads: Optional[int] = None,
        resolution: Optional[Dict[str, Any]] = None,
        omitir_subtitulos: bool = False,
        nombres_audio: Optional[Dict[int, str]] = None,
    ) -> List[str]:
        """Construye comando ffmpeg fallback sin aceleración de hardware"""
        if audio_languages is None:
            audio_languages = {}

        # Asegurarnos de que los códigos de idioma sean ISO 639-2 (tres letras) para MP4
        audio_languages = self._ensure_three_letter_codes(audio_languages)

        ffmpeg_cmd = [
            "ffmpeg",
            "-hide_banner",
            "-y",
            "-probesize",
            "100M",
            "-analyzeduration",
            "100M",
            "-i",
            str(file_path),
        ]

        # Video config
        ffmpeg_cmd.extend(["-c:v", "libx264", "-preset", "fast", "-crf", "23", "-map", "0:v:0"])  # Más rápido
        video_filter = self._build_cpu_video_filter(resolution)
        if video_filter:
            ffmpeg_cmd.extend(["-vf", video_filter])
        if threads:
            ffmpeg_cmd.extend(["-threads", str(threads)])

        # Audio: mapear español si existe, sino el primero
        audio_map_count = 0
        # Logging de idiomas que se aplicarán a metadatos
        if audio_languages:
            self.logger.debug(f"{EmojiGenerator.clipboard()} Fallback FFmpeg: idiomas de audio para metadata: {audio_languages}")
        if audio_indices:
            for idx in audio_indices:
                ffmpeg_cmd.extend(["-map", f"0:a:{idx}"])
                # Aplicar etiqueta de idioma si está disponible
                if idx in audio_languages:
                    ffmpeg_cmd.extend([f"-metadata:s:a:{audio_map_count}", f"language={audio_languages[idx]}"])
                ffmpeg_cmd.extend(self._nombre_audio_args(audio_map_count, idx, nombres_audio))
                audio_map_count += 1
        else:
            ffmpeg_cmd.extend(["-map", "0:a:0"])  # Primer audio
            ffmpeg_cmd.extend(self._nombre_audio_args(0, 0, nombres_audio))
            # Aplicar etiqueta de idioma al primer audio si está disponible
            if 0 in audio_languages:
                lang_code = audio_languages[0]
                self.logger.info(f"  Aplicando metadata language={lang_code} al audio stream 0")
                ffmpeg_cmd.extend(["-metadata:s:a:0", f"language={lang_code}"])
            else:
                self.logger.warning(f"  No hay idioma disponible para audio stream 0")

        # Subtítulos: mapear solo subtítulos textuales (evitar PGS)
        try:
            probe_subs_cmd = [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "s",
                "-show_entries",
                "stream=codec_name",
                "-of",
                "csv=p=0",
                str(file_path),
            ]
            probe_subs = subprocess.run(probe_subs_cmd, capture_output=True, text=True, timeout=SHORT_TIMEOUT)
            subtitle_codecs = [l.strip() for l in probe_subs.stdout.splitlines() if l.strip()]
        except Exception:
            subtitle_codecs = []

        mapped_subs = 0

        mapped_subs += self._map_text_subtitles(ffmpeg_cmd, sub_indices, subtitle_codecs, omitir_subtitulos)

        # Audio config
        ffmpeg_cmd.extend(["-c:a", "aac", "-b:a", "256k", "-ac", "2", "-ar", "48000"])

        # Subtítulos: mov_text se copia; el resto se convierte a mov_text
        if mapped_subs > 0:
            ffmpeg_cmd.extend(self._codec_subtitulos_args(sub_indices, subtitle_codecs, omitir_subtitulos))

        # Copiar metadatos principales
        ffmpeg_cmd.extend(["-map_metadata", "0"])

        # Final config
        ffmpeg_cmd.extend(MARCA_ARGS)
        ffmpeg_cmd.extend(["-movflags", MOVFLAGS_FASTSTART, "-avoid_negative_ts", "make_zero", str(temp_output)])

        return ffmpeg_cmd

    def _build_ffmpeg_command_no_subtitles(
        self,
        file_path: Path,
        temp_output: Path,
        audio_indices: List[int],
        audio_languages: Optional[Dict[int, str]] = None,
        threads: Optional[int] = None,
        resolution: Optional[Dict[str, Any]] = None,
        nombres_audio: Optional[Dict[int, str]] = None,
    ) -> List[str]:
        """Construye comando ffmpeg sin subtítulos para archivos con subtítulos corruptos"""
        if audio_languages is None:
            audio_languages = {}

        audio_languages = self._ensure_three_letter_codes(audio_languages)

        ffmpeg_cmd = [
            "ffmpeg",
            "-hide_banner",
            "-y",
            "-probesize",
            "100M",
            "-analyzeduration",
            "100M",
            "-i",
            str(file_path),
            "-c:v",
            "libx264",
            "-preset",
            "fast",
            "-crf",
            "23",
            "-map",
            "0:v:0",
        ]
        video_filter = self._build_cpu_video_filter(resolution)
        if video_filter:
            ffmpeg_cmd.extend(["-vf", video_filter])
        if threads:
            ffmpeg_cmd.extend(["-threads", str(threads)])

        audio_map_count = 0
        if audio_languages:
            self.logger.debug(f"{EmojiGenerator.clipboard()} No-subs FFmpeg: idiomas de audio para metadata: {audio_languages}")

        if audio_indices:
            for idx in audio_indices:
                ffmpeg_cmd.extend(["-map", f"0:a:{idx}"])
                if idx in audio_languages:
                    ffmpeg_cmd.extend([f"-metadata:s:a:{audio_map_count}", f"language={audio_languages[idx]}"])
                ffmpeg_cmd.extend(self._nombre_audio_args(audio_map_count, idx, nombres_audio))
                audio_map_count += 1
        else:
            ffmpeg_cmd.extend(["-map", "0:a:0"])
            ffmpeg_cmd.extend(self._nombre_audio_args(0, 0, nombres_audio))
            if 0 in audio_languages:
                lang_code = audio_languages[0]
                self.logger.info(f"  Aplicando metadata language={lang_code} al audio stream 0")
                ffmpeg_cmd.extend(["-metadata:s:a:0", f"language={lang_code}"])
            else:
                self.logger.warning(f"  No hay idioma disponible para audio stream 0")

        ffmpeg_cmd.extend(["-c:a", "aac", "-b:a", "256k", "-ac", "2", "-ar", "48000"])
        ffmpeg_cmd.extend(["-map_metadata", "0"])
        ffmpeg_cmd.extend(MARCA_ARGS)
        ffmpeg_cmd.extend(["-movflags", MOVFLAGS_FASTSTART, "-avoid_negative_ts", "make_zero", str(temp_output)])

        return ffmpeg_cmd

    def _validate_compressed_file(self, compressed_file: Path) -> Tuple[bool, str]:
        """Valida la integridad del archivo comprimido de forma simplificada"""
        try:
            # Verifica que el archivo exista y tenga tamaño
            if not compressed_file.exists() or compressed_file.stat().st_size == 0:
                return False, "Archivo no existe o está vacío"

            # Verifica integridad básica con ffprobe
            probe_cmd = ["ffprobe", "-v", "quiet", "-show_format", str(compressed_file)]

            result = subprocess.run(
                probe_cmd, capture_output=True, timeout=SHORT_TIMEOUT, encoding="utf-8", errors="replace"
            )

            if result.returncode != 0:
                return False, "FFprobe falló: archivo corrupto"

            # Verifica que tenga duración razonable
            duration_cmd = [
                "ffprobe",
                "-v",
                "quiet",
                "-show_entries",
                "format=duration",
                "-of",
                CSV_FORMAT_PARAM,
                str(compressed_file),
            ]

            duration_result = subprocess.run(
                duration_cmd, capture_output=True, timeout=SHORT_TIMEOUT, encoding="utf-8", errors="replace"
            )

            if duration_result.returncode == 0:
                duration_str = duration_result.stdout.strip()
                try:
                    duration = float(duration_str)
                    if duration < 10.0:
                        return False, f"Archivo demasiado corto ({duration:.1f}s)"
                except ValueError:
                    pass  # No crítico si no se puede leer la duración

            return True, "Archivo válido"

        except subprocess.TimeoutExpired:
            return False, "Timeout validando archivo"
        except Exception as e:
            return False, f"Error validando: {str(e)}"

    def _process_compression_result(
        self,
        process: subprocess.CompletedProcess,
        file_path: Path,
        temp_output: Path,
        elapsed_time: float,
        used_gpu: bool = True,
    ) -> Dict:
        """
        Procesa el resultado del intento de compresión.

        Evalúa el código de retorno y el archivo de salida para determinar éxito o fallo.

        Args:
            process: Resultado del proceso subprocess.run.
            file_path: Ruta del archivo original.
            temp_output: Ruta del archivo temporal de salida.
            elapsed_time: Tiempo transcurrido en segundos.
            used_gpu: Si se usó GPU en el intento.

        Returns:
            Dict con el resultado del procesamiento.
        """
        if process.returncode == 0 and temp_output.exists() and temp_output.stat().st_size > 1024:  # Mínimo 1KB
            return self._handle_successful_compression(temp_output, file_path, elapsed_time, used_gpu)
        else:
            return self._handle_failed_compression(process, file_path, temp_output)

    def _handle_successful_compression(
        self, temp_output: Path, file_path: Path, elapsed_time: float, used_gpu: bool
    ) -> Dict:
        """
        Maneja el caso de una compresión exitosa.

        Orquesta la validación y finalización del proceso de compresión.

        Args:
            temp_output: Ruta del archivo comprimido temporal.
            file_path: Ruta del archivo original.
            elapsed_time: Tiempo de procesamiento en segundos.
            used_gpu: Si se usó GPU.

        Returns:
            Dict con el resultado final y estadísticas.
        """
        # Validación
        is_valid, validation_msg = self._validate_compressed_output(temp_output, file_path)

        if not is_valid:
            return self._handle_validation_failure(temp_output, file_path, validation_msg)

        self.logger.info(f"Validación exitosa para {file_path.name}: {validation_msg}")

        # Comparación de tamaños
        original_size = file_path.stat().st_size
        compressed_size = temp_output.stat().st_size

        if compressed_size >= original_size:
            return self._finalize_compression_larger(
                temp_output, file_path, used_gpu, original_size, compressed_size
            )
        else:
            return self._finalize_compression_smaller(
                temp_output, file_path, used_gpu, original_size, compressed_size, elapsed_time
            )

    def _validate_compressed_output(self, temp_output: Path, file_path: Path) -> Tuple[bool, str]:
        """
        Valida el archivo comprimido generado.

        Args:
            temp_output: Ruta del archivo temporal.
            file_path: Ruta del archivo original (para contexto).

        Returns:
            Tuple[bool, str]: (Es válido, Mensaje de validación/error).
        """
        return self._validate_compressed_file(temp_output)

    def _handle_validation_failure(self, temp_output: Path, file_path: Path, validation_msg: str) -> Dict:
        """
        Maneja el fallo de validación del archivo comprimido.

        Args:
            temp_output: Ruta del archivo temporal.
            file_path: Ruta del archivo original.
            validation_msg: Mensaje de error de validación.

        Returns:
            Dict con el resultado de error.
        """
        self.logger.error(f"Archivo comprimido inválido para {file_path.name}: {validation_msg}")

        if temp_output.exists():
            temp_output.unlink()

        # El fallo se anota en la BD desde _update_stats_from_result (record_failure).
        return {
            "compressed": False,
            "renamed": False,
            "success": True, # El proceso terminó "bien" pero la validación falló
            "error": f"Archivo comprimido corrupto: {validation_msg}",
            "no_spanish": False,
            "skipped": False,
        }

    def _finalize_compression_larger(
        self, temp_output: Path, file_path: Path, used_gpu: bool, original_size: int, compressed_size: int
    ) -> Dict:
        """
        Finaliza el proceso cuando el archivo comprimido es más grande que el original.

        En este caso, se renombra a .mp4 (contenedor estándar) pero se mantiene la calidad/tamaño.
        """
        # Calcular la diferencia porcentual
        size_difference_percent = ((compressed_size - original_size) / original_size) * 100

        # Si la diferencia es mínima (< 2%), considerar como exitoso
        if size_difference_percent < 2.0:
            method_str = "GPU" if used_gpu else "CPU"
            self.logger.info(
                f"Compresión efectiva con diferencia mínima ({method_str}): {file_path.name} (+{size_difference_percent:.1f}%)"
            )

            # Renombrar a .mp4
            final_name = file_path.with_suffix(".mp4")
            temp_output.replace(final_name)

            if file_path != final_name and file_path.exists():
                file_path.unlink()

            # Trasladar el estado a la huella del archivo reescrito
            self._record_rewrite(final_name)

            # Marcar como completado
            self._mark_as_completed(final_name)

            return {
                "compressed": True,  # Considerar como comprimido exitosamente
                "renamed": True,
                "success": True,
                "error": "",
                "no_spanish": False,
                "skipped": False,
                "original_size": original_size,
                "compressed_size": compressed_size
            }
        else:
            # Diferencia significativa, proceder con lógica original
            method_str = "GPU" if used_gpu else "CPU"
            self.logger.info(
                f"Archivo comprimido es mayor, pero renombrando a MP4 con metadatos ({method_str}): {file_path.name} (+{size_difference_percent:.1f}%)"
            )

            # Renombrar a .mp4 con metadatos aplicados
            final_name = file_path.with_suffix(".mp4")
            temp_output.replace(final_name)

            if file_path != final_name and file_path.exists():
                file_path.unlink()  # Eliminar el original si el nombre cambió

            # Trasladar el estado a la huella del archivo reescrito
            self._record_rewrite(final_name)

            # Marcar como completado
            self._mark_as_completed(final_name)

            return {
                "compressed": True, # Contar como procesado
                "renamed": True,
                "success": True,
                "error": "",
                "no_spanish": False,
                "skipped": False,
                "original_size": original_size,
                "compressed_size": compressed_size
            }

    def _finalize_compression_smaller(
        self, temp_output: Path, file_path: Path, used_gpu: bool, original_size: int, compressed_size: int, elapsed_time: float
    ) -> Dict:
        """
        Finaliza el proceso cuando la compresión fue efectiva (tamaño reducido).
        """
        reduction_percent = ((original_size - compressed_size) / original_size) * 100
        method_str = "GPU" if used_gpu else "CPU"
        self.logger.info(
            f"Compresión {method_str} exitosa: {file_path.name} ({elapsed_time:.1f}s, -{reduction_percent:.1f}%)"
        )

        # Crear el nombre final con extensión .mp4
        final_name = file_path.with_suffix(".mp4")

        # Renombrar el archivo comprimido
        temp_output.rename(final_name)

        # Si el archivo original no es .mp4, eliminarlo
        if file_path.suffix.lower() != ".mp4":
            self._delete_original_file(file_path)
        else:
            self.logger.info(f"Archivo original es .mp4, manteniendo: {file_path.name}")

        # Trasladar el estado a la huella del archivo reescrito (si el original
        # era .mkv y se borró, la fila pasa a apuntar a final_name)
        self._record_rewrite(final_name)

        # Marcar como completado
        self._mark_as_completed(final_name)

        return {
            "compressed": True,
            "renamed": False,
            "success": True,
            "error": "",
            "no_spanish": False,
            "skipped": False,
            "original_size": original_size,
            "compressed_size": compressed_size
        }

    def _delete_original_file(self, file_path: Path):
        """Elimina el archivo original de forma segura."""
        self.logger.info(f"Eliminando archivo original: {file_path.name}")
        try:
            file_path.unlink()
            self.logger.info(f"Archivo original eliminado exitosamente: {file_path.name}")
        except Exception as e:
            self.logger.error(f"Error eliminando archivo original {file_path}: {e}")

    def _record_rewrite(self, final_name: Path) -> None:
        """Pasa el estado de la huella original (guardada en compress_single_file)
        a la del archivo reescrito en final_name.

        No traslada los idiomas por stream: la salida recomprimida puede tener
        otro orden de pistas y las etiquetas ya van escritas en el archivo."""
        original_fp = getattr(self, "_original_fp", None)
        if not original_fp:
            self.logger.warning(f"{EmojiGenerator.warning_msg()} Sin huella original para {final_name.name}; se registra como nuevo")
            return
        try:
            record_rewrite(original_fp, final_name, carry_languages=False)
        except Exception as e:
            self.logger.error(f"Error trasladando el estado a {final_name}: {e}")

    def _mark_as_completed(self, final_name: Path):
        """Marca el archivo como completado (done) en la BD.

        Si alguna pista de audio quedó sin idioma detectado, se marca done igual
        y se avisa: el detector de idiomas analiza los archivos done con und y
        escribe la etiqueta. Devolverlo a pending haría que se recomprimiera en
        cada ciclo. `processed_files` solo alimenta el progreso del notificador.
        """
        undetected_audio = False
        try:
            _has_spanish, _audio_indices, _sub_indices, audio_languages = self.detect_language_streams(final_name)
            undetected_audio = any(
                not lang or str(lang).strip() == "" or str(lang).lower() == "und"
                for lang in (audio_languages or {}).values()
            )
        except Exception as e:
            undetected_audio = True
            self.logger.warning(f"{EmojiGenerator.warning_msg()} Error verificando idioma antes de marcar completado: {e}")

        if undetected_audio:
            self.logger.warning(
                f"{EmojiGenerator.warning_msg()} Archivo sin idioma detectado, se marca completado; "
                f"el detector de idiomas lo re-etiquetará: {final_name.name}"
            )
            try:
                self.no_spanish_logger.info(str(final_name))
            except Exception:
                pass
            try:
                self.stats.no_spanish.append(str(final_name))
            except Exception:
                pass

        mark_completed(str(final_name))

        self.processed_files[str(final_name)] = {
            "status": "success",
            "timestamp": datetime.now().isoformat(),
            "label": final_name.suffix.lower(),
        }

    def _handle_failed_compression(
        self, process: subprocess.CompletedProcess, file_path: Path, temp_output: Path
    ) -> Dict:
        """
        Maneja el caso de una compresión fallida.

        Registra el error, limpia archivos temporales y actualiza la lista de fallos.

        Args:
            process: Resultado del proceso subprocess.run.
            file_path: Ruta del archivo original.
            temp_output: Ruta del archivo temporal de salida.

        Returns:
            Dict con detalles del error.
        """
        error_msg = self._generate_compression_error_message(process, file_path, temp_output)

        # Adjuntar un snippet del stderr de ffmpeg para diagnóstico.
        stderr_snippet = ""
        try:
            if process and getattr(process, "stderr", None):
                lines = process.stderr.strip().splitlines()
                head = lines[:3]
                tail = lines[-10:] if len(lines) > 3 else []
                combined = head + (["[...]"] if len(lines) > 13 else []) + [
                    line for line in tail if line not in head
                ]
                stderr_snippet = " | ".join(combined)
                error_msg = f"{error_msg} | ffmpeg-stderr: {stderr_snippet}"
                self.logger.debug(f"FFmpeg stderr completo para {file_path.name}:\n{process.stderr}")
        except Exception:
            pass

        if temp_output.exists():
            temp_output.unlink()

        # NOTA: No marcar como fallido aquí para permitir fallbacks (CPU / SAFE).
        # El fallo se anota en la BD desde _update_stats_from_result.

        return {
            "compressed": False,
            "renamed": False,
            "success": False,
            "error": error_msg,
            "no_spanish": False,
            "skipped": False,
        }

    def _generate_compression_error_message(
        self, process: subprocess.CompletedProcess, file_path: Path, temp_output: Path
    ) -> str:
        """Genera un mensaje de error descriptivo para fallos de compresión."""
        if process.returncode == 0:
            if temp_output.exists():
                return f"Compresión aparentemente exitosa pero archivo muy pequeño o corrupto: {file_path} (tamaño: {temp_output.stat().st_size} bytes)"
            else:
                return f"Compresión aparentemente exitosa pero archivo no creado: {file_path}"

        if process.returncode == 124:
            return f"Timeout alcanzado ({FFMPEG_TIMEOUT/3600:.1f}h): {file_path}"
        # Detectar si el proceso fue terminado por una señal (retcode negativo)
        if process.returncode < 0:
            sig = -process.returncode
            if sig == 9:
                return f"Falló compresión (terminado por señal SIGKILL - posible OOM o kill): {file_path}"
            return f"Falló compresión (terminado por señal {sig}): {file_path}"

        return f"Falló compresión (código {process.returncode}): {file_path}"

    def _handle_timeout_error(self, result: Dict, file_path: Path, temp_output: Optional[Path]) -> None:
        """Maneja errores de timeout en la compresión"""
        error_msg = f"Timeout alcanzado ({FFMPEG_TIMEOUT/3600:.1f}h): {file_path}"
        result.update(
            {
                "success": False,
                "error": error_msg,
                "compressed": False,
                "renamed": False,
                "no_spanish": False,
                "skipped": False,
            }
        )

        if temp_output and temp_output.exists():
            temp_output.unlink()

        self.logger.error(error_msg)

    def _handle_unexpected_error(self, result: Dict, file_path: Path, exception: Exception, temp_output: Optional[Path]) -> None:
        """Maneja errores inesperados durante la compresión"""
        error_msg = f"Error inesperado procesando {file_path}: {str(exception)}"
        result.update(
            {
                "success": False,
                "error": error_msg,
                "compressed": False,
                "renamed": False,
                "no_spanish": False,
                "skipped": False,
            }
        )

        if temp_output and temp_output.exists():
            temp_output.unlink()

        self.logger.error(error_msg)
        self.logger.error(f"Traceback completo: {exception}", exc_info=True)

    def _log_no_spanish_info(self, file_path: Path, audio_indices: List[int], sub_indices: List[int]) -> None:
        """Loggea información cuando no se detecta español en el archivo"""
        self.logger.warning(f"No se detectó audio/subtítulos en español: {file_path.name}")
        if audio_indices:
            self.logger.info(f"  Pistas de audio detectadas: {', '.join(map(str, audio_indices))}")
        else:
            self.logger.info("  No se detectaron pistas de audio")
        if sub_indices:
            self.logger.info(f"  Pistas de subtítulos detectadas: {', '.join(map(str, sub_indices))}")
        else:
            self.logger.info("  No se detectaron pistas de subtítulos")

    def _fingerprint_for(self, file_path: Path) -> Optional[str]:
        """Huella del archivo en la BD; si no está registrado, lo registra."""
        try:
            rec = get_by_path(file_path)
            if rec is None:
                rec, _event = register(file_path, require_settled=False)
            return rec.fingerprint if rec else None
        except Exception as e:
            self.logger.error(f"Error obteniendo la huella de {file_path}: {e}")
            return None

    def _already_conforms(self, file_path: Path) -> bool:
        """True si el archivo ya cumple las reglas y no hace falta ffmpeg:
        .mp4, códec eficiente, bitrate < 9000 kbps, no UHD y todas las pistas
        de audio con idioma detectado (es decir, hoy solo se remuxaría)."""
        if file_path.suffix.lower() != ".mp4":
            return False
        if self._get_video_codec(file_path) not in {"h264", "hevc", "av1"}:
            return False
        bitrate_info = self._get_video_bitrate(file_path)
        if not bitrate_info or bitrate_info.get("bitrate_kbps") is None:
            return False
        if bitrate_info["bitrate_kbps"] >= 9000:
            return False
        # Sin resolución (ffprobe falló) no se sabe si es UHD: no "cumple".
        # El 4K/UHD siempre se recodifica a 1080p: nunca "cumple".
        resolution = self._get_video_resolution(file_path)
        if resolution is None or self._is_uhd_resolution(resolution):
            return False
        audio_languages = self.detect_language_streams(file_path, allow_whisper_fallback=False)[3]
        # {} sale ante un error de ffprobe o un archivo sin audio: tampoco "cumple"
        if not audio_languages:
            return False
        if not all(str(lang).lower() != "und" for lang in audio_languages.values()):
            return False
        # Solo cumple lo que ya produjo el procesador: un .mp4 recién descargado
        # no tiene la marca y debe procesarse (reglas de audio, compresión).
        return self._has_processed_marker(file_path)

    def _has_processed_marker(self, file_path: Path) -> bool:
        """True si el archivo lleva la marca que deja el procesador en sus salidas."""
        try:
            result = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format_tags=comment",
                 "-of", "default=nw=1:nk=1", str(file_path)],
                capture_output=True, text=True, timeout=SHORT_TIMEOUT,
            )
        except (subprocess.SubprocessError, OSError):
            return False
        return MARCA_PROCESADO in result.stdout

    def compress_single_file(self, file_path_str: str) -> Dict:
        """
        Comprime un solo archivo con selección inteligente de método de compresión.
        Completamente independiente - errores en este archivo no afectan otros procesos.

        Args:
            file_path_str: Ruta del archivo a comprimir como string.

        Returns:
            Dict con el resultado del procesamiento.
        """
        file_path = Path(file_path_str)
        result = {
            "file": str(file_path),
            "success": False,
            "error": "",
            "no_spanish": False,
            "compressed": False,
            "renamed": False,
            "skipped": False,
            "postponed": False,
        }

        temp_output = None
        self._original_fp = None

        # Estado por huella: un archivo que ya cumple las reglas se marca done
        # sin llamar a ffmpeg (idempotencia); si no, pasa a processing.
        fp = self._fingerprint_for(file_path)
        try:
            if self._already_conforms(file_path):
                if fp:
                    set_status(fp, "done")
                self.logger.info(f"{EmojiGenerator.check()} Ya cumple las reglas, se marca completado sin ffmpeg: {file_path.name}")
                return {**result, "success": True, "skipped": True}
        except Exception as e:
            self.logger.warning(f"{EmojiGenerator.warning_msg()} Error verificando si {file_path.name} ya cumple las reglas: {e}")
        if fp:
            set_status(fp, "processing")
            self._original_fp = fp

        try:
            # Detecta resolución antes de fijar límites: el contenido 4K/UHD
            # necesita bastante más memoria para el fallback CPU (libx264) y
            # además se salta la GPU (ver _should_use_gpu_compression).
            resolution = self._get_video_resolution(file_path)
            is_uhd = self._is_uhd_resolution(resolution)

            # Establece límites para este proceso (aislado)
            self.set_resource_limits(memory_gb=MAX_MEMORY_GB_UHD if is_uhd else None)

            # Prepara compresión: validación, detección de idiomas, selección de método
            is_prepared, compression_info, temp_output, audio_indices, sub_indices, audio_languages = (
                self._prepare_compression(file_path, resolution=resolution)
            )
            if not is_prepared:
                # Si se omitió (archivo pequeño), queda en skipped: si no, se
                # queda en pendientes y se reprocesa en cada ciclo.
                if compression_info.get("skipped", False):
                    result["success"] = True
                    try:
                        if fp:
                            set_status(fp, "skipped")
                    except Exception as e:
                        self.logger.error(f"Error marcando como omitido {file_path}: {e}")
                return {**result, **compression_info}

            if temp_output is None:
                result["error"] = "Error interno: temp_output es None"
                return result

            # Control de memoria/disco previo: si no hay margen suficiente, no
            # lanzamos ffmpeg (evita SIGKILL por OOM) — se pospone el archivo
            # para el siguiente ciclo sin marcarlo como fallido ni gastar un
            # intento de su cuarentena.
            has_resources, resource_reason = self._check_sufficient_resources(file_path)
            if not has_resources:
                self.logger.warning(
                    f"{EmojiGenerator.warning_msg()} Compresión pospuesta ({resource_reason}): {file_path.name}"
                )
                if temp_output.exists():
                    temp_output.unlink()
                if fp:
                    set_status(fp, "pending")
                return {**result, "postponed": True}

            use_gpu = compression_info["use_gpu"]
            has_spanish = compression_info["has_spanish"]
            use_remux = compression_info.get("use_remux", False)

            # Log de método seleccionado (independiente por archivo)
            if use_remux:
                method_str = "REMUX (AV1→MP4)"
            else:
                method_str = "GPU (VAAPI)" if use_gpu else "CPU (libx264)"
            self.logger.info(f"Procesando [{method_str}]: {file_path.name}")

            if not has_spanish:
                result["no_spanish"] = True
                self._log_no_spanish_info(file_path, audio_indices, sub_indices)

            # Ejecuta compresión (aislada) - ahora pasa audio_languages también
            omitir_subs = compression_info.get("omitir_subtitulos", False)
            nombres_audio = compression_info.get("nombres_audio") or {}
            process, elapsed_time = self._execute_compression_attempt(
                file_path, temp_output, use_gpu, audio_indices, sub_indices, use_remux, audio_languages,
                resolution=resolution, omitir_subtitulos=omitir_subs, nombres_audio=nombres_audio,
            )

            # Procesa resultado inicial
            compression_result = self._process_compression_result(
                process, file_path, temp_output, elapsed_time, use_gpu
            )

            # Lógica de fallback: manejar GPU, remux y reintentos sin subtítulos según sea necesario
            compression_result = self._handle_fallback_logic(
                compression_result,
                process,
                file_path,
                temp_output,
                use_gpu,
                audio_indices,
                sub_indices,
                audio_languages,
                use_remux=use_remux,
                resolution=resolution,
                omitir_subtitulos=omitir_subs,
                nombres_audio=nombres_audio,
            )

            result.update(compression_result)

        except subprocess.TimeoutExpired:
            self._handle_timeout_error(result, file_path, temp_output)
        except MediaJellyError as e:
             result["error"] = str(e)
             if temp_output and temp_output.exists():
                 temp_output.unlink()
        except Exception as e:
            self._handle_unexpected_error(result, file_path, e, temp_output)

        return result

    def _ensure_audio_tags(self, file_path: Path) -> bool:
        """Remuxea el archivo para aplicar etiquetas de idioma en pistas de
        audio que no las tuviesen.

        Se ejecuta antes de saltar un archivo ya procesado si la configuración lo
        permite. Devuelve `True` si se hizo una acción (re-muxeado), `False`
        si no había nada que actualizar.
        """
        # obtener idiomas de cada pista (vacío en caso de desconocido)
        _, audio_indices, _, audio_languages = self.detect_language_streams(file_path)
        # comprobar si hay alguna pista sin etiqueta válida
        needs_update = any(lang in ("", "und") for lang in audio_languages.values())
        if not needs_update:
            return False

        # reconstruir el comando ffmpeg para copiar todo y escribir metadata
        cmd = ["ffmpeg", "-hide_banner", "-y", "-i", str(file_path)]
        for idx, lang in audio_languages.items():
            if lang and lang != "und":
                cmd.extend([f"-metadata:s:a:{idx}", f"language={lang}"])
        cmd.extend(["-c", "copy"])
        temp = file_path.with_suffix(file_path.suffix + ".tag")
        cmd.append(str(temp))

        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=LONG_TIMEOUT)
            if proc.returncode == 0 and temp.exists():
                temp.replace(file_path)
                self.logger.info(f"Etiquetas de audio actualizadas en {file_path.name}")
                return True
            else:
                self.logger.warning(
                    f"No se pudo aplicar etiquetas de audio a {file_path.name}: {proc.stderr}"
                )
        except Exception as e:
            self.logger.error(f"Error ejecutando ffmpeg para etiquetar audio: {e}")
        finally:
            if temp.exists():
                try:
                    temp.unlink()
                except Exception:
                    pass
        return False

    def _prepare_compression(
        self, file_path: Path, resolution: Optional[Dict[str, int]] = None
    ) -> Tuple[bool, Dict, Optional[Path], List[int], List[int], Dict[int, str]]:
        """
        Prepara la compresión: validación, idiomas, método.

        Args:
            file_path: Ruta al archivo a procesar.
            resolution: Resolución ya detectada (width/height), para evitar
                volver a hacer ffprobe si ya se calculó en compress_single_file.

        Returns:
            Tuple conteniendo:
            - bool: Si la preparación fue exitosa.
            - Dict: Información de resultado (error, skipped, etc.) o configuración.
            - Path: Ruta temporal de salida (o None si falla).
            - List[int]: Índices de streams de audio.
            - List[int]: Índices de streams de subtítulos.
            - Dict[int, str]: Idiomas de streams de audio.
        """
        # Verificar si el archivo ya falló anteriormente (evitar reintentos infinitos)
        failed_files_path = self.failed_file
        if failed_files_path.exists():
            with open(failed_files_path, 'r', encoding='utf-8') as f:
                failed_content = f.read()
                if str(file_path) in failed_content:
                    # No saltamos automáticamente; permitimos reintentos y registramos que ya falló antes
                    self.logger.warning(f"{EmojiGenerator.warning_msg()} Archivo previamente fallido (se intentará nuevamente): {file_path.name}")

        # Validación
        try:
            self._validate_file_for_compression(file_path)
        except ValidationError as e:
            error_msg = str(e)
            result = {
                "skipped": error_msg == "archivo_pequeno",
                "error": error_msg if error_msg != "archivo_pequeno" else None,
            }
            return False, result, None, [], [], {}
        except FileNotFoundError as e:
            result = {"skipped": False, "error": str(e)}
            return False, result, None, [], [], {}

        # Idiomas - ahora retorna también audio_languages.
        # allow_whisper_fallback=False: este método corre dentro del worker que
        # está a punto de lanzar ffmpeg para comprimir este mismo archivo; no
        # queremos cargar un modelo Whisper adicional en el mismo proceso justo
        # antes de eso (mediajelly_language_detector.py ya puebla el caché de
        # idiomas por separado, antes de que el processor arranque).
        has_spanish, audio_indices, sub_indices, audio_languages = self.detect_language_streams(
            file_path, allow_whisper_fallback=False
        )

        # -----------------------------------------------------------------
        # AUDIO: TODO EL ESPAÑOL, EL LATINO PRIMERO; SI NO HAY, UNA SOLA PISTA (ANIME -> JAPONÉS,
        # SI NO INGLÉS; RESTO -> INGLÉS; SI NO, LA 0). EN ARCHIVOS GRANDES
        # (>5 GB) O UHD, NINGÚN SUBTÍTULO INCRUSTADO PARA AHORRAR MEMORIA.
        # La decisión vive en mediajelly_politica para que el panel muestre
        # exactamente lo mismo.
        # -----------------------------------------------------------------
        file_size = file_path.stat().st_size
        res = resolution or {}
        plan = planificar_pistas(
            audio_languages,
            audio_indices,
            sub_indices,
            es_anime(file_path),
            omitir_subtitulos(file_size, res.get("width", 0), res.get("height", 0)),
            titulos_audio=self.titulos_audio(file_path),
        )
        audio_indices = plan.audio
        audio_languages = plan.idiomas_audio
        sub_indices = plan.subtitulos_espanol
        if plan.omitir_subtitulos:
            self.logger.info(f"Archivo grande/UHD: omitiendo subtítulos para ahorrar memoria")

        # Temporal
        temp_output = file_path.with_suffix(COMPRESSED_FILE_SUFFIX)

        # Detectar codec de video
        video_codec = self._get_video_codec(file_path)
        is_av1 = video_codec == "av1"

        # Verificar si ya está en codec eficiente
        efficient_codecs = {"h264", "hevc", "av1"}
        if self._is_uhd_resolution(resolution):
            # 4K/UHD nunca se remuxa: hay que recodificar para bajarlo a 1080p,
            # aunque el codec y el bitrate ya sean eficientes.
            self.logger.info(
                f"{EmojiGenerator.refresh()} Archivo 4K/UHD detectado, se recodifica a 1080p: {file_path.name}"
            )
            use_gpu = self._should_use_gpu_compression(file_path, resolution=resolution)
            use_remux = False
        elif video_codec in efficient_codecs and not is_av1:  # AV1 usa remux, otros eficientes se procesan normalmente
            # Para h264/hevc, verificar si el bitrate es razonable
            bitrate_info = self._get_video_bitrate(file_path)
            if bitrate_info and bitrate_info.get("bitrate_kbps", 0) < 9000:  # Menos de 9 Mbps (aumentado de 8)
                self.logger.info(
                    f"{EmojiGenerator.check()} Archivo ya optimizado ({video_codec}, {bitrate_info['bitrate_kbps']}kbps), usando remux para conversión de contenedor: {file_path.name}"
                )
                use_gpu = False
                use_remux = True  # Usar remux en lugar de compresión
            else:
                use_gpu = self._should_use_gpu_compression(file_path, resolution=resolution)
                use_remux = False
        elif is_av1:
            use_gpu = False  # No usar GPU para remux
            use_remux = True
            self.logger.info(
                f"{EmojiGenerator.refresh()} Archivo AV1 detectado, usando remux (sin recodificación): {file_path.name}"
            )
        else:
            use_gpu = self._should_use_gpu_compression(file_path, resolution=resolution)
            use_remux = False

        return (
            True,
            {
                "use_gpu": use_gpu,
                "has_spanish": has_spanish,
                "use_remux": use_remux,
                "omitir_subtitulos": plan.omitir_subtitulos,
                "nombres_audio": plan.nombres_audio,
            },
            temp_output,
            audio_indices,
            sub_indices,
            audio_languages,
        )

    def _execute_compression_attempt(
        self,
        file_path: Path,
        temp_output: Path,
        use_gpu: bool,
        audio_indices: List[int],
        sub_indices: List[int],
        use_remux: bool = False,
        audio_languages: Optional[Dict[int, str]] = None,
        skip_subtitles: bool = False,
        resolution: Optional[Dict[str, Any]] = None,
        omitir_subtitulos: bool = False,
        nombres_audio: Optional[Dict[int, str]] = None,
    ) -> Tuple[subprocess.CompletedProcess, float]:
        """
        Ejecuta un intento de compresión o remux usando ffmpeg.

        Args:
            file_path: Ruta del archivo original.
            temp_output: Ruta del archivo temporal de salida.
            use_gpu: Si True, intenta usar aceleración por hardware (VAAPI).
            audio_indices: Lista de índices de streams de audio a conservar.
            sub_indices: Lista de índices de streams de subtítulos a conservar.
            use_remux: Si True, usa modo remux (copia de streams) en lugar de recodificar.
            audio_languages: Diccionario de idiomas de audio {index: lang_code}.
            resolution: Resolución/pix_fmt/transferencia ya detectados (evita
                reprobar); decide la conversión a 8-bit en GPU y, en 4K/UHD,
                el reescalado a 1080p con tonemapping.
            omitir_subtitulos: el plan omite los subtítulos incrustados
                (archivo grande o UHD); no se mapea ninguno.
            nombres_audio: nombre de cada pista de audio {index: nombre}
                (variante regional o título original; ver _nombre_audio_args).

        Returns:
            Tuple conteniendo:
            - subprocess.CompletedProcess: Resultado del proceso ffmpeg.
            - float: Tiempo transcurrido en segundos.
        """
        if audio_languages is None:
            audio_languages = {}

        # Threads por proceso ffmpeg, acotados a la cuota real de CPU del
        # contenedor entre los workers activos, para no pelear sin control
        # por más cores de los que el cgroup realmente tiene asignados.
        threads = get_ffmpeg_thread_count(get_optimal_workers())

        if skip_subtitles:
            ffmpeg_cmd = self._build_ffmpeg_command_no_subtitles(
                file_path, temp_output, audio_indices, audio_languages, threads=threads, resolution=resolution,
                nombres_audio=nombres_audio,
            )
            cmd_str = " ".join(ffmpeg_cmd[:10]) + " ... [CPU/audio/no-subs]"
            self.logger.info(f"Comando ffmpeg NO-SUBS: {cmd_str}")
        elif use_remux:
            # Usar remux para archivos AV1 (sin recodificación)
            ffmpeg_cmd = self._build_remux_command(
                file_path, temp_output, audio_indices, sub_indices, audio_languages,
                omitir_subtitulos=omitir_subtitulos, nombres_audio=nombres_audio,
            )
            cmd_str = " ".join(ffmpeg_cmd[:8]) + " ... [REMUX/copy/output]"
            self.logger.info(f"Comando ffmpeg REMUX: {cmd_str}")
        elif use_gpu:
            ffmpeg_cmd = self._build_ffmpeg_command(
                file_path, temp_output, audio_indices, sub_indices, audio_languages, resolution=resolution, threads=threads,
                omitir_subtitulos=omitir_subtitulos, nombres_audio=nombres_audio,
            )
            cmd_str = " ".join(ffmpeg_cmd[:12]) + " ... [GPU/audio/subs/output]"
            self.logger.info(f"Comando ffmpeg GPU: {cmd_str}")
        else:
            ffmpeg_cmd = self._build_fallback_ffmpeg_command(
                file_path, temp_output, audio_indices, sub_indices, audio_languages, threads=threads,
                resolution=resolution, omitir_subtitulos=omitir_subtitulos, nombres_audio=nombres_audio,
            )
            cmd_str = " ".join(ffmpeg_cmd[:8]) + " ... [CPU/audio/output]"
            self.logger.info(f"Comando ffmpeg CPU: {cmd_str}")

        # Avance para el panel: accesorio, nunca debe impedir ni alterar la compresión
        if use_remux:
            metodo = "Remux"
        elif use_gpu:
            metodo = "GPU (VAAPI)"
        else:
            metodo = "CPU (libx264)"
        # Una etapa por worker: con varios en paralelo ninguno pisa el avance de otro
        etapa = f"compresion-{os.getpid()}"
        usar_progreso = self._progreso_disponible()
        duracion = self._duracion_para_progreso(file_path) if usar_progreso else None
        progreso.iniciar(etapa, file_path.name, duracion, metodo)
        try:
            start_time = time.time()
            process = self._run_ffmpeg_con_progreso(ffmpeg_cmd, etapa, usar_progreso)
            elapsed_time = time.time() - start_time
        finally:
            progreso.terminar(etapa)

        # Si el intento falló, subir el snippet de stderr a WARNING (no debug) para que
        # quede visible en el log normal y se pueda diagnosticar sin activar debug logging.
        if process.stderr:
            all_lines = process.stderr.strip().splitlines()
            head = all_lines[:3]
            tail = all_lines[-8:] if len(all_lines) > 3 else []
            # Evitar duplicar líneas si el stderr es corto y head/tail se solapan
            snippet_lines = head + (["[...]"] if len(all_lines) > 11 else []) + [
                line for line in tail if line not in head
            ]
            joined_err = " | ".join(snippet_lines)
            if process.returncode != 0:
                self.logger.warning(f"FFmpeg stderr (short, rc={process.returncode}): {joined_err}")
            else:
                self.logger.debug(f"FFmpeg stderr (short): {joined_err}")

        return process, elapsed_time

    @staticmethod
    def _progreso_disponible() -> bool:
        """True si la carpeta de progreso existe (o se pudo crear) y admite escritura."""
        try:
            dir_progreso = Path(progreso.DIR_PROGRESO)
            dir_progreso.mkdir(parents=True, exist_ok=True)
            return dir_progreso.is_dir() and os.access(dir_progreso, os.W_OK)
        except Exception:
            return False

    def _duracion_para_progreso(self, file_path: Path) -> Optional[float]:
        """
        Duración del archivo (ffprobe format=duration) para el avance; None si no se pudo.

        Se calcula una sola vez por archivo: los reintentos (GPU → CPU → sin
        subtítulos) reutilizan el valor en vez de volver a sondear.
        """
        clave = str(file_path)
        cache = getattr(self, "_duracion_progreso_cache", None)
        if cache is not None and cache[0] == clave:
            return cache[1]
        duracion = self._sondear_duracion(file_path)
        self._duracion_progreso_cache = (clave, duracion)
        return duracion

    @staticmethod
    def _sondear_duracion(file_path: Path) -> Optional[float]:
        try:
            probe = subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration",
                    "-of",
                    "default=noprint_wrappers=1:nokey=1",
                    str(file_path),
                ],
                capture_output=True,
                timeout=30,
                encoding="utf-8",
                errors="replace",
            )
            duracion = float(probe.stdout.strip()) if probe.returncode == 0 else None
        except Exception:
            return None
        if duracion is None or not duracion > 0 or duracion == float("inf"):
            return None
        return duracion

    def _run_ffmpeg_con_progreso(
        self, ffmpeg_cmd: List[str], etapa: str, usar_progreso: bool
    ) -> subprocess.CompletedProcess:
        """
        Ejecuta ffmpeg escribiendo su avance en la carpeta de progreso.

        Las opciones -progress van justo antes de la salida (el último argumento).
        ffmpeg aborta si no puede abrir esa ruta, así que solo se agregan si la
        carpeta se puede usar (usar_progreso), y si aun así la rechaza se repite
        el comando original sin ellas.
        """
        def correr(cmd: List[str]) -> subprocess.CompletedProcess:
            return subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,  # Capturar stderr para obtener errores de FFmpeg
                text=True,
                timeout=FFMPEG_TIMEOUT,
            )

        if not usar_progreso or not ffmpeg_cmd:
            return correr(ffmpeg_cmd)

        process = correr(ffmpeg_cmd[:-1] + progreso.ffmpeg_args(etapa) + ffmpeg_cmd[-1:])
        if process.returncode != 0 and "progress URL" in (process.stderr or ""):
            self.logger.warning("ffmpeg no pudo escribir el avance; se repite sin -progress")
            process = correr(ffmpeg_cmd)
        return process

    def _handle_fallback_logic(
        self,
        compression_result: Dict,
        process: subprocess.CompletedProcess,
        file_path: Path,
        temp_output: Path,
        use_gpu: bool,
        audio_indices: List[int],
        sub_indices: List[int],
        audio_languages: Optional[Dict[int, str]] = None,
        use_remux: bool = False,
        resolution: Optional[Dict[str, Any]] = None,
        omitir_subtitulos: bool = False,
        nombres_audio: Optional[Dict[int, str]] = None,
    ) -> Dict:
        """Maneja la lógica de fallback CPU"""
        if audio_languages is None:
            audio_languages = {}
        # Si hubo fallo y se intentó con GPU, intentar recodificar por CPU
        if not compression_result.get("success", False) and use_gpu:
            if "corrupto" in str(compression_result.get("error", "")):
                self.logger.warning(f"Archivo corrupto con GPU, intentando fallback CPU: {file_path.name}")
            else:
                self.logger.warning(f"Compresión GPU falló, intentando fallback CPU: {file_path.name}")

            if temp_output.exists():
                temp_output.unlink()
            process, new_elapsed_time = self._execute_compression_attempt(
                file_path, temp_output, False, audio_indices, sub_indices, False, audio_languages,
                resolution=resolution, omitir_subtitulos=omitir_subtitulos, nombres_audio=nombres_audio,
            )
            compression_result = self._process_compression_result(
                process, file_path, temp_output, new_elapsed_time, False
            )

        # Si se intentó remux y falló, intentar una recodificación completa por CPU
        if not compression_result.get("success", False) and use_remux:
            self.logger.warning(f"Remux falló, intentando recodificación por CPU: {file_path.name}")
            if temp_output.exists():
                temp_output.unlink()
            process, new_elapsed_time = self._execute_compression_attempt(
                file_path, temp_output, False, audio_indices, sub_indices, False, audio_languages,
                resolution=resolution, omitir_subtitulos=omitir_subtitulos, nombres_audio=nombres_audio,
            )
            compression_result = self._process_compression_result(
                process, file_path, temp_output, new_elapsed_time, False
            )

            # Si el fallo fue por subtítulos PGS/HDMV, reintentar sin subtítulos
            if (
                not compression_result.get("success", False)
                and process is not None
                and self._es_error_de_subtitulos(getattr(process, "stderr", ""))
            ):
                self.logger.warning(f"Remux->CPU reencode falló por subtítulos, reintentando sin subtítulos: {file_path.name}")
                if temp_output.exists():
                    temp_output.unlink()
                process, new_elapsed_time = self._execute_compression_attempt(
                    file_path, temp_output, False, audio_indices, [], False, audio_languages, skip_subtitles=True,
                    resolution=resolution, nombres_audio=nombres_audio,
                )
                compression_result = self._process_compression_result(
                    process, file_path, temp_output, new_elapsed_time, False
                )

        # Error específico de subtítulos PGS / hdmv, intentar recodificar SIN subtítulos
        if (
            not compression_result.get("success", False)
            and process is not None
            and self._es_error_de_subtitulos(getattr(process, "stderr", ""))
        ):
            self.logger.warning(f"Error de subtítulos detectado, reintentando sin subtítulos: {file_path.name}")
            if temp_output.exists():
                temp_output.unlink()
            process, new_elapsed_time = self._execute_compression_attempt(
                file_path,
                temp_output,
                False,
                audio_indices,
                [],
                False,
                audio_languages,
                skip_subtitles=True,
                resolution=resolution,
                nombres_audio=nombres_audio,
            )
            compression_result = self._process_compression_result(
                process, file_path, temp_output, new_elapsed_time, False
            )

        # Si después de todos los fallbacks sigue fallando, se anota en la BD
        # desde _update_stats_from_result (record_failure).
        if not compression_result.get("success", False):
            reason = compression_result.get("error", "Fallo en compresión sin mensaje")
            self.logger.error(f"Compresión fallida después de fallback: {file_path.name} | motivo: {reason}")

        return compression_result

    def _wait_for_ffmpeg_children(self, timeout: int = 30) -> None:
        """Espera cortamente a procesos `ffmpeg` relacionados con este workspace antes de marcar
        el procesamiento como completado. Esto evita escribir 'completed' si aún quedan
        procesos externos/huérfanos que siguen comprimiendo archivos.

        Nota: hace un escaneo simple de `pgrep -af ffmpeg` y filtra por rutas del
        `media_dir` / `scripts_dir` o por el sufijo temporal usado (COMPRESSED_FILE_SUFFIX).
        No es 100% a prueba de falsos positivos, pero reduce la mayoría de casos donde
        se ve 100% mientras hay ffmpeg en segundo plano.
        """
        try:
            end_time = time.time() + timeout
            while time.time() < end_time:
                # Obtiene lista de procesos ffmpeg
                result = subprocess.run(["pgrep", "-af", "ffmpeg"], capture_output=True, text=True)
                if result.returncode != 0 or not result.stdout.strip():
                    # No hay ffmpeg activos
                    return

                lines = [l.strip() for l in result.stdout.splitlines() if l.strip()]
                # Filtra por procesos relacionados con las rutas del proyecto o sufijo temporal
                related = [
                    l
                    for l in lines
                    if str(self.media_dir) in l or str(self.scripts_dir) in l or COMPRESSED_FILE_SUFFIX in l
                ]
                if not related:
                    return

                # Si hay procesos relacionados, esperamos un poco y reintentamos
                self.logger.info(
                    f"Esperando {len(related)} proceso(s) ffmpeg relacionados a finalizar antes de marcar 'completed'..."
                )
                time.sleep(2)

        except Exception as e:
            self.logger.warning(f"Error comprobando procesos ffmpeg: {e}")
            return

    def _should_use_gpu_compression(self, file_path: Path, resolution: Optional[Dict[str, Any]] = None) -> bool:
        """Decide si usar compresión GPU basado en historial y disponibilidad de hardware"""
        # Verifica si el hardware está disponible (test más completo)
        if not self._check_hardware_acceleration_available():
            return False

        # Archivos .ts (Transport Stream) tienen problemas con VAAPI, usar CPU
        if file_path.suffix.lower() == ".ts":
            self.logger.info(f"Usando CPU para {file_path.name}: formato .ts incompatible con VAAPI")
            return False

        # Nota histórica: en un momento esta función descartaba GPU para
        # contenido 10-bit y/o 4K/UHD, porque h264_vaapi no puede codificar
        # superficies de 10-bit directamente ("No usable encoding profile
        # found"). Se confirmó en pruebas reales que el fix correcto NO es
        # evitar GPU, sino convertir a NV12 8-bit vía VPP antes de codificar
        # (ver _build_ffmpeg_command: agrega -vf scale_vaapi=format=nv12
        # cuando detecta pix_fmt de 10-bit). Con esa conversión, GPU
        # codifica 4K + 10-bit sin problemas, así que ya no hace falta
        # excluirlo aquí por ninguno de los dos motivos.

        # Archivos pequeños o con calidad ya baja van a CPU por eficiencia
        file_size_mb = file_path.stat().st_size / (1024 * 1024)
        if file_size_mb < 100:  # Archivos menores a 100MB van a CPU
            return False

        # Verifica si este archivo específico ha fallado antes con GPU
        # (Implementación de lógica de historial si es necesario)

        # Por defecto usa GPU para archivos grandes
        return True

    def _record_error(self, current_errors: List[str], file_path_name: str, error_text: str) -> str:
        """
        Punto único para registrar un error de procesamiento: lo agrega a la
        lista de errores de esta corrida (current_errors) y a las estadísticas
        acumuladas (self.stats.errors), evitando duplicados.

        Antes esta misma lógica (con el mismo bug: solo se guardaba el nombre
        del archivo, sin el motivo) estaba repetida en tres métodos distintos
        (_process_result, _update_stats_from_result, _process_single_future_result).
        Centralizarla aquí evita que un fix futuro deba aplicarse varias veces.
        """
        error_line = f"{file_path_name}: {error_text}"
        current_errors.append(error_line)
        if error_line not in self.stats.errors:
            self.stats.errors.append(error_line)
        return error_line

    def _record_no_spanish(self, current_no_spanish: List[str], file_path_name: str) -> None:
        """Punto único para registrar un archivo sin audio/subtítulos en español."""
        current_no_spanish.append(file_path_name)
        if file_path_name not in self.stats.no_spanish:
            self.stats.no_spanish.append(file_path_name)

    def _save_temporary_results(self, current_errors: List[str], current_no_spanish: List[str]) -> None:
        """Guarda errores y archivos sin español en archivos temporales"""
        if current_errors:
            with open(self.tmp_dir / "error_files.tmp", "w") as f:
                f.write("\n".join(current_errors))

        if current_no_spanish:
            with open(self.tmp_dir / "no_spanish_files.tmp", "w") as f:
                f.write("\n".join(current_no_spanish))

    def _initialize_processing(self, files: List[Path]) -> tuple[bool, int]:
        """Inicializa el procesamiento verificando aceleración y limpiando temporales"""
        if not files:
            self.logger.info("No hay archivos pendientes para comprimir")
            self._save_progress_state(0, 0, "Sin archivos pendientes", status="completed")
            return False, 0

        # PRIMERO: Eliminar archivos .compressed.mp4 huérfanos de procesos interrumpidos
        orphaned_count = self._remove_orphaned_compressed_files()
        if orphaned_count > 0:
            self.logger.info(f"Limpieza inicial: {orphaned_count} archivo(s) .compressed.mp4 huérfano(s) eliminado(s)")

        # Verifica disponibilidad de aceleración por hardware
        hw_acceleration_available = self._check_hardware_acceleration_available()
        if not hw_acceleration_available:
            self.logger.warning("Aceleración por hardware no disponible, usando solo CPU")
        else:
            self.logger.info("Aceleración por hardware disponible")

        total_files = len(files)
        optimal_workers = get_optimal_workers()
        self.logger.info(f"Iniciando procesamiento de {total_files} archivos con {optimal_workers} workers")

        # NOTA: No pre-cargar Whisper - cada worker lo cargará cuando necesite (archivo ya descargado)
        # Con 1 worker y modelo descargado, no habrá problemas de memoria

        # Limpia archivos temporales de ejecución anterior
        (self.tmp_dir / "error_files.tmp").unlink(missing_ok=True)
        (self.tmp_dir / "no_spanish_files.tmp").unlink(missing_ok=True)

        return True, total_files

    def _load_previous_progress(self, progress_info: dict) -> int:
        """Carga estadísticas y archivos procesados de progreso anterior"""
        current_file = 0

        # Carga estadísticas previas
        current_file = self._load_previous_stats(progress_info, current_file)

        # Carga archivos procesados previamente
        self._load_previous_processed_files(progress_info)

        return current_file

    def _reset_progress_if_corrupted(self, progress_info: dict) -> bool:
        """Resetea el progreso si está corrupto (porcentaje > 100%)"""
        current_percentage = progress_info.get("percentage", 0)
        if current_percentage > 100:
            self.logger.warning(f"Progreso corrupto detectado ({current_percentage:.1f}%) - Reseteando completamente")

            # Crear nuevo estado de progreso limpio
            clean_progress = {
                "processing": {
                    "current_file": 0,
                    "total_files": 0,
                    "current_file_name": "",
                    "percentage": 0.0,
                    "last_updated": datetime.now().isoformat(),
                    "status": "idle",
                    "notified": False,
                    "over_100_notified": False,
                    "stats": {
                        "files_found": 0,
                        "files_new": 0,
                        "files_processed": 0,
                        "files_compressed": 0,
                        "files_renamed": 0,
                        "files_skipped": 0,
                        "total_original_size": 0,
                        "total_compressed_size": 0,
                        "errors": [],
                        "no_spanish": [],
                    },
                    "processed_files": {},
                    "last_notification": None,
                    "last_cleanup_notification": None,
                    "last_cleanup_files_processed": 0,
                    "last_cleanup_timestamp": datetime.now().isoformat(),
                }
            }

            # Si existe sección de subtítulos, mantenerla
            if "subtitle_translation" in progress_info:
                clean_progress["subtitle_translation"] = progress_info["subtitle_translation"]

            # Guardar progreso limpio
            try:
                with open(self.tmp_dir / PROGRESS_FILE_NAME, "w") as f:
                    json.dump(clean_progress, f, indent=2)
                self.logger.info("Progreso reseteado completamente")
                return True
            except Exception as e:
                self.logger.error(f"Error reseteando progreso: {e}")
                return False

        return False

    def _load_previous_stats(self, progress_info: dict, current_file: int) -> int:
        """Carga estadísticas previas del progreso"""
        prev_stats = progress_info.get("stats", {})

        self.stats.files_found = prev_stats.get("files_found", 0)
        self.stats.files_new = prev_stats.get("files_new", 0)
        self.stats.files_processed = prev_stats.get("files_processed", 0)
        self.stats.files_compressed = prev_stats.get("files_compressed", 0)
        self.stats.files_renamed = prev_stats.get("files_renamed", 0)
        self.stats.files_skipped = prev_stats.get("files_skipped", 0)
        self.stats.total_original_size = prev_stats.get("total_original_size", 0)
        self.stats.total_compressed_size = prev_stats.get("total_compressed_size", 0)

        if "errors" in prev_stats:
            self.stats.errors = prev_stats["errors"]
        if "no_spanish" in prev_stats:
            self.stats.no_spanish = prev_stats["no_spanish"]
        self.stats.archivos_comprimidos = prev_stats.get("archivos_comprimidos") or []
        self.stats.archivos_omitidos = prev_stats.get("archivos_omitidos") or []

        return progress_info.get("current_file", 0)

    def _load_previous_processed_files(self, progress_info: dict) -> None:
        """Carga archivos procesados previamente"""
        if "processed_files" in progress_info and progress_info["processed_files"]:
            self.processed_files = progress_info["processed_files"]
        elif (
            len(progress_info.get("processed_files", {})) == 0
            and progress_info.get("stats", {}).get("files_processed", 0) > 0
        ):
            # Si processed_files vacío pero hay archivos procesados, reconstruir de completed.txt
            self._rebuild_processed_files_from_completed()

    def _rebuild_processed_files_from_completed(self) -> None:
        """Reconstruye processed_files desde completed_files en la DB."""
        completed_files = set()
        try:
            completed_files = {str(p) for p in get_all_completed_files()}
        except Exception:
            if self.completed_file.exists():
                with open(self.completed_file, "r") as f:
                    for line in f:
                        file_path = line.strip()
                        if file_path:
                            completed_files.add(file_path)

        self.processed_files = {
            path: {
                "status": "success",
                "timestamp": datetime.now().isoformat(),
                "label": Path(path).suffix.lower(),
            }
            for path in completed_files
        }
        self.logger.info(f"Reconstruyendo processed_files desde completados persistidos: {len(self.processed_files)} archivos")

    def _process_files_with_executor(
        self, files: List[Path], total_files: int, current_file: int
    ) -> tuple[int, list[str], list[str]]:
        """Procesa archivos con executor y actualiza progreso después de cada compresión"""
        current_errors: List[str] = []
        current_no_spanish: List[str] = []
        processed_count = current_file

        optimal_workers = get_optimal_workers()
        with ProcessPoolExecutor(max_workers=optimal_workers) as executor:
            future_to_file = {
                executor.submit(self.compress_single_file, str(file_path)): file_path for file_path in files
            }
            files_in_progress = [f.name for f in files]

            # Procesa resultados conforme van completando
            for future in as_completed(future_to_file):
                file_path = future_to_file[future]
                self._process_single_future_result(future, file_path, current_errors, current_no_spanish)
                processed_count += 1
                self._update_progress_after_processing(file_path, processed_count, total_files, files_in_progress)

        return processed_count, current_errors, current_no_spanish

    def process_files_concurrent(self, files: List[Path]) -> ProcessingStats:
        """Procesa archivos con concurrencia limitada y seguimiento de progreso"""
        start_time = time.time()

        # Inicializa procesamiento
        initialized, total_files_found = self._initialize_processing(files)
        if not initialized:
            return self.stats

        # Carga progreso anterior si existe
        progress_info = self.get_progress_info()

        # Carga estadísticas y archivos procesados de progreso anterior
        current_file = self._load_previous_progress(progress_info)

        # Guarda el total de archivos encontrados (escaneados) para cálculos de progreso
        files_pending = len(files)
        if files_pending == 0:
            self.logger.info("Todos los archivos ya han sido procesados exitosamente")
            # Espera procesos ffmpeg relacionados antes de marcar completado
            try:
                self._wait_for_ffmpeg_children(timeout=20)
            except Exception:
                pass
            # Envía notificación de completado y marca como completado
            self._send_completion_notification()
            self._save_progress_state(0, total_files_found, PROCESSING_COMPLETED_MESSAGE, status="completed")
            return self.stats

        optimal_workers = get_optimal_workers()
        self.logger.info(
            f"Procesando {files_pending} archivos pendientes de {total_files_found} encontrados con {optimal_workers} workers"
        )

        # Procesa archivos con executor (actualiza progreso después de cada compresión)
        current_file, current_errors, current_no_spanish = self._process_files_with_executor(
            files, total_files_found, current_file
        )

        # Guarda errores y archivos sin español de esta ejecución
        self._save_temporary_results(current_errors, current_no_spanish)

        # Actualiza progreso como completado
        # Espera procesos ffmpeg relacionados antes de marcar completado (si quedan)
        try:
            self._wait_for_ffmpeg_children(timeout=60)
        except Exception:
            pass
        # Envía notificación de completado y marca como completado
        self._send_completion_notification()
        self._save_progress_state(current_file, total_files_found, PROCESSING_COMPLETED_MESSAGE, status="completed")

        # Log de resumen
        self.logger.info(
            f"RESUMEN: Procesados: {self.stats.files_processed}, "
            f"Comprimidos: {self.stats.files_compressed}, "
            f"Renombrados: {self.stats.files_renamed}, "
            f"Omitidos: {self.stats.files_skipped}, "
            f"Pospuestos por recursos: {self.stats.files_postponed}"
        )

        return self.stats

    def _process_single_future_result(
        self, future, file_path: Path, current_errors: list, current_no_spanish: list
    ) -> None:
        """Procesa el resultado de un futuro individual"""
        try:
            result = future.result()
            self._update_stats_from_result(result, file_path, current_errors, current_no_spanish)

        except Exception as e:
            error_msg = f"Error procesando {file_path}: {str(e)}"
            self.logger.error(error_msg)
            self._record_error(current_errors, file_path.name, error_msg)
            # Un worker muerto (OOM) rompe el pool: es un fallo de recursos.
            self._record_failure_in_db(file_path, str(e), resource=isinstance(e, BrokenProcessPool))

    def _update_size_stats(self, result: dict) -> None:
        """Actualiza estadísticas de tamaño"""
        if "original_size" in result and "compressed_size" in result:
            self.stats.total_original_size += result["original_size"]
            self.stats.total_compressed_size += result["compressed_size"]

    def _update_stats_from_result(
        self, result: dict, file_path: Path, current_errors: list, current_no_spanish: list
    ) -> None:
        """Actualiza estadísticas desde el resultado de procesamiento"""
        # Archivos pospuestos por falta de memoria/disco: no se marcan como
        # éxito ni como fallo (compress_single_file ya los devolvió a pending)
        # para reintentarlos en el siguiente ciclo sin gastar un intento.
        if result.get("postponed", False):
            self.stats.files_postponed += 1
            return

        # Incrementa contador de archivos procesados
        self.stats.files_processed += 1

        # Actualiza contadores específicos según el resultado
        if result.get("compressed", False):
            self.stats.files_compressed += 1
            self.stats.archivos_comprimidos.append(file_path.name)
        if result.get("renamed", False):
            self.stats.files_renamed += 1
        if result.get("skipped", False):
            self.stats.files_skipped += 1
            self.stats.archivos_omitidos.append(file_path.name)

        # Maneja errores
        if result.get("error"):
            self._record_error(current_errors, file_path.name, result["error"])
            self._record_failure_in_db(file_path, result["error"])

        # Maneja archivos sin español
        if result.get("no_spanish", False):
            self._record_no_spanish(current_no_spanish, file_path.name)

        # Actualiza estadísticas de tamaño
        self._update_size_stats(result)

    def _record_failure_in_db(self, file_path: Path, error: str, resource: bool = False) -> None:
        """Anota el fallo en la BD (cuarentena por huella). Corre en el proceso
        principal; tras un fallo el original sigue existiendo."""
        try:
            rec = get_by_path(file_path)
            if rec is None:
                rec, _event = register(file_path, require_settled=False)
            if rec is None:
                self.logger.warning(f"{EmojiGenerator.warning_msg()} No se pudo anotar el fallo (archivo no registrado): {file_path}")
                return
            status = record_failure(rec.fingerprint, error, resource=resource or self._is_resource_failure(error))
            if status == "failed":
                self.logger.warning(f"{EmojiGenerator.warning_msg()} Archivo en cuarentena: {file_path.name}")
        except Exception as e:
            self.logger.error(f"Error anotando el fallo de {file_path} en la BD: {e}")

    def _update_progress_after_processing(
        self, file_path: Path, processed_count: int, total_files: int, files_in_progress: list
    ) -> None:
        """Actualiza progreso después del procesamiento de un archivo"""
        # Remueve el archivo de la lista de procesamiento
        if file_path.name in files_in_progress:
            files_in_progress.remove(file_path.name)

        # Construye mensaje de archivos en procesamiento
        current_file_name = self._build_progress_message(files_in_progress)

        # Actualiza progreso cada archivo procesado para mejor precisión
        if processed_count % 1 == 0 or processed_count == total_files:
            self._save_progress_state(processed_count, total_files, current_file_name, status="processing")

        # Log progreso cada archivo o al final
        if processed_count % 1 == 0 or processed_count == total_files:
            percentage = min(100.0, (processed_count / total_files) * 100)
            self.logger.info(
                f"Progreso: {processed_count}/{total_files} ({percentage:.1f}%) - Archivo procesado: {file_path.name}"
            )

    def _build_progress_message(self, files_in_progress: list) -> str:
        """Construye mensaje de archivos actualmente en procesamiento"""
        if not files_in_progress:
            return "Procesamiento completado"

        if len(files_in_progress) == 1:
            return f"Procesando: {files_in_progress[0]}"

        # Muestra hasta 3 archivos
        files_to_show = files_in_progress[:3]
        message = f"Procesando {len(files_in_progress)} archivos: {', '.join(files_to_show)}"

        if len(files_in_progress) > 3:
            message += f" y {len(files_in_progress) - 3} más"

        return message

    def run(self) -> ProcessingStats:
        """Ejecuta procesamiento completo"""
        try:
            self.logger.info("=== Iniciando MediaJelly Python ===")

            if migration_pending():
                self.logger.error(f"{EmojiGenerator.error()} {MIGRATION_PENDING_MESSAGE}")
                return self.stats

            # Lo que quedó en processing por una caída vuelve a pending
            try:
                recover_processing()
            except Exception as e:
                self.logger.error(f"Error recuperando archivos en proceso: {e}")

            # Al iniciar el procesamiento, marca notified=False en la sección processing (DB)
            try:
                existing_progress = load_progress() or {}
            except Exception:
                existing_progress = {}

            if "processing" not in existing_progress:
                existing_progress["processing"] = {
                    "current_file": 0,
                    "total_files": 0,
                    "current_file_name": "",
                    "percentage": 0.0,
                    "last_updated": datetime.now().isoformat(),
                    "status": "idle",
                    "notified": False,
                    "stats": {
                        "files_found": 0,
                        "files_new": 0,
                        "files_processed": 0,
                        "files_compressed": 0,
                        "files_renamed": 0,
                        "files_skipped": 0,
                        "total_original_size": 0,
                        "total_compressed_size": 0,
                        "errors": [],
                        "no_spanish": [],
                    },
                    "processed_files": {},
                }

            existing_progress["processing"]["notified"] = False
            existing_progress["processing"]["status"] = "processing"

            try:
                save_progress(existing_progress)
                self.logger.info("Estado de notificación reseteado (notified=False) en DB")
            except Exception:
                self.logger.warning("No se pudo resetear estado de notificación en DB")

            # Limpia archivos pendientes procesados antes de escanear
            self.cleanup_processed_files()

            # Escanea archivos
            files = self.scan_media_files()

            if not files:
                self.logger.info("No hay archivos pendientes para procesar")
                # Verifica si todos los archivos pendientes ya están procesados
                self._check_all_pending_processed()
                return self.stats

            # Procesa archivos
            self.stats = self.process_files_concurrent(files)

            # Limpia archivos pendientes procesados exitosamente (de nuevo por si acaso)
            self.cleanup_processed_files()

            # Verifica si todos los archivos pendientes ya están procesados
            self._check_all_pending_processed()

            self.logger.info("=== MediaJelly Python completado ===")

        except Exception as e:
            self.logger.error(f"Error fatal en MediaJelly: {e}")
        finally:
            # Siempre libera el bloqueo
            pass

        return self.stats

    def cleanup_processed_files(self):
        """Limpia archivos procesados exitosamente del archivo pending"""
        completed_files = self._load_completed_files()

        # Lee archivos pendientes actuales y filtra
        remaining_pending, orphaned_files, files_removed = self._filter_pending_files(completed_files)

        # Reescribe el archivo con solo los archivos válidos pendientes
        self._rewrite_pending_file(remaining_pending)

        orphaned_count = len(orphaned_files)
        files_kept = len(remaining_pending)

        self._log_cleanup_results(files_removed, orphaned_count, files_kept, orphaned_files)

    def _load_completed_base_paths(self) -> set:
        """Carga las rutas base de archivos completados desde la DB."""
        completed_base_paths = set()
        try:
            for path_obj in get_all_completed_files():
                base_path = str(path_obj.parent / path_obj.stem)
                completed_base_paths.add(base_path)
        except Exception:
            if self.completed_file.exists():
                with open(self.completed_file, "r") as f:
                    for line in f:
                        line = line.strip()
                        if line:
                            path_obj = Path(line)
                            base_path = str(path_obj.parent / path_obj.stem)
                            completed_base_paths.add(base_path)
        return completed_base_paths

    def _filter_pending_files(self, completed_files: set) -> Tuple[List[str], List[str], int]:
        """Filtra archivos pendientes, separando válidos y huérfanos"""
        remaining_pending = []
        orphaned_files = []
        files_removed = 0

        try:
            db_pending = get_pending_files()
        except Exception:
            db_pending = []

        for p in db_pending:
            file_path = str(p)
            if not file_path:
                continue

            result = self._get_pending_file_action(file_path, completed_files)
            if result == "remove":
                files_removed += 1
            elif result == "orphan":
                orphaned_files.append(file_path)
                files_removed += 1
            else:
                remaining_pending.append(file_path)

        return remaining_pending, orphaned_files, files_removed

    def _get_pending_file_action(self, file_path: str, completed_files: set) -> str:
        """Procesa una línea individual del archivo pending y retorna la acción a tomar"""
        pending_path_obj = Path(file_path)

        # 1. Si ya está completado (procesado exitosamente), remover de pending.
        # El estado va por huella: no se infiere nada de un .mp4 con el mismo nombre.
        if file_path in completed_files:
            return "remove"

        # 2. Si el archivo original no existe (huérfano), remover
        if not pending_path_obj.exists():
            self.logger.warning(f"Archivo huérfano removido de pending (no existe): {pending_path_obj.name}")
            return "orphan"

        # 3. Archivo válido (la cuarentena de fallidos vive en la BD), mantener en pending
        return "keep"

    @staticmethod
    def _is_resource_failure(error: str) -> bool:
        """True si el error es por falta de recursos (SIGKILL/OOM, timeout)
        en vez de un problema real del archivo (códec corrupto, validación).
        Estos fallos no consumen intentos de la cuarentena (record_failure).
        """
        return any(marker in error for marker in RESOURCE_FAILURE_MARKERS)

    def _rewrite_pending_file(self, remaining_pending: List[str]) -> None:
        """Actualiza la tabla pending_files en la DB con la lista de remaining_pending."""
        try:
            current = {str(p) for p in get_pending_files()}
        except Exception:
            current = set()

        remaining_set = set(remaining_pending)

        # Remover los que no deben quedarse
        to_remove = current - remaining_set
        for r in to_remove:
            try:
                remove_pending(r)
            except Exception:
                pass

        # Añadir los que faltan
        to_add = remaining_set - current
        for a in to_add:
            try:
                add_pending(a)
            except Exception:
                pass

    def _log_cleanup_results(
        self, files_removed: int, orphaned_count: int, files_kept: int, orphaned_files: List[str]
    ) -> None:
        """Loggea los resultados de la limpieza"""
        self.logger.info(f"Archivos procesados removidos de pendientes: {files_removed}")
        if orphaned_count > 0:
            self.logger.warning(f"Archivos huérfanos encontrados y removidos: {orphaned_count}")
            for orphaned in orphaned_files:
                self.logger.warning(f"  Huérfano: {orphaned}")
        self.logger.info(f"Archivos mantenidos en pendientes: {files_kept}")

        if files_removed > 0 or orphaned_count > 0:
            self.logger.info("Limpieza de lista de pendientes completada")

    def _check_all_pending_processed(self) -> None:
        """Verifica si todos los archivos pendientes ya están procesados y termina si es así"""
        # Lee archivos pendientes actuales desde la DB (fuente de verdad; el archivo
        # pending-compression.txt es legacy y ya no lo escribe el scanner)
        try:
            pending_lines = [str(p) for p in get_pending_files()]
        except Exception:
            pending_lines = []

        if not pending_lines:
            self.logger.info("No hay archivos pendientes - todos procesados")
            return

        # Carga archivos completados para comparación
        completed_files = self._load_completed_files()

        # Normaliza rutas para comparación (convierte rutas absolutas a relativas desde media_dir)
        def normalize_path(path_str: str) -> str:
            """Normaliza una ruta para comparación"""
            path_obj = Path(path_str)
            base_prefix = str(MediaJellyPaths.get_base_path()) + "/"

            # Reemplaza diferentes prefijos de ruta para normalizar
            path_str_normalized = str(path_obj)
            path_str_normalized = path_str_normalized.replace(base_prefix, "")
            path_str_normalized = path_str_normalized.replace("/mediajelly/", "")

            return path_str_normalized

        # Verifica cada archivo pendiente
        all_processed = True
        for pending_path in pending_lines:
            # Normaliza la ruta pendiente
            normalized_pending = normalize_path(pending_path)

            # Verifica si está en archivos completados (comparando rutas normalizadas)
            found_in_completed = False
            for completed_path in completed_files:
                normalized_completed = normalize_path(completed_path)
                if normalized_pending == normalized_completed:
                    found_in_completed = True
                    break

            if not found_in_completed:
                all_processed = False
                break

        if all_processed:
            self.logger.info(f"Todos los {len(pending_lines)} archivos pendientes ya están procesados - terminando")
            # Limpia la cola de pendientes en la DB ya que todos están procesados
            for pending_path in pending_lines:
                try:
                    remove_pending(pending_path)
                except Exception:
                    pass
            # Compatibilidad: si el archivo legacy existiera, lo elimina también
            self.pending_file.unlink(missing_ok=True)
        else:
            remaining_count = len(pending_lines)
            self.logger.info(f"Aún quedan {remaining_count} archivos pendientes por procesar")

    def _send_completion_notification(self) -> None:
        """Envía notificación de completado cuando llega al 100%"""
        try:
            notifier_script = self.scripts_dir / "mediajelly_notifier.py"
            if not notifier_script.exists():
                self.logger.warning("Script de notificaciones no encontrado, omitiendo notificación")
                return

            # Determinar status basado en si hubo errores
            status = "error" if self.stats.errors else "success"

            # Preparar comando de notificación
            cmd = [
                sys.executable,
                str(notifier_script),
                "scan_result",
                status,
                str(self.stats.files_found),
                str(self.stats.files_new),
                str(self.stats.files_processed),
                str(self.stats.files_compressed),
                str(self.stats.files_renamed),
                str(self.stats.files_skipped),
                "0",  # subtitles_translated (no aplicable en processor)
                "0",  # subtitles_errors (no aplicable en processor)
            ]

            self.logger.info("Enviando notificación de completado...")
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)

            if result.returncode == 0:
                self.logger.info("Notificación de completado enviada correctamente")
            else:
                self.logger.error(f"Error enviando notificación de completado: {result.stderr}")

        except Exception as e:
            self.logger.error(f"Error enviando notificación de completado: {e}")

    def _send_over_100_notification(
        self, raw_percentage: float, current_file: int, total_files: int, files_new: int
    ) -> None:
        """Envía notificación de aviso cuando el progreso excede 100%"""
        try:
            notifier_script = self.scripts_dir / "mediajelly_notifier.py"
            if not notifier_script.exists():
                self.logger.warning("Script de notificaciones no encontrado, omitiendo notificación de progreso >100%")
                return

            error_message = f"{EmojiGenerator.warning_msg()} AVISO: Progreso excedió 100% ({raw_percentage:.1f}%) - Revisar estado del sistema"

            # Preparar comando de notificación de procesamiento con información real
            cmd = [
                sys.executable,
                str(notifier_script),
                "scan_result",
                "warning",
                str(total_files),  # files_found
                str(files_new),  # files_new
                str(current_file),  # files_processed
                str(self.stats.files_compressed),  # files_compressed
                str(self.stats.files_renamed),  # files_renamed
                str(self.stats.files_skipped),  # files_skipped
            ]

            self.logger.warning(f"Enviando notificación de progreso >100%: {raw_percentage:.1f}%")
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)

            if result.returncode == 0:
                self.logger.info("Notificación de progreso >100% enviada correctamente")
            else:
                self.logger.error(f"Error enviando notificación de progreso >100%: {result.stderr}")

        except Exception as e:
            self.logger.error(f"Error enviando notificación de progreso >100%: {e}")


class VideoQualityImprover:
    """Clase para mejorar la calidad de videos sin aumentar significativamente el tamaño"""

    def __init__(self, logger):
        self.logger = logger

    def improve_video_quality(self, input_file: Path, output_file: Path, has_spanish: bool) -> bool:
        """Aplica mejoras de calidad al video sin aumentar el tamaño significativamente

        Mejoras aplicadas:
        - Normalización de audio (mejor volumen consistente)
        - Mejora de metadatos
        - Optimización leve de colores/contraste
        - Mejora de subtítulos embebidos (si los hay)
        """
        try:
            self.logger.info(f"Aplicando mejoras de calidad a: {input_file.name}")

            # Verificar que el archivo de entrada existe
            if not input_file.exists():
                self.logger.error(f"Archivo de entrada no existe: {input_file}")
                return False

            # Comando ffmpeg para mejoras de calidad
            ffmpeg_cmd = self._build_quality_improvement_command(input_file, output_file, has_spanish)

            self.logger.info("Ejecutando mejoras de calidad...")
            start_time = time.time()

            result = subprocess.run(ffmpeg_cmd, capture_output=True, text=True, timeout=FFMPEG_TIMEOUT)

            elapsed_time = time.time() - start_time

            if result.returncode == 0 and output_file.exists():
                self.logger.info(f"Mejoras de calidad aplicadas exitosamente en {elapsed_time:.1f}s")
                return True
            else:
                self.logger.error(f"Error aplicando mejoras de calidad: código {result.returncode}")
                if result.stderr:
                    self.logger.error(f"FFmpeg stderr: {result.stderr[:500]}...")
                return False

        except subprocess.TimeoutExpired:
            self.logger.error(f"Timeout aplicando mejoras de calidad ({FFMPEG_TIMEOUT/3600:.1f}h): {input_file.name}")
            return False
        except Exception as e:
            self.logger.error(f"Error aplicando mejoras de calidad: {e}")
            return False

    def _build_quality_improvement_command(self, input_file: Path, output_file: Path, has_spanish: bool) -> List[str]:
        """Construye comando ffmpeg para mejoras de calidad"""
        cmd = ["ffmpeg", "-hide_banner", "-y"]

        # Input
        cmd.extend(["-i", str(input_file)])

        # Filtros de video más simples para no aumentar significativamente el tamaño
        video_filters = []

        # Solo mejora leve de contraste/color (muy sutil)
        video_filters.append("eq=contrast=1.02:brightness=0.01:saturation=1.05")

        # Reducción muy leve de ruido
        video_filters.append("hqdn3d=1:1:3:3")

        # Aplicar filtros de video con codec especificado
        if video_filters:
            cmd.extend(["-vf", ",".join(video_filters)])
            cmd.extend(["-c:v", "libx264", "-preset", "ultrafast", "-crf", "18"])

        # Audio: normalización simple
        cmd.extend(["-af", "loudnorm=I=-16:TP=-1.5:LRA=11", "-c:a", "aac", "-b:a", "128k"])

        # Subtítulos si tiene español
        if has_spanish:
            cmd.extend(
                [
                    "-map",
                    "0:s:m:language:spa?",
                    "-map",
                    "0:s:m:language:esp?",
                    "-map",
                    "0:s:m:language:es?",
                    "-map",
                    "0:s:m:language:lat?",
                    "-c:s",
                    "mov_text",
                ]
            )

        # Metadatos mejorados
        cmd.extend(
            [
                "-metadata",
                "title=" + input_file.stem,
                "-metadata",
                "artist=MediaJelly",
                "-metadata",
                "comment=Procesado con mejoras de calidad",
                "-metadata",
                "creation_time=" + datetime.now().isoformat(),
                "-movflags",
                MOVFLAGS_FASTSTART,
                "-avoid_negative_ts",
                "make_zero",
                str(output_file),
            ]
        )

        return cmd


def main():
    """Función principal"""
    processor = MediaJellyProcessor()

    # Registrar guardado de progreso al salir
    atexit.register(
        lambda: processor._save_progress_state(
            processor.stats.files_processed, processor.stats.files_found, "Terminado por atexit", status="interrupted"
        )
    )

    # Manejo de señales para terminación limpia
    def signal_handler(signum, frame):
        processor.logger.info(f"Recibida señal {signum}, guardando progreso y terminando...")
        # Usa las estadísticas actuales en memoria para guardar el progreso
        current_file = processor.stats.files_processed
        total_files = processor.stats.files_found
        current_file_name = f"Terminado por señal {signum}"

        # Guarda el progreso con las estadísticas actuales
        processor._save_progress_state(current_file, total_files, current_file_name, status="interrupted")
        # En lugar de sys.exit(0), lanza KeyboardInterrupt para una terminación limpia
        raise KeyboardInterrupt(f"Señal {signum} recibida")

    signal.signal(signal.SIGTERM, signal_handler)
    signal.signal(signal.SIGINT, signal_handler)

    # Ejecuta procesamiento
    try:
        stats = processor.run()

        # Imprime estadísticas
        print(f"Procesados: {stats.files_processed}")
        print(f"Comprimidos: {stats.files_compressed}")
        print(f"Renombrados: {stats.files_renamed}")
        print(f"Omitidos: {stats.files_skipped}")
    except KeyboardInterrupt:
        processor.logger.info("Procesamiento interrumpido por señal")
        print("Procesamiento interrumpido")


if __name__ == "__main__":
    main()
