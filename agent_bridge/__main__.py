import argparse

from .server import build_server, start_http_server_from_env
from .status import start_status_server_from_env


def main() -> None:
    parser = argparse.ArgumentParser(prog="mcp-agent-bridge",
                                     description="Agent task bridge MCP server, over stdio.")
    parser.parse_args()
    start_status_server_from_env()
    server = build_server()
    start_http_server_from_env(server)
    server.run()


if __name__ == "__main__":
    main()
