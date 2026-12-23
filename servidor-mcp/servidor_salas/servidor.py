"""As tres tools, o resource e o ciclo de MRTR da reserva."""

from __future__ import annotations

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.request_state import RequestStateSecurity
from mcp.shared.exceptions import MCPError
from mcp_types import (
    MISSING_REQUIRED_CLIENT_CAPABILITY,
    ClientCapabilities,
    ElicitationCapability,
    ElicitRequest,
    ElicitRequestFormParams,
    ElicitResult,
    FormElicitationCapability,
    InputRequiredResult,
    MissingRequiredClientCapabilityErrorData,
)
from pydantic import BaseModel

from servidor_salas.dominio import Central, Intervalo, RegraViolada

NOME = "central-de-salas"
VALIDADE_DO_ESTADO_EM_SEGUNDOS = 15 * 60
CHAVE_DA_ESCOLHA = "escolha_de_sala"


class SalaOut(BaseModel):
    id: str
    nome: str
    capacidade: int
    recursos: list[str]


class ListaDeSalas(BaseModel):
    salas: list[SalaOut]


class ConflitoOut(BaseModel):
    id: str
    inicio: str
    fim: str
    responsavel: str


class Disponibilidade(BaseModel):
    sala: str
    livre: bool
    conflitos: list[ConflitoOut]


class ReservaOut(BaseModel):
    reserva: str | None = None
    reservado: bool
    sala: str | None = None
    inicio: str | None = None
    fim: str | None = None
    responsavel: str | None = None
    politica: str | None = None
    motivo: str | None = None


class PedidoSelado(BaseModel):
    """O que viaja dentro do requestState: o pedido original e o que foi oferecido."""

    sala: str
    inicio: str
    fim: str
    responsavel: str
    alternativas: list[str]


def exigir_elicitation_em_form(ctx: Context) -> None:
    capabilities = ctx.client_capabilities
    elicitation = capabilities.elicitation if capabilities else None
    # Pela spec, `elicitation: {}` equivale a declarar so o form mode.
    if elicitation is not None and (elicitation.form is not None or elicitation.url is None):
        return
    faltou = MissingRequiredClientCapabilityErrorData(
        required_capabilities=ClientCapabilities(elicitation=ElicitationCapability(form=FormElicitationCapability()))
    )
    raise MCPError(
        code=MISSING_REQUIRED_CLIENT_CAPABILITY,
        message="A reserva precisa perguntar a sala alternativa, e o cliente nao declarou elicitation em form mode",
        data=faltou.model_dump(by_alias=True, mode="json", exclude_none=True),
    )


