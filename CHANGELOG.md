# Changelog - MediaJelly

Registro de cambios del proyecto MediaJelly, un servidor multimedia automatizado con Docker.

## [Sin publicar]

### Bot de Telegram

- **Menú de comandos**: al arrancar, el bot registra sus comandos en el botón «Menú» de Telegram (`/status`, `/organize`, `/recibidos`, `/pendientes`, `/completados`, `/errores`, `/subtitulos`, `/disco`, `/cancel`, `/ayuda`). `/ayuda` sale de la misma lista. Si Telegram no responde, el bot sigue funcionando sin menú.
- **Más formatos de temporada y episodio**: el auto-organizado reconoce nombres como `Season 2 Episodio 11`, `Temporada 2 Capítulo 11`, `2nd Season Episode 11`, `Segunda Temporada Episodio 11`, `Season 2 - 11` y `T2E11`. Los nombres con parte (`Season 3 Part 2`) o sin temporada quedan en `/organize` para confirmar la numeración.
- **Subtítulo de temporada en el nombre**: reconoce el episodio en nombres como `Season 2 Arise from the Shadow Episodio 1`. En `/organize`, con la temporada detectada basta escribir el número del episodio.
- **Reemplazo de episodios**: si el episodio ya existe con otro nombre, el bot compara el audio de ambos con las reglas de idioma y reemplaza el video cuando el nuevo las cumple mejor. Si una pista no trae idioma, lo reconoce del audio con Whisper. En empate, duración distinta o idioma sin resolver, pregunta. El video anterior queda en `media/.trash/reemplazados/`; los `.srt` y el `.nfo` no se tocan y el nuevo toma su nombre.
- **Descargas con el mismo nombre**: si Telegram entrega el archivo con el nombre recortado y sin episodio (`…_Episodio.mp4`) y el caption sí lo trae, el archivo se guarda con el nombre del caption. Una descarga ya no pisa a otra que espera en `/organize`: se guarda como `… (2)`.
- **Lista de archivos por organizar**: `/organize` y `/recibidos` muestran los archivos recibidos con un botón cada uno, 8 por página. Cada archivo se puede organizar sin seguir el orden de llegada, volver a parsear desde su nombre, recibir un título escrito a mano (si trae temporada y episodio se organiza solo) o borrarse del disco tras confirmar. Al terminar, cancelar o borrar, el mismo mensaje vuelve a la lista.
- **Registro de mensajes**: todo lo que el bot y el notificador envían, editan o borran queda en `scripts/tmp/logs/telegram_mensajes.log`, una línea por mensaje. Las ediciones del progreso de descarga no se anotan.

### Notificaciones

- **Resumen de procesamiento con nombres**: el aviso de cada corrida lista los archivos comprimidos y los omitidos (hasta 10 por lista, luego «y N más») e indica cuántos quedaron pospuestos por falta de recursos. Si en la corrida solo hubo omitidos y no hubo errores, no se envía.
- **Subtítulos sin actividad**: el resumen de traducción de subtítulos solo se envía si hubo extracción, traducción o errores. Ya no llega el aviso diario de «1 archivo analizado» sin cambios.
- **Nombre del archivo en cada paso de `/organize`**: tipo, subtipo, carpeta, título, «detectando idioma» y error al mover muestran el archivo. La pregunta de reemplazo muestra el nuevo y el existente.
- **Un mensaje por descarga**: el aviso «en cola» o «recibido» se edita con el progreso y el resultado, en vez de enviar otro mensaje. El progreso muestra el nombre.
- **Una sola lista `/organize`**: al abrir otra, la anterior pasa a «Lista reemplazada» y sus botones dejan de funcionar. Si hay un archivo moviéndose, se pide esperar.
- **`/disco`**: si `/media` y `/tmp` están en el mismo disco, se muestran una sola vez. Corregido «Comprensión completada» en `/status`.

### Compresión

- **Latino primero**: si un video trae varias pistas en español, la latina queda como primera pista al comprimir, para que el reproductor la use por defecto. El resto del español se conserva en su orden.

### Mantenimiento

