import asyncio
import logging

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
