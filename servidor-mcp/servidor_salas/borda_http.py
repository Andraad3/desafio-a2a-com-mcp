"""Borda HTTP: registra cada request no stderr e recusa os que o SDK trataria como legados."""

from __future__ import annotations

import json
import sys
from typing import Any

from mcp_types import HEADER_MISMATCH, INVALID_PARAMS, UNSUPPORTED_PROTOCOL_VERSION
from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS, MODERN_PROTOCOL_VERSIONS
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

CORPO_MAXIMO = 1024 * 1024
META_VERSAO = "io.modelcontextprotocol/protocolVersion"
META_CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"


def _objeto(valor: Any) -> dict[str, Any]:
    return valor if isinstance(valor, dict) else {}


def registrar(mensagem: dict[str, Any], meta: dict[str, Any]) -> None:
    """Uma linha JSON por request. O requestState nunca e escrito, so se ele veio."""
    params = _objeto(mensagem.get("params"))
    linha = {
        "metodo": mensagem.get("method"),
        "id": mensagem.get("id"),
        "traceparent": meta.get("traceparent"),
        "alvo": params.get("name") or params.get("uri"),
        "capabilities": meta.get(META_CAPABILITIES),
        "retry": "requestState" in params,
    }
    print(json.dumps(linha, ensure_ascii=True), file=sys.stderr, flush=True)


def recusar(mensagem: dict[str, Any], codigo: int, texto: str, dados: dict[str, Any] | None = None) -> Response:
    erro = {"code": codigo, "message": texto} | ({"data": dados} if dados else {})
    return JSONResponse({"jsonrpc": "2.0", "id": mensagem.get("id"), "error": erro}, status_code=400)


class BordaHttp:
    """Middleware ASGI em volta do app do SDK.

    O SDK escolhe a era do protocolo so pelo header MCP-Protocol-Version: sem ele, ou com uma
    versao antiga, o request cai no caminho legado e e atendido mesmo sem `_meta`. Como este
    servidor nao infere versao nem capabilities, esses requests sao recusados aqui. Os que
    trazem o header moderno seguem intactos, e quem valida o `_meta` deles e o proprio SDK.
    """

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST":
            await self._app(scope, receive, send)
            return

        request = Request(scope, receive)
        corpo = bytearray()
        try:
            async for pedaco in request.stream():
                corpo += pedaco
                if len(corpo) > CORPO_MAXIMO:
                    await Response(status_code=413)(scope, receive, send)
                    return
        except ClientDisconnect:
            return

        try:
            mensagem = _objeto(json.loads(bytes(corpo)))
        except (ValueError, RecursionError):
            mensagem = {}
        meta = _objeto(_objeto(mensagem.get("params")).get("_meta"))
        registrar(mensagem, meta)

        versao = request.headers.get("mcp-protocol-version")
        if versao is None or versao in HANDSHAKE_PROTOCOL_VERSIONS:
            await self._recusar_legado(mensagem, meta, versao)(scope, receive, send)
            return

        entregue = False

        async def reproduzir() -> Message:
            nonlocal entregue
            if entregue:
                return await receive()
            entregue = True
            return {"type": "http.request", "body": bytes(corpo), "more_body": False}

        await self._app(scope, reproduzir, send)

    @staticmethod
    def _recusar_legado(mensagem: dict[str, Any], meta: dict[str, Any], versao: str | None) -> Response:
        faltando = [campo for campo in (META_VERSAO, META_CAPABILITIES) if campo not in meta]
        if faltando:
            return recusar(mensagem, INVALID_PARAMS, f"_meta sem campo obrigatorio: {', '.join(faltando)}")
        if versao != meta[META_VERSAO]:
            return recusar(mensagem, HEADER_MISMATCH, "MCP-Protocol-Version nao corresponde ao _meta do corpo")
        suporte = {"supported": list(MODERN_PROTOCOL_VERSIONS), "requested": versao}
        return recusar(mensagem, UNSUPPORTED_PROTOCOL_VERSION, "Versao de protocolo nao suportada", suporte)
