"""Tests for the web dashboard API endpoints."""

import json
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from util.health import build_app


def _fake_run_with_chain(coro, chain, mock_pool=None):
    """Helper for analyze tests: returns chain for _build_provider_chain_dynamic,
    mock_pool for _get_web_pool, delegates everything else to a no-op."""
    import asyncio
    coro_name = getattr(coro, '__qualname__', '') or getattr(coro, '__name__', '')
    if asyncio.iscoroutine(coro):
        coro.close()
    if '_build_provider_chain_dynamic' in coro_name:
        return chain
    if '_get_web_pool' in coro_name:
        return mock_pool
    return None


@pytest.fixture
def client():
    """Create a Flask test client with mocked DB pool.

    _run() intercepts all coroutine calls. It returns mock_pool for
    _get_web_pool and _ensure_spending_type_column (no-ops), and
    delegates to mock_pool.fetch/execute for actual queries.
    """
    mock_pool = MagicMock()
    mock_pool.fetch = MagicMock(return_value=[])
    mock_pool.execute = MagicMock(return_value="UPDATE 1")

    # Track whether we've returned the pool yet for this request
    got_pool = False

    def fake_run(coro):
        nonlocal got_pool
        import asyncio

        # Inspect the coroutine name to decide what to return
        coro_name = getattr(coro, '__qualname__', '') or getattr(coro, '__name__', '')

        if asyncio.iscoroutine(coro):
            coro.close()

        # Pool acquisition and migration calls just return the pool
        if '_get_web_pool' in coro_name or '_ensure' in coro_name:
            return mock_pool
        # Everything else is a query — delegate to mock_pool.fetch()
        return mock_pool.fetch()

    with patch("web.api._run", side_effect=fake_run):
        # Pre-set the flag to skip actual ALTER TABLE
        import web.api
        web.api._spending_type_col_ensured = True
        app = build_app()
        app.config["TESTING"] = True
        yield app.test_client(), mock_pool


# ---------- GET /api/categories ----------