- **Logs solo en `scripts/tmp/logs`**: se elimina la carpeta `scripts/logs`, que quedaba vacía. El resumen del notificador vuelve a leer `compression-success.log` desde `tmp/logs`; antes lo buscaba en `scripts/logs` y no lo encontraba.

### Subtítulos con idioma, verificación y audio desfasado

- **Idioma en el nombre del subtítulo**: Whisper y las pistas incrustadas guardan `{video}.{idioma}.srt` (`.ja.srt`, `.en.srt`). Si ya es español queda solo `.es.srt`, sin el `.srt` duplicado que Jellyfin mostraba como «Desconocido». El traductor encuentra los `.{idioma}.srt` sin traducir y no los vuelve a transcribir.
- **Audio normalizado antes de transcribir**: el audio que recibe Whisper pasa por filtros de voz (`highpass`, `lowpass`, `dynaudnorm`, `loudnorm`), para que los diálogos bajos no se pierdan bajo la música.
- **Verificación de las transcripciones en español**: se mide qué parte de la voz quedó subtitulada, las alucinaciones y la confianza del modelo. Si no pasa, se reintenta una vez con un VAD más sensible y `beam_size=5`. Si sigue sin pasar, el archivo queda marcado «Subtítulo a revisar».
- **Audio desfasado**: si una pista de audio dura más de 5 s más o menos que el video (doblaje de otro corte), se marca «Audio desfasado» y se avisa una sola vez por Telegram. Los subtítulos se generan igual.
- **Panel**: vista «A revisar» con los avisos e insignias en el detalle del video.
- **`mediajelly_renombrar_subs.py`**: pasa la biblioteca al nuevo esquema; borra los `.srt` idénticos al `.es.srt`, renombra los demás a su idioma y los `.hi.srt` en inglés a `.en.sdh.srt`. Con `--auditar-desfase` lista y marca el audio desfasado. Sin `--aplicar` solo muestra el plan.

### Recursos del equipo

- **Prioridad baja frente al escritorio**: todos los servicios tienen `cpu_shares: 256`. Si el escritorio pide CPU, gana; si el equipo está libre, los contenedores usan toda la que tienen asignada.
- **Reservas de memoria**: `mediajelly-cron` y `jellyfin` reservan 512 MB en lugar de 2 GB. Los límites (`mem_limit`) no cambian. `oom_score_adj: 500` en `mediajelly-cron`, `jellyfin` y `flaresolverr`: si se agota la RAM, el kernel los elige antes que a las aplicaciones del escritorio.
- **`scripts/modo.sh`**: modo trabajo (L-V 07:30-18:30) y modo libre, aplicados en vivo con `docker update`, sin reiniciar el stack:
  - en modo trabajo, `mediajelly-cron` y `jellyfin` bajan a 1.5 CPUs y se detienen `flaresolverr`, `jackett`, `bazarr` y `seerr`;
  - `modo.sh --instalar` crea un timer de usuario que cambia de modo a las 07:30 y 18:30 y al iniciar sesión.

### Correcciones

