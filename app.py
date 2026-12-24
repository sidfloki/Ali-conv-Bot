"""WSGI compatibility shim in case Render invokes `gunicorn app:app`."""

from bot import app, main

if __name__ == "__main__":
    main()
