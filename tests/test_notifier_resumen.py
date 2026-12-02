"""Resúmenes del notificador: solo avisan cuando algo cambió y nombran los archivos."""

import logging

import pytest

import mediajelly_notifier


@pytest.fixture
def notifier(tmp_path, monkeypatch):
    noti = mediajelly_notifier.TelegramNotifier.__new__(mediajelly_notifier.TelegramNotifier)
    noti.logger = logging.getLogger("test_notifier_resumen")
    noti.scripts_dir = tmp_path
    noti.state_file = tmp_path / "tmp" / "last_notification_state"
    (tmp_path / "tmp" / "logs").mkdir(parents=True)
    noti.enviados = []
    monkeypatch.setattr(noti, "send_long_message", lambda m: noti.enviados.append(m) or True, raising=False)
    monkeypatch.setattr(noti, "has_new_processing", lambda: True)
    return noti


def _progreso(monkeypatch, noti, **stats):
    monkeypatch.setattr(noti, "_get_progress_info", lambda: {"status": "completed", "stats": stats})


def _subs(**cambios):
    stats = {"total_files": 1, "extracted": 0, "translated": 0, "with_spanish_audio": 1,
             "with_spanish_subs": 0, "errors": 0}
    stats.update(cambios)
    return stats


def test_subtitulos_sin_actividad_no_avisa(notifier):
    assert notifier.notify_subtitle_translation(_subs())
    assert notifier.enviados == []


@pytest.mark.parametrize("cambio", [{"extracted": 1}, {"translated": 2}, {"errors": 1}])
def test_subtitulos_con_actividad_avisa(notifier, cambio):
    notifier.notify_subtitle_translation(_subs(**cambio))
    assert len(notifier.enviados) == 1


def test_solo_omitidos_no_avisa(notifier, monkeypatch):
    _progreso(monkeypatch, notifier, files_processed=1, files_compressed=0, files_renamed=0, files_skipped=1,
              archivos_omitidos=["Euphoria S03E07.mp4"])

    assert notifier.notify_scan_result("success", 1, 1, 1, 0, 0, 1)
    assert notifier.enviados == []


def test_resumen_nombra_los_archivos(notifier, monkeypatch):
    comprimidos = [f"Mashle - S02E{n:02d}.mp4" for n in range(1, 13)]
    _progreso(monkeypatch, notifier, files_processed=13, files_compressed=12, files_renamed=12, files_skipped=1,
              files_postponed=1, archivos_comprimidos=comprimidos, archivos_omitidos=["Ranking S01E01.mp4"])

    notifier.notify_scan_result("success", 14, 14, 13, 12, 12, 1)

    mensaje = notifier.enviados[0]
    assert "• Mashle - S02E01\n" in mensaje and "• Mashle - S02E10\n" in mensaje
    assert "Mashle - S02E11" not in mensaje and "y 2 más" in mensaje
    assert "• Ranking S01E01\n" in mensaje and "Pospuestos (sin recursos, se reintentan): 1" in mensaje


def test_error_con_solo_omitidos_si_avisa(notifier, monkeypatch):
    _progreso(monkeypatch, notifier, files_processed=1, files_skipped=1)
    (notifier.scripts_dir / "tmp" / "error_files.tmp").write_text("a.mkv: códec\n", encoding="utf-8")

    notifier.notify_scan_result("success", 1, 1, 1, 0, 0, 1)

    assert len(notifier.enviados) == 1 and "a.mkv" in notifier.enviados[0]