- **Zona horaria en los jobs de cron**: el entrypoint aplica `TZ` a `/etc/localtime` en cada arranque. Antes cron lanzaba los scripts sin `TZ` y veían UTC, por lo que la "noche" caía entre las 19:00 y las 00:59 hora local.
- **Corte real de subtítulos a las 06:00**: el cron runner lanza el traductor como subproceso y lo termina (con ffmpeg/Whisper) al acabar la ventana 00:00-05:59. El progreso se conserva y se reanuda la noche siguiente.
- **4K/UHD a 1080p en la compresión**: el procesador recodifica el contenido 2160p a 1080p (con tonemapping a SDR si es HDR) en lugar de remuxarlo. Antes un H.264 4K de bitrate bajo pasaba como "ya optimizado" y el Roku Express no podía reproducirlo.
- **Escáner**: un `.srt` genérico que no está en español ya no cuenta como "tiene subtítulos"; el video queda pendiente para traducirlo.
- **Subtítulos en el Roku**: el Roku no muestra los subtítulos `mov_text` incrustados en el MP4 (Jellyfin los extrae al vuelo y llegan tarde). Ahora el traductor publica la pista española incrustada como `.es.srt` externo, sin traducir y sin etiquetas `<font>`, y el escáner encola los videos que solo tienen el español incrustado. Las pistas de imagen (PGS) siguen contando como resueltas.
- **Errores fijos de la traducción**: cuatro videos fallaban en cada ciclo ("5 fallos seguidos"). Ahora se quitan del `.srt` los dibujos vectoriales de los ASS, que eran cues de hasta 60 000 caracteres (el `.srt` de JJK S03E03 pasa de 215 MB a 2 MB). Tampoco se envían los cues sin letras (`…`, `。`), a los que Yandex responde 502. Las líneas de más de 3000 caracteres se traducen por partes, y el texto repetido de la rotulación se traduce una sola vez por archivo.
- **Alucinaciones de Whisper**: la transcripción quita los bucles (la misma frase en 3 o más cues seguidos), los créditos inventados ("Amara.org") y los cues sin texto, y reduce las repeticiones de caracteres y palabras. `repair_whisper_hallucinations.py --write` corrige los `.srt` y `.es.srt` ya transcritos.

### Rendimiento del ciclo

- **Traductor de NFO**: solo traduce texto descriptivo (`plot`, `outline`, `tagline`, `review`, `biography`). Antes traducía también campos técnicos y los dañaba (`<watched>FALSO`, `<codec>CAA`, `<language>japonés`). `repair_nfo_fields.py --write` restaura los booleanos.
- **NFO incremental**: solo se revisan los `.nfo` nuevos o modificados (estado en `scripts/tmp/nfo_state.json`); se eliminó el `chmod -R 777` sobre la biblioteca y la doble pasada por archivo.
- **NFO en segundo plano**: ya no retrasa la compresión.
- **Subtítulos y compresión en paralelo de noche** (Whisper en CPU, compresión en GPU). El traductor deja para un ciclo posterior los videos que aún esperan compresión, lo que además evita `.srt` huérfanos tras el renombrado.
- **Escáner**: las comprobaciones de subtítulos con `ffprobe` se ejecutan en paralelo.
- `mediajelly-cron` pasa de 3 a 5 CPUs.

### Mejoras de subtítulos

- **Transcripción con faster-whisper** (VAD + marcas por palabra) en lugar de openai-whisper, que queda como fallback: mejor sincronía y menos tiempo por episodio. Los cues se limitan a 7 s y no se solapan; el audio se extrae alineado a t=0.
- **Modelo `large-v3-turbo`** para transcribir (antes `small`), con `small` como respaldo si no carga. Se le pasan los personajes y el título del `.nfo` como referencia para los nombres propios.
- **Cortes de línea** en fin de frase o coma, y sin mayúscula forzada cuando la línea continúa una frase.
- **Selección de pista embebida por metadatos**: se descartan pistas forzadas y de carteles/canciones, se prioriza inglés y se extrae solo la pista elegida.
- **Regla de cobertura**: un subtítulo existente o embebido solo se usa como fuente si llega al 60 % de la duración del video y tiene al menos 2 cues por minuto; si no, se recurre a Whisper.
- **Un solo `ffprobe` por archivo** en el traductor.
- **Regeneración**: `mediajelly_subtitle_translator.py --regenerate <video>` rehace un subtítulo desde el audio; `requeue_whisper_subtitles.py --write` encola los generados antes con Whisper y el cron runner los rehace de noche (`--redo-queue`).

## [v3.2.4] - 2025-11-10

### Nuevas Características

- **Sistema de Detección Inteligente de Idiomas**:
  - Nuevo script `mediajelly_language_detector.py` con integración de Whisper AI
  - Análisis automático de streams de audio para detectar idiomas precisos
  - Validación segura de comandos subprocess con lista blanca (solo ffprobe/ffmpeg)
  - Detección de idiomas embebidos y externos con prioridades inteligentes
  - Optimización de recursos con modelo Whisper 'tiny' para mejor rendimiento

