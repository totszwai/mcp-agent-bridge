import argparse

from .server import build_server


def main() -> None:
    parser = argparse.ArgumentParser(prog="mcp-agent-bridge",
                                     description="Agent task bridge MCP server, over stdio.")
    parser.parse_args()
    build_server().run()


if __name__ == "__main__":
    main()
