"""Cobre o que o validador nao cobre, com os dois processos de verdade em portas proprias.

    .venv/bin/python -m unittest discover -s testes -v
"""

from __future__ import annotations

import json
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

from mcp.server.request_state import AESGCMRequestStateCodec

VERSAO = "2026-07-28"
FORM = {"elicitation": {"form": {}}}
DIA = "2026-11-03"
SEGREDO = secrets.token_hex(32)


def hora(texto: str) -> str:
    return f"{DIA}T{texto}:00-03:00"


def porta_livre() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def post(url: str, corpo: object, headers: dict[str, str]) -> tuple[int, dict]:
    dados = corpo if isinstance(corpo, bytes) else json.dumps(corpo).encode()
    request = urllib.request.Request(url, dados, {"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(request, timeout=20) as resposta:
            return resposta.status, json.loads(resposta.read())
    except urllib.error.HTTPError as erro:
        with erro:
            return erro.code, json.loads(erro.read())


class PontaAPonta(unittest.TestCase):
    def setUp(self) -> None:
        self.porta_mcp, self.porta_agente = porta_livre(), porta_livre()
        self.log = tempfile.TemporaryFile("w+")
        self.addCleanup(self.log.close)
        self.mcp_proc = self.subir_mcp()
        self.subir(
            "agente_salas",
            self.porta_agente,
            {"AGENTE_PORTA": str(self.porta_agente), "MCP_URL": f"http://127.0.0.1:{self.porta_mcp}/mcp"},
            subprocess.DEVNULL,
        )

    def subir_mcp(self) -> subprocess.Popen:
        ambiente = {"MCP_PORTA": str(self.porta_mcp), "REQUEST_STATE_SECRET": SEGREDO}
        return self.subir("servidor_salas", self.porta_mcp, ambiente, self.log)

    def subir(self, modulo: str, porta: int, ambiente: dict[str, str], stderr) -> subprocess.Popen:
        processo = subprocess.Popen([sys.executable, "-m", modulo], env=os.environ | ambiente, stderr=stderr)
        self.addCleanup(self.derrubar, processo)
        for _ in range(100):
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", porta)) == 0:
                    return processo
            time.sleep(0.1)
        self.fail(f"{modulo} nao subiu")

    @staticmethod
    def derrubar(processo: subprocess.Popen) -> None:
        processo.terminate()
        processo.wait(10)

    def reiniciar_mcp(self) -> None:
        self.derrubar(self.mcp_proc)
        self.mcp_proc = self.subir_mcp()

    def linhas_do_log(self) -> list[dict]:
        self.log.seek(0)
        return [json.loads(linha) for linha in self.log if linha.startswith("{")]

    # --- clientes ---------------------------------------------------------------------------

    def mcp(self, metodo: str, params: dict, capabilities: dict = FORM, headers: dict | None = None, **meta):
        meta = {
            "io.modelcontextprotocol/protocolVersion": VERSAO,
            "io.modelcontextprotocol/clientCapabilities": capabilities,
            **meta,
        }
        if headers is None:
            headers = {"MCP-Protocol-Version": VERSAO, "Mcp-Method": metodo}
            if nome := params.get("name") or params.get("uri"):
                headers["Mcp-Name"] = nome
        headers = {"Accept": "application/json, text/event-stream", **headers}
        corpo = {"jsonrpc": "2.0", "id": secrets.token_hex(4), "method": metodo, "params": {**params, "_meta": meta}}
        return post(f"http://127.0.0.1:{self.porta_mcp}/mcp", corpo, headers)

    def tool(self, nome: str, argumentos: dict, capabilities: dict = FORM, **params) -> tuple[int, dict]:
        return self.mcp("tools/call", {"name": nome, "arguments": argumentos, **params}, capabilities)

    def reservar(self, sala: str, inicio: str, fim: str, responsavel: str = "Doc", capabilities: dict = FORM, **params):
        argumentos = {"sala": sala, "inicio": hora(inicio), "fim": hora(fim), "responsavel": responsavel}
        return self.tool("reservar_sala", argumentos, capabilities, **params)

    def conflito(self) -> tuple[str, str]:
        """Pede a garagem das 14h, ocupada na carga inicial, e devolve a chave e o requestState."""
        _, resposta = self.reservar("sala-garagem", "14:00", "15:00", "Marty")
        resultado = resposta["result"]
        self.assertEqual(resultado["resultType"], "input_required")
        return next(iter(resultado["inputRequests"])), resultado["requestState"]

    def responder(self, chave: str, estado: str, resposta: dict, responsavel: str = "Marty") -> dict:
        return self.reservar(
            "sala-garagem", "14:00", "15:00", responsavel, inputResponses={chave: resposta}, requestState=estado
        )[1]

    def a2a(self, metodo: str, params: dict, headers: dict | None = None) -> dict:
        corpo = {"jsonrpc": "2.0", "id": 1, "method": metodo, "params": params}
        return post(f"http://127.0.0.1:{self.porta_agente}/a2a", corpo, headers or {})[1]

    def enviar(self, texto: str, task_id: str | None = None, headers: dict | None = None) -> dict:
        mensagem = {"messageId": secrets.token_hex(4), "role": "ROLE_USER", "parts": [{"text": texto}]}
        if task_id:
            mensagem["taskId"] = task_id
        resposta = self.a2a("SendMessage", {"message": mensagem}, headers)
        return resposta["result"]["task"] if "result" in resposta else resposta

    def pedir(self, sala: str, inicio: str, fim: str, headers: dict | None = None) -> dict:
        return self.enviar(
            f"reservar sala={sala} inicio={hora(inicio)} fim={hora(fim)} responsavel=Marty", headers=headers
        )

    def assertEstado(self, tarefa: dict, estado: str) -> None:
        self.assertEqual(tarefa.get("status", {}).get("state"), f"TASK_STATE_{estado}", tarefa)

    # --- requestState -----------------------------------------------------------------------

    def test_retry_funciona_depois_de_reiniciar_o_servidor(self) -> None:
        # Ocupa a fusca antes da pausa. O restart apaga essa reserva, e a escolha tem de valer assim mesmo.
        self.reservar("sala-fusca", "14:00", "15:00")
        chave, estado = self.conflito()
        self.reiniciar_mcp()
        resultado = self.responder(chave, estado, {"action": "accept", "content": {"sala": "sala-mirante"}})["result"]
        self.assertEqual(resultado["structuredContent"]["sala"], "sala-mirante")
        self.assertTrue(resultado["structuredContent"]["reservado"])

    def test_trocar_um_caractere_em_qualquer_ponto_do_estado_e_rejeitado(self) -> None:
        chave, estado = self.conflito()
        for posicao in range(0, len(estado), 11):
            troca = "A" if estado[posicao] != "A" else "B"
            adulterado = estado[:posicao] + troca + estado[posicao + 1 :]
            resposta = self.responder(chave, adulterado, {"action": "accept", "content": {"sala": "sala-fusca"}})
            self.assertEqual(resposta["error"]["code"], -32602, posicao)

    def test_estado_expira_entre_5_e_30_minutos(self) -> None:
        chave, estado = self.conflito()
        codec = AESGCMRequestStateCodec([bytes.fromhex(SEGREDO)])
        envelope = json.loads(codec.unseal(estado))
        self.assertTrue(5 * 60 <= envelope["exp"] - envelope["iat"] <= 30 * 60)
        envelope["exp"] = time.time() - 1
        vencido = codec.seal(json.dumps(envelope).encode())
        resposta = self.responder(chave, vencido, {"action": "accept", "content": {"sala": "sala-fusca"}})
        self.assertEqual(resposta["error"]["code"], -32602)

    def test_estado_nao_serve_para_outro_responsavel_nem_para_sala_nao_oferecida(self) -> None:
        chave, estado = self.conflito()
        aceite = {"action": "accept", "content": {"sala": "sala-fusca"}}
        self.assertEqual(self.responder(chave, estado, aceite, responsavel="Biff")["error"]["code"], -32602)
        fora = self.responder(chave, estado, {"action": "accept", "content": {"sala": "sala-aquario"}})
        self.assertTrue(fora["result"]["isError"])

    def test_cancel_conclui_sem_reservar(self) -> None:
        chave, estado = self.conflito()
        resultado = self.responder(chave, estado, {"action": "cancel"})["result"]
        self.assertFalse(resultado["isError"])
        self.assertIs(resultado["structuredContent"]["reservado"], False)
        self.assertTrue(resultado["structuredContent"]["motivo"])

    # --- protocolo MCP ----------------------------------------------------------------------

    def test_request_sem_header_de_versao_nao_cai_no_caminho_legado(self) -> None:
        url = f"http://127.0.0.1:{self.porta_mcp}/mcp"
        aceita = {"Accept": "application/json, text/event-stream"}
        for metodo in ("tools/list", "initialize"):
            status, resposta = post(url, {"jsonrpc": "2.0", "id": 1, "method": metodo, "params": {}}, aceita)
            self.assertEqual((status, resposta["error"]["code"]), (400, -32602))
        status, resposta = self.mcp("tools/list", {}, headers={})
        self.assertEqual((status, resposta["error"]["code"]), (400, -32020))

    def test_capability_so_de_url_nao_basta(self) -> None:
        status, resposta = self.reservar("sala-garagem", "14:00", "15:00", capabilities={"elicitation": {"url": {}}})
        self.assertEqual((status, resposta["error"]["code"]), (400, -32021))
        self.assertEqual(resposta["error"]["data"]["requiredCapabilities"], FORM)

    def test_janela_duracao_e_fuso(self) -> None:
        def consultar(inicio: str, fim: str) -> dict:
            argumentos = {"sala": "sala-garagem", "inicio": inicio, "fim": fim}
            return self.tool("consultar_disponibilidade", argumentos)[1]["result"]

        self.assertFalse(consultar(hora("08:00"), hora("10:00"))["isError"])
        self.assertFalse(consultar(hora("18:00"), hora("20:00"))["isError"])
        self.assertIn("Fora da janela", consultar(hora("19:00"), hora("20:01"))["content"][0]["text"])
        self.assertIn("Duracao acima", consultar(hora("08:00"), hora("10:01"))["content"][0]["text"])
        self.assertIn("Intervalo invalido", consultar(hora("10:00"), hora("10:00"))["content"][0]["text"])
        self.assertIn("Data invalida", consultar("ontem", hora("10:00"))["content"][0]["text"])
        # 17h30Z sao 14h30 em Sao Paulo, dentro da reserva res-0001.
        em_utc = consultar(f"{DIA}T17:30:00Z", f"{DIA}T18:00:00Z")["structuredContent"]
        self.assertEqual([c["id"] for c in em_utc["conflitos"]], ["res-0001"])
        # Intervalos que so se encostam nao conflitam.
        self.assertTrue(consultar(hora("15:00"), hora("16:00"))["structuredContent"]["livre"])

    # --- ponte ------------------------------------------------------------------------------

    def test_uma_pausa_deixa_o_rastro_completo_no_log(self) -> None:
        trace_id = secrets.token_hex(16)
        headers = {"traceparent": f"00-{trace_id}-{secrets.token_hex(8)}-01"}
        tarefa = self.pedir("sala-garagem", "14:00", "15:00", headers)
        self.assertEqual(tarefa["status"]["message"]["parts"], [{"text": "alternativas: sala-fusca, sala-mirante"}])
        # A continuacao vem sem header: a Task segue no trace em que nasceu.
        self.assertEstado(self.enviar("escolha=sala-mirante", tarefa["id"]), "COMPLETED")

        linhas = self.linhas_do_log()
        metodos = [linha["metodo"] for linha in linhas]
        self.assertEqual(metodos, ["tools/list", "resources/read", "tools/call", "tools/call"])
        self.assertEqual({linha["traceparent"].split("-")[1] for linha in linhas}, {trace_id})
        self.assertEqual(len({linha["id"] for linha in linhas}), 4)
        self.assertEqual([linha["retry"] for linha in linhas], [False, False, False, True])
        self.assertTrue(all(linha["capabilities"] == FORM for linha in linhas))

        atual = self.a2a("GetTask", {"id": tarefa["id"]})["result"]["task"]
        reserva = json.loads(atual["artifacts"][0]["parts"][0]["text"])
        self.assertEqual((reserva["sala"], reserva["politica"]), ("sala-mirante", "2026-11-01"))

    def test_task_pausada_sobrevive_ao_restart_do_servidor_mcp(self) -> None:
        tarefa = self.pedir("sala-garagem", "14:00", "15:00")
        self.reiniciar_mcp()
        self.assertEstado(self.enviar("escolha=sala-fusca", tarefa["id"]), "COMPLETED")

    def test_alternativa_ocupada_durante_a_pausa_gera_nova_pergunta(self) -> None:
        a, b = (self.pedir("sala-garagem", "14:00", "15:00") for _ in range(2))
        self.assertEstado(self.enviar("escolha=sala-fusca", a["id"]), "COMPLETED")
        b = self.enviar("escolha=sala-fusca", b["id"])
        self.assertEstado(b, "INPUT_REQUIRED")
        self.assertEqual(b["status"]["message"]["parts"], [{"text": "alternativas: sala-mirante"}])
        self.assertEstado(self.enviar("escolha=sala-mirante", b["id"]), "COMPLETED")

    def test_continuacoes_simultaneas_reservam_uma_vez_so(self) -> None:
        tarefa = self.pedir("sala-garagem", "14:00", "15:00")
        respostas: list[dict] = []
        threads = [
            threading.Thread(target=lambda s=sala: respostas.append(self.enviar(f"escolha={s}", tarefa["id"])))
            for sala in ("sala-fusca", "sala-mirante")
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum("error" in r for r in respostas), 1, respostas)

    def test_servidor_mcp_fora_do_ar_falha_a_task_e_o_agente_se_recupera(self) -> None:
        self.derrubar(self.mcp_proc)
        self.assertEstado(self.pedir("sala-porao", "09:00", "10:00"), "FAILED")
        self.mcp_proc = self.subir_mcp()
        self.assertEstado(self.pedir("sala-porao", "09:00", "10:00"), "COMPLETED")

    def test_erros_do_lado_a2a(self) -> None:
        self.assertEstado(self.enviar("quero uma sala amanha"), "FAILED")
        self.assertEqual(self.enviar("escolha=sala-fusca", "task-inexistente")["error"]["code"], -32001)
        self.assertEqual(self.a2a("GetTask", {"id": "task-inexistente"})["error"]["code"], -32001)
        self.assertEqual(self.a2a("Inexistente", {})["error"]["code"], -32601)
        self.assertEqual(self.a2a("SendMessage", {"message": {}})["error"]["code"], -32602)
        _, resposta = post(f"http://127.0.0.1:{self.porta_agente}/a2a", b"{", {})
        self.assertEqual(resposta["error"]["code"], -32700)

    def test_nenhuma_resposta_do_agente_carrega_o_request_state(self) -> None:
        tarefa = self.pedir("sala-garagem", "14:00", "15:00")
        respostas = [tarefa, self.a2a("GetTask", {"id": tarefa["id"]}), self.enviar("escolha=recusar", tarefa["id"])]
        self.assertEstado(respostas[-1], "CANCELED")
        self.assertIsNone(re.search(r"requestState|request_state|v1\.[\w-]{40}", json.dumps(respostas)))


class Segredo(unittest.TestCase):
    def test_servidor_nao_sobe_sem_segredo_forte(self) -> None:
        for fraco in ("", "curto", secrets.token_hex(16)):
            ambiente = os.environ | {"REQUEST_STATE_SECRET": fraco}
            processo = subprocess.run(
                [sys.executable, "-m", "servidor_salas"], env=ambiente, capture_output=True, text=True, timeout=20
            )
            self.assertNotEqual(processo.returncode, 0)
            self.assertIn("REQUEST_STATE_SECRET", processo.stderr)


if __name__ == "__main__":
    unittest.main()
