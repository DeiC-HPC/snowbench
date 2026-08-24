"""snowbench entrypoint

Runs the benchmarking app.
"""

import sys
from .snowbench import BenchmarkingApp, handle_internal_helpers


def main():
    try:
        if handle_internal_helpers(sys.argv[1:]):
            return 0
        app = BenchmarkingApp()
        return app.run(sys.argv[1:])
    except KeyboardInterrupt:
        print("\nCancelled by user\n")
        return 1


if __name__ == "__main__":
    sys.exit(main() or 0)
