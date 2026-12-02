import asyncio
import json
import logging
from collections import deque
from types import SimpleNamespace

import pytest

from scripts import mediajelly_telegram_bot as modulo
from scripts.mediajelly_telegram_bot import MediaJellyTelegramBot, PendingItem, UserSession

CHAT = "1"
SNK = "Shingeki no Kyojin"


class Cliente:
    """Cliente de Telegram falso: guarda lo que se envía o edita."""

    def __init__(self):
        self.mensajes = []

    async def send_message(self, chat, texto="", **kwargs):
        self.mensajes.append(("nuevo", texto, kwargs.get("buttons")))
        return SimpleNamespace(id=len(self.mensajes))

    async def edit_message(self, chat, msg_id, texto=None, **kwargs):
        self.mensajes.append(("edición", texto, kwargs.get("buttons")))
        return SimpleNamespace(id=msg_id)

    async def delete_messages(self, chat, ids, **kwargs):
        self.mensajes.append(("borrado", ids, None))


class Evento:
    """Callback o mensaje falso con las llamadas que usa el bot."""

    def __init__(self, data=b"", texto=""):
        self.data, self.chat_id, self.message_id = data, int(CHAT), 99
        self.message = SimpleNamespace(text=texto, media=None)
        self.ediciones = []

    async def edit(self, texto, buttons=None):
        self.ediciones.append((texto, buttons))

    async def respond(self, texto, buttons=None):
        self.ediciones.append((texto, buttons))
        return SimpleNamespace(id=100 + len(self.ediciones))

    async def answer(self, *args, **kwargs):
        pass

    async def delete(self):
        pass


def _bot(tmp_path, nombres):
    bot = object.__new__(MediaJellyTelegramBot)
    bot.logger = logging.getLogger("test_bot_organize")
    bot.media_dir = tmp_path / "media"
    bot.pending_file_db = tmp_path / "pendientes.json"
    bot.pending_lock = asyncio.Lock()
    bot.sessions, bot.processing_chats = {}, set()
    bot.listas_activas = {}
    bot.client = Cliente()
    recibidos = tmp_path / "recibidos"
    recibidos.mkdir()
    items = deque()
    for nombre in nombres:
        ruta = recibidos / nombre
        ruta.write_bytes(b"video")
        items.append(PendingItem(path=ruta, parsed_title=f"titulo {nombre}"))
    bot.pending_uploads = {CHAT: items}
    return bot


def _botones(botones):
    return [b.type.data.decode() for fila in botones or [] for b in fila]


def _callback(bot, data):
    evento = Evento(data.encode())
    asyncio.run(bot._handle_callback(evento))
    return evento.ediciones[-1]


def test_lista_pagina_y_resuelve_cada_archivo(tmp_path):
    bot = _bot(tmp_path, [f"e{n:02d}.mp4" for n in range(10)])

    texto, botones = asyncio.run(bot._vista_lista(CHAT))
    datos = _botones(botones)
    assert "(10)" in texto and "página 1/2" in texto
    assert sum(d.startswith("arch:") for d in datos) == modulo.POR_PAGINA and "lst:1" in datos

    _, botones2 = asyncio.run(bot._vista_lista(CHAT, 1))
    assert sum(d.startswith("arch:") for d in _botones(botones2)) == 2 and "lst:0" in _botones(botones2)

    ultimo = bot.pending_uploads[CHAT][-1]
    encontrado = asyncio.run(bot._buscar_pendiente(CHAT, bot._id_archivo(ultimo.path)))
    assert encontrado is ultimo


def test_lista_vacia_sin_botones(tmp_path):
    texto, botones = asyncio.run(_bot(tmp_path, [])._vista_lista(CHAT))

    assert "No hay archivos" in texto and botones is None


def test_eliminar_pide_confirmacion_y_borra(tmp_path):
    bot = _bot(tmp_path, ["a.mp4", "b.mp4"])
    segundo = bot.pending_uploads[CHAT][1]
    ident = bot._id_archivo(segundo.path)

    _, botones = _callback(bot, f"del:{ident}")
    assert f"delok:{ident}" in _botones(botones) and segundo.path.exists()

    texto, _ = _callback(bot, f"delok:{ident}")
    assert "Eliminado" in texto and not segundo.path.exists()
    assert [i.path.name for i in bot.pending_uploads[CHAT]] == ["a.mp4"]
    guardado = json.loads(bot.pending_file_db.read_text(encoding="utf-8"))
    assert [i["path"] for i in guardado[CHAT]] == [str(bot.pending_uploads[CHAT][0].path)]


