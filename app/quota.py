import json
import random
from dataclasses import dataclass

from .catalog import ROUTES
from .db import all_rows, dump, now, one
from .keys import catalog_has

DAY = 86400
WINDOWS = {
    "rpm": ("minute", 60, "requests"), "rph": ("hour", 3600, "requests"),
    "rpd": ("day", DAY, "requests"), "rpw": ("week", 7 * DAY, "requests"),
    "tpm": ("minute", 60, "tokens"), "tph": ("hour", 3600, "tokens"),
    "tpd": ("day", DAY, "tokens"), "tpw": ("week", 7 * DAY, "tokens"),
    "tpmth": ("month", None, "tokens"), "ipd": ("day", DAY, "input_tokens"),
    "opd": ("day", DAY, "output_tokens"), "iph": ("hour", 3600, "input_tokens"),
    "oph": ("hour", 3600, "output_tokens"), "budget": ("month", None, "credits"),
}
RULE_FIELDS = set(WINDOWS) | {"parallel", "max_output", "input_rate", "output_rate", "day_offset", "rolling_day"}


def limits(spec, configured):
    combined = spec.copy()
    for name, value in configured.items():
        combined[name] = min(value, spec[name]) if name in spec else value
    return combined


def estimate(messages):
    size = 32
    for message in messages:
        size += 24
        content = message["content"]
        if isinstance(content, str):
            size += len(content.encode())
        else:
            for part in content:
                if part["type"] == "text":
                    size += len(part["text"].encode())
                else:
                    # Base64 byte length bounds admission conservatively where image metering is unknown.
                    size += len(part["image_url"]["url"])
    return size


def price(input_count, output_count, settings):
    rate = input_count * settings.get("input_rate", 0) + output_count * settings.get("output_rate", 0)
    return (rate + 999999) // 1000000


def start_for(name, period, settings, timestamp):
    from datetime import UTC, datetime
    offset = settings.get("day_offset", 0) * 60
    if name == "month":
        value = datetime.fromtimestamp(timestamp, UTC)
        return int(value.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp())
    if name in ("minute", "hour") or (name == "day" and settings.get("rolling_day")):
        return timestamp - period + 1
    if name == "week":
        offset -= 3 * DAY
    return ((timestamp - offset) // period) * period + offset


@dataclass
class Reservation:
    id: int
    route: object
    key: int
    group: str
    secret: str
    input: int
    output: int
    billing: dict
    scopes: list


def conditions(provider, group=None, route=None, key=None):
    query, args = "provider=?", [provider]
    for column, value in (("group_name", group), ("route", route), ("key_id", key)):
        if value is not None:
            query += " AND " + column + "=?"
            args.append(value)
    return query, args


async def fits(conn, scope, query, args, settings, amounts, timestamp):
    if settings.get("parallel"):
        active = await one(conn, f"SELECT count(*) FROM usage_records WHERE {query} AND active=1", args)
        if active[0] >= settings["parallel"]:
            return False
    checked = {}
    for field, (name, period, counter) in WINDOWS.items():
        if field not in settings:
            continue
        start = start_for(name, period, settings, timestamp)
        if (name, start) not in checked:
            totals = await one(
                conn, f"""SELECT count(*),coalesce(sum(input_tokens),0),coalesce(sum(output_tokens),0),
                          coalesce(sum(credits),0) FROM usage_records WHERE {query} AND created>=?""",
                (*args, start),
            )
            checked[name, start] = tuple(totals)
        reqs, ins, outs, cost = checked[name, start]
        current = {"requests": reqs, "tokens": ins + outs, "input_tokens": ins, "output_tokens": outs, "credits": cost}
        if current[counter] + amounts[counter] > settings[field]:
            return False
    return True


async def record_windows(conn, scopes, timestamp, request_delta, input_delta, output_delta, credit_delta):
    for scope, _, _, settings in scopes:
        periods = {("day", DAY), ("month", None)}
        for name, period, _ in WINDOWS.values():
            if name in ("minute", "hour"):
                periods.add((name, period))
        for name, period in periods:
            # Persistent operational counters use fixed buckets; rolling admission uses exact ledger times.
            start = timestamp // period * period if name in ("minute", "hour") else start_for(
                name, period, {**settings, "rolling_day": 0}, timestamp
            )
            await conn.execute(
                """INSERT INTO quota_windows VALUES(?,?,?,?,?,?,?)
                   ON CONFLICT(scope,window,start) DO UPDATE SET
                   requests=requests+excluded.requests, input_tokens=input_tokens+excluded.input_tokens,
                   output_tokens=output_tokens+excluded.output_tokens, credits=credits+excluded.credits""",
                (scope, name, start, request_delta, input_delta, output_delta, credit_delta),
            )


