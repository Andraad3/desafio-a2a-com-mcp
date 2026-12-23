"""A ponte: o input_required do MCP vira TASK_STATE_INPUT_REQUIRED, e a resposta volta."""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable

from mcp.shared.exceptions import MCPError
from mcp_types import CallToolResult, ElicitRequest, ElicitRequestFormParams, ElicitResult, InputRequiredResult, TextContent

from agente_salas.host_mcp import HostMcp
from agente_salas.tarefas import Estado, Pausa, Tarefa

logger = logging.getLogger(__name__)

FERRAMENTA = "reservar_sala"
POLITICA = "politica://uso"
RECUSAR = "recusar"
FORMATO = "reservar sala=<id> inicio=<iso8601> fim=<iso8601> responsavel=<nome>"
PEDIDO = re.compile(
    r"reservar\s+sala=(?P<sala>\S+)\s+inicio=(?P<inicio>\S+)\s+fim=(?P<fim>\S+)\s+responsavel=(?P<responsavel>\S.*)"
)
ESCOLHA = re.compile(r"escolha=(\S+)")
CAMPOS_DA_RESERVA = ("reserva", "sala", "inicio", "fim", "responsavel")


class FalhaDoAgente(Exception):
    """Motivo conhecido para a Task terminar em FAILED."""


class Ponte:
    def __init__(self, host: HostMcp) -> None:
        self._host = host

    async def iniciar(self, tarefa: Tarefa, texto: str) -> None:
        tarefa.mudar(Estado.WORKING)
        await self._executar(tarefa, self._reservar(tarefa, texto))

    async def continuar(self, tarefa: Tarefa, texto: str) -> None:
        """Retoma uma Task pausada. Uma escolha que nao foi oferecida so repete a pergunta."""
        pausa = tarefa.pausa
        assert pausa is not None
        escolha = ESCOLHA.fullmatch(texto.strip())
        valor = escolha[1] if escolha else None
        if valor == RECUSAR:
            resposta = ElicitResult(action="decline")
        elif valor in pausa.opcoes:
            resposta = ElicitResult(action="accept", content={pausa.campo: valor})
        else:
            tarefa.dizer(_alternativas(pausa.opcoes))
            return
        # Muda de estado antes do primeiro await: uma segunda continuacao simultanea ja
        # encontra a Task em WORKING e e recusada.
        tarefa.pausa = None
        tarefa.mudar(Estado.WORKING)
        await self._executar(tarefa, self._repetir(tarefa, pausa, resposta))

    async def _reservar(self, tarefa: Tarefa, texto: str) -> None:
        pedido = PEDIDO.fullmatch(texto.strip())
        if pedido is None:
            raise FalhaDoAgente(f"Pedido fora do formato. Use: {FORMATO}")
        argumentos = pedido.groupdict()

        ferramenta = (await self._host.descobrir(tarefa.traceparent)).get(FERRAMENTA)
        if ferramenta is None:
            raise FalhaDoAgente(f"O servidor MCP nao oferece a ferramenta {FERRAMENTA}")
        if not set(ferramenta.input_schema.get("required", [])) <= argumentos.keys():
            raise FalhaDoAgente(f"A ferramenta {FERRAMENTA} exige argumentos que o pedido nao traz")

        politica = await self._host.ler_texto(POLITICA, tarefa.traceparent)
        versao = re.match(r"versao:\s*(\S+)", politica)
        if versao is None:
            raise FalhaDoAgente(f"O resource {POLITICA} nao declara a versao na primeira linha")
        tarefa.versao_da_politica = versao[1]

        resultado = await self._host.chamar(FERRAMENTA, argumentos, tarefa.traceparent)
        self._aplicar(tarefa, FERRAMENTA, argumentos, resultado)

    async def _repetir(self, tarefa: Tarefa, pausa: Pausa, resposta: ElicitResult) -> None:
        """A volta: o tools/call original outra vez, com id novo e o requestState intocado."""
        resultado = await self._host.chamar(
            pausa.ferramenta,
            pausa.argumentos,
            tarefa.traceparent,
            respostas={pausa.chave: resposta},
            request_state=pausa.request_state,
        )
        self._aplicar(tarefa, pausa.ferramenta, pausa.argumentos, resultado)

    def _aplicar(
        self,
        tarefa: Tarefa,
        ferramenta: str,
        argumentos: dict[str, str],
        resultado: CallToolResult | InputRequiredResult,
    ) -> None:
        """Traduz o resultado MCP para o estado da Task."""
        if isinstance(resultado, InputRequiredResult):
            # A ida: a pergunta sobe para o cliente A2A, e o requestState fica com a Task.
            tarefa.pausa = _ler_pausa(ferramenta, argumentos, resultado)
            tarefa.mudar(Estado.INPUT_REQUIRED, _alternativas(tarefa.pausa.opcoes))
            return

        if resultado.is_error:
            raise FalhaDoAgente(" ".join(c.text for c in resultado.content if isinstance(c, TextContent)))

        dados = resultado.structured_content or {}
        if not dados.get("reservado"):
            tarefa.mudar(Estado.CANCELED, f"Reserva nao realizada: {dados.get('motivo')}")
            return
        reserva = {campo: dados.get(campo) for campo in CAMPOS_DA_RESERVA}
        tarefa.anexar("reserva", {**reserva, "politica": tarefa.versao_da_politica})
        tarefa.mudar(Estado.COMPLETED, f"Reserva {dados.get('reserva')} confirmada na {dados.get('sala')}.")

    async def _executar(self, tarefa: Tarefa, trabalho: Awaitable[None]) -> None:
        """Garante que toda falha termine a Task, em vez de deixa-la presa em WORKING."""
        try:
            await trabalho
        except FalhaDoAgente as falha:
            tarefa.mudar(Estado.FAILED, str(falha))
        except MCPError as erro:
            logger.warning("task %s: erro MCP %s: %s", tarefa.id, erro.error.code, erro.error.message)
            tarefa.mudar(Estado.FAILED, f"Erro do servidor MCP: {erro.error.message}")
        except Exception:
            logger.exception("task %s: falha inesperada", tarefa.id)
            tarefa.mudar(Estado.FAILED, "Falha interna do agente")


def _alternativas(opcoes: list[str]) -> str:
    return f"alternativas: {', '.join(opcoes)}"


def _ler_pausa(ferramenta: str, argumentos: dict[str, str], resultado: InputRequiredResult) -> Pausa:
    """Extrai a pergunta da elicitation. O requestState e guardado como veio, sem ser aberto."""
    pedidos = resultado.input_requests or {}
    if len(pedidos) != 1:
        raise FalhaDoAgente("O servidor MCP pediu algo que este agente nao sabe perguntar")
    chave, pedido = next(iter(pedidos.items()))
    if not isinstance(pedido, ElicitRequest) or not isinstance(pedido.params, ElicitRequestFormParams):
        raise FalhaDoAgente("O servidor MCP pediu algo que este agente nao sabe perguntar")
    propriedades = pedido.params.requested_schema.get("properties", {})
    if len(propriedades) != 1:
        raise FalhaDoAgente("O servidor MCP pediu mais de um campo na mesma pergunta")
    campo, schema = next(iter(propriedades.items()))
    # Com uma unica alternativa, alguns geradores de schema emitem const no lugar de enum.
    opcoes = schema.get("enum") or ([schema["const"]] if "const" in schema else [])
    if not opcoes:
        raise FalhaDoAgente("O servidor MCP nao restringiu as opcoes da pergunta")
    return Pausa(ferramenta, argumentos, chave, campo, list(opcoes), resultado.request_state)
