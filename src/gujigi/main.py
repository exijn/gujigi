import argparse
import asyncio
import json
import logging
import os
from pathlib import Path

from .collection import Summary, collect_once
from .collectors import GreenhouseCollector, LeverCollector, WorkableCollector
from .config import Settings
from .database import POLICY_DOCS, Store
from .models import Job


class FixtureCollector:
    name = "fixture"

    def __init__(self, path):
        self.path = path
        self.errors = []

    async def collect(self):
        data = json.loads(Path(self.path).read_text(encoding="utf-8"))
        postings = [Job.model_validate(row) for row in data]
        for posting in postings:
            posting.source = "fixture"
            posting.identity_key = None
        return postings


async def run(argv=None):
    parser = argparse.ArgumentParser(description="Gujigi recruitment collection")
    parser.add_argument(
        "command",
        choices=[
            "collect",
            "backfill",
            "bot",
            "backup",
            "preflight",
            "reevaluate-candidates",
            "reconcile-candidate-status",
        ],
    )
    parser.add_argument("--database", default=os.getenv("DATABASE_PATH", "data/gujigi.db"))
    parser.add_argument("--target")
    parser.add_argument("--fixture")
    parser.add_argument("--board", action="append", default=[])
    parser.add_argument("--lever", action="append", default=[])
    parser.add_argument("--workable", action="append", default=[])
    args = parser.parse_args(argv)
    if args.command == "preflight":
        from .preflight import check_discord

        result = await check_discord(Settings())
        print(json.dumps(result))
        return result
    if args.command == "bot":
        from .bot import make_bot

        bot = make_bot()
        token = Settings().discord_bot_token
        await bot.start(token.get_secret_value())
        return None
    if args.command == "backup":
        if not args.target or not Path(args.database).is_file():
            parser.error("backup requires an existing --database and --target")
        target = Path(args.target)
        if target.exists():
            parser.error("backup target already exists")
        await Store(args.database).backup(target)
        print(str(target))
        return target
    if args.command == "reevaluate-candidates":
        from .ai_candidates import ReevaluationCollector

        store = Store(args.database)
        await store.initialize()
        rows = await store.pending_candidates(limit=2000)
        summary = await collect_once(store, [ReevaluationCollector(rows, store)])
        print(json.dumps(summary.__dict__, ensure_ascii=False))
        return summary
    if args.command == "reconcile-candidate-status":
        store = Store(args.database)
        await store.initialize()
        corrected = await store.reconcile_candidate_delivery_status()
        print(json.dumps({"corrected": corrected}))
        return corrected
    store = Store(args.database)
    await store.initialize()
    boards = {}
    for item in args.board or os.getenv("GREENHOUSE_BOARDS", "").split(","):
        if "=" in item:
            company, token = item.split("=", 1)
            boards[company.strip()] = token.strip()
    lever_sites = {}
    for item in args.lever or os.getenv("LEVER_SITES", "").split(","):
        if "=" in item:
            company, site = item.split("=", 1)
            lever_sites[company.strip()] = site.strip()
    workable_accounts = {}
    for item in args.workable or os.getenv("WORKABLE_ACCOUNTS", "").split(","):
        if "=" in item:
            company, account = item.split("=", 1)
            workable_accounts[company.strip()] = account.strip()
    if args.command == "backfill":
        for kind, configured in (
            ("greenhouse", boards),
            ("lever", lever_sites),
            ("workable", workable_accounts),
        ):
            if configured:
                await store.register_source(kind, POLICY_DOCS[kind])
        enabled_kinds = {name for name, _, enabled in await store.source_rows() if enabled}
        for kind, configured in (
            ("greenhouse", boards),
            ("lever", lever_sites),
            ("workable", workable_accounts),
        ):
            for company, token in configured.items():
                await store.register_configured_board(kind, token, POLICY_DOCS[kind], company)
        plans = []
        board_labels = await store.board_labels()
        for name, token, enabled in await store.board_rows():
            if not enabled or name.split(":", 1)[0] not in enabled_kinds:
                continue
            if name.startswith("greenhouse:"):
                company = board_labels.get(name, token)
                plans.append((name, GreenhouseCollector({company: token})))
            elif name.startswith("lever:"):
                company = board_labels.get(name, token)
                plans.append((name, LeverCollector({company: token})))
            elif name.startswith("workable:"):
                company = board_labels.get(name, token)
                plans.append((name, WorkableCollector({company: token})))
        results = {}
        for name, collector in dict(plans).items():
            if await store.backfill_done(name):
                results[name] = "ALREADY_COMPLETE"
                continue
            result = await collect_once(store, [collector])
            results[name] = result.__dict__
            if not result.failures:
                await store.mark_backfill_done(
                    name, json.dumps(result.__dict__, ensure_ascii=False)
                )
        settings = Settings()
        if settings.codex_enabled and settings.codex_spool.is_dir() and not args.fixture:
            from .bot import GujigiBot

            ai_bot = GujigiBot(
                store, {}, settings.owner_user_id or 0, None, codex_spool=settings.codex_spool
            )
            ai_summary = Summary(
                created=sum(
                    value.get("created", 0) for value in results.values() if isinstance(value, dict)
                ),
                failures=sum(
                    value.get("failures", 0)
                    for value in results.values()
                    if isinstance(value, dict)
                ),
            )
            try:
                await ai_bot._ai_passes(ai_summary, [], trigger="backfill")
            finally:
                await ai_bot.close()
            results["codex"] = ai_summary.__dict__
        print(json.dumps(results, ensure_ascii=False))
        return results
    for kind, configured in (
        ("greenhouse", boards),
        ("lever", lever_sites),
        ("workable", workable_accounts),
    ):
        if configured:
            await store.register_source(kind, POLICY_DOCS[kind])
        for company, token in configured.items():
            await store.register_configured_board(kind, token, POLICY_DOCS[kind], company)
    enabled_kinds = {name for name, _, enabled in await store.source_rows() if enabled}
    enabled_boards = {name for name, _, enabled in await store.board_rows() if enabled}
    permitted = []
    if args.fixture:
        permitted.append(FixtureCollector(args.fixture))
    for kind, configured, collector_type in (
        ("greenhouse", boards, GreenhouseCollector),
        ("lever", lever_sites, LeverCollector),
        ("workable", workable_accounts, WorkableCollector),
    ):
        accounts = {
            company: token
            for company, token in configured.items()
            if kind in enabled_kinds and f"{kind}:{token}" in enabled_boards
        }
        if accounts:
            permitted.append(collector_type(accounts))
    summary = await collect_once(store, permitted)
    settings = Settings()
    if settings.codex_enabled and settings.codex_spool.is_dir() and not args.fixture:
        from .bot import GujigiBot

        ai_bot = GujigiBot(
            store, {}, settings.owner_user_id or 0, None, codex_spool=settings.codex_spool
        )
        try:
            await ai_bot._ai_passes(summary, permitted, trigger="manual")
        finally:
            await ai_bot.close()
    print(json.dumps(summary.__dict__, ensure_ascii=False))
    return summary


def main():
    level = os.getenv("LOG_LEVEL", "INFO").upper()
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    asyncio.run(run())


if __name__ == "__main__":
    main()
