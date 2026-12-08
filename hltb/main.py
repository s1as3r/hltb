from __future__ import annotations

import logging
from argparse import ArgumentParser, ArgumentTypeError
from collections.abc import Callable, Mapping, Sequence
from http import HTTPStatus
from time import perf_counter, time
from typing import Any, NamedTuple, Self

import requests
from requests import Session
from tabulate import tabulate

from hltb import __version__
from hltb.logger import Spinner, setup_logging

logger = logging.getLogger("hltb")

BASE_URL = "https://howlongtobeat.com"
BASE_FIND_URL = f"{BASE_URL}/api/search/site"
REQUEST_TIMEOUT = 10.0

COMMON_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:122.0) Gecko/20100101 Firefox/122.0"
    ),
    "Content-Type": "application/json",
    "Referer": BASE_URL,
}

_GAME_FIELDS = (
    "game_name",
    "game_alias",
    "release_world",
    "comp_main",
    "comp_plus",
    "comp_100",
)


class HLTBError(RuntimeError):
    """Raised when querying HowLongToBeat fails."""


class CompletionTimes(NamedTuple):
    main: int
    extra: int
    complete: int


def _to_int(value: Any) -> int:
    return 0 if value in (None, "") else int(value)


def _log_bad_payload(label: str, data: Any, missing: Sequence[str] = ()) -> None:
    if not logger.isEnabledFor(logging.DEBUG):
        return
    if isinstance(data, Mapping):
        if missing:
            logger.debug(
                "%s missing %s; dict keys=%s, data=%r",
                label,
                list(missing),
                list(data.keys()),
                dict(data),
            )
        else:
            logger.debug(
                "%s dict keys=%s, data=%r", label, list(data.keys()), dict(data)
            )
    else:
        logger.debug("%s expected dict, got %s: %r", label, type(data).__name__, data)


class Game(NamedTuple):
    title: str
    alias: str
    released: int
    times: CompletionTimes

    @classmethod
    def from_dict(cls, game: Mapping[str, Any]) -> Self:
        missing = [k for k in _GAME_FIELDS if k not in game]
        if missing:
            _log_bad_payload("Game entry", game, missing)
        if "game_name" not in game:
            raise HLTBError("Game entry is missing required 'game_name' field")

        try:
            return cls(
                str(game["game_name"]),
                str(game.get("game_alias") or ""),
                _to_int(game.get("release_world")),
                CompletionTimes(
                    _to_int(game.get("comp_main")),
                    _to_int(game.get("comp_plus")),
                    _to_int(game.get("comp_100")),
                ),
            )
        except (TypeError, ValueError) as exc:
            _log_bad_payload("Malformed game entry", game)
            raise HLTBError(f"Malformed game entry fields: {exc}") from exc


def _int_at_least(minimum: int) -> Callable[[str], int]:
    def parse(raw: str) -> int:
        try:
            value = int(raw)
        except ValueError as exc:
            raise ArgumentTypeError(f"invalid int value: {raw!r}") from exc
        if value < minimum:
            raise ArgumentTypeError(f"must be >= {minimum}, got {value}")
        return value

    return parse


