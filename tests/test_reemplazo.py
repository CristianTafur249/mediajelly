"""Reemplazo de episodios: comparación por reglas, idioma y movimiento seguro."""

import asyncio
import logging
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

import mediajelly_reemplazo as reemplazo
from mediajelly_reemplazo import Decision, Pista, Sondeo, buscar_episodio, comparar, evaluar, reemplazar_video
from scripts import mediajelly_telegram_bot as modulo
from scripts.mediajelly_telegram_bot import MediaJellyTelegramBot, UserSession

SERIE = "Ore dake Level Up na Ken"
NOMBRE_REAL = f"{SERIE} Season 2 Arise from the Shadow Episodio 1 Sub Español Online en HD - AnimeAV1"


def _sondeo(*idiomas, duracion=1400.0, tiene_video=True):
    return Sondeo(duracion, tiene_video, [Pista(i + 1, idioma) for i, idioma in enumerate(idiomas)])


def _archivos(tmp_path):
    carpeta = tmp_path / "anime" / SERIE / "Season 2"
    carpeta.mkdir(parents=True)
    viejo = carpeta / "Solo Leveling S02E01 Titulo [RU].mp4"
    viejo.write_bytes(b"viejo")
    nuevo = tmp_path / "subida.mp4"
    nuevo.write_bytes(b"nuevo")
    return nuevo, viejo


def _evaluar(monkeypatch, tmp_path, nuevo_s, viejo_s, detector=lambda ruta, indices: {}):
    nuevo, viejo = _archivos(tmp_path)
    monkeypatch.setattr(reemplazo, "sondear", lambda ruta: nuevo_s if ruta == nuevo else viejo_s)
    return evaluar(nuevo, [viejo], True, detector)


@pytest.mark.parametrize(
    "nuevo, existente, anime, esperado",
    [
        ("jpn", "rus", True, "mejor"),
        ("spa", "jpn", True, "mejor"),
        ("jpn", "spa", True, "peor"),
        ("jpn", "jpn", True, "empate"),
        ("eng", "jpn", True, "peor"),
        ("jpn", "eng", False, "peor"),
        (None, "rus", True, "desconocido"),
    ],
)
def test_comparar_por_reglas(nuevo, existente, anime, esperado):
    assert comparar([Pista(1, nuevo)], [Pista(1, existente)], anime) == esperado


def test_latino_gana_a_otro_espanol():
    assert comparar([Pista(1, "es-419")], [Pista(1, "es-ES")], True) == "mejor"


def test_busca_episodio_con_otro_nombre(tmp_path):
    (tmp_path / "Solo Leveling S02E01 Titulo.mp4").write_bytes(b"x")
    (tmp_path / "Solo Leveling S02E01 Titulo.es.srt").write_text("x")
    (tmp_path / "Solo Leveling S02E11 Otro.mp4").write_bytes(b"x")
    assert [p.name for p in buscar_episodio(tmp_path, 2, 1)] == ["Solo Leveling S02E01 Titulo.mp4"]


def test_ruso_a_japones_reemplaza(monkeypatch, tmp_path):
    assert _evaluar(monkeypatch, tmp_path, _sondeo("jpn"), _sondeo("rus")).accion == "reemplazar"


def test_espanol_a_japones_no_reemplaza(monkeypatch, tmp_path):
    decision = _evaluar(monkeypatch, tmp_path, _sondeo("jpn"), _sondeo("spa"))
    assert decision.accion == "conservar" and not decision.puede_reemplazar


def test_empate_pregunta(monkeypatch, tmp_path):
    assert _evaluar(monkeypatch, tmp_path, _sondeo("jpn"), _sondeo("jpn")).accion == "preguntar"


def test_sin_etiqueta_se_reconoce_del_audio(monkeypatch, tmp_path):
    decision = _evaluar(monkeypatch, tmp_path, _sondeo(None), _sondeo("rus"), lambda ruta, indices: {1: "jpn"})
    assert decision.accion == "reemplazar" and decision.idiomas == {1: "jpn"}


def test_whisper_fallido_pregunta_y_no_asume_espanol(monkeypatch, tmp_path):
    nuevo = _sondeo(None)
    decision = _evaluar(monkeypatch, tmp_path, nuevo, _sondeo("rus"))
    assert decision.accion == "preguntar" and nuevo.audio[0].idioma is None