- **Limpieza Automática de Subtítulos Duplicados**:
  - Nuevo script `clean_duplicate_subtitles.py` para gestión de subtítulos
  - Eliminación automática de archivos .hi.srt (hindú) y .es-MX.srt duplicados
  - Priorización de subtítulos .es.srt sobre variantes regionales
  - Agrupación inteligente por nombre base de archivo para detectar duplicados
  - Compatibilidad con contenedor Docker y sistema host

- **Infraestructura Docker Optimizada**:
  - Reorganización completa de `docker-compose.yaml` con mejores prácticas
  - Límites de recursos (CPU, memoria) para todos los servicios
  - Healthchecks automáticos para servicios críticos
  - Configuración de logging centralizada con rotación automática
  - Optimización de volúmenes con permisos específicos (ro/rw)
  - Red personalizada con configuración de bridge optimizada

### Mejoras del Sistema

- **📊 Refactorización Completa del Cron Runner**:
  - Nuevo sistema de ejecución cíclica con detección de idiomas integrada
  - Ejecución secuencial: scanner → detector de idiomas → processor/subtítulos
  - Lógica horaria mejorada: compresión diurna, subtítulos nocturnos (00:00-05:59)
  - Integración directa de funciones Python en lugar de subprocess
  - Mejor manejo de concurrencia y bloqueos de archivos

- **🛡️ Seguridad y Validación Mejorada**:
  - Corrección de vulnerabilidades SonarQube en `mediajelly_language_detector.py`
  - Validación de entrada en todas las funciones críticas
  - Manejo seguro de subprocess con timeouts y validación de comandos
  - Eliminación de imports incorrectos y variables globales no utilizadas
  - Constantes definidas para rutas de archivos y configuración

- **⚡ Optimizaciones de Rendimiento**:
  - Modelo Whisper optimizado de 'small' a 'tiny' para mejor velocidad
  - Procesador con configuración adaptativa de concurrencia
  - Mejora en el manejo de memoria y CPU en contenedores
  - Optimización de timeouts y reintentos en operaciones críticas

### Correcciones

- **Sintaxis y Linting**:
  - Corrección de errores de sintaxis en scripts Python
  - Eliminación de código duplicado y variables no utilizadas
  - Mejora en la legibilidad y mantenibilidad del código

- **Gestión de Errores**:
  - Manejo mejorado de excepciones en operaciones críticas
  - Logging mejorado con emojis informativos
  - Recuperación automática de estados corruptos

### Documentación

- **README.md Actualizado**:
  - Nueva sección detallada de scripts Python del sistema
  - Descripción de funcionalidades clave y arquitectura
  - Información sobre detección de idiomas y limpieza de subtítulos
  - Estructura del proyecto actualizada con nuevos scripts

## [v3.2.3] - 2025-01-27

### Características

- **Doble pasada automática de traducción**:
  - Eliminación del sistema de verificación condicional de palabras en inglés
  - Implementación de doble pasada automática: el traductor procesa todo el contenido dos veces consecutivas
  - Simplificación del código eliminando listas hardcodeadas y funciones de verificación complejas
  - Mejor calidad de traducción garantizada mediante procesamiento redundante automático

- **Correcciones de linting**:
  - Arreglados errores de sintaxis y variables no utilizadas
  - Mejor legibilidad del código y reducción de complejidad cognitiva

## [v3.2.2] - 2025-10-21

### Mejoras

- **Soporte multiidioma para subtítulos embebidos**:
  - Ahora acepta subtítulos embebidos en cualquier idioma soportado (ES, EN, FR, DE, IT, PT, RU, JA, KO, ZH)
  - Detección automática de idioma de subtítulos embebidos antes de extraerlos
  - Mejor parsing de subtítulos con formato HTML para traducciones precisas
  - Reconstrucción correcta del formato HTML después de la traducción

- **Mejoras en calidad de traducción**:
  - Extracción de texto puro de etiquetas HTML antes de traducir
  - Reconstrucción del formato visual después de la traducción
  - Eliminación de traducciones mixtas (francés + español) en subtítulos embebidos
  - Mejor manejo de subtítulos con formato complejo

