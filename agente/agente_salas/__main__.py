"""Sobe o agente: python -m agente_salas"""

from __future__ import annotations

import os
import sys

import uvicorn

from agente_salas.servidor_a2a import criar_app


def main() -> None:
    host = os.environ.get("AGENTE_HOST", "127.0.0.1")
    porta = int(os.environ.get("AGENTE_PORTA", "7300"))
    url_do_mcp = os.environ.get("MCP_URL", "http://127.0.0.1:7301/mcp")
    url_publica = os.environ.get("AGENTE_URL_PUBLICA", f"http://localhost:{porta}/a2a")
    print(f"agente A2A em {url_publica}, usando o MCP em {url_do_mcp}", file=sys.stderr, flush=True)
    uvicorn.run(criar_app(url_do_mcp, url_publica), host=host, port=porta, log_level="warning")


if __name__ == "__main__":
    main()