def get_cli_parser() -> ArgumentParser:
    parser = ArgumentParser(prog="hltb", description="check howlongtobeat")
    parser.add_argument("game", metavar="GAME", type=str, help="Name of the Game")
    parser.add_argument(
        "--num",
        "-n",
        type=_int_at_least(1),
        metavar="N",
        help="show top N games",
        default=1,
    )
    parser.add_argument(
        "--alias",
        "-a",
        help="display game alias if available",
        action="store_true",
    )
    parser.add_argument(
        "--released",
        "-r",
        help="display the game's release year",
        action="store_true",
    )

    verbosity = parser.add_mutually_exclusive_group()
    verbosity.add_argument(
        "-v",
        dest="verbose",
        action="count",
        default=0,
        help="increase log verbosity (-v=info, -vv=debug, -vvv=debug+http)",
    )
    verbosity.add_argument(
        "--verbose",
        dest="verbose",
        type=_int_at_least(0),
        metavar="N",
        help="set log verbosity level (0=warning, 1=info, 2=debug, 3=debug+http)",
    )

    parser.add_argument(
        "--version",
        "-V",
        help="show version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return parser


def _request_json(
    session: Session,
    method: str,
    url: str,
    label: str,
    **kwargs: Any,
) -> tuple[Any, float]:
    started = perf_counter()
    try:
        resp = getattr(session, method.lower())(url, timeout=REQUEST_TIMEOUT, **kwargs)
    except requests.RequestException as exc:
        raise HLTBError(f"Failed to {label}: {exc}") from exc
    elapsed_ms = (perf_counter() - started) * 1000

    logger.debug("%s response: status=%d (%.0fms)", label, resp.status_code, elapsed_ms)
    if not resp.ok:
        logger.debug("%s error body: %s", label, resp.text[:500])
        raise HLTBError(
            f"{label} failed with http {resp.status_code} ({HTTPStatus(resp.status_code).name})"
        )

    try:
        return resp.json(), elapsed_ms
    except ValueError as exc:
        logger.debug("non-json %s body: %s", label, resp.text[:500])
        raise HLTBError(f"{label} returned invalid json") from exc


def _get_auth_token(session: Session) -> str:
    url = f"{BASE_FIND_URL}/init?t={int(time() * 1000)}"
    logger.info("fetching auth token")
    logger.debug("GET %s", url)

    data, elapsed_ms = _request_json(session, "GET", url, "auth")
    if not isinstance(data, Mapping) or not data.get("token"):
        missing = () if not isinstance(data, Mapping) or "token" in data else ("token",)
        _log_bad_payload("auth response", data, missing)
        raise HLTBError("auth response missing required 'token' field")

    token = str(data["token"])
    masked = f"{token[:4]}…" if len(token) > 4 else "*" * len(token)
    logger.info("auth session ready (%.0fms)", elapsed_ms)
    logger.debug("auth token=%s", masked)
    return token


def get_games(
    game: str,
    n: int,
    token: str,
    session: Session | None = None,
) -> list[Game]:
    headers = {"x-auth-token": token}
    body = {
        "searchType": "games",
        "searchTerms": [game],
        "searchPage": 1,
        "size": n,
        "searchOptions": {
            "games": {
                "userId": 0,
                "platform": "",
                "sortCategory": "popular",
                "rangeCategory": "main",
                "rangeTime": {"min": None, "max": None},
                "gameplay": {
                    "perspective": "",
                    "flow": "",
                    "genre": "",
                    "difficulty": "",
                },
                "rangeYear": {"min": "", "max": ""},
                "modifier": "",
            },
        },
    }

    logger.info("searching hltb for %r (limit=%d)", game, n)
    logger.debug("POST %s (searchTerms=%r, size=%d)", BASE_FIND_URL, [game], n)

    own_session = session is None
    active_session = session or Session()
    if own_session:
        active_session.headers.update(COMMON_HEADERS)

    try:
        data, elapsed_ms = _request_json(
            active_session,
            "POST",
            BASE_FIND_URL,
            "search",
            json=body,
            headers=headers,
        )
    finally:
        if own_session:
            active_session.close()

    if not isinstance(data, Mapping) or not isinstance(data.get("data"), list):
        missing = () if not isinstance(data, Mapping) or "data" in data else ("data",)
        _log_bad_payload("search response", data, missing)
        raise HLTBError("search response missing 'data' list")

    games = [Game.from_dict(item) for item in data["data"]]
    logger.info("found %d game(s) in %.0fms", len(games), elapsed_ms)
    for item in games:
        logger.debug(
            "parsed %r (released=%d, times=%s)", item.title, item.released, item.times
        )
    return games


def _get_time_str(seconds: int) -> str:
    total = max(0, seconds)
    return f"{total // 3600} hr {total % 3600 // 60} min"


def get_table(
    games: Sequence[Game],
    *,
    alias: bool = False,
    released: bool = False,
) -> dict[str, list[int | str]]:
    table: dict[str, list[int | str]] = {"title": []}
    if alias:
        table["alias"] = []
    if released:
        table["released"] = []
    table["main"] = []
    table["main + extra"] = []
    table["completionist"] = []

    for game in games:
        table["title"].append(game.title)
        if alias:
            table["alias"].append(game.alias)
        if released:
            table["released"].append(game.released)
        table["main"].append(_get_time_str(game.times.main))
        table["main + extra"].append(_get_time_str(game.times.extra))
        table["completionist"].append(_get_time_str(game.times.complete))

    return table


def main(argv: Sequence[str] | None = None) -> int:
    args = get_cli_parser().parse_args(argv)
    setup_logging(args.verbose)

    logger.debug("starting hltb %s (args=%s)", __version__, vars(args))

    try:
        with Spinner(f"looking for {args.game}"), Session() as session:
            session.headers.update(COMMON_HEADERS)
            token = _get_auth_token(session)
            games = get_games(args.game, args.num, token, session=session)
    except HLTBError as exc:
        logger.error("%s", exc, exc_info=args.verbose >= 2)
        return 1
    except KeyboardInterrupt:
        logger.warning("search cancelled by user")
        return 130

    if not games:
        logger.warning("no games found matching %r", args.game)
        return 0

    table = get_table(games, alias=args.alias, released=args.released)
    print(tabulate(table, headers="keys"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