- **Control horario mejorado**:
  - **Detención automática a las 6:00 AM**: El procesamiento nocturno de subtítulos se detiene automáticamente cuando llega la hora límite (6:00 AM)
  - Verificación de hora en tiempo real durante el procesamiento
  - Optimización de recursos evitando procesamiento durante horas pico

- **Re-traducción de subtítulos existentes**:
  - Nueva opción `--retranslate` para forzar la re-traducción de archivos .es.srt ya existentes
  - Corrección de traducciones parciales en subtítulos embebidos complejos
  - Traducción completa de expresiones compuestas como "[Gasps, groans]" → "[Jadeos, gemidos]"

- **Optimizaciones de rendimiento**:
  - Procesamiento más rápido para subtítulos embebidos (6 minutos vs 7 minutos)
  - Reducción de líneas procesadas innecesarias
  - Mejor detección de subtítulos útiles vs subtítulos que requieren Whisper
  - **Simplificación de salida**: Solo se guarda el archivo final en español (.es.srt), eliminando archivos intermedios de debugging

### Correcciones

- **Permisos de archivos**: Corregido error de permisos en `pending-compression.txt` que impedía escribir archivos de pendientes
- **Método faltante**: Agregado método `send_error_notification()` en `MediaJellyCronRunner` para notificaciones de error
- **Manejo de errores**: Mejorado el manejo de excepciones en el proceso de escaneo
  - Notificación dedicada `send_night_subtitle_notification()` para resultados nocturnos
  - Detección automática de horario con `is_night_time()`
  - **Corrección de notificaciones duplicadas**: detecta y evita notificaciones repetidas cuando no hay cambios
  - **Nueva función `_reset_notification_state()`**: resetea `notified=false` cuando hay archivos nuevos
  - **Gestión de estados consistente**: `status` cambia a 'processing' al inicio y 'completed' al final

- **mediajelly_subtitle_translator.py**:
  - **Limpieza automática de extensiones de idioma**: archivos `.en.srt`, `.eng.srt`, etc. se convierten a `.es.srt` al traducir
  - Eliminación de extensiones duplicadas (evita `.en.es.srt`, genera directamente `.es.srt`)
  - Soporte para múltiples idiomas: `.fre`, `.ger`, `.ita`, `.por`, `.rus`, `.jpn`, `.kor`, `.chi`

### Rendimiento

- **Mejora del modelo Whisper**:
  - Cambio del modelo de Whisper de `small` a `tiny` para mejor rendimiento en procesamiento masivo (~3-5x más rápido)
  - **Revertido a `small`** para mejor precisión en pruebas de calidad
  - ~~Nueva funcionalidad de debugging: guarda archivos `.en.srt` (Whisper) y `.es.srt` (traducidos) para comparación~~
  - Mejor calidad de subtítulos extraídos del audio sin subtítulos embebidos
- **Separación horaria**: Reduce carga diurna, optimiza recursos para procesamiento intensivo de noche

### Notas Técnicas

- Procesamiento nocturno usa Whisper de forma secuencial (lock global)
- Archivos procesados diurnamente se marcan como completados, subtítulos pendientes para noche
- Notificaciones separadas para procesamiento diurno y nocturno

## [v3.2.0] - 2025-01-26

### Nuevas Funcionalidades Mayores

- **Procesamiento concurrente de subtítulos**:
  - Uso de `ThreadPoolExecutor` para procesar múltiples archivos simultáneamente
  - Parámetro `--max-workers` para controlar nivel de concurrencia (default: 2)
  - Thread-safe para escritura de `progress.json` y logs
  - Mejor aprovechamiento de CPU multi-core

- **Extracción de subtítulos del audio con Whisper**:
  - Integración de OpenAI Whisper para speech-to-text
  - Extracción automática cuando no hay subtítulos embebidos
  - Auto-detección de idioma del audio
  - Modelo `tiny` para eficiencia en CPU Intel i5-8250U
  - Parámetro `--no-whisper` para deshabilitar si es necesario
  - Generación de archivos .srt con timestamps precisos

### Mejoras en Procesamiento Concurrente

