"""Conservative point-in-time fallback from SEC company facts.

Never substitutes adjusted earnings, YTD EPS, or a different currency.
Same-day filings are excluded because Company Facts only supplies filing dates.
"""
from datetime import date, datetime, time
from zoneinfo import ZoneInfo
from math import isfinite

TAGS = {
    'us-gaap': {
        'eps': ('EarningsPerShareDiluted',),
        'revenue': ('RevenueFromContractWithCustomerExcludingAssessedTax', 'RevenuesNetOfInterestExpense', 'Revenues', 'SalesRevenueNet', 'RevenueFromContractWithCustomerIncludingAssessedTax'),
    },
    'ifrs-full': {
        'eps': ('DilutedEarningsLossPerShare',),
        'revenue': ('Revenue',),
    },
}


def _series(facts, namespace, tags, cutoff, duration):
    candidates = []
    for tag in tags:
        for unit, rows in facts.get('facts', {}).get(namespace, {}).get(tag, {}).get('units', {}).items():
            # Preserve one tag/unit per comparison; do not merge taxonomies.
            valid = {}
            for row in rows:
                try:
                    start, end, filed = [date.fromisoformat(row[k]) for k in ('start', 'end', 'filed')]
                    if not (duration[0] <= (end-start).days <= duration[1] and end <= cutoff and filed < cutoff):
                        continue
                    if row.get('form') not in {'10-Q', '10-K', '20-F', '40-F', '6-K', '10-Q/A', '10-K/A', '20-F/A'} or not isfinite(float(row['val'])):
                        continue
                    key = (row['start'], row['end'])
                    if key not in valid or row['filed'] > valid[key]['filed']:
                        valid[key] = row
                except (KeyError, TypeError, ValueError, OverflowError):
                    continue
            if valid:
                candidates.append((tag, unit, sorted(valid.values(), key=lambda r: (r['end'], r['filed']), reverse=True)))
    return candidates


def _pair(rows):
    current = rows[0]
    end = date.fromisoformat(current['end'])
    length = (end-date.fromisoformat(current['start'])).days
    prior = [r for r in rows[1:] if 350 <= (end-date.fromisoformat(r['end'])).days <= 380
             and abs((date.fromisoformat(r['end'])-date.fromisoformat(r['start'])).days-length) <= 10]
    return (current, prior[0]) if prior else None


def extract_fundamentals(facts, expected_as_of):
    """Return raw evidence and an explicit reason; a nonpositive base is invalid."""
    cutoff = date.fromisoformat(expected_as_of)
    for namespace, tags in TAGS.items():
        eps_series = _series(facts, namespace, tags['eps'], cutoff, (70, 105))
        if not eps_series:
            continue
        latest_end = max(rows[0]['end'] for _, _, rows in eps_series)
        for eps_tag, eps_unit, eps_rows in eps_series:
            if eps_rows[0]['end'] != latest_end:
                continue
            quarter = _pair(eps_rows)
            if not quarter:
                return None, 'SEC_QUARTERLY_EPS_COMPARISON_MISSING'
            if not eps_unit.endswith('/shares'):
                continue
            currency = eps_unit.split('/')[0]
            revenue_options = _series(facts, namespace, tags['revenue'], cutoff, (70, 105))
            revenue = next(((_pair(rows), tag) for tag, unit, rows in revenue_options
                            if unit == currency and rows[0]['end'] == latest_end and _pair(rows)), None)
            annual_options = _series(facts, namespace, tags['eps'], cutoff, (330, 380))
            annual = next((_pair(rows) for tag, unit, rows in annual_options if tag == eps_tag and unit == eps_unit and _pair(rows)), None)
            if revenue is None or annual is None:
                return None, 'SEC_COMPARABLE_REVENUE_OR_ANNUAL_EPS_MISSING'
            pairs = {'quarterly_eps': quarter, 'quarterly_revenue': revenue[0], 'annual_eps': annual}
            if quarter[1]['end'] != revenue[0][1]['end'] or quarter[0]['start'] != revenue[0][0]['start'] or quarter[1]['start'] != revenue[0][1]['start']:
                return None, 'SEC_PERIOD_MISMATCH'
            evidence = {'accounting_basis': namespace, 'currency': currency, 'cik': facts.get('cik'),
                        'entity_name': facts.get('entityName'), 'eps_tag': eps_tag, 'revenue_tag': revenue[1],
                        'pairs': {k: {'current': a, 'prior': b} for k, (a, b) in pairs.items()}}
            if (cutoff-date.fromisoformat(latest_end)).days > 180:
                return evidence, 'SEC_STALE_QUARTER'
            if (cutoff-date.fromisoformat(annual[0]['end'])).days > 550:
                return evidence, 'SEC_STALE_ANNUAL'
            invalid = [k for k, (_, b) in pairs.items() if float(b['val']) <= 0]
            if invalid:
                return evidence, 'NONPOSITIVE_COMPARISON_BASE:' + ','.join(invalid)
            return evidence, 'SEC_VERIFIED'
    return None, 'SEC_QUARTERLY_DILUTED_EPS_MISSING'


