import asyncio
import datetime
from collections.abc import Callable
from typing import Any

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from mcp.types import ToolAnnotations

from . import (
    __version__,
    day_completion,
    diary,
    exercise,
    food_logging,
    food_search,
    meals,
    measurements,
    mfp_client,
    notes,
    refresh,
    steps,
    sync,
    water,
)
from .food_ranking import MacroTargets
from .store import Store, trend_column


class _Server(MCPServer):
    # mcp 2.x reports any exception that isn't a ToolError as a bare "Error
    # executing tool", but ours are written for the model to act on (see
    # no_matching_entry) and never carry cookies or tokens.
    async def call_tool(
        self, name: str, arguments: dict[str, Any], context: Context | None = None
    ) -> Any:
        try:
            return await super().call_tool(name, arguments, context)
        except UnexpectedToolError as exc:
            if exc.__cause__ is None:
                raise
            raise ToolError(f"Error executing tool {name}: {exc.__cause__}") from exc


SERVER_NAME = "myfitnesspal"

mcp = _Server(SERVER_NAME, version=__version__)

_tool_registrations: list[tuple[Callable[..., Any], dict[str, Any]]] = []


def tool(**options: Any) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def register(fn: Callable[..., Any]) -> Callable[..., Any]:
        _tool_registrations.append((fn, options))
        return mcp.tool(**options)(fn)

    return register


def create_server(**server_options: Any) -> _Server:
    """Builds another server with the same tools, for options such as OAuth that
    only the HTTP transport uses; stdio keeps the module-level ``mcp``."""
    server = _Server(SERVER_NAME, version=__version__, **server_options)
    for fn, options in _tool_registrations:
        server.tool(**options)(fn)
    return server


READS_MFP = ToolAnnotations(readOnlyHint=True, openWorldHint=True)
READS_LOCAL = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
ADDS_TO_MFP = ToolAnnotations(
    readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True
)
SETS_IN_MFP = ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True
)
CHANGES_MFP = ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True
)
SETS_LOCAL = ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False
)

_store: Store | None = None


def get_store() -> Store:
    global _store
    if _store is None:
        _store = Store()
    return _store


def parse_day(value: str | None) -> datetime.date:
    if value is None:
        return datetime.date.today()
    return datetime.date.fromisoformat(value)


def parse_range(
    start: str | None, end: str | None, span_days: int = 30
) -> tuple[datetime.date, datetime.date]:
    end_day = parse_day(end)
    if start is None:
        start_day = end_day - datetime.timedelta(days=span_days)
    else:
        start_day = parse_day(start)
    if start_day > end_day:
        raise ValueError("start must be on or before end")
    return start_day, end_day


async def run_with_refresh(ctx: Context, op: Callable[[], Any]) -> Any:
    try:
        result = await asyncio.to_thread(op)
    except Exception as exc:
        if not mfp_client.is_auth_error(exc):
            raise
        await ctx.info(
            "MyFitnessPal rejected the session — refreshing credentials and retrying."
        )
        try:
            await asyncio.to_thread(refresh.refresh_session)
            result = await asyncio.to_thread(op)
        except Exception as retry_exc:
            await ctx.info("Session refresh failed.")
            message = mfp_client.RECONNECT_HINT
            if str(retry_exc) != mfp_client.RECONNECT_HINT:
                message = f"{message} (retry after refresh failed: {retry_exc})"
            raise RuntimeError(message) from retry_exc
        await ctx.info("Session refreshed; the retried call succeeded.")
    await asyncio.to_thread(mfp_client.persist_cached_session)
    return result


async def with_session(ctx: Context, op: Callable[[Store, Any], Any]) -> Any:
    """Resolves the client inside the retried call so a refreshed session is
    picked up."""
    return await run_with_refresh(ctx, lambda: op(get_store(), mfp_client.get_client()))


async def refresh_after_write(ctx: Context, day: datetime.date) -> dict:
    def refresh_op(store, client):
        sync.refresh_day(store, client, day)

    try:
        await with_session(ctx, refresh_op)
    except Exception as exc:
        return {
            "refresh_warning": (
                f"the diary change was saved, but refreshing the local copy of "
                f"{day.isoformat()} failed ({exc}); don't repeat the change"
            )
        }
    return {}