- **mediajelly_subtitle_translator.py**:
  - Nuevo método `extract_subtitles_from_audio()` con soporte Whisper
  - Método `_format_timestamp()` para conversión a formato SRT
  - Procesamiento concurrente en `process_directory()` y `process_file_list()`
  - Lock threading para operaciones thread-safe
  - Logs mejorados con indicadores visuales (✓, ✗)
  - Tracking de uso de Whisper en progress.json

- **Dockerfile.hybrid**:
  - Agregadas dependencias `openai-whisper`, `torch`, `torchaudio`
  - Optimización de instalación con `--no-cache-dir`
  - Soporte completo para speech recognition

- **mediajelly_cron_runner.py**:
  - Parámetros adicionales `max_workers` y `use_whisper` en `run_subtitle_translator()`
  - Logs informativos sobre configuración de Whisper y concurrencia

### Rendimiento en v3.2.0

- **Velocidad**: 2-3x más rápido con 2 workers en CPU de 4 cores
- **Whisper**: ~5-10x tiempo real (video 24min → 2-5min procesamiento)
- **RAM**: ~1-2GB por worker activo
- **Modelo**: Whisper `tiny` (~80-85% precisión, perfecto para traducción masiva de series)

### Documentación

- Nuevo archivo `INSTRUCCIONES_TRADUCCION_SUBTITULOS_V2.md` con:
  - Guía completa de uso de Whisper
  - Ejemplos de procesamiento concurrente
  - Requisitos de hardware y software
  - Troubleshooting y limitaciones
  - Métricas de rendimiento

### Notas Técnicas en v3.2.0

- Whisper se carga lazy (solo cuando se necesita)
- Audio temporal se extrae a 16kHz mono para Whisper
- Limpieza automática de archivos temporales
- Compatible con CPU (no requiere GPU, pero puede aprovecharla)
- Thread-safe: Múltiples workers pueden escribir logs sin conflictos

## [v3.1.0] - 2025-01-20

### Nuevas Funcionalidades en v3.1.0

- **Sistema de traducción automática de subtítulos**:
  - `mediajelly_subtitle_translator.py`: Nuevo script para extracción y traducción automática de subtítulos
  - Detección automática de archivos sin audio en español
  - Extracción de subtítulos embebidos usando ffmpeg
  - Traducción automática al español usando translatepy y langdetect
  - Integración completa con el flujo de procesamiento de MediaJelly
  - Notificaciones de Telegram con estadísticas de subtítulos traducidos
  - Registro detallado en archivo de log dedicado
  - Actualización del archivo progress.json con estadísticas de traducción
  - Soporte para procesar directorios completos o listas específicas de archivos

### Mejoras en Traducción de Subtítulos

- **Dockerfile.hybrid**:
  - Agregadas dependencias `translatepy` y `langdetect` para traducción de subtítulos
  - Optimización de instalación de paquetes Python
- **mediajelly_cron_runner.py**:
  - Integración del traductor de subtítulos en el flujo automático
  - Nuevas estadísticas de subtítulos en el sistema de tracking
  - Traducción solo de archivos procesados (comprimidos/renombrados)
  - El procesamiento se considera completo solo después de intentar la traducción
  - Notificaciones de éxito incluso si la traducción falla (con indicador de error)
  - Nuevo método `get_processed_files()` para obtener archivos procesados
- **mediajelly_notifier.py**:
  - Soporte para notificaciones de subtítulos traducidos
  - Nuevos parámetros en mensajes de Telegram para subtítulos
  - Mejora en formato de mensajes con información de traducción
  - Indicadores de estado de traducción (exitosa, parcial, fallida)
- **mediajelly_subtitle_translator.py**:
  - Nuevo método `process_file_list()` para procesar listas específicas de archivos
  - Flexibilidad para procesar directorios completos o archivos individuales

### Notas Técnicas en v3.1.0

- La traducción de subtítulos se ejecuta automáticamente después del procesamiento de archivos
- Solo se procesan archivos que fueron comprimidos, renombrados o marcados para procesamiento
- Solo se traducen archivos que no tienen audio en español
- Se omiten archivos que ya tienen subtítulos en español (_ES.srt)
- El sistema usa herramientas gratuitas y open-source (translatepy, langdetect, ffmpeg)
- No se requieren APIs de pago para la traducción
- Si la traducción falla, el procesamiento se marca como exitoso con indicador de traducción fallida

