"""Mask access tokens in endpoint URLs before they are printed, logged or left in result files.

Many RPC providers put an access key in the URL: as a path segment (``https://host/v3/<key>``), in the query string
(``?apikey=<key>``) or as ``user:password@``. Chainbench needs the full URL to send requests, but should not show
it. The parts that look like tokens are shown partially, e.g. ``0123****cdef``, so runs against different keys can
still be told apart.

Finding a token is a heuristic: a path segment, user name or query value counts as one when it is at least
``MIN_TOKEN_LENGTH`` characters of letters, digits, ``-`` or ``_`` and contains both a letter and a digit. Values of
query parameters with a name such as ``apikey`` or ``token`` and any password are always masked.
"""

import logging
import os
import re
import tempfile
import typing as t
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit, urlunsplit

logger = logging.getLogger(__name__)

MIN_TOKEN_LENGTH = 16
MASK = "****"

_TOKEN = re.compile(rf"[A-Za-z0-9_\-]{{{MIN_TOKEN_LENGTH},}}")
_SENSITIVE_QUERY_KEY = re.compile(r"key|token|auth|secret|pass|pwd|sig|credential", re.IGNORECASE)

# Result files that are text and may contain the URL: Locust's HTML report, CSV stats, logs and JSON
RESULT_FILE_SUFFIXES = (".html", ".csv", ".log", ".json", ".txt")


def looks_like_token(value: str) -> bool:
    """Whether a URL part looks like an access token rather than a word such as ``mainnet`` or ``rpc``."""
    return _TOKEN.fullmatch(value) is not None and any(c.isdigit() for c in value) and any(c.isalpha() for c in value)


def mask_secret(secret: str) -> str:
    """Show only the ends of a secret, and less of them the shorter it is."""
    if len(secret) >= 24:
        return f"{secret[:4]}{MASK}{secret[-4:]}"
    if len(secret) >= 12:
        return f"{secret[:2]}{MASK}{secret[-2:]}"
    return MASK


def _mask_userinfo(userinfo: str) -> str:
    user, has_password, _password = userinfo.partition(":")
    masked_user = mask_secret(user) if looks_like_token(unquote(user)) else user
    return f"{masked_user}:{MASK}" if has_password else masked_user


def _mask_path(path: str) -> str:
    return "/".join(
        mask_secret(segment) if looks_like_token(unquote(segment)) else segment for segment in path.split("/")
    )


def _is_secret_query_value(key: str, value: str) -> bool:
    return bool(value) and (_SENSITIVE_QUERY_KEY.search(unquote(key)) is not None or looks_like_token(unquote(value)))


def _mask_query(query: str) -> str:
    parts = []
    for part in query.split("&"):
        key, has_value, value = part.partition("=")
        if has_value and _is_secret_query_value(key, value):
            value = mask_secret(value)
        parts.append(f"{key}{'=' if has_value else ''}{value}")
    return "&".join(parts)


def mask_url(url: str) -> str:
    """The URL with any access tokens partially masked; a URL without tokens is returned as it is.

    Also takes a path with an optional query, e.g. ``/v3/<key>?a=b``, as logged for a request.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    netloc = parts.netloc
    if "@" in netloc:
        userinfo, _, host = netloc.rpartition("@")
        netloc = f"{_mask_userinfo(userinfo)}@{host}"
    masked = urlunsplit((parts.scheme, netloc, _mask_path(parts.path), _mask_query(parts.query), parts.fragment))
    # urlunsplit normalises some URLs, e.g. drops an empty "?": return the original when nothing was masked
    return masked if MASK in masked else url


def url_replacements(url: str) -> list[tuple[str, str]]:
    """Text to replace in result files so that ``url``'s tokens do not appear, as (old, new) pairs in order.

    Besides the whole URL, each token is replaced on its own, as files may hold it in another form (e.g. a JSON
    escaped query string, or a request path). A short secret such as a password is only replaced along with the
    text around it (``user:password@``, ``apikey=value``), so that it does not replace unrelated text.
    """
    pairs: list[tuple[str, str]] = []

    def add(old: str, new: str) -> None:
        for variant in dict.fromkeys((old, unquote(old), quote(unquote(old), safe=""))):
            if variant and variant != new and (variant, new) not in pairs:
                pairs.append((variant, new))

    masked = mask_url(url)
    if masked == url:
        return []
    pairs.append((url, masked))
    try:
        parts = urlsplit(url)
    except ValueError:
        return pairs
    if "@" in parts.netloc:
        userinfo = parts.netloc.rpartition("@")[0]
        add(f"{userinfo}@", f"{_mask_userinfo(userinfo)}@")
    for part in parts.query.split("&"):
        key, has_value, value = part.partition("=")
        if has_value and _is_secret_query_value(key, value):
            add(f"{key}={value}", f"{key}={mask_secret(value)}")
    tokens = [segment for segment in parts.path.split("/") if looks_like_token(unquote(segment))]
    tokens += [value for _, _, value in (p.partition("=") for p in parts.query.split("&")) if looks_like_token(value)]
    if parts.username and looks_like_token(unquote(parts.username)):
        tokens.append(parts.username)
    for token in tokens:
        add(token, mask_secret(token))
    return pairs


def mask_urls_in_files(directory: Path, urls: t.Iterable[str | None]) -> list[Path]:
    """Mask the tokens of ``urls`` in the text result files under ``directory``. Returns the files changed.

    A file is rewritten through a temporary file next to it, so an interrupted write does not lose its content.
    """
    replacements: list[tuple[bytes, bytes]] = []
    for url in urls:
        if url:
            replacements += [(old.encode(), new.encode()) for old, new in url_replacements(url)]
    if not replacements or not directory.is_dir():
        return []

    changed = []
    for path in sorted(directory.rglob("*")):
        if not path.is_file() or path.is_symlink() or path.suffix.lower() not in RESULT_FILE_SUFFIXES:
            continue
        try:
            content = original = path.read_bytes()
            for old, new in replacements:
                content = content.replace(old, new)
            if content == original:
                continue
            fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
            try:
                os.chmod(tmp_name, path.stat().st_mode & 0o7777)
                with os.fdopen(fd, "wb") as f:
                    f.write(content)
                os.replace(tmp_name, path)
            except BaseException:
                Path(tmp_name).unlink(missing_ok=True)
                raise
            changed.append(path)
        except OSError as e:
            logger.warning(f"Could not mask tokens in {path}: {e}")
    return changed
