from copy import deepcopy
from onecool_os.market.sec_fundamentals import extract_fundamentals


def fixture():
    def r(start,end,val,filed):
        return dict(start=start,end=end,val=val,filed=filed,form='10-Q',accn='fixture')
    q=[r('2026-04-01','2026-06-30',3,'2026-08-01'),r('2025-04-01','2025-06-30',2,'2026-08-01')]
    a=[r('2025-01-01','2025-12-31',10,'2026-02-01'),r('2024-01-01','2024-12-31',8,'2026-02-01')]
    rev=deepcopy(q)
    rev[0]['val'],rev[1]['val']=300,200
    return {'cik':1,'entityName':'Fixture','facts':{'us-gaap':{'EarningsPerShareDiluted':{'units':{'USD/shares':q+a}},'Revenues':{'units':{'USD':rev}}}}}


def test_extract_preserves_actual_periods_units_and_filing_evidence():
    evidence,status=extract_fundamentals(fixture(),'2026-09-11')
    assert status=='SEC_VERIFIED'
    assert evidence['pairs']['annual_eps']['prior']['val']==8
    assert evidence['pairs']['quarterly_eps']['current']['end']=='2026-06-30'


def test_nonpositive_base_is_explicitly_ineligible_not_provider_failure():
    facts=fixture()
    facts['facts']['us-gaap']['EarningsPerShareDiluted']['units']['USD/shares'][1]['val']=-2
    evidence,status=extract_fundamentals(facts,'2026-09-11')
    assert status=='NONPOSITIVE_COMPARISON_BASE:quarterly_eps'
    assert evidence['pairs']['quarterly_eps']['prior']['val']==-2


def test_after_cutoff_and_same_day_filings_are_excluded():
    for filed in ('2026-09-11','2026-09-12'):
        facts=fixture()
        facts['facts']['us-gaap']['EarningsPerShareDiluted']['units']['USD/shares'][0]['filed']=filed
        _,status=extract_fundamentals(facts,'2026-09-11')
        assert status!='SEC_VERIFIED'


def test_ytd_and_mismatched_currency_are_not_substituted():
    facts=fixture()
    units=facts['facts']['us-gaap']['Revenues']['units']
    units['EUR']=units.pop('USD')
    assert extract_fundamentals(facts,'2026-09-11')[1]!='SEC_VERIFIED'
    facts=fixture()
    facts['facts']['us-gaap']['EarningsPerShareDiluted']['units']['USD/shares'][0]['start']='2026-01-01'
    assert extract_fundamentals(facts,'2026-09-11')[1]!='SEC_VERIFIED'


def test_verified_rule_exclusions_complete_assessment_without_inflating_validated_count():
    from onecool_os.market.sec_fundamentals import annotate_reviewed_exclusions
    scan={'validated_count':1,'universe_size':2,'exclusions':[{'symbol':'BA','technical_confidence':100,'reason':'fundamental validation unavailable'}]}
    row={'symbol':'BA','review_status':'VERIFIED','status':'NONPOSITIVE_COMPARISON_BASE','prior_eps':-1,'current_eps':1,'period_end':'2026-06-30','prior_period_end':'2025-06-30','published_as_of':'2026-07-28','valid_through':'2026-09-30','source_url':'https://www.sec.gov/fixture'}
    annotate_reviewed_exclusions(scan,{'results':[row]},'2026-09-11')
    assert scan['assessment_status']=='COMPLETE'
    assert scan['validated_count']==1
    assert scan['rule_excluded_count']==1
    assert scan['coverage_status']=='COMPLETE'
    assert scan['validated_count']==1
    assert scan['rule_excluded_symbols']==['BA']
    assert scan['data_validation_failed_count']==0
    assert scan['data_validation_failed_symbols']==[]
    assert scan['unassessed_count']==0
    scan={'validated_count':1,'universe_size':2,'exclusions':[{'symbol':'BA','technical_confidence':100,'reason':'fundamental validation unavailable'}]}
    annotate_reviewed_exclusions(scan,{'results':[row]},'2026-10-01')
    # A terminal validation failure is still an assessed symbol.  It is kept
    # out of ranking and reported separately from an unassessed symbol.
    assert scan['assessment_status']=='COMPLETE'
    assert scan['coverage_status']=='COMPLETE_WITH_VALIDATION_FAILURES'
    assert scan['data_validation_failed_symbols']==['BA']
    assert scan['data_validation_failed_count']==1
    assert scan['data_validation_failed_symbols']==['BA']
    assert scan['unassessed_count']==0


def test_rule_exclusion_and_live_fetch_failure_are_not_double_counted():
    from onecool_os.market.sec_fundamentals import annotate_reviewed_exclusions
    row={'symbol':'PANW','review_status':'VERIFIED','status':'NONPOSITIVE_COMPARISON_BASE',
         'prior_eps':-1,'current_eps':1,'period_end':'2026-07-31',
         'prior_period_end':'2025-07-31','published_as_of':'2026-08-28',
         'valid_through':'2026-11-30','source_url':'https://www.sec.gov/fixture'}
    scan={'validated_count':69,'universe_size':70,
          'fundamental_fetch_status':{'PANW':'SEC_FETCH_FAILED'},
          'exclusions':[{'symbol':'PANW','technical_confidence':100,
                         'reason':'fundamental validation unavailable',
                         'fundamental_fetch_status':'SEC_FETCH_FAILED'}]}
    annotate_reviewed_exclusions(scan,{'results':[row]},'2026-10-30')
    excluded=scan['exclusions'][0]
    assert scan['assessment_status']=='COMPLETE'
    assert scan['assessment_count']==70
    assert scan['rule_excluded_count']==1
    assert scan['data_validation_failed_count']==0
    assert scan['fundamental_fetch_status']['PANW']=='RULE_EXCLUDED_REVIEWED'
    assert excluded['fundamental_fetch_status']=='RULE_EXCLUDED_REVIEWED'
    assert excluded['latest_fetch_attempt_status']=='SEC_FETCH_FAILED'


