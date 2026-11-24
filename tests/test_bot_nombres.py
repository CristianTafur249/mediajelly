import asyncio
import logging
from collections import deque
from pathlib import Path

import pytest

from scripts import mediajelly_telegram_bot as modulo
from scripts.mediajelly_telegram_bot import MediaJellyTelegramBot

SNK = "Shingeki no Kyojin"
REPORTADO = f"{SNK} Season 2 Episodio 11 Sub Español Online en HD - AnimeAV1"


def _bot(media_dir=None):
    bot = object.__new__(MediaJellyTelegramBot)
    bot.logger, bot.media_dir = logging.getLogger("test_bot_nombres"), media_dir
    return bot


@pytest.mark.parametrize(
    "nombre, titulo, temporada, episodio",
    [
        (REPORTADO, SNK, 2, 11),
        (f"{SNK} Temporada 2 Capítulo 11", SNK, 2, 11),
        (f"{SNK} Temp 2 Cap 11", SNK, 2, 11),
        (f"{SNK} Season 2 Ep 11", SNK, 2, 11),
        (f"{SNK} Season 2 - 11", SNK, 2, 11),
        (f"{SNK} Temporada 2 - 11", SNK, 2, 11),
        (f"{SNK} 2nd Season Episode 11", SNK, 2, 11),
        (f"{SNK} 2da Temporada Episodio 11", SNK, 2, 11),
        (f"{SNK} 2ª Temporada Cap 11", SNK, 2, 11),
        (f"{SNK} Segunda Temporada Episodio 11", SNK, 2, 11),
        (f"{SNK} Second Season Episode 11", SNK, 2, 11),
        (f"{SNK} Séptima Temporada Episodio 3", SNK, 7, 3),
        (f"{SNK} T2E11", SNK, 2, 11),
        (f"{SNK} T02 E11", SNK, 2, 11),
        (f"Episodio 11 Temporada 2 {SNK}", SNK, 2, 11),
        (f"{SNK} Season 2 Arise from the Shadow Episodio 1 Sub Español Online en - AnimeAV1", SNK, 2, 1),
    ],
)
def test_formatos_nuevos(nombre, titulo, temporada, episodio):
    assert _bot()._extract_series_info(nombre) == (titulo, temporada, episodio)


@pytest.mark.parametrize(
    "nombre, titulo, temporada, episodio",
    [
        ("Dark S02E11", "Dark", 2, 11),
        ("Dark 1x14", "Dark", 1, 14),
        ("Episodio 1x14 El Mentalista Online - Cuevana 3", "El Mentalista", 1, 14),
        ("Cowboy Bebop Episodio 1x16", "Cowboy Bebop", 1, 16),
    ],
)
def test_formatos_existentes_no_cambian(nombre, titulo, temporada, episodio):
    assert _bot()._extract_series_info(nombre) == (titulo, temporada, episodio)


@pytest.mark.parametrize(
    "nombre",
    ["Hunter x Hunter (2011)", "Mob Psycho 100", "Interstellar 2014", "From Overshadowed Second Reincarnation"],
)
def test_sin_falsos_positivos(nombre):
    _, temporada, episodio = _bot()._extract_series_info(nombre)
    assert (temporada, episodio) == (None, None)


@pytest.mark.parametrize("parte", ["Part 2", "Parte 2", "Part II", "Cour 2"])
def test_parte_conserva_temporada_sin_episodio(parte):
    nombre = f"{SNK} Season 3 {parte} Episodio 1"
    assert _bot()._extract_series_info(nombre) == (SNK, 3, None)


def test_parte_tras_subtitulo_no_da_episodio():
    assert _bot()._extract_series_info(f"{SNK} Season 3 Final Part 2 Episodio 1") == (SNK, 3, None)


@pytest.mark.parametrize(
    "texto, temporada, esperado",
    [
        ("2 1", None, (2, 1)),
        ("S02E01", None, (2, 1)),
        ("2x1", None, (2, 1)),
        ("1", 2, (2, 1)),
        ("12", 2, (2, 12)),
        ("E12", 2, (2, 12)),
        ("12", None, None),
        ("hola", 2, None),
    ],
)
def test_leer_temporada_episodio(texto, temporada, esperado):
    assert MediaJellyTelegramBot._leer_temporada_episodio(texto, temporada) == esperado


