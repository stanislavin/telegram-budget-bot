import logging
import re
import time
import asyncio
from asyncio import CancelledError
import os
import subprocess
import requests
from datetime import datetime
from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    KeyboardButton,
    BotCommand,
    WebAppInfo,
)
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    filters,
    ContextTypes,
    CallbackQueryHandler,
)

from util.config import (
    TELEGRAM_BOT_TOKEN,
    get_llm_prompt,
    LOCAL_LLM_MODEL,
    OPENROUTER_LLM_VERSION,
    OPENROUTER_FALLBACK_MODELS,
    SERVICE_URL,
    GIT_COMMIT_SHORT,
    GITHUB_REPO,
    APK_RELEASE_TAG,
)
from util.openrouter import process_with_openrouter
from util.postgres import (
    save_to_postgres,
    delete_last_expense_pg,
    get_daily_stats_pg,
    get_daily_summary_pg,
    get_recent_expenses_pg,
    upsert_chat_id,
    get_all_chat_ids,
    get_last_deployed_commit,
    set_last_deployed_commit,
)
from util.message_queue import enqueue_expense, queue_size


logger = logging.getLogger(__name__)

# Store pending expenses
pending_expenses = {}
recently_processed_expenses = {}
expense_locks = {}
auto_confirm_tasks = {}
PROCESSED_EXPENSE_TTL_SECONDS = 30


def _schedule_auto_confirm(expense_id: str, context: ContextTypes.DEFAULT_TYPE):
    """Schedule the auto-confirm timer as a background task."""
    try:
        if expense_id in auto_confirm_tasks:
            try:
                auto_confirm_tasks[expense_id].cancel()
            except CancelledError:
                pass
    except RuntimeError:
        pass

    try:
        task = asyncio.create_task(auto_confirm_expense(expense_id, context))
        auto_confirm_tasks[expense_id] = task
    except RuntimeError:
        pass


async def _cleanup_processed_expense(expense_id: str):
    """Drop processed state after a short retention window."""
    try:
        await asyncio.sleep(PROCESSED_EXPENSE_TTL_SECONDS)
    except CancelledError:
        pass
    recently_processed_expenses.pop(expense_id, None)
    expense_locks.pop(expense_id, None)


def _remember_processed_expense(expense_id: str, final_text: str):
    """Remember processed expenses briefly to handle late button presses gracefully."""
    recently_processed_expenses[expense_id] = final_text
    asyncio.create_task(_cleanup_processed_expense(expense_id))


# Load categories from prompt
def load_categories():
    prompt = get_llm_prompt()
    # Extract categories from the prompt using regex
    category_pattern = r"- ([a-zA-Z\s]+) \(.*?\)"
    categories = [cat.strip() for cat in re.findall(category_pattern, prompt)]
    return categories


CATEGORIES = load_categories()


def get_command_keyboard():
    """Create a custom keyboard with primary buttons.
    The menu button reveals additional commands."""
    keyboard = [
        [KeyboardButton("📅 Recent Expenses"), KeyboardButton("↩️ Undo last")],
        [KeyboardButton("📱 Get App"), KeyboardButton("📋 Menu")],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)


def get_full_command_keyboard():
    """Full set of command buttons (previous layout)."""
    keyboard = [
        [KeyboardButton("💰 Add Expense")],
        [KeyboardButton("📊 View Categories"), KeyboardButton("❓ Help")],
        [KeyboardButton("📅 Recent Expenses"), KeyboardButton("💸 Today's Summary")],
        [KeyboardButton("↩️ Undo last"), KeyboardButton("ℹ️ Bot Info")],
        [KeyboardButton("🖥️ Dashboard"), KeyboardButton("📱 Get App")],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)


def _charts_button(text: str = "📊 Мои траты — графики") -> InlineKeyboardMarkup:
    """Inline keyboard with a single Mini App button opening /charts."""
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(text, web_app=WebAppInfo(url=f"{SERVICE_URL}/charts"))
    ]])


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Send a message when the command /start is issued."""
    await update.message.reply_text(
        "Hi! I'm your budget tracking bot. Send me messages in the format:\n"
        "amount currency category description\n"
        "Example: 25.50 USD food groceries",
        reply_markup=get_command_keyboard(),
    )
    await update.message.reply_text(
        "📊 Графики твоих трат — прямо здесь, в Telegram:",
        reply_markup=_charts_button(),
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Send a message when the command /help is issued."""
    await update.message.reply_text(
        "Send me messages in the format:\n"
        "amount currency category description\n"
        "Example: 25.50 USD food groceries\n\n"
        "Commands:\n"
        "/summary - Get today's spending summary\n"
        "/undo - Delete the last expense\n"
        "/app - Get the Android app\n\n"
        "Or use the buttons below to interact with me!",
        reply_markup=get_command_keyboard(),
    )