def test_volver_a_parsear_recalcula_el_titulo(tmp_path):
    bot = _bot(tmp_path, [f"{SNK} S02E11 1080p.mp4"])
    item = bot.pending_uploads[CHAT][0]

    texto, _ = _callback(bot, f"rep:{bot._id_archivo(item.path)}")

    assert item.parsed_title == f"{SNK} S02E11" and "recalculado" in texto


def test_organizar_un_archivo_que_no_es_el_primero(tmp_path):
    bot = _bot(tmp_path, ["a.mp4", "b.mp4", "c.mp4"])
    segundo = bot.pending_uploads[CHAT][1]

    _callback(bot, f"org:{bot._id_archivo(segundo.path)}")
    sesion = bot.sessions[CHAT]
    assert sesion.file_path == segundo.path and sesion.step == "waiting_type" and CHAT in bot.processing_chats


def test_cancelar_vuelve_a_la_lista(tmp_path):
    bot = _bot(tmp_path, ["a.mp4"])
    bot.sessions[CHAT] = UserSession(file_path=bot.pending_uploads[CHAT][0].path, step="waiting_type")
    bot.processing_chats.add(CHAT)

    texto, botones = _callback(bot, "cancel")

    assert "omitido" in texto and _botones(botones) and CHAT not in bot.sessions and not bot.processing_chats


def test_mover_un_archivo_que_no_es_el_primero(tmp_path, monkeypatch):
    agregados = []
    monkeypatch.setattr(modulo, "add_pending", agregados.append)
    bot = _bot(tmp_path, ["a.mp4", "b.mp4"])
    segundo = bot.pending_uploads[CHAT][1]
    sesion = UserSession(file_path=segundo.path, media_type="movie", selected_folder="Pelicula", step="moviendo")
    bot.sessions[CHAT] = sesion
    evento = Evento()

    asyncio.run(bot._finalize_move(evento, sesion, CHAT))

    destino = bot.media_dir / "Peliculas" / "Pelicula" / "Pelicula.mp4"
    assert destino.exists() and agregados == [str(destino)]
    assert [i.path.name for i in bot.pending_uploads[CHAT]] == ["a.mp4"]
    assert "Organizado" in evento.ediciones[-1][0] and CHAT not in bot.sessions


def test_confirmar_dos_veces_no_repite_el_movimiento(tmp_path, monkeypatch):
    llamadas = []

    async def mover(*args):
        llamadas.append(args)

    bot = _bot(tmp_path, ["a.mp4"])
    monkeypatch.setattr(bot, "_finalize_move", mover)
    bot.sessions[CHAT] = UserSession(file_path=bot.pending_uploads[CHAT][0].path, step="final_confirm")

    asyncio.run(bot._handle_callback(Evento(b"confirm_move")))
    asyncio.run(bot._handle_callback(Evento(b"confirm_move")))

    assert len(llamadas) == 1


@pytest.mark.parametrize("texto, organiza", [(f"{SNK} S02E11", True), ("Otro nombre", False)])
def test_titulo_manual(tmp_path, monkeypatch, texto, organiza):
    monkeypatch.setattr(modulo, "add_pending", lambda ruta: None)
    bot = _bot(tmp_path, ["Episodio.mp4"])
    (bot.media_dir / "anime" / SNK).mkdir(parents=True)
    item = bot.pending_uploads[CHAT][0]

    _callback(bot, f"tit:{bot._id_archivo(item.path)}")
    assert bot.sessions[CHAT].step == "editando_titulo"
    asyncio.run(bot._titulo_manual(Evento(), CHAT, bot.sessions[CHAT], texto))

    final = bot.client.mensajes[-1][1]
    assert CHAT not in bot.sessions
    if organiza:
        assert "Organizado" in final and CHAT not in bot.pending_uploads
        assert (bot.media_dir / "anime" / SNK / "Season 2" / f"{SNK} - S02E11.mp4").exists()
    else:
        assert "Título guardado" in final and item.parsed_title == "Otro nombre" and item.path.exists()