async def add_with_session(ctx: Context, op: Callable[[Store, Any], Any]) -> dict:
    try:
        return await with_session(ctx, op)
    except food_logging.UnconfirmedAdd as exc:
        await refresh_after_write(ctx, exc.day)
        raise


@tool(title="Get day summary", annotations=READS_MFP)
async def fitness_get_day(date: str | None = None, ctx: Context = None) -> dict:
    """Nutrition summary, diary entries, the MyFitnessPal daily note, and the
    local feel note for a day.

    `goals` are the day's MyFitnessPal targets (calories, protein, carbs, fat)
    and `remaining` is goal minus what is logged (negative: over the goal);
    null where MyFitnessPal has no goal.

    date: YYYY-MM-DD (default: today).
    """
    day = parse_day(date)

    def op(store, client):
        sync.poll(store, client)
        sync.refresh_day(store, client, day)
        return store.day_record(day.isoformat())

    return await with_session(ctx, op)


@tool(title="Search foods", annotations=READS_MFP)
async def fitness_search_food(
    query: str, limit: int = 5, with_macros: bool = True, ctx: Context = None
) -> dict:
    """Search MyFitnessPal's food database and return candidate matches.

    Each candidate has name, brand, calories, macros, serving, and the
    food_id + weight_id to pass to fitness_log_food to log exactly that item.
    """

    def op(store, client):
        return {
            "query": query,
            "results": food_search.search_food(client, query, limit, with_macros),
        }

    return await with_session(ctx, op)


@tool(title="Draft food entry", annotations=READS_MFP)
async def fitness_draft_food(
    query: str,
    quantity: float = 1.0,
    meal: str = food_logging.DEFAULT_MEAL,
    date: str | None = None,
    min_calories: float | None = None,
    max_calories: float | None = None,
    min_protein: float | None = None,
    max_protein: float | None = None,
    min_carbs: float | None = None,
    max_carbs: float | None = None,
    min_fat: float | None = None,
    max_fat: float | None = None,
    limit: int = 10,
    ctx: Context = None,
) -> dict:
    """Draft a food entry: numbered options to choose from before logging.

    Each option lists every serving size with its calories/protein/carbs/fat
    for the whole entry (serving × quantity) and a suggested_serving. The
    min_/max_ targets (grams; calories in kcal) also apply to the whole
    entry: options that fit come first, near misses follow, flagged
    fits_targets=false. A food you've confirmed before for this query is
    pinned to the top. The order is fixed once drafted.

    Log a choice with fitness_log_food(draft_id=..., option=N, serving=M);
    call this again with different targets to refine. Drafts last 24 hours.
    date: YYYY-MM-DD (default: today).
    """
    day = parse_day(date)
    targets = MacroTargets(
        min_calories=min_calories,
        max_calories=max_calories,
        min_protein=min_protein,
        max_protein=max_protein,
        min_carbs=min_carbs,
        max_carbs=max_carbs,
        min_fat=min_fat,
        max_fat=max_fat,
    )

    def op(store, client):
        return food_logging.draft_food(
            client,
            store,
            query,
            day,
            meal=meal,
            quantity=quantity,
            targets=targets,
            limit=limit,
        )

    return await with_session(ctx, op)


