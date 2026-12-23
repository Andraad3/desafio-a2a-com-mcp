"""Sobe o servidor MCP: python -m servidor_salas"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import uvicorn

from servidor_salas.borda_http import BordaHttp
from servidor_salas.dominio import Central
from servidor_salas.servidor import criar_servidor

DADOS = Path(__file__).resolve().parents[2] / "dados"


def ler_segredo() -> bytes:
    """Le REQUEST_STATE_SECRET e exige 32 bytes de verdade: 32 caracteres hex sao so 16."""
    texto = os.environ.get("REQUEST_STATE_SECRET", "")
    try:
        segredo = bytes.fromhex(texto)
    except ValueError:
        segredo = texto.encode()
    if len(segredo) < 32:
        sys.exit(
            "REQUEST_STATE_SECRET ausente ou com menos de 32 bytes. Gere uma com:\n"
            '  python3 -c "import secrets; print(secrets.token_hex(32))"'
        )
    return segredo


def main() -> None:
    host = os.environ.get("MCP_HOST", "127.0.0.1")
    porta = int(os.environ.get("MCP_PORTA", "7301"))
    servidor = criar_servidor(Central(DADOS), ler_segredo())
    app = servidor.streamable_http_app(
        streamable_http_path="/mcp", json_response=True, stateless_http=True, host=host
    )
    print(f"servidor MCP em http://{host}:{porta}/mcp", file=sys.stderr, flush=True)
    uvicorn.run(BordaHttp(app), host=host, port=porta, log_level="warning")


if __name__ == "__main__":
    main()