def test_registro_de_envios(monkeypatch):
    registrados = []
    monkeypatch.setattr(modulo, "registrar", lambda *a: registrados.append(a))
    bot = object.__new__(MediaJellyTelegramBot)
    bot.client = Cliente()
    bot._registrar_envios()

    asyncio.run(bot.client.send_message(1, "Hola", buttons=None))
    asyncio.run(bot.client.edit_message(1, 5, "Editado"))
    asyncio.run(bot.client.edit_message(1, 5, f"{modulo.PREFIJO_PROGRESO} 10%"))
    asyncio.run(bot.client.delete_messages(1, [5]))

    assert registrados == [
        ("bot", "nuevo", "Hola", 1),
        ("bot", "edición", "Editado", 5),
        ("bot", "borrado", "ids [5]"),
    ]


def test_pasos_tipo_y_titulo_llevan_el_nombre(tmp_path):
    bot = _bot(tmp_path, ["Ore S02E11.mp4"])
    item = bot.pending_uploads[CHAT][0]
    bot.sessions[CHAT] = UserSession(file_path=item.path, raw_title="Ore S02E11", step="waiting_type", msg_id=99)

    texto_subtipo, _ = _callback(bot, "type_series")
    texto_titulo, _ = _callback(bot, "edit_title")

    assert "Ore S02E11.mp4" in texto_subtipo and "serie normal o de anime" in texto_subtipo
    assert "Ore S02E11.mp4" in texto_titulo


def test_confirmacion_de_carpeta_lleva_el_nombre(tmp_path):
    bot = _bot(tmp_path, ["Ore S02E11.mp4"])
    item = bot.pending_uploads[CHAT][0]
    bot.sessions[CHAT] = UserSession(file_path=item.path, raw_title="Ore", media_type="anime_series", msg_id=99)

    asyncio.run(bot._show_folder_confirmation(int(CHAT), bot.sessions[CHAT]))

    assert "Ore S02E11.mp4" in bot.client.mensajes[-1][1]


def test_nueva_lista_desactiva_la_anterior(tmp_path):
    bot = _bot(tmp_path, ["a.mp4"])
    bot.listas_activas[CHAT] = 50
    bot.sessions[CHAT] = UserSession(file_path=bot.pending_uploads[CHAT][0].path, step="waiting_type", msg_id=50)

    asyncio.run(bot._cmd_organize(Evento(), CHAT))

    assert bot.client.mensajes[-1][0] == "edición" and "reemplazada" in bot.client.mensajes[-1][1]
    assert CHAT not in bot.sessions and CHAT in bot.listas_activas and bot.listas_activas[CHAT] != 50


def test_boton_de_lista_vieja_no_hace_nada(tmp_path):
    bot = _bot(tmp_path, ["a.mp4"])
    bot.listas_activas[CHAT] = 7
    evento = Evento(b"lst:0")

    asyncio.run(bot._handle_callback(evento))

    assert evento.ediciones == []


def test_organize_no_abre_otra_lista_mientras_mueve(tmp_path):
    bot = _bot(tmp_path, ["a.mp4"])
    bot.sessions[CHAT] = UserSession(file_path=bot.pending_uploads[CHAT][0].path, step="moviendo")
    evento = Evento()

    asyncio.run(bot._cmd_organize(evento, CHAT))

    assert "moviéndose" in evento.ediciones[-1][0] and CHAT in bot.sessions


def test_descarga_edita_el_aviso_de_cola(tmp_path):
    bot = _bot(tmp_path, [])
    respuestas = []

    async def responder(texto):
        respuestas.append(texto)

    tarea = modulo.DownloadTask(chat_id=int(CHAT), msg_id=1, default_name="Mashle 2x1", aviso_id=33)
    estado = asyncio.run(bot._mensaje_estado(tarea, SimpleNamespace(respond=responder), "Descargando"))

    assert estado.id == 33 and respuestas == [] and bot.client.mensajes[-1][0] == "edición"


def test_descarga_sin_aviso_responde(tmp_path):
    bot = _bot(tmp_path, [])
    respuestas = []

    async def responder(texto):
        respuestas.append(texto)

    tarea = modulo.DownloadTask(chat_id=int(CHAT), msg_id=1, default_name="Mashle 2x1")
    asyncio.run(bot._mensaje_estado(tarea, SimpleNamespace(respond=responder), "Descargando"))

    assert respuestas == ["Descargando"] and bot.client.mensajes == []


def test_disco_compartido_se_muestra_una_vez(tmp_path):
    bot = _bot(tmp_path, [])
    bot.media_dir.mkdir()
    bot.tmp_dir = tmp_path / "tmp"
    bot.tmp_dir.mkdir()

    texto = bot._texto_disco()

    assert "mismo disco" in texto and texto.count("Libre:") == 1