@tool(title="Log food", annotations=ADDS_TO_MFP)
async def fitness_log_food(
    query: str | None = None,
    meal: str | None = None,
    quantity: float | None = None,
    date: str | None = None,
    draft_id: str | None = None,
    option: int | None = None,
    serving: int | None = None,
    pin: bool = True,
    food_id: str | None = None,
    weight_id: str | None = None,
    ctx: Context = None,
) -> dict:
    """Log a food to the real MyFitnessPal diary.

    Preferred: pick from a fitness_draft_food draft with draft_id + option
    (+ serving, default the option's suggested_serving). meal, quantity, and
    date default to the draft's. pin=True remembers the choice so logging
    the same query later reuses this food and serving.

    With only `query`: logs a pinned food, or the single exact-name match;
    otherwise nothing is logged and a draft is returned (needs_choice=true)
    to pick from. With food_id + weight_id (from fitness_search_food): logs
    exactly that item, `query` being its display name.

    A logged result lists `added_entries` (meal, name): what MyFitnessPal
    actually put in the diary. MyFitnessPal accepts any food_id, so if the
    names are not the food you meant, delete them. An error saying no entry
    was added means nothing was logged. An error saying the diary could not
    be read back means the food may be logged: check with fitness_get_day
    before logging it again.

    meal: breakfast|lunch|dinner|snacks (default breakfast) or any meal name
    on the account. quantity: number of servings (default 1).
    date: YYYY-MM-DD (default today).
    """
    explicit_day = parse_day(date) if date else None
    day = explicit_day or parse_day(None)
    chosen_meal = meal or food_logging.DEFAULT_MEAL
    chosen_quantity = 1.0 if quantity is None else quantity

    def op(store, client):
        if draft_id is not None:
            if option is None:
                raise ValueError("option is required with draft_id")
            return food_logging.log_from_draft(
                client,
                store,
                draft_id,
                option,
                serving=serving,
                quantity=quantity,
                meal=meal,
                day=explicit_day,
                pin=pin,
            )
        if food_id is not None and weight_id is not None:
            food = {
                "food_id": food_id,
                "weight_id": weight_id,
                "name": query or food_id,
            }
            logged = food_logging.log_exact(
                client, food, day, chosen_meal, quantity=chosen_quantity
            )
            return {**logged, "source": "ids"}
        if query:
            return food_logging.log_by_query(
                client, store, query, day, meal=chosen_meal, quantity=chosen_quantity
            )
        raise ValueError("pass draft_id + option, food_id + weight_id, or query")

    result = await add_with_session(ctx, op)
    if not result.get("logged"):
        return {"ok": True, **result}
    refresh_warning = await refresh_after_write(
        ctx, datetime.date.fromisoformat(result["date"])
    )
    return {
        "ok": True,
        **result,
        **refresh_warning,
        "day": get_store().day_record(result["date"]),
    }


@tool(title="List saved meals", annotations=READS_MFP)
async def fitness_list_meals(ctx: Context = None) -> dict:
    """List the user's saved MyFitnessPal meals ("My Meals"): each has a name,
    food_id, and weight_id. Log one with fitness_log_meal."""

    def op(store, client):
        return {"meals": meals.saved_meals(client)}

    return await with_session(ctx, op)


@tool(title="Get saved meal", annotations=READS_MFP)
async def fitness_get_meal(name: str, ctx: Context = None) -> dict:
    """What one of the user's saved MyFitnessPal meals ("My Meals") contains:
    use it for a shopping list or a saved meal's macros. Nothing is logged.

    name: the saved meal's name, matched ignoring case and spacing; an exact
    name wins, otherwise it must match exactly one saved meal partially. If it
    matches none or several, the error lists the saved meals. If unsure of the
    name, call fitness_list_meals first.

    Returns the meal's name and meal_id (the food_id fitness_list_meals shows),
    `ingredients` with each food's text as MyFitnessPal shows it, quantity and
    serving included (e.g. "oeuf - Gros Oeuf, 4 oeuf"), and its calories,
    protein, carbs, fat (g), sodium (mg), and sugar (g), and `totals`, their
    sums rounded to 0.1. Reads up to the first 100 saved meals, which covers
    normal use.
    """

    def op(store, client):
        return meals.meal_ingredients(client, name)

    return await with_session(ctx, op)


