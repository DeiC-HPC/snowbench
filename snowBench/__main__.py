"""snowbench entrypoint

Runs the benchmarking app.
"""

from .snowbench import BenchmarkingApp


def main():
    app = BenchmarkingApp()
    app.run()


if __name__ == "__main__":
    main()
