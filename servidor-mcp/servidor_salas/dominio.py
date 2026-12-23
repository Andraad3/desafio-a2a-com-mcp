"""Salas, reservas e politica de uso. Nada aqui conhece MCP."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

SAO_PAULO = timezone(timedelta(hours=-3))
ABERTURA = time(8, 0)
FECHAMENTO = time(20, 0)
DURACAO_MAXIMA = timedelta(hours=2)
MAXIMO_DE_ALTERNATIVAS = 3


class RegraViolada(Exception):
    """Pedido recusado por regra de negocio. A mensagem e parte do contrato."""


@dataclass(frozen=True)
class Sala:
    id: str
    nome: str
    capacidade: int
    recursos: tuple[str, ...]


@dataclass(frozen=True)
class Intervalo:
    inicio: datetime
    fim: datetime

    def sobrepoe(self, outro: Intervalo) -> bool:
        # Extremos que so se tocam (14h-15h e 15h-16h) nao conflitam.
        return self.inicio < outro.fim and outro.inicio < self.fim


@dataclass(frozen=True)
class Reserva:
    id: str
    sala: str
    intervalo: Intervalo
    responsavel: str


def ler_instante(texto: str) -> datetime:
    """Le ISO 8601 e normaliza para o fuso da politica, que tambem vale quando nao vier offset."""
    try:
        instante = datetime.fromisoformat(texto)
        if instante.tzinfo is None:
            return instante.replace(tzinfo=SAO_PAULO)
        return instante.astimezone(SAO_PAULO)
    except (ValueError, OverflowError):
        raise RegraViolada(f"Data invalida: {texto}") from None


class Central:
    """As salas, a politica e as reservas em memoria de um processo."""

    def __init__(self, dados: Path) -> None:
        self.politica = (dados / "politica-de-uso.md").read_text(encoding="utf-8")
        declarada = re.match(r"versao:\s*(\S+)", self.politica)
        if declarada is None:
            raise ValueError("politica-de-uso.md nao declara a versao na primeira linha")
        self.versao_da_politica = declarada[1]
        self.salas = {
            s["id"]: Sala(s["id"], s["nome"], s["capacidade"], tuple(s["recursos"]))
            for s in json.loads((dados / "salas.json").read_text(encoding="utf-8"))
        }
        self._reservas = [
            Reserva(r["id"], r["sala"], Intervalo(ler_instante(r["inicio"]), ler_instante(r["fim"])), r["responsavel"])
            for r in json.loads((dados / "reservas.json").read_text(encoding="utf-8"))
        ]

    def validar(self, sala: str, inicio: str, fim: str) -> Intervalo:
        """Aplica as regras de sala e de politica, comuns a consulta e a reserva."""
        if sala not in self.salas:
            raise RegraViolada(f"Sala inexistente: {sala}")
        intervalo = Intervalo(ler_instante(inicio), ler_instante(fim))
        if intervalo.fim <= intervalo.inicio:
            raise RegraViolada("Intervalo invalido: fim deve ser posterior a inicio")
        if any(not ABERTURA <= instante.time() <= FECHAMENTO for instante in (intervalo.inicio, intervalo.fim)):
            raise RegraViolada("Fora da janela de uso: a politica permite reservas entre 08:00 e 20:00")
        if intervalo.fim - intervalo.inicio > DURACAO_MAXIMA:
            raise RegraViolada("Duracao acima do limite: a politica permite no maximo 2 horas")
        return intervalo

    def conflitos(self, sala: str, intervalo: Intervalo) -> list[Reserva]:
        return [r for r in self._reservas if r.sala == sala and r.intervalo.sobrepoe(intervalo)]

    def alternativas(self, sala: str, intervalo: Intervalo) -> list[str]:
        """Salas livres que comportam o mesmo grupo, da menor para a maior."""
        minima = self.salas[sala].capacidade
        livres = [
            s
            for s in self.salas.values()
            if s.id != sala and s.capacidade >= minima and not self.conflitos(s.id, intervalo)
        ]
        livres.sort(key=lambda s: (s.capacidade, s.id))
        return [s.id for s in livres[:MAXIMO_DE_ALTERNATIVAS]]

    def reservar(self, sala: str, intervalo: Intervalo, responsavel: str) -> Reserva:
        """Registra a reserva. Quem chama ja verificou que a sala esta livre."""
        reserva = Reserva(f"res-{len(self._reservas) + 1:04d}", sala, intervalo, responsavel)
        self._reservas.append(reserva)
        return reserva