@tool(title="Log saved meal", annotations=ADDS_TO_MFP)
async def fitness_log_meal(
    name: str, meal: str = "lunch", date: str | None = None, ctx: Context = None
) -> dict:
    """Add one of the user's saved MyFitnessPal meals ("My Meals") to the
    diary. MyFitnessPal adds every food the saved meal contains.

    Use this instead of fitness_log_food when the user names one of their
    saved meals. If unsure of the name, or whether it is a saved meal, call
    fitness_list_meals first.

    name: the saved meal's name, matched ignoring case and spacing; an exact
    name wins, otherwise it must match exactly one saved meal partially. If it
    matches none or several, nothing is logged and the error lists the saved
    meals. meal: breakfast|lunch|dinner|snacks (default lunch) or any meal
    name on the account. date: YYYY-MM-DD (default today).

    A logged result lists `added_entries` (meal, name): the foods
    MyFitnessPal actually put in the diary. An error saying no entry was
    added means nothing was logged. An error saying the diary could not be
    read back means the meal may be logged: check with fitness_get_day before
    logging it again.
    """
    day = parse_day(date)

    def op(store, client):
        return meals.log_saved_meal(client, day, name, meal)

    result = await add_with_session(ctx, op)
    refresh_warning = await refresh_after_write(ctx, day)
    return {
        "ok": True,
        **result,
        **refresh_warning,
        "day": get_store().day_record(result["date"]),
    }


@tool(title="List remembered foods", annotations=READS_LOCAL)
def fitness_list_food_pins() -> dict:
    """List remembered food choices (query → food and serving) that
    fitness_log_food reuses. Stored locally only."""
    return {"pins": get_store().pins()}


@tool(title="Forget remembered food", annotations=SETS_LOCAL)
def fitness_clear_food_pin(query: str | None = None, clear_all: bool = False) -> dict:
    """Forget a remembered food choice for `query`, or every choice with
    clear_all=True, so the next log of that query drafts options again."""
    store = get_store()
    if clear_all:
        return {"cleared": store.clear_pins()}
    if not query:
        raise ValueError("pass query, or clear_all=True")
    return {"cleared": int(store.clear_pin(query))}


@tool(title="Delete food entry", annotations=CHANGES_MFP)
async def fitness_delete_food(
    query: str, meal: str | None = None, date: str | None = None, ctx: Context = None
) -> dict:
    """Remove a food from the MyFitnessPal diary by name match.

    query: text matched against logged entry names (e.g. "banana"). If this
    matches nothing, the error lists what's actually logged that day/meal — use
    that to retry with a better query. If it matches more than one entry (and
    none is an exact name match), the error lists the candidates; narrow `query`
    to pick one. Identical duplicates (same name, including its quantity, in
    the same meal) are interchangeable, so one of them is removed; call again
    to remove another.
    meal: optional breakfast|lunch|dinner|snacks or any meal name on the
    account, to disambiguate duplicates. date: YYYY-MM-DD (default: today).
    """
    day = parse_day(date)

    def op(store, client):
        return diary.delete_food(client, day, query, meal)

    result = await with_session(ctx, op)
    return {"ok": True, **result, **await refresh_after_write(ctx, day)}


@tool(title="Replace food entry", annotations=CHANGES_MFP)
async def fitness_modify_food(
    query: str,
    new_query: str | None = None,
    meal: str = food_logging.DEFAULT_MEAL,
    quantity: float | None = None,
    date: str | None = None,
    draft_id: str | None = None,
    option: int | None = None,
    serving: int | None = None,
    ctx: Context = None,
) -> dict:
    """Replace a MyFitnessPal diary entry: deletes the match, then adds a food.

    query: the existing entry to replace (name match) within `meal`. If this
    matches nothing, the error lists what's actually logged that day/meal — use
    that to retry with a better query. If it matches more than one entry (and
    none is an exact name match), the error lists the candidates; narrow `query`
    to pick one. Of several identical duplicates, one is replaced.
    new_query: the food to add instead; omit to re-add `query` (e.g. to change
    quantity). The replacement is chosen like fitness_log_food's: a pinned
    food or a single exact-name match is used directly; otherwise nothing is
    changed and a draft comes back (needs_choice=true) — call again with the
    same query plus draft_id + option (and optionally serving).
    meal: breakfast|lunch|dinner|snacks or any meal name on the account,
    used for both the delete and the add. quantity: servings (default 1, or
    the draft's). date: YYYY-MM-DD (default: today).
    """
    day = parse_day(date)

    def op(store, client):
        return food_logging.modify_food(
            client,
            store,
            day,
            meal,
            query=query,
            new_query=new_query,
            quantity=quantity,
            draft_id=draft_id,
            option=option,
            serving=serving,
        )

    result = await add_with_session(ctx, op)
    if result.get("needs_choice"):
        return {"ok": True, **result}
    return {"ok": True, **result, **await refresh_after_write(ctx, day)}


