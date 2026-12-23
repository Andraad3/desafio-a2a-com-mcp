"""O lado de fora: Agent Card e binding JSON-RPC do A2A v1.0."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from agente_salas.host_mcp import HostMcp, traceparent_valido
from agente_salas.ponte import Ponte
from agente_salas.tarefas import Estado, Tarefa, novo_id

JSON_INVALIDO = -32700
REQUEST_INVALIDO = -32600
METODO_INEXISTENTE = -32601
PARAMS_INVALIDOS = -32602
TASK_INEXISTENTE = -32001
OPERACAO_NAO_SUPORTADA = -32004


class ErroA2A(Exception):
    def __init__(self, codigo: int, mensagem: str) -> None:
        super().__init__(mensagem)
        self.codigo = codigo


def agent_card(url: str) -> dict[str, Any]:
    return {
        "name": "Central de Salas",
        "description": "Reserva salas de reuniao da Hill Valley Tech.",
        "provider": {"organization": "Hill Valley Tech", "url": "https://hillvalley.example"},
        "version": "1.0.0",
        "supportedInterfaces": [{"url": url, "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}],
        "capabilities": {"streaming": False, "pushNotifications": False, "extendedAgentCard": False},
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "skills": [
            {
                "id": "reservar-sala",
                "name": "Reservar sala",
                "description": "Reserva uma sala em um intervalo. Se houver conflito, pergunta qual alternativa "
                "usar: responda na mesma Task com escolha=<id da sala> ou escolha=recusar.",
                "tags": ["salas", "agenda"],
                "inputModes": ["text/plain"],
                "outputModes": ["text/plain"],
                "examples": [
                    "reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 "
                    "fim=2026-11-03T15:00:00-03:00 responsavel=Marty"
                ],
            }
        ],
    }


def _ler_mensagem(params: dict[str, Any]) -> tuple[dict[str, Any], str]:
    mensagem = params.get("message")
    if not isinstance(mensagem, dict) or not isinstance(mensagem.get("messageId"), str):
        raise ErroA2A(PARAMS_INVALIDOS, "message com messageId e obrigatorio")
    if mensagem.get("role") != "ROLE_USER":
        raise ErroA2A(PARAMS_INVALIDOS, "message.role deve ser ROLE_USER")
    if any(not isinstance(mensagem.get(campo), str | None) for campo in ("taskId", "contextId")):
        raise ErroA2A(PARAMS_INVALIDOS, "taskId e contextId devem ser texto")
    partes = mensagem.get("parts")
    if not isinstance(partes, list) or not partes:
        raise ErroA2A(PARAMS_INVALIDOS, "message.parts e obrigatorio")
    if any(not isinstance(p, dict) or not isinstance(p.get("text"), str) for p in partes):
        raise ErroA2A(PARAMS_INVALIDOS, "este agente so aceita parts de texto")
    return mensagem, " ".join(p["text"] for p in partes)


class ServidorA2A:
    def __init__(self, ponte: Ponte) -> None:
        self._ponte = ponte
        self._tarefas: dict[str, Tarefa] = {}
        self._metodos = {"SendMessage": self._send_message, "GetTask": self._get_task}

    async def atender(self, request: Request) -> JSONResponse:
        id_do_request = None
        try:
            try:
                corpo = json.loads(await request.body())
            except (ValueError, RecursionError):
                raise ErroA2A(JSON_INVALIDO, "JSON invalido") from None
            if not isinstance(corpo, dict) or corpo.get("jsonrpc") != "2.0":
                raise ErroA2A(REQUEST_INVALIDO, "request JSON-RPC 2.0 invalido")
            id_do_request = corpo.get("id")
            if not isinstance(id_do_request, str | int):
                raise ErroA2A(REQUEST_INVALIDO, "id e obrigatorio")
            metodo = self._metodos.get(str(corpo.get("method")))
            if metodo is None:
                raise ErroA2A(METODO_INEXISTENTE, f"metodo desconhecido: {corpo.get('method')}")
            params = corpo.get("params")
            if not isinstance(params, dict):
                raise ErroA2A(PARAMS_INVALIDOS, "params e obrigatorio")
            tarefa = await metodo(params, traceparent_valido(request.headers.get("traceparent")))
        except ErroA2A as erro:
            detalhe = {"code": erro.codigo, "message": str(erro)}
            return JSONResponse({"jsonrpc": "2.0", "id": id_do_request, "error": detalhe})
        return JSONResponse({"jsonrpc": "2.0", "id": id_do_request, "result": {"task": tarefa.publica()}})

    async def _send_message(self, params: dict[str, Any], traceparent: str | None) -> Tarefa:
        mensagem, texto = _ler_mensagem(params)
        if not mensagem.get("taskId"):
            tarefa = Tarefa(mensagem.get("contextId") or novo_id("ctx"), traceparent)
            self._tarefas[tarefa.id] = tarefa
            tarefa.receber(mensagem)
            await self._ponte.iniciar(tarefa, texto)
            return tarefa

        tarefa = self._buscar(mensagem["taskId"])
        if mensagem.get("contextId") not in (None, "", tarefa.context_id):
            raise ErroA2A(PARAMS_INVALIDOS, "contextId nao corresponde a Task")
        if tarefa.estado is not Estado.INPUT_REQUIRED:
            raise ErroA2A(OPERACAO_NAO_SUPORTADA, f"a Task esta em {tarefa.estado.value} e nao aceita mensagens")
        # Sem header na continuacao, a Task segue no trace em que foi aberta.
        tarefa.traceparent = traceparent or tarefa.traceparent
        tarefa.receber(mensagem)
        await self._ponte.continuar(tarefa, texto)
        return tarefa

    async def _get_task(self, params: dict[str, Any], _traceparent: str | None) -> Tarefa:
        return self._buscar(params.get("id"))

    def _buscar(self, id_da_tarefa: Any) -> Tarefa:
        tarefa = self._tarefas.get(id_da_tarefa) if isinstance(id_da_tarefa, str) else None
        if tarefa is None:
            raise ErroA2A(TASK_INEXISTENTE, "Task nao encontrada")
        return tarefa


def criar_app(url_do_mcp: str, url_publica: str) -> Starlette:
    host = HostMcp(url_do_mcp)
    servidor = ServidorA2A(Ponte(host))
    card = agent_card(url_publica)

    async def publicar_card(_: Request) -> JSONResponse:
        return JSONResponse(card)

    @asynccontextmanager
    async def ciclo_de_vida(_: Starlette) -> AsyncIterator[None]:
        async with host:
            yield

    return Starlette(
        routes=[
            Route("/.well-known/agent-card.json", publicar_card, methods=["GET"]),
            Route("/a2a", servidor.atender, methods=["POST"]),
        ],
        lifespan=ciclo_de_vida,
    )