def criar_servidor(central: Central, segredo: bytes) -> MCPServer:
    # O SDK sela o requestState com AES-256-GCM na saida e o verifica na entrada, antes de
    # qualquer tool rodar. As tools so veem texto claro que este servidor emitiu.
    servidor = MCPServer(
        NOME,
        version="1.0.0",
        log_level="WARNING",
        subscriptions=False,
        request_state_security=RequestStateSecurity(keys=[segredo], ttl=VALIDADE_DO_ESTADO_EM_SEGUNDOS),
    )

    @servidor.resource("politica://uso", name="politica-de-uso", mime_type="text/markdown")
    def politica_de_uso() -> str:
        """Politica de uso das salas. A primeira linha declara a versao."""
        return central.politica

    @servidor.tool()
    async def listar_salas() -> ListaDeSalas:
        """Lista todas as salas com capacidade e recursos."""
        return ListaDeSalas(
            salas=[
                SalaOut(id=s.id, nome=s.nome, capacidade=s.capacidade, recursos=list(s.recursos))
                for s in central.salas.values()
            ]
        )

    @servidor.tool()
    async def consultar_disponibilidade(sala: str, inicio: str, fim: str) -> Disponibilidade:
        """Diz se uma sala esta livre no intervalo, e quais reservas conflitam."""
        try:
            intervalo = central.validar(sala, inicio, fim)
        except RegraViolada as violacao:
            raise ToolError(str(violacao)) from violacao
        conflitos = [
            ConflitoOut(
                id=r.id,
                inicio=r.intervalo.inicio.isoformat(),
                fim=r.intervalo.fim.isoformat(),
                responsavel=r.responsavel,
            )
            for r in central.conflitos(sala, intervalo)
        ]
        return Disponibilidade(sala=sala, livre=not conflitos, conflitos=conflitos)

    @servidor.tool()
    async def reservar_sala(
        sala: str, inicio: str, fim: str, responsavel: str, ctx: Context
    ) -> ReservaOut | InputRequiredResult:
        """Reserva uma sala. Se o intervalo estiver ocupado, pergunta qual alternativa usar."""
        try:
            if ctx.request_state is not None:
                return retomar(PedidoSelado.model_validate_json(ctx.request_state), ctx)
            intervalo = central.validar(sala, inicio, fim)
            if central.conflitos(sala, intervalo):
                return perguntar(sala, intervalo, responsavel, ctx)
            return concluir(sala, intervalo, responsavel)
        except RegraViolada as violacao:
            raise ToolError(str(violacao)) from violacao

    def perguntar(sala: str, intervalo: Intervalo, responsavel: str, ctx: Context) -> InputRequiredResult:
        """Termina a resposta pedindo a escolha. Nada fica guardado aqui: o pedido vai no requestState."""
        alternativas = central.alternativas(sala, intervalo)
        if not alternativas:
            raise RegraViolada("Sem alternativas disponiveis no intervalo")
        exigir_elicitation_em_form(ctx)
        pergunta = ElicitRequestFormParams(
            message="A sala pedida esta ocupada nesse intervalo. Escolha uma alternativa.",
            requested_schema={
                "type": "object",
                "properties": {
                    "sala": {
                        "type": "string",
                        "title": "Sala",
                        "description": "Sala alternativa escolhida",
                        "enum": alternativas,
                    }
                },
                "required": ["sala"],
            },
        )
        pedido = PedidoSelado(
            sala=sala,
            inicio=intervalo.inicio.isoformat(),
            fim=intervalo.fim.isoformat(),
            responsavel=responsavel,
            alternativas=alternativas,
        )
        return InputRequiredResult(
            input_requests={CHAVE_DA_ESCOLHA: ElicitRequest(params=pergunta)},
            request_state=pedido.model_dump_json(),
        )

    def retomar(pedido: PedidoSelado, ctx: Context) -> ReservaOut | InputRequiredResult:
        """Conclui a partir do pedido selado. Os argumentos reenviados pelo cliente nao sao lidos."""
        intervalo = central.validar(pedido.sala, pedido.inicio, pedido.fim)
        resposta = (ctx.input_responses or {}).get(CHAVE_DA_ESCOLHA)
        if resposta is None:
            return perguntar(pedido.sala, intervalo, pedido.responsavel, ctx)
        if not isinstance(resposta, ElicitResult):
            raise ToolError("Resposta invalida: era esperado o resultado de uma elicitation")
        if resposta.action != "accept":
            return ReservaOut(reservado=False, motivo="recusado" if resposta.action == "decline" else "cancelado")
        escolhida = (resposta.content or {}).get("sala")
        if escolhida not in pedido.alternativas:
            raise ToolError(f"Escolha invalida: {escolhida} nao esta entre as alternativas oferecidas")
        if central.conflitos(escolhida, intervalo):
            # A alternativa foi ocupada durante a pausa: pergunta de novo, com a lista atual.
            return perguntar(pedido.sala, intervalo, pedido.responsavel, ctx)
        return concluir(escolhida, intervalo, pedido.responsavel)

    def concluir(sala: str, intervalo: Intervalo, responsavel: str) -> ReservaOut:
        reserva = central.reservar(sala, intervalo, responsavel)
        return ReservaOut(
            reserva=reserva.id,
            reservado=True,
            sala=reserva.sala,
            inicio=intervalo.inicio.isoformat(),
            fim=intervalo.fim.isoformat(),
            responsavel=responsavel,
            politica=central.versao_da_politica,
        )

    return servidor