@tool(title="Complete diary day", annotations=SETS_IN_MFP)
async def fitness_complete_day(
    complete: bool | None = None, date: str | None = None, ctx: Context = None
) -> dict:
    """Report whether a MyFitnessPal diary day is marked complete, or mark it
    complete (the Food tab's "Complete This Entry") or reopen it.

    complete: omit (default) to only report the state; true to mark the day
    complete; false to reopen it ("Make Additional Entries").
    date: YYYY-MM-DD (default: today). `complete` is null when the diary page
    has no completion section. On a complete day, `message` is MyFitnessPal's
    text under the button: its five-week weight projection, or a warning that
    the day is under the calorie minimum; otherwise it is null.
    """
    day = parse_day(date)

    def op(store, client):
        if complete is None:
            return day_completion.day_state(client, day)
        return day_completion.set_day_complete(client, day, complete)

    return {"ok": True, **await with_session(ctx, op)}


@tool(title="Log weight", annotations=SETS_IN_MFP)
async def fitness_log_weight(
    weight: float, date: str | None = None, ctx: Context = None
) -> dict:
    """Log a weight measurement to MyFitnessPal.

    weight: in the account's weight unit, as set in the MyFitnessPal profile
    (unit_preferences.weight, e.g. kg); the result's `unit` names it. Pass the
    number the user gives, never converted.
    The weigh-in is read back from MyFitnessPal after saving (`verified`); if
    the date doesn't show the value this raises: never report it as saved then.
    Logging again for the same date replaces that day's weigh-in.
    date: YYYY-MM-DD (default: today).
    """
    day = parse_day(date)

    def op(store, client):
        result = measurements.set_weight(client, day, weight)
        store.upsert_nutrition(day.isoformat(), weight=result["weight"])
        return {"ok": True, **result}

    return await with_session(ctx, op)


@tool(title="Delete weigh-in", annotations=CHANGES_MFP)
async def fitness_delete_weight(entry_id: str, date: str, ctx: Context = None) -> dict:
    """Delete one weigh-in from MyFitnessPal. Only when the user asks to
    delete a weigh-in; to correct a value, fitness_log_weight replaces it.

    entry_id: the weigh-in's `id` from fitness_get_weight_entries.
    date: YYYY-MM-DD, the weigh-in's date; the id must belong to it.
    Returns the weight MyFitnessPal shows for that date afterwards (null when
    none is left).
    """
    day = parse_day(date)

    def op(store, client):
        entries = measurements.weight_entries(client, day, day)["entries"]
        if not any(str(entry.get("id")) == str(entry_id) for entry in entries):
            raise ValueError(
                f"No weigh-in {entry_id} on {day.isoformat()}: call "
                "fitness_get_weight_entries for that date to get its id."
            )
        measurements.delete_weight(client, entry_id)
        remaining = measurements.weight_history(client, day, day).get(day)
        store.upsert_nutrition(day.isoformat(), weight=remaining)
        return {
            "ok": True,
            "deleted": str(entry_id),
            "day": day.isoformat(),
            "weight_now": remaining,
        }

    return await with_session(ctx, op)


@tool(title="List raw weigh-ins", annotations=READS_MFP)
async def fitness_get_weight_entries(
    start: str | None = None, end: str | None = None, ctx: Context = None
) -> dict:
    """List the weigh-ins exactly as MyFitnessPal returns them, to check a
    weight that looks wrong: every item for each date (duplicates included,
    e.g. a corrected weigh-in next to the old one), its own `unit`, the query
    it came from, its value in the account's unit, and `kept_for_date` (the
    one fitness_get_day and fitness_get_trends use). Read-only.

    start/end: YYYY-MM-DD (default: the 14 days ending today).
    """
    end_day = parse_day(end)
    start_day = parse_day(start) if start else end_day - datetime.timedelta(days=13)

    def op(store, client):
        return measurements.weight_entries(client, start_day, end_day)

    return await with_session(ctx, op)