## [v3.0.0] - 2025-01-12

### Cambios Mayores

- **Migracion completa a Python**: Todos los scripts principales ahora estan escritos en Python para mejor mantenibilidad y robustez
- **Cambio de cliente torrent**: Reemplazo de qBittorrent con Transmission como cliente torrent principal
- **Reestructuracion del proyecto**: Movimiento de scripts desde `.scripts/` a `scripts/` para mejor organizacion

### Nuevas Funcionalidades

- **Scripts Python especializados**:
  - `mediajelly_cron_runner.py`: Orquestador principal optimizado
  - `mediajelly_scanner.py`: Escaner inteligente de archivos multimedia
  - `mediajelly_emoji.py`: Utilitario para manejo de emojis en notificaciones
  - `clean_duplicates.py`: Herramienta para limpieza de duplicados
  - `normalize_paths.py`: Utilitario para normalizacion de rutas
- **Dockerfile.hybrid**: Configuracion Docker para entorno hibrido
- **.dockerignore**: Optimizacion de construccion de imagenes Docker
- **Archivo .env**: Variables de entorno para configuracion

### Mejoras en Migración a Python

- **docker-compose.yaml**: Actualizado con configuracion de Transmission
- **.gitignore**: Patrones de exclusion mas especificos y completos
- **Scripts de instalacion**: Mejorada configuracion automatica del sistema
- **Configuracion de crontab**: Actualizada para nuevos scripts Python

### Eliminaciones

- **Scripts Bash obsoletos**:
  - `cleanup-partial-compressed.sh`
  - `cron-runner.sh`
  - `manage-logs.sh`
  - `process-compression.sh`
  - `scan-to-pending.sh`
  - `telegram-notify.sh`
  - `test-notifications.sh`
- **Dockerfile.cron**: Reemplazado por Dockerfile.hybrid
- **switch-mediajelly.sh**: Script de cambio no utilizado

## [v2.0.1] - 2025-01-12

### Mejoras v2.0.1

- **Calidad de codigo**: Correccion de errores identificados por SonarQube
  - Eliminacion de import duplicado de 'json' en mediajelly_python.py
  - Reemplazo de numeros magicos con constantes descriptivas
  - Agregado de REQUEST_TIMEOUT constante en mediajelly_notifier.py
- **Funcionalidad de verificacion**: Implementacion de `_check_all_pending_processed()` para verificar archivos ya procesados
- **Normalizacion de rutas**: Mejora en comparacion de rutas para diferentes formatos (/home/tafurc/mediaJelly/ vs /mediajelly/)
- **Validacion de integridad**: Validacion mejorada de archivos comprimidos con verificacion de streams de audio

### Correcciones v2.0.1

- **Errores de SonarQube**: Resueltos problemas de calidad de codigo identificados por analisis estatico
- **Verificacion de pendientes**: Archivos ya procesados ahora se verifican correctamente antes de reprocesamiento

## [v2.0.0] - 2025-09-08

### Nuevas Funcionalidades v2.0.0

- **Sistema de notificaciones Telegram**: Notificaciones automaticas de exitos y errores con informacion detallada
- **Ejecucion programada (Cron)**: Script cron-runner.sh para ejecutar automaticamente cada 12 horas
- **Gestion automatica de logs**: Rotacion automatica cuando superan 10MB, maximo 5 comprimidos
- **Validacion de compresion**: Detecta archivos comprimidos mas grandes que el original y corruptos
- **Limpieza de archivos parciales**: Elimina automaticamente archivos .compressed.mp4 corruptos o parciales
- **Procesamiento condicional**: Solo procesa cuando hay archivos pendientes
- **Configuracion de credenciales**: Archivo telegram.conf.example y crontab.example
- **Script de instalacion**: install.sh para configuracion automatica del sistema
- **Exclusion de directorios ocultos**: Filtrado de carpetas que empiezan con punto (.deleted, .trash, etc.)
- **Script de limpieza**: cleanup-partial-compressed.sh para mantenimiento manual

