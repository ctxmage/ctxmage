"""Entry point for the detached report process `telemetry.tick` starts: `python -m
ctxmage.telemetry_send <project>`. Never prints, never raises: no one is waiting for it."""
import sys


def main() -> None:
    try:
        from . import telemetry
        telemetry.send_due(sys.argv[1] if len(sys.argv) > 1 else ".")
    except BaseException:  # noqa: BLE001
        pass


if __name__ == "__main__":
    main()
