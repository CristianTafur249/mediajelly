import logging
from datetime import datetime

import mediajelly_notifier
import mediajelly_registro_mensajes as registro


def test_linea_aplana_y_marca_el_mensaje():
    linea = registro.linea("bot", "nuevo", "**Hola**\n\n  mundo", 42, datetime(2026, 11, 24, 9, 5, 1))

    assert linea == "2026-11-24 09:05:01 [bot] nuevo #42: **Hola** mundo\n"


def test_linea_recorta_textos_largos():
    linea = registro.linea("notificador", "nuevo", "x" * 1000)

    texto = linea.split(": ", 1)[1].rstrip("\n")
    assert len(texto) == registro.MAX_TEXTO and texto.endswith("…")
    assert " #" not in linea


def test_registrar_agrega_lineas(tmp_path):
    ruta = tmp_path / "logs" / "telegram_mensajes.log"

    registro.registrar("bot", "nuevo", "uno", 1, ruta=ruta)
    registro.registrar("bot", "edición", "dos", 1, ruta=ruta)

    lineas = ruta.read_text(encoding="utf-8").splitlines()
    assert [linea.split("] ", 1)[1] for linea in lineas] == ["nuevo #1: uno", "edición #1: dos"]


def test_registrar_rota_al_superar_el_tamano(tmp_path, monkeypatch):
    monkeypatch.setattr(registro, "MAX_BYTES", 10)
    ruta = tmp_path / "telegram_mensajes.log"
    ruta.write_text("contenido viejo\n", encoding="utf-8")

    registro.registrar("bot", "nuevo", "nuevo", ruta=ruta)

    assert (tmp_path / "telegram_mensajes.log.1").read_text(encoding="utf-8") == "contenido viejo\n"
    assert ruta.read_text(encoding="utf-8").endswith("nuevo: nuevo\n")


def test_registrar_no_propaga_errores(tmp_path):
    carpeta = tmp_path / "es_una_carpeta"
    carpeta.mkdir()

    registro.registrar("bot", "nuevo", "texto", ruta=carpeta)  # abrir una carpeta falla: se ignora


def _notificador(tmp_path, monkeypatch):
    monkeypatch.setattr(mediajelly_notifier, "get_pending_files", lambda: [])
    monkeypatch.setattr(mediajelly_notifier, "get_all_completed_files", lambda: ["a"])
    notifier = mediajelly_notifier.TelegramNotifier.__new__(mediajelly_notifier.TelegramNotifier)
    notifier.logger = logging.getLogger("test_registro_mensajes")
    notifier.scripts_dir = tmp_path
    notifier.state_file = tmp_path / "tmp" / "last_notification_state"
    (tmp_path / "tmp" / "logs").mkdir(parents=True)
    return notifier


def test_has_new_processing_lee_el_log_de_tmp_logs(tmp_path, monkeypatch):
    notifier = _notificador(tmp_path, monkeypatch)
    log = tmp_path / "tmp" / "logs" / "compression-success.log"
    log.write_text("[2026-11-24 08:00:00] Compresión exitosa: A.mkv\n", encoding="utf-8")
    notifier.has_new_processing()

    assert notifier.has_new_processing() is False

    with open(log, "a", encoding="utf-8") as f:
        f.write("[2026-11-24 09:00:00] Compresión exitosa: B.mkv\n")
    assert notifier.has_new_processing() is True


def test_notificador_registra_lo_que_envia(tmp_path, monkeypatch):
    enviados = []
    monkeypatch.setattr(mediajelly_notifier, "registrar", lambda *a: enviados.append(a))

    class Respuesta:
        def raise_for_status(self):
            pass

        def json(self):
            return {"ok": True, "result": {"message_id": 7}}

    monkeypatch.setattr(mediajelly_notifier.requests, "post", lambda *a, **k: Respuesta())
    notifier = _notificador(tmp_path, monkeypatch)
    notifier.config = {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "1"}

    assert notifier._send_message_immediate("Resumen") is True
    assert enviados == [("notificador", "nuevo", "Resumen", 7)]