def test_static_cik_fallback_skips_unavailable_registry_and_validates_identity():
    from onecool_os.market.sec_fundamentals import fill_missing_fundamentals
    class Client:
        def _fetch(self, url):
            raise AssertionError("static mapping should avoid the live registry")
        def fetch_companyfacts(self, cik):
            assert cik == "0000000001"
            return fixture()
    # The caller's price series must pass technical validation before SEC is used.
    # Isolate the SEC path with a lightweight patch to avoid fabricating 252 bars.
    from unittest.mock import patch
    with patch("onecool_os.market.us_breakout_scan.technical_confidence", return_value=(100, [])):
        fundamentals, cache, diagnostics = {}, {}, {}
        details = fill_missing_fundamentals(Client(), {"BA": [object()]}, fundamentals,
                                             "2026-09-11", cache, diagnostics,
                                             registry_mapping={"BA": "0000000001"})
    assert details["BA"]["status"] == "SEC_VERIFIED"
    assert fundamentals["BA"].quarterly_eps_growth == 0.5


def test_sec_fetch_failure_remains_unscored_with_named_provider_error():
    from onecool_os.market.sec_fundamentals import fill_missing_fundamentals
    from onecool_os.market.ai_revolution import AIRevolutionError
    from unittest.mock import patch
    class Client:
        def fetch_companyfacts(self, cik):
            raise AIRevolutionError("HTTP 403: Forbidden")
    with patch("onecool_os.market.us_breakout_scan.technical_confidence", return_value=(100, [])):
        fundamentals, cache, diagnostics = {}, {}, {}
        details = fill_missing_fundamentals(Client(), {"BA": [object()]}, fundamentals,
                                             "2026-09-11", cache, diagnostics,
                                             registry_mapping={"BA": "0000000001"})
    assert details["BA"]["status"] == "SEC_FETCH_FAILED"
    assert diagnostics["BA"] == "SEC_FETCH_FAILED"
    assert details["BA"]["provider_error"] == "HTTP 403: Forbidden"
    assert "BA" not in fundamentals


def test_transient_sec_failure_is_retried_once_before_exclusion():
    from onecool_os.market.sec_fundamentals import fill_missing_fundamentals
    from unittest.mock import patch

    class Client:
        request_spacing_seconds = 0

        def __init__(self):
            self.calls = 0

        def fetch_companyfacts(self, cik):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("temporary SEC failure")
            return fixture()

    client = Client()
    with patch("onecool_os.market.us_breakout_scan.technical_confidence", return_value=(100, [])):
        fundamentals, cache, diagnostics = {}, {}, {}
        details = fill_missing_fundamentals(client, {"BA": [object()]}, fundamentals,
                                             "2026-09-11", cache, diagnostics,
                                             registry_mapping={"BA": "0000000001"})
    assert client.calls == 2
    assert details["BA"]["status"] == "SEC_VERIFIED"
    assert diagnostics["BA"] == "SEC_VERIFIED"
    assert "BA" in fundamentals


def test_reviewed_issuer_exclusions_are_separate_from_expired_evidence():
    import json
    from pathlib import Path
    from onecool_os.market.sec_fundamentals import annotate_reviewed_exclusions

    reviewed = json.loads(Path("data/market/us_stock_intelligence/reviewed_exclusions.json").read_text())
    symbols = {row["symbol"] for row in reviewed["results"]}
    assert symbols == {
        "BA", "CRWD", "MRVL", "PANW", "SNDK", "SNOW", "SPOT", "SYM"
    }
    scan = {"validated_count": 62, "universe_size": 70,
            "exclusions": [{"symbol": s, "technical_confidence": 100,
                            "reason": "fundamental validation unavailable"} for s in symbols]}
    annotate_reviewed_exclusions(scan, reviewed, "2026-11-06")
    assert (scan["assessment_count"], scan["validated_count"],
            scan["rule_excluded_count"]) == (70, 62, 7)
    assert scan["coverage_status"] == "COMPLETE_WITH_VALIDATION_FAILURES"
    assert scan["data_validation_failed_symbols"] == ["SPOT"]
    assert next(row for row in reviewed["results"] if row["symbol"] == "SNDK")["period_end"] == "2026-07-03"


def test_sec_stops_batch_after_three_consecutive_forbidden_responses(monkeypatch):
    from urllib.error import HTTPError
    from onecool_os.market import us_breakout_scan
    from onecool_os.market.sec_fundamentals import fill_missing_fundamentals

    monkeypatch.setattr(us_breakout_scan, "technical_confidence", lambda *_: (100, []))
    calls = []

    class Client:
        def fetch_companyfacts(self, cik):
            calls.append(cik)
            raise HTTPError("https://data.sec.gov/", 403, "Forbidden", {}, None)

    symbols = dict.fromkeys(("A", "B", "C", "D", "E"), [])
    mapping = {s: str(i) for i, s in enumerate(symbols, 1)}
    diagnostics = {}
    fundamentals = {}
    cache = {}
    details = fill_missing_fundamentals(Client(), symbols, fundamentals,
                                        "2026-12-07", cache, diagnostics, mapping)
    assert calls == ["0000000001", "0000000002", "0000000003"]
    assert all(details[s]["http_status"] == 403 for s in ("A", "B", "C"))
    assert all(diagnostics[s] == "SEC_ACCESS_DENIED_BATCH_SKIPPED" for s in ("D", "E"))
    assert all("http_status" not in details[s] for s in ("D", "E"))
    assert not fundamentals and not cache