def fill_missing_fundamentals(client, histories, fundamentals, expected_as_of, cache, diagnostics, registry_mapping=None):
    """Fetch bounded SEC batches, retaining raw evidence and distinct exclusions."""
    from dataclasses import asdict
    from onecool_os.market.us_breakout_scan import FundamentalMetrics, technical_confidence
    expected = date.fromisoformat(expected_as_of)
    missing = [s for s, bars in histories.items() if s not in fundamentals and technical_confidence(bars, expected)[0] >= 90]
    if not missing:
        return {}
    # The checked-in CIK registry is a stable fallback when SEC's live ticker
    # list is temporarily unavailable. Still validate the companyfacts CIK.
    mapping = dict(registry_mapping or {})
    conflicts = set()
    if any(symbol not in mapping for symbol in missing):
        try:
            registry = client._fetch('https://www.sec.gov/files/company_tickers.json')
            live = {r['ticker']: str(r['cik_str']).zfill(10) for r in registry.values()}
            conflicts = {symbol for symbol in missing if symbol in mapping and
                         symbol in live and str(mapping[symbol]).zfill(10) != live[symbol]}
            mapping.update(live)
        except Exception:
            if not mapping:
                return {s: {'status': 'SEC_REGISTRY_UNAVAILABLE'} for s in missing}
    details = {s: {'status': 'SEC_TICKER_MAPPING_CONFLICT' if s in conflicts else 'SEC_TICKER_UNMAPPED'}
               for s in missing if s in conflicts or not mapping.get(s)}
    # SEC can throttle even a small concurrent burst from a shared CI address.
    # Keep the bounded batch serial and retry a transient request once.  This is
    # intentionally slower than parallel fetching, but prevents a partial scan
    # from being published merely because multiple official requests collided.
    sleeper = getattr(client, 'sleeper', lambda _seconds: None)
    spacing = max(float(getattr(client, 'request_spacing_seconds', 0.0)), 0.0)
    consecutive_denials = 0
    for symbol in (s for s in missing if s not in details):
        if consecutive_denials >= 3:
            diagnostics[symbol] = 'SEC_ACCESS_DENIED_BATCH_SKIPPED'
            details[symbol] = {'status': 'SEC_ACCESS_DENIED_BATCH_SKIPPED',
                               'reason': 'three consecutive SEC HTTP 403 responses'}
            continue
        cik = str(mapping[symbol]).zfill(10)
        try:
            last_error = None
            for attempt in range(2):
                if spacing:
                    sleeper(spacing if attempt == 0 else max(spacing, 1.0))
                try:
                    facts = client.fetch_companyfacts(cik)
                    last_error = None
                    break
                except Exception as exc:
                    last_error = exc
                    # Access denial is not a temporary service outage.
                    if (getattr(exc, 'code', None) == 403
                            or getattr(exc, 'sec_retry_exhausted', False)
                            or isinstance(exc, (ValueError, KeyError, TypeError))):
                        break
                    if attempt == 0:
                        continue
            if last_error is not None:
                raise last_error
            consecutive_denials = 0
            if int(facts['cik']) != int(cik):
                raise ValueError('CIK mismatch')
            evidence, reason = extract_fundamentals(facts, expected_as_of)
            details[symbol] = {'status': reason, 'source_url': f'https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json', 'evidence': evidence}
            if reason != 'SEC_VERIFIED':
                diagnostics[symbol] = reason
                continue
            pairs = evidence['pairs']
            fundamental = FundamentalMetrics(
                as_of=pairs['quarterly_eps']['current']['end'],
                quarterly_eps_growth=pairs['quarterly_eps']['current']['val']/pairs['quarterly_eps']['prior']['val']-1,
                quarterly_revenue_growth=pairs['quarterly_revenue']['current']['val']/pairs['quarterly_revenue']['prior']['val']-1,
                annual_eps_growth=pairs['annual_eps']['current']['val']/pairs['annual_eps']['prior']['val']-1,
                institutional_holders_available=False,
                source_urls=(details[symbol]['source_url'],),
                published_as_of=max(r['filed'] for p in pairs.values() for r in p.values()),
            )
            fundamentals[symbol] = fundamental
            cache.setdefault(symbol, {}).update(metrics=asdict(fundamental), fetched_as_of=expected_as_of, provider='SEC', sec_evidence=evidence)
            diagnostics[symbol] = 'SEC_VERIFIED'
        except Exception as exc:
            consecutive_denials = consecutive_denials + 1 if getattr(exc, 'code', None) == 403 else 0
            diagnostics[symbol] = 'SEC_FETCH_FAILED'
            error_name = type(exc).__name__
            provider_error = str(exc)[:200] if error_name in {'AIRevolutionError', 'HTTPError'} else None
            details[symbol] = {'status': 'SEC_FETCH_FAILED', 'error_type': error_name,
                               'http_status': getattr(exc, 'code', None),
                               'provider_error': provider_error}
    return details


