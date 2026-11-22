import asyncio
import inspect

from scripts import mediajelly_telegram_bot as modulo
from scripts.mediajelly_telegram_bot import MENU, MediaJellyTelegramBot


def test_cada_comando_del_menu_tiene_ruta():
    # Un comando en el menú sin ruta en _handle_message respondería "Comando no reconocido".
    fuente = inspect.getsource(MediaJellyTelegramBot._handle_message)
    for comando, descripcion in MENU:
        assert f'"/{comando}"' in fuente, comando
        assert comando.islower() and 3 <= len(descripcion) <= 256


class _ClienteFalso:
    def __init__(self, falla=False):
        self.pedidos, self.falla = [], falla

    async def get_input_entity(self, chat_id):
        return modulo.types.InputPeerUser(user_id=chat_id, access_hash=0)

    async def __call__(self, pedido):
        if self.falla:
            raise ConnectionError("sin red")
        self.pedidos.append(pedido)


class _LoggerFalso:
    def __init__(self):
        self.avisos = []

    def warning(self, msg):
        self.avisos.append(msg)


def _bot(cliente):
    bot = object.__new__(MediaJellyTelegramBot)
    bot.client, bot.logger, bot.allowed_chat_id = cliente, _LoggerFalso(), 42
    return bot


def test_registrar_menu_envia_los_comandos_y_el_boton():
    bot = _bot(_ClienteFalso())
    asyncio.run(bot._registrar_menu())
    pedido = bot.client.pedidos[0]
    assert isinstance(pedido, modulo.functions.bots.SetBotCommandsRequest)
    assert [c.command for c in pedido.commands] == [c for c, _ in MENU]
    del_chat = bot.client.pedidos[1]
    assert isinstance(del_chat.scope, modulo.types.BotCommandScopePeer) and del_chat.scope.peer.user_id == 42
    assert [c.command for c in del_chat.commands] == [c for c, _ in MENU]
    boton = bot.client.pedidos[2]
    assert isinstance(boton, modulo.functions.bots.SetBotMenuButtonRequest)
    assert isinstance(boton.button, modulo.types.BotMenuButtonCommands)


def test_registrar_menu_sin_red_no_detiene_el_bot():
    bot = _bot(_ClienteFalso(falla=True))
    asyncio.run(bot._registrar_menu())
    assert "menú" in bot.logger.avisos[0]