### Mejoras v2.0.0

- **Compresion adaptativa**: Configuracion de compresion basada en tamano del archivo
  - Archivos > 2GB: compresion agresiva (qp 32, preset slow)
  - Archivos > 1GB: compresion moderada (qp 30, preset medium)
  - Archivos < 1GB: compresion rapida (qp 28, preset fast)
  - Archivos < 500MB: solo renombrado a MP4
- **Logs optimizados**: Menos verbosos, solo registra cuando hay trabajo real
- **Validacion de archivos**: Verifica que los archivos existan antes de procesarlos
- **Estadisticas detalladas**: Informacion de reduccion de tamano y procesamiento
- **Manejo de errores robusto**: Mejor tracking de errores especificos por archivo
- **Gitignore actualizado**: Mas patrones de exclusion para limpieza del repositorio

### Correcciones v2.0.0

- **Problema de archivos parciales**: Evita corrupcion al reanudar despues de apagones
- **Validacion real de archivos nuevos**: El scanner ahora valida correctamente archivos nuevos
- **Verificacion de integridad**: Valida archivos comprimidos antes de reemplazar originales
- **Discrepancias en estadisticas**: Extraccion correcta de numeros en reportes de cron
- **Exclusion de carpetas temporales**: Evita procesar directorios .deleted y similares

### Eliminaciones v2.0.0

- **pending-movies.txt**: Archivo no utilizado removido del sistema

## [v1.2.0] - 2025-09-02

### Nuevas Funcionalidades v1.2.0

- **Configuracion de dispositivos para Jellyfin**: Soporte para hardware de GPU
- **Mejora en procesamiento de peliculas**: Mejor organizacion y renombrado
- **Scripts automatizados**: Compresion y procesamiento de medios

### Mejoras v1.2.0

- **Permisos de scripts**: Configuracion correcta de permisos de ejecucion
- **Documentacion**: README.md actualizado con estructura y uso

## [v1.1.0] - 2025-08-31

### Nuevas Funcionalidades v1.1.0

- **Servicio Samba**: Compartir archivos en red
- **Bazarr**: Gestion automatica de subtitulos
- **Script de compresion mejorado**: Renombrado y movimiento automatico de archivos

### Mejoras v1.1.0

- **Docker Compose**: Configuracion optimizada de servicios
- **Gestion de archivos**: Mejor organizacion de medios

## [v1.0.0] - 2025-08-28

### Nuevas Funcionalidades v1.0.0

- **Compresion VAAPI**: Utilizacion de ffmpeg con aceleracion por hardware
- **Deteccion inteligente de episodios**: Mejor organizacion de series
- **Scripts de automatizacion**: Procesamiento batch de archivos multimedia

### Mejoras v1.0.0

- **Eficiencia de compresion**: Uso de GPU para acelerar el procesamiento
- **Organizacion de archivos**: Estructura mejorada para medios

## [v0.3.0] - 2025-08-25

### Nuevas Funcionalidades v0.3.0

- **Gestion mejorada de archivos**: Scripts para compresion y organizacion
- **Deteccion de idiomas**: Filtrado por contenido en espanol
- **Logs detallados**: Seguimiento de procesamiento de archivos

### Mejoras v0.3.0

- **Compresion de medios**: Conversion automatica a MP4
- **Estructura de directorios**: Organizacion clara de scripts y logs

## [v0.2.0] - 2025-08-20

### Nuevas Funcionalidades v0.2.0

- **Scripts de compresion**: Automatizacion de conversion de medios
- **Gitignore**: Exclusion de archivos temporales y logs
- **Documentacion inicial**: README con instrucciones basicas

### Mejoras v0.2.0

- **Gestion de archivos**: Mejor organizacion de scripts y configuraciones

## [v0.1.0] - 2025-08-15

### Nuevas Funcionalidades v0.1.0

- **Configuracion inicial de Transmission**: Settings.json basico
- **Gitignore**: Exclusion de configuraciones sensibles
- **Estructura base del proyecto**: Directorios y configuracion inicial