def _reviewed_publication_eligible(row, expected):
    published = date.fromisoformat(row['published_as_of'])
    if published < expected:
        return True
    if published != expected or not row.get('published_by') or not row.get('publication_time_source', '').startswith('https://'):
        return False
    timestamp = datetime.fromisoformat(row['published_by'])
    if timestamp.utcoffset() is None:
        return False
    eastern = timestamp.astimezone(ZoneInfo('America/New_York'))
    return eastern.date() == expected and eastern.time() < time(9, 30)


def annotate_reviewed_exclusions(scan, reviewed, expected_as_of, sec_details=None):
    """Explain reviewed rule exclusions without relabeling them as scored stocks."""
    expected = date.fromisoformat(expected_as_of)
    rules = {}
    for row in reviewed.get('results', []):
        try:
            period = date.fromisoformat(row['period_end'])
            if (row['review_status'] == 'VERIFIED' and row['status'] == 'NONPOSITIVE_COMPARISON_BASE'
                and (float(row['prior_eps']) <= 0 or float(row['current_eps']) <= 0)
                and row['source_url'].startswith('https://')
                and _reviewed_publication_eligible(row, expected)
                and expected <= date.fromisoformat(row['valid_through'])
                and 0 <= (expected-period).days <= (550 if row.get('comparison_scope') == 'annual_eps' else 180)
                and 350 <= (period-date.fromisoformat(row['prior_period_end'])).days <= 380):
                rules[row['symbol']] = row
        except (KeyError, ValueError, TypeError):
            continue
    for exclusion in scan.get('exclusions', []):
        symbol = exclusion['symbol']
        detail = (sec_details or {}).get(symbol, {})
        evidence = detail.get('evidence') or {}
        if (str(detail.get('status', '')).startswith('NONPOSITIVE_COMPARISON_BASE:')
                and evidence.get('pairs') and detail.get('source_url', '').startswith('https://')
                and exclusion.get('technical_confidence', 0) >= 90
                and exclusion.get('reason') == 'fundamental validation unavailable'):
            exclusion['assessment_status'] = 'RULE_EXCLUDED'
            exclusion['reason'] = 'SEC verified nonpositive comparison base; growth comparison is not meaningful under the existing rule'
            exclusion['reviewed_evidence'] = detail
        if symbol in rules and exclusion.get('technical_confidence', 0) >= 90 and exclusion.get('reason') == 'fundamental validation unavailable':
            exclusion['assessment_status'] = 'RULE_EXCLUDED'
            exclusion['reason'] = 'Reviewed nonpositive prior EPS; growth comparison is not meaningful under the existing rule'
            exclusion['reviewed_evidence'] = rules[symbol]
    exclusions = scan.get('exclusions', [])
    ruled_rows = [
        row for row in exclusions
        if row.get('assessment_status') == 'RULE_EXCLUDED'
    ]
    failed_rows = [
        row for row in exclusions
        if row.get('assessment_status') != 'RULE_EXCLUDED'
    ]
    # A reviewed rule exclusion is a completed assessment even when today's
    # live SEC refresh failed. Keep that fetch attempt as audit detail, but do
    # not expose the symbol as both RULE_EXCLUDED and SEC_FETCH_FAILED.
    fetch_status = scan.get('fundamental_fetch_status')
    for row in ruled_rows:
        latest = row.get('fundamental_fetch_status')
        if latest and latest != 'RULE_EXCLUDED_REVIEWED':
            row['latest_fetch_attempt_status'] = latest
        row['fundamental_fetch_status'] = 'RULE_EXCLUDED_REVIEWED'
        if isinstance(fetch_status, dict):
            latest = fetch_status.get(row['symbol'])
            if latest and latest != 'RULE_EXCLUDED_REVIEWED':
                row['latest_fetch_attempt_status'] = latest
            fetch_status[row['symbol']] = 'RULE_EXCLUDED_REVIEWED'

    ruled = len(ruled_rows)
    failed = len(failed_rows)
    scan['rule_excluded_count'] = ruled
    scan['rule_excluded_symbols'] = sorted(row['symbol'] for row in ruled_rows)
    scan['data_validation_failed_count'] = failed
    scan['data_validation_failed_symbols'] = sorted(
        row['symbol'] for row in failed_rows
    )
    # Assessment count means every universe member that reached a terminal
    # per-symbol outcome. A validation failure is still an assessed symbol; it
    # is never ranked, and remains separately visible from rule exclusions.
    scan['assessment_count'] = (
        scan.get('validated_count', 0) + ruled + failed
    )
    scan['unassessed_count'] = max(
        0, scan.get('universe_size', 0) - scan['assessment_count']
    )
    scan['assessment_status'] = (
        'COMPLETE'
        if scan['assessment_count'] == scan.get('universe_size', 0)
        else 'PARTIAL'
    )
    if scan['unassessed_count']:
        scan['coverage_status'] = 'INCOMPLETE_ASSESSMENT'
    elif failed:
        scan['coverage_status'] = 'COMPLETE_WITH_VALIDATION_FAILURES'
    else:
        scan['coverage_status'] = 'COMPLETE'
    scan['data_status'] = 'PARTIAL' if failed or scan['unassessed_count'] else 'READY'
    scan['research_scope'] = (
        'FULL_UNIVERSE_ASSESSED_VALIDATED_SUBSET_RANKED'
        if scan['assessment_status'] == 'COMPLETE'
        else 'VALIDATED_SUBSET_ONLY'
    )
