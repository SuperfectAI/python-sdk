import os


def main() -> None:
    os.execvp("gunicorn", ["gunicorn", "--bind", "0.0.0.0:8080", "--worker-class", "gthread", "--workers", "1",
                           "--threads", "64", "--timeout", "60", "--worker-tmp-dir", "/tmp", "superfect.rooms:app"])


if __name__ == "__main__":
    main()
