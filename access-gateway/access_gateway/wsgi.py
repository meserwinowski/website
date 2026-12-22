import os
from pathlib import Path

from .password import create_app


def from_env():
    login_page = os.environ.get("ACCESS_LOGIN_PAGE")
    return create_app(
        Path(os.environ["ACCESS_REGISTRY"]),
        Path(os.environ["ACCESS_SECRETS_DIR"]),
        Path(os.environ["ACCESS_STATE_DB"]),
        os.environ["ACCESS_TRUSTED_PROXIES"].split(),
        login_page_path=Path(login_page) if login_page else None,
    )