class TestCategories:
    def test_returns_category_list(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(
            return_value=[
                {"category": "food"},
                {"category": "taxi"},
                {"category": "transport"},
            ]
        )
        response = test_client.get("/api/categories")
        assert response.status_code == 200
        data = json.loads(response.data)
        assert data == ["food", "taxi", "transport"]

    def test_returns_empty_list(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(return_value=[])
        response = test_client.get("/api/categories")
        assert response.status_code == 200
        assert json.loads(response.data) == []

    def test_db_error_returns_500(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(side_effect=Exception("connection failed"))
        response = test_client.get("/api/categories")
        assert response.status_code == 500
        data = json.loads(response.data)
        assert "error" in data


# ---------- GET /api/trends ----------


class TestTrends:
    BASE_PARAMS = "?from=2025-01-01&to=2025-07-01&currency=RUB&group_by=month"

    def test_returns_trend_data_rub(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(
            return_value=[
                {"period": datetime(2025, 1, 1), "total": 15000.50},
                {"period": datetime(2025, 2, 1), "total": 22000.00},
            ]
        )
        response = test_client.get(f"/api/trends{self.BASE_PARAMS}")
        assert response.status_code == 200
        data = json.loads(response.data)
        assert len(data) == 2
        assert data[0] == {"period": "2025-01-01", "total": 15000.5}
        assert data[1] == {"period": "2025-02-01", "total": 22000.0}

    def test_returns_trend_data_eur(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(
            return_value=[
                {"period": datetime(2025, 3, 1), "total": 120.75},
            ]
        )
        response = test_client.get(
            "/api/trends?from=2025-01-01&to=2025-07-01&currency=EUR&group_by=month"
        )
        assert response.status_code == 200
        data = json.loads(response.data)
        assert len(data) == 1
        assert data[0] == {"period": "2025-03-01", "total": 120.75}

    def test_with_category_filter(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(
            return_value=[
                {"period": datetime(2025, 1, 1), "total": 5000.0},
            ]
        )
        response = test_client.get(f"/api/trends{self.BASE_PARAMS}&category=food")
        assert response.status_code == 200
        data = json.loads(response.data)
        assert len(data) == 1

    def test_week_granularity(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(return_value=[])
        response = test_client.get(
            "/api/trends?from=2025-01-01&to=2025-02-01&currency=RUB&group_by=week"
        )
        assert response.status_code == 200
        assert json.loads(response.data) == []

    def test_empty_result(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(return_value=[])
        response = test_client.get(f"/api/trends{self.BASE_PARAMS}")
        assert response.status_code == 200
        assert json.loads(response.data) == []

    def test_null_total_returns_zero(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(
            return_value=[
                {"period": datetime(2025, 1, 1), "total": None},
            ]
        )
        response = test_client.get(f"/api/trends{self.BASE_PARAMS}")
        assert response.status_code == 200
        data = json.loads(response.data)
        assert data[0]["total"] == 0

    def test_null_period(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(
            return_value=[
                {"period": None, "total": 100.0},
            ]
        )
        response = test_client.get(f"/api/trends{self.BASE_PARAMS}")
        assert response.status_code == 200
        data = json.loads(response.data)
        assert data[0]["period"] is None

    # --- Validation errors ---

    def test_missing_from_returns_400(self, client):
        test_client, _ = client
        response = test_client.get("/api/trends?to=2025-07-01")
        assert response.status_code == 400
        assert "required" in json.loads(response.data)["error"]

    def test_missing_to_returns_400(self, client):
        test_client, _ = client
        response = test_client.get("/api/trends?from=2025-01-01")
        assert response.status_code == 400
        assert "required" in json.loads(response.data)["error"]

    def test_missing_both_dates_returns_400(self, client):
        test_client, _ = client
        response = test_client.get("/api/trends")
        assert response.status_code == 400

    def test_invalid_date_format_returns_400(self, client):
        test_client, _ = client
        response = test_client.get("/api/trends?from=01-01-2025&to=2025-07-01")
        assert response.status_code == 400
        assert "YYYY-MM-DD" in json.loads(response.data)["error"]

    def test_day_group_by(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(return_value=[])
        response = test_client.get(
            "/api/trends?from=2025-01-01&to=2025-02-01&currency=RUB&group_by=day"
        )
        assert response.status_code == 200
        assert json.loads(response.data) == []

    def test_invalid_group_by_returns_400(self, client):
        test_client, _ = client
        response = test_client.get(
            "/api/trends?from=2025-01-01&to=2025-07-01&group_by=hour"
        )
        assert response.status_code == 400
        assert "group_by" in json.loads(response.data)["error"]

    def test_multi_categories_filter(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(
            return_value=[
                {"period": datetime(2025, 1, 1), "total": 8000.0},
            ]
        )
        response = test_client.get(
            f"/api/trends{self.BASE_PARAMS}&categories=food,taxi"
        )
        assert response.status_code == 200
        data = json.loads(response.data)
        assert len(data) == 1
        assert data[0]["total"] == 8000.0

    def test_split_mode_returns_category(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(
            return_value=[
                {"period": datetime(2025, 1, 1), "total": 5000.0, "category": "food"},
                {"period": datetime(2025, 1, 1), "total": 3000.0, "category": "taxi"},
            ]
        )
        response = test_client.get(
            f"/api/trends{self.BASE_PARAMS}&categories=food,taxi&split=true"
        )
        assert response.status_code == 200
        data = json.loads(response.data)
        assert len(data) == 2
        assert data[0]["category"] == "food"
        assert data[1]["category"] == "taxi"

    def test_split_false_no_category_field(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(
            return_value=[
                {"period": datetime(2025, 1, 1), "total": 8000.0},
            ]
        )
        response = test_client.get(
            f"/api/trends{self.BASE_PARAMS}&categories=food,taxi&split=false"
        )
        assert response.status_code == 200
        data = json.loads(response.data)
        assert "category" not in data[0]

    def test_db_error_returns_500(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(side_effect=Exception("query failed"))
        response = test_client.get(f"/api/trends{self.BASE_PARAMS}")
        assert response.status_code == 500
        assert "error" in json.loads(response.data)


# ---------- GET /api/expenses ----------


class TestExpenses:
    BASE_PARAMS = "?from=2025-01-01&to=2025-02-01"

    def test_returns_expense_list(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(
            return_value=[
                {
                    "timestamp": datetime(2025, 1, 15, 12, 30),
                    "amount": 500.0,
                    "currency": "RUB",
                    "category": "food",
                    "description": "lunch",
                    "spending_type": "need",
                },
                {
                    "timestamp": datetime(2025, 1, 20, 9, 0),
                    "amount": 200.0,
                    "currency": "RUB",
                    "category": "taxi",
                    "description": "ride home",
                    "spending_type": "want",
                },
            ]
        )
        response = test_client.get(f"/api/expenses{self.BASE_PARAMS}")
        assert response.status_code == 200
        data = json.loads(response.data)
        assert len(data) == 2
        assert data[0]["timestamp"] == "2025-01-15 12:30"
        assert data[0]["amount"] == 500.0
        assert data[0]["currency"] == "RUB"
        assert data[0]["category"] == "food"
        assert data[0]["description"] == "lunch"
        assert data[0]["spending_type"] == "need"

    def test_with_category_filter(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(return_value=[])
        response = test_client.get(f"/api/expenses{self.BASE_PARAMS}&category=food")
        assert response.status_code == 200
        assert json.loads(response.data) == []

    def test_with_multi_categories_filter(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(return_value=[])
        response = test_client.get(
            f"/api/expenses{self.BASE_PARAMS}&categories=food,taxi"
        )
        assert response.status_code == 200
        assert json.loads(response.data) == []

    def test_empty_result(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(return_value=[])
        response = test_client.get(f"/api/expenses{self.BASE_PARAMS}")
        assert response.status_code == 200
        assert json.loads(response.data) == []

    def test_missing_from_returns_400(self, client):
        test_client, _ = client
        response = test_client.get("/api/expenses?to=2025-02-01")
        assert response.status_code == 400

    def test_missing_to_returns_400(self, client):
        test_client, _ = client
        response = test_client.get("/api/expenses?from=2025-01-01")
        assert response.status_code == 400

    def test_invalid_date_returns_400(self, client):
        test_client, _ = client
        response = test_client.get("/api/expenses?from=bad&to=2025-02-01")
        assert response.status_code == 400

    def test_db_error_returns_500(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(side_effect=Exception("db down"))
        response = test_client.get(f"/api/expenses{self.BASE_PARAMS}")
        assert response.status_code == 500
        assert "error" in json.loads(response.data)


# ---------- POST /api/expenses ----------


class TestCreateExpense:
    def test_creates_expense(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(
            return_value={"id": 123, "timestamp": datetime(2025, 1, 15, 12, 30)}
        )
        response = test_client.post(
            "/api/expenses",
            json={
                "amount": "1200,50",
                "currency": "rub",
                "category": " Eating Out ",
                "description": " lunch ",
                "spending_type": "need",
                "planned": False,
                "timestamp": "2025-01-15 12:30",
            },
        )
        assert response.status_code == 201
        data = json.loads(response.data)
        assert data == {
            "ok": True,
            "id": 123,
            "timestamp": "2025-01-15 12:30",
            "amount": 1200.5,
            "currency": "RUB",
            "category": "eating out",
            "description": "lunch",
            "spending_type": "need",
            "planned": False,
        }
        args = mock_pool.fetchrow.call_args[0]
        assert args[1] == datetime(2025, 1, 15, 12, 30)
        assert args[2] == 1200.5
        assert args[3] == "RUB"
        assert args[4] == "eating out"
        assert args[5] == "lunch"
        assert args[6] == "need"
        assert args[7] is False

    @pytest.mark.parametrize(
        "payload",
        [
            {"currency": "RUB", "category": "food"},
            {"amount": -1, "currency": "RUB", "category": "food"},
            {"amount": 100, "currency": "GBP", "category": "food"},
            {"amount": 100, "currency": "RUB"},
            {"amount": 100, "currency": "RUB", "category": "food", "spending_type": "other"},
            {"amount": 100, "currency": "RUB", "category": "food", "planned": "yes"},
            {"amount": 100, "currency": "RUB", "category": "food", "timestamp": "bad"},
        ],
    )
    def test_validation_errors(self, client, payload):
        test_client, _ = client
        response = test_client.post("/api/expenses", json=payload)
        assert response.status_code == 400
        assert "error" in json.loads(response.data)

    def test_db_error_returns_500(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(side_effect=Exception("db down"))
        response = test_client.post(
            "/api/expenses",
            json={"amount": 100, "currency": "RUB", "category": "food"},
        )
        assert response.status_code == 500
        assert "error" in json.loads(response.data)


# ---------- GET / (dashboard) ----------


class TestDashboard:
    def test_index_serves_html(self, client):
        test_client, _ = client
        response = test_client.get("/")
        assert response.status_code == 200
        assert b"Budgeter" in response.data
        assert b"chart.js" in response.data.lower() or b"Chart" in response.data

    def test_index_uses_month_inputs(self, client):
        test_client, _ = client
        response = test_client.get("/")
        assert b'type="month"' in response.data
        assert b'type="date"' not in response.data

    def test_index_includes_limits_overview(self, client):
        test_client, _ = client
        response = test_client.get("/")
        assert b"limits-overview" in response.data
        assert b"Limits overview" in response.data


# ---------- GET /api/budget ----------


@pytest.fixture
def budget_client():
    """Client for budget endpoints. Supports pool, ensure, fetch, execute calls."""
    mock_pool = MagicMock()
    mock_pool.fetch = MagicMock(return_value=[])
    mock_pool.execute = MagicMock(return_value="DELETE 0")

    def fake_run(coro):
        import asyncio

        coro_name = getattr(coro, "__qualname__", "") or getattr(coro, "__name__", "")
        if asyncio.iscoroutine(coro):
            coro.close()

        if "_get_web_pool" in coro_name or "_ensure" in coro_name:
            return mock_pool
        # Check if it looks like an execute or a fetch
        # pool.execute returns a string, pool.fetch returns a list
        return mock_pool.fetch()

    with patch("web.api._run", side_effect=fake_run):
        import web.api

        web.api._spending_type_col_ensured = True
        web.api._BUDGET_TABLE_CREATED = True
        app = build_app()
        app.config["TESTING"] = True
        yield app.test_client(), mock_pool


class TestGetBudget:
    def test_returns_budget_structure(self, budget_client):
        test_client, mock_pool = budget_client
        mock_pool.fetch = MagicMock(return_value=[])
        response = test_client.get("/api/budget?month=2025-01")
        assert response.status_code == 200
        data = json.loads(response.data)
        assert data["month"] == "2025-01"
        assert "categories" in data
        assert "total_planned" in data
        assert "total_actual" in data
        assert "spending_type_summary" in data

    def test_missing_month_returns_400(self, budget_client):
        test_client, _ = budget_client
        response = test_client.get("/api/budget")
        assert response.status_code == 400
        assert "required" in json.loads(response.data)["error"]

    def test_invalid_month_format_returns_400(self, budget_client):
        test_client, _ = budget_client
        response = test_client.get("/api/budget?month=01-2025")
        assert response.status_code == 400
        assert "YYYY-MM" in json.loads(response.data)["error"]

    def test_december_boundary(self, budget_client):
        test_client, mock_pool = budget_client
        mock_pool.fetch = MagicMock(return_value=[])
        response = test_client.get("/api/budget?month=2025-12")
        assert response.status_code == 200

    def test_empty_result(self, budget_client):
        test_client, mock_pool = budget_client
        mock_pool.fetch = MagicMock(return_value=[])
        response = test_client.get("/api/budget?month=2025-01")
        assert response.status_code == 200
        data = json.loads(response.data)
        assert data["categories"] == []
        assert data["total_planned"] == 0
        assert data["total_actual"] == 0

    def test_db_error_returns_500(self, budget_client):
        test_client, mock_pool = budget_client
        mock_pool.fetch = MagicMock(side_effect=Exception("db error"))
        response = test_client.get("/api/budget?month=2025-01")
        assert response.status_code == 500


# ---------- POST /api/budget ----------


class TestSaveBudget:
    def test_save_budget_success(self, budget_client):
        test_client, mock_pool = budget_client
        response = test_client.post(
            "/api/budget",
            data=json.dumps({
                "month": "2025-01",
                "items": [
                    {"category": "food", "description": "groceries", "amount": 10000},
                ],
            }),
            content_type="application/json",
        )
        assert response.status_code == 200
        assert json.loads(response.data)["ok"] is True

    def test_missing_month_in_body_returns_400(self, budget_client):
        test_client, _ = budget_client
        response = test_client.post(
            "/api/budget",
            data=json.dumps({}),
            content_type="application/json",
        )
        assert response.status_code == 400

    def test_missing_month_returns_400(self, budget_client):
        test_client, _ = budget_client
        response = test_client.post(
            "/api/budget",
            data=json.dumps({"items": []}),
            content_type="application/json",
        )
        assert response.status_code == 400
        assert "required" in json.loads(response.data)["error"]

    def test_invalid_month_format_returns_400(self, budget_client):
        test_client, _ = budget_client
        response = test_client.post(
            "/api/budget",
            data=json.dumps({"month": "bad", "items": []}),
            content_type="application/json",
        )
        assert response.status_code == 400
        assert "YYYY-MM" in json.loads(response.data)["error"]

    def test_skips_items_with_no_category_or_zero_amount(self, budget_client):
        test_client, mock_pool = budget_client
        response = test_client.post(
            "/api/budget",
            data=json.dumps({
                "month": "2025-01",
                "items": [
                    {"category": "", "description": "x", "amount": 100},
                    {"category": "food", "description": "x", "amount": 0},
                    {"category": "food", "description": "x", "amount": "bad"},
                ],
            }),
            content_type="application/json",
        )
        assert response.status_code == 200

    def test_save_budget_with_due_day(self, budget_client):
        test_client, mock_pool = budget_client
        response = test_client.post(
            "/api/budget",
            data=json.dumps({
                "month": "2025-01",
                "items": [
                    {"category": "rent", "description": "apartment", "amount": 50000, "due_day": 1},
                    {"category": "food", "description": "groceries", "amount": 10000, "due_day": None},
                ],
            }),
            content_type="application/json",
        )
        assert response.status_code == 200
        assert json.loads(response.data)["ok"] is True

    def test_save_budget_due_day_validation(self, budget_client):
        """due_day out of range (0, 32, negative) should be treated as None."""
        test_client, mock_pool = budget_client
        response = test_client.post(
            "/api/budget",
            data=json.dumps({
                "month": "2025-01",
                "items": [
                    {"category": "food", "description": "x", "amount": 100, "due_day": 0},
                    {"category": "food", "description": "y", "amount": 200, "due_day": 32},
                    {"category": "food", "description": "z", "amount": 300, "due_day": "bad"},
                ],
            }),
            content_type="application/json",
        )
        assert response.status_code == 200

    def test_save_budget_due_day_absent_defaults_none(self, budget_client):
        """Items without due_day key should save fine (defaults to None)."""
        test_client, mock_pool = budget_client
        response = test_client.post(
            "/api/budget",
            data=json.dumps({
                "month": "2025-01",
                "items": [
                    {"category": "food", "description": "groceries", "amount": 5000},
                ],
            }),
            content_type="application/json",
        )
        assert response.status_code == 200
        assert json.loads(response.data)["ok"] is True

    def test_db_error_returns_500(self, budget_client):
        test_client, mock_pool = budget_client
        mock_pool.fetch = MagicMock(side_effect=Exception("db error"))
        response = test_client.post(
            "/api/budget",
            data=json.dumps({"month": "2025-01", "items": []}),
            content_type="application/json",
        )
        assert response.status_code == 500


# ---------- GET /api/monthly-expenses ----------


class TestMonthlyExpenses:
    def test_returns_expenses(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(
            return_value=[
                {
                    "id": 42,
                    "timestamp": datetime(2025, 1, 15, 12, 30),
                    "amount": 500.0,
                    "currency": "RUB",
                    "category": "food",
                    "description": "lunch",
                    "spending_type": "need",
                    "planned": True,
                },
            ]
        )
        response = test_client.get("/api/monthly-expenses?month=2025-01")
        assert response.status_code == 200
        data = json.loads(response.data)
        assert len(data) == 1
        assert data[0]["id"] == 42
        assert data[0]["timestamp"] == "2025-01-15 12:30"
        assert data[0]["spending_type"] == "need"
        assert data[0]["planned"] is True

    def test_missing_month_returns_400(self, client):
        test_client, _ = client
        response = test_client.get("/api/monthly-expenses")
        assert response.status_code == 400

    def test_invalid_month_returns_400(self, client):
        test_client, _ = client
        response = test_client.get("/api/monthly-expenses?month=bad")
        assert response.status_code == 400

    def test_december_boundary(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(return_value=[])
        response = test_client.get("/api/monthly-expenses?month=2025-12")
        assert response.status_code == 200

    def test_empty_result(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(return_value=[])
        response = test_client.get("/api/monthly-expenses?month=2025-01")
        assert response.status_code == 200
        assert json.loads(response.data) == []

    def test_db_error_returns_500(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(side_effect=Exception("db down"))
        response = test_client.get("/api/monthly-expenses?month=2025-01")
        assert response.status_code == 500


# ---------- DELETE /api/expenses/<id> ----------


class TestDeleteExpense:
    def test_delete_success(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(return_value="DELETE 1")
        response = test_client.delete("/api/expenses/42")
        assert response.status_code == 200
        assert json.loads(response.data)["ok"] is True

    def test_delete_not_found(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(return_value="DELETE 0")
        response = test_client.delete("/api/expenses/999")
        assert response.status_code == 404

    def test_delete_db_error(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(side_effect=Exception("db error"))
        response = test_client.delete("/api/expenses/42")
        assert response.status_code == 500


# ---------- PATCH /api/expenses/<id>/category ----------


class TestUpdateCategory:
    def test_update_success(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(return_value="UPDATE 1")
        response = test_client.patch(
            "/api/expenses/42/category",
            data=json.dumps({"category": "transport"}),
            content_type="application/json",
        )
        assert response.status_code == 200
        assert json.loads(response.data)["ok"] is True

    def test_not_found(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(return_value="UPDATE 0")
        response = test_client.patch(
            "/api/expenses/999/category",
            data=json.dumps({"category": "food"}),
            content_type="application/json",
        )
        assert response.status_code == 404

    def test_missing_category_key_returns_400(self, client):
        test_client, _ = client
        response = test_client.patch(
            "/api/expenses/42/category",
            data=json.dumps({}),
            content_type="application/json",
        )
        assert response.status_code == 400

    def test_empty_category_returns_400(self, client):
        test_client, _ = client
        response = test_client.patch(
            "/api/expenses/42/category",
            data=json.dumps({"category": "  "}),
            content_type="application/json",
        )
        assert response.status_code == 400

    def test_db_error_returns_500(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(side_effect=Exception("db error"))
        response = test_client.patch(
            "/api/expenses/42/category",
            data=json.dumps({"category": "food"}),
            content_type="application/json",
        )
        assert response.status_code == 500


# ---------- PATCH /api/expenses/<id>/spending-type ----------


class TestUpdateSpendingType:
    def test_update_success(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(return_value="UPDATE 1")
        response = test_client.patch(
            "/api/expenses/42/spending-type",
            data=json.dumps({"spending_type": "want"}),
            content_type="application/json",
        )
        assert response.status_code == 200
        assert json.loads(response.data)["ok"] is True

    def test_not_found(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(return_value="UPDATE 0")
        response = test_client.patch(
            "/api/expenses/999/spending-type",
            data=json.dumps({"spending_type": "need"}),
            content_type="application/json",
        )
        assert response.status_code == 404

    def test_missing_spending_type_key_returns_400(self, client):
        test_client, _ = client
        response = test_client.patch(
            "/api/expenses/42/spending-type",
            data=json.dumps({}),
            content_type="application/json",
        )
        assert response.status_code == 400

    def test_invalid_type_returns_400(self, client):
        test_client, _ = client
        response = test_client.patch(
            "/api/expenses/42/spending-type",
            data=json.dumps({"spending_type": "luxury"}),
            content_type="application/json",
        )
        assert response.status_code == 400

    def test_db_error_returns_500(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(side_effect=Exception("db error"))
        response = test_client.patch(
            "/api/expenses/42/spending-type",
            data=json.dumps({"spending_type": "need"}),
            content_type="application/json",
        )
        assert response.status_code == 500


# ---------- POST /api/analyze ----------


class TestAnalyze:
    def test_success(self, client):
        test_client, _ = client
        chain = [("http://local/v1/chat/completions", {}, "local-model", 15)]
        with patch("web.api._run", side_effect=lambda coro: _fake_run_with_chain(coro, chain)), \
             patch("web.api._call_chat_completion") as mock_call:
            mock_call.return_value = ("Here is my analysis.", "local-model")

            response = test_client.post(
                "/api/analyze",
                data=json.dumps({
                    "prompt": "summarize my spending",
                    "expenses": [
                        {"timestamp": "2025-01-15", "amount": 500, "currency": "RUB",
                         "category": "food", "spending_type": "need", "description": "lunch"},
                    ],
                }),
                content_type="application/json",
            )
            assert response.status_code == 200
            data = json.loads(response.data)
            assert data["response"] == "Here is my analysis."
            assert data["model"] == "local-model"

    def test_fallback_on_first_failure(self, client):
        test_client, _ = client
        chain = [
            ("http://local/v1/chat/completions", {}, "local-model", 15),
            ("https://openrouter.ai/api/v1/chat/completions", {}, "openrouter-model", 30),
        ]
        with patch("web.api._run", side_effect=lambda coro: _fake_run_with_chain(coro, chain)), \
             patch("web.api._call_chat_completion") as mock_call:
            mock_call.side_effect = [
                ConnectionError("timeout"),
                ("Fallback analysis.", "openrouter-model"),
            ]

            response = test_client.post(
                "/api/analyze",
                data=json.dumps({
                    "prompt": "analyze",
                    "expenses": [{"amount": 100}],
                }),
                content_type="application/json",
            )
            assert response.status_code == 200
            data = json.loads(response.data)
            assert data["model"] == "openrouter-model"

    def test_missing_prompt_in_empty_body_returns_400(self, client):
        test_client, _ = client
        response = test_client.post(
            "/api/analyze",
            data=json.dumps({}),
            content_type="application/json",
        )
        assert response.status_code == 400

    def test_missing_prompt_returns_400(self, client):
        test_client, _ = client
        response = test_client.post(
            "/api/analyze",
            data=json.dumps({"expenses": [{"amount": 1}]}),
            content_type="application/json",
        )
        assert response.status_code == 400
        assert "prompt" in json.loads(response.data)["error"]

    def test_empty_expenses_returns_400(self, client):
        test_client, _ = client
        response = test_client.post(
            "/api/analyze",
            data=json.dumps({"prompt": "analyze", "expenses": []}),
            content_type="application/json",
        )
        assert response.status_code == 400
        assert "expenses" in json.loads(response.data)["error"]

    def test_all_providers_fail_returns_500(self, client):
        test_client, _ = client
        chain = [("http://local/v1/chat/completions", {}, "local-model", 15)]
        with patch("web.api._run", side_effect=lambda coro: _fake_run_with_chain(coro, chain)), \
             patch("web.api._call_chat_completion") as mock_call:
            mock_call.side_effect = ConnectionError("down")

            response = test_client.post(
                "/api/analyze",
                data=json.dumps({
                    "prompt": "analyze",
                    "expenses": [{"amount": 100}],
                }),
                content_type="application/json",
            )
            assert response.status_code == 500

# ---------- LLM Settings Tests ----------

class TestLLMSettings:
    def test_get_llm_settings_success(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(return_value=[
            {"id": 1, "provider": "local", "name": "primary", "model": "test-model", 
             "url": "http://test", "api_key": None, "timeout": 30, "priority": 0, "enabled": True},
            {"id": 2, "provider": "openrouter", "name": "fallback", "model": "fallback-model",
             "url": "http://test", "api_key": None, "timeout": 30, "priority": 10, "enabled": True},
        ])
        response = test_client.get("/api/llm-settings")
        assert response.status_code == 200
        data = json.loads(response.data)
        assert "settings" in data
        assert "env_overrides" in data
        assert "effective_chain" in data

    def test_get_llm_settings_db_error(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(side_effect=Exception("DB error"))
        response = test_client.get("/api/llm-settings")
        assert response.status_code == 500
        assert "error" in json.loads(response.data)

    def test_save_llm_setting_success(self, client):
        test_client, mock_pool = client
        mock_pool.execute = MagicMock(return_value="INSERT 1")
        response = test_client.post(
            "/api/llm-settings",
            data=json.dumps({
                "provider": "local",
                "name": "test",
                "model": "test-model",
                "url": "http://test",
                "timeout": 30,
                "priority": 0,
                "enabled": True,
            }),
            content_type="application/json",
        )
        assert response.status_code == 200
        assert json.loads(response.data) == {"ok": True}

    def test_save_llm_setting_missing_fields(self, client):
        test_client, _ = client
        response = test_client.post(
            "/api/llm-settings",
            data=json.dumps({"provider": "local", "name": "test"}),
            content_type="application/json",
        )
        assert response.status_code == 400
        assert "required" in json.loads(response.data)["error"]

    def test_save_llm_setting_invalid_timeout(self, client):
        test_client, _ = client
        response = test_client.post(
            "/api/llm-settings",
            data=json.dumps({
                "provider": "local",
                "name": "test",
                "model": "test-model",
                "url": "http://test",
                "timeout": "invalid",
            }),
            content_type="application/json",
        )
        assert response.status_code == 500

    def test_delete_llm_setting_success(self, client):
        test_client, mock_pool = client

        def fake_run_delete(coro):
            import asyncio
            coro_name = getattr(coro, '__qualname__', '') or getattr(coro, '__name__', '')
            if asyncio.iscoroutine(coro):
                coro.close()
            if '_get_web_pool' in coro_name or '_ensure' in coro_name:
                return mock_pool
            if 'delete_setting' in coro_name:
                return True
            return mock_pool.fetch()

        with patch("web.api._run", side_effect=fake_run_delete):
            response = test_client.delete("/api/llm-settings/42")
        assert response.status_code == 200

    def test_delete_llm_setting_not_found(self, client):
        test_client, mock_pool = client

        def fake_run_delete(coro):
            import asyncio
            coro_name = getattr(coro, '__qualname__', '') or getattr(coro, '__name__', '')
            if asyncio.iscoroutine(coro):
                coro.close()
            if '_get_web_pool' in coro_name or '_ensure' in coro_name:
                return mock_pool
            if 'delete_setting' in coro_name:
                return False
            return mock_pool.fetch()

        with patch("web.api._run", side_effect=fake_run_delete):
            response = test_client.delete("/api/llm-settings/999")
        assert response.status_code == 404
        assert "not found" in json.loads(response.data)["error"]

    def test_delete_llm_setting_db_error(self, client):
        test_client, mock_pool = client

        def fake_run_delete(coro):
            import asyncio
            coro_name = getattr(coro, '__qualname__', '') or getattr(coro, '__name__', '')
            if asyncio.iscoroutine(coro):
                coro.close()
            if '_get_web_pool' in coro_name or '_ensure' in coro_name:
                return mock_pool
            if 'delete_setting' in coro_name:
                raise Exception("DB error")
            return mock_pool.fetch()

        with patch("web.api._run", side_effect=fake_run_delete):
            response = test_client.delete("/api/llm-settings/42")
        assert response.status_code == 500
        assert "error" in json.loads(response.data)["error"]


# ---------- Admin token gate (ADMIN_API_TOKEN) ----------


class TestAdminGate:
    TOKEN = "***"

    def _env(self):
        import os
        return patch.dict(os.environ, {"ADMIN_API_TOKEN": self.TOKEN})

    def test_protected_endpoints_require_token(self, client):
        test_client, _ = client
        with self._env():
            assert test_client.get("/api/llm-settings").status_code == 401
            assert test_client.post("/api/llm-settings", json={}).status_code == 401
            assert test_client.delete("/api/llm-settings/1").status_code == 401
            assert test_client.post("/api/analyze", json={}).status_code == 401

    def test_header_token_passes(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(return_value=[])
        with self._env():
            response = test_client.get(
                "/api/llm-settings", headers={"X-Admin-Token": self.TOKEN}
            )
        assert response.status_code == 200

    def test_wrong_header_token_rejected(self, client):
        test_client, _ = client
        with self._env():
            response = test_client.get(
                "/api/llm-settings", headers={"X-Admin-Token": "nope"}
            )
        assert response.status_code == 401

    def test_auth_exchanges_token_for_cookie(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(return_value=[])
        with self._env():
            assert test_client.get("/api/llm-settings").status_code == 401
            redirect_resp = test_client.get(f"/auth?token={self.TOKEN}")
            assert redirect_resp.status_code == 302
            # Cookie persists on the test client → protected endpoint now passes
            assert test_client.get("/api/llm-settings").status_code == 200

    def test_auth_rejects_bad_token(self, client):
        test_client, _ = client
        with self._env():
            response = test_client.get("/auth?token=wrong")
            assert response.status_code == 401
            assert test_client.get("/api/llm-settings").status_code == 401

    def test_auth_disabled_without_env(self, client):
        test_client, _ = client
        import os
        env = {k: v for k, v in os.environ.items() if k != "ADMIN_API_TOKEN"}
        with patch.dict(os.environ, env, clear=True):
            assert test_client.get("/auth?token=whatever").status_code == 400

    def test_unprotected_endpoints_unaffected(self, client):
        test_client, _ = client
        with self._env():
            assert test_client.get("/api/version").status_code == 200

    def test_full_api_protected(self, client):
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(return_value=[])
        with self._env():
            assert test_client.get("/api/expenses?from=2026-12-01&to=2026-12-05").status_code == 401
            assert test_client.post("/api/expenses", json={}).status_code == 401
            assert test_client.get("/api/trends?from=2026-12-01&to=2026-12-05").status_code == 401
            assert test_client.get("/api/budget?month=2026-12").status_code == 401
            assert test_client.get("/api/categories").status_code == 401
            assert test_client.delete("/api/expenses/1").status_code == 401
            # ... but the token opens them
            assert test_client.get(
                "/api/categories", headers={"X-Admin-Token": self.TOKEN}
            ).status_code == 200

    def test_mini_app_owner_bypasses_admin_gate(self, client):
        """Validated Mini App owner traffic (read-only endpoints) works without the admin token."""
        test_client, mock_pool = client
        mock_pool.fetch = MagicMock(return_value=[])
        with self._env(), \
             patch("web.api.mini_app_user_id", return_value=42), \
             patch("web.api.mini_app_denied", return_value=False):
            response = test_client.get(
                "/api/trends?from=2026-12-01&to=2026-12-05",
                headers={"X-Telegram-Init-Data": "signed-payload"},
            )
        assert response.status_code == 200

    def test_forged_init_data_rejected(self, client):
        """initData that fails validation (owner denied) does not bypass the admin gate."""
        test_client, _ = client
        with self._env(), \
             patch("web.api.mini_app_user_id", return_value=None), \
             patch("web.api.mini_app_denied", return_value=True):
            response = test_client.get(
                "/api/trends?from=2026-12-01&to=2026-12-05",
                headers={"X-Telegram-Init-Data": "forged"},
            )
        assert response.status_code == 401
