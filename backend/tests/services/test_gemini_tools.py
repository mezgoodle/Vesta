"""Tests for the extracted Gemini tool functions in gemini_tools.py."""

import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.schemas.calendar import CalendarEventCreate
from app.services.gemini_tools import (
    build_personalized_prompt,
    build_system_instruction,
    create_tools,
    flatten_tools,
)


@pytest.fixture
def tools():
    """Create tools bound to a test user_id and mock db."""
    db = AsyncMock()
    return create_tools(user_id=42, db=db), db


# ------------------------------------------------------------------ #
# Weather tool                                                        #
# ------------------------------------------------------------------ #


class TestGetWeatherInfo:
    @pytest.mark.asyncio
    async def test_success(self, tools):
        tool_groups, _ = tools
        weather_tool = tool_groups["weather"][0]  # get_weather_info

        with patch("app.services.gemini_tools.OpenMeteoService") as MockOpenMeteo:
            mock_service = AsyncMock()
            MockOpenMeteo.return_value = mock_service

            mock_weather = MagicMock()
            mock_weather.city_name = "London"
            mock_weather.current_temp = 20.0
            mock_weather.current_conditions = "Sunny"

            forecast = MagicMock()
            forecast.date = "2026-01-01"
            forecast.max_temp = 25.0
            forecast.min_temp = 15.0
            forecast.precipitation_prob_max = 10
            mock_weather.daily_forecasts = [forecast]

            mock_service.get_weather.return_value = mock_weather

            result = await weather_tool(city="London", days=7)

            assert "London" in result
            assert "20.0" in result
            assert "25.0" in result
            mock_service.get_weather.assert_called_with(city="London", days=7)
            mock_service.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_api_error(self, tools):
        tool_groups, _ = tools
        weather_tool = tool_groups["weather"][0]

        with patch("app.services.gemini_tools.OpenMeteoService") as MockOpenMeteo:
            mock_service = AsyncMock()
            MockOpenMeteo.return_value = mock_service
            mock_service.get_weather.side_effect = Exception("API down")

            result = await weather_tool(city="London")
            assert "Unable to fetch weather" in result

    @pytest.mark.asyncio
    async def test_uses_user_saved_city_when_city_omitted(self, tools):
        tool_groups, db = tools
        weather_tool = tool_groups["weather"][0]

        mock_db_result = MagicMock()
        mock_db_result.scalar_one_or_none.return_value = "Lviv"
        db.execute.return_value = mock_db_result

        with patch("app.services.gemini_tools.OpenMeteoService") as MockOpenMeteo:
            mock_service = AsyncMock()
            MockOpenMeteo.return_value = mock_service

            mock_weather = MagicMock()
            mock_weather.city_name = "Lviv"
            mock_weather.current_temp = 12.0
            mock_weather.current_conditions = "Cloudy"
            mock_weather.daily_forecasts = []
            mock_service.get_weather.return_value = mock_weather

            result = await weather_tool(days=3)

            assert "Lviv" in result
            mock_service.get_weather.assert_called_with(city="Lviv", days=3)

    @pytest.mark.asyncio
    async def test_falls_back_to_kyiv_when_city_omitted_and_user_has_no_city(self, tools):
        tool_groups, db = tools
        weather_tool = tool_groups["weather"][0]

        mock_db_result = MagicMock()
        mock_db_result.scalar_one_or_none.return_value = None
        db.execute.return_value = mock_db_result

        with patch("app.services.gemini_tools.OpenMeteoService") as MockOpenMeteo:
            mock_service = AsyncMock()
            MockOpenMeteo.return_value = mock_service

            mock_weather = MagicMock()
            mock_weather.city_name = "Kyiv"
            mock_weather.current_temp = 5.0
            mock_weather.current_conditions = "Clear"
            mock_weather.daily_forecasts = []
            mock_service.get_weather.return_value = mock_weather

            result = await weather_tool()

            assert "Kyiv" in result
            mock_service.get_weather.assert_called_with(city="Kyiv", days=7)