def test_anio_tras_guion_no_es_episodio():
    assert _bot()._extract_series_info(f"{SNK} Season 2 - 2017")[1:] == (2, None)


@pytest.mark.parametrize(
    "nombre, titulo",
    [
        ("Black Clover Episodio 12", "Black Clover"),
        ("Episodio 12 Black Clover Sub Español Online en HD - AnimeAV1", "Black Clover"),
    ],
)
def test_episodio_sin_temporada(nombre, titulo):
    assert _bot()._extract_series_info(nombre) == (titulo, None, None)


def _organizar(tmp_path, monkeypatch, nombre):
    agregados = []
    monkeypatch.setattr(modulo, "add_pending", agregados.append)
    (tmp_path / "anime" / SNK).mkdir(parents=True)
    origen = tmp_path / "descarga.mkv"
    origen.write_bytes(b"video")
    resultado = asyncio.run(_bot(tmp_path)._try_auto_organize_series(origen, nombre))
    return origen, resultado, agregados


def test_auto_organiza_el_nombre_reportado(tmp_path, monkeypatch):
    origen, resultado, agregados = _organizar(tmp_path, monkeypatch, REPORTADO)
    destino = tmp_path / "anime" / SNK / "Season 2" / f"{SNK} - S02E11.mkv"
    assert resultado[0] == destino and destino.exists() and not origen.exists()
    assert agregados == [str(destino)]


@pytest.mark.parametrize("nombre", [f"{SNK} Season 3 Part 2 Episodio 1", f"{SNK} Episodio 12"])
def test_no_mueve_parte_ni_episodio_sin_temporada(tmp_path, monkeypatch, nombre):
    origen, resultado, agregados = _organizar(tmp_path, monkeypatch, nombre)
    assert resultado is None and origen.exists() and agregados == []


SL = "Ore dake Level Up na Ken"
SL_CAPTION = f"{SL} Season 2 Arise from the Shadow Episodio 10 Sub Español Online en HD - AnimeAV1"
SL_RECORTADO = "Ore_dake_Level_Up_na_Ken_Season_2_Arise_from_the_Shadow_Episodio.mp4"


def _tarea(caption=""):
    titulo = _bot()._clean_title_string(caption) if caption else "video_sin_nombre"
    return modulo.DownloadTask(chat_id=1, msg_id=1, default_name=titulo, caption=caption)


def test_nombre_local_usa_el_caption_si_el_archivo_perdio_el_episodio():
    bot = _bot()
    nombre = bot._nombre_local(SL_RECORTADO, _tarea(SL_CAPTION))
    assert nombre.endswith(".mp4") and "Episodio 10" in nombre
    assert bot._extract_series_info(Path(nombre).stem) == (SL, 2, 10)


@pytest.mark.parametrize(
    "archivo, caption",
    [(f"{SL} S02E05.mkv", SL_CAPTION), (SL_RECORTADO, ""), (SL_RECORTADO, "Mira este capítulo")],
)
def test_nombre_local_respeta_el_original(archivo, caption):
    assert _bot()._nombre_local(archivo, _tarea(caption)) == archivo


def test_destino_descarga_no_pisa_un_pendiente(tmp_path, monkeypatch):
    monkeypatch.setattr(modulo, "UPLOAD_DIR", tmp_path)
    bot = _bot()
    existente = tmp_path / SL_RECORTADO
    existente.write_bytes(b"episodio 9")
    bot.pending_uploads = {"1": deque([modulo.PendingItem(path=existente, parsed_title=SL)])}

    destino = bot._destino_descarga(SL_RECORTADO)

    assert destino == tmp_path / SL_RECORTADO.replace(".mp4", " (2).mp4")
    assert existente.read_bytes() == b"episodio 9"


def test_destino_descarga_reutiliza_el_que_no_esta_pendiente(tmp_path, monkeypatch):
    monkeypatch.setattr(modulo, "UPLOAD_DIR", tmp_path)
    bot = _bot()
    bot.pending_uploads = {}
    (tmp_path / SL_RECORTADO).write_bytes(b"descarga previa")

    assert bot._destino_descarga(SL_RECORTADO) == tmp_path / SL_RECORTADO
