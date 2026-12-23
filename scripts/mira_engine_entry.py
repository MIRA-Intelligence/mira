"""Frozen service entrypoint (optional local startup profiling for diagnostics)."""
import os


def main():
    from mira_engine.cli.agent_service import app

    app()


if __name__ == "__main__":
    if profile_path := os.environ.get("MIRA_STARTUP_PROFILE"):
        import cProfile

        profiler = cProfile.Profile()
        try:
            profiler.runcall(main)
        finally:
            profiler.dump_stats(profile_path)
    else:
        main()