# ------------------------------------------------------------------ #
# Calendar tools                                                      #
# ------------------------------------------------------------------ #


class TestGetCalendarEvents:
    @pytest.mark.asyncio
    async def test_success(self, tools):
        tool_groups, db = tools
        calendar_tool = tool_groups["calendar"][0]  # get_calendar_events

        with patch("app.services.gemini_tools.GoogleCalendarService") as MockCal:
            mock_cal = MockCal.return_value
            mock_cal.get_upcoming_events = AsyncMock()

            event = MagicMock()
            event.summary = "Team Meeting"
            event.start_time = datetime.datetime(2026, 1, 1, 10, 0)
            event.location = "Room A"
            event.description = "Weekly sync"

            mock_cal.get_upcoming_events.return_value = [event]

            result = await calendar_tool(days=7)

            assert "Team Meeting" in result
            assert "Room A" in result
            mock_cal.get_upcoming_events.assert_called_with(user_id=42, db=db, days=7)

    @pytest.mark.asyncio
    async def test_all_day_event(self, tools):
        tool_groups, db = tools
        calendar_tool = tool_groups["calendar"][0]

        with patch("app.services.gemini_tools.GoogleCalendarService") as MockCal:
            mock_cal = MockCal.return_value
            mock_cal.get_upcoming_events = AsyncMock()

            event = MagicMock()
            event.id = "allday1"
            event.summary = "National Holiday"
            event.start_time = datetime.datetime(2026, 8, 24, 0, 0)
            event.is_all_day = True
            event.location = None
            event.description = None

            mock_cal.get_upcoming_events.return_value = [event]

            result = await calendar_tool(days=7)

            assert "National Holiday" in result
            assert "All day (2026-08-24)" in result
            assert "[ID: allday1]" in result

    @pytest.mark.asyncio
    async def test_all_day_event_without_start_time(self, tools):
        tool_groups, db = tools
        calendar_tool = tool_groups["calendar"][0]

        with patch("app.services.gemini_tools.GoogleCalendarService") as MockCal:
            mock_cal = MockCal.return_value
            mock_cal.get_upcoming_events = AsyncMock()

            event = MagicMock()
            event.id = "allday2"
            event.summary = "Spring Break"
            event.start_time = None
            event.is_all_day = True
            event.location = None
            event.description = None

            mock_cal.get_upcoming_events.return_value = [event]

            result = await calendar_tool(days=7)

            assert "Spring Break" in result
            assert "Spring Break [ID: allday2] - All day" in result
            assert "All day ()" not in result

    @pytest.mark.asyncio
    async def test_no_events(self, tools):
        tool_groups, _ = tools
        calendar_tool = tool_groups["calendar"][0]

        with patch("app.services.gemini_tools.GoogleCalendarService") as MockCal:
            mock_cal = MockCal.return_value
            mock_cal.get_upcoming_events = AsyncMock(return_value=[])

            result = await calendar_tool(days=7)
            assert "No events found" in result

    @pytest.mark.asyncio
    async def test_api_error(self, tools):
        tool_groups, _ = tools
        calendar_tool = tool_groups["calendar"][0]

        with patch("app.services.gemini_tools.GoogleCalendarService") as MockCal:
            mock_cal = MockCal.return_value
            mock_cal.get_upcoming_events = AsyncMock(
                side_effect=Exception("OAuth error")
            )

            result = await calendar_tool(days=7)
            assert "Unable to fetch calendar" in result