def test_ruta_temporal_no_entra_a_la_bd(monkeypatch, tmp_path):
    nuevo, viejo = _archivos(tmp_path)
    monkeypatch.setattr(reemplazo, "sondear", lambda ruta: _sondeo(None) if ruta == nuevo else _sondeo("rus"))
    evaluar(nuevo, [viejo], True, lambda ruta, indices: {1: "jpn"})
    assert reemplazo.get_by_path(nuevo) is None


def test_duracion_distinta_pregunta(monkeypatch, tmp_path):
    decision = _evaluar(monkeypatch, tmp_path, _sondeo("jpn", duracion=700), _sondeo("rus"))
    assert decision.accion == "preguntar"


def test_archivo_ilegible_no_se_puede_mover(monkeypatch, tmp_path):
    decision = _evaluar(monkeypatch, tmp_path, None, _sondeo("rus"))
    assert not decision.puede_reemplazar and not decision.puede_conservar_ambos


def test_reemplazo_conserva_subtitulos_y_nombre(tmp_path):
    nuevo, viejo = _archivos(tmp_path)
    srt = viejo.with_suffix(".es.srt")
    nfo = viejo.with_suffix(".nfo")
    srt.write_text("sub")
    nfo.write_text("nfo")

    destino, papelera = reemplazar_video(nuevo, viejo, tmp_path)

    assert destino == viejo and destino.read_bytes() == b"nuevo"
    assert srt.read_text() == "sub" and nfo.read_text() == "nfo"
    assert papelera == tmp_path / ".trash" / "reemplazados" / SERIE / "Season 2" / viejo.name
    assert papelera.read_bytes() == b"viejo" and not nuevo.exists()


def test_fallo_al_mover_restaura_el_viejo(monkeypatch, tmp_path):
    nuevo, viejo = _archivos(tmp_path)
    mover = shutil.move

    def falla_con_el_nuevo(origen, destino):
        if Path(origen) == nuevo:
            raise OSError("disco lleno")
        return mover(origen, destino)

    monkeypatch.setattr(reemplazo.shutil, "move", falla_con_el_nuevo)
    with pytest.raises(OSError):
        reemplazar_video(nuevo, viejo, tmp_path)
    assert viejo.read_bytes() == b"viejo" and nuevo.read_bytes() == b"nuevo"


def _bot(media_dir):
    bot = object.__new__(MediaJellyTelegramBot)
    bot.logger, bot.media_dir = logging.getLogger("test_reemplazo"), media_dir
    return bot


def test_nombre_real_se_auto_organiza(monkeypatch, tmp_path):
    nuevo, viejo = _archivos(tmp_path)
    agregados = []
    monkeypatch.setattr(modulo, "add_pending", agregados.append)
    monkeypatch.setattr(modulo, "guardar_idiomas", lambda *a: None)
    monkeypatch.setattr(modulo, "evaluar", lambda *a: Decision("reemplazar", "mejor", viejo))

    resultado = asyncio.run(_bot(tmp_path)._try_auto_organize_series(nuevo, NOMBRE_REAL))

    assert resultado[0] == viejo and viejo.read_bytes() == b"nuevo" and resultado[5].exists()
    assert agregados == [str(viejo)]


def test_auto_no_reemplaza_y_avisa(monkeypatch, tmp_path):
    nuevo, viejo = _archivos(tmp_path)
    monkeypatch.setattr(modulo, "evaluar", lambda *a: Decision("conservar", "el existente es mejor", viejo))
    avisos = []

    resultado = asyncio.run(_bot(tmp_path)._try_auto_organize_series(nuevo, NOMBRE_REAL, avisos))

    assert resultado is None and avisos == ["el existente es mejor"]
    assert viejo.read_bytes() == b"viejo" and nuevo.exists()


def test_organize_pregunta_sin_mover(monkeypatch, tmp_path):
    nuevo, viejo = _archivos(tmp_path)
    monkeypatch.setattr(modulo, "evaluar", lambda *a: Decision("preguntar", "empate", viejo))
    ediciones = []

    async def editar(texto, buttons=None):
        ediciones.append((texto, buttons))

    sesion = UserSession(file_path=nuevo, media_type="anime_series", selected_folder=SERIE, season=2, episode=1)
    asyncio.run(_bot(tmp_path)._finalize_move(SimpleNamespace(edit=editar), sesion, "1"))

    assert sesion.step == "confirmando_reemplazo" and nuevo.exists() and viejo.read_bytes() == b"viejo"
    assert ediciones[-1][1] is not None
    assert f"**Nuevo:** `{nuevo.name}`" in ediciones[-1][0] and viejo.name in ediciones[-1][0]
    assert nuevo.name in ediciones[0][0]  # "Detectando idioma" también dice qué archivo