class Quotas:
    def __init__(self, db, cfg):
        self.db = db
        self.cfg = cfg

    async def reserve(self, request_id, model, messages, image, tried):
        timestamp = now()
        input_count = estimate(messages)
        async with self.db.connect(True) as conn:
            rows = await all_rows(
                conn, """SELECT r.*,p.rules AS provider_rules FROM model_routes r JOIN providers p ON p.id=r.provider
                         WHERE r.enabled=1 AND r.paused<=? AND p.cooldown<=? AND (?='Auto' OR r.model=?)
                         ORDER BY r.priority,r.failures,r.id""", (timestamp, timestamp, model, model),
            )
            for row in rows:
                route = ROUTES[row["id"]]
                if not route.verified or image and not route.input_image:
                    continue
                route_settings = json.loads(row["rules"])
                output = min(4096, route.output, route_settings.get("max_output", 4096))
                if not route.output_field:
                    output = route.output
                if not output or input_count + output > route.context:
                    continue
                # Paginate eligible credentials with a stable order inside the write transaction.
                offset = 0
                while True:
                    candidates = await all_rows(
                        conn, """SELECT k.*,g.rules AS group_rules,g.free_only,g.remaining FROM api_keys k
                                 JOIN quota_groups g ON g.provider=k.provider AND g.name=k.group_name
                                 WHERE k.provider=? AND k.status='enabled' AND k.checked=1 AND k.secret IS NOT NULL
                                   AND g.reviewed=1 AND g.cooldown<=? AND g.locked=0
                                 ORDER BY k.priority,k.used,k.id LIMIT 64 OFFSET ?""",
                        (route.provider, timestamp, offset),
                    )
                    if not candidates:
                        break
                    offset += len(candidates)
                    for key in candidates:
                        if (route.id, key["id"]) in tried or not catalog_has(key, route):
                            continue
                        group = key["group_name"]
                        group_settings = json.loads(key["group_rules"])
                        billing = {}
                        if route.pricing == "paid" or (route.pricing == "conditional" and not key["free_only"]):
                            if model == "Auto" or not self.cfg.allow_paid or not all(
                                group_settings.get(name) for name in ("budget", "input_rate", "output_rate")
                            ):
                                continue
                            billing = group_settings
                        if route.provider == "million" and key["remaining"] is None:
                            continue
                        if key["remaining"] is not None and input_count + output > key["remaining"]:
                            continue
                        # Provider/IP, provider model, account, account model and credential scopes.
                        provider = route.provider
                        model_rules = route.rules if route.quota_scope == "account_model" else {}
                        account_rules = route.rules if route.quota_scope == "account" else {}
                        scopes = [
                            (provider, *conditions(provider), json.loads(row["provider_rules"])),
                            (route.id, *conditions(provider, route=route.id), route_settings),
                            (dump([provider, group]), *conditions(provider, group), limits(account_rules, group_settings)),
                            (dump([route.id, group]), *conditions(provider, group, route.id), model_rules),
                            (f"k:{key['id']}", *conditions(provider, key=key["id"]), json.loads(key["rules"])),
                        ]
                        credits = price(input_count, output, billing)
                        amounts = {"requests": 1, "tokens": input_count + output, "input_tokens": input_count,
                                   "output_tokens": output, "credits": credits}
                        allowed = True
                        for scope, query, args, settings in scopes:
                            if not await fits(conn, scope, query, args, settings, amounts, timestamp):
                                allowed = False
                                break
                        if not allowed:
                            continue
                        cur = await conn.execute(
                            """INSERT INTO usage_records(request_id,route,provider,group_name,key_id,created,active,
                                                         input_tokens,output_tokens,credits) VALUES(?,?,?,?,?,?,1,?,?,?)""",
                            (request_id, route.id, provider, group, key["id"], timestamp, input_count, output, credits),
                        )
                        await record_windows(conn, scopes, timestamp, 1, input_count, output, credits)
                        if key["remaining"] is not None:
                            await conn.execute(
                                "UPDATE quota_groups SET remaining=remaining-? WHERE provider=? AND name=?",
                                (input_count + output, provider, group),
                            )
                        await conn.execute("UPDATE api_keys SET used=? WHERE id=?", (timestamp, key["id"]))
                        await conn.execute("UPDATE requests SET route=? WHERE id=?", (route.id, request_id))
                        return Reservation(cur.lastrowid, route, key["id"], group, key["secret"], input_count, output,
                                           billing, scopes)
        return None

    async def settle(self, reservation, usage, status=None, retry=0, remaining=None, success=False, scope=None):
        route = reservation.route
        group = (route.provider, reservation.group)
        async with self.db.connect(True) as conn:
            old = await one(conn, "SELECT * FROM usage_records WHERE id=? AND active=1", (reservation.id,))
            if not old:
                return
            input_count, output = old["input_tokens"], old["output_tokens"]
            estimated = 1
            if usage:
                counts = (usage.get("prompt_tokens"), usage.get("completion_tokens"), usage.get("total_tokens"))
                if all(type(value) is int and 0 <= value <= 1000000000 for value in counts[:2]):
                    input_count, output = counts[:2]
                    if type(counts[2]) is int and input_count + output < counts[2] <= 1000000000:
                        output = counts[2] - input_count
                    estimated = 0
            credits = price(input_count, output, reservation.billing)
            await conn.execute(
                """UPDATE usage_records SET active=0,input_tokens=?,output_tokens=?,credits=?,estimated=? WHERE id=?""",
                (input_count, output, credits, estimated, reservation.id),
            )
            await record_windows(conn, reservation.scopes, old["created"], 0, input_count - old["input_tokens"],
                                 output - old["output_tokens"], credits - old["credits"])
            reserved = old["input_tokens"] + old["output_tokens"]
            if not estimated:
                await conn.execute(
                    "UPDATE quota_groups SET remaining=max(0,remaining+?) WHERE provider=? AND name=? AND remaining IS NOT NULL",
                    (reserved - input_count - output, *group),
                )
            if remaining is not None:
                await conn.execute(
                    """UPDATE quota_groups SET remaining=CASE WHEN remaining IS NULL THEN ? ELSE min(remaining,?) END
                       WHERE provider=? AND name=?""",
                    (remaining, remaining, *group),
                )
            if success:
                await conn.execute("UPDATE model_routes SET failures=0,paused=0 WHERE id=?", (route.id,))
                await conn.execute("UPDATE api_keys SET error=NULL WHERE id=?", (reservation.key,))
            if status is not None:
                await conn.execute("UPDATE api_keys SET error=? WHERE id=?", (f"HTTP {status}", reservation.key))
            if status == 401:
                await conn.execute(
                    "UPDATE api_keys SET status='disabled',checked=0 WHERE id=? AND status='enabled'",
                    (reservation.key,),
                )
            if status in (402, 403):
                await conn.execute("UPDATE quota_groups SET locked=1 WHERE provider=? AND name=?", group)
            if status == 429:
                cooldown = now() + (retry or random.randint(60, 90))
                if scope == "ip":
                    await conn.execute("UPDATE providers SET cooldown=max(cooldown,?) WHERE id=?", (cooldown, group[0]))
                else:
                    await conn.execute(
                        "UPDATE quota_groups SET cooldown=max(cooldown,?) WHERE provider=? AND name=?",
                        (cooldown, *group),
                    )
            if status and status >= 500:
                row = await one(conn, "SELECT failures FROM model_routes WHERE id=?", (route.id,))
                failures = row[0] + 1
                paused = now() + min(900, 45 * failures) if failures >= 2 else 0
                await conn.execute(
                    "UPDATE model_routes SET failures=?,paused=max(paused,?) WHERE id=?", (failures, paused, route.id)
                )
            return {"input_tokens": input_count, "output_tokens": output, "estimated": bool(estimated)}