@tool(title="Log water", annotations=CHANGES_MFP)
async def fitness_log_water(
    amount: float,
    unit: str = "cup",
    replace: bool = False,
    date: str | None = None,
    ctx: Context = None,
) -> dict:
    """Log water to the real MyFitnessPal water tracker.

    amount: quantity to add to the day's total. unit: cup | fl_oz | ml | l
    (common spellings like "cups", "oz", "fl oz", "milliliters", "litres" are
    accepted). replace: set the day's total to `amount` instead of adding —
    use it to correct a mislogged total (amount=0 clears the day).
    Returns previous_ml; to undo a mistake, call again with
    amount=previous_ml, unit="ml", replace=True.
    date: YYYY-MM-DD (default: today).
    """
    day = parse_day(date)

    def op(store, client):
        result = water.log_water(client, day, amount, unit, replace=replace)
        store.upsert_nutrition(day.isoformat(), water_ml=result["water_ml"])
        return {"ok": True, **result}

    return await with_session(ctx, op)


@tool(title="Get exercise diary", annotations=READS_MFP)
async def fitness_get_exercise(date: str | None = None, ctx: Context = None) -> dict:
    """Read the MyFitnessPal exercise diary (cardio + strength) for a day.

    date: YYYY-MM-DD (default: today).
    """
    day = parse_day(date)

    def op(store, client):
        return exercise.get_exercise(client, day)

    return await with_session(ctx, op)


@tool(title="List exercise entries", annotations=READS_MFP)
async def fitness_get_exercise_entries(
    date: str | None = None, ctx: Context = None
) -> dict:
    """List a day's cardio and strength exercise-diary entries.

    Each entry has its section, name, and that section's columns (cardio:
    minutes, calories_burned; strength: sets, reps_set, weight_set). entry_id
    is informational only — fitness_delete_exercise deletes by name match.
    date: YYYY-MM-DD (default: today).
    """
    day = parse_day(date)

    def op(store, client):
        doc, _ = exercise.exercise_page(client, day)
        return {"day": day.isoformat(), "entries": exercise.exercise_entries(doc)}

    return await with_session(ctx, op)


@tool(title="Get daily steps", annotations=READS_MFP)
async def fitness_get_steps(
    date: str | None = None,
    start: str | None = None,
    end: str | None = None,
    ctx: Context = None,
) -> dict:
    """Read the daily step count that the phone syncs to MyFitnessPal (e.g.
    from Health Connect). Use this to track a daily step goal such as 10,000
    steps. These are NOT the "Walking" sessions in the exercise diary — use
    fitness_get_exercise for those.

    date: YYYY-MM-DD for one day (default: today). Returns {date, steps}.
    start / end: YYYY-MM-DD for a range of at most 31 days, inclusive (end
    defaults to today; start defaults to 6 days before end). Returns {start,
    end, days: [{date, steps}]}. Don't combine date with start/end.
    steps is null for a day with no synced step count — not an error.
    """
    if date is not None and (start is not None or end is not None):
        raise ValueError("pass either date, or start/end for a range, not both")
    if start is None and end is None:
        day = parse_day(date)

        def op(store, client):
            return {"date": day.isoformat(), "steps": steps.daily_steps(client, day)}

        return await with_session(ctx, op)

    start_day, end_day = parse_range(start, end, span_days=6)

    def range_op(store, client):
        return {
            "start": start_day.isoformat(),
            "end": end_day.isoformat(),
            "days": steps.steps_range(client, start_day, end_day),
        }

    return await with_session(ctx, range_op)


@tool(title="Delete exercise entry", annotations=CHANGES_MFP)
async def fitness_delete_exercise(
    query: str,
    date: str | None = None,
    all_matches: bool = False,
    ctx: Context = None,
) -> dict:
    """Remove exercise-diary entries by name match (case-insensitive).

    query: text matched against logged exercise names. By default deletes
    exactly one entry, like fitness_delete_food: an exact name match wins;
    otherwise several matches raise an error listing the candidates, and no
    match raises an error listing what's actually logged. Of several identical
    rows (same name and columns), one is removed.
    all_matches: delete every entry whose name contains `query` — for
    cleaning up syncs that log one workout as several same-named rows
    (e.g. Garmin's "Aerobics, general"). Check fitness_get_exercise_entries
    first; a short query can match many entries.
    date: YYYY-MM-DD (default: today).
    """
    day = parse_day(date)

    def op(store, client):
        return exercise.delete_exercise(client, day, query, all_matches=all_matches)

    return await with_session(ctx, op)


