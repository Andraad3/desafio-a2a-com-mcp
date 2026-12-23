"""O lado de dentro: o agente como host MCP, falando HTTP com o servidor de salas."""

from __future__ import annotations

import re
import secrets
from typing import Any

from mcp import Client
from mcp_types import (
    CallToolResult,
    ElicitationCapability,
    ElicitResult,
    FormElicitationCapability,
    Implementation,
    InputRequiredResult,
    PaginatedRequestParams,
    TextResourceContents,
    Tool,
)

VERSAO_DO_PROTOCOLO = "2026-07-28"
TRACEPARENT = re.compile(r"(?!ff)[0-9a-f]{2}-(?!0{32})[0-9a-f]{32}-(?!0{16})[0-9a-f]{16}-[0-9a-f]{2}")


def traceparent_valido(valor: str | None) -> str | None:
    """Devolve o header se ele seguir o W3C Trace Context. Um valor invalido e ignorado."""
    return valor if valor and TRACEPARENT.fullmatch(valor) else None


def _meta(traceparent: str | None) -> dict[str, Any]:
    """`_meta` do request: mesmo trace-id de quem chamou, com um span-id novo."""
    if traceparent is None:
        return {}
    _, trace_id, _, flags = traceparent.split("-")
    return {"traceparent": f"00-{trace_id}-{secrets.token_hex(8)}-{flags}"}


async def _nunca_responder(*_: Any) -> ElicitResult:
    # O SDK so declara a capability de elicitation se houver um callback. Este nao deve rodar:
    # as chamadas usam allow_input_required, e quem responde a pergunta e o cliente A2A.
    raise RuntimeError("o agente nao responde elicitation por conta propria")


class HostMcp:
    """Um cliente vivo por processo, para que os ids de JSON-RPC nunca se repitam.

    Fixar a versao no `mode` dispensa a sondagem inicial: nada vai a rede ate o primeiro
    request, e cada request leva versao e capabilities no proprio `_meta`.
    """

    def __init__(self, url: str) -> None:
        self._cliente = Client(
            url,
            mode=VERSAO_DO_PROTOCOLO,
            client_info=Implementation(name="agente-central-de-salas", version="1.0.0"),
            elicitation_callback=_nunca_responder,
            elicitation_capabilities=ElicitationCapability(form=FormElicitationCapability()),
            read_timeout_seconds=15,
            keep_open_on_network_error=True,
            cache=None,
        )

    async def __aenter__(self) -> HostMcp:
        await self._cliente.__aenter__()
        return self

    async def __aexit__(self, *erro: Any) -> None:
        await self._cliente.__aexit__(*erro)

    async def descobrir(self, traceparent: str | None) -> dict[str, Tool]:
        ferramentas: dict[str, Tool] = {}
        cursor = None
        while True:
            pagina = await self._cliente.session.list_tools(
                params=PaginatedRequestParams(cursor=cursor, _meta=_meta(traceparent))
            )
            ferramentas |= {t.name: t for t in pagina.tools}
            cursor = pagina.next_cursor
            if cursor is None:
                return ferramentas

    async def ler_texto(self, uri: str, traceparent: str | None) -> str:
        resultado = await self._cliente.session.read_resource(uri, meta=_meta(traceparent))
        return "".join(c.text for c in resultado.contents if isinstance(c, TextResourceContents))

    async def chamar(
        self,
        ferramenta: str,
        argumentos: dict[str, str],
        traceparent: str | None,
        *,
        respostas: dict[str, ElicitResult] | None = None,
        request_state: str | None = None,
    ) -> CallToolResult | InputRequiredResult:
        """Faz um tools/call e devolve o input_required cru, sem o SDK tentar resolve-lo."""
        return await self._cliente.session.call_tool(
            ferramenta,
            argumentos,
            input_responses=respostas,
            request_state=request_state,
            meta=_meta(traceparent),
            allow_input_required=True,
        )
