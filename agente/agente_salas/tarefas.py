"""A Task do A2A: identidade, maquina de estados e o que dela e publico."""

from __future__ import annotations

import json
import sys
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class Estado(str, Enum):
    SUBMITTED = "TASK_STATE_SUBMITTED"
    WORKING = "TASK_STATE_WORKING"
    INPUT_REQUIRED = "TASK_STATE_INPUT_REQUIRED"
    COMPLETED = "TASK_STATE_COMPLETED"
    CANCELED = "TASK_STATE_CANCELED"
    FAILED = "TASK_STATE_FAILED"


# Os estados terminais nao tem saida, entao nenhuma Task volta deles.
TRANSICOES: dict[Estado, set[Estado]] = {
    Estado.SUBMITTED: {Estado.WORKING},
    Estado.WORKING: {Estado.INPUT_REQUIRED, Estado.COMPLETED, Estado.CANCELED, Estado.FAILED},
    Estado.INPUT_REQUIRED: {Estado.WORKING},
    Estado.COMPLETED: set(),
    Estado.CANCELED: set(),
    Estado.FAILED: set(),
}


def novo_id(prefixo: str) -> str:
    return f"{prefixo}-{uuid.uuid4().hex}"


@dataclass(frozen=True)
class Pausa:
    """O que falta para repetir o tools/call interrompido. Interno: nunca sai do agente."""

    ferramenta: str
    argumentos: dict[str, str]
    chave: str
    campo: str
    opcoes: list[str]
    request_state: str | None = field(repr=False)


@dataclass
class Tarefa:
    context_id: str
    traceparent: str | None = None
    id: str = field(default_factory=lambda: novo_id("task"))
    estado: Estado = Estado.SUBMITTED
    versao_da_politica: str | None = None
    pausa: Pausa | None = None
    _mensagem: dict[str, Any] | None = None
    _historico: list[dict[str, Any]] = field(default_factory=list)
    _artifacts: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._registrar_estado()

    def receber(self, mensagem: dict[str, Any]) -> None:
        self._historico.append({**mensagem, "taskId": self.id, "contextId": self.context_id})

    def dizer(self, texto: str) -> None:
        self._mensagem = {
            "messageId": novo_id("msg"),
            "role": "ROLE_AGENT",
            "parts": [{"text": texto}],
            "taskId": self.id,
            "contextId": self.context_id,
        }
        self._historico.append(self._mensagem)

    def mudar(self, estado: Estado, texto: str | None = None) -> None:
        if estado not in TRANSICOES[self.estado]:
            raise ValueError(f"transicao invalida: {self.estado.value} -> {estado.value}")
        self.estado = estado
        self._mensagem = None
        if texto is not None:
            self.dizer(texto)
        self._registrar_estado()

    def anexar(self, nome: str, conteudo: dict[str, Any]) -> None:
        texto = json.dumps(conteudo, ensure_ascii=False, separators=(",", ":"))
        self._artifacts.append({"artifactId": novo_id("art"), "name": nome, "parts": [{"text": texto}]})

    def publica(self) -> dict[str, Any]:
        """A unica forma da Task que vai para a rede: campos escolhidos um a um, sem a pausa."""
        status: dict[str, Any] = {"state": self.estado.value}
        if self._mensagem is not None:
            status["message"] = self._mensagem
        return {
            "id": self.id,
            "contextId": self.context_id,
            "status": status,
            "history": list(self._historico),
            "artifacts": list(self._artifacts),
        }

    def _registrar_estado(self) -> None:
        linha = {"task": self.id, "estado": self.estado.value, "traceparent": self.traceparent}
        print(json.dumps(linha), file=sys.stderr, flush=True)
