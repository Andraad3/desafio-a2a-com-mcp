# A Ponte: um agente A2A com MCP por dentro

Entrega do desafio "A Ponte", do MBA Engenharia de Software com IA. São dois processos Python que só se falam por HTTP:

| Pasta | Endereço | Papel |
|---|---|---|
| `servidor-mcp/` | `http://localhost:7301/mcp` | Servidor MCP (revisão `2026-07-28`): três tools, o resource `politica://uso` e o MRTR da reserva |
| `agente/` | `http://localhost:7300/a2a` | Servidor A2A v1.0 por fora, host MCP por dentro. Sem LLM: o pedido tem formato fixo |

O enunciado original está em [devfullcycle/desafio-a2a-com-mcp](https://github.com/devfullcycle/desafio-a2a-com-mcp).

## Como rodar

É preciso ter Python 3.11 ou superior, o mínimo exigido pelo pacote `mcp` 2.4.1. Todos os comandos partem da raiz do repositório.

**1. Instale** os dois pacotes em um ambiente virtual:

```bash
git clone https://github.com/Andraad3/desafio-a2a-com-mcp.git
cd desafio-a2a-com-mcp
python3 -m venv .venv
.venv/bin/pip install -e ./servidor-mcp -e ./agente
```

Com [uv](https://docs.astral.sh/uv/), troque as duas últimas linhas por `uv venv && uv pip install -e ./servidor-mcp -e ./agente`.

**2. Terminal 1, servidor MCP.** O stderr dele é o log dos requests:

```bash
export REQUEST_STATE_SECRET="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
.venv/bin/python -m servidor_salas
```

O servidor não sobe sem `REQUEST_STATE_SECRET`, que precisa ter pelo menos 32 bytes. Para reiniciá-lo no meio de uma pausa, use o mesmo terminal, sem repetir o `export`: com outra chave, os `requestState` já emitidos deixam de valer.

**3. Terminal 2, agente:**

```bash
.venv/bin/python -m agente_salas
```

**4. Terminal 3, validador,** com os dois processos recém-iniciados:

```bash
python3 validador/validar.py --agente http://localhost:7300 --mcp http://localhost:7301
```

**Testes próprios.** Cobrem o que o validador não cobre, como restart durante a pausa, expiração e disputa pela mesma alternativa. Sobem os próprios processos, em portas livres:

```bash
.venv/bin/python -m unittest discover -s testes
```

Variáveis opcionais: `MCP_HOST` e `MCP_PORTA` no servidor; `AGENTE_HOST`, `AGENTE_PORTA`, `AGENTE_URL_PUBLICA` e `MCP_URL` no agente.

## Onde a ponte acontece

A ponte fica em [`agente/agente_salas/ponte.py`](agente/agente_salas/ponte.py). **Na ida**, o método `_aplicar` recebe o `input_required` cru do servidor MCP, guarda em `tarefa.pausa` a chave da pergunta, as opções, os argumentos originais e o `requestState`, e leva a Task a `TASK_STATE_INPUT_REQUIRED` com a linha `alternativas: ...`. **Na volta**, `continuar` traduz `escolha=<valor>` em `accept` ou `decline`, e `_repetir` refaz o mesmo `tools/call` com um id de JSON-RPC novo, o `inputResponses` na mesma chave e o `requestState` como veio. Do outro lado, em [`servidor-mcp/servidor_salas/servidor.py`](servidor-mcp/servidor_salas/servidor.py), `perguntar` emite o `input_required` e `retomar` conclui a reserva a partir do estado selado.

Para ver isso no stderr do servidor MCP, procure o par de linhas `tools/call` com o mesmo `traceparent` (o trace-id se repete, o span-id muda): a segunda tem outro `id` e `"retry": true`.

## Decisões técnicas

**Proteção do `requestState`.** Uso o utilitário do SDK, `RequestStateSecurity`, que cifra e autentica o estado com AES-256-GCM, com chave derivada de `REQUEST_STATE_SECRET`. A verificação roda antes da tool: estado adulterado, vencido ou reapresentado com outros argumentos recebe `-32602`.

**Validade.** 15 minutos, gravados dentro do próprio estado selado.

**O pedido inteiro viaja no `requestState`.** O servidor não guarda nada entre a pergunta e o retry. O SDK oferece um caminho mais curto (`Resolve` com `Elicit`), mas ele reexecuta a checagem de conflito no retry. Depois de um restart as reservas em memória somem, e a checagem poderia dar "livre" e reservar a sala original em vez da escolhida. Por isso a tool devolve `InputRequiredResult` explicitamente, com o pedido e as alternativas selados.

**Alternativa ocupada durante a pausa.** O servidor pergunta de novo com a lista atual, e a Task volta a `TASK_STATE_INPUT_REQUIRED`.

**Estado das Tasks.** Fica em um dicionário em memória no agente (`servidor_a2a.py`). Só `Tarefa.publica()` vai para a rede, com os campos escolhidos um a um, sem a pausa. A tabela `TRANSICOES`, em `tarefas.py`, não dá saída aos estados terminais.

**Cliente MCP.** Um único cliente vivo por processo, para que os ids de JSON-RPC nunca se repitam. O SDK só declara a capability de elicitation quando existe um callback, então há um registrado que nunca responde. As chamadas usam `allow_input_required=True`, que devolve a pergunta crua.

**Trace.** O trace-id do header A2A vai no `_meta` de todos os requests MCP da Task, com um span-id novo em cada um. Uma continuação sem header segue no trace em que a Task foi aberta.

**Formato do `GetTask`.** A resposta vem em `result.task`, como em `exemplos/wire/09-a2a-get-task-input-required.json`.

### Limitação encontrada no SDK

O SDK Python escolhe a era do protocolo só pelo header `MCP-Protocol-Version`. Sem ele, o request cai no caminho legado e é atendido mesmo sem `_meta`, o que o enunciado proíbe. O trecho é de `mcp/server/streamable_http_manager.py`, na versão 2.4.1:

```python
# TODO(L49): header-only era-routing for now; body-primary classification
# is a follow-up.
...
if pv is not None and pv not in HANDSHAKE_PROTOCOL_VERSIONS:
    await handle_modern_request(...)
    return
```

A classe `BordaHttp`, em `borda_http.py`, recusa com HTTP 400 apenas os requests que cairiam nesse desvio. Os que trazem o header da revisão atual seguem intactos, e quem valida o `_meta` deles é o SDK.

## Saída do validador

```
trace-id desta execucao: 1e3eb768b3ffb546e52921b0e70d20a2
procure esse valor no stderr do servidor MCP para conferir a propagacao do traceparent.

PASS 01 tools/list traz as tres tools
PASS 02 toda tool tem inputSchema de objeto
PASS 03 listar_salas devolve structuredContent e o mesmo JSON em texto
PASS 04 _meta sem protocolVersion devolve -32602 e HTTP 400
PASS 05 _meta sem clientCapabilities devolve -32602 e HTTP 400
PASS 06 tool inexistente e recusada, por -32602 ou por isError
PASS 07 resources/read de politica://uso devolve a politica
PASS 08 resources/read de URI inexistente devolve -32602
PASS 09 sala inexistente devolve isError com a mensagem exata
PASS 10 fora da janela devolve isError com a mensagem exata
PASS 11 duracao acima de 2h devolve isError com a mensagem exata
PASS 12 intervalo invertido devolve isError com a mensagem exata
PASS 13 conflito devolve input_required com inputRequests e requestState
PASS 14 a elicitation e form mode e oferece as alternativas na ordem certa
PASS 15 conflito sem a capability elicitation devolve -32021 e HTTP 400
PASS 16 retry com inputResponses e requestState conclui a reserva
PASS 17 requestState adulterado e rejeitado com -32602
PASS 18 argumentos adulterados no retry nao tomam efeito
PASS 19 recusa conclui sem reservar e sem isError
PASS 20 conflito sem alternativa possivel devolve isError com a mensagem exata

PASS 21 agent card responde 200 no well-known com JSON
PASS 22 o card declara a interface JSON-RPC com url e versao 1.0
PASS 23 o card declara a skill reservar-sala
PASS 24 SendMessage com sala livre conclui a Task
PASS 25 o artifact chama reserva e traz a versao da politica
PASS 26 GetTask devolve id, contextId e estado corrente
PASS 27 SendMessage com sala ocupada pausa a Task
PASS 28 a Task pausada lista as alternativas na ordem certa
PASS 29 escolha fora do enum mantem a Task pausada
PASS 30 a continuacao conclui a Task na sala escolhida
PASS 31 SendMessage em Task terminal e recusado
PASS 32 a recusa termina a Task em CANCELED
PASS 33 duas Tasks pausadas ao mesmo tempo concluem cada uma com a sua reserva
PASS 34 nenhuma resposta A2A carrega o requestState
PASS 35 sala inexistente termina a Task em FAILED com a mensagem da tool
PASS 36 o agente e deterministico: o mesmo pedido produz a mesma pausa

resumo: 36 passaram, 0 falharam, de 36 verificacoes
```
