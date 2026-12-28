import argparse

from .server import build_server
from .status import start_status_server_from_env


def main() -> None:
    parser = argparse.ArgumentParser(prog="mcp-agent-bridge",
                                     description="Agent task bridge MCP server, over stdio.")
    parser.parse_args()
    start_status_server_from_env()
    build_server().run()


if __name__ == "__main__":
    main()