@tool(title="Get daily note", annotations=READS_MFP)
async def fitness_get_note(date: str | None = None, ctx: Context = None) -> dict:
    """Read the MyFitnessPal daily diary note (the free-text 'Notes' box at the
    bottom of the day) straight from your account.

    date: YYYY-MM-DD (default: today).
    """
    day = parse_day(date)

    def op(store, client):
        body = notes.get_note(client, day)
        store.set_note(day.isoformat(), body)
        return {"day": day.isoformat(), "note": body}

    return await with_session(ctx, op)


@tool(title="Write daily note", annotations=CHANGES_MFP)
async def fitness_log_note(
    text: str, date: str | None = None, append: bool = False, ctx: Context = None
) -> dict:
    """Write the MyFitnessPal daily diary note (the free-text 'Notes' box at the
    bottom of the day). This is your real MFP note, synced to your account —
    distinct from the local-only fitness_log_feel.

    text: the note body. append: add to the existing note on a new line instead
    of replacing it. date: YYYY-MM-DD (default: today).
    """
    day = parse_day(date)

    def op(store, client):
        result = notes.push_note(client, day, text, append=append)
        store.set_note(day.isoformat(), result["note"])
        return {"ok": True, **result}

    return await with_session(ctx, op)


@tool(title="Save feel note", annotations=SETS_LOCAL)
def fitness_log_feel(
    note: str | None = None, rating: int | None = None, date: str | None = None
) -> dict:
    """Save a 'how I feel today' note. Stored locally only — never sent to
    MyFitnessPal.

    rating: optional 1-5. date: YYYY-MM-DD (default: today).
    """
    day = parse_day(date)
    return get_store().set_feel(day.isoformat(), note, rating)


@tool(title="Get metric trend", annotations=READS_MFP)
async def fitness_get_trends(
    metric: str, start: str | None = None, end: str | None = None, ctx: Context = None
) -> dict:
    """A single metric over a date range, for charts/analysis.

    metric: weight | calories_in | protein | carbs | fat.
    start/end: YYYY-MM-DD (default: last 30 days).
    Returns {metric, points: [{day, value}, ...]} with nulls omitted.
    """
    trend_column(metric)
    start_day, end_day = parse_range(start, end)

    def op(store, client):
        sync.poll(store, client)
        return {
            "metric": metric,
            "points": store.trend(metric, start_day.isoformat(), end_day.isoformat()),
        }

    return await with_session(ctx, op)


@tool(title="Export date range", annotations=READS_MFP)
async def fitness_bulk_export(
    start: str | None = None,
    end: str | None = None,
    sync_first: bool = False,
    ctx: Context = None,
) -> dict:
    """Export a whole date range at once for analysis: per-day nutrition
    totals, goals and remaining, food entries with macros, the MyFitnessPal
    daily note, and local feel notes. Read-only.

    start/end: YYYY-MM-DD (default: last 30 days ending today).
    sync_first: re-read every day of the range from MyFitnessPal before
    exporting, cached or not, weigh-ins included (one request per day), so a
    change made in the app shows up. Off by default so large historical
    exports stay fast on cached data.
    """
    start_day, end_day = parse_range(start, end)

    def op():
        store = get_store()
        if sync_first:
            last_day = min(end_day, datetime.date.today())
            if start_day <= last_day:
                sync.refresh_range(store, mfp_client.get_client(), start_day, last_day)
        days = store.export_range(start_day.isoformat(), end_day.isoformat())
        return {
            "start": start_day.isoformat(),
            "end": end_day.isoformat(),
            "count": len(days),
            "days": days,
        }

    return await run_with_refresh(ctx, op)