class TestScheduleEventTool:
    @pytest.mark.asyncio
    async def test_success(self, tools):
        tool_groups, db = tools
        schedule_tool = tool_groups["calendar"][1]  # schedule_event_tool

        with patch("app.services.gemini_tools.GoogleCalendarService") as MockCal:
            mock_cal = MockCal.return_value
            mock_cal.create_event = AsyncMock()
            mock_cal.create_event.return_value = {
                "html_link": "http://cal.link/123",
                "start_time": datetime.datetime(2026, 1, 1, 10, 0),
                "end_time": datetime.datetime(2026, 1, 1, 11, 0),
            }

            result = await schedule_tool(
                summary="Standup",
                start_time_iso="2026-01-01T10:00:00",
                duration_minutes=60,
                description="Daily standup",
            )

            assert "successfully created" in result
            assert "http://cal.link/123" in result

            call_kwargs = mock_cal.create_event.call_args.kwargs
            assert call_kwargs["user_id"] == 42
            assert call_kwargs["db"] == db
            assert isinstance(call_kwargs["event_data"], CalendarEventCreate)
            assert call_kwargs["event_data"].summary == "Standup"

    @pytest.mark.asyncio
    async def test_invalid_datetime(self, tools):
        tool_groups, _ = tools
        schedule_tool = tool_groups["calendar"][1]

        result = await schedule_tool(summary="Test", start_time_iso="not-a-date")
        assert "Invalid datetime format" in result


class TestUpdateCalendarEventTool:
    @pytest.mark.asyncio
    async def test_success(self, tools):
        tool_groups, db = tools
        update_tool = tool_groups["calendar"][2]  # update_calendar_event_tool

        with patch("app.services.gemini_tools.GoogleCalendarService") as MockCal:
            mock_cal = MockCal.return_value
            mock_cal.update_event = AsyncMock()
            mock_cal.update_event.return_value = {"summary": "Updated Standup"}

            result = await update_tool(
                event_id="event123",
                summary="Updated Standup",
            )

            assert "successfully updated" in result
            assert "event123" in result
            mock_cal.update_event.assert_called_once()

    @pytest.mark.asyncio
    async def test_error(self, tools):
        tool_groups, _ = tools
        update_tool = tool_groups["calendar"][2]

        with patch("app.services.gemini_tools.GoogleCalendarService") as MockCal:
            mock_cal = MockCal.return_value
            mock_cal.update_event = AsyncMock(side_effect=Exception("Not found"))

            result = await update_tool(event_id="invalid_id", summary="New")
            assert "Unable to update calendar event" in result


class TestDeleteCalendarEventTool:
    @pytest.mark.asyncio
    async def test_success(self, tools):
        tool_groups, db = tools
        delete_tool = tool_groups["calendar"][3]  # delete_calendar_event_tool

        with patch("app.services.gemini_tools.GoogleCalendarService") as MockCal:
            mock_cal = MockCal.return_value
            mock_cal.delete_event = AsyncMock(return_value=True)

            result = await delete_tool(event_id="event123")
            assert "successfully deleted" in result
            mock_cal.delete_event.assert_called_once_with(
                user_id=42, event_id="event123", db=db
            )

    @pytest.mark.asyncio
    async def test_error(self, tools):
        tool_groups, _ = tools
        delete_tool = tool_groups["calendar"][3]

        with patch("app.services.gemini_tools.GoogleCalendarService") as MockCal:
            mock_cal = MockCal.return_value
            mock_cal.delete_event = AsyncMock(side_effect=Exception("Delete failed"))

            result = await delete_tool(event_id="invalid_id")
            assert "Unable to delete calendar event" in result


# ------------------------------------------------------------------ #
# Knowledge base tool                                                 #
# ------------------------------------------------------------------ #


class TestConsultKnowledgeBase:
    @pytest.mark.asyncio
    async def test_success(self, tools):
        tool_groups, _ = tools
        kb_tool = tool_groups["knowledge"][0]

        with patch("app.services.gemini_tools.KnowledgeService") as MockKB:
            mock_kb = MockKB.return_value
            mock_kb.query = AsyncMock(return_value="The recipe calls for 2 cups flour.")

            result = await kb_tool(query="flour recipe")
            assert "flour" in result

    @pytest.mark.asyncio
    async def test_error(self, tools):
        tool_groups, _ = tools
        kb_tool = tool_groups["knowledge"][0]

        with patch("app.services.gemini_tools.KnowledgeService") as MockKB:
            mock_kb = MockKB.return_value
            mock_kb.query = AsyncMock(side_effect=Exception("Chroma down"))

            result = await kb_tool(query="test")
            assert "couldn't search" in result


