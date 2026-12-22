"""Driver-specific connection settings shared by the app, migrations and scripts."""

import ssl

from receptionist.config import Settings


def build_ssl_context(settings: Settings) -> ssl.SSLContext | None:
    if not settings.tidb_host or settings.tidb_ssl_mode in ("", "disabled"):
        return None
    context = ssl.create_default_context(cafile=settings.tidb_ca_path or None)
    if settings.tidb_ssl_mode == "preferred":
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return context


def build_connect_args(settings: Settings) -> dict:
    """connect_args for the configured driver. SQLite accepts none of the MySQL ones."""
    if not settings.database_url_async.startswith("mysql"):
        return {}
    args: dict = {"connect_timeout": 10}
    context = build_ssl_context(settings)
    if context:
        args["ssl"] = context
    return args
