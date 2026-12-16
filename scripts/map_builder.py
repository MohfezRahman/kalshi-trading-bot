#!/usr/bin/env python3
"""
Interactive Kalshi ↔ Polymarket map builder.

Does **not** use Kalshi's ``category`` query (often ignored). By default, fetches open
markets **per crypto series** via ``GET /markets?series_ticker=…`` (see Kalshi API),
paginating until each series is exhausted, then applies **strict crypto-only** rules
(``market_filters``) and parlay/MVE + multi-leg filters, then ranks by volume.

Optional ``--full-scan`` paginates **all** open markets (no category, no series filter)
until the cursor ends — use if you need series not listed below (e.g. ``KXXRP``,
``KXBTCD``) or to debug coverage.

Usage (from repo root, with ``.env`` and Kalshi credentials):

  venv/bin/python scripts/map_builder.py
  venv/bin/python scripts/map_builder.py --top 20
  venv/bin/python scripts/map_builder.py --full-scan
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

# Repo root on sys.path
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from dotenv import load_dotenv

load_dotenv(_ROOT / ".env")

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from arb_agent import match_score
from kalshi_api import KalshiClient, Market
from market_filters import (
    is_strict_crypto_map_builder_market,
    passes_map_builder_single_event_filters,
)
from polymarket_api import PolymarketAPI, PolymarketTokenPair, kalshi_search_query_from_market

# Targeted Kalshi crypto series (series_ticker on GET /markets). Extend if Kalshi adds
# tickers; use --full-scan to pull other series (e.g. KXXRP, KXBTCD) via strict filter.
MAP_BUILDER_CRYPTO_SERIES_TICKERS: tuple[str, ...] = ("KXBTC", "KXETH", "KXSOL", "KXDOGE")


def _default_map_path() -> Path:
    return _ROOT / "data" / "polymarket_kalshi_map.json"


def load_map(path: Path) -> dict:
    if not path.exists():
        return {
            "_comment": "Kalshi ticker -> { slug } or { gamma_market_id }; explicit map skips public-search fallback.",
        }
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return data if isinstance(data, dict) else {}


def save_map(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
    tmp.replace(path)


def mapped_tickers(data: dict) -> set[str]:
    return {k for k in data if not str(k).startswith("_")}


async def _paginate_series(
    client: KalshiClient,
    *,
    series_ticker: str,
    max_pages: int | None,
) -> list[Market]:
    """Paginate GET /markets with ``series_ticker`` until cursor exhausted (or max_pages)."""
    raw: list[Market] = []
    cursor = ""
    page = 0
    while True:
        if max_pages is not None and page >= max_pages:
            break
        batch, cursor = await client.get_markets(
            limit=200,
            status="open",
            cursor=cursor,
            series_ticker=series_ticker,
        )
        raw.extend(batch)
        page += 1
        if not cursor or not batch:
            break
    return raw


async def _paginate_full_open(
    client: KalshiClient,
    *,
    max_pages: int | None,
) -> list[Market]:
    """Paginate all open markets (no category, no series) until cursor ends."""
    raw: list[Market] = []
    cursor = ""
    page = 0
    while True:
        if max_pages is not None and page >= max_pages:
            break
        batch, cursor = await client.get_markets(
            limit=200,
            status="open",
            cursor=cursor,
        )
        raw.extend(batch)
        page += 1
        if not cursor or not batch:
            break
    return raw


async def fetch_top_volume_crypto_markets(
    client: KalshiClient,
    *,
    top_n: int,
    full_scan: bool,
    max_pages: int | None,
) -> tuple[list[Market], int, int]:
    """
    Collect markets (per-series or full open scan), dedupe, strict crypto + junk filters,
    top ``top_n`` by volume.

    ``max_pages``: when set, caps pagination pages (200 markets/page). Per-series in
    default mode; total pages in ``--full-scan`` mode.

    Returns (markets, dropped_non_crypto, dropped_parlay_or_multileg).
    """
    raw: list[Market] = []
    if full_scan:
        raw = await _paginate_full_open(client, max_pages=max_pages)
    else:
        for series in MAP_BUILDER_CRYPTO_SERIES_TICKERS:
            raw.extend(await _paginate_series(client, series_ticker=series, max_pages=max_pages))

    by_ticker: dict[str, Market] = {}
    for m in raw:
        if m.ticker and m.ticker not in by_ticker:
            by_ticker[m.ticker] = m

    base = list(by_ticker.values())
    dropped_non_crypto = sum(
        1 for m in base if not is_strict_crypto_map_builder_market(m)
    )
    uniq = [m for m in base if passes_map_builder_single_event_filters(m)]
    dropped_junk = len(base) - dropped_non_crypto - len(uniq)

    if not uniq:
        return [], dropped_non_crypto, dropped_junk
    uniq.sort(key=lambda x: int(getattr(x, "volume", 0) or 0), reverse=True)
    return uniq[: max(1, top_n)], dropped_non_crypto, dropped_junk


async def top_poly_matches(
    api: PolymarketAPI,
    kalshi: Market,
    *,
    n: int = 3,
) -> list[tuple[PolymarketTokenPair, float]]:
    q = kalshi_search_query_from_market(kalshi.title, kalshi.ticker)
    if len(q) < 3:
        return []
    markets = await api.gamma_public_search(q, limit_per_type=12)
    scored: list[tuple[PolymarketTokenPair, float]] = []
    seen_slugs: set[str] = set()
    for m in markets:
        ev = m.get("_event_title") or ""
        pair = api.gamma_market_to_pair(m)
        if not pair or not (pair.slug or "").strip():
            continue
        if pair.slug in seen_slugs:
            continue
        seen_slugs.add(pair.slug)
        sc = match_score(kalshi.title, pair.question, ev)
        scored.append((pair, sc))
    scored.sort(key=lambda x: x[1], reverse=True)
    return scored[:n]


def prompt_choice(console: Console, n_options: int) -> str:
    """Return '1'..'n', 's', or 'q'. Uses ``input()`` for broad terminal compatibility."""
    while True:
        if n_options <= 0:
            console.print("[dim]Enter [bold]s[/bold] skip, [bold]q[/bold] quit[/dim]")
        else:
            console.print(
                f"[dim]Enter [bold]1–{n_options}[/bold] to choose, [bold]s[/bold] skip, [bold]q[/bold] quit[/dim]"
            )
        try:
            line = input("> ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            return "q"
        if line in ("q", "quit", "exit"):
            return "q"
        if line in ("s", "skip", ""):
            return "s"
        if line.isdigit() and n_options > 0:
            i = int(line)
            if 1 <= i <= n_options:
                return str(i)
        console.print("[yellow]Invalid input.[/yellow]")


async def run_async(args: argparse.Namespace) -> int:
    console = Console()
    map_path: Path = args.map_path
    data = load_map(map_path)
    already = mapped_tickers(data)

    console.print(
        Panel.fit(
            f"[bold]Map file:[/bold] {map_path}\n"
            f"[bold]Already mapped:[/bold] {len(already)} ticker(s)",
            title="Polymarket map builder",
        )
    )

    client = KalshiClient()
    api = PolymarketAPI()

    if args.full_scan:
        mode = "[cyan]Full open-market scan[/cyan] (no category; paginate until end"
        if args.max_pages is not None:
            mode += f", max {args.max_pages} page(s)"
        mode += ") — strict whitelist, then top by volume…"
        console.print(mode)
    else:
        series_list = ", ".join(MAP_BUILDER_CRYPTO_SERIES_TICKERS)
        mode = (
            f"[cyan]Per-series fetch[/cyan] ({series_list}) via series_ticker — "
            "paginate until each series is exhausted"
        )
        if args.max_pages is not None:
            mode += f" (capped at {args.max_pages} page(s) per series)"
        mode += f"; then top {args.top} by volume…"
        console.print(mode)

    try:
        markets, dropped_non_crypto, dropped_junk = await fetch_top_volume_crypto_markets(
            client,
            top_n=args.top,
            full_scan=args.full_scan,
            max_pages=args.max_pages,
        )
    except Exception as exc:
        console.print(f"[red]Kalshi fetch failed: {exc}[/red]")
        return 1

    if dropped_non_crypto:
        console.print(
            f"[dim]Excluded {dropped_non_crypto} non-crypto market(s) "
            "(strict whitelist after fetch).[/dim]"
        )
    if dropped_junk:
        console.print(
            f"[dim]Excluded {dropped_junk} crypto parlay / junk "
            "(KXMVE* tickers, multi-leg titles).[/dim]"
        )

    if not markets:
        console.print(
            "[yellow]No markets left after filters — try [bold]--full-scan[/bold], "
            "extend MAP_BUILDER_CRYPTO_SERIES_TICKERS, or raise --max-pages if you use a cap.[/yellow]"
        )
        return 1

    pending = [m for m in markets if m.ticker not in already]
    if not pending:
        console.print("[green]All fetched tickers are already in the map — nothing to do.[/green]")
        return 0

    console.print(
        f"[green]{len(pending)} market(s) to review[/green] "
        f"({len(markets) - len(pending)} skipped as already mapped)\n"
    )

    for idx, kalshi in enumerate(pending, 1):
        console.rule(f"[bold]{idx}/{len(pending)}[/bold] — {kalshi.ticker}")
        pairs = await top_poly_matches(api, kalshi, n=3)

        meta = f"[dim]vol={kalshi.volume:,}  OI={kalshi.open_interest:,}[/dim]"
        console.print(Panel(f"[bold]{kalshi.ticker}[/bold]\n{kalshi.title}\n{meta}", title="Kalshi"))

        side = Table(
            show_header=True,
            header_style="bold",
            show_edge=True,
            expand=True,
            title="Side-by-side: Kalshi title ↔ Polymarket question (top 3 matches)",
        )
        side.add_column("#", justify="center", style="cyan", width=3)
        side.add_column("Kalshi title", style="bold", ratio=1)
        side.add_column("Polymarket (slug · score · question)", ratio=1)

        if not pairs:
            side.add_row(
                "—",
                kalshi.title,
                "[dim]No tradable CLOB matches from Gamma search — press s to skip.[/dim]",
            )
            console.print(side)
            choice = prompt_choice(console, 0)
            if choice == "q":
                console.print("[dim]Exiting.[/dim]")
                return 0
            continue

        for i, (pair, sc) in enumerate(pairs, 1):
            poly_cell = f"[cyan]{pair.slug}[/cyan]  ·  score={sc:.3f}\n{pair.question}"
            side.add_row(str(i), kalshi.title, poly_cell)
        console.print(side)

        choice = prompt_choice(console, len(pairs))
        if choice == "q":
            console.print("[dim]Exiting without further changes.[/dim]")
            return 0
        if choice == "s":
            console.print("[dim]Skipped.[/dim]\n")
            continue

        pick = int(choice) - 1
        pair, _sc = pairs[pick]
        data[kalshi.ticker] = {"slug": pair.slug}
        save_map(map_path, data)
        console.print(
            f"[green]✓ Saved[/green] [bold]{kalshi.ticker}[/bold] → slug [cyan]{pair.slug}[/cyan]\n"
        )

    console.print("[bold green]Done.[/bold green]")
    return 0


def main() -> None:
    p = argparse.ArgumentParser(description="Build polymarket_kalshi_map.json interactively")
    p.add_argument(
        "--top",
        type=int,
        default=20,
        help="How many top-volume markets to review after strict crypto + junk filters (default 20)",
    )
    p.add_argument(
        "--full-scan",
        action="store_true",
        help=(
            "Paginate all open markets (no category/series) until the API cursor ends; "
            "then apply strict crypto filter. Slower but covers series not in the built-in list."
        ),
    )
    p.add_argument(
        "--max-pages",
        type=int,
        default=None,
        help=(
            "Optional safety cap: per-series pages (200 markets/page) in default mode, "
            "or total pages in --full-scan. Default: unlimited."
        ),
    )
    p.add_argument(
        "--map-path",
        type=Path,
        default=None,
        help=f"Output JSON path (default: {_default_map_path()})",
    )
    args = p.parse_args()
    if args.map_path is None:
        args.map_path = _default_map_path()

    raise SystemExit(asyncio.run(run_async(args)))


if __name__ == "__main__":
    main()