def _resolve_apk_release_url() -> str | None:
    """Look up the latest APK asset URL from the GitHub release."""
    import requests

    api = f"https://api.github.com/repos/{GITHUB_REPO}/releases/tags/{APK_RELEASE_TAG}"
    try:
        resp = requests.get(
            api,
            headers={"Accept": "application/vnd.github+json"},
            timeout=10,
        )
        resp.raise_for_status()
        for asset in resp.json().get("assets", []):
            if asset.get("name", "").endswith(".apk"):
                return asset.get("browser_download_url")
    except Exception as exc:
        logger.warning("Failed to resolve APK release URL: %s", exc)
    return None


def _download_apk_bytes(url: str) -> bytes | None:
    """Fetch the APK bytes (follows redirects to the signed asset URL)."""
    import requests

    try:
        resp = requests.get(url, timeout=60, allow_redirects=True)
        resp.raise_for_status()
        return resp.content
    except Exception as exc:
        logger.warning("Failed to download APK bytes: %s", exc)
        return None


async def app_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Send the Android APK file to the user.

    Prefers a local build (dev); otherwise downloads the latest GitHub release
    asset server-side and sends the bytes. Telegram's URL-based fetch rejects
    application/vnd.android.package-archive, so we can't just forward the URL.
    """
    local_apk = os.path.join(
        os.path.dirname(os.path.dirname(__file__)), "android", "expense-tracker.apk"
    )
    if os.path.isfile(local_apk):
        await update.message.reply_document(
            document=open(local_apk, "rb"), filename="expense-tracker.apk"
        )
        return

    url = await asyncio.to_thread(_resolve_apk_release_url)
    if url:
        apk_bytes = await asyncio.to_thread(_download_apk_bytes, url)
        if apk_bytes:
            await update.message.reply_document(
                document=apk_bytes, filename="expense-tracker.apk"
            )
            return

    await update.message.reply_text(
        "APK not available yet. The latest build hasn't published a release."
    )


async def charts_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Send the Mini App button for spending charts."""
    await update.message.reply_text(
        "Нажми кнопку — графики откроются внутри Telegram:",
        reply_markup=_charts_button(),
    )


async def dashboard_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Send the service URL link and the Mini App charts button."""
    await update.message.reply_text(
        f"🌐 <b>Service URL:</b>\n<code>{SERVICE_URL}</code>", parse_mode="HTML"
    )
    await update.message.reply_text(
        "📊 Быстрый доступ к графикам:", reply_markup=_charts_button()
    )


async def summary_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Send today's spending summary."""
    await update.message.reply_text("🔄 Calculating today's expenses...")  # type: ignore[union-attr]
    summary_text, _ = await get_daily_summary_pg()
    await update.message.reply_text(summary_text)  # type: ignore[union-attr]