# ------------------------------------------------------------------ #
# System instruction builder                                          #
# ------------------------------------------------------------------ #


class TestBuildSystemInstruction:
    def test_basic(self):
        with patch("app.core.config.settings") as mock_settings:
            mock_settings.SYSTEM_INSTRUCTION = "You are Vesta."
            mock_settings.TELEGRAM_HTML_GUIDELINES = "--- TELEGRAM HTML ---"

            result = build_system_instruction()

            assert "You are Vesta." in result
            assert "Current Date and Time" in result
            assert "TOOL & CAPABILITY GUIDELINES" in result
            assert result.count("--- TELEGRAM HTML ---") == 1

    def test_with_session_summary(self):
        with patch("app.core.config.settings") as mock_settings:
            mock_settings.SYSTEM_INSTRUCTION = "You are Vesta."
            mock_settings.TELEGRAM_HTML_GUIDELINES = "--- TELEGRAM HTML ---"

            result = build_system_instruction(
                session_summary="User asked about weather in Kyiv."
            )

            assert "CONVERSATION SUMMARY" in result
            assert "User asked about weather in Kyiv." in result

    def test_unified_guidelines_cover_all_capabilities(self):
        result = build_system_instruction()
        assert "Weather:" in result
        assert "Calendar:" in result
        assert "Tasks:" in result
        assert "Email:" in result
        assert "Daily Briefing / Combined Requests:" in result
        assert "Personal Knowledge Base:" in result
        assert "get_calendar_events(days=1)" in result
        assert "get_tasks_tool()" in result
        assert "TELEGRAM HTML FORMATTING RULES" in result
        assert result.count("TELEGRAM HTML FORMATTING RULES") == 1

    @pytest.mark.asyncio
    async def test_personalized_prompt_injects_user_city(self):
        db = AsyncMock()
        mock_db_result = MagicMock()
        mock_db_result.scalar_one_or_none.return_value = "Odesa"
        db.execute.return_value = mock_db_result

        with patch(
            "app.services.gemini_tools.crud_user_fact.get_by_user_id",
            new_callable=AsyncMock,
            return_value=[],
        ):
            result = await build_personalized_prompt(db=db, user_id=42)

        assert "User's Location: Odesa (default for weather)." in result
        assert "default location (Odesa)" in result

    @pytest.mark.asyncio
    async def test_get_user_city_uses_savepoint_and_preserves_outer_transaction(self) -> None:
        """A failing SELECT inside _get_user_city must roll back only its savepoint."""
        from sqlalchemy import text
        from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

        from app.services.gemini_tools import _get_user_city

        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        try:
            async with session_factory() as session:
                await session.execute(text("CREATE TABLE demo (id INTEGER PRIMARY KEY, val TEXT)"))
                await session.execute(text("INSERT INTO demo (id, val) VALUES (1, 'before')"))

                # 'users' table does not exist in this in-memory DB, so the SELECT raises
                city = await _get_user_city(session, user_id=42)
                assert city is None

                # Outer transaction must still be usable for subsequent inserts/queries
                await session.execute(text("INSERT INTO demo (id, val) VALUES (2, 'after')"))
                rows = (await session.execute(text("SELECT val FROM demo ORDER BY id"))).scalars().all()
                assert rows == ["before", "after"]
        finally:
            await engine.dispose()


class TestFlattenTools:
    def test_flatten_tools_returns_all_13_tools(self, tools):
        tool_groups, _ = tools
        flattened = flatten_tools(tool_groups)
        assert len(flattened) == 13
        names = [fn.__name__ for fn in flattened]
        assert names == [
            "get_weather_info",
            "get_calendar_events",
            "schedule_event_tool",
            "update_calendar_event_tool",
            "delete_calendar_event_tool",
            "check_emails",
            "get_tasks_tool",
            "create_task_tool",
            "complete_task_tool",
            "delete_task_tool",
            "consult_knowledge_base",
            "remember_user_fact",
            "delete_user_fact",
        ]
