import sys


def main() -> int:
    # The hook runs before and after every tool call, so it skips the imports the command line needs.
    if sys.argv[1:] == ["hook"]:
        from .claude_code import hook

        return hook()
    from .cli import run

    return run(sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