async def undo_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Delete the last expense."""
    await update.message.reply_text("🔄 Deleting last expense...")  # type: ignore[union-attr]

    expense_info, error = await delete_last_expense_pg()

    if error:
        await update.message.reply_text(f"❌ {error}")  # type: ignore[union-attr]
        return

    await update.message.reply_text(  # type: ignore[union-attr]
        f"🗑️ Deleted last expense:\n"
        f"Amount: {expense_info['amount']} {expense_info['currency']}\n"  # type: ignore[index]
        f"Category: {expense_info['category']}\n"  # type: ignore[index]
        f"Description: {expense_info['description']}\n"  # type: ignore[index]
        f"Type: {expense_info.get('spending_type', 'N/A')}"  # type: ignore[index]
    )


async def auto_confirm_expense(expense_id: str, context: ContextTypes.DEFAULT_TYPE):
    """Automatically confirm an expense after 10 seconds if no user action."""
    await asyncio.sleep(10)  # Wait for 10 seconds

    lock = expense_locks.setdefault(expense_id, asyncio.Lock())
    async with lock:
        # Keep the pending expense after a failed save so Manual Retry can use it.
        expense_data = pending_expenses.get(expense_id, None)
        if not expense_data:
            return

        # Get the status message
        status_message = expense_data["status_message"]

        # Save to sheets (+ Postgres) with retry
        success, error = await save_to_postgres(
            expense_data["amount"],
            expense_data["currency"],
            expense_data["category"],
            expense_data["description"],
            spending_type=expense_data.get("spending_type"),
        )

        if success:
            pending_expenses.pop(expense_id, None)
            auto_confirm_tasks.pop(expense_id, None)

            # Get daily stats
            currency_totals, _ = await get_daily_stats_pg()

            # Format totals
            totals_str = format_daily_totals(currency_totals)

            # Add spending type to the message if present
            spending_type = expense_data.get('spending_type', '')
            type_line = f"\nType: {spending_type}" if spending_type else ""

            budget_text = await _budget_compact_text(expense_data['category'])
            final_text = (
                f"⏱️ Auto-confirmed: {expense_data['amount']} {expense_data['currency']} - "
                f"{expense_data['category']} - {expense_data['description']}{type_line}\n\n"
                f"💸 Total spent today: {totals_str}\n\n"
                f"{budget_text}"
            )
            await status_message.edit_text(final_text, reply_markup=_budget_keyboard())
            _remember_processed_expense(expense_id, final_text)
        else:
            final_text = f"❌ Error auto-saving to database: {error}"
            await status_message.edit_text(final_text)

            # Add manual retry button; the pending expense is intentionally retained.
            keyboard = [
                [
                    InlineKeyboardButton(
                        "🔄 Manual Retry",
                        callback_data=f"action:manual_retry|id:{expense_id}",
                    )
                ]
            ]
            reply_markup = InlineKeyboardMarkup(keyboard)
            await status_message.edit_reply_markup(reply_markup=reply_markup)
            auto_confirm_tasks.pop(expense_id, None)


async def show_category_buttons(expense_id: str, current_category: str):
    """Show category selection buttons."""
    # Create a row of buttons for each category
    keyboard = []
    row = []
    for i, category in enumerate(CATEGORIES):
        if category == current_category:
            row.append(
                InlineKeyboardButton(
                    f"✅ {category}",
                    callback_data=f"action:select_category|id:{expense_id}|category:{category}",
                )
            )
        else:
            row.append(
                InlineKeyboardButton(
                    category,
                    callback_data=f"action:select_category|id:{expense_id}|category:{category}",
                )
            )

        # Add 3 categories per row
        if len(row) == 3 or i == len(CATEGORIES) - 1:
            keyboard.append(row)
            row = []

    # Add back button
    keyboard.append(
        [InlineKeyboardButton("⬅️ Back", callback_data=f"action:back|id:{expense_id}")]
    )

    return InlineKeyboardMarkup(keyboard)


def parse_callback_data(data: str) -> dict:
    """Parse callback data into a dictionary."""
    result = {}
    for part in data.split("|"):
        if ":" in part:
            key, value = part.split(":", 1)
            result[key] = value
    return result


def _confirmation_keyboard(expense_id: str) -> InlineKeyboardMarkup:
    """Build the standard Confirm / Cancel / Change Category keyboard."""
    keyboard = [
        [
            InlineKeyboardButton(
                "✅ Confirm", callback_data=f"action:confirm|id:{expense_id}"
            ),
            InlineKeyboardButton(
                "❌ Cancel", callback_data=f"action:cancel|id:{expense_id}"
            ),
        ],
        [
            InlineKeyboardButton(
                "🔄 Change Category",
                callback_data=f"action:change_category|id:{expense_id}",
            )
        ],
    ]
    return InlineKeyboardMarkup(keyboard)


def _expenses_filter_keyboard(active_type: str = None, active_category: str = None) -> InlineKeyboardMarkup:
    """Build inline keyboard for filtering recent expenses."""
    rows = []

    # Type filter row
    type_buttons = []
    for label, value in [("All", "all"), ("Needs", "need"), ("Wants", "want"), ("Invest", "invest"), ("Wellbeing", "wellbeing")]:
        prefix = ">> " if (value == "all" and not active_type and not active_category) or active_type == value else ""
        type_buttons.append(
            InlineKeyboardButton(
                f"{prefix}{label}",
                callback_data=f"action:expenses_filter|type:{value}",
            )
        )
    rows.append(type_buttons)

    # Category filter button
    cat_label = f"Category: {active_category}" if active_category else "Filter by Category"
    rows.append([
        InlineKeyboardButton(cat_label, callback_data="action:expenses_pick_category"),
    ])

    return InlineKeyboardMarkup(rows)


def _category_picker_keyboard() -> InlineKeyboardMarkup:
    """Build inline keyboard to pick a category for filtering expenses."""
    keyboard = []
    row = []
    for i, cat in enumerate(CATEGORIES):
        row.append(
            InlineKeyboardButton(cat, callback_data=f"action:expenses_filter|category:{cat}")
        )
        if len(row) == 3 or i == len(CATEGORIES) - 1:
            keyboard.append(row)
            row = []
    keyboard.append([
        InlineKeyboardButton("Show All", callback_data="action:expenses_filter|type:all"),
    ])
    return InlineKeyboardMarkup(keyboard)


async def _send_filtered_expenses(message_to_edit, category: str = None, spending_type: str = None):
    """Fetch and display filtered expenses, editing the given message."""
    kwargs = {}
    if category:
        kwargs["category"] = category
    if spending_type:
        kwargs["spending_type"] = spending_type

    expenses_text = await get_recent_expenses_pg(**kwargs)

    # Add filter label
    filter_label = ""
    if spending_type:
        filter_label = f" [{spending_type}]"
    elif category:
        filter_label = f" [{category}]"

    reply_markup = _expenses_filter_keyboard(
        active_type=spending_type,
        active_category=category,
    )

    # Telegram messages have a 4096 char limit; truncate if needed
    max_len = 4096 - 100  # leave room for markup overhead
    if len(expenses_text) > max_len:
        expenses_text = expenses_text[:max_len] + "\n... (truncated)"

    await message_to_edit.edit_text(expenses_text, reply_markup=reply_markup)


def format_daily_totals(currency_totals: dict) -> str:
    """Format currency_totals dict into a human-readable string."""
    return ", ".join(f"{amount:.2f} {cur}" for cur, amount in currency_totals.items())


def _rub(value) -> str:
    """Format a RUB amount for Telegram messages."""
    return f"{float(value or 0):,.0f}".replace(',', ' ')


def _budget_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("📋 Подробно", callback_data="action:budget_details")
    ]])


async def _fetch_budget_status(month: str) -> dict | None:
    """Fetch budget data through the same API used by the dashboard."""
    base_url = SERVICE_URL.rstrip('/').replace('0.0.0.0', '127.0.0.1')
    headers = {}
    token = os.getenv('ADMIN_API_TOKEN')
    if token:
        headers['X-Admin-Token'] = token
    try:
        response = await asyncio.to_thread(
            requests.get,
            f'{base_url}/api/budget?month={month}',
            headers=headers,
            timeout=10,
        )
        response.raise_for_status()
        return response.json()
    except Exception as e:
        logger.warning(f"Failed to fetch budget status: {e}")
        return None


def _budget_rows(data: dict) -> list[dict]:
    rows = []
    for cat in data.get('categories', []):
        planned = float(cat.get('planned') or 0)
        actual = float(cat.get('actual') or 0)
        if planned <= 0 and actual <= 0:
            continue
        diff = planned - actual
        pct = actual / planned * 100 if planned > 0 else None
        if actual > 0 and planned <= 0:
            status = 'over'
        elif planned > 0 and actual > planned:
            status = 'over'
        elif pct is not None and pct >= 80:
            status = 'warn'
        else:
            status = 'ok'
        rows.append({
            'category': cat.get('category', ''),
            'planned': planned,
            'actual': actual,
            'diff': diff,
            'pct': pct,
            'status': status,
        })
    return rows


def _bar(pct):
    if pct is None:
        return 'без лимита'
    n = min(10, max(0, int(pct // 10)))
    return '█' * n + '░' * (10 - n) + f' {pct:.0f}%'


def _balance(diff):
    return ('Осталось: ' if diff >= 0 else 'Перерасход: ') + _rub(abs(diff)) + ' ₽'


def _format_budget_compact(data: dict, month: str, category=None) -> str:
    rows = _budget_rows(data)
    total_planned = float(data.get('total_planned') or 0)
    total_actual = float(data.get('total_actual') or 0)
    total_diff = total_planned - total_actual
    total_pct = total_actual / total_planned * 100 if total_planned > 0 else 0
    if not rows:
        return f"📊 Лимиты на {month} не установлены"
    lines = [
        f"📊 Лимиты на {month}: {_rub(total_actual)} / {_rub(total_planned)} ₽ \n{_bar(total_pct) if total_planned else 'без лимита'}",
        _balance(total_diff) if total_planned else "План не задан",
    ]
    if category:
        for row in rows:
            if row['category'].casefold() == category.casefold():
                balance = _balance(row['diff']) if row['planned'] else f"Потрачено: {_rub(row['actual'])} ₽"
                lines[:0] = [f"{category} · {balance}", _bar(row['pct']), '']
                break
        count = sum(r['status'] == 'over' for r in rows)
        if count:
            lines.append(f"⚠️ Категорий с перерасходом или без лимита: {count}")
        return '\n'.join(lines)
    alerts = [row for row in rows if row['status'] != 'ok']
    alerts.sort(key=lambda row: (row['status'] == 'over', row['planned'] <= 0, abs(row['diff'])), reverse=True)
    if not alerts:
        lines.append("✅ По категориям превышений нет")
    else:
        parts = []
        for row in alerts[:4]:
            if row['status'] == 'over':
                if row['planned'] <= 0:
                    parts.append(f"{row['category']} без лимита (+{_rub(row['actual'])} ₽)")
                else:
                    parts.append(f"{row['category']} +{_rub(abs(row['diff']))} ₽")
            else:
                parts.append(f"{row['category']} {row['pct']:.0f}%")
        lines.append("⚠️ " + "; ".join(parts))
        if len(alerts) > 4:
            lines.append(f"… и ещё {len(alerts) - 4}")
    return "\n".join(lines)


def _format_budget_details(data: dict, month: str) -> str:
    rows = _budget_rows(data)
    total_planned = float(data.get('total_planned') or 0)
    total_actual = float(data.get('total_actual') or 0)
    total_diff = total_planned - total_actual
    total_pct = total_actual / total_planned * 100 if total_planned > 0 else 0
    lines = [
        f"📊 Лимиты на {month}",
        f"Итого: {_rub(total_actual)} / {_rub(total_planned)} ₽ \n{_bar(total_pct) if total_planned else 'без лимита'}",
        _balance(total_diff) if total_planned else "План не задан",
        "",
    ]
    if not rows:
        lines.append("Лимиты не установлены")
        return "\n".join(lines)
    rows.sort(key=lambda row: (row['status'] == 'ok', -(row['pct'] or 0), row['category']))
    for row in rows:
        icon = {'over': '❌', 'warn': '⚠️', 'ok': '✅'}[row['status']]
        label = f"{icon} {row['category']}: {_rub(row['actual'])}"
        if row['planned']:
            label += f" / {_rub(row['planned'])} ₽\n{_bar(row['pct'])} · {_balance(row['diff'])}"
        else:
            label += ' ₽ · без лимита'
        lines.append(label)
    return "\n".join(lines)


async def _budget_compact_text(category) -> str:
    month = datetime.now().strftime('%Y-%m')
    data = await _fetch_budget_status(month)
    if data is None:
        return "📊 Лимиты: не удалось получить данные"
    return _format_budget_compact(data, month, category)


async def _send_budget_details(query):
    month = datetime.now().strftime('%Y-%m')
    data = await _fetch_budget_status(month)
    if data is None:
        await query.message.reply_text("❌ Не удалось получить лимиты. Попробуйте ещё раз.")
        return
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("⬅️ Кратко", callback_data="action:budget_compact")
    ]])
    await query.message.reply_text(
        _format_budget_details(data, month), reply_markup=keyboard
    )


async def _send_budget_compact(query):
    month = datetime.now().strftime('%Y-%m')
    data = await _fetch_budget_status(month)
    text = _format_budget_compact(data, month) if data is not None else "❌ Не удалось получить лимиты"
    await query.message.edit_text(text, reply_markup=_budget_keyboard())


async def _handle_openrouter_retry(query, expense_id, update, context):
    """Handle manual retry for OpenRouter API call."""
    if not query.message or not query.message.reply_to_message:
        await query.edit_message_text("❌ Unable to retry: original message not found.")
        return

    original_message = query.message.reply_to_message.text
    if not original_message:
        await query.edit_message_text(
            "❌ Unable to retry: original message text is empty."
        )
        return

    await query.edit_message_text("🔄 Retrying OpenRouter API call...")

    result, error = await process_with_openrouter(original_message)

    if error:
        await query.edit_message_text(f"❌ Error: {error}")
        keyboard = [
            [
                InlineKeyboardButton(
                    "🔄 Manual Retry",
                    callback_data=f"action:manual_openrouter_retry|id:{expense_id}",
                )
            ]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        await query.edit_message_reply_markup(reply_markup=reply_markup)
        return

    processed_data, model_used = result
    amount, currency, category, spending_type, description = processed_data

    if not expense_id:
        expense_id = (
            f"{update.effective_message.chat_id}-{update.effective_message.message_id}"
        )

    pending_expenses[expense_id] = {
        "amount": amount,
        "currency": currency,
        "category": category,
        "spending_type": spending_type,
        "description": description,
        "status_message": query.message,
    }

    reply_markup = _confirmation_keyboard(expense_id)

    fallback_msg = ""
    if model_used != OPENROUTER_LLM_VERSION:
        fallback_msg = f"\n\n⚠️ *Fallback used:* `{model_used}`"

    await query.edit_message_text(
        f"📊 Please confirm the expense (auto-confirms in 10s):\n"
        f"Amount: {amount} {currency}\n"
        f"Category: {category}\n"
        f"Description: {description}{fallback_msg}",
        reply_markup=reply_markup,
        parse_mode="Markdown",
    )

    _schedule_auto_confirm(expense_id, context)


async def _handle_sheet_retry(query, expense_id):
    """Handle manual retry for saving to Google Sheets."""
    await query.edit_message_text("🔄 Retrying to save to database...")

    expense_data = pending_expenses.get(expense_id)
    if not expense_data:
        await query.edit_message_text(
            "❌ Unable to retry: expense data no longer available."
        )
        return

    success, error = await save_to_postgres(
        expense_data["amount"],
        expense_data["currency"],
        expense_data["category"],
        expense_data["description"],
        spending_type=expense_data.get("spending_type"),
    )

    if success:
        currency_totals, _ = await get_daily_stats_pg()
        totals_str = format_daily_totals(currency_totals)

        # Add spending type to the message if present
        spending_type = expense_data.get('spending_type', '')
        type_line = f"\nType: {spending_type}" if spending_type else ""

        budget_text = await _budget_compact_text(expense_data['category'])
        final_text = (
            f"✅ Saved: {expense_data['amount']} {expense_data['currency']} - "
            f"{expense_data['category']} - {expense_data['description']}{type_line}\n\n"
            f"💸 Total spent today: {totals_str}\n\n"
            f"{budget_text}"
        )
    else:
        final_text = f"❌ Error saving to database: {error}"

        keyboard = [
            [
                InlineKeyboardButton(
                    "🔄 Manual Retry",
                    callback_data=f"action:manual_retry|id:{expense_id}",
                )
            ]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        await query.edit_message_text(final_text, reply_markup=reply_markup)

    if success:
        await query.edit_message_text(final_text, reply_markup=_budget_keyboard())
    auto_confirm_tasks.pop(expense_id, None)
    if success:
        pending_expenses.pop(expense_id, None)
        _remember_processed_expense(expense_id, final_text)
    # On failure keep pending_expenses so another Manual Retry can succeed.


async def _handle_confirm(query, expense_id, expense_data):
    """Handle expense confirmation."""
    await query.edit_message_text("💾 Saving to database...")
    auto_confirm_task = auto_confirm_tasks.pop(expense_id, None)
    if auto_confirm_task:
        auto_confirm_task.cancel()
    success, error = await save_to_postgres(
        expense_data["amount"],
        expense_data["currency"],
        expense_data["category"],
        expense_data["description"],
        spending_type=expense_data.get("spending_type"),
    )

    if success:
        currency_totals, _ = await get_daily_stats_pg()
        totals_str = format_daily_totals(currency_totals)

        # Add spending type to the message if present
        spending_type = expense_data.get('spending_type', '')
        type_line = f"\nType: {spending_type}" if spending_type else ""

        budget_text = await _budget_compact_text(expense_data['category'])
        final_text = (
            f"✅ Saved: {expense_data['amount']} {expense_data['currency']} - "
            f"{expense_data['category']} - {expense_data['description']}{type_line}\n\n"
            f"💸 Total spent today: {totals_str}\n\n"
            f"{budget_text}"
        )
        await query.edit_message_text(final_text, reply_markup=_budget_keyboard())
    else:
        final_text = f"❌ Error saving to database: {error}"

        keyboard = [
            [
                InlineKeyboardButton(
                    "🔄 Manual Retry",
                    callback_data=f"action:manual_retry|id:{expense_id}",
                )
            ]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        await query.edit_message_text(final_text, reply_markup=reply_markup)

    if success:
        pending_expenses.pop(expense_id, None)
        _remember_processed_expense(expense_id, final_text)
    # On failure keep pending_expenses so Manual Retry can save it later.


async def _handle_cancel(query, expense_id):
    """Handle expense cancellation."""
    final_text = "Expense cancelled."
    await query.edit_message_text(final_text)
    pending_expenses.pop(expense_id, None)
    auto_confirm_tasks.pop(expense_id, None)
    _remember_processed_expense(expense_id, final_text)


async def _handle_change_category(query, expense_id, expense_data, context):
    """Show category selection buttons."""
    reply_markup = await show_category_buttons(expense_id, expense_data["category"])
    await query.edit_message_text(
        f"📊 Select a new category for:\n"
        f"Amount: {expense_data['amount']} {expense_data['currency']}\n"
        f"Current category: {expense_data['category']}\n"
        f"Description: {expense_data['description']}",
        reply_markup=reply_markup,
    )
    _schedule_auto_confirm(expense_id, context)


async def _handle_select_category(query, expense_id, expense_data, data, context):
    """Handle category selection."""
    new_category = data.get("category")
    expense_data["category"] = new_category

    reply_markup = _confirmation_keyboard(expense_id)

    await query.edit_message_text(
        f"📊 Please confirm the expense:\n"
        f"Amount: {expense_data['amount']} {expense_data['currency']}\n"
        f"Category: {expense_data['category']}\n"
        f"Description: {expense_data['description']}",
        reply_markup=reply_markup,
    )
    _schedule_auto_confirm(expense_id, context)


async def _handle_back(query, expense_id, expense_data, context):
    """Handle back button — show the confirmation screen again."""
    reply_markup = _confirmation_keyboard(expense_id)

    await query.edit_message_text(
        f"📊 Please confirm the expense:\n"
        f"Amount: {expense_data['amount']} {expense_data['currency']}\n"
        f"Category: {expense_data['category']}\n"
        f"Description: {expense_data['description']}",
        reply_markup=reply_markup,
    )
    _schedule_auto_confirm(expense_id, context)


async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle button callbacks — dispatches to per-action handlers."""
    query = update.callback_query
    await query.answer()

    data = parse_callback_data(query.data)
    action = data.get("action")
    expense_id = data.get("id")

    # Actions that don't require a pending expense
    if action == "manual_openrouter_retry":
        await _handle_openrouter_retry(query, expense_id, update, context)
        return

    if action == "manual_retry":
        await _handle_sheet_retry(query, expense_id)
        return

    if action == "expenses_filter":
        filter_type = data.get("type")
        filter_category = data.get("category")
        spending_type = filter_type if filter_type and filter_type != "all" else None
        await _send_filtered_expenses(
            query.message,
            category=filter_category,
            spending_type=spending_type,
        )
        return

    if action == "expenses_pick_category":
        await query.message.edit_text(
            "Select a category to filter by:",
            reply_markup=_category_picker_keyboard(),
        )
        return

    if action == "budget_details":
        await _send_budget_details(query)
        return

    if action == "budget_compact":
        await _send_budget_compact(query)
        return

    # Actions that require a pending expense and lock
    lock = expense_locks.setdefault(expense_id, asyncio.Lock())
    async with lock:
        expense_data = pending_expenses.get(expense_id)
        processed_text = recently_processed_expenses.get(expense_id)

        if not expense_data:
            if processed_text:
                current_text = getattr(getattr(query, "message", None), "text", "")
                if current_text != processed_text:
                    await query.edit_message_text(processed_text)
                else:
                    await query.answer("This expense was already processed.")
            else:
                await query.edit_message_text(
                    "❌ This expense has expired or was already processed."
                )
            return

        if action == "confirm":
            await _handle_confirm(query, expense_id, expense_data)
        elif action == "cancel":
            await _handle_cancel(query, expense_id)
        elif action == "change_category":
            await _handle_change_category(query, expense_id, expense_data, context)
        elif action == "select_category":
            await _handle_select_category(
                query, expense_id, expense_data, data, context
            )
        elif action == "back":
            await _handle_back(query, expense_id, expense_data, context)


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle incoming messages."""
    message = update.message.text

    # Handle command keyboard buttons
    if message == "💰 Add Expense":
        await update.message.reply_text(
            "Please send your expense in the format:\n"
            "amount currency category description\n"
            "Example: 25.50 USD food groceries"
        )
        return
    elif message == "📊 View Categories":
        categories_text = "Available categories:\n" + "\n".join(
            f"- {cat}" for cat in CATEGORIES
        )
        await update.message.reply_text(categories_text)
        return
    elif message == "❓ Help":
        await help_command(update, context)
        return
    elif message == "📅 Recent Expenses":
        status_msg = await update.message.reply_text("🔄 Fetching recent expenses...")
        await _send_filtered_expenses(status_msg)
        return
    elif message == "💸 Today's Summary":
        await update.message.reply_text("🔄 Calculating today's expenses...")
        summary_text, _ = await get_daily_summary_pg()
        await update.message.reply_text(summary_text)
        return
    elif message == "↩️ Undo last":
        await undo_command(update, context)
        return
    elif message == "ℹ️ Bot Info":
        info_text = _get_bot_info_text()
        await update.message.reply_text(info_text, parse_mode="HTML")
        return
    elif message == "📋 Menu":
        # Show full set of hidden commands
        await update.message.reply_text(
            "Select a command:", reply_markup=get_full_command_keyboard()
        )
        return
    elif message == "🖥️ Dashboard":
        # Handle dashboard button
        await dashboard_command(update, context)
        return
    elif message == "📱 Get App":
        await app_command(update, context)
        return

    # Enqueue expense for sequential processing per chat
    chat_id = str(update.message.chat_id)
    queued = queue_size(chat_id)
    if queued > 0:
        await update.message.reply_text(
            f"⏳ Queued (#{queued + 1}). Your expense will be processed shortly."
        )
    await enqueue_expense(chat_id, _process_expense(update, context))


def _manual_entry(message):
    # Explicit input bypasses the model during outages.
    match = re.fullmatch(r'([0-9]{1,9}(?:[.,][0-9]{1,2})?)\s+(?:(RUB|EUR|USD|RSD)\s+)?#([a-z_]+)\s+(.+)', message.strip(), re.I)
    if not match:
        return None
    amount, currency, category, description = match.groups()
    category = category.lower().replace('_', ' ')
    amount = float(amount.replace(',', '.'))
    if category in {name.lower() for name in CATEGORIES} and amount > 0:
        return (amount, (currency or 'RUB').upper(), category, None, description), OPENROUTER_LLM_VERSION
    return None


async def _process_expense(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Core expense processing logic executed inside the per-chat queue."""
    t_start = time.monotonic()
    message = update.message.text
    # Send initial message and store it for updates
    status_message = await update.message.reply_text("🔄 Processing your expense...", do_quote=True)

    # Process message with OpenRouter - with retry
    await status_message.edit_text("🤖 Analyzing your expense with AI...")
    t_ai_start = time.monotonic()
    result = _manual_entry(message)
    if result:
        error = None
    else:
        result, error = await process_with_openrouter(message)
    t_ai_end = time.monotonic()

    if error:
        if '503' in error:
            await status_message.edit_text('Модель временно недоступна. Трата не сохранена. Повтори или введи без ИИ: 350 RUB #transport такси')
        else:
            await status_message.edit_text(f"❌ Error: {error}")
        # Add manual retry button for OpenRouter failures
        expense_id = f"{update.message.chat_id}-{update.message.message_id}"
        keyboard = [
            [
                InlineKeyboardButton(
                    "🔄 Manual Retry",
                    callback_data=f"action:manual_openrouter_retry|id:{expense_id}",
                )
            ]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        await status_message.edit_reply_markup(reply_markup=reply_markup)
        return

    processed_data, model_used = result
    amount, currency, category, spending_type, description = processed_data

    # Store the expense data for confirmation
    expense_id = f"{update.message.chat_id}-{update.message.message_id}"
    pending_expenses[expense_id] = {
        "amount": amount,
        "currency": currency,
        "category": category,
        "spending_type": spending_type,
        "description": description,
        "status_message": status_message,
    }

    # Create confirmation buttons
    reply_markup = _confirmation_keyboard(expense_id)

    fallback_msg = ""
    if model_used != OPENROUTER_LLM_VERSION:
        fallback_msg = f"\n\n⚠️ <b>Fallback used:</b> <code>{model_used}</code>"

    # Build timing footer
    t_total = time.monotonic() - t_start
    t_ai = t_ai_end - t_ai_start
    model_short = model_used.split("/")[-1] if "/" in model_used else model_used
    timing_line = (
        f"\n\n<pre>🤖 {model_short} · {t_ai:.2f}s AI · {t_total:.2f}s total</pre>"
    )

    type_line = f"\nType: {spending_type}" if spending_type else ""

    await status_message.edit_text(
        f"📊 Please confirm the expense (auto-confirms in 10s):\n"
        f"Amount: {amount} {currency}\n"
        f"Category: {category}{type_line}\n"
        f"Description: {description}{fallback_msg}{timing_line}",
        reply_markup=reply_markup,
        parse_mode="HTML",
    )

    # Start auto-confirmation timer
    _schedule_auto_confirm(expense_id, context)


_recent_commits_cache: dict[str, str] = {}


def _get_recent_commits_info() -> str:
    """Return a short summary of the 3 commits ending at the deployed SHA.

    Fetches from the GitHub API at runtime keyed on GIT_COMMIT_SHORT so the
    answer always matches the running deployment, no Docker-build cache games.
    Result is memoized in-process since the deployed SHA is stable per process.
    """
    sha = GIT_COMMIT_SHORT
    if not sha or sha == "unknown":
        # Last-resort: try local git (useful in dev)
        try:
            log = subprocess.check_output(
                ["git", "log", "-3", "--pretty=format:%h %s"],
                stderr=subprocess.DEVNULL,
                text=True,
            ).strip()
            if log:
                return log
        except Exception:
            pass
        return "(git info unavailable)"

    if sha in _recent_commits_cache:
        return _recent_commits_cache[sha]

    try:
        resp = requests.get(
            f"https://api.github.com/repos/{GITHUB_REPO}/commits",
            params={"sha": sha, "per_page": 3},
            timeout=5,
        )
        resp.raise_for_status()
        commits = resp.json()
        lines = [
            f"{c['sha'][:7]} {c['commit']['message'].splitlines()[0]}"
            for c in commits
        ]
        result = "\n".join(lines) if lines else sha
    except Exception as exc:
        logger.warning("GitHub commits fetch failed: %s", exc)
        result = sha

    _recent_commits_cache[sha] = result
    return result


def _get_bot_info_text() -> str:
    """Build the bot info message with version and config details."""
    fallback_models = [OPENROUTER_LLM_VERSION] + (OPENROUTER_FALLBACK_MODELS or [])
    fallbacks_str = ", ".join(fallback_models)
    commits_info = _get_recent_commits_info()
    return (
        "🤖 <b>Bot Information</b>\n\n"
        f"<b>SERVICE_URL:</b> <code>{SERVICE_URL}</code>\n"
        f"<b>Local LLM:</b> <code>{LOCAL_LLM_MODEL}</code>\n"
        f"<b>Cloud fallbacks:</b> <code>{fallbacks_str}</code>\n\n"
        f"<b>Recent commits:</b>\n<pre>{commits_info}</pre>"
    )


BOT_COMMANDS = [
    BotCommand("start", "Start the bot"),
    BotCommand("app", "Get the Android app (APK)"),
    BotCommand("summary", "Today's spending summary"),
    BotCommand("undo", "Delete the last expense"),
    BotCommand("dashboard", "Open the web dashboard"),
    BotCommand("help", "How to use the bot"),
]


async def _on_post_init(application: Application) -> None:
    """Register commands and send deploy notification if version changed."""
    try:
        await application.bot.set_my_commands(BOT_COMMANDS)
    except Exception as exc:
        logger.warning("set_my_commands failed: %s", exc)

    await _notify_deploy(application)


async def _notify_deploy(application: Application) -> None:
    """Send a deploy notification to all known chats if the commit changed."""
    if GIT_COMMIT_SHORT == "unknown":
        return
    try:
        prev_commit = await get_last_deployed_commit()
        if prev_commit == GIT_COMMIT_SHORT:
            return  # same version, no notification

        commits_info = _get_recent_commits_info()
        text = (
            "🚀 <b>New version deployed!</b>\n\n"
            f"<b>Recent commits:</b>\n<pre>{commits_info}</pre>"
        )

        chat_ids = await get_all_chat_ids()
        for chat_id in chat_ids:
            try:
                await application.bot.send_message(
                    chat_id=chat_id, text=text, parse_mode="HTML"
                )
            except Exception as exc:
                logger.warning("deploy notification to %s failed: %s", chat_id, exc)

        await set_last_deployed_commit(GIT_COMMIT_SHORT)
    except Exception as exc:
        logger.warning("deploy notification failed: %s", exc)


def create_application():
    """Create and configure the Telegram application."""
    application = (
        Application.builder()
        .token(TELEGRAM_BOT_TOKEN)
        .post_init(_on_post_init)
        .build()
    )

    # Track chat IDs for deploy notifications (runs on every update, group -1)
    async def _track_chat(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if update.effective_chat:
            try:
                await upsert_chat_id(update.effective_chat.id)
            except Exception:
                pass

    application.add_handler(MessageHandler(filters.ALL, _track_chat), group=-1)

    # Add handlers
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("summary", summary_command))
    application.add_handler(CommandHandler("undo", undo_command))
    application.add_handler(CommandHandler("app", app_command))
    application.add_handler(CommandHandler("dashboard", dashboard_command))
    application.add_handler(CommandHandler("charts", charts_command))
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message)
    )
    application.add_handler(CallbackQueryHandler(button_callback))

    return application


def start_telegram_polling():
    """Create application and start polling."""
    application = create_application()
    application.run_polling(allowed_updates=Update.ALL_TYPES)

    return application