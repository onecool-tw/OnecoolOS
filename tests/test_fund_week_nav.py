from datetime import date
from pathlib import Path

from onecool_os.market.fund_alpha import read_nav_history
from onecool_os.market.fund_cta import calculate_fund_cta


def navs(code, through):
    root = Path(__file__).resolve().parents[1]
    return [item for item in read_nav_history(
        root / "data/market/fund_nav/history" / f"{code}.csv"
    ) if item.nav_date <= date.fromisoformat(through)]


def test_late_november_val_returns_original_weekly_cross_date():
    args = {"report_date": date(2026, 11, 30)}
    pending = calculate_fund_cta("A16075", navs("A16075", "2026-11-26"), **args)
    assert pending.weekly_nav == {
        "status": "PENDING", "expected_nav_date": "2026-11-27",
        "used_nav_date": "2026-11-20", "allows_new_weekly_action": False,
    }
    ready = calculate_fund_cta("A16075", navs("A16075", "2026-11-27"), **args)
    assert ready.weekly_nav["status"] == "COMPLETE"
    assert ready.weekly_cross.last_cross_date == "2026-11-27"
    assert ready.dca_action == "DEPLOY_LUMP_SUM_AND_CONTINUE_DCA"


def test_saturday_does_not_infer_thursday_close_from_missing_friday():
    result = calculate_fund_cta("A16075", navs("A16075", "2026-12-03"),
                                report_date=date(2026, 12, 5))
    assert result.fund_nav_as_of == "2026-12-03"
    assert result.weekly_nav["expected_nav_date"] == "2026-12-04"
    assert result.weekly_nav["used_nav_date"] == "2026-11-27"
    assert result.dca_action == "TRANSITION_CONTINUE_ORIGINAL_DCA"


def test_explicit_shortened_week_accepts_documented_thursday():
    result = calculate_fund_cta(
        "A16075", navs("A16075", "2026-10-08"),
        report_date=date(2026, 10, 12), expected_week_nav_date=date(2026, 10, 8),
    )
    assert result.weekly_nav["status"] == "COMPLETE"
    assert result.weekly_nav["used_nav_date"] == "2026-10-08"
